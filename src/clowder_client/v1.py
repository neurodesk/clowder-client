"""Clowder v1 (Scala/Play, /api/...) client adapter."""

from __future__ import annotations

import posixpath
from pathlib import Path
from typing import Any

from .adapter import ClowderAdapter, optional_str, parse_int
from .errors import ApiError, AuthError
from .models import Dataset, Group, RemoteFile
from .paths import sanitize_rel_path, sanitize_segment, validate_resource_id


class ClowderV1Client(ClowderAdapter):
    """Adapter for NCSA Clowder v1 REST API (/api/...)."""

    api_version = "1"
    prefix = "/api"
    probes = (("/status", None), ("/version", None))
    user_path = "/me"
    metadata_suffix = "/metadata.jsonld"

    def _server_version(self, status: dict[str, Any]) -> Any:
        version = status.get("version") or status.get("id")
        return (version.get("id") or version.get("branch")) if isinstance(version, dict) else version

    def _get_items(self, path: str, **params: Any) -> list[dict[str, Any]]:
        data = self._get(path, params=params)
        if not isinstance(data, list):
            raise ApiError(f"Unexpected response from Clowder v1 {self.prefix}{path} (expected JSON list).")
        return [item for item in data if isinstance(item, dict) and item.get("id")]

    def _list_groups(self, path: str, label: str, limit: int) -> list[Group]:
        return [
            Group(
                id=validate_resource_id(str(item["id"]), f"{label} id"),
                name=str(item.get("name", "")),
                description=str(item.get("description", "")),
            )
            for item in self._get_items(path, limit=limit)
        ][:limit]

    def list_spaces(self, *, limit: int = 100) -> list[Group]:
        return self._list_groups("/spaces", "space", limit)

    def list_collections(self, *, space_id: str | None = None, limit: int = 100) -> list[Group]:
        scope = f"/spaces/{validate_resource_id(space_id, 'space id')}" if space_id else ""
        return self._list_groups(f"{scope}/collections", "collection", limit)

    def list_datasets(
        self, *, space_id: str | None = None, collection_id: str | None = None, limit: int = 100
    ) -> list[Dataset]:
        if space_id and collection_id:
            raise ApiError("Specify at most one of --space or --collection when listing Clowder v1 datasets.")
        if space_id:
            path = f"/spaces/{validate_resource_id(space_id, 'space id')}/datasets"
            return [self._dataset(item) for item in self._get_items(path, limit=limit)][:limit]
        if collection_id:
            path = f"/collections/{validate_resource_id(collection_id, 'collection id')}/datasets"
            return [self._dataset(item) for item in self._get_items(path)][:limit]

        # /api/datasets pages by date. In upstream Clowder v1 Datasets.scala,
        # `listAccess(d, nextPage=(w=="a"), ...)`: `when=a` asks for the next (older) page.
        found: dict[str, Dataset] = {}
        cursor: dict[str, str] = {}
        while len(found) < limit:
            known = len(found)
            page = [
                self._dataset(item)
                for item in self._get_items("/datasets", limit=min(500, limit - known), **cursor)
            ]
            for dataset in page:
                found.setdefault(dataset.id, dataset)
            if len(found) == known or page[-1].created in (None, "", cursor.get("date")):
                break
            cursor = {"when": "a", "date": page[-1].created}
        return list(found.values())[:limit]

    def create_dataset(
        self,
        name: str,
        description: str = "",
        *,
        space_id: str | None = None,
        collection_id: str | None = None,
        license_id: str | None = None,
    ) -> str:
        del license_id
        payload: dict[str, Any] = {"name": name, "description": description}
        if space_id:
            payload["space"] = [validate_resource_id(space_id, "space id")]
        if collection_id:
            payload["collection"] = [validate_resource_id(collection_id, "collection id")]
        return self._post_for_id("/datasets/createempty", "dataset", json_body=payload)

    def list_dataset_folders(self, dataset_id: str) -> dict[str, str]:
        """Map folder ids to paths.

        ``GET /api/datasets/{id}/folders`` requires ``AddResourceToDataset``
        permission and returns ``[{"id": ..., "name": "/a/b"}]``.
        """
        ds_id = validate_resource_id(dataset_id, "dataset id")
        return {
            validate_resource_id(str(item["id"]), "folder id"): sanitize_rel_path(str(item.get("name", "")))
            for item in self._get_items(f"/datasets/{ds_id}/folders")
        }

    def _create_folder(self, dataset_id: str, name: str, parent_id: str | None) -> str:
        body = {
            "name": name,
            "parentId": parent_id or dataset_id,
            "parentType": "folder" if parent_id else "dataset",
        }
        return self._post_for_id(f"/datasets/{dataset_id}/newFolder", "folder", json_body=body)

    def list_dataset_files(self, dataset_id: str) -> list[RemoteFile]:
        ds_id = validate_resource_id(dataset_id, "dataset id")
        try:
            folder_paths = self.list_dataset_folders(ds_id)
        except AuthError:
            # Read-only viewers lack the permission /folders requires; each file
            # record still names its immediate folder.
            folder_paths = {}
        except ApiError as exc:
            if exc.status_code != 404:
                raise
            folder_paths = {}

        files: list[RemoteFile] = []
        for item in self._get_items(f"/datasets/{ds_id}/files", max=-1):
            filename = sanitize_segment(str(item.get("filename") or item.get("name") or ""))
            folder = item.get("folders")
            if not isinstance(folder, dict):
                folder = {"id": item.get("folder_id") or item.get("folderId")}
            folder_id = validate_resource_id(str(folder["id"]), "folder id") if folder.get("id") else None
            folder_path = folder_paths.get(folder_id or "") or str(folder.get("name") or "")
            files.append(
                RemoteFile(
                    id=validate_resource_id(str(item["id"]), "file id"),
                    filename=filename,
                    rel_path=sanitize_rel_path(posixpath.join(folder_path.strip("/"), filename)),
                    size=parse_int(item.get("size")),
                    folder_id=folder_id,
                    content_type=optional_str(item.get("contentType")),
                    created=optional_str(item.get("date-created")),
                )
            )
        return files

    def _blob_path(self, file_id: str) -> str:
        return f"/files/{file_id}/blob"

    def upload_file(
        self, dataset_id: str, local_path: Path, *, folder_id: str | None = None, extract: bool = True
    ) -> RemoteFile:
        params = {"extract": "true" if extract else "false"}
        if folder_id:
            params["folder_id"] = validate_resource_id(folder_id, "folder id")
        path = f"/uploadToDataset/{validate_resource_id(dataset_id, 'dataset id')}"
        return self._upload("POST", path, local_path, field="File", params=params)
