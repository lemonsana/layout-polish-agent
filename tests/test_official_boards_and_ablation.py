"""Official RA6E2 reference board, FPR calibration fixes, and G0 vs G2 ablation (Stage 2b port).

eprj3_example is reference-only (upstream license unverified) and the
branch llm_client hardening tests were dropped with that code (see PROGRESS).
"""

from __future__ import annotations

import io
import json
import os
import re
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from layout_polish.agent.ablation import run_ablation_suite
from layout_polish.agent.domain_semantics import infer_domain_semantics
from layout_polish.agent.eval_tasks import build_fixed_eval_suite
from layout_polish.agent.llm_client import ModelEndpoint
from layout_polish.checkers.copper_index import CopperLayerIndex
from layout_polish.checkers.diff_pair import audit_diff_pairs
from layout_polish.checkers.power_plane import audit_split_plane_crossings
from layout_polish.parser.eprj3_loader import (
    ComponentItem,
    CopperPour,
    PadWorld,
    PcbModel,
    TrackSegment,
    ViaItem,
    load_eprj3_project,
)
from layout_polish.services import build_audit_report

ROOT = Path(__file__).resolve().parents[1]
OFFICIAL_REF = ROOT / "samples" / "official_ref"
SAMPLES = ROOT / "samples"


class _FakeHttpResp:
    def __init__(self, payload: dict[str, object]) -> None:
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeHttpResp:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class TestOfficialBoardsAndHardening(unittest.TestCase):
    def test_official_ref_zero_pii_and_load_cleanly(self) -> None:
        pii_re = re.compile(
            r"D:\\\\|C:\\\\Users|usersupport|LCEDA技术支持|50a0313012cf4b42a59feda974135d01|"
            r"70fdbe422b754f5088c0a554a06ba72b|52159e623a734559a92667bdcb3b3e5d|Documents",
            re.I,
        )
        for name in ("ra6e2_eprj3",):
            proj_dir = OFFICIAL_REF / name
            self.assertTrue(proj_dir.is_dir(), proj_dir)
            for fp in proj_dir.rglob("*"):
                if fp.is_file():
                    txt = fp.read_text(encoding="utf-8", errors="replace")
                    self.assertIsNone(pii_re.search(txt), f"PII leak in {fp}")
            proj = load_eprj3_project(proj_dir)
            self.assertGreater(len(proj.pcbs), 0)

    def test_ra6e2_calibrated_ldo1_and_no_power_split_fp(self) -> None:
        rep = build_audit_report(OFFICIAL_REF / "ra6e2_eprj3", pcb_title="PCB1")
        board = rep["boards"][0]
        self.assertEqual(board["pcb_title"], "PCB1")

        m4 = board["M4_diff_pair_audit"]
        pair_nets = {frozenset((p["pos_net"], p["neg_net"])) for p in m4["pairs"]}
        self.assertIn(frozenset(("P814_USB_DP", "P815_USB_DM")), pair_nets)
        for p in m4["pairs"]:
            self.assertNotIn("XTAL", p["pos_net"].upper())
            self.assertNotIn("XTAL", p["neg_net"].upper())

        m5 = board["M5_ground_system"]
        power_ics = {pm["designator"]: pm["module_type"] for pm in m5["power_modules"]}
        self.assertEqual(power_ics.get("LDO1"), "LDO")
        split_nets = {c["net"] for c in m5["split_crossings"]}
        self.assertNotIn("3V3", split_nets)

    def test_via_antipad_filter_ignores_antipad_but_keeps_real_slot(self) -> None:
        # 4-layer board: L2 is GND pour with (a) a small via antipad void near (300, 300)
        # and (b) a real wide horizontal split slot separating upper and lower pours across y=650..750.
        pcb = PcbModel(
            pcb_path=Path("dummy.epcb2"),
            title="antipad_vs_slot",
            board_outline=[0.0, 0.0, 1200.0, 1200.0],
            nets=["GND", "CLK_FAST", "PA1"],
            vias=[ViaItem(via_id="v1", net_name="CLK_FAST", x=300.0, y=300.0, diameter=24.0, hole_diameter=12.0)],
            pours=[
                # L2 continuous top copper half except small via antipad around (300,300) approximated via polygon ring:
                # We model via antipad directly using two overlapping L-shaped pours leaving a 22x22 mil hole at (289..311, 289..311)
                # plus a 100-mil real slot y=600..700 across the whole board.
                CopperPour(pour_id="g_top_a", net_name="GND", layer_id=15, name="GND_TOP_A", path=[0, 0, "L", 289, 0, 289, 600, 0, 600]),
                CopperPour(pour_id="g_top_b", net_name="GND", layer_id=15, name="GND_TOP_B", path=[311, 0, "L", 1200, 0, 1200, 600, 311, 600]),
                CopperPour(pour_id="g_top_c", net_name="GND", layer_id=15, name="GND_TOP_C", path=[289, 0, "L", 311, 0, 311, 289, 289, 289]),
                CopperPour(pour_id="g_top_d", net_name="GND", layer_id=15, name="GND_TOP_D", path=[289, 311, "L", 311, 311, 311, 600, 289, 600]),
                CopperPour(pour_id="g_bot", net_name="GND", layer_id=15, name="GND_BOT", path=[0, 700, "L", 1200, 700, 1200, 1200, 0, 1200]),
            ],
            tracks=[
                # Horizontal trace passing right over the 22 mil via antipad at (300,300) on layer 1:
                TrackSegment(line_id="tr_via", net_name="PA1", layer_id=1, x1=150.0, y1=300.0, x2=450.0, y2=300.0, width=8.0),
                # Vertical clock trace crossing the 100 mil (2.54 mm) real slot y=600..700 on layer 1:
                TrackSegment(line_id="tr_slot", net_name="CLK_FAST", layer_id=1, x1=600.0, y1=450.0, x2=600.0, y2=850.0, width=8.0),
            ],
        )
        idx15 = CopperLayerIndex(pcb, 15, allowed_nets={"GND"})
        crossings = audit_split_plane_crossings(
            pcb,
            {15: idx15},
            [1, 15, 16, 2],
            {"GND"},
            high_speed_nets=set(),
            analog_nets=set(),
            switching_nets=set(),
            clock_nets={"CLK_FAST", "PA1"},
        )
        crossed_nets = {c.net_name for c in crossings}
        self.assertNotIn("PA1", crossed_nets)
        self.assertIn("CLK_FAST", crossed_nets)

    def test_xtal_excluded_from_rule_diff_pairs(self) -> None:
        pcb = PcbModel(
            pcb_path=Path("dummy.epcb2"),
            title="xtal_filter",
            nets=["XTAL_P", "XTAL_N", "OSC_P", "OSC_N", "USB_DP", "USB_DM"],
            tracks=[
                TrackSegment("l1", "USB_DP", 1, 0, 0, 500, 0, 8),
                TrackSegment("l2", "USB_DM", 1, 0, 15, 500, 15, 8),
                TrackSegment("l3", "XTAL_P", 1, 100, 100, 200, 100, 8),
                TrackSegment("l4", "XTAL_N", 1, 100, 120, 200, 120, 8),
            ],
        )
        res = audit_diff_pairs(pcb)
        pair_nets = {frozenset((p.pos_net, p.neg_net)) for p in res.pairs}
        self.assertIn(frozenset(("USB_DP", "USB_DM")), pair_nets)
        self.assertNotIn(frozenset(("XTAL_P", "XTAL_N")), pair_nets)
        self.assertNotIn(frozenset(("OSC_P", "OSC_N")), pair_nets)

    def test_m5_prompt_and_domain_guardrail_reject_vbus_analog(self) -> None:
        cases = {c.task_id: c for c in build_fixed_eval_suite(SAMPLES)}
        self.assertIn("VBUS1", cases["m5_domains_usbhub"].system_prompt)

        proj = load_eprj3_project(SAMPLES / "usb_hub_board")
        pcb = proj.pcbs[0]
        ep = ModelEndpoint(
            vendor="MockLLM",
            model="mock-chat",
            base_url="https://example.invalid/v1",
            api_key_env="LLM_API_KEY",
            api_key="sk-mock-secret-9999",
        )
        bad_llm_json = json.dumps(
            {
                "component_domains": {"U1": "DIGITAL"},
                "analog_nets": ["VBUS1", "VBUS2", "GND", "+5V", "NONEXISTENT_NET"],
            }
        )
        with mock.patch(
            "layout_polish.agent.domain_semantics.call_chat_completion",
            return_value={"vendor": "MockLLM", "model": "mock-chat", "content": bad_llm_json},
        ):
            dom = infer_domain_semantics(pcb, proj.schematic, endpoint=ep)
        for bad_net in ("VBUS1", "VBUS2", "GND", "+5V", "NONEXISTENT_NET"):
            self.assertNotIn(bad_net, dom.analog_nets)


    def test_logic_gate_and_load_switch_not_dcdc(self) -> None:
        # SN74 logic + TPS229 load switch with inductor-linked SW-like net
        # must not be classified as DCDC power modules.
        def comp(des, model, nets):
            return ComponentItem(
                comp_id=des, designator=des, footprint_uuid="", layer_id=1,
                x=0.0, y=0.0, angle=0.0,
                attrs={"Model": model, "Description": model},
                pads=[PadWorld(component_id=des, designator=des,
                               pad_id=f"{des}.{i}", pad_num=str(i), net_name=n,
                               layer_id=1, x=float(i * 50), y=0.0,
                               width=30.0, height=30.0)
                      for i, n in enumerate(nets, 1)],
            )
        pcb = PcbModel(
            pcb_path=Path("dummy.epcb2"), title="logic_vs_dcdc",
            nets=["GND", "+5V", "SW_NODE", "OUT"],
            components={
                "U1": comp("U1", "SN74LVC1G04", ["+5V", "GND", "SW_NODE"]),
                "U2": comp("U2", "TPS22918 负载开关", ["+5V", "GND", "SW_NODE", "OUT"]),
                "L1": comp("L1", "10uH", ["SW_NODE", "OUT"]),
            },
        )
        dom = infer_domain_semantics(pcb, None, endpoint=None)
        self.assertEqual(dom.power_modules, [])

    def test_vbus_power_rail_not_high_speed_split(self) -> None:
        # USB1_VBUS_FUSED crossing a same-net void: GENERAL power rail,
        # not a HIGH_SPEED return-path split.
        from layout_polish.checkers.ground_plane import check_ground_system
        pcb = PcbModel(
            pcb_path=Path("dummy.epcb2"), title="vbus_rail",
            board_outline=[0.0, 0.0, 1200.0, 1200.0],
            nets=["GND", "USB1_VBUS_FUSED"],
            pours=[
                CopperPour(pour_id="g1", net_name="GND", layer_id=15, name="GND_A",
                           path=[0, 0, "L", 1200, 0, 1200, 600, 0, 600]),
                CopperPour(pour_id="g2", net_name="GND", layer_id=15, name="GND_B",
                           path=[0, 700, "L", 1200, 700, 1200, 1200, 0, 1200]),
            ],
            tracks=[TrackSegment(line_id="t1", net_name="USB1_VBUS_FUSED",
                                 layer_id=1, x1=600.0, y1=450.0, x2=600.0,
                                 y2=850.0, width=20.0)],
        )
        res = check_ground_system(pcb, None)
        self.assertNotIn("USB1_VBUS_FUSED",
                         {c.net_name for c in res.split_crossings})

    def test_ablation_g0_vs_g2_end_to_end_mock(self) -> None:
        ep = ModelEndpoint(
            vendor="MockVendor",
            model="mock-g0-model",
            base_url="https://example.invalid/v1",
            api_key_env="LLM_API_KEY",
            api_key="sk-ablation-secret-12345",
        )

        def fake_g0_chat(*_args: object, **_kwargs: object) -> dict[str, object]:
            return {
                "content": json.dumps(
                    {
                        "silkscreen_conflict_designators": ["U99_FAKE"],
                        "angle_issue_nets": ["FAKE_NET"],
                        "decoupling_problem_ics": ["U4", "U99_FAKE"],
                        "diff_pairs": [["FAKE_DP", "FAKE_DM"]],
                        "power_module_ics": ["U3"],
                        "split_crossing_nets": ["FAKE_SPLIT"],
                    }
                ),
                "usage": {"total_tokens": 120},
            }

        with tempfile.TemporaryDirectory() as td:
            md_p = Path(td) / "ablation.md"
            log_p = Path(td) / "ablation.json"
            res = run_ablation_suite(
                ep,
                boards=("stm32f405_board",),
                samples_dir=SAMPLES,
                md_out=md_p,
                log_out=log_p,
                chat_fn=fake_g0_chat,
            )
            agg = res["log"]["aggregate"]
            self.assertGreater(agg["g2_avg_macro_f1"], agg["g0_avg_macro_f1"])
            self.assertEqual(agg["g2_total_hallucinations"], 0)
            self.assertGreater(agg["g0_total_hallucinations"], 0)
            self.assertTrue(md_p.is_file())
            self.assertTrue(log_p.is_file())
            self.assertNotIn("sk-ablation-secret-12345", md_p.read_text(encoding="utf-8"))
            self.assertNotIn("sk-ablation-secret-12345", log_p.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
