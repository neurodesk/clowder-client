"""Path sanitization, ID validation, disk-space checks, SHA-256 hashing, and safe archive helpers."""

from __future__ import annotations

import hashlib
import os
import posixpath
import re
import shutil
import stat
import tempfile
import zipfile
from pathlib import Path

from .errors import PathSafetyError, SpaceError

CHUNK_SIZE = 1024 * 1024  # 1 MiB streaming buffer
_RESOURCE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_ARCHIVE_EXCLUDED_NAMES = {".clowder-state.json", ".clowder-metadata", ".DS_Store"}


def validate_resource_id(raw_id: str, label: str = "resource id") -> str:
    """Validate a Clowder resource ID (dataset/file/folder/space/collection).

    Rejects path separators, traversal sequences, query/fragment delimiters,
    whitespace, and NUL bytes so untrusted IDs cannot tamper with API routes
    or local metadata sidecar paths.
    """
    if not isinstance(raw_id, str):
        raise PathSafetyError(f"Invalid {label}: expected string, got {type(raw_id).__name__}.")
    val = raw_id.strip()
    if not val or val in (".", "..") or not _RESOURCE_ID_RE.match(val):
        raise PathSafetyError(f"Unsafe or invalid {label}: {raw_id!r}")
    return val


def sanitize_segment(segment: str) -> str:
    """Validate a single remote file or folder name segment."""
    if not isinstance(segment, str):
        raise PathSafetyError(f"Non-string path segment: {segment!r}")
    if "\x00" in segment:
        raise PathSafetyError("Remote path segment contains NUL byte")
    cleaned = segment.strip()
    if not cleaned or cleaned in (".", ".."):
        raise PathSafetyError(f"Unsafe remote path segment: {segment!r}")
    if "/" in cleaned or "\\" in cleaned:
        raise PathSafetyError(f"Remote path segment contains separator: {segment!r}")
    if os.path.splitdrive(cleaned)[0]:
        raise PathSafetyError(f"Remote path segment contains drive prefix: {segment!r}")
    return cleaned


def sanitize_rel_path(raw_path: str) -> str:
    """Validate and normalize a relative POSIX path inside a dataset."""
    if not isinstance(raw_path, str):
        raise PathSafetyError(f"Non-string relative path: {raw_path!r}")
    if "\x00" in raw_path:
        raise PathSafetyError("Remote path contains NUL byte")
    if "\\" in raw_path:
        raise PathSafetyError(f"Remote path contains backslash: {raw_path!r}")
    stripped = raw_path.strip("/")
    if not stripped:
        raise PathSafetyError(f"Empty remote path: {raw_path!r}")
    if raw_path.startswith("//"):
        raise PathSafetyError(f"Unsafe remote path: {raw_path!r}")
    parts = [sanitize_segment(part) for part in stripped.split("/") if part != ""]
    if not parts:
        raise PathSafetyError(f"Empty remote path: {raw_path!r}")
    return posixpath.join(*parts)


def safe_join_under(root: Path, rel_path: str) -> Path:
    """Resolve a sanitized relative path strictly beneath ``root``."""
    norm = sanitize_rel_path(rel_path)
    root_resolved = root.resolve()
    candidate = (root_resolved / Path(*norm.split("/"))).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError as exc:
        raise PathSafetyError(f"Resolved path escapes destination root: {rel_path!r}") from exc
    if candidate == root_resolved:
        raise PathSafetyError(f"Resolved path equals destination root: {rel_path!r}")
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


def dir_size_bytes(source_dir: Path) -> int:
    """Compute total regular-file bytes inside ``source_dir`` (ignoring excluded metadata)."""
    total = 0
    for dirpath, dirnames, filenames in os.walk(source_dir, followlinks=False):
        dirnames[:] = [d for d in dirnames if d not in _ARCHIVE_EXCLUDED_NAMES]
        current = Path(dirpath)
        for fname in filenames:
            if fname in _ARCHIVE_EXCLUDED_NAMES or fname.endswith(".part"):
                continue
            fpath = current / fname
            if not fpath.is_symlink() and fpath.is_file():
                total += fpath.stat().st_size
    return total


def sha256_file(path: Path) -> str:
    """Stream-compute the SHA-256 hex digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def make_part_path(target: Path) -> Path:
    """Return a sibling temporary ``.part`` path next to ``target``."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".part", dir=str(target.parent))
    os.close(fd)
    return Path(tmp_name)


def safe_extract_zip(
    archive_path: Path,
    dest_dir: Path,
    *,
    overwrite_existing: bool = False,
) -> list[Path]:
    """Safely extract a ZIP/ZIP64 archive into ``dest_dir`` via atomic staging.

    - Rejects symlinks, traversal, backslashes, absolute paths, and oversized
      members whose decompressed bytes exceed the header's declared ``file_size``.
    - Extracts into a sibling staging directory and swaps into place so failed
      extractions never leave partial/merged directories behind.
    """
    dest_parent = dest_dir.parent.resolve()
    dest_parent.mkdir(parents=True, exist_ok=True)
    dest_final = dest_parent / dest_dir.name

    if dest_final.exists() and not overwrite_existing:
        raise PathSafetyError(
            f"Extraction target {dest_final} already exists (pass --on-existing overwrite to replace)."
        )

    with zipfile.ZipFile(archive_path, "r") as zf:
        total_uncompressed = 0
        for info in zf.infolist():
            mode = (info.external_attr >> 16) & 0o170000
            if mode == stat.S_IFLNK:
                raise PathSafetyError(f"Archive contains symlink member: {info.filename!r}")
            if info.filename.startswith("/") or "\\" in info.filename:
                raise PathSafetyError(f"Archive member has unsafe path: {info.filename!r}")
            if info.is_dir():
                rel = info.filename.rstrip("/")
                if rel:
                    sanitize_rel_path(rel)
                continue
            sanitize_rel_path(info.filename)
            total_uncompressed += info.file_size
        check_free_space(dest_parent, total_uncompressed)

        stage_dir = Path(tempfile.mkdtemp(prefix=f".{dest_final.name}.", suffix=".extract", dir=str(dest_parent)))
        extracted_rel: list[str] = []
        backup_dir: Path | None = None
        try:
            for info in zf.infolist():
                if info.is_dir():
                    rel = info.filename.rstrip("/")
                    if rel:
                        safe_join_under(stage_dir, rel).mkdir(parents=True, exist_ok=True)
                    continue
                rel_norm = sanitize_rel_path(info.filename)
                out_path = safe_join_under(stage_dir, rel_norm)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                copied = 0
                max_bytes = info.file_size
                with zf.open(info, "r") as src, out_path.open("wb") as dst:
                    while True:
                        chunk = src.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        copied += len(chunk)
                        if copied > max_bytes:
                            raise PathSafetyError(
                                f"Archive member {info.filename!r} exceeded declared uncompressed size "
                                f"({max_bytes} bytes)."
                            )
                        dst.write(chunk)
                extracted_rel.append(rel_norm)

            if dest_final.exists():
                backup_dir = Path(
                    tempfile.mkdtemp(prefix=f".{dest_final.name}.", suffix=".old", dir=str(dest_parent))
                )
                backup_dir.rmdir()
                os.replace(dest_final, backup_dir)
            try:
                os.replace(stage_dir, dest_final)
            except BaseException:
                if backup_dir is not None and backup_dir.exists() and not dest_final.exists():
                    os.replace(backup_dir, dest_final)
                raise
            if backup_dir is not None and backup_dir.exists():
                shutil.rmtree(backup_dir, ignore_errors=True)
        except BaseException:
            shutil.rmtree(stage_dir, ignore_errors=True)
            raise

    return [dest_final / Path(*rel.split("/")) for rel in extracted_rel]


def create_zip64_archive(source_dir: Path, archive_path: Path) -> Path:
    """Package a directory (e.g., an OME-Zarr store) into a ZIP64 archive safely.

    Refuses archive destinations located inside ``source_dir`` and excludes
    local transfer state/metadata files and symlinks.
    """
    src_resolved = source_dir.resolve()
    if not src_resolved.is_dir():
        raise PathSafetyError(f"Expected a directory to archive: {source_dir}")
    arc_resolved = archive_path.resolve()
    try:
        arc_resolved.relative_to(src_resolved)
        raise PathSafetyError(
            f"Archive destination {arc_resolved} must not be inside source directory {src_resolved}."
        )
    except ValueError:
        pass

    check_free_space(arc_resolved.parent, dir_size_bytes(src_resolved))
    part = make_part_path(arc_resolved)
    try:
        with zipfile.ZipFile(part, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
            for dirpath, dirnames, filenames in os.walk(src_resolved, followlinks=False):
                dirnames[:] = sorted(d for d in dirnames if d not in _ARCHIVE_EXCLUDED_NAMES)
                filenames.sort()
                current = Path(dirpath)
                rel_dir = current.relative_to(src_resolved)
                for fname in filenames:
                    if fname in _ARCHIVE_EXCLUDED_NAMES or fname.endswith(".part"):
                        continue
                    fpath = current / fname
                    if fpath.is_symlink():
                        raise PathSafetyError(f"Refusing to archive symlink: {fpath}")
                    arcname = (rel_dir / fname).as_posix() if str(rel_dir) != "." else fname
                    zf.write(fpath, arcname=arcname)
        os.replace(part, arc_resolved)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    return arc_resolved
