"""Clowder API version auto-detection and client factory."""

from __future__ import annotations

from typing import Union

from .errors import ApiError
from .models import Profile
from .transport import ClowderTransport
from .v1 import ClowderV1Client
from .v2 import ClowderV2Client

ClowderClient = Union[ClowderV1Client, ClowderV2Client]


def _detect_client(transport: ClowderTransport) -> ClowderClient:
    """Probe for v2 then v1, without credentials first."""
    for use_auth in (False, True) if transport.profile.secrets() else (False,):
        for adapter in (ClowderV2Client, ClowderV1Client):
            client = adapter(transport)
            if client.probe(ignore_errors=True, use_auth=use_auth, retries=0) is not None:
                return client
    raise ApiError(
        f"Could not detect Clowder API version at {transport.profile.url!r}. "
        "Verify the URL/reverse-proxy prefix or specify --api-version 1 or 2 explicitly."
    )


def create_client(profile: Profile) -> ClowderClient:
    """Create a ClowderV1Client or ClowderV2Client for the given profile."""
    transport = ClowderTransport(profile)
    try:
        if profile.api_version:
            return {"1": ClowderV1Client, "2": ClowderV2Client}[profile.api_version](transport)
        return _detect_client(transport)
    except BaseException:
        transport.close()
        raise
