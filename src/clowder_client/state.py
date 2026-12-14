"""Local transfer receipt/state tracking for skip-unchanged and restartable batches."""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .errors import ConfigError

DEFAULT_STATE_FILENAME = ".clowder-state.json"
STATE_SCHEMA_VERSION = 1
CHECKPOINT_INTERVAL_FILES = 10
CHECKPOINT_INTERVAL_SECONDS = 2.0


@dataclass
class FileStateRecord:
    rel_path: str
    file_id: str
    size: int
    mtime_ns: int
    sha256: str
    version_num: int | None = None
    extracted_to: str | None = None
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FileStateRecord":
        return cls(
            rel_path=str(data["rel_path"]),
            file_id=str(data["file_id"]),
            size=int(data["size"]),
            mtime_ns=int(data["mtime_ns"]),
            sha256=str(data["sha256"]),
            version_num=int(data["version_num"]) if data.get("version_num") is not None else None,
            extracted_to=str(data["extracted_to"]) if data.get("extracted_to") else None,
            updated_at=str(data.get("updated_at", "")),
        )


class LocalTransferState:
    """Persistent mapping of relative paths to remote Clowder file IDs and local digests."""

    def __init__(
        self,
        path: Path,
        *,
        server_url: str,
        api_version: str,
        dataset_id: str,
        files: dict[str, FileStateRecord] | None = None,
        reset_warning: str | None = None,
    ) -> None:
        self.path = path
        self.server_url = server_url
        self.api_version = api_version
        self.dataset_id = dataset_id
        self.files: dict[str, FileStateRecord] = files or {}
        self.reset_warning = reset_warning
        self._dirty_count = 0
        self._last_save_ts = time.monotonic()

    @classmethod
    def load(
        cls,
        path: Path,
        *,
        server_url: str,
        api_version: str,
        dataset_id: str,
    ) -> "LocalTransferState":
        if not path.exists():
            return cls(path, server_url=server_url, api_version=api_version, dataset_id=dataset_id)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ConfigError(f"Failed to read local state file {path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise ConfigError(f"Invalid state file {path}: expected JSON object.")

        if (
            raw.get("server_url") != server_url
            or raw.get("dataset_id") != dataset_id
            or str(raw.get("api_version")) != str(api_version)
        ):
            warn = (
                f"Existing state file {path} tracks dataset {raw.get('dataset_id')!r} on "
                f"{raw.get('server_url')!r}; starting fresh receipts for dataset {dataset_id!r}."
            )
            return cls(
                path,
                server_url=server_url,
                api_version=api_version,
                dataset_id=dataset_id,
                reset_warning=warn,
            )

        records: dict[str, FileStateRecord] = {}
        for rel_path, entry in (raw.get("files") or {}).items():
            try:
                records[rel_path] = FileStateRecord.from_dict(entry)
            except (KeyError, TypeError, ValueError):
                continue
        return cls(
            path,
            server_url=server_url,
            api_version=api_version,
            dataset_id=dataset_id,
            files=records,
        )

    def record(
        self,
        *,
        rel_path: str,
        file_id: str,
        size: int,
        mtime_ns: int,
        sha256: str,
        version_num: int | None = None,
        extracted_to: str | None = None,
    ) -> None:
        self.files[rel_path] = FileStateRecord(
            rel_path=rel_path,
            file_id=file_id,
            size=size,
            mtime_ns=mtime_ns,
            sha256=sha256,
            version_num=version_num,
            extracted_to=extracted_to,
            updated_at=datetime.now(timezone.utc).isoformat(),
        )
        self._dirty_count += 1

    def get(self, rel_path: str) -> FileStateRecord | None:
        return self.files.get(rel_path)

    def remove(self, rel_path: str) -> None:
        if self.files.pop(rel_path, None) is not None:
            self._dirty_count += 1

    def maybe_checkpoint(self) -> None:
        """Persist receipts periodically without quadratic per-file JSON rewrites."""
        if self._dirty_count <= 0:
            return
        now = time.monotonic()
        if (
            self._dirty_count >= CHECKPOINT_INTERVAL_FILES
            or (now - self._last_save_ts) >= CHECKPOINT_INTERVAL_SECONDS
        ):
            self.save()

    def flush(self) -> None:
        if self._dirty_count > 0:
            self.save()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": STATE_SCHEMA_VERSION,
            "server_url": self.server_url,
            "api_version": self.api_version,
            "dataset_id": self.dataset_id,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "files": {k: v.to_dict() for k, v in sorted(self.files.items())},
        }
        tmp = self.path.parent / f".{self.path.name}.{os.getpid()}.{os.urandom(6).hex()}.tmp"
        try:
            tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            os.replace(tmp, self.path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        self._dirty_count = 0
        self._last_save_ts = time.monotonic()
