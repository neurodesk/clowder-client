"""High-level pull and push orchestration with folder trees, receipts, and safeguards."""

from __future__ import annotations

import hashlib
import itertools
import os
import posixpath
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from .cleanup import temporary
from .client import ClowderClient
from .config import cache_dir
from .errors import ApiError, AuthError, ClowderError, ConfigError, PathSafetyError
from .models import RemoteFile, TransferItemResult, TransferSummary
from .paths import (
    IGNORED_NAMES,
    METADATA_DIRNAME,
    STATE_FILENAME,
    check_free_space,
    create_zip64_archive,
    dir_size_bytes,
    safe_extract_zip,
    safe_join_under,
    sanitize_rel_path,
    sha256_file,
    validate_resource_id,
    write_json_atomic,
)
from .state import FileStateRecord, LocalTransferState

MAX_PULL_WORKERS = 16
MAX_PUSH_WORKERS = 8


def _is_ome_zarr_dir(path: Path) -> bool:
    return (path / "zarr.json").is_file() or (path / ".zgroup").is_file()


def _zarr_extract_rel_path(archive_rel: str) -> str | None:
    lower = archive_rel.lower()
    if lower.endswith(".zarr.zip"):
        return sanitize_rel_path(archive_rel[: -len(".zip")])
    if lower.endswith(".ozx"):
        return sanitize_rel_path(archive_rel[: -len(".ozx")] + ".zarr")
    return None


def _run_all(transfer: Callable[..., TransferItemResult], tasks: list[Any], workers: int) -> list[TransferItemResult]:
    if workers == 1 or len(tasks) <= 1:
        return [transfer(*task) for task in tasks]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(lambda task: transfer(*task), tasks))


def _new_transfer(
    operation: str, client: ClowderClient, dataset_id: str, local_dir: Path, dry_run: bool, state_path: Path
) -> tuple[LocalTransferState, TransferSummary]:
    state = LocalTransferState(
        state_path,
        server_url=client.transport.profile.url,
        api_version=client.api_version,
        dataset_id=dataset_id,
    )
    summary = TransferSummary(
        operation=operation,
        api_version=client.api_version,
        dataset_id=dataset_id,
        local_dir=str(local_dir),
        dry_run=dry_run,
    )
    if state.reset_warning:
        summary.warnings.append(state.reset_warning)
    return state, summary


# Pull ---------------------------------------------------------------------


def _with_suffix(rel_path: str, suffix: str) -> str:
    """Add ``__suffix`` to a file name, before its (possibly compound) extension."""
    parent, name = posixpath.split(rel_path)
    ext = next((e for e in (".ome.zarr.zip", ".zarr.zip") if name.lower().endswith(e)), None)
    size = len(ext) if ext else len(posixpath.splitext(name)[1])
    stem = len(name) - size
    return posixpath.join(parent, f"{name[:stem]}__{suffix}{name[stem:]}")


def _resolve_duplicate_remote_paths(files: list[RemoteFile], on_duplicate: str) -> list[tuple[RemoteFile, str]]:
    by_path: dict[str, list[RemoteFile]] = {}
    for rf in files:
        by_path.setdefault(rf.rel_path, []).append(rf)
    collisions = {path: group for path, group in by_path.items() if len(group) > 1}
    if collisions and on_duplicate == "fail":
        details = "; ".join(
            f"{path!r} (ids: {', '.join(f.id for f in group)})" for path, group in sorted(collisions.items())
        )
        raise ApiError(
            f"Remote dataset contains duplicate filenames at the same path: {details}. "
            "Re-run with --on-duplicate disambiguate to pull all copies safely."
        )

    # Paths without a collision are taken first, so a new name can't match one of them.
    taken = by_path.keys() - collisions.keys()
    resolved: list[tuple[RemoteFile, str]] = []
    for rf in files:
        path = rf.rel_path
        if path in collisions:
            suffixes = itertools.chain((rf.id[:8], rf.id), (f"{rf.id}_{n}" for n in itertools.count(1)))
            path = next(p for p in (_with_suffix(rf.rel_path, s) for s in suffixes) if p not in taken)
            taken.add(path)
        resolved.append((rf, path))
    return resolved


def _check_path_collisions(
    paths: Iterable[str], extract_targets: dict[str, str], state_rel: str | None, export_metadata: bool
) -> None:
    """Reject pulls where file/dir paths, Zarr extracts, or generated state/metadata paths collide."""
    files = set(paths)
    dirs = {str(parent) for path in files for parent in Path(path).parents}
    if files & dirs:
        overlap = ", ".join(repr(p) for p in sorted(files & dirs))
        raise ApiError(f"Remote dataset has conflicting file and directory path(s): {overlap}.")
    if state_rel in files | dirs:
        raise ApiError(
            f"Remote dataset path {state_rel!r} collides with the local transfer receipt. "
            "Pass --state-file <path-outside-dest> to avoid overwriting remote files."
        )
    if export_metadata and METADATA_DIRNAME in files | dirs:
        raise ApiError(
            f"Remote dataset contains path(s) colliding with generated metadata directory "
            f"{METADATA_DIRNAME!r}; re-run without --metadata or pull into a different directory."
        )
    archives: dict[str, str] = {}
    for archive, target in extract_targets.items():
        if target in archives:
            raise ApiError(
                f"Multiple archives target the same extraction directory {target!r}: "
                f"{archives[target]!r} and {archive!r}."
            )
        archives[target] = archive
        if target in files | dirs:
            raise ApiError(
                f"Archive extraction target {target!r} (from {archive!r}) collides with a remote path."
            )


def _export_metadata(
    client: ClowderClient, dataset_id: str, files: list[RemoteFile], dest: Path, summary: TransferSummary
) -> None:
    ext = client.metadata_suffix.partition(".")[2] or "json"
    exports = [(f"dataset.{ext}", f"dataset metadata for {dataset_id}", client.get_dataset_metadata, dataset_id)]
    exports += [(f"files/{f.id}.{ext}", f"metadata for file {f.id}", client.get_file_metadata, f.id) for f in files]
    for name, label, fetch, resource_id in exports:
        rel_path = f"{METADATA_DIRNAME}/{name}"
        try:
            write_json_atomic(safe_join_under(dest, rel_path), fetch(resource_id))
            summary.metadata_files.append(rel_path)
        except (ClowderError, OSError) as exc:
            summary.warnings.append(f"Failed to export {label}: {client.transport.redact(exc)}")


def pull_dataset(
    client: ClowderClient,
    dataset_id: str,
    dest_dir: Path,
    *,
    file_id: str | None = None,
    folder_prefix: str | None = None,
    on_existing: str = "skip",
    on_duplicate: str = "fail",
    workers: int = 4,
    dry_run: bool = False,
    export_metadata: bool = False,
    extract_zarr: bool = False,
    state_file: Path | None = None,
) -> TransferSummary:
    """Pull files from a Clowder v1 or v2 dataset into ``dest_dir``."""
    ds_id = validate_resource_id(dataset_id, "dataset id")
    dest = dest_dir.resolve()
    state_path = state_file or dest / STATE_FILENAME
    state, summary = _new_transfer("pull", client, ds_id, dest, dry_run, state_path)

    remote_files = client.list_dataset_files(ds_id)
    if file_id:
        remote_files = [rf for rf in remote_files if rf.id == file_id]
        if not remote_files:
            raise ApiError(f"File {file_id!r} not found in dataset {ds_id!r}.")
    if folder_prefix:
        folder = sanitize_rel_path(folder_prefix)
        remote_files = [rf for rf in remote_files if f"{rf.rel_path}/".startswith(f"{folder}/")]
    planned = _resolve_duplicate_remote_paths(remote_files, on_duplicate)
    extract_targets = {
        rel: target for _, rel in planned if extract_zarr and (target := _zarr_extract_rel_path(rel))
    }
    state_resolved = state_path.resolve()
    state_rel = state_resolved.relative_to(dest).as_posix() if state_resolved.is_relative_to(dest) else None
    _check_path_collisions((rel for _, rel in planned), extract_targets, state_rel, export_metadata)

    def note(action: str, rf: RemoteFile, rel: str, size: int | None, reason: str | None = None) -> None:
        summary.items.append(
            TransferItemResult(
                rel_path=rel, action=action, file_id=rf.id, size=size, version_num=rf.version_num, reason=reason
            )
        )

    def is_unchanged(rf: RemoteFile, path: Path, rec: FileStateRecord | None) -> bool:
        if rec is None or rec.file_id != rf.id or rf.version_num not in (None, rec.version_num):
            return False
        st = path.stat()
        return st.st_size == rec.size and (st.st_mtime_ns == rec.mtime_ns or sha256_file(path) == rec.sha256)

    tasks: list[tuple[RemoteFile, str, Path, bool]] = []  # the last item: needs downloading
    required_bytes = 0
    for rf, rel in planned:
        path = safe_join_under(dest, rel)
        extract_rel = extract_targets.get(rel)
        if path.exists():
            size = path.stat().st_size
            rec = state.get(rel)
            if is_unchanged(rf, path, rec):
                if not extract_rel or (rec.extracted_to == extract_rel and (dest / extract_rel).is_dir()):
                    note("skipped", rf, rel, size, "unchanged (matches local state)")
                elif dry_run:
                    note("would_pull", rf, rel, size, "extract existing archive")
                else:
                    tasks.append((rf, rel, path, False))
                    required_bytes += size
                continue
            if on_existing == "skip":
                if size == rf.size:
                    reason = "exists locally with matching size"
                else:
                    reason = "exists locally (pass --on-existing overwrite to replace)"
                    summary.warnings.append(
                        f"Skipped existing local file {rel!r} with differing or unknown size; "
                        "pass --on-existing overwrite to replace."
                    )
                note("skipped", rf, rel, size, reason)
                continue
        if dry_run:
            note("would_pull", rf, rel, rf.size)
        else:
            tasks.append((rf, rel, path, True))
            required_bytes += (rf.size or 0) * (2 if extract_rel else 1)

    state_lock = threading.Lock()

    def pull_one(rf: RemoteFile, rel: str, path: Path, needs_download: bool) -> TransferItemResult:
        extract_rel = extract_targets.get(rel)

        def record(extracted_to: str | None) -> None:
            with state_lock:
                state.record(
                    rel_path=rel,
                    file_id=rf.id,
                    size=size,
                    mtime_ns=path.stat().st_mtime_ns,
                    sha256=digest,
                    version_num=rf.version_num,
                    extracted_to=extracted_to,
                )
                state.flush() if extract_rel else state.maybe_checkpoint()

        try:
            if needs_download:
                size, digest = client.download_file(rf.id, path, expected_size=rf.size, version=rf.version_num)
                # On disk before any extraction starts, so a pull killed while
                # extracting is retried by the next one instead of skipped.
                record(None)
            else:
                size, digest = path.stat().st_size, sha256_file(path)
            if extract_rel:
                target = safe_join_under(dest, extract_rel)
                safe_extract_zip(path, target, overwrite_existing=on_existing == "overwrite")
                record(extract_rel)
            return TransferItemResult(
                rel_path=rel,
                action="pulled",
                file_id=rf.id,
                size=size,
                sha256=digest,
                version_num=rf.version_num,
                reason=None if needs_download else "extracted from existing archive",
            )
        except Exception as exc:
            return TransferItemResult(
                rel_path=rel, action="error", file_id=rf.id, error=client.transport.redact(exc)
            )

    if not dry_run:
        dest.mkdir(parents=True, exist_ok=True)
        if any(rel in extract_targets for _, rel, _, _ in tasks):
            summary.warnings.append("Extracting zipped OME-Zarr archives requires up to ~2x temporary disk space.")
        check_free_space(dest, required_bytes)
        try:
            summary.items += _run_all(pull_one, tasks, max(1, min(workers, MAX_PULL_WORKERS)))
        finally:
            state.flush()
        if export_metadata:
            _export_metadata(client, ds_id, [rf for rf, _ in planned], dest, summary)

    summary.items.sort(key=lambda i: i.rel_path)
    return summary


# Push ---------------------------------------------------------------------


def _collect_local_plan(
    source: Path, *, remote_folder: str | None, archive_zarr: bool
) -> tuple[list[tuple[Path, str, bool]], list[str]]:
    """Collect ``(local_path, remote_rel_path, is_zarr_to_archive)`` entries without writing disk."""
    if source.is_symlink():
        raise PathSafetyError(f"Refusing to push symlink: {source}")
    if not source.exists():
        raise ConfigError(f"Local path does not exist: {source}")
    src = source.resolve()
    plan: dict[str, tuple[Path, bool]] = {}
    warnings: list[str] = []

    def add(path: Path, base: Path, is_zarr: bool = False) -> None:
        rel = path.relative_to(base).as_posix() + (".zip" if is_zarr else "")
        rel = sanitize_rel_path(posixpath.join(remote_folder or "", rel))
        if rel in plan:
            raise ConfigError(
                f"Conflicting local inputs map to the same remote path {rel!r}: "
                f"{plan[rel][0].name!r} and {path.name!r}. "
                "Remove one of them (for example an extracted .zarr alongside its .zarr.zip) "
                "or push a specific file/directory instead."
            )
        plan[rel] = (path, is_zarr)

    if src.is_file():
        add(src, src.parent)
    elif archive_zarr and _is_ome_zarr_dir(src):
        add(src, src.parent, is_zarr=True)
    else:
        for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
            descend: list[str] = []
            for name in sorted(set(dirnames) - IGNORED_NAMES):
                path = Path(dirpath, name)
                if path.is_symlink():
                    warnings.append(f"Skipping symlink directory: {path}")
                elif archive_zarr and _is_ome_zarr_dir(path):
                    add(path, src, is_zarr=True)
                else:
                    descend.append(name)
            dirnames[:] = descend
            for name in sorted(set(filenames) - IGNORED_NAMES):
                path = Path(dirpath, name)
                if path.is_symlink():
                    warnings.append(f"Skipping symlink file: {path}")
                elif not name.endswith(".part"):
                    add(path, src)
    return [(path, rel, is_zarr) for rel, (path, is_zarr) in plan.items()], warnings


@contextmanager
def _staging_dir_outside(src: Path) -> Iterator[Path]:
    """A temporary directory that is guaranteed to be outside ``src``."""
    for parent in (cache_dir() / "tmp", Path(tempfile.gettempdir())):
        if parent.resolve().is_relative_to(src):
            continue
        try:
            parent.mkdir(parents=True, exist_ok=True)
            path = Path(tempfile.mkdtemp(prefix="clowder-zarr-", dir=parent))
        except OSError:
            continue
        with temporary(path):
            yield path
        return
    raise ConfigError("Unable to create a writable temporary staging directory for --archive-zarr.")


def _push_state_path(client: ClowderClient, src: Path, dataset_id: str, is_direct_zarr: bool) -> Path:
    """Keep the receipt next to the source, or in the cache for Zarr stores and read-only sources."""
    base_dir = src if src.is_dir() else src.parent
    if not is_direct_zarr and os.access(base_dir, os.W_OK):
        return base_dir / STATE_FILENAME
    key = f"{client.transport.profile.url}|{client.api_version}|{dataset_id}|{src}"
    return cache_dir() / "state" / f"push-{hashlib.sha256(key.encode()).hexdigest()[:16]}.json"


def _version_target(rel_path: str, matches: list[RemoteFile], rec: FileStateRecord | None) -> RemoteFile:
    recorded = [rf for rf in matches if rec and rf.id == rec.file_id]
    if not recorded and len(matches) > 1:
        raise ApiError(
            f"Ambiguous remote target for --on-conflict version at {rel_path!r}: "
            f"multiple remote files exist ({', '.join(rf.id for rf in matches)}) "
            "and no local state record identifies which file to version."
        )
    return (recorded or matches)[0]


def push_dataset(
    client: ClowderClient,
    local_path: Path,
    *,
    dataset_id: str | None = None,
    create_dataset_name: str | None = None,
    description: str = "",
    space_id: str | None = None,
    collection_id: str | None = None,
    license_id: str | None = None,
    remote_folder: str | None = None,
    on_conflict: str = "skip",
    extract: bool = True,
    archive_zarr: bool = False,
    workers: int = 2,
    dry_run: bool = False,
    state_file: Path | None = None,
) -> TransferSummary:
    """Push a local file or directory tree to a Clowder v1 or v2 dataset."""
    if on_conflict == "version" and client.api_version == "1":
        raise ConfigError(
            "Clowder v1 does not support --on-conflict version (in-place file versioning is Clowder v2 only). "
            "Use --on-conflict skip or --on-conflict duplicate."
        )
    if bool(dataset_id) == bool(create_dataset_name):
        raise ConfigError("Specify exactly one of --dataset <id> or --create-dataset <name>.")

    # Local files are collected before any remote dataset is created, so a missing
    # or invalid source never leaves an empty dataset behind.
    plan, plan_warnings = _collect_local_plan(local_path, remote_folder=remote_folder, archive_zarr=archive_zarr)
    src = local_path.resolve()

    remote_by_rel: dict[str, list[RemoteFile]] = {}
    folders: dict[str, str] = {}  # path -> id
    if dataset_id:
        ds_id = validate_resource_id(dataset_id, "dataset id")
        for rf in client.list_dataset_files(ds_id):
            remote_by_rel.setdefault(rf.rel_path, []).append(rf)
        try:
            folders = {path: fid for fid, path in client.list_dataset_folders(ds_id).items()}
        except (AuthError, ApiError) as exc:
            unavailable = isinstance(exc, AuthError) or exc.status_code == 404
            if not unavailable or any("/" in rel for _, rel, _ in plan):
                raise
    elif dry_run:
        ds_id = f"<new:{create_dataset_name}>"
    else:
        ds_id = client.create_dataset(
            create_dataset_name,
            description=description,
            space_id=space_id,
            collection_id=collection_id,
            license_id=license_id,
        )

    is_direct_zarr = archive_zarr and _is_ome_zarr_dir(src)
    state_path = state_file or _push_state_path(client, src, ds_id, is_direct_zarr)
    state, summary = _new_transfer("push", client, ds_id, src, dry_run, state_path)
    summary.warnings += plan_warnings

    with _staging_dir_outside(src) if archive_zarr and not dry_run else nullcontext() as staging:
        tasks: list[tuple[Path, str, RemoteFile | None]] = []  # the last item: file to version
        for idx, (path, rel, is_zarr) in enumerate(plan):
            matches = remote_by_rel.get(rel, [])
            rec = state.get(rel)
            unchanged = False
            if is_zarr and (dry_run or (matches and on_conflict == "skip")):
                size = dir_size_bytes(path)
            else:
                if is_zarr:
                    archive = Path(staging, str(idx), posixpath.basename(rel))
                    create_zip64_archive(path, archive)
                    path = archive
                st = path.stat()
                size = st.st_size
                unchanged = (
                    rec is not None
                    and size == rec.size
                    and any(rf.id == rec.file_id for rf in matches)
                    and ((not is_zarr and st.st_mtime_ns == rec.mtime_ns) or sha256_file(path) == rec.sha256)
                )

            item = TransferItemResult(rel_path=rel, action="skipped", size=size)
            if unchanged and on_conflict != "duplicate":
                item.file_id, item.version_num = rec.file_id, rec.version_num
                item.reason = "unchanged (matches local state)"
            elif matches and on_conflict == "skip":
                item.file_id, item.version_num = matches[0].id, matches[0].version_num
                item.reason = "already exists remotely"
            else:
                target = _version_target(rel, matches, rec) if matches and on_conflict == "version" else None
                if not dry_run:
                    tasks.append((path, rel, target))
                    continue
                item.action = "would_update" if target else "would_push"
                item.file_id = target.id if target else None
            summary.items.append(item)

        for folder in sorted({posixpath.dirname(rel) for _, rel, target in tasks if not target} - {""}):
            client.ensure_folder_path(ds_id, folder, folders)

        state_lock = threading.Lock()

        def push_one(path: Path, rel: str, target: RemoteFile | None) -> TransferItemResult:
            def fingerprint() -> tuple[int, int, int, str]:
                st = path.stat()
                return st.st_size, st.st_mtime_ns, st.st_ino, sha256_file(path)

            try:
                # Taken before and after the upload, so a source that changes
                # while it is sent is never recorded as "unchanged".
                before = fingerprint()
                size, mtime_ns, _, digest = before
                if target:
                    uploaded = client.update_file_version(
                        target.id, path, dataset_id=ds_id, content_type=target.content_type
                    )
                else:
                    folder_id = folders.get(posixpath.dirname(rel))
                    uploaded = client.upload_file(ds_id, path, folder_id=folder_id, extract=extract)
                result = TransferItemResult(
                    rel_path=rel,
                    action="updated" if target else "pushed",
                    file_id=uploaded.id,
                    size=size,
                    sha256=digest,
                    version_num=uploaded.version_num,
                )
                try:
                    stable = fingerprint() == before
                except OSError:
                    stable = False
                with state_lock:
                    if not stable:
                        state.remove(rel)
                        summary.warnings.append(
                            f"Local source {rel!r} changed during upload; omitted transfer "
                            "receipt so the next push will re-verify and upload the latest bytes."
                        )
                        result.size, result.sha256 = uploaded.size, None
                        result.reason = "source changed during upload (receipt omitted)"
                        return result
                    state.record(
                        rel_path=rel,
                        file_id=uploaded.id,
                        size=size,
                        mtime_ns=mtime_ns,
                        sha256=digest,
                        version_num=uploaded.version_num,
                    )
                    try:
                        state.maybe_checkpoint()
                    except OSError as exc:
                        summary.warnings.append(f"Could not save transfer receipt ({state.path}): {exc}")
                return result
            except Exception as exc:
                return TransferItemResult(
                    rel_path=rel,
                    action="error",
                    file_id=target.id if target else None,
                    error=client.transport.redact(exc),
                )

        try:
            summary.items += _run_all(push_one, tasks, max(1, min(workers, MAX_PUSH_WORKERS)))
        finally:
            try:
                state.flush()
            except OSError as exc:
                summary.warnings.append(f"Could not flush transfer receipt ({state.path}): {exc}")

    summary.items.sort(key=lambda i: i.rel_path)
    return summary
