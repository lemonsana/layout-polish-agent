"""Phase 6: module coherence of the Finding data protocol.

Protocol unification only -- professional judgment logic stays per
module. Pins determinism/finding_id stability, duplicate
characterization, alert-class/severity consistency across
M1-M5+S+BOM producers, suggestion-scope traceability, and
contradiction invariants. Mapping table: docs/FINDING-COHERENCE.md.
"""

from __future__ import annotations

import sys
import unittest
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.finding_contract import semantic_fields  # noqa: E402
from layout_polish.parser.eprj3_loader import load_eprj3_project  # noqa: E402
from layout_polish.selective import collect_findings  # noqa: E402

BOARDS = ("usb_hub_board", "stm32f405_board", "current_0_20ma_board")


def _collect(name: str):
    proj = load_eprj3_project(ROOT / "samples" / name)
    return collect_findings(proj.pcbs[0], proj.schematic).findings


class TestCoherence(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.by_board = {name: _collect(name) for name in BOARDS}
        cls.all = [f for fs in cls.by_board.values() for f in fs]

    def test_finding_id_determinism_and_uniqueness(self) -> None:
        for name, findings in self.by_board.items():
            again = _collect(name)
            self.assertEqual([f.finding_id for f in findings],
                             [f.finding_id for f in again], name)
            self.assertEqual(
                [(f.module, f.rule, f.alert_class, f.severity) for f in findings],
                [(f.module, f.rule, f.alert_class, f.severity) for f in again], name)
            ids = [f.finding_id for f in findings]
            self.assertEqual(len(ids), len(set(ids)), name)

    def test_no_exact_cross_module_duplicates(self) -> None:
        # Same object+issue from two modules would be a duplicate;
        # different rules on one object are distinct judgments.
        for name, findings in self.by_board.items():
            keys = Counter((f.rule, f.target_ids, f.title) for f in findings)
            cross = [k for k, v in keys.items() if v > 1 and len(
                {f.module for f in findings
                 if (f.rule, f.target_ids, f.title) == k}) > 1]
            self.assertEqual(cross, [], name)

    def test_same_module_rule_single_alert_class(self) -> None:
        classes: dict[tuple[str, str], set[str]] = defaultdict(set)
        for f in self.all:
            classes[(f.module, f.rule)].add(f.alert_class)
        multi = {k: v for k, v in classes.items() if len(v) > 1}
        self.assertEqual(multi, {})

    def test_severity_mapping_and_d_class_invariants(self) -> None:
        for f in self.all:
            self.assertIn(f.alert_class, "ABCD", f)
            if f.alert_class in "BCD":
                self.assertEqual(f.severity, "WARN", f)
            if f.alert_class == "D":
                self.assertFalse(f.fixable, f)
                self.assertTrue(f.requires_human_review, f)
                self.assertIsNone(f.fix_command, f)
            if f.alert_class == "A" and f.severity != "ERROR":
                # DEF-COH-02: the only documented A/WARN exception.
                self.assertEqual((f.module, f.rule), ("M1", "SILK_OVERLAP"), f)

    def test_observed_rules_are_registered_not_fallback(self) -> None:
        # Every rule the samples produce must have explicit semantics;
        # the D/unknown fallback is for future producers, not current.
        for module, rule in sorted({(f.module, f.rule) for f in self.all}):
            sem = semantic_fields(module, rule)
            self.assertNotIn("规则语义未声明", sem["limitations"][0],
                             (module, rule))

    def test_domain_mixing_registered_b_with_recommendation(self) -> None:
        # DEF-COH-01 regression: measured distance + recommendation
        # must not fall to D/unknown, and the recommendation must
        # survive into evidence (suggestion scope).
        mixes = [f for f in self.by_board["current_0_20ma_board"]
                 if f.rule == "UNIFIED_GND_ANALOG_POWER_MIX"]
        self.assertTrue(mixes)
        for f in mixes:
            self.assertEqual(f.alert_class, "B")
            self.assertTrue(f.requires_human_review)
            self.assertTrue(f.evidence.get("recommendation"), f)
            self.assertIsNotNone(f.evidence.get("distance_mm"), f)
            self.assertEqual(set(f.target_ids),
                             {f.evidence["analog_item"], f.evidence["power_item"]})

    def test_suggestion_scope_traceable(self) -> None:
        for f in self.all:
            self.assertTrue(f.target_ids, f)
            self.assertEqual(f.location.get("target_ids"), list(f.target_ids), f)
            self.assertTrue(f.location.get("pcb_title"), f)
            self.assertIn(f.confidence.get("level"),
                          ("high", "medium", "low", "unknown"), f)
            self.assertTrue(f.confidence.get("basis"), f)
            self.assertTrue(f.limitations, f)
            if f.fixable:
                self.assertIn(f.fix_command, ("silkscreen", "chamfer", "gnd-vias"), f)
                self.assertTrue(f.before_state, f)
            else:
                self.assertTrue(f.unfixable_reason, f)

    def test_cross_module_same_issue_same_class(self) -> None:
        # UNROUTED is A in both M3 and M4; GND-via distance is B in
        # both M3 and M5 (docs/FINDING-COHERENCE.md table).
        self.assertEqual(semantic_fields("M3", "UNROUTED")["alert_class"], "A")
        self.assertEqual(semantic_fields("M4", "UNROUTED")["alert_class"], "A")
        self.assertEqual(semantic_fields("M3", "GND_VIA_TOO_FAR")["alert_class"], "B")
        self.assertEqual(semantic_fields("M5", "FAR_CAP_GND_VIA")["alert_class"], "B")
        self.assertEqual(semantic_fields("BOM", "BOM_GATE_FAIL")["alert_class"], "A")
        self.assertEqual(
            semantic_fields("BOM", "BOM_GATE_UNMEASURED")["alert_class"], "D")
        self.assertEqual(semantic_fields("SCH", "SCH_UNMEASURED")["alert_class"], "D")


if __name__ == "__main__":
    unittest.main()
