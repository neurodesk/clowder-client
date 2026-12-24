"""The `clowder` command: pull and push microscopy data with Clowder v1 and v2."""

from __future__ import annotations

import argparse
import json
import sys
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any, Iterator, Sequence

from . import __version__
from .cleanup import exit_on_signals
from .client import ClowderClient, create_client
from .config import (
    add_or_update_profile,
    default_workspace_dir,
    list_profiles,
    remove_profile,
    resolve_profile,
    set_default_profile,
    update_profile_version,
)
from .errors import ClowderError, ConfigError, redact_secrets
from .models import TransferSummary
from .sync import pull_dataset, push_dataset


def _emit(args: argparse.Namespace, payload: Any, text: str) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True) if args.as_json else text)


def _server_settings(args: argparse.Namespace) -> dict[str, Any]:
    """The connection flags, with a secret read from stdin if one was asked for."""
    if args.api_key_stdin and args.token_stdin:
        raise ConfigError("Specify at most one of --api-key-stdin or --token-stdin.")
    settings = {
        name: getattr(args, name)
        for name in ("url", "api_version", "api_key", "token", "legacy_key_param", "ca_bundle", "allow_http", "timeout")
    }
    for name in ("api_key", "token"):
        if getattr(args, f"{name}_stdin"):
            settings[name] = sys.stdin.read().strip()
            if not settings[name]:
                raise ConfigError(f"--{name.replace('_', '-')}-stdin was specified, but stdin was empty.")
    return settings


@contextmanager
def _connect(args: argparse.Namespace) -> Iterator[ClowderClient]:
    client = create_client(
        resolve_profile(profile_name=args.profile, insecure=args.insecure, **_server_settings(args))
    )
    try:
        yield client
    finally:
        client.transport.close()


# Commands -----------------------------------------------------------------


def _cmd_profile_add(args: argparse.Namespace) -> None:
    prof = add_or_update_profile(name=args.name, set_default=args.set_default, **_server_settings(args))
    text = f"Saved profile {prof.name!r} -> {prof.url} (api_version={prof.api_version or 'auto'})"
    _emit(args, {"profile": prof.to_public_dict()}, text)


def _cmd_profile_list(args: argparse.Namespace) -> None:
    default_name, profiles = list_profiles()
    lines = [
        f"{'*' if p.name == default_name else ' '} {p.name:16s} v{p.api_version or '?':4s} "
        f"auth={'api_key' if p.api_key else 'token' if p.token else 'none':7s} {p.url}"
        for p in profiles
    ] or ["No Clowder profiles saved. Add one with: clowder profile add <name> --url <url>"]
    payload = {"default": default_name, "profiles": [p.to_public_dict() for p in profiles]}
    _emit(args, payload, "\n".join(lines))


def _cmd_profile_show(args: argparse.Namespace) -> None:
    public = resolve_profile(profile_name=args.name).to_public_dict()
    _emit(args, public, "\n".join(f"{k}: {v}" for k, v in public.items()))


def _cmd_profile_use(args: argparse.Namespace) -> None:
    set_default_profile(args.name)
    _emit(args, {"default": args.name}, f"Default profile set to {args.name!r}.")


def _cmd_profile_remove(args: argparse.Namespace) -> None:
    remove_profile(args.name)
    _emit(args, {"removed": args.name}, f"Removed profile {args.name!r}.")


def _cmd_check(args: argparse.Namespace) -> None:
    with _connect(args) as client:
        info = client.check()
        name = client.transport.profile.name
    payload = asdict(info)
    version = f" ({info.server_version})" if info.server_version else ""
    auth = "authenticated" if info.authenticated else "unauthenticated"
    if info.user:
        auth += f" as {info.user}"
    text = f"[OK] Clowder v{info.api_version}{version} at {info.url} [{auth}]"
    if args.save:
        payload["saved_version"] = name != "env" and update_profile_version(name, info.api_version)
        if payload["saved_version"]:
            text += f"\nSaved api_version={info.api_version} to profile {name!r}."
    _emit(args, payload, text)


def _cmd_ls(args: argparse.Namespace) -> None:
    if args.limit < 1:
        raise ConfigError("--limit must be a positive integer.")
    if args.resource == "files" and not args.dataset_id:
        raise ConfigError("`clowder ls files <dataset_id>` requires a dataset ID.")
    with _connect(args) as client:
        payload: dict[str, Any] = {"api_version": client.api_version}
        if args.resource == "files":
            payload["dataset_id"] = args.dataset_id
            items = client.list_dataset_files(args.dataset_id)[: args.limit]
        elif args.resource == "datasets":
            items = client.list_datasets(space_id=args.space, collection_id=args.collection, limit=args.limit)
        elif args.resource == "collections":
            items = client.list_collections(space_id=args.space, limit=args.limit)
        else:
            items = client.list_spaces(limit=args.limit)
    payload[args.resource] = [asdict(item) for item in items]
    if args.resource == "files":
        lines = [
            f"{f.id}\t{'?' if f.size is None else f.size}\t"
            f"{'-' if f.version_num is None else f'v{f.version_num}'}\t{f.rel_path}"
            for f in items
        ]
    else:
        lines = [f"{item.id}\t{item.name}" for item in items]
    if args.as_json or lines:
        _emit(args, payload, "\n".join(lines))


def _report_transfer(args: argparse.Namespace, summary: TransferSummary) -> int:
    lines = [
        f"{summary.operation.upper()}{' (dry-run)' if summary.dry_run else ''} dataset={summary.dataset_id} "
        f"(Clowder v{summary.api_version}) -> {summary.local_dir}"
    ]
    for item in summary.items:
        extra = f" v{item.version_num}" if item.version_num is not None else ""
        extra += f" ({item.reason})" if item.reason else ""
        extra += f" ERROR: {item.error}" if item.error else ""
        lines.append(f"  [{item.action}] {item.rel_path}{extra}")
    if summary.metadata_files:
        lines.append(f"  metadata exported: {len(summary.metadata_files)} file(s)")
    counts = ", ".join(f"{k}={v}" for k, v in sorted(summary.counts().items())) or "none"
    lines.append(f"Summary: {counts}")
    if not args.as_json:
        for warning in summary.warnings:
            print(f"Warning: {warning}", file=sys.stderr)
    _emit(args, summary.to_compact_dict() if args.compact_json else summary.to_dict(), "\n".join(lines))
    return 0 if summary.ok else 1


def _cmd_pull(args: argparse.Namespace) -> int:
    with _connect(args) as client:
        summary = pull_dataset(
            client,
            args.dataset_id,
            Path(args.dest) if args.dest else default_workspace_dir() / args.dataset_id,
            file_id=args.file_id,
            folder_prefix=args.folder,
            on_existing=args.on_existing,
            on_duplicate=args.on_duplicate,
            workers=args.workers,
            dry_run=args.dry_run,
            export_metadata=args.metadata,
            extract_zarr=args.extract_zarr,
            state_file=args.state_file,
        )
    return _report_transfer(args, summary)


def _cmd_push(args: argparse.Namespace) -> int:
    with _connect(args) as client:
        summary = push_dataset(
            client,
            Path(args.source),
            dataset_id=args.dataset,
            create_dataset_name=args.create_dataset,
            description=args.description,
            space_id=args.space,
            collection_id=args.collection,
            license_id=args.license_id,
            remote_folder=args.remote_folder,
            on_conflict=args.on_conflict,
            extract=not args.no_extract,
            archive_zarr=args.archive_zarr,
            workers=args.workers,
            dry_run=args.dry_run,
            state_file=args.state_file,
        )
    return _report_transfer(args, summary)


# Arguments ----------------------------------------------------------------


def _add_json_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", dest="as_json", action="store_true", help="Emit machine-readable JSON output.")


def _add_server_flags(parser: argparse.ArgumentParser, *, saving: bool = False) -> None:
    """Flags describing a server, for a saved profile (``saving``) or one invocation."""
    conn = parser.add_argument_group("connection")
    add = conn.add_argument
    if not saving:
        add("--profile", "-p", help="Saved profile name (or CLOWDER_PROFILE).")
        add(
            "--insecure",
            action="store_true",
            help="Disable TLS verification for this invocation only (never saved in profiles).",
        )
    add(
        "--url",
        required=saving,
        help="Clowder base URL, reverse-proxy path included (or CLOWDER_URL / SCIDESKTOP_CLOWDER_URL).",
    )
    add("--api-version", choices=("auto", "1", "2"), help="Clowder API version (default: auto; or CLOWDER_VERSION).")
    add("--api-key", help="API key (prefer CLOWDER_API_KEY or --api-key-stdin).")
    add(
        "--api-key-stdin",
        action="store_true",
        help="Read API key from stdin (avoids shell history and process listing).",
    )
    add("--token", help="External bearer token for Clowder v2 (or CLOWDER_TOKEN).")
    add("--token-stdin", action="store_true", help="Read bearer token from stdin.")
    add(
        "--legacy-key-param",
        action="store_true",
        default=None,
        help="Send Clowder v1 API key via ?key= query parameter instead of X-API-Key header.",
    )
    add("--ca-bundle", help="Path to custom CA certificate bundle (or SSL_CERT_FILE).")
    add("--allow-http", action="store_true", default=None, help="Allow plaintext http:// for non-loopback hosts.")
    add("--timeout", type=float, help="Read/write timeout in seconds (default: 600).")
    _add_json_flag(parser)


def _add_transfer_flags(parser: argparse.ArgumentParser, *, workers: int, max_workers: int) -> None:
    parser.add_argument(
        "--workers",
        type=int,
        default=workers,
        help=f"Concurrent transfers (default: {workers}, max: {max_workers}).",
    )
    parser.add_argument("--state-file", type=Path, help="Custom path for local transfer state/receipt JSON.")
    parser.add_argument("--dry-run", action="store_true", help="Plan transfers without making them.")
    parser.add_argument(
        "--compact-json",
        action="store_true",
        help="Emit bounded JSON summary (counts + up to 50 errors) suitable for large transfers.",
    )
    _add_server_flags(parser)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="clowder",
        description="Pull and push datasets with NCSA Clowder v1 and Clowder v2.",
    )
    parser.add_argument("--version", action="version", version=f"clowder {__version__}")
    parser.set_defaults(compact_json=False)
    sub = parser.add_subparsers(required=True)

    def command(group: Any, name: str, run: Any, help_text: str) -> argparse.ArgumentParser:
        cmd = group.add_parser(name, help=help_text)
        cmd.set_defaults(run=run)
        return cmd

    profile = sub.add_parser("profile", help="Manage saved Clowder server profiles.").add_subparsers(required=True)
    p_add = command(profile, "add", _cmd_profile_add, "Add or update a Clowder server profile.")
    p_add.add_argument("name", help="Profile name.")
    p_add.add_argument("--default", dest="set_default", action="store_true", help="Set as default profile.")
    _add_server_flags(p_add, saving=True)
    _add_json_flag(command(profile, "list", _cmd_profile_list, "List saved profiles."))
    p_show = command(profile, "show", _cmd_profile_show, "Show a profile (secrets redacted).")
    p_show.add_argument("name", nargs="?")
    _add_json_flag(p_show)
    for name, run, help_text in (
        ("use", _cmd_profile_use, "Set the default profile."),
        ("remove", _cmd_profile_remove, "Remove a saved profile."),
    ):
        p_named = command(profile, name, run, help_text)
        p_named.add_argument("name")
        _add_json_flag(p_named)

    p_check = command(sub, "check", _cmd_check, "Detect API version and verify server connectivity/auth.")
    p_check.add_argument(
        "--save",
        action="store_true",
        help="Persist the detected API version back into the selected saved profile.",
    )
    _add_server_flags(p_check)

    p_ls = command(sub, "ls", _cmd_ls, "List datasets, files, or (v1-only) spaces/collections.")
    p_ls.add_argument("resource", choices=("datasets", "files", "spaces", "collections"))
    p_ls.add_argument("dataset_id", nargs="?", help="Dataset ID (required for `ls files`).")
    p_ls.add_argument("--space", help="Filter by Space ID (Clowder v1 only).")
    p_ls.add_argument("--collection", help="Filter by Collection ID (Clowder v1 only).")
    p_ls.add_argument("--limit", type=int, default=100, help="Maximum items to return (default: 100).")
    _add_server_flags(p_ls)

    p_pull = command(sub, "pull", _cmd_pull, "Pull files (and folder structure) from a Clowder dataset.")
    p_pull.add_argument("dataset_id", help="Clowder dataset ID.")
    p_pull.add_argument(
        "dest", nargs="?", help="Destination directory (defaults to ./<dataset_id> in persistent workspace)."
    )
    p_pull.add_argument("--file", dest="file_id", help="Pull only a single file ID from the dataset.")
    p_pull.add_argument("--folder", help="Pull only files beneath this dataset folder prefix.")
    p_pull.add_argument(
        "--on-existing",
        choices=("skip", "overwrite"),
        default="skip",
        help="Action when a local file already exists (default: skip).",
    )
    p_pull.add_argument(
        "--on-duplicate",
        choices=("fail", "disambiguate"),
        default="fail",
        help="Action when remote dataset has duplicate filenames in the same folder (default: fail).",
    )
    p_pull.add_argument("--metadata", action="store_true", help="Export dataset and file metadata sidecars.")
    p_pull.add_argument(
        "--extract-zarr",
        action="store_true",
        help="Extract pulled .zarr.zip / .ozx archives into directories for Neuroglancer.",
    )
    _add_transfer_flags(p_pull, workers=4, max_workers=16)

    p_push = command(sub, "push", _cmd_push, "Push a local file or directory tree to a Clowder dataset.")
    p_push.add_argument("source", help="Local file or directory to upload.")
    p_push.add_argument("--dataset", help="Target existing dataset ID.")
    p_push.add_argument("--create-dataset", help="Create a new dataset with this name and upload into it.")
    p_push.add_argument("--description", default="", help="Dataset description when using --create-dataset.")
    p_push.add_argument("--space", help="Space ID when creating a Clowder v1 dataset.")
    p_push.add_argument("--collection", help="Collection ID when creating a Clowder v1 dataset.")
    p_push.add_argument("--license-id", help="License ID when creating a Clowder v2 dataset (default: 'CC BY').")
    p_push.add_argument("--remote-folder", help="Target folder path inside the dataset.")
    p_push.add_argument(
        "--on-conflict",
        choices=("skip", "version", "duplicate"),
        default="skip",
        help="Action when a file already exists at the remote path (default: skip; 'version' is v2 only).",
    )
    p_push.add_argument(
        "--no-extract",
        action="store_true",
        help="Pass extract=false on Clowder v1 uploads to avoid triggering extractors.",
    )
    p_push.add_argument(
        "--archive-zarr",
        action="store_true",
        help="Package OME-Zarr directories into ZIP64 .zarr.zip archives before uploading.",
    )
    _add_transfer_flags(p_push, workers=2, max_workers=8)
    return parser


def _report_error(args: argparse.Namespace, message: str, kind: str) -> None:
    if args.as_json:
        _emit(args, {"ok": False, "error": message, "error_type": kind}, "")
        sys.stdout.flush()
    else:
        print(f"Error: {message}", file=sys.stderr, flush=True)


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    args.as_json = args.as_json or args.compact_json
    exit_on_signals(lambda: _report_error(args, "Interrupted by user.", "KeyboardInterrupt"))
    try:
        return args.run(args) or 0
    except ClowderError as exc:
        error, code, message = exc, exc.exit_code, str(exc)
    except OSError as exc:
        error, code, message = exc, 1, f"Filesystem error: {exc}"
    _report_error(args, redact_secrets(message), type(error).__name__)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
