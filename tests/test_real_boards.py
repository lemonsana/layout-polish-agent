"""Runnable verification tests against 3 real `.eprj3` hardware boards.

Run with standard library only:
    PYTHONPATH=src python -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.agent.recommender import build_board_recommendations
from layout_polish.checkers.decoupling import check_decoupling
from layout_polish.checkers.diff_pair import audit_diff_pairs, check_diff_pairs
from layout_polish.checkers.ground_plane import check_ground_system
from layout_polish.checkers.right_angle import check_right_angles
from layout_polish.optimizers.chamfer import chamfer_pcb
from layout_polish.optimizers.silkscreen import audit_silkscreen
from layout_polish.parser.eprj3_loader import load_eprj3_project
from layout_polish.report.svg_renderer import render_board_svg


class TestRealEprj3Boards(unittest.TestCase):
    def test_case_1_stm32f405_board(self) -> None:
        """Case 1: STM32F405 dev board — silkscreen, right-angle, decoupling, USB diff pair, GND pours."""
        proj = load_eprj3_project(ROOT / "samples" / "stm32f405_board")
        self.assertEqual(proj.name, "stm32f405_board")
        self.assertEqual(len(proj.pcbs), 1)
        pcb = proj.pcbs[0]
        self.assertGreaterEqual(len(pcb.components), 60)
        self.assertGreaterEqual(len(pcb.tracks), 900)

        silk = audit_silkscreen(pcb)
        self.assertGreater(len(silk.pad_overlaps) + len(silk.silk_overlaps), 0)

        angles = check_right_angles(pcb)
        self.assertGreater(len(angles), 0)

        diffs = check_diff_pairs(pcb)
        usb_pairs = [d for d in diffs if d.pos_net == "USB_D+" and d.neg_net == "USB_D-"]
        self.assertEqual(len(usb_pairs), 1)
        self.assertEqual(usb_pairs[0].status, "OK")
        self.assertEqual(usb_pairs[0].skew_threshold_mm, 2.0)
        self.assertIsNotNone(usb_pairs[0].coupling)

        # P1 footprint outline regression: all components carry world-space footprint graphics/bbox
        outlined = [c for c in pcb.components.values() if c.outline_bbox is not None]
        self.assertEqual(len(outlined), len(pcb.components))
        l1 = next(c for c in pcb.components.values() if c.designator == "L1")
        assert l1.outline_bbox is not None
        self.assertGreater(l1.outline_bbox[3] - l1.outline_bbox[1], 150.0)

        gnd = check_ground_system(pcb)
        self.assertIn("GND", gnd.ground_nets)
        self.assertGreaterEqual(len(gnd.ground_pours_by_layer), 2)

    def test_case_2_current_0_20ma_mixed_signal_board(self) -> None:
        """Case 2: 0-20mA mixed-signal board — analog/digital board parsing, silkscreen & corner checks."""
        proj = load_eprj3_project(ROOT / "samples" / "current_0_20ma_board")
        self.assertEqual(proj.name, "current_0_20ma_board")
        pcb = proj.pcbs[0]
        self.assertGreaterEqual(len(pcb.components), 70)

        silk = audit_silkscreen(pcb)
        self.assertGreater(len(silk.pad_overlaps), 0)
        self.assertEqual(len(silk.non_standard_angles), 0)  # P1-5 cardinal orientations standard

        angles = check_right_angles(pcb)
        self.assertGreater(len(angles), 0)

        decouple = check_decoupling(pcb)
        self.assertIsInstance(decouple, list)

        # P1 footprint outline & M4 coupling regression on mixed-signal board
        self.assertEqual(sum(1 for c in pcb.components.values() if c.outline_bbox is not None), len(pcb.components))
        diff_res = audit_diff_pairs(pcb, schematic=proj.schematic)
        self.assertEqual(len(diff_res.pairs), 1)
        self.assertIsNotNone(diff_res.pairs[0].coupling)

    def test_case_3_usb_hub_multi_diff_pair_board(self) -> None:
        """Case 3: USB Hub test board — detects 5 USB differential pairs and flags >2mm length skew."""
        proj = load_eprj3_project(ROOT / "samples" / "usb_hub_board")
        self.assertEqual(proj.name, "usb_hub_board")
        pcb = proj.pcbs[0]

        diffs = check_diff_pairs(pcb, warn_skew_mm=2.0)
        self.assertGreaterEqual(len(diffs), 5)
        warn_pairs = [d for d in diffs if d.status == "WARN"]
        self.assertGreaterEqual(len(warn_pairs), 2)

        decouple = check_decoupling(pcb, max_dist_mm=5.0)
        self.assertGreater(len(decouple), 0)

        # P1 copper ARC, M4 coupling + SVG rendering, and M2 affected_pours regression on usb_hub_board
        self.assertGreaterEqual(len(pcb.arcs), 1)
        self.assertGreater(pcb.arcs[0].arc_length, 200.0)
        self.assertTrue(any(t.is_arc and t.source_arc_id == pcb.arcs[0].arc_id for t in pcb.tracks))

        diff_res = audit_diff_pairs(pcb, schematic=proj.schematic)
        dp2 = next(p for p in diff_res.pairs if p.pos_net == "DP2" and p.neg_net == "DM2")
        recs = build_board_recommendations({"M4_diff_pairs": [p.to_dict() for p in diff_res.pairs]})
        self.assertIn("超出阈值 6.757 mm", recs[0]["title"])
        self.assertIn("DP2/DM2", recs[0]["reason"])
        self.assertIn("8.757 mm", recs[0]["reason"])
        self.assertIn("阈值 2 mm", recs[0]["reason"])
        self.assertIsNotNone(dp2.coupling)
        assert dp2.coupling is not None
        self.assertEqual(dp2.coupling.coupling_status, "WARN")
        self.assertGreaterEqual(len(dp2.coupling.decoupled_segments), 1)

        svg = render_board_svg(pcb, diff_audit=diff_res)
        self.assertIn('data-primitive="arc"', svg)
        self.assertIn('data-m4-kind="decoupled"', svg)

        ch_dry = chamfer_pcb(pcb, dry_run=True)
        self.assertEqual(len(ch_dry.applied), 1)
        self.assertTrue(ch_dry.rebuild_pour_required)
        self.assertTrue(any(p.net_name == "GND" and p.layer_id == 2 for p in ch_dry.affected_pours))

    def test_diff_advice_uses_each_limit_and_separates_unrouted(self) -> None:
        pairs = [
            dict(status="WARN", pos_net="A+", neg_net="A-", skew_mm=11, skew_threshold_mm=10),
            dict(status="WARN", pos_net="B+", neg_net="B-", skew_mm=4, skew_threshold_mm=2),
            dict(status="UNROUTED", pos_net="C+", neg_net="C-", skew_mm=15, skew_threshold_mm=2),
        ]
        recs = build_board_recommendations({"M4_diff_pairs": pairs})
        self.assertIn("B+/B-", recs[0]["reason"])
        self.assertIn("超出阈值 2 mm", recs[0]["title"])
        self.assertIn("未布线", recs[1]["title"])
        self.assertIn("C+/C-", recs[1]["reason"])

    def test_case_4_invalid_project_path_error_handling(self) -> None:
        """Case 4 (Abnormal boundary): non-existent `.eprj3` path raises FileNotFoundError cleanly."""
        with self.assertRaises(FileNotFoundError):
            load_eprj3_project(ROOT / "samples" / "non_existent_board")


if __name__ == "__main__":
    unittest.main()
