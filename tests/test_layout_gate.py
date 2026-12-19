"""Stage 3 layout-judgment gate: routing vs layout classification,
impact assessment, hash-bound confirmation (bare boolean insufficient),
unconfirmed layout actions never execute."""
from __future__ import annotations
import sys, unittest
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from layout_polish import services
from layout_polish.layout_gate import assess_layout_gate
from layout_polish.repair_modes import authorize_action, parse_repair_authorization
from layout_polish.selective import Finding
SAMPLES = ROOT / "samples"

def _finding(rule, module="M3", **kw):
    return Finding(finding_id=f"{module}:{rule}:X", module=module, rule=rule,
                   target_ids=kw.pop("target_ids", ("U1", "C1")), title=rule,
                   detail=rule, severity="WARN", fixable=kw.pop("fixable", False),
                   before_state=kw.pop("before_state", {"ic": "U1", "nearest_cap": "C1"}),
                   evidence=kw.pop("evidence", {"power_net": "+3V3", "gnd_net": "GND",
                                                "distance_mm": 8.0, "threshold_mm": 5.0}),
                   **kw)

class TestClassification(unittest.TestCase):
    def test_too_far_is_layout_with_impact(self):
        a = assess_layout_gate(_finding("TOO_FAR"), board_fingerprint="fp1")
        self.assertTrue(a.is_layout_level)
        self.assertEqual(a.classification, "layout")
        self.assertEqual(a.move_designators, ("C1",))
        self.assertIn("+3V3", a.affected_nets)
        self.assertIn("8.00", a.estimated_benefit)
        self.assertTrue(a.risks)
        self.assertTrue(a.requires_confirmation)
        self.assertEqual(len(a.assessment_hash), 64)

    def test_gnd_via_is_routing_unless_no_landing(self):
        f = _finding("GND_VIA_TOO_FAR", fixable=True, fix_command="gnd-vias")
        self.assertEqual(assess_layout_gate(f).classification, "routing")
        landed_false = assess_layout_gate(
            f, repair_evidence={"reason_code": "NO_REF_POUR_LANDING"})
        self.assertTrue(landed_false.is_layout_level)
        self.assertIn("无落同网地平面", landed_false.reasons[0])

    def test_return_broken_layout_only_with_move_candidates(self):
        with_caps = _finding("RETURN_PATH_BROKEN", module="M5",
                             evidence={"related_caps": ["C9"], "gnd_net": "GND"})
        self.assertTrue(assess_layout_gate(with_caps).is_layout_level)
        bare = _finding("RETURN_PATH_BROKEN", module="M5", target_ids=("GND",),
                        before_state={}, evidence={"gnd_net": "GND"})
        a = assess_layout_gate(bare)
        self.assertEqual(a.classification, "topology")
        self.assertFalse(a.is_layout_level)

    def test_hash_binds_board_and_confirmation(self):
        f = _finding("TOO_FAR")
        a1 = assess_layout_gate(f, board_fingerprint="fp1")
        a2 = assess_layout_gate(f, board_fingerprint="fp2")
        self.assertNotEqual(a1.assessment_hash, a2.assessment_hash)
        confirmed = assess_layout_gate(f, board_fingerprint="fp1",
                                       approved_hashes=[a1.assessment_hash])
        self.assertTrue(confirmed.approved)
        self.assertFalse(confirmed.requires_confirmation)
        # Bare boolean does not approve an assessment.
        auth = parse_repair_authorization("auto", "aggressive")
        self.assertFalse(authorize_action(
            "layout_move", auth, layout_gate=a1,
            layout_gate_approved=True).allowed)
        self.assertTrue(authorize_action(
            "layout_move", auth, layout_gate=confirmed).allowed)

class TestSelectiveGate(unittest.TestCase):
    def _too_far(self):
        listed = services.list_findings(SAMPLES / "usb_hub_board")
        for a in listed["boards"][0]["layout_gate_assessments"]:
            if a["rule"] == "TOO_FAR":
                return a
        self.fail("no TOO_FAR assessment")

    def test_unconfirmed_layout_blocked_with_assessment(self):
        a = self._too_far()
        self.assertEqual(a["move_component_count"], 1)
        self.assertTrue(a["affected_nets"])
        res = services.run_selective_fix(
            SAMPLES / "usb_hub_board", finding_ids=[a["finding_id"]],
            dry_run=True, layout_gate_approved=True)  # boolean alone: no
        result = res["boards"][0]["results"][0]
        self.assertEqual(result["status"], "BLOCKED")
        self.assertIn("布局判断门未确认", result["detail"])
        self.assertIn(a["assessment_hash"], result["detail"])
        self.assertIn("预计移动 1 个器件", result["detail"])

    def test_confirmed_hash_still_no_fabricated_repair(self):
        a = self._too_far()
        res = services.run_selective_fix(
            SAMPLES / "usb_hub_board", finding_ids=[a["finding_id"]],
            dry_run=True, repair_mode="auto", auto_level="aggressive",
            layout_gate_approved_hashes=[a["assessment_hash"]])
        board = res["boards"][0]
        self.assertTrue(board["layout_gate_assessments"][0]["approved"])
        result = board["results"][0]
        self.assertEqual(result["status"], "BLOCKED")
        self.assertIn("已确认（评估哈希绑定）", result["detail"])
        self.assertIn("未实现，未执行", result["detail"])

if __name__ == "__main__":
    unittest.main()
