"""Profile configuration, secure XDG storage, and strict URL/credential resolution."""

from __future__ import annotations

import errno
import json
import os
import re
import stat
import tempfile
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
    if ca_bundle is None:
        return None
    cleaned = ca_bundle.strip()
    if not cleaned:
        return None
    return str(Path(cleaned).expanduser().resolve())


def config_dir(environ: Mapping[str, str] | None = None) -> Path:
    env = environ if environ is not None else os.environ
    xdg = env.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return Path(xdg) / "clowder"
    home = env.get("HOME", "").strip()
    if home:
        return Path(home) / ".config" / "clowder"
    return Path.home() / ".config" / "clowder"


def cache_dir(environ: Mapping[str, str] | None = None) -> Path:
    env = environ if environ is not None else os.environ
    xdg = env.get("XDG_CACHE_HOME", "").strip()
    if xdg:
        return Path(xdg) / "clowder"
    home = env.get("HOME", "").strip()
    if home:
        return Path(home) / ".cache" / "clowder"
    return Path.home() / ".cache" / "clowder"


def profiles_file(environ: Mapping[str, str] | None = None) -> Path:
    return config_dir(environ) / "profiles.json"


def _check_private_stat(st: os.stat_result, path: Path) -> None:
    if not stat.S_ISREG(st.st_mode):
        raise ConfigError(f"Credentials path is not a regular file: {path}")
    uid = os.getuid()
    if st.st_uid != uid:
        raise ConfigError(
            f"Refusing to read {path}: owned by UID {st.st_uid}, current UID is {uid}."
        )
    if st.st_mode & 0o077:
        raise ConfigError(
            f"Refusing to read {path}: permissions {oct(stat.S_IMODE(st.st_mode))} are too open "
            "(must be 0600)."
        )


def _read_private_text(path: Path) -> str | None:
    """Open credentials with O_NOFOLLOW and verify ownership/mode on the open descriptor."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ConfigError(f"Refusing to read symlinked credentials file: {path}") from exc
        raise ConfigError(f"Failed to open credentials file {path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        _check_private_stat(st, path)
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            return fh.read()
    finally:
        if fd >= 0:
            os.close(fd)


def _verify_private_file(path: Path) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise ConfigError(f"Refusing to use symlinked credentials file: {path}")
    _check_private_stat(st, path)


def _ensure_private_dir(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    st = os.lstat(directory)
    if stat.S_ISLNK(st.st_mode):
        raise ConfigError(f"Refusing to use symlinked config directory: {directory}")
    uid = os.getuid()
    if st.st_uid != uid:
        raise ConfigError(
            f"Refusing to write to {directory}: owned by UID {st.st_uid}, current UID is {uid}."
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
    return {
        "default": data.get("default"),
        "profiles": dict(data.get("profiles", {})),
    }


def save_store(store: dict[str, Any], environ: Mapping[str, str] | None = None) -> Path:
    path = profiles_file(environ)
    _ensure_private_dir(path.parent)
    if path.exists() or path.is_symlink():
        _verify_private_file(path)

    payload = (json.dumps(store, indent=2, sort_keys=True) + "\n").encode("utf-8")
    tmp_path: Path | None = None
    try:
        for _ in range(32):
            candidate = path.parent / f".profiles.{os.getpid()}.{os.urandom(6).hex()}.tmp"
            try:
                fd = os.open(
                    candidate,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                    0o600,
                )
            except FileExistsError:
                continue
            tmp_path = candidate
            try:
                os.fchmod(fd, 0o600)
                os.write(fd, payload)
                os.fsync(fd)
            finally:
                os.close(fd)
            break
        if tmp_path is None:
            raise ConfigError(f"Could not allocate temporary file in {path.parent}")
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
    return path


def add_or_update_profile(
    *,
    name: str,
    url: str,
    api_version: str | None = None,
    api_key: str | None = None,
    token: str | None = None,
    legacy_key_param: bool | None = None,
    ca_bundle: str | None = None,
    allow_http: bool | None = None,
    timeout: float | None = None,
    set_default: bool = False,
    environ: Mapping[str, str] | None = None,
) -> Profile:
    """Create or update a profile in XDG storage (never persists insecure=True)."""
    validate_profile_name(name)
    store = load_store(environ)
    existing = store["profiles"].get(name, {})

    eff_allow_http = (
        bool(allow_http) if allow_http is not None else bool(existing.get("allow_http", False))
    )
    norm_url = normalize_url(url, allow_http=eff_allow_http)
    norm_ver = (
        normalize_api_version(api_version)
        if api_version is not None
        else normalize_api_version(existing.get("api_version"))
    )
    eff_legacy = (
        bool(legacy_key_param)
        if legacy_key_param is not None
        else bool(existing.get("legacy_key_param", False))
    )
    eff_ca = (
        _normalize_ca_bundle(ca_bundle)
        if ca_bundle is not None
        else existing.get("ca_bundle")
    )
    eff_timeout = (
        float(timeout)
        if timeout is not None
        else float(existing.get("timeout", 600.0))
    )

    entry: dict[str, Any] = {
        "url": norm_url,
        "api_version": norm_ver,
        "legacy_key_param": eff_legacy,
        "ca_bundle": eff_ca,
        "allow_http": eff_allow_http,
        "timeout": eff_timeout,
    }
    if api_key is not None:
        entry["api_key"] = api_key
    elif "api_key" in existing:
        entry["api_key"] = existing["api_key"]
    if token is not None:
        entry["token"] = token
    elif "token" in existing:
        entry["token"] = existing["token"]

    store["profiles"][name] = entry
    if set_default or not store.get("default"):
        store["default"] = name
    save_store(store, environ)
    return _entry_to_profile(name, entry)


def update_profile_version(
    name: str, api_version: str, environ: Mapping[str, str] | None = None
) -> bool:
    """Persist detected API version into an existing saved profile."""
    norm_ver = normalize_api_version(api_version)
    if norm_ver is None:
        return False
    store = load_store(environ)
    if name not in store["profiles"]:
        return False
    store["profiles"][name]["api_version"] = norm_ver
    save_store(store, environ)
    return True


def remove_profile(name: str, environ: Mapping[str, str] | None = None) -> bool:
    validate_profile_name(name)
    store = load_store(environ)
    if name not in store["profiles"]:
        return False
    del store["profiles"][name]
    if store.get("default") == name:
        remaining = sorted(store["profiles"])
        store["default"] = remaining[0] if remaining else None
    save_store(store, environ)
    return True


def set_default_profile(name: str, environ: Mapping[str, str] | None = None) -> None:
    validate_profile_name(name)
    store = load_store(environ)
    if name not in store["profiles"]:
        raise ConfigError(f"Profile {name!r} does not exist.")
    store["default"] = name
    save_store(store, environ)


def list_profiles(environ: Mapping[str, str] | None = None) -> tuple[str | None, list[Profile]]:
    store = load_store(environ)
    default_name = store.get("default")
    profiles = [
        _entry_to_profile(name, entry)
        for name, entry in sorted(store["profiles"].items())
    ]
    return default_name, profiles


def _entry_to_profile(name: str, entry: Mapping[str, Any]) -> Profile:
    allow_http = bool(entry.get("allow_http", False))
    try:
        timeout_val = float(entry.get("timeout", 600.0))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"Profile {name!r} has invalid timeout value.") from exc
    if "url" not in entry or not entry["url"]:
        raise ConfigError(f"Profile {name!r} is missing a URL.")
    return Profile(
        name=name,
        url=normalize_url(str(entry["url"]), allow_http=allow_http),
        api_version=normalize_api_version(entry.get("api_version")),
        api_key=entry.get("api_key") or None,
        token=entry.get("token") or None,
        legacy_key_param=bool(entry.get("legacy_key_param", False)),
        ca_bundle=entry.get("ca_bundle") or None,
        allow_http=allow_http,
        timeout=timeout_val,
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
    env = environ if environ is not None else os.environ
    env_profile = env.get("CLOWDER_PROFILE", "").strip() or None
    env_clowder_url = env.get("CLOWDER_URL", "").strip() or None
    env_operator_url = env.get("SCIDESKTOP_CLOWDER_URL", "").strip() or None
    env_clowder_version = env.get("CLOWDER_VERSION", "").strip() or None
    env_operator_version = env.get("SCIDESKTOP_CLOWDER_VERSION", "").strip() or None
    env_api_key = env.get("CLOWDER_API_KEY", "").strip() or None
    env_token = env.get("CLOWDER_TOKEN", "").strip() or None
    env_ca_bundle = env.get("CLOWDER_CA_BUNDLE", "").strip() or None
    env_allow_http = env.get("CLOWDER_ALLOW_HTTP", "").strip().lower() in ("1", "true", "yes")
    env_legacy = env.get("CLOWDER_LEGACY_KEY_PARAM", "").strip().lower() in ("1", "true", "yes")

    selected_name = profile_name or env_profile
    base_profile: Profile | None = None
    source_url: str | None = None
    source_version: str | None = None

    if selected_name:
        validate_profile_name(selected_name)
        store = load_store(env)
        if selected_name not in store["profiles"]:
            raise ConfigError(f"Profile {selected_name!r} not found.")
        base_profile = _entry_to_profile(selected_name, store["profiles"][selected_name])
        eff_allow_http = allow_http if allow_http is not None else base_profile.allow_http
        if url:
            explicit_norm = normalize_url(url, allow_http=eff_allow_http)
            if explicit_norm != base_profile.url:
                raise ConfigError(
                    f"--url ({explicit_norm}) does not match profile {selected_name!r} "
                    f"({base_profile.url}). Omit --profile to connect to a different server "
                    "so stored profile credentials are not sent to the wrong host."
                )
        source_url = base_profile.url
        source_version = base_profile.api_version
    elif url or env_clowder_url:
        # Pure CLI/env mode: never read disk profiles or mix saved credentials.
        eff_allow_http = allow_http if allow_http is not None else env_allow_http
        source_url = normalize_url(url or env_clowder_url or "", allow_http=eff_allow_http)
        source_version = env_clowder_version
    else:
        # Try saved default profile before lowest-priority operator SCIDESKTOP_CLOWDER_URL.
        store = load_store(env)
        default_name = store.get("default")
        if default_name and default_name in store["profiles"]:
            base_profile = _entry_to_profile(default_name, store["profiles"][default_name])
            eff_allow_http = allow_http if allow_http is not None else base_profile.allow_http
            source_url = base_profile.url
            source_version = base_profile.api_version
        elif env_operator_url:
            eff_allow_http = allow_http if allow_http is not None else env_allow_http
            source_url = normalize_url(env_operator_url, allow_http=eff_allow_http)
            source_version = env_clowder_version or env_operator_version
        else:
            raise ConfigError(
                "No Clowder server configured. Pass --url, set CLOWDER_URL, "
                "or add a profile with `clowder profile add <name> --url <url>`."
            )

    eff_version = normalize_api_version(
        api_version if api_version is not None else (
            source_version if base_profile is not None else (env_clowder_version or source_version)
        )
    )
    eff_api_key = (
        api_key
        if api_key is not None
        else (
            base_profile.api_key
            if (base_profile is not None and base_profile.api_key)
            else env_api_key
        )
    )
    eff_token = (
        token
        if token is not None
        else (
            base_profile.token
            if (base_profile is not None and base_profile.token)
            else env_token
        )
    )
    eff_legacy = (
        legacy_key_param
        if legacy_key_param is not None
        else (base_profile.legacy_key_param if base_profile is not None else env_legacy)
    )
    eff_ca_bundle = _normalize_ca_bundle(
        ca_bundle
        if ca_bundle is not None
        else (base_profile.ca_bundle if (base_profile is not None and base_profile.ca_bundle) else env_ca_bundle)
    )
    eff_timeout = (
        float(timeout)
        if timeout is not None
        else (base_profile.timeout if base_profile is not None else 600.0)
    )

    return Profile(
        name=base_profile.name if base_profile is not None else "env",
        url=source_url,
        api_version=eff_version,
        api_key=eff_api_key,
        token=eff_token,
        legacy_key_param=eff_legacy,
        ca_bundle=eff_ca_bundle,
        allow_http=eff_allow_http,
        timeout=eff_timeout,
        insecure=bool(insecure),
    )


def default_workspace_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Return a safe persistent default working directory (never /tmp)."""
    cwd = Path.cwd()
    tmp_root = Path(tempfile.gettempdir()).resolve()
    try:
        cwd.resolve().relative_to(tmp_root)
        in_tmp = True
    except ValueError:
        in_tmp = False
    if not in_tmp:
        return cwd
    env = environ if environ is not None else os.environ
    home = env.get("HOME", "").strip()
    return Path(home) if home else Path.home()
