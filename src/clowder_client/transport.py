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

from .errors import ApiError, AuthError, redact_secrets
from .models import Profile

MAX_REDIRECTS = 5
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_RETRYABLE_STATUSES = {429, 502, 503, 504}


def _origin(url: str) -> tuple[str, str, int]:
    p = urlparse(url)
    scheme = p.scheme.lower()
    host = (p.hostname or "").lower()
    if p.port is not None:
        port = p.port
    else:
        port = 443 if scheme == "https" else 80
    return (scheme, host, port)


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
    if ca_path:
        if not Path(ca_path).is_file():
            raise ApiError(f"CA bundle file not found: {ca_path}")
        return ssl.create_default_context(cafile=ca_path)
    # Use OpenSSL's default trust store (/etc/ssl/certs) rather than certifi alone,
    # so institutional CAs installed via update-ca-certificates are honoured.
    return ssl.create_default_context()


class ClowderTransport:
    """Thin streaming httpx wrapper that enforces origin-bound auth and redaction."""

    def __init__(self, profile: Profile, *, client: httpx.Client | None = None) -> None:
        self.profile = profile
        self._base_origin = _origin(profile.url)
        self._warned_legacy_key = False
        self._warn_lock = threading.Lock()
        if client is not None:
            self._client = client
            self._owns_client = False
        else:
            timeout = httpx.Timeout(
                connect=profile.connect_timeout,
                read=profile.timeout,
                write=profile.timeout,
                pool=profile.connect_timeout,
            )
            self._client = httpx.Client(
                verify=_build_ssl_context(profile),
                timeout=timeout,
                follow_redirects=False,
                headers={"User-Agent": "scidesktop-clowder-cli/0.1.0"},
            )
            self._owns_client = True

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "ClowderTransport":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def url_for(self, endpoint: str) -> str:
        """Join an API endpoint onto the profile base URL preserving reverse-proxy prefixes."""
        return f"{self.profile.url.rstrip('/')}/{endpoint.lstrip('/')}"

    def _auth_for_origin(
        self,
        target_url: str,
        *,
        use_auth: bool = True,
        extra_headers: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> tuple[dict[str, str], dict[str, Any]]:
        headers = dict(extra_headers or {})
        query = {k: v for k, v in (params or {}).items() if v is not None}
        if not use_auth:
            return headers, query

        # Never forward credentials to a different scheme/host/port.
        if _origin(target_url) != self._base_origin:
            return headers, query

        if self.profile.api_key:
            if self.profile.legacy_key_param:
                with self._warn_lock:
                    if not self._warned_legacy_key:
                        print(
                            "Warning: sending Clowder v1 API key via ?key= query parameter "
                            "(--legacy-key-param). Upgrade server or remove flag to use X-API-Key header.",
                            file=sys.stderr,
                        )
                        self._warned_legacy_key = True
                query["key"] = self.profile.api_key
            else:
                headers["X-API-Key"] = self.profile.api_key
        elif self.profile.token:
            headers["Authorization"] = f"Bearer {self.profile.token}"

        return headers, query

    def _check_response(self, response: httpx.Response, *, context: str) -> None:
        status = response.status_code
        if 200 <= status < 300:
            return
        body = ""
        try:
            body = response.text[:500]
        except Exception:
            body = ""
        body_clean = redact_secrets(body.strip(), self.profile.secrets())
        if status == 401:
            hint = ""
            if self.profile.token and not self.profile.api_key:
                hint = " (bearer token may have expired; obtain a fresh token or use an API key)"
            raise AuthError(f"Authentication failed (HTTP 401) during {context}{hint}: {body_clean}")
        if status == 403:
            raise AuthError(f"Permission denied (HTTP 403) during {context}: {body_clean}")
        if status == 413:
            raise ApiError(
                f"Upload rejected (HTTP 413 Payload Too Large) during {context}. "
                "The server or reverse proxy rejected the request body size; check proxy "
                "client_max_body_size or Clowder max request length.",
                status_code=413,
            )
        raise ApiError(
            f"HTTP {status} during {context}: {body_clean or response.reason_phrase}",
            status_code=status,
        )

    def _safe_redirect_target(self, current_url: str, location: str) -> str:
        next_url = urljoin(current_url, location)
        parsed = urlparse(next_url)
        if parsed.scheme not in ("https", "http"):
            raise ApiError(f"Refusing redirect to unsupported scheme: {parsed.scheme!r}")
        if (
            self._base_origin[0] == "https"
            and parsed.scheme == "http"
            and not self.profile.allow_http
        ):
            raise ApiError("Refusing downgrade redirect from https:// to http://")
        return next_url

    def request(
        self,
        method: str,
        endpoint: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Any = None,
        files: Any = None,
        data: Any = None,
        headers: Mapping[str, str] | None = None,
        use_auth: bool = True,
        allow_404: bool = False,
        retries: int | None = None,
        context: str | None = None,
    ) -> httpx.Response:
        """Perform an HTTP request with origin-safe redirects and GET-only transient retries."""
        verb = method.upper()
        # Never retry non-idempotent POST/PUT uploads after ambiguous failures.
        max_retries = (2 if verb == "GET" else 0) if retries is None else retries
        ctx = context or f"{verb} {endpoint}"

        attempt = 0
        while True:
            current_url = self.url_for(endpoint)
            current_method = verb
            current_params = params
            current_json = json_body
            current_files = files
            current_data = data

            try:
                for hop in range(MAX_REDIRECTS + 1):
                    req_headers, req_params = self._auth_for_origin(
                        current_url,
                        use_auth=use_auth,
                        extra_headers=headers,
                        params=current_params,
                    )
                    resp = self._client.request(
                        current_method,
                        current_url,
                        params=req_params or None,
                        json=current_json,
                        files=current_files,
                        data=current_data,
                        headers=req_headers,
                    )
                    if resp.status_code in _REDIRECT_STATUSES and "location" in resp.headers:
                        if hop >= MAX_REDIRECTS:
                            raise ApiError(f"Too many redirects during {ctx}")
                        location = resp.headers["location"]
                        next_url = self._safe_redirect_target(current_url, location)
                        if resp.status_code in (301, 302, 303) and current_method not in ("GET", "HEAD"):
                            raise ApiError(
                                f"Unexpected redirect (HTTP {resp.status_code}) on {ctx}; "
                                "verify the server URL and reverse-proxy prefix.",
                                status_code=resp.status_code,
                            )
                        if current_files is not None and _origin(next_url) != self._base_origin:
                            raise ApiError(
                                f"Refusing cross-origin redirect during upload ({ctx}).",
                                status_code=resp.status_code,
                            )
                        current_url = next_url
                        current_params = None
                        continue
                    break
            except httpx.TimeoutException as exc:
                msg = redact_secrets(str(exc), self.profile.secrets())
                if attempt < max_retries:
                    attempt += 1
                    time.sleep(0.5 * attempt)
                    continue
                if verb in ("POST", "PUT"):
                    raise ApiError(
                        f"Timed out during {ctx} (upload was NOT retried automatically to avoid "
                        f"duplicate/corrupt uploads; inspect remote dataset before retrying): {msg}"
                    ) from exc
                raise ApiError(f"Request timed out during {ctx}: {msg}") from exc
            except httpx.HTTPError as exc:
                msg = redact_secrets(str(exc), self.profile.secrets())
                if attempt < max_retries:
                    attempt += 1
                    time.sleep(0.5 * attempt)
                    continue
                raise ApiError(f"HTTP transport error during {ctx}: {msg}") from exc

            if resp.status_code in _RETRYABLE_STATUSES and attempt < max_retries:
                attempt += 1
                time.sleep(0.5 * attempt)
                continue

            if allow_404 and resp.status_code == 404:
                return resp
            self._check_response(resp, context=ctx)
            return resp

    def request_json(
        self,
        method: str,
        endpoint: str,
        **kwargs: Any,
    ) -> Any:
        resp = self.request(method, endpoint, **kwargs)
        if kwargs.get("allow_404") and resp.status_code == 404:
            return None
        try:
            return resp.json()
        except ValueError as exc:
            snippet = redact_secrets(resp.text[:200].strip(), self.profile.secrets())
            raise ApiError(
                f"Expected JSON response from {method.upper()} {endpoint}, got: {snippet!r}",
                status_code=resp.status_code,
            ) from exc

    @contextmanager
    def stream_get(
        self,
        endpoint: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        use_auth: bool = True,
        context: str | None = None,
    ) -> Iterator[httpx.Response]:
        """Stream a GET download while safely handling same-origin and cross-origin redirects."""
        ctx = context or f"GET {endpoint}"
        current_url = self.url_for(endpoint)
        current_params = params

        for hop in range(MAX_REDIRECTS + 1):
            req_headers, req_params = self._auth_for_origin(
                current_url,
                use_auth=use_auth,
                extra_headers=headers,
                params=current_params,
            )
            try:
                cm = self._client.stream(
                    "GET",
                    current_url,
                    params=req_params or None,
                    headers=req_headers,
                )
                resp = cm.__enter__()
            except httpx.HTTPError as exc:
                msg = redact_secrets(str(exc), self.profile.secrets())
                raise ApiError(f"HTTP transport error during {ctx}: {msg}") from exc

            if resp.status_code in _REDIRECT_STATUSES and "location" in resp.headers:
                location = resp.headers["location"]
                cm.__exit__(None, None, None)
                if hop >= MAX_REDIRECTS:
                    raise ApiError(f"Too many redirects during {ctx}")
                current_url = self._safe_redirect_target(current_url, location)
                current_params = None
                continue

            try:
                if not (200 <= resp.status_code < 300):
                    resp.read()
                    self._check_response(resp, context=ctx)
                yield resp
                return
            finally:
                cm.__exit__(None, None, None)
