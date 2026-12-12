"""KiCad <= 7 numeric-net resolution + degradation notices.

Regression suite for the board-test defect: 19/28 opt-in boards use
`(net <id>)` references with `(net <id> "<name>")` declarations, and
the parser used the id verbatim as the net name, silently blinding
every name-based semantic check (M3/M4 = 0, NO_GROUND_POUR false
alarms, UNKNOWN layer roles) with no D-class notice. All fixtures are
small hand-built fragments; no board file is vendored.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.checkers.layer_roles import identify_layer_roles  # noqa: E402
from layout_polish.parser.kicad_pcb import parse_kicad_pcb_text  # noqa: E402
from layout_polish.selective import collect_findings  # noqa: E402

HEADER = """(kicad_pcb
\t(version 20221018)
\t(generator pcbnew)
\t(layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
\t(gr_rect (start 0 0) (end 100 100) (layer "Edge.Cuts"))
"""

FOOTER = ")\n"


def _board(body: str) -> str:
    return HEADER + body + FOOTER


NUMERIC_BOARD = _board("""\t(net 0 "")
\t(net 1 "GND")
\t(net 2 "+3V3")
\t(net 3 "SIG")
\t(segment (start 10 10) (end 20 10) (width 0.25) (layer "F.Cu") (net 3))
\t(via (at 20 10) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 1))
\t(zone (net 1) (net_name "GND") (layer "In1.Cu")
\t\t(polygon (pts (xy 5 5) (xy 95 5) (xy 95 95) (xy 5 95)))
\t\t(filled_polygon (layer "In1.Cu") (pts (xy 5 5) (xy 95 5) (xy 95 95) (xy 5 95))))
\t(footprint "R_0603" (layer "F.Cu") (at 15 15)
\t\t(pad "1" smd rect (at -0.8 0) (size 0.8 0.95) (layers "F.Cu") (net 2 "+3V3"))
\t\t(pad "2" smd rect (at 0.8 0) (size 0.8 0.95) (layers "F.Cu") (net 1 "GND")))
""")


class TestNumericNetResolution(unittest.TestCase):
    def test_all_conversion_sites_resolve(self) -> None:
        pcb, report = parse_kicad_pcb_text(NUMERIC_BOARD, source_name="num.kicad_pcb")
        self.assertEqual(pcb.tracks[0].net_name, "SIG")
        self.assertEqual(pcb.vias[0].net_name, "GND")
        self.assertEqual(pcb.pours[0].net_name, "GND")
        pads = next(iter(pcb.components.values())).pads
        self.assertEqual([p.net_name for p in pads], ["+3V3", "GND"])
        self.assertEqual(set(pcb.nets), {"SIG", "GND", "+3V3"})
        self.assertTrue(report.net_list_present)
        self.assertNotIn("net", report.unparsed_top_level)
        res = report.net_resolution
        self.assertFalse(res["degraded"])
        self.assertEqual(res["numeric_refs"], res["resolved_refs"])
        self.assertEqual(res["unresolved_net_ids"], [])
        # No degradation notice when every numeric net resolves.
        findings = collect_findings(pcb, None).findings
        self.assertFalse([f for f in findings if f.rule == "NET_NAME_UNRESOLVED"])

    def test_ground_plane_recognized_no_false_no_ground_pour(self) -> None:
        # Glasgow-class regression: a numeric-net board whose inner
        # layer is ~81% GND pour must read as GROUND_PLANE and must not
        # raise NO_GROUND_POUR (previously: UNKNOWN + false alarm).
        pcb, _ = parse_kicad_pcb_text(NUMERIC_BOARD)
        table = identify_layer_roles(pcb)
        self.assertEqual(table.layers[15].role, "GROUND_PLANE")
        findings = collect_findings(pcb, None).findings
        self.assertFalse([f for f in findings if f.rule == "NO_GROUND_POUR"])

    def test_missing_declaration_synthetic_identity_and_d_notice(self) -> None:
        text = _board("""\t(net 1 "GND")
\t(segment (start 10 10) (end 20 10) (width 0.25) (layer "F.Cu") (net 7))
\t(segment (start 20 10) (end 20 20) (width 0.25) (layer "F.Cu") (net 7))
\t(segment (start 30 10) (end 40 10) (width 0.25) (layer "F.Cu") (net 1))
""")
        pcb, report = parse_kicad_pcb_text(text)
        self.assertEqual(pcb.tracks[0].net_name, "__unresolved_net_7__")
        self.assertEqual(pcb.tracks[2].net_name, "GND")
        res = report.net_resolution
        self.assertTrue(res["degraded"])
        self.assertEqual(res["unresolved_net_ids"], [7])
        self.assertEqual(res["resolved_refs"], 1)
        findings = collect_findings(pcb, None).findings
        notices = [f for f in findings if f.rule == "NET_NAME_UNRESOLVED"]
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0].module, "PARSER")
        self.assertEqual(notices[0].alert_class, "D")
        self.assertTrue(notices[0].requires_human_review)
        self.assertFalse(notices[0].fixable)
        # Partial coverage is stated with counts, and other findings
        # carry the limitation instead of reading as clean.
        self.assertIn("[7]", notices[0].detail)
        others = [f for f in findings if f.module != "PARSER"]
        self.assertTrue(others)
        self.assertTrue(all(
            any("numeric net" in lim for lim in f.limitations) for f in others))

    def test_duplicate_same_name_declarations_resolve(self) -> None:
        text = _board("""\t(net 1 "GND")
\t(net 1 "GND")
\t(segment (start 10 10) (end 20 10) (width 0.25) (layer "F.Cu") (net 1))
\t(footprint "R_0603" (layer "F.Cu") (at 15 15)
\t\t(pad "1" smd rect (at 0 0) (size 0.8 0.95) (layers "F.Cu") (net 1 "GND")))
""")
        pcb, report = parse_kicad_pcb_text(text)
        self.assertEqual(pcb.tracks[0].net_name, "GND")
        self.assertFalse(report.net_resolution["degraded"])

    def test_conflicting_declarations_are_not_guessed(self) -> None:
        text = _board("""\t(net 3 "GND")
\t(net 3 "VCC")
\t(segment (start 10 10) (end 20 10) (width 0.25) (layer "F.Cu") (net 3))
""")
        pcb, report = parse_kicad_pcb_text(text)
        self.assertEqual(pcb.tracks[0].net_name, "__unresolved_net_3__")
        self.assertEqual(report.net_resolution["conflicting_net_ids"], [3])
        findings = collect_findings(pcb, None).findings
        notices = [f for f in findings if f.rule == "NET_NAME_UNRESOLVED"]
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0].alert_class, "D")

    def test_zone_net_name_conflicting_with_declaration(self) -> None:
        text = _board("""\t(net 1 "GND")
\t(zone (net 1) (net_name "AGND") (layer "In1.Cu")
\t\t(polygon (pts (xy 5 5) (xy 95 5) (xy 95 95) (xy 5 95)))
\t\t(filled_polygon (layer "In1.Cu") (pts (xy 5 5) (xy 95 5) (xy 95 95) (xy 5 95))))
""")
        pcb, report = parse_kicad_pcb_text(text)
        self.assertEqual(pcb.pours[0].net_name, "__unresolved_net_1__")
        self.assertEqual(report.net_resolution["conflicting_net_ids"], [1])

    def test_pad_inline_name_resolves_without_top_level_declaration(self) -> None:
        text = _board("""\t(segment (start 10 10) (end 20 10) (width 0.25) (layer "F.Cu") (net 5))
\t(footprint "R_0603" (layer "F.Cu") (at 15 15)
\t\t(pad "1" smd rect (at 0 0) (size 0.8 0.95) (layers "F.Cu") (net 5 "VBUS")))
""")
        pcb, report = parse_kicad_pcb_text(text)
        self.assertEqual(pcb.tracks[0].net_name, "VBUS")
        self.assertFalse(report.net_resolution["degraded"])

    def test_net_zero_is_unconnected_not_a_net(self) -> None:
        text = _board("""\t(net 0 "")
\t(net 1 "GND")
\t(segment (start 10 10) (end 20 10) (width 0.25) (layer "F.Cu") (net 0))
\t(via (at 20 10) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 0))
\t(footprint "R_0603" (layer "F.Cu") (at 15 15)
\t\t(pad "1" smd rect (at 0 0) (size 0.8 0.95) (layers "F.Cu") (net 0 "")))
""")
        pcb, report = parse_kicad_pcb_text(text)
        self.assertEqual(pcb.tracks[0].net_name, "")
        self.assertEqual(pcb.vias[0].net_name, "")
        pad = next(iter(pcb.components.values())).pads[0]
        self.assertEqual(pad.net_name, "")
        self.assertNotIn("", pcb.nets)
        self.assertNotIn("0", pcb.nets)
        res = report.net_resolution
        self.assertEqual(res["unconnected_refs"], 3)
        self.assertFalse(res["degraded"])

    def test_named_net_path_unchanged(self) -> None:
        text = _board("""\t(segment (start 10 10) (end 20 10) (width 0.25) (layer "F.Cu") (net "/SIG"))
\t(zone (net "GND") (layer "In1.Cu")
\t\t(polygon (pts (xy 5 5) (xy 95 5) (xy 95 95) (xy 5 95)))
\t\t(filled_polygon (layer "In1.Cu") (pts (xy 5 5) (xy 95 5) (xy 95 95) (xy 5 95))))
""")
        pcb, report = parse_kicad_pcb_text(text)
        self.assertEqual(pcb.tracks[0].net_name, "/SIG")
        self.assertEqual(pcb.pours[0].net_name, "GND")
        res = report.net_resolution
        self.assertEqual(res["named_refs"], 2)
        self.assertEqual(res["numeric_refs"], 0)
        self.assertFalse(res["degraded"])


class TestSilkscreenCoverageNotice(unittest.TestCase):
    def test_unconverted_silkscreen_is_d_notice_not_m1_clean(self) -> None:
        text = _board("""\t(gr_text "REV A" (at 50 5) (layer "F.SilkS"))
\t(footprint "R_0603" (layer "F.Cu") (at 15 15)
\t\t(fp_text reference "R1" (at 0 -1) (layer "F.SilkS"))
\t\t(pad "1" smd rect (at 0 0) (size 0.8 0.95) (layers "F.Cu") (net "SIG")))
""")
        pcb, report = parse_kicad_pcb_text(text)
        self.assertEqual(report.silkscreen["candidate_total"], 2)
        self.assertEqual(report.silkscreen["converted"], 0)
        self.assertFalse(report.silkscreen["m1_applicable"])
        findings = collect_findings(pcb, None).findings
        self.assertFalse([f for f in findings if f.module == "M1"])
        notices = [f for f in findings if f.rule == "SILKSCREEN_NOT_CONVERTED"]
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0].module, "PARSER")
        self.assertEqual(notices[0].alert_class, "D")
        self.assertTrue(notices[0].requires_human_review)

    def test_no_silkscreen_objects_no_notice(self) -> None:
        text = _board("""\t(segment (start 10 10) (end 20 10) (width 0.25) (layer "F.Cu") (net "SIG"))
""")
        pcb, report = parse_kicad_pcb_text(text)
        self.assertEqual(report.silkscreen["candidate_total"], 0)
        findings = collect_findings(pcb, None).findings
        self.assertFalse([f for f in findings if f.rule == "SILKSCREEN_NOT_CONVERTED"])


if __name__ == "__main__":
    unittest.main()
