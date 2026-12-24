"""Profile configuration, secure XDG storage, and strict URL/credential resolution."""

from __future__ import annotations

import errno
import json
import os
import re
import stat
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse

from .errors import ConfigError
from .models import Profile

_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def validate_profile_name(name: str) -> str:
    if not _PROFILE_NAME_RE.match(name):
        raise ConfigError(
            f"Invalid profile name {name!r}: use 1-64 characters of letters, digits, '.', '_' or '-'."
        )
    return name


def normalize_url(url: str, *, allow_http: bool = False) -> str:
    """Validate and normalize a Clowder base URL while preserving reverse-proxy path prefixes."""
    raw = (url or "").strip()
    if not raw:
        raise ConfigError("Clowder URL is required.")
    parsed = urlparse(raw)
    if parsed.scheme not in ("https", "http"):
        raise ConfigError(f"Unsupported URL scheme in {raw!r}: use https:// (or http:// with --allow-http).")
    if not parsed.netloc or not parsed.hostname:
        raise ConfigError(f"Invalid Clowder URL (missing host): {raw!r}")
    if parsed.query or parsed.fragment:
        raise ConfigError("Clowder base URL must not contain query parameters or fragments.")
    if parsed.username or parsed.password:
        raise ConfigError("Do not embed credentials in the Clowder URL; use --api-key or CLOWDER_API_KEY.")
    host = parsed.hostname.lower()
    if parsed.scheme == "http" and not allow_http and host not in _LOOPBACK_HOSTS:
        raise ConfigError(
            f"Refusing plaintext HTTP for non-loopback host {host!r}. "
            "Use https:// or pass --allow-http explicitly."
        )
    return raw.rstrip("/")


def normalize_api_version(version: str | None) -> str | None:
    if version is None:
        return None
    v = str(version).strip().lower()
    if not v or v == "auto":
        return None
    if v in ("v1", "1"):
        return "1"
    if v in ("v2", "2"):
        return "2"
    raise ConfigError(f"Invalid Clowder API version {version!r}: expected 1, 2, or auto.")


def _normalize_ca_bundle(ca_bundle: str | None) -> str | None:
    cleaned = (ca_bundle or "").strip()
    return str(Path(cleaned).expanduser().resolve()) if cleaned else None


def _first(*values: Any) -> Any:
    """Return the first value that is set."""
    return next((value for value in values if value is not None), None)


def _xdg_dir(environ: Mapping[str, str] | None, variable: str, default: str) -> Path:
    env = os.environ if environ is None else environ
    base = env.get(variable, "").strip()
    home = env.get("HOME", "").strip() or Path.home()
    return (Path(base) if base else Path(home, default)) / "clowder"


def config_dir(environ: Mapping[str, str] | None = None) -> Path:
    return _xdg_dir(environ, "XDG_CONFIG_HOME", ".config")


def cache_dir(environ: Mapping[str, str] | None = None) -> Path:
    return _xdg_dir(environ, "XDG_CACHE_HOME", ".cache")


def profiles_file(environ: Mapping[str, str] | None = None) -> Path:
    return config_dir(environ) / "profiles.json"


def _read_private_text(path: Path) -> str | None:
    """Read credentials, refusing symlinks and files others own or can access."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ConfigError(f"Refusing to read symlinked credentials file: {path}") from exc
        raise ConfigError(f"Failed to open credentials file {path}: {exc}") from exc
    with os.fdopen(fd, encoding="utf-8") as fh:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ConfigError(f"Credentials path is not a regular file: {path}")
        if st.st_uid != os.getuid():
            raise ConfigError(
                f"Refusing to read {path}: owned by UID {st.st_uid}, current UID is {os.getuid()}."
            )
        if st.st_mode & 0o077:
            raise ConfigError(
                f"Refusing to read {path}: permissions {oct(stat.S_IMODE(st.st_mode))} are too open "
                "(must be 0600)."
            )
        return fh.read()


def _ensure_private_dir(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    st = os.lstat(directory)
    if stat.S_ISLNK(st.st_mode):
        raise ConfigError(f"Refusing to use symlinked config directory: {directory}")
    if st.st_uid != os.getuid():
        raise ConfigError(
            f"Refusing to write to {directory}: owned by UID {st.st_uid}, current UID is {os.getuid()}."
        )
    if st.st_mode & 0o077:
        os.chmod(directory, 0o700)


def load_store(environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    path = profiles_file(environ)
    raw_text = _read_private_text(path)
    if raw_text is None:
        return {"default": None, "profiles": {}}
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Failed to parse profiles file {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("profiles", {}), dict):
        raise ConfigError(f"Corrupt profiles file {path}: expected JSON object with 'profiles'.")
    return {"default": data.get("default"), "profiles": data.get("profiles", {})}


def _save_store(store: dict[str, Any], environ: Mapping[str, str] | None) -> None:
    """Replace the profiles file that ``load_store`` has already checked."""
    path = profiles_file(environ)
    _ensure_private_dir(path.parent)
    fd, tmp = tempfile.mkstemp(prefix=".profiles.", suffix=".tmp", dir=path.parent)  # mode 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(store, indent=2, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fd)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def add_or_update_profile(
    *,
    name: str,
    url: str,
    set_default: bool = False,
    environ: Mapping[str, str] | None = None,
    **settings: Any,
) -> Profile:
    """Create a profile, or change the given settings of an existing one."""
    validate_profile_name(name)
    store = load_store(environ)
    entry = {
        "api_version": None,
        "legacy_key_param": False,
        "ca_bundle": None,
        "allow_http": False,
        "timeout": 600.0,
        **store["profiles"].get(name, {}),
        **{key: value for key, value in settings.items() if value is not None},
    }
    entry["url"] = normalize_url(url, allow_http=entry["allow_http"])
    entry["api_version"] = normalize_api_version(entry["api_version"])
    entry["ca_bundle"] = _normalize_ca_bundle(entry["ca_bundle"])
    store["profiles"][name] = entry
    if set_default or not store["default"]:
        store["default"] = name
    _save_store(store, environ)
    return _entry_to_profile(name, entry)


def update_profile_version(name: str, api_version: str, environ: Mapping[str, str] | None = None) -> bool:
    """Persist the detected API version into an existing saved profile."""
    store = load_store(environ)
    if name not in store["profiles"]:
        return False
    store["profiles"][name]["api_version"] = normalize_api_version(api_version)
    _save_store(store, environ)
    return True


def remove_profile(name: str, environ: Mapping[str, str] | None = None) -> None:
    store = load_store(environ)
    if name not in store["profiles"]:
        raise ConfigError(f"Profile {name!r} does not exist.")
    del store["profiles"][name]
    if store["default"] == name:
        store["default"] = min(store["profiles"], default=None)
    _save_store(store, environ)


def set_default_profile(name: str, environ: Mapping[str, str] | None = None) -> None:
    store = load_store(environ)
    if name not in store["profiles"]:
        raise ConfigError(f"Profile {name!r} does not exist.")
    store["default"] = name
    _save_store(store, environ)


def list_profiles(environ: Mapping[str, str] | None = None) -> tuple[str | None, list[Profile]]:
    store = load_store(environ)
    return store["default"], [_entry_to_profile(n, entry) for n, entry in sorted(store["profiles"].items())]


def _entry_to_profile(name: str, entry: Mapping[str, Any]) -> Profile:
    if not entry.get("url"):
        raise ConfigError(f"Profile {name!r} is missing a URL.")
    try:
        timeout = float(entry.get("timeout", 600.0))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"Profile {name!r} has invalid timeout value.") from exc
    allow_http = bool(entry.get("allow_http"))
    return Profile(
        name=name,
        url=normalize_url(str(entry["url"]), allow_http=allow_http),
        api_version=normalize_api_version(entry.get("api_version")),
        api_key=entry.get("api_key") or None,
        token=entry.get("token") or None,
        legacy_key_param=bool(entry.get("legacy_key_param")),
        ca_bundle=entry.get("ca_bundle") or None,
        allow_http=allow_http,
        timeout=timeout,
    )


def resolve_profile(
    *,
    profile_name: str | None = None,
    url: str | None = None,
    api_version: str | None = None,
    api_key: str | None = None,
    token: str | None = None,
    legacy_key_param: bool | None = None,
    ca_bundle: str | None = None,
    allow_http: bool | None = None,
    timeout: float | None = None,
    insecure: bool = False,
    environ: Mapping[str, str] | None = None,
) -> Profile:
    """Resolve effective connection settings without ever crossing URL and stored credentials.

    Precedence:
    1. Named profile (``--profile`` or ``CLOWDER_PROFILE``): uses that profile's URL
       and stored credentials; ignores ``CLOWDER_URL`` / ``SCIDESKTOP_CLOWDER_URL`` and
       refuses a conflicting explicit ``--url`` so stored secrets cannot leak to another host.
    2. Explicit ``--url`` or ``CLOWDER_URL`` (no named profile): env/flag-only mode;
       does not read or attach stored credentials from any saved profile.
    3. Default saved profile (from XDG ``profiles.json``): uses its URL and credentials.
    4. Operator fallback ``SCIDESKTOP_CLOWDER_URL`` (lowest priority): env-only mode.
    """
    env = os.environ if environ is None else environ

    def var(name: str) -> str | None:
        return env.get(name, "").strip() or None

    def flag(name: str) -> bool:
        return (var(name) or "").lower() in ("1", "true", "yes")

    named = profile_name or var("CLOWDER_PROFILE")
    explicit_url = url or var("CLOWDER_URL")
    base: Profile | None = None
    if named or not explicit_url:
        store = load_store(env)
        name = named or store["default"]
        if name in store["profiles"]:
            base = _entry_to_profile(name, store["profiles"][name])
        elif named:
            raise ConfigError(f"Profile {named!r} not found.")

    if base is None:
        server_url = explicit_url or var("SCIDESKTOP_CLOWDER_URL")
        if not server_url:
            raise ConfigError(
                "No Clowder server configured. Pass --url, set CLOWDER_URL, "
                "or add a profile with `clowder profile add <name> --url <url>`."
            )
        http_allowed = _first(allow_http, flag("CLOWDER_ALLOW_HTTP"))
        base = Profile(
            name="env",
            url=normalize_url(server_url, allow_http=http_allowed),
            api_version=var("CLOWDER_VERSION") or (None if explicit_url else var("SCIDESKTOP_CLOWDER_VERSION")),
            legacy_key_param=flag("CLOWDER_LEGACY_KEY_PARAM"),
            allow_http=http_allowed,
        )
    elif url and normalize_url(url, allow_http=_first(allow_http, base.allow_http)) != base.url:
        raise ConfigError(
            f"--url ({url}) does not match profile {base.name!r} ({base.url}). Omit --profile to connect "
            "to a different server so stored profile credentials are not sent to the wrong host."
        )

    return replace(
        base,
        api_version=normalize_api_version(_first(api_version, base.api_version)),
        api_key=_first(api_key, base.api_key, var("CLOWDER_API_KEY")),
        token=_first(token, base.token, var("CLOWDER_TOKEN")),
        legacy_key_param=_first(legacy_key_param, base.legacy_key_param),
        ca_bundle=_normalize_ca_bundle(_first(ca_bundle, base.ca_bundle, var("CLOWDER_CA_BUNDLE"))),
        allow_http=_first(allow_http, base.allow_http),
        timeout=_first(timeout, base.timeout),
        insecure=insecure,
    )


def default_workspace_dir() -> Path:
    """Return a safe persistent default working directory (never /tmp)."""
    cwd = Path.cwd().resolve()
    return Path.home() if cwd.is_relative_to(Path(tempfile.gettempdir()).resolve()) else cwd
