"""Tests for M5 power return-plane, split-plane 2D crossings, domain mixing & SVG/HTML reports."""

from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.agent.domain_semantics import infer_domain_semantics
from layout_polish.agent.llm_client import resolve_endpoint
from layout_polish.checkers.diff_pair import audit_diff_pairs
from layout_polish.checkers.ground_plane import check_ground_system
from layout_polish.cli import main as cli_main
from layout_polish.optimizers.chamfer import chamfer_pcb
from layout_polish.optimizers.silkscreen import optimize_silkscreen
from layout_polish.parser.eprj3_loader import (
    ComponentItem,
    CopperPour,
    PadWorld,
    PcbModel,
    TrackSegment,
    ViaItem,
    load_eprj3_project,
)
from layout_polish.report.html_report import BoardAuditSnapshot, generate_html_report

SAMPLES = ROOT / "samples"


def _make_comp(
    comp_id: str,
    designator: str,
    x: float,
    y: float,
    pads_spec: list[tuple[str, str, float, float, float, float]],
    *,
    layer_id: int = 1,
    attrs: dict[str, object] | None = None,
) -> ComponentItem:
    pads = [
        PadWorld(
            component_id=comp_id,
            designator=designator,
            pad_id=f"{comp_id}_p{pnum}",
            pad_num=pnum,
            net_name=net,
            layer_id=layer_id,
            x=px,
            y=py,
            width=w,
            height=h,
        )
        for pnum, net, px, py, w, h in pads_spec
    ]
    return ComponentItem(
        comp_id=comp_id,
        designator=designator,
        footprint_uuid="",
        layer_id=layer_id,
        x=x,
        y=y,
        angle=0.0,
        attrs=dict(attrs or {}),
        pads=pads,
    )


class TestM5RealBoards(unittest.TestCase):
    def test_real_stm32f405_board_sy8089_dcdc_and_return_plane(self) -> None:
        proj = load_eprj3_project(SAMPLES / "stm32f405_board")
        pcb = proj.pcbs[0]
        self.assertEqual(pcb.active_copper_layers, [1, 2])
        self.assertGreaterEqual(len(pcb.keepout_regions), 2)
        self.assertTrue(any(p.filled_regions for p in pcb.pours))

        diffs = audit_diff_pairs(pcb, schematic=proj.schematic)
        diff_nets = {n for p in diffs.pairs for n in (p.pos_net, p.neg_net)}
        gnd = check_ground_system(pcb, proj.schematic, diff_pair_nets=diff_nets)

        self.assertEqual(gnd.ground_topology, "UNIFIED_GND")
        self.assertEqual(len(gnd.power_modules), 1)
        u3 = gnd.power_modules[0]
        self.assertEqual(u3.designator, "U3")
        self.assertIn("SY8089", u3.model)
        self.assertEqual(u3.module_type, "DCDC")
        self.assertEqual(u3.topology, "BUCK")
        self.assertEqual(u3.inductor, "L1")
        self.assertEqual(u3.vin_net, "+5V")
        self.assertEqual(u3.vout_net, "+3V3")
        self.assertGreaterEqual(u3.ic_gnd_coverage_pct, 90.0)
        self.assertIsNotNone(u3.ic_gnd_via_mm)
        self.assertLess(u3.ic_gnd_via_mm or 99.0, 2.0)
        self.assertIsNotNone(u3.inductor_gnd_coverage_pct)
        self.assertLess(u3.inductor_gnd_coverage_pct or 100.0, 85.0)
        self.assertIn("+3V3", u3.ref_layer_intruding_nets)
        self.assertGreater(len(gnd.split_crossings), 0)
        self.assertEqual(len(gnd.domain_mixing), 0)

    def test_real_current_0_20ma_board_mt3608b_tlv75733_and_analog_power_mixing(self) -> None:
        proj = load_eprj3_project(SAMPLES / "current_0_20ma_board")
        pcb = proj.pcbs[0]
        diffs = audit_diff_pairs(pcb, schematic=proj.schematic)
        diff_nets = {n for p in diffs.pairs for n in (p.pos_net, p.neg_net)}
        gnd = check_ground_system(pcb, proj.schematic, diff_pair_nets=diff_nets)

        self.assertEqual(gnd.ground_topology, "UNIFIED_GND")
        by_des = {m.designator: m for m in gnd.power_modules}
        self.assertIn("U1", by_des)
        self.assertIn("U2", by_des)

        u1 = by_des["U1"]
        self.assertIn("MT3608", u1.model)
        self.assertEqual(u1.module_type, "DCDC")
        self.assertEqual(u1.topology, "BOOST")
        self.assertEqual(u1.inductor, "L1")
        self.assertEqual(u1.catch_diode, "D1")
        self.assertIsNotNone(u1.cap_gnd_via_max_mm)
        self.assertGreater(u1.cap_gnd_via_max_mm or 0.0, 3.0)

        u2 = by_des["U2"]
        self.assertIn("TLV75733", u2.model)
        self.assertEqual(u2.module_type, "LDO")
        self.assertLess(u2.ic_gnd_coverage_pct, 75.0)
        self.assertIn("VBUS", u2.ref_layer_intruding_nets)
        self.assertGreater(u2.ic_gnd_via_mm or 0.0, 3.5)

        self.assertGreater(len(gnd.domain_mixing), 0)
        self.assertTrue(any("勿盲目割" in m.recommendation or "统一" in m.recommendation for m in gnd.domain_mixing))
        self.assertGreater(len(gnd.split_crossings), 0)

    def test_real_usb_hub_board_lp5907_ldo_and_split_crossings(self) -> None:
        proj = load_eprj3_project(SAMPLES / "usb_hub_board")
        pcb = proj.pcbs[0]
        diffs = audit_diff_pairs(pcb, schematic=proj.schematic)
        diff_nets = {n for p in diffs.pairs for n in (p.pos_net, p.neg_net)}
        gnd = check_ground_system(pcb, proj.schematic, diff_pair_nets=diff_nets)

        self.assertEqual(gnd.ground_topology, "UNIFIED_GND")
        by_des = {m.designator: m for m in gnd.power_modules}
        self.assertIn("U2", by_des)
        u2 = by_des["U2"]
        self.assertIn("LP5907", u2.model)
        self.assertEqual(u2.module_type, "LDO")
        self.assertLess(u2.ic_gnd_coverage_pct, 75.0)
        self.assertIn("+3V3", u2.ref_layer_intruding_nets)
        self.assertLess(u2.ic_gnd_via_mm or 99.0, 2.0)
        self.assertGreater(len(gnd.split_crossings), 0)
        self.assertEqual(len(gnd.domain_mixing), 0)


class TestM5FaultMatrixAndBoundaries(unittest.TestCase):
    def test_explicit_multi_ground_missing_bridge_and_cross_trench_detection(self) -> None:
        pcb = PcbModel(
            pcb_path=Path("multi_gnd.epcb2"),
            title="MultiGndMatrix",
            nets=["AGND", "DGND", "SIG_A", "USB_DP"],
            board_outline=[["R", 0, 1000, 1000, 1000, 0, 0]],
            pours=[
                CopperPour("p_agnd", "AGND", 2, "P_AGND", [["R", 20, 980, 460, 960, 0, 0]]),
                CopperPour("p_dgnd", "DGND", 2, "P_DGND", [["R", 520, 980, 460, 960, 0, 0]]),
            ],
            tracks=[
                # Single segment crossing AGND (x<480) -> gap (480..520) -> DGND (x>520)
                TrackSegment("t1", "USB_DP", 1, 200.0, 500.0, 800.0, 500.0, 8.0),
                # Two-segment trace whose vertex lands directly inside the split gap (x=500)!
                TrackSegment("t2a", "SIG_A", 1, 250.0, 300.0, 500.0, 300.0, 8.0),
                TrackSegment("t2b", "SIG_A", 1, 500.0, 300.0, 760.0, 300.0, 8.0),
            ],
        )

        # Case A: Missing single-point bridge
        gnd_a = check_ground_system(pcb)
        self.assertEqual(gnd_a.ground_topology, "MULTI_GND")
        codes_a = {i.code for i in gnd_a.issues}
        self.assertIn("MISSING_SINGLE_POINT_BRIDGE", codes_a)
        cross_domain = [c for c in gnd_a.split_crossings if c.kind == "CROSS_GROUND_DOMAIN"]
        self.assertEqual({c.net_name for c in cross_domain}, {"USB_DP", "SIG_A"})
        for c in cross_domain:
            self.assertAlmostEqual(c.x_mil, 500.0, delta=10.0)
            self.assertEqual({c.from_ground, c.to_ground}, {"AGND", "DGND"})

        # Case B: Add single 0-ohm bridge resistor -> missing-bridge error disappears
        pcb.components["r_tie1"] = _make_comp(
            "r_tie1",
            "R1",
            500.0,
            150.0,
            [("1", "AGND", 475.0, 150.0, 24.0, 24.0), ("2", "DGND", 525.0, 150.0, 24.0, 24.0)],
            attrs={"Value": "0R"},
        )
        gnd_b = check_ground_system(pcb)
        self.assertNotIn("MISSING_SINGLE_POINT_BRIDGE", {i.code for i in gnd_b.issues})
        self.assertIn("R1(AGND <-> DGND)", gnd_b.bridge_components)

        # Case C: Add a second distant bridge (>15mm away) -> triggers ground-loop warning
        pcb.components["r_tie2"] = _make_comp(
            "r_tie2",
            "R2",
            500.0,
            850.0,
            [("1", "AGND", 475.0, 850.0, 24.0, 24.0), ("2", "DGND", 525.0, 850.0, 24.0, 24.0)],
            attrs={"Value": "0R"},
        )
        gnd_c = check_ground_system(pcb)
        self.assertIn("MULTIPLE_GROUND_BRIDGES", {i.code for i in gnd_c.issues})

    def test_power_module_missing_gnd_copper_broken_return_and_sw_split(self) -> None:
        # DCDC U1 at (500, 500), L1 at (700, 500), C1 at (200, 500), C2 at (880, 500)
        # Layer 2 GND pours exist only on left (0..380) and right (640..1000), leaving void under U1 and split at 380..640!
        pcb = PcbModel(
            pcb_path=Path("broken_dcdc.epcb2"),
            title="BrokenDcdc",
            nets=["GND", "+5V", "+3V3", "SW_NODE"],
            board_outline=[["R", 0, 1000, 1000, 1000, 0, 0]],
            pours=[
                CopperPour("pg1", "GND", 2, "P_LEFT", [["R", 20, 980, 360, 960, 0, 0]]),
                CopperPour("pg2", "GND", 2, "P_RIGHT", [["R", 640, 980, 340, 960, 0, 0]]),
            ],
            vias=[
                ViaItem("v1", "GND", 200.0, 560.0, 24.0, 12.0),
                ViaItem("v2", "GND", 880.0, 560.0, 24.0, 12.0),
            ],
            tracks=[
                # SW node trace runs from U1(530,500) across void (380..640) into right GND pour (640..700)
                TrackSegment("sw1", "SW_NODE", 1, 320.0, 500.0, 720.0, 500.0, 14.0),
            ],
            components={
                "u1": _make_comp(
                    "u1",
                    "U1",
                    500.0,
                    500.0,
                    [
                        ("1", "+5V", 460.0, 540.0, 24.0, 24.0),
                        ("2", "GND", 500.0, 500.0, 36.0, 36.0),
                        ("3", "SW_NODE", 540.0, 500.0, 24.0, 24.0),
                        ("4", "+5V", 460.0, 460.0, 24.0, 24.0),
                        ("5", "+3V3", 540.0, 460.0, 24.0, 24.0),
                    ],
                    attrs={"Manufacturer Part": "SY8089AAAC"},
                ),
                "l1": _make_comp(
                    "l1",
                    "L1",
                    720.0,
                    500.0,
                    [("1", "SW_NODE", 690.0, 500.0, 40.0, 40.0), ("2", "+3V3", 760.0, 500.0, 40.0, 40.0)],
                ),
                "c1": _make_comp(
                    "c1",
                    "C1",
                    200.0,
                    500.0,
                    [("1", "+5V", 200.0, 530.0, 24.0, 24.0), ("2", "GND", 200.0, 470.0, 24.0, 24.0)],
                ),
                "c2": _make_comp(
                    "c2",
                    "C2",
                    880.0,
                    500.0,
                    [("1", "+3V3", 880.0, 530.0, 24.0, 24.0), ("2", "GND", 880.0, 470.0, 24.0, 24.0)],
                ),
            },
        )

        gnd = check_ground_system(pcb)
        self.assertEqual(len(gnd.power_modules), 1)
        u1 = gnd.power_modules[0]
        self.assertLess(u1.ic_gnd_coverage_pct, 10.0)
        self.assertFalse(u1.return_path_continuous)
        issue_codes = {i.code for i in u1.issues}
        self.assertIn("LOW_REF_GND_COVERAGE", issue_codes)
        self.assertIn("RETURN_PATH_SPLIT", issue_codes)
        self.assertTrue(any(c.kind == "SW_NODE_SPLIT_CROSSING" for c in gnd.split_crossings))

    def test_unified_ground_analog_power_mixing_and_llm_mock_fallback(self) -> None:
        pcb = PcbModel(
            pcb_path=Path("mix.epcb2"),
            title="UnifiedMix",
            nets=["GND", "+5V", "+3V3", "SW_LX", "SENSE_OUT"],
            board_outline=[["R", 0, 1000, 1000, 1000, 0, 0]],
            pours=[CopperPour("p1", "GND", 2, "P1", [["R", 20, 980, 960, 960, 0, 0]])],
            vias=[ViaItem("v1", "GND", 300.0, 500.0, 24.0, 12.0)],
            tracks=[
                TrackSegment("sw1", "SW_LX", 1, 320.0, 500.0, 420.0, 500.0, 12.0),
                # Sensitive analog trace runs just 60 mil (~1.5mm) away from L1/SW
                TrackSegment("an1", "SENSE_OUT", 1, 320.0, 560.0, 500.0, 560.0, 8.0),
            ],
            components={
                "u1": _make_comp(
                    "u1",
                    "U1",
                    280.0,
                    500.0,
                    [
                        ("1", "+5V", 260.0, 520.0, 20.0, 20.0),
                        ("2", "GND", 280.0, 500.0, 20.0, 20.0),
                        ("3", "SW_LX", 310.0, 500.0, 20.0, 20.0),
                        ("4", "+5V", 260.0, 480.0, 20.0, 20.0),
                        ("5", "+3V3", 310.0, 480.0, 20.0, 20.0),
                    ],
                    attrs={"Manufacturer Part": "SY8089AAAC"},
                ),
                "l1": _make_comp(
                    "l1",
                    "L1",
                    420.0,
                    500.0,
                    [("1", "SW_LX", 390.0, 500.0, 36.0, 36.0), ("2", "+3V3", 460.0, 500.0, 36.0, 36.0)],
                ),
                "u2": _make_comp(
                    "u2",
                    "U2",
                    520.0,
                    580.0,
                    [("1", "SENSE_OUT", 500.0, 560.0, 20.0, 20.0), ("2", "GND", 540.0, 580.0, 20.0, 20.0)],
                    attrs={"Manufacturer Part": "LM324PWRG"},
                ),
            },
        )
        gnd = check_ground_system(pcb)
        self.assertEqual(gnd.ground_topology, "UNIFIED_GND")
        self.assertGreater(len(gnd.domain_mixing), 0)
        self.assertTrue(any(m.kind == "DOMAIN_ZONE_OVERLAP" for m in gnd.domain_mixing))
        self.assertTrue(any("勿盲目割" in m.recommendation for m in gnd.domain_mixing))

        # Mocked LLM adds a real analog net while rejecting hallucinated designators/nets
        ep = resolve_endpoint("Google-Gemini")
        assert ep is not None
        fake_llm = {
            "vendor": "Google-Gemini",
            "model": ep.model,
            "content": json.dumps(
                {
                    "component_domains": {"U2": "ANALOG", "FAKE_U99": "ANALOG"},
                    "analog_nets": ["SENSE_OUT", "FAKE_NET_X"],
                }
            ),
        }
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "dummy"}, clear=False):
            with mock.patch("layout_polish.agent.domain_semantics.call_chat_completion", return_value=fake_llm):
                sem = infer_domain_semantics(pcb, endpoint=ep)
        self.assertEqual(sem.source, "Google-Gemini")
        self.assertNotIn("FAKE_U99", sem.component_domains)
        self.assertNotIn("FAKE_NET_X", sem.analog_nets)

        # Missing API key falls back offline cleanly
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "", "GOOGLE_API_KEY": ""}, clear=False):
            sem_off = infer_domain_semantics(pcb, endpoint=ep)
        self.assertEqual(sem_off.source, "rules")
        self.assertGreater(len(sem_off.notices), 0)

    def test_empty_board_and_no_pours_boundary(self) -> None:
        empty = PcbModel(pcb_path=Path("empty.epcb2"), title="EmptyBoard")
        gnd = check_ground_system(empty)
        self.assertEqual(gnd.ground_topology, "NO_GND")
        self.assertEqual(gnd.power_modules, [])
        self.assertEqual(gnd.split_crossings, [])
        self.assertEqual(gnd.domain_mixing, [])
        self.assertGreater(len(gnd.warnings), 0)

        with tempfile.TemporaryDirectory() as td:
            out_html = Path(td) / "empty.html"
            snap = BoardAuditSnapshot(
                pcb=empty,
                silk=mock.MagicMock(
                    total_visible=0,
                    total_conflicts=0,
                    total_issues=0,
                    pad_overlaps=[],
                    via_overlaps=[],
                    silk_overlaps=[],
                    out_of_board=[],
                    non_standard_angles=[],
                ),
                angles=[],
                decouple=mock.MagicMock(issues=[], checked_ic_pins=0, checked_caps=0),
                diff_audit=mock.MagicMock(pairs=[]),
                ground=gnd,
            )
            res = generate_html_report(project_name="EmptyProj", before=snap, out_path=out_html)
            self.assertTrue(res.out_path.is_file())
            txt = out_html.read_text(encoding="utf-8")
            self.assertIn("<svg", txt)
            self.assertIn("EmptyBoard", txt)


class TestVisualReportAndCli(unittest.TestCase):
    def test_cli_report_single_board_html_svg_content(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_html = Path(td) / "current_report.html"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(
                    [
                        "report",
                        str(SAMPLES / "current_0_20ma_board"),
                        "--out",
                        str(out_html),
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["ok"])
            self.assertFalse(payload["compare_mode"])
            self.assertTrue(out_html.is_file())
            content = out_html.read_text(encoding="utf-8")
            self.assertIn("<svg", content)
            self.assertIn('data-layer="board-outline"', content)
            self.assertIn('data-layer="pours-L2"', content)
            self.assertIn('data-layer="overlay-M5"', content)
            self.assertIn("MT3608B", content)
            self.assertIn("TLV75733PDBVR", content)
            # Zero external CDN scripts or stylesheets
            self.assertNotIn("<script src=", content)
            self.assertNotIn("<link rel=\"stylesheet\" href=", content)

    def test_cli_report_before_after_comparison_silkscreen_and_chamfer(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            # 1. Before/After M1 silkscreen on stm32f405_board copy
            copy1 = td_path / "stm32_copy"
            shutil.copytree(SAMPLES / "stm32f405_board", copy1)
            pcb1 = load_eprj3_project(copy1).pcbs[0]
            opt1 = optimize_silkscreen(pcb1, dry_run=False, validate=False)
            self.assertEqual(opt1.after.total_conflicts, 0)

            cmp_html_1 = td_path / "stm32_cmp.html"
            buf1 = io.StringIO()
            with redirect_stdout(buf1):
                rc1 = cli_main(
                    [
                        "report",
                        str(SAMPLES / "stm32f405_board"),
                        "--compare-after",
                        str(copy1),
                        "--out",
                        str(cmp_html_1),
                    ]
                )
            self.assertEqual(rc1, 0)
            res1 = json.loads(buf1.getvalue())
            self.assertTrue(res1["compare_mode"])
            self.assertLess(res1["delta_metrics"]["silk_conflicts"], 0)
            html1 = cmp_html_1.read_text(encoding="utf-8")
            self.assertIn('id="pcb-svg-before"', html1)
            self.assertIn('id="pcb-svg-after"', html1)
            self.assertIn('data-layer="overlay-diff"', html1)
            self.assertIn("M1 已优化位号", html1)

            # 2. Before/After M2 chamfer on usb_hub_board copy
            copy2 = td_path / "usbhub_copy"
            shutil.copytree(SAMPLES / "usb_hub_board", copy2)
            pcb2 = load_eprj3_project(copy2).pcbs[0]
            ch2 = chamfer_pcb(pcb2, dry_run=False, validate=False)
            self.assertGreater(len(ch2.applied), 0)

            cmp_html_2 = td_path / "usbhub_cmp.html"
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli_main(
                    [
                        "report",
                        str(SAMPLES / "usb_hub_board"),
                        "--compare-after",
                        str(copy2),
                        "--out",
                        str(cmp_html_2),
                    ]
                )
            self.assertEqual(rc2, 0)
            res2 = json.loads(buf2.getvalue())
            self.assertLess(res2["delta_metrics"]["angles_total"], 0)
            html2 = cmp_html_2.read_text(encoding="utf-8")
            self.assertIn("M2 新增 45° 倒角段", html2)


if __name__ == "__main__":
    unittest.main()
