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
- Every endpoint delegates to the `clowder` command in an async subprocess
  so Tornado's event loop is never blocked.
"""

from __future__ import annotations

from functools import partial
import json
import os
from pathlib import Path
import re
import shlex
from typing import Any, Callable, Mapping
from urllib.parse import urlparse

from jupyter_server.auth.decorator import authorized
from jupyter_server.base.handlers import APIHandler
from jupyter_server.utils import url_path_join
from tornado import web

from .jobs import JobConflictError, TransferJobManager, collect_cli, redact_output, spawn_cli

# The command to run, with any arguments, such as a container's launch command.
CLOWDER_COMMAND = shlex.split(os.environ.get("CLOWDER_COMMAND", "")) or ["clowder"]
MAX_BODY_BYTES = 16 * 1024
_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_RESOURCE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_JOB_ID_RE = r"([0-9a-f]{12})"

_job_manager = TransferJobManager()


def _http_error(status: int, message: str) -> web.HTTPError:
    """Create an HTTPError safely with single-line HTTP reason and redacted log_message."""
    clean = redact_output(message)
    # HTTP/1.1 status-line reason phrases cannot contain CR/LF; keep single-line and bounded.
    reason = " ".join(clean.splitlines()).strip()[:200] or None
    return web.HTTPError(status, clean, reason=reason)


def _env_server(suffix: str) -> str | None:
    """The user's CLOWDER_* setting, or the operator's SCIDESKTOP_CLOWDER_* one."""
    names = (f"CLOWDER_{suffix}", f"SCIDESKTOP_CLOWDER_{suffix}")
    return next((value for name in names if (value := os.environ.get(name, "").strip())), None)


def _env_server_version() -> str | None:
    version = (_env_server("VERSION") or "").lower().removeprefix("v")
    return version if version in ("1", "2") else None


def _sanitize_display_url(raw_url: str | None) -> str | None:
    """Strip any embedded userinfo (username/password) before returning a URL to the browser."""
    parsed = urlparse(raw_url or "")
    if not parsed.scheme or not parsed.hostname:
        return None
    return f"{parsed.scheme}://{parsed.netloc.rpartition('@')[2]}{parsed.path}"


def _resolve_target_args(raw_profile: Any) -> tuple[str, list[str], dict[str, str] | None]:
    """Convert browser profile selection into safe CLI flags + optional child env.

    Returns ``(display_profile_label, cli_flags, child_env_or_none)``.
    Never accepts any URL supplied by the browser.
    """
    if raw_profile == "__env__":
        env_url = _env_server("URL")
        if not env_url:
            raise _http_error(400, "No environment Clowder server is configured.")
        version = _env_server_version()
        # CLOWDER_PROFILE would conflict with the explicit --url.
        child_env = {k: v for k, v in os.environ.items() if k != "CLOWDER_PROFILE"}
        return "env", [f"--url={env_url}", *([f"--api-version={version}"] if version else [])], child_env
    if raw_profile in (None, ""):
        return "default", [], None
    if not isinstance(raw_profile, str) or not _PROFILE_NAME_RE.match(raw_profile):
        raise _http_error(400, f"Invalid profile name: {raw_profile!r}")
    return raw_profile, [f"--profile={raw_profile}"], None


# Request fields: each parser takes (value, field name) and returns the checked value.


def _text(value: Any, label: str, *, max_length: int) -> str:
    if not isinstance(value, str) or len(value.strip()) > max_length:
        raise _http_error(400, f"'{label}' must be a string (<= {max_length} chars)")
    return value.strip()


def _id(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _RESOURCE_ID_RE.match(value.strip()):
        raise _http_error(400, f"Invalid {label}: {value!r}")
    return value.strip()


def _folder(value: Any, label: str) -> str:
    parts = [p.strip() for p in value.split("/") if p.strip()] if isinstance(value, str) else []
    if not parts or "\x00" in value or "\\" in value or value.startswith("/") or {".", ".."} & set(parts):
        raise _http_error(400, f"Unsafe {label}: {value!r}")
    return "/".join(parts)


def _choice(*allowed: str) -> Callable[[Any, str], str]:
    def parse(value: Any, label: str) -> str:
        if not isinstance(value, str) or value not in allowed:
            raise _http_error(400, f"Invalid {label}: {value!r}")
        return value

    return parse


def _flag(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise _http_error(400, f"'{label}' must be a boolean")
    return value


def _count(maximum: int) -> Callable[[Any, str], int]:
    def parse(value: Any, label: str) -> int:
        if type(value) is not int or not 1 <= value <= maximum:
            raise _http_error(400, f"'{label}' must be an integer between 1 and {maximum}")
        return value

    return parse


# Request field -> (CLI flag, parser). The CLI supplies the default of a field left out.
PULL_OPTIONS = {
    "file_id": ("--file", _id),
    "folder": ("--folder", _folder),
    "on_existing": ("--on-existing", _choice("skip", "overwrite")),
    "on_duplicate": ("--on-duplicate", _choice("fail", "disambiguate")),
    "metadata": ("--metadata", _flag),
    "extract_zarr": ("--extract-zarr", _flag),
    "workers": ("--workers", _count(8)),
    "dry_run": ("--dry-run", _flag),
}
PUSH_OPTIONS = {
    "dataset_id": ("--dataset", _id),
    "create_dataset": ("--create-dataset", partial(_text, max_length=256)),
    "description": ("--description", partial(_text, max_length=4096)),
    "space_id": ("--space", _id),
    "collection_id": ("--collection", _id),
    "license_id": ("--license-id", partial(_text, max_length=128)),
    "remote_folder": ("--remote-folder", _folder),
    "on_conflict": ("--on-conflict", _choice("skip", "version", "duplicate")),
    "no_extract": ("--no-extract", _flag),
    "archive_zarr": ("--archive-zarr", _flag),
    "workers": ("--workers", _count(4)),
    "dry_run": ("--dry-run", _flag),
}


def _cli_options(body: dict[str, Any], options: Mapping[str, tuple[str, Callable[..., Any]]]) -> list[str]:
    argv: list[str] = []
    for name, (flag, parse) in options.items():
        if body.get(name) in (None, ""):
            continue
        value = parse(body[name], name)
        if value is True:
            argv.append(flag)
        elif value is not False:
            argv.append(f"{flag}={value}")
    return argv


def _resolve_workspace_path(
    raw_rel: Any, root_dir: Path, *, label: str, must_exist: bool = False
) -> tuple[Path, str]:
    """Resolve a browser-supplied relative path strictly beneath ``root_dir``.

    Rejects absolute paths, ``..``, hidden dot-segments (matching Jupyter's
    ``allow_hidden=False`` so ``.config``/``.ssh``/``.clowder-state.json`` cannot
    be pushed or overwritten), and symlinks.
    """
    if not isinstance(raw_rel, str) or not raw_rel.strip():
        raise _http_error(400, f"Missing or invalid {label}")
    stripped = raw_rel.strip()
    if stripped.startswith("/"):
        raise _http_error(400, f"{label} must be relative to the workspace root")
    parts = [p for p in stripped.split("/") if p]
    if "\x00" in raw_rel or "\\" in raw_rel or any(p.startswith(".") for p in parts):
        raise _http_error(400, f"Unsafe or hidden path segment in {label}: {raw_rel!r}")

    root = root_dir.expanduser().resolve()
    path = root
    for part in parts:
        path = path / part
        if path.is_symlink():
            raise _http_error(400, f"Refusing symlink in {label}: {raw_rel!r}")
    if must_exist and not path.exists():
        raise _http_error(400, f"{label} does not exist: {raw_rel!r}")
    return path, path.relative_to(root).as_posix()


class _BaseClowderHandler(APIHandler):
    def set_default_headers(self) -> None:
        super().set_default_headers()
        self.set_header("Cache-Control", "no-store")

    def _root_dir(self) -> Path:
        root = getattr(self.contents_manager, "root_dir", None) or self.settings.get("server_root_dir")
        return Path(root or Path.home()).expanduser().resolve()

    async def _run_cli(self, *args: str, timeout: float, env: Mapping[str, str] | None = None) -> dict[str, Any]:
        """Run a short read-only `clowder` command and return its JSON output."""
        result = await collect_cli(await spawn_cli([*CLOWDER_COMMAND, *args, "--json"], env=env), timeout)
        if result.timed_out:
            raise _http_error(502, f"clowder command timed out after {timeout:.0f} s")
        payload = result.payload or {}
        if result.exit_code == 0 and result.payload is not None:
            return payload
        if payload.get("error"):
            status = {"AuthError": 401, "ConfigError": 400, "PathSafetyError": 400}
            raise _http_error(status.get(payload.get("error_type"), 502), str(payload["error"]))
        tail = "\n".join(result.stderr.splitlines()[-6:])[:2000]
        raise _http_error(502, tail or f"clowder {args[0]} failed (exit {result.exit_code})")

    def _require_same_origin(self) -> None:
        """Refuse cross-origin or originless cookie-authenticated POSTs."""
        if self.token_authenticated:
            return
        origin = urlparse(self.request.headers.get("Origin") or "")
        if origin.scheme not in ("http", "https") or origin.netloc.lower() != (self.request.host or "").lower():
            raise _http_error(403, "Cross-origin or originless POST request rejected")

    def _read_json_body(self, *allowed_keys: str) -> dict[str, Any]:
        self._require_same_origin()
        raw = self.request.body or b""
        if len(raw) > MAX_BODY_BYTES:
            raise _http_error(413, "Request body too large")
        try:
            data = json.loads(raw.strip() or b"{}")
        except ValueError as exc:
            raise _http_error(400, f"Invalid JSON body: {exc}") from None
        if not isinstance(data, dict):
            raise _http_error(400, "JSON body must be an object")
        if unknown := data.keys() - set(allowed_keys):
            raise _http_error(400, f"Unknown field(s): {', '.join(sorted(unknown))}")
        return data

    async def _start_transfer(
        self, operation: str, body: dict[str, Any], dataset: str, path: tuple[Path, str], *args: str
    ) -> None:
        profile, target_flags, child_env = _resolve_target_args(body.get("profile"))
        root_dir = self._root_dir()
        try:
            job = await _job_manager.start_job(
                operation=operation,
                profile=profile,
                dataset_label=dataset,
                local_rel_path=path[1],
                local_abs_path=path[0],
                root_dir=root_dir,
                dry_run=bool(body.get("dry_run")),
                argv=[*CLOWDER_COMMAND, operation, *args, *target_flags, "--compact-json"],
                cwd=root_dir,
                env=child_env,
            )
        except JobConflictError as exc:
            raise _http_error(409, str(exc)) from None
        self.set_status(202)
        self.finish({"job": job.to_dict()})


class ProfilesHandler(_BaseClowderHandler):
    """List saved Clowder profiles (no secrets) and operator env fallback status."""

    auth_resource = "status"

    @web.authenticated
    @authorized("read", "status")
    async def get(self) -> None:
        data = await self._run_cli("profile", "list", timeout=20.0)
        env_url = _sanitize_display_url(_env_server("URL"))
        self.finish({
            "default": data.get("default"),
            "profiles": data.get("profiles") or [],
            "env_server": {"configured": bool(env_url), "url": env_url, "api_version": _env_server_version()},
        })


class CheckHandler(_BaseClowderHandler):
    """Read-only server connectivity and API version check for a saved profile or env server."""

    auth_resource = "status"

    @web.authenticated
    @authorized("read", "status")
    async def post(self) -> None:
        _, target_flags, child_env = _resolve_target_args(self._read_json_body("profile").get("profile"))
        self.finish(await self._run_cli("check", *target_flags, timeout=30.0, env=child_env))


class BrowseHandler(_BaseClowderHandler):
    """Browse Clowder datasets, files, or (v1-only) spaces/collections for an approved profile."""

    auth_resource = "status"

    @web.authenticated
    @authorized("read", "status")
    async def get(self) -> None:
        query = {name: self.get_query_argument(name, "") for name in self.request.query_arguments}
        resource = _choice("datasets", "files", "spaces", "collections")(
            query.get("resource") or "datasets", "resource"
        )
        _, target_flags, child_env = _resolve_target_args(query.get("profile"))
        try:
            limit = _count(500)(int(query.get("limit") or 100), "limit")
        except ValueError:
            raise _http_error(400, "'limit' must be an integer") from None
        args = [_id(query.get("dataset_id"), "dataset_id")] if resource == "files" else []
        args += _cli_options(query, {"space_id": ("--space", _id), "collection_id": ("--collection", _id)})
        self.finish(
            await self._run_cli(
                "ls", resource, *args, f"--limit={limit}", *target_flags, timeout=45.0, env=child_env
            )
        )


class PullHandler(_BaseClowderHandler):
    """Start an asynchronous `clowder pull` transfer job confined to Jupyter's root_dir."""

    auth_resource = "contents"

    @web.authenticated
    @authorized("write", "contents")
    async def post(self) -> None:
        body = self._read_json_body("profile", "dataset_id", "dest", *PULL_OPTIONS)
        dataset_id = _id(body.get("dataset_id"), "dataset_id")
        dest = _resolve_workspace_path(body.get("dest") or dataset_id, self._root_dir(), label="dest")
        options = _cli_options(body, PULL_OPTIONS)
        await self._start_transfer("pull", body, dataset_id, dest, dataset_id, str(dest[0]), *options)


class PushHandler(_BaseClowderHandler):
    """Start an asynchronous `clowder push` transfer job from a root_dir-confined source."""

    auth_resource = "contents"

    @web.authenticated
    @authorized("write", "contents")
    async def post(self) -> None:
        body = self._read_json_body("profile", "source", *PUSH_OPTIONS)
        source = _resolve_workspace_path(body.get("source"), self._root_dir(), label="source", must_exist=True)
        options = _cli_options(body, PUSH_OPTIONS)
        if bool(body.get("dataset_id")) == bool(body.get("create_dataset")):
            raise _http_error(400, "Specify exactly one of 'dataset_id' or 'create_dataset'")
        dataset = body.get("dataset_id") or f"new:{body['create_dataset'].strip()}"
        await self._start_transfer("push", body, dataset, source, str(source[0]), *options)


class JobsListHandler(_BaseClowderHandler):
    """List recent and active Clowder transfer jobs."""

    auth_resource = "status"

    @web.authenticated
    @authorized("read", "status")
    async def get(self) -> None:
        self.finish({"jobs": _job_manager.list_jobs()})


class JobDetailHandler(_BaseClowderHandler):
    """Poll status and summary of a single transfer job."""

    auth_resource = "status"

    @web.authenticated
    @authorized("read", "status")
    async def get(self, job_id: str) -> None:
        job = _job_manager.get_job(job_id)
        if job is None:
            raise _http_error(404, f"Unknown job: {job_id}")
        self.finish({"job": job.to_dict()})


class JobCancelHandler(_BaseClowderHandler):
    """Cancel an active transfer job by signalling its process group."""

    auth_resource = "contents"

    @web.authenticated
    @authorized("write", "contents")
    async def post(self, job_id: str) -> None:
        self._read_json_body()
        job = await _job_manager.cancel_job(job_id)
        if job is None:
            raise _http_error(404, f"Unknown job: {job_id}")
        self.finish({"job": job.to_dict()})


def setup_handlers(server_app: Any) -> None:
    web_app = server_app.web_app
    api = url_path_join(re.escape(web_app.settings["base_url"]), "clowder/api")
    web_app.add_handlers(
        ".*$",
        [
            (f"{api}/profiles", ProfilesHandler),
            (f"{api}/check", CheckHandler),
            (f"{api}/browse", BrowseHandler),
            (f"{api}/pull", PullHandler),
            (f"{api}/push", PushHandler),
            (f"{api}/jobs", JobsListHandler),
            (f"{api}/jobs/{_JOB_ID_RE}", JobDetailHandler),
            (f"{api}/jobs/{_JOB_ID_RE}/cancel", JobCancelHandler),
        ],
    )
