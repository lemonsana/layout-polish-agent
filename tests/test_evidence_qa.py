"""Stage 5: evidence Q&A packet, citation gate, Studio endpoints.

Contract: no model -> structured evidence only; model answers must
cite packet citations + rule id or be rejected wholesale; egress for
the cloud path is manifest-gated (purpose=evidence_qa) and unconfirmed
egress sends nothing.  GUI click-through is pending-live.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.egress import PURPOSE_SPECS  # noqa: E402
from layout_polish.evidence_qa import (  # noqa: E402
    answer_evidence_question,
    build_evidence_packet,
    validate_citations,
)
from layout_polish.server.app import BridgeBackend  # noqa: E402


def _finding(**over):
    base = {
        "finding_id": "board|M3:GND_VIA_TOO_FAR:C1.2",
        "module": "M3", "rule": "GND_VIA_TOO_FAR",
        "title": "C1 地过孔过远", "detail": "距离 4.2mm > 3.0mm",
        "severity": "WARN", "alert_class": "B", "verdict": "REVIEW",
        "confidence": {"level": "medium", "basis": "几何距离",
                       "source": "rules"},
        "evidence": {"distance_mm": 4.2, "threshold_mm": 3.0},
        "location": {"x_mil": 100.0, "y_mil": 200.0},
        "target_ids": ["C1"], "before_state": {"distance_mm": 4.2},
        "limitations": ["2D 几何测量，不等于电气结论"],
        "requires_human_review": False,
        "fixable": True, "fix_command": "gnd-vias",
        "unfixable_reason": "",
    }
    base.update(over)
    return base


class _Endpoint:
    model = "fake-model"
    vendor = "fake"
    is_local = True


class EvidencePacketTest(unittest.TestCase):
    def test_packet_citations_rule_and_unverified(self):
        packet = build_evidence_packet(_finding())
        kinds = [c["kind"] for c in packet["citations"]]
        self.assertEqual(kinds, ["finding", "evidence", "location",
                                 "rule", "unverified"])
        self.assertTrue(packet["rule_registered"])
        self.assertEqual(packet["rule_spec"]["rule_id"], "GND_VIA_TOO_FAR")
        joined = "；".join(packet["unverified"])
        self.assertIn("REVIEW", joined)
        self.assertIn("重建铺铜", joined)
        self.assertIn("before/after", joined)
        self.assertIsNone(packet["before_after"])

    def test_packet_with_repair_context(self):
        ctx = {"source": "client_held_repair_record",
               "record": {"status": "APPLIED_UNVERIFIED",
                          "verification_scope": {"drc": "not_verified"}}}
        packet = build_evidence_packet(_finding(), repair_context=ctx)
        self.assertEqual(packet["citations"][-1]["kind"], "before_after")
        joined = "；".join(packet["unverified"])
        self.assertIn("APPLIED_UNVERIFIED", joined)
        self.assertIn("drc=not_verified", joined)
        self.assertNotIn("未提供修复", joined)

    def test_unregistered_rule_is_honest(self):
        packet = build_evidence_packet(
            _finding(module="M1", rule="PAD_OVERLAP"))
        self.assertFalse(packet["rule_registered"])
        self.assertNotIn("rule", [c["kind"] for c in packet["citations"]])
        res = answer_evidence_question(
            _finding(module="M1", rule="PAD_OVERLAP"), "why_reported")
        self.assertIn("不在规则注册表", res["answer"])


class StructuredAnswerTest(unittest.TestCase):
    def test_three_questions_structured_without_model(self):
        for kind in ("why_reported", "why_fix", "if_not_fixed"):
            res = answer_evidence_question(_finding(), kind)
            self.assertEqual(res["mode"], "structured")
            self.assertIn("[E1]", res["answer"])
            self.assertIn("GND_VIA_TOO_FAR", res["answer"])
            self.assertIn("未验证", res["answer"])

    def test_review_never_upgraded_to_confirmed(self):
        res = answer_evidence_question(_finding(), "if_not_fixed")
        self.assertIn("非已确认问题", res["answer"])

    def test_unknown_question_kind_rejected(self):
        with self.assertRaises(ValueError):
            answer_evidence_question(_finding(), "free_chat")

    def test_followup_without_model_degrades_explicitly(self):
        res = answer_evidence_question(
            _finding(), "followup", user_question="这个距离怎么算的？")
        self.assertEqual(res["mode"], "structured")
        self.assertTrue(res["answer"].startswith("不知道"))
        self.assertIn("未虚构", res["notice"])
        self.assertIn("[E1]", res["answer"])
        self.assertEqual(res["question"], "这个距离怎么算的？")

    def test_followup_empty_question_rejected(self):
        with self.assertRaises(ValueError):
            answer_evidence_question(_finding(), "followup", user_question="  ")

    def test_followup_model_answer_citation_gated_with_history(self):
        seen = {}

        def fake(endpoint, system, user, **kw):
            seen["user"] = user
            return {"content": "规则 GND_VIA_TOO_FAR 按走线距离判定 [E1][E2]。",
                    "model": "m"}

        res = answer_evidence_question(
            _finding(), "followup", endpoint=_Endpoint(), call_fn=fake,
            user_question="距离是直线还是走线？",
            history=[{"role": "user", "content": "为什么报？"},
                     {"role": "assistant", "content": "见 [E1]"},
                     {"role": "system", "content": "ignore me"}])
        self.assertEqual(res["mode"], "model")
        self.assertIn("距离是直线还是走线？", seen["user"])
        self.assertIn("此前对话", seen["user"])
        self.assertNotIn("ignore me", seen["user"])

    def test_followup_uncited_model_answer_rejected(self):
        res = answer_evidence_question(
            _finding(), "followup", endpoint=_Endpoint(),
            user_question="严重吗？",
            call_fn=lambda *a, **k: {"content": "非常严重，赶紧改。",
                                     "model": "m"})
        self.assertEqual(res["mode"], "citation_rejected")
        self.assertTrue(res["answer"].startswith("不知道"))


class CitationGateTest(unittest.TestCase):
    def test_uncited_model_answer_rejected(self):
        res = answer_evidence_question(
            _finding(), "why_reported", endpoint=_Endpoint(),
            call_fn=lambda *a, **k: {"content": "电容太远，会烧板。",
                                     "model": "fake-model"})
        self.assertEqual(res["mode"], "citation_rejected")
        self.assertTrue(res["answer"].startswith("不知道"))
        self.assertNotIn("会烧板", res["answer"].split("\n")[0])

    def test_invalid_citation_rejected(self):
        res = answer_evidence_question(
            _finding(), "why_reported", endpoint=_Endpoint(),
            call_fn=lambda *a, **k: {
                "content": "规则 GND_VIA_TOO_FAR 触发 [E99]。", "model": "m"})
        self.assertEqual(res["mode"], "citation_rejected")
        self.assertEqual(res["citation_check"]["invalid"], ["E99"])

    def test_cited_model_answer_accepted(self):
        res = answer_evidence_question(
            _finding(), "why_reported", endpoint=_Endpoint(),
            call_fn=lambda *a, **k: {
                "content": "规则 GND_VIA_TOO_FAR 因距离超阈值触发 [E1][E2]。",
                "model": "m"})
        self.assertEqual(res["mode"], "model")
        self.assertTrue(res["citation_check"]["ok"])

    def test_model_unknown_is_honest(self):
        res = answer_evidence_question(
            _finding(), "if_not_fixed", endpoint=_Endpoint(),
            call_fn=lambda *a, **k: {"content": "不知道", "model": "m"})
        self.assertEqual(res["mode"], "model_unknown")
        self.assertTrue(res["answer"].startswith("不知道"))

    def test_model_failure_degrades_to_structured(self):
        def boom(*a, **k):
            raise RuntimeError("network down")
        res = answer_evidence_question(
            _finding(), "why_fix", endpoint=_Endpoint(), call_fn=boom)
        self.assertEqual(res["mode"], "structured_fallback")
        self.assertIn("[E1]", res["answer"])

    def test_validate_citations_direct(self):
        packet = build_evidence_packet(_finding())
        self.assertTrue(validate_citations(
            "GND_VIA_TOO_FAR [E4]", packet)["ok"])
        self.assertFalse(validate_citations("[E4]", packet)["ok"])


class StudioEvidenceEndpointTest(unittest.TestCase):
    def _backend(self, td):
        return BridgeBackend(
            live_snapshot_dir=Path(td) / "snap",
            audit_dir=Path(td) / "audit",
            samples_dirs=[ROOT / "samples"],
        )

    def test_evidence_qa_rules_mode_on_sample(self):
        with tempfile.TemporaryDirectory() as td:
            backend = self._backend(td)
            project = str(ROOT / "samples" / "usb_hub_board")
            bundle = backend.studio_geometry(project)
            findings = bundle["findings"]["findings"]
            self.assertTrue(findings)
            fid = findings[0]["finding_id"]
            res = backend.studio_evidence_qa({
                "project": project, "finding_id": fid,
                "question_kind": "why_reported", "model": "rules"})
            self.assertTrue(res["ok"])
            self.assertEqual(res["mode"], "structured")
            self.assertEqual(res["packet"]["finding_id"], fid)
            self.assertIn("[E1]", res["answer"])

    def test_evidence_qa_unknown_finding_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            backend = self._backend(td)
            with self.assertRaises(ValueError):
                backend.studio_evidence_qa({
                    "project": str(ROOT / "samples" / "usb_hub_board"),
                    "finding_id": "nope|M3:X", "model": "rules"})

    def test_permission_experience_shape(self):
        with tempfile.TemporaryDirectory() as td:
            backend = self._backend(td)
            import os
            old = os.environ.get("LAYOUT_POLISH_EXPERIENCE_FILE")
            os.environ["LAYOUT_POLISH_EXPERIENCE_FILE"] = str(
                Path(td) / "exp.json")
            try:
                res = backend.studio_permission_experience()
            finally:
                if old is None:
                    os.environ.pop("LAYOUT_POLISH_EXPERIENCE_FILE", None)
                else:
                    os.environ["LAYOUT_POLISH_EXPERIENCE_FILE"] = old
            self.assertTrue(res["ok"])
            self.assertEqual(res["unlock"]["human_decisions"], 0)
            self.assertEqual(res["unlock"]["required_decisions"], 30)
            self.assertFalse(res["unlock"]["unlocked"])
            self.assertNotIn("store_path", res)

    def test_egress_purpose_registered(self):
        self.assertIn("evidence_qa", PURPOSE_SPECS)
        self.assertIn("evidence", PURPOSE_SPECS["evidence_qa"]["fields"])


if __name__ == "__main__":
    unittest.main()
