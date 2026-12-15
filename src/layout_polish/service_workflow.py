"""Workflow planning and end-to-end pipeline orchestration.

Extracted from services.py; public callers keep importing layout_polish.services.
"""
from __future__ import annotations

import copy
import html
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from layout_polish.agent.context_packet import (
    EngineeringContextPacket,
    build_engineering_context_packet,
    chunk_context_packets,
    merge_batch_summaries,
)
from layout_polish.agent.intent import (
    COMMAND_SPECS,
    WORKFLOW_PRESETS,
    WorkflowPlan,
    WorkflowStep,
    plan_workflow_by_rules,
)
from layout_polish.agent.llm_client import RECOMMENDED_VENDOR, resolve_endpoint
from layout_polish.agent.module_registry import (
    EXECUTED,
    FAILED,
    MISSING_DEPENDENCY,
    SKIPPED_NOT_REQUESTED,
    TIMED_OUT,
    aggregate_board_module_statuses,
    make_status_entry,
    normalize_requested_modules,
    resolve_requested_modules,
)
from layout_polish.agent.recommender import build_board_recommendations, generate_focused_advice
from layout_polish.bridge.drc_gate import capture_drc_snapshot, compare_drc_snapshots
from layout_polish.bridge.lceda_cli import LcedaCli, compatibility_matrix
from layout_polish.checkers.aggregator import (
    aggregate_findings,
    project_bom_findings,
    project_m6_findings,
    project_schematic_findings,
)
from layout_polish.checkers.bom_gate import audit_bom_gate
from layout_polish.checkers.constraint_checks import build_constraint_resolution_context
from layout_polish.checkers.constraint_sheet import ConstraintSheetStore
from layout_polish.checkers.cross_layer import build_cross_layer_topology
from layout_polish.checkers.decoupling import audit_decoupling
from layout_polish.checkers.diff_pair import DiffPairAuditResult, audit_diff_pairs
from layout_polish.checkers.ground_plane import check_ground_system
from layout_polish.checkers.multilayer_config import (
    MultilayerConfig,
    load_multilayer_config,
    resolve_multilayer_context,
)
from layout_polish.checkers.right_angle import check_right_angles
from layout_polish.checkers.role_overrides import RoleOverrideFile, load_role_overrides
from layout_polish.checkers.schematic import audit_schematic
from layout_polish.checkers.smt_cost import analyze_project_smt_cost
from layout_polish.service_contracts import AuditExitVerdict
from layout_polish.checkers.stitching import assess_layer_change_stitching
from layout_polish.checkers.tapeout import audit_tapeout
from layout_polish.finding_contract import alert_counts
from layout_polish.optimizers.chamfer import chamfer_pcb
from layout_polish.optimizers.gnd_vias import place_gnd_vias
from layout_polish.optimizers.pin_labels import generate_pin_labels
from layout_polish.optimizers.silkscreen import audit_silkscreen, optimize_silkscreen
from layout_polish.audit_log import AuditLog, AuditLogError, file_sha256, project_stream_key, token_hash
from layout_polish.egress import (
    authorize_egress,
    authorized_endpoint,
    manifest_for_endpoint,
)
from layout_polish.execution_state import (
    ExecutionState,
    build_project_state_snapshot,
    consume_token_nonce,
    is_token_nonce_consumed,
    normalize_execution_state,
    reconcile_disk_state,
)
from layout_polish.execution_token import canonical_hash, fingerprint_paths, issue_token, ops_hash, verify_token
from layout_polish.onsite.identify import pair_schematic
from layout_polish.parser.epcb2_writer import Epcb2ValidationError, restore_snapshot
from layout_polish.parser.eprj3_loader import (
    Eprj3Project,
    PcbModel,
    invalidate_parse_cache,
    load_eprj3_project,
    load_pcb_file,
)
from layout_polish.parser.esch2_loader import SchematicModel
from layout_polish.report.assembly_drawing import generate_assembly_drawing
from layout_polish.report.html_report import BoardAuditSnapshot, generate_html_report
from layout_polish.verification import attach_scope, verification_scope
from layout_polish.write_lease import (
    LeaseBusy, LeaseExpiredUnknown, acquire_lease, claim_request,
)
from layout_polish.selective import (
    Finding,
    FindingCollection,
    Selection,
    allowlist_for_command,
    board_domain,
    collect_findings,
    finalize_finding_ids,
    findings_for_designator,
    precheck_selection,
    select_all_fixable,
    validate_selection,
)

from layout_polish.service_audit import (
    _audit_boards_before,
    _audit_begin,
    _board_audit_summary,
    _audit_finish,
    _audit_preview,
)
from layout_polish.write_transaction import (
    _acquire_write_lease,
    _attach_state_snapshot,
    _check_expected_fingerprint,
    _lease_key,
    _lease_release,
    _open_outline_refusal,
    _selective_transaction_finish,
    _transaction_begin,
    _transaction_rollback,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


from layout_polish.services import (
    _attach_execution_token,
    _token_gate,
    build_audit_report,
    resolve_pcbs,
)
from layout_polish.service_report import (
    _select_pcbs_for_report,
    _slugify_board_name,
    run_advise,
    run_report,
)
from layout_polish.service_tools import (
    discover_projects,
    run_doctor,
    run_validate,
)
from layout_polish.service_writes import (
    run_chamfer,
    run_gnd_vias,
    run_pin_labels,
    run_silkscreen,
)

def _normalize_workflow_steps(
    *,
    plan: WorkflowPlan | None,
    instruction: str | None,
    steps: list[str | dict[str, Any] | WorkflowStep] | None,
) -> tuple[list[WorkflowStep], WorkflowPlan | None]:
    if plan is not None:
        return list(plan.steps), plan
    if steps is not None:
        out: list[WorkflowStep] = []
        has_write = False
        for item in steps:
            if isinstance(item, WorkflowStep):
                step = item
            elif isinstance(item, str):
                cmd = item.strip().lower()
                if cmd not in COMMAND_SPECS:
                    raise ValueError(f"未知工作流步骤：{item}")
                step = WorkflowStep(command=cmd, compare_with_initial=(cmd == "report" and has_write))
            elif isinstance(item, dict):
                cmd = str(item.get("command") or "").strip().lower()
                if cmd not in COMMAND_SPECS:
                    raise ValueError(f"未知工作流步骤：{cmd}")
                step = WorkflowStep(
                    command=cmd,
                    options=dict(item.get("options") or {}),
                    dry_run=item.get("dry_run"),
                    label=str(item.get("label") or ""),
                    compare_with_initial=bool(item.get("compare_with_initial", cmd == "report" and has_write)),
                )
            else:
                raise ValueError(f"无效的工作流步骤定义：{item!r}")
            if COMMAND_SPECS.get(step.command, {}).get("writes"):
                has_write = True
            out.append(step)
        return out, None
    if instruction is not None and instruction.strip():
        planned = plan_workflow_by_rules(instruction)
        return list(planned.steps), planned
    default_steps = [
        WorkflowStep(command=cmd, compare_with_initial=(cmd == "report"))
        for cmd in WORKFLOW_PRESETS["full_polish"]
    ]
    return default_steps, None


def _snapshot_target_for_compare(target_path: Path, snap_root: Path) -> Path:
    """Copy `.eprj3` directory or single `.epcb2` file as a read-only pre-pipeline baseline."""
    if target_path.is_dir():
        dst = snap_root / target_path.name
        shutil.copytree(target_path, dst)
        return dst
    if target_path.suffix.lower() == ".eprj3" and target_path.is_file():
        dst_dir = snap_root / target_path.parent.name
        shutil.copytree(target_path.parent, dst_dir)
        return dst_dir / target_path.name
    dst_file = snap_root / target_path.name
    shutil.copy2(target_path, dst_file)
    return dst_file


def run_workflow_pipeline(
    target: str | Path,
    *,
    plan: WorkflowPlan | None = None,
    instruction: str | None = None,
    steps: list[str | dict[str, Any] | WorkflowStep] | None = None,
    dry_run: bool = True,
    vendor: str = "rules",
    report_out: str | Path | None = None,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
    all_boards: bool | None = None,
    lceda_bin: str | None = None,
    validate: bool = True,
    stop_on_error: bool = True,
    timeout: int = 35,
    backup_dir: str | Path | None = None,
    allow_cloud_egress: bool = False,
    egress_confirmation_ids: Any = None,
    **audit_opts: Any,
) -> dict[str, Any]:
    """Execute a multi-step LayoutPolish workflow sequentially with automatic before/after snapshot capture."""
    resolved_steps, planned_obj = _normalize_workflow_steps(plan=plan, instruction=instruction, steps=steps)
    if not resolved_steps:
        raise ValueError("未能规划出可执行的工作流步骤")

    target_path = Path(target)
    t_total = time.perf_counter()
    notices: list[str] = []
    if planned_obj is not None and planned_obj.errors:
        notices.extend(planned_obj.errors)
    _tok = audit_opts.pop("execution_token", None)
    _req = bool(audit_opts.pop("require_execution_token", False))
    audit_opts.pop("confirm", None)
    _expected_fp = audit_opts.pop("expected_fingerprint", None)
    _wf_request_id = audit_opts.pop("request_id", None)
    _egress_kw = {
        "allow_cloud_egress": bool(audit_opts.pop("allow_cloud_egress", allow_cloud_egress)),
        "egress_confirmation_ids": audit_opts.pop(
            "egress_confirmation_ids", egress_confirmation_ids),
        "audit_log": audit_opts.get("audit_log"),
        "egress_entrypoint": str(audit_opts.get("audit_entrypoint") or "workflow"),
    }

    has_any_write_step = False
    has_real_write_before_report = False
    seen_real_write = False
    for step in resolved_steps:
        step_writes = bool(COMMAND_SPECS.get(step.command, {}).get("writes"))
        if step_writes:
            has_any_write_step = True
        step_dry = dry_run if step.dry_run is None else bool(step.dry_run)
        if step_writes and not step_dry:
            seen_real_write = True
        if step.command == "report" and seen_real_write and "compare_after" not in step.options:
            has_real_write_before_report = True

    _wf_binding: dict[str, Any] | None = None
    if has_any_write_step or seen_real_write or _tok:
        _, _wf_pcbs = resolve_pcbs(target_path)
        if _wf_pcbs and (pcb_index is not None or (pcb_title is not None and pcb_title.strip())):
            _wf_pcbs = [
                p for _idx, p in _select_pcbs_for_report(
                    _wf_pcbs, pcb_index=pcb_index, pcb_title=pcb_title
                )
            ]
        _wf_bind_opts = {
            "steps": [
                {
                    "command": s.command,
                    "options": dict(s.options),
                    "compare_with_initial": bool(s.compare_with_initial),
                }
                for s in resolved_steps
            ],
            "vendor": vendor,
            "pcb_index": pcb_index,
            "pcb_title": pcb_title,
            "all_boards": all_boards,
            "extra_opts": {
                k: v for k, v in audit_opts.items()
                if k not in (
                    "audit_log", "audit_entrypoint", "audit_authorization",
                    "allow_cloud_egress", "egress_confirmation_ids",
                    "allow_unvalidated_write", "drc_cli", "validate",
                    "dry_run", "execution_token", "require_execution_token",
                    "report_out", "confirm",
                )
            },
        }
        _wf_binding, _wf_refusal = _token_gate(
            "workflow",
            _wf_pcbs,
            _wf_bind_opts,
            dry_run=not seen_real_write,
            execution_token=_tok,
            require_execution_token=_req,
            expected_fingerprint=_expected_fp,
        )
        if _wf_refusal is not None:
            return {
                "project": str(target_path),
                "dry_run": dry_run,
                "planned_steps": [s.command for s in resolved_steps],
                "completed_steps": 0,
                "total_steps": len(resolved_steps),
                "elapsed_ms": round((time.perf_counter() - t_total) * 1000),
                "notices": notices,
                "plan": planned_obj.to_dict() if planned_obj is not None else None,
                "steps": [],
                **_wf_refusal,
            }
        if seen_real_write:
            fp_ref = _check_expected_fingerprint(_wf_pcbs, _expected_fp, dry_run=False)
            if fp_ref is not None:
                return {
                    "project": str(target_path),
                    "dry_run": dry_run,
                    "planned_steps": [s.command for s in resolved_steps],
                    "completed_steps": 0,
                    "total_steps": len(resolved_steps),
                    "elapsed_ms": round((time.perf_counter() - t_total) * 1000),
                    "notices": notices,
                    "plan": planned_obj.to_dict() if planned_obj is not None else None,
                    "steps": [],
                    **fp_ref,
                }
            if _tok:
                ok_nonce, code_nonce = consume_token_nonce(
                    _tok, command="workflow",
                    entrypoint=str(audit_opts.get("audit_entrypoint") or "workflow"),
                )
                if not ok_nonce:
                    return {
                        "project": str(target_path),
                        "dry_run": dry_run,
                        "planned_steps": [s.command for s in resolved_steps],
                        "completed_steps": 0,
                        "total_steps": len(resolved_steps),
                        "elapsed_ms": round((time.perf_counter() - t_total) * 1000),
                        "notices": notices,
                        "plan": planned_obj.to_dict() if planned_obj is not None else None,
                        "steps": [],
                        "ok": False,
                        "error_code": code_nonce,
                        "error": "未改盘：执行令牌已使用过（重放拒绝），请重新预演确认。",
                    }

    snap_ctx: tempfile.TemporaryDirectory[str] | None = None
    baseline_target: Path | None = None
    step_records: list[dict[str, Any]] = []
    all_ok = True

    try:
        if has_real_write_before_report and target_path.exists():
            snap_ctx = tempfile.TemporaryDirectory(prefix="layout_polish_pipeline_")
            baseline_target = _snapshot_target_for_compare(target_path, Path(snap_ctx.name))

        writes_executed = False
        for idx, step in enumerate(resolved_steps):
            cmd = step.command
            opts = dict(step.options)
            step_writes = bool(COMMAND_SPECS.get(cmd, {}).get("writes"))
            step_dry = (dry_run if step.dry_run is None else bool(step.dry_run)) if step_writes else False
            t0 = time.perf_counter()
            try:
                if cmd == "audit":
                    res = build_audit_report(
                        target_path,
                        vendor=str(opts.pop("vendor", vendor)),
                        timeout=int(opts.pop("timeout", timeout)),
                        **{**_egress_kw, **opts},
                    )
                elif cmd == "silkscreen":
                    res = run_silkscreen(
                        target_path,
                        dry_run=step_dry,
                        validate=bool(opts.pop("validate", validate)),
                        backup_dir=opts.pop("backup_dir", backup_dir),
                        pcb_index=opts.pop("pcb_index", pcb_index),
                        pcb_title=opts.pop("pcb_title", pcb_title),
                        lceda_bin=lceda_bin,
                        **{**audit_opts, **opts},
                    )
                elif cmd == "pin-labels":
                    res = run_pin_labels(
                        target_path,
                        vendor=str(opts.pop("vendor", vendor)),
                        dry_run=step_dry,
                        validate=bool(opts.pop("validate", validate)),
                        backup_dir=opts.pop("backup_dir", backup_dir),
                        pcb_index=opts.pop("pcb_index", pcb_index),
                        pcb_title=opts.pop("pcb_title", pcb_title),
                        timeout=int(opts.pop("timeout", timeout)),
                        lceda_bin=lceda_bin,
                        **{**audit_opts, **opts,
                           "allow_cloud_egress": _egress_kw["allow_cloud_egress"],
                           "egress_confirmation_ids": _egress_kw["egress_confirmation_ids"]},
                    )
                elif cmd == "chamfer":
                    res = run_chamfer(
                        target_path,
                        dry_run=step_dry,
                        validate=bool(opts.pop("validate", validate)),
                        backup_dir=opts.pop("backup_dir", backup_dir),
                        pcb_index=opts.pop("pcb_index", pcb_index),
                        pcb_title=opts.pop("pcb_title", pcb_title),
                        lceda_bin=lceda_bin,
                        **{**audit_opts, **opts},
                    )
                elif cmd == "gnd-vias":
                    res = run_gnd_vias(
                        target_path,
                        dry_run=step_dry,
                        validate=bool(opts.pop("validate", validate)),
                        backup_dir=opts.pop("backup_dir", backup_dir),
                        pcb_index=opts.pop("pcb_index", pcb_index),
                        pcb_title=opts.pop("pcb_title", pcb_title),
                        lceda_bin=lceda_bin,
                        **{**audit_opts, **opts},
                    )
                elif cmd == "report":
                    out_opt = opts.pop("out", None) or report_out
                    if out_opt is None:
                        stem = _slugify_board_name(target_path.stem, "board")
                        out_opt = Path(tempfile.gettempdir()) / "layout_polish_reports" / f"{stem}_pipeline_report.html"
                    compare_after_opt = opts.pop("compare_after", None)
                    report_src: Path = target_path
                    if compare_after_opt is None and baseline_target is not None and writes_executed:
                        report_src = baseline_target
                        compare_after_opt = target_path
                    elif compare_after_opt is None and step.compare_with_initial and not writes_executed:
                        notices.append("dry_run 模式未修改磁盘文件，report 步骤生成当前状态红线诊断报告")
                    res = run_report(
                        report_src,
                        out=out_opt,
                        compare_after=compare_after_opt,
                        vendor=str(opts.pop("vendor", vendor)),
                        timeout=int(opts.pop("timeout", timeout)),
                        pcb_index=opts.pop("pcb_index", pcb_index),
                        pcb_title=opts.pop("pcb_title", pcb_title),
                        all_boards=opts.pop("all_boards", all_boards),
                        **{**_egress_kw, **opts},
                    )
                elif cmd == "advise":
                    res = run_advise(
                        target_path,
                        focus=str(opts.pop("focus", "M3")),
                        vendor=str(opts.pop("vendor", vendor)),
                        pcb_index=opts.pop("pcb_index", pcb_index),
                        pcb_title=opts.pop("pcb_title", pcb_title),
                        timeout=int(opts.pop("timeout", timeout)),
                        **{**_egress_kw, **opts},
                    )
                elif cmd == "validate":
                    res = run_validate(target_path, lceda_bin=lceda_bin)
                elif cmd == "doctor":
                    res = run_doctor(lceda_bin=lceda_bin)
                elif cmd == "projects":
                    res = {"projects": discover_projects(lceda_bin=lceda_bin)}
                else:
                    raise ValueError(f"工作流不支持步骤：{cmd}")

                step_ok = not (isinstance(res, dict) and res.get("ok") is False)
                if step_writes and not step_dry and step_ok:
                    writes_executed = True
                step_records.append(
                    {
                        "index": idx,
                        "command": cmd,
                        "label": step.label,
                        "ok": step_ok,
                        "dry_run": step_dry,
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000),
                        "result": res,
                    }
                )
                if not step_ok:
                    all_ok = False
                    if stop_on_error:
                        break
            except Exception as exc:
                all_ok = False
                step_records.append(
                    {
                        "index": idx,
                        "command": cmd,
                        "label": step.label,
                        "ok": False,
                        "dry_run": step_dry,
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000),
                        "error": str(exc),
                    }
                )
                if stop_on_error:
                    break
    finally:
        if snap_ctx is not None:
            snap_ctx.cleanup()

    out = {
        "ok": all_ok,
        "project": str(target_path),
        "dry_run": dry_run,
        "planned_steps": [s.command for s in resolved_steps],
        "completed_steps": sum(1 for r in step_records if r["ok"]),
        "total_steps": len(resolved_steps),
        "elapsed_ms": round((time.perf_counter() - t_total) * 1000),
        "notices": notices,
        "plan": planned_obj.to_dict() if planned_obj is not None else None,
        "steps": step_records,
    }
    if has_any_write_step and not seen_real_write and _wf_binding is not None:
        _attach_execution_token(out, _wf_binding)
    return out
