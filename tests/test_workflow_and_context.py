"""Targeted acceptance tests for Batch 3 (Direction 4: modular workflow & ContextPacket)."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish import approvals, selective, services  # noqa: E402
from layout_polish.agent import workflow_engine  # noqa: E402
from layout_polish.agent.context_packet import chunk_context_packets, merge_batch_summaries  # noqa: E402
from layout_polish.agent.module_registry import (  # noqa: E402
    EXECUTED,
    FAILED,
    MISSING_DEPENDENCY,
    MODULE_REGISTRY,
    MODULE_STATUSES,
    PERMISSION_READ_ONLY,
    PERMISSION_SELECTIVE_FIX,
    SKIPPED_NOT_REQUESTED,
    TIMED_OUT,
)
from layout_polish.audit_log import AuditLog, project_stream_key  # noqa: E402
from layout_polish.checkers.constraint_sheet import ConstraintSheetStore  # noqa: E402
from layout_polish.cli import main as cli_main  # noqa: E402
from layout_polish.mcp_server import TOOL_DEFINITIONS, McpServer  # noqa: E402
from layout_polish.parser.eprj3_loader import ComponentItem, PadWorld, PcbModel, SilkscreenItem, ViaItem  # noqa: E402
from layout_polish.parser.esch2_loader import SchComponent, SchematicModel, SchPin  # noqa: E402
from layout_polish.selective import Finding, FindingCollection  # noqa: E402
from layout_polish.server.app import BridgeBackend  # noqa: E402

BOARD_STM = ROOT / "samples" / "stm32f405_board"


def _copy_sample(tmp: str, name: str = "board") -> Path:
    dst = Path(tmp) / name
    shutil.copytree(BOARD_STM, dst)
    return dst


def _build_dense_board() -> tuple[PcbModel, SchematicModel, FindingCollection, list[dict]]:
    """Build a 205-component, 240-net high-density board with cross-module findings/relations."""
    mcu_nets = ["+3V3", "GND", "USB_DP", "USB_DM", "PA11_USB", "PA12_USB", "VDDA", "SWCLK"]
    mcu_nets.extend(f"GPIO_{i}" for i in range(1, 31))
    u1_pads = [
        PadWorld("U1", "U1", f"U1_p{i+1}", str(i + 1), net, 1, 100.0 + i * 10.0, 100.0, 12.0, 12.0)
        for i, net in enumerate(mcu_nets)
    ]
    comps: dict[str, ComponentItem] = {
        "u1": ComponentItem(
            "U1", "U1", "LQFP-64", 1, 100.0, 100.0, 0.0,
            {"Name": "STM32F405", "Manufacturer Part": "STM32F405RGT6"},
            u1_pads, silkscreen=SilkscreenItem("s_u1", "U1", "U1", 3, 100.0, 120.0, 0.0, 30.0, 5.0, True),
        ),
    }
    nets = list(mcu_nets)
    for i in range(1, 205):
        des = f"R{i}" if i % 3 else f"C{i}"
        net_a = "+3V3" if i <= 25 else f"SIG_NET_{i:03d}"
        net_b = "GND" if i % 2 else f"AUX_NET_{i:03d}"
        nets.extend([net_a, net_b])
        pads = [
            PadWorld(des, des, f"{des}_1", "1", net_a, 1, 200.0 + (i % 20) * 30.0, 200.0 + (i // 20) * 30.0, 15.0, 15.0),
            PadWorld(des, des, f"{des}_2", "2", net_b, 1, 215.0 + (i % 20) * 30.0, 200.0 + (i // 20) * 30.0, 15.0, 15.0),
        ]
        comps[des.lower()] = ComponentItem(
            des, des, "0603", 1, 200.0 + i, 200.0, 0.0, {"Name": "0603"}, pads,
            silkscreen=SilkscreenItem(f"s_{des}", des, des, 3, 200.0 + i, 215.0, 0.0, 30.0, 5.0, True),
        )
    vias = [ViaItem(f"via_{i}", "GND", 120.0 + i * 20.0, 120.0, 12.0, 24.0) for i in range(1, 16)]
    pcb = PcbModel(
        pcb_path=Path("dense_200.epcb2"), title="Dense200", components=comps,
        vias=vias, nets=list(dict.fromkeys(nets)), active_copper_layers=[1, 15, 16, 2],
    )
    sch = SchematicModel(
        sch_path=Path("dense.esch2"),
        title="DenseSch",
        components={
            "U1": SchComponent(
                designator="U1", value="STM32F405", part_number="STM32F405RGT6",
                device_title="STM32F405", symbol_title="STM32F405",
                pins={str(i + 1): SchPin("U1", f"u1p_{i+1}", str(i + 1), net, net_name=net) for i, net in enumerate(mcu_nets)},
            ),
            "C3": SchComponent(designator="C3", value="100nF", part_number="100nF", device_title="100nF", symbol_title="C"),
        },
    )
    findings, relations = [], []
    for i in range(1, 65):
        mod = ("M3", "M5", "M1", "DS", "M4")[i % 5]
        des = "U1" if i <= 25 else f"{'R' if i % 3 else 'C'}{i}"
        net = ("+3V3", "GND", "USB_DP", f"SIG_NET_{i:03d}")[i % 4]
        fid = f"Dense200|{mod}:RULE_{i}:{des}"
        findings.append(Finding(
            finding_id=fid, module=mod, rule=f"RULE_{i}", target_ids=(des, net),
            title=f"{mod} 问题 {i} ({des})",
            detail=f"{des} 在网络 {net} 上存在拓扑/约束偏差，需要结合去耦与回流协同整改。",
            severity="WARN", fixable=False, pcb_title="Dense200",
            evidence={"source": "rules", "designator": des, "net_name": net},
            location={"pcb_title": "Dense200", "designator": des, "net_name": net},
        ))
        if i <= 15:
            relations.append({
                "relation_id": f"REL_{i:03d}", "relation_type": "POWER_DECOUPLING", "confidence": "HIGH",
                "primary_finding_id": fid, "finding_ids": [fid], "modules": [mod, "M5"],
                "related_designators": [des, "U1"], "related_nets": [net, "GND"],
                "via_ids": [f"via_{i}"], "evidence_ids": [fid], "fix_permission": "READ_ONLY",
                "detail": f"{des} 耦合网络 {net} 与 via_{i} 共同构成回路约束。",
            })
    return pcb, sch, FindingCollection(findings=findings, pcb_title="Dense200", pcb_path="dense_200.epcb2", fingerprint="fp_dense"), relations


class TestModuleRegistryAndScheduling(unittest.TestCase):
    def test_line_limits_registry_and_mcp_tool_count(self) -> None:
        for rel in (
            "src/layout_polish/agent/module_registry.py",
            "src/layout_polish/agent/context_packet.py",
            "src/layout_polish/agent/workflow_engine.py",
            "tests/test_workflow_and_context.py",
        ):
            line_cnt = len((ROOT / rel).read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(line_cnt, 400, f"{rel} has {line_cnt} lines (>400)")

        self.assertEqual(set(MODULE_REGISTRY), {"M1", "M2", "M3", "M4", "M5", "M6", "SCH", "BOM", "DS", "CORR"})
        self.assertEqual(MODULE_STATUSES, (EXECUTED, SKIPPED_NOT_REQUESTED, MISSING_DEPENDENCY, FAILED, TIMED_OUT))
        for mid in ("M4", "M6", "SCH", "BOM", "DS", "CORR"):
            self.assertEqual(MODULE_REGISTRY[mid].permission, PERMISSION_READ_ONLY)
        for mid in ("M1", "M2", "M3", "M5"):
            self.assertEqual(MODULE_REGISTRY[mid].permission, PERMISSION_SELECTIVE_FIX)
        self.assertEqual(len(TOOL_DEFINITIONS), 21)

    def test_on_demand_modules_spy_zero_calls_and_statuses(self) -> None:
        with mock.patch("layout_polish.services.check_right_angles", wraps=services.check_right_angles) as s_m2, \
             mock.patch("layout_polish.services.audit_decoupling", wraps=services.audit_decoupling) as s_m3, \
             mock.patch("layout_polish.services.audit_diff_pairs", wraps=services.audit_diff_pairs) as s_m4, \
             mock.patch("layout_polish.services.check_ground_system", wraps=services.check_ground_system) as s_m5:
            rep = services.build_audit_report(BOARD_STM, modules=["M1"])
        self.assertEqual((s_m2.call_count, s_m3.call_count, s_m4.call_count, s_m5.call_count), (0, 0, 0, 0))
        st = rep["boards"][0]["module_statuses"]
        self.assertEqual(st["M1"]["status"], EXECUTED)
        for mod in ("M2", "M3", "M4", "M5", "M6", "SCH", "BOM", "DS", "CORR"):
            self.assertEqual(st[mod]["status"], SKIPPED_NOT_REQUESTED)

        with mock.patch("layout_polish.selective.check_right_angles", wraps=selective.check_right_angles) as f_m2, \
             mock.patch("layout_polish.selective.audit_diff_pairs", wraps=selective.audit_diff_pairs) as f_m4:
            fin = services.list_findings(BOARD_STM, modules=["M3", "M5", "CORR"])
        self.assertEqual((f_m2.call_count, f_m4.call_count), (0, 0))
        fst = fin["boards"][0]["module_statuses"]
        self.assertEqual((fst["M3"]["status"], fst["M5"]["status"], fst["CORR"]["status"]), (EXECUTED, EXECUTED, EXECUTED))
        self.assertEqual(fst["CORR"]["finding_count"], len(fin["boards"][0]["cross_module"]["evidence_relations"]))
        for mod in ("M1", "M2", "M4"):
            self.assertEqual(fst[mod]["status"], SKIPPED_NOT_REQUESTED)
        self.assertFalse({"M1", "M2", "M4"} & {f["module"] for f in fin["boards"][0]["findings"]})

    def test_missing_dependency_failed_timeout_and_legacy_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pcb_only = Path(tmp) / "PCB1.epcb2"
            shutil.copy2(BOARD_STM / "pcb" / "PCB1.epcb2", pcb_only)
            res = services.list_findings(pcb_only, modules=["SCH"])
            self.assertEqual(res["boards"][0]["module_statuses"]["SCH"]["status"], MISSING_DEPENDENCY)

        with mock.patch("layout_polish.selective.check_right_angles", side_effect=RuntimeError("m2_boom")):
            fail_res = services.list_findings(BOARD_STM, modules=["M1", "M2"])
        self.assertEqual(fail_res["boards"][0]["module_statuses"]["M1"]["status"], EXECUTED)
        self.assertEqual(fail_res["boards"][0]["module_statuses"]["M2"]["status"], FAILED)
        self.assertIn("m2_boom", fail_res["boards"][0]["module_statuses"]["M2"]["error"])

        with mock.patch("layout_polish.selective.check_right_angles", side_effect=TimeoutError("m2_to")):
            to_res = services.list_findings(BOARD_STM, modules=["M2"])
        self.assertEqual(to_res["boards"][0]["module_statuses"]["M2"]["status"], TIMED_OUT)

        legacy_rep = services.build_audit_report(BOARD_STM)
        legacy_fin = services.list_findings(BOARD_STM)
        self.assertNotIn("module_statuses", legacy_rep)
        self.assertNotIn("module_statuses", legacy_rep["boards"][0])
        self.assertNotIn("module_statuses", legacy_fin["boards"][0])

    def test_modules_param_via_cli_mcp_and_bridge(self) -> None:
        buf = StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["findings", str(BOARD_STM), "--modules", "M1"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(buf.getvalue())["module_statuses"]["M1"]["status"], EXECUTED)

        srv = McpServer()
        mcp_out = srv.dispatch_tool("audit_pcb", {"project": str(BOARD_STM), "modules": ["M1"]})
        self.assertEqual(mcp_out["module_statuses"]["M1"]["status"], EXECUTED)
        self.assertEqual(mcp_out["module_statuses"]["M2"]["status"], SKIPPED_NOT_REQUESTED)

        with tempfile.TemporaryDirectory() as tmp:
            backend = BridgeBackend(samples_dirs=[BOARD_STM], audit_dir=Path(tmp) / "audit", live_snapshot_dir=Path(tmp) / "live")
            br = backend.run({"command": "findings", "project": str(BOARD_STM), "options": {"modules": ["M1"]}})
            self.assertEqual(br["result"]["module_statuses"]["M1"]["status"], EXECUTED)
            self.assertEqual(br["result"]["module_statuses"]["M3"]["status"], SKIPPED_NOT_REQUESTED)


class TestStagedWorkflowEngine(unittest.TestCase):
    def test_stage6_pause_tamper_abort_and_resume_skips_1_to_5(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {"LAYOUT_POLISH_AUDIT_DIR": str(Path(tmp) / "audit_logs")},
        ):
            proj_tamper = _copy_sample(tmp, "proj_tamper")
            proj_ok = _copy_sample(tmp, "proj_ok")
            cp_dir = Path(tmp) / "checkpoints"
            log = AuditLog(Path(tmp) / "audit_logs")
            pcb_ok = proj_ok / "pcb" / "PCB1.epcb2"
            before_bytes = pcb_ok.read_bytes()

            with mock.patch("layout_polish.selective.audit_diff_pairs", wraps=selective.audit_diff_pairs) as spy_m4, \
                 mock.patch("layout_polish.selective.check_ground_system", wraps=selective.check_ground_system) as spy_m5:
                s6_tamper = services.run_staged_workflow(
                    proj_tamper, modules=["M1", "M2", "M3"], allow_unvalidated_write=True, validate=False,
                    checkpoint_dir=cp_dir, audit_log=log,
                )
                s6_ok = services.run_staged_workflow(
                    proj_ok, modules=["M1", "M2", "M3"], allow_unvalidated_write=True, validate=False,
                    checkpoint_dir=cp_dir, audit_log=log,
                )
            self.assertEqual((spy_m4.call_count, spy_m5.call_count), (0, 0))
            self.assertEqual((s6_ok["status"], s6_ok["current_stage"]), ("AWAITING_CONFIRMATION", 6))
            self.assertTrue(s6_ok["execution_token"] and Path(s6_ok["checkpoint_path"]).is_file())
            self.assertEqual(pcb_ok.read_bytes(), before_bytes)

            pcb_t = proj_tamper / "pcb" / "PCB1.epcb2"
            tampered_bytes = pcb_t.read_bytes() + b"\n"
            pcb_t.write_bytes(tampered_bytes)
            aborted = services.resume_staged_workflow(
                s6_tamper["workflow_id"], selected_finding_ids=[s6_tamper["candidate_fixable_ids"][0]],
                execution_token=s6_tamper["execution_token"], confirm=True, checkpoint_dir=cp_dir, audit_log=log,
            )
            self.assertFalse(aborted["ok"])
            self.assertEqual((aborted["status"], aborted["error_code"]), ("ABORTED_FINGERPRINT_CHANGED", "ABORTED_FINGERPRINT_CHANGED"))
            self.assertEqual(pcb_t.read_bytes(), tampered_bytes)

            chosen_fid = next(fid for fid in s6_ok["candidate_fixable_ids"] if "|M1:" in fid)
            with mock.patch.object(workflow_engine, "_stage1_parse_and_lock", wraps=workflow_engine._stage1_parse_and_lock) as p1, \
                 mock.patch.object(workflow_engine, "_stage2_select_modules", wraps=workflow_engine._stage2_select_modules) as p2, \
                 mock.patch.object(workflow_engine, "_stage3_analyze_modules", wraps=workflow_engine._stage3_analyze_modules) as p3, \
                 mock.patch.object(workflow_engine, "_stage4_correlate", wraps=workflow_engine._stage4_correlate) as p4, \
                 mock.patch.object(workflow_engine, "_stage5_synthesize_and_packet", wraps=workflow_engine._stage5_synthesize_and_packet) as p5:
                done = services.resume_staged_workflow(
                    s6_ok["workflow_id"], selected_finding_ids=[chosen_fid],
                    execution_token=s6_ok["execution_token"], confirm=True, checkpoint_dir=cp_dir, audit_log=log,
                )
            self.assertTrue(all(p.call_count == 0 for p in (p1, p2, p3, p4, p5)))
            self.assertTrue(done["ok"])
            self.assertEqual((done["resumed_from_stage"], done["skipped_stages"], done["executed_stages"]), (7, [1, 2, 3, 4, 5], [7, 8, 9]))
            self.assertIn(done["status"], ("COMPLETED", "COMPLETED_UNVERIFIED"))
            self.assertTrue(done["stage8_verification"]["unselected_intact"])
            self.assertIn(chosen_fid, done["stage8_verification"]["verified_resolved_ids"])
            self.assertTrue(done["audit"]["recorded"] and log.verify_chain(project_stream_key([pcb_ok]))["ok"])

    def test_readonly_skip_and_cli_mcp_bridge_staged_workflow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {
                "LAYOUT_POLISH_AUDIT_DIR": str(Path(tmp) / "audit"),
                "LAYOUT_POLISH_APPROVAL_DIR": str(Path(tmp) / "approvals"),
                "LAYOUT_POLISH_LEASE_DIR": str(Path(tmp) / "leases"),
            },
        ):
            proj_cli = _copy_sample(tmp, "proj_cli")
            proj_mcp = _copy_sample(tmp, "proj_mcp")
            proj_br = _copy_sample(tmp, "proj_br")
            cp_dir, log = Path(tmp) / "cps", AuditLog(Path(tmp) / "audit")

            ro = services.run_staged_workflow(proj_cli, read_only=True, modules=["M1"], checkpoint_dir=cp_dir, audit_log=log)
            self.assertTrue(ro["ok"])
            self.assertEqual((ro["status"], ro["executed_stages"]), ("COMPLETED_READ_ONLY", [1, 2, 3, 4, 5, 6, 9]))

            out_run, out_res = StringIO(), StringIO()
            with redirect_stdout(out_run):
                self.assertEqual(cli_main([
                    "workflow", str(proj_cli), "--modules", "M1", "--allow-unvalidated-write",
                    "--no-validate", "--checkpoint-dir", str(cp_dir),
                ]), 0)
            p_cli = json.loads(out_run.getvalue())
            self.assertEqual(p_cli["status"], "AWAITING_CONFIRMATION")
            with redirect_stdout(out_res):
                self.assertEqual(cli_main([
                    "workflow", "--resume", p_cli["workflow_id"], "--confirm",
                    "--execution-token", p_cli["execution_token"],
                    "--finding-ids", p_cli["candidate_fixable_ids"][0], "--checkpoint-dir", str(cp_dir),
                ]), 0)
            self.assertEqual(json.loads(out_res.getvalue())["executed_stages"], [7, 8, 9])

            srv = McpServer()
            mcp_s6 = srv.dispatch_tool("run_workflow_pipeline", {
                "project": str(proj_mcp), "staged": True, "modules": ["M1"],
                "allow_unvalidated_write": True, "validate": False, "checkpoint_dir": str(cp_dir),
            })
            self.assertEqual(mcp_s6["status"], "AWAITING_CONFIRMATION")
            mcp_op = mcp_s6["operation_id"]
            approvals.approve_operation(mcp_op, approver="test")
            mcp_s9 = srv.dispatch_tool("execute_approved_operation", {"operation_id": mcp_op})
            self.assertTrue(mcp_s9["ok"] and mcp_s9["skipped_stages"] == [1, 2, 3, 4, 5])

            backend = BridgeBackend(samples_dirs=[proj_br], audit_dir=Path(tmp) / "audit", live_snapshot_dir=Path(tmp) / "live")
            br_s6 = backend.workflow_staged({
                "project": str(proj_br), "modules": ["M1"], "allow_unvalidated_write": True,
                "validate": False, "checkpoint_dir": str(cp_dir),
            })
            self.assertEqual(br_s6["status"], "AWAITING_CONFIRMATION")
            br_s9 = backend.workflow_resume({
                "workflow_id": br_s6["workflow_id"], "confirm": True,
                "execution_token": br_s6["execution_token"],
                "selected_finding_ids": [br_s6["candidate_fixable_ids"][0]], "checkpoint_dir": str(cp_dir),
            })
            self.assertTrue(br_s9["ok"])


class TestContextPacketAndDenseChunking(unittest.TestCase):
    def test_dense_board_chunking_traceability_and_hallucination_merge(self) -> None:
        pcb, sch, coll, rels = _build_dense_board()
        chunks = chunk_context_packets(
            pcb, finding_collection=coll, cross_module={"relations": rels},
            schematic=sch, constraint_sheets=ConstraintSheetStore.load_bundled(),
            task_focus="ALL", max_chars=4000,
        )
        self.assertGreaterEqual(len(chunks), 2)
        union_fids, union_rids, union_eids = set(), set(), set()
        for ch in chunks:
            self.assertLessEqual(ch.char_count, 4000)
            self.assertEqual(ch.char_count, len(ch.to_json()))
            self.assertLessEqual(len(ch.to_json()), 4000)
            self.assertGreater(ch.truncated_counts["components_dropped"], 0)
            self.assertGreater(ch.truncated_counts["nets_dropped"], 0)
            tr = ch.traceability
            union_fids.update(tr["finding_ids"]); union_rids.update(tr["relation_ids"]); union_eids.update(tr["evidence_ids"])
            for f in ch.findings:
                self.assertIn(f["finding_id"], tr["finding_ids"])
        self.assertEqual(union_fids, {f.finding_id for f in coll.findings})
        self.assertEqual(union_rids, {r["relation_id"] for r in rels})
        self.assertTrue({ev for r in rels for ev in r["evidence_ids"]}.issubset(union_eids))
        self.assertTrue(any(e.startswith("comp:") for e in union_eids) and any(e.startswith("via:") for e in union_eids))
        self.assertTrue({"+3V3", "GND", "USB_DP"} & {n for ch in chunks for n in ch.nets})

        valid_fid = rels[0]["primary_finding_id"]
        merged = merge_batch_summaries(
            [
                {
                    "summary": "建议优先缩短 U1 与 C3 的 +3V3 去耦回路并补充 via_1。",
                    "cross_module_relations": [{
                        "finding_ids": [valid_fid], "related_designators": ["U1", "C3"],
                        "related_nets": ["+3V3", "GND"], "via_ids": ["via_1"],
                        "evidence_ids": [valid_fid], "confidence": "CONFIRMED", "fix_permission": "AUTO_FIX",
                    }],
                },
                {
                    "summary": "请检查 U999 芯片虚焊与供电。",
                    "cross_module_relations": [{
                        "finding_ids": ["FAKE:FID:999"], "related_designators": ["U999"],
                        "related_nets": ["+3V3"], "via_ids": ["via_999"], "confidence": "CONFIRMED",
                    }],
                },
            ],
            chunks, pcb=pcb, deterministic_relations=rels,
        )
        self.assertFalse(merged["grounding_verified"])
        self.assertEqual((merged["accepted_batch_count"], merged["rejected_count"]), (1, 1))
        self.assertIn("U999", merged["rejected_summaries"][0]["invented_designators"])
        self.assertEqual(len(merged["rejected_relation_proposals"]), 1)
        self.assertGreaterEqual(merged["downgraded_relation_count"], 1)
        self.assertTrue(all(r["fix_permission_impact"] == "READ_ONLY_NO_UPGRADE" for r in merged["accepted_llm_relations"]))
        self.assertTrue(all(r["confidence_level"] in ("POTENTIAL", "UNVERIFIED") for r in merged["accepted_llm_relations"]))
        self.assertEqual(set(merged["traceability"]["finding_ids"]), union_fids)
        self.assertEqual(set(merged["traceability"]["relation_ids"]), union_rids)

        adv = services.run_advise(BOARD_STM, focus="M3", context_packet=True, max_chars=4000)
        self.assertTrue(adv["ok"] and "context_packet" in adv and adv["context_batch_count"] >= 1)
        self.assertTrue(all(len(json.dumps(b, ensure_ascii=False, separators=(",", ":"))) <= 4000 for b in adv["context_batches"]))


if __name__ == "__main__":
    unittest.main()
