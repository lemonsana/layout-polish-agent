"""P2: constraint-sheet coverage gaps + DS auto-fix gate.

Four sheet states (valid / missing / conflicting / mismatched) must all
be explicit: covered entries carry datasheet revision, gaps are named
findings/report fields, conflicts refuse loudly at load.  DS findings
are never auto-fixable (no safe fixer), whatever fix_permission says.
"""

from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.checkers.constraint_sheet import (
    BUNDLED_SHEETS_DIR,
    ConstraintSheet,
    ConstraintSheetError,
    ConstraintSheetStore,
    assess_constraint_coverage,
)
from layout_polish.parser.eprj3_loader import ComponentItem, PadWorld, PcbModel
from layout_polish.selective import Finding, collect_findings

STORE = ConstraintSheetStore.load_bundled()
MP1584 = json.loads((BUNDLED_SHEETS_DIR / "mp1584en.json").read_text(encoding="utf-8"))


def _sheet(mutator=None) -> ConstraintSheet:
    raw = copy.deepcopy(MP1584)
    if mutator:
        mutator(raw)
    return ConstraintSheet.from_dict(raw)


class TestCoverageStates(unittest.TestCase):
    def test_valid_sheet_covered_with_revision(self):
        cov = assess_constraint_coverage(STORE, [("U1", "MP1584EN")])
        self.assertTrue(cov["enabled"])
        self.assertEqual(cov["covered_count"], 1)
        self.assertEqual(cov["gap_count"], 0)
        entry = cov["covered"][0]
        self.assertEqual(entry["mpn"], "MP1584EN")
        self.assertTrue(entry["datasheet_revision"])
        self.assertGreater(entry["provenance"]["A"] + entry["provenance"]["B"], 0)

    def test_missing_sheets_not_loaded_is_gap_not_silent(self):
        cov = assess_constraint_coverage(None, [("U1", "MP1584EN")])
        self.assertFalse(cov["enabled"])
        self.assertEqual([g["reason"] for g in cov["gaps"]], ["sheets_not_loaded"])

    def test_mismatched_model_and_unknown_model_are_gaps(self):
        cov = assess_constraint_coverage(
            STORE, [("U1", "SY8089"), ("U2", None), ("U3", "AMS1117-5.0")])
        self.assertEqual(cov["covered_count"], 0)
        self.assertEqual(
            {g["designator"]: g["reason"] for g in cov["gaps"]},
            {"U1": "no_sheet_for_model", "U2": "model_unknown",
             "U3": "no_sheet_for_model"})  # 5.0V variant must not match 3.3 sheet

    def test_conflicting_revisions_refuse_loudly(self):
        other = _sheet(lambda r: r["datasheet"].update(revision="Rev. 9.9"))
        with self.assertRaises(ConstraintSheetError):
            ConstraintSheetStore(sheets=[_sheet(), other])

    def test_disabled_and_c_only_sheets_are_evidence_gaps(self):
        disabled = ConstraintSheetStore(sheets=[
            _sheet(lambda r: [c.update(enabled=False) for c in r["constraints"]])])
        cov = assess_constraint_coverage(disabled, [("U1", "MP1584EN")])
        self.assertEqual([g["reason"] for g in cov["gaps"]],
                         ["sheet_no_enabled_constraints"])

        def to_c(raw):
            for c in raw["constraints"]:
                c["provenance"] = "C"
                c.pop("original_evidence", None)
                c["constraint_type"] = "ADVISORY"
        c_only = ConstraintSheetStore(sheets=[_sheet(to_c)])
        cov = assess_constraint_coverage(c_only, [("U1", "MP1584EN")])
        self.assertEqual([g["reason"] for g in cov["gaps"]],
                         ["evidence_insufficient_c_only"])
        self.assertEqual(cov["covered_count"], 0)


class TestDsAutoFixGate(unittest.TestCase):
    def test_ds_finding_never_fixable_even_auto_fix_allowed(self):
        f = Finding(
            finding_id="DS:DS_BOOTSTRAP_CAP_MISSING:U1", module="DS",
            rule="DS_BOOTSTRAP_CAP_MISSING", target_ids=("U1",),
            title="t", detail="d", severity="ERROR", fixable=True,
            fix_command="gnd-vias", constraint_type="MANDATORY",
            fix_permission="AUTO_FIX_ALLOWED")
        self.assertFalse(f.fixable)
        self.assertIsNone(f.fix_command)
        self.assertIn("人工复核", f.unfixable_reason)

    def test_ds_rule_under_m5_module_also_gated(self):
        f = Finding(
            finding_id="M5:DS_INDUCTOR_VALUE:U1", module="M5",
            rule="DS_INDUCTOR_VALUE", target_ids=("U1",),
            title="t", detail="d", severity="ERROR", fixable=True,
            fix_command="gnd-vias", constraint_type="MANDATORY",
            fix_permission="AUTO_FIX_ALLOWED")
        self.assertFalse(f.fixable)
        self.assertIsNone(f.fix_command)

    def test_non_ds_fixable_unchanged(self):
        f = Finding(
            finding_id="M3:GND_VIA_TOO_FAR:C1", module="M3",
            rule="GND_VIA_TOO_FAR", target_ids=("C1",),
            title="t", detail="d", severity="WARN", fixable=True,
            fix_command="gnd-vias", alert_class="B")
        self.assertTrue(f.fixable)


class TestDsOnlyModulePath(unittest.TestCase):
    """Regression: DS-only collect_findings used a nonexistent
    ``store.lookup`` and always failed as MODULE_EXECUTION_FAILED."""

    def _pcb(self) -> PcbModel:
        pads = [PadWorld(component_id="u1", designator="U1", pad_id=f"p{i}",
                         pad_num=str(i), net_name=net, layer_id=1,
                         x=100.0 * i, y=0.0, width=20.0, height=20.0)
                for i, net in enumerate(["SW", "EN", "COMP", "FB", "GND",
                                         "FREQ", "VIN", "BST"], start=1)]
        comp = ComponentItem(
            comp_id="u1", designator="U1", footprint_uuid="", layer_id=1,
            x=400.0, y=0.0, angle=0.0,
            attrs={"Manufacturer Part": "MP1584EN"}, pads=pads)
        other = ComponentItem(
            comp_id="u2", designator="U2", footprint_uuid="", layer_id=1,
            x=900.0, y=0.0, angle=0.0,
            attrs={"Manufacturer Part": "SY8089"}, pads=[])
        return PcbModel(
            pcb_path=Path("synthetic.epcb2"), title="Synthetic",
            nets=["SW", "EN", "COMP", "FB", "GND", "FREQ", "VIN", "BST"],
            board_outline=[["R", 0, 1000, 1000, 1000, 0, 0]],
            pours=[], vias=[], tracks=[],
            components={"u1": comp, "u2": other})

    def test_ds_only_runs_and_reports_gap(self):
        coll = collect_findings(self._pcb(), None, modules=["DS"],
                                constraint_sheets=STORE)
        rules = [f.rule for f in coll.findings]
        self.assertNotIn("MODULE_EXECUTION_FAILED", rules)
        gaps = [f for f in coll.findings if f.rule == "DS_COVERAGE_GAP"]
        self.assertEqual([g.target_ids for g in gaps], [("U2",)])
        self.assertEqual(gaps[0].verdict, "UNKNOWN")
        self.assertTrue(gaps[0].requires_human_review)
        self.assertFalse(gaps[0].fixable)
        self.assertEqual(coll.module_statuses["DS"]["status"], "EXECUTED")

    def test_ds_requested_without_sheets_is_missing_dependency(self):
        coll = collect_findings(self._pcb(), None, modules=["DS"])
        self.assertEqual(coll.module_statuses["DS"]["status"],
                         "MISSING_DEPENDENCY")
        self.assertEqual(
            [f for f in coll.findings if f.rule.startswith("DS_")], [])


if __name__ == "__main__":
    unittest.main()
