"""Tests for Batch 1: Verification capability matrix & 7-class evidence correlation."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish import services  # noqa: E402
from layout_polish.agent.llm_client import ModelEndpoint  # noqa: E402
from layout_polish.agent.recommender import gate_llm_cross_module_advice, generate_focused_advice  # noqa: E402
from layout_polish.checkers.aggregator import aggregate_findings, project_datasheet_findings, project_m6_findings  # noqa: E402
from layout_polish.checkers.constraint_checks import ConstraintFinding  # noqa: E402
from layout_polish.checkers.constraint_sheet import ConstraintSheetStore  # noqa: E402
from layout_polish.checkers.cross_layer import CrossLayerTopology, LayerChangeEvent  # noqa: E402
from layout_polish.checkers.decoupling import DecouplingAuditSummary, DecouplingIssue, audit_decoupling  # noqa: E402
from layout_polish.checkers.diff_pair import DiffPairAuditResult, DiffPairCouplingMetrics, DiffPairReport  # noqa: E402
from layout_polish.checkers.evidence_correlation import (  # noqa: E402
    CORRELATION_CONFIDENCE_LEVELS, FIX_PERMISSION_NO_UPGRADE, RELATION_TYPES,
    correlate_engineering_evidence, gate_llm_cross_module_relations,
)
from layout_polish.checkers.evidence_correlation_rules import DIFF_2D_BOUNDARY_LIMITATION, SILK_NO_SCH_LIMITATION  # noqa: E402
from layout_polish.checkers.ground_plane import GroundAuditSummary, check_ground_system  # noqa: E402
from layout_polish.checkers.layer_roles import LayerRoleEntry, LayerRoleTable  # noqa: E402
from layout_polish.checkers.power_plane_models import PowerModuleReport, SplitPlaneCrossing  # noqa: E402
from layout_polish.checkers.stitching import StitchingAssessment, StitchingReport  # noqa: E402
from layout_polish.cli import main as cli_main  # noqa: E402
from layout_polish.mcp_server import TOOL_DEFINITIONS, McpServer  # noqa: E402
from layout_polish.parser.eprj3_loader import ComponentItem, PadWorld, PcbModel, SilkscreenItem, load_eprj3_project  # noqa: E402
from layout_polish.parser.esch2_loader import SchComponent, SchematicModel, SchPin  # noqa: E402
from layout_polish.selective import Finding, collect_findings  # noqa: E402
from layout_polish.server.app import BridgeBackend  # noqa: E402

SAMPLES = ROOT / "samples"


def _comp(des: str, x: float, y: float, nets: list[str], *, layer_id: int = 1, model: str = "") -> ComponentItem:
    pads = [
        PadWorld(des, des, f"{des}_p{i+1}", str(i + 1), net, layer_id, x + i * 25.0, y, 20.0, 20.0)
        for i, net in enumerate(nets)
    ]
    silk = SilkscreenItem(f"attr_{des}", des, des, 3 if layer_id == 1 else 4, x, y + 35.0, 0.0, 35.0, 6.0, True)
    attrs = {"Name": model} if model else {}
    return ComponentItem(des, des, "", layer_id, x, y, 0.0, attrs, pads, silkscreen=silk)


def _synth_pcb() -> PcbModel:
    comps = {
        "u1": _comp("U1", 500.0, 500.0, ["+3V3", "GND", "USB_DP", "USB_DM"], model="STM32F405"),
        "u2": _comp("U2", 520.0, 540.0, ["+5V", "GND", "SW", "+3V3"], model="MP1584EN"),
        "c5": _comp("C5", 620.0, 500.0, ["+3V3", "GND"], model="C0603"),
        "c6": _comp("C6", 1200.0, 1200.0, ["+1V8", "GND"], model="C0603"),
        "u9": _comp("U9", 1280.0, 1200.0, ["+1V8", "GND"], model="OPA333"),
        "j1": _comp("J1", 200.0, 200.0, ["USB_DP", "USB_DM", "GND"], model="TYPE-C-USB"),
        "r12": _comp("R12", 220.0, 210.0, ["USB_DP", "R_NET"], model="R0603"),
    }
    return PcbModel(
        pcb_path=Path("corr_synth.epcb2"), title="CorrSynth", components=comps,
        nets=["+3V3", "+5V", "+1V8", "GND", "SW", "USB_DP", "USB_DM", "R_NET"],
        active_copper_layers=[1, 15, 16, 2],
    )


class TestVerificationMatrixAndModuleLimits(unittest.TestCase):
    def test_module_line_limits_and_docs_matrix(self) -> None:
        for rel in (
            "src/layout_polish/checkers/evidence_correlation.py",
            "src/layout_polish/checkers/evidence_correlation_rules.py",
        ):
            lines = (ROOT / rel).read_text(encoding="utf-8").splitlines()
            self.assertLessEqual(len(lines), 400, f"{rel} has {len(lines)} lines (>400)")

        self.assertEqual(len(RELATION_TYPES), 7)
        self.assertEqual(CORRELATION_CONFIDENCE_LEVELS, ("CONFIRMED", "HIGH", "POTENTIAL", "UNVERIFIED"))

        reg = (ROOT / "docs/VERIFICATION-LEVELS.md").read_text(encoding="utf-8")
        self.assertIn("## 全入口工程验证能力矩阵", reg)
        self.assertIn("## 跨入口验证能力差异清单", reg)
        idx = reg.index("## 全入口工程验证能力矩阵")
        end = reg.index("## 跨入口验证能力差异清单")
        table_lines = [ln for ln in reg[idx:end].splitlines() if ln.strip().startswith("|")]
        self.assertGreaterEqual(len(table_lines), 13)
        for ln in table_lines:
            cells = [c.strip() for c in ln.strip().strip("|").split("|")]
            self.assertEqual(len(cells), 10, f"Expected 10 columns in row: {ln}")


class TestSevenRelationsAndFourConfidenceLevels(unittest.TestCase):
    def test_all_seven_types_and_m3_vs_m5_proximity_distinction(self) -> None:
        pcb = _synth_pcb()
        f_m3_u1 = Finding(
            finding_id="D|M3:U1:1:TOO_FAR:C5", module="M3", rule="TOO_FAR",
            target_ids=("U1", "C5"), title="去耦偏远", detail="C5", severity="WARN", fixable=False,
            before_state={"ic": "U1", "nearest_cap": "C5"}, evidence={"power_net": "+3V3"},
            location={"designator": "U1", "net_name": "+3V3", "x_mil": 500.0, "y_mil": 500.0},
        )
        f_m5_u1 = Finding(
            finding_id="D|M5:DOMAIN_MIXING:U1:U2", module="M5", rule="DOMAIN_MIXING",
            target_ids=("U1", "U2"), title="混排", detail="U1 vs U2", severity="WARN", fixable=False,
            before_state={"analog_item": "U1", "power_item": "U2"},
            evidence={"analog_item": "U1", "power_item": "U2", "ref_layer_id": 15},
            location={"x_mil": 510.0, "y_mil": 520.0, "ref_layer_id": 15},
        )
        # Pure spatial proximity M3 vs M5 (C6 @ 1200,1200 vs U9 @ 1280,1200 -> 80 mil, NO shared des/net)
        f_m3_c6 = Finding(
            finding_id="D|M3:C6:1:GND_VIA_TOO_FAR:C6", module="M3", rule="GND_VIA_TOO_FAR",
            target_ids=("C6",), title="地过孔远", detail="C6", severity="WARN", fixable=True,
            fix_command="gnd-vias", before_state={"designator": "C6"}, evidence={"power_net": "+1V8"},
            location={"designator": "C6", "net_name": "+1V8", "x_mil": 1200.0, "y_mil": 1200.0},
        )
        f_m5_u9 = Finding(
            finding_id="D|M5:SPLIT_CROSSING:SIG_X:l99", module="M5", rule="SPLIT_CROSSING",
            target_ids=("l99",), title="跨分割", detail="SIG_X", severity="WARN", fixable=False,
            before_state={"line_id": "l99", "net": "SIG_X"}, evidence={"net_name": "SIG_X", "ref_layer_id": 16},
            location={"net_name": "SIG_X", "x_mil": 1250.0, "y_mil": 1200.0, "ref_layer_id": 16,
                      "bbox_mil": [1240.0, 1190.0, 1260.0, 1210.0]},
        )
        role_tbl = LayerRoleTable(
            board_title="CorrSynth", stackup_status="complete", declared_copper_layers=[1, 15, 16, 2],
            layers={
                15: LayerRoleEntry(15, "GROUND_PLANE", "derived"),
                16: LayerRoleEntry(16, "UNKNOWN", "unknown"),
            },
        )
        f_m6_stitch = project_m6_findings(
            role_table=role_tbl,
            stitching_report=StitchingReport("CorrSynth", 3.0, [
                StitchingAssessment(0, "USB_DP", "v_usb", 210.0, 200.0, 1, 2, "B", "no bridge via",
                                    evidence={"shared_reference_layers": [15]}),
            ]),
            pcb=pcb, domain="D",
        )
        f_m4 = Finding(
            finding_id="D|M4:USB:USB_DP:USB_DM", module="M4", rule="SKEW_OR_COUPLING",
            target_ids=("USB_DP", "USB_DM"), title="skew", detail="skew", severity="WARN", fixable=False,
            evidence={"pos_net": "USB_DP", "neg_net": "USB_DM"},
            location={"net_name": "USB_DP", "paired_net_name": "USB_DM"},
        )
        f_m5_usb = Finding(
            finding_id="D|M5:REF_PLANE_SLOT_CROSSING:USB_DP:l10", module="M5", rule="REF_PLANE_SLOT_CROSSING",
            target_ids=("l10",), title="slot", detail="slot", severity="WARN", fixable=False,
            before_state={"line_id": "l10", "net": "USB_DP"}, evidence={"net_name": "USB_DP", "ref_layer_id": 15},
            location={"net_name": "USB_DP", "ref_layer_id": 15, "x_mil": 220.0, "y_mil": 200.0},
        )
        f_ds = project_datasheet_findings([
            ConstraintFinding("DS_OUTPUT_CAP_VALUE", "WARN", "输出电容", "C5", "加",
                              "MP1584EN-OUTCAP", "p4", designator="C5", net_name="+3V3", constraint_type="MANDATORY"),
        ], pcb=pcb, domain="D")
        f_m1 = Finding(
            finding_id="D|M1:SILK_OVERLAP:J1:R12", module="M1", rule="SILK_OVERLAP",
            target_ids=("attr_J1",), title="丝印重叠", detail="J1 与 R12", severity="WARN",
            fixable=True, fix_command="silkscreen", before_state={"designator": "J1"},
        )
        pm = PowerModuleReport(
            "U2", "MP1584EN", "DCDC", "BUCK", 1, 15, [500, 520, 540, 560], "L1", "D1",
            "SW", "+5V", "+3V3", "GND", ["C1"], ["C5"], 85.0, 90.0, None, 1.0, 2, 4.2, 2.0, 2.5, True, [], "WARN",
            via_evidence={"nearest_id": "v_pwr"},
            datasheet_measurements=[{"constraint_id": "MP1584EN-OUTCAP", "designator": "U2", "verdict": "MEASURED"}],
        )
        gnd = GroundAuditSummary({}, {}, [], [], power_modules=[pm])
        dec = DecouplingAuditSummary([
            DecouplingIssue("U1", "1", "+3V3", "C5", 7.0, "TOO_FAR", nearest_gnd_via_id="v_c5"),
            DecouplingIssue("U1", "2", "+3V3", None, 0.0, "MISSING_CAP", nearest_gnd_via_id=None),
        ], 1, 2, {"TOO_FAR": 1, "MISSING_CAP": 1}, {}, {})

        all_findings = [f_m3_u1, f_m5_u1, f_m3_c6, f_m5_u9, f_m4, f_m5_usb, f_m1, *f_m6_stitch, *f_ds]
        agg = aggregate_findings(
            all_findings, pcb=pcb, role_table=role_tbl, decouple_audit=dec, ground_audit=gnd,
        )

        # M3_VS_M5_LAYOUT_CONFLICT distinction: shared entity HIGH/CONFIRMED vs spatial-only POTENTIAL
        c_list = [c for c in agg.conflicts if c["kind"] == "M3_VS_M5_LAYOUT_CONFLICT"]
        c_u1 = next(c for c in c_list if f_m3_u1.finding_id in c["finding_ids"] and f_m5_u1.finding_id in c["finding_ids"])
        c_sp = next(c for c in c_list if f_m3_c6.finding_id in c["finding_ids"] and f_m5_u9.finding_id in c["finding_ids"])
        self.assertIn(c_u1["correlation_confidence"], ("HIGH", "CONFIRMED"))
        self.assertEqual(c_u1["relation_type"], "SAME_COMPONENT")
        self.assertEqual(c_sp["correlation_confidence"], "POTENTIAL")
        self.assertEqual(c_sp["relation_type"], "SAME_SPATIAL_REGION")

        by_type = agg.correlation_summary["by_relation_type"]
        for rtype in RELATION_TYPES:
            self.assertGreater(by_type[rtype], 0, f"Missing relation type {rtype}")
        by_conf = agg.correlation_summary["by_confidence_level"]
        for lvl in CORRELATION_CONFIDENCE_LEVELS:
            self.assertGreater(by_conf[lvl], 0, f"Missing confidence level {lvl}")
        self.assertTrue(all(r["fix_permission_impact"] == FIX_PERMISSION_NO_UPGRADE for r in agg.evidence_relations))
        self.assertFalse(any("None" in r["related_designators"] or "None" in r["via_ids"] for r in agg.evidence_relations))


class TestClosedLoopsAndLlmGate(unittest.TestCase):
    def test_closed_loop_1_diff_pair_even_when_skew_and_coupling_ok(self) -> None:
        pcb = _synth_pcb()
        role_tbl = LayerRoleTable(
            board_title="CorrSynth", stackup_status="complete", declared_copper_layers=[1, 15, 16, 2],
            layers={1: LayerRoleEntry(1, "SIGNAL", "derived"), 15: LayerRoleEntry(15, "GROUND_PLANE", "derived"),
                    16: LayerRoleEntry(16, "POWER_PLANE", "derived"), 2: LayerRoleEntry(2, "SIGNAL", "derived")},
        )
        # M4 skew and coupling are BOTH OK (so 0 M4 findings exist!)
        diff_ok = DiffPairAuditResult(pairs=[
            DiffPairReport("USB", "USB_DP", "USB_DM", 25.0, 25.01, 0.01, "OK",
                           coupling=DiffPairCouplingMetrics(coupling_status="OK")),
        ])
        topo = CrossLayerTopology("CorrSynth", [1, 15, 16, 2], "stackup", events=[
            LayerChangeEvent("USB_DP", "v_dp1", 250.0, 200.0, 1, 2, "SIGNAL", "SIGNAL", "yes", [15], [16]),
        ])
        stitch = StitchingReport("CorrSynth", 3.0, assessments=[
            StitchingAssessment(0, "USB_DP", "v_dp1", 250.0, 200.0, 1, 2, "B", "no GND via within 3.0 mm",
                                evidence={"shared_reference_layers": [15, 16]}),
        ])
        gnd = GroundAuditSummary({}, {}, [], [], split_crossings=[
            SplitPlaneCrossing("REF_PLANE_SLOT_CROSSING", "WARN", "USB_DP", "HIGH_SPEED", 1, 15,
                               260.0, 200.0, 240.0, 200.0, 280.0, 200.0, 2.0, "GND", "GND", "line_dp1", "slot"),
        ])
        agg = aggregate_findings([], pcb=pcb, role_table=role_tbl, topology=topo,
                                 stitching_report=stitch, diff_audit=diff_ok, ground_audit=gnd)
        loop_rels = [r for r in agg.evidence_relations if r["kind"] == "DIFF_PAIR_CROSS_LAYER_RETURN"]
        self.assertEqual(len(loop_rels), 1)
        rel = loop_rels[0]
        self.assertEqual(rel["confidence_level"], "CONFIRMED")
        self.assertIn("v_dp1", rel["via_ids"])
        self.assertEqual(rel["reference_layers"], [15, 16])
        self.assertIn("track:line_dp1", rel["evidence_ids"])
        self.assertIn(DIFF_2D_BOUNDARY_LIMITATION, rel["limitations"])
        self.assertEqual(len(agg.closed_loops["diff_return"]), 1)

        # Unknown layer role + verdict C -> UNVERIFIED
        role_unk = LayerRoleTable("CorrSynth", "partial", [1, 15, 16, 2],
                                  layers={15: LayerRoleEntry(15, "UNKNOWN", "unknown")})
        stitch_c = StitchingReport("CorrSynth", 3.0, assessments=[
            StitchingAssessment(0, "USB_DP", "v_dp1", 250.0, 200.0, 1, 2, "C", "cannot judge"),
        ])
        corr_u = correlate_engineering_evidence([], pcb=pcb, role_table=role_unk, topology=topo,
                                              stitching_report=stitch_c, diff_audit=diff_ok)
        self.assertEqual(corr_u.evidence_relations[0].confidence_level, "UNVERIFIED")
        self.assertTrue(corr_u.evidence_relations[0].requires_human_review)

    def test_closed_loop_2_power_domain_and_bundled_datasheet_no_permission_upgrade(self) -> None:
        store = ConstraintSheetStore.load_bundled()
        # Real board sample: M3 + M5 power domain closure on stm32f405_board
        listed = services.list_findings(SAMPLES / "stm32f405_board", constraint_sheets=store, include_cross_doc=True, aggregate=True)
        cm = listed["boards"][0]["cross_module"]
        self.assertGreater(len([r for r in cm["evidence_relations"] if r["relation_type"] == "SAME_POWER_DOMAIN"]), 0)
        self.assertFalse(any("None" in (r.get("related_designators") or ()) or "None" in (r.get("via_ids") or ()) for r in cm["evidence_relations"]))

        # Real bundled AMS1117-3.3 constraint sheet end-to-end binding with M3/M5
        pcb = PcbModel(
            pcb_path=Path("ams_test.epcb2"), title="AmsTest", active_copper_layers=[1, 2],
            components={
                "u1": _comp("U1", 500.0, 500.0, ["GND", "+3V3", "+5V"], model="AMS1117-3.3"),
                "c1": _comp("C1", 650.0, 500.0, ["+3V3", "GND"], model="10uF"),
            },
            nets=["+5V", "+3V3", "GND"],
        )
        sch = SchematicModel(Path("ams.esch2"), "Ams", components={
            "U1": SchComponent("U1", part_number="AMS1117-3.3", value="AMS1117-3.3"),
            "C1": SchComponent("C1", value="10uF"),
        })
        dec = audit_decoupling(pcb, constraint_sheets=store, component_models={"U1": "AMS1117-3.3"}, schematic_values={"U1": "AMS1117-3.3", "C1": "10uF"})
        gnd = check_ground_system(pcb, sch, constraint_sheets=store)
        coll = collect_findings(pcb, sch, constraint_sheets=store, decouple_audit=dec, ground_audit=gnd)
        agg = aggregate_findings(coll.findings, pcb=pcb, decouple_audit=dec, ground_audit=gnd, schematic=sch, constraint_sheets=store)
        ds_rels = [r for r in agg.evidence_relations if r["relation_type"] == "DATASHEET_CONSTRAINT_BINDING"]
        pwr_rels = [r for r in agg.evidence_relations if r["relation_type"] == "SAME_POWER_DOMAIN"]
        self.assertGreater(len(pwr_rels), 0)
        self.assertGreater(len(ds_rels), 0)
        self.assertTrue(any("AMS1117" in cid for r in ds_rels for cid in r.get("metadata", {}).get("constraint_ids", [])))
        self.assertTrue(all(r["fix_permission_impact"] == FIX_PERMISSION_NO_UPGRADE for r in ds_rels))
        for fd in coll.to_dict()["findings"]:
            if fd["module"] in ("M5", "DS"):
                self.assertFalse(fd["fixable"])

        # NEEDS_SIMULATION / DS_CANNOT_JUDGE only -> UNVERIFIED
        pm = PowerModuleReport("U2", "MP1584EN", "DCDC", "BUCK", 1, 15, [0, 0, 10, 10], None, None,
                               "SW", "+5V", "+3V3", "GND", [], ["C5"], 80.0, None, None, 1.0, 1, 1.0, 1.0, 1.0, True, [], "OK",
                               datasheet_measurements=[{"constraint_id": "MP-SIM", "designator": "U2", "verdict": "NEEDS_SIMULATION"}])
        f_unj = project_datasheet_findings([
            ConstraintFinding("DS_NEEDS_SIMULATION", "WARN", "sim", "sim", "sim", "MP-SIM", "p5", designator="U2", net_name="+3V3"),
        ], domain="D")
        corr = correlate_engineering_evidence(f_unj, ground_audit=GroundAuditSummary({}, {}, [], [], power_modules=[pm]))
        ds_r = [r for r in corr.evidence_relations if r.relation_type == "DATASHEET_CONSTRAINT_BINDING"]
        self.assertEqual(ds_r[0].confidence_level, "UNVERIFIED")
        self.assertTrue(ds_r[0].requires_human_review)

    def test_closed_loop_3_silkscreen_semantic_priority_and_graceful_degradation(self) -> None:
        proj = load_eprj3_project(SAMPLES / "usb_hub_board")
        pcb = proj.pcbs[0]
        coll_with_sch = collect_findings(pcb, proj.schematic)
        agg_sch = aggregate_findings(coll_with_sch.findings, pcb=pcb, schematic=proj.schematic)
        self.assertGreater(len(agg_sch.silkscreen_priorities), 0)
        # Synth connector vs passive overlap with & without schematic
        pcb_s = _synth_pcb()
        f_ov = Finding("S|M1:SILK_OVERLAP:J1:R12", "M1", "SILK_OVERLAP", ("attr_J1",), "互叠",
                       "J1 与 R12 丝印重叠", "WARN", True, fix_command="silkscreen", before_state={"designator": "J1"})
        sch = SchematicModel(Path("s.esch2"), "S", components={
            "J1": SchComponent("J1", device_title="TYPE-C-USB", pins={"1": SchPin("J1", "1", "1", "D+", net_name="USB_DP")}),
            "R12": SchComponent("R12", device_title="0603-1K", pins={"1": SchPin("R12", "1", "1", "1", net_name="USB_DP")}),
        })
        with_sch = correlate_engineering_evidence([f_ov], pcb=pcb_s, schematic=sch)
        r_with = with_sch.evidence_relations[0]
        self.assertEqual(r_with.metadata["keep_designator"], "J1")
        self.assertEqual(r_with.metadata["move_first_designator"], "R12")
        self.assertEqual(r_with.confidence_level, "HIGH")
        self.assertEqual(r_with.verification_status, "CROSS_DOCUMENT")

        no_sch = correlate_engineering_evidence([f_ov], pcb=pcb_s, schematic=None)
        r_no = no_sch.evidence_relations[0]
        self.assertEqual(r_no.confidence_level, "POTENTIAL")
        self.assertEqual(r_no.verification_status, "HEURISTIC_SEMANTIC")
        self.assertTrue(r_no.requires_human_review)
        self.assertIn(SILK_NO_SCH_LIMITATION, r_no.limitations)

    def test_llm_cross_module_gate_rejects_fabricated_and_caps_confidence(self) -> None:
        proposals = [
            {"relation_type": "SAME_COMPONENT", "finding_ids": ["F_FAKE"], "related_designators": ["U99"],
             "evidence_ids": ["comp:U99"], "confidence_level": "CONFIRMED"},
            {"relation_type": "SAME_POWER_DOMAIN", "finding_ids": ["D|M3:U1:1:TOO_FAR:C5"],
             "related_designators": ["U1", "C5"], "related_nets": ["+3V3"],
             "evidence_ids": ["comp:U1", "comp:C5"], "confidence_level": "CONFIRMED", "fix_permission": "AUTO_FIX_ALLOWED"},
            {"relation_type": "SAME_NET", "finding_ids": ["D|M3:U1:1:TOO_FAR:C5"],
             "related_nets": ["+3V3"], "confidence_level": "HIGH"},
        ]
        res = gate_llm_cross_module_relations(
            proposals, known_finding_ids=["D|M3:U1:1:TOO_FAR:C5"],
            known_designators=["U1", "C5"], known_nets=["+3V3"],
        )
        self.assertEqual(res["rejected_count"], 1)
        self.assertEqual(res["rejected_proposals"][0]["reason"], "UNGROUNDED_ENTITY")
        self.assertEqual(res["downgraded_count"], 2)
        acc = res["accepted_relations"]
        self.assertEqual(acc[0]["confidence_level"], "POTENTIAL")
        self.assertEqual(acc[0]["verification_status"], "LLM_PROPOSED_POTENTIAL")
        self.assertEqual(acc[0]["fix_permission_impact"], FIX_PERMISSION_NO_UPGRADE)
        self.assertTrue(acc[0]["requires_human_review"])
        self.assertEqual(acc[1]["confidence_level"], "UNVERIFIED")

        # Integration with recommender.py
        board = {
            "M3_decoupling_audit": {"counts_by_type": {"TOO_FAR": 1}, "samples": [
                {"issue": "TOO_FAR", "ic": "U1", "pin": "1", "net": "+3V3", "nearest_cap": "C5", "distance_mm": 6.0},
            ]},
            "cross_module": {"evidence_relations": [
                {"finding_ids": ["D|M3:U1:1:TOO_FAR:C5"], "related_designators": ["U1", "C5"],
                 "related_nets": ["+3V3"], "evidence_ids": ["comp:U1", "comp:C5"]},
            ]},
        }
        gate_rec = gate_llm_cross_module_advice(board, proposals)
        self.assertEqual(gate_rec["rejected_count"], 1)
        ep = ModelEndpoint("MockLLM", "https://example.invalid/v1", "test-model", "secret")
        llm_json = json.dumps({
            "advice": "建议核对 U1 与 C5 在 +3V3 上的去耦距离。",
            "cross_module_relations": [proposals[1]],
        }, ensure_ascii=False)
        with mock.patch("layout_polish.agent.recommender.call_chat_completion", return_value={"content": llm_json}):
            out = generate_focused_advice(board, "M3", endpoint=ep)
        self.assertIn("cross_module_gate", out)
        self.assertEqual(out["cross_module_gate"]["accepted_relations"][0]["confidence_level"], "POTENTIAL")

class TestStudioCliMcpIntegrationAndNonRegression(unittest.TestCase):
    def test_studio_geometry_cli_mcp_and_default_non_regression(self) -> None:
        self.assertEqual(len(TOOL_DEFINITIONS), 20)
        board_dir = SAMPLES / "stm32f405_board"
        base_findings = services.list_findings(board_dir)
        self.assertNotIn("cross_module", base_findings["boards"][0])

        with tempfile.TemporaryDirectory() as tmp:
            backend = BridgeBackend(report_dir=Path(tmp) / "rep", studio_workspace_dir=Path(tmp) / "ws")
            try:
                with mock.patch("layout_polish.server.app.collect_findings", wraps=collect_findings) as spy_cf:
                    geom = backend.studio_geometry(str(board_dir))
                self.assertTrue(spy_cf.call_args.kwargs.get("include_m6"))
                self.assertIn("cross_module", geom)
                self.assertIn("evidence_relations", geom["cross_module"])
                self.assertIn("closed_loops", geom["cross_module"])
                self.assertIn("silkscreen_priorities", geom["cross_module"])
            finally:
                backend.cleanup()

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["audit", str(board_dir), "--aggregate"])
        self.assertEqual(rc, 0)
        cli_rep = json.loads(buf.getvalue())
        self.assertIn("cross_module", cli_rep["boards"][0])

        mcp_rep = McpServer().dispatch_tool("audit_pcb", {"project": str(board_dir), "aggregate": True})
        self.assertIn("cross_module", mcp_rep["boards"][0])

if __name__ == "__main__":
    unittest.main()
