"""Tests for Live Sync (read-only queue) + mailbox-delegated writes.

Security contract under test: the sync queue carries ONLY navigate /
capture_snapshot.  ``apply_canvas_ops`` is refused by the manager and
by the HTTP layer; a canvas write succeeds only through the mailbox
path (preview-registered batch + payload hash + execution token).
Live-EDA behaviour itself is pending-live (no GUI in this env).
"""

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


def _http_request(base_url, path, *, method="GET", payload=None, raw_bytes=None, headers=None):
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
    return {
        "mode": "document_source",
        "project_name": project_dir.name,
        "pcb_name": f"{epcb.stem}{title_suffix}",
        "active_pcb_uuid": "uuid_live_stm32",
        "document_source": epcb.read_text(encoding="utf-8"),
        "client_version": "0.9.0",
        "capabilities": {
            "rebuildAllCopperRegions": False,
            "navigateToCoordinates": True,
            "beginCommandGroup": True,
        },
    }


class TestLiveSyncManager(unittest.TestCase):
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
        cmds = poll_holder["res"]["commands"]
        self.assertEqual(len(cmds), 1)
        self.assertEqual(cmds[0]["command_id"], cmd.command_id)
        self.assertEqual(cmds[0]["status"], "dispatched")
        mgr.submit_result(command_id=cmd.command_id, ok=True, result={"navigated": True})
        done = mgr.get_command(cmd.command_id)
        self.assertIsNotNone(done)
        assert done is not None
        self.assertEqual(done.status, "succeeded")

    def test_write_commands_refused_by_manager(self) -> None:
        mgr = LiveSyncManager()
        mgr.register_session({"session_id": "tab-1"})
        for kind in ("apply_canvas_ops", "apply", "write", "modify"):
            with self.assertRaises(ValueError) as cm:
                mgr.enqueue_command(kind=kind, payload={"canvas_ops": {}}, session_id="tab-1")
            self.assertIn("WRITE_COMMAND_REFUSED", str(cm.exception))
        with self.assertRaises(ValueError):
            mgr.enqueue_command(kind="explode", payload={}, session_id="tab-1")
        status = mgr.get_status()
        self.assertEqual(status["allowed_command_kinds"], ["capture_snapshot", "navigate"])
        self.assertEqual(status["pending_commands"], 0)


class TestStudioLiveSyncHttp(unittest.TestCase):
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

    def _push(self) -> dict:
        snap_payload = _sample_live_snapshot_payload(SAMPLES_DIR / "stm32f405_board")
        st, _, body = _http_request(
            self.base_url, "/api/live/sync/push", method="POST",
            payload={
                "session_id": "uuid_live_stm32",
                "client_version": "0.9.0",
                "capabilities": snap_payload["capabilities"],
                "snapshot": snap_payload,
            },
            headers=self.hdrs,
        )
        self.assertEqual(st, 200, body[:400])
        return json.loads(body.decode("utf-8"))

    def test_auth_origin_and_size_guards(self) -> None:
        st, _, _ = _http_request(self.base_url, "/api/live/sync/status")
        self.assertEqual(st, 401)
        st, _, _ = _http_request(
            self.base_url, "/api/live/sync/poll", method="POST",
            payload={"session_id": "s1"}, headers={TOKEN_HEADER: "wrong"},
        )
        self.assertEqual(st, 401)
        st, _, _ = _http_request(
            self.base_url, "/api/live/sync/status",
            headers={TOKEN_HEADER: self.token, "Origin": "null"},
        )
        self.assertEqual(st, 403)
        st, _, _ = _http_request(
            self.base_url, "/api/live/sync/navigate", method="POST",
            payload={"x": 10, "y": 20},
            headers={TOKEN_HEADER: self.token, "Origin": "null"},
        )
        self.assertEqual(st, 403)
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
                "/api/live/sync/push", method="POST", raw_bytes=oversized,
                headers={TOKEN_HEADER: tiny_srv.session_token,
                         "Content-Type": "application/json"},
            )
            self.assertEqual(st, 413)
        finally:
            tiny_srv.shutdown()
            tiny_srv.server_close()
            tiny_backend.cleanup()

    def test_push_status_navigate_and_capture(self) -> None:
        push_res = self._push()
        proj_ref = push_res["project_id"]
        self.assertTrue(proj_ref.startswith("live:"))

        st, _, body = _http_request(self.base_url, "/api/live/sync/status", headers=self.hdrs)
        self.assertEqual(st, 200)
        sync_st = json.loads(body.decode("utf-8"))
        self.assertTrue(sync_st["connected"])
        self.assertEqual(sync_st["active_session"]["project_id"], proj_ref)
        self.assertFalse(sync_st["active_session"]["capabilities"]["rebuildAllCopperRegions"])
        self.assertIn("mailbox", sync_st["write_policy"])

        st, _, body = _http_request(
            self.base_url, f"/api/studio/geometry?project={proj_ref}", headers=self.hdrs)
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(body.decode("utf-8"))["ok"])

        # navigate (read-only) round trip
        st, _, body = _http_request(
            self.base_url, "/api/live/sync/navigate", method="POST",
            payload={"x": 450.0, "y": 320.0, "designator": "R6",
                     "session_id": "uuid_live_stm32"},
            headers=self.hdrs,
        )
        self.assertEqual(st, 200)
        nav_cmd_id = json.loads(body.decode("utf-8"))["command"]["command_id"]
        st, _, body = _http_request(
            self.base_url, "/api/live/sync/poll", method="POST",
            payload={"session_id": "uuid_live_stm32", "wait_ms": 0}, headers=self.hdrs,
        )
        polled = json.loads(body.decode("utf-8"))["commands"]
        self.assertEqual([c["kind"] for c in polled], ["navigate"])
        self.assertEqual(polled[0]["command_id"], nav_cmd_id)
        st, _, _ = _http_request(
            self.base_url, "/api/live/sync/result", method="POST",
            payload={"command_id": nav_cmd_id, "session_id": "uuid_live_stm32",
                    "ok": True, "result": {"dataX": 450.0}},
            headers=self.hdrs,
        )
        self.assertEqual(st, 200)

        # capture_snapshot (read-only) with after-snapshot ingestion
        st, _, body = _http_request(
            self.base_url, "/api/live/sync/request-capture", method="POST",
            payload={"session_id": "uuid_live_stm32"}, headers=self.hdrs,
        )
        self.assertEqual(st, 200)
        cap_cmd_id = json.loads(body.decode("utf-8"))["command"]["command_id"]
        st, _, body = _http_request(
            self.base_url, "/api/live/sync/poll", method="POST",
            payload={"session_id": "uuid_live_stm32", "wait_ms": 0}, headers=self.hdrs,
        )
        polled = json.loads(body.decode("utf-8"))["commands"]
        self.assertEqual([c["kind"] for c in polled], ["capture_snapshot"])
        after_payload = _sample_live_snapshot_payload(
            SAMPLES_DIR / "stm32f405_board", title_suffix="_after")
        st, _, body = _http_request(
            self.base_url, "/api/live/sync/result", method="POST",
            payload={"command_id": cap_cmd_id, "session_id": "uuid_live_stm32",
                     "ok": True, "result": {"captured": True},
                     "snapshot_payload": after_payload},
            headers=self.hdrs,
        )
        self.assertEqual(st, 200)
        done_cmd = json.loads(body.decode("utf-8"))["command"]
        self.assertEqual(done_cmd["status"], "succeeded")
        self.assertTrue(done_cmd["result"]["after_project_ref"].startswith("live:"))

    def test_apply_refused_without_token_and_delegates_with_token(self) -> None:
        push_res = self._push()
        snap = push_res["snapshot"]
        snapshot_id = snap["snapshot_id"]
        pcb_uuid = snap["active_pcb_uuid"]

        # Branch behaviour (bare command, preview-then-apply, no token): refused.
        st, _, body = _http_request(
            self.base_url, "/api/live/sync/apply", method="POST",
            payload={"project": push_res["project_id"], "command": "silkscreen",
                     "options": {}, "session_id": "uuid_live_stm32"},
            headers=self.hdrs,
        )
        self.assertEqual(st, 400)
        self.assertIn("WRITE_COMMAND_REFUSED", body.decode("utf-8"))

        def make_ops(*, register: bool, token: bool) -> dict:
            from layout_polish.execution_token import issue_token
            from layout_polish.optimizers.canvas_ops import canvas_ops_payload_hash
            ops = {
                "command": "silkscreen",
                "schema_version": "live-canvas-ops-v1",
                "batch_id": "ab" * 16,
                "pcb_uuid": pcb_uuid,
                "snapshot_id": snapshot_id,
                "total_ops": 1,
                "modify_attributes": [],
                "create_strings": [],
                "create_lines": [],
                "modify_lines": [],
                "create_vias": [],
            }
            ops["payload_hash"] = canvas_ops_payload_hash(ops)
            if register:
                self.backend.live_state_store.register_batch(
                    ops["batch_id"], pcb_uuid, ops["payload_hash"],
                    snapshot_id=snapshot_id)
            if token:
                ops["execution_token"] = issue_token({
                    "kind": "live-link-apply", "pcb_uuid": pcb_uuid,
                    "batch_id": ops["batch_id"], "ops_hash": ops["payload_hash"],
                    "snapshot_id": snapshot_id,
                })
            return ops

        # Unregistered batch (not preview-issued): mailbox refuses.
        st, _, body = _http_request(
            self.base_url, "/api/live/sync/apply", method="POST",
            payload={"request_id": "cd" * 16, "pcb_uuid": pcb_uuid,
                     "snapshot_id": snapshot_id,
                     "canvas_ops": make_ops(register=False, token=True)},
            headers=self.hdrs,
        )
        self.assertEqual(st, 400)
        self.assertIn("AUTHORIZATION_STALE", body.decode("utf-8"))

        # Registered batch but no execution token: mailbox refuses.
        st, _, body = _http_request(
            self.base_url, "/api/live/sync/apply", method="POST",
            payload={"request_id": "cd" * 16, "pcb_uuid": pcb_uuid,
                     "snapshot_id": snapshot_id,
                     "canvas_ops": make_ops(register=True, token=False)},
            headers=self.hdrs,
        )
        self.assertEqual(st, 400)

        # Registered batch + valid token: queued in the MAILBOX only.
        st, _, body = _http_request(
            self.base_url, "/api/live/sync/apply", method="POST",
            payload={"request_id": "cd" * 16, "pcb_uuid": pcb_uuid,
                     "snapshot_id": snapshot_id,
                     "canvas_ops": make_ops(register=True, token=True)},
            headers=self.hdrs,
        )
        self.assertEqual(st, 200, body[:400])
        res = json.loads(body.decode("utf-8"))
        self.assertTrue(res["ok"])
        self.assertEqual(res["write_path"], "mailbox+execution-token")
        self.assertEqual(res["request"]["kind"], "apply")
        self.assertEqual(res["request"]["status"], "queued")
        # The sync queue itself never carried the write.
        st, _, body = _http_request(
            self.base_url, "/api/live/sync/poll", method="POST",
            payload={"session_id": "uuid_live_stm32", "wait_ms": 0}, headers=self.hdrs,
        )
        self.assertEqual(json.loads(body.decode("utf-8"))["commands"], [])
        # Mailbox poll (plugin path) sees exactly the apply request.
        st, _, body = _http_request(
            self.base_url,
            f"/api/live/link/requests?pcb_uuid={pcb_uuid}", headers=self.hdrs,
        )
        reqs = json.loads(body.decode("utf-8"))["requests"]
        self.assertEqual([r["kind"] for r in reqs], ["apply"])


class TestExtensionAndStudioBuiltContracts(unittest.TestCase):
    def test_plugin_sync_poller_is_read_only_in_all_copies(self) -> None:
        manifest = json.loads(
            (ROOT / "extensions" / "layout-polish-eext" / "extension.json")
            .read_text(encoding="utf-8"))
        pcb_fns = {item["registerFn"] for menu in manifest["headerMenus"]["pcb"]
                   for item in menu["menuItems"]}
        self.assertIn("pushCurrentCanvasToStudio", pcb_fns)

        for rel in ("extensions/layout-polish-eext/dist/index.js",
                    "src/layout_polish/server/static/app.js",
                    "extensions/layout-polish-eext/iframe/index.html"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("/api/live/sync/poll", text, rel)
            self.assertIn("/api/live/sync/result", text, rel)
            self.assertIn("WRITE_COMMAND_REFUSED", text, rel)
            # No sync-apply execution path in any copy.
            self.assertNotIn("/api/live/sync/apply", text, rel)
            self.assertNotIn('kind === "apply_canvas_ops"', text, rel)

    def test_studio_web_dist_contains_t7_and_live_sync(self) -> None:
        dist_dir = find_studio_dist_dir()
        self.assertIsNotNone(dist_dir)
        assert dist_dir is not None
        js_bundle = "\n".join(
            p.read_text(encoding="utf-8", errors="ignore")
            for p in (dist_dir / "assets").glob("*.js"))
        self.assertIn("BOTTOM VIEW (MIRRORED)", js_bundle)
        self.assertIn("onion-arrow", js_bundle)
        self.assertIn("/api/studio/smt-cost", js_bundle)
        self.assertIn("/api/studio/assembly-export", js_bundle)
        self.assertIn("/api/live/sync/status", js_bundle)
        self.assertIn("/api/live/sync/request-capture", js_bundle)
        # Studio UI has no sync-apply write button/path.
        self.assertNotIn("/api/live/sync/apply", js_bundle)


if __name__ == "__main__":
    unittest.main()
