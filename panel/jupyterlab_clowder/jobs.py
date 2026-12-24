"""Runs the `clowder` CLI for the panel: short commands, and background pull/push transfers.

Every command gets its own process group (`start_new_session=True`), so multi-GB
I/O stays off Tornado's event loop and a cancel, timeout or server exit reaches
the whole group. Captured output is bounded and redacted.
"""

from __future__ import annotations

import asyncio
import atexit
from contextlib import suppress
from dataclasses import dataclass, field, fields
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
# What a job reports of the CLI's --compact-json summary.
SUMMARY_KEYS = (
    "operation api_version dataset_id local_dir dry_run ok counts total_items "
    "error_count errors errors_truncated metadata_count warnings"
).split()

_SECRET_RES = (
    re.compile(r"([?&]key=)([^&\s'\"]+)", re.IGNORECASE),
    re.compile(r"((?:X-API-Key|Authorization)\s*[:=]\s*(?:Bearer\s+)?)([^\s'\",;]+)", re.IGNORECASE),
    re.compile(r"\b(Bearer\s+)([^\s'\",;]+)", re.IGNORECASE),
)
_active_pgids: set[int] = set()


@atexit.register
def _terminate_active() -> None:
    for pgid in _active_pgids:
        with suppress(OSError):
            os.killpg(pgid, signal.SIGTERM)


def _default_timeout_seconds() -> float:
    try:
        seconds = float(os.environ.get("SCIDESKTOP_CLOWDER_JOB_TIMEOUT_SECONDS", ""))
    except ValueError:
        return DEFAULT_TRANSFER_TIMEOUT_SECONDS
    return seconds if seconds >= 60.0 else DEFAULT_TRANSFER_TIMEOUT_SECONDS


def redact_output(text: str) -> str:
    """Strip common credential patterns from any subprocess output before returning to UI."""
    for pattern in _SECRET_RES:
        text = pattern.sub(r"\1[REDACTED]", text)
    for var in ("CLOWDER_API_KEY", "CLOWDER_TOKEN"):
        secret = os.environ.get(var, "").strip()
        if len(secret) >= 3:
            text = text.replace(secret, "[REDACTED]")
    return text


# Processes ----------------------------------------------------------------


@dataclass
class CliResult:
    exit_code: int
    stdout: str
    stderr: str
    payload: dict[str, Any] | None  # stdout as a JSON object, if it is one and is complete
    timed_out: bool


async def spawn_cli(
    argv: list[str], *, cwd: Path | None = None, env: Mapping[str, str] | None = None
) -> asyncio.subprocess.Process:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        env=env,
        start_new_session=True,
    )
    _active_pgids.add(proc.pid)
    return proc


async def terminate(proc: asyncio.subprocess.Process) -> None:
    """Stop the process group of a command that is still running."""
    for sig, timeout in ((signal.SIGTERM, 3.0), (signal.SIGKILL, 2.0)):
        if proc.returncode is not None:
            return
        with suppress(OSError):
            os.killpg(proc.pid, sig)
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout)


async def _read_bounded(stream: asyncio.StreamReader, limit: int) -> tuple[str, bool]:
    """Drain a stream, keeping at most ``limit`` bytes; returns ``(text, complete)``."""
    kept = bytearray()
    complete = True
    while chunk := await stream.read(16384):
        room = limit - len(kept)
        kept += chunk[:room]
        complete = complete and len(chunk) <= room
    return redact_output(kept.decode("utf-8", "replace")), complete


async def collect_cli(proc: asyncio.subprocess.Process, timeout: float) -> CliResult:
    """Wait for a command to end, stopping it on timeout or when this task is cancelled."""
    readers = [
        asyncio.create_task(_read_bounded(proc.stdout, MAX_STDOUT_BYTES)),
        asyncio.create_task(_read_bounded(proc.stderr, MAX_STDERR_BYTES)),
    ]
    timed_out = False
    try:
        await asyncio.wait_for(proc.wait(), timeout)
        await asyncio.wait(readers, timeout=STREAM_DRAIN_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        timed_out = True
    finally:
        await terminate(proc)
        _active_pgids.discard(proc.pid)
    if timed_out:
        await asyncio.wait(readers, timeout=STREAM_DRAIN_TIMEOUT_SECONDS)
    outputs = [reader.result() if reader.done() else ("", False) for reader in readers]
    for reader in readers:
        reader.cancel()
    (stdout, complete), (stderr, _) = outputs
    payload = None
    if complete:
        with suppress(ValueError):
            payload = json.loads(stdout)
    return CliResult(
        exit_code=proc.returncode or 0,
        stdout=stdout,
        stderr=stderr.strip(),
        payload=payload if isinstance(payload, dict) else None,
        timed_out=timed_out,
    )


# Transfers ----------------------------------------------------------------


def _detect_zarr_paths(root_dir: Path, dest_dir: Path) -> list[str]:
    """Return workspace-relative POSIX paths of extracted OME-Zarr stores inside ``dest_dir``."""
    found: list[str] = []
    root, dest = root_dir.resolve(), dest_dir.resolve()
    if not dest.is_relative_to(root):
        return found
    for dirpath, dirnames, filenames in os.walk(dest, followlinks=False):
        current = Path(dirpath)
        if "zarr.json" in filenames or ".zgroup" in filenames:
            found.append(current.relative_to(root).as_posix())
            dirnames.clear()
            if len(found) >= 20:
                break
        elif len(current.relative_to(dest).parts) >= 3:
            dirnames.clear()
        else:
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
    return found


class JobConflictError(RuntimeError):
    """Raised when concurrency limits or overlapping transfer paths block a new job."""


@dataclass
class TransferJob:
    job_id: str
    operation: str  # "pull" or "push"
    profile: str
    dataset: str
    local_rel_path: str
    dry_run: bool
    status: str = "running"  # "running", "completed", "failed", "cancelled"
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    finished_at: str | None = None
    elapsed_seconds: float = 0.0
    exit_code: int | None = None
    summary: dict[str, Any] | None = None
    error: str | None = None
    stderr_tail: str = ""
    zarr_paths: list[str] = field(default_factory=list)
    _path: Path = field(default_factory=Path)
    _started: float = field(default_factory=time.monotonic)
    _proc: asyncio.subprocess.Process | None = None
    _task: asyncio.Task[None] | None = None
    _cancelled: bool = False

    def to_dict(self) -> dict[str, Any]:
        if self.status == "running":
            self.elapsed_seconds = round(time.monotonic() - self._started, 2)
        return {f.name: getattr(self, f.name) for f in fields(self) if not f.name.startswith("_")}

    def conflicts_with(self, operation: str, path: Path) -> bool:
        """Whether a transfer would touch the same files, or write the same receipt."""
        mine, other = self._path, path.resolve()
        return (
            mine.is_relative_to(other)
            or other.is_relative_to(mine)
            or _receipt_dir(self.operation, mine) == _receipt_dir(operation, other)
        )


def _receipt_dir(operation: str, path: Path) -> Path:
    """The folder `clowder` keeps its transfer receipt in."""
    return path if operation == "pull" or path.is_dir() else path.parent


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
        self.timeout_seconds = timeout_seconds or _default_timeout_seconds()
        self._jobs: dict[str, TransferJob] = {}  # oldest first
        self._starting = asyncio.Lock()

    def _running(self) -> list[TransferJob]:
        return [j for j in self._jobs.values() if j.status == "running"]

    def active_count(self) -> int:
        return len(self._running())

    def list_jobs(self) -> list[dict[str, Any]]:
        return [job.to_dict() for job in reversed(self._jobs.values())]

    def get_job(self, job_id: str) -> TransferJob | None:
        return self._jobs.get(job_id)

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
        # Held until the job is registered, so two requests can't both pass the checks.
        async with self._starting:
            running = self._running()
            if len(running) >= self.max_concurrent:
                raise JobConflictError(
                    f"Maximum concurrent Clowder transfers ({self.max_concurrent}) already running."
                )
            for other in running:
                if not dry_run and not other.dry_run and other.conflicts_with(operation, local_abs_path):
                    raise JobConflictError(
                        f"Another transfer ({other.job_id}) is already running on overlapping path "
                        f"{other.local_rel_path!r}."
                    )
            job = TransferJob(
                job_id=uuid.uuid4().hex[:12],
                operation=operation,
                profile=profile,
                dataset=dataset_label,
                local_rel_path=local_rel_path,
                dry_run=dry_run,
                _path=local_abs_path.resolve(),
                _proc=await spawn_cli(argv, cwd=cwd, env=env),
            )
            finished = [j.job_id for j in self._jobs.values() if j.status != "running"]
            for job_id in finished[: max(0, len(self._jobs) + 1 - self.max_history)]:
                del self._jobs[job_id]
            self._jobs[job.job_id] = job
            job._task = asyncio.create_task(self._supervise(job, root_dir))
        return job

    async def _supervise(self, job: TransferJob, root_dir: Path) -> None:
        status = "failed"
        try:
            result = await collect_cli(job._proc, self.timeout_seconds)
            job.exit_code = job._proc.returncode
            job.stderr_tail = "\n".join(result.stderr.splitlines()[-10:])[:4000]
            if result.payload is not None:
                job.summary = {k: result.payload[k] for k in SUMMARY_KEYS if k in result.payload}
                job.dataset = result.payload.get("dataset_id") or job.dataset
            job.error = self._failure(job, result)
            if job.error is None:
                if job.operation == "pull" and not job.dry_run:
                    job.zarr_paths = await asyncio.to_thread(_detect_zarr_paths, root_dir, job._path)
                status = "completed"
        finally:
            # Pollers stop once the job isn't "running", so everything else is set first.
            job.elapsed_seconds = round(time.monotonic() - job._started, 2)
            job.finished_at = datetime.now(timezone.utc).isoformat()
            job.status = "cancelled" if job._cancelled else status

    def _failure(self, job: TransferJob, result: CliResult) -> str | None:
        """Why the transfer did not succeed, or None."""
        if job._cancelled:
            return "Transfer cancelled by user."
        if result.timed_out:
            return (
                f"Transfer timed out after {self.timeout_seconds:.0f} s. "
                "Re-run the transfer to continue; already-completed files are skipped via local receipts."
            )
        payload = result.payload
        if payload is None and (result.stdout.strip() or result.exit_code == 0):
            return (
                "Transfer output was missing, truncated, or malformed JSON; inspect workspace "
                "and re-run to verify completion."
            )
        if payload and result.exit_code == 0 and payload.get("ok", True):
            return None
        if payload and payload.get("error"):
            return str(payload["error"])
        if payload and payload.get("errors"):
            first = payload["errors"][0]
            count = payload.get("error_count", len(payload["errors"]))
            return f"{count} file(s) failed (first: {first.get('rel_path')}: {first.get('error')})"
        return job.stderr_tail or f"clowder {job.operation} failed (exit {result.exit_code})."

    async def cancel_job(self, job_id: str) -> TransferJob | None:
        job = self._jobs.get(job_id)
        if job is not None and job.status == "running":
            # A command that ended before the cancel arrived keeps its own result.
            if job._proc.returncode is None:
                job._cancelled = True
                await terminate(job._proc)
            await asyncio.wait({job._task}, timeout=5.0)
        return job
