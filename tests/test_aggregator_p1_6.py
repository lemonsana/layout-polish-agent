"""P1-6 tests: unambiguous A/B/C -> A/B/C/D mapping & pure-deterministic aggregator."""

from __future__ import annotations

import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish import services  # noqa: E402
from layout_polish.checkers.aggregator import (  # noqa: E402
    aggregate_findings,
    project_bom_findings,
    project_datasheet_findings,
    project_m6_findings,
    project_schematic_findings,
)
from layout_polish.checkers.bom_gate import BomGateReport  # noqa: E402
from layout_polish.checkers.constraint_checks import ConstraintFinding  # noqa: E402
from layout_polish.checkers.layer_roles import (  # noqa: E402
    LayerRoleEntry,
    LayerRoleTable,
    RoleDisagreement,
)
from layout_polish.checkers.return_risk import HalfVerdict, ReturnRiskAssessment  # noqa: E402
from layout_polish.checkers.schematic import SchematicAuditReport, SchematicFinding  # noqa: E402
from layout_polish.checkers.stitching import StitchingAssessment, StitchingReport  # noqa: E402
from layout_polish.cli import main as cli_main  # noqa: E402
from layout_polish.finding_contract import (  # noqa: E402
    map_certainty_grade_to_alert_class,
    map_return_risk_verdict,
    map_stitching_verdict,
)
from layout_polish.mcp_server import McpServer  # noqa: E402
from layout_polish.parser.eprj3_loader import ComponentItem, PadWorld, PcbModel  # noqa: E402
from layout_polish.selective import Finding  # noqa: E402

SAMPLES = ROOT / "samples"


def _make_pcb() -> PcbModel:
    def _comp(des: str, x: float, y: float, nets: list[str]) -> ComponentItem:
        pads = [
            PadWorld(des, des, f"{des}_p{i+1}", str(i + 1), net, 1, x + i * 30.0, y, 20.0, 20.0)
            for i, net in enumerate(nets)
        ]
        return ComponentItem(des, des, "", 1, x, y, 0.0, {}, pads)

    comps = {
        "u1": _comp("U1", 500.0, 500.0, ["+3V3", "GND", "USB_DP", "USB_DM"]),
        "c5": _comp("C5", 620.0, 500.0, ["+3V3", "GND"]),
        "u2": _comp("U2", 560.0, 540.0, ["+5V", "GND", "SW"]),
        "c4": _comp("C4", 900.0, 500.0, ["+3V3", "GND"]),
    }
    return PcbModel(
        pcb_path=Path("agg_synth.epcb2"),
        title="AggSynth",
        components=comps,
        nets=["+3V3", "+5V", "GND", "SW", "USB_DP", "USB_DM"],
    )


class TestCertaintyGradeMapping(unittest.TestCase):
    def test_certainty_grade_to_alert_class_unambiguous(self) -> None:
        self.assertEqual(map_certainty_grade_to_alert_class("A", is_violation=True), "A")
        self.assertIsNone(map_certainty_grade_to_alert_class("A", is_violation=False))
        self.assertEqual(map_certainty_grade_to_alert_class("A", conclusion="broken"), "A")
        self.assertIsNone(map_certainty_grade_to_alert_class("A", conclusion="complete"))
        # Ambiguous A without polarity degrades safely to D (never silently A or PASS).
        self.assertEqual(map_certainty_grade_to_alert_class("A"), "D")
        self.assertEqual(map_certainty_grade_to_alert_class("B"), "B")
        # Return-risk/stitching C ("cannot judge") MUST map to unified D, never C.
        self.assertEqual(map_certainty_grade_to_alert_class("C"), "D")

    def test_return_risk_and_stitching_wrappers(self) -> None:
        complete = ReturnRiskAssessment(
            "U1", "MP1584EN", "DCDC", "A", "deterministic: return loop complete",
            input_half=HalfVerdict("A", "continuous", "complete"),
            output_half=HalfVerdict("A", "continuous", "complete"),
        )
        broken = ReturnRiskAssessment(
            "U3", "AMS1117", "LDO", "A", "deterministic: output half broken",
            input_half=HalfVerdict("B", "far via", "risk"),
            output_half=HalfVerdict("A", "gap 2.04mm", "broken"),
        )
        risk = ReturnRiskAssessment("U4", "MP1584EN", "DCDC", "B", "potential risk")
        unknown = ReturnRiskAssessment("U5", "MP1584EN", "DCDC", "C", "cannot judge")

        self.assertIsNone(map_return_risk_verdict(complete))
        self.assertIsNone(map_return_risk_verdict(complete.to_dict()))
        self.assertEqual(map_return_risk_verdict(broken), "A")
        self.assertEqual(map_return_risk_verdict(risk), "B")
        self.assertEqual(map_return_risk_verdict(unknown), "D")

        st_a = StitchingAssessment(0, "USB_DP", "v1", 100.0, 100.0, 1, 2, "A", "bridged")
        st_b = StitchingAssessment(1, "USB_DP", "v2", 200.0, 100.0, 1, 2, "B", "no GND via within 3.0 mm")
        st_c = StitchingAssessment(2, "USB_DP", "v3", 300.0, 100.0, 1, 2, "C", "cannot judge")
        self.assertIsNone(map_stitching_verdict(st_a))
        self.assertEqual(map_stitching_verdict(st_b), "B")
        self.assertEqual(map_stitching_verdict(st_c), "D")


class TestReadOnlyProjections(unittest.TestCase):
    def test_m6_projection_skips_intact_a_and_maps_c_to_d(self) -> None:
        pcb = _make_pcb()
        table = LayerRoleTable(
            board_title="AggSynth",
            stackup_status="complete",
            declared_copper_layers=[1, 15, 16, 2],
            layers={
                15: LayerRoleEntry(15, "GROUND_PLANE", "derived"),
                16: LayerRoleEntry(16, "UNKNOWN", "unknown"),
            },
            role_disagreements=[
                RoleDisagreement(15, "POWER_PLANE", "GROUND_PLANE", {"asserted_by": "eng"}, {}),
            ],
        )
        stitch = StitchingReport(
            board_title="AggSynth",
            window_mm=3.0,
            assessments=[
                StitchingAssessment(0, "SIG_OK", "v0", 10.0, 10.0, 1, 2, "A", "deterministic: bridged"),
                StitchingAssessment(1, "USB_DP", "v1", 20.0, 10.0, 1, 2, "B", "potential risk: no GND via within 3.0 mm"),
                StitchingAssessment(2, "USB_DM", "v2", 30.0, 10.0, 1, 2, "B", "potential risk: degraded plane",
                                    evidence={"shared_reference_layers": [15]}),
                StitchingAssessment(3, "CLK", "v3", 40.0, 10.0, 1, 2, "C", "cannot judge"),
            ],
        )
        rr_list = [
            ReturnRiskAssessment(
                "U1", "LDO", "LDO", "A", "complete",
                input_half=HalfVerdict("A", "ok", "complete"),
                output_half=HalfVerdict("A", "ok", "complete"),
            ),
            ReturnRiskAssessment(
                "U2", "BUCK", "DCDC", "A", "broken",
                input_half=HalfVerdict("B", "risk", "risk"),
                output_half=HalfVerdict("A", "split", "broken"),
            ),
            ReturnRiskAssessment("U9", "BUCK", "DCDC", "C", "cannot judge"),
        ]
        projected = project_m6_findings(
            role_table=table, stitching_report=stitch, return_risks=rr_list, pcb=pcb, domain="Agg"
        )
        by_rule = {f.rule: f for f in projected}
        self.assertEqual(by_rule["LAYER_ROLE_UNKNOWN"].alert_class, "D")
        self.assertEqual(by_rule["LAYER_ROLE_DISAGREEMENT"].alert_class, "B")
        self.assertEqual(by_rule["STITCHING_MISSING"].alert_class, "B")
        self.assertEqual(by_rule["STITCHING_DEGRADED_PLANE"].alert_class, "B")
        self.assertEqual(by_rule["STITCHING_UNJUDGEABLE"].alert_class, "D")
        self.assertEqual(by_rule["RETURN_RISK_BROKEN"].alert_class, "A")
        self.assertEqual(by_rule["RETURN_RISK_UNJUDGEABLE"].alert_class, "D")
        # Intact A items (SIG_OK stitching and U1 complete return_risk) must NOT produce findings.
        self.assertFalse(any("SIG_OK" in f.finding_id for f in projected))
        self.assertFalse(any("RETURN_RISK" in f.finding_id and "U1" in f.finding_id for f in projected))
        self.assertTrue(all(not f.fixable for f in projected))

    def test_sch_bom_ds_projections_are_read_only_and_anchored(self) -> None:
        pcb = _make_pcb()
        sch_rep = SchematicAuditReport(
            project="p", pcb_title="AggSynth", status="FAIL", exit_code=1, first_failure="mismatch",
            findings=[
                SchematicFinding(
                    code="SCH_PCB_NET_MISMATCH", severity="ERROR", title="网名不一致",
                    detail="U1.1 mismatch", recommendation="ECO", designator="U1",
                    pin_number="1", net_name="+3V3", sch_net_name="+3V3", pcb_net_name="+5V",
                ),
            ],
        )
        sch_fs = project_schematic_findings(sch_rep, pcb, domain="Agg")
        self.assertEqual(len(sch_fs), 1)
        self.assertEqual(sch_fs[0].module, "SCH")
        self.assertEqual(sch_fs[0].alert_class, "A")
        self.assertEqual(sch_fs[0].location["x_mil"], 500.0)
        self.assertFalse(sch_fs[0].fixable)

        bom_rep = BomGateReport(
            project="p", pcb_title="AggSynth", status="FAIL", exit_code=1, first_failure="G3",
            checks={
                "sch_pcb_designators": {"status": "PASS"},
                "bom_values": {
                    "status": "FAIL", "reason": "C4 值不符",
                    "mismatches": [{"designator": "C4", "bom": "1uF", "sch": "22uF"}],
                },
                "bom_mpn": {"status": "UNMEASURED", "reason": "无 MPN 列"},
            },
        )
        bom_fs = project_bom_findings(bom_rep, pcb, domain="Agg")
        self.assertEqual(len(bom_fs), 2)
        g3 = next(f for f in bom_fs if f.rule == "BOM_GATE_FAIL")
        self.assertEqual(g3.target_ids, ("C4",))
        self.assertEqual(g3.location["x_mil"], 900.0)
        self.assertEqual(g3.alert_class, "A")

        ds_fs = project_datasheet_findings([
            ConstraintFinding(
                code="DS_OUTPUT_CAP_VALUE", severity="WARN", title="输出电容不足",
                detail="C4 < 22uF", recommendation="加电容", constraint_id="AMS1117-APP-OUTCAP",
                datasheet_ref="AMS1117 p4", designator="C4", net_name="+3V3",
                constraint_type="MANDATORY",
            ),
        ], pcb, domain="Agg")
        self.assertEqual(len(ds_fs), 1)
        self.assertEqual(ds_fs[0].module, "DS")
        self.assertEqual(ds_fs[0].alert_class, "A")
        self.assertFalse(ds_fs[0].fixable)


class TestCrossModuleAggregation(unittest.TestCase):
    def test_duplicate_conflict_compound_and_root_cause_rules(self) -> None:
        pcb = _make_pcb()
        f_m3_via = Finding(
            finding_id="Agg|M3:U1:1:GND_VIA_TOO_FAR:C5",
            module="M3", rule="GND_VIA_TOO_FAR", target_ids=("U1", "C5"),
            title="去耦电容地过孔偏远", detail="C5 地过孔 4.2mm", severity="WARN",
            fixable=True, fix_command="gnd-vias",
            before_state={"ic": "U1", "nearest_cap": "C5", "fix_designator": "C5"},
            evidence={"power_net": "+3V3", "source": "rules"},
            location={"pcb_title": "AggSynth", "designator": "U1", "net_name": "+3V3", "x_mil": 620.0, "y_mil": 500.0},
        )
        f_m5_via = Finding(
            finding_id="Agg|M5:FAR_CAP_GND_VIA:C5:C5",
            module="M5", rule="FAR_CAP_GND_VIA", target_ids=("C5",),
            title="滤波电容 C5 地过孔偏远", detail="C5 地过孔 4.2mm", severity="WARN",
            fixable=True, fix_command="gnd-vias",
            before_state={"designator": "C5", "fix_designator": "C5", "net": "GND"},
            evidence={"related_caps": ["C5"], "related_designators": ["U2", "C5"], "source": "rules"},
            location={"pcb_title": "AggSynth", "designator": "C5", "net_name": "GND", "x_mil": 620.0, "y_mil": 500.0},
        )
        f_m3_far = Finding(
            finding_id="Agg|M3:U1:1:TOO_FAR:C5",
            module="M3", rule="TOO_FAR", target_ids=("U1", "C5"),
            title="去耦电容距离偏大", detail="C5 距 U1 偏远", severity="WARN", fixable=False,
            before_state={"ic": "U1", "nearest_cap": "C5"},
            evidence={"power_net": "+3V3", "source": "rules"},
            location={"pcb_title": "AggSynth", "designator": "U1", "net_name": "+3V3", "x_mil": 500.0, "y_mil": 500.0},
        )
        f_m5_mix = Finding(
            finding_id="Agg|M5:DOMAIN_MIXING:U1:U2",
            module="M5", rule="DOMAIN_MIXING", target_ids=("U1", "U2"),
            title="模拟/电源域混排", detail="U1 距开关电源 U2 过近", severity="WARN", fixable=False,
            before_state={"analog_item": "U1", "power_item": "U2"},
            evidence={"analog_item": "U1", "power_item": "U2", "source": "rules"},
            location={"pcb_title": "AggSynth", "x_mil": 530.0, "y_mil": 520.0},
        )
        f_m4 = Finding(
            finding_id="Agg|M4:USB:USB_DP:USB_DM",
            module="M4", rule="SKEW_OR_COUPLING", target_ids=("USB_DP", "USB_DM"),
            title="差分对长度不匹配", detail="USB_DP/USB_DM skew", severity="WARN", fixable=False,
            evidence={"pos_net": "USB_DP", "neg_net": "USB_DM", "source": "rules"},
            location={"pcb_title": "AggSynth", "net_name": "USB_DP", "paired_net_name": "USB_DM"},
        )
        f_m5_split = Finding(
            finding_id="Agg|M5:REF_PLANE_SLOT_CROSSING:USB_DP:l1",
            module="M5", rule="REF_PLANE_SLOT_CROSSING", target_ids=("l1",),
            title="走线跨地分割", detail="USB_DP 跨参考面缝", severity="WARN", fixable=False,
            before_state={"line_id": "l1", "net": "USB_DP"},
            evidence={"net_name": "USB_DP", "source": "rules"},
            location={"pcb_title": "AggSynth", "net_name": "USB_DP", "x_mil": 510.0, "y_mil": 500.0},
        )
        f_m6_stitch = project_m6_findings(
            stitching_report=StitchingReport(
                board_title="AggSynth", window_mm=3.0,
                assessments=[StitchingAssessment(0, "USB_DM", "v9", 520.0, 500.0, 1, 2, "B", "no GND via within 3.0 mm")],
            ),
            pcb=pcb, domain="Agg",
        )[0]
        f_sch = project_schematic_findings(
            SchematicAuditReport(
                project="p", pcb_title="AggSynth", status="FAIL", exit_code=1, first_failure="S4",
                findings=[SchematicFinding(
                    code="SCH_PCB_NET_MISMATCH", severity="ERROR", title="网名不一致",
                    detail="U1.1", recommendation="ECO", designator="U1", pin_number="1", net_name="+3V3",
                )],
            ),
            pcb=pcb, domain="Agg",
        )[0]
        f_bom = project_bom_findings(
            BomGateReport(
                project="p", pcb_title="AggSynth", status="FAIL", exit_code=1, first_failure="G3",
                checks={"bom_values": {"status": "FAIL", "reason": "C4 值不符", "mismatches": [{"designator": "C4"}]}},
            ),
            pcb=pcb, domain="Agg",
        )[0]
        f_ds = project_datasheet_findings([
            ConstraintFinding(
                code="DS_OUTPUT_CAP_VALUE", severity="WARN", title="输出电容不足",
                detail="C4 < 22uF", recommendation="加电容", constraint_id="AMS1117-APP-OUTCAP",
                datasheet_ref="AMS1117 p4", designator="C4", net_name="+3V3",
                constraint_type="MANDATORY",
            ),
        ], pcb=pcb, domain="Agg")[0]

        agg = aggregate_findings(
            [f_m3_via, f_m5_via, f_m3_far, f_m5_mix, f_m4, f_m5_split, f_m6_stitch, f_sch, f_bom, f_ds],
            pcb=pcb,
        )

        # 1. Duplicate cap GND via between M3 and M5.
        dups = [g for g in agg.duplicate_groups if g["kind"] == "DUPLICATE_CAP_GND_VIA"]
        self.assertEqual(len(dups), 1)
        self.assertEqual(dups[0]["fix_target"], "C5")
        self.assertIn(f_m3_via.finding_id, dups[0]["finding_ids"])
        self.assertIn(f_m5_via.finding_id, dups[0]["finding_ids"])

        # 2. M3 vs M5 layout conflict (DOMAIN_MIXING / SPLIT_CROSSING).
        c1 = [c for c in agg.conflicts if c["kind"] == "M3_VS_M5_LAYOUT_CONFLICT"]
        self.assertTrue(any(f_m3_far.finding_id in c["finding_ids"] and f_m5_mix.finding_id in c["finding_ids"] for c in c1))

        # 3. M4 diff pair hitting both M5 split crossing AND M6 stitching missing.
        c2 = [c for c in agg.conflicts if c["kind"] == "M4_DIFF_PAIR_RETURN_COMPOUND_RISK"]
        self.assertTrue(any(f_m5_split.finding_id in c["finding_ids"] for c in c2))
        self.assertTrue(any(f_m6_stitch.finding_id in c["finding_ids"] for c in c2))

        # 4. SCH & BOM root-cause links.
        sch_links = [lk for lk in agg.causal_links if lk["kind"] == "SCH_ROOT_CAUSE"]
        self.assertEqual(len(sch_links), 1)
        self.assertIn(f_m3_far.finding_id, sch_links[0]["affected_finding_ids"])
        bom_links = [lk for lk in agg.causal_links if lk["kind"] == "BOM_ROOT_CAUSE"]
        self.assertEqual(len(bom_links), 1)
        self.assertIn(f_ds.finding_id, bom_links[0]["affected_finding_ids"])

        # Symmetric related map & hotspot index.
        self.assertIn(f_m5_via.finding_id, agg.related_by_finding[f_m3_via.finding_id])
        self.assertIn(f_m3_via.finding_id, agg.related_by_finding[f_m5_via.finding_id])
        self.assertGreater(agg.index_summary["hotspot_count"], 0)


class TestListFindingsIntegrationP16(unittest.TestCase):
    def test_default_unchanged_and_opt_in_cross_doc_and_aggregate(self) -> None:
        board = SAMPLES / "stm32f405_board"
        base = services.list_findings(board)
        self.assertNotIn("cross_module", base["boards"][0])
        self.assertFalse(any(f["module"] in ("SCH", "BOM", "M6") for f in base["boards"][0]["findings"]))

        agg_only = services.list_findings(board, aggregate=True)
        self.assertIn("cross_module", agg_only["boards"][0])
        self.assertEqual(agg_only["boards"][0]["total"], base["boards"][0]["total"])

        full = services.list_findings(board, include_cross_doc=True)
        b0 = full["boards"][0]
        self.assertIn("cross_module", b0)
        self.assertGreater(b0["total"], base["boards"][0]["total"])
        self.assertEqual(b0["alert_counts"]["total"], b0["total"])
        mods = {f["module"] for f in b0["findings"]}
        self.assertIn("BOM", mods)
        self.assertTrue(all(not f["fixable"] for f in b0["findings"] if f["module"] in ("SCH", "BOM", "M6")))

    def test_cli_and_mcp_expose_p16_switches(self) -> None:
        board = str(SAMPLES / "usb_hub_board")
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["findings", board, "--include-cross-doc", "--aggregate"])
        self.assertEqual(rc, 0)
        cli_out = json.loads(buf.getvalue())
        self.assertIn("cross_module", cli_out["boards"][0])

        server = McpServer()
        mcp_out = server.dispatch_tool("list_findings", {
            "project": board, "include_cross_doc": True, "aggregate": True,
        })
        self.assertIn("cross_module", mcp_out["boards"][0])


if __name__ == "__main__":
    unittest.main()
