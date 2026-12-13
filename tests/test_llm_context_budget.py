"""Tests for P1-7 LLM context budgeting, priority pin selection, and grounding guards."""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.agent.context_budget import (  # noqa: E402
    LLM_STATUS_FALLBACK_RULES,
    LLM_STATUS_OFFLINE_RULES,
    LLM_STATUS_SKIPPED_UNCONFIGURED,
    LLM_STATUS_SUCCEEDED,
    LLM_STATUS_SUCCEEDED_PARTIAL,
    budget_nets,
    chunk_headers,
    select_priority_pins,
    verify_advice_grounding,
)
from layout_polish.agent.domain_semantics import (  # noqa: E402
    _build_domain_llm_context_with_budget,
    infer_domain_semantics,
)
from layout_polish.agent.llm_client import ModelEndpoint  # noqa: E402
from layout_polish.agent.pin_semantics import infer_header_pin_labels  # noqa: E402
from layout_polish.agent.recommender import generate_focused_advice  # noqa: E402
from layout_polish.agent.semantic import (  # noqa: E402
    _build_diff_llm_context,
    _build_diff_llm_context_with_budget,
    _build_pcb_pin_net_lookup,
    infer_semantic_diff_pairs,
)
from layout_polish.parser.eprj3_loader import (  # noqa: E402
    ComponentItem,
    PadWorld,
    PcbModel,
    load_eprj3_project,
)
from layout_polish.parser.esch2_loader import SchComponent, SchematicModel, SchPin  # noqa: E402

SAMPLES = ROOT / "samples"


def _fake_endpoint() -> ModelEndpoint:
    return ModelEndpoint(
        vendor="MockLLM",
        model="mock-1",
        base_url="http://127.0.0.1:11434/v1",
        api_key_env="MOCK_LLM_KEY",
    )


class TestContextBudgetPrimitives(unittest.TestCase):
    def test_select_priority_pins_preserves_high_numbered_usb_pins(self) -> None:
        pins = [{"pin": str(i), "name": f"IO_{i}", "net": f"NET_{i}"} for i in range(1, 65)]
        pins[43] = {"pin": "44", "name": "PA11", "net": "PA11"}
        pins[44] = {"pin": "45", "name": "PA12", "net": "PA12"}
        kept, dropped = select_priority_pins(pins, max_pins=24)
        self.assertEqual(len(kept), 24)
        self.assertEqual(dropped, 40)
        kept_nums = {p["pin"] for p in kept}
        self.assertIn("44", kept_nums)
        self.assertIn("45", kept_nums)

    def test_stm32f405_real_board_preserves_pa11_pa12_in_m4_context(self) -> None:
        proj = load_eprj3_project(SAMPLES / "stm32f405_board")
        pcb = proj.pcbs[0]
        sch = proj.schematic
        assert sch is not None
        pin_to_net, _ = _build_pcb_pin_net_lookup(pcb)
        ctx = _build_diff_llm_context(pcb, sch, [], pin_to_net)
        mcu = next(c for c in ctx["active_components"] if "STM32" in (c.get("model") or "").upper())
        pin_nets = {p["net"] for p in mcu["pins"]}
        self.assertIn("PA11", pin_nets, f"PA11 dropped from MCU pins: {mcu['pins']}")
        self.assertIn("PA12", pin_nets, f"PA12 dropped from MCU pins: {mcu['pins']}")

    def test_budget_nets_bounds_large_board_and_keeps_priority_nets(self) -> None:
        nets = [f"SIG_{i:03d}" for i in range(500)] + ["USB_DP", "USB_DM", "MY_CUSTOM_P"]
        kept, dropped = budget_nets(nets, priority_nets=["MY_CUSTOM_P"], max_nets=160)
        self.assertEqual(len(kept), 160)
        self.assertEqual(dropped, len(nets) - 160)
        self.assertIn("MY_CUSTOM_P", kept)
        self.assertIn("USB_DP", kept)
        self.assertIn("USB_DM", kept)

    def test_verify_advice_grounding_allows_real_and_packages_rejects_fabricated(self) -> None:
        ctx = {"samples": [{"ic": "U1", "nearest_cap": "C2", "power_net": "3V3"}]}
        steps = ["将 C2 移近 U1 并使用 0603/C0603 封装在 L1 走线"]
        ok_good, inv_good = verify_advice_grounding(
            "建议把 C2 移近 U1（可用 C0603/R0402 封装），在 L1 就近打过孔。",
            context=ctx,
            deterministic_steps=steps,
        )
        self.assertTrue(ok_good, inv_good)
        self.assertEqual(inv_good, [])

        ok_bad, inv_bad = verify_advice_grounding(
            "请把 C99 移近 U88 引脚并替换 R77。",
            context=ctx,
            deterministic_steps=steps,
        )
        self.assertFalse(ok_bad)
        self.assertEqual(inv_bad, ["C99", "R77", "U88"])


class TestSemanticBudgetAndStatus(unittest.TestCase):
    def test_m4_large_board_bounds_context_and_reports_partial_status(self) -> None:
        pcb = PcbModel(pcb_path=Path("/tmp/big.epcb2"), title="big")
        pcb.nets = [f"N{i:03d}" for i in range(250)] + ["MY_DP", "MY_DM"]
        sch = SchematicModel(sch_path=Path("/tmp/big.esch2"), title="big")
        pin_to_net: dict[tuple[str, str], str] = {}
        for idx in range(35):
            des = f"U{idx + 1:02d}"
            pins = {}
            for p in range(1, 5):
                net_name = f"N{(idx * 5 + p) % 250:03d}"
                pins[str(p)] = SchPin(
                    designator=des,
                    pin_id=f"{des}_{p}",
                    pin_number=str(p),
                    pin_name=f"P{p}",
                    net_name=net_name,
                )
                pin_to_net[(des, str(p))] = net_name
                sch.pin_net_map[(des, str(p))] = net_name
            sch.components[des] = SchComponent(designator=des, part_number="GENERIC_IC", pins=pins)
        # Put a high-speed USB IC past index 24 alphabetically -> must still be kept!
        sch.components["U99"] = SchComponent(
            designator="U99",
            part_number="CH340C",
            description="USB to UART transceiver",
            pins={
                "5": SchPin(designator="U99", pin_id="U99_5", pin_number="5", pin_name="UD+", net_name="MY_DP"),
                "6": SchPin(designator="U99", pin_id="U99_6", pin_number="6", pin_name="UD-", net_name="MY_DM"),
            },
        )
        pin_to_net[("U99", "5")] = "MY_DP"
        pin_to_net[("U99", "6")] = "MY_DM"
        sch.pin_net_map[("U99", "5")] = "MY_DP"
        sch.pin_net_map[("U99", "6")] = "MY_DM"
        ctx, meta = _build_diff_llm_context_with_budget(pcb, sch, [], pin_to_net)
        self.assertTrue(meta["truncated"])
        self.assertLessEqual(len(ctx["active_components"]), 24)
        self.assertLessEqual(len(ctx["pcb_nets"]), 160)
        self.assertIn("U99", {c["designator"] for c in ctx["active_components"]})
        self.assertIn("MY_DP", ctx["pcb_nets"])

        ep = _fake_endpoint()
        with mock.patch("layout_polish.agent.semantic.call_chat_completion",
                        return_value={"content": '{"implicit_pairs":[],"exclude_analog_pairs":[]}'}):
            res = infer_semantic_diff_pairs(pcb, sch, [], endpoint=ep)
        self.assertEqual(res.llm_status, LLM_STATUS_SUCCEEDED_PARTIAL)
        self.assertTrue(any("裁剪" in n for n in res.notices))

    def test_m5_domain_context_prioritizes_power_module_past_cap(self) -> None:
        pcb = PcbModel(pcb_path=Path("/tmp/big_m5.epcb2"), title="big_m5")
        comp_by_des: dict[str, ComponentItem] = {}
        for idx in range(1, 35):
            des = f"U{idx:02d}"
            comp_by_des[des] = ComponentItem(
                comp_id=des, designator=des, footprint_uuid="", layer_id=1, x=0.0, y=0.0, angle=0.0,
                attrs={"Name": "GENERIC_LOGIC"},
                pads=[PadWorld(component_id=des, designator=des, pad_id=f"{des}_1", pad_num="1",
                               net_name=f"S{idx}", layer_id=1, x=0.0, y=0.0, width=10.0, height=10.0)],
            )
        # U99 is a detected power module past alphabetical slot 28
        comp_by_des["U99"] = ComponentItem(
            comp_id="U99", designator="U99", footprint_uuid="", layer_id=1, x=0.0, y=0.0, angle=0.0,
            attrs={"Name": "MP1584EN"},
            pads=[PadWorld(component_id="U99", designator="U99", pad_id="U99_1", pad_num="1",
                           net_name="SW_5V", layer_id=1, x=0.0, y=0.0, width=10.0, height=10.0)],
        )
        ctx, meta = _build_domain_llm_context_with_budget(
            pcb, None, comp_by_des, priority_designators={"U99"}
        )
        self.assertTrue(meta["truncated"])
        self.assertEqual(len(ctx["components"]), 28)
        self.assertIn("U99", {c["designator"] for c in ctx["components"]})

        # Unconfigured cloud endpoint with non-empty pcb.components -> skipped_unconfigured
        pcb.components = dict(comp_by_des)
        cloud_ep = ModelEndpoint(
            vendor="DeepSeek", model="deepseek-chat",
            base_url="https://api.deepseek.com/v1", api_key_env="UNSET_TEST_KEY_999"
        )
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("UNSET_TEST_KEY_999", None)
            res = infer_domain_semantics(pcb, None, endpoint=cloud_ep)
        self.assertEqual(res.llm_status, LLM_STATUS_SKIPPED_UNCONFIGURED)

    def test_m1_pin_semantics_chunks_large_header_sets(self) -> None:
        batches = chunk_headers(
            [f"H{i}" for i in range(10)],
            pin_count_fn=lambda _h: 10,
            max_headers_per_batch=6,
            max_pins_per_batch=30,
        )
        self.assertEqual(len(batches), 4)  # 3 + 3 + 3 + 1 headers
        self.assertTrue(all(len(b) <= 3 for b in batches))

        # Real board with mocked chunking on infer_header_pin_labels
        proj = load_eprj3_project(SAMPLES / "stm32f405_board")
        ep = _fake_endpoint()
        calls = []

        def _fake_call(endpoint, sys_prompt, user_prompt, **kw):
            payload = json.loads(user_prompt)
            calls.append(len(payload["headers"]))
            return {"content": '{"headers":[]}'}

        with mock.patch("layout_polish.agent.pin_semantics.call_chat_completion", side_effect=_fake_call):
            res = infer_header_pin_labels(proj.pcbs[0], proj.schematic, endpoint=ep)
        self.assertEqual(res.llm_status, LLM_STATUS_SUCCEEDED)
        self.assertGreaterEqual(len(calls), 1)
        self.assertEqual(res.context_budget["batch_count"], len(calls))


class TestRecommenderGuardrails(unittest.TestCase):
    def test_m5_advice_ordering_only_and_fallback(self) -> None:
        board = {
            "M5_ground_system": {
                "ground_topology": "UNIFIED_GND",
                "power_modules": [
                    {
                        "designator": "U1",
                        "model": "MP1584EN",
                        "module_type": "DCDC",
                        "status": "WARN",
                        "ref_gnd_coverage_pct": 40.0,
                        "issues": [
                            {"code": "LOW_REF_GND_COVERAGE", "severity": "ERROR",
                             "detail": "U1 下方参考地不足", "recommendation": "补齐 L2 完整地皮"},
                            {"code": "FAR_CAP_GND_VIA", "severity": "WARN",
                             "detail": "C1 地过孔偏远", "recommendation": "就近补打地过孔"},
                        ],
                    }
                ],
                "split_crossings": [],
                "domain_mixing": [],
                "warnings": [],
            }
        }
        # Offline rules
        off = generate_focused_advice(board, "M5", endpoint=None)
        self.assertEqual(off["llm_status"], LLM_STATUS_OFFLINE_RULES)
        self.assertEqual(len(off["steps"]), 2)

        # Valid ordering JSON reorders steps without injecting free text
        ep = _fake_endpoint()
        with mock.patch("layout_polish.agent.recommender.call_chat_completion",
                        return_value={"content": '{"order": [1, 0]}'}):
            ordered = generate_focused_advice(board, "M5", endpoint=ep)
        self.assertEqual(ordered["llm_status"], LLM_STATUS_SUCCEEDED)
        self.assertEqual(ordered["steps"], [off["steps"][1], off["steps"][0]])
        self.assertIn("仅排序", ordered["llm_advice"])

        # Free-text / invalid order is rejected -> falls back to original order
        with mock.patch("layout_polish.agent.recommender.call_chat_completion",
                        return_value={"content": "请把 U99 移走并重铺铜"}):
            bad = generate_focused_advice(board, "M5", endpoint=ep)
        self.assertEqual(bad["llm_status"], LLM_STATUS_FALLBACK_RULES)
        self.assertIsNone(bad["llm_advice"])
        self.assertEqual(bad["steps"], off["steps"])

    def test_m3_advice_rejects_hallucinated_designator(self) -> None:
        board = {
            "M3_decoupling_audit": {
                "counts_by_type": {"TOO_FAR": 1},
                "samples": [
                    {"issue": "TOO_FAR", "ic": "U1", "pin": "3", "power_net": "3V3",
                     "nearest_cap": "C2", "distance_mm": 8.4}
                ],
            }
        }
        ep = _fake_endpoint()
        with mock.patch("layout_polish.agent.recommender.call_chat_completion",
                        return_value={"content": "1. 将 C99 移近 U88 电源脚。"}):
            rejected = generate_focused_advice(board, "M3", endpoint=ep)
        self.assertEqual(rejected["llm_status"], LLM_STATUS_FALLBACK_RULES)
        self.assertEqual(rejected["source"], "rules")
        self.assertIsNone(rejected["llm_advice"])
        self.assertTrue(any("C99" in n and "U88" in n for n in rejected["notices"]))

        with mock.patch("layout_polish.agent.recommender.call_chat_completion",
                        return_value={"content": "1. 将 C2 移近 U1 第 3 脚（3V3），距离控制在 3mm 内。"}):
            accepted = generate_focused_advice(board, "M3", endpoint=ep)
        self.assertEqual(accepted["llm_status"], LLM_STATUS_SUCCEEDED)
        self.assertEqual(accepted["source"], "MockLLM")
        self.assertIn("C2", accepted["llm_advice"])


if __name__ == "__main__":
    unittest.main()
