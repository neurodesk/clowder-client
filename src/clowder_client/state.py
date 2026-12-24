"""Local transfer receipts for skip-unchanged and restartable batches."""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .errors import ConfigError
from .paths import write_json_atomic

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


class LocalTransferState:
    """Persistent mapping of relative paths to remote Clowder file IDs and local digests."""

    def __init__(self, path: Path, *, server_url: str, api_version: str, dataset_id: str) -> None:
        self.path = path
        self.files: dict[str, FileStateRecord] = {}
        self.reset_warning: str | None = None
        self._identity = {"server_url": server_url, "api_version": api_version, "dataset_id": dataset_id}
        self._dirty_count = 0
        self._last_save_ts = time.monotonic()
        if path.exists():
            self._load()

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ConfigError(f"Failed to read local state file {self.path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise ConfigError(f"Invalid state file {self.path}: expected JSON object.")
        if any(raw.get(key) != value for key, value in self._identity.items()):
            self.reset_warning = (
                f"Existing state file {self.path} tracks dataset {raw.get('dataset_id')!r} on "
                f"{raw.get('server_url')!r}; starting fresh receipts for dataset "
                f"{self._identity['dataset_id']!r}."
            )
            return
        for rel_path, entry in (raw.get("files") or {}).items():
            try:
                self.files[rel_path] = FileStateRecord(**entry)
            except TypeError:
                continue

    def record(self, **fields: Any) -> None:
        entry = FileStateRecord(**fields, updated_at=datetime.now(timezone.utc).isoformat())
        self.files[entry.rel_path] = entry
        self._dirty_count += 1

    def get(self, rel_path: str) -> FileStateRecord | None:
        return self.files.get(rel_path)

    def remove(self, rel_path: str) -> None:
        if self.files.pop(rel_path, None) is not None:
            self._dirty_count += 1

    def maybe_checkpoint(self) -> None:
        """Persist receipts periodically without quadratic per-file JSON rewrites."""
        if (
            self._dirty_count >= CHECKPOINT_INTERVAL_FILES
            or time.monotonic() - self._last_save_ts >= CHECKPOINT_INTERVAL_SECONDS
        ):
            self.flush()

    def flush(self) -> None:
        if not self._dirty_count:
            return
        write_json_atomic(
            self.path,
            {
                "schema_version": STATE_SCHEMA_VERSION,
                **self._identity,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "files": {rel_path: asdict(entry) for rel_path, entry in self.files.items()},
            },
        )
        self._dirty_count = 0
        self._last_save_ts = time.monotonic()
