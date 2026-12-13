"""Studio Phase 2 tests: Live Canvas link mailbox + bridge adoption.

Offline only (no real EDA session): a real ``BridgeBackend`` +
``create_server`` on an ephemeral port, plus direct ``LiveLinkStore``
and launcher-helper checks with monkeypatched lifecycle probes.
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish import __version__  # noqa: E402
from layout_polish.server.app import BridgeBackend, create_server  # noqa: E402
from layout_polish.server.lifecycle import TOKEN_HEADER  # noqa: E402
from layout_polish.server.live_link import CLAIM_TIMEOUT_S, LiveLinkStore  # noqa: E402
from layout_polish.studio import launcher as launcher_mod  # noqa: E402
from layout_polish.studio.launcher import _adopt_existing_bridge, launch_studio  # noqa: E402
from tests._test_helpers import slow_test  # noqa: E402
from tests.test_live_canvas import _http_request, _pack_eprj3_to_epro2_b64  # noqa: E402

SAMPLES_DIR = ROOT / "samples"


def _hex32() -> str:
    return uuid.uuid4().hex


class _LiveLinkHttpBase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.td_path = Path(self._td.name)
        self.snap_dir = self.td_path / "live_snapshots"
        self.backend = BridgeBackend(
            samples_dirs=[SAMPLES_DIR],
            env_path=self.td_path / ".env",
            report_dir=self.td_path / "reports",
            live_snapshot_dir=self.snap_dir,
        )
        self.httpd = create_server(
            "127.0.0.1", 0, backend=self.backend, state_dir=self.td_path / "bridge_state"
        )
        self.token = self.httpd.session_token
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        # One real snapshot to push / submit against.
        epro2_b64 = _pack_eprj3_to_epro2_b64(SAMPLES_DIR / "usb_hub_board")
        code, _, raw = _http_request(
            self.base_url,
            "/api/live/snapshot",
            method="POST",
            payload={"mode": "epro2", "project_name": "link_test", "epro2_base64": epro2_b64},
            headers=self._auth(),
        )
        self.assertEqual(code, 200, raw.decode("utf-8", errors="replace"))
        self.snap = json.loads(raw)
        self.pcb_uuid = self.snap["active_pcb_uuid"]

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self._td.cleanup()

    def _auth(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        hdrs = {TOKEN_HEADER: self.token}
        if extra:
            hdrs.update(extra)
        return hdrs

    def _req(self, path: str, method: str = "GET", payload=None, headers=None):
        code, _, raw = _http_request(
            self.base_url, path, method=method, payload=payload, headers=headers
        )
        try:
            body = json.loads(raw)
        except ValueError:
            body = {"_raw": raw.decode("utf-8", errors="replace")}
        return code, body

    def _canvas_ops(self, batch_id: str | None = None) -> dict:
        # Simulate the preview stamp (P0-6): register the batch server-side
        # and attach the execution token issued for it.
        from layout_polish.execution_token import issue_token
        from layout_polish.optimizers.canvas_ops import canvas_ops_payload_hash
        ops = {
            "command": "silkscreen",
            "schema_version": "live-canvas-ops-v1",
            "batch_id": batch_id or _hex32(),
            "pcb_uuid": self.pcb_uuid,
            "total_ops": 1,
            "modify_attributes": [],
            "create_strings": [],
            "create_lines": [],
            "modify_lines": [],
            "create_vias": [],
        }
        ops["payload_hash"] = canvas_ops_payload_hash(ops)
        self.backend.live_state_store.register_batch(
            ops["batch_id"], self.pcb_uuid, ops["payload_hash"],
            snapshot_id=self.snap["snapshot_id"])
        ops["execution_token"] = issue_token({
            "kind": "live-link-apply", "pcb_uuid": self.pcb_uuid,
            "batch_id": ops["batch_id"], "ops_hash": ops["payload_hash"],
            "snapshot_id": self.snap["snapshot_id"],
        })
        return ops

    def _apply_payload(self, request_id: str | None = None, **overrides) -> dict:
        payload = {
            "request_id": _hex32() if request_id is None else request_id,
            "kind": "apply",
            "pcb_uuid": self.pcb_uuid,
            "snapshot_id": self.snap["snapshot_id"],
            "canvas_ops": self._canvas_ops(),
            "command": "silkscreen",
        }
        payload.update(overrides)
        return payload


@slow_test
class TestLiveLinkPush(_LiveLinkHttpBase):
    def test_push_ok_list_and_repush_dedupes(self) -> None:
        code, body = self._req(
            "/api/live/link/push",
            method="POST",
            payload={
                "snapshot_id": self.snap["snapshot_id"],
                "pcb_uuid": self.pcb_uuid,
            },
            headers=self._auth(),
        )
        self.assertEqual(code, 200, body)
        push = body["push"]
        self.assertEqual(push["push_id"], self.snap["snapshot_id"])
        self.assertEqual(push["snapshot_id"], self.snap["snapshot_id"])
        self.assertEqual(push["project_ref"], f"live:{self.snap['snapshot_id']}")
        self.assertEqual(push["pcb_uuid"], self.pcb_uuid)
        self.assertEqual(push["project_name"], self.snap["project_name"])
        self.assertEqual(push["pcb_title"], self.snap["active_pcb_title"])
        self.assertIn("pushed_at", push)

        code, body = self._req("/api/live/link/pushes", headers=self._auth())
        self.assertEqual(code, 200)
        self.assertEqual(len(body["pushes"]), 1)
        self.assertEqual(body["pushes"][0]["snapshot_id"], self.snap["snapshot_id"])

        # Re-push dedupes: still exactly one push for the snapshot.
        code, body = self._req(
            "/api/live/link/push",
            method="POST",
            payload={
                "snapshot_id": self.snap["snapshot_id"],
                "pcb_uuid": self.pcb_uuid,
            },
            headers=self._auth(),
        )
        self.assertEqual(code, 200, body)
        code, body = self._req("/api/live/link/pushes", headers=self._auth())
        self.assertEqual(len(body["pushes"]), 1)

    def test_push_unknown_snapshot_rejected(self) -> None:
        code, body = self._req(
            "/api/live/link/push",
            method="POST",
            payload={"snapshot_id": "live_20260101_000000_deadbeef", "pcb_uuid": self.pcb_uuid},
            headers=self._auth(),
        )
        self.assertEqual(code, 400)
        self.assertIn("不存在", body["error"])

    def test_push_pcb_mismatch_rejected(self) -> None:
        code, body = self._req(
            "/api/live/link/push",
            method="POST",
            payload={
                "snapshot_id": self.snap["snapshot_id"],
                "pcb_uuid": "00000000000000000000000000000000",
            },
            headers=self._auth(),
        )
        self.assertEqual(code, 400)
        self.assertIn("不匹配", body["error"])


@slow_test
class TestLiveLinkSubmit(_LiveLinkHttpBase):
    def test_submit_apply_and_locate_ok(self) -> None:
        code, body = self._req(
            "/api/live/link/apply",
            method="POST",
            payload=self._apply_payload(),
            headers=self._auth(),
        )
        self.assertEqual(code, 200, body)
        self.assertEqual(body["request"]["kind"], "apply")
        self.assertEqual(body["request"]["status"], "queued")

        code, body = self._req(
            "/api/live/link/apply",
            method="POST",
            payload={
                "request_id": _hex32(),
                "kind": "locate",
                "pcb_uuid": self.pcb_uuid,
                "snapshot_id": self.snap["snapshot_id"],
                "x": 123.5,
                "y": -45.0,
            },
            headers=self._auth(),
        )
        self.assertEqual(code, 200, body)
        self.assertEqual(body["request"]["kind"], "locate")
        self.assertEqual(body["request"]["x"], 123.5)

    def test_submit_bad_request_id_rejected(self) -> None:
        for bad in ("", "not-a-hex-id", "ABCDEF" * 5 + "12", _hex32()[:-1]):
            code, body = self._req(
                "/api/live/link/apply",
                method="POST",
                payload=self._apply_payload(request_id=bad),
                headers=self._auth(),
            )
            self.assertEqual(code, 400, bad)
            self.assertIn("request_id", body["error"])

    def test_submit_create_vias_rejected_lc01(self) -> None:
        ops = self._canvas_ops()
        ops["create_vias"] = [{"via_id": "v1", "x": 100.0, "y": 100.0}]
        code, body = self._req(
            "/api/live/link/apply",
            method="POST",
            payload=self._apply_payload(canvas_ops=ops),
            headers=self._auth(),
        )
        self.assertEqual(code, 400)
        self.assertIn("create_vias", body["error"])
        # The rejected request was never queued.
        code, body = self._req(
            f"/api/live/link/requests?pcb_uuid={self.pcb_uuid}", headers=self._auth()
        )
        self.assertEqual(body["requests"], [])

    def test_submit_frozen_board_rejected(self) -> None:
        self.backend.live_state_store.freeze(self.pcb_uuid, _hex32(), "test freeze")
        code, body = self._req(
            "/api/live/link/apply",
            method="POST",
            payload=self._apply_payload(),
            headers=self._auth(),
        )
        self.assertEqual(code, 400)
        self.assertIn("STATE_UNKNOWN", body["error"])
        self.assertIn("冻结", body["error"])

    def test_submit_locate_missing_coords_rejected(self) -> None:
        for payload in (
            {"request_id": _hex32(), "kind": "locate", "pcb_uuid": self.pcb_uuid, "y": 1.0},
            {"request_id": _hex32(), "kind": "locate", "pcb_uuid": self.pcb_uuid, "x": 1.0},
            {"request_id": _hex32(), "kind": "locate", "pcb_uuid": self.pcb_uuid, "x": "a", "y": 1.0},
        ):
            code, body = self._req(
                "/api/live/link/apply", method="POST", payload=payload, headers=self._auth()
            )
            self.assertEqual(code, 400, payload)

    def test_submit_idempotent_resubmit_returns_stored(self) -> None:
        rid = _hex32()
        first_ops = self._canvas_ops()
        code, body = self._req(
            "/api/live/link/apply",
            method="POST",
            payload=self._apply_payload(request_id=rid, canvas_ops=first_ops),
            headers=self._auth(),
        )
        self.assertEqual(code, 200, body)
        # Re-submit the same id with different ops: stored request unchanged.
        code, body = self._req(
            "/api/live/link/apply",
            method="POST",
            payload=self._apply_payload(request_id=rid, canvas_ops=self._canvas_ops()),
            headers=self._auth(),
        )
        self.assertEqual(code, 200, body)
        self.assertEqual(body["request"]["canvas_ops"]["batch_id"], first_ops["batch_id"])
        self.assertEqual(body["request"]["status"], "queued")
        code, body = self._req(
            f"/api/live/link/requests?pcb_uuid={self.pcb_uuid}", headers=self._auth()
        )
        self.assertEqual(len(body["requests"]), 1)

    def test_submit_max_32_non_done_per_pcb(self) -> None:
        for _ in range(32):
            code, body = self._req(
                "/api/live/link/apply",
                method="POST",
                payload=self._apply_payload(),
                headers=self._auth(),
            )
            self.assertEqual(code, 200, body)
        code, body = self._req(
            "/api/live/link/apply",
            method="POST",
            payload=self._apply_payload(),
            headers=self._auth(),
        )
        self.assertEqual(code, 400)
        self.assertIn("上限", body["error"])

    def test_poll_requires_pcb_uuid(self) -> None:
        code, body = self._req("/api/live/link/requests", headers=self._auth())
        self.assertEqual(code, 400)


@slow_test
class TestLiveLinkPollAndResult(_LiveLinkHttpBase):
    def _submit(self) -> str:
        rid = _hex32()
        code, body = self._req(
            "/api/live/link/apply",
            method="POST",
            payload=self._apply_payload(request_id=rid),
            headers=self._auth(),
        )
        self.assertEqual(code, 200, body)
        return rid

    def test_poll_claim_flow_and_stale_requeue(self) -> None:
        rid = self._submit()
        code, body = self._req(
            f"/api/live/link/requests?pcb_uuid={self.pcb_uuid}", headers=self._auth()
        )
        self.assertEqual(code, 200)
        self.assertEqual([r["request_id"] for r in body["requests"]], [rid])
        self.assertEqual(body["requests"][0]["status"], "delivered")
        # A second poll claims nothing: already delivered, not yet stale.
        code, body = self._req(
            f"/api/live/link/requests?pcb_uuid={self.pcb_uuid}", headers=self._auth()
        )
        self.assertEqual(body["requests"], [])
        # Patch delivered_at into the past (no sleeping): the stale
        # delivered request is re-queued on the next poll.
        self.assertGreater(CLAIM_TIMEOUT_S, 0)
        store = self.backend.live_link
        store._state["requests"][rid]["delivered_at"] = time.time() - CLAIM_TIMEOUT_S - 1
        code, body = self._req(
            f"/api/live/link/requests?pcb_uuid={self.pcb_uuid}", headers=self._auth()
        )
        self.assertEqual([r["request_id"] for r in body["requests"]], [rid])

    def test_result_flow_batch_recorded_and_unknown_freezes(self) -> None:
        rid1 = self._submit()
        batch1 = _hex32()
        code, body = self._req(
            "/api/live/link/result",
            method="POST",
            payload={
                "request_id": rid1,
                "result": {"ok": True, "state": "APPLIED_VERIFIED", "batch_id": batch1},
            },
            headers=self._auth(),
        )
        self.assertEqual(code, 200, body)
        self.assertEqual(body["result"]["state"], "APPLIED_VERIFIED")
        # Result visible via GET, and the batch is in the server registry.
        code, body = self._req(
            f"/api/live/link/result?request_id={rid1}", headers=self._auth()
        )
        self.assertEqual(code, 200)
        self.assertEqual(body["status"], "done")
        self.assertEqual(body["result"]["batch_id"], batch1)
        code, body = self._req(
            f"/api/live/batch?batch_id={batch1}", headers=self._auth()
        )
        self.assertEqual(code, 200)
        self.assertEqual(body["batch"]["state"], "APPLIED_VERIFIED")
        # Idempotent re-record: same stored result, no error.
        code, body = self._req(
            "/api/live/link/result",
            method="POST",
            payload={
                "request_id": rid1,
                "result": {"ok": False, "state": "STATE_UNKNOWN", "batch_id": batch1},
            },
            headers=self._auth(),
        )
        self.assertEqual(code, 200, body)
        self.assertEqual(body["result"]["state"], "APPLIED_VERIFIED")

        # A STATE_UNKNOWN result freezes the board (visible via /api/live/state).
        rid2 = self._submit()
        batch2 = _hex32()
        code, body = self._req(
            "/api/live/link/result",
            method="POST",
            payload={
                "request_id": rid2,
                "result": {
                    "ok": False,
                    "state": "STATE_UNKNOWN",
                    "batch_id": batch2,
                    "error": "canvas apply lost",
                },
            },
            headers=self._auth(),
        )
        self.assertEqual(code, 200, body)
        code, body = self._req(
            f"/api/live/batch?batch_id={batch2}", headers=self._auth()
        )
        self.assertEqual(body["batch"]["state"], "STATE_UNKNOWN")
        code, body = self._req(
            f"/api/live/state?pcb_uuid={self.pcb_uuid}", headers=self._auth()
        )
        self.assertEqual(code, 200)
        self.assertIsNotNone(body["frozen"])
        self.assertEqual(body["frozen"]["batch_id"], batch2)
        # A frozen board now refuses new submits.
        code, body = self._req(
            "/api/live/link/apply",
            method="POST",
            payload=self._apply_payload(),
            headers=self._auth(),
        )
        self.assertEqual(code, 400)

    def test_result_unknown_request_and_bad_result_rejected(self) -> None:
        code, body = self._req(
            "/api/live/link/result",
            method="POST",
            payload={"request_id": _hex32(), "result": {"ok": True, "state": "APPLIED_VERIFIED"}},
            headers=self._auth(),
        )
        self.assertEqual(code, 400)
        self.assertIn("不存在", body["error"])
        rid = self._submit()
        for bad_result in ({"state": "APPLIED_VERIFIED"}, {"ok": True}, {"ok": "yes", "state": "APPLIED_VERIFIED"}):
            code, body = self._req(
                "/api/live/link/result",
                method="POST",
                payload={"request_id": rid, "result": bad_result},
                headers=self._auth(),
            )
            self.assertEqual(code, 400, bad_result)


@slow_test
class TestLiveLinkAuth(_LiveLinkHttpBase):
    def test_missing_token_401(self) -> None:
        for method, path, payload in (
            ("GET", "/api/live/link/pushes", None),
            ("GET", f"/api/live/link/requests?pcb_uuid={self.pcb_uuid}", None),
            ("GET", f"/api/live/link/result?request_id={_hex32()}", None),
            ("POST", "/api/live/link/push", {"snapshot_id": "x", "pcb_uuid": "y"}),
            ("POST", "/api/live/link/apply", self._apply_payload()),
            ("POST", "/api/live/link/result", {"request_id": _hex32()}),
        ):
            code, _body = self._req(path, method=method, payload=payload, headers={})
            self.assertEqual(code, 401, f"{method} {path}")
            code, _body = self._req(
                path, method=method, payload=payload, headers={TOKEN_HEADER: "wrong"}
            )
            self.assertEqual(code, 401, f"{method} {path} bad token")


class TestLiveLinkStoreDirect(unittest.TestCase):
    def test_push_cap_evicts_oldest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = LiveLinkStore(base_dir=Path(td))
            for i in range(21):
                store.register_push(f"snap-{i:02d}", f"pcb-{i:02d}", "proj", "PCB")
            pushes = store.list_pushes()
            self.assertEqual(len(pushes), 20)
            ids = {p["snapshot_id"] for p in pushes}
            self.assertNotIn("snap-00", ids)
            self.assertIn("snap-20", ids)
            # Persistence: a fresh store over the same dir sees the same pushes.
            store2 = LiveLinkStore(base_dir=Path(td))
            self.assertEqual(len(store2.list_pushes()), 20)

    def test_request_cap_evicts_oldest_done_never_delivered(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = LiveLinkStore(base_dir=Path(td))
            # One delivered request that must survive the cap eviction.
            keep = store.submit_request(_hex32(), "apply", "pcb-keep")
            store.poll_requests("pcb-keep")
            self.assertEqual(store.get_request(keep["request_id"])["status"], "delivered")
            first_done = None
            for i in range(128):
                rec = store.submit_request(_hex32(), "apply", "pcb-x")
                if i == 0:
                    first_done = rec["request_id"]
                store.record_result(rec["request_id"], {"ok": True, "state": "APPLIED_VERIFIED"})
            # keep (delivered) + 128 done = 129 > cap 128, so the oldest
            # done was already evicted during the loop; the delivered
            # request awaiting its result survived.
            self.assertEqual(len(store._state["request_order"]), 128)
            self.assertIsNone(store.get_request(first_done))
            self.assertIsNotNone(store.get_request(keep["request_id"]))
            store.submit_request(_hex32(), "apply", "pcb-x")
            self.assertEqual(len(store._state["request_order"]), 128)
            self.assertIsNotNone(store.get_request(keep["request_id"]))

    def test_corrupt_file_backed_up_and_rebuilt_empty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            (base / "live_link.json").write_text("{not json", encoding="utf-8")
            store = LiveLinkStore(base_dir=base)
            self.assertEqual(store.list_pushes(), [])
            self.assertTrue(list(base.glob("live_link.json.corrupt-*")))

    def test_accessors_return_deep_copies(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = LiveLinkStore(base_dir=Path(td))
            rec = store.submit_request(
                _hex32(), "apply", "pcb-1", canvas_ops={"batch_id": _hex32(), "create_vias": []}
            )
            rec["canvas_ops"]["batch_id"] = "mutated"
            stored = store.get_request(rec["request_id"])
            self.assertNotEqual(stored["canvas_ops"]["batch_id"], "mutated")


class TestLauncherAdoption(unittest.TestCase):
    def setUp(self) -> None:
        self._patches = []

    def tearDown(self) -> None:
        # Stop in reverse order: several tests patch the same target
        # multiple times, and mock.patch restores the value that was
        # current when each patch started — stopping in start order
        # would leave an earlier MagicMock behind in the module globals
        # (it leaked into later suites and made launch_studio "adopt"
        # a bare socket as a healthy bridge).
        for p in reversed(self._patches):
            p.stop()

    def _patch(self, target, **kwargs):
        p = mock.patch(target, **kwargs)
        self._patches.append(p)
        return p.start()

    def _healthy(self, port=8765):
        return {
            "ok": True,
            "running": True,
            "url": f"http://127.0.0.1:{port}",
            "version": __version__,
            "pid": 4242,
            "live_canvas_supported": True,
        }

    def test_adopt_helper_healthy_bridge(self) -> None:
        self._patch(
            "layout_polish.studio.launcher.bridge_status", return_value=self._healthy()
        )
        self._patch(
            "layout_polish.studio.launcher.read_bridge_token", return_value="tok-abc"
        )
        got = _adopt_existing_bridge("127.0.0.1", 8765)
        self.assertIsNotNone(got)
        assert got is not None
        self.assertEqual(got["port"], 8765)
        self.assertEqual(got["token"], "tok-abc")
        self.assertEqual(got["version"], __version__)

    def test_adopt_helper_rejects_stale_no_token_and_not_running(self) -> None:
        stale = dict(self._healthy(), version="0.8.0", live_canvas_supported=False)
        self._patch("layout_polish.studio.launcher.bridge_status", return_value=stale)
        self._patch(
            "layout_polish.studio.launcher.read_bridge_token", return_value="tok-abc"
        )
        self.assertIsNone(_adopt_existing_bridge("127.0.0.1", 8765))

        stale_same_ver = dict(
            self._healthy(),
            bridge_api_revision=0,
            capabilities=[],
        )
        self._patch("layout_polish.studio.launcher.bridge_status", return_value=stale_same_ver)
        self.assertIsNone(_adopt_existing_bridge("127.0.0.1", 8765))

        self._patch("layout_polish.studio.launcher.bridge_status", return_value=self._healthy())
        self._patch("layout_polish.studio.launcher.read_bridge_token", return_value=None)
        self.assertIsNone(_adopt_existing_bridge("127.0.0.1", 8765))

        self._patch(
            "layout_polish.studio.launcher.bridge_status",
            return_value={"ok": True, "running": False, "version": None, "pid": None},
        )
        self.assertIsNone(_adopt_existing_bridge("127.0.0.1", 8765))
        self.assertIsNone(_adopt_existing_bridge("127.0.0.1", 0))

    def test_adopt_helper_honours_lifecycle_module_patch(self) -> None:
        # Patching where the function is defined (lifecycle) must also work.
        self._patch(
            "layout_polish.server.lifecycle.bridge_status", return_value=self._healthy()
        )
        self._patch(
            "layout_polish.server.lifecycle.read_bridge_token", return_value="tok-lc"
        )
        got = _adopt_existing_bridge("127.0.0.1", 8765)
        self.assertIsNotNone(got)
        assert got is not None
        self.assertEqual(got["token"], "tok-lc")

    def _patch_window(self) -> None:
        self._patch("layout_polish.studio.launcher._bridge_watch_thread")
        self._patch("layout_polish.studio.launcher._wait_for_browser_session")
        self._patch(
            "layout_polish.studio.launcher._open_standalone_browser_window",
            return_value=None,
        )

    def test_launch_studio_adopts_existing_bridge(self) -> None:
        self._patch_window()
        self._patch(
            "layout_polish.studio.launcher.bridge_status", return_value=self._healthy()
        )
        self._patch(
            "layout_polish.studio.launcher.read_bridge_token", return_value="tok-abc"
        )
        with mock.patch(
            "layout_polish.server.app.create_server",
            side_effect=AssertionError("must not create a second bridge"),
        ):
            res = launch_studio(
                host="127.0.0.1",
                port=8765,
                use_browser=True,
                dev_url="http://127.0.0.1:5173",
            )
        self.assertTrue(res["ok"])
        self.assertTrue(res["adopted"])
        self.assertEqual(res["port"], 8765)
        self.assertIn("8765", res["url"])
        self.assertIn("tok-abc", res["url"])

    def test_launch_studio_old_version_delegates_to_restart(self) -> None:
        self._patch_window()
        stale = dict(self._healthy(), version="0.8.0", live_canvas_supported=False)
        self._patch("layout_polish.studio.launcher.bridge_status", return_value=stale)
        self._patch(
            "layout_polish.studio.launcher.read_bridge_token", return_value="tok-new"
        )
        mock_start = self._patch(
            "layout_polish.studio.launcher.start_bridge_background",
            return_value={
                "ok": True,
                "running": True,
                "url": "http://127.0.0.1:8765",
                "version": __version__,
                "restarted_from_version": "0.8.0",
            },
        )
        with mock.patch(
            "layout_polish.server.app.create_server",
            side_effect=AssertionError("must not create a second bridge"),
        ):
            res = launch_studio(
                host="127.0.0.1",
                port=8765,
                use_browser=True,
                dev_url="http://127.0.0.1:5173",
            )
        mock_start.assert_called_once()
        self.assertTrue(res["ok"])
        self.assertTrue(res["adopted"])
        self.assertEqual(res["port"], 8765)
        self.assertIn("tok-new", res["url"])

    def test_launch_studio_failed_restart_raises(self) -> None:
        stale = dict(self._healthy(), version="0.8.0", live_canvas_supported=False)
        self._patch("layout_polish.studio.launcher.bridge_status", return_value=stale)
        self._patch(
            "layout_polish.studio.launcher.start_bridge_background",
            return_value={"ok": False, "running": True, "error": "cannot stop old bridge"},
        )
        with self.assertRaises(RuntimeError):
            launch_studio(
                host="127.0.0.1",
                port=8765,
                use_browser=True,
                dev_url="http://127.0.0.1:5173",
            )

    def test_launch_studio_no_port_creates_fresh_bridge(self) -> None:
        self._patch_window()
        self._patch(
            "layout_polish.studio.launcher.bridge_status",
            return_value={"ok": True, "running": False, "version": None, "pid": None},
        )
        res = launch_studio(
            host="127.0.0.1",
            port=0,
            use_browser=True,
            dev_url="http://127.0.0.1:5173",
        )
        self.assertTrue(res["ok"])
        self.assertFalse(res["adopted"])
        self.assertNotEqual(res["port"], 0)


if __name__ == "__main__":
    unittest.main()
