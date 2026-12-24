"""What the Clowder v1 and v2 REST APIs have in common."""

from __future__ import annotations

import hashlib
import mimetypes
import os
import posixpath
from pathlib import Path
from typing import Any

import httpx

from .cleanup import temporary
from .errors import ApiError, ClowderError
from .models import Dataset, RemoteFile, ServerInfo
from .paths import CHUNK_SIZE, make_part_path, sanitize_rel_path, validate_resource_id
from .transport import ClowderTransport


def parse_int(val: Any) -> int | None:
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def optional_str(val: Any) -> str | None:
    return str(val) if val else None


class ClowderAdapter:
    api_version: str
    prefix: str  # API root below the server URL
    # (endpoint, key the JSON must have) in the order they are tried
    probes: tuple[tuple[str, str | None], ...]
    user_path: str
    metadata_suffix: str

    def __init__(self, transport: ClowderTransport) -> None:
        self.transport = transport

    # Requests -----------------------------------------------------------

    def _get(self, path: str, **kwargs: Any) -> Any:
        return self.transport.request_json("GET", self.prefix + path, **kwargs)

    def _post_for_id(self, path: str, label: str, **kwargs: Any) -> str:
        data = self.transport.request_json("POST", self.prefix + path, **kwargs)
        return self._id_from(data, label)

    def _id_from(self, data: Any, label: str) -> str:
        if isinstance(data, dict):
            raw = data.get("id")
            if not raw and isinstance(data.get("ids"), list) and data["ids"]:
                first = data["ids"][0]
                raw = first.get("id") if isinstance(first, dict) else first
            if raw:
                return validate_resource_id(str(raw), f"{label} id")
        raise ApiError(f"Clowder v{self.api_version} did not return an id for the new {label}.")

    @staticmethod
    def _dataset(item: dict[str, Any]) -> Dataset:
        return Dataset(
            id=validate_resource_id(str(item["id"]), "dataset id"),
            name=str(item.get("name", "")),
            description=str(item.get("description", "")),
            created=str(item["created"]) if item.get("created") is not None else None,
        )

    # Server -------------------------------------------------------------

    def probe(self, *, ignore_errors: bool = False, **kwargs: Any) -> dict[str, Any] | None:
        """Return the first status document that shows this API version is served."""
        for path, required_key in self.probes:
            try:
                data = self._get(path, allow_404=True, **kwargs)
            except ClowderError:
                if not ignore_errors:
                    raise
                continue
            if isinstance(data, dict) and (required_key is None or required_key in data):
                return data
        return None

    def _server_version(self, status: dict[str, Any]) -> Any:
        raise NotImplementedError

    def check(self) -> ServerInfo:
        status = self.probe(use_auth=False)
        user = None
        has_credentials = bool(self.transport.profile.secrets())
        if has_credentials:
            me = self._get(self.user_path, allow_404=True)
            if isinstance(me, dict):
                user = me.get("email") or me.get("fullName") or me.get("id")
            if not user:
                self._get("/datasets", params={"limit": 1})
        elif status is None:
            raise ApiError(
                f"Clowder v{self.api_version} status endpoints "
                f"({', '.join(self.prefix + path for path, _ in self.probes)}) were not found at "
                f"{self.transport.profile.url!r}."
            )
        return ServerInfo(
            url=self.transport.profile.url,
            api_version=self.api_version,
            server_version=optional_str(self._server_version(status or {})),
            user=optional_str(user),
            authenticated=has_credentials,
        )

    # Folders ------------------------------------------------------------

    def list_dataset_folders(self, dataset_id: str) -> dict[str, str]:
        """Map each folder id in a dataset to its relative path."""
        raise NotImplementedError

    def _create_folder(self, dataset_id: str, name: str, parent_id: str | None) -> str:
        raise NotImplementedError

    def ensure_folder_path(self, dataset_id: str, rel_path: str, existing: dict[str, str]) -> str:
        """Create the missing folders of ``rel_path``, adding them to ``existing`` (path -> id)."""
        ds_id = validate_resource_id(dataset_id, "dataset id")
        path = sanitize_rel_path(rel_path)
        if path not in existing:
            parent, name = posixpath.split(path)
            parent_id = self.ensure_folder_path(ds_id, parent, existing) if parent else None
            existing[path] = self._create_folder(ds_id, name, parent_id)
        return existing[path]

    # Files --------------------------------------------------------------

    def _blob_path(self, file_id: str) -> str:
        raise NotImplementedError

    def download_file(
        self, file_id: str, dest_path: Path, *, expected_size: int | None = None, version: int | None = None
    ) -> tuple[int, str]:
        """Download to a ``.part`` file, check its size, then move it into place."""
        fid = validate_resource_id(file_id, "file id")
        params = {"version": version} if version is not None else None
        digest = hashlib.sha256()
        written = 0
        with temporary(make_part_path(dest_path)) as part:
            with self.transport.stream_get(self.prefix + self._blob_path(fid), params=params) as resp:
                try:
                    with part.open("wb") as fh:
                        for chunk in resp.iter_bytes(chunk_size=CHUNK_SIZE):
                            fh.write(chunk)
                            digest.update(chunk)
                            written += len(chunk)
                except httpx.HTTPError as exc:
                    raise ApiError(
                        f"Download stream interrupted for file {fid}: {self.transport.redact(exc)}"
                    ) from exc
                content_length = parse_int(resp.headers.get("content-length"))
                if content_length not in (None, written) and not resp.headers.get("content-encoding"):
                    raise ApiError(
                        f"Truncated download for file {fid}: HTTP Content-Length={content_length} "
                        f"bytes, received {written} bytes."
                    )
            if expected_size not in (None, written):
                raise ApiError(
                    f"Download size mismatch for file {fid}: dataset reported {expected_size} "
                    f"bytes, received {written} bytes."
                )
            os.replace(part, dest_path)
        return written, digest.hexdigest()

    def _upload(
        self,
        method: str,
        path: str,
        local_path: Path,
        *,
        field: str = "file",
        params: dict[str, Any] | None = None,
        content_type: str | None = None,
    ) -> RemoteFile:
        content_type = content_type or mimetypes.guess_type(local_path.name)[0] or "application/octet-stream"
        endpoint = self.prefix + path
        with local_path.open("rb") as fh:
            data = self.transport.request_json(
                method,
                endpoint,
                params=params,
                files={field: (local_path.name, fh, content_type)},
                context=f"{method} {endpoint} ({local_path.name})",
            )
        return RemoteFile(
            id=self._id_from(data, "file"),
            filename=local_path.name,
            rel_path=local_path.name,
            size=parse_int(data.get("bytes")) or local_path.stat().st_size,
            version_num=parse_int(data.get("version_num")),
            content_type=content_type,
        )

    # Metadata -----------------------------------------------------------

    def get_dataset_metadata(self, dataset_id: str) -> Any:
        return self._get(f"/datasets/{validate_resource_id(dataset_id, 'dataset id')}{self.metadata_suffix}")

    def get_file_metadata(self, file_id: str) -> Any:
        return self._get(f"/files/{validate_resource_id(file_id, 'file id')}{self.metadata_suffix}")
