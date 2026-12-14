"""Normalized data models shared across Clowder v1 and v2 backends."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class Profile:
    """Resolved connection configuration for a Clowder server."""

    name: str
    url: str
    api_version: str | None = None  # "1", "2", or None for auto-detect
    api_key: str | None = None
    token: str | None = None
    legacy_key_param: bool = False
    ca_bundle: str | None = None
    allow_http: bool = False
    timeout: float = 600.0
    connect_timeout: float = 30.0
    insecure: bool = False  # per-invocation only; never persisted to disk

    def secrets(self) -> tuple[str, ...]:
        vals: list[str] = []
        if self.api_key:
            vals.append(self.api_key)
        if self.token:
            vals.append(self.token)
        return tuple(vals)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "url": self.url,
            "api_version": self.api_version,
            "has_api_key": bool(self.api_key),
            "has_token": bool(self.token),
            "legacy_key_param": self.legacy_key_param,
            "ca_bundle": self.ca_bundle,
            "allow_http": self.allow_http,
            "timeout": self.timeout,
        }


@dataclass(frozen=True)
class ServerInfo:
    url: str
    api_version: str  # "1" or "2"
    server_version: str | None = None
    user: str | None = None
    authenticated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Space:
    id: str
    name: str
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Collection:
    id: str
    name: str
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Dataset:
    id: str
    name: str
    description: str = ""
    created: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RemoteFolder:
    id: str
    name: str
    rel_path: str  # normalized POSIX path inside dataset, e.g. "raw/ch1"
    parent_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RemoteFile:
    id: str
    filename: str
    rel_path: str  # normalized POSIX path inside dataset, e.g. "raw/ch1/img.tif"
    size: int | None = None
    folder_id: str | None = None
    version_num: int | None = None
    version_id: str | None = None
    content_type: str | None = None
    created: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TransferItemResult:
    rel_path: str
    action: str  # "pulled", "pushed", "updated", "skipped", "would_pull", "would_push", "would_update", "error"
    file_id: str | None = None
    size: int | None = None
    sha256: str | None = None
    version_num: int | None = None
    reason: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v is not None}


@dataclass
class TransferSummary:
    operation: str  # "pull" or "push"
    api_version: str
    dataset_id: str
    local_dir: str
    dry_run: bool = False
    items: list[TransferItemResult] = field(default_factory=list)
    metadata_files: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not any(item.action == "error" for item in self.items)

    def counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for item in self.items:
            counts[item.action] = counts.get(item.action, 0) + 1
        return counts

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation": self.operation,
            "api_version": self.api_version,
            "dataset_id": self.dataset_id,
            "local_dir": self.local_dir,
            "dry_run": self.dry_run,
            "ok": self.ok,
            "counts": self.counts(),
            "items": [i.to_dict() for i in self.items],
            "metadata_files": self.metadata_files,
            "warnings": self.warnings,
        }

    def to_compact_dict(self, *, max_errors: int = 50) -> dict[str, Any]:
        """Bounded JSON summary omitting per-file success items (safe for 100k+ file transfers)."""
        errors = [
            {"rel_path": i.rel_path, "file_id": i.file_id, "error": i.error}
            for i in self.items
            if i.action == "error"
        ]
        return {
            "operation": self.operation,
            "api_version": self.api_version,
            "dataset_id": self.dataset_id,
            "local_dir": self.local_dir,
            "dry_run": self.dry_run,
            "ok": self.ok,
            "counts": self.counts(),
            "total_items": len(self.items),
            "error_count": len(errors),
            "errors": errors[:max_errors],
            "errors_truncated": len(errors) > max_errors,
            "metadata_count": len(self.metadata_files),
            "warnings": self.warnings[:50],
        }
