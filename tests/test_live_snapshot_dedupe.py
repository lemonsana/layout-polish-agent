"""Live snapshot dedupe + delete + active-PCB load tests.

Covers the 2026-12-10 user report: pushing the same board 6 times
created 6 identical snapshots (no loading feedback, no dedupe, no
delete), and loading any Lin Hai snapshot showed the USB small board
because the Studio loader always forced ``pcb_index=0``.

Offline only (no real EDA session): a real ``BridgeBackend`` +
``create_server`` on an ephemeral port, plus direct
``LiveSnapshotManager`` / ``LiveLinkStore`` checks.
"""

from __future__ import annotations

import json
import re
import shutil
import sys
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from unittest import mock  # noqa: F401  (kept for parity with sibling suites)

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.server.app import BridgeBackend, create_server  # noqa: E402
from layout_polish.server.lifecycle import TOKEN_HEADER  # noqa: E402
from layout_polish.server.live_link import LiveLinkStore  # noqa: E402
from layout_polish.server.live_snapshot import LiveSnapshotManager  # noqa: E402
from tests._test_helpers import slow_test  # noqa: E402
from tests.test_live_canvas import (  # noqa: E402
    _http_request,
    _pack_eprj3_to_epro2_b64,
    _split_epcb2_into_doc_and_footprints,
)

SAMPLES_DIR = ROOT / "samples"


def _hex32() -> str:
    return uuid.uuid4().hex


def _manager(tmp: Path) -> LiveSnapshotManager:
    return LiveSnapshotManager(base_dir=tmp / "live_snapshots")


def _upload_payload(project_dir: Path, project_name: str, **extra) -> dict:
    payload = {
        "mode": "epro2",
        "project_name": project_name,
        "epro2_base64": _pack_eprj3_to_epro2_b64(project_dir),
    }
    payload.update(extra)
    return payload


class TestSnapshotDedupeManager(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.td_path = Path(self._td.name)
        self.mgr = _manager(self.td_path)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_same_board_twice_same_snapshot_id(self) -> None:
        """The reported bug: 6 identical pushes must yield 1 snapshot."""
        payload = _upload_payload(SAMPLES_DIR / "usb_hub_board", "link_test")
        first = self.mgr.ingest_payload(dict(payload))
        self.assertFalse(first.already_exists)
        second = self.mgr.ingest_payload(dict(payload))
        self.assertTrue(second.already_exists)
        self.assertEqual(second.snapshot_id, first.snapshot_id)
        self.assertEqual(len(self.mgr.list_snapshots()), 1)
        # Only one snapshot directory survives on disk.
        dirs = [
            d for d in (self.td_path / "live_snapshots").iterdir()
            if d.is_dir() and d.name.startswith("live_")
        ]
        self.assertEqual(len(dirs), 1)

    def test_changed_content_new_snapshot(self) -> None:
        """Same board, genuinely different content -> a new snapshot
        (dedupe must never serve a stale board)."""
        first = self.mgr.ingest_payload(
            _upload_payload(SAMPLES_DIR / "usb_hub_board", "link_test")
        )
        changed = self.mgr.ingest_payload(
            {
                "mode": "epro2",
                "project_name": "link_test",
                "epro2_base64": _pack_eprj3_to_epro2_b64(
                    SAMPLES_DIR / "usb_hub_board",
                    extra_pcb_specs=[("deadbeef00001111", "SubBoard_2")],
                ),
            }
        )
        self.assertFalse(changed.already_exists)
        self.assertNotEqual(changed.snapshot_id, first.snapshot_id)
        self.assertEqual(len(self.mgr.list_snapshots()), 2)

    def test_different_board_new_snapshot(self) -> None:
        first = self.mgr.ingest_payload(
            _upload_payload(SAMPLES_DIR / "usb_hub_board", "link_test")
        )
        other = self.mgr.ingest_payload(
            _upload_payload(SAMPLES_DIR / "current_0_20ma_board", "other")
        )
        self.assertNotEqual(other.snapshot_id, first.snapshot_id)
        self.assertEqual(len(self.mgr.list_snapshots()), 2)

    def test_document_source_dedupe(self) -> None:
        doc_src, fps = _split_epcb2_into_doc_and_footprints(
            SAMPLES_DIR / "usb_hub_board" / "pcb" / "PCB1.epcb2"
        )
        payload = {
            "mode": "document_source",
            "document_source": doc_src,
            "footprint_sources": fps,
            "project_name": "doc_test",
            "pcb_name": "PCB1",
        }
        first = self.mgr.ingest_payload(dict(payload))
        second = self.mgr.ingest_payload(dict(payload))
        self.assertTrue(second.already_exists)
        self.assertEqual(second.snapshot_id, first.snapshot_id)
        self.assertEqual(len(self.mgr.list_snapshots()), 1)

    def test_pinned_snapshot_never_deduped(self) -> None:
        """A pinned snapshot is a pending op's before-baseline: a
        re-push must create a new snapshot instead of refreshing it."""
        payload = _upload_payload(SAMPLES_DIR / "usb_hub_board", "link_test")
        first = self.mgr.ingest_payload(dict(payload))
        self.assertTrue(self.mgr.pin_snapshot(first.snapshot_id))
        second = self.mgr.ingest_payload(dict(payload))
        self.assertFalse(second.already_exists)
        self.assertNotEqual(second.snapshot_id, first.snapshot_id)
        self.assertEqual(len(self.mgr.list_snapshots()), 2)

    def test_delete_snapshot_removes_dir_and_registry(self) -> None:
        snap = self.mgr.ingest_payload(
            _upload_payload(SAMPLES_DIR / "usb_hub_board", "link_test")
        )
        root = snap.root_dir
        self.assertTrue(root.is_dir())
        self.assertTrue(self.mgr.delete_snapshot(snap.snapshot_id))
        self.assertFalse(root.exists())
        self.assertEqual(self.mgr.list_snapshots(), [])
        self.assertFalse(self.mgr.delete_snapshot(snap.snapshot_id))
        self.assertFalse(self.mgr.delete_snapshot("not-a-snapshot-id"))


class TestLiveLinkVoidAndPush(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.td_path = Path(self._td.name)
        self.store = LiveLinkStore(base_dir=self.td_path / "live_link")

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_register_push_twice_already_exists(self) -> None:
        first = self.store.register_push("snap-01", "pcb-01", "proj", "PCB")
        self.assertFalse(first["already_exists"])
        second = self.store.register_push("snap-01", "pcb-01", "proj", "PCB")
        self.assertTrue(second["already_exists"])
        self.assertEqual(len(self.store.list_pushes()), 1)

    def test_remove_push_and_void_requests(self) -> None:
        self.store.register_push("snap-01", "pcb-01", "proj", "PCB")
        self.store.register_push("snap-02", "pcb-02", "proj", "PCB")
        rid = _hex32()
        self.store.submit_request(
            request_id=rid, kind="apply", pcb_uuid="pcb-01",
            snapshot_id="snap-01", canvas_ops={"batch_id": _hex32(), "pcb_uuid": "pcb-01"},
        )
        self.assertEqual(self.store.count_non_done("pcb-01"), 1)
        self.assertTrue(self.store.remove_push("snap-01"))
        self.assertEqual(self.store.void_requests_for_snapshot("snap-01"), 1)
        # The voided request is never claimed again and no longer
        # counts against the per-PCB cap.
        self.assertEqual(self.store.poll_requests("pcb-01"), [])
        self.assertEqual(self.store.count_non_done("pcb-01"), 0)
        self.assertIsNone(self.store.record_result(rid, {"ok": True, "state": "APPLIED_VERIFIED"}))
        # The other snapshot's push is untouched.
        pushes = self.store.list_pushes()
        self.assertEqual(len(pushes), 1)
        self.assertEqual(pushes[0]["snapshot_id"], "snap-02")
        self.assertFalse(self.store.remove_push("snap-01"))


class _DedupeHttpBase(unittest.TestCase):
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

    def _upload_usb(self, project_name: str = "link_test", **extra) -> dict:
        code, body = self._req(
            "/api/live/snapshot", method="POST",
            payload=_upload_payload(SAMPLES_DIR / "usb_hub_board", project_name, **extra),
            headers=self._auth(),
        )
        self.assertEqual(code, 200, body)
        return body

    def _push(self, snap: dict) -> dict:
        code, body = self._req(
            "/api/live/link/push", method="POST",
            payload={
                "snapshot_id": snap["snapshot_id"],
                "pcb_uuid": snap["active_pcb_uuid"],
                "project_name": snap["project_name"],
                "pcb_title": snap["active_pcb_title"],
            },
            headers=self._auth(),
        )
        self.assertEqual(code, 200, body)
        return body

    def _submit_apply(self, snap: dict, request_id: str | None = None) -> dict:
        from layout_polish.execution_token import issue_token
        from layout_polish.optimizers.canvas_ops import canvas_ops_payload_hash
        ops = {
            "batch_id": _hex32(),
            "pcb_uuid": snap["active_pcb_uuid"],
            "total_ops": 1,
            "modify_attributes": [],
            "create_strings": [],
            "create_lines": [],
            "modify_lines": [],
            "create_vias": [],
        }
        ops["payload_hash"] = canvas_ops_payload_hash(ops)
        self.backend.live_state_store.register_batch(
            ops["batch_id"], snap["active_pcb_uuid"], ops["payload_hash"],
            snapshot_id=snap["snapshot_id"])
        ops["execution_token"] = issue_token({
            "kind": "live-link-apply", "pcb_uuid": snap["active_pcb_uuid"],
            "batch_id": ops["batch_id"], "ops_hash": ops["payload_hash"],
            "snapshot_id": snap["snapshot_id"],
        })
        code, body = self._req(
            "/api/live/link/apply", method="POST",
            payload={
                "request_id": request_id or _hex32(),
                "kind": "apply",
                "pcb_uuid": snap["active_pcb_uuid"],
                "snapshot_id": snap["snapshot_id"],
                "canvas_ops": ops,
                "command": "silkscreen",
            },
            headers=self._auth(),
        )
        self.assertEqual(code, 200, body)
        return body


@slow_test
class TestHttpSnapshotDedupe(_DedupeHttpBase):
    def test_upload_twice_same_id_already_exists(self) -> None:
        first = self._upload_usb()
        self.assertFalse(first["already_exists"])
        second = self._upload_usb()
        self.assertTrue(second["already_exists"])
        self.assertEqual(second["snapshot_id"], first["snapshot_id"])
        code, body = self._req("/api/live/snapshots", headers=self._auth())
        self.assertEqual(code, 200)
        self.assertEqual(len(body["snapshots"]), 1)
        # The flag is per-call: listings do not carry a stale True.
        self.assertFalse(body["snapshots"][0]["already_exists"])

    def test_push_twice_already_exists(self) -> None:
        snap = self._upload_usb()
        first = self._push(snap)
        self.assertFalse(first["already_exists"])
        second = self._push(snap)
        self.assertTrue(second["already_exists"])
        code, body = self._req("/api/live/link/pushes", headers=self._auth())
        self.assertEqual(len(body["pushes"]), 1)


@slow_test
class TestHttpSnapshotDelete(_DedupeHttpBase):
    def test_delete_removes_snapshot_push_and_voids_requests(self) -> None:
        snap = self._upload_usb()
        self._push(snap)
        queued = self._submit_apply(snap)
        rid = queued["request"]["request_id"]
        # The queued request is claimable before the delete.
        code, body = self._req(
            f"/api/live/link/requests?pcb_uuid={snap['active_pcb_uuid']}",
            headers=self._auth(),
        )
        self.assertEqual(len(body["requests"]), 1)
        # Delete the snapshot.
        code, body = self._req(
            f"/api/live/snapshots/{snap['snapshot_id']}",
            method="DELETE", headers=self._auth(),
        )
        self.assertEqual(code, 200, body)
        self.assertEqual(body["removed"], 1)
        self.assertEqual(body["voided_requests"], 1)
        # Snapshot, push and queued request are all gone.
        code, body = self._req("/api/live/snapshots", headers=self._auth())
        self.assertEqual(body["snapshots"], [])
        code, body = self._req("/api/live/link/pushes", headers=self._auth())
        self.assertEqual(body["pushes"], [])
        code, body = self._req(
            f"/api/live/link/requests?pcb_uuid={snap['active_pcb_uuid']}",
            headers=self._auth(),
        )
        self.assertEqual(body["requests"], [])
        # A late result for the voided request is refused.
        code, body = self._req(
            "/api/live/link/result", method="POST",
            payload={"request_id": rid, "result": {"ok": True, "state": "APPLIED_VERIFIED"}},
            headers=self._auth(),
        )
        self.assertEqual(code, 400, body)
        # Second delete is a no-op, malformed id is a 400, missing
        # token is a 401.
        code, body = self._req(
            f"/api/live/snapshots/{snap['snapshot_id']}",
            method="DELETE", headers=self._auth(),
        )
        self.assertEqual(code, 200)
        self.assertEqual(body["removed"], 0)
        code, body = self._req(
            "/api/live/snapshots/not-a-snapshot-id",
            method="DELETE", headers=self._auth(),
        )
        self.assertEqual(code, 400, body)
        code, _ = self._req(
            f"/api/live/snapshots/{snap['snapshot_id']}",
            method="DELETE", headers={},
        )
        self.assertEqual(code, 401)

    def test_delete_leaves_other_snapshots_untouched(self) -> None:
        first = self._upload_usb("board_a")
        second = self._upload_usb("board_b")
        self._push(first)
        self._push(second)
        code, body = self._req(
            f"/api/live/snapshots/{first['snapshot_id']}",
            method="DELETE", headers=self._auth(),
        )
        self.assertEqual(body["removed"], 1)
        code, body = self._req("/api/live/snapshots", headers=self._auth())
        self.assertEqual(len(body["snapshots"]), 1)
        self.assertEqual(body["snapshots"][0]["snapshot_id"], second["snapshot_id"])
        code, body = self._req("/api/live/link/pushes", headers=self._auth())
        self.assertEqual(len(body["pushes"]), 1)
        self.assertEqual(body["pushes"][0]["snapshot_id"], second["snapshot_id"])


@slow_test
class TestHttpLiveLoadActivePcb(_DedupeHttpBase):
    def test_live_load_without_pcb_index_uses_active_pcb(self) -> None:
        """Regression test for the Lin Hai load bug: the Studio loader
        used to force pcb_index=0, so every live load showed pcb #0
        (the USB small board) instead of the pushed board. Omitting
        pcb_index must load the snapshot's active PCB."""
        snap = self._upload_usb(
            "usb_hub_multi",
            pcb_uuid="deadbeef00001111",
            pcb_name="SubBoard_2",
            epro2_base64=_pack_eprj3_to_epro2_b64(
                SAMPLES_DIR / "usb_hub_board",
                extra_pcb_specs=[("deadbeef00001111", "SubBoard_2")],
            ),
        )
        self.assertEqual(snap["active_pcb_index"], 1)
        self.assertEqual(snap["active_pcb_title"], "SubBoard_2")
        # No pcb_index -> the active PCB (index 1), not pcb 0.
        code, body = self._req(
            f"/api/studio/geometry?project=live:{snap['snapshot_id']}",
            headers=self._auth(),
        )
        self.assertEqual(code, 200, body)
        self.assertEqual(body["pcb_index"], 1)
        self.assertEqual(body["pcb_titles"][1], "SubBoard_2")
        self.assertEqual(body["geometry"]["pcb_title"], "SubBoard_2")
        # An explicit pcb_index still wins: the switcher can deliberately
        # open pcb 0 of the same project.
        code, body = self._req(
            f"/api/studio/geometry?project=live:{snap['snapshot_id']}&pcb_index=0",
            headers=self._auth(),
        )
        self.assertEqual(code, 200, body)
        self.assertEqual(body["pcb_index"], 0)
        self.assertNotEqual(body["geometry"]["pcb_title"], "SubBoard_2")


class TestStartupCollapse(unittest.TestCase):
    """Pre-upgrade duplicates (no content hash) collapse to the newest
    when a fresh Backend starts -- the user's 6 Lin Hai snapshots
    become 1 automatically."""

    def _craft_pre_upgrade_duplicates(self, snap_dir: Path) -> list[str]:
        mgr = LiveSnapshotManager(base_dir=snap_dir)
        snap = mgr.ingest_payload(
            _upload_payload(SAMPLES_DIR / "usb_hub_board", "linhai_clone")
        )
        rec = snap.to_record_dict()
        ids = [
            "live_20261210_223519_839f0e02",
            "live_20261210_223521_c89ff7b0",
            "live_20261210_223525_12c93ef6",
        ]
        records = []
        for i, sid in enumerate(ids):
            src = snap.root_dir
            dst = snap_dir / sid
            shutil.copytree(src, dst)
            r = dict(rec)
            r["snapshot_id"] = sid
            r["root_dir"] = str(dst)
            r["eprj3_dir"] = str(dst / "project")
            r["manifest_path"] = str(dst / "project" / Path(rec["manifest_path"]).name)
            r["active_pcb_path"] = str(
                dst / "project" / "pcb" / Path(rec["active_pcb_path"]).name
            )
            r["created_at"] = 1000.0 * (i + 1)
            r["content_hash"] = ""  # pre-upgrade record: no fingerprint
            records.append(r)
        # Remove the original snapshot dir + registry, then write the
        # crafted pre-upgrade registry.
        shutil.rmtree(snap.root_dir, ignore_errors=True)
        (snap_dir / "snapshots.json").write_text(
            json.dumps({"version": 1, "snapshots": records}, ensure_ascii=False),
            encoding="utf-8",
        )
        return ids

    def test_backend_startup_collapses_duplicates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            snap_dir = td_path / "live_snapshots"
            ids = self._craft_pre_upgrade_duplicates(snap_dir)
            backend = BridgeBackend(
                samples_dirs=[SAMPLES_DIR],
                env_path=td_path / ".env",
                report_dir=td_path / "reports",
                live_snapshot_dir=snap_dir,
            )
            remaining = backend.list_live_snapshots()["snapshots"]
            self.assertEqual(len(remaining), 1)
            # The newest (largest created_at) survives.
            self.assertEqual(remaining[0]["snapshot_id"], ids[2])
            # The two older snapshot directories are gone from disk.
            self.assertTrue((snap_dir / ids[2]).is_dir())
            self.assertFalse((snap_dir / ids[0]).exists())
            self.assertFalse((snap_dir / ids[1]).exists())
            # The survivor got a real fingerprint from the backfill.
            survivor = backend.live_snapshots.get(ids[2])
            self.assertIsNotNone(survivor)
            assert survivor is not None
            self.assertTrue(survivor.content_hash)


class TestStudioLiveLoadSourceGate(unittest.TestCase):
    """Source-level gate: selecting a project must not force
    pcb_index=0 (that was the Lin Hai load bug -- every live load
    showed pcb #0, the USB small board). Only the explicit PCB
    switcher may send a pcb index."""

    def test_handle_select_project_omits_pcb_index(self) -> None:
        app_tsx = (ROOT / "studio" / "src" / "App.tsx").read_text(encoding="utf-8")
        m = re.search(
            r"const handleSelectProject = async \(path: string\) => \{(.*?)\n  \};",
            app_tsx,
            re.DOTALL,
        )
        self.assertIsNotNone(m, "handleSelectProject not found in App.tsx")
        body = m.group(1)
        self.assertNotIn("loadBoard(path, 0", body)
        self.assertIn("loadBoard(path, null, null)", body)

    def test_load_board_omits_pcb_index_when_null(self) -> None:
        app_tsx = (ROOT / "studio" / "src" / "App.tsx").read_text(encoding="utf-8")
        m = re.search(
            r"const loadBoard = useCallback\(\s*async \(projectPath: string, boardIdx[^)]*\) => \{(.*?)\n    \},\n    \[\]\n  \);",
            app_tsx,
            re.DOTALL,
        )
        self.assertIsNotNone(m, "loadBoard not found in App.tsx")
        body = m.group(1)
        self.assertRegex(body, r"pcbIndex: boardIdx === null \? undefined : boardIdx")


if __name__ == "__main__":
    unittest.main()
