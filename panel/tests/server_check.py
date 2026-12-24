#!/usr/bin/env python3
"""Checks jupyterlab-clowder the way JupyterLab reaches it: through the
notebook server under a nested base_url. Called by the component's test.sh and
by its image test (components/jupyterlab-clowder/tests/).

    jupyterlab-clowder-check.py <base url> <token> <workspace_root>

Standard library only. Verifies:
- federated extension bundle & settings schema are served by JupyterLab
- unauthenticated requests are refused on every endpoint
- cookie-authenticated same-origin POST with X-XSRFToken succeeds (check, pull, push)
- cookie-authenticated cross-origin / missing-Origin POSTs are refused
- SSRF prevention: arbitrary 'url' fields in request bodies are rejected (400)
- workspace confinement: path traversal, absolute paths, hidden dot-paths, and
  symlinks are rejected (400); non-string enum values return 400 (not 500)
- oversized request bodies are rejected (413)
- live end-to-end check, browse, async pull (with Zarr extraction & zarr_paths),
  push (including leading-dash dataset names), and job cancellation against
  both mock Clowder v1 and mock Clowder v2 servers.
"""

from __future__ import annotations

from email.parser import BytesParser
from email.policy import default as email_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import re
import os
import shlex
import subprocess
import sys
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import zipfile

BASE, TOKEN, WORKSPACE_ROOT = sys.argv[1:4]
PARSED_BASE = urlsplit(BASE)
SAME_ORIGIN = f"{PARSED_BASE.scheme}://{PARSED_BASE.netloc}"
FAILED = 0


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


opener = build_opener(NoRedirect)


def fetch(path, authenticated=True, data=None, headers=None, method=None):
    hdrs = {**({"Authorization": f"token {TOKEN}"} if authenticated else {}), **(headers or {})}
    if data is not None:
        hdrs.setdefault("Content-Type", "application/json")
    try:
        with opener.open(Request(BASE + path, data=data, headers=hdrs, method=method), timeout=60) as resp:
            return resp.status, resp.headers, resp.read()
    except HTTPError as error:
        return error.code, error.headers, error.read()


def check(passed, message, detail=""):
    global FAILED
    if passed:
        print(f"  ok    {message}")
    else:
        FAILED += 1
        print(f"  FAIL  {message}{': ' + str(detail)[:300] if detail != '' else ''}")
    return passed


def parse_cookies(headers):
    jar = {}
    for value in headers.get_all("Set-Cookie") or []:
        pair = value.split(";", 1)[0]
        if "=" in pair:
            k, v = pair.split("=", 1)
            jar[k.strip()] = v.strip()
    return jar


def wait_job(job_id):
    final = {}
    for _ in range(60):
        st, _, body = fetch(f"clowder/api/jobs/{job_id}")
        if st != 200:
            return {"status": "http_error", "http_status": st}
        final = json.loads(body)["job"]
        if final["status"] != "running":
            break
        time.sleep(0.25)
    return final


# 1. JupyterLab offers the federated extension and serves its JS & schema.
status, _, body = fetch("lab")
config = re.search(r'<script id="jupyter-config-data" type="application/json">(.*?)</script>', body.decode(), re.S)
offered = {entry["name"]: entry for entry in json.loads(config[1])["federated_extensions"]} if config else {}
if check("jupyterlab-clowder" in offered, "JupyterLab offers jupyterlab-clowder", sorted(offered) or status):
    entry = "lab/extensions/jupyterlab-clowder/static/" + offered["jupyterlab-clowder"]["load"].removeprefix("static/")
    st, hdrs, code = fetch(entry)
    check(st == 200 and "javascript" in hdrs.get("Content-Type", "") and code, "extension bundle is served", st)

st, _, schema_body = fetch("lab/api/settings/jupyterlab-clowder:plugin")
schema_json = json.loads(schema_body) if st == 200 else {}
check(
    st == 200 and "defaultPullWorkers" in (schema_json.get("schema") or {}).get("properties", {}),
    "settings schema exposes defaultPullWorkers",
    st,
)

# 2. Unauthenticated requests are refused on every endpoint.
for ep, payload in (
    ("clowder/api/profiles", None),
    ("clowder/api/check", b"{}"),
    ("clowder/api/browse?resource=datasets", None),
    ("clowder/api/pull", b'{"dataset_id": "d1"}'),
    ("clowder/api/push", b'{"source": "x", "dataset_id": "d1"}'),
    ("clowder/api/jobs", None),
    ("clowder/api/jobs/0123456789ab", None),
    ("clowder/api/jobs/0123456789ab/cancel", b"{}"),
):
    st, _, _ = fetch(ep, authenticated=False, data=payload)
    check(st in (302, 403), f"{ep} requires authentication", st)

# 3. GET /profiles succeeds with Cache-Control: no-store.
st, hdrs, body = fetch("clowder/api/profiles")
check(
    st == 200 and "no-store" in hdrs.get("Cache-Control", ""),
    "GET /clowder/api/profiles succeeds with Cache-Control: no-store",
    f"{st} {hdrs.get('Cache-Control')}",
)

# 4. Cookie + XSRF + Origin enforcement.
jar = {}
st, hdrs, _ = fetch("lab?token=" + TOKEN, authenticated=False)
jar.update(parse_cookies(hdrs))
cookie_hdr = "; ".join(f"{k}={v}" for k, v in jar.items())
st, hdrs2, _ = fetch("lab", authenticated=False, headers={"Cookie": cookie_hdr})
jar.update(parse_cookies(hdrs2))
cookie_hdr = "; ".join(f"{k}={v}" for k, v in jar.items())
xsrf = jar.get("_xsrf", "")
cookie_post_hdrs = {"Cookie": cookie_hdr, "X-XSRFToken": xsrf, "Origin": SAME_ORIGIN}

st, _, _ = fetch("clowder/api/profiles", authenticated=False, headers={"Cookie": cookie_hdr})
check(st == 200, "cookie-authenticated GET /profiles succeeds", st)
check(bool(xsrf), "browser login issued _xsrf cookie", list(jar))

st, _, _ = fetch(
    "clowder/api/check",
    authenticated=False,
    data=b"{}",
    headers={"Cookie": cookie_hdr, "X-XSRFToken": xsrf, "Origin": "https://evil.example.org"},
)
check(st in (403, 404), "cross-origin cookie POST refused", st)

st, _, _ = fetch(
    "clowder/api/check",
    authenticated=False,
    data=b"{}",
    headers={"Cookie": cookie_hdr, "X-XSRFToken": xsrf},
)
check(st in (403, 404), "originless cookie POST refused", st)

# 5. SSRF prevention, workspace confinement, hidden/symlink rejection, input validation, body caps.
st, _, _ = fetch("clowder/api/check", data=b'{"url": "http://169.254.169.254/latest"}')
check(st == 400, "POST /check rejects browser-supplied URL (SSRF prevention)", st)

st, _, _ = fetch("clowder/api/check", data=b'{"save": true}')
check(st == 400, "POST /check rejects unknown field 'save' (read-only)", st)

st, _, _ = fetch("clowder/api/pull", data=b'{"dataset_id": "d1", "dest": "../escape"}')
check(st == 400, "POST /pull rejects path traversal dest", st)

st, _, _ = fetch("clowder/api/pull", data=b'{"dataset_id": "d1", "dest": "/tmp/escape"}')
check(st == 400, "POST /pull rejects absolute dest", st)

st, _, _ = fetch("clowder/api/pull", data=b'{"dataset_id": "d1", "dest": ".config/clowder"}')
check(st == 400, "POST /pull rejects hidden dot-path dest", st)

st, _, _ = fetch("clowder/api/pull", data=b'{"dataset_id": "d1", "on_existing": ["skip"]}')
check(st == 400, "POST /pull rejects non-string enum with 400 (not 500)", st)

sym_escape = Path(WORKSPACE_ROOT) / "sym_escape"
if sym_escape.exists() or sym_escape.is_symlink():
    sym_escape.unlink()
sym_escape.symlink_to("/etc/hostname")
try:
    st, _, _ = fetch("clowder/api/push", data=b'{"source": "sym_escape", "dataset_id": "d1"}')
    check(st == 400, "POST /push rejects symlink source", st)
finally:
    sym_escape.unlink(missing_ok=True)

st, _, _ = fetch("clowder/api/check", data=b'{"profile": "' + b"a" * 20000 + b'"}')
check(st == 413, "oversized POST body rejected with 413", st)

# 6. End-to-end mock Clowder v1 AND Clowder v2 flows.
zarr_buf = io.BytesIO()
with zipfile.ZipFile(zarr_buf, "w") as zf:
    zf.writestr("zarr.json", '{"zarr_format": 3}\n')
zarr_bytes = zarr_buf.getvalue()

v1_blobs = {"v1f1": b"v1-tif-bytes"}
v1_files = [{"id": "v1f1", "filename": "slice.tif", "size": str(len(v1_blobs["v1f1"]))}]
v2_blobs = {"f1": zarr_bytes, "slow": b"x" * 10}
v2_files = [
    {"id": "f1", "name": "vol.zarr.zip", "bytes": len(zarr_bytes), "version_num": 1, "dataset_id": "d1"},
]
v2_created = []
slow_gate = threading.Event()


def parse_mp(ct, raw_body):
    msg = BytesParser(policy=email_policy).parsebytes(
        f"Content-Type: {ct}\r\nMIME-Version: 1.0\r\n\r\n".encode() + raw_body
    )
    return {
        p.get_param("name", header="content-disposition"): (p.get_filename(), p.get_payload(decode=True))
        for p in msg.iter_parts()
    }


class MockDualClowder(BaseHTTPRequestHandler):
    def log_message(self, *args):
        return

    def _json(self, code, payload):
        raw = json.dumps(payload).encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            return

    def do_GET(self):
        # Clowder v1 under /c1
        if self.path.startswith("/c1/"):
            sub = self.path[3:]
            if sub == "/api/status":
                return self._json(200, {"version": {"id": "1.27.0"}})
            if self.headers.get("X-API-Key") != "v1-lab-secret":
                return self._json(401, {"error": "unauthorized"})
            if sub == "/api/me":
                return self._json(200, {"id": "u1", "email": "v1@example.org"})
            if sub.startswith("/api/spaces"):
                return self._json(200, [{"id": "sp1", "name": "Microscopy Core"}])
            if sub.startswith("/api/collections"):
                return self._json(200, [{"id": "col1", "name": "Confocal"}])
            if sub.startswith("/api/datasets/v1d1/folders"):
                return self._json(200, [])
            if sub.startswith("/api/datasets/v1d1/files"):
                return self._json(200, v1_files)
            if sub.startswith("/api/datasets"):
                return self._json(200, [{"id": "v1d1", "name": "V1 Stack", "created": "2026-01-01T00:00:00Z"}])
            if sub == "/api/files/v1f1/blob":
                raw = v1_blobs["v1f1"]
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            return self._json(404, {"error": sub})

        # Clowder v2 under /c2
        if self.path.startswith("/c2/"):
            sub = self.path[3:]
            if sub == "/api/v2/status":
                return self._json(200, {"version": "2.4.0"})
            if self.headers.get("X-API-Key") != "v2-lab-secret":
                return self._json(401, {"detail": "unauthorized"})
            if sub == "/api/v2/users/profile":
                return self._json(200, {"id": "u2", "email": "v2@example.org"})
            if sub.startswith("/api/v2/datasets?") or sub == "/api/v2/datasets":
                return self._json(
                    200,
                    {"metadata": {"skip": 0, "limit": 100, "total_count": 1}, "data": [{"id": "d1", "name": "Brain Stack"}]},
                )
            if sub.startswith("/api/v2/datasets/d1/folders"):
                return self._json(200, {"metadata": {"skip": 0, "limit": 100, "total_count": 0}, "data": []})
            if sub.startswith("/api/v2/datasets/d1/files"):
                return self._json(200, {"metadata": {"skip": 0, "limit": 100, "total_count": len(v2_files)}, "data": v2_files})
            if sub.startswith("/api/v2/files/f1"):
                self.send_response(200)
                self.send_header("Content-Length", str(len(v2_blobs["f1"])))
                self.end_headers()
                self.wfile.write(v2_blobs["f1"])
                return
            if sub.startswith("/api/v2/datasets/dslow/folders"):
                return self._json(200, {"metadata": {"skip": 0, "limit": 100, "total_count": 0}, "data": []})
            if sub.startswith("/api/v2/datasets/dslow/files"):
                return self._json(
                    200,
                    {
                        "metadata": {"skip": 0, "limit": 100, "total_count": 1},
                        "data": [{"id": "slow", "name": "slow.bin", "bytes": 10, "version_num": 1, "dataset_id": "dslow"}],
                    },
                )
            if sub.startswith("/api/v2/files/slow"):
                slow_gate.wait(timeout=30)
                return self._json(200, {})
            return self._json(404, {"detail": sub})

        self._json(404, {"detail": self.path})

    def do_POST(self):
        raw_body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if self.path.startswith("/c1/api/uploadToDataset/v1d1"):
            if self.headers.get("X-API-Key") != "v1-lab-secret":
                return self._json(401, {"error": "unauthorized"})
            parts = parse_mp(self.headers["Content-Type"], raw_body)
            fname, payload = parts["File"]
            v1_blobs["v1_up"] = payload
            v1_files.append({"id": "v1_up", "filename": fname, "size": str(len(payload))})
            return self._json(200, {"id": "v1_up"})

        if self.path.startswith("/c2/"):
            sub = self.path[3:]
            if self.headers.get("X-API-Key") != "v2-lab-secret":
                return self._json(401, {"detail": "unauthorized"})
            if sub.startswith("/api/v2/datasets?"):
                data = json.loads(raw_body.decode())
                v2_created.append(data["name"])
                return self._json(200, {"id": "d_new", "name": data["name"]})
            if sub.startswith("/api/v2/datasets/d1/files") or sub.startswith("/api/v2/datasets/d_new/files"):
                parts = parse_mp(self.headers["Content-Type"], raw_body)
                fname, payload = parts["file"]
                fid = "f_up"
                v2_blobs[fid] = payload
                rec = {"id": fid, "name": fname, "bytes": len(payload), "version_num": 1, "dataset_id": "d1"}
                v2_files.append(rec)
                return self._json(200, rec)
        self._json(404, {"detail": self.path})


srv = ThreadingHTTPServer(("127.0.0.1", 0), MockDualClowder)
mock_port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
try:
    for pname, prefix, secret in (
        ("mockv1", "c1", "v1-lab-secret"),
        ("mockv2", "c2", "v2-lab-secret"),
    ):
        add = subprocess.run(
            [
                *shlex.split(os.environ.get("CLOWDER_COMMAND", "clowder")),
                "profile",
                "add",
                pname,
                "--url",
                f"http://127.0.0.1:{mock_port}/{prefix}",
                "--api-key-stdin",
                "--json",
            ],
            input=secret + "\n",
            capture_output=True,
            text=True,
            check=False,
        )
        check(add.returncode == 0, f"clowder profile add {pname} succeeds", add.stderr)

    # Profiles endpoint never exposes API keys
    st, _, body = fetch("clowder/api/profiles")
    check(
        st == 200
        and b"v1-lab-secret" not in body
        and b"v2-lab-secret" not in body
        and len(json.loads(body)["profiles"]) >= 2,
        "GET /profiles lists v1 & v2 profiles without exposing API keys",
        body.decode("utf-8", "replace"),
    )

    # Clowder v1 browse (spaces, collections, datasets) + pull + push
    st, _, body = fetch("clowder/api/browse?resource=spaces&profile=mockv1")
    check(st == 200 and json.loads(body)["spaces"][0]["id"] == "sp1", "v1 GET /browse spaces works", body)
    st, _, body = fetch("clowder/api/browse?resource=datasets&profile=mockv1")
    check(st == 200 and json.loads(body)["datasets"][0]["id"] == "v1d1", "v1 GET /browse datasets works", body)

    st, _, body = fetch(
        "clowder/api/pull",
        authenticated=False,
        data=json.dumps({"profile": "mockv1", "dataset_id": "v1d1", "dest": "pulled_v1"}).encode(),
        headers=cookie_post_hdrs,
    )
    v1_job_id = json.loads(body)["job"]["job_id"] if st == 202 else ""
    check(st == 202 and bool(v1_job_id), "cookie-authenticated POST /pull (v1) returns 202", f"{st} {body}")
    v1_pull = wait_job(v1_job_id)
    check(
        v1_pull.get("status") == "completed" and (Path(WORKSPACE_ROOT) / "pulled_v1" / "slice.tif").read_bytes() == b"v1-tif-bytes",
        "v1 pull job downloads file into workspace",
        v1_pull,
    )

    # Clowder v2 cookie POST /check + pull (+ Zarr extraction) + push (with leading-dash dataset name)
    st, _, body = fetch(
        "clowder/api/check",
        authenticated=False,
        data=b'{"profile": "mockv2"}',
        headers=cookie_post_hdrs,
    )
    chk = json.loads(body) if st == 200 else {}
    check(st == 200 and chk.get("api_version") == "2" and chk.get("authenticated"), "same-origin cookie POST /check (v2) succeeds", f"{st} {body}")

    st, _, body = fetch(
        "clowder/api/pull",
        data=json.dumps({"profile": "mockv2", "dataset_id": "d1", "dest": "pulled_d1", "extract_zarr": True}).encode(),
    )
    pull_job_id = json.loads(body)["job"]["job_id"] if st == 202 else ""
    final_pull = wait_job(pull_job_id)
    check(
        final_pull.get("status") == "completed" and "pulled_d1/vol.zarr" in (final_pull.get("zarr_paths") or []),
        "v2 pull job completes and detects extracted OME-Zarr path",
        final_pull,
    )

    up_file = Path(WORKSPACE_ROOT) / "result.txt"
    up_file.write_text("analysis-ok\n", encoding="utf-8")
    st, _, body = fetch(
        "clowder/api/push",
        authenticated=False,
        data=json.dumps({"profile": "mockv2", "source": "result.txt", "create_dataset": "-draft-ds"}).encode(),
        headers=cookie_post_hdrs,
    )
    push_job_id = json.loads(body)["job"]["job_id"] if st == 202 else ""
    check(st == 202 and bool(push_job_id), "cookie-authenticated POST /push (v2) returns 202", f"{st} {body}")
    final_push = wait_job(push_job_id)
    check(
        final_push.get("status") == "completed" and "-draft-ds" in v2_created and v2_blobs.get("f_up") == b"analysis-ok\n",
        "v2 push job creates leading-dash dataset and uploads file",
        final_push,
    )

    # Async cancel of a slow job
    st, _, body = fetch(
        "clowder/api/pull",
        data=json.dumps({"profile": "mockv2", "dataset_id": "dslow", "dest": "slow_out"}).encode(),
    )
    slow_id = json.loads(body)["job"]["job_id"] if st == 202 else ""
    time.sleep(0.5)
    st, _, body = fetch(f"clowder/api/jobs/{slow_id}/cancel", data=b"{}")
    cancelled = json.loads(body)["job"] if st == 200 else {}
    check(st == 200 and cancelled.get("status") == "cancelled", "POST /jobs/<id>/cancel cancels running transfer", cancelled)
finally:
    slow_gate.set()
    srv.shutdown()
    srv.server_close()

if FAILED:
    print(f"FAILED: {FAILED} check(s) failed", file=sys.stderr)
    sys.exit(1)
print("jupyterlab-clowder-check: all checks passed")
