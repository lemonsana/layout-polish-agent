"""Tests for the Live Canvas round-2 Python server fix (CONTRACT_R2 §4/§7).

Covers only what can be verified offline without real JLCEDA Pro:
- ``canvas_ops_payload_hash`` + builder stamping (R2-01/R2-12, §1).
- ``LiveStateStore`` persistence / freeze idempotency / reconcile
  accept-reject / registry cap 512 with frozen-batch protection /
  corrupt-file backup (R2-01/R2-12).
- Pin persistence + restart recovery, ``cleanup_all`` skipping pinned
  snapshots, shutdown keeping snapshot dirs (R2-13).
- HTTP endpoints: freeze gate on ``/api/run`` (R2-01), apply-report
  terminal-state pin release + UNKNOWN freeze (R2-12/R2-21), reconcile
  flow end to end (R2-16).

All state lives in ``tempfile`` directories; ``samples/`` is only read,
never modified; no ``.env`` is read.
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.optimizers.canvas_ops import (  # noqa: E402
    build_chamfer_canvas_ops,
    build_gnd_vias_canvas_ops,
    build_pin_labels_canvas_ops,
    build_silkscreen_canvas_ops,
    canvas_ops_payload_hash,
)
from layout_polish.server.app import BridgeBackend, create_server  # noqa: E402
from layout_polish.server.lifecycle import TOKEN_HEADER  # noqa: E402
from layout_polish.server.live_snapshot import LiveSnapshotManager  # noqa: E402
from layout_polish.server.live_state import MAX_BATCHES, LiveStateStore, build_reconcile_evidence  # noqa: E402
from tests._test_helpers import slow_test  # noqa: E402
from tests.test_live_canvas import _http_request, _pack_eprj3_to_epro2_b64  # noqa: E402

SAMPLES_DIR = ROOT / "samples"


def _evidence(pcb_uuid="pcb-1", batch_id="b1", snapshot_id="snap-new",
              ops_hash="a" * 64, after="b" * 64, confirmed_by="user"):
    return build_reconcile_evidence(
        pcb_uuid=pcb_uuid, batch_id=batch_id, ops_hash=ops_hash,
        canvas_inventory_hash="c" * 64, snapshot_id=snapshot_id,
        before_fingerprint="d" * 64, after_fingerprint=after,
        confirmed_by=confirmed_by)


class TestCanvasOpsPayloadHash(unittest.TestCase):
    """CONTRACT_R2 §1: sha256 over canonical JSON excluding batch_id/payload_hash."""

    def test_hash_excludes_batch_id_and_payload_hash(self) -> None:
        base = {"command": "silkscreen", "x": 1, "nested": {"b": 2, "a": 1}}
        h1 = canvas_ops_payload_hash({**base, "batch_id": "aaa", "payload_hash": "zzz"})
        h2 = canvas_ops_payload_hash({**base, "batch_id": "bbb"})
        h3 = canvas_ops_payload_hash(base)
        self.assertEqual(h1, h2)
        self.assertEqual(h1, h3)
        # Matches an independent canonicalisation.
        expect = hashlib.sha256(
            json.dumps(base, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        self.assertEqual(h1, expect)
        # Content change changes the hash.
        self.assertNotEqual(h1, canvas_ops_payload_hash({**base, "x": 2}))

    def test_all_four_builders_stamp_payload_hash(self) -> None:
        ops_list = [
            build_silkscreen_canvas_ops([]),
            build_pin_labels_canvas_ops([]),
            build_chamfer_canvas_ops([], [], []),
            build_gnd_vias_canvas_ops([], []),
        ]
        for ops in ops_list:
            self.assertIn("payload_hash", ops)
            self.assertEqual(ops["payload_hash"], canvas_ops_payload_hash(ops))
            self.assertEqual(len(ops["payload_hash"]), 64)


class TestLiveStateStore(unittest.TestCase):
    """CONTRACT_R2 §4: store persistence, freeze, reconcile, registry cap."""

    def test_persistence_across_reload(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            s1 = LiveStateStore(base_dir=Path(td))
            s1.freeze("pcb-1", "b1", "commit 超时", project_id="P", project_name="Board")
            s1.record_batch(
                "b1", "pcb-1", "hash1", "STATE_UNKNOWN",
                {"ok": False, "error": "commit 超时"}, snapshot_id="live_20260101_000000_aaaaaaaa",
            )
            s2 = LiveStateStore(base_dir=Path(td))
            frozen = s2.get_frozen("pcb-1")
            self.assertIsNotNone(frozen)
            assert frozen is not None
            self.assertEqual(frozen["state"], "STATE_UNKNOWN")
            self.assertEqual(frozen["batch_id"], "b1")
            self.assertEqual(frozen["project_id"], "P")
            entry = s2.get_batch("b1")
            self.assertIsNotNone(entry)
            assert entry is not None
            self.assertEqual(entry["state"], "STATE_UNKNOWN")
            self.assertEqual(entry["result"], {"ok": False, "error": "commit 超时"})
            self.assertEqual(entry["snapshot_id"], "live_20260101_000000_aaaaaaaa")
            # live_state.json lives next to the snapshots.
            self.assertTrue((Path(td) / "live_state.json").is_file())

    def test_freeze_is_idempotent_keeps_earliest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = LiveStateStore(base_dir=Path(td))
            first = store.freeze("pcb-1", "b1", "first reason")
            time.sleep(0.01)
            second = store.freeze("pcb-1", "b2", "second reason")
            self.assertEqual(second["batch_id"], "b1")
            self.assertEqual(second["reason"], "first reason")
            self.assertEqual(second["at"], first["at"])
            self.assertEqual(len(store.list_frozen()), 1)

    def test_record_batch_deep_copies_result(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = LiveStateStore(base_dir=Path(td))
            result = {"ok": True, "counts": {"n": 1}}
            store.record_batch("b1", "pcb-1", "h", "APPLIED_VERIFIED", result)
            result["counts"]["n"] = 99
            stored = store.get_batch("b1")
            assert stored is not None
            self.assertEqual(stored["result"]["counts"]["n"], 1)
            stored["result"]["counts"]["n"] = 55
            self.assertEqual(store.get_batch("b1")["result"]["counts"]["n"], 1)

    def test_corrupt_json_is_backed_up_and_rebuilt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "live_state.json"
            path.write_text("{not json", encoding="utf-8")
            store = LiveStateStore(base_dir=Path(td))
            self.assertEqual(store.list_frozen(), [])
            self.assertIsNone(store.get_batch("b1"))
            backups = list(Path(td).glob("live_state.json.corrupt-*"))
            self.assertEqual(len(backups), 1)
            # Store stays usable after rebuild.
            store.freeze("pcb-1", "b1", "reason")
            self.assertIsNotNone(LiveStateStore(base_dir=Path(td)).get_frozen("pcb-1"))

    def _store_with_fake_snapshots(self, td: Path, created_at: dict[str, float]) -> LiveStateStore:
        def getter(sid: str) -> SimpleNamespace | None:
            if sid in created_at:
                return SimpleNamespace(created_at=created_at[sid])
            return None

        return LiveStateStore(base_dir=td, snapshot_getter=getter)

    def test_reconcile_rejects_without_freeze_confirmer_or_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = self._store_with_fake_snapshots(Path(td), {"snap-new": time.time() + 10})
            # No freeze at all.
            res = store.reconcile("pcb-1", "snap-new", "user")
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "RECONCILE_REJECTED")
            store.freeze("pcb-1", "b1", "unknown")
            # No confirmer.
            res = store.reconcile("pcb-1", "snap-new", "")
            self.assertFalse(res["ok"])
            self.assertIsNotNone(store.get_frozen("pcb-1"))
            # Missing snapshot.
            res = store.reconcile("pcb-1", "snap-missing", "user", evidence=_evidence(snapshot_id="snap-missing"))
            self.assertFalse(res["ok"])
            self.assertIsNotNone(store.get_frozen("pcb-1"))
            # UNKNOWN is not a reconcilable state.
            res = store.reconcile("pcb-1", "snap-new", "user", state="STATE_UNKNOWN")
            self.assertFalse(res["ok"])
            self.assertIsNotNone(store.get_frozen("pcb-1"))

    def test_reconcile_rejects_stale_snapshot_and_accepts_newer(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            frozen_at = time.time()
            store = self._store_with_fake_snapshots(
                Path(td),
                {"snap-old": frozen_at - 100, "snap-new": frozen_at + 100},
            )
            store.freeze("pcb-1", "b1", "unknown")
            # Snapshot older than the freeze is rejected, freeze kept.
            res = store.reconcile("pcb-1", "snap-old", "user", state="APPLIED_VERIFIED", evidence=_evidence(snapshot_id="snap-old"))
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "RECONCILE_REJECTED")
            self.assertIsNotNone(store.get_frozen("pcb-1"))
            # Newer snapshot + confirmer clears the freeze and audits it.
            res = store.reconcile("pcb-1", "snap-new", "user", note="checked", state="ROLLBACK_VERIFIED", evidence=_evidence())
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["batch_id"], "b1")
            self.assertIsNone(store.get_frozen("pcb-1"))
            store2 = LiveStateStore(base_dir=Path(td))
            recs = store2._state["reconciliations"]
            self.assertEqual(len(recs), 1)
            self.assertEqual(recs[0]["snapshot_id"], "snap-new")
            self.assertEqual(recs[0]["confirmed_by"], "user")
            self.assertEqual(recs[0]["state"], "ROLLBACK_VERIFIED")

    def test_registry_cap_512_fifo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = LiveStateStore(base_dir=Path(td))
            for i in range(MAX_BATCHES + 5):
                store.register_batch(f"b{i:04d}", "pcb-1", f"h{i}")
            self.assertEqual(len(store._state["order"]), MAX_BATCHES)
            self.assertIsNone(store.get_batch("b0000"))
            self.assertIsNotNone(store.get_batch("b0005"))
            self.assertIsNotNone(store.get_batch(f"b{MAX_BATCHES + 4:04d}"))

    def test_frozen_referenced_batch_is_never_evicted(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = LiveStateStore(base_dir=Path(td))
            store.register_batch("b-keep", "pcb-1", "h-keep")
            store.freeze("pcb-1", "b-keep", "unknown")
            for i in range(MAX_BATCHES + 10):
                store.register_batch(f"b{i:04d}", "pcb-1", f"h{i}")
            # The frozen batch survives past the cap; the registry may
            # exceed 512 while a freeze pins an old batch.
            self.assertIsNotNone(store.get_batch("b-keep"))
            self.assertGreaterEqual(len(store._state["order"]), MAX_BATCHES)


class TestPinPersistence(unittest.TestCase):
    """R2-13: pins.json survives restart; cleanup_all skips pinned snapshots."""

    def _ingest(self, mgr: LiveSnapshotManager, project_name: str = "pin_test") -> str:
        b64 = _pack_eprj3_to_epro2_b64(SAMPLES_DIR / "usb_hub_board")
        snap = mgr.ingest_epro2(epro2_base64=b64, project_name=project_name)
        return snap.snapshot_id

    def test_pins_persist_and_restore_on_restart(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            mgr1 = LiveSnapshotManager(base_dir=base, max_retained=4)
            sid = self._ingest(mgr1)
            self.assertTrue(mgr1.pin_snapshot(sid))
            self.assertTrue((base / "pins.json").is_file())
            # A fresh manager over the same base_dir restores the pin.
            mgr2 = LiveSnapshotManager(base_dir=base, max_retained=4)
            self.assertIn(sid, mgr2.pinned_snapshot_ids())
            # Pins for snapshot dirs deleted from disk are not restored.
            mgr1.delete_snapshot(sid)
            mgr3 = LiveSnapshotManager(base_dir=base, max_retained=4)
            self.assertEqual(mgr3.pinned_snapshot_ids(), [])

    def test_cleanup_all_skips_pinned_snapshots(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            mgr = LiveSnapshotManager(base_dir=base, max_retained=16)
            pinned = self._ingest(mgr)
            # NOTE: an identical re-upload dedupes to the same snapshot
            # (see test_live_snapshot_dedupe.py), so the second
            # snapshot needs a distinct project name to exist at all.
            other = self._ingest(mgr, "pin_test_other")
            self.assertTrue(mgr.pin_snapshot(pinned))
            removed = mgr.cleanup_all()
            self.assertEqual(removed, 1)
            self.assertTrue((base / pinned).is_dir())
            self.assertFalse((base / other).exists())
            self.assertIn(pinned, mgr.pinned_snapshot_ids())
            # The pinned snapshot is still registered, not silently dropped.
            self.assertEqual(len(mgr.list_snapshots()), 1)

    def test_shutdown_does_not_delete_snapshot_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "snaps"
            backend = BridgeBackend(
                samples_dirs=[SAMPLES_DIR],
                env_path=Path(td) / ".env",
                report_dir=Path(td) / "reports",
                live_snapshot_dir=base,
            )
            info = backend.upload_live_snapshot(
                {"mode": "epro2", "epro2_base64": _pack_eprj3_to_epro2_b64(SAMPLES_DIR / "usb_hub_board")}
            )
            snap_dir = base / info["snapshot_id"]
            self.assertTrue(snap_dir.is_dir())
            backend.cleanup()
            self.assertTrue(snap_dir.is_dir(), "shutdown must keep snapshot dirs (R2-13)")
            self.assertTrue((base / "live_state.json").is_file())
            # server_close() funnels through the same cleanup.
            srv = create_server("127.0.0.1", 0, backend=backend, write_state=False)
            srv.server_close()
            self.assertTrue(snap_dir.is_dir())


@slow_test
class TestLiveStateEndpoints(unittest.TestCase):
    """HTTP: freeze gate, apply-report, reconcile (R2-01/R2-12/R2-16/R2-21)."""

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

    def _ingest_snapshot(self) -> dict:
        c, _, raw = _http_request(
            self.base_url,
            "/api/live/snapshot",
            method="POST",
            payload={
                "mode": "epro2",
                "project_name": "state_test",
                "epro2_base64": _pack_eprj3_to_epro2_b64(SAMPLES_DIR / "usb_hub_board"),
            },
            headers=self._auth({"Origin": "https://pro.lceda.cn"}),
        )
        self.assertEqual(c, 200, raw.decode("utf-8", errors="replace"))
        snap = json.loads(raw)
        self.assertTrue(snap["ok"])
        return snap

    def _run_silkscreen(self, project_ref: str) -> dict:
        c, _, raw = _http_request(
            self.base_url,
            "/api/run",
            method="POST",
            payload={"command": "silkscreen", "project": project_ref, "dry_run": False},
            headers=self._auth(),
        )
        self.assertEqual(c, 200, raw.decode("utf-8", errors="replace"))
        return json.loads(raw)

    def test_new_endpoints_require_token(self) -> None:
        for method, path, body in (
            ("GET", "/api/live/state?pcb_uuid=x", None),
            ("GET", "/api/live/batch?batch_id=x", None),
            ("POST", "/api/live/freeze", {"pcb_uuid": "x"}),
            ("POST", "/api/live/reconcile", {"pcb_uuid": "x"}),
            ("POST", "/api/live/apply-report", {"batch_id": "x"}),
        ):
            c, _, _ = _http_request(self.base_url, path, method=method, payload=body)
            self.assertEqual(c, 401, f"{method} {path} must require token")

    def test_run_registers_batch_and_stamps_payload_hash(self) -> None:
        snap = self._ingest_snapshot()
        res = self._run_silkscreen(snap["project_ref"])
        self.assertTrue(res["pending_live_apply"])
        ops = res["result"]["boards"][0]["canvas_ops"]
        self.assertEqual(ops["pcb_uuid"], snap["active_pcb_uuid"])
        # §1: _respond recomputes the hash after stamping pcb_uuid.
        self.assertEqual(ops["payload_hash"], canvas_ops_payload_hash(ops))
        # §4: the batch is registered server-side with snapshot_id.
        entry = self.backend.live_state_store.get_batch(ops["batch_id"])
        self.assertIsNotNone(entry)
        assert entry is not None
        self.assertEqual(entry["payload_hash"], ops["payload_hash"])
        self.assertEqual(entry["snapshot_id"], snap["snapshot_id"])
        # GET /api/live/batch serves the registry entry.
        c, _, raw = _http_request(
            self.base_url,
            f"/api/live/batch?batch_id={ops['batch_id']}",
            headers=self._auth(),
        )
        self.assertEqual(c, 200)
        self.assertEqual(json.loads(raw)["batch"]["payload_hash"], ops["payload_hash"])

    def test_freeze_gate_blocks_run_and_chat_until_reconciled(self) -> None:
        snap = self._ingest_snapshot()
        pcb_uuid = snap["active_pcb_uuid"]
        # Freeze via the endpoint.
        c, _, raw = _http_request(
            self.base_url,
            "/api/live/freeze",
            method="POST",
            payload={"pcb_uuid": pcb_uuid, "batch_id": "b-freeze", "reason": "commit 超时"},
            headers=self._auth(),
        )
        self.assertEqual(c, 200, raw.decode("utf-8", errors="replace"))
        # GET /api/live/state reports the freeze.
        c, _, raw = _http_request(
            self.base_url, f"/api/live/state?pcb_uuid={pcb_uuid}", headers=self._auth()
        )
        state = json.loads(raw)
        self.assertEqual(c, 200)
        self.assertEqual(state["frozen"]["state"], "STATE_UNKNOWN")
        self.assertEqual(state["frozen"]["batch_id"], "b-freeze")
        # /api/run is refused without executing the command.
        res = self._run_silkscreen(snap["project_ref"])
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "LIVE_PCB_FROZEN")
        self.assertEqual(res["live_apply_state"], "STATE_UNKNOWN")
        self.assertEqual(res["pcb_uuid"], pcb_uuid)
        # /api/chat is refused the same way (same _respond gate).
        c, _, raw = _http_request(
            self.base_url,
            "/api/chat",
            method="POST",
            payload={"message": "/silkscreen", "project": snap["project_ref"]},
            headers=self._auth(),
        )
        self.assertEqual(c, 200)
        chat_res = json.loads(raw)
        self.assertFalse(chat_res["ok"])
        self.assertEqual(chat_res["code"], "LIVE_PCB_FROZEN")
        # Reconcile against the OLD snapshot is rejected (predates freeze).
        c, _, raw = _http_request(
            self.base_url,
            "/api/live/reconcile",
            method="POST",
            payload={
                "pcb_uuid": pcb_uuid,
                "snapshot_id": snap["snapshot_id"],
                "confirmed_by": "user",
                "state": "APPLIED_VERIFIED",
                "evidence": _evidence(pcb_uuid=pcb_uuid, batch_id="b-freeze",
                                      snapshot_id=snap["snapshot_id"],
                                      after=snap.get("content_hash") or "b" * 64),
            },
            headers=self._auth(),
        )
        self.assertEqual(c, 200)
        self.assertFalse(json.loads(raw)["ok"])
        self.assertEqual(json.loads(raw)["code"], "RECONCILE_REJECTED")
        # A fresh snapshot taken after the freeze reconciles successfully.
        snap2 = self._ingest_snapshot()
        c, _, raw = _http_request(
            self.base_url,
            "/api/live/reconcile",
            method="POST",
            payload={
                "pcb_uuid": pcb_uuid,
                "snapshot_id": snap2["snapshot_id"],
                "confirmed_by": "user",
                "state": "APPLIED_VERIFIED",
                "evidence": _evidence(pcb_uuid=pcb_uuid, batch_id="b-freeze",
                                      snapshot_id=snap2["snapshot_id"],
                                      after=snap2.get("content_hash") or "b" * 64),
            },
            headers=self._auth(),
        )
        self.assertEqual(c, 200, raw.decode("utf-8", errors="replace"))
        self.assertTrue(json.loads(raw)["ok"], raw.decode("utf-8", errors="replace"))
        # The gate is lifted: run works again.
        res = self._run_silkscreen(snap["project_ref"])
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["pending_live_apply"])

    def test_apply_report_unknown_freezes_and_terminal_releases_pin(self) -> None:
        snap = self._ingest_snapshot()
        pcb_uuid = snap["active_pcb_uuid"]
        res = self._run_silkscreen(snap["project_ref"])
        ops = res["result"]["boards"][0]["canvas_ops"]
        batch_id = ops["batch_id"]
        # The pending op's before-snapshot is pinned (LC-12).
        self.assertIn(snap["snapshot_id"], self.backend.live_snapshots.pinned_snapshot_ids())
        # UNKNOWN report: freeze written, pin NOT released.
        c, _, raw = _http_request(
            self.base_url,
            "/api/live/apply-report",
            method="POST",
            payload={
                "batch_id": batch_id,
                "pcb_uuid": pcb_uuid,
                "payload_hash": ops["payload_hash"],
                "state": "STATE_UNKNOWN",
                "result": {"ok": False, "error": "commit 确认丢失"},
                "snapshot_id": snap["snapshot_id"],
            },
            headers=self._auth(),
        )
        self.assertEqual(c, 200, raw.decode("utf-8", errors="replace"))
        self.assertTrue(json.loads(raw)["ok"])
        self.assertIsNotNone(self.backend.live_state_store.get_frozen(pcb_uuid))
        self.assertIn(snap["snapshot_id"], self.backend.live_snapshots.pinned_snapshot_ids())
        # The frozen board refuses new runs.
        self.assertFalse(self._run_silkscreen(snap["project_ref"])["ok"])
        # Terminal report for a second batch releases its pin instead.
        snap2 = self._ingest_snapshot()
        res2 = self._run_silkscreen(snap2["project_ref"])
        # snap2 is a different snapshot of the same board; its run is also
        # frozen (same pcb_uuid) — use a fresh board uuid instead.
        self.assertFalse(res2["ok"])
        self.assertEqual(res2["code"], "LIVE_PCB_FROZEN")
        # Reconcile with the newer snapshot, then the terminal report path.
        c, _, raw = _http_request(
            self.base_url,
            "/api/live/reconcile",
            method="POST",
            payload={
                "pcb_uuid": pcb_uuid,
                "snapshot_id": snap2["snapshot_id"],
                "confirmed_by": "user",
                "state": "ROLLBACK_VERIFIED",
                "evidence": _evidence(pcb_uuid=pcb_uuid, batch_id=batch_id,
                                      snapshot_id=snap2["snapshot_id"],
                                      ops_hash=ops["payload_hash"],
                                      after=snap2.get("content_hash") or "b" * 64),
            },
            headers=self._auth(),
        )
        self.assertTrue(json.loads(raw)["ok"], raw.decode("utf-8", errors="replace"))
        # Reconcile released the first batch's pin (R2-21).
        self.assertNotIn(snap["snapshot_id"], self.backend.live_snapshots.pinned_snapshot_ids())
        # Now a fresh run + terminal APPLIED_VERIFIED report releases its pin.
        res3 = self._run_silkscreen(snap2["project_ref"])
        self.assertTrue(res3["ok"], res3)
        ops3 = res3["result"]["boards"][0]["canvas_ops"]
        self.assertIn(snap2["snapshot_id"], self.backend.live_snapshots.pinned_snapshot_ids())
        c, _, raw = _http_request(
            self.base_url,
            "/api/live/apply-report",
            method="POST",
            payload={
                "batch_id": ops3["batch_id"],
                "pcb_uuid": pcb_uuid,
                "payload_hash": ops3["payload_hash"],
                "state": "APPLIED_VERIFIED",
                "result": {"ok": True, "state": "APPLIED_VERIFIED"},
                "snapshot_id": snap2["snapshot_id"],
            },
            headers=self._auth(),
        )
        self.assertEqual(c, 200)
        self.assertNotIn(snap2["snapshot_id"], self.backend.live_snapshots.pinned_snapshot_ids())
        entry = self.backend.live_state_store.get_batch(ops3["batch_id"])
        assert entry is not None
        self.assertEqual(entry["state"], "APPLIED_VERIFIED")


if __name__ == "__main__":
    unittest.main()
