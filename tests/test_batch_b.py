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
