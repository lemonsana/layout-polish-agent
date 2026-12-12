"""Tests for `.esch2` schematic parsing, M4 implicit diff-pair / op-amp filtering,
and M1 header/interface pin-label semantic generation & safe `.epcb2` writeback.
"""

from __future__ import annotations

import io
import json
import math
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import layout_polish.checkers.diff_pair as diff_pair_mod
from layout_polish.agent.llm_client import ModelEndpoint, resolve_endpoint
from layout_polish.agent.pin_semantics import infer_header_pin_labels
from layout_polish.agent.semantic import infer_semantic_diff_pairs
from layout_polish.bridge.lceda_cli import LcedaCli
from layout_polish.checkers.diff_pair import MIL_TO_MM, audit_diff_pairs, check_diff_pairs
from layout_polish.cli import main as cli_main
from layout_polish.optimizers.geometry2d import aabb_intersects_aabb
from layout_polish.optimizers.pin_labels import generate_pin_labels
from layout_polish.optimizers.silkscreen import audit_silkscreen
from layout_polish.optimizers.silkscreen_grid import SilkscreenObstacleMap
from layout_polish.parser.eprj3_loader import (
    ComponentItem,
    PadWorld,
    PcbModel,
    SilkscreenItem,
    TrackArc,
    TrackSegment,
    clear_parse_cache,
    load_eprj3_project,
    load_pcb_file,
    parse_log_documents,
)
from layout_polish.report.svg_renderer import render_board_svg
from tests._test_helpers import requires_lceda
from layout_polish.parser.esch2_loader import (
    SchComponent,
    SchematicModel,
    SchNet,
    SchPin,
    SchPinRef,
    load_schematic_file,
    merge_schematics,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SAMPLES_DIR = REPO_ROOT / "samples"


def _make_synthetic_pcb_and_sch_for_m4() -> tuple[PcbModel, SchematicModel]:
    """Build a synthetic PCB+Schematic with implicit USB/CAN/RS485/ETH pairs and an op-amp pair."""
    pcb = PcbModel(pcb_path=Path("synthetic_m4.epcb2"), title="SyntheticM4")
    sch = SchematicModel(sch_path=Path("synthetic_m4.esch2"), title="P1")

    def add_comp(
        des: str,
        model: str,
        desc: str,
        pins: list[tuple[str, str, str]],  # (pin_num, pin_name, net_name)
        block: str = "",
    ) -> None:
        sc = SchComponent(
            designator=des,
            part_number=model,
            device_title=model,
            symbol_title=model,
            description=desc,
            block_title=block,
        )
        pc = ComponentItem(comp_id=f"c_{des}", designator=des, footprint_uuid="fp", layer_id=1, x=100, y=100, angle=0)
        for idx, (pnum, pname, net) in enumerate(pins):
            sc.pins[pnum] = SchPin(designator=des, pin_id=f"p_{pnum}", pin_number=pnum, pin_name=pname, net_name=net)
            sch.pin_net_map[(des, pnum)] = net
            if net:
                if net not in sch.nets:
                    sch.nets[net] = SchNet(name=net, is_ground=(net == "GND"), is_power=(net in ("GND", "+3V3", "+5V")))
                sch.nets[net].pins.append(SchPinRef(designator=des, pin_number=pnum, pin_name=pname, device_name=model))
                if net not in pcb.nets:
                    pcb.nets.append(net)
            pc.pads.append(
                PadWorld(
                    component_id=pc.comp_id,
                    designator=des,
                    pad_id=f"pad_{des}_{pnum}",
                    pad_num=pnum,
                    net_name=net,
                    layer_id=1,
                    x=100 + idx * 50.0,
                    y=100.0,
                    width=25.0,
                    height=25.0,
                )
            )
        sch.components[des] = sc
        pcb.components[pc.comp_id] = pc

    # 1. Implicit USB pair named PA12 / PA11 across 22R series resistors (R1/R2 -> NET_1 / NET_2)
    add_comp("USB1", "TYPE-C 16P", "USB Type-C", [("A6", "DP1", "NET_1"), ("A7", "DN1", "NET_2"), ("A1", "GND", "GND")])
    add_comp("R1", "22R", "Resistor", [("1", "1", "NET_1"), ("2", "2", "PA12")])
    add_comp("R2", "22R", "Resistor", [("1", "1", "NET_2"), ("2", "2", "PA11")])
    add_comp("U1", "STM32F405RGT6", "ARM Cortex-M4", [("45", "PA12", "PA12"), ("44", "PA11", "PA11"), ("1", "TXD", "CAN_TX"), ("2", "RXD", "CAN_RX")])

    # 2. Implicit CAN transceiver pair named BUS_P / BUS_N (no CAN in net name) + single-ended CAN_TX/CAN_RX
    add_comp(
        "U2",
        "TJA1050T",
        "High-speed CAN transceiver",
        [("1", "TXD", "CAN_TX"), ("4", "RXD", "CAN_RX"), ("7", "CANH", "SIG_10"), ("6", "CANL", "SIG_11")],
    )

    # 3. Implicit RS485 transceiver pair named LINE_1 / LINE_2
    add_comp(
        "U3",
        "MAX485ESA",
        "RS485 transceiver",
        [("1", "RO", "UART_RX"), ("4", "DI", "UART_TX"), ("6", "A", "LINE_1"), ("7", "B", "LINE_2")],
    )

    # 4. Implicit Ethernet PHY pair named ETH_X1 / ETH_X2
    add_comp(
        "U4",
        "LAN8720A",
        "100Mbps Ethernet PHY",
        [("21", "TXP", "ETH_X1"), ("20", "TXN", "ETH_X2"), ("23", "RXP", "ETH_Y1"), ("22", "RXN", "ETH_Y2")],
    )

    # 5. Op-amp analog input pair named OP_IN+ / OP_IN- (MUST be excluded from HIGH_SPEED!)
    add_comp(
        "U5",
        "LM324PWRG",
        "放大器数:4;增益带宽积:1MHz;输入失调电压:3mV",
        [("3", "IN+", "OP_IN+"), ("2", "IN-", "OP_IN-"), ("1", "OUT", "OP_OUT")],
    )

    # 6. Custom pair only recognizable via LLM mock
    add_comp("U6", "CUSTOM_SERDES", "High-speed link", [("1", "CH0", "CUSTOM_A"), ("2", "CH1", "CUSTOM_B")])

    # Add exact known track lengths (in mil) so we can verify <0.1mm skew calculation accuracy
    def add_trace(net: str, length_mm: float) -> None:
        len_mil = length_mm / MIL_TO_MM
        pcb.tracks.append(TrackSegment(line_id=f"l_{net}", net_name=net, layer_id=1, x1=0.0, y1=0.0, x2=len_mil, y2=0.0, width=8.0))

    add_trace("NET_1", 12.500)
    add_trace("NET_2", 12.450)  # skew = 0.050 mm -> OK
    add_trace("PA12", 20.000)
    add_trace("PA11", 23.250)  # skew = 3.250 mm -> WARN
    add_trace("SIG_10", 30.000)
    add_trace("SIG_11", 30.800)  # skew = 0.800 mm -> OK
    add_trace("LINE_1", 40.000)
    add_trace("LINE_2", 42.600)  # skew = 2.600 mm -> WARN
    add_trace("ETH_X1", 18.000)
    add_trace("ETH_X2", 18.120)  # skew = 0.120 mm -> OK
    add_trace("ETH_Y1", 19.000)
    add_trace("ETH_Y2", 19.040)  # skew = 0.040 mm -> OK
    add_trace("OP_IN+", 10.000)
    add_trace("OP_IN-", 25.000)
    add_trace("CUSTOM_A", 15.000)
    add_trace("CUSTOM_B", 17.500)
    return pcb, sch


class TestEsch2Parser(unittest.TestCase):
    def test_three_real_boards_100pct_netlist_consistency(self) -> None:
        """All 3 real `.esch2` files match PCB `PAD_NET` ground truth 100% and merge multi-part ICs."""
        expected = {
            "stm32f405_board": {"min_comps": 60, "multipart": ("U4", 64, "STM32F405RGT6"), "block": ("H1", "扩展排针")},
            "current_0_20ma_board": {"min_comps": 75, "multipart": ("U4", 14, "LM324PWRG"), "block": ("H1", "OLED显示屏幕")},
            "usb_hub_board": {"min_comps": 64, "multipart": ("U8", 20, "STM32F070F6P6"), "block": ("H2", "下载接口")},
        }
        for board, cfg in expected.items():
            proj = load_eprj3_project(SAMPLES_DIR / board)
            self.assertEqual(len(proj.schematics), 1)
            sch = proj.schematic
            assert sch is not None
            pcb = proj.pcbs[0]

            self.assertGreaterEqual(len(sch.components), cfg["min_comps"])
            des, exp_pins, exp_model = cfg["multipart"]
            comp = sch.get_component(des)
            assert comp is not None
            self.assertEqual(len(comp.pins), exp_pins, f"{board} {des} multi-part pin merge mismatch")
            self.assertIn(exp_model, comp.display_model)

            b_des, exp_block = cfg["block"]
            b_comp = sch.get_component(b_des)
            assert b_comp is not None
            self.assertEqual(b_comp.block_title, exp_block)

            # Every named pin on PCB must match the resolved schematic net
            matched = 0
            total = 0
            for pcomp in pcb.components.values():
                for pad in pcomp.pads:
                    if pad.net_name and not pad.net_name.startswith("$"):
                        sch_net = sch.get_pin_net(pcomp.designator, pad.pad_num)
                        if sch_net:
                            total += 1
                            aliases = sch.nets[sch_net].aliases if sch_net in sch.nets else []
                            if pad.net_name == sch_net or pad.net_name in aliases:
                                matched += 1
            self.assertGreater(total, 150)
            self.assertEqual(matched, total, f"{board}: named net mismatch ({matched}/{total})")

    def test_yaxis_up_vs_down_wire_tjunction_short_symbol_and_multisheet_merge(self) -> None:
        """Verify TYAxisDirection (`up` vs omitted `down`), T-junctions, Short-Symbol, and sheet merging."""
        with tempfile.TemporaryDirectory() as td:
            p1 = Path(td) / "P1.esch2"
            p2 = Path(td) / "P2.esch2"
            lines_p1 = [
                '{"type":"DOCHEAD","ticket":1}||{"docType":"SYMBOL","uuid":"sym_r"}|',
                '{"type":"META","ticket":1,"id":"META"}||{"title":"RES","docType":2}|',
                # Pin 1 in Y-down (no yAxisDirection) at y=-10 => Y-up y=+10; Pin 2 in Y-up at y=-10
                '{"type":"PIN","ticket":1,"id":"p1"}||{"partId":"R.1","x":0,"y":-10,"length":5,"rotation":0}|',
                '{"type":"ATTR","ticket":1,"id":"a1"}||{"parentId":"p1","key":"Pin Number","value":"1"}|',
                '{"type":"ATTR","ticket":1,"id":"a2"}||{"parentId":"p1","key":"Pin Name","value":"A"}|',
                '{"type":"PIN","ticket":1,"id":"p2"}||{"partId":"R.1","x":0,"y":-10,"length":5,"rotation":0,"yAxisDirection":"up"}|',
                '{"type":"ATTR","ticket":1,"id":"a3"}||{"parentId":"p2","key":"Pin Number","value":"2"}|',
                '{"type":"ATTR","ticket":1,"id":"a4"}||{"parentId":"p2","key":"Pin Name","value":"B"}|',
                '{"type":"DOCHEAD","ticket":1}||{"docType":"SYMBOL","uuid":"sym_gnd"}|',
                '{"type":"META","ticket":1,"id":"META"}||{"title":"Ground-GND","docType":18}|',
                '{"type":"PIN","ticket":1,"id":"gp1"}||{"partId":"G.1","x":0,"y":0,"length":5,"rotation":0,"yAxisDirection":"up"}|',
                '{"type":"DOCHEAD","ticket":1}||{"docType":"SCH_PAGE","uuid":"page1"}|',
                '{"type":"META","ticket":1,"id":"META"}||{"title":"Sheet1"}|',
                '{"type":"COMPONENT","ticket":1,"id":"c1"}||{"partId":"R.1","x":100,"y":100,"rotation":0,"isMirror":false,"yAxisDirection":"up"}|',
                '{"type":"ATTR","ticket":1,"id":"ca1"}||{"parentId":"c1","key":"Symbol","value":"sym_r"}|',
                '{"type":"ATTR","ticket":1,"id":"ca2"}||{"parentId":"c1","key":"Designator","value":"R1"}|',
                '{"type":"COMPONENT","ticket":1,"id":"cg1"}||{"partId":"G.1","x":150,"y":90,"rotation":0,"isMirror":false,"yAxisDirection":"up"}|',
                '{"type":"ATTR","ticket":1,"id":"cga1"}||{"parentId":"cg1","key":"Symbol","value":"sym_gnd"}|',
                '{"type":"ATTR","ticket":1,"id":"cga2"}||{"parentId":"cg1","key":"Global Net Name","value":"GND"}|',
                # Horizontal wire passing through pin 1 at (100, 110) with T-junction label SIG_TOP
                '{"type":"WIRE","ticket":1,"id":"w1"}||{"zIndex":1}|',
                '{"type":"LINE","ticket":1,"id":"l1"}||{"startX":80,"startY":110,"endX":140,"endY":110,"lineGroup":"w1","yAxisDirection":"up"}|',
                '{"type":"ATTR","ticket":1,"id":"wa1"}||{"parentId":"w1","key":"NET","value":"SIG_TOP"}|',
                # Wire connecting pin 2 at (100, 90) to GND port at (150, 90)
                '{"type":"WIRE","ticket":1,"id":"w2"}||{"zIndex":2}|',
                '{"type":"LINE","ticket":1,"id":"l2"}||{"startX":100,"startY":90,"endX":150,"endY":90,"lineGroup":"w2","yAxisDirection":"up"}|',
            ]
            p1.write_text("\n".join(lines_p1) + "\n", encoding="utf-8", newline="\n")

            lines_p2 = [
                '{"type":"DOCHEAD","ticket":1}||{"docType":"SYMBOL","uuid":"sym_r"}|',
                '{"type":"META","ticket":1,"id":"META"}||{"title":"RES","docType":2}|',
                '{"type":"PIN","ticket":1,"id":"p1"}||{"partId":"R.1","x":0,"y":0,"length":5,"rotation":0,"yAxisDirection":"up"}|',
                '{"type":"ATTR","ticket":1,"id":"a1"}||{"parentId":"p1","key":"Pin Number","value":"1"}|',
                '{"type":"ATTR","ticket":1,"id":"a2"}||{"parentId":"p1","key":"Pin Name","value":"A"}|',
                '{"type":"DOCHEAD","ticket":1}||{"docType":"SCH_PAGE","uuid":"page2"}|',
                '{"type":"META","ticket":1,"id":"META"}||{"title":"Sheet2"}|',
                '{"type":"COMPONENT","ticket":1,"id":"c2"}||{"partId":"R.1","x":20,"y":20,"rotation":0,"isMirror":false,"yAxisDirection":"up"}|',
                '{"type":"ATTR","ticket":1,"id":"ca1"}||{"parentId":"c2","key":"Symbol","value":"sym_r"}|',
                '{"type":"ATTR","ticket":1,"id":"ca2"}||{"parentId":"c2","key":"Designator","value":"R2"}|',
                '{"type":"WIRE","ticket":1,"id":"w3"}||{"zIndex":1}|',
                '{"type":"LINE","ticket":1,"id":"l3"}||{"startX":20,"startY":20,"endX":50,"endY":20,"lineGroup":"w3","yAxisDirection":"up"}|',
                '{"type":"ATTR","ticket":1,"id":"wa3"}||{"parentId":"w3","key":"NET","value":"SIG_TOP"}|',
            ]
            p2.write_text("\n".join(lines_p2) + "\n", encoding="utf-8", newline="\n")

            s1 = load_schematic_file(p1)
            s2 = load_schematic_file(p2)
            self.assertEqual(s1.get_pin_net("R1", "1"), "SIG_TOP")
            self.assertEqual(s1.get_pin_net("R1", "2"), "GND")
            merged = merge_schematics([s1, s2], project_name="DualSheet")
            assert merged is not None
            self.assertEqual(len(merged.pages), 2)
            self.assertEqual({p.designator for p in merged.get_net_pins("SIG_TOP")}, {"R1", "R2"})


    def test_parse_log_documents_cache_hit_and_invalidation(self) -> None:
        """Phase 5: repeated parses of an unchanged file share one object; edits invalidate it."""
        src = next((SAMPLES_DIR / "stm32f405_board").rglob("*.epcb2"))
        with tempfile.TemporaryDirectory() as td:
            copy = Path(td) / src.name
            shutil.copy2(src, copy)
            clear_parse_cache()
            first = parse_log_documents(copy)
            self.assertIs(parse_log_documents(copy), first)
            orig = copy.read_bytes()
            copy.write_bytes(orig + b" ")
            second = parse_log_documents(copy)
            self.assertIsNot(second, first)
            copy.write_bytes(orig)
            self.assertEqual(parse_log_documents(copy), first)
            clear_parse_cache()

class TestM4SemanticDiffPairs(unittest.TestCase):
    def test_real_boards_implicit_usb_and_opamp_false_positive_removal(self) -> None:
        """Real board 1 finds implicit PA12/PA11 USB pair; Real board 2 removes IN+/IN- op-amp false positive."""
        # Board 1: stm32f405_board
        proj1 = load_eprj3_project(SAMPLES_DIR / "stm32f405_board")
        res1 = audit_diff_pairs(proj1.pcbs[0], schematic=proj1.schematic)
        pair_map1 = {(p.pos_net, p.neg_net): p for p in res1.pairs}
        self.assertIn(("USB_D+", "USB_D-"), pair_map1)
        self.assertIn(("PA12", "PA11"), pair_map1)
        pa_pair = pair_map1[("PA12", "PA11")]
        self.assertEqual(pa_pair.protocol, "USB")
        self.assertEqual(pa_pair.source, "sch_rules")
        self.assertEqual(pa_pair.status, "OK")
        self.assertEqual(pa_pair.skew_threshold_mm, 2.0)
        # Main-path length excludes the Type-C A6/B6 & A7/B7 shorting bridge stubs while raw preserves total copper
        self.assertAlmostEqual(pa_pair.pos_length_mm, 24.592, delta=0.02)
        self.assertAlmostEqual(pa_pair.neg_length_mm, 24.036, delta=0.02)
        self.assertAlmostEqual(pa_pair.pos_raw_length_mm, 26.439, delta=0.02)
        self.assertAlmostEqual(pa_pair.neg_raw_length_mm, 26.452, delta=0.02)
        self.assertGreater(pa_pair.pos_stub_length_mm, 1.5)
        self.assertGreater(pa_pair.neg_stub_length_mm, 2.0)
        self.assertLess(pa_pair.skew_mm, 1.0)
        self.assertIsNotNone(pa_pair.coupling)
        assert pa_pair.coupling is not None
        self.assertEqual(pa_pair.coupling.coupling_status, "OK")
        self.assertEqual(pa_pair.coupling.coupled_ratio_pct, 100.0)
        self.assertLess(pa_pair.coupling.avg_spacing_mm, 0.8)

        # Board 2: current_0_20ma_board -> IN+/IN- on INA199 must NOT be reported as HIGH_SPEED diff pair
        proj2 = load_eprj3_project(SAMPLES_DIR / "current_0_20ma_board")
        # Without schematic, raw naming rule still catches IN+/IN-
        raw2 = check_diff_pairs(proj2.pcbs[0])
        self.assertTrue(any({p.pos_net, p.neg_net} == {"IN+", "IN-"} for p in raw2))
        # With schematic, IN+/IN- is accurately excluded as analog amplifier input
        res2 = audit_diff_pairs(proj2.pcbs[0], schematic=proj2.schematic)
        self.assertEqual(len(res2.pairs), 1)
        self.assertEqual((res2.pairs[0].pos_net, res2.pairs[0].neg_net), ("USB_D+", "USB_D-"))
        self.assertEqual(len(res2.excluded_analog_pairs), 1)
        self.assertEqual({res2.excluded_analog_pairs[0].pos_net, res2.excluded_analog_pairs[0].neg_net}, {"IN+", "IN-"})
        self.assertIn("INA199", res2.excluded_analog_pairs[0].reason)

        # Board 3: usb_hub_board -> preserves all 5 USB pairs, 2 skew WARNs, and flags DP2/DM2 decoupling split
        proj3 = load_eprj3_project(SAMPLES_DIR / "usb_hub_board")
        res3 = audit_diff_pairs(proj3.pcbs[0], schematic=proj3.schematic, warn_skew_mm=2.0)
        self.assertEqual(len(res3.pairs), 5)
        self.assertEqual(sum(1 for p in res3.pairs if p.status == "WARN"), 2)
        dp2_pair = next(p for p in res3.pairs if p.pos_net == "DP2" and p.neg_net == "DM2")
        self.assertIsNotNone(dp2_pair.coupling)
        assert dp2_pair.coupling is not None
        self.assertEqual(dp2_pair.coupling.coupling_status, "WARN")
        self.assertGreaterEqual(len(dp2_pair.coupling.decoupled_segments), 1)
        self.assertGreater(dp2_pair.coupling.uncoupled_length_mm, 5.0)

    def test_synthetic_implicit_diff_pair_matrix_and_skew_precision(self) -> None:
        """Constructed USB/CAN/RS485/ETH implicit pairs achieve 100% recall (>=90%) and <0.01mm skew error."""
        pcb, sch = _make_synthetic_pcb_and_sch_for_m4()
        res = audit_diff_pairs(pcb, schematic=sch, warn_skew_mm=2.0)
        by_pair = {frozenset((p.pos_net, p.neg_net)): p for p in res.pairs}

        expected_pairs = [
            ("USB", {"NET_1", "NET_2"}, 0.050, "OK"),
            ("USB", {"PA12", "PA11"}, 3.250, "WARN"),
            ("CAN", {"SIG_10", "SIG_11"}, 0.800, "OK"),
            ("RS485", {"LINE_1", "LINE_2"}, 2.600, "WARN"),
            ("ETH", {"ETH_X1", "ETH_X2"}, 0.120, "OK"),
            ("ETH", {"ETH_Y1", "ETH_Y2"}, 0.040, "OK"),
        ]
        for proto, key_set, exp_skew, exp_status in expected_pairs:
            key = frozenset(key_set)
            self.assertIn(key, by_pair, f"Missing implicit {proto} pair {key_set}")
            rep = by_pair[key]
            self.assertEqual(rep.protocol, proto)
            self.assertEqual(rep.status, exp_status)
            self.assertLess(abs(rep.skew_mm - exp_skew), 0.01)

        # Single-ended CAN_TX/CAN_RX and UART_TX/UART_RX MUST NOT be misclassified as diff pairs
        self.assertNotIn(frozenset(("CAN_TX", "CAN_RX")), by_pair)
        self.assertNotIn(frozenset(("UART_TX", "UART_RX")), by_pair)
        # Op-amp OP_IN+/OP_IN- MUST be excluded
        self.assertNotIn(frozenset(("OP_IN+", "OP_IN-")), by_pair)
        self.assertTrue(any({e.pos_net, e.neg_net} == {"OP_IN+", "OP_IN-"} for e in res.excluded_analog_pairs))

    def test_llm_mock_and_offline_fallback_for_m4(self) -> None:
        """Mocked Gemini adds valid implicit pair while rejecting hallucinated nets; missing key falls back offline."""
        pcb, sch = _make_synthetic_pcb_and_sch_for_m4()
        ep = ModelEndpoint("Google-Gemini", "gemini-3.5-flash-lite", "https://example.invalid/v1")

        # 1. Mocked LLM returning 1 valid pair + 2 hallucinated/illegal pairs (guardrail check)
        fake_llm_resp = {
            "vendor": "Google-Gemini",
            "model": "gemini-3.5-flash-lite",
            "content": json.dumps(
                {
                    "implicit_pairs": [
                        {"protocol": "LVDS", "pos_net": "CUSTOM_A", "neg_net": "CUSTOM_B", "confidence": 0.94, "reason": "高速差分链"},
                        {"protocol": "USB", "pos_net": "NONEXISTENT_P", "neg_net": "NONEXISTENT_N", "confidence": 0.99, "reason": "幻觉"},
                        {"protocol": "USB", "pos_net": "GND", "neg_net": "PA12", "confidence": 0.99, "reason": "非法电源"},
                    ],
                    "exclude_analog_pairs": [],
                },
                ensure_ascii=False,
            ),
        }
        with mock.patch.dict(os.environ, {"LLM_API_KEY": "test-dummy-key"}, clear=False):
            with mock.patch("layout_polish.agent.semantic.call_chat_completion", return_value=fake_llm_resp):
                res = audit_diff_pairs(pcb, schematic=sch, endpoint=ep)
        self.assertEqual(res.semantic_source, "Google-Gemini")
        pair_keys = {frozenset((p.pos_net, p.neg_net)) for p in res.pairs}
        self.assertIn(frozenset(("CUSTOM_A", "CUSTOM_B")), pair_keys)
        self.assertNotIn(frozenset(("NONEXISTENT_P", "NONEXISTENT_N")), pair_keys)
        self.assertNotIn(frozenset(("GND", "PA12")), pair_keys)

        # 2. Missing API key -> automatic offline deterministic fallback with notice
        with mock.patch.dict(os.environ, {"LLM_API_KEY": ""}, clear=False):
            res_off = infer_semantic_diff_pairs(pcb, sch, [], endpoint=ep)
        self.assertEqual(res_off.source, "sch_rules")
        self.assertTrue(len(res_off.notices) >= 1)
        self.assertGreaterEqual(len(res_off.implicit_pairs), 5)

    def test_m4_protocol_skew_thresholds_override_and_dead_code_removed(self) -> None:
        """Verify dead `DIFF_PATTERNS` is gone and protocol-tiered Skew thresholds + overrides work."""
        self.assertFalse(hasattr(diff_pair_mod, "DIFF_PATTERNS"))

        pcb = PcbModel(
            pcb_path=Path("proto_thresholds.epcb2"),
            title="ProtoThresholds",
            nets=[
                "USB_HS_D+", "USB_HS_D-",
                "USB_D+", "USB_D-",
                "ETH_TX+", "ETH_TX-",
                "CANH", "CANL",
                "RS485_A", "RS485_B",
            ],
        )

        def add_pair_traces(pnet: str, nnet: str, p_mm: float, n_mm: float, y_mil: float) -> None:
            pcb.tracks.append(TrackSegment(f"t_{pnet}", pnet, 1, 0.0, y_mil, p_mm / MIL_TO_MM, y_mil, 8.0))
            pcb.tracks.append(TrackSegment(f"t_{nnet}", nnet, 1, 0.0, y_mil + 16.0, n_mm / MIL_TO_MM, y_mil + 16.0, 8.0))

        add_pair_traces("USB_HS_D+", "USB_HS_D-", 20.0, 20.8, 100.0)   # skew 0.8mm > 0.5mm -> WARN
        add_pair_traces("USB_D+", "USB_D-", 20.0, 21.2, 200.0)         # skew 1.2mm <= 2.0mm -> OK
        add_pair_traces("ETH_TX+", "ETH_TX-", 20.0, 22.4, 300.0)       # skew 2.4mm > 2.0mm -> WARN
        add_pair_traces("CANH", "CANL", 40.0, 45.0, 400.0)             # skew 5.0mm <= 10.0mm -> OK
        add_pair_traces("RS485_A", "RS485_B", 40.0, 52.0, 500.0)       # skew 12.0mm > 10.0mm -> WARN

        res_def = audit_diff_pairs(pcb)
        by_p = {p.pos_net: p for p in res_def.pairs}
        self.assertEqual(by_p["USB_HS_D+"].protocol, "USB_HS")
        self.assertEqual(by_p["USB_HS_D+"].skew_threshold_mm, 0.5)
        self.assertEqual(by_p["USB_HS_D+"].status, "WARN")
        self.assertEqual(by_p["USB_D+"].skew_threshold_mm, 2.0)
        self.assertEqual(by_p["USB_D+"].status, "OK")
        self.assertEqual(by_p["ETH_TX+"].protocol, "ETH")
        self.assertEqual(by_p["ETH_TX+"].skew_threshold_mm, 2.0)
        self.assertEqual(by_p["ETH_TX+"].status, "WARN")
        self.assertEqual(by_p["CANH"].skew_threshold_mm, 10.0)
        self.assertEqual(by_p["CANH"].status, "OK")
        self.assertEqual(by_p["RS485_A"].skew_threshold_mm, 10.0)
        self.assertEqual(by_p["RS485_A"].status, "WARN")

        # Global override warn_skew_mm=1.0 turns USB (1.2mm) and CAN (5.0mm) into WARN
        res_ovr = audit_diff_pairs(pcb, warn_skew_mm=1.0)
        by_o = {p.pos_net: p for p in res_ovr.pairs}
        self.assertEqual(by_o["USB_D+"].status, "WARN")
        self.assertEqual(by_o["CANH"].status, "WARN")
        self.assertEqual(by_o["CANH"].skew_threshold_mm, 1.0)

        # Selective protocol table override
        res_custom = audit_diff_pairs(pcb, protocol_thresholds_mm={"CAN": 3.0})
        by_c = {p.pos_net: p for p in res_custom.pairs}
        self.assertEqual(by_c["CANH"].status, "WARN")
        self.assertEqual(by_c["USB_D+"].status, "OK")

    def test_m4_copper_arc_stub_pruning_and_series_resistor_end_to_end(self) -> None:
        """Verify copper ARC true arc length, stub removal, and end-to-end aggregation across 22R resistors."""
        # Build a real .epcb2 log file containing a Layer-1 copper ARC + straight tracks + 22R series resistors
        r_mil = 200.0
        arc_len_mm = (0.5 * math.pi * r_mil) * MIL_TO_MM  # exact 90° quarter-circle = 7.9796 mm
        with tempfile.TemporaryDirectory() as td:
            epcb = Path(td) / "arc_series.epcb2"
            # USB1 (0, 100/120) -> R1/R2 (400, 300/320) -> U1 (800, 300/320)
            lines = [
                '{"type":"DOCHEAD","ticket":1}||{"docType":"PCB","uuid":"pcb_arc"}|',
                '{"type":"NET","ticket":2,"id":"[\\"NET\\",\\"USB_D+\\"]"}||{"netName":"USB_D+"}|',
                '{"type":"NET","ticket":3,"id":"[\\"NET\\",\\"USB_D-\\"]"}||{"netName":"USB_D-"}|',
                '{"type":"NET","ticket":4,"id":"[\\"NET\\",\\"MCU_DP\\"]"}||{"netName":"MCU_DP"}|',
                '{"type":"NET","ticket":5,"id":"[\\"NET\\",\\"MCU_DM\\"]"}||{"netName":"MCU_DM"}|',
                # USB_D+: straight (0,100)->(200,100) [5.080mm] + 90° CCW ARC (200,100)->(400,300) [7.980mm] = 13.060mm
                # PLUS a dangling 236.22 mil (~6.000mm) T-stub off (100,100)->(100,-136.22)!
                '{"type":"LINE","ticket":6,"id":"lp1"}||{"layerId":1,"netName":"USB_D+","startX":0,"startY":100,"endX":200,"endY":100,"width":8,"locked":false}|',
                '{"type":"ARC","ticket":7,"id":"ap1"}||{"layerId":1,"netName":"USB_D+","startX":200,"startY":100,"endX":400,"endY":300,"angle":90,"width":8,"arcType":"DOT","locked":false}|',
                '{"type":"LINE","ticket":8,"id":"lp_stub"}||{"layerId":1,"netName":"USB_D+","startX":100,"startY":100,"endX":100,"endY":-136.22,"width":8,"locked":false}|',
                # USB_D-: straight (0,120)->(450,120) [11.430mm] + (450,120)->(450,231.02) [2.820mm] = 14.250mm (skew vs D+ = 1.190mm <= 2.0 OK)
                '{"type":"LINE","ticket":9,"id":"ln1"}||{"layerId":1,"netName":"USB_D-","startX":0,"startY":120,"endX":450,"endY":120,"width":8,"locked":false}|',
                '{"type":"LINE","ticket":10,"id":"ln2"}||{"layerId":1,"netName":"USB_D-","startX":450,"startY":120,"endX":450,"endY":231.02,"width":8,"locked":false}|',
                # Downstream across R1/R2: MCU_DP = 10.000mm (393.70 mil), MCU_DM = 11.500mm (452.76 mil) -> skew = 1.500mm <= 2.0 OK
                # End-to-end across R1/R2: pos = 23.060mm, neg = 25.750mm -> e2e skew = 2.690mm > 2.0mm -> WARN!
                '{"type":"LINE","ticket":11,"id":"lmp"}||{"layerId":1,"netName":"MCU_DP","startX":450,"startY":300,"endX":843.701,"endY":300,"width":8,"locked":false}|',
                '{"type":"LINE","ticket":12,"id":"lmn"}||{"layerId":1,"netName":"MCU_DM","startX":450,"startY":280,"endX":902.756,"endY":280,"width":8,"locked":false}|',
            ]
            epcb.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
            pcb = load_pcb_file(epcb)

        # Attach terminal components (USB1, R1=22R, R2=22R, U1) so copper graph & series-resistor tracer resolve endpoints
        self.assertEqual(len(pcb.arcs), 1)
        self.assertAlmostEqual(pcb.arcs[0].arc_length * MIL_TO_MM, arc_len_mm, delta=0.01)

        def add_comp_pads(cid: str, des: str, pads_spec: list[tuple[str, str, float, float]], value: str = "") -> None:
            comp = ComponentItem(cid, des, "fp", 1, pads_spec[0][2], pads_spec[0][3], 0.0, attrs={"Value": value} if value else {})
            for pnum, net, px, py in pads_spec:
                comp.pads.append(PadWorld(cid, des, f"{cid}_{pnum}", pnum, net, 1, px, py, 20.0, 20.0))
            pcb.components[cid] = comp

        add_comp_pads("c_usb", "USB1", [("1", "USB_D+", 0.0, 100.0), ("2", "USB_D-", 0.0, 120.0)])
        add_comp_pads("c_r1", "R1", [("1", "USB_D+", 400.0, 300.0), ("2", "MCU_DP", 450.0, 300.0)], value="22R")
        add_comp_pads("c_r2", "R2", [("1", "USB_D-", 450.0, 231.02), ("2", "MCU_DM", 450.0, 280.0)], value="22R")
        add_comp_pads("c_u1", "U1", [("1", "MCU_DP", 843.701, 300.0), ("2", "MCU_DM", 902.756, 280.0)])

        res = audit_diff_pairs(pcb)
        usb_rep = next(p for p in res.pairs if p.pos_net == "USB_D+")
        # Dangling 6.0mm stub excluded from main length and accounted in pos_stub_length_mm!
        expected_pos_mm = 200.0 * MIL_TO_MM + arc_len_mm  # 13.060 mm
        self.assertAlmostEqual(usb_rep.pos_length_mm, expected_pos_mm, delta=0.02)
        self.assertAlmostEqual(usb_rep.pos_stub_length_mm, 6.000, delta=0.02)
        self.assertAlmostEqual(usb_rep.pos_arc_length_mm, arc_len_mm, delta=0.02)
        self.assertEqual(usb_rep.status, "OK")
        # Cross-series-resistor end-to-end summary detects cumulative 2.690mm skew > 2.0mm -> WARN!
        self.assertEqual(usb_rep.series_components, ["R1", "R2"])
        self.assertEqual(usb_rep.chained_pos_nets, ["USB_D+", "MCU_DP"])
        self.assertEqual(usb_rep.chained_neg_nets, ["USB_D-", "MCU_DM"])
        self.assertAlmostEqual(usb_rep.end_to_end_pos_length_mm, expected_pos_mm + 10.0, delta=0.03)
        self.assertAlmostEqual(usb_rep.end_to_end_neg_length_mm, 14.250 + 11.5, delta=0.03)
        self.assertAlmostEqual(usb_rep.end_to_end_skew_mm, 2.690, delta=0.03)
        self.assertEqual(usb_rep.end_to_end_status, "WARN")
        self.assertEqual(len(res.end_to_end_chains), 1)

        # With aggregate_series=True, the pair reports end-to-end total directly as WARN
        res_agg = audit_diff_pairs(pcb, aggregate_series=True)
        self.assertEqual(len(res_agg.pairs), 1)
        self.assertEqual(res_agg.pairs[0].status, "WARN")
        self.assertAlmostEqual(res_agg.pairs[0].skew_mm, 2.690, delta=0.03)

    def test_m4_parallel_coupling_and_svg_decoupled_highlight(self) -> None:
        """Verify parallel coupling metrics catch split sections and SVG highlights both ARCs & splits."""
        pcb = PcbModel(
            pcb_path=Path("coupling.epcb2"),
            title="CouplingTest",
            nets=["DP1", "DM1", "DP2", "DM2"],
            board_outline=[["R", -50.0, 600.0, 1500.0, 700.0, 0.0, 0.0]],
        )
        # Pair 1 (DP1/DM1): tightly coupled at 16 mil (~0.406mm) across 1000 mil (~25.4mm)
        pcb.tracks.extend([
            TrackSegment("p1a", "DP1", 1, 0.0, 100.0, 1000.0, 100.0, 8.0),
            TrackSegment("n1a", "DM1", 1, 0.0, 116.0, 1000.0, 116.0, 8.0),
        ])
        # Pair 2 (DP2/DM2): tightly coupled for 400 mil, then splits 120 mil (~3.048mm) apart for 500 mil (~12.7mm),
        # then rejoins tightly for 400 mil, plus includes a smooth copper ARC!
        arc_p2 = TrackArc("arc_dp2", "DP2", 1, 1300.0, 300.0, 1360.0, 360.0, 90.0, 8.0)
        pcb.arcs.append(arc_p2)
        pcb.tracks.extend([
            TrackSegment("p2a", "DP2", 1, 0.0, 300.0, 400.0, 300.0, 8.0),
            TrackSegment("p2b", "DP2", 1, 400.0, 300.0, 400.0, 420.0, 8.0),
            TrackSegment("p2c", "DP2", 1, 400.0, 420.0, 900.0, 420.0, 8.0),
            TrackSegment("p2d", "DP2", 1, 900.0, 420.0, 900.0, 300.0, 8.0),
            TrackSegment("p2e", "DP2", 1, 900.0, 300.0, 1300.0, 300.0, 8.0),
            *arc_p2.to_segments(),
            TrackSegment("n2a", "DM2", 1, 0.0, 284.0, 1300.0, 284.0, 8.0),
        ])

        res = audit_diff_pairs(pcb)
        by_pos = {p.pos_net: p for p in res.pairs}
        c1 = by_pos["DP1"].coupling
        c2 = by_pos["DP2"].coupling
        assert c1 is not None and c2 is not None

        self.assertEqual(c1.coupling_status, "OK")
        self.assertAlmostEqual(c1.avg_spacing_mm, 16.0 * MIL_TO_MM, delta=0.02)
        self.assertEqual(c1.decoupled_segments, [])
        self.assertEqual(c1.coupled_ratio_pct, 100.0)

        self.assertEqual(c2.coupling_status, "WARN")
        self.assertGreater(c2.max_spacing_mm, 3.0)
        self.assertGreater(c2.uncoupled_length_mm, 12.0)
        self.assertEqual(len(c2.decoupled_segments), 1)
        self.assertLess(c2.coupled_ratio_pct, 70.0)

        # SVG renderer highlights both copper ARC and M4 decoupled split segment
        svg = render_board_svg(pcb, diff_audit=res)
        self.assertIn('data-primitive="arc"', svg)
        self.assertIn('data-m4-kind="decoupled"', svg)
        self.assertIn("M4 解耦分叉风险 DP2/DM2", svg)


class TestM1PinLabelsAndWriteback(unittest.TestCase):
    def test_semantic_pin_label_accuracy_across_real_boards_ge_95pct(self) -> None:
        """Verify >=95% (actual 100%) pin-label semantic accuracy across all 3 real boards."""
        ground_truth: dict[str, dict[tuple[str, str], str]] = {
            "current_0_20ma_board": {
                ("H1", "1"): "GND",
                ("H1", "2"): "3V3",
                ("H1", "3"): "SCL",
                ("H1", "4"): "SDA",
                ("H2", "1"): "3V3",
                ("H2", "2"): "SWCLK",
                ("H2", "3"): "SWDIO",
                ("H2", "4"): "GND",
                ("CN1", "1"): "IOUT",
                ("CN1", "2"): "GND",
                ("CN2", "1"): "IOUT",
                ("CN2", "2"): "GND",
                ("CN3", "1"): "VIN",
                ("CN3", "2"): "GND",
            },
            "usb_hub_board": {
                ("H1", "1"): "GND",
                ("H1", "2"): "3V3",
                ("H1", "3"): "SCL",
                ("H1", "4"): "SDA",
                ("H2", "1"): "GND",
                ("H2", "2"): "SWDIO",
                ("H2", "3"): "SWCLK",
                ("H2", "4"): "3V3",
            },
            "stm32f405_board": {
                ("H1", "1"): "PC0",
                ("H1", "5"): "PA0",
                ("H1", "24"): "BOOT1",
                ("H1", "33"): "SWDIO",
                ("H1", "34"): "SWCLK",
                ("H1", "35"): "GND",
                ("H1", "38"): "3V3",
                ("H1", "40"): "5V",
            },
        }
        correct = 0
        total = 0
        for board, expected_map in ground_truth.items():
            proj = load_eprj3_project(SAMPLES_DIR / board)
            sem = infer_header_pin_labels(proj.pcbs[0], proj.schematic)
            actual = {(h.designator, p.pin_number): p.label for h in sem.headers for p in h.pin_plans}
            for key, exp_lbl in expected_map.items():
                total += 1
                if actual.get(key) == exp_lbl:
                    correct += 1
        accuracy = correct / total
        self.assertGreaterEqual(accuracy, 0.95, f"Pin label accuracy {accuracy:.2%} < 95% ({correct}/{total})")
        self.assertEqual(correct, total)

    def test_pin_labels_llm_mock_guardrails_and_offline_fallback(self) -> None:
        """Mocked Gemini refines signal label while power/GND guardrail protects GND/3V3; failure falls back."""
        proj = load_eprj3_project(SAMPLES_DIR / "usb_hub_board")
        ep = resolve_endpoint("Google-Gemini")
        assert ep is not None

        fake_resp = {
            "vendor": "Google-Gemini",
            "model": ep.model,
            "content": json.dumps(
                {
                    "headers": [
                        {
                            "designator": "H1",
                            "interface_type": "OLED_I2C",
                            "pins": [
                                {"pin": "1", "label": "WRONG", "confidence": 0.5, "reason": "attempt corrupt GND"},
                                {"pin": "3", "label": "I2C_C", "confidence": 0.96, "reason": "refined"},
                            ],
                        }
                    ]
                }
            ),
        }
        with mock.patch.dict(os.environ, {"LLM_API_KEY": "dummy-key"}, clear=False):
            with mock.patch("layout_polish.agent.pin_semantics.call_chat_completion", return_value=fake_resp):
                sem = infer_header_pin_labels(proj.pcbs[0], proj.schematic, endpoint=ep)
        self.assertEqual(sem.source, "Google-Gemini")
        h1_map = {p.pin_number: p for p in next(h for h in sem.headers if h.designator == "H1").pin_plans}
        # Power/GND guardrail must preserve GND
        self.assertEqual(h1_map["1"].label, "GND")
        # Refined signal label accepted
        self.assertEqual(h1_map["3"].label, "I2C_C")
        self.assertEqual(h1_map["3"].source, "Google-Gemini")

        # Network exception fallback
        with mock.patch.dict(os.environ, {"LLM_API_KEY": "dummy-key"}, clear=False):
            with mock.patch("layout_polish.agent.pin_semantics.call_chat_completion", side_effect=RuntimeError("network down")):
                sem_fb = infer_header_pin_labels(proj.pcbs[0], proj.schematic, endpoint=ep)
        self.assertEqual(sem_fb.source, "rules")
        self.assertTrue(any("回退" in n for n in sem_fb.notices))

    @requires_lceda
    def test_real_boards_pin_labels_writeback_format_validate_and_headless_open(self) -> None:
        """Write real STRING pin labels to copies of all 3 boards, verify 0 collisions, format validate, & headless open."""
        cli = LcedaCli()
        with tempfile.TemporaryDirectory() as td:
            for board, exp_min_placed in (
                ("usb_hub_board", 8),
                ("current_0_20ma_board", 14),
                ("stm32f405_board", 36),
            ):
                dst = Path(td) / board
                shutil.copytree(SAMPLES_DIR / board, dst)
                before_pcb = load_pcb_file(dst / "pcb" / "PCB1.epcb2")
                before_strings = len(before_pcb.silkscreen_texts)
                before_audit = audit_silkscreen(before_pcb)

                if board == "usb_hub_board":
                    # Test full CLI `pin-labels` end-to-end on usb_hub_board.
                    # P0-1: write-back without a preview execution token is
                    # refused (exit 1, zero writes); preview issues the
                    # token and executing with it proceeds.
                    pcb_bytes_before = (dst / "pcb" / "PCB1.epcb2").read_bytes()
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        rc = cli_main(["pin-labels", str(dst), "--vendor", "rules"])
                    self.assertEqual(rc, 1)
                    refused = json.loads(buf.getvalue())
                    self.assertEqual(refused["error_code"], "AUTHORIZATION_TOKEN_MISSING")
                    self.assertEqual((dst / "pcb" / "PCB1.epcb2").read_bytes(), pcb_bytes_before)

                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        rc = cli_main(["pin-labels", str(dst), "--vendor", "rules", "--dry-run"])
                    self.assertEqual(rc, 0)
                    preview = json.loads(buf.getvalue())
                    self.assertEqual((dst / "pcb" / "PCB1.epcb2").read_bytes(), pcb_bytes_before)

                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        rc = cli_main([
                            "pin-labels", str(dst), "--vendor", "rules",
                            "--execution-token", preview["execution_token"],
                        ])
                    self.assertEqual(rc, 0)
                    payload = json.loads(buf.getvalue())
                    self.assertTrue(payload["has_schematic"])
                    b_rep = payload["boards"][0]
                    placed_cnt = b_rep["summary"]["placed_count"]
                    wb = b_rep["writeback"]
                    self.assertTrue(wb["changed"])
                    self.assertTrue(wb["format_ok"])
                    self.assertTrue(Path(wb["snapshot_path"]).is_file())
                else:
                    proj = load_eprj3_project(dst)
                    rep = generate_pin_labels(proj.pcbs[0], proj.schematic, dry_run=False, validate=True, cli=cli)
                    placed_cnt = len(rep.placed)
                    assert rep.writeback is not None
                    self.assertTrue(rep.writeback.changed)
                    self.assertTrue(rep.writeback.format_ok)
                    self.assertTrue(Path(rep.writeback.snapshot_path).is_file())

                self.assertGreaterEqual(placed_cnt, exp_min_placed)

                # Verify strict LF line endings
                raw_bytes = (dst / "pcb" / "PCB1.epcb2").read_bytes()
                self.assertNotIn(b"\r\n", raw_bytes)

                # Reload PCB & verify all newly written STRING records are collision-free
                after_pcb = load_pcb_file(dst / "pcb" / "PCB1.epcb2")
                self.assertEqual(len(after_pcb.silkscreen_texts), before_strings + placed_cnt)
                after_audit = audit_silkscreen(after_pcb)
                # Adding pin labels must introduce ZERO new silkscreen overlaps with existing designators
                self.assertEqual(len(after_audit.silk_overlaps), len(before_audit.silk_overlaps))

                # Check every new STRING itself against pads, vias, board outline, and sibling new STRINGs
                new_strings = after_pcb.silkscreen_texts[before_strings:]
                obs = SilkscreenObstacleMap(
                    before_pcb,
                    locked_designators=[
                        c.silkscreen for c in before_pcb.components.values() if c.silkscreen and c.silkscreen.visible
                    ],
                )
                new_boxes = []
                for st in new_strings:
                    box = st.approx_bbox()
                    self.assertFalse(obs.has_static_conflict(box, st.layer_id), f"{board} new STRING {st.text} has static conflict")
                    self.assertIn(round(st.angle) % 360, (0, 90))
                    for prev_layer, prev_box in new_boxes:
                        if prev_layer == st.layer_id:
                            self.assertFalse(aabb_intersects_aabb(box, prev_box, margin=2.0), f"{board} new STRING {st.text} overlaps sibling")
                    new_boxes.append((st.layer_id, box))

                # Idempotency check: second dry-run skips all already-labeled pins
                proj_re = load_eprj3_project(dst)
                rep2 = generate_pin_labels(proj_re.pcbs[0], proj_re.schematic, dry_run=True)
                self.assertEqual(len(rep2.placed), 0)
                self.assertTrue(all(s.reason_code == "ALREADY_LABELED" for s in rep2.skipped))

                # Live headless open + destroy verification on all 3 real boards
                manifest = dst / f"{board}.eprj3"
                open_res = cli.open_project(manifest, headless=True)
                self.assertTrue(open_res.ok, f"Headless open failed for {board}: {open_res.error}")
                sess_id = (open_res.value or {}).get("sessionId")
                if sess_id:
                    close_res = cli.close_session(sess_id, destroy=True)
                    self.assertTrue(close_res.ok, f"Session close failed for {board}: {close_res.error}")

    def test_cli_audit_includes_schematic_stats_and_semantic_m4(self) -> None:
        """CLI `audit` loads `.esch2`, exposes `schematic_stats`, catches PA12/PA11, and filters IN+/IN-."""
        buf1 = io.StringIO()
        with redirect_stdout(buf1):
            rc1 = cli_main(["audit", str(SAMPLES_DIR / "stm32f405_board")])
        self.assertEqual(rc1, 0)
        d1 = json.loads(buf1.getvalue())
        self.assertEqual(d1["schematic_count"], 1)
        self.assertIsNotNone(d1["schematic_stats"])
        m4_1 = d1["boards"][0]["M4_diff_pairs"]
        self.assertTrue(any(p["pos_net"] == "PA12" and p["neg_net"] == "PA11" for p in m4_1))

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = cli_main(["audit", str(SAMPLES_DIR / "current_0_20ma_board")])
        self.assertEqual(rc2, 0)
        d2 = json.loads(buf2.getvalue())
        m4_2 = d2["boards"][0]["M4_diff_pairs"]
        self.assertFalse(any({p["pos_net"], p["neg_net"]} == {"IN+", "IN-"} for p in m4_2))
        excl_2 = d2["boards"][0]["M4_diff_pair_audit"]["excluded_analog_pairs"]
        self.assertEqual(len(excl_2), 1)


if __name__ == "__main__":
    unittest.main()
