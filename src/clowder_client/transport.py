"""Streaming HTTP transport with strict credential, TLS, and redirect safeguards."""

from __future__ import annotations

import os
import ssl
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping
from urllib.parse import urljoin, urlparse

import httpx

from . import __version__
from .errors import ApiError, AuthError, redact_secrets
from .models import Profile

MAX_REDIRECTS = 5
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_RETRYABLE_STATUSES = {429, 502, 503, 504}


def _origin(url: str) -> tuple[str, str, int]:
    p = urlparse(url)
    port = p.port if p.port is not None else (443 if p.scheme == "https" else 80)
    return p.scheme, p.hostname or "", port


def _build_ssl_context(profile: Profile) -> bool | ssl.SSLContext:
    if profile.insecure:
        print(
            "Warning: TLS certificate verification disabled for this invocation (--insecure).",
            file=sys.stderr,
        )
        return False
    ca_path = (
        profile.ca_bundle
        or os.environ.get("SSL_CERT_FILE", "").strip()
        or os.environ.get("REQUESTS_CA_BUNDLE", "").strip()
        or None
    )
    if ca_path and not Path(ca_path).is_file():
        raise ApiError(f"CA bundle file not found: {ca_path}")
    # Without a bundle this is OpenSSL's default trust store (/etc/ssl/certs) rather than
    # certifi, so institutional CAs installed via update-ca-certificates are honoured.
    return ssl.create_default_context(cafile=ca_path)


class ClowderTransport:
    """Thin streaming httpx wrapper that enforces origin-bound auth and redaction."""

    def __init__(self, profile: Profile) -> None:
        self.profile = profile
        self._base_origin = _origin(profile.url)
        self._warned_legacy_key = False
        self._warn_lock = threading.Lock()
        self._client = httpx.Client(
            verify=_build_ssl_context(profile),
            timeout=httpx.Timeout(profile.timeout, connect=profile.connect_timeout, pool=profile.connect_timeout),
            follow_redirects=False,
            headers={"User-Agent": f"clowder-client/{__version__}"},
        )

    def close(self) -> None:
        self._client.close()

    def redact(self, text: object) -> str:
        return redact_secrets(str(text), self.profile.secrets())

    def _auth_for(self, url: str, params: Mapping[str, Any]) -> tuple[dict[str, str], dict[str, Any]]:
        """Credentials as headers and query parameters; none for another scheme, host or port."""
        query = dict(params)
        if _origin(url) != self._base_origin:
            return {}, query
        if self.profile.api_key and self.profile.legacy_key_param:
            with self._warn_lock:
                if not self._warned_legacy_key:
                    print(
                        "Warning: sending Clowder v1 API key via ?key= query parameter "
                        "(--legacy-key-param). Upgrade server or remove flag to use X-API-Key header.",
                        file=sys.stderr,
                    )
                    self._warned_legacy_key = True
            return {}, {**query, "key": self.profile.api_key}
        if self.profile.api_key:
            return {"X-API-Key": self.profile.api_key}, query
        if self.profile.token:
            return {"Authorization": f"Bearer {self.profile.token}"}, query
        return {}, query

    def _check_response(self, response: httpx.Response, context: str) -> None:
        status = response.status_code
        if 200 <= status < 300:
            return
        body = self.redact(response.text[:500].strip())
        if status == 401:
            hint = ""
            if self.profile.token and not self.profile.api_key:
                hint = " (bearer token may have expired; obtain a fresh token or use an API key)"
            raise AuthError(f"Authentication failed (HTTP 401) during {context}{hint}: {body}")
        if status == 403:
            raise AuthError(f"Permission denied (HTTP 403) during {context}: {body}")
        if status == 413:
            raise ApiError(
                f"Upload rejected (HTTP 413 Payload Too Large) during {context}. "
                "The server or reverse proxy rejected the request body size; check proxy "
                "client_max_body_size or Clowder max request length.",
                status_code=413,
            )
        raise ApiError(f"HTTP {status} during {context}: {body or response.reason_phrase}", status_code=status)

    def _redirect_target(self, response: httpx.Response, url: str, method: str, uploading: bool, ctx: str) -> str:
        status = response.status_code
        target = urljoin(url, response.headers["location"])
        scheme = urlparse(target).scheme
        if scheme not in ("https", "http"):
            raise ApiError(f"Refusing redirect to unsupported scheme: {scheme!r}")
        if self._base_origin[0] == "https" and scheme == "http" and not self.profile.allow_http:
            raise ApiError("Refusing downgrade redirect from https:// to http://")
        if status in (301, 302, 303) and method != "GET":
            raise ApiError(
                f"Unexpected redirect (HTTP {status}) on {ctx}; "
                "verify the server URL and reverse-proxy prefix.",
                status_code=status,
            )
        if uploading and _origin(target) != self._base_origin:
            raise ApiError(f"Refusing cross-origin redirect during upload ({ctx}).", status_code=status)
        return target

    def _send(
        self,
        method: str,
        endpoint: str,
        ctx: str,
        *,
        params: Mapping[str, Any] | None = None,
        use_auth: bool = True,
        stream: bool = False,
        **body: Any,
    ) -> httpx.Response:
        """Send one request, following redirects; the base URL keeps its reverse-proxy prefix."""
        url = f"{self.profile.url.rstrip('/')}/{endpoint.lstrip('/')}"
        query = dict(params or {})
        for _ in range(MAX_REDIRECTS + 1):
            headers, signed_query = self._auth_for(url, query) if use_auth else ({}, query)
            request = self._client.build_request(method, url, params=signed_query or None, headers=headers, **body)
            response = self._client.send(request, stream=stream)
            if response.status_code not in _REDIRECT_STATUSES or "location" not in response.headers:
                return response
            response.close()
            url = self._redirect_target(response, url, method, bool(body.get("files")), ctx)
            query = {}
        raise ApiError(f"Too many redirects during {ctx}")

    def request_json(
        self,
        method: str,
        endpoint: str,
        *,
        json_body: Any = None,
        files: Any = None,
        allow_404: bool = False,
        retries: int = 2,
        context: str | None = None,
        **kwargs: Any,
    ) -> Any:
        """Return the decoded response, or None for an allowed 404.

        Transient failures are retried for GET only: a POST or PUT that failed
        ambiguously may already have been stored.
        """
        ctx = context or f"{method} {endpoint}"
        attempts = 1 + (retries if method == "GET" else 0)
        for attempt in range(1, attempts + 1):
            try:
                resp = self._send(method, endpoint, ctx, json=json_body, files=files, **kwargs)
                if resp.status_code not in _RETRYABLE_STATUSES or attempt == attempts:
                    break
            except httpx.HTTPError as exc:
                if attempt == attempts:
                    msg = self.redact(exc)
                    if not isinstance(exc, httpx.TimeoutException):
                        raise ApiError(f"HTTP transport error during {ctx}: {msg}") from exc
                    if method != "GET":
                        raise ApiError(
                            f"Timed out during {ctx} (upload was NOT retried automatically to avoid "
                            f"duplicate/corrupt uploads; inspect remote dataset before retrying): {msg}"
                        ) from exc
                    raise ApiError(f"Request timed out during {ctx}: {msg}") from exc
            time.sleep(0.5 * attempt)

        if allow_404 and resp.status_code == 404:
            return None
        self._check_response(resp, ctx)
        try:
            return resp.json()
        except ValueError as exc:
            raise ApiError(
                f"Expected JSON response from {method} {endpoint}, got: {self.redact(resp.text[:200].strip())!r}",
                status_code=resp.status_code,
            ) from exc

    @contextmanager
    def stream_get(self, endpoint: str, *, params: Mapping[str, Any] | None = None) -> Iterator[httpx.Response]:
        ctx = f"GET {endpoint}"
        try:
            resp = self._send("GET", endpoint, ctx, params=params, stream=True)
        except httpx.HTTPError as exc:
            raise ApiError(f"HTTP transport error during {ctx}: {self.redact(exc)}") from exc
        try:
            if not 200 <= resp.status_code < 300:
                resp.read()
                self._check_response(resp, ctx)
            yield resp
        finally:
            resp.close()
