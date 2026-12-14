"""Clowder API version auto-detection and client factory."""

from __future__ import annotations

from typing import Union

from .errors import ApiError, AuthError
from .models import Profile
from .transport import ClowderTransport
from .v1 import ClowderV1Client
from .v2 import ClowderV2Client

ClowderClient = Union[ClowderV1Client, ClowderV2Client]


def detect_api_version(transport: ClowderTransport) -> str:
    """Probe Clowder v2 then v1 status/OpenAPI endpoints, validating JSON payloads."""
    has_creds = bool(transport.profile.api_key or transport.profile.token)
    auth_modes = (False, True) if has_creds else (False,)

    for use_auth in auth_modes:
        # 1. Probe Clowder v2 (/api/v2/status, then /api/v2/openapi.json)
        for endpoint, required_keys in (
            ("/api/v2/status", ()),
            ("/api/v2/openapi.json", ("openapi", "paths")),
        ):
            try:
                data = transport.request_json(
                    "GET",
                    endpoint,
                    use_auth=use_auth,
                    allow_404=True,
                    retries=0,
                    context=f"probe {endpoint}",
                )
            except (ApiError, AuthError):
                data = None
            if isinstance(data, dict) and all(k in data for k in required_keys):
                return "2"

        # 2. Probe Clowder v1 (/api/status, then /api/version)
        for endpoint in ("/api/status", "/api/version"):
            try:
                data = transport.request_json(
                    "GET",
                    endpoint,
                    use_auth=use_auth,
                    allow_404=True,
                    retries=0,
                    context=f"probe {endpoint}",
                )
            except (ApiError, AuthError):
                data = None
            if isinstance(data, dict):
                return "1"

    raise ApiError(
        f"Could not detect Clowder API version at {transport.profile.url!r}. "
        "Verify the URL/reverse-proxy prefix or specify --api-version 1 or 2 explicitly."
    )


def create_client(profile: Profile, *, transport: ClowderTransport | None = None) -> ClowderClient:
    """Create a ClowderV1Client or ClowderV2Client for the given profile."""
    tr = transport or ClowderTransport(profile)
    try:
        version = profile.api_version or detect_api_version(tr)
        if version == "1":
            return ClowderV1Client(tr)
        if version == "2":
            return ClowderV2Client(tr)
        raise ApiError(f"Unsupported Clowder API version: {version!r}")
    except BaseException:
        if transport is None:
            tr.close()
        raise
