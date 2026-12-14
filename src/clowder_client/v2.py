"""Clowder v2 (Python/FastAPI, /api/v2/...) client adapter."""

from __future__ import annotations

import hashlib
import mimetypes
import os
import posixpath
from collections import deque
from pathlib import Path
from typing import Any

import httpx

from .errors import ApiError, redact_secrets
from .models import Collection, Dataset, RemoteFile, RemoteFolder, ServerInfo, Space
from .paths import (
    CHUNK_SIZE,
    make_part_path,
    sanitize_rel_path,
    sanitize_segment,
    validate_resource_id,
)
from .transport import ClowderTransport

DEFAULT_PAGE_SIZE = 100
DEFAULT_V2_LICENSE_ID = "CC BY"


def _parse_int(val: Any) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _extract_paged(payload: Any, endpoint: str) -> tuple[list[dict[str, Any]], int | None]:
    """Tolerate both Clowder v2 {metadata, data} envelopes and bare list responses."""
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)], None
    if isinstance(payload, dict) and isinstance(payload.get("data"), list):
        items = [x for x in payload["data"] if isinstance(x, dict)]
        meta = payload.get("metadata")
        total: int | None = None
        if isinstance(meta, dict):
            total = _parse_int(meta.get("total_count"))
        return items, total
    raise ApiError(f"Unexpected response shape from Clowder v2 {endpoint}.")


class ClowderV2Client:
    """Adapter for NCSA Clowder v2 REST API (/api/v2/...)."""

    api_version = "2"

    def __init__(self, transport: ClowderTransport) -> None:
        self.transport = transport

    def _paginate(
        self,
        endpoint: str,
        *,
        params: dict[str, Any] | None = None,
        max_items: int | None = None,
        page_size: int = DEFAULT_PAGE_SIZE,
    ) -> list[dict[str, Any]]:
        collected: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        skip = 0
        base_params = dict(params or {})

        while True:
            req_limit = page_size
            if max_items is not None:
                remaining = max_items - len(collected)
                if remaining <= 0:
                    break
                req_limit = min(page_size, remaining)
            req_params = {**base_params, "skip": skip, "limit": req_limit}
            payload = self.transport.request_json(
                "GET", endpoint, params=req_params, context=f"GET {endpoint}"
            )
            items, total_count = _extract_paged(payload, endpoint)
            if not items:
                break
            added = 0
            for item in items:
                item_id = item.get("id")
                if item_id is not None:
                    sid = str(item_id)
                    if sid in seen_ids:
                        continue
                    seen_ids.add(sid)
                collected.append(item)
                added += 1
            if added == 0:
                break
            skip += len(items)
            if total_count is not None and skip >= total_count:
                break
        return collected[:max_items] if max_items is not None else collected

    def check(self) -> ServerInfo:
        server_version: str | None = None
        verified_v2 = False
        status_data = self.transport.request_json(
            "GET", "/api/v2/status", use_auth=False, allow_404=True, context="GET /api/v2/status"
        )
        if isinstance(status_data, dict):
            verified_v2 = True
            ver = status_data.get("version") or status_data.get("clowder_version")
            if ver is not None:
                server_version = str(ver)
        else:
            openapi_data = self.transport.request_json(
                "GET",
                "/api/v2/openapi.json",
                use_auth=False,
                allow_404=True,
                context="GET /api/v2/openapi.json",
            )
            if isinstance(openapi_data, dict) and "openapi" in openapi_data:
                verified_v2 = True
                info_obj = openapi_data.get("info")
                if isinstance(info_obj, dict) and info_obj.get("version"):
                    server_version = str(info_obj["version"])

        user: str | None = None
        authenticated = False
        if self.transport.profile.api_key or self.transport.profile.token:
            prof = self.transport.request_json(
                "GET",
                "/api/v2/users/profile",
                allow_404=True,
                context="GET /api/v2/users/profile",
            )
            if isinstance(prof, dict) and (prof.get("email") or prof.get("id")):
                user = str(prof.get("email") or prof.get("id"))
                authenticated = True
                verified_v2 = True
            else:
                self.transport.request_json(
                    "GET",
                    "/api/v2/datasets",
                    params={"skip": 0, "limit": 1},
                    context="GET /api/v2/datasets",
                )
                authenticated = True
                verified_v2 = True

        if not verified_v2:
            raise ApiError(
                f"Clowder v2 status endpoints (/api/v2/status, /api/v2/openapi.json) were not "
                f"found at {self.transport.profile.url!r}."
            )

        return ServerInfo(
            url=self.transport.profile.url,
            api_version=self.api_version,
            server_version=server_version,
            user=user,
            authenticated=authenticated,
        )

    def list_spaces(self, *, limit: int = 100) -> list[Space]:
        del limit
        raise ApiError("Clowder v2 does not have Spaces (Spaces are a Clowder v1 concept).")

    def list_collections(self, *, space_id: str | None = None, limit: int = 100) -> list[Collection]:
        del space_id, limit
        raise ApiError("Clowder v2 does not have Collections (Collections are a Clowder v1 concept).")

    def list_datasets(
        self,
        *,
        space_id: str | None = None,
        collection_id: str | None = None,
        limit: int = 100,
    ) -> list[Dataset]:
        if space_id or collection_id:
            raise ApiError(
                "Clowder v2 does not support --space or --collection filters "
                "(Spaces and Collections exist only in Clowder v1)."
            )
        items = self._paginate("/api/v2/datasets", max_items=limit)
        out: list[Dataset] = []
        for item in items:
            if not item.get("id"):
                continue
            out.append(
                Dataset(
                    id=validate_resource_id(str(item["id"]), "dataset id"),
                    name=str(item.get("name", "")),
                    description=str(item.get("description", "")),
                    created=str(item.get("created")) if item.get("created") is not None else None,
                )
            )
        return out

    def get_dataset(self, dataset_id: str) -> Dataset:
        ds_id = validate_resource_id(dataset_id, "dataset id")
        data = self.transport.request_json(
            "GET", f"/api/v2/datasets/{ds_id}", context=f"GET /api/v2/datasets/{ds_id}"
        )
        if not isinstance(data, dict) or not data.get("id"):
            raise ApiError(f"Unexpected dataset payload for Clowder v2 dataset {ds_id!r}.")
        return Dataset(
            id=validate_resource_id(str(data["id"]), "dataset id"),
            name=str(data.get("name", "")),
            description=str(data.get("description", "")),
            created=str(data.get("created")) if data.get("created") is not None else None,
        )

    def create_dataset(
        self,
        name: str,
        description: str = "",
        *,
        space_id: str | None = None,
        collection_id: str | None = None,
        license_id: str | None = None,
    ) -> Dataset:
        if space_id or collection_id:
            raise ApiError("Clowder v2 does not support --space or --collection on dataset creation.")
        eff_license = license_id if license_id is not None else DEFAULT_V2_LICENSE_ID
        data = self.transport.request_json(
            "POST",
            "/api/v2/datasets",
            params={"license_id": eff_license},
            json_body={"name": name, "description": description},
            context="POST /api/v2/datasets",
        )
        if not isinstance(data, dict) or not data.get("id"):
            raise ApiError("Clowder v2 POST /api/v2/datasets did not return a dataset id.")
        return Dataset(
            id=validate_resource_id(str(data["id"]), "dataset id"),
            name=str(data.get("name", name)),
            description=str(data.get("description", description)),
            created=str(data.get("created")) if data.get("created") is not None else None,
        )

    def list_dataset_folders(self, dataset_id: str) -> list[RemoteFolder]:
        """Recursively list folders in a Clowder v2 dataset and reconstruct paths from parent_folder."""
        ds_id = validate_resource_id(dataset_id, "dataset id")
        raw_by_id: dict[str, tuple[str, str | None]] = {}
        queried_parents: set[str | None] = set()
        queue: deque[str | None] = deque([None])

        while queue:
            parent_id = queue.popleft()
            if parent_id in queried_parents:
                continue
            queried_parents.add(parent_id)
            params = {"parent_folder": parent_id} if parent_id is not None else None
            items = self._paginate(f"/api/v2/datasets/{ds_id}/folders", params=params)
            for item in items:
                raw_fid = item.get("id")
                if not raw_fid:
                    continue
                fid = validate_resource_id(str(raw_fid), "folder id")
                name = sanitize_segment(str(item.get("name") or ""))
                item_parent = (
                    validate_resource_id(str(item["parent_folder"]), "parent folder id")
                    if item.get("parent_folder")
                    else None
                )
                raw_by_id[fid] = (name, item_parent)
                if fid not in queried_parents:
                    queue.append(fid)

        # Build full relative paths from parent_folder links (cycle-guarded), so
        # both parent-filtered and unfiltered server responses produce exact trees.
        resolved_paths: dict[str, str] = {}

        def _path_for(fid: str) -> str:
            if fid in resolved_paths:
                return resolved_paths[fid]
            chain: list[str] = []
            seen: set[str] = set()
            cur: str | None = fid
            while cur is not None and cur in raw_by_id and cur not in seen:
                seen.add(cur)
                nm, parent = raw_by_id[cur]
                chain.append(nm)
                cur = parent
            chain.reverse()
            rel = sanitize_rel_path(posixpath.join(*chain))
            resolved_paths[fid] = rel
            return rel

        return [
            RemoteFolder(
                id=fid,
                name=name,
                rel_path=_path_for(fid),
                parent_id=parent_id,
            )
            for fid, (name, parent_id) in raw_by_id.items()
        ]

    def ensure_folder_path(
        self,
        dataset_id: str,
        rel_folder_path: str,
        existing_folders: dict[str, str],
    ) -> str:
        ds_id = validate_resource_id(dataset_id, "dataset id")
        norm = sanitize_rel_path(rel_folder_path)
        if norm in existing_folders:
            return existing_folders[norm]

        parts = norm.split("/")
        parent_id: str | None = None
        accum: list[str] = []

        for part in parts:
            accum.append(part)
            prefix = posixpath.join(*accum)
            if prefix in existing_folders:
                parent_id = existing_folders[prefix]
                continue
            body: dict[str, Any] = {"name": part}
            if parent_id is not None:
                body["parent_folder"] = parent_id
            data = self.transport.request_json(
                "POST",
                f"/api/v2/datasets/{ds_id}/folders",
                json_body=body,
                context=f"POST /api/v2/datasets/{ds_id}/folders",
            )
            if not isinstance(data, dict) or not data.get("id"):
                raise ApiError(f"Clowder v2 folder creation did not return an id for {prefix!r}.")
            fid = validate_resource_id(str(data["id"]), "folder id")
            existing_folders[prefix] = fid
            parent_id = fid

        assert parent_id is not None
        return parent_id

    def list_dataset_files(self, dataset_id: str) -> list[RemoteFile]:
        ds_id = validate_resource_id(dataset_id, "dataset id")
        folder_path_by_id = {f.id: f.rel_path for f in self.list_dataset_folders(ds_id)}
        items = self._paginate(f"/api/v2/datasets/{ds_id}/files")
        files: list[RemoteFile] = []
        for item in items:
            raw_fid = item.get("id")
            if not raw_fid:
                continue
            fid = validate_resource_id(str(raw_fid), "file id")
            filename = sanitize_segment(str(item.get("name") or item.get("filename") or ""))
            folder_id = (
                validate_resource_id(str(item["folder_id"]), "folder id")
                if item.get("folder_id")
                else None
            )
            folder_rel = folder_path_by_id.get(folder_id) if folder_id else None
            if folder_id and folder_rel is None:
                folder_rel = self._resolve_folder_path(folder_id)
                if folder_rel:
                    folder_path_by_id[folder_id] = folder_rel

            rel_path = posixpath.join(folder_rel, filename) if folder_rel else filename
            ct_raw = item.get("content_type")
            if isinstance(ct_raw, dict):
                content_type = str(ct_raw.get("content_type") or "") or None
            elif ct_raw is not None:
                content_type = str(ct_raw)
            else:
                content_type = None

            files.append(
                RemoteFile(
                    id=fid,
                    filename=filename,
                    rel_path=sanitize_rel_path(rel_path),
                    size=_parse_int(item.get("bytes") if item.get("bytes") is not None else item.get("size")),
                    folder_id=folder_id,
                    version_num=_parse_int(item.get("version_num")),
                    version_id=str(item["version_id"]) if item.get("version_id") else None,
                    content_type=content_type,
                    created=str(item.get("created")) if item.get("created") else None,
                )
            )
        return files

    def _resolve_folder_path(self, folder_id: str) -> str | None:
        fid = validate_resource_id(folder_id, "folder id")
        data = self.transport.request_json(
            "GET",
            f"/api/v2/folders/{fid}/path",
            allow_404=True,
            context=f"GET /api/v2/folders/{fid}/path",
        )
        if not isinstance(data, list) or not data:
            return None
        parts: list[str] = []
        for elem in data:
            if isinstance(elem, dict) and elem.get("folder_name"):
                parts.append(sanitize_segment(str(elem["folder_name"])))
            elif isinstance(elem, dict) and elem.get("name"):
                parts.append(sanitize_segment(str(elem["name"])))
        return posixpath.join(*parts) if parts else None

    def download_file(
        self,
        file_id: str,
        dest_path: Path,
        *,
        expected_size: int | None = None,
        version: int | None = None,
    ) -> tuple[int, str]:
        fid = validate_resource_id(file_id, "file id")
        part = make_part_path(dest_path)
        digest = hashlib.sha256()
        written = 0
        params = {"version": version} if version is not None else None
        try:
            with self.transport.stream_get(
                f"/api/v2/files/{fid}",
                params=params,
                context=f"GET /api/v2/files/{fid}",
            ) as resp:
                content_length = _parse_int(resp.headers.get("content-length"))
                is_encoded = bool(resp.headers.get("content-encoding"))
                try:
                    with part.open("wb") as fh:
                        for chunk in resp.iter_bytes(chunk_size=CHUNK_SIZE):
                            if not chunk:
                                continue
                            fh.write(chunk)
                            digest.update(chunk)
                            written += len(chunk)
                except httpx.HTTPError as exc:
                    msg = redact_secrets(str(exc), self.transport.profile.secrets())
                    raise ApiError(f"Download stream interrupted for file {fid}: {msg}") from exc
                if content_length is not None and not is_encoded and written != content_length:
                    raise ApiError(
                        f"Truncated download for file {fid}: HTTP Content-Length={content_length} "
                        f"bytes, received {written} bytes."
                    )
                if expected_size is not None and written != expected_size:
                    raise ApiError(
                        f"Download size mismatch for file {fid}: dataset reported {expected_size} "
                        f"bytes, received {written} bytes."
                    )
            os.replace(part, dest_path)
        except BaseException:
            part.unlink(missing_ok=True)
            raise
        return written, digest.hexdigest()

    def upload_file(
        self,
        dataset_id: str,
        local_path: Path,
        *,
        folder_id: str | None = None,
        extract: bool = True,
    ) -> RemoteFile:
        del extract
        ds_id = validate_resource_id(dataset_id, "dataset id")
        content_type = mimetypes.guess_type(local_path.name)[0] or "application/octet-stream"
        params = {"folder_id": validate_resource_id(folder_id, "folder id")} if folder_id else None
        with local_path.open("rb") as fh:
            data = self.transport.request_json(
                "POST",
                f"/api/v2/datasets/{ds_id}/files",
                params=params,
                files={"file": (local_path.name, fh, content_type)},
                context=f"POST /api/v2/datasets/{ds_id}/files ({local_path.name})",
            )
        if not isinstance(data, dict) or not data.get("id"):
            raise ApiError(f"Clowder v2 file upload did not return a file id for {local_path.name!r}.")
        return RemoteFile(
            id=validate_resource_id(str(data["id"]), "file id"),
            filename=str(data.get("name", local_path.name)),
            rel_path=local_path.name,
            size=_parse_int(data.get("bytes")) or local_path.stat().st_size,
            folder_id=validate_resource_id(str(data["folder_id"]), "folder id")
            if data.get("folder_id")
            else folder_id,
            version_num=_parse_int(data.get("version_num")),
            version_id=str(data["version_id"]) if data.get("version_id") else None,
            content_type=content_type,
        )

    def update_file_version(
        self,
        file_id: str,
        local_path: Path,
        *,
        dataset_id: str | None = None,
        content_type: str | None = None,
    ) -> RemoteFile:
        fid = validate_resource_id(file_id, "file id")
        eff_ct = content_type or mimetypes.guess_type(local_path.name)[0] or "application/octet-stream"
        params = {"dataset_id": validate_resource_id(dataset_id, "dataset id")} if dataset_id else None
        with local_path.open("rb") as fh:
            data = self.transport.request_json(
                "PUT",
                f"/api/v2/files/{fid}",
                params=params,
                files={"file": (local_path.name, fh, eff_ct)},
                context=f"PUT /api/v2/files/{fid} ({local_path.name})",
            )
        if not isinstance(data, dict) or not data.get("id"):
            raise ApiError(f"Clowder v2 file update did not return a file id for {local_path.name!r}.")
        return RemoteFile(
            id=validate_resource_id(str(data["id"]), "file id"),
            filename=str(data.get("name", local_path.name)),
            rel_path=local_path.name,
            size=_parse_int(data.get("bytes")) or local_path.stat().st_size,
            folder_id=validate_resource_id(str(data["folder_id"]), "folder id")
            if data.get("folder_id")
            else None,
            version_num=_parse_int(data.get("version_num")),
            version_id=str(data["version_id"]) if data.get("version_id") else None,
            content_type=eff_ct,
        )

    def get_dataset_metadata(self, dataset_id: str) -> Any:
        ds_id = validate_resource_id(dataset_id, "dataset id")
        return self.transport.request_json(
            "GET",
            f"/api/v2/datasets/{ds_id}/metadata",
            context=f"GET /api/v2/datasets/{ds_id}/metadata",
        )

    def get_file_metadata(self, file_id: str) -> Any:
        fid = validate_resource_id(file_id, "file id")
        return self.transport.request_json(
            "GET",
            f"/api/v2/files/{fid}/metadata",
            context=f"GET /api/v2/files/{fid}/metadata",
        )
