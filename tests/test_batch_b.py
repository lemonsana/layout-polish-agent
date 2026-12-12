"""Batch B P1-1..P1-6 reliability tests (offline, deterministic)."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.checkers.bom_gate import BomGateReport
from layout_polish.checkers.schematic import audit_schematic
from layout_polish.finding_contract import severity_for
from layout_polish.parser.eprj3_loader import load_eprj3_project
from layout_polish.selective import Finding, collect_findings


class TestP11FindingContract(unittest.TestCase):
    def test_unknown_rule_is_d_not_default_a(self):
        f = Finding("x", "NEW", "UNDECLARED", ("U1",), "t", "d", "ERROR", True)
        self.assertEqual((f.alert_class, f.severity, f.fixable), ("D", "WARN", False))
        self.assertEqual(f.confidence["level"], "unknown")
        self.assertTrue(f.requires_human_review)
        self.assertTrue(f.limitations)

    def test_severity_derivation_table(self):
        self.assertEqual(severity_for("A", "ERROR"), "ERROR")
        self.assertEqual(severity_for("A", "WARN"), "WARN")
        for cls in "BCD":
            self.assertEqual(severity_for(cls, "ERROR"), "WARN")

    def test_sample_board_schema_and_counts(self):
        proj = load_eprj3_project(ROOT / "samples" / "usb_hub_board")
        coll = collect_findings(proj.pcbs[0], proj.schematic)
        payload = coll.to_dict()
        self.assertEqual(payload["alert_counts"]["total"], payload["total"])
        self.assertEqual(
            sum(payload["alert_counts"][c] for c in "ABCD"), payload["total"]
        )
        for item in payload["findings"]:
            for key in (
                "alert_class", "confidence", "evidence", "location",
                "limitations", "requires_human_review", "severity", "title", "detail",
            ):
                self.assertIn(key, item)
            self.assertIn(item["alert_class"], "ABCD")
            self.assertIn(item["confidence"]["level"], {"high", "medium", "low", "unknown"})
            self.assertNotIsInstance(item["confidence"], float)
            if item["alert_class"] == "D":
                self.assertFalse(item["fixable"])
                self.assertTrue(item["requires_human_review"])

    def test_schematic_and_bom_unmeasured_are_visible_d(self):
        sch = audit_schematic(None).to_dict()
        self.assertEqual(sch["alert_counts"]["D"], 1)
        self.assertEqual(sch["findings"][0]["alert_class"], "D")
        self.assertFalse(sch["findings"][0]["fixable"])
        bom = BomGateReport(
            "p", "b", "UNMEASURED", 2, None,
            checks={
                "missing": {"status": "UNMEASURED", "reason": "no bom"},
                "bad": {"status": "FAIL", "reason": "mismatch"},
                "warn": {"status": "WARN", "reason": "check variant"},
            },
        ).to_dict()
        self.assertEqual(bom["alert_counts"], {"A": 1, "B": 1, "C": 0, "D": 1, "total": 3})
        self.assertTrue(all(not f["fixable"] for f in bom["findings"]))


if __name__ == "__main__":
    unittest.main()


class TestP12GroundDedupe(unittest.TestCase):
    def test_summary_only_counts_at_caps(self):
        from layout_polish.checkers.ground_plane import GroundAuditSummary
        from layout_polish.checkers.power_plane_models import (
            DomainMixingIssue, GroundIssue, SplitPlaneCrossing,
        )

        def split(i):
            return SplitPlaneCrossing(
                "REF_PLANE_SLOT_CROSSING", "WARN", f"N{i}", "GENERAL", 1, 2,
                float(i), 0, 0, 0, 1, 0, 0.1, "GND", "", f"L{i}", "d",
            )

        def mix(i):
            return DomainMixingIssue(
                "DOMAIN_MIXING", "WARN", f"A{i}", "COMPONENT", f"P{i}", "U1",
                1.0, float(i), 0, 2, 0, "d", "r",
            )

        for n in (1, 10, 15, 16):
            summary = GroundAuditSummary(
                {}, {}, [], [],
                split_crossings=[split(i) for i in range(n)],
                issues=[GroundIssue("REF_PLANE_SLOT_CROSSING", "WARN", "SPLIT_CROSSING",
                                    "t", "d", "r", finding_source="summary_only")
                        for _ in range(min(n, 15))],
            ).to_dict()
            self.assertEqual(summary["finding_issue_count"], n)
            self.assertEqual(summary["summary_only_issue_count"], min(n, 15))
        for n in (1, 10, 11):
            summary = GroundAuditSummary(
                {}, {}, [], [],
                domain_mixing=[mix(i) for i in range(n)],
                issues=[GroundIssue("DOMAIN_MIXING", "WARN", "DOMAIN_MIXING",
                                    "t", "d", "r", finding_source="summary_only")
                        for _ in range(min(n, 10))],
            ).to_dict()
            self.assertEqual(summary["finding_issue_count"], n)
            self.assertEqual(summary["summary_only_issue_count"], min(n, 10))

    def test_sample_m5_findings_have_no_duplicate_fact_key(self):
        proj = load_eprj3_project(ROOT / "samples" / "stm32f405_board")
        coll = collect_findings(proj.pcbs[0], proj.schematic)
        keys = [
            (f.rule, f.target_ids, f.location.get("x_mil"), f.location.get("y_mil"))
            for f in coll.findings if f.module == "M5"
        ]
        self.assertEqual(len(keys), len(set(keys)))


class TestP13LlmGate(unittest.TestCase):
    def test_mock_llm_mutants_do_not_change_deterministic_set(self):
        import json
        import os
        from unittest import mock

        from layout_polish.agent.llm_client import ModelEndpoint
        from layout_polish.agent.semantic import infer_semantic_diff_pairs
        from tests.test_esch2_and_semantics import _make_synthetic_pcb_and_sch_for_m4

        pcb, sch = _make_synthetic_pcb_and_sch_for_m4()
        rule_pairs = [("USB", "PA12", "PA11")]
        baseline = infer_semantic_diff_pairs(pcb, sch, rule_pairs)
        baseline_keys = {frozenset((p.pos_net, p.neg_net)) for p in baseline.implicit_pairs}
        ep = ModelEndpoint("Mock", "mock-model", "https://example.invalid/v1")
        payload = {
            "implicit_pairs": [
                {"protocol": "LVDS", "pos_net": "CUSTOM_A", "neg_net": "CUSTOM_B",
                 "confidence": 0.01, "reason": "low self report but evidence exists"},
                {"protocol": "USB", "pos_net": "NOPE_P", "neg_net": "NOPE_N",
                 "confidence": 0.99, "reason": "hallucinated"},
                {"protocol": "HIGH_SPEED", "pos_net": "CAN_TX", "neg_net": "UART_RX",
                 "confidence": 0.99, "reason": "no shared-device evidence"},
            ],
            "exclude_analog_pairs": [
                {"pos_net": "PA12", "neg_net": "PA11", "reason": "delete rule risk"},
            ],
        }
        fake = {"vendor": "Mock", "model": "mock-model",
                "content": json.dumps(payload)}
        with mock.patch.dict(os.environ, {"LLM_API_KEY": "dummy"}, clear=False):
            with mock.patch(
                "layout_polish.agent.semantic.call_chat_completion", return_value=fake
            ):
                result = infer_semantic_diff_pairs(pcb, sch, rule_pairs, endpoint=ep)
        keys = {frozenset((p.pos_net, p.neg_net)) for p in result.implicit_pairs}
        self.assertTrue(baseline_keys <= keys)
        self.assertNotIn(frozenset(("NOPE_P", "NOPE_N")), keys)
        self.assertNotIn(frozenset(("CAN_TX", "UART_RX")), keys)
        custom = next(p for p in result.implicit_pairs if p.pos_net == "CUSTOM_A")
        self.assertEqual(custom.confidence_level, "medium")
        self.assertEqual(custom.confidence, 0.75)  # evidence grade, not 0.01 self-report
        decisions = {(a["kind"], a["decision"]) for a in result.adjudications}
        self.assertIn(("implicit_pair", "accepted"), decisions)
        self.assertIn(("implicit_pair", "candidate"), decisions)
        self.assertIn(("implicit_pair", "rejected"), decisions)
        self.assertIn(("exclude_analog_pair", "rejected"), decisions)
        self.assertFalse(any(
            {e.pos_net, e.neg_net} == {"PA12", "PA11"}
            for e in result.excluded_analog_pairs
        ))


class TestP14Recognition(unittest.TestCase):
    def test_unrecognized_inventory_fixtures(self):
        from pathlib import Path

        from layout_polish.checkers.power_graph import is_decoupling_cap
        from layout_polish.checkers.recognition import build_recognition_coverage
        from layout_polish.parser.eprj3_loader import ComponentItem, PadWorld, PcbModel

        def comp(des, nets, attrs=None):
            pads = [PadWorld(des, des, f"{des}p{i}", str(i + 1), net, 1, i * 100.0, 0, 40, 40)
                    for i, net in enumerate(nets)]
            return ComponentItem(des, des, "", 1, 0, 0, 0, attrs or {}, pads)

        comps = {
            "C1": comp("C1", ["VCORE", "GND"]),                    # atypical power net
            "C2": comp("C2", ["+3V3", "GND"], {"Value": "DNP"}),  # DNP cap
            "K1": comp("K1", ["+3V3", "GND"], {"Description": "ceramic capacitor"}),
            "U9": comp("U9", ["+5V", "GND", "SW_X", "+3V3"],
                       {"Description": "USB connector socket"}),  # connector as U
            "U10": comp("U10", ["+5V", "GND", "SW_X", "+3V3"],
                        {"Name": "MP1584ENX"}),                   # unknown suffix
        }
        pcb = PcbModel(Path("x"), "fixture", components=comps,
                       nets=["VCORE", "GND", "+3V3", "+5V", "SW_X"])
        cov = build_recognition_coverage(pcb, None, [], {})
        ids = {u["id"] for u in cov["unrecognized"]}
        self.assertTrue({"VCORE", "C1", "C2", "K1", "U9", "U10"} <= ids)
        self.assertEqual(cov["nets"]["unrecognized"] + cov["components"]["unrecognized"],
                         len(cov["unrecognized"]))
        self.assertFalse(is_decoupling_cap(comps["C2"])[0])  # DNP not evidence
        dnp = next(u for u in cov["unrecognized"] if u["id"] == "C2")
        self.assertTrue(dnp["dnp"])


class TestP15M2M1(unittest.TestCase):
    def test_in_pour_and_duplicate_vertex_and_net_class(self):
        from pathlib import Path

        from layout_polish.checkers.right_angle import check_right_angles, classify_net
        from layout_polish.parser.eprj3_loader import CopperPour, PcbModel, TrackSegment

        def seg(i, net, x1, y1, x2, y2):
            return TrackSegment(str(i), net, 1, x1, y1, x2, y2, 10)
        tracks = [
            seg(1, "GND", 0, 0, 500, 0), seg(2, "GND", 500, 0, 500, 500),      # in-pour
            seg(3, "SIG", 0, 1000, 500, 1000), seg(4, "SIG", 500, 1000, 500, 1500),
            seg(5, "SIG", 0, 1000, 500, 1000), seg(6, "SIG", 500, 1000, 500, 1500),  # dup vertex
        ]
        pour = CopperPour("p1", "GND", 1, "GND", None,
                          filled_regions=[([(-100, -100), (1000, -100), (1000, 1000), (-100, 1000)], [])])
        pcb = PcbModel(Path("x"), "fixture", tracks=tracks, pours=[pour],
                       nets=["GND", "SIG"])
        issues = check_right_angles(pcb)
        self.assertEqual(len(issues), 1)  # in-pour skipped, duplicate vertex deduped
        self.assertEqual(issues[0].net_class, "signal")
        self.assertEqual(classify_net("USB_D+"), "differential")
        self.assertEqual(classify_net("+5V"), "power")

    def test_cardinal_silkscreen_angles_standard(self):
        from pathlib import Path

        from layout_polish.optimizers.silkscreen import audit_silkscreen
        from layout_polish.parser.eprj3_loader import ComponentItem, PcbModel, SilkscreenItem

        comps = {}
        for i, ang in enumerate((0, 90, 180, 270, 45)):
            des = f"R{i + 1}"
            silk = SilkscreenItem(f"a{i}", des, des, 3, i * 1000.0, 0, ang, 40, 6, True)
            comps[des] = ComponentItem(des, des, "", 1, i * 1000.0, 0, 0, {}, [], silk)
        pcb = PcbModel(Path("x"), "fixture", components=comps)
        report = audit_silkscreen(pcb)
        self.assertEqual([h["designator"] for h in report.non_standard_angles], ["R5"])


class TestP16ReturnRisk(unittest.TestCase):
    def test_far_via_title_rename_aggregate_and_one_half_broken(self):
        from layout_polish.checkers.power_plane_models import GroundIssue
        from layout_polish.checkers.return_risk import assess_module_return_risk
        from tests.test_return_risk import _report, _table

        def issue(code, half="", caps=None, title="renamed title"):
            return GroundIssue(code=code, severity="WARN", category="POWER_PLANE",
                               title=title, detail=code, recommendation="",
                               designator="C9", half=half, related_caps=caps or [])
        # Far IC via: not A-complete.
        r = assess_module_return_risk(
            _report(issues=[issue("FAR_POWER_GND_VIA")], ic_gnd_via_mm=4.0), _table())
        self.assertEqual(r.verdict, "B")
        # Far cap via via aggregate related_caps (worst cap is other half).
        r = assess_module_return_risk(
            _report(issues=[issue("FAR_CAP_GND_VIA", "both", ["C1", "C2"])]), _table())
        self.assertEqual((r.input_half.verdict, r.output_half.verdict), ("B", "B"))
        # Title rename does not change structured attribution; one half broken.
        r = assess_module_return_risk(
            _report(issues=[issue("RETURN_PATH_SPLIT", "output", ["C2"],
                                  title="totally different wording")]), _table())
        self.assertEqual(r.output_half.conclusion, "broken")
        self.assertEqual(r.input_half.conclusion, "complete")
        self.assertEqual(r.verdict, "A")
        self.assertNotIn("电气安全", r.reason)
