"""Ablation suite egress gate + scope banner (Stage 2a port)."""
import unittest

from layout_polish.agent.ablation import render_ablation_markdown, run_ablation_suite
from layout_polish.agent.llm_client import ModelEndpoint


class TestAblationEgress(unittest.TestCase):
    def test_nonlocal_unconfirmed_zero_requests_no_files(self):
        ep = ModelEndpoint(vendor="X", model="m",
                           base_url="https://example.com/v1", api_key="k")
        res = run_ablation_suite(ep, md_out=None, log_out=None)
        self.assertFalse(res["ok"])
        self.assertIn("zero requests", res["error"])
        self.assertIsNone(res["md_out"])

    def test_rendered_report_carries_scope_banner(self):
        log = {
            "generated_at_utc": "2026-12-12T00:00:00Z",
            "git": {"branch": "main", "commit_short": "abc1234"},
            "vendor": "X", "model": "m", "boards_evaluated": ["b1"],
            "aggregate": {
                "g0_avg_macro_f1": 0.1, "g2_avg_macro_f1": 1.0,
                "g0_avg_hallucination_rate": 0.0, "g2_avg_hallucination_rate": 0.0,
                "g0_total_hallucinations": 0, "g2_total_hallucinations": 0,
                "g0_avg_latency_ms": 1, "g2_avg_latency_ms": 1,
            },
            "results": [],
        }
        md = render_ablation_markdown(log)
        self.assertIn("口径限定", md)
        self.assertIn("不得单独引用为标题数字", md)


if __name__ == "__main__":
    unittest.main()
