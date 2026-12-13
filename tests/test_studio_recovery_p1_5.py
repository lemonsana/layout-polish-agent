"""P1-5 tests: Studio safe snapshot restore, live-link reconcile loop, and multi-batch sequential execution."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.audit_log import AuditLog, AuditLogError, project_stream_key  # noqa: E402
from layout_polish.server.app import BridgeBackend, create_server  # noqa: E402
from layout_polish.server.lifecycle import TOKEN_HEADER  # noqa: E402
from layout_polish.studio.workspace import StudioWorkspaceManager  # noqa: E402
from tests.extract_live_apply_fix3 import extract  # noqa: E402
from tests.test_live_canvas import _http_request, _pack_eprj3_to_epro2_b64  # noqa: E402

SAMPLES_DIR = ROOT / "samples"


class TestStudioSnapshotRestore(unittest.TestCase):
    def _post(self, base: str, path: str, payload: dict, hdrs: dict[str, str]) -> tuple[int, dict]:
        code, _, raw = _http_request(base, path, method="POST", payload=payload, headers=hdrs)
        return code, json.loads(raw.decode("utf-8"))

    def test_workspace_restore_guards_safety_backup_and_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            board_copy = tmp_dir / "stm32_copy"
            shutil.copytree(SAMPLES_DIR / "stm32f405_board", board_copy)
            pcb_file = board_copy / "pcb" / "PCB1.epcb2"
            original_bytes = pcb_file.read_bytes()

            backup_dir = board_copy / ".layout_polish_backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            valid_bak = backup_dir / "PCB1_20261213_090000_000001.epcb2.bak"
            valid_bak.write_bytes(original_bytes)

            corrupt_bak = backup_dir / "PCB1_20261213_090001_000002.epcb2.bak"
            corrupt_bak.write_text("CORRUPT_NOT_EPCB2", encoding="utf-8")

            # Mutate the active board slightly (prepend a newline comment-safe or replace DOCHEAD ticket text? Keep valid)
            mutated_bytes = original_bytes + b"\n"
            pcb_file.write_bytes(mutated_bytes)

            ws = StudioWorkspaceManager(workspace_dir=tmp_dir / "ws")
            audit_log = AuditLog(base_dir=tmp_dir / "audit")

            # 1. Corrupt snapshot blocked with INVALID_SNAPSHOT_FORMAT, disk untouched
            bad_res = ws.restore_snapshot(board_copy, corrupt_bak.name, audit_log=audit_log)
            self.assertFalse(bad_res["ok"])
            self.assertEqual(bad_res["error_code"], "INVALID_SNAPSHOT_FORMAT")
            self.assertEqual(pcb_file.read_bytes(), mutated_bytes)

            # 2. Active EDA session blocks restore unless explicitly overridden
            with mock.patch(
                "layout_polish.studio.workspace.detect_open_eda_sessions",
                return_value=[{"pid": 4321, "project": str(board_copy)}],
            ):
                blocked_res = ws.restore_snapshot(board_copy, valid_bak.name, audit_log=audit_log)
            self.assertFalse(blocked_res["ok"])
            self.assertEqual(blocked_res["error_code"], "ACTIVE_EDA_SESSION")
            self.assertEqual(pcb_file.read_bytes(), mutated_bytes)

            # 3. AuditLog failure triggers automatic rollback to pre-restore bytes
            with mock.patch("layout_polish.studio.workspace.detect_open_eda_sessions", return_value=[]):
                with mock.patch.object(audit_log, "append", side_effect=AuditLogError("disk full")):
                    audit_fail_res = ws.restore_snapshot(board_copy, valid_bak.name, audit_log=audit_log)
            self.assertFalse(audit_fail_res["ok"])
            self.assertEqual(audit_fail_res["error_code"], "AUDIT_LOG_UNAVAILABLE")
            self.assertEqual(pcb_file.read_bytes(), mutated_bytes)

            # 4. Valid restore succeeds, creates pre-restore safety backup, and writes verifiable AuditLog
            with mock.patch("layout_polish.studio.workspace.detect_open_eda_sessions", return_value=[]):
                ok_res = ws.restore_snapshot(board_copy, valid_bak.name, audit_log=audit_log)
            self.assertTrue(ok_res["ok"], ok_res)
            self.assertEqual(pcb_file.read_bytes(), original_bytes)
            safety_path = Path(ok_res["pre_restore_backup_path"])
            self.assertTrue(safety_path.is_file())
            self.assertEqual(safety_path.read_bytes(), mutated_bytes)
            self.assertIn("_prerestore_", safety_path.name)

            verify_res = audit_log.verify_all()
            self.assertTrue(verify_res["ok"], verify_res)
            self.assertGreaterEqual(verify_res["shard_count"], 1)
            events = audit_log.read_project_history(project_stream_key([pcb_file]))
            self.assertTrue(any(ev.get("event_type") == "snapshot_restored" for ev in events))

    def test_http_restore_snapshot_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            board_copy = tmp_dir / "stm32_copy"
            shutil.copytree(SAMPLES_DIR / "stm32f405_board", board_copy)
            pcb_file = board_copy / "pcb" / "PCB1.epcb2"
            before_bytes = pcb_file.read_bytes()

            backend = BridgeBackend(
                samples_dirs=[SAMPLES_DIR],
                studio_workspace_dir=tmp_dir / "ws",
                live_snapshot_dir=tmp_dir / "live",
                report_dir=tmp_dir / "reports",
            )
            httpd = create_server("127.0.0.1", 0, backend=backend, write_state=False)
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{httpd.server_address[1]}"
            hdrs = {TOKEN_HEADER: httpd.session_token}
            try:
                # Apply silkscreen to create a real snapshot backup + changed board
                st, pre = self._post(
                    base,
                    "/api/studio/preview",
                    {"project": str(board_copy), "command": "silkscreen", "options": {"allow_unvalidated_write": True}},
                    hdrs,
                )
                self.assertEqual(st, 200)
                with mock.patch("layout_polish.bridge.lceda_cli.LcedaCli.discover_executable", side_effect=FileNotFoundError("no eda")):
                    st, app = self._post(
                        base,
                        "/api/studio/apply",
                        {
                            "project": str(board_copy),
                            "command": "silkscreen",
                            "options": {"allow_unvalidated_write": True},
                            "execution_token": pre["execution_token"],
                        },
                        hdrs,
                    )
                self.assertEqual(st, 200)
                self.assertTrue(app["ok"], app)
                snaps = app["snapshots"]
                self.assertGreaterEqual(len(snaps), 1)
                after_apply_bytes = pcb_file.read_bytes()
                self.assertNotEqual(after_apply_bytes, before_bytes)
                target_snap_id = snaps[0]["id"]

                # Active EDA session refuses HTTP restore cleanly without mutating
                with mock.patch(
                    "layout_polish.studio.workspace.detect_open_eda_sessions",
                    return_value=[{"pid": 999}],
                ):
                    st, blk = self._post(
                        base,
                        "/api/studio/snapshots/restore",
                        {"project": str(board_copy), "snapshot_id": target_snap_id},
                        hdrs,
                    )
                self.assertEqual(st, 200)
                self.assertFalse(blk["ok"])
                self.assertEqual(blk["error_code"], "ACTIVE_EDA_SESSION")
                self.assertEqual(pcb_file.read_bytes(), after_apply_bytes)

                # Clean restore returns fresh geometry + audit + pre_restore backup in snapshots
                with mock.patch("layout_polish.studio.workspace.detect_open_eda_sessions", return_value=[]):
                    st, res = self._post(
                        base,
                        "/api/studio/snapshots/restore",
                        {"project": str(board_copy), "snapshot_id": target_snap_id},
                        hdrs,
                    )
                self.assertEqual(st, 200)
                self.assertTrue(res["ok"], res)
                self.assertEqual(pcb_file.read_bytes(), before_bytes)
                self.assertIn("geometry", res)
                self.assertIn("findings", res)
                self.assertTrue(any("_prerestore_" in s["id"] for s in res["snapshots"]))
            finally:
                httpd.shutdown()
                httpd.server_close()
                backend.cleanup()


class TestLiveLinkMultiBatchAndReconcile(unittest.TestCase):
    def _post(self, base: str, path: str, payload: dict, hdrs: dict[str, str]) -> tuple[int, dict]:
        code, _, raw = _http_request(base, path, method="POST", payload=payload, headers=hdrs)
        return code, json.loads(raw.decode("utf-8"))

    def _get(self, base: str, path: str, hdrs: dict[str, str]) -> tuple[int, dict]:
        code, _, raw = _http_request(base, path, method="GET", headers=hdrs)
        return code, json.loads(raw.decode("utf-8"))

    def test_multibatch_mailbox_freeze_and_reconcile_loop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            backend = BridgeBackend(
                samples_dirs=[SAMPLES_DIR],
                studio_workspace_dir=tmp_dir / "ws",
                live_snapshot_dir=tmp_dir / "live",
                report_dir=tmp_dir / "reports",
            )
            httpd = create_server("127.0.0.1", 0, backend=backend, write_state=False)
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{httpd.server_address[1]}"
            hdrs = {TOKEN_HEADER: httpd.session_token}
            try:
                epro2_b64 = _pack_eprj3_to_epro2_b64(SAMPLES_DIR / "usb_hub_board")
                st, snap1 = self._post(
                    base,
                    "/api/live/snapshot",
                    {"mode": "epro2", "project_name": "usb_live", "epro2_base64": epro2_b64},
                    hdrs,
                )
                self.assertEqual(st, 200)
                pcb_uuid = snap1["active_pcb_uuid"]
                sid1 = snap1["snapshot_id"]
                live_ref = f"live:{sid1}"

                st, geom = self._get(
                    base, f"/api/studio/geometry?project={urllib.parse.quote(live_ref)}", hdrs
                )
                self.assertEqual(st, 200)
                f_list = geom["findings"]["findings"]
                m2_id = next(f["finding_id"] for f in f_list if f["module"] == "M2" and f["fixable"])
                m1_id = next(f["finding_id"] for f in f_list if f["module"] == "M1" and f["fixable"])

                st, preview = self._post(
                    base,
                    "/api/studio/preview",
                    {"project": live_ref, "command": "selective-fix", "options": {"finding_ids": [m2_id, m1_id]}},
                    hdrs,
                )
                self.assertEqual(st, 200)
                batches = preview.get("canvas_ops_batches") or []
                self.assertGreaterEqual(len(batches), 2)

                # Submit multi-batch apply via mailbox
                req_id = uuid.uuid4().hex
                st, sub = self._post(
                    base,
                    "/api/live/link/apply",
                    {
                        "request_id": req_id,
                        "kind": "apply",
                        "pcb_uuid": pcb_uuid,
                        "snapshot_id": sid1,
                        "canvas_ops": batches[0]["canvas_ops"],
                        "canvas_ops_batches": batches,
                    },
                    hdrs,
                )
                self.assertEqual(st, 200)
                self.assertTrue(sub["ok"], sub)
                self.assertEqual(len(sub["request"]["canvas_ops_batches"]), len(batches))

                # Tampered batch token in canvas_ops_batches must be rejected (400)
                bad_batches = json.loads(json.dumps(batches))
                bad_batches[-1]["canvas_ops"]["execution_token"] = "forged-token"
                st, _ = self._post(
                    base,
                    "/api/live/link/apply",
                    {
                        "request_id": uuid.uuid4().hex,
                        "kind": "apply",
                        "pcb_uuid": pcb_uuid,
                        "snapshot_id": sid1,
                        "canvas_ops": bad_batches[0]["canvas_ops"],
                        "canvas_ops_batches": bad_batches,
                    },
                    hdrs,
                )
                self.assertEqual(st, 400)

                # Poller claims request with batches intact
                st, pol = self._get(
                    base, f"/api/live/link/requests?pcb_uuid={urllib.parse.quote(pcb_uuid)}", hdrs
                )
                self.assertEqual(st, 200)
                self.assertEqual(len(pol["requests"]), 1)
                self.assertEqual(pol["requests"][0]["request_id"], req_id)

                # Batch 1 verified, Batch 2 returns STATE_UNKNOWN -> board freezes on Batch 2 id
                b1_id = batches[0]["canvas_ops"]["batch_id"]
                b2_id = batches[1]["canvas_ops"]["batch_id"]
                st, res_rec = self._post(
                    base,
                    "/api/live/link/result",
                    {
                        "request_id": req_id,
                        "ok": False,
                        "state": "STATE_UNKNOWN",
                        "verified": False,
                        "batch_id": b2_id,
                        "error": "第 2 批回读超限",
                        "batch_results": [
                            {"index": 0, "batch_id": b1_id, "ok": True, "state": "APPLIED_VERIFIED", "verified": True},
                            {"index": 1, "batch_id": b2_id, "ok": False, "state": "STATE_UNKNOWN", "verified": False, "error": "第 2 批回读超限"},
                        ],
                    },
                    hdrs,
                )
                self.assertEqual(st, 200)
                self.assertTrue(res_rec["ok"], res_rec)

                # Board is frozen; new apply is blocked, while reconcile CAN be queued & claimed
                st, state_body = self._get(
                    base, f"/api/live/state?pcb_uuid={urllib.parse.quote(pcb_uuid)}", hdrs
                )
                self.assertIsNotNone(state_body["frozen"])
                self.assertEqual(state_body["frozen"]["batch_id"], b2_id)

                st, _ = self._post(
                    base,
                    "/api/live/link/apply",
                    {
                        "request_id": uuid.uuid4().hex,
                        "kind": "apply",
                        "pcb_uuid": pcb_uuid,
                        "snapshot_id": sid1,
                        "canvas_ops": batches[1]["canvas_ops"],
                    },
                    hdrs,
                )
                self.assertEqual(st, 400)

                # Reconcile result with missing inventory hash or stale pre-freeze snapshot must NOT unfreeze
                stale_rec_id = uuid.uuid4().hex
                st, _ = self._post(
                    base,
                    "/api/live/link/apply",
                    {
                        "request_id": stale_rec_id,
                        "kind": "reconcile",
                        "pcb_uuid": pcb_uuid,
                        "snapshot_id": sid1,
                        "canvas_ops": batches[1]["canvas_ops"],
                        "confirmed_by": "user",
                    },
                    hdrs,
                )
                self.assertEqual(st, 200)
                st, stale_done = self._post(
                    base,
                    "/api/live/link/result",
                    {
                        "request_id": stale_rec_id,
                        "ok": True,
                        "state": "APPLIED_VERIFIED",
                        "verified": True,
                        "after_snapshot_id": sid1,
                        "after_fingerprint": snap1["content_hash"],
                        "canvas_inventory_hash": "",
                        "confirmed_by": "user",
                    },
                    hdrs,
                )
                self.assertEqual(st, 200)
                self.assertFalse(stale_done["result"].get("reconciled"))
                st, still_frozen = self._get(
                    base, f"/api/live/state?pcb_uuid={urllib.parse.quote(pcb_uuid)}", hdrs
                )
                self.assertIsNotNone(still_frozen["frozen"])

                rec_req_id = uuid.uuid4().hex
                st, rec_sub = self._post(
                    base,
                    "/api/live/link/apply",
                    {
                        "request_id": rec_req_id,
                        "kind": "reconcile",
                        "pcb_uuid": pcb_uuid,
                        "snapshot_id": sid1,
                        "canvas_ops": batches[1]["canvas_ops"],
                        "canvas_ops_batches": batches,
                        "confirmed_by": "user",
                    },
                    hdrs,
                )
                self.assertEqual(st, 200)
                self.assertTrue(rec_sub["ok"])

                # Poll while frozen delivers ONLY the reconcile request
                st, rec_poll = self._get(
                    base, f"/api/live/link/requests?pcb_uuid={urllib.parse.quote(pcb_uuid)}", hdrs
                )
                self.assertEqual(st, 200)
                self.assertEqual(rec_poll["error_code"], "BOARD_FROZEN")
                self.assertEqual([r["request_id"] for r in rec_poll["requests"]], [rec_req_id])

                # Extension uploads fresh post-freeze snapshot (force unique content via project_name? Wait: dedupe key!)
                # Mutate epro2 timestamp/byte or upload fresh live snapshot
                backend.live_state_store._state["frozen"][pcb_uuid]["at"] -= 10.0  # ensure snap2 > frozen.at
                st, snap2 = self._post(
                    base,
                    "/api/live/snapshot",
                    {
                        "mode": "epro2",
                        "project_name": "usb_live_after",
                        "epro2_base64": _pack_eprj3_to_epro2_b64(SAMPLES_DIR / "usb_hub_board"),
                    },
                    hdrs,
                )
                self.assertEqual(st, 200)
                # Ensure snap2 created_at > frozen.at even if identical content deduped
                backend.live_snapshots.get(snap2["snapshot_id"]).created_at = (
                    backend.live_state_store.get_frozen(pcb_uuid)["at"] + 5.0
                )

                # Extension posts verified reconcile result -> backend constructs cryptographic evidence & lifts freeze
                st, rec_done = self._post(
                    base,
                    "/api/live/link/result",
                    {
                        "request_id": rec_req_id,
                        "ok": True,
                        "state": "APPLIED_VERIFIED",
                        "verified": True,
                        "after_snapshot_id": snap2["snapshot_id"],
                        "after_fingerprint": snap2["content_hash"],
                        "canvas_inventory_hash": "f" * 64,
                        "confirmed_by": "user",
                    },
                    hdrs,
                )
                self.assertEqual(st, 200)
                self.assertTrue(rec_done["result"].get("reconciled"), rec_done)

                st, state_after = self._get(
                    base, f"/api/live/state?pcb_uuid={urllib.parse.quote(pcb_uuid)}", hdrs
                )
                self.assertIsNone(state_after["frozen"])
            finally:
                httpd.shutdown()
                httpd.server_close()
                backend.cleanup()

    def test_js_multibatch_stop_on_error_and_reconcile_both_copies(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        app_js = (SRC / "layout_polish" / "server" / "static" / "app.js").read_text(encoding="utf-8")
        dist_js = (ROOT / "extensions" / "layout-polish-eext" / "dist" / "index.js").read_text(encoding="utf-8")

        app_fns = "\n\n".join([
            extract(app_js, r"async function liveLinkInventoryHash\("),
            extract(app_js, r"async function executeLiveLinkBatches\("),
            extract(app_js, r"async function executeLiveLinkReconcile\("),
        ])
        dist_fns = "\n\n".join([
            extract(dist_js, r"async function liveLinkInventoryHash\("),
            extract(dist_js, r"async function executeLiveLinkBatches\("),
            extract(dist_js, r"async function executeLiveLinkReconcile\("),
        ])

        harness = r"""
'use strict';
const assert = require('assert');
function canonicalJson(v) { return JSON.stringify(v); }
function errMsg(e) { return e && e.message ? e.message : String(e); }

async function runSuite(label, factory) {
  // 1. Multi-batch sequential execution halts on 2nd batch STATE_UNKNOWN
  {
    const called = [];
    const env = factory({
      onApply: async (ops) => {
        called.push(ops.batch_id);
        if (ops.batch_id === 'b2') return { state: 'STATE_UNKNOWN', error: 'post-verify drift' };
        return { state: 'APPLIED_VERIFIED', counts: { modified: 2, created: 0 } };
      },
      onReconcile: async () => ({ state: 'APPLIED_VERIFIED' }),
      onCapture: async () => ({ snapshot_id: 'snap-after', content_hash: 'h'.repeat(64) }),
    });
    const out = await env.executeLiveLinkBatches({
      request_id: 'r1',
      command: 'selective-fix',
      snapshot_id: 'snap-before',
      canvas_ops_batches: [
        { finding_id: 'f1', canvas_ops: { batch_id: 'b1', total_ops: 2 } },
        { finding_id: 'f2', canvas_ops: { batch_id: 'b2', total_ops: 1 } },
        { finding_id: 'f3', canvas_ops: { batch_id: 'b3', total_ops: 3 } },
      ],
    });
    assert.deepStrictEqual(called, ['b1', 'b2'], label + ': must halt after failing batch b2');
    assert.strictEqual(out.state, 'STATE_UNKNOWN');
    assert.strictEqual(out.ok, false);
    assert.strictEqual(out.batch_results.length, 3);
    assert.strictEqual(out.batch_results[0].state, 'APPLIED_VERIFIED');
    assert.strictEqual(out.batch_results[1].state, 'STATE_UNKNOWN');
    assert.strictEqual(out.batch_results[2].state, 'SKIPPED');
  }

  // 2. All batches verified -> overall APPLIED_VERIFIED
  {
    const called = [];
    const env = factory({
      onApply: async (ops) => {
        called.push(ops.batch_id);
        return { state: 'APPLIED_VERIFIED', counts: { modified: 1, created: 1 } };
      },
      onReconcile: async () => ({ state: 'APPLIED_VERIFIED' }),
      onCapture: async () => ({ snapshot_id: 'snap-after', content_hash: 'h'.repeat(64) }),
    });
    const out = await env.executeLiveLinkBatches({
      request_id: 'r2',
      command: 'selective-fix',
      canvas_ops_batches: [
        { finding_id: 'f1', canvas_ops: { batch_id: 'b1', total_ops: 1 } },
        { finding_id: 'f2', canvas_ops: { batch_id: 'b2', total_ops: 1 } },
      ],
    });
    assert.deepStrictEqual(called, ['b1', 'b2']);
    assert.strictEqual(out.state, 'APPLIED_VERIFIED');
    assert.strictEqual(out.ok, true);
    assert.deepStrictEqual(out.counts, { modified: 2, created: 2 });
  }

  // 3. Reconcile flow aggregates verdicts & emits inventory hash >= 32 chars
  {
    const env = factory({
      onApply: async () => ({ state: 'APPLIED_VERIFIED' }),
      onReconcile: async (ops) => ({ state: ops.batch_id === 'b2' ? 'ROLLBACK_VERIFIED' : 'APPLIED_VERIFIED', reason: ops.batch_id }),
      onCapture: async () => ({ snapshot_id: 'snap-2', content_hash: 'a'.repeat(64) }),
    });
    const mixed = await env.executeLiveLinkReconcile({
      request_id: 'rec-1',
      confirmed_by: 'tester',
      canvas_ops_batches: [
        { canvas_ops: { batch_id: 'b1' } },
        { canvas_ops: { batch_id: 'b2' } },
      ],
    }, 'pcb-uuid-1');
    assert.strictEqual(mixed.state, 'STATE_UNKNOWN', label + ': mixed batch states must remain STATE_UNKNOWN');
    assert.strictEqual(mixed.after_snapshot_id, 'snap-2');
    assert.ok(String(mixed.canvas_inventory_hash).length >= 32);

    const envOk = factory({
      onApply: async () => ({ state: 'APPLIED_VERIFIED' }),
      onReconcile: async () => ({ state: 'APPLIED_VERIFIED' }),
      onCapture: async () => ({ snapshot_id: 'snap-3', content_hash: 'b'.repeat(64) }),
    });
    const okRec = await envOk.executeLiveLinkReconcile({
      request_id: 'rec-2',
      confirmed_by: 'tester',
      canvas_ops: { batch_id: 'b1' },
    }, 'pcb-uuid-1');
    assert.strictEqual(okRec.state, 'APPLIED_VERIFIED');
    assert.strictEqual(okRec.verified, true);
    assert.strictEqual(okRec.after_snapshot_id, 'snap-3');
  }
}

(async () => {
  await runSuite('app.js', (hooks) => {
    const window = {};
    const state = { yolo: true };
    const LiveCanvasBridge = {
      applyCanvasOps: hooks.onApply,
      reconcileLiveBatch: hooks.onReconcile,
    };
    const captureAndUploadLiveSnapshot = hooks.onCapture;
    __APP_FNS__
    return { executeLiveLinkBatches, executeLiveLinkReconcile };
  });
  await runSuite('dist/index.js', (hooks) => {
    const confirm = undefined;
    const liveApplyCanvasOps = hooks.onApply;
    const reconcileLiveBatch = hooks.onReconcile;
    const liveCaptureSnapshot = async () => ({});
    const liveBridgeRequest = hooks.onCapture;
    __DIST_FNS__
    return { executeLiveLinkBatches, executeLiveLinkReconcile };
  });
  console.log('P1_5_JS_OK');
})();
""".replace("__APP_FNS__", app_fns).replace("__DIST_FNS__", dist_fns)

        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "p1_5_js_test.js"
            script.write_text(harness, encoding="utf-8")
            proc = subprocess.run(
                [node, str(script)],
                cwd=ROOT,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("P1_5_JS_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
