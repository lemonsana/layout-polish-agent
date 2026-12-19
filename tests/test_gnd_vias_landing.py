"""Stage-1 regression: GND vias must land on a same-net plane to count as fixed.

2026-12-20 audit found floating vias clearing M3 counts on the ra6e2
official reference boards (distance checker satisfied, return path not
connected). These tests pin the honest caliber:

- every placed via has ``lands_on_ref_pour`` / ``counts_as_fixed``;
- no-landing candidates are downgraded skips
  (``NO_REF_POUR_LANDING`` / 「仅缩短距离未接平面」), never placed;
- after counts use the same caliber as before (floating vias cannot
  clear a count, and cannot create a new M5 finding either).
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.optimizers.gnd_vias import place_gnd_vias
from layout_polish.parser.eprj3_loader import load_eprj3_project

SAMPLES = ROOT / "samples"


class TestGndViaLandingCaliber(unittest.TestCase):
    def test_ra6e2_floating_vias_no_longer_clear_counts(self) -> None:
        proj = load_eprj3_project(SAMPLES / "official_ref" / "ra6e2_eprj3")
        self.assertEqual(len(proj.pcbs), 4)
        total_downgraded = 0
        for board in proj.pcbs:
            rep = place_gnd_vias(board, schematic=proj.schematic, dry_run=True)
            summary = rep.to_dict()["summary"]
            # Nothing floating is ever placed or counted.
            self.assertEqual(summary["floating_count"], 0, board.title)
            self.assertEqual(
                summary["landed_on_ref_pour_count"], len(rep.placed), board.title)
            for placed in rep.placed:
                self.assertTrue(placed.lands_on_ref_pour, board.title)
                self.assertTrue(placed.to_dict()["counts_as_fixed"], board.title)
            downgraded = [
                s for s in rep.skipped if s.reason_code == "NO_REF_POUR_LANDING"]
            total_downgraded += len(downgraded)
            for skip in downgraded:
                self.assertIn("仅缩短距离未接平面", skip.detail, board.title)
                self.assertIn("不计已修复", skip.detail, board.title)
            self.assertEqual(
                summary["downgraded_no_ref_pour_count"], len(downgraded), board.title)
            if board.title in ("PCB2", "PCB3"):
                # Previously: 4 floating vias cleared M3 9 -> 0 and even
                # created a new M5 finding. Now nothing lands, nothing
                # is placed, and both counts stay exactly at before.
                self.assertEqual(len(rep.placed), 0, board.title)
                self.assertEqual(rep.before_far_vias, 9, board.title)
                self.assertEqual(rep.after_far_vias, rep.before_far_vias, board.title)
                self.assertEqual(rep.after_m5_far_vias, rep.before_m5_far_vias, board.title)
                self.assertEqual(summary["fixed_m3_vias"], 0, board.title)
                self.assertGreater(len(downgraded), 0, board.title)
        self.assertGreater(total_downgraded, 0)

    def test_sample_boards_only_place_landed_vias(self) -> None:
        for name in ("current_0_20ma_board", "stm32f405_board", "usb_hub_board"):
            proj = load_eprj3_project(SAMPLES / name)
            rep = place_gnd_vias(proj.pcbs[0], schematic=proj.schematic, dry_run=True)
            self.assertGreater(len(rep.placed), 0, name)
            self.assertTrue(all(p.lands_on_ref_pour for p in rep.placed), name)
            self.assertEqual(rep.to_dict()["summary"]["floating_count"], 0, name)
            # Honest after caliber still reaches zero on these boards
            # (stm32 C16 now finds a farther landing spot instead of
            # the previous floating one).
            self.assertEqual(rep.after_far_vias, 0, name)


if __name__ == "__main__":
    unittest.main()
