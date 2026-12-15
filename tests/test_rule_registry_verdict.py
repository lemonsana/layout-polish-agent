"""Phase 1: unified rule registry + PASS/FAIL/REVIEW/UNKNOWN verdicts.

Five-case coverage per rule family: normal mapping, violation (FAIL),
boundary (B/C -> REVIEW), missing information (D -> UNKNOWN), bad input.
"""
from __future__ import annotations

import unittest

from layout_polish.checkers.rule_registry import (
    PARAMETER_SOURCES,
    RULE_REGISTRY,
    VERDICTS,
    get_rule_spec,
    registry_completeness,
    verdict_counts,
    verdict_for_alert,
)
from layout_polish.finding_contract import _RULE_SEMANTICS
from layout_polish.selective import Finding


def _finding(module="M3", rule="TOO_FAR", alert=""):
    return Finding(
        finding_id=f"{module}:{rule}:X", module=module, rule=rule,
        target_ids=("X",), title="t", detail="d", severity="WARN",
        fixable=False, alert_class=alert,
    )


class TestVerdictMapping(unittest.TestCase):
    def test_normal_risk_is_review_not_confirmed(self):
        f = _finding()
        self.assertEqual(f.alert_class, "B")
        self.assertEqual(f.verdict, "REVIEW")
        self.assertEqual(verdict_counts([f])["confirmed"], 0)

    def test_violation_is_fail_and_confirmed(self):
        f = _finding(rule="UNROUTED")
        self.assertEqual(f.verdict, "FAIL")
        counts = verdict_counts([f])
        self.assertEqual((counts["FAIL"], counts["confirmed"]), (1, 1))

    def test_boundary_suggestion_is_review(self):
        self.assertEqual(verdict_for_alert("C"), "REVIEW")
        self.assertEqual(verdict_for_alert("B"), "REVIEW")

    def test_missing_information_is_unknown_never_fail(self):
        f = _finding(module="M4", rule="ORPHAN_DIFF_NET")
        self.assertEqual(f.verdict, "UNKNOWN")
        self.assertTrue(f.requires_human_review)
        self.assertEqual(verdict_counts([f])["confirmed"], 0)

    def test_bad_input_unknown_alert_is_unknown(self):
        for bad in ("", "Z", None, "pass"):
            self.assertEqual(verdict_for_alert(bad), "UNKNOWN")
        self.assertNotIn("PASS", {verdict_for_alert(c) for c in "ABCDZ"})

    def test_verdict_in_to_dict_and_counts_mixed(self):
        fs = [_finding(rule="UNROUTED"), _finding(),
              _finding(module="M5", rule="REFERENCE_UNRESOLVED")]
        self.assertEqual(fs[0].to_dict()["verdict"], "FAIL")
        counts = verdict_counts(fs)
        self.assertEqual(counts, {"FAIL": 1, "REVIEW": 1, "UNKNOWN": 1, "confirmed": 1})
        # dict form (serialized findings) counts identically
        self.assertEqual(verdict_counts([f.to_dict() for f in fs]), counts)

    def test_old_serialized_finding_without_verdict_rederives(self):
        raw = _finding(rule="UNROUTED").to_dict()
        raw.pop("verdict")
        self.assertEqual(Finding.from_dict(raw).verdict, "FAIL")


class TestRegistry(unittest.TestCase):
    def test_completeness_all_fields(self):
        result = registry_completeness()
        self.assertTrue(result["complete"], result["missing_fields"])
        self.assertGreaterEqual(result["rule_count"], 40)

    def test_every_contract_m345_rule_registered(self):
        for (module, rule) in _RULE_SEMANTICS:
            if module in ("M3", "M4", "M5", "M6"):
                self.assertIsNotNone(get_rule_spec(module, rule),
                                     f"{module}:{rule} not in registry")

    def test_experience_thresholds_labelled_not_standard(self):
        spec = get_rule_spec("M3", "TOO_FAR")
        self.assertEqual(spec.parameter_source, "experience")
        self.assertIn("非强制", spec.engineering_basis)
        for spec in RULE_REGISTRY.values():
            self.assertIn(spec.parameter_source, PARAMETER_SOURCES)

    def test_auto_fix_boundary_m5_never_and_m3_via_only(self):
        for (module, _), spec in RULE_REGISTRY.items():
            if module in ("M4", "M5", "M6"):
                self.assertFalse(spec.auto_fix_allowed, spec.rule_id)
        fixable = {r for (m, r), s in RULE_REGISTRY.items() if s.auto_fix_allowed}
        self.assertEqual(fixable, {"MISSING_GND_VIA", "GND_VIA_TOO_FAR"})

    def test_bad_input_lookup_returns_none(self):
        self.assertIsNone(get_rule_spec("M3", "NOPE"))
        self.assertIsNone(get_rule_spec("", ""))
        self.assertEqual(set(VERDICTS), {"PASS", "FAIL", "REVIEW", "UNKNOWN"})


if __name__ == "__main__":
    unittest.main()
