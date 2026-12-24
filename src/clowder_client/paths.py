"""Path sanitization, ID validation, disk-space checks, SHA-256 hashing, and safe archive helpers."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Iterator

from .cleanup import temporary
from .errors import PathSafetyError, SpaceError

CHUNK_SIZE = 1024 * 1024  # 1 MiB streaming buffer
_RESOURCE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
STATE_FILENAME = ".clowder-state.json"
METADATA_DIRNAME = ".clowder-metadata"
IGNORED_NAMES = {STATE_FILENAME, METADATA_DIRNAME, ".DS_Store"}


def validate_resource_id(raw_id: str, label: str = "resource id") -> str:
    """Validate a Clowder resource ID (dataset/file/folder/space/collection).

    Rejects path separators, traversal sequences, query/fragment delimiters,
    whitespace, and NUL bytes so untrusted IDs cannot tamper with API routes
    or local metadata sidecar paths.
    """
    val = raw_id.strip()
    if not val or val in (".", "..") or not _RESOURCE_ID_RE.match(val):
        raise PathSafetyError(f"Unsafe or invalid {label}: {raw_id!r}")
    return val


def sanitize_segment(segment: str) -> str:
    """Validate a single remote file or folder name segment."""
    cleaned = segment.strip()
    if cleaned in ("", ".", "..") or any(char in cleaned for char in "/\\\x00"):
        raise PathSafetyError(f"Unsafe remote path segment: {segment!r}")
    return cleaned


def sanitize_rel_path(raw_path: str) -> str:
    """Validate and normalize a relative POSIX path inside a dataset."""
    if raw_path.startswith("//") or not raw_path.strip("/"):
        raise PathSafetyError(f"Empty or unsafe remote path: {raw_path!r}")
    return "/".join(sanitize_segment(part) for part in raw_path.split("/") if part)


def safe_join_under(root: Path, rel_path: str) -> Path:
    """Resolve a sanitized relative path strictly beneath ``root``."""
    root_resolved = root.resolve()
    candidate = (root_resolved / sanitize_rel_path(rel_path)).resolve()
    if candidate == root_resolved or not candidate.is_relative_to(root_resolved):
        raise PathSafetyError(f"Resolved path escapes destination root: {rel_path!r}")
    return candidate


def check_free_space(dest_dir: Path, required_bytes: int, *, margin_ratio: float = 1.05) -> None:
    """Ensure the destination filesystem has enough free space before writing."""
    if required_bytes <= 0:
        return
    probe = dest_dir
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    usage = shutil.disk_usage(probe)
    needed = int(required_bytes * margin_ratio)
    if usage.free < needed:
        raise SpaceError(
            f"Insufficient free space at {probe}: need ~{needed:,} bytes, "
            f"only {usage.free:,} bytes available."
        )


def _walk_files(source_dir: Path) -> Iterator[Path]:
    """Yield the files below ``source_dir`` in order, without this tool's own files."""
    for dirpath, dirnames, filenames in os.walk(source_dir, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_NAMES)
        for name in sorted(filenames):
            if name not in IGNORED_NAMES and not name.endswith(".part"):
                yield Path(dirpath, name)


def dir_size_bytes(source_dir: Path) -> int:
    return sum(p.stat().st_size for p in _walk_files(source_dir) if p.is_file() and not p.is_symlink())


def sha256_file(path: Path) -> str:
    with path.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{os.urandom(6).hex()}.tmp"
    try:
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def make_part_path(target: Path) -> Path:
    """Return a sibling temporary ``.part`` path next to ``target``."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".part", dir=str(target.parent))
    os.close(fd)
    return Path(tmp_name)


def safe_extract_zip(archive_path: Path, dest_dir: Path, *, overwrite_existing: bool = False) -> None:
    """Extract a ZIP archive into ``dest_dir``, all of it or nothing.

    Every member is checked first: symlinks, traversal, backslashes and
    absolute paths are refused. Extraction goes to a sibling staging directory
    that is then swapped into place. ``zipfile`` never yields more bytes than
    the size a member declares, so the free-space check covers what is written.
    """
    parent = dest_dir.parent.resolve()
    parent.mkdir(parents=True, exist_ok=True)
    dest = parent / dest_dir.name
    if dest.exists() and not overwrite_existing:
        raise PathSafetyError(
            f"Extraction target {dest} already exists (pass --on-existing overwrite to replace)."
        )

    with zipfile.ZipFile(archive_path) as zf:
        members: list[tuple[zipfile.ZipInfo, str]] = []
        for info in zf.infolist():
            if stat.S_ISLNK(info.external_attr >> 16):
                raise PathSafetyError(f"Archive contains symlink member: {info.filename!r}")
            if info.filename.startswith("/") or "\\" in info.filename:
                raise PathSafetyError(f"Archive member has unsafe path: {info.filename!r}")
            if info.filename.strip("/"):
                members.append((info, sanitize_rel_path(info.filename)))
        check_free_space(parent, sum(info.file_size for info, _ in members))

        with temporary(Path(tempfile.mkdtemp(prefix=f".{dest.name}.", suffix=".extract", dir=parent))) as tmp:
            staged = Path(tmp, "new")
            # Beside the temporary folder: an interrupted swap must not delete it.
            replaced = Path(f"{tmp}.replaced")
            staged.mkdir()
            for info, rel in members:
                target = safe_join_under(staged, rel)
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, target.open("wb") as dst:
                    shutil.copyfileobj(src, dst, CHUNK_SIZE)
            if dest.exists():
                os.replace(dest, replaced)
            try:
                os.replace(staged, dest)
            except BaseException:
                if replaced.exists():
                    os.replace(replaced, dest)
                raise
            shutil.rmtree(replaced, ignore_errors=True)


def create_zip64_archive(source_dir: Path, archive_path: Path) -> None:
    """Store a directory (e.g. an OME-Zarr store) in a ZIP64 archive outside of it.

    Leaves out this tool's own files and refuses symlinks.
    """
    source = source_dir.resolve()
    archive = archive_path.resolve()
    if not source.is_dir():
        raise PathSafetyError(f"Expected a directory to archive: {source_dir}")
    if archive.is_relative_to(source):
        raise PathSafetyError(f"Archive destination {archive} must not be inside source directory {source}.")

    check_free_space(archive.parent, dir_size_bytes(source))
    with temporary(make_part_path(archive)) as part:
        with zipfile.ZipFile(part, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
            for path in _walk_files(source):
                if path.is_symlink():
                    raise PathSafetyError(f"Refusing to archive symlink: {path}")
                zf.write(path, arcname=path.relative_to(source).as_posix())
        os.replace(part, archive)
