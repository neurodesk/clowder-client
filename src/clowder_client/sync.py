"""High-level pull and push orchestration with folder trees, receipts, and safeguards."""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from .client import ClowderClient
from .config import cache_dir
from .errors import ApiError, AuthError, ClowderError, ConfigError, PathSafetyError, redact_secrets
from .models import RemoteFile, TransferItemResult, TransferSummary
from .paths import (
    check_free_space,
    create_zip64_archive,
    dir_size_bytes,
    safe_extract_zip,
    safe_join_under,
    sanitize_rel_path,
    sha256_file,
    validate_resource_id,
)
from .state import DEFAULT_STATE_FILENAME, LocalTransferState

MAX_PULL_WORKERS = 16
MAX_PUSH_WORKERS = 8
_IGNORED_NAMES = {DEFAULT_STATE_FILENAME, ".clowder-metadata", ".DS_Store"}


def _is_ome_zarr_dir(path: Path) -> bool:
    if not path.is_dir():
        return False
    return (path / "zarr.json").is_file() or (path / ".zgroup").is_file()


def _zarr_extract_rel_path(archive_rel: str) -> str | None:
    lower = archive_rel.lower()
    if lower.endswith(".zarr.zip"):
        return sanitize_rel_path(archive_rel[: -len(".zip")])
    if lower.endswith(".ozx"):
        return sanitize_rel_path(archive_rel[: -len(".ozx")] + ".zarr")
    return None


def _disambiguated_candidate(rel_path: str, suffix: str) -> str:
    parent = posixpath.dirname(rel_path)
    name = posixpath.basename(rel_path)
    lower = name.lower()
    if lower.endswith(".ome.zarr.zip"):
        ext = name[-len(".ome.zarr.zip") :]
        stem = name[: -len(".ome.zarr.zip")]
    elif lower.endswith(".zarr.zip"):
        ext = name[-len(".zarr.zip") :]
        stem = name[: -len(".zarr.zip")]
    else:
        stem, ext = posixpath.splitext(name)
    new_name = f"{stem}__{suffix}{ext}"
    return posixpath.join(parent, new_name) if parent else new_name


def _resolve_duplicate_remote_paths(
    files: list[RemoteFile], *, on_duplicate: str
) -> list[tuple[RemoteFile, str]]:
    if on_duplicate not in ("fail", "disambiguate"):
        raise ConfigError(f"Invalid --on-duplicate policy {on_duplicate!r}: use 'fail' or 'disambiguate'.")
    counts: dict[str, list[RemoteFile]] = {}
    for rf in files:
        counts.setdefault(rf.rel_path, []).append(rf)

    collisions = {p: group for p, group in counts.items() if len(group) > 1}
    if collisions and on_duplicate == "fail":
        details = "; ".join(
            f"{p!r} (ids: {', '.join(f.id for f in group)})"
            for p, group in sorted(collisions.items())
        )
        raise ApiError(
            f"Remote dataset contains duplicate filenames at the same path: {details}. "
            "Re-run with --on-duplicate disambiguate to pull all copies safely."
        )

    # Reserve all non-colliding target paths first so disambiguated names cannot
    # collide with an existing ordinary file or with one another.
    reserved: set[str] = {p for p in counts if p not in collisions}
    resolved: list[tuple[RemoteFile, str]] = []

    for rf in files:
        if rf.rel_path not in collisions:
            resolved.append((rf, rf.rel_path))
            continue

        candidates = [
            _disambiguated_candidate(rf.rel_path, rf.id[:8]),
            _disambiguated_candidate(rf.rel_path, rf.id),
        ]
        chosen: str | None = None
        for cand in candidates:
            if cand not in reserved:
                chosen = cand
                break
        if chosen is None:
            idx = 1
            while True:
                cand = _disambiguated_candidate(rf.rel_path, f"{rf.id}_{idx}")
                if cand not in reserved:
                    chosen = cand
                    break
                idx += 1
        reserved.add(chosen)
        resolved.append((rf, chosen))

    if len(reserved) != len(resolved):
        raise ApiError("Internal error: duplicate pull target paths remained after disambiguation.")
    return resolved


def _check_path_hierarchy_collisions(
    target_paths: list[str],
    *,
    extract_targets: dict[str, str] | None = None,
    reserved_file_paths: set[str] | None = None,
    reserved_dir_prefixes: set[str] | None = None,
) -> None:
    """Reject pulls where file/dir paths, Zarr extracts, or generated state/metadata paths collide."""
    file_set = set(target_paths)
    dir_prefixes: set[str] = set()
    for rel in target_paths:
        parts = rel.split("/")
        for i in range(1, len(parts)):
            dir_prefixes.add("/".join(parts[:i]))

    overlap = sorted(file_set & dir_prefixes)
    if overlap:
        raise ApiError(
            f"Remote dataset has conflicting file and directory path(s): {', '.join(repr(p) for p in overlap)}."
        )

    if reserved_file_paths:
        res_hits = sorted(file_set & reserved_file_paths)
        if res_hits:
            raise ApiError(
                f"Remote dataset contains file(s) colliding with local tool output path(s): "
                f"{', '.join(repr(p) for p in res_hits)}. Pass --state-file <path-outside-dest> "
                "to avoid overwriting remote files."
            )
        res_dir_hits = sorted(dir_prefixes & reserved_file_paths)
        if res_dir_hits:
            raise ApiError(
                f"Remote dataset directory collides with local state path(s): "
                f"{', '.join(repr(p) for p in res_dir_hits)}. Pass --state-file <path-outside-dest>."
            )

    if reserved_dir_prefixes:
        for res_dir in sorted(reserved_dir_prefixes):
            prefix = f"{res_dir}/"
            if res_dir in file_set or any(p.startswith(prefix) for p in file_set):
                raise ApiError(
                    f"Remote dataset contains path(s) colliding with generated metadata directory "
                    f"{res_dir!r}; re-run without --metadata or pull into a different directory."
                )

    if extract_targets:
        seen_extracts: dict[str, str] = {}
        for archive_rel, extract_rel in extract_targets.items():
            if extract_rel in seen_extracts:
                raise ApiError(
                    f"Multiple archives target the same extraction directory {extract_rel!r}: "
                    f"{seen_extracts[extract_rel]!r} and {archive_rel!r}."
                )
            seen_extracts[extract_rel] = archive_rel
            if extract_rel in file_set:
                raise ApiError(
                    f"Archive extraction target {extract_rel!r} (from {archive_rel!r}) collides "
                    "with a remote file of the same name."
                )
            prefix = f"{extract_rel}/"
            for other in file_set:
                if other.startswith(prefix):
                    raise ApiError(
                        f"Archive extraction target {extract_rel!r} (from {archive_rel!r}) overlaps "
                        f"with remote file {other!r}."
                    )


def _filter_by_folder(files: list[RemoteFile], folder_prefix: str | None) -> list[RemoteFile]:
    if not folder_prefix:
        return files
    norm = sanitize_rel_path(folder_prefix)
    prefix_slash = f"{norm}/"
    return [f for f in files if f.rel_path == norm or f.rel_path.startswith(prefix_slash)]


def _write_json_atomic(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{os.urandom(6).hex()}.tmp"
    try:
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _staging_root_outside(src: Path) -> Path:
    """Choose a writable staging directory guaranteed to be outside ``src``."""
    src_resolved = src.resolve()
    candidates = [cache_dir() / "tmp", Path(tempfile.gettempdir())]
    for cand in candidates:
        try:
            cand.mkdir(parents=True, exist_ok=True)
            cand_resolved = cand.resolve()
            try:
                cand_resolved.relative_to(src_resolved)
                continue  # Never stage inside the source tree
            except ValueError:
                pass
            return cand_resolved
        except OSError:
            continue
    raise ConfigError("Unable to create a writable temporary staging directory for --archive-zarr.")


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
    if file_id is not None:
        file_id = validate_resource_id(file_id, "file id")
    if on_existing not in ("skip", "overwrite"):
        raise ConfigError(f"Invalid --on-existing policy {on_existing!r}: use 'skip' or 'overwrite'.")
    workers = max(1, min(int(workers), MAX_PULL_WORKERS))

    dest_resolved = dest_dir.resolve()
    state_path = state_file or (dest_resolved / DEFAULT_STATE_FILENAME)
    state = LocalTransferState.load(
        state_path,
        server_url=client.transport.profile.url,
        api_version=client.api_version,
        dataset_id=ds_id,
    )
    summary = TransferSummary(
        operation="pull",
        api_version=client.api_version,
        dataset_id=ds_id,
        local_dir=str(dest_resolved),
        dry_run=dry_run,
    )
    if state.reset_warning:
        summary.warnings.append(state.reset_warning)

    remote_files = client.list_dataset_files(ds_id)
    if file_id:
        remote_files = [rf for rf in remote_files if rf.id == file_id]
        if not remote_files:
            raise ApiError(f"File {file_id!r} not found in dataset {ds_id!r}.")
    remote_files = _filter_by_folder(remote_files, folder_prefix)
    planned_pairs = _resolve_duplicate_remote_paths(remote_files, on_duplicate=on_duplicate)

    extract_targets: dict[str, str] = {}
    if extract_zarr:
        for _, target_rel in planned_pairs:
            ext_rel = _zarr_extract_rel_path(target_rel)
            if ext_rel:
                extract_targets[target_rel] = ext_rel

    reserved_files: set[str] = set()
    try:
        rel_state = state_path.resolve().relative_to(dest_resolved).as_posix()
        reserved_files.add(rel_state)
    except ValueError:
        pass
    reserved_dirs = {".clowder-metadata"} if export_metadata else set()

    _check_path_hierarchy_collisions(
        [rel for _, rel in planned_pairs],
        extract_targets=extract_targets if extract_zarr else None,
        reserved_file_paths=reserved_files,
        reserved_dir_prefixes=reserved_dirs,
    )

    # (rf, target_rel, dest_path, needs_download, extract_rel_or_none)
    to_process: list[tuple[RemoteFile, str, Path, bool, str | None]] = []
    required_bytes = 0

    for rf, target_rel in planned_pairs:
        dest_path = safe_join_under(dest_resolved, target_rel)
        rec = state.get(target_rel)
        extract_rel = extract_targets.get(target_rel)
        extract_dir = safe_join_under(dest_resolved, extract_rel) if extract_rel else None

        if dest_path.exists():
            local_stat = dest_path.stat()
            state_matches = (
                rec is not None
                and rec.file_id == rf.id
                and (rf.version_num is None or rec.version_num == rf.version_num)
                and local_stat.st_size == rec.size
                and (
                    local_stat.st_mtime_ns == rec.mtime_ns
                    or sha256_file(dest_path) == rec.sha256
                )
            )
            if state_matches:
                needs_extract = bool(
                    extract_rel
                    and extract_dir is not None
                    and (rec.extracted_to != extract_rel or not extract_dir.is_dir())
                )
                if needs_extract:
                    if dry_run:
                        summary.items.append(
                            TransferItemResult(
                                rel_path=target_rel,
                                action="would_pull",
                                file_id=rf.id,
                                size=local_stat.st_size,
                                version_num=rf.version_num,
                                reason="extract existing archive",
                            )
                        )
                    else:
                        to_process.append((rf, target_rel, dest_path, False, extract_rel))
                        required_bytes += local_stat.st_size
                    continue

                summary.items.append(
                    TransferItemResult(
                        rel_path=target_rel,
                        action="skipped",
                        file_id=rf.id,
                        size=local_stat.st_size,
                        version_num=rf.version_num,
                        reason="unchanged (matches local state)",
                    )
                )
                continue

            if on_existing == "skip":
                if rf.size is not None and local_stat.st_size == rf.size:
                    reason = "exists locally with matching size"
                else:
                    reason = "exists locally (pass --on-existing overwrite to replace)"
                    summary.warnings.append(
                        f"Skipped existing local file {target_rel!r} with differing or unknown size; "
                        "pass --on-existing overwrite to replace."
                    )
                summary.items.append(
                    TransferItemResult(
                        rel_path=target_rel,
                        action="skipped",
                        file_id=rf.id,
                        size=local_stat.st_size,
                        version_num=rf.version_num,
                        reason=reason,
                    )
                )
                continue

        if dry_run:
            summary.items.append(
                TransferItemResult(
                    rel_path=target_rel,
                    action="would_pull",
                    file_id=rf.id,
                    size=rf.size,
                    version_num=rf.version_num,
                )
            )
            continue

        to_process.append((rf, target_rel, dest_path, True, extract_rel))
        if rf.size and rf.size > 0:
            required_bytes += rf.size
            if extract_rel:
                required_bytes += rf.size

    if not dry_run:
        dest_resolved.mkdir(parents=True, exist_ok=True)
        if extract_zarr and any(ext for _, _, _, _, ext in to_process):
            summary.warnings.append(
                "Extracting zipped OME-Zarr archives requires up to ~2x temporary disk space."
            )
        check_free_space(dest_resolved, required_bytes)

        state_lock = threading.Lock()

        def _pull_one(
            rf: RemoteFile,
            target_rel: str,
            dest_path: Path,
            needs_download: bool,
            extract_rel: str | None,
        ) -> TransferItemResult:
            try:
                if needs_download:
                    written, digest = client.download_file(
                        rf.id,
                        dest_path,
                        expected_size=rf.size,
                        version=rf.version_num,
                    )
                    # Record verified download receipt immediately (with extracted_to=None)
                    # and flush to disk before starting Zarr extraction so even an abrupt
                    # SIGTERM/SIGKILL during extraction still leaves a durable receipt and
                    # the next default pull retries extraction instead of skipping.
                    st = dest_path.stat()
                    with state_lock:
                        state.record(
                            rel_path=target_rel,
                            file_id=rf.id,
                            size=written,
                            mtime_ns=st.st_mtime_ns,
                            sha256=digest,
                            version_num=rf.version_num,
                            extracted_to=None,
                        )
                        if extract_rel is not None:
                            state.flush()
                        else:
                            state.maybe_checkpoint()
                else:
                    written = dest_path.stat().st_size
                    digest = sha256_file(dest_path)

                if extract_rel is not None:
                    extract_dir = safe_join_under(dest_resolved, extract_rel)
                    safe_extract_zip(
                        dest_path,
                        extract_dir,
                        overwrite_existing=(on_existing == "overwrite"),
                    )
                    st = dest_path.stat()
                    with state_lock:
                        state.record(
                            rel_path=target_rel,
                            file_id=rf.id,
                            size=written,
                            mtime_ns=st.st_mtime_ns,
                            sha256=digest,
                            version_num=rf.version_num,
                            extracted_to=extract_rel,
                        )
                        state.flush()

                return TransferItemResult(
                    rel_path=target_rel,
                    action="pulled",
                    file_id=rf.id,
                    size=written,
                    sha256=digest,
                    version_num=rf.version_num,
                    reason="extracted from existing archive" if not needs_download else None,
                )
            except Exception as exc:
                return TransferItemResult(
                    rel_path=target_rel,
                    action="error",
                    file_id=rf.id,
                    error=redact_secrets(str(exc), client.transport.profile.secrets()),
                )

        try:
            if workers == 1 or len(to_process) <= 1:
                for task in to_process:
                    summary.items.append(_pull_one(*task))
            else:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futs = [pool.submit(_pull_one, *task) for task in to_process]
                    for fut in as_completed(futs):
                        summary.items.append(fut.result())
        finally:
            state.flush()

        if export_metadata:
            ext = "jsonld" if client.api_version == "1" else "json"
            try:
                ds_meta = client.get_dataset_metadata(ds_id)
                ds_meta_rel = f".clowder-metadata/dataset.{ext}"
                ds_meta_path = safe_join_under(dest_resolved, ds_meta_rel)
                _write_json_atomic(ds_meta_path, ds_meta)
                summary.metadata_files.append(ds_meta_rel)
            except (ClowderError, OSError) as exc:
                summary.warnings.append(
                    f"Failed to export dataset metadata for {ds_id}: "
                    f"{redact_secrets(str(exc), client.transport.profile.secrets())}"
                )

            for rf, _ in planned_pairs:
                try:
                    fid = validate_resource_id(rf.id, "file id")
                    f_meta = client.get_file_metadata(fid)
                    f_meta_rel = f".clowder-metadata/files/{fid}.{ext}"
                    f_meta_path = safe_join_under(dest_resolved, f_meta_rel)
                    _write_json_atomic(f_meta_path, f_meta)
                    summary.metadata_files.append(f_meta_rel)
                except (ClowderError, OSError) as exc:
                    summary.warnings.append(
                        f"Failed to export metadata for file {rf.id}: "
                        f"{redact_secrets(str(exc), client.transport.profile.secrets())}"
                    )

    summary.items.sort(key=lambda i: i.rel_path)
    return summary


def _collect_local_plan(
    source: Path,
    *,
    remote_folder: str | None = None,
    archive_zarr: bool = False,
) -> tuple[list[tuple[Path, str, bool]], list[str]]:
    """Collect ``(local_path, remote_rel_path, is_zarr_to_archive)`` entries without writing disk."""
    if not source.exists() and not source.is_symlink():
        raise ConfigError(f"Local path does not exist: {source}")
    if source.is_symlink():
        raise PathSafetyError(f"Refusing to push symlink: {source}")
    src = source.resolve()

    prefix = sanitize_rel_path(remote_folder) if remote_folder else ""
    entries: list[tuple[Path, str, bool]] = []
    warnings: list[str] = []

    if src.is_file():
        rel = posixpath.join(prefix, src.name) if prefix else src.name
        entries.append((src, sanitize_rel_path(rel), False))
        return entries, warnings

    if archive_zarr and _is_ome_zarr_dir(src):
        arc_name = f"{src.name}.zip"
        rel = posixpath.join(prefix, arc_name) if prefix else arc_name
        entries.append((src, sanitize_rel_path(rel), True))
        return entries, warnings

    for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
        current = Path(dirpath)
        rel_dir = current.relative_to(src)
        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            if dname in _IGNORED_NAMES:
                continue
            dpath = current / dname
            if dpath.is_symlink():
                warnings.append(f"Skipping symlink directory: {dpath}")
                continue
            if archive_zarr and _is_ome_zarr_dir(dpath):
                rel_sub = (rel_dir / f"{dname}.zip").as_posix() if str(rel_dir) != "." else f"{dname}.zip"
                full_rel = posixpath.join(prefix, rel_sub) if prefix else rel_sub
                entries.append((dpath, sanitize_rel_path(full_rel), True))
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            if fname in _IGNORED_NAMES or fname.endswith(".part"):
                continue
            fpath = current / fname
            if fpath.is_symlink():
                warnings.append(f"Skipping symlink file: {fpath}")
                continue
            rel_sub = (rel_dir / fname).as_posix() if str(rel_dir) != "." else fname
            full_rel = posixpath.join(prefix, rel_sub) if prefix else rel_sub
            entries.append((fpath, sanitize_rel_path(full_rel), False))

    seen_remote: dict[str, Path] = {}
    for src_item, rel_item, _ in entries:
        prev = seen_remote.get(rel_item)
        if prev is not None:
            raise ConfigError(
                f"Conflicting local inputs map to the same remote path {rel_item!r}: "
                f"{prev.name!r} and {src_item.name!r}. "
                "Remove one of them (for example an extracted .zarr alongside its .zarr.zip) "
                "or push a specific file/directory instead."
            )
        seen_remote[rel_item] = src_item

    return entries, warnings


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
    if on_conflict not in ("skip", "version", "duplicate"):
        raise ConfigError(
            f"Invalid --on-conflict policy {on_conflict!r}: use 'skip', 'version', or 'duplicate'."
        )
    if on_conflict == "version" and client.api_version == "1":
        raise ConfigError(
            "Clowder v1 does not support --on-conflict version (in-place file versioning is Clowder v2 only). "
            "Use --on-conflict skip or --on-conflict duplicate."
        )
    if bool(dataset_id) == bool(create_dataset_name):
        raise ConfigError("Specify exactly one of --dataset <id> or --create-dataset <name>.")
    if dataset_id is not None:
        dataset_id = validate_resource_id(dataset_id, "dataset id")

    workers = max(1, min(int(workers), MAX_PUSH_WORKERS))

    # Validate and collect local files BEFORE creating any remote dataset so
    # missing/invalid sources never leave empty orphaned datasets behind.
    local_plan, collect_warnings = _collect_local_plan(
        local_path,
        remote_folder=remote_folder,
        archive_zarr=archive_zarr,
    )
    src = local_path.resolve()
    base_dir = src if src.is_dir() else src.parent
    needs_nested_folders = any("/" in rel for _, rel, _ in local_plan)

    if create_dataset_name:
        if dry_run:
            eff_dataset_id = f"<new:{create_dataset_name}>"
            existing_files: list[RemoteFile] = []
            existing_folders: dict[str, str] = {}
        else:
            created = client.create_dataset(
                create_dataset_name,
                description=description,
                space_id=space_id,
                collection_id=collection_id,
                license_id=license_id,
            )
            eff_dataset_id = created.id
            existing_files = []
            existing_folders = {}
    else:
        assert dataset_id is not None
        eff_dataset_id = dataset_id
        existing_files = client.list_dataset_files(eff_dataset_id)
        try:
            existing_folders = {
                f.rel_path: f.id for f in client.list_dataset_folders(eff_dataset_id)
            }
        except AuthError:
            if needs_nested_folders:
                raise
            existing_folders = {}
        except ApiError as exc:
            if exc.status_code == 404 and not needs_nested_folders:
                existing_folders = {}
            else:
                raise

    if state_file is not None:
        state_path = state_file
    else:
        local_candidate = base_dir / DEFAULT_STATE_FILENAME
        is_direct_zarr = archive_zarr and _is_ome_zarr_dir(src)
        # Reuse a local pull receipt when pushing from a writable non-Zarr workspace;
        # otherwise store push receipts under XDG cache so read-only HPC mounts and
        # direct OME-Zarr stores are never modified.
        if (not is_direct_zarr) and local_candidate.is_file() and os.access(base_dir, os.W_OK):
            state_path = local_candidate
        elif (not is_direct_zarr) and os.access(base_dir, os.W_OK):
            state_path = local_candidate
        else:
            key_src = f"{client.transport.profile.url}|{client.api_version}|{eff_dataset_id}|{src}"
            digest_key = hashlib.sha256(key_src.encode("utf-8")).hexdigest()[:16]
            state_path = cache_dir() / "state" / f"push-{digest_key}.json"

    state = LocalTransferState.load(
        state_path,
        server_url=client.transport.profile.url,
        api_version=client.api_version,
        dataset_id=eff_dataset_id,
    )
    summary = TransferSummary(
        operation="push",
        api_version=client.api_version,
        dataset_id=eff_dataset_id,
        local_dir=str(src),
        dry_run=dry_run,
    )
    if state.reset_warning:
        summary.warnings.append(state.reset_warning)
    summary.warnings.extend(collect_warnings)

    remote_by_rel: dict[str, list[RemoteFile]] = {}
    for rf in existing_files:
        remote_by_rel.setdefault(rf.rel_path, []).append(rf)

    # Plan operations and stage any Zarr archives outside `src` (only when not dry_run).
    staging_parent = _staging_root_outside(src) if (archive_zarr and not dry_run) else None
    tmp_ctx = (
        tempfile.TemporaryDirectory(prefix="clowder-zarr-", dir=str(staging_parent))
        if staging_parent is not None
        else None
    )

    try:
        temp_dir = Path(tmp_ctx.name) if tmp_ctx is not None else None
        # (upload_path, rel_path, mode: "new"|"version", existing_rf_or_none)
        to_upload: list[tuple[Path, str, str, RemoteFile | None]] = []
        needed_folders: set[str] = set()

        for idx, (item_path, rel_path, is_zarr) in enumerate(local_plan):
            existing_matches = remote_by_rel.get(rel_path, [])
            rec = state.get(rel_path)

            if is_zarr:
                est_size = dir_size_bytes(item_path)
                if existing_matches and on_conflict == "skip":
                    summary.items.append(
                        TransferItemResult(
                            rel_path=rel_path,
                            action="skipped",
                            file_id=existing_matches[0].id,
                            size=est_size,
                            version_num=existing_matches[0].version_num,
                            reason="already exists remotely",
                        )
                    )
                    continue
                if dry_run:
                    if existing_matches and on_conflict == "version":
                        if len(existing_matches) > 1 and (
                            rec is None or not any(rf.id == rec.file_id for rf in existing_matches)
                        ):
                            raise ApiError(
                                f"Ambiguous remote target for --on-conflict version at {rel_path!r}: "
                                f"multiple remote files exist ({', '.join(rf.id for rf in existing_matches)})."
                            )
                        target_rf = (
                            next(rf for rf in existing_matches if rec and rf.id == rec.file_id)
                            if (rec and any(rf.id == rec.file_id for rf in existing_matches))
                            else existing_matches[0]
                        )
                        summary.items.append(
                            TransferItemResult(
                                rel_path=rel_path,
                                action="would_update",
                                file_id=target_rf.id,
                                size=est_size,
                            )
                        )
                    else:
                        summary.items.append(
                            TransferItemResult(
                                rel_path=rel_path,
                                action="would_push",
                                size=est_size,
                            )
                        )
                    continue

                assert temp_dir is not None
                arc_dir = temp_dir / str(idx)
                arc_dir.mkdir(parents=True, exist_ok=True)
                arc_path = arc_dir / posixpath.basename(rel_path)
                create_zip64_archive(item_path, arc_path)
                upload_path = arc_path
            else:
                upload_path = item_path

            st = upload_path.stat()
            unchanged_in_state = (
                rec is not None
                and st.st_size == rec.size
                and (
                    (not is_zarr and st.st_mtime_ns == rec.mtime_ns)
                    or sha256_file(upload_path) == rec.sha256
                )
                and any(rf.id == rec.file_id for rf in existing_matches)
            )
            if unchanged_in_state and on_conflict != "duplicate":
                summary.items.append(
                    TransferItemResult(
                        rel_path=rel_path,
                        action="skipped",
                        file_id=rec.file_id,
                        size=st.st_size,
                        version_num=rec.version_num,
                        reason="unchanged (matches local state)",
                    )
                )
                continue

            if existing_matches:
                if on_conflict == "skip":
                    summary.items.append(
                        TransferItemResult(
                            rel_path=rel_path,
                            action="skipped",
                            file_id=existing_matches[0].id,
                            size=st.st_size,
                            version_num=existing_matches[0].version_num,
                            reason="already exists remotely",
                        )
                    )
                    continue
                if on_conflict == "version":
                    matched_by_state = (
                        [rf for rf in existing_matches if rec is not None and rf.id == rec.file_id]
                    )
                    if matched_by_state:
                        target_rf = matched_by_state[0]
                    elif len(existing_matches) == 1:
                        target_rf = existing_matches[0]
                    else:
                        raise ApiError(
                            f"Ambiguous remote target for --on-conflict version at {rel_path!r}: "
                            f"multiple remote files exist ({', '.join(rf.id for rf in existing_matches)}) "
                            "and no local state record identifies which file to version."
                        )
                    if dry_run:
                        summary.items.append(
                            TransferItemResult(
                                rel_path=rel_path,
                                action="would_update",
                                file_id=target_rf.id,
                                size=st.st_size,
                            )
                        )
                    else:
                        to_upload.append((upload_path, rel_path, "version", target_rf))
                    continue

            if dry_run:
                summary.items.append(
                    TransferItemResult(
                        rel_path=rel_path,
                        action="would_push",
                        size=st.st_size,
                    )
                )
            else:
                parent_rel = posixpath.dirname(rel_path)
                if parent_rel:
                    needed_folders.add(parent_rel)
                to_upload.append((upload_path, rel_path, "new", None))

        if not dry_run:
            for folder_rel in sorted(needed_folders, key=lambda p: (p.count("/"), p)):
                client.ensure_folder_path(eff_dataset_id, folder_rel, existing_folders)

            state_lock = threading.Lock()

            def _push_one(
                upload_path: Path, rel_path: str, mode: str, existing_rf: RemoteFile | None
            ) -> TransferItemResult:
                try:
                    # Snapshot stat + digest BEFORE upload and re-verify AFTER upload so a
                    # source mutated mid-flight is never certified as "unchanged" in state.
                    pre_st = upload_path.stat()
                    pre_digest = sha256_file(upload_path)

                    if mode == "version":
                        assert existing_rf is not None
                        uploaded = client.update_file_version(
                            existing_rf.id,
                            upload_path,
                            dataset_id=eff_dataset_id,
                            content_type=existing_rf.content_type,
                        )
                        action = "updated"
                    else:
                        parent_rel = posixpath.dirname(rel_path)
                        folder_id = existing_folders.get(parent_rel) if parent_rel else None
                        uploaded = client.upload_file(
                            eff_dataset_id,
                            upload_path,
                            folder_id=folder_id,
                            extract=extract,
                        )
                        action = "pushed"

                    source_stable = False
                    try:
                        post_st = upload_path.stat()
                        if (
                            post_st.st_size == pre_st.st_size
                            and post_st.st_mtime_ns == pre_st.st_mtime_ns
                            and post_st.st_ino == pre_st.st_ino
                        ):
                            source_stable = sha256_file(upload_path) == pre_digest
                    except OSError:
                        source_stable = False

                    if source_stable:
                        with state_lock:
                            state.record(
                                rel_path=rel_path,
                                file_id=uploaded.id,
                                size=pre_st.st_size,
                                mtime_ns=pre_st.st_mtime_ns,
                                sha256=pre_digest,
                                version_num=uploaded.version_num,
                            )
                            try:
                                state.maybe_checkpoint()
                            except OSError as exc:
                                summary.warnings.append(
                                    f"Could not save transfer receipt ({state.path}): {exc}"
                                )
                        return TransferItemResult(
                            rel_path=rel_path,
                            action=action,
                            file_id=uploaded.id,
                            size=pre_st.st_size,
                            sha256=pre_digest,
                            version_num=uploaded.version_num,
                        )

                    with state_lock:
                        state.remove(rel_path)
                        summary.warnings.append(
                            f"Local source {rel_path!r} changed during upload; omitted transfer "
                            "receipt so the next push will re-verify and upload the latest bytes."
                        )
                    return TransferItemResult(
                        rel_path=rel_path,
                        action=action,
                        file_id=uploaded.id,
                        size=uploaded.size if uploaded.size is not None else pre_st.st_size,
                        sha256=None,
                        version_num=uploaded.version_num,
                        reason="source changed during upload (receipt omitted)",
                    )
                except Exception as exc:
                    return TransferItemResult(
                        rel_path=rel_path,
                        action="error",
                        file_id=existing_rf.id if existing_rf else None,
                        error=redact_secrets(str(exc), client.transport.profile.secrets()),
                    )

            try:
                if workers == 1 or len(to_upload) <= 1:
                    for item in to_upload:
                        summary.items.append(_push_one(*item))
                else:
                    with ThreadPoolExecutor(max_workers=workers) as pool:
                        futs = [pool.submit(_push_one, *item) for item in to_upload]
                        for fut in as_completed(futs):
                            summary.items.append(fut.result())
            finally:
                try:
                    state.flush()
                except OSError as exc:
                    summary.warnings.append(f"Could not flush transfer receipt ({state.path}): {exc}")
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()

    summary.items.sort(key=lambda i: i.rel_path)
    return summary
