"""Offline unit and mock-server integration tests for components/clowder."""

from __future__ import annotations

import io
import json
import os
import stat
import sys
import tempfile
import threading
import unittest
import zipfile
from email.parser import BytesParser
from email.policy import default as email_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

# Support running both from the repository checkout and inside the container.
_CANDIDATE_LIBS = (
    Path("/opt/clowder/lib"),
    Path(__file__).resolve().parent / "rootfs" / "opt" / "clowder" / "lib",
)
for _lib in _CANDIDATE_LIBS:
    if (_lib / "clowder_sync").is_dir():
        if str(_lib) not in sys.path:
            sys.path.insert(0, str(_lib))
        break

import clowder_cli  # noqa: E402
import clowder_sync.sync as sync_mod  # noqa: E402
from clowder_sync.client import create_client  # noqa: E402
from clowder_sync.config import (  # noqa: E402
    add_or_update_profile,
    load_store,
    normalize_url,
    profiles_file,
    resolve_profile,
)
from clowder_sync.errors import ApiError, AuthError, ConfigError, PathSafetyError, redact_secrets  # noqa: E402
from clowder_sync.models import Profile  # noqa: E402
from clowder_sync.paths import (  # noqa: E402
    create_zip64_archive,
    safe_extract_zip,
    safe_join_under,
    validate_resource_id,
)
from clowder_sync.sync import pull_dataset, push_dataset  # noqa: E402


def _parse_multipart(content_type: str, body: bytes) -> dict[str, tuple[str, str, bytes]]:
    """Parse multipart/form-data into {field_name: (filename, content_type, payload)}."""
    raw_msg = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("ascii") + body
    msg = BytesParser(policy=email_policy).parsebytes(raw_msg)
    out: dict[str, tuple[str, str, bytes]] = {}
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        filename = part.get_filename() or ""
        part_ct = part.get_content_type() or "application/octet-stream"
        payload = part.get_payload(decode=True) or b""
        if name:
            out[str(name)] = (filename, part_ct, payload)
    return out


class _MockClowderState:
    """In-memory mock backend supporting both Clowder v1 (/clowder1/api/...) and v2 (/clowder2/api/v2/...)."""

    def __init__(self, *, v1_prefix: str = "/clowder1", v2_prefix: str = "/clowder2") -> None:
        self.v1_prefix = v1_prefix
        self.v2_prefix = v2_prefix
        self.v1_key = "v1-secret-key-98765"
        self.v2_key = "v2-secret-key-54321"
        self.v2_token = "v2-bearer-token-abcde"
        self.v1_forbid_folders = False
        self.v1_folders_500 = False
        self.v1_metadata_500 = False
        self.v1_inject_traversal = False
        self.v1_inject_evil_id = False
        self.v1_duplicate_files = False
        self.v1_shared_prefix_duplicates = False
        self.v1_server_max_page = 100
        self.v1_when_seen: list[str] = []
        self.v2_bare_list = False
        self.v2_server_max_page = 100
        self.v2_fail_once_503 = False
        self.v2_folders_500 = False
        self.return_413 = False
        self.redirect_blob_target: str | None = None
        self.override_content_length: dict[str, int] = {}
        self.requests_seen: list[tuple[str, str, dict[str, str]]] = []
        self._id_seq = 100
        self.reset_data()

    def _next_id(self, prefix: str) -> str:
        self._id_seq += 1
        return f"{prefix}{self._id_seq:04d}"

    def reset_data(self) -> None:
        # Clowder v1 state
        self.v1_spaces = [{"id": "sp1", "name": "Microscopy Core", "description": "Core facility"}]
        self.v1_collections = [{"id": "col1", "name": "Confocal Runs", "description": "2026 runs"}]
        self.v1_datasets = {
            "ds1": {"id": "ds1", "name": "Mouse Brain", "description": "3D stack", "created": "2026-01-03T00:00:00Z"},
            "ds2": {"id": "ds2", "name": "Zebrafish", "description": "Light sheet", "created": "2026-01-02T00:00:00Z"},
            "ds3": {"id": "ds3", "name": "Organoid", "description": "OME-Zarr", "created": "2026-01-01T00:00:00Z"},
        }
        self.v1_folders = {
            "ds1": [
                {"id": "f1", "name": "/raw"},
                {"id": "f2", "name": "/raw/ch1"},
            ]
        }
        self.v1_files: dict[str, list[dict[str, Any]]] = {
            "ds1": [
                {"id": "file1", "filename": "README.txt", "size": "11", "contentType": "text/plain"},
                {
                    "id": "file2",
                    "filename": "slice01.tif",
                    "size": "16",
                    "contentType": "image/tiff",
                    "folders": {"id": "f2", "name": "ch1"},
                },
            ]
        }
        self.v1_blobs: dict[str, bytes] = {
            "file1": b"hello world",
            "file2": b"TIFF_BYTES_12345",
        }
        self.v1_extract_flags: list[str] = []

        # Clowder v2 state
        self.v2_datasets = {
            "v2ds1": {"id": "v2ds1", "name": "CryoEM Tomo", "description": "Tomogram", "created": "2026-02-02T00:00:00Z"},
            "v2ds2": {"id": "v2ds2", "name": "Fluorescence", "description": "Multi-channel", "created": "2026-02-01T00:00:00Z"},
        }
        self.v2_folders: dict[str, list[dict[str, Any]]] = {
            "v2ds1": [
                {"id": "v2f1", "name": "acq", "dataset_id": "v2ds1", "parent_folder": None},
                {"id": "v2f2", "name": "zstacks", "dataset_id": "v2ds1", "parent_folder": "v2f1"},
            ]
        }
        self.v2_files: dict[str, list[dict[str, Any]]] = {
            "v2ds1": [
                {
                    "id": "v2file1",
                    "name": "notes.txt",
                    "bytes": 10,
                    "version_num": 1,
                    "version_id": "ver1",
                    "dataset_id": "v2ds1",
                    "folder_id": None,
                    # Intentionally non-default MIME type to verify PUT preserves remote content_type
                    "content_type": {"content_type": "application/x-custom-notes", "main_type": "application"},
                },
                {
                    "id": "v2file2",
                    "name": "stack.ome.tif",
                    "bytes": 20,
                    "version_num": 1,
                    "version_id": "ver1",
                    "dataset_id": "v2ds1",
                    "folder_id": "v2f2",
                    "content_type": {"content_type": "image/tiff", "main_type": "image"},
                },
            ]
        }
        self.v2_blobs: dict[str, bytes] = {
            "v2file1": b"v2 notes!\n",
            "v2file2": b"OME_TIFF_BYTES_67890",
        }
        self.v2_licenses_seen: list[str] = []


def _make_mock_handler(state: _MockClowderState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, code: int, payload: Any) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_bytes(
            self,
            code: int,
            data: bytes,
            content_type: str = "application/octet-stream",
            declared_length: int | None = None,
        ) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data) if declared_length is None else declared_length))
            self.end_headers()
            self.wfile.write(data)

        def _read_body(self) -> bytes:
            length = int(self.headers.get("Content-Length", "0"))
            return self.rfile.read(length) if length > 0 else b""

        def _check_v1_auth(self, query: dict[str, list[str]]) -> bool:
            hdr = self.headers.get("X-API-Key")
            qp = (query.get("key") or [None])[0]
            return hdr == state.v1_key or qp == state.v1_key

        def _check_v2_auth(self) -> bool:
            hdr = self.headers.get("X-API-Key")
            auth = self.headers.get("Authorization")
            return hdr == state.v2_key or auth == f"Bearer {state.v2_token}"

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)
            state.requests_seen.append(("GET", self.path, dict(self.headers)))

            # --- Clowder v1 ---
            if path.startswith(state.v1_prefix + "/"):
                sub = path[len(state.v1_prefix):]
                if sub == "/api/status":
                    self._send_json(200, {"version": {"id": "1.27.0"}})
                    return
                if not self._check_v1_auth(query):
                    self._send_json(401, {"error": "Unauthorized"})
                    return
                if sub == "/api/me":
                    self._send_json(200, {"id": "u1", "email": "micro@example.org"})
                    return
                if sub == "/api/spaces":
                    self._send_json(200, state.v1_spaces)
                    return
                if sub == "/api/collections":
                    self._send_json(200, state.v1_collections)
                    return
                if sub == "/api/datasets":
                    limit = min(int((query.get("limit") or ["12"])[0]), state.v1_server_max_page)
                    when = (query.get("when") or ["a"])[0]
                    date_cursor = (query.get("date") or [None])[0]
                    if date_cursor:
                        state.v1_when_seen.append(when)
                    items = sorted(state.v1_datasets.values(), key=lambda d: d["created"], reverse=True)
                    if date_cursor:
                        if when == "a":
                            # Upstream Datasets.scala: nextPage=(w=="a") fetches older records
                            items = [d for d in items if d["created"] < date_cursor]
                        else:
                            items = [d for d in items if d["created"] > date_cursor]
                    self._send_json(200, items[:limit])
                    return
                if sub.startswith("/api/datasets/") and sub.endswith("/folders"):
                    if state.v1_folders_500:
                        self._send_json(500, {"error": "Internal folder error"})
                        return
                    if state.v1_forbid_folders:
                        self._send_json(403, {"error": "Forbidden"})
                        return
                    ds_id = sub.split("/")[3]
                    self._send_json(200, state.v1_folders.get(ds_id, []))
                    return
                if sub.startswith("/api/datasets/") and sub.endswith("/files"):
                    ds_id = sub.split("/")[3]
                    files = list(state.v1_files.get(ds_id, []))
                    if state.v1_inject_traversal:
                        files.append({"id": "evil1", "filename": "../escape.tif", "size": "4"})
                    if state.v1_inject_evil_id:
                        files.append({"id": "../../../../tmp/pwned", "filename": "ok.tif", "size": "4"})
                    if state.v1_duplicate_files:
                        files.append({"id": "dup9999", "filename": "README.txt", "size": "11"})
                        state.v1_blobs["dup9999"] = b"duplicate!!"
                    if state.v1_shared_prefix_duplicates:
                        files = [
                            {"id": "shared12_alpha", "filename": "dup.tif", "size": "5"},
                            {"id": "shared12_bravo", "filename": "dup.tif", "size": "5"},
                            {"id": "shared12_charlie", "filename": "dup.tif", "size": "5"},
                        ]
                        state.v1_blobs["shared12_alpha"] = b"AAAAA"
                        state.v1_blobs["shared12_bravo"] = b"BBBBB"
                        state.v1_blobs["shared12_charlie"] = b"CCCCC"
                    self._send_json(200, files)
                    return
                if sub.startswith("/api/datasets/") and sub.endswith("/metadata.jsonld"):
                    if state.v1_metadata_500:
                        self._send_json(500, {"error": "metadata store offline"})
                        return
                    ds_id = sub.split("/")[3]
                    self._send_json(200, [{"@context": [], "content": {"dataset": ds_id}}])
                    return
                if sub.startswith("/api/files/") and sub.endswith("/blob"):
                    fid = sub.split("/")[3]
                    if state.redirect_blob_target:
                        self.send_response(302)
                        self.send_header("Location", state.redirect_blob_target)
                        self.end_headers()
                        return
                    if fid not in state.v1_blobs:
                        self._send_json(404, {"error": "not found"})
                        return
                    self._send_bytes(
                        200,
                        state.v1_blobs[fid],
                        declared_length=state.override_content_length.get(fid),
                    )
                    return
                if sub.startswith("/api/files/") and sub.endswith("/metadata.jsonld"):
                    if state.v1_metadata_500:
                        self._send_json(500, {"error": "metadata store offline"})
                        return
                    fid = sub.split("/")[3]
                    self._send_json(200, [{"@context": [], "content": {"file": fid}}])
                    return
                self._send_json(404, {"error": f"Unknown v1 path {sub}"})
                return

            # --- Clowder v2 ---
            if path.startswith(state.v2_prefix + "/"):
                sub = path[len(state.v2_prefix):]
                if sub == "/api/v2/status":
                    self._send_json(200, {"version": "2.4.0"})
                    return
                if not self._check_v2_auth():
                    self._send_json(401, {"detail": "Not authenticated"})
                    return
                if state.v2_fail_once_503 and sub == "/api/v2/datasets":
                    state.v2_fail_once_503 = False
                    self._send_json(503, {"detail": "temporarily unavailable"})
                    return
                if sub == "/api/v2/users/profile":
                    self._send_json(200, {"id": "u2", "email": "micro2@example.org"})
                    return
                if sub == "/api/v2/datasets":
                    skip = int((query.get("skip") or ["0"])[0])
                    limit = min(int((query.get("limit") or ["10"])[0]), state.v2_server_max_page)
                    all_ds = list(state.v2_datasets.values())
                    page = all_ds[skip : skip + limit]
                    if state.v2_bare_list:
                        self._send_json(200, page)
                    else:
                        self._send_json(
                            200,
                            {
                                "metadata": {"skip": skip, "limit": limit, "total_count": len(all_ds)},
                                "data": page,
                            },
                        )
                    return
                if sub.startswith("/api/v2/datasets/") and sub.endswith("/folders"):
                    if state.v2_folders_500:
                        self._send_json(500, {"detail": "folders service unavailable"})
                        return
                    ds_id = sub.split("/")[4]
                    parent = (query.get("parent_folder") or [None])[0]
                    skip = int((query.get("skip") or ["0"])[0])
                    limit = min(int((query.get("limit") or ["10"])[0]), state.v2_server_max_page)
                    all_f = [f for f in state.v2_folders.get(ds_id, []) if f.get("parent_folder") == parent]
                    page = all_f[skip : skip + limit]
                    self._send_json(
                        200,
                        {"metadata": {"skip": skip, "limit": limit, "total_count": len(all_f)}, "data": page},
                    )
                    return
                if sub.startswith("/api/v2/datasets/") and sub.endswith("/files"):
                    ds_id = sub.split("/")[4]
                    skip = int((query.get("skip") or ["0"])[0])
                    limit = min(int((query.get("limit") or ["10"])[0]), state.v2_server_max_page)
                    all_files = state.v2_files.get(ds_id, [])
                    page = all_files[skip : skip + limit]
                    self._send_json(
                        200,
                        {"metadata": {"skip": skip, "limit": limit, "total_count": len(all_files)}, "data": page},
                    )
                    return
                if sub.startswith("/api/v2/datasets/") and sub.endswith("/metadata"):
                    ds_id = sub.split("/")[4]
                    self._send_json(200, [{"definition": "microscopy", "contents": {"dataset": ds_id}}])
                    return
                if sub.startswith("/api/v2/files/") and sub.endswith("/metadata"):
                    fid = sub.split("/")[4]
                    self._send_json(200, [{"definition": "microscopy", "contents": {"file": fid}}])
                    return
                if sub.startswith("/api/v2/files/"):
                    fid = sub.split("/")[4]
                    if fid not in state.v2_blobs:
                        self._send_json(404, {"detail": "File not found"})
                        return
                    self._send_bytes(
                        200,
                        state.v2_blobs[fid],
                        declared_length=state.override_content_length.get(fid),
                    )
                    return
                self._send_json(404, {"detail": f"Unknown v2 path {sub}"})
                return

            self._send_json(404, {"error": f"Unknown path {path}"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)
            body = self._read_body()
            state.requests_seen.append(("POST", self.path, dict(self.headers)))

            if state.return_413:
                self._send_json(413, {"error": "Request Entity Too Large"})
                return

            # --- Clowder v1 ---
            if path.startswith(state.v1_prefix + "/"):
                sub = path[len(state.v1_prefix):]
                if not self._check_v1_auth(query):
                    self._send_json(401, {"error": "Unauthorized"})
                    return
                if sub == "/api/datasets/createempty":
                    data = json.loads(body.decode("utf-8"))
                    ds_id = state._next_id("ds")
                    state.v1_datasets[ds_id] = {
                        "id": ds_id,
                        "name": data["name"],
                        "description": data.get("description", ""),
                        "created": "2026-03-01T00:00:00Z",
                    }
                    state.v1_folders[ds_id] = []
                    state.v1_files[ds_id] = []
                    self._send_json(200, {"id": ds_id})
                    return
                if sub.startswith("/api/datasets/") and sub.endswith("/newFolder"):
                    ds_id = sub.split("/")[3]
                    data = json.loads(body.decode("utf-8"))
                    fid = state._next_id("f")
                    parent_id = data["parentId"]
                    parent_type = data["parentType"]
                    if parent_type == "dataset":
                        full_name = f"/{data['name']}"
                    else:
                        parent_map = {f["id"]: f["name"] for f in state.v1_folders.get(ds_id, [])}
                        full_name = f"{parent_map[parent_id]}/{data['name']}"
                    state.v1_folders.setdefault(ds_id, []).append({"id": fid, "name": full_name})
                    self._send_json(200, {"id": fid})
                    return
                if sub.startswith("/api/uploadToDataset/"):
                    ds_id = sub.split("/")[3]
                    extract_val = (query.get("extract") or ["true"])[0]
                    state.v1_extract_flags.append(extract_val)
                    folder_id = (query.get("folder_id") or [None])[0]
                    parts = _parse_multipart(self.headers["Content-Type"], body)
                    assert "File" in parts, f"Expected multipart field 'File', got {list(parts)}"
                    fname, ct, payload = parts["File"]
                    fid = state._next_id("file")
                    rec: dict[str, Any] = {
                        "id": fid,
                        "filename": fname,
                        "size": str(len(payload)),
                        "contentType": ct,
                    }
                    if folder_id:
                        fmap = {f["id"]: f["name"].rsplit("/", 1)[-1] for f in state.v1_folders.get(ds_id, [])}
                        rec["folders"] = {"id": folder_id, "name": fmap.get(folder_id, "")}
                    state.v1_files.setdefault(ds_id, []).append(rec)
                    state.v1_blobs[fid] = payload
                    self._send_json(200, {"id": fid})
                    return
                self._send_json(404, {"error": f"Unknown v1 POST {sub}"})
                return

            # --- Clowder v2 ---
            if path.startswith(state.v2_prefix + "/"):
                sub = path[len(state.v2_prefix):]
                if not self._check_v2_auth():
                    self._send_json(401, {"detail": "Not authenticated"})
                    return
                if sub == "/api/v2/datasets":
                    lic = (query.get("license_id") or [None])[0]
                    if not lic:
                        self._send_json(422, {"detail": "license_id query parameter required"})
                        return
                    state.v2_licenses_seen.append(lic)
                    data = json.loads(body.decode("utf-8"))
                    ds_id = state._next_id("v2ds")
                    ds = {"id": ds_id, "name": data["name"], "description": data.get("description", "")}
                    state.v2_datasets[ds_id] = ds
                    state.v2_folders[ds_id] = []
                    state.v2_files[ds_id] = []
                    self._send_json(200, ds)
                    return
                if sub.startswith("/api/v2/datasets/") and sub.endswith("/folders"):
                    ds_id = sub.split("/")[4]
                    data = json.loads(body.decode("utf-8"))
                    fid = state._next_id("v2f")
                    rec = {
                        "id": fid,
                        "name": data["name"],
                        "dataset_id": ds_id,
                        "parent_folder": data.get("parent_folder"),
                    }
                    state.v2_folders.setdefault(ds_id, []).append(rec)
                    self._send_json(200, rec)
                    return
                if sub.startswith("/api/v2/datasets/") and sub.endswith("/files"):
                    ds_id = sub.split("/")[4]
                    folder_id = (query.get("folder_id") or [None])[0]
                    parts = _parse_multipart(self.headers["Content-Type"], body)
                    assert "file" in parts, f"Expected multipart field 'file', got {list(parts)}"
                    fname, ct, payload = parts["file"]
                    fid = state._next_id("v2file")
                    rec = {
                        "id": fid,
                        "name": fname,
                        "bytes": len(payload),
                        "version_num": 1,
                        "version_id": "ver1",
                        "dataset_id": ds_id,
                        "folder_id": folder_id,
                        "content_type": {"content_type": ct, "main_type": ct.split("/", 1)[0]},
                    }
                    state.v2_files.setdefault(ds_id, []).append(rec)
                    state.v2_blobs[fid] = payload
                    self._send_json(200, rec)
                    return
                self._send_json(404, {"detail": f"Unknown v2 POST {sub}"})
                return

            self._send_json(404, {"error": f"Unknown POST {path}"})

        def do_PUT(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            body = self._read_body()
            state.requests_seen.append(("PUT", self.path, dict(self.headers)))

            if path.startswith(state.v2_prefix + "/api/v2/files/"):
                if not self._check_v2_auth():
                    self._send_json(401, {"detail": "Not authenticated"})
                    return
                fid = path[len(state.v2_prefix):].split("/")[4]
                parts = _parse_multipart(self.headers["Content-Type"], body)
                assert "file" in parts
                fname, ct, payload = parts["file"]
                for flist in state.v2_files.values():
                    for rec in flist:
                        if rec["id"] == fid:
                            existing_ct = (rec.get("content_type") or {}).get("content_type")
                            # Enforce upstream clowder2 files.py:update_file equality check!
                            if fname != rec["name"] or (existing_ct and ct != existing_ct):
                                self._send_json(
                                    400,
                                    {
                                        "detail": (
                                            f"File name and content type must match existing: "
                                            f"{rec['name']} & {existing_ct}"
                                        )
                                    },
                                )
                                return
                            rec["version_num"] = int(rec.get("version_num", 1)) + 1
                            rec["bytes"] = len(payload)
                            state.v2_blobs[fid] = payload
                            self._send_json(200, rec)
                            return
                self._send_json(404, {"detail": "File not found"})
                return
            self._send_json(404, {"error": f"Unknown PUT {path}"})

    return Handler


class ClowderSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = _MockClowderState()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _make_mock_handler(self.state))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.v1_url = f"http://127.0.0.1:{self.port}/clowder1"
        self.v2_url = f"http://127.0.0.1:{self.port}/clowder2"
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmpdir.cleanup()

    def test_v1_detect_multipage_pull_push_and_legacy_auth(self) -> None:
        # Force real multi-page pagination (server max page = 2 across 3 datasets)
        self.state.v1_server_max_page = 2
        prof = Profile(name="v1", url=self.v1_url, api_key=self.state.v1_key)
        client = create_client(prof)
        try:
            self.assertEqual(client.api_version, "1")
            info = client.check()
            self.assertTrue(info.authenticated)
            self.assertEqual(info.user, "micro@example.org")
            self.assertEqual(info.server_version, "1.27.0")

            self.assertEqual([s.id for s in client.list_spaces()], ["sp1"])
            self.assertEqual([c.id for c in client.list_collections()], ["col1"])
            ds_list = client.list_datasets(limit=3)
            self.assertEqual([d.id for d in ds_list], ["ds1", "ds2", "ds3"])
            # Verified upstream direction: when=a requests older records
            self.assertTrue(self.state.v1_when_seen and all(w == "a" for w in self.state.v1_when_seen))

            # Pull dry-run, real pull with nested folder reconstruction, and skip-unchanged re-pull
            dest = self.root / "v1_pull"
            dry = pull_dataset(client, "ds1", dest, dry_run=True)
            self.assertTrue(dry.ok)
            self.assertEqual(dry.counts(), {"would_pull": 2})
            self.assertFalse(dest.exists())

            res = pull_dataset(client, "ds1", dest, export_metadata=True)
            self.assertTrue(res.ok)
            self.assertEqual(res.counts(), {"pulled": 2})
            self.assertEqual((dest / "README.txt").read_bytes(), b"hello world")
            self.assertEqual((dest / "raw" / "ch1" / "slice01.tif").read_bytes(), b"TIFF_BYTES_12345")
            self.assertTrue((dest / ".clowder-metadata" / "dataset.jsonld").is_file())
            self.assertTrue((dest / ".clowder-state.json").is_file())

            res2 = pull_dataset(client, "ds1", dest)
            self.assertEqual(res2.counts(), {"skipped": 2})

            # Metadata failure warns without discarding completed file transfer summary
            self.state.v1_metadata_500 = True
            meta_dest = self.root / "v1_meta_err"
            meta_res = pull_dataset(client, "ds1", meta_dest, export_metadata=True)
            self.assertTrue(meta_res.ok)
            self.assertEqual(meta_res.counts(), {"pulled": 2})
            self.assertTrue(any("metadata" in w.lower() for w in meta_res.warnings))
            self.state.v1_metadata_500 = False

            # Push directory tree into a newly created v1 dataset with --no-extract
            upload_src = self.root / "to_upload_v1"
            (upload_src / "exp" / "sub").mkdir(parents=True)
            (upload_src / "top.txt").write_bytes(b"top-data")
            (upload_src / "exp" / "sub" / "img.tif").write_bytes(b"IMG_DATA")

            push_res = push_dataset(
                client,
                upload_src,
                create_dataset_name="New Micro DS",
                extract=False,
                workers=2,
            )
            self.assertTrue(push_res.ok)
            self.assertEqual(push_res.counts(), {"pushed": 2})
            self.assertTrue(all(f == "false" for f in self.state.v1_extract_flags))

            # Verify pushed tree pulls back identically
            roundtrip = self.root / "v1_roundtrip"
            rt = pull_dataset(client, push_res.dataset_id, roundtrip)
            self.assertEqual(rt.counts(), {"pulled": 2})
            self.assertEqual((roundtrip / "top.txt").read_bytes(), b"top-data")
            self.assertEqual((roundtrip / "exp" / "sub" / "img.tif").read_bytes(), b"IMG_DATA")

            # Missing local source must NOT leave an orphaned empty remote dataset
            before_count = len(self.state.v1_datasets)
            with self.assertRaises(ConfigError):
                push_dataset(client, self.root / "does_not_exist", create_dataset_name="Orphan")
            self.assertEqual(len(self.state.v1_datasets), before_count)

            # v1 rejects --on-conflict version cleanly
            with self.assertRaises(ConfigError):
                push_dataset(client, upload_src, dataset_id=push_res.dataset_id, on_conflict="version")
        finally:
            client.transport.close()

        # Legacy ?key= opt-in works
        legacy_prof = Profile(
            name="v1-legacy",
            url=self.v1_url,
            api_version="1",
            api_key=self.state.v1_key,
            legacy_key_param=True,
        )
        legacy_client = create_client(legacy_prof)
        try:
            self.assertTrue(legacy_client.check().authenticated)
        finally:
            legacy_client.transport.close()

    def test_v1_readonly_fallback_shared_prefix_duplicates_and_size_checks(self) -> None:
        self.state.v1_forbid_folders = True
        prof = Profile(name="v1", url=self.v1_url, api_version="1", api_key=self.state.v1_key)
        client = create_client(prof)
        try:
            files = client.list_dataset_files("ds1")
            self.assertEqual(sorted(f.rel_path for f in files), ["README.txt", "ch1/slice01.tif"])

            # Shared 8-char ID prefixes must disambiguate to 3 unique files under concurrent workers
            self.state.v1_shared_prefix_duplicates = True
            with self.assertRaises(ApiError):
                pull_dataset(client, "ds1", self.root / "dup_fail")
            dup_dir = self.root / "dup_ok"
            dis = pull_dataset(client, "ds1", dup_dir, on_duplicate="disambiguate", workers=4)
            self.assertTrue(dis.ok)
            self.assertEqual(dis.counts(), {"pulled": 3})
            rel_paths = [item.rel_path for item in dis.items]
            self.assertEqual(len(set(rel_paths)), 3)
            contents = sorted((dup_dir / p).read_bytes() for p in rel_paths)
            self.assertEqual(contents, [b"AAAAA", b"BBBBB", b"CCCCC"])
            self.state.v1_shared_prefix_duplicates = False
            self.state.v1_forbid_folders = False

            # Download validation rejects mismatch between valid Content-Length and dataset size (incl. size=0)
            self.state.v1_files["ds1"].append({"id": "badsize", "filename": "mismatch.bin", "size": "100"})
            self.state.v1_blobs["badsize"] = b"short"
            self.state.v1_files["ds1"].append({"id": "zerofile", "filename": "zero.bin", "size": "0"})
            self.state.v1_blobs["zerofile"] = b"nonempty"
            bad_dest = self.root / "size_check"
            bad_dest.mkdir()
            (bad_dest / "mismatch.bin").write_bytes(b"original-keep")
            sz_res = pull_dataset(client, "ds1", bad_dest, on_existing="overwrite")
            self.assertFalse(sz_res.ok)
            by_path = {i.rel_path: i for i in sz_res.items}
            self.assertEqual(by_path["mismatch.bin"].action, "error")
            self.assertEqual(by_path["zero.bin"].action, "error")
            # Pre-existing local file must be preserved when download fails validation
            self.assertEqual((bad_dest / "mismatch.bin").read_bytes(), b"original-keep")

            # Truncated download (Content-Length > received bytes) fails validation
            self.state.override_content_length["file1"] = 999
            with self.assertRaises(ApiError):
                client.download_file("file1", self.root / "trunc.txt", expected_size=11)
            self.state.override_content_length.clear()
        finally:
            client.transport.close()

    def test_v2_multipage_retry_versioning_and_direct_zarr_roundtrip(self) -> None:
        # Force multi-page v2 pagination (server max page = 1) + transient 503 retry
        self.state.v2_server_max_page = 1
        self.state.v2_fail_once_503 = True
        prof = Profile(name="v2", url=self.v2_url, api_key=self.state.v2_key)
        client = create_client(prof)
        try:
            self.assertEqual(client.api_version, "2")
            self.assertTrue(client.check().authenticated)

            with self.assertRaises(ApiError):
                client.list_spaces()
            with self.assertRaises(ApiError):
                client.list_collections()
            with self.assertRaises(ApiError):
                client.list_datasets(space_id="sp1")

            # Succeeds after 503 retry and fetches both pages
            self.assertEqual([d.id for d in client.list_datasets(limit=10)], ["v2ds1", "v2ds2"])
            self.state.v2_bare_list = True
            self.assertEqual([d.id for d in client.list_datasets(limit=10)], ["v2ds1", "v2ds2"])
            self.state.v2_bare_list = False
            self.state.v2_server_max_page = 100

            # Pull nested BFS folders + metadata sidecar
            dest = self.root / "v2_pull"
            res = pull_dataset(client, "v2ds1", dest, export_metadata=True)
            self.assertTrue(res.ok)
            self.assertEqual(res.counts(), {"pulled": 2})
            self.assertEqual((dest / "notes.txt").read_bytes(), b"v2 notes!\n")
            self.assertEqual((dest / "acq" / "zstacks" / "stack.ome.tif").read_bytes(), b"OME_TIFF_BYTES_67890")
            self.assertTrue((dest / ".clowder-metadata" / "dataset.json").is_file())

            # Modify local file and push with --on-conflict version:
            # mock enforces upstream MIME equality (application/x-custom-notes)!
            (dest / "notes.txt").write_bytes(b"v2 notes updated!\n")
            upd = push_dataset(client, dest, dataset_id="v2ds1", on_conflict="version")
            self.assertTrue(upd.ok, upd.to_dict())
            self.assertEqual(upd.counts(), {"skipped": 1, "updated": 1})
            updated_item = [i for i in upd.items if i.action == "updated"][0]
            self.assertEqual(updated_item.version_num, 2)
            self.assertEqual(self.state.v2_blobs["v2file1"], b"v2 notes updated!\n")

            # Folder listing 500 during nested push MUST fail closed (never duplicate folders)
            self.state.v2_folders_500 = True
            nested_src = self.root / "nested_push"
            (nested_src / "acq" / "zstacks").mkdir(parents=True)
            (nested_src / "acq" / "zstacks" / "extra.tif").write_bytes(b"EXTRA")
            with self.assertRaises(ApiError):
                push_dataset(client, nested_src, dataset_id="v2ds1")
            self.state.v2_folders_500 = False

            # Direct Zarr store push (`clowder push sample.ome.zarr --archive-zarr`)
            # Must stage outside the Zarr store, exclude .clowder-state.json, and work on dry-run!
            zarr_direct = self.root / "direct.ome.zarr"
            (zarr_direct / "0").mkdir(parents=True)
            (zarr_direct / "zarr.json").write_text('{"zarr_format": 3}\n', encoding="utf-8")
            (zarr_direct / "0" / "chunk0").write_bytes(b"\x01\x02\x03\x04")
            (zarr_direct / ".clowder-state.json").write_text("{}\n", encoding="utf-8")

            dry_z = push_dataset(
                client, zarr_direct, create_dataset_name="Direct Zarr", archive_zarr=True, dry_run=True
            )
            self.assertEqual(dry_z.counts(), {"would_push": 1})
            self.assertEqual(dry_z.items[0].rel_path, "direct.ome.zarr.zip")

            zpush = push_dataset(client, zarr_direct, create_dataset_name="Direct Zarr", archive_zarr=True)
            self.assertTrue(zpush.ok)
            self.assertEqual(zpush.counts(), {"pushed": 1})
            self.assertEqual(zpush.items[0].rel_path, "direct.ome.zarr.zip")
            self.assertIn("CC BY", self.state.v2_licenses_seen)
            # Verify archived zip does not contain .clowder-state.json or itself
            uploaded_fid = zpush.items[0].file_id
            assert uploaded_fid is not None
            with zipfile.ZipFile(io.BytesIO(self.state.v2_blobs[uploaded_fid]), "r") as zf:
                names = set(zf.namelist())
                self.assertEqual(names, {"zarr.json", "0/chunk0"})

            # Pull WITHOUT --extract-zarr first, then re-run WITH --extract-zarr:
            # must extract from existing archive rather than skipping!
            zpull_dir = self.root / "zarr_pulled"
            zpull1 = pull_dataset(client, zpush.dataset_id, zpull_dir, extract_zarr=False)
            self.assertEqual(zpull1.counts(), {"pulled": 1})
            self.assertFalse((zpull_dir / "direct.ome.zarr").exists())

            zpull2 = pull_dataset(client, zpush.dataset_id, zpull_dir, extract_zarr=True)
            self.assertTrue(zpull2.ok)
            self.assertEqual(zpull2.counts(), {"pulled": 1})
            self.assertTrue((zpull_dir / "direct.ome.zarr" / "zarr.json").is_file())
            self.assertEqual((zpull_dir / "direct.ome.zarr" / "0" / "chunk0").read_bytes(), b"\x01\x02\x03\x04")

            # Re-run with --extract-zarr now skips because extracted_to is recorded and dir exists
            zpull3 = pull_dataset(client, zpush.dataset_id, zpull_dir, extract_zarr=True)
            self.assertEqual(zpull3.counts(), {"skipped": 1})

            # Also verify .ozx extraction
            ozx_buf = io.BytesIO()
            with zipfile.ZipFile(ozx_buf, "w") as zf:
                zf.writestr("zarr.json", '{"zarr_format": 3}')
            ozx_bytes = ozx_buf.getvalue()
            self.state.v2_files[zpush.dataset_id].append(
                {
                    "id": "ozx1",
                    "name": "vol.ozx",
                    "bytes": len(ozx_bytes),
                    "version_num": 1,
                    "dataset_id": zpush.dataset_id,
                    "folder_id": None,
                }
            )
            self.state.v2_blobs["ozx1"] = ozx_bytes
            ozx_pull = pull_dataset(client, zpush.dataset_id, zpull_dir, extract_zarr=True)
            self.assertTrue(ozx_pull.ok)
            self.assertTrue((zpull_dir / "vol.zarr" / "zarr.json").is_file())
        finally:
            client.transport.close()

        # Bearer token auth and expiry error
        bad_tok = Profile(name="v2-expired", url=self.v2_url, api_version="2", token="expired-tok-999")
        bad_client = create_client(bad_tok)
        try:
            with self.assertRaises(AuthError) as ctx:
                bad_client.check()
            self.assertIn("expired", str(ctx.exception).lower())
            self.assertNotIn("expired-tok-999", str(ctx.exception))
        finally:
            bad_client.transport.close()

        # Check against a 404 server with explicit version and no creds must NOT return OK
        dead_prof = Profile(name="dead", url=f"http://127.0.0.1:{self.port}/nonexistent", api_version="2")
        dead_client = create_client(dead_prof)
        try:
            with self.assertRaises(ApiError):
                dead_client.check()
        finally:
            dead_client.transport.close()

    def test_profile_env_precedence_and_credential_isolation(self) -> None:
        """P0-1 regression: saved profile credentials must NEVER be sent to SCIDESKTOP_CLOWDER_URL."""
        xdg = str(self.root / "xdg_prec")
        base_env = {"XDG_CONFIG_HOME": xdg}
        add_or_update_profile(
            name="mine",
            url="https://private.example.org/c1",
            api_key="PRIVATE_SECRET_KEY",
            ca_bundle="/etc/ssl/certs/ca-certificates.crt",
            legacy_key_param=True,
            timeout=120.0,
            set_default=True,
            environ=base_env,
        )

        # Updating URL on existing profile preserves ca_bundle, legacy_key_param, timeout, api_key
        updated = add_or_update_profile(
            name="mine",
            url="https://private.example.org/c1-new",
            environ=base_env,
        )
        self.assertEqual(updated.api_key, "PRIVATE_SECRET_KEY")
        self.assertTrue(updated.legacy_key_param)
        self.assertEqual(updated.timeout, 120.0)
        self.assertIsNotNone(updated.ca_bundle)

        # Named profile ignores SCIDESKTOP_CLOWDER_URL and CLOWDER_URL
        env_with_op = {
            **base_env,
            "SCIDESKTOP_CLOWDER_URL": "https://operator.example.org",
            "CLOWDER_URL": "https://other.example.org",
        }
        r1 = resolve_profile(profile_name="mine", environ=env_with_op)
        self.assertEqual(r1.url, "https://private.example.org/c1-new")
        self.assertEqual(r1.api_key, "PRIVATE_SECRET_KEY")

        # Named profile + conflicting explicit --url fails closed
        with self.assertRaises(ConfigError):
            resolve_profile(profile_name="mine", url="https://operator.example.org", environ=base_env)

        # Default profile wins over SCIDESKTOP_CLOWDER_URL (operator URL is lowest-priority fallback)
        r2 = resolve_profile(environ={**base_env, "SCIDESKTOP_CLOWDER_URL": "https://operator.example.org"})
        self.assertEqual(r2.name, "mine")
        self.assertEqual(r2.url, "https://private.example.org/c1-new")

        # Explicit CLOWDER_URL does NOT attach saved default profile's secret key
        r3 = resolve_profile(environ={**base_env, "CLOWDER_URL": "https://other.example.org"})
        self.assertEqual(r3.url, "https://other.example.org")
        self.assertIsNone(r3.api_key)

        # Operator SCIDESKTOP_CLOWDER_URL works when no default profile exists
        empty_xdg = {"XDG_CONFIG_HOME": str(self.root / "empty_xdg"), "SCIDESKTOP_CLOWDER_URL": "https://op.example.org"}
        r4 = resolve_profile(environ=empty_xdg)
        self.assertEqual(r4.url, "https://op.example.org")
        self.assertEqual(r4.name, "env")

    def test_security_ids_symlinks_redirects_zip_and_cli_errors(self) -> None:
        # 1. Hostile resource IDs rejected everywhere (metadata traversal & URL injection)
        for bad_id in ("../escape", "a/b", "id?key=x", "id#frag", "bad id", "..", "."):
            with self.assertRaises(PathSafetyError):
                validate_resource_id(bad_id)

        self.state.v1_inject_evil_id = True
        prof = Profile(name="v1", url=self.v1_url, api_version="1", api_key=self.state.v1_key)
        client = create_client(prof)
        try:
            with self.assertRaises(PathSafetyError):
                client.list_dataset_files("ds1")
        finally:
            self.state.v1_inject_evil_id = False
            client.transport.close()

        # 2. Source symlink rejected BEFORE .resolve()
        real_file = self.root / "real.tif"
        real_file.write_bytes(b"data")
        sym_file = self.root / "link.tif"
        sym_file.symlink_to(real_file)
        client = create_client(prof)
        try:
            with self.assertRaises(PathSafetyError):
                push_dataset(client, sym_file, dataset_id="ds1")
        finally:
            client.transport.close()

        # 3. Cross-origin redirect must NOT leak X-API-Key
        seen_headers: list[dict[str, str]] = []

        class TargetHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                seen_headers.append({k.lower(): v for k, v in self.headers.items()})
                body = b"presigned-blob"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        other_srv = ThreadingHTTPServer(("127.0.0.1", 0), TargetHandler)
        other_port = other_srv.server_address[1]
        threading.Thread(target=other_srv.serve_forever, daemon=True).start()
        try:
            self.state.redirect_blob_target = f"http://127.0.0.1:{other_port}/object/1"
            client = create_client(prof)
            try:
                out = self.root / "redirected.bin"
                written, _ = client.download_file("file1", out, expected_size=len(b"presigned-blob"))
                self.assertEqual(written, len(b"presigned-blob"))
                self.assertNotIn("x-api-key", seen_headers[0])
                self.assertNotIn("authorization", seen_headers[0])
            finally:
                client.transport.close()
        finally:
            self.state.redirect_blob_target = None
            other_srv.shutdown()
            other_srv.server_close()

        # 4. Path traversal, zip-slip, symlink zip member, and archive-inside-source rejection
        for bad_path in ("../secret", "a/../../b", "a\\b", "/etc/passwd\x00x"):
            with self.assertRaises(PathSafetyError):
                safe_join_under(self.root, bad_path)

        evil_zip = self.root / "evil.zip"
        with zipfile.ZipFile(evil_zip, "w") as zf:
            zf.writestr("../escape.txt", "pwned")
        with self.assertRaises(PathSafetyError):
            safe_extract_zip(evil_zip, self.root / "extract_target")

        sym_zip = self.root / "sym.zip"
        with zipfile.ZipFile(sym_zip, "w") as zf:
            zi = zipfile.ZipInfo("link.txt")
            zi.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(zi, "/etc/passwd")
        with self.assertRaises(PathSafetyError):
            safe_extract_zip(sym_zip, self.root / "extract_sym")

        src_dir = self.root / "adir"
        src_dir.mkdir()
        (src_dir / "x.txt").write_bytes(b"x")
        with self.assertRaises(PathSafetyError):
            create_zip64_archive(src_dir, src_dir / "inside.zip")

        # 5. HTTP 413 produces actionable message
        self.state.return_413 = True
        client = create_client(prof)
        try:
            f = self.root / "big.tif"
            f.write_bytes(b"0" * 32)
            with self.assertRaises(ApiError) as ctx:
                client.upload_file("ds1", f)
            self.assertEqual(ctx.exception.status_code, 413)
        finally:
            self.state.return_413 = False
            client.transport.close()

        # 6. Profile file security (0600, O_NOFOLLOW symlink refusal, redaction)
        with self.assertRaises(ConfigError):
            normalize_url("http://clowder.example.org")
        env = {"XDG_CONFIG_HOME": str(self.root / "xdg")}
        add_or_update_profile(name="prod", url="https://clowder.example.org/c2/", api_key="topsecret", environ=env)
        pfile = profiles_file(env)
        self.assertEqual(stat.S_IMODE(pfile.stat().st_mode), 0o600)
        os.chmod(pfile, 0o644)
        with self.assertRaises(ConfigError):
            load_store(env)

        sym_xdg = {"XDG_CONFIG_HOME": str(self.root / "xdg_sym")}
        sym_pfile = profiles_file(sym_xdg)
        sym_pfile.parent.mkdir(parents=True)
        sym_pfile.symlink_to(pfile)
        with self.assertRaises(ConfigError):
            load_store(sym_xdg)

        redacted = redact_secrets("GET https://x/api?key=mysecret123 X-API-Key: mysecret123", ("mysecret123",))
        self.assertNotIn("mysecret123", redacted)

    def test_cli_json_stdin_limits_and_oserror(self) -> None:
        env_xdg = str(self.root / "cli_xdg")
        orig_env = os.environ.copy()
        orig_stdin = sys.stdin
        orig_stdout = sys.stdout
        try:
            os.environ["XDG_CONFIG_HOME"] = env_xdg
            sys.stdin = io.StringIO(self.state.v2_key + "\n")
            buf = io.StringIO()
            sys.stdout = buf
            rc = clowder_cli.main(
                ["profile", "add", "c2", "--url", self.v2_url, "--api-key-stdin", "--json"]
            )
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertEqual(out["profile"]["name"], "c2")
            self.assertNotIn(self.state.v2_key, buf.getvalue())

            # Both stdin flags together rejected cleanly
            buf = io.StringIO()
            sys.stdout = buf
            rc = clowder_cli.main(
                ["check", "--profile", "c2", "--api-key-stdin", "--token-stdin", "--json"]
            )
            self.assertEqual(rc, ConfigError.exit_code)
            err = json.loads(buf.getvalue())
            self.assertFalse(err["ok"])

            # ls files respects --limit
            buf = io.StringIO()
            sys.stdout = buf
            rc = clowder_cli.main(["ls", "files", "v2ds1", "--profile", "c2", "--limit", "1", "--json"])
            self.assertEqual(rc, 0)
            listed = json.loads(buf.getvalue())
            self.assertEqual(len(listed["files"]), 1)

            # check --save persists version into profile
            buf = io.StringIO()
            sys.stdout = buf
            rc = clowder_cli.main(["check", "--profile", "c2", "--save", "--json"])
            self.assertEqual(rc, 0)
            chk = json.loads(buf.getvalue())
            self.assertEqual(chk["api_version"], "2")
            self.assertTrue(chk["saved_version"])
        finally:
            sys.stdin = orig_stdin
            sys.stdout = orig_stdout
            os.environ.clear()
            os.environ.update(orig_env)

    def test_recheck_regressions_extract_retry_readonly_push_and_reserved_paths(self) -> None:
        prof = Profile(name="v2", url=self.v2_url, api_version="2", api_key=self.state.v2_key)
        client = create_client(prof)
        try:
            # 1. Read-only source push does not crash on receipt flush; direct Zarr push
            # does not create .clowder-state.json inside the user's Zarr store.
            ro_src = self.root / "ro_source"
            ro_src.mkdir()
            (ro_src / "img.tif").write_bytes(b"RO_TIF_BYTES")
            os.chmod(ro_src, 0o555)
            try:
                ro_push = push_dataset(client, ro_src, create_dataset_name="RO Source")
                self.assertTrue(ro_push.ok, ro_push.to_dict())
                self.assertEqual(ro_push.counts(), {"pushed": 1})
            finally:
                os.chmod(ro_src, 0o755)

            zarr_clean = self.root / "clean.ome.zarr"
            zarr_clean.mkdir()
            (zarr_clean / "zarr.json").write_text('{"zarr_format": 3}\n', encoding="utf-8")
            zp = push_dataset(client, zarr_clean, create_dataset_name="Clean Zarr", archive_zarr=True)
            self.assertTrue(zp.ok)
            self.assertFalse((zarr_clean / ".clowder-state.json").exists())

            # 2. First-time extraction failure records download receipt with extracted_to=None
            # so a subsequent default pull retries extraction from the existing archive.
            fail_dest = self.root / "extract_retry"
            (fail_dest / "clean.ome.zarr").mkdir(parents=True)  # blocks extraction under on_existing=skip
            r1 = pull_dataset(client, zp.dataset_id, fail_dest, extract_zarr=True, on_existing="skip")
            self.assertFalse(r1.ok)
            self.assertTrue((fail_dest / "clean.ome.zarr.zip").is_file())
            self.assertTrue((fail_dest / ".clowder-state.json").is_file())

            # Remove blocking directory and re-run default pull: must extract, NOT skip!
            (fail_dest / "clean.ome.zarr").rmdir()
            r2 = pull_dataset(client, zp.dataset_id, fail_dest, extract_zarr=True, on_existing="skip")
            self.assertTrue(r2.ok, r2.to_dict())
            self.assertEqual(r2.counts(), {"pulled": 1})
            self.assertTrue((fail_dest / "clean.ome.zarr" / "zarr.json").is_file())

            # 3. Duplicate .zarr.zip preserves compound extension during disambiguation
            z_buf = io.BytesIO()
            with zipfile.ZipFile(z_buf, "w") as zf:
                zf.writestr("zarr.json", '{"zarr_format": 3}')
            zb = z_buf.getvalue()
            dup_ds = "v2dupz"
            self.state.v2_datasets[dup_ds] = {"id": dup_ds, "name": "Dup Zarr"}
            self.state.v2_folders[dup_ds] = []
            self.state.v2_files[dup_ds] = [
                {"id": "zdup_001", "name": "vol.zarr.zip", "bytes": len(zb), "version_num": 1, "dataset_id": dup_ds},
                {"id": "zdup_002", "name": "vol.zarr.zip", "bytes": len(zb), "version_num": 1, "dataset_id": dup_ds},
            ]
            self.state.v2_blobs["zdup_001"] = zb
            self.state.v2_blobs["zdup_002"] = zb
            dz_dest = self.root / "dup_zarr_dest"
            dz = pull_dataset(client, dup_ds, dz_dest, on_duplicate="disambiguate", extract_zarr=True)
            self.assertTrue(dz.ok, dz.to_dict())
            self.assertTrue((dz_dest / "vol__zdup_001.zarr" / "zarr.json").is_file())
            self.assertTrue((dz_dest / "vol__zdup_002.zarr" / "zarr.json").is_file())

            # 4. Remote file named .clowder-state.json is rejected unless --state-file is outside dest
            res_ds = "v2res"
            self.state.v2_datasets[res_ds] = {"id": res_ds, "name": "Reserved"}
            self.state.v2_folders[res_ds] = []
            self.state.v2_files[res_ds] = [
                {"id": "rstate1", "name": ".clowder-state.json", "bytes": 4, "version_num": 1, "dataset_id": res_ds}
            ]
            self.state.v2_blobs["rstate1"] = b"user"
            with self.assertRaises(ApiError):
                pull_dataset(client, res_ds, self.root / "res_fail")
            ok_dest = self.root / "res_ok"
            ok_res = pull_dataset(client, res_ds, ok_dest, state_file=self.root / "outside-state.json")
            self.assertTrue(ok_res.ok)
            self.assertEqual((ok_dest / ".clowder-state.json").read_bytes(), b"user")
        finally:
            client.transport.close()

    def test_final_review_regressions_zarr_dups_midupload_mutation_and_preextract_flush(self) -> None:
        prof = Profile(name="v2", url=self.v2_url, api_version="2", api_key=self.state.v2_key)
        client = create_client(prof)
        try:
            # 1. Duplicate planned remote paths (e.g. extracted .ome.zarr + .ome.zarr.zip
            #    side-by-side) must be rejected BEFORE dataset creation or upload.
            rt_dir = self.root / "zarr_roundtrip"
            (rt_dir / "sample.ome.zarr").mkdir(parents=True)
            (rt_dir / "sample.ome.zarr" / "zarr.json").write_text('{"zarr_format": 3}\n', encoding="utf-8")
            with zipfile.ZipFile(rt_dir / "sample.ome.zarr.zip", "w") as zf:
                zf.writestr("zarr.json", '{"zarr_format": 3}\n')
            ds_count_before = len(self.state.v2_datasets)
            for dry in (True, False):
                with self.assertRaises(ConfigError):
                    push_dataset(
                        client,
                        rt_dir,
                        create_dataset_name="ShouldNotBeCreated",
                        archive_zarr=True,
                        dry_run=dry,
                    )
            self.assertEqual(len(self.state.v2_datasets), ds_count_before)

            # 2. Source mutated during upload must NOT be certified as "unchanged" in state,
            #    so a subsequent --on-conflict version push uploads the latest bytes.
            mut_dir = self.root / "mut_src"
            mut_dir.mkdir()
            mut_file = mut_dir / "series.txt"
            mut_file.write_bytes(b"version-1-bytes")
            orig_upload = client.upload_file

            def mutating_upload(dataset_id: str, local_path: Path, **kwargs: Any):
                res = orig_upload(dataset_id, local_path, **kwargs)
                # Mutate the source file right after upload reads it (same size or different)
                mut_file.write_bytes(b"version-2-bytes")
                return res

            client.upload_file = mutating_upload  # type: ignore[method-assign]
            try:
                p1 = push_dataset(client, mut_dir, create_dataset_name="Mutated Upload")
            finally:
                client.upload_file = orig_upload  # type: ignore[method-assign]
            self.assertTrue(p1.ok, p1.to_dict())
            self.assertTrue(any("changed during upload" in w for w in p1.warnings), p1.warnings)
            self.assertIsNone(p1.items[0].sha256)

            # Next version push MUST update instead of skipping as unchanged!
            p2 = push_dataset(client, mut_dir, dataset_id=p1.dataset_id, on_conflict="version")
            self.assertTrue(p2.ok, p2.to_dict())
            self.assertEqual(p2.counts(), {"updated": 1}, p2.to_dict())
            fid = p2.items[0].file_id
            assert fid is not None
            self.assertEqual(self.state.v2_blobs[fid], b"version-2-bytes")

            # 3. Pre-extraction receipt flush: even if SIGTERM kills the process inside
            #    safe_extract_zip (bypassing finally: state.flush()), .clowder-state.json
            #    MUST already exist on disk with extracted_to=None BEFORE extraction starts.
            z_buf = io.BytesIO()
            with zipfile.ZipFile(z_buf, "w") as zf:
                zf.writestr("zarr.json", '{"zarr_format": 3}\n')
            zb = z_buf.getvalue()
            fl_ds = "v2flushz"
            self.state.v2_datasets[fl_ds] = {"id": fl_ds, "name": "PreExtractFlush"}
            self.state.v2_folders[fl_ds] = []
            self.state.v2_files[fl_ds] = [
                {"id": "zf1", "name": "fast.zarr.zip", "bytes": len(zb), "version_num": 1, "dataset_id": fl_ds}
            ]
            self.state.v2_blobs["zf1"] = zb
            fl_dest = self.root / "pre_extract_flush"
            seen_on_disk: list[dict[str, Any]] = []
            orig_extract = sync_mod.safe_extract_zip

            def spy_extract(archive_path: Path, target_dir: Path, **kwargs: Any):
                state_path = fl_dest / ".clowder-state.json"
                self.assertTrue(state_path.is_file(), "state receipt must be flushed before extraction")
                seen_on_disk.append(json.loads(state_path.read_text(encoding="utf-8")))
                return orig_extract(archive_path, target_dir, **kwargs)

            sync_mod.safe_extract_zip = spy_extract  # type: ignore[assignment]
            try:
                res = pull_dataset(client, fl_ds, fl_dest, extract_zarr=True)
            finally:
                sync_mod.safe_extract_zip = orig_extract  # type: ignore[assignment]
            self.assertTrue(res.ok, res.to_dict())
            self.assertEqual(len(seen_on_disk), 1)
            entry_before = seen_on_disk[0]["files"]["fast.zarr.zip"]
            self.assertEqual(entry_before["file_id"], "zf1")
            self.assertIsNone(entry_before["extracted_to"])
            # After extraction completes, extracted_to is flushed as "fast.zarr".
            after_disk = json.loads((fl_dest / ".clowder-state.json").read_text(encoding="utf-8"))
            self.assertEqual(after_disk["files"]["fast.zarr.zip"]["extracted_to"], "fast.zarr")
        finally:
            client.transport.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
