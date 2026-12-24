"""Clowder v2 (Python/FastAPI, /api/v2/...) client adapter."""

from __future__ import annotations

import posixpath
from pathlib import Path
from typing import Any

from .adapter import ClowderAdapter, optional_str, parse_int
from .errors import ApiError, AuthError
from .models import Dataset, Group, RemoteFile
from .paths import sanitize_rel_path, sanitize_segment, validate_resource_id

PAGE_SIZE = 100
DEFAULT_LICENSE_ID = "CC BY"


class ClowderV2Client(ClowderAdapter):
    """Adapter for NCSA Clowder v2 REST API (/api/v2/...)."""

    api_version = "2"
    prefix = "/api/v2"
    probes = (("/status", None), ("/openapi.json", "openapi"))
    user_path = "/users/profile"
    metadata_suffix = "/metadata"

    def _server_version(self, status: dict[str, Any]) -> Any:
        info = status.get("info")
        openapi_version = info.get("version") if isinstance(info, dict) else None
        return status.get("version") or status.get("clowder_version") or openapi_version

    def _paginate(self, path: str, *, max_items: int | None = None, **params: Any) -> list[dict[str, Any]]:
        """Collect every page, from {metadata, data} envelopes or bare lists."""
        found: dict[str, dict[str, Any]] = {}
        skip = 0
        while max_items is None or len(found) < max_items:
            limit = PAGE_SIZE if max_items is None else min(PAGE_SIZE, max_items - len(found))
            payload = self._get(path, params={**params, "skip": skip, "limit": limit})
            total = None
            if isinstance(payload, dict):
                total = parse_int((payload.get("metadata") or {}).get("total_count"))
                payload = payload.get("data")
            if not isinstance(payload, list):
                raise ApiError(f"Unexpected response shape from Clowder v2 {self.prefix}{path}.")
            known = len(found)
            for item in payload:
                if isinstance(item, dict) and item.get("id"):
                    found.setdefault(str(item["id"]), item)
            skip += len(payload)
            if len(found) == known or (total is not None and skip >= total):
                break
        return list(found.values())[:max_items]

    def list_spaces(self, *, limit: int = 100) -> list[Group]:
        raise ApiError("Clowder v2 does not have Spaces (Spaces are a Clowder v1 concept).")

    def list_collections(self, *, space_id: str | None = None, limit: int = 100) -> list[Group]:
        raise ApiError("Clowder v2 does not have Collections (Collections are a Clowder v1 concept).")

    def list_datasets(
        self, *, space_id: str | None = None, collection_id: str | None = None, limit: int = 100
    ) -> list[Dataset]:
        if space_id or collection_id:
            raise ApiError(
                "Clowder v2 does not support --space or --collection filters "
                "(Spaces and Collections exist only in Clowder v1)."
            )
        return [self._dataset(item) for item in self._paginate("/datasets", max_items=limit)]

    def create_dataset(
        self,
        name: str,
        description: str = "",
        *,
        space_id: str | None = None,
        collection_id: str | None = None,
        license_id: str | None = None,
    ) -> str:
        if space_id or collection_id:
            raise ApiError("Clowder v2 does not support --space or --collection on dataset creation.")
        return self._post_for_id(
            "/datasets",
            "dataset",
            params={"license_id": DEFAULT_LICENSE_ID if license_id is None else license_id},
            json_body={"name": name, "description": description},
        )

    def list_dataset_folders(self, dataset_id: str) -> dict[str, str]:
        """Walk the folder tree and map folder ids to paths.

        Servers leave ``parent_folder`` out of the listing, so it defaults to the
        folder that was asked for.
        """
        ds_id = validate_resource_id(dataset_id, "dataset id")
        folders: dict[str, tuple[str, str | None]] = {}
        pending: list[str | None] = [None]  # grows as folders are found
        for parent in pending:
            params = {"parent_folder": parent} if parent else {}
            for item in self._paginate(f"/datasets/{ds_id}/folders", **params):
                fid = validate_resource_id(str(item["id"]), "folder id")
                if fid not in folders:
                    folders[fid] = (sanitize_segment(str(item.get("name") or "")), item.get("parent_folder", parent))
                    pending.append(fid)

        def path_of(fid: str | None) -> str:
            names: list[str] = []
            seen: set[str] = set()
            while fid in folders and fid not in seen:
                seen.add(fid)
                name, fid = folders[fid]
                names.insert(0, name)
            return sanitize_rel_path("/".join(names))

        return {fid: path_of(fid) for fid in folders}

    def _create_folder(self, dataset_id: str, name: str, parent_id: str | None) -> str:
        body = {"name": name, **({"parent_folder": parent_id} if parent_id else {})}
        return self._post_for_id(f"/datasets/{dataset_id}/folders", "folder", json_body=body)

    def _lookup_folder_path(self, folder_id: str) -> str:
        data = self._get(f"/folders/{folder_id}/path", allow_404=True)
        names = [e.get("folder_name") or e.get("name") for e in data or [] if isinstance(e, dict)]
        return "/".join(sanitize_segment(str(name)) for name in names if name)

    def list_dataset_files(self, dataset_id: str) -> list[RemoteFile]:
        ds_id = validate_resource_id(dataset_id, "dataset id")
        folder_paths = self.list_dataset_folders(ds_id)
        files: list[RemoteFile] = []
        for item in self._paginate(f"/datasets/{ds_id}/files"):
            filename = sanitize_segment(str(item.get("name") or item.get("filename") or ""))
            folder_id = None
            if item.get("folder_id"):
                folder_id = validate_resource_id(str(item["folder_id"]), "folder id")
                if folder_id not in folder_paths:
                    folder_paths[folder_id] = self._lookup_folder_path(folder_id)
            content_type = item.get("content_type")
            if isinstance(content_type, dict):
                content_type = content_type.get("content_type")
            files.append(
                RemoteFile(
                    id=validate_resource_id(str(item["id"]), "file id"),
                    filename=filename,
                    rel_path=sanitize_rel_path(posixpath.join(folder_paths.get(folder_id or "", ""), filename)),
                    size=parse_int(item["bytes"] if item.get("bytes") is not None else item.get("size")),
                    folder_id=folder_id,
                    version_num=parse_int(item.get("version_num")),
                    version_id=optional_str(item.get("version_id")),
                    content_type=optional_str(content_type),
                    created=optional_str(item.get("created")),
                )
            )
        return files

    def _blob_path(self, file_id: str) -> str:
        return f"/files/{file_id}"

    def upload_file(
        self, dataset_id: str, local_path: Path, *, folder_id: str | None = None, extract: bool = True
    ) -> RemoteFile:
        del extract
        params = {"folder_id": validate_resource_id(folder_id, "folder id")} if folder_id else None
        path = f"/datasets/{validate_resource_id(dataset_id, 'dataset id')}/files"
        return self._upload("POST", path, local_path, params=params)

    def update_file_version(
        self, file_id: str, local_path: Path, *, dataset_id: str, content_type: str | None = None
    ) -> RemoteFile:
        params = {"dataset_id": validate_resource_id(dataset_id, "dataset id")}
        path = f"/files/{validate_resource_id(file_id, 'file id')}"
        try:
            return self._upload("PUT", path, local_path, params=params, content_type=content_type)
        except AuthError as exc:
            if not self.transport.profile.api_key:
                raise
            raise AuthError(f"{exc}. Clowder v2 can require a token (--token-stdin) to replace a file.") from exc
