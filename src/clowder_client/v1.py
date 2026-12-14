"""Clowder v1 (Scala/Play, /api/...) client adapter."""

from __future__ import annotations

import hashlib
import mimetypes
import os
import posixpath
from pathlib import Path
from typing import Any

import httpx

from .errors import ApiError, AuthError, redact_secrets
from .models import Collection, Dataset, RemoteFile, RemoteFolder, ServerInfo, Space
from .paths import (
    CHUNK_SIZE,
    make_part_path,
    sanitize_rel_path,
    sanitize_segment,
    validate_resource_id,
)
from .transport import ClowderTransport


def _parse_int(val: Any) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


class ClowderV1Client:
    """Adapter for NCSA Clowder v1 REST API (/api/...)."""

    api_version = "1"

    def __init__(self, transport: ClowderTransport) -> None:
        self.transport = transport

    def check(self) -> ServerInfo:
        server_version: str | None = None
        verified_v1 = False
        status_data = self.transport.request_json(
            "GET", "/api/status", use_auth=False, allow_404=True, context="GET /api/status"
        )
        if isinstance(status_data, dict):
            verified_v1 = True
            ver = status_data.get("version")
            if isinstance(ver, dict):
                server_version = str(ver.get("id") or ver.get("branch") or "") or None
            elif ver is not None:
                server_version = str(ver)
        else:
            ver_data = self.transport.request_json(
                "GET", "/api/version", use_auth=False, allow_404=True, context="GET /api/version"
            )
            if isinstance(ver_data, dict):
                verified_v1 = True
                server_version = str(ver_data.get("version") or ver_data.get("id") or "") or None

        user: str | None = None
        authenticated = False
        if self.transport.profile.api_key or self.transport.profile.token:
            me = self.transport.request_json("GET", "/api/me", allow_404=True, context="GET /api/me")
            if isinstance(me, dict) and (me.get("id") or me.get("email") or me.get("fullName")):
                user = str(me.get("email") or me.get("fullName") or me.get("id"))
                authenticated = True
                verified_v1 = True
            else:
                self.transport.request_json(
                    "GET", "/api/datasets", params={"limit": 1}, context="GET /api/datasets"
                )
                authenticated = True
                verified_v1 = True

        if not verified_v1:
            raise ApiError(
                f"Clowder v1 status endpoints (/api/status, /api/version) were not found at "
                f"{self.transport.profile.url!r}."
            )

        return ServerInfo(
            url=self.transport.profile.url,
            api_version=self.api_version,
            server_version=server_version,
            user=user,
            authenticated=authenticated,
        )

    def list_spaces(self, *, limit: int = 100) -> list[Space]:
        data = self.transport.request_json(
            "GET", "/api/spaces", params={"limit": limit}, context="GET /api/spaces"
        )
        if not isinstance(data, list):
            raise ApiError("Unexpected response from Clowder v1 /api/spaces (expected JSON list).")
        return [
            Space(
                id=validate_resource_id(str(item["id"]), "space id"),
                name=str(item.get("name", "")),
                description=str(item.get("description", "")),
            )
            for item in data
            if isinstance(item, dict) and item.get("id")
        ][:limit]

    def list_collections(self, *, space_id: str | None = None, limit: int = 100) -> list[Collection]:
        if space_id:
            sid = validate_resource_id(space_id, "space id")
            endpoint = f"/api/spaces/{sid}/collections"
        else:
            endpoint = "/api/collections"
        data = self.transport.request_json(
            "GET", endpoint, params={"limit": limit}, context=f"GET {endpoint}"
        )
        if not isinstance(data, list):
            raise ApiError(f"Unexpected response from Clowder v1 {endpoint} (expected JSON list).")
        return [
            Collection(
                id=validate_resource_id(str(item["id"]), "collection id"),
                name=str(item.get("name", "")),
                description=str(item.get("description", "")),
            )
            for item in data
            if isinstance(item, dict) and item.get("id")
        ][:limit]

    def list_datasets(
        self,
        *,
        space_id: str | None = None,
        collection_id: str | None = None,
        limit: int = 100,
    ) -> list[Dataset]:
        if space_id and collection_id:
            raise ApiError("Specify at most one of --space or --collection when listing Clowder v1 datasets.")
        if space_id:
            sid = validate_resource_id(space_id, "space id")
            endpoint = f"/api/spaces/{sid}/datasets"
            data = self.transport.request_json(
                "GET", endpoint, params={"limit": limit}, context=f"GET {endpoint}"
            )
            return self._parse_datasets(data, endpoint)[:limit]
        if collection_id:
            cid = validate_resource_id(collection_id, "collection id")
            endpoint = f"/api/collections/{cid}/datasets"
            data = self.transport.request_json("GET", endpoint, context=f"GET {endpoint}")
            return self._parse_datasets(data, endpoint)[:limit]

        # Paginate /api/datasets using date cursor. In upstream Clowder v1
        # Datasets.scala: `listAccess(d, nextPage=(w=="a"), ...)`, so `when=a`
        # requests the next (older) page.
        page_size = max(1, min(int(limit), 500))
        results: list[Dataset] = []
        seen_ids: set[str] = set()
        cursor_date: str | None = None

        while len(results) < limit:
            req_limit = min(page_size, limit - len(results))
            params: dict[str, Any] = {"limit": req_limit}
            if cursor_date:
                params["when"] = "a"
                params["date"] = cursor_date
            data = self.transport.request_json(
                "GET", "/api/datasets", params=params, context="GET /api/datasets"
            )
            batch = self._parse_datasets(data, "/api/datasets")
            if not batch:
                break
            added = 0
            for ds in batch:
                if ds.id not in seen_ids:
                    seen_ids.add(ds.id)
                    results.append(ds)
                    added += 1
            if added == 0:
                break
            last_created = batch[-1].created
            if not last_created or last_created == cursor_date:
                break
            cursor_date = last_created

        return results[:limit]

    @staticmethod
    def _parse_datasets(data: Any, endpoint: str) -> list[Dataset]:
        if not isinstance(data, list):
            raise ApiError(f"Unexpected response from Clowder v1 {endpoint} (expected JSON list).")
        out: list[Dataset] = []
        for item in data:
            if not isinstance(item, dict) or not item.get("id"):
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
            "GET", f"/api/datasets/{ds_id}", context=f"GET /api/datasets/{ds_id}"
        )
        if not isinstance(data, dict) or not data.get("id"):
            raise ApiError(f"Unexpected dataset payload for Clowder v1 dataset {ds_id!r}.")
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
        del license_id
        payload: dict[str, Any] = {"name": name, "description": description}
        if space_id:
            payload["space"] = [validate_resource_id(space_id, "space id")]
        if collection_id:
            payload["collection"] = [validate_resource_id(collection_id, "collection id")]
        data = self.transport.request_json(
            "POST",
            "/api/datasets/createempty",
            json_body=payload,
            context="POST /api/datasets/createempty",
        )
        if not isinstance(data, dict) or not data.get("id"):
            raise ApiError("Clowder v1 createempty did not return a dataset id.")
        return Dataset(
            id=validate_resource_id(str(data["id"]), "dataset id"),
            name=name,
            description=description,
        )

    def list_dataset_folders(self, dataset_id: str) -> list[RemoteFolder]:
        """List all folders in a Clowder v1 dataset.

        Note: In Clowder v1 ``GET /api/datasets/{id}/folders`` requires
        ``AddResourceToDataset`` permission and returns ``[{"id": ..., "name": "/a/b"}]``.
        """
        ds_id = validate_resource_id(dataset_id, "dataset id")
        data = self.transport.request_json(
            "GET",
            f"/api/datasets/{ds_id}/folders",
            context=f"GET /api/datasets/{ds_id}/folders",
        )
        if not isinstance(data, list):
            raise ApiError("Unexpected response from Clowder v1 dataset folders endpoint.")
        folders: list[RemoteFolder] = []
        for item in data:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            fid = validate_resource_id(str(item["id"]), "folder id")
            raw_name = str(item.get("name", ""))
            norm_path = sanitize_rel_path(raw_name)
            leaf = posixpath.basename(norm_path)
            parent = validate_resource_id(str(item["parentId"]), "parent folder id") if item.get("parentId") else None
            folders.append(
                RemoteFolder(
                    id=fid,
                    name=leaf,
                    rel_path=norm_path,
                    parent_id=parent,
                )
            )
        return folders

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
        parent_id = ds_id
        parent_type = "dataset"
        accum: list[str] = []

        for part in parts:
            accum.append(part)
            prefix = posixpath.join(*accum)
            if prefix in existing_folders:
                parent_id = existing_folders[prefix]
                parent_type = "folder"
                continue
            data = self.transport.request_json(
                "POST",
                f"/api/datasets/{ds_id}/newFolder",
                json_body={"name": part, "parentId": parent_id, "parentType": parent_type},
                context=f"POST /api/datasets/{ds_id}/newFolder",
            )
            if not isinstance(data, dict) or not data.get("id"):
                raise ApiError(f"Clowder v1 newFolder did not return an id for {prefix!r}.")
            fid = validate_resource_id(str(data["id"]), "folder id")
            existing_folders[prefix] = fid
            parent_id = fid
            parent_type = "folder"

        return parent_id

    def list_dataset_files(self, dataset_id: str) -> list[RemoteFile]:
        ds_id = validate_resource_id(dataset_id, "dataset id")
        folder_path_by_id: dict[str, str] = {}
        try:
            for folder in self.list_dataset_folders(ds_id):
                folder_path_by_id[folder.id] = folder.rel_path
        except AuthError:
            # Read-only viewers lack AddResourceToDataset required by /folders;
            # fall back to the immediate leaf folder name on each file record.
            pass
        except ApiError as exc:
            if exc.status_code != 404:
                raise

        data = self.transport.request_json(
            "GET",
            f"/api/datasets/{ds_id}/files",
            params={"max": -1},
            context=f"GET /api/datasets/{ds_id}/files",
        )
        if not isinstance(data, list):
            raise ApiError("Unexpected response from Clowder v1 dataset files endpoint.")

        files: list[RemoteFile] = []
        for item in data:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            fid = validate_resource_id(str(item["id"]), "file id")
            filename = sanitize_segment(str(item.get("filename") or item.get("name") or ""))
            folder_id: str | None = None
            folder_rel: str | None = None

            raw_folder = item.get("folders")
            if isinstance(raw_folder, dict):
                folder_id = (
                    validate_resource_id(str(raw_folder["id"]), "folder id")
                    if raw_folder.get("id")
                    else None
                )
                if folder_id and folder_id in folder_path_by_id:
                    folder_rel = folder_path_by_id[folder_id]
                elif raw_folder.get("name"):
                    folder_rel = sanitize_rel_path(str(raw_folder["name"]))
            elif item.get("folder_id") or item.get("folderId"):
                folder_id = validate_resource_id(
                    str(item.get("folder_id") or item.get("folderId")), "folder id"
                )
                folder_rel = folder_path_by_id.get(folder_id)

            rel_path = posixpath.join(folder_rel, filename) if folder_rel else filename
            files.append(
                RemoteFile(
                    id=fid,
                    filename=filename,
                    rel_path=sanitize_rel_path(rel_path),
                    size=_parse_int(item.get("size")),
                    folder_id=folder_id,
                    content_type=str(item.get("contentType")) if item.get("contentType") else None,
                    created=str(item.get("date-created")) if item.get("date-created") else None,
                )
            )
        return files

    def download_file(
        self,
        file_id: str,
        dest_path: Path,
        *,
        expected_size: int | None = None,
        version: int | None = None,
    ) -> tuple[int, str]:
        del version
        fid = validate_resource_id(file_id, "file id")
        part = make_part_path(dest_path)
        digest = hashlib.sha256()
        written = 0
        try:
            with self.transport.stream_get(
                f"/api/files/{fid}/blob",
                context=f"GET /api/files/{fid}/blob",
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
        ds_id = validate_resource_id(dataset_id, "dataset id")
        content_type = mimetypes.guess_type(local_path.name)[0] or "application/octet-stream"
        params: dict[str, Any] = {"extract": "true" if extract else "false"}
        if folder_id:
            params["folder_id"] = validate_resource_id(folder_id, "folder id")
        with local_path.open("rb") as fh:
            data = self.transport.request_json(
                "POST",
                f"/api/uploadToDataset/{ds_id}",
                params=params,
                files={"File": (local_path.name, fh, content_type)},
                context=f"POST /api/uploadToDataset/{ds_id} ({local_path.name})",
            )
        file_id: str | None = None
        if isinstance(data, dict):
            if data.get("id"):
                file_id = validate_resource_id(str(data["id"]), "file id")
            elif isinstance(data.get("ids"), list) and data["ids"]:
                first = data["ids"][0]
                raw_fid = first["id"] if isinstance(first, dict) else first
                file_id = validate_resource_id(str(raw_fid), "file id")
        if not file_id:
            raise ApiError(f"Clowder v1 uploadToDataset did not return a file id for {local_path.name!r}.")
        return RemoteFile(
            id=file_id,
            filename=local_path.name,
            rel_path=local_path.name,
            size=local_path.stat().st_size,
            folder_id=folder_id,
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
        del file_id, local_path, dataset_id, content_type
        raise ApiError(
            "Clowder v1 does not support in-place file versioning. "
            "Use --on-conflict skip (default) or --on-conflict duplicate."
        )

    def get_dataset_metadata(self, dataset_id: str) -> Any:
        ds_id = validate_resource_id(dataset_id, "dataset id")
        return self.transport.request_json(
            "GET",
            f"/api/datasets/{ds_id}/metadata.jsonld",
            context=f"GET /api/datasets/{ds_id}/metadata.jsonld",
        )

    def get_file_metadata(self, file_id: str) -> Any:
        fid = validate_resource_id(file_id, "file id")
        return self.transport.request_json(
            "GET",
            f"/api/files/{fid}/metadata.jsonld",
            context=f"GET /api/files/{fid}/metadata.jsonld",
        )
