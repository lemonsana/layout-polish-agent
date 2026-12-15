"""Batch C tests: persistent audit, verification scope, partial success,
reconcile evidence, concurrency (P1-7..P1-11). Offline only; writes run
exclusively in TemporaryDirectory copies of sample boards."""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish import services
from layout_polish.audit_log import AuditLog
from layout_polish.execution_token import fingerprint_paths
from layout_polish.parser.eprj3_loader import load_eprj3_project
from layout_polish.selective import collect_findings

SAMPLES = ROOT / "samples"


def _hash_tree(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file() and ".layout_polish_backups" not in p.parts
    }


class BatchCTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.td = Path(self._td.name)
        self.addCleanup(self._td.cleanup)
        import os
        self._old_lease_dir = os.environ.get("LAYOUT_POLISH_LEASE_DIR")
        os.environ["LAYOUT_POLISH_LEASE_DIR"] = str(self.td / "leases")

        def _restore_env() -> None:
            if self._old_lease_dir is None:
                os.environ.pop("LAYOUT_POLISH_LEASE_DIR", None)
            else:
                os.environ["LAYOUT_POLISH_LEASE_DIR"] = self._old_lease_dir

        self.addCleanup(_restore_env)

    def copy_board(self, name: str = "usb_hub_board") -> Path:
        dest = self.td / name
        shutil.copytree(SAMPLES / name, dest)
        return dest

    def fixable_m2(self, board: Path) -> str:
        proj = load_eprj3_project(board)
        fc = collect_findings(proj.pcbs[0], proj.schematic)
        m2 = [f for f in fc.findings if f.module == "M2" and f.fixable]
        self.assertEqual(len(m2), 1)
        return m2[0].finding_id


class TestAuditLogUnit(BatchCTestBase):
    def test_hash_chain_and_tamper_detection(self) -> None:
        log = AuditLog(self.td / "audit")
        log.append({"event_type": "execution_started", "request_id": "r1",
                    "project_fingerprint": "fp1", "status": "STARTED"})
        log.append({"event_type": "execution_finished", "request_id": "r1",
                    "project_fingerprint": "fp1", "status": "COMPLETED"})
        # Restart: a fresh instance reads the same history.
        again = AuditLog(self.td / "audit")
        events = again.read_events("fp1")
        self.assertEqual([e["event_type"] for e in events],
                         ["execution_started", "execution_finished"])
        self.assertEqual(events[1]["prev_hash"], events[0]["event_hash"])
        self.assertTrue(again.verify_chain("fp1")["ok"])
        # Tamper with the first line: chain must break.
        path = again.path_for("fp1")
        lines = path.read_text(encoding="utf-8").splitlines()
        first = json.loads(lines[0])
        first["status"] = "FORGED"
        lines[0] = json.dumps(first, ensure_ascii=False, sort_keys=True)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        verdict = again.verify_chain("fp1")
        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["broken_at"], 0)

    def test_secrets_and_content_never_logged(self) -> None:
        log = AuditLog(self.td / "audit")
        log.append({
            "event_type": "execution_started", "request_id": "r2",
            "project_fingerprint": "fp2",
            "execution_token": "SECRET-TOKEN-VALUE",
            "api_key": "sk-secret",
            "canvas_ops": {"create_lines": [{"x": 1}]},
            "execution_token_hash": "abc123",
        })
        raw = log.path_for("fp2").read_text(encoding="utf-8")
        self.assertNotIn("SECRET-TOKEN-VALUE", raw)
        self.assertNotIn("sk-secret", raw)
        self.assertNotIn("create_lines", raw)
        self.assertIn("abc123", raw)

    def test_retention_never_deletes_unreconciled(self) -> None:
        log = AuditLog(self.td / "audit", retention_days=180)
        old = time.time() - 200 * 86400
        log.append({"event_type": "execution_finished", "request_id": "done",
                    "project_fingerprint": "old-done", "status": "COMPLETED",
                    "at": old})
        log.append({"event_type": "execution_finished", "request_id": "stuck",
                    "project_fingerprint": "old-stuck", "status": "STATE_UNKNOWN",
                    "reconcile_required": True, "at": old})
        for fp in ("old-done", "old-stuck"):
            path = log.path_for(fp)
            import os
            os.utime(path, (old, old))
        removed = log.prune()
        self.assertEqual(len(removed), 1)
        self.assertFalse(log.path_for("old-done").exists())
        self.assertTrue(log.path_for("old-stuck").exists())


class TestAuditLogSelective(BatchCTestBase):
    def test_selective_fix_writes_audit_trail(self) -> None:
        board = self.copy_board()
        target = self.fixable_m2(board)
        audit_dir = self.td / "audit"
        preview = services.run_selective_fix(
            board, dry_run=True, validate=False, allow_unvalidated_write=True,
            finding_ids=[target],
            audit_log=AuditLog(audit_dir), audit_entrypoint="test")
        token = preview["execution_token"]
        res = services.run_selective_fix(
            board, validate=False, allow_unvalidated_write=True,
            finding_ids=[target], request_id="audit-1",
            execution_token=token, require_execution_token=True,
            audit_log=AuditLog(audit_dir), audit_entrypoint="test")
        self.assertTrue(res["boards"][0]["ok"], res)
        fp = res["audit"]["project_fingerprint"]
        # Restart read: history survives process boundaries.
        events = AuditLog(audit_dir).read_events(fp)
        types = [e["event_type"] for e in events]
        self.assertIn("authorization_issued", types)
        self.assertIn("execution_started", types)
        self.assertIn("execution_finished", types)
        finished = [e for e in events if e["event_type"] == "execution_finished"][-1]
        self.assertEqual(finished["request_id"], "audit-1")
        self.assertEqual(finished["finding_ids"], [target])
        self.assertTrue(finished["execution_token_hash"])
        summary = finished["boards"][0]
        self.assertTrue(summary["snapshot_path"])
        self.assertNotEqual(summary["sha256_before"], summary["sha256_after"])
        self.assertTrue(summary["field_diff"])
        raw = AuditLog(audit_dir).path_for(fp).read_text(encoding="utf-8")
        self.assertNotIn(token, raw)
        self.assertTrue(AuditLog(audit_dir).verify_chain(fp)["ok"])

    def test_unwritable_audit_log_refuses_zero_write(self) -> None:
        board = self.copy_board()
        target = self.fixable_m2(board)
        before = _hash_tree(board)
        blocker = self.td / "not-a-dir"
        blocker.write_text("x", encoding="utf-8")
        res = services.run_selective_fix(
            board, validate=False, allow_unvalidated_write=True,
            finding_ids=[target], request_id="audit-2",
            audit_log=AuditLog(blocker / "audit"), audit_entrypoint="test")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error_code"], "AUDIT_LOG_UNAVAILABLE")
        self.assertEqual(_hash_tree(board), before)

    def test_two_runs_distinguishable(self) -> None:
        board = self.copy_board()
        target = self.fixable_m2(board)
        audit_dir = self.td / "audit"
        first = services.run_selective_fix(
            board, validate=False, allow_unvalidated_write=True,
            finding_ids=[target], request_id="run-a",
            audit_log=AuditLog(audit_dir), audit_entrypoint="test")
        fp = first["audit"]["project_fingerprint"]
        # Second run on the fixed board: fingerprint changed, new file.
        res2 = services.run_selective_fix(
            board, dry_run=True, select_all_fixable=True,
            audit_log=AuditLog(audit_dir), audit_entrypoint="test")
        self.assertNotEqual(res2["audit"]["project_fingerprint"], fp)
        files = list(audit_dir.glob("*.jsonl"))
        self.assertGreaterEqual(len(files), 2)

    def test_consecutive_repairs_form_continuous_project_stream_and_cli_verifies(self) -> None:
        import io
        from contextlib import redirect_stdout
        from layout_polish.cli import main as cli_main

        board = self.copy_board()
        m2_id = self.fixable_m2(board)
        audit_dir = self.td / "audit"
        log = AuditLog(audit_dir)

        # Repair #1: chamfer (modifies PCB -> fp1)
        run1 = services.run_selective_fix(
            board, validate=False, allow_unvalidated_write=True,
            finding_ids=[m2_id], request_id="stream-r1",
            audit_log=log, audit_entrypoint="test",
        )
        self.assertTrue(run1["boards"][0]["ok"], run1)
        fp1 = run1["audit"]["project_fingerprint"]
        stream = run1["audit"]["project_stream"]
        self.assertTrue(stream.startswith("proj_"))

        # Repair #2: silkscreen (modifies PCB again -> fp2 != fp1, SAME project_stream)
        proj = load_eprj3_project(board)
        fc = collect_findings(proj.pcbs[0], proj.schematic)
        m1_id = next(f.finding_id for f in fc.findings if f.module == "M1" and f.fixable)
        run2 = services.run_selective_fix(
            board, validate=False, allow_unvalidated_write=True,
            finding_ids=[m1_id], request_id="stream-r2",
            audit_log=log, audit_entrypoint="test",
        )
        self.assertTrue(run2["boards"][0]["ok"], run2)
        fp2 = run2["audit"]["project_fingerprint"]
        self.assertNotEqual(fp2, fp1)
        self.assertEqual(run2["audit"]["project_stream"], stream)

        # Cross-shard continuous stream verification
        history = AuditLog(audit_dir).read_project_history(stream)
        self.assertGreaterEqual(len(history), 4)
        self.assertEqual([e["stream_seq"] for e in history], list(range(1, len(history) + 1)))
        for idx in range(1, len(history)):
            self.assertEqual(history[idx]["prev_stream_event_hash"], history[idx - 1]["event_hash"])
        verdict = AuditLog(audit_dir).verify_project_chain(stream)
        self.assertTrue(verdict["ok"], verdict)
        self.assertGreaterEqual(verdict["shards"], 2)

        # CLI audit-log verify / show / list
        buf_v = io.StringIO()
        with redirect_stdout(buf_v):
            rc_v = cli_main(["audit-log", "verify", str(board), "--audit-dir", str(audit_dir)])
        self.assertEqual(rc_v, 0)
        self.assertTrue(json.loads(buf_v.getvalue())["ok"])

        buf_s = io.StringIO()
        with redirect_stdout(buf_s):
            rc_s = cli_main(["audit-log", "show", str(board), "--audit-dir", str(audit_dir)])
        self.assertEqual(rc_s, 0)
        self.assertEqual(json.loads(buf_s.getvalue())["total_events"], len(history))

        buf_l = io.StringIO()
        with redirect_stdout(buf_l):
            rc_l = cli_main(["audit-log", "list", "--audit-dir", str(audit_dir)])
        self.assertEqual(rc_l, 0)
        self.assertGreaterEqual(json.loads(buf_l.getvalue())["shard_count"], 2)

        # Deleting shard #1 breaks cross-shard stream continuity -> detected by verify & CLI exit 1
        AuditLog(audit_dir).path_for(fp1).unlink()
        broken = AuditLog(audit_dir).verify_project_chain(stream)
        self.assertFalse(broken["ok"])
        self.assertEqual(broken["reason"], "stream_seq_gap")

        buf_bad = io.StringIO()
        with redirect_stdout(buf_bad):
            rc_bad = cli_main(["audit-log", "verify", str(board), "--audit-dir", str(audit_dir)])
        self.assertEqual(rc_bad, 1)
        self.assertFalse(json.loads(buf_bad.getvalue())["ok"])


class TestVerificationScope(BatchCTestBase):
    def test_scope_never_claims_drc_or_connectivity(self) -> None:
        from layout_polish.verification import verification_scope
        scope = verification_scope("APPLIED_VERIFIED", format_validation="lceda-pro")
        self.assertEqual(scope["label"], "APPLIED_VERIFIED_LOCAL")
        self.assertEqual(scope["levels"]["format"], "verified")
        for level in ("connectivity", "drc", "electrical_function"):
            self.assertEqual(scope["levels"][level], "not_verified")
            self.assertIn(level, scope["not_verified"])
        # Only explicit external evidence may raise them.
        raised = verification_scope("APPLIED_VERIFIED", drc_verified=True)
        self.assertEqual(raised["levels"]["drc"], "verified")

    def test_selective_result_carries_scope_everywhere(self) -> None:
        board = self.copy_board()
        target = self.fixable_m2(board)
        res = services.run_selective_fix(
            board, validate=False, allow_unvalidated_write=True,
            finding_ids=[target], request_id="scope-1")
        item = res["boards"][0]["results"][0]
        self.assertIn(item["status"], ("APPLIED_VERIFIED", "APPLIED_UNVERIFIED_FORMAT"))
        self.assertEqual(item["verification_scope"]["label"],
                         "APPLIED_VERIFIED_LOCAL_FORMAT_UNVERIFIED")
        self.assertIn("drc", item["not_verified"])
        self.assertIn("connectivity", res["not_verified"])
        self.assertNotEqual(res["verification_scope"]["levels"]["drc"], "verified")

    def test_frontend_copies_carry_not_verified(self) -> None:
        for rel in ("src/layout_polish/server/static/app.js",
                    "extensions/layout-polish-eext/dist/index.js",
                    "extensions/layout-polish-eext/iframe/index.html"):
            text = (ROOT / rel).read_text(encoding="utf-8", errors="ignore")
            self.assertIn("not_verified", text, rel)
            self.assertIn("APPLIED_VERIFIED_LOCAL", text, rel)


class TestPartialSuccess(BatchCTestBase):
    def _run_with_fake_board(self, board, *, keep=False, violation=False):
        target = self.fixable_m2(board)
        pcb_file = load_eprj3_project(board).pcbs[0].pcb_path
        before = hashlib.sha256(Path(pcb_file).read_bytes()).hexdigest()
        from layout_polish import service_selective
        orig = service_selective._run_selective_board

        def fake(pcb, schematic, **kwargs):
            # Simulate: first batch wrote, second batch failed.
            Path(pcb.pcb_path).write_bytes(Path(pcb.pcb_path).read_bytes() + b"\n")
            return {
                "pcb_title": pcb.title, "ok": False,
                "authorization_violation": violation,
                "results": [
                    {"finding_id": target, "status": "APPLIED_VERIFIED",
                     "detail": "ok", "batch": "chamfer"},
                    {"finding_id": "M1:fake", "status": "FAILED",
                     "detail": "boom", "batch": "silkscreen"},
                ],
                "batches": [], "applied_actions": [],
            }

        service_selective._run_selective_board = fake
        try:
            res = services.run_selective_fix(
                board, validate=False, allow_unvalidated_write=True,
                finding_ids=[target], request_id="txn-1",
                keep_partial_success=keep)
        finally:
            service_selective._run_selective_board = orig
        after = hashlib.sha256(Path(pcb_file).read_bytes()).hexdigest()
        return res, before, after, target

    def test_mid_batch_failure_rolls_back_whole_transaction(self) -> None:
        board = self.copy_board()
        res, before, after, target = self._run_with_fake_board(board)
        self.assertEqual(after, before)
        self.assertFalse(res["ok"])
        self.assertEqual(res["transaction"]["state"], "ROLLED_BACK")
        self.assertEqual(res["transaction"]["rolled_back"], [target])
        self.assertEqual(res["boards"][0]["results"][0]["status"], "ROLLED_BACK")
        self.assertTrue(res["transaction"]["manifest"][0]["backup_path"])

    def test_keep_partial_only_when_declared_up_front(self) -> None:
        board = self.copy_board()
        res, before, after, target = self._run_with_fake_board(board, keep=True)
        self.assertNotEqual(after, before)
        self.assertEqual(res["transaction"]["state"], "PARTIAL_SUCCESS_KEPT")
        self.assertEqual(res["transaction"]["applied"], [target])
        self.assertFalse(res["ok"])

    def test_authorization_violation_rolls_back(self) -> None:
        board = self.copy_board()
        res, before, after, _t = self._run_with_fake_board(board, violation=True)
        self.assertEqual(after, before)
        self.assertEqual(res["transaction"]["state"], "ROLLED_BACK")


class TestConcurrency(BatchCTestBase):
    def test_lease_busy_and_expired_never_auto_takeover(self) -> None:
        from layout_polish.write_lease import (
            LeaseBusy, LeaseExpiredUnknown, acquire_lease,
        )
        lease = acquire_lease("proj-a", holder="cli")
        with self.assertRaises(LeaseBusy):
            acquire_lease("proj-a", holder="studio")
        lease.release()
        again = acquire_lease("proj-a", holder="studio", ttl_seconds=-1)
        # Expired lease file remains: next acquirer must not take over.
        with self.assertRaises(LeaseExpiredUnknown):
            acquire_lease("proj-a", holder="mcp")
        again.release()

    def test_duplicate_request_id_never_executes_twice(self) -> None:
        board = self.copy_board()
        target = self.fixable_m2(board)
        first = services.run_selective_fix(
            board, validate=False, allow_unvalidated_write=True,
            finding_ids=[target], request_id="dup-1")
        self.assertTrue(first["boards"][0]["ok"], first)
        pcb_file = load_eprj3_project(board).pcbs[0].pcb_path
        after_first = hashlib.sha256(Path(pcb_file).read_bytes()).hexdigest()
        second = services.run_selective_fix(
            board, validate=False, allow_unvalidated_write=True,
            finding_ids=[target], request_id="dup-1")
        self.assertTrue(second.get("idempotent_replay"))
        self.assertEqual(
            hashlib.sha256(Path(pcb_file).read_bytes()).hexdigest(), after_first)

    def test_in_progress_claim_blocks_duplicate(self) -> None:
        from layout_polish.write_lease import claim_request
        claim, existing = claim_request("req-x|proj|M2:1|False")
        self.assertIsNotNone(claim)
        self.assertIsNone(existing)
        claim2, existing2 = claim_request("req-x|proj|M2:1|False")
        self.assertIsNone(claim2)
        self.assertEqual(existing2["state"], "IN_PROGRESS")
        claim.finish({"ok": True})
        _c, existing3 = claim_request("req-x|proj|M2:1|False")
        self.assertEqual(existing3["state"], "COMPLETED")

    def test_same_board_second_live_batch_queued_not_claimed(self) -> None:
        from layout_polish.server.live_link import LiveLinkStore
        store = LiveLinkStore(self.td / "link")
        store.submit_request(request_id="r1", kind="apply", pcb_uuid="pcb-1",
                             snapshot_id="s1",
                             canvas_ops={"batch_id": "b1"})
        active = store.active_apply("pcb-1")
        self.assertIsNotNone(active)
        self.assertEqual(active["canvas_ops"]["batch_id"], "b1")
        self.assertIsNone(store.active_apply("pcb-2"))
        store.submit_request(request_id="r2", kind="apply", pcb_uuid="pcb-1",
                             snapshot_id="s1",
                             canvas_ops={"batch_id": "b2"})
        claimed = store.poll_requests("pcb-1")
        self.assertEqual([c["request_id"] for c in claimed], ["r1"])


class TestReconcileEvidence(BatchCTestBase):
    def _store(self):
        from types import SimpleNamespace
        from layout_polish.server.live_state import LiveStateStore
        snaps = {
            "snap-1": SimpleNamespace(created_at=time.time() + 100,
                                      active_pcb_uuid="pcb-1",
                                      content_hash="b" * 64),
            "snap-wrong": SimpleNamespace(created_at=time.time() + 100,
                                          active_pcb_uuid="pcb-OTHER",
                                          content_hash="b" * 64),
        }
        store = LiveStateStore(base_dir=self.td / "state",
                               snapshot_getter=snaps.get)
        store.record_batch("b1", "pcb-1", "a" * 64, "STATE_UNKNOWN", {})
        store.freeze("pcb-1", "b1", "unknown")
        return store

    def _ev(self, **kw):
        from layout_polish.server.live_state import build_reconcile_evidence
        base = dict(pcb_uuid="pcb-1", batch_id="b1", ops_hash="a" * 64,
                    canvas_inventory_hash="c" * 64, snapshot_id="snap-1",
                    before_fingerprint="d" * 64, after_fingerprint="b" * 64,
                    confirmed_by="user")
        base.update(kw)
        return build_reconcile_evidence(**base)

    def test_no_evidence_token_holder_cannot_unfreeze(self) -> None:
        store = self._store()
        res = store.reconcile("pcb-1", "snap-1", "user")
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "RECONCILE_EVIDENCE_INCOMPLETE")
        self.assertIn("ops_hash", res["missing"])
        self.assertIsNotNone(store.get_frozen("pcb-1"))

    def test_wrong_board_snapshot_rejected(self) -> None:
        store = self._store()
        res = store.reconcile("pcb-1", "snap-wrong", "user",
                              evidence=self._ev(snapshot_id="snap-wrong"))
        self.assertFalse(res["ok"])
        self.assertIn("snapshot_board_identity", res["missing"])
        self.assertIsNotNone(store.get_frozen("pcb-1"))

    def test_wrong_ops_hash_and_replay(self) -> None:
        store = self._store()
        res = store.reconcile("pcb-1", "snap-1", "user",
                              evidence=self._ev(ops_hash="e" * 64))
        self.assertFalse(res["ok"])
        self.assertIn("ops_hash_mismatch", res["missing"])
        ok = store.reconcile("pcb-1", "snap-1", "user", evidence=self._ev())
        self.assertTrue(ok["ok"], ok)
        self.assertIsNone(store.get_frozen("pcb-1"))
        replay = store.reconcile("pcb-1", "snap-1", "user", evidence=self._ev())
        self.assertFalse(replay["ok"])

    def test_poll_rechecks_freeze(self) -> None:
        from layout_polish.server.app import BridgeBackend
        backend = BridgeBackend(live_snapshot_dir=self.td / "snap")
        backend.live_link.submit_request(
            request_id="r1", kind="apply", pcb_uuid="pcb-1",
            snapshot_id="s1", canvas_ops={"batch_id": "b1"})
        backend.live_state_store.freeze("pcb-1", "b1", "unknown")
        res = backend.live_link_poll_requests("pcb-1")
        self.assertEqual(res["requests"], [])
        self.assertEqual(res["error_code"], "BOARD_FROZEN")


if __name__ == "__main__":
    unittest.main()
