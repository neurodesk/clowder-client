"""Typed exceptions and secret redaction helpers for clowder_client."""

from __future__ import annotations

import re
from typing import Iterable

_KEY_QUERY_RE = re.compile(r"([?&]key=)([^&\s'\"]+)", re.IGNORECASE)
_AUTH_HEADER_RE = re.compile(
    r"((?:X-API-Key|Authorization)\s*[:=]\s*(?:Bearer\s+)?)([^\s'\",;]+)",
    re.IGNORECASE,
)
_BEARER_RE = re.compile(r"\b(Bearer\s+)([^\s'\",;]+)", re.IGNORECASE)


def redact_secrets(text: str, secrets: Iterable[str | None] = ()) -> str:
    """Remove known secret values and common credential patterns from text."""
    out = str(text)
    for secret in secrets:
        if secret and len(secret) >= 3:
            out = out.replace(secret, "[REDACTED]")
    out = _KEY_QUERY_RE.sub(r"\1[REDACTED]", out)
    out = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", out)
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    return out


class ClowderError(Exception):
    """Base error for all clowder CLI operations."""

    exit_code: int = 1


class ConfigError(ClowderError):
    """Profile configuration, permissions, or argument validation error."""

    exit_code: int = 2


class AuthError(ClowderError):
    """Authentication or authorization failure (401/403)."""

    exit_code: int = 3


class ApiError(ClowderError):
    """HTTP or API contract error returned by a Clowder server."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class PathSafetyError(ClowderError):
    """Rejected unsafe remote path, archive member, or workspace escape."""

    exit_code: int = 4


class SpaceError(ClowderError):
    """Insufficient disk space for requested transfer."""

    exit_code: int = 5
