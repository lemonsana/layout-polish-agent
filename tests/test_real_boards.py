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

from layout_polish.checkers.decoupling import check_decoupling
from layout_polish.checkers.diff_pair import check_diff_pairs
from layout_polish.checkers.ground_plane import check_ground_system
from layout_polish.checkers.right_angle import check_right_angles
from layout_polish.optimizers.silkscreen import audit_silkscreen
from layout_polish.parser.eprj3_loader import load_eprj3_project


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
        self.assertGreater(len(silk.pad_overlaps) + len(silk.via_overlaps) + len(silk.silk_overlaps), 0)

        angles = check_right_angles(pcb)
        self.assertGreater(len(angles), 0)

        diffs = check_diff_pairs(pcb)
        usb_pairs = [d for d in diffs if d.pos_net == "USB_D+" and d.neg_net == "USB_D-"]
        self.assertEqual(len(usb_pairs), 1)
        self.assertEqual(usb_pairs[0].status, "OK")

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
        self.assertGreater(len(silk.non_standard_angles), 0)

        angles = check_right_angles(pcb)
        self.assertGreater(len(angles), 0)

        decouple = check_decoupling(pcb)
        self.assertIsInstance(decouple, list)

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

    def test_case_4_invalid_project_path_error_handling(self) -> None:
        """Case 4 (Abnormal boundary): non-existent `.eprj3` path raises FileNotFoundError cleanly."""
        with self.assertRaises(FileNotFoundError):
            load_eprj3_project(ROOT / "samples" / "non_existent_board")


if __name__ == "__main__":
    unittest.main()
