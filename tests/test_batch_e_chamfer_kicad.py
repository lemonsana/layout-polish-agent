"""Batch E P2-3/P2-4: chamfer threshold provenance, pour status, KiCad loss."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from layout_polish.optimizers.chamfer import chamfer_pcb  # noqa: E402
from layout_polish.parser.eprj3_loader import PcbModel, TrackSegment, load_eprj3_project  # noqa: E402
from layout_polish.parser.kicad_pcb import parse_kicad_pcb_text  # noqa: E402
from layout_polish.selective import collect_findings  # noqa: E402

KICAD_WITH_ARC = """(kicad_pcb
  (version 20260206)
  (generator "pcbnew")
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
  (net 1 "GND")
  (segment (start 10 10) (end 20 10) (width 0.25) (layer "F.Cu") (net 1))
  (arc (start 20 10) (mid 22 12) (end 20 14) (width 0.25) (layer "F.Cu") (net 1))
  (gr_rect (start 0 0) (end 40 40) (layer "Edge.Cuts") (width 0.1))
)
"""

KICAD_CLEAN = KICAD_WITH_ARC.replace(
    '  (arc (start 20 10) (mid 22 12) (end 20 14) (width 0.25) (layer "F.Cu") (net 1))\n', "")


def _corner_board(**kwargs) -> PcbModel:
    tracks = [
        TrackSegment("L1", "NET_X", 1, 0.0, 0.0, 500.0, 0.0, 10.0),
        TrackSegment("L2", "NET_X", 1, 500.0, 0.0, 500.0, 500.0, 10.0),
    ]
    return PcbModel(pcb_path=Path("/tmp/corner.epcb2"), title="corner",
                    tracks=tracks, nets=["NET_X"], **kwargs)


class TestChamferThreshold(unittest.TestCase):
    def test_default_with_limitation(self) -> None:
        report = chamfer_pcb(_corner_board(), dry_run=True)
        self.assertEqual(report.clearance_threshold_mil, 6.0)
        self.assertEqual(report.clearance_threshold_source, "default")
        self.assertTrue(report.limitations)
        self.assertEqual(report.pour_rebuild_status, "NOT_REQUIRED")

    def test_explicit_and_design_rule(self) -> None:
        explicit = chamfer_pcb(_corner_board(), dry_run=True, min_clearance_mil=9.0)
        self.assertEqual((explicit.clearance_threshold_mil,
                          explicit.clearance_threshold_source), (9.0, "explicit"))
        board = _corner_board(design_rules={"chamfer_clearance_mil": 4.0})
        ruled = chamfer_pcb(board, dry_run=True)
        self.assertEqual((ruled.clearance_threshold_mil,
                          ruled.clearance_threshold_source), (4.0, "design_rule"))

    def test_sample_rules_parsed_not_consumed(self) -> None:
        proj = load_eprj3_project(ROOT / "samples" / "usb_hub_board")
        pcb = proj.pcbs[0]
        safe = [r for r in pcb.design_rules.get("rules", []) if r["category"] == "SAFE"]
        self.assertTrue(safe)
        self.assertTrue(all(r["axis_semantics"] == "unverified_not_consumed" for r in safe))
        report = chamfer_pcb(pcb, dry_run=True)
        self.assertEqual(report.clearance_threshold_source, "default")
        self.assertTrue(any("未消费" in x for x in report.limitations))


class TestKicadLoss(unittest.TestCase):
    def test_valid_arc_converted_no_loss(self) -> None:
        pcb, report = parse_kicad_pcb_text(KICAD_WITH_ARC, source_name="arc.kicad_pcb")
        self.assertEqual(report.converted["arcs"], 1)
        self.assertEqual(len(pcb.arcs), 1)
        self.assertEqual(report.loss_report()["critical_loss_count"], 0)
        collection = collect_findings(pcb)
        self.assertFalse([f for f in collection.findings if f.module == "PARSER"])

    def test_degenerate_arc_loss_critical_and_d_finding(self) -> None:
        bad = KICAD_WITH_ARC.replace("(mid 22 12)", "(mid 20 12)")
        pcb, report = parse_kicad_pcb_text(bad, source_name="bad-arc.kicad_pcb")
        loss = report.loss_report()
        self.assertEqual(loss["critical_loss_count"], 1)
        self.assertLess(loss["parse_coverage_pct"], 100.0)
        self.assertEqual(pcb.parse_loss["critical_loss_count"], 1)
        collection = collect_findings(pcb)
        parser_findings = [f for f in collection.findings if f.module == "PARSER"]
        self.assertEqual(len(parser_findings), 1)
        self.assertEqual(parser_findings[0].alert_class, "D")
        self.assertFalse(parser_findings[0].fixable)

    def test_clean_board_no_downgrade(self) -> None:
        pcb, report = parse_kicad_pcb_text(KICAD_CLEAN, source_name="clean.kicad_pcb")
        self.assertEqual(report.loss_report()["critical_loss_count"], 0)
        collection = collect_findings(pcb)
        self.assertFalse([f for f in collection.findings if f.module == "PARSER"])


if __name__ == "__main__":
    unittest.main()
