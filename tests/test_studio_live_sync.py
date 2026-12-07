"""Tests for Studio Phase 2 (`.eext` <-> Studio Live Sync), capability probing, and Studio viewport builds."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.server.app import BridgeBackend, create_server  # noqa: E402
from layout_polish.server.lifecycle import TOKEN_HEADER  # noqa: E402
from layout_polish.server.live_sync import LiveSyncManager  # noqa: E402
from layout_polish.studio.launcher import find_studio_dist_dir  # noqa: E402

SAMPLES_DIR = ROOT / "samples"


def _http_request(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    raw_bytes: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    hdrs = dict(headers or {})
    data = raw_bytes
    if data is None and payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(base_url + path, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers.items()), err.read()


def _sample_live_snapshot_payload(project_dir: Path, title_suffix: str = "") -> dict:
    epcb = next((project_dir / "pcb").glob("*.epcb2"))
    raw = epcb.read_text(encoding="utf-8")
    return {
        "mode": "document_source",
        "project_name": project_dir.name,
        "pcb_name": f"{epcb.stem}{title_suffix}",
        "active_pcb_uuid": "uuid_live_stm32",
        "document_source": raw,
        "client_version": "0.9.0",
        "capabilities": {
            "rebuildAllCopperRegions": False,
            "navigateToCoordinates": True,
            "beginCommandGroup": True,
        },
    }


class TestLiveSyncManagerConcurrency(unittest.TestCase):
    def test_concurrent_long_poll_wake_and_result(self) -> None:
        mgr = LiveSyncManager(session_ttl_s=30.0)
        mgr.register_session({"session_id": "tab-1", "title": "MainBoard"})

        poll_holder: dict = {}

        def _poller() -> None:
            poll_holder["res"] = mgr.poll_commands("tab-1", wait_ms=2500)

        t = threading.Thread(target=_poller, daemon=True)
        t.start()
        time.sleep(0.08)

        cmd = mgr.enqueue_command(
            kind="navigate",
            payload={"x": 120.5, "y": -45.0, "designator": "R1"},
            session_id="tab-1",
        )
        t.join(timeout=3.0)
        self.assertIn("res", poll_holder)
        cmds = poll_holder["res"]["commands"]
        self.assertEqual(len(cmds), 1)
        self.assertEqual(cmds[0]["command_id"], cmd.command_id)
        self.assertEqual(cmds[0]["status"], "dispatched")

        mgr.submit_result(command_id=cmd.command_id, ok=True, result={"navigated": True})
        done = mgr.get_command(cmd.command_id)
        self.assertIsNotNone(done)
        assert done is not None
        self.assertEqual(done.status, "succeeded")
        self.assertEqual(done.result, {"navigated": True})


class TestStudioLiveSyncHttpAndSecurity(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(self._tmp.name)
        self.backend = BridgeBackend(
            samples_dirs=[SAMPLES_DIR],
            report_dir=tmp_path / "reports",
            studio_workspace_dir=tmp_path / "ws",
            live_snapshot_dir=tmp_path / "live",
        )
        self.httpd = create_server("127.0.0.1", 0, backend=self.backend, write_state=False)
        self.base_url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.token = self.httpd.session_token
        self.hdrs = {TOKEN_HEADER: self.token}
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.backend.cleanup()
        self._tmp.cleanup()

    def test_live_sync_auth_origin_and_size_guards(self) -> None:
        # Missing token -> 401
        st, _, _ = _http_request(self.base_url, "/api/live/sync/status")
        self.assertEqual(st, 401)
        # Wrong token -> 401
        st, _, _ = _http_request(
            self.base_url,
            "/api/live/sync/poll",
            method="POST",
            payload={"session_id": "s1"},
            headers={TOKEN_HEADER: "wrong"},
        )
        self.assertEqual(st, 401)
        # Origin: null -> 403 even with valid token
        st, _, _ = _http_request(
            self.base_url,
            "/api/live/sync/status",
            headers={TOKEN_HEADER: self.token, "Origin": "null"},
        )
        self.assertEqual(st, 403)
        st, _, _ = _http_request(
            self.base_url,
            "/api/live/sync/navigate",
            method="POST",
            payload={"x": 10, "y": 20},
            headers={TOKEN_HEADER: self.token, "Origin": "null"},
        )
        self.assertEqual(st, 403)
        # Oversized /api/live/sync/push -> 413 using a compact limit server
        tiny_backend = BridgeBackend(
            samples_dirs=[SAMPLES_DIR],
            live_snapshot_dir=Path(self._tmp.name) / "tiny_live",
            max_live_upload_bytes=512,
        )
        tiny_srv = create_server("127.0.0.1", 0, backend=tiny_backend, write_state=False)
        tiny_thread = threading.Thread(target=tiny_srv.serve_forever, daemon=True)
        tiny_thread.start()
        try:
            oversized = b'{"snapshot":"' + (b"x" * 1024) + b'"}'
            st, _, _ = _http_request(
                f"http://127.0.0.1:{tiny_srv.server_address[1]}",
                "/api/live/sync/push",
                method="POST",
                raw_bytes=oversized,
                headers={TOKEN_HEADER: tiny_srv.session_token, "Content-Type": "application/json"},
            )
            self.assertEqual(st, 413)
        finally:
            tiny_srv.shutdown()
            tiny_srv.server_close()
            tiny_backend.cleanup()

    def test_end_to_end_push_load_navigate_and_remote_apply(self) -> None:
        snap_payload = _sample_live_snapshot_payload(SAMPLES_DIR / "stm32f405_board")
        st, _, body = _http_request(
            self.base_url,
            "/api/live/sync/push",
            method="POST",
            payload={
                "session_id": "eext-tab-stm32",
                "client_version": "0.9.0",
                "capabilities": snap_payload["capabilities"],
                "snapshot": snap_payload,
            },
            headers=self.hdrs,
        )
        self.assertEqual(st, 200)
        push_res = json.loads(body.decode("utf-8"))
        self.assertTrue(push_res["ok"])
        proj_ref = push_res["project_id"]
        self.assertTrue(proj_ref.startswith("live:"))

        # Studio sees connected session & can load geometry directly
        st, _, body = _http_request(self.base_url, "/api/live/sync/status", headers=self.hdrs)
        self.assertEqual(st, 200)
        sync_st = json.loads(body.decode("utf-8"))
        self.assertTrue(sync_st["connected"])
        self.assertEqual(sync_st["active_session"]["project_id"], proj_ref)
        self.assertFalse(sync_st["active_session"]["capabilities"]["rebuildAllCopperRegions"])

        st, _, body = _http_request(
            self.base_url,
            f"/api/studio/geometry?project={proj_ref}",
            headers=self.hdrs,
        )
        self.assertEqual(st, 200)
        geom_res = json.loads(body.decode("utf-8"))
        self.assertTrue(geom_res["ok"])

        # Studio dispatches "navigate" -> .eext polls and acknowledges
        st, _, body = _http_request(
            self.base_url,
            "/api/live/sync/navigate",
            method="POST",
            payload={"x": 450.0, "y": 320.0, "designator": "R6", "session_id": "eext-tab-stm32"},
            headers=self.hdrs,
        )
        self.assertEqual(st, 200)
        nav_cmd_id = json.loads(body.decode("utf-8"))["command"]["command_id"]

        st, _, body = _http_request(
            self.base_url,
            "/api/live/sync/poll",
            method="POST",
            payload={"session_id": "eext-tab-stm32", "wait_ms": 0},
            headers=self.hdrs,
        )
        self.assertEqual(st, 200)
        polled = json.loads(body.decode("utf-8"))["commands"]
        self.assertEqual(len(polled), 1)
        self.assertEqual(polled[0]["command_id"], nav_cmd_id)
        self.assertEqual(polled[0]["kind"], "navigate")

        st, _, _ = _http_request(
            self.base_url,
            "/api/live/sync/result",
            method="POST",
            payload={"command_id": nav_cmd_id, "session_id": "eext-tab-stm32", "ok": True, "result": {"dataX": 450.0}},
            headers=self.hdrs,
        )
        self.assertEqual(st, 200)

        # Studio dispatches "apply_canvas_ops" -> .eext polls canvas_ops and posts after-snapshot
        st, _, body = _http_request(
            self.base_url,
            "/api/live/sync/apply",
            method="POST",
            payload={
                "project": proj_ref,
                "command": "silkscreen",
                "options": {},
                "session_id": "eext-tab-stm32",
            },
            headers=self.hdrs,
        )
        self.assertEqual(st, 200)
        apply_resp = json.loads(body.decode("utf-8"))
        apply_cmd_id = apply_resp["command"]["command_id"]
        self.assertGreater(apply_resp["total_ops"], 0)

        st, _, body = _http_request(
            self.base_url,
            "/api/live/sync/poll",
            method="POST",
            payload={"session_id": "eext-tab-stm32", "wait_ms": 0},
            headers=self.hdrs,
        )
        polled2 = json.loads(body.decode("utf-8"))["commands"]
        self.assertEqual(len(polled2), 1)
        self.assertEqual(polled2[0]["kind"], "apply_canvas_ops")
        self.assertIn("canvas_ops", polled2[0]["payload"])

        after_payload = _sample_live_snapshot_payload(SAMPLES_DIR / "stm32f405_board", title_suffix="_after")
        st, _, body = _http_request(
            self.base_url,
            "/api/live/sync/result",
            method="POST",
            payload={
                "command_id": apply_cmd_id,
                "session_id": "eext-tab-stm32",
                "ok": True,
                "result": {"groupId": "grp_ctrlz_1", "poursRebuilt": False},
                "snapshot_payload": after_payload,
            },
            headers=self.hdrs,
        )
        self.assertEqual(st, 200)
        done_cmd = json.loads(body.decode("utf-8"))["command"]
        self.assertEqual(done_cmd["status"], "succeeded")
        after_ref = done_cmd["result"]["after_project_ref"]
        self.assertTrue(after_ref.startswith("live:"))
        self.assertNotEqual(after_ref, proj_ref)


class TestExtensionAndStudioBuiltContracts(unittest.TestCase):
    def test_eext_capability_probe_and_push_menu_contract(self) -> None:
        manifest = json.loads((ROOT / "extensions" / "layout-polish-eext" / "extension.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], "0.9.0")
        pcb_fns = {item["registerFn"] for menu in manifest["headerMenus"]["pcb"] for item in menu["menuItems"]}
        self.assertIn("pushCanvasToStudio", pcb_fns)

        dist_js = (ROOT / "extensions" / "layout-polish-eext" / "dist" / "index.js").read_text(encoding="utf-8")
        self.assertIn('typeof eda.pcb_PrimitivePour.rebuildAllCopperRegions === "function"', dist_js)
        self.assertIn("pushCanvasToStudio: pushCanvasToStudio", dist_js)
        self.assertIn("/api/live/sync/poll", dist_js)
        self.assertIn("/api/live/sync/push", dist_js)
        self.assertIn("/api/live/sync/result", dist_js)
        self.assertIn("rebuildAllCopperRegions", dist_js)

        app_js = (ROOT / "src" / "layout_polish" / "server" / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn('typeof edaApi.pcb_PrimitivePour.rebuildAllCopperRegions === "function"', app_js)
        self.assertIn("不支持 rebuildAllCopperRegions", app_js)

    def test_studio_web_dist_contains_mirror_and_onion_features(self) -> None:
        dist_dir = find_studio_dist_dir()
        self.assertIsNotNone(dist_dir)
        assert dist_dir is not None
        js_bundle = "\n".join(p.read_text(encoding="utf-8", errors="ignore") for p in (dist_dir / "assets").glob("*.js"))
        self.assertIn("BOTTOM VIEW (MIRRORED)", js_bundle)
        self.assertIn("onion-arrow", js_bundle)
        self.assertIn("/api/studio/smt-cost", js_bundle)
        self.assertIn("/api/studio/assembly-export", js_bundle)
        self.assertIn("/api/live/sync/navigate", js_bundle)


if __name__ == "__main__":
    unittest.main()
