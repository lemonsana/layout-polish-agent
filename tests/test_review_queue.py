"""Review priorities and traceability on real PCB geometry."""

from __future__ import annotations

import unittest
from pathlib import Path

from layout_polish import services
from layout_polish.agent.recommender import build_board_recommendations, generate_focused_advice
from layout_polish.parser.eprj3_loader import load_eprj3_project
from layout_polish.studio.geometry import _build_overlays


class TestReviewQueue(unittest.TestCase):
    def test_usb_all_crossings_keep_locations(self) -> None:
        project = load_eprj3_project(Path(__file__).resolve().parents[1] / "samples/usb_hub_board")
        pcb = project.pcbs[0]
        snap = services._audit_single_snapshot(pcb, project.schematic)
        overlays = _build_overlays(pcb, ground_audit=snap.ground, diff_audit=snap.diff_audit)
        splits = [o for o in overlays if o["id"].startswith("M5-split-")]
        self.assertEqual(len(snap.ground.split_crossings), 51)  # Stage2b: 70 -19 电源轨/VBUS/反焊盘误报
        self.assertEqual(len(splits), len(snap.ground.split_crossings))
        for item, crossing in zip(splits, snap.ground.split_crossings):
            self.assertEqual(item["ref_layer_id"], crossing.ref_layer_id)
            self.assertEqual(item["signal_class"], crossing.signal_class)
            self.assertEqual((item["x"], item["y"]), (round(crossing.x_mil, 2), round(crossing.y_mil, 2)))
        self.assertTrue(any(o["net"] == "DP2" and "6.757 mm" in o["detail"]
                            for o in overlays if o["kind"] == "DIFF_WARN"))

    def test_priority_is_not_module_order(self) -> None:
        board = {
            "M1_silkscreen_audit": {"total_conflict_count": 2, "total_issue_count": 2, "pad_overlap_count": 2},
            "M2_right_acute_angles": {"total": 1, "right_angle_count": 1},
            "M3_decoupling_audit": {"issue_count": 1, "counts_by_type": {"UNROUTED": 1}},
            "M4_diff_pairs": [dict(pos_net="P", neg_net="N", status="WARN", skew_mm=1.25, skew_threshold_mm=0.5)],
        }
        recs = build_board_recommendations(board)
        self.assertEqual([r["module"] for r in recs], ["M3", "M4", "M1", "M2"])
        self.assertEqual([r["priority"] for r in recs], ["P0", "P1", "P1", "P2"])
        self.assertTrue(all(r["action"]["dry_run"] for r in recs if r["mode"] == "auto"))
        step = generate_focused_advice(board, "M4")["steps"][0]
        self.assertIn("阈值 0.5 mm", step)
        self.assertIn("超出 0.75 mm", step)

    def test_coupling_only_is_not_a_clean_board(self) -> None:
        board = {"M4_diff_pairs": [dict(pos_net="P", neg_net="N", status="OK",
                                        coupling={"coupling_status": "WARN"})]}
        self.assertEqual(build_board_recommendations(board)[0]["id"], "advise_m4_coupling")
        self.assertIn("P/N", generate_focused_advice(board, "M4")["steps"][0])
