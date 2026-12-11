"""Batch A (P0-1..P0-7) regression tests — client-perspective reliability audit."""
from __future__ import annotations

import inspect
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from layout_polish import cli, mcp_server, selective, services  # noqa: E402
from layout_polish.checkers.diff_pair import MIL_TO_MM, audit_diff_pairs  # noqa: E402
from layout_polish.parser.eprj3_loader import PcbModel, TrackSegment  # noqa: E402


def _pair_pcb() -> PcbModel:
    pcb = PcbModel(pcb_path=Path("/tmp/batch_a.epcb2"), title="batch-a")
    nets = ["USB_HS_D+", "USB_HS_D-", "CANH", "CANL", "SIGA", "SIGB"]
    pcb.nets = list(nets)
    specs = [("USB_HS_D+", 20.0), ("USB_HS_D-", 20.8), ("CANH", 40.0),
             ("CANL", 45.0), ("SIGA", 30.0), ("SIGB", 32.5)]
    for i, (net, length_mm) in enumerate(specs):
        length_mil = length_mm / MIL_TO_MM
        y = 1000.0 + i * 200.0
        pcb.tracks.append(TrackSegment(
            line_id=f"L{i}", net_name=net, layer_id=1,
            x1=0.0, y1=y, x2=length_mil, y2=y, width=6.0))
    return pcb


class P02SkewThresholdTests(unittest.TestCase):
    def test_upper_layer_defaults_are_none(self) -> None:
        for fn in (services.build_audit_report, services.build_audit_report_for_project,
                   services.list_findings, services.run_selective_fix,
                   services.run_report, services.run_advise,
                   selective.collect_findings):
            self.assertIsNone(
                inspect.signature(fn).parameters["max_skew_mm"].default, fn.__name__)
        parser = cli.build_parser()
        for argv in (["audit", "x"], ["findings", "x"], ["selective-fix", "x"],
                     ["advise", "x"], ["report", "x"]):
            self.assertIsNone(parser.parse_args(argv).max_skew_mm, argv)
        explicit = parser.parse_args(["audit", "x", "--max-skew-mm", "2.0"])
        self.assertEqual(explicit.max_skew_mm, 2.0)
        schema = str(mcp_server._build_tool_definitions())
        self.assertNotIn("'max_skew_mm': {'type': 'number', 'default': 2.0}", schema)

    def test_protocol_thresholds_apply_by_default(self) -> None:
        res = audit_diff_pairs(_pair_pcb(),
                               extra_pairs=[("UNKNOWN_PROTO", "SIGA", "SIGB")])
        by = {p.pos_net: p for p in res.pairs}
        self.assertEqual((by["USB_HS_D+"].status, by["USB_HS_D+"].skew_threshold_mm,
                          by["USB_HS_D+"].skew_threshold_source), ("WARN", 0.5, "protocol"))
        self.assertEqual((by["CANH"].status, by["CANH"].skew_threshold_mm), ("OK", 10.0))
        self.assertEqual((by["SIGA"].status, by["SIGA"].skew_threshold_mm,
                          by["SIGA"].skew_threshold_source), ("WARN", 2.0, "default"))

    def test_explicit_override_wins(self) -> None:
        res = audit_diff_pairs(_pair_pcb(), warn_skew_mm=3.0,
                               extra_pairs=[("UNKNOWN_PROTO", "SIGA", "SIGB")])
        for p in res.pairs:
            self.assertEqual(p.skew_threshold_mm, 3.0)
            self.assertEqual(p.skew_threshold_source, "explicit")
        by = {p.pos_net: p for p in res.pairs}
        self.assertEqual(by["CANH"].status, "WARN")  # 5mm > explicit 3mm
        self.assertEqual(by["USB_HS_D+"].status, "OK")


if __name__ == "__main__":
    unittest.main()
