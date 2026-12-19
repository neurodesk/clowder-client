"""Fast offline unit tests for jupyterlab_clowder server helpers and TransferJobManager."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest

_CANDIDATES = (Path("/opt/jupyterlab-clowder/lib"), Path(__file__).resolve().parent)
for _c in _CANDIDATES:
    if (_c / "jupyterlab_clowder").is_dir():
        if str(_c) not in sys.path:
            sys.path.insert(0, str(_c))
        break

from jupyterlab_clowder.jobs import (  # noqa: E402
    JobConflictError,
    TransferJobManager,
    _detect_zarr_paths,
    redact_output,
)


def _import_handlers_module():
    """Import jupyterlab_clowder.handlers directly, stubbing jupyter_server only if absent on host."""
    try:
        from jupyterlab_clowder import handlers as mod

        return mod
    except ModuleNotFoundError as exc:
        if exc.name not in ("jupyter_server", "tornado"):
            raise
        if exc.name == "tornado":
            return None
        # Tornado is available (e.g. host Python), stub minimal jupyter_server symbols.
        js = types.ModuleType("jupyter_server")
        js_auth = types.ModuleType("jupyter_server.auth")
        js_dec = types.ModuleType("jupyter_server.auth.decorator")
        js_dec.authorized = lambda *a, **kw: (lambda fn: fn)
        js_base = types.ModuleType("jupyter_server.base")
        js_h = types.ModuleType("jupyter_server.base.handlers")
        import tornado.web

        js_h.APIHandler = tornado.web.RequestHandler
        js_u = types.ModuleType("jupyter_server.utils")
        js_u.url_path_join = lambda *parts: "/".join(p.strip("/") for p in parts)
        for name, m in (
            ("jupyter_server", js),
            ("jupyter_server.auth", js_auth),
            ("jupyter_server.auth.decorator", js_dec),
            ("jupyter_server.base", js_base),
            ("jupyter_server.base.handlers", js_h),
            ("jupyter_server.utils", js_u),
        ):
            sys.modules[name] = m
        from jupyterlab_clowder import handlers as mod

        return mod


class ClowderJobsUnitTests(unittest.IsolatedAsyncioTestCase):
    def test_redact_output_strips_keys_headers_and_env(self) -> None:
        orig = os.environ.get("CLOWDER_API_KEY")
        try:
            os.environ["CLOWDER_API_KEY"] = "env-secret-999"
            raw = "GET https://x/api?key=qp-secret X-API-Key: hdr-secret Bearer tok-secret env-secret-999"
            clean = redact_output(raw)
            for s in ("qp-secret", "hdr-secret", "tok-secret", "env-secret-999"):
                self.assertNotIn(s, clean)
        finally:
            if orig is None:
                os.environ.pop("CLOWDER_API_KEY", None)
            else:
                os.environ["CLOWDER_API_KEY"] = orig

    def test_detect_zarr_paths_finds_ome_zarr_stores_only_inside_root(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            z1 = root / "ds1" / "sample.ome.zarr"
            (z1 / "0").mkdir(parents=True)
            (z1 / "zarr.json").write_text('{"zarr_format": 3}\n', encoding="utf-8")
            (z1 / "0" / ".zgroup").write_text("{}\n", encoding="utf-8")
            found = _detect_zarr_paths(root, root / "ds1")
            self.assertEqual(found, ["ds1/sample.ome.zarr"])

    def test_handlers_http_error_sanitization_and_path_confinement(self) -> None:
        handlers = _import_handlers_module()
        if handlers is None:
            self.skipTest("tornado not installed on host Python")

        # Regression: _http_error must handle '%' and multi-line CLI errors cleanly.
        err = handlers._http_error(400, "50% invalid input\nsecond line ?key=secret123")
        self.assertEqual(err.status_code, 400)
        self.assertIn("50%", err.reason)
        self.assertNotIn("\n", err.reason)
        self.assertNotIn("secret123", err.reason)
        self.assertNotEqual(err.log_message, "%s")
        self.assertIn("50%", str(err))

        # URL userinfo stripped before display
        self.assertEqual(
            handlers._sanitize_display_url("https://alice:pw@clowder.example.org:8443/v2"),
            "https://clowder.example.org:8443/v2",
        )

        # Workspace path confinement rejects traversal, absolute, hidden dot-paths, and symlinks
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "ok.tif").write_bytes(b"ok")
            sym = root / "sym.tif"
            sym.symlink_to("/etc/hostname")
            p, rel = handlers._resolve_workspace_path("ok.tif", root, label="source", must_exist=True)
            self.assertEqual(rel, "ok.tif")
            self.assertEqual(p, (root / "ok.tif").resolve())

            for bad in ("../escape", "/tmp/abs", ".config/clowder", "sub/.hidden", "sym.tif"):
                with self.assertRaises(handlers.web.HTTPError) as ctx:
                    handlers._resolve_workspace_path(bad, root, label="dest")
                self.assertEqual(ctx.exception.status_code, 400, bad)

    async def test_pull_job_is_completed_only_after_zarr_detection(self) -> None:
        import jupyterlab_clowder.jobs as jobs

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mgr = TransferJobManager(max_concurrent=1, max_history=5, timeout_seconds=30.0)
            seen: list[str] = []

            def detect(root_dir: Path, dest_dir: Path) -> list[str]:
                seen.extend(j["status"] for j in mgr.list_jobs())
                return ["ds/img.zarr"]

            original = jobs._detect_zarr_paths
            jobs._detect_zarr_paths = detect
            try:
                job = await mgr.start_job(
                    operation="pull",
                    profile="demo",
                    dataset_label="ds",
                    local_rel_path="ds",
                    local_abs_path=root / "ds",
                    root_dir=root,
                    dry_run=False,
                    argv=[sys.executable, "-c", 'print(\'{"ok": true}\')'],
                    cwd=root,
                )
                assert job._task is not None
                await job._task
            finally:
                jobs._detect_zarr_paths = original
            self.assertEqual(seen, ["running"])
            self.assertEqual(job.status, "completed")
            self.assertEqual(job.zarr_paths, ["ds/img.zarr"])

    async def test_job_manager_lifecycle_overlap_spawn_error_truncation_and_cancel(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mgr = TransferJobManager(max_concurrent=2, max_history=5, timeout_seconds=30.0)

            # 1. Failed subprocess startup MUST NOT leak a running concurrency slot
            with self.assertRaises(FileNotFoundError):
                await mgr.start_job(
                    operation="pull",
                    profile="demo",
                    dataset_label="ds0",
                    local_rel_path="ds0",
                    local_abs_path=root / "ds0",
                    root_dir=root,
                    dry_run=False,
                    argv=["/nonexistent-clowder-binary"],
                    cwd=root,
                )
            self.assertEqual(mgr.active_count(), 0)

            # 2. Successful JSON job + compact summary strips verbose success items
            payload = {
                "ok": True,
                "api_version": "2",
                "dataset_id": "ds1",
                "counts": {"pulled": 2},
                "items": [
                    {"rel_path": "a.tif", "action": "pulled"},
                    {"rel_path": "b.tif", "action": "pulled"},
                ],
            }
            ok_job = await mgr.start_job(
                operation="pull",
                profile="demo",
                dataset_label="ds1",
                local_rel_path="ds1",
                local_abs_path=root / "ds1",
                root_dir=root,
                dry_run=True,
                argv=[sys.executable, "-c", f"print({json.dumps(payload)!r})"],
                cwd=root,
            )
            assert ok_job._task is not None
            await ok_job._task
            self.assertEqual(ok_job.status, "completed")
            self.assertEqual(ok_job.summary["counts"], {"pulled": 2})
            self.assertNotIn("items", ok_job.summary)

            # Cancelling an already-finished job leaves it completed
            after_cancel = await mgr.cancel_job(ok_job.job_id)
            assert after_cancel is not None
            self.assertEqual(after_cancel.status, "completed")

            # 3. Malformed AND empty stdout on exit 0 fail cleanly instead of reporting completed
            for script in ('print("{truncated")', "pass"):
                bad_job = await mgr.start_job(
                    operation="pull",
                    profile="demo",
                    dataset_label="ds_bad",
                    local_rel_path="ds_bad",
                    local_abs_path=root / "ds_bad",
                    root_dir=root,
                    dry_run=True,
                    argv=[sys.executable, "-c", script],
                    cwd=root,
                )
                assert bad_job._task is not None
                await bad_job._task
                self.assertEqual(bad_job.status, "failed")
                self.assertIn("missing, truncated, or malformed", bad_job.error or "")

            # 4. Overlapping path rejection (including sibling file pushes sharing parent receipt)
            (root / "shared").mkdir()
            f_a = root / "shared" / "a.tif"
            f_b = root / "shared" / "b.tif"
            f_a.write_bytes(b"a")
            f_b.write_bytes(b"b")
            push_a = await mgr.start_job(
                operation="push",
                profile="demo",
                dataset_label="ds_sib",
                local_rel_path="shared/a.tif",
                local_abs_path=f_a,
                root_dir=root,
                dry_run=False,
                argv=[sys.executable, "-c", "import time; time.sleep(30)"],
                cwd=root,
            )
            with self.assertRaises(JobConflictError):
                await mgr.start_job(
                    operation="push",
                    profile="demo",
                    dataset_label="ds_sib",
                    local_rel_path="shared/b.tif",
                    local_abs_path=f_b,
                    root_dir=root,
                    dry_run=False,
                    argv=[sys.executable, "-c", "print('{}')"],
                    cwd=root,
                )

            slow_job2 = await mgr.start_job(
                operation="pull",
                profile="demo",
                dataset_label="ds3",
                local_rel_path="other/ds3",
                local_abs_path=root / "other" / "ds3",
                root_dir=root,
                dry_run=False,
                argv=[sys.executable, "-c", "import time; time.sleep(30)"],
                cwd=root,
            )
            # Concurrency limit (2) reached
            with self.assertRaises(JobConflictError):
                await mgr.start_job(
                    operation="pull",
                    profile="demo",
                    dataset_label="ds4",
                    local_rel_path="third/ds4",
                    local_abs_path=root / "third" / "ds4",
                    root_dir=root,
                    dry_run=False,
                    argv=[sys.executable, "-c", "print('{}')"],
                    cwd=root,
                )

            c1 = await mgr.cancel_job(push_a.job_id)
            c2 = await mgr.cancel_job(slow_job2.job_id)
            assert c1 is not None and c2 is not None
            self.assertEqual(c1.status, "cancelled")
            self.assertEqual(c2.status, "cancelled")
            self.assertEqual(mgr.active_count(), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
