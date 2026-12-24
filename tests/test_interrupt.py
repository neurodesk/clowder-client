"""An interrupted transfer stops at once and leaves no temporary files."""

from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

COMMAND = shlex.split(os.environ.get("CLOWDER_COMMAND", "")) or [sys.executable, "-m", "clowder_client"]
MB = 2**20
FILES = 20
# Folder to work in, for a command that sees only some of the file system.
WORK_DIR = os.environ.get("CLOWDER_TEST_DIR")

CACHE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "clowder" / "tmp"


class SlowServer(BaseHTTPRequestHandler):
    blobs = 0

    def log_message(self, *_: object) -> None:
        pass

    def _json(self, payload: object) -> None:
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path = self.path.split("?")[0]
        if path.endswith("/files"):
            self._json([{"id": f"f{i}", "filename": f"big{i}.tif", "size": 200 * MB} for i in range(FILES)])
        elif path.endswith("/blob"):
            SlowServer.blobs += 1
            self.send_response(200)
            self.send_header("Content-Length", str(200 * MB))
            self.end_headers()
            try:
                for _ in range(200):
                    self.wfile.write(b"x" * MB)
                    time.sleep(0.1)
            except OSError:
                pass
        else:
            self._json([] if path.endswith("/folders") else {})

    def do_POST(self) -> None:
        time.sleep(30)


class InterruptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), SlowServer)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        tmp = tempfile.TemporaryDirectory(dir=WORK_DIR)
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        SlowServer.blobs = 0

    def interrupt(self, args: list[str], started, signum: int) -> dict:
        url = f"http://127.0.0.1:{self.server.server_port}"
        flags = ["--url", url, "--api-key", "k" * 10, "--api-version", "1", "--compact-json"]
        proc = subprocess.Popen(
            [*COMMAND, *args, *flags],
            stdout=subprocess.PIPE,
            start_new_session=True,
            # A test run in the background of a shell inherits an ignored SIGINT.
            preexec_fn=lambda: signal.signal(signal.SIGINT, signal.default_int_handler),
        )
        deadline = time.monotonic() + 30
        while not started() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(started(), "the transfer did not start")
        sent = time.monotonic()
        os.killpg(proc.pid, signum)
        out, _ = proc.communicate(timeout=10)
        self.assertLess(time.monotonic() - sent, 3)
        self.assertEqual(proc.returncode, 128 + signum)
        return json.loads(out)

    def leftovers(self) -> list[str]:
        found = [*self.dir.rglob("*"), *CACHE.glob("clowder-zarr-*")]
        return [str(p) for p in found if ".part" in p.name or p.parent == CACHE]

    def test_pull(self) -> None:
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signum):
                SlowServer.blobs = 0
                result = self.interrupt(
                    ["pull", "ds1", str(self.dir / "dest")], lambda: SlowServer.blobs >= 2 and self.leftovers(), signum
                )
                self.assertEqual(result["error"], "Interrupted by user.")
                self.assertEqual(self.leftovers(), [])
                self.assertLess(SlowServer.blobs, FILES)

    def test_push_of_a_zipped_zarr(self) -> None:
        store = self.dir / "img.ome.zarr"
        store.mkdir()
        (store / "zarr.json").write_text("{}")
        (store / "c0").write_bytes(b"z" * 20 * MB)
        self.interrupt(["push", str(store), "--dataset", "ds1", "--archive-zarr"], self.leftovers, signal.SIGTERM)
        self.assertEqual(self.leftovers(), [])


if __name__ == "__main__":
    unittest.main()
