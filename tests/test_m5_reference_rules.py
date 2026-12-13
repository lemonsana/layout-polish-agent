"""M5 physical references, return-via evidence and untrusted model output."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest.mock import patch

from layout_polish import services
from layout_polish.agent.llm_client import ModelEndpoint
from layout_polish.agent.recommender import generate_focused_advice
from layout_polish.checkers.diff_pair import DiffPairAuditResult, DiffPairReport
from layout_polish.checkers.ground_plane import check_ground_system
from layout_polish.checkers.layer_roles import identify_layer_roles
from layout_polish.parser.eprj3_loader import ViaItem, load_eprj3_project
from layout_polish.report.html_report import _build_power_module_rows
from layout_polish.report.svg_renderer import render_board_svg
from layout_polish.studio.geometry import _build_overlays
from tests.test_multilayer_config import _four_layer_board
from tests.test_stackup import _jlc_stackup


class PhysicalReferenceTests(unittest.TestCase):
    def test_four_layer_positive_and_negative_reference_evidence(self) -> None:
        pcb = _four_layer_board()
        for via in pcb.vias:
            via.via_type = "NORMAL"
        result = check_ground_system(pcb)
        self.assertEqual(result.reference_choices[1].layer_id, 15)
        self.assertEqual(result.reference_choices[1].dielectric_mil, 8.283)
        self.assertIsNone(result.reference_choices[2].layer_id)
        crossing = next(c for c in result.split_crossings if c.net_name == "USB_DP")
        self.assertEqual(crossing.ref_layer_id, 15)
        self.assertAlmostEqual(crossing.gap_mm, 2.54, places=3)
        u1, u2 = result.power_modules
        self.assertEqual(u1.via_evidence["span_basis"], "assumed_through_hole")
        self.assertEqual(u2.return_label, "未判定")
        self.assertIn("未测量", _build_power_module_rows(result)[1])
        self.assertIn("未测量", render_board_svg(pcb, ground_audit=result))
        self.assertTrue(any("未测量" in o["title"] for o in _build_overlays(pcb, ground_audit=result)))

    def test_never_skip_adjacent_power_plane_to_reach_remote_ground(self) -> None:
        for inner in ([], [17, 18], [17, 18, 19, 20]):
            with self.subTest(layers=4 + len(inner)):
                pcb = _four_layer_board()
                order = [1, 16, 15, *inner, 2]
                pcb.stackup = _jlc_stackup(order, None)
                result = check_ground_system(pcb)
                self.assertEqual(result.active_copper_layers, order)
                self.assertFalse(any(c.layer_id == 1 for c in result.split_crossings))
                module = next(m for m in result.power_modules if m.designator == "U1")
                self.assertIsNone(module.ref_layer_id)
                self.assertIsNone(module.ic_gnd_coverage_pct)
                self.assertIsNone(module.return_path_continuous)
                self.assertEqual(module.return_risk["verdict"], "C")
                codes = {i.code for i in module.issues}
                self.assertIn("REFERENCE_UNRESOLVED", codes)
                self.assertFalse(codes & {"LOW_REF_GND_COVERAGE", "RETURN_PATH_SPLIT"})

    def test_wrong_ground_and_unfilled_outline_are_not_reference_evidence(self) -> None:
        for wrong_ground in (True, False):
            pcb = _four_layer_board()
            plane = next(p for p in pcb.pours if p.layer_id == 15)
            if wrong_ground:
                plane.net_name = "AGND"
                pcb.nets.append("AGND")
            else:
                plane.filled_regions = []
            result = check_ground_system(pcb)
            module = next(m for m in result.power_modules if m.designator == "U1")
            self.assertIsNone(module.ref_layer_id)
            self.assertEqual(module.return_risk["verdict"], "C")

    def test_via_must_reach_both_layers_and_contact_same_net_fill(self) -> None:
        pcb = _four_layer_board()
        near = pcb.vias[0]
        pcb.vias = [
            ViaItem("buried", "GND", near.x, near.y, 20, 10, via_type="BURIED", declared_layers=[15, 16]),
            ViaItem("unknown", "GND", near.x, near.y, 20, 10, via_type="BLIND"),
            ViaItem("outside", "GND", -500, -500, 20, 10, via_type="NORMAL"),
        ]
        mod = check_ground_system(pcb).power_modules[0]
        self.assertIsNone(mod.ic_gnd_via_mm)
        self.assertNotEqual(mod.return_risk["verdict"], "A")
        self.assertIn("RETURN_VIA_UNVERIFIED", {i.code for i in mod.issues})
        self.assertEqual(mod.via_evidence["rejected"], {"unknown_span": 1, "wrong_span": 1, "no_fill_contact": 1})
        pcb.vias.append(ViaItem("good", "GND", near.x, near.y, 20, 10, via_type="BLIND", declared_layers=[1, 15]))
        mod = check_ground_system(pcb).power_modules[0]
        self.assertIsNotNone(mod.ic_gnd_via_mm)
        self.assertEqual(mod.ic_gnd_vias_nearby, 1)
        self.assertEqual(mod.return_risk["evidence"]["via_evidence"]["nearest_id"], "good")

    def test_adjacent_planes_choose_thinner_dielectric_or_report_ambiguity(self) -> None:
        from layout_polish.checkers.m5_reference import choose_reference

        table = identify_layer_roles(_four_layer_board())
        table.layers[1].role = table.layers[16].role = "GROUND_PLANE"
        table.reference_map[15] = [{"layer_id": 1, "dielectric_mil": 9}, {"layer_id": 16, "dielectric_mil": 3}]
        self.assertEqual(choose_reference(table, 15, {1, 16}).layer_id, 16)
        for thickness in (9, None):
            table.reference_map[15][1]["dielectric_mil"] = thickness
            self.assertIsNone(choose_reference(table, 15, {1, 16}).layer_id)


class WeakModelTests(unittest.TestCase):
    def test_m4_model_changes_do_not_change_m5_high_speed_set(self) -> None:
        project = load_eprj3_project(Path(__file__).resolve().parents[1] / "samples/usb_hub_board")
        pcb = project.pcbs[0]
        noisy = DiffPairAuditResult(
            pairs=[DiffPairReport("USB", "VBUS1", "VBUS2", 1, 2, 1, "OK", source="Mock")],
            semantic_adjudications=[{"kind": "implicit_pair", "decision": "accepted"}],
        )
        nets = services._m5_diff_nets(pcb, project.schematic, noisy)
        self.assertTrue({"DP2", "DM2"} <= nets)
        self.assertTrue(nets.isdisjoint({"VBUS1", "VBUS2"}))

    def test_hub_model_noise_cannot_change_rules(self) -> None:
        project = load_eprj3_project(Path(__file__).resolve().parents[1] / "samples/usb_hub_board")
        pcb = project.pcbs[0]
        baseline = check_ground_system(pcb, project.schematic).to_dict()
        endpoint = ModelEndpoint("Mock", "small", "https://example.invalid/v1")
        bad = json.dumps(
            {
                "component_domains": {"U2": "ANALOG", "U999": "POWER_LINEAR"},
                "analog_nets": ["VBUS1", "VBUS2", "DM2", "GND", "FAKE"],
            }
        )
        for content in (bad, "not-json", TimeoutError()):
            with patch("layout_polish.agent.domain_semantics.is_endpoint_configured", return_value=True), patch(
                "layout_polish.agent.domain_semantics.call_chat_completion",
                return_value={"content": content},
                side_effect=content if isinstance(content, Exception) else None,
            ):
                actual = check_ground_system(pcb, project.schematic, endpoint=endpoint).to_dict()
            for key in ("power_modules", "split_crossings", "issues", "domain_mixing", "domain_zones"):
                self.assertEqual(actual[key], baseline[key])
            if content == bad:
                self.assertIn("VBUS1", {a.get("net") for a in actual["model_review"] if a["decision"] == "rejected"})

    def test_model_cannot_invent_advice_or_replace_measurements(self) -> None:
        board = {"M5_ground_system": check_ground_system(_four_layer_board()).to_dict()}
        baseline = generate_focused_advice(board, "M5")
        endpoint = ModelEndpoint("Mock", "small", "https://example.invalid/v1")
        for reply in ("U999 参考层 L88 覆盖 100%", '{"order":[999]}', '{"order":[0,0]}'):
            with patch("layout_polish.agent.recommender.call_chat_completion", return_value={"content": reply}):
                result = generate_focused_advice(board, "M5", endpoint)
            self.assertEqual(result["steps"], baseline["steps"])
            self.assertIsNone(result["llm_advice"])
            self.assertEqual(result["source"], "rules")
        steps = baseline["steps"]
        order = list(reversed(range(min(12, len(steps)))))
        with patch(
            "layout_polish.agent.recommender.call_chat_completion",
            return_value={"content": json.dumps({"order": order})},
        ):
            sorted_result = generate_focused_advice(board, "M5", endpoint)
        self.assertEqual(sorted_result["source"], "Mock")
        self.assertEqual(sorted_result["steps"], [steps[i] for i in order] + steps[12:])
        self.assertCountEqual(sorted_result["steps"], steps)
