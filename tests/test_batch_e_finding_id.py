"""Batch E P2-1/P2-2: stable finding ids, M3 titles, per-cap FAR_CAP."""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from layout_polish.parser.eprj3_loader import load_eprj3_project  # noqa: E402
from layout_polish.selective import (  # noqa: E402
    Finding,
    collect_findings,
    finalize_finding_ids,
    validate_selection,
)

COORD_RE = re.compile(r":\d+\.\d{2}:\d+\.\d{2}(#\d+)?$")


def _finding(fid: str, x: float, target: str = "R1") -> Finding:
    return Finding(fid, "M1", "PAD_OVERLAP", (target,), "t", "d", "ERROR", True,
                   fix_command="silkscreen", pcb_title="B",
                   location={"x_mil": x, "y_mil": 0.0})


class TestFindingIdStability(unittest.TestCase):
    def test_collision_suffix_order_independent(self) -> None:
        a = _finding("B|M1:PAD_OVERLAP:R1:U1.1", 100.0)
        b = _finding("B|M1:PAD_OVERLAP:R1:U1.1", 200.0)
        forward = {f.location["x_mil"]: f.finding_id for f in finalize_finding_ids([a, b])}
        reverse = {f.location["x_mil"]: f.finding_id for f in finalize_finding_ids([b, a])}
        self.assertEqual(forward, reverse)
        self.assertEqual(len(set(forward.values())), 2)

    def test_legacy_id_resolves_and_ambiguous_rejected(self) -> None:
        f = Finding("B|M3:U1:1:GND_VIA_TOO_FAR:C1", "M3", "GND_VIA_TOO_FAR",
                    ("U1", "C1"), "t", "d", "WARN", True, fix_command="gnd-vias",
                    legacy_finding_id="M3:U1:1:GND_VIA_TOO_FAR:C1")
        selection, unknown, _ = validate_selection(
            [f], ["M3:U1:1:GND_VIA_TOO_FAR:C1"])
        self.assertEqual(unknown, [])
        self.assertEqual(selection.selected, {f.finding_id})
        g = Finding("C|M3:U1:1:GND_VIA_TOO_FAR:C1", "M3", "GND_VIA_TOO_FAR",
                    ("U1", "C1"), "t", "d", "WARN", True, fix_command="gnd-vias",
                    legacy_finding_id="M3:U1:1:GND_VIA_TOO_FAR:C1")
        _sel, unknown2, _ = validate_selection(
            [f, g], ["M3:U1:1:GND_VIA_TOO_FAR:C1"])
        self.assertEqual(unknown2, ["M3:U1:1:GND_VIA_TOO_FAR:C1"])

    def test_sample_ids_board_domain_no_coordinates(self) -> None:
        proj = load_eprj3_project(ROOT / "samples" / "stm32f405_board")
        collection = collect_findings(proj.pcbs[0], proj.schematic)
        self.assertTrue(collection.findings)
        for f in collection.findings:
            self.assertIn("|", f.finding_id, f.finding_id)
            self.assertIsNone(COORD_RE.search(f.finding_id), f.finding_id)
            self.assertTrue(f.legacy_finding_id, f.finding_id)
        ids = [f.finding_id for f in collection.findings]
        self.assertEqual(len(ids), len(set(ids)))

    def test_multi_board_same_designator_distinct(self) -> None:
        ids = []
        for board in ("stm32f405_board", "usb_hub_board"):
            proj = load_eprj3_project(ROOT / "samples" / board)
            ids.extend(f.finding_id for f in
                       collect_findings(proj.pcbs[0], proj.schematic).findings)
        self.assertEqual(len(ids), len(set(ids)))

    def test_m3_titles_precise(self) -> None:
        proj = load_eprj3_project(ROOT / "samples" / "stm32f405_board")
        collection = collect_findings(proj.pcbs[0], proj.schematic)
        for f in collection.findings:
            if f.module != "M3":
                continue
            self.assertNotEqual(f.title, "去耦拓扑问题", f)
            if f.rule == "GND_VIA_TOO_FAR":
                self.assertEqual(f.title, "去耦电容地过孔偏远")
            if f.rule == "MISSING_GND_VIA":
                self.assertEqual(f.title, "去耦电容缺少地过孔")

    def test_far_cap_per_capacitor(self) -> None:
        proj = load_eprj3_project(ROOT / "samples" / "stm32f405_board")
        collection = collect_findings(proj.pcbs[0], proj.schematic)
        far = [f for f in collection.findings if f.rule == "FAR_CAP_GND_VIA"]
        for f in far:
            self.assertEqual(len(f.evidence.get("related_caps") or []), 1, f)
            self.assertIn(f.evidence["related_caps"][0], f.title)


if __name__ == "__main__":
    unittest.main()
