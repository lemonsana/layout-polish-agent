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


class P05PerBoardDirectTests(unittest.TestCase):
    def _fake_project(self, paired: bool):
        from types import SimpleNamespace
        from unittest import mock

        def comp(des, pads):
            return SimpleNamespace(designator=des, pads=[object()] * pads)
        def sch_comp(des, pins, model):
            return SimpleNamespace(designator=des, pins=[object()] * pins,
                                   display_model=model)
        board_a = PcbModel(pcb_path=Path("/tmp/a.epcb2"), title="A")
        board_a.components = {"u1": comp("U1", 8), "r1": comp("R1", 2)}
        board_b = PcbModel(pcb_path=Path("/tmp/b.epcb2"), title="B")
        board_b.components = {"u1": comp("U1", 3), "c1": comp("C1", 2)}
        sch_a = SimpleNamespace(components={"U1": sch_comp("U1", 8, "CHIP-A"),
                                            "R1": sch_comp("R1", 2, "10k")})
        sch_b = SimpleNamespace(components={"U1": sch_comp("U1", 3, "CHIP-B"),
                                            "C1": sch_comp("C1", 2, "10uF")})
        merged = SimpleNamespace(components={**sch_b.components, **sch_a.components})
        proj = SimpleNamespace(pcbs=[board_a, board_b], schematic=merged,
                               schematics=[sch_a, sch_b] if paired else [sch_a])
        return proj, board_a, board_b, sch_a, sch_b, merged, mock

    def test_direct_entries_use_own_sheet(self) -> None:
        proj, a, b, sch_a, sch_b, merged, mock = self._fake_project(paired=True)
        seen = []
        fake_rep = mock.Mock()
        fake_rep.to_dict.return_value = {"ok": True}
        def capture_pin(pcb, sch, **kw):
            seen.append((pcb.title, sch)); return fake_rep
        def capture_gnd(pcb, schematic=None, **kw):
            seen.append((pcb.title, schematic)); return fake_rep
        with mock.patch.object(services, "_resolve_project_models",
                               return_value=("proj", proj, [a, b], merged)), \
             mock.patch.object(services, "generate_pin_labels", side_effect=capture_pin), \
             mock.patch.object(services, "place_gnd_vias", side_effect=capture_gnd):
            out1 = services.run_pin_labels("x", dry_run=True)
            out2 = services.run_gnd_vias("x", dry_run=True)
        self.assertEqual(seen, [("A", sch_a), ("B", sch_b), ("A", sch_a), ("B", sch_b)])
        for out in (out1, out2):
            self.assertEqual([r["schematic_pairing"] for r in out["boards"]],
                             ["paired", "paired"])

    def test_unpaired_multiboard_write_blocked_dry_run_flagged(self) -> None:
        proj, a, b, sch_a, sch_b, merged, mock = self._fake_project(paired=False)
        fake_rep = mock.Mock()
        fake_rep.to_dict.return_value = {"ok": True}
        with mock.patch.object(services, "_resolve_project_models",
                               return_value=("proj", proj, [a, b], merged)), \
             mock.patch.object(services, "generate_pin_labels",
                               return_value=fake_rep) as gen, \
             mock.patch.object(services, "place_gnd_vias",
                               return_value=fake_rep) as gnd:
            out = services.run_pin_labels("x", dry_run=False)
            out_g = services.run_gnd_vias("x", dry_run=False)
            dry = services.run_gnd_vias("x", dry_run=True)
        # Only board A (paired) reached the optimizers on write; B blocked.
        self.assertEqual(gen.call_count, 1)
        self.assertEqual(out["boards"][1]["error_code"], "SCHEMATIC_PAIRING_UNVERIFIED")
        self.assertEqual(out_g["boards"][1]["status"], "BLOCKED")
        self.assertEqual(dry["boards"][1]["schematic_pairing"],
                         "unpaired-merged-fallback")



if __name__ == "__main__":
    unittest.main()
