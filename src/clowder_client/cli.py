#!/opt/conda/bin/python3 -I
"""The `clowder` command: pull and push microscopy data with Clowder v1 and v2."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

# Under `python3 -I` (isolated mode), the script's directory is not on sys.path.
_LIB_DIR = str(Path(__file__).resolve().parent)
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

from clowder_sync import __version__  # noqa: E402
from clowder_sync.client import create_client  # noqa: E402
from clowder_sync.config import (  # noqa: E402
    add_or_update_profile,
    default_workspace_dir,
    list_profiles,
    remove_profile,
    resolve_profile,
    set_default_profile,
    update_profile_version,
)
from clowder_sync.errors import ClowderError, ConfigError, redact_secrets  # noqa: E402
from clowder_sync.models import Profile, TransferSummary  # noqa: E402
from clowder_sync.sync import pull_dataset, push_dataset  # noqa: E402

MANIFEST_PATH = Path("/opt/scidesktop/manifest.d/clowder.json")


def _version_string() -> str:
    sha = None
    if MANIFEST_PATH.is_file():
        try:
            data = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
            sha = data.get("cli_sha256")
        except (OSError, json.JSONDecodeError):
            sha = None
    if sha:
        return f"clowder {__version__} ({sha[:12]})"
    return f"clowder {__version__}"


def _read_secret_from_stdin(flag_name: str) -> str:
    raw = sys.stdin.read().strip()
    if not raw:
        raise ConfigError(f"{flag_name} was specified, but stdin was empty.")
    return raw


def _read_stdin_secrets(args: argparse.Namespace) -> tuple[str | None, str | None]:
    want_key = bool(getattr(args, "api_key_stdin", False))
    want_tok = bool(getattr(args, "token_stdin", False))
    if want_key and want_tok:
        raise ConfigError("Specify at most one of --api-key-stdin or --token-stdin.")
    api_key = _read_secret_from_stdin("--api-key-stdin") if want_key else args.api_key
    token = _read_secret_from_stdin("--token-stdin") if want_tok else args.token
    return api_key, token


def _add_connection_flags(parser: argparse.ArgumentParser) -> None:
    conn = parser.add_argument_group("connection")
    conn.add_argument("--profile", "-p", help="Saved profile name (or CLOWDER_PROFILE).")
    conn.add_argument("--url", help="Clowder base URL (or CLOWDER_URL / SCIDESKTOP_CLOWDER_URL).")
    conn.add_argument(
        "--api-version",
        choices=("auto", "1", "2"),
        default=None,
        help="Clowder API version (1, 2, or auto; or CLOWDER_VERSION).",
    )
    conn.add_argument("--api-key", help="API key (prefer CLOWDER_API_KEY or --api-key-stdin).")
    conn.add_argument(
        "--api-key-stdin",
        action="store_true",
        help="Read API key from stdin (avoids shell history and process listing).",
    )
    conn.add_argument("--token", help="External bearer token for Clowder v2 (or CLOWDER_TOKEN).")
    conn.add_argument(
        "--token-stdin",
        action="store_true",
        help="Read bearer token from stdin.",
    )
    conn.add_argument(
        "--legacy-key-param",
        action="store_true",
        default=None,
        help="Send Clowder v1 API key via ?key= query parameter instead of X-API-Key header.",
    )
    conn.add_argument("--ca-bundle", help="Path to custom CA certificate bundle (or SSL_CERT_FILE).")
    conn.add_argument(
        "--allow-http",
        action="store_true",
        default=None,
        help="Allow plaintext http:// for non-loopback hosts.",
    )
    conn.add_argument(
        "--insecure",
        action="store_true",
        default=False,
        help="Disable TLS verification for this invocation only (never saved in profiles).",
    )
    conn.add_argument("--timeout", type=float, default=None, help="Read/write timeout in seconds (default: 600).")
    conn.add_argument("--json", dest="as_json", action="store_true", help="Emit machine-readable JSON output.")


def _profile_from_args(args: argparse.Namespace) -> Profile:
    api_key, token = _read_stdin_secrets(args)
    return resolve_profile(
        profile_name=args.profile,
        url=args.url,
        api_version=args.api_version,
        api_key=api_key,
        token=token,
        legacy_key_param=args.legacy_key_param,
        ca_bundle=args.ca_bundle,
        allow_http=args.allow_http,
        timeout=args.timeout,
        insecure=args.insecure,
    )


def _emit_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True))


def _print_summary(summary: TransferSummary) -> None:
    mode = " (dry-run)" if summary.dry_run else ""
    print(
        f"{summary.operation.upper()}{mode} dataset={summary.dataset_id} "
        f"(Clowder v{summary.api_version}) -> {summary.local_dir}"
    )
    for item in summary.items:
        extra = ""
        if item.version_num is not None:
            extra += f" v{item.version_num}"
        if item.reason:
            extra += f" ({item.reason})"
        if item.error:
            extra += f" ERROR: {item.error}"
        print(f"  [{item.action}] {item.rel_path}{extra}")
    if summary.metadata_files:
        print(f"  metadata exported: {len(summary.metadata_files)} file(s)")
    for warn in summary.warnings:
        print(f"Warning: {warn}", file=sys.stderr)
    counts = ", ".join(f"{k}={v}" for k, v in sorted(summary.counts().items())) or "none"
    print(f"Summary: {counts}")


def _cmd_profile(args: argparse.Namespace) -> int:
    action = args.profile_action
    if action == "add":
        api_key, token = _read_stdin_secrets(args)
        prof = add_or_update_profile(
            name=args.name,
            url=args.url,
            api_version=args.api_version,
            api_key=api_key,
            token=token,
            legacy_key_param=args.legacy_key_param,
            ca_bundle=args.ca_bundle,
            allow_http=args.allow_http,
            timeout=args.timeout,
            set_default=bool(args.set_default),
        )
        if args.as_json:
            _emit_json({"profile": prof.to_public_dict()})
        else:
            print(f"Saved profile {prof.name!r} -> {prof.url} (api_version={prof.api_version or 'auto'})")
        return 0

    if action == "list":
        default_name, profiles = list_profiles()
        if args.as_json:
            _emit_json(
                {
                    "default": default_name,
                    "profiles": [p.to_public_dict() for p in profiles],
                }
            )
        elif not profiles:
            print("No Clowder profiles saved. Add one with: clowder profile add <name> --url <url>")
        else:
            for p in profiles:
                mark = "*" if p.name == default_name else " "
                auth = "api_key" if p.api_key else ("token" if p.token else "none")
                print(f"{mark} {p.name:16s} v{p.api_version or '?':4s} auth={auth:7s} {p.url}")
        return 0

    if action == "show":
        prof = resolve_profile(profile_name=args.name)
        if args.as_json:
            _emit_json(prof.to_public_dict())
        else:
            for k, v in prof.to_public_dict().items():
                print(f"{k}: {v}")
        return 0

    if action == "use":
        set_default_profile(args.name)
        if args.as_json:
            _emit_json({"default": args.name})
        else:
            print(f"Default profile set to {args.name!r}.")
        return 0

    if action == "remove":
        removed = remove_profile(args.name)
        if not removed:
            raise ConfigError(f"Profile {args.name!r} does not exist.")
        if args.as_json:
            _emit_json({"removed": args.name})
        else:
            print(f"Removed profile {args.name!r}.")
        return 0

    raise ConfigError(f"Unknown profile subcommand: {action!r}")


def _cmd_check(args: argparse.Namespace) -> int:
    prof = _profile_from_args(args)
    client = create_client(prof)
    try:
        info = client.check()
        saved = False
        if args.save and prof.name != "env":
            saved = update_profile_version(prof.name, info.api_version)
        payload = info.to_dict()
        if args.save:
            payload["saved_version"] = saved
        if args.as_json:
            _emit_json(payload)
        else:
            ver = f" ({info.server_version})" if info.server_version else ""
            auth = f"authenticated as {info.user}" if info.user else (
                "authenticated" if info.authenticated else "unauthenticated"
            )
            print(f"[OK] Clowder v{info.api_version}{ver} at {info.url} [{auth}]")
            if saved:
                print(f"Saved api_version={info.api_version} to profile {prof.name!r}.")
        return 0
    finally:
        client.transport.close()


def _cmd_ls(args: argparse.Namespace) -> int:
    if args.limit < 1:
        raise ConfigError("--limit must be a positive integer.")
    prof = _profile_from_args(args)
    client = create_client(prof)
    try:
        kind = args.resource
        if kind == "spaces":
            spaces = client.list_spaces(limit=args.limit)
            if args.as_json:
                _emit_json({"api_version": client.api_version, "spaces": [s.to_dict() for s in spaces]})
            else:
                for s in spaces:
                    print(f"{s.id}\t{s.name}")
            return 0

        if kind == "collections":
            colls = client.list_collections(space_id=args.space, limit=args.limit)
            if args.as_json:
                _emit_json({"api_version": client.api_version, "collections": [c.to_dict() for c in colls]})
            else:
                for c in colls:
                    print(f"{c.id}\t{c.name}")
            return 0

        if kind == "datasets":
            datasets = client.list_datasets(
                space_id=args.space, collection_id=args.collection, limit=args.limit
            )
            if args.as_json:
                _emit_json({"api_version": client.api_version, "datasets": [d.to_dict() for d in datasets]})
            else:
                for d in datasets:
                    print(f"{d.id}\t{d.name}")
            return 0

        if kind == "files":
            if not args.dataset_id:
                raise ConfigError("`clowder ls files <dataset_id>` requires a dataset ID.")
            files = client.list_dataset_files(args.dataset_id)[: args.limit]
            if args.as_json:
                _emit_json(
                    {
                        "api_version": client.api_version,
                        "dataset_id": args.dataset_id,
                        "files": [f.to_dict() for f in files],
                    }
                )
            else:
                for f in files:
                    size_s = str(f.size) if f.size is not None else "?"
                    ver_s = f"v{f.version_num}" if f.version_num is not None else "-"
                    print(f"{f.id}\t{size_s}\t{ver_s}\t{f.rel_path}")
            return 0

        raise ConfigError(f"Unknown resource {kind!r}")
    finally:
        client.transport.close()


def _cmd_pull(args: argparse.Namespace) -> int:
    prof = _profile_from_args(args)
    dest = Path(args.dest) if args.dest else default_workspace_dir() / args.dataset_id
    client = create_client(prof)
    try:
        summary = pull_dataset(
            client,
            args.dataset_id,
            dest,
            file_id=args.file_id,
            folder_prefix=args.folder,
            on_existing=args.on_existing,
            on_duplicate=args.on_duplicate,
            workers=args.workers,
            dry_run=args.dry_run,
            export_metadata=args.metadata,
            extract_zarr=args.extract_zarr,
            state_file=Path(args.state_file) if args.state_file else None,
        )
        if args.compact_json:
            _emit_json(summary.to_compact_dict())
        elif args.as_json:
            _emit_json(summary.to_dict())
        else:
            _print_summary(summary)
        return 0 if summary.ok else 1
    finally:
        client.transport.close()


def _cmd_push(args: argparse.Namespace) -> int:
    prof = _profile_from_args(args)
    client = create_client(prof)
    try:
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
            state_file=Path(args.state_file) if args.state_file else None,
        )
        if args.compact_json:
            _emit_json(summary.to_compact_dict())
        elif args.as_json:
            _emit_json(summary.to_dict())
        else:
            _print_summary(summary)
        return 0 if summary.ok else 1
    finally:
        client.transport.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="clowder",
        description="Pull and push datasets with NCSA Clowder v1 and Clowder v2.",
    )
    parser.add_argument("--version", action="version", version=_version_string())
    sub = parser.add_subparsers(dest="command", required=True)

    # profile
    p_prof = sub.add_parser("profile", help="Manage saved Clowder server profiles.")
    prof_sub = p_prof.add_subparsers(dest="profile_action", required=True)

    p_add = prof_sub.add_parser("add", help="Add or update a Clowder server profile.")
    p_add.add_argument("name", help="Profile name.")
    p_add.add_argument("--url", required=True, help="Clowder base URL (reverse-proxy path preserved).")
    p_add.add_argument("--api-version", choices=("auto", "1", "2"), default=None)
    p_add.add_argument("--api-key", help="API key (prefer --api-key-stdin).")
    p_add.add_argument("--api-key-stdin", action="store_true", help="Read API key from stdin.")
    p_add.add_argument("--token", help="External bearer token for v2.")
    p_add.add_argument("--token-stdin", action="store_true", help="Read bearer token from stdin.")
    p_add.add_argument(
        "--legacy-key-param",
        action="store_true",
        default=None,
        help="Use ?key= query param for old Clowder v1.",
    )
    p_add.add_argument("--ca-bundle", default=None, help="Path to institutional CA bundle.")
    p_add.add_argument(
        "--allow-http",
        action="store_true",
        default=None,
        help="Allow plaintext HTTP for non-loopback hosts.",
    )
    p_add.add_argument("--timeout", type=float, default=None, help="Read/write timeout in seconds.")
    p_add.add_argument("--default", dest="set_default", action="store_true", help="Set as default profile.")
    p_add.add_argument("--json", dest="as_json", action="store_true")

    p_list = prof_sub.add_parser("list", help="List saved profiles.")
    p_list.add_argument("--json", dest="as_json", action="store_true")

    p_show = prof_sub.add_parser("show", help="Show a profile (secrets redacted).")
    p_show.add_argument("name", nargs="?", default=None)
    p_show.add_argument("--json", dest="as_json", action="store_true")

    p_use = prof_sub.add_parser("use", help="Set the default profile.")
    p_use.add_argument("name")
    p_use.add_argument("--json", dest="as_json", action="store_true")

    p_rm = prof_sub.add_parser("remove", help="Remove a saved profile.")
    p_rm.add_argument("name")
    p_rm.add_argument("--json", dest="as_json", action="store_true")

    # check
    p_check = sub.add_parser("check", help="Detect API version and verify server connectivity/auth.")
    p_check.add_argument(
        "--save",
        action="store_true",
        help="Persist the detected API version back into the selected saved profile.",
    )
    _add_connection_flags(p_check)

    # ls
    p_ls = sub.add_parser("ls", help="List datasets, files, or (v1-only) spaces/collections.")
    p_ls.add_argument("resource", choices=("datasets", "files", "spaces", "collections"))
    p_ls.add_argument("dataset_id", nargs="?", default=None, help="Dataset ID (required for `ls files`).")
    p_ls.add_argument("--space", help="Filter by Space ID (Clowder v1 only).")
    p_ls.add_argument("--collection", help="Filter by Collection ID (Clowder v1 only).")
    p_ls.add_argument("--limit", type=int, default=100, help="Maximum items to return (default: 100).")
    _add_connection_flags(p_ls)

    # pull
    p_pull = sub.add_parser("pull", help="Pull files (and folder structure) from a Clowder dataset.")
    p_pull.add_argument("dataset_id", help="Clowder dataset ID.")
    p_pull.add_argument(
        "dest",
        nargs="?",
        default=None,
        help="Destination directory (defaults to ./<dataset_id> in persistent workspace).",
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
    p_pull.add_argument("--workers", type=int, default=4, help="Concurrent downloads (default: 4, max: 16).")
    p_pull.add_argument("--state-file", help="Custom path for local transfer state/receipt JSON.")
    p_pull.add_argument("--dry-run", action="store_true", help="Plan transfers without downloading.")
    p_pull.add_argument(
        "--compact-json",
        action="store_true",
        help="Emit bounded JSON summary (counts + up to 50 errors) suitable for large transfers.",
    )
    _add_connection_flags(p_pull)

    # push
    p_push = sub.add_parser("push", help="Push a local file or directory tree to a Clowder dataset.")
    p_push.add_argument("source", help="Local file or directory to upload.")
    p_push.add_argument("--dataset", help="Target existing dataset ID.")
    p_push.add_argument("--create-dataset", help="Create a new dataset with this name and upload into it.")
    p_push.add_argument("--description", default="", help="Dataset description when using --create-dataset.")
    p_push.add_argument("--space", help="Space ID when creating a Clowder v1 dataset.")
    p_push.add_argument("--collection", help="Collection ID when creating a Clowder v1 dataset.")
    p_push.add_argument(
        "--license-id",
        default=None,
        help="License ID when creating a Clowder v2 dataset (default: 'CC BY').",
    )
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
    p_push.add_argument("--workers", type=int, default=2, help="Concurrent uploads (default: 2, max: 8).")
    p_push.add_argument("--state-file", help="Custom path for local transfer state/receipt JSON.")
    p_push.add_argument("--dry-run", action="store_true", help="Plan transfers without uploading.")
    p_push.add_argument(
        "--compact-json",
        action="store_true",
        help="Emit bounded JSON summary (counts + up to 50 errors) suitable for large transfers.",
    )
    _add_connection_flags(p_push)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "profile":
            return _cmd_profile(args)
        if args.command == "check":
            return _cmd_check(args)
        if args.command == "ls":
            return _cmd_ls(args)
        if args.command == "pull":
            return _cmd_pull(args)
        if args.command == "push":
            return _cmd_push(args)
        raise ConfigError(f"Unknown command: {args.command!r}")
    except ClowderError as exc:
        msg = redact_secrets(str(exc))
        if getattr(args, "as_json", False) or getattr(args, "compact_json", False):
            _emit_json({"ok": False, "error": msg, "error_type": type(exc).__name__})
        else:
            print(f"Error: {msg}", file=sys.stderr)
        return exc.exit_code
    except OSError as exc:
        msg = redact_secrets(f"Filesystem error: {exc}")
        if getattr(args, "as_json", False) or getattr(args, "compact_json", False):
            _emit_json({"ok": False, "error": msg, "error_type": type(exc).__name__})
        else:
            print(f"Error: {msg}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        if getattr(args, "as_json", False) or getattr(args, "compact_json", False):
            _emit_json({"ok": False, "error": "Interrupted by user.", "error_type": "KeyboardInterrupt"})
        else:
            print("Interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
