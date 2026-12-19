"""Stage 4 permission four modes + experience auto review.

Pins: read_only zero-write, authorized default per-item, auto_review
30-decision unlock across sessions/boards, bucket Beta lower bound
thresholds, rejection freeze, hard list never auto/never learned,
full_access still needs manual switch for hard list, experience
clear/pause, only human decisions learned, basis in audit chain.
"""
from __future__ import annotations
import json, shutil, sys, tempfile, unittest
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from layout_polish import services
from layout_polish.permission_modes import (
    ExperienceStore, beta_lower_bound, bucket_key, evaluate_permission,
    parse_permission_mode)
SAMPLES = ROOT / "samples"

def _seed(store, action, verdict, n, sessions=3, boards=1, decision="approve"):
    for i in range(n):
        store.record_human_decision(
            action_id=action, verdict=verdict, decision=decision,
            session_id=f"s{i % sessions}", board_key=f"b{i % boards}",
            finding_id=f"F{i}", now=1000.0 + i)

class TestExperienceModel(unittest.TestCase):
    def test_beta_lower_bound_thresholds_are_real(self):
        # 10/10 approvals is NOT 0.85 confidence; the bound bites.
        self.assertLess(beta_lower_bound(10, 0), 0.85)
        self.assertGreaterEqual(beta_lower_bound(14, 0), 0.85)
        self.assertLess(beta_lower_bound(20, 0), 0.90)
        self.assertGreaterEqual(beta_lower_bound(21, 0), 0.90)

    def test_unlock_needs_30_and_span(self):
        with tempfile.TemporaryDirectory() as td:
            store = ExperienceStore(Path(td) / "exp.json")
            _seed(store, "silkscreen_move", "FAIL", 29)
            self.assertFalse(store.unlock_status()["unlocked"])
            _seed(store, "silkscreen_move", "FAIL", 1)
            self.assertTrue(store.unlock_status()["unlocked"])
            store2 = ExperienceStore(Path(td) / "exp2.json")
            _seed(store2, "silkscreen_move", "FAIL", 30, sessions=1, boards=1)
            self.assertFalse(store2.unlock_status()["unlocked"])
            store3 = ExperienceStore(Path(td) / "exp3.json")
            _seed(store3, "silkscreen_move", "FAIL", 30, sessions=1, boards=2)
            self.assertTrue(store3.unlock_status()["unlocked"])

    def test_bucket_qualification_and_fallback_reasons(self):
        with tempfile.TemporaryDirectory() as td:
            store = ExperienceStore(Path(td) / "exp.json")
            _seed(store, "silkscreen_move", "FAIL", 30)
            d = evaluate_permission("auto_review", action_id="silkscreen_move",
                                    verdict="FAIL", store=store,
                                    batch_selected=True)
            self.assertTrue(d.allowed, d.reason)
            self.assertEqual(d.basis["decision"], "auto_execute")
            # Different bucket does not inherit experience.
            d2 = evaluate_permission("auto_review", action_id="chamfer_45",
                                     verdict="FAIL", store=store,
                                     batch_selected=True)
            self.assertFalse(d2.allowed)
            self.assertIn("回退逐项", d2.reason)
            self.assertIn("置信下界", d2.reason)

    def test_rejection_freezes_bucket_until_streak(self):
        with tempfile.TemporaryDirectory() as td:
            store = ExperienceStore(Path(td) / "exp.json")
            _seed(store, "silkscreen_move", "FAIL", 30)
            store.record_human_decision(
                action_id="silkscreen_move", verdict="FAIL",
                decision="reject", session_id="s0", board_key="b0", now=2000)
            status = store.bucket_status(bucket_key("silkscreen_move"))
            self.assertTrue(status["frozen"])
            self.assertFalse(status["qualified"])
            _seed(store, "silkscreen_move", "FAIL", 5)
            # Seeded approvals have earlier timestamps but later order;
            # freeze logic is order-based, so streak unfreezes.
            self.assertFalse(store.bucket_status(
                bucket_key("silkscreen_move"))["frozen"])

    def test_hard_list_never_auto_never_learned(self):
        with tempfile.TemporaryDirectory() as td:
            store = ExperienceStore(Path(td) / "exp.json")
            _seed(store, "silkscreen_move", "FAIL", 30)
            for action, verdict in (("agnd_dgnd_connection", "FAIL"),
                                    ("ground_net_merge", "FAIL"),
                                    ("reference_layer_change", "FAIL"),
                                    ("capacitor_value_change", "FAIL"),
                                    ("power_net_change", "FAIL"),
                                    ("gnd_via_landed", "REVIEW"),
                                    ("silkscreen_move", "UNKNOWN")):
                rec = store.record_human_decision(
                    action_id=action, verdict=verdict, decision="approve",
                    session_id="s0", board_key="b0")
                self.assertFalse(rec["recorded"], action)
                for mode in ("auto_review", "full_access"):
                    d = evaluate_permission(mode, action_id=action,
                                            verdict=verdict, store=store,
                                            batch_selected=True)
                    self.assertFalse(d.allowed, (mode, action))
            # Full access + manual switch releases a hard action (FAIL).
            d = evaluate_permission(
                "full_access", action_id="reference_layer_change",
                verdict="FAIL", store=store, batch_selected=True,
                manual_switches=["reference_layer_change"])
            self.assertTrue(d.allowed)
            # Per-item human approval still works in authorized mode.
            d = evaluate_permission(
                "authorized", action_id="gnd_via_landed", verdict="REVIEW",
                store=store, explicit_selected=True)
            self.assertTrue(d.allowed)

    def test_clear_and_pause(self):
        with tempfile.TemporaryDirectory() as td:
            store = ExperienceStore(Path(td) / "exp.json")
            _seed(store, "silkscreen_move", "FAIL", 15)
            store.set_paused("silkscreen_move:low:silkscreen", True)
            status = store.bucket_status(bucket_key("silkscreen_move"))
            self.assertTrue(status["paused"])
            self.assertFalse(status["qualified"])
            out = store.clear("silkscreen_move:low:silkscreen")
            self.assertEqual(out["removed_decisions"], 15)
            self.assertEqual(store.unlock_status()["human_decisions"], 0)

    def test_mode_parsing_fail_closed(self):
        self.assertEqual(parse_permission_mode(None), ("authorized", False))
        self.assertEqual(parse_permission_mode("自动审查"), ("auto_review", True))
        with self.assertRaises(ValueError):
            parse_permission_mode("yolo")

class TestSelectivePermissionGate(unittest.TestCase):
    def test_read_only_zero_write_and_preview(self):
        res = services.run_selective_fix(
            SAMPLES / "usb_hub_board", select_all_fixable=True,
            dry_run=False, permission_mode="read_only")
        self.assertEqual(res["error_code"], "PERMISSION_READ_ONLY")
        self.assertEqual(res["boards"], [])
        res = services.run_selective_fix(
            SAMPLES / "usb_hub_board", select_all_fixable=True,
            dry_run=True, permission_mode="read_only")
        self.assertEqual(res["permission"]["mode"], "read_only")
        self.assertEqual(
            res["boards"][0]["permission_decisions"][0]["basis"]["decision"],
            "read_only_preview")

    def test_auto_review_locked_falls_back_per_item(self):
        with tempfile.TemporaryDirectory() as td:
            res = services.run_selective_fix(
                SAMPLES / "usb_hub_board", select_all_fixable=True,
                dry_run=True, permission_mode="auto_review",
                experience_store=str(Path(td) / "exp.json"))
            board = res["boards"][0]
            self.assertTrue(all(r["status"] == "BLOCKED"
                                for r in board["results"]))
            self.assertIn("自动审查未解锁",
                          board["permission_decisions"][0]["reason"])
            self.assertFalse(res["permission"]["experience"]["unlock"]["unlocked"])

    def test_auto_review_qualified_bucket_executes_batch(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "exp.json"
            _seed(ExperienceStore(path), "silkscreen_move", "FAIL", 30)
            res = services.run_selective_fix(
                SAMPLES / "usb_hub_board", select_all_fixable=True,
                dry_run=True, permission_mode="auto_review",
                experience_store=str(path))
            decisions = res["boards"][0]["permission_decisions"]
            auto = [d for d in decisions
                    if d["basis"].get("decision") == "auto_execute"]
            self.assertTrue(auto)
            self.assertIn("confidence_lb", auto[0]["basis"]["bucket_status"])
            # REVIEW gnd-via items still fall back (hard list).
            blocked = [d for d in decisions if not d["allowed"]]
            self.assertTrue(any("REVIEW" in d["reason"] for d in blocked))

    def test_human_rejection_blocks_and_records(self):
        listed = services.list_findings(SAMPLES / "usb_hub_board")
        fid = next(f["finding_id"] for f in listed["boards"][0]["findings"]
                   if f["fixable"] and f["verdict"] == "FAIL")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "exp.json"
            res = services.run_selective_fix(
                SAMPLES / "usb_hub_board", finding_ids=[fid], dry_run=True,
                permission_mode="authorized", experience_store=str(path),
                human_decisions={fid: "reject"})
            result = res["boards"][0]["results"][0]
            self.assertEqual(result["status"], "BLOCKED")
            self.assertIn("人工已拒绝", result["detail"])
            # Dry-run preview never learns.
            self.assertFalse(path.exists())

    def test_basis_in_audit_hash_chain(self):
        with tempfile.TemporaryDirectory() as td:
            res = services.run_selective_fix(
                SAMPLES / "usb_hub_board", select_all_fixable=True,
                dry_run=True, permission_mode="full_access",
                experience_store=str(Path(td) / "exp.json"),
                audit_log=Path(td) / "audit", audit_entrypoint="test")
            self.assertEqual(res["permission"]["mode"], "full_access")
            log_path = Path(res["audit"]["log_path"])
            events = [json.loads(line) for line in
                      log_path.read_text(encoding="utf-8").splitlines()
                      if line.strip()]
            issued = [e for e in events
                      if e.get("event_type") == "authorization_issued"]
            self.assertTrue(issued)
            perm = issued[-1]["human_authorization"]["permission"]
            self.assertEqual(perm["mode"], "full_access")
            self.assertIn("snapshot_hash", perm["experience"])

    def test_real_execution_records_human_decision_and_audit_basis(self):
        with tempfile.TemporaryDirectory() as td:
            board = Path(td) / "usb_hub_board"
            shutil.copytree(SAMPLES / "usb_hub_board", board)
            listed = services.list_findings(board)
            fid = next(f["finding_id"]
                       for f in listed["boards"][0]["findings"]
                       if f["fixable"] and f["verdict"] == "FAIL"
                       and f["module"] == "M1")
            store_path = Path(td) / "exp.json"
            res = services.run_selective_fix(
                board, finding_ids=[fid], validate=False,
                allow_unvalidated_write=True, permission_mode="authorized",
                permission_session_id="sess-1",
                experience_store=str(store_path),
                audit_log=Path(td) / "audit", audit_entrypoint="test")
            self.assertTrue(res["permission"]["recording_enabled"])
            store = ExperienceStore(store_path)
            self.assertEqual(store.unlock_status()["human_decisions"], 1)
            self.assertEqual(store.unlock_status()["sessions"], 1)
            log_path = Path(res["audit"]["log_path"])
            events = [json.loads(line) for line in
                      log_path.read_text(encoding="utf-8").splitlines()
                      if line.strip()]
            finished = [e for e in events
                        if e.get("event_type") == "execution_finished"]
            self.assertTrue(finished)
            decisions = finished[-1]["boards"][0]["permission_decisions"]
            self.assertEqual(decisions[0]["basis"]["decision"],
                             "human_approve")
            self.assertTrue(decisions[0]["experience_record"]["recorded"])

if __name__ == "__main__":
    unittest.main()
