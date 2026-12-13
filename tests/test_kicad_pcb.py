"""Unit tests: read-only KiCad `.kicad_pcb` parser + adapter (limitations item 8).

All fixtures are small hand-built `.kicad_pcb` fragments (no real board
file needed). The ErdemA33 end-to-end ground-truth checks live in
`tests/test_kicad_erdem.py` and skip when the board file is absent.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.checkers.cross_layer import classify_via_type, via_span  # noqa: E402
from layout_polish.checkers.layer_roles import _base_net_name, _is_ground_net, _is_power_net  # noqa: E402
from layout_polish.parser import kicad_sexpr as sx  # noqa: E402
from layout_polish.parser.kicad_sexpr import KicadSexprError  # noqa: E402
from layout_polish.parser.eprj3_loader import ViaItem  # noqa: E402
from layout_polish.parser.kicad_pcb import (  # noqa: E402
    KicadPcbError,
    parse_kicad_pcb_text,
)

MM_TO_MIL = 1.0 / 0.0254

MINIMAL_BOARD = """(kicad_pcb
\t(version 20260206)
\t(generator "pcbnew")
\t(general
\t\t(thickness 1.6)
\t)
\t(layers
\t\t(0 "F.Cu" signal)
\t\t(4 "In1.Cu" signal)
\t\t(6 "In2.Cu" signal)
\t\t(2 "B.Cu" signal)
\t\t(25 "Edge.Cuts" user)
\t)
\t(setup
\t\t(stackup
\t\t\t(layer "F.Cu"
\t\t\t\t(type "copper")
\t\t\t\t(thickness 0.035)
\t\t\t)
\t\t\t(layer "dielectric 1"
\t\t\t\t(type "core")
\t\t\t\t(thickness 0.48)
\t\t\t\t(material "FR4")
\t\t\t\t(epsilon_r 4.5)
\t\t\t\t(loss_tangent 0.02)
\t\t\t)
\t\t\t(layer "In1.Cu"
\t\t\t\t(type "copper")
\t\t\t\t(thickness 0.035)
\t\t\t)
\t\t\t(layer "dielectric 2"
\t\t\t\t(type "prepreg")
\t\t\t\t(thickness 0.48)
\t\t\t\t(material "FR4")
\t\t\t\t(epsilon_r 4.5)
\t\t\t)
\t\t\t(layer "In2.Cu"
\t\t\t\t(type "copper")
\t\t\t\t(thickness 0.035)
\t\t\t)
\t\t\t(layer "dielectric 3"
\t\t\t\t(type "core")
\t\t\t\t(thickness 0.48)
\t\t\t\t(material "FR4")
\t\t\t\t(epsilon_r 4.5)
\t\t\t)
\t\t\t(layer "B.Cu"
\t\t\t\t(type "copper")
\t\t\t\t(thickness 0.035)
\t\t\t)
\t\t)
\t)
\t(gr_rect
\t\t(start 10 10)
\t\t(end 20 15)
\t\t(layer "Edge.Cuts")
\t)
\t(segment
\t\t(start 12 12)
\t\t(end 14 12)
\t\t(width 0.25)
\t\t(layer "F.Cu")
\t\t(net "/SIG")
\t\t(uuid "seg-1")
\t)
\t(via
\t\t(at 14 12)
\t\t(size 0.8)
\t\t(drill 0.4)
\t\t(layers "F.Cu" "B.Cu")
\t\t(net "/SIG")
\t\t(uuid "via-1")
\t)
\t(zone
\t\t(net "GND")
\t\t(layer "In1.Cu")
\t\t(uuid "zone-1")
\t\t(priority 2)
\t\t(polygon
\t\t\t(pts
\t\t\t\t(xy 10 10) (xy 20 10) (xy 20 15) (xy 10 15)
\t\t\t)
\t\t)
\t\t(filled_polygon
\t\t\t(layer "In1.Cu")
\t\t\t(pts
\t\t\t\t(xy 10 10) (xy 20 10) (xy 20 15) (xy 10 15)
\t\t\t)
\t\t)
\t)
\t(footprint "R_0603"
\t\t(layer "F.Cu")
\t\t(uuid "fp-1")
\t\t(at 12 12 -90)
\t\t(property "Reference" "R1")
\t\t(pad "1" smd rect
\t\t\t(at -0.8 0)
\t\t\t(size 0.8 0.95)
\t\t\t(layers "F.Cu")
\t\t\t(net "/SIG")
\t\t\t(uuid "pad-1")
\t\t)
\t\t(pad "2" smd rect
\t\t\t(at 0.8 0)
\t\t\t(size 0.8 0.95)
\t\t\t(layers "F.Cu")
\t\t\t(net "GND")
\t\t\t(uuid "pad-2")
\t\t)
\t)
)
"""


class TestSexpr(unittest.TestCase):
    def test_atoms_strings_and_lists(self) -> None:
        node = sx.parse('(kicad_pcb (version 20260206) (net "a b") (at 1.5 -2))')
        self.assertEqual(sx.head(node), "kicad_pcb")
        self.assertEqual(sx.child_atoms(node, "version"), ["20260206"])
        self.assertEqual(sx.child_atoms(node, "net"), ["a b"])
        self.assertEqual(sx.child_atoms(node, "at"), ["1.5", "-2"])

    def test_string_escapes(self) -> None:
        node = sx.parse('(root (x "a\\"b\\\\c"))')
        self.assertEqual(sx.child_atoms(node, "x"), ['a"b\\c'])

    def test_comment_to_end_of_line(self) -> None:
        node = sx.parse("(root (x 1) ; trailing note\n (y 2))")
        self.assertEqual(sx.child_atoms(node, "x"), ["1"])
        self.assertEqual(sx.child_atoms(node, "y"), ["2"])

    def test_unbalanced_raises(self) -> None:
        with self.assertRaises(KicadSexprError):
            sx.parse("(kicad_pcb (version 1)")
        with self.assertRaises(KicadSexprError):
            sx.parse("(kicad_pcb))")
        with self.assertRaises(KicadSexprError):
            sx.parse('(kicad_pcb (net "unterminated)')
        with self.assertRaises(KicadSexprError):
            sx.parse("")

    def test_second_top_level_form_raises(self) -> None:
        with self.assertRaises(KicadSexprError):
            sx.parse("(kicad_pcb) (kicad_pcb)")


class TestMinimalBoard(unittest.TestCase):
    def test_counts_and_mapping(self) -> None:
        pcb, report = parse_kicad_pcb_text(MINIMAL_BOARD, source_name="mini.kicad_pcb")
        self.assertEqual(report.converted, {
            "segments": 1, "arcs": 0, "vias": 1, "zones": 1,
            "footprints": 1, "pads": 2, "outline_rects": 1,
        })
        self.assertEqual(report.copper_layer_map, {
            "F.Cu": 1, "In1.Cu": 15, "In2.Cu": 16, "B.Cu": 2,
        })
        self.assertEqual(report.layer_order_source, "stackup")
        self.assertEqual(report.kicad_version, 20260206)
        self.assertFalse(report.net_list_present)
        self.assertEqual(report.unparsed_top_level, {})
        self.assertEqual(pcb.active_copper_layers, [1, 15, 16, 2])
        self.assertEqual(pcb.nets, ["/SIG", "GND"])

    def test_segment_mil_conversion(self) -> None:
        pcb, _ = parse_kicad_pcb_text(MINIMAL_BOARD)
        seg = pcb.tracks[0]
        self.assertEqual(seg.net_name, "/SIG")
        self.assertEqual(seg.layer_id, 1)
        self.assertAlmostEqual(seg.x1, 12 * MM_TO_MIL)
        self.assertAlmostEqual(seg.x2, 14 * MM_TO_MIL)
        self.assertAlmostEqual(seg.width, 0.25 * MM_TO_MIL)

    def test_stackup_complete_and_total(self) -> None:
        pcb, report = parse_kicad_pcb_text(MINIMAL_BOARD)
        self.assertEqual(pcb.stackup.completeness, "complete")
        self.assertEqual(pcb.stackup.missing, [])
        # 4 x 0.035 + 3 x 0.48 = 1.58 mm of copper+dielectric; general says 1.6.
        self.assertAlmostEqual(report.stackup_total_mm or 0.0, 1.58, places=6)
        self.assertEqual(report.thickness_mm, 1.6)
        self.assertEqual(pcb.stackup.copper_layers, [1, 15, 16, 2])
        dielectrics = [layer for layer in pcb.stackup.layers if layer.kind == "dielectric"]
        self.assertEqual(len(dielectrics), 3)
        self.assertEqual([layer.permittivity_raw for layer in dielectrics], [4.5, 4.5, 4.5])
        self.assertIsNone(pcb.stackup.dielectric_constant)

    def test_board_outline_rect(self) -> None:
        pcb, _ = parse_kicad_pcb_text(MINIMAL_BOARD)
        self.assertEqual(len(pcb.board_outline), 1)
        sub = pcb.board_outline[0][0]
        self.assertEqual(sub[0], "R")
        self.assertAlmostEqual(sub[1], 10 * MM_TO_MIL)
        self.assertAlmostEqual(sub[3], 10 * MM_TO_MIL)  # width
        self.assertAlmostEqual(sub[4], 5 * MM_TO_MIL)  # height

    def test_zone_outline_and_fill(self) -> None:
        pcb, _ = parse_kicad_pcb_text(MINIMAL_BOARD)
        pour = pcb.pours[0]
        self.assertEqual(pour.net_name, "GND")
        self.assertEqual(pour.layer_id, 15)
        self.assertEqual(len(pour.filled_regions), 1)
        ring, holes = pour.filled_regions[0]
        self.assertEqual(len(ring), 4)
        self.assertEqual(holes, [])
        self.assertAlmostEqual(ring[0][0], 10 * MM_TO_MIL)

    def test_pad_rotation_transposed_convention(self) -> None:
        # Footprint at (12, 12) rotated -90; pad 1 at local (-0.8, 0).
        # KiCad board-view CCW == transpose in Y-down file coords:
        # x' = lx*cos(-90) + ly*sin(-90) = 0, y' = -lx*sin(-90) + ly*cos(-90)
        #    = -(-0.8)(-1) = -0.8  -> world (12, 11.2) mm.
        # The untransposed matrix would give (12, 12.8) instead.
        pcb, _ = parse_kicad_pcb_text(MINIMAL_BOARD)
        comp = next(iter(pcb.components.values()))
        self.assertEqual(comp.designator, "R1")
        self.assertAlmostEqual(comp.x, 12 * MM_TO_MIL)
        pad1 = comp.pads[0]
        self.assertAlmostEqual(pad1.x, 12 * MM_TO_MIL)
        self.assertAlmostEqual(pad1.y, 11.2 * MM_TO_MIL)
        pad2 = comp.pads[1]
        self.assertAlmostEqual(pad2.y, 12.8 * MM_TO_MIL)

    def test_via_through_declared_span(self) -> None:
        pcb, _ = parse_kicad_pcb_text(MINIMAL_BOARD)
        via = pcb.vias[0]
        self.assertEqual(via.via_type, "NORMAL")
        self.assertEqual(via.declared_layers, [1, 15, 16, 2])
        self.assertEqual(via.unused_inner_layers, [])
        self.assertAlmostEqual(via.diameter, 0.8 * MM_TO_MIL)
        self.assertAlmostEqual(via.hole_diameter, 0.4 * MM_TO_MIL)


class TestViaSpans(unittest.TestCase):
    def _board_with_via(self, layers: str, raw_type: str = "") -> ViaItem:
        text = f"""(kicad_pcb
\t(version 20260206)
\t(layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal) (2 "B.Cu" signal))
\t(via
\t\t(at 10 10)
\t\t(size 0.8)
\t\t(drill 0.4)
\t\t(layers {layers})
\t\t(net "SIG")
\t\t{raw_type}
\t)
)
"""
        pcb, _ = parse_kicad_pcb_text(text)
        return pcb.vias[0]

    def test_blind_via_outer_to_inner(self) -> None:
        via = self._board_with_via('"F.Cu" "In1.Cu"')
        self.assertEqual(via.via_type, "BLIND")
        self.assertEqual(via.declared_layers, [1, 15])
        self.assertEqual(via.unused_inner_layers, [16, 2])

    def test_buried_via_inner_to_inner(self) -> None:
        via = self._board_with_via('"In1.Cu" "In2.Cu"')
        self.assertEqual(via.via_type, "BURIED")
        self.assertEqual(via.declared_layers, [15, 16])
        self.assertEqual(via.unused_inner_layers, [1, 2])

    def test_explicit_micro_type(self) -> None:
        via = self._board_with_via('"F.Cu" "In1.Cu"', '(type micro)')
        self.assertEqual(via.via_type, "micro")
        self.assertEqual(classify_via_type(via.via_type), "blind")
        self.assertEqual(via.declared_layers, [1, 15])

    def test_declared_span_basis_in_topology(self) -> None:
        via = self._board_with_via('"F.Cu" "In1.Cu"')
        span = via_span(via, [1, 15, 16, 2])
        self.assertEqual(span.span_layers, [1, 15])
        self.assertEqual(span.span_basis, "declared_layers")
        self.assertEqual(span.type_class, "blind")

    def test_eda_via_without_declaration_unchanged(self) -> None:
        span = via_span(ViaItem("v", "SIG", 0.0, 0.0, 20.0, 10.0, via_type="NORMAL"), [1, 15, 16, 2])
        self.assertEqual(span.span_basis, "assumed_through_hole")
        self.assertEqual(span.span_layers, [1, 15, 16, 2])


class TestBottomFootprintMirror(unittest.TestCase):
    def test_bottom_pad_mirrors_local_x(self) -> None:
        text = """(kicad_pcb
\t(version 20260206)
\t(layers (0 "F.Cu" signal) (2 "B.Cu" signal))
\t(footprint "X"
\t\t(layer "B.Cu")
\t\t(uuid "fp-b")
\t\t(at 10 10 90)
\t\t(property "Reference" "U9")
\t\t(pad "1" smd rect
\t\t\t(at 1 0)
\t\t\t(size 1 1)
\t\t\t(layers "B.Cu")
\t\t\t(net "SIG")
\t\t)
\t)
)
"""
        pcb, _ = parse_kicad_pcb_text(text)
        comp = next(iter(pcb.components.values()))
        self.assertEqual(comp.layer_id, 2)
        # Mirror local x -> (-1, 0); rotate +90 transposed:
        # x' = -1*cos90 + 0*sin90 = 0; y' = -(-1)*sin90 + 0 = 1 -> (10, 11).
        pad = comp.pads[0]
        self.assertAlmostEqual(pad.x, 10 * MM_TO_MIL)
        self.assertAlmostEqual(pad.y, 11 * MM_TO_MIL)


class TestUnparsedCounting(unittest.TestCase):
    def test_top_level_and_nested_counts(self) -> None:
        text = """(kicad_pcb
\t(version 20260206)
\t(layers (0 "F.Cu" signal) (2 "B.Cu" signal))
\t(arc
\t\t(start 1 1)
\t\t(mid 2 2)
\t\t(end 3 1)
\t\t(width 0.25)
\t\t(layer "F.Cu")
\t\t(net "SIG")
\t)
\t(dimension 1)
\t(gr_text "note" (layer "F.SilkS"))
\t(footprint "X"
\t\t(layer "F.Cu")
\t\t(uuid "fp-x")
\t\t(at 5 5)
\t\t(property "Reference" "R9")
\t\t(fp_line (start 0 0) (end 1 1) (layer "F.SilkS"))
\t\t(fp_text user "R9" (at 0 0) (layer "F.SilkS"))
\t\t(pad "1" smd rect
\t\t\t(at 0 0)
\t\t\t(size 1 1)
\t\t\t(layers "F.Cu")
\t\t\t(net "SIG")
\t\t)
\t)
)
"""
        pcb, report = parse_kicad_pcb_text(text)
        self.assertEqual(report.converted.get("arcs"), 1)
        self.assertEqual(len(pcb.arcs), 1)
        self.assertIsNone(report.skipped.get("arc_track_not_converted"))
        self.assertEqual(report.unparsed_top_level, {"dimension": 1, "gr_text": 1})
        self.assertEqual(report.unconverted_nested.get("fp_line"), 1)
        self.assertEqual(report.unconverted_nested.get("fp_text"), 1)
        self.assertEqual(report.converted["pads"], 1)

    def test_zone_without_fill_is_skipped_but_counted(self) -> None:
        text = """(kicad_pcb
\t(version 20260206)
\t(layers (0 "F.Cu" signal) (2 "B.Cu" signal))
\t(zone
\t\t(net "GND")
\t\t(layer "F.Cu")
\t\t(polygon (pts (xy 0 0) (xy 5 0) (xy 5 5)))
\t\t(fill no)
\t)
)
"""
        pcb, report = parse_kicad_pcb_text(text)
        self.assertEqual(len(pcb.pours), 1)
        self.assertEqual(pcb.pours[0].filled_regions, [])
        self.assertEqual(report.skipped.get("zone_without_filled_polygon"), 1)

    def test_bad_root_and_no_copper_raise(self) -> None:
        with self.assertRaises(KicadPcbError):
            parse_kicad_pcb_text("(something_else (version 1))")
        with self.assertRaises(KicadPcbError):
            parse_kicad_pcb_text("(kicad_pcb (version 1) (layers (25 \"Edge.Cuts\" user)))")
        with self.assertRaises(KicadSexprError):
            parse_kicad_pcb_text("(kicad_pcb (version 1)")


class TestKicadNetNameClassification(unittest.TestCase):
    def test_hierarchical_prefix_stripped_for_classification(self) -> None:
        self.assertEqual(_base_net_name("/VIN"), "VIN")
        self.assertEqual(_base_net_name("/+5V_SERVO"), "+5V_SERVO")
        self.assertEqual(_base_net_name("GND"), "GND")
        self.assertEqual(_base_net_name("/sheet/sub/VCC"), "VCC")
        self.assertTrue(_is_power_net("/VIN"))
        self.assertTrue(_is_power_net("/+5V_SERVO"))
        self.assertTrue(_is_power_net("/+5V_LOGIC"))
        self.assertTrue(_is_power_net("+3V3"))
        self.assertTrue(_is_ground_net("/GND"))
        self.assertFalse(_is_power_net("/USB_DM"))
        self.assertFalse(_is_ground_net("/VBAT"))


class TestStackupDegradation(unittest.TestCase):
    def test_missing_dielectric_thickness_is_incomplete_not_guessed(self) -> None:
        text = """(kicad_pcb
\t(version 20260206)
\t(layers (0 "F.Cu" signal) (2 "B.Cu" signal))
\t(setup
\t\t(stackup
\t\t\t(layer "F.Cu" (type "copper") (thickness 0.035))
\t\t\t(layer "dielectric 1" (type "core") (material "FR4"))
\t\t\t(layer "B.Cu" (type "copper") (thickness 0.035))
\t\t)
\t)
)
"""
        pcb, _ = parse_kicad_pcb_text(text)
        self.assertEqual(pcb.stackup.completeness, "incomplete")
        self.assertTrue(any("dielectric 1" in m for m in pcb.stackup.missing))
        self.assertIsNone(pcb.stackup.total_thickness_mil)

    def test_no_stackup_block_is_unknown(self) -> None:
        text = """(kicad_pcb
\t(version 20260206)
\t(layers (0 "F.Cu" signal) (2 "B.Cu" signal))
)
"""
        pcb, _ = parse_kicad_pcb_text(text)
        self.assertEqual(pcb.stackup.completeness, "unknown")
        self.assertEqual(pcb.stackup.copper_layers, [])


class TestMultilayerGeometry(unittest.TestCase):
    """Regression: 6-layer KiCad boards lost arc tracks, outline and
    per-layer identity in Studio (pads/vias looked missing/floating)."""

    BOARD = """(kicad_pcb
\t(version 20260206)
\t(layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal)
\t\t(8 "In3.Cu" signal) (10 "In4.Cu" signal) (2 "B.Cu" signal)
\t\t(25 "Edge.Cuts" user))
\t(gr_line (start 0 0) (end 20 0) (layer "Edge.Cuts"))
\t(gr_line (start 20 0) (end 20 8) (layer "Edge.Cuts"))
\t(gr_arc (start 20 8) (mid 18 10) (end 16 8) (layer "Edge.Cuts"))
\t(gr_line (start 16 8) (end 0 8) (layer "Edge.Cuts"))
\t(gr_line (start 0 8) (end 0 0) (layer "Edge.Cuts"))
\t(arc (start 2 2) (mid 3 3) (end 4 2) (width 0.2) (layer "In3.Cu")
\t\t(net "SIG") (uuid "arc-1"))
\t(zone (net "GND") (layers "F.Cu" "B.Cu") (uuid "zone-ml")
\t\t(polygon (pts (xy 0 0) (xy 20 0) (xy 20 8) (xy 0 8)))
\t\t(filled_polygon (layer "F.Cu")
\t\t\t(pts (xy 0 0) (xy 20 0) (xy 20 8) (xy 0 8)))
\t\t(filled_polygon (layer "B.Cu")
\t\t\t(pts (xy 0 0) (xy 20 0) (xy 20 8) (xy 0 8))))
\t(zone (layers "F.Cu" "B.Cu") (uuid "zone-keepout")
\t\t(keepout (tracks not_allowed) (vias not_allowed) (pads not_allowed))
\t\t(polygon (pts (xy 1 1) (xy 3 1) (xy 3 3) (xy 1 3))))
\t(via (at 10 4) (size 0.5) (drill 0.2) (layers "F.Cu" "B.Cu")
\t\t(net "GND") (uuid "via-ml"))
\t(footprint "X" (layer "F.Cu") (uuid "fp-ml") (at 5 4)
\t\t(property "Reference" "J1")
\t\t(pad "" np_thru_hole circle (at 0 0) (size 1.8 1.8)
\t\t\t(drill 1.8) (layers "*.Cu" "*.Mask") (uuid "pad-hole"))
\t\t(pad "1" smd roundrect (at 2 0) (size 0.6 2.3)
\t\t\t(layers "F.Cu") (net "SIG") (uuid "pad-smd")))
)
"""

    def test_arc_outline_multilayer_zone_and_keepout(self) -> None:
        pcb, report = parse_kicad_pcb_text(self.BOARD)
        self.assertEqual(report.converted["arcs"], 1)
        self.assertEqual(pcb.arcs[0].layer_id, 17)  # In3.Cu
        self.assertGreater(len(pcb.arcs[0].points), 2)
        self.assertTrue(any(t.is_arc for t in pcb.tracks))
        self.assertEqual(report.converted["outline_lines"], 4)
        self.assertEqual(report.converted["outline_arcs"], 1)
        self.assertEqual(len(pcb.board_outline), 1)
        self.assertEqual(sorted(p.layer_id for p in pcb.pours), [1, 2])
        self.assertEqual(report.skipped.get("zone_keepout_not_converted"), 1)
        self.assertIsNone(report.skipped.get("zone_missing_net_or_layer"))

    def test_studio_geometry_copper_layers_pads_vias(self) -> None:
        from layout_polish.studio.geometry import serialize_pcb_geometry

        pcb, _ = parse_kicad_pcb_text(self.BOARD)
        geom = serialize_pcb_geometry(pcb)
        self.assertEqual(
            [(l["label"], l["name"]) for l in geom["copper_layers"]],
            [("F", "F.Cu"), ("In1", "In1.Cu"), ("In2", "In2.Cu"),
             ("In3", "In3.Cu"), ("In4", "In4.Cu"), ("B", "B.Cu")],
        )
        self.assertEqual(geom["stats"]["copper_layers"], 6)
        self.assertEqual(geom["stats"]["arcs"], 1)
        self.assertEqual(len(geom["outlines"]), 1)
        hole_pad = next(p for p in geom["pads"] if p["tht"])
        self.assertEqual(hole_pad["shape"], "circle")
        self.assertAlmostEqual(hole_pad["hole_w"], 1.8 * MM_TO_MIL, places=1)
        self.assertEqual(hole_pad["layer_ids"], [1, 15, 16, 17, 18, 2])
        smd_pad = next(p for p in geom["pads"] if not p["tht"])
        self.assertEqual(smd_pad["shape"], "roundrect")
        self.assertEqual(smd_pad["layer_ids"], [1])
        self.assertEqual(geom["vias"][0]["layer_ids"], [1, 15, 16, 17, 18, 2])


if __name__ == "__main__":
    unittest.main()
