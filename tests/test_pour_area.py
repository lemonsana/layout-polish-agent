"""Loader pour-area discrepancy (limitations chunk 1, item 2).

Root cause (proven in LIMITATIONS-REPORT.md §2, reproduced here):
the TEST-4L-LINHAI-FC §8.3 numbers come from a doc script that flattened
ALL sub-path rings of each POURED fill item (outer ring + clearance-hole
rings) into ONE vertex list and ran a single shoelace pass over the
concatenation. The jump edges between rings inject spurious cross-terms,
so the result is geometrically meaningless: it can exceed the outer
polygon (POUR6: 1298.0 vs a 1014.9 mm^2 chord outer) or fall below the
true net area (POUR3: 694.8 vs 776.3 chord net). The script also
approximated arcs as chords, which collapses near-circular clearance
holes to ~0 area (POUR6 item0 holes: 16.3 mm^2 chord vs 133.0 mm^2
sampled). The loader is correct: per-ring shoelace, outer minus holes,
arcs sampled -- cross-checked by independent 8-mil grid sampling within
0.5% on POUR6/POUR4/POUR7. No loader code changes; these tests pin the
correct computation and the exact reproduction of the wrong doc number.

Loader-correct main-board totals (board area 1760.0 mm^2):
- POUR6 GND L15: 977.4 mm^2 (55.5%), largest island 860.5 (48.9%)
- POUR7 GND L16: 1015.0 mm^2 (57.7%), largest island 848.1 (48.2%)
- POUR4 GND L1: 639.5 mm^2 (36.3%), largest island 477.4 (27.1%)
- POUR5 GND L2: 593.8 mm^2 (33.7%); POUR3+POUR2 D5V L2: 701.6 (39.9%)
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.checkers.layer_roles import identify_layer_roles  # noqa: E402
from layout_polish.optimizers.geometry2d import (  # noqa: E402
    decode_poured_fill_regions,
    polygon_area,
)
from layout_polish.parser.eprj3_loader import (  # noqa: E402
    load_pcb_file,
    parse_log_documents,
)
from tests.test_four_layer_benchmark import (  # noqa: E402
    _build_four_layer_high_density_board,
)
from tests.test_layer_roles import _linhai_available  # noqa: E402

MM2_PER_MIL2 = 0.0254 ** 2


def _chord_vertices(sub_path: list) -> list[tuple[float, float]]:
    """Reproduce the doc script's vertex extraction: ARC -> chord (endpoint only).

    This is intentionally independent of the loader's extractor: it is the
    method under test (the wrong one), kept here so the reproduction does
    not depend on the code it is checking.
    """
    pts: list[tuple[float, float]] = []
    i, n = 0, len(sub_path)
    while i < n:
        tok = sub_path[i]
        if isinstance(tok, (int, float)) and i + 1 < n and isinstance(sub_path[i + 1], (int, float)):
            pts.append((float(tok), float(sub_path[i + 1])))
            i += 2
        elif isinstance(tok, str):
            cmd = tok.upper()
            if cmd in ("L", "M") and i + 2 < n:
                i += 1
                while i + 1 < n and isinstance(sub_path[i], (int, float)) and isinstance(sub_path[i + 1], (int, float)):
                    pts.append((float(sub_path[i]), float(sub_path[i + 1])))
                    i += 2
            elif cmd in ("ARC", "CARC") and i + 3 < n:
                pts.append((float(sub_path[i + 2]), float(sub_path[i + 3])))
                i += 4
            else:
                i += 1
        else:
            i += 1
    return pts


def _doc_script_area(pour_fill: list[dict]) -> float:
    """The TEST-doc script's method: flatten all rings of each fill item into
    one vertex list, one shoelace pass per item (chord arcs), sum in mm^2."""
    total = 0.0
    for item in pour_fill:
        if not isinstance(item, dict) or item.get("fill") is False:
            continue
        subs: list[list[tuple[float, float]]] = []
        for sub in item.get("path") or []:
            if isinstance(sub, list) and sub:
                pts = _chord_vertices(sub)
                if len(pts) >= 3:
                    subs.append([(x * 10.0, y * 10.0) for x, y in pts])
        if subs:
            flat = [v for ring in subs for v in ring]
            total += polygon_area(flat) * MM2_PER_MIL2
    return total


class TestPourAreaComputation(unittest.TestCase):
    def test_outer_minus_holes_on_synthetic_fill(self) -> None:
        # Outer 200x100 mil, one 40x20 mil square hole inside, plus a
        # disjoint 50x50 mil second island. Coordinates in 10-mil units.
        pour_fill = [
            {"fill": True, "path": [
                ["M", 0, 0, "L", 20, 0, 20, 10, 0, 10],
                ["M", 5, 2, "L", 9, 2, 9, 4, 5, 4],
            ]},
            {"fill": True, "path": [
                ["M", 0, 20, "L", 5, 20, 5, 25, 0, 25],
            ]},
        ]
        regions = decode_poured_fill_regions(pour_fill, scale=10.0)
        self.assertEqual(len(regions), 2)
        outer, holes = regions[0]
        self.assertEqual(len(holes), 1)
        net = polygon_area(outer) - sum(polygon_area(h) for h in holes)
        self.assertAlmostEqual(net, 200 * 100 - 40 * 20, delta=1.0)
        self.assertAlmostEqual(polygon_area(regions[1][0]), 50 * 50, delta=1.0)
        # The doc script's flattening gives a DIFFERENT number on the very
        # same rings: the jump edges between outer and hole corrupt it.
        flat = [v for ring in [outer, *holes] for v in ring]
        flat_area = polygon_area(flat)
        self.assertNotAlmostEqual(flat_area, net, delta=1.0)

    def test_circular_hole_is_not_collapsed_by_chord(self) -> None:
        # A full circle drawn as two 180-degree arcs: chord extraction
        # collapses it to ~0 area, sampled extraction keeps the true area.
        # This is the doc script's second error (holes under-subtracted).
        pour_fill = [
            {"fill": True, "path": [
                ["M", 0, 0, "L", 20, 0, 20, 20, 0, 20],
                ["M", 5, 10, "ARC", 180, 15, 10, "ARC", 180, 5, 10],
            ]},
        ]
        regions = decode_poured_fill_regions(pour_fill, scale=10.0)
        self.assertEqual(len(regions), 1)
        hole_area = polygon_area(regions[0][1][0])
        # True circle: diameter 100 mil -> pi * 50^2 = 7854 mil^2.
        self.assertAlmostEqual(hole_area, 7854.0, delta=400.0)
        chord_hole = _chord_vertices(["M", 5, 10, "ARC", 180, 15, 10, "ARC", 180, 5, 10])
        self.assertLess(polygon_area([(x * 10.0, y * 10.0) for x, y in chord_hole]), 100.0)


@unittest.skipUnless(_linhai_available(), "Lin Hai .epro2 evidence file not present")
class TestPourAreaLinhai(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        import tempfile
        from layout_polish.parser.epro2_unpacker import unpack_epro2_to_eprj3
        from layout_polish.parser.eprj3_loader import load_eprj3_project
        from tests.test_layer_roles import LINHAI_EPRO2
        cls._tmp = tempfile.TemporaryDirectory()
        manifest = unpack_epro2_to_eprj3(LINHAI_EPRO2, Path(cls._tmp.name), sanitize=True)
        cls.project = load_eprj3_project(manifest)
        cls.by_title = {pcb.title: pcb for pcb in cls.project.pcbs}
        cls.main = cls.by_title["主控板V2.1-4层"]

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def _raw_pour_fill(self, pour_name: str) -> list[dict]:
        pour = next(p for p in self.main.pours if p.name == pour_name)
        docs = parse_log_documents(self.main.pcb_path)
        for _t, _u, recs in docs:
            for rec_type, rec_id, data in recs:
                if rec_type == "POURED":
                    try:
                        pid = str(json.loads(rec_id)[1])
                    except Exception:
                        continue
                    if pid == pour.pour_id:
                        return list(data.get("pourFill") or [])
        raise AssertionError(f"no raw POURED record for {pour_name}")

    def test_doc_number_is_exactly_the_flattening_bug(self) -> None:
        # The doc's wrong totals are reproduced EXACTLY (to 0.1 mm^2) by the
        # flatten-every-ring + chord-arcs method, and NOT by the loader.
        expected_doc = {"POUR6": 1298.0, "POUR4": 947.4, "POUR3": 694.8,
                        "POUR7": 998.2, "POUR5": 773.1, "POUR2": 59.8}
        expected_loader = {"POUR6": 977.4, "POUR4": 639.5, "POUR3": 636.7,
                           "POUR7": 1015.0, "POUR5": 593.8, "POUR2": 64.9}
        for name, doc_total in expected_doc.items():
            raw = self._raw_pour_fill(name)
            self.assertAlmostEqual(
                _doc_script_area(raw), doc_total, delta=1.0, msg=name)
            pour = next(p for p in self.main.pours if p.name == name)
            loader_total = sum(
                polygon_area(o) - sum(polygon_area(h) for h in hs)
                for o, hs in pour.filled_regions
            ) * MM2_PER_MIL2
            self.assertAlmostEqual(
                loader_total, expected_loader[name], delta=1.0, msg=name)
            self.assertNotAlmostEqual(loader_total, doc_total, delta=1.0, msg=name)

    def test_main_board_pour_fractions_are_loader_values(self) -> None:
        table = identify_layer_roles(self.main)
        # area_frac_of_board pins the corrected percentages (doc: 73.8/56.7/53.8).
        expected_frac = {15: {"GND": 0.555}, 16: {"GND": 0.577},
                         1: {"GND": 0.363}, 2: {"GND": 0.337, "D5V": 0.399}}
        for layer, nets in expected_frac.items():
            for net, frac in nets.items():
                got = table.layers[layer].evidence["pour_by_net"][net]["area_frac_of_board"]
                self.assertAlmostEqual(got, frac, delta=0.005, msg=(layer, net))
        # Largest connected island areas in mm^2: L15 860.5, L16 848.1
        # (doc's flattened method claimed 1172.7 / 819.2).
        l15 = table.layers[15].evidence["pour_by_net"]["GND"]
        l16 = table.layers[16].evidence["pour_by_net"]["GND"]
        self.assertAlmostEqual(
            l15["area_mil2"] * l15["largest_component_frac"] * MM2_PER_MIL2,
            860.5, delta=2.0)
        self.assertAlmostEqual(
            l16["area_mil2"] * l16["largest_component_frac"] * MM2_PER_MIL2,
            848.1, delta=2.0)

    def test_all_28_layer_roles_unchanged(self) -> None:
        """Role table is unchanged either way: the doc's wrong areas and the
        loader's correct areas give the same 28 roles on the same 10 boards
        (Phase 2 §3.3 item 4 claim, now pinned as a test)."""
        expected = {
            "stm32f405_board": {1: "MIXED_SIGNAL_POUR", 2: "MIXED_SIGNAL_POUR"},
            "usb_hub_board": {1: "MIXED_SIGNAL_POUR", 2: "MIXED_SIGNAL_POUR"},
            "current_0_20ma_board": {1: "MIXED_SIGNAL_POUR", 2: "MIXED_SIGNAL_POUR"},
            "主控板V2.1-4层": {1: "MIXED_SIGNAL_POUR", 2: "MIXED_POWER_GND",
                          15: "MIXED_GND_ROUTING", 16: "MIXED_GND_ROUTING"},
            "电源板V2.0": {1: "GROUND_PLANE_CUT", 2: "MIXED_SIGNAL_POUR",
                      15: "UNUSED_DECLARED", 16: "UNUSED_DECLARED"},
            "顶盖板V2.0": {1: "GROUND_PLANE", 2: "MIXED_SIGNAL_POUR"},
            "USB小板": {1: "MIXED_SIGNAL_POUR", 2: "GROUND_PLANE"},
            "USB小板_1": {1: "MIXED_SIGNAL_POUR", 2: "GROUND_PLANE"},
        }
        for name in ("stm32f405_board", "usb_hub_board", "current_0_20ma_board"):
            pcb = load_pcb_file(ROOT / "samples" / name / "pcb" / "PCB1.epcb2")
            table = identify_layer_roles(pcb)
            self.assertEqual(
                {lid: e.role for lid, e in table.layers.items()}, expected[name], name)
        for title, roles in expected.items():
            if title in self.by_title:
                table = identify_layer_roles(self.by_title[title])
                self.assertEqual(
                    {lid: e.role for lid, e in table.layers.items()}, roles, title)
        self.assertEqual(
            {lid: e.role for lid, e in identify_layer_roles(
                _build_four_layer_high_density_board()).layers.items()},
            {1: "SIGNAL", 15: "GROUND_PLANE", 16: "POWER_PLANE", 2: "SIGNAL"})
        self.assertEqual(
            {lid: e.role for lid, e in identify_layer_roles(
                _build_four_layer_high_density_board(dual_gnd_planes=True)).layers.items()},
            {1: "SIGNAL", 15: "GROUND_PLANE", 16: "MIXED_POWER_GND", 2: "SIGNAL"})
        total = sum(len(r) for r in expected.values()) + 4 + 4
        self.assertEqual(total, 28)


if __name__ == "__main__":
    unittest.main()
