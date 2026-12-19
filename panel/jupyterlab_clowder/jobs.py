"""Async background job manager for long-running `clowder pull`/`push` transfers.

Each transfer runs `/usr/local/bin/clowder` in its own process group
(`start_new_session=True`), keeping multi-GB I/O off Tornado's event loop,
enforcing bounded concurrency, rejecting overlapping destination/source paths,
capturing bounded output with truncation detection, supporting clean
SIGTERM -> SIGKILL cancellation without startup/completion races, and cleaning
up active jobs on server exit.
"""

from __future__ import annotations

import asyncio
import atexit
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import signal
import time
from typing import Any, Mapping
import uuid

MAX_CONCURRENT_JOBS = 4
MAX_JOB_HISTORY = 50
MAX_STDOUT_BYTES = 2 * 1024 * 1024
MAX_STDERR_BYTES = 128 * 1024
DEFAULT_TRANSFER_TIMEOUT_SECONDS = 21600.0  # 6 hours for multi-GB microscopy datasets
STREAM_DRAIN_TIMEOUT_SECONDS = 5.0

_KEY_QUERY_RE = re.compile(r"([?&]key=)([^&\s'\"]+)", re.IGNORECASE)
_AUTH_HEADER_RE = re.compile(
    r"((?:X-API-Key|Authorization)\s*[:=]\s*(?:Bearer\s+)?)([^\s'\",;]+)",
    re.IGNORECASE,
)
_BEARER_RE = re.compile(r"\b(Bearer\s+)([^\s'\",;]+)", re.IGNORECASE)


def _default_timeout_seconds() -> float:
    raw = os.environ.get("SCIDESKTOP_CLOWDER_JOB_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return DEFAULT_TRANSFER_TIMEOUT_SECONDS
    try:
        val = float(raw)
        return val if val >= 60.0 else DEFAULT_TRANSFER_TIMEOUT_SECONDS
    except ValueError:
        return DEFAULT_TRANSFER_TIMEOUT_SECONDS


def redact_output(text: str) -> str:
    """Strip common credential patterns from any subprocess output before returning to UI."""
    out = _KEY_QUERY_RE.sub(r"\1[REDACTED]", text)
    out = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", out)
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    for var in ("CLOWDER_API_KEY", "CLOWDER_TOKEN"):
        val = os.environ.get(var, "").strip()
        if val and len(val) >= 3:
            out = out.replace(val, "[REDACTED]")
    return out


async def read_bounded(stream: asyncio.StreamReader | None, limit: int) -> tuple[bytes, bool]:
    """Drain an asyncio stream while capping retained bytes; returns ``(data, truncated)``."""
    if stream is None:
        return b"", False
    chunks: list[bytes] = []
    total = 0
    truncated = False
    while True:
        chunk = await stream.read(16384)
        if not chunk:
            break
        if total < limit:
            take = max(0, limit - total)
            if len(chunk) > take:
                chunks.append(chunk[:take])
                truncated = True
            else:
                chunks.append(chunk)
            total += min(len(chunk), take)
        else:
            truncated = True
    return b"".join(chunks), truncated


def _detect_zarr_paths(root_dir: Path, dest_dir: Path) -> list[str]:
    """Return workspace-relative POSIX paths of extracted OME-Zarr stores inside ``dest_dir``."""
    found: list[str] = []
    if not dest_dir.is_dir():
        return found
    root_resolved = root_dir.resolve()
    dest_resolved = dest_dir.resolve()
    if not dest_resolved.is_relative_to(root_resolved):
        return found
    base_depth = len(dest_resolved.parts)
    for dirpath, dirnames, filenames in os.walk(dest_resolved, followlinks=False):
        current = Path(dirpath)
        depth = len(current.parts) - base_depth
        if "zarr.json" in filenames or ".zgroup" in filenames:
            found.append(current.relative_to(root_resolved).as_posix())
            dirnames[:] = []
            if len(found) >= 20:
                break
            continue
        if depth >= 3:
            dirnames[:] = []
        else:
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
    return found


def _paths_overlap(a: Path, b: Path) -> bool:
    ar = a.resolve(strict=False)
    br = b.resolve(strict=False)
    return ar == br or ar.is_relative_to(br) or br.is_relative_to(ar)


def _receipt_path_for(operation: str, local_abs_path: Path) -> Path:
    """Return the workspace receipt path used by `clowder` for overlap conflict checks."""
    base = local_abs_path if (operation == "pull" or local_abs_path.is_dir()) else local_abs_path.parent
    return base.resolve(strict=False) / ".clowder-state.json"


def _compact_summary(parsed: dict[str, Any]) -> dict[str, Any]:
    """Keep job polling payloads small even if a non-compact CLI summary was returned."""
    out: dict[str, Any] = {}
    for key in (
        "operation",
        "api_version",
        "dataset_id",
        "local_dir",
        "dry_run",
        "ok",
        "counts",
        "total_items",
        "error_count",
        "errors_truncated",
        "metadata_count",
    ):
        if key in parsed:
            out[key] = parsed[key]
    if "warnings" in parsed and isinstance(parsed["warnings"], list):
        out["warnings"] = [redact_output(str(w)) for w in parsed["warnings"][:50]]
    if "errors" in parsed and isinstance(parsed["errors"], list):
        out["errors"] = parsed["errors"][:50]
    elif "items" in parsed and isinstance(parsed["items"], list):
        errs = [
            {"rel_path": i.get("rel_path"), "file_id": i.get("file_id"), "error": i.get("error")}
            for i in parsed["items"]
            if isinstance(i, dict) and i.get("action") == "error"
        ]
        out["total_items"] = len(parsed["items"])
        out["error_count"] = len(errs)
        out["errors"] = errs[:50]
        out["errors_truncated"] = len(errs) > 50
    return out


class JobConflictError(RuntimeError):
    """Raised when concurrency limits or overlapping transfer paths block a new job."""


@dataclass
class TransferJob:
    job_id: str
    operation: str  # "pull" or "push"
    profile: str
    dataset_label: str
    local_rel_path: str
    local_abs_path: Path
    dry_run: bool
    created_at: str
    started_mono: float
    status: str = "running"  # "running", "completed", "failed", "cancelled"
    finished_at: str | None = None
    elapsed_seconds: float = 0.0
    exit_code: int | None = None
    summary: dict[str, Any] | None = None
    error: str | None = None
    stderr_tail: str = ""
    zarr_paths: list[str] = field(default_factory=list)
    _pgid: int | None = field(default=None, repr=False)
    _proc: asyncio.subprocess.Process | None = field(default=None, repr=False)
    _task: asyncio.Task[None] | None = field(default=None, repr=False)
    _cancel_requested: bool = field(default=False, repr=False)

    def to_dict(self) -> dict[str, Any]:
        elapsed = (
            round(time.monotonic() - self.started_mono, 2)
            if self.status == "running"
            else round(self.elapsed_seconds, 2)
        )
        return {
            "job_id": self.job_id,
            "operation": self.operation,
            "profile": self.profile,
            "dataset": self.dataset_label,
            "local_rel_path": self.local_rel_path,
            "dry_run": self.dry_run,
            "status": self.status,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "elapsed_seconds": elapsed,
            "exit_code": self.exit_code,
            "summary": self.summary,
            "error": self.error,
            "stderr_tail": self.stderr_tail,
            "zarr_paths": self.zarr_paths,
        }


class TransferJobManager:
    """In-process registry for async Clowder pull/push subprocess jobs."""

    def __init__(
        self,
        *,
        max_concurrent: int = MAX_CONCURRENT_JOBS,
        max_history: int = MAX_JOB_HISTORY,
        timeout_seconds: float | None = None,
    ) -> None:
        self.max_concurrent = max_concurrent
        self.max_history = max_history
        self.timeout_seconds = (
            _default_timeout_seconds() if timeout_seconds is None else float(timeout_seconds)
        )
        self._jobs: dict[str, TransferJob] = {}
        self._order: list[str] = []
        self._active_pgids: set[int] = set()
        atexit.register(self.cleanup_all)

    def cleanup_all(self) -> None:
        for pgid in list(self._active_pgids):
            with suppress(OSError):
                os.killpg(pgid, signal.SIGTERM)
        self._active_pgids.clear()

    def active_jobs(self) -> list[TransferJob]:
        return [j for j in self._jobs.values() if j.status == "running"]

    def active_count(self) -> int:
        return len(self.active_jobs())

    def list_jobs(self) -> list[dict[str, Any]]:
        return [self._jobs[jid].to_dict() for jid in reversed(self._order) if jid in self._jobs]

    def get_job(self, job_id: str) -> TransferJob | None:
        return self._jobs.get(job_id)

    def _prune_history(self) -> None:
        while len(self._order) > self.max_history:
            for idx, jid in enumerate(self._order):
                job = self._jobs.get(jid)
                if job is None or job.status != "running":
                    self._order.pop(idx)
                    self._jobs.pop(jid, None)
                    break
            else:
                break

    async def start_job(
        self,
        *,
        operation: str,
        profile: str,
        dataset_label: str,
        local_rel_path: str,
        local_abs_path: Path,
        root_dir: Path,
        dry_run: bool,
        argv: list[str],
        cwd: Path,
        env: Mapping[str, str] | None = None,
    ) -> TransferJob:
        running = self.active_jobs()
        if len(running) >= self.max_concurrent:
            raise JobConflictError(
                f"Maximum concurrent Clowder transfers ({self.max_concurrent}) already running."
            )
        if not dry_run:
            my_receipt = _receipt_path_for(operation, local_abs_path)
            for other in running:
                if other.dry_run:
                    continue
                if _paths_overlap(local_abs_path, other.local_abs_path):
                    raise JobConflictError(
                        f"Another transfer ({other.job_id}) is already running on overlapping path "
                        f"{other.local_rel_path!r}."
                    )
                if _receipt_path_for(other.operation, other.local_abs_path) == my_receipt:
                    raise JobConflictError(
                        f"Another transfer ({other.job_id}) is already writing to the same "
                        f"transfer receipt directory as {local_rel_path!r}."
                    )

        job_id = uuid.uuid4().hex[:12]
        job = TransferJob(
            job_id=job_id,
            operation=operation,
            profile=profile,
            dataset_label=dataset_label,
            local_rel_path=local_rel_path,
            local_abs_path=local_abs_path,
            dry_run=dry_run,
            created_at=datetime.now(timezone.utc).isoformat(),
            started_mono=time.monotonic(),
        )
        self._jobs[job_id] = job
        self._order.append(job_id)
        self._prune_history()

        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(cwd),
                env=dict(env) if env is not None else None,
                start_new_session=True,
            )
        except BaseException as exc:
            # Never leave a failed spawn registered as "running" consuming a slot.
            job.status = "failed"
            job.elapsed_seconds = time.monotonic() - job.started_mono
            job.finished_at = datetime.now(timezone.utc).isoformat()
            job.error = redact_output(f"Failed to start clowder CLI: {exc}")
            raise

        job._proc = proc
        job._pgid = proc.pid
        self._active_pgids.add(proc.pid)
        job._task = asyncio.create_task(
            self._supervise(job, proc, local_abs_path=local_abs_path, root_dir=root_dir)
        )
        # If cancel_job arrived while create_subprocess_exec was awaiting, terminate immediately.
        if job._cancel_requested:
            await self._terminate_pgid(proc.pid, proc)
        return job

    async def _supervise(
        self,
        job: TransferJob,
        proc: asyncio.subprocess.Process,
        *,
        local_abs_path: Path,
        root_dir: Path,
    ) -> None:
        pgid = proc.pid
        stdout_task = asyncio.create_task(read_bounded(proc.stdout, MAX_STDOUT_BYTES))
        stderr_task = asyncio.create_task(read_bounded(proc.stderr, MAX_STDERR_BYTES))
        timed_out = False
        stdout_b = b""
        stderr_b = b""
        stdout_truncated = False
        try:
            try:
                await asyncio.wait_for(proc.wait(), timeout=self.timeout_seconds)
            except asyncio.TimeoutError:
                timed_out = True
                await self._terminate_pgid(pgid, proc)
            try:
                stdout_b, stdout_truncated = await asyncio.wait_for(
                    stdout_task, timeout=STREAM_DRAIN_TIMEOUT_SECONDS
                )
            except asyncio.TimeoutError:
                stdout_task.cancel()
                stdout_truncated = True
            try:
                stderr_b, _ = await asyncio.wait_for(
                    stderr_task, timeout=STREAM_DRAIN_TIMEOUT_SECONDS
                )
            except asyncio.TimeoutError:
                stderr_task.cancel()
        except asyncio.CancelledError:
            await self._terminate_pgid(pgid, proc)
            stdout_task.cancel()
            stderr_task.cancel()
            job._cancel_requested = True
        finally:
            self._active_pgids.discard(pgid)
            job._proc = None
            job._pgid = None
            job.elapsed_seconds = time.monotonic() - job.started_mono
            job.finished_at = datetime.now(timezone.utc).isoformat()

        stdout_text = redact_output(stdout_b.decode("utf-8", "replace"))
        stderr_text = redact_output(stderr_b.decode("utf-8", "replace")).strip()
        if stderr_text:
            job.stderr_tail = "\n".join(stderr_text.splitlines()[-10:])[:4000]

        parsed: dict[str, Any] | None = None
        parse_failed = False
        if stdout_text.strip():
            try:
                obj = json.loads(stdout_text)
                if isinstance(obj, dict):
                    parsed = obj
                else:
                    parse_failed = True
            except ValueError:
                parse_failed = True

        job.exit_code = proc.returncode
        if job._cancel_requested:
            job.status = "cancelled"
            job.error = "Transfer cancelled by user."
            return
        if timed_out:
            job.status = "failed"
            job.error = (
                f"Transfer timed out after {self.timeout_seconds:.0f} s. "
                "Re-run the transfer to continue; already-completed files are skipped via local receipts."
            )
            return

        if parsed is not None:
            job.summary = _compact_summary(parsed)
            if isinstance(parsed.get("dataset_id"), str) and parsed["dataset_id"]:
                job.dataset_label = parsed["dataset_id"]

        if stdout_truncated or parse_failed or (proc.returncode == 0 and parsed is None):
            job.status = "failed"
            job.error = (
                "Transfer output was missing, truncated, or malformed JSON; inspect workspace "
                "and re-run to verify completion."
            )
            return

        if proc.returncode == 0 and parsed is not None and parsed.get("ok", True):
            # Pollers stop at "completed", so the detected paths are set first.
            try:
                if job.operation == "pull" and not job.dry_run:
                    job.zarr_paths = await asyncio.to_thread(_detect_zarr_paths, root_dir, local_abs_path)
            finally:
                job.status = "completed"
        else:
            job.status = "failed"
            if parsed and isinstance(parsed.get("error"), str):
                job.error = redact_output(parsed["error"])
            elif job.summary and job.summary.get("errors"):
                first_err = job.summary["errors"][0]
                n_err = job.summary.get("error_count", len(job.summary["errors"]))
                job.error = redact_output(
                    f"{n_err} file(s) failed (first: {first_err.get('rel_path')}: {first_err.get('error')})"
                )
            elif job.stderr_tail:
                job.error = job.stderr_tail
            else:
                job.error = f"clowder {job.operation} failed (exit {proc.returncode})."

    async def _terminate_pgid(self, pgid: int, proc: asyncio.subprocess.Process) -> None:
        with suppress(OSError):
            os.killpg(pgid, signal.SIGTERM)
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        if proc.returncode is None:
            with suppress(OSError):
                os.killpg(pgid, signal.SIGKILL)
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=2.0)

    async def cancel_job(self, job_id: str) -> TransferJob | None:
        job = self._jobs.get(job_id)
        if job is None:
            return None
        if job.status != "running":
            return job
        proc = job._proc
        pgid = job._pgid
        # Do not mislabel a job whose subprocess has already exited before cancel arrived.
        if proc is not None and proc.returncode is not None:
            if job._task is not None:
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(asyncio.shield(job._task), timeout=5.0)
            return job

        job._cancel_requested = True
        if pgid is not None and proc is not None:
            await self._terminate_pgid(pgid, proc)
        if job._task is not None:
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(job._task), timeout=5.0)
        return job
