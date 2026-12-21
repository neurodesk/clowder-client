"""Authenticated Tornado API handlers for the Clowder JupyterLab panel.

Security boundaries:
- Zero SSRF: handlers NEVER accept arbitrary server URLs from the browser.
  Requests reference only a validated saved profile name (or the operator's
  pre-configured environment server when ``"__env__"`` is selected).
- Zero credential exposure: API keys and tokens remain server-side in XDG
  profiles or container env vars; every error/output is redacted and any
  userinfo embedded in an env URL is stripped before returning to the UI.
- Strict workspace confinement: every local pull destination and push source
  path is resolved strictly beneath Jupyter's ``root_dir``, rejecting hidden
  dot-segments, traversal, absolute paths, and symlinks.
- Every endpoint delegates to `/usr/local/bin/clowder` in an async subprocess
  so Tornado's event loop is never blocked.
"""

from __future__ import annotations

import asyncio
import atexit
from contextlib import suppress
import json
import os
from pathlib import Path
import re
import signal
from typing import Any, Mapping
from urllib.parse import urlparse, urlunparse

from jupyter_server.auth.decorator import authorized
from jupyter_server.base.handlers import APIHandler
from jupyter_server.utils import url_path_join
from tornado import web

from .jobs import (
    JobConflictError,
    MAX_STDERR_BYTES,
    MAX_STDOUT_BYTES,
    STREAM_DRAIN_TIMEOUT_SECONDS,
    TransferJobManager,
    read_bounded,
    redact_output,
)

CLOWDER_CLI = "/usr/local/bin/clowder"
MAX_BODY_BYTES = 16 * 1024
_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_RESOURCE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_JOB_ID_RE = re.compile(r"^[0-9a-f]{12}$")

ALLOWED_BROWSE_RESOURCES = {"datasets", "files", "spaces", "collections"}
ALLOWED_ON_EXISTING = {"skip", "overwrite"}
ALLOWED_ON_DUPLICATE = {"fail", "disambiguate"}
ALLOWED_ON_CONFLICT = {"skip", "version", "duplicate"}

_active_short_pgids: set[int] = set()
_job_manager = TransferJobManager()


def _cleanup_short_children() -> None:
    for pgid in list(_active_short_pgids):
        with suppress(OSError):
            os.killpg(pgid, signal.SIGTERM)
    _active_short_pgids.clear()


atexit.register(_cleanup_short_children)


def _http_error(status: int, message: str) -> web.HTTPError:
    """Create an HTTPError safely with single-line HTTP reason and redacted log_message."""
    clean = redact_output(message)
    # HTTP/1.1 status-line reason phrases cannot contain CR/LF; keep single-line and bounded.
    reason = " ".join(clean.splitlines()).strip()[:200] or None
    return web.HTTPError(status, clean, reason=reason)


def _env_server_url() -> str | None:
    return (
        os.environ.get("CLOWDER_URL", "").strip()
        or os.environ.get("SCIDESKTOP_CLOWDER_URL", "").strip()
        or None
    )


def _env_server_version() -> str | None:
    raw = (
        os.environ.get("CLOWDER_VERSION", "").strip()
        or os.environ.get("SCIDESKTOP_CLOWDER_VERSION", "").strip()
        or ""
    ).lower()
    if raw in ("1", "v1"):
        return "1"
    if raw in ("2", "v2"):
        return "2"
    return None


def _sanitize_display_url(raw_url: str | None) -> str | None:
    """Strip any embedded userinfo (username/password) before returning a URL to the browser."""
    if not raw_url:
        return None
    parsed = urlparse(raw_url)
    if not parsed.scheme or not parsed.hostname:
        return None
    host = parsed.hostname
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{parsed.port}" if parsed.port is not None else host
    return urlunparse((parsed.scheme, netloc, parsed.path, "", "", ""))


def _resolve_target_args(raw_profile: Any) -> tuple[str, list[str], dict[str, str] | None]:
    """Convert browser profile selection into safe CLI flags + optional child env.

    Returns ``(display_profile_label, cli_flags, child_env_or_none)``.
    Never accepts any URL supplied by the browser.
    """
    if raw_profile == "__env__":
        env_url = _env_server_url()
        if not env_url:
            raise _http_error(400, "No environment Clowder server is configured.")
        # Clear CLOWDER_PROFILE in the child environment so it cannot conflict with
        # explicit --url, and pass the operator's version if configured.
        child_env = dict(os.environ)
        child_env.pop("CLOWDER_PROFILE", None)
        flags = [f"--url={env_url}"]
        env_ver = _env_server_version()
        if env_ver:
            flags.append(f"--api-version={env_ver}")
        return "env", flags, child_env
    if raw_profile is None or raw_profile == "":
        return "default", [], None
    if not isinstance(raw_profile, str) or not _PROFILE_NAME_RE.match(raw_profile):
        raise _http_error(400, f"Invalid profile name: {raw_profile!r}")
    return raw_profile, [f"--profile={raw_profile}"], None


def _validate_id(value: Any, label: str, *, required: bool = True) -> str | None:
    if value is None or value == "":
        if required:
            raise _http_error(400, f"Missing required {label}")
        return None
    if not isinstance(value, str):
        raise _http_error(400, f"Invalid {label}: expected string")
    cleaned = value.strip()
    if not cleaned or not _RESOURCE_ID_RE.match(cleaned):
        raise _http_error(400, f"Invalid {label}: {value!r}")
    return cleaned


def _validate_rel_folder(value: Any, label: str) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise _http_error(400, f"Invalid {label}: expected string")
    if "\x00" in value or "\\" in value or value.startswith("/"):
        raise _http_error(400, f"Unsafe {label}: {value!r}")
    parts = [p.strip() for p in value.strip("/").split("/") if p.strip()]
    if not parts or any(p in (".", "..") for p in parts):
        raise _http_error(400, f"Unsafe {label}: {value!r}")
    return "/".join(parts)


def _resolve_workspace_path(
    raw_rel: Any,
    root_dir: Path,
    *,
    label: str,
    must_exist: bool = False,
    allow_root: bool = False,
) -> tuple[Path, str]:
    """Resolve a browser-supplied relative path strictly beneath ``root_dir``.

    Rejects absolute paths, ``..``, hidden dot-segments (matching Jupyter's
    ``allow_hidden=False`` so ``.config``/``.ssh``/``.clowder-state.json`` cannot
    be pushed or overwritten), and symlinks.
    """
    if not isinstance(raw_rel, str):
        raise _http_error(400, f"Missing or invalid {label}")
    if "\x00" in raw_rel or "\\" in raw_rel:
        raise _http_error(400, f"Unsafe {label}: {raw_rel!r}")
    stripped = raw_rel.strip()
    if stripped.startswith("/"):
        raise _http_error(400, f"{label} must be relative to the workspace root")

    root_resolved = root_dir.expanduser().resolve()
    if not stripped or stripped == ".":
        if not allow_root:
            raise _http_error(400, f"{label} must specify a path inside the workspace")
        return root_resolved, ""

    parts = [p for p in stripped.split("/") if p != ""]
    if not parts:
        raise _http_error(400, f"Unsafe {label}: {raw_rel!r}")
    for part in parts:
        if part in (".", "..") or part.startswith("."):
            raise _http_error(400, f"Unsafe or hidden path segment in {label}: {raw_rel!r}")

    cursor = root_resolved
    for part in parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise _http_error(400, f"Refusing symlink in {label}: {raw_rel!r}")

    candidate = cursor.resolve(strict=False)
    if not candidate.is_relative_to(root_resolved):
        raise _http_error(400, f"{label} escapes workspace root")
    if candidate == root_resolved and not allow_root:
        raise _http_error(400, f"{label} must not be the workspace root itself")
    if must_exist and not candidate.exists():
        raise _http_error(400, f"{label} does not exist: {raw_rel!r}")
    rel_posix = candidate.relative_to(root_resolved).as_posix()
    return candidate, "" if rel_posix == "." else rel_posix


async def _terminate_pgid(pgid: int, proc: asyncio.subprocess.Process) -> None:
    with suppress(OSError):
        os.killpg(pgid, signal.SIGTERM)
    with suppress(asyncio.TimeoutError):
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    if proc.returncode is None:
        with suppress(OSError):
            os.killpg(pgid, signal.SIGKILL)
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=1.0)


async def _run_short_cli(
    argv: list[str],
    *,
    timeout: float = 45.0,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[int, str, str]:
    """Run a short read-only `clowder` CLI invocation in its own process group."""
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(cwd) if cwd is not None else None,
        env=dict(env) if env is not None else None,
        start_new_session=True,
    )
    pgid = proc.pid
    _active_short_pgids.add(pgid)
    stdout_task = asyncio.create_task(read_bounded(proc.stdout, MAX_STDOUT_BYTES))
    stderr_task = asyncio.create_task(read_bounded(proc.stderr, MAX_STDERR_BYTES))
    try:
        try:
            await asyncio.wait_for(proc.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            await _terminate_pgid(pgid, proc)
            stdout_task.cancel()
            stderr_task.cancel()
            return 124, "", f"clowder command timed out after {timeout:.0f} s"
        except asyncio.CancelledError:
            await _terminate_pgid(pgid, proc)
            stdout_task.cancel()
            stderr_task.cancel()
            raise

        try:
            out_b, _ = await asyncio.wait_for(stdout_task, timeout=STREAM_DRAIN_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            stdout_task.cancel()
            out_b = b""
        try:
            err_b, _ = await asyncio.wait_for(stderr_task, timeout=STREAM_DRAIN_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            stderr_task.cancel()
            err_b = b""
        return (
            proc.returncode or 0,
            redact_output(out_b.decode("utf-8", "replace")),
            redact_output(err_b.decode("utf-8", "replace")),
        )
    finally:
        _active_short_pgids.discard(pgid)


def _parse_cli_json(rc: int, out: str, err: str, *, context: str) -> dict[str, Any]:
    parsed: dict[str, Any] | None = None
    if out.strip():
        with suppress(ValueError):
            obj = json.loads(out)
            if isinstance(obj, dict):
                parsed = obj
    if rc == 0 and parsed is not None:
        return parsed
    if parsed is not None and isinstance(parsed.get("error"), str):
        err_type = str(parsed.get("error_type") or "")
        status = 401 if err_type == "AuthError" else (400 if err_type in ("ConfigError", "PathSafetyError") else 502)
        raise _http_error(status, parsed["error"])
    tail = "\n".join(err.strip().splitlines()[-6:])[:2000] if err.strip() else ""
    raise _http_error(502, tail or f"{context} failed (exit {rc})")


class _BaseClowderHandler(APIHandler):
    def set_default_headers(self) -> None:
        super().set_default_headers()
        self.set_header("Cache-Control", "no-store")

    def _root_dir(self) -> Path:
        root = getattr(self.contents_manager, "root_dir", None) or self.settings.get("server_root_dir")
        return Path(root or Path.home()).expanduser().resolve()

    def _cli_path(self) -> str:
        return str(self.settings.get("clowder_cli_path") or CLOWDER_CLI)

    def _job_manager(self) -> TransferJobManager:
        mgr = self.settings.get("clowder_job_manager")
        if isinstance(mgr, TransferJobManager):
            return mgr
        return _job_manager

    def _require_same_origin(self) -> None:
        """Refuse cross-origin or originless cookie-authenticated POSTs."""
        if self.token_authenticated:
            return
        origin = self.request.headers.get("Origin")
        if not origin:
            raise _http_error(403, "Missing Origin header on cookie-authenticated POST")
        parsed = urlparse(origin)
        host = (self.request.host or "").lower()
        if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.netloc.lower() != host:
            raise _http_error(403, "Cross-origin POST request rejected")

    def _read_json_body(self, allowed_keys: set[str]) -> dict[str, Any]:
        raw = self.request.body or b""
        if len(raw) > MAX_BODY_BYTES:
            raise _http_error(413, "Request body too large")
        if not raw.strip():
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise _http_error(400, f"Invalid JSON body: {exc}") from None
        if not isinstance(data, dict):
            raise _http_error(400, "JSON body must be an object")
        unknown = set(data) - allowed_keys
        if unknown:
            raise _http_error(400, f"Unknown field(s): {', '.join(sorted(unknown))}")
        return data


class ProfilesHandler(_BaseClowderHandler):
    """List saved Clowder profiles (no secrets) and operator env fallback status."""

    auth_resource = "status"

    @web.authenticated
    @authorized("read", "status")
    async def get(self) -> None:
        rc, out, err = await _run_short_cli([self._cli_path(), "profile", "list", "--json"], timeout=20.0)
        data = _parse_cli_json(rc, out, err, context="clowder profile list")
        env_url = _sanitize_display_url(_env_server_url())
        env_version = _env_server_version()
        self.finish(json.dumps({
            "default": data.get("default"),
            "profiles": data.get("profiles") or [],
            "env_server": {
                "configured": bool(env_url),
                "url": env_url,
                "api_version": env_version,
                "has_api_key": bool(os.environ.get("CLOWDER_API_KEY", "").strip()),
                "has_token": bool(os.environ.get("CLOWDER_TOKEN", "").strip()),
            },
            "workspace_root": str(self._root_dir()),
        }))


class CheckHandler(_BaseClowderHandler):
    """Read-only server connectivity and API version check for a saved profile or env server."""

    auth_resource = "status"

    @web.authenticated
    @authorized("read", "status")
    async def post(self) -> None:
        self._require_same_origin()
        body = self._read_json_body({"profile"})
        _, target_flags, child_env = _resolve_target_args(body.get("profile"))
        argv = [self._cli_path(), "check", "--json", *target_flags]
        rc, out, err = await _run_short_cli(argv, timeout=30.0, env=child_env)
        payload = _parse_cli_json(rc, out, err, context="clowder check")
        self.finish(json.dumps(payload))


class BrowseHandler(_BaseClowderHandler):
    """Browse Clowder datasets, files, or (v1-only) spaces/collections for an approved profile."""

    auth_resource = "status"

    @web.authenticated
    @authorized("read", "status")
    async def get(self) -> None:
        resource = self.get_query_argument("resource", "datasets").strip()
        if resource not in ALLOWED_BROWSE_RESOURCES:
            raise _http_error(400, f"Unsupported resource: {resource!r}")

        _, target_flags, child_env = _resolve_target_args(self.get_query_argument("profile", None))
        dataset_id = _validate_id(
            self.get_query_argument("dataset_id", None),
            "dataset_id",
            required=(resource == "files"),
        )
        space_id = _validate_id(self.get_query_argument("space_id", None), "space_id", required=False)
        collection_id = _validate_id(
            self.get_query_argument("collection_id", None), "collection_id", required=False
        )

        raw_limit = self.get_query_argument("limit", "100")
        try:
            limit = int(raw_limit)
        except ValueError:
            raise _http_error(400, "'limit' must be an integer") from None
        if limit < 1 or limit > 500:
            raise _http_error(400, "'limit' must be between 1 and 500")

        argv = [self._cli_path(), "ls", resource]
        if resource == "files":
            assert dataset_id is not None
            argv.append(dataset_id)
        if space_id:
            argv.append(f"--space={space_id}")
        if collection_id:
            argv.append(f"--collection={collection_id}")
        argv.extend([f"--limit={limit}", *target_flags, "--json"])

        rc, out, err = await _run_short_cli(argv, timeout=45.0, env=child_env)
        payload = _parse_cli_json(rc, out, err, context=f"clowder ls {resource}")
        self.finish(json.dumps(payload))


class PullHandler(_BaseClowderHandler):
    """Start an asynchronous `clowder pull` transfer job confined to Jupyter's root_dir."""

    auth_resource = "contents"

    @web.authenticated
    @authorized("write", "contents")
    async def post(self) -> None:
        self._require_same_origin()
        body = self._read_json_body({
            "profile",
            "dataset_id",
            "dest",
            "file_id",
            "folder",
            "on_existing",
            "on_duplicate",
            "metadata",
            "extract_zarr",
            "workers",
            "dry_run",
        })

        profile_label, target_flags, child_env = _resolve_target_args(body.get("profile"))
        dataset_id = _validate_id(body.get("dataset_id"), "dataset_id", required=True)
        assert dataset_id is not None
        file_id = _validate_id(body.get("file_id"), "file_id", required=False)
        folder = _validate_rel_folder(body.get("folder"), "folder")

        dest_raw = body.get("dest")
        if dest_raw is None or (isinstance(dest_raw, str) and not dest_raw.strip()):
            dest_raw = dataset_id
        root_dir = self._root_dir()
        dest_abs, dest_rel = _resolve_workspace_path(dest_raw, root_dir, label="dest", allow_root=False)

        on_existing = body.get("on_existing", "skip")
        if not isinstance(on_existing, str) or on_existing not in ALLOWED_ON_EXISTING:
            raise _http_error(400, f"Invalid on_existing: {on_existing!r}")
        on_duplicate = body.get("on_duplicate", "fail")
        if not isinstance(on_duplicate, str) or on_duplicate not in ALLOWED_ON_DUPLICATE:
            raise _http_error(400, f"Invalid on_duplicate: {on_duplicate!r}")

        for flag_name in ("metadata", "extract_zarr", "dry_run"):
            val = body.get(flag_name, False)
            if not isinstance(val, bool):
                raise _http_error(400, f"'{flag_name}' must be a boolean")

        workers = body.get("workers", 4)
        if not isinstance(workers, int) or isinstance(workers, bool) or not (1 <= workers <= 8):
            raise _http_error(400, "'workers' must be an integer between 1 and 8")

        argv = [
            self._cli_path(),
            "pull",
            dataset_id,
            str(dest_abs),
            f"--on-existing={on_existing}",
            f"--on-duplicate={on_duplicate}",
            f"--workers={workers}",
            *target_flags,
        ]
        if file_id:
            argv.append(f"--file={file_id}")
        if folder:
            argv.append(f"--folder={folder}")
        if body.get("metadata"):
            argv.append("--metadata")
        if body.get("extract_zarr"):
            argv.append("--extract-zarr")
        if body.get("dry_run"):
            argv.append("--dry-run")
        argv.append("--compact-json")

        try:
            job = await self._job_manager().start_job(
                operation="pull",
                profile=profile_label,
                dataset_label=dataset_id,
                local_rel_path=dest_rel,
                local_abs_path=dest_abs,
                root_dir=root_dir,
                dry_run=bool(body.get("dry_run", False)),
                argv=argv,
                cwd=root_dir,
                env=child_env,
            )
        except JobConflictError as exc:
            raise _http_error(409, str(exc)) from None

        self.set_status(202)
        self.finish(json.dumps({"job": job.to_dict()}))


class PushHandler(_BaseClowderHandler):
    """Start an asynchronous `clowder push` transfer job from a root_dir-confined source."""

    auth_resource = "contents"

    @web.authenticated
    @authorized("write", "contents")
    async def post(self) -> None:
        self._require_same_origin()
        body = self._read_json_body({
            "profile",
            "source",
            "dataset_id",
            "create_dataset",
            "description",
            "space_id",
            "collection_id",
            "license_id",
            "remote_folder",
            "on_conflict",
            "no_extract",
            "archive_zarr",
            "workers",
            "dry_run",
        })

        profile_label, target_flags, child_env = _resolve_target_args(body.get("profile"))
        root_dir = self._root_dir()
        src_abs, src_rel = _resolve_workspace_path(
            body.get("source"), root_dir, label="source", must_exist=True, allow_root=False
        )

        dataset_id = _validate_id(body.get("dataset_id"), "dataset_id", required=False)
        create_name = body.get("create_dataset")
        if create_name is not None:
            if not isinstance(create_name, str) or not create_name.strip() or len(create_name.strip()) > 256:
                raise _http_error(400, "'create_dataset' must be a non-empty string (<= 256 chars)")
            create_name = create_name.strip()
        if bool(dataset_id) == bool(create_name):
            raise _http_error(400, "Specify exactly one of 'dataset_id' or 'create_dataset'")

        description = body.get("description", "")
        if not isinstance(description, str) or len(description) > 4096:
            raise _http_error(400, "'description' must be a string (<= 4096 chars)")

        space_id = _validate_id(body.get("space_id"), "space_id", required=False)
        collection_id = _validate_id(body.get("collection_id"), "collection_id", required=False)
        license_id = body.get("license_id")
        if license_id is not None:
            if not isinstance(license_id, str) or not license_id.strip() or len(license_id.strip()) > 128:
                raise _http_error(400, "'license_id' must be a non-empty string (<= 128 chars)")
            license_id = license_id.strip()

        remote_folder = _validate_rel_folder(body.get("remote_folder"), "remote_folder")
        on_conflict = body.get("on_conflict", "skip")
        if not isinstance(on_conflict, str) or on_conflict not in ALLOWED_ON_CONFLICT:
            raise _http_error(400, f"Invalid on_conflict: {on_conflict!r}")

        for flag_name in ("no_extract", "archive_zarr", "dry_run"):
            val = body.get(flag_name, False)
            if not isinstance(val, bool):
                raise _http_error(400, f"'{flag_name}' must be a boolean")

        workers = body.get("workers", 2)
        if not isinstance(workers, int) or isinstance(workers, bool) or not (1 <= workers <= 4):
            raise _http_error(400, "'workers' must be an integer between 1 and 4")

        argv = [
            self._cli_path(),
            "push",
            str(src_abs),
            f"--on-conflict={on_conflict}",
            f"--workers={workers}",
            *target_flags,
        ]
        if dataset_id:
            argv.append(f"--dataset={dataset_id}")
        else:
            assert create_name is not None
            argv.append(f"--create-dataset={create_name}")
            if description:
                argv.append(f"--description={description}")
            if space_id:
                argv.append(f"--space={space_id}")
            if collection_id:
                argv.append(f"--collection={collection_id}")
            if license_id:
                argv.append(f"--license-id={license_id}")
        if remote_folder:
            argv.append(f"--remote-folder={remote_folder}")
        if body.get("no_extract"):
            argv.append("--no-extract")
        if body.get("archive_zarr"):
            argv.append("--archive-zarr")
        if body.get("dry_run"):
            argv.append("--dry-run")
        argv.append("--compact-json")

        try:
            job = await self._job_manager().start_job(
                operation="push",
                profile=profile_label,
                dataset_label=dataset_id or f"new:{create_name}",
                local_rel_path=src_rel,
                local_abs_path=src_abs,
                root_dir=root_dir,
                dry_run=bool(body.get("dry_run", False)),
                argv=argv,
                cwd=root_dir,
                env=child_env,
            )
        except JobConflictError as exc:
            raise _http_error(409, str(exc)) from None

        self.set_status(202)
        self.finish(json.dumps({"job": job.to_dict()}))


class JobsListHandler(_BaseClowderHandler):
    """List recent and active Clowder transfer jobs."""

    auth_resource = "status"

    @web.authenticated
    @authorized("read", "status")
    async def get(self) -> None:
        self.finish(json.dumps({"jobs": self._job_manager().list_jobs()}))


class JobDetailHandler(_BaseClowderHandler):
    """Poll status and summary of a single transfer job."""

    auth_resource = "status"

    @web.authenticated
    @authorized("read", "status")
    async def get(self, job_id: str) -> None:
        if not _JOB_ID_RE.match(job_id):
            raise _http_error(400, "Invalid job_id")
        job = self._job_manager().get_job(job_id)
        if job is None:
            raise _http_error(404, f"Unknown job: {job_id}")
        self.finish(json.dumps({"job": job.to_dict()}))


class JobCancelHandler(_BaseClowderHandler):
    """Cancel an active transfer job by signalling its process group."""

    auth_resource = "contents"

    @web.authenticated
    @authorized("write", "contents")
    async def post(self, job_id: str) -> None:
        self._require_same_origin()
        self._read_json_body(set())
        if not _JOB_ID_RE.match(job_id):
            raise _http_error(400, "Invalid job_id")
        job = await self._job_manager().cancel_job(job_id)
        if job is None:
            raise _http_error(404, f"Unknown job: {job_id}")
        self.finish(json.dumps({"job": job.to_dict()}))


def setup_handlers(server_app: Any) -> None:
    web_app = server_app.web_app
    base_url = re.escape(web_app.settings["base_url"])
    handlers = [
        (url_path_join(base_url, "clowder/api/profiles"), ProfilesHandler),
        (url_path_join(base_url, "clowder/api/check"), CheckHandler),
        (url_path_join(base_url, "clowder/api/browse"), BrowseHandler),
        (url_path_join(base_url, "clowder/api/pull"), PullHandler),
        (url_path_join(base_url, "clowder/api/push"), PushHandler),
        (url_path_join(base_url, "clowder/api/jobs"), JobsListHandler),
        (url_path_join(base_url, r"clowder/api/jobs/([^/]+)"), JobDetailHandler),
        (url_path_join(base_url, r"clowder/api/jobs/([^/]+)/cancel"), JobCancelHandler),
    ]
    web_app.add_handlers(".*$", handlers)
