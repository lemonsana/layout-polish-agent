"""Selective-fix workflow: finding selection, preflight, batched write execution and verification.

Extracted from services.py; public callers keep importing layout_polish.services.
"""
from __future__ import annotations

import copy
import hashlib
import html
import os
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
from layout_polish.optimizers.stitching_vias import place_stitching_vias
from layout_polish.layout_gate import (
    assess_layout_gate,
    assessment_summary,
    is_layout_gate_relevant,
)
from layout_polish.permission_modes import (
    ExperienceStore,
    PermissionDecision,
    evaluate_permission,
    parse_permission_mode,
)
from layout_polish.repair_modes import (
    RepairAuthorization,
    action_for_finding,
    authorize_action,
    parse_repair_authorization,
)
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
    _egress_gate,
    _pop_audit_opts,
    _resolve_project_models,
    _token_gate,
)
from layout_polish.service_report import (
    _board_schematic,
    _select_pcbs_for_report,
)
from layout_polish.service_writes import (
    _enter_disk_write_gate,
    _handle_write_exception,
)

_SELECTIVE_RESULT_REGISTRY: dict[str, dict[str, Any]] = {}


_SELECTIVE_REGISTRY_LOCK = threading.Lock()


_SELECTIVE_BATCH_ORDER = ("chamfer", "gnd-vias", "stitching-vias", "silkscreen")


_OPTIMIZER_OPTS: dict[str, frozenset[str]] = {
    "chamfer": frozenset({
        "chamfer_mil", "min_chamfer_mil", "min_remaining_mil", "min_clearance_mil",
        "board_margin_mil", "keepout_margin_mil", "min_seg_mil", "include_acute",
        "validate", "allow_preexisting_errors", "backup_dir", "allow_active_session",
    }),
    "silkscreen": frozenset({
        "pad_margin_mil", "silk_margin_mil", "board_margin_mil", "mounting_hole_margin_mil",
        "use_solder_mask_expansion", "min_font_size_mil", "min_stroke_mil",
        "target_font_size_mil", "target_stroke_mil", "allow_adaptive_font_shrink",
        "preferred_angle_deg", "max_search_radius_mil", "sa_iterations", "seed",
        "repack_all", "validate", "allow_preexisting_errors", "backup_dir", "allow_active_session",
    }),
    "gnd-vias": frozenset({
        "max_gnd_via_mm", "max_offset_mm", "via_diameter_mil", "hole_diameter_mil",
        "fanout_width_mil", "min_clearance_mil", "board_margin_mil",
        "include_power_modules", "validate", "allow_preexisting_errors", "backup_dir", "allow_active_session",
    }),
    "stitching-vias": frozenset({
        "window_mm", "via_diameter_mil", "hole_diameter_mil",
        "min_clearance_mil", "board_margin_mil",
        "validate", "allow_preexisting_errors", "backup_dir", "allow_active_session",
    }),
}


_GND_NETS = frozenset({"GND", "AGND", "DGND", "PGND", "GNDA", "GNDD", "GNDP", "VSS", "VSSA", "VSSD"})


def _filter_opts(opts: dict[str, Any], allowed: frozenset[str]) -> dict[str, Any]:
    return {k: v for k, v in opts.items() if k in allowed}


def _split_ids(value: list[str] | set[str] | str | None) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    out: list[str] = []
    for raw in value:
        out.extend(item.strip() for item in str(raw).split(",") if item.strip())
    return out


def _action_finding_ids(command: str, action: dict[str, Any], findings: list[Finding], selected: set[str]) -> list[str]:
    """Map one optimizer applied action back to the selected findings it serves."""
    if command == "chamfer":
        line_ids = action.get("line_ids") or []
        if len(line_ids) == 2:
            wanted = {str(line_ids[0]), str(line_ids[1])}
            return [f.finding_id for f in findings
                    if f.module == "M2" and set(f.target_ids) == wanted
                    and f.finding_id in selected]
        return []
    if command == "stitching-vias":
        event_via_id = str(action.get("event_via_id") or "")
        if not event_via_id:
            return []
        return [f.finding_id for f in findings
                if f.fix_command == "stitching-vias"
                and str(f.before_state.get("via_id") or "") == event_via_id
                and f.finding_id in selected]
    designator = str(action.get("designator") or "")
    if not designator:
        return []
    return [f.finding_id for f in findings_for_designator(findings, designator, command)
            if f.finding_id in selected]


def _expected_state_found(command: str, action: dict[str, Any], fresh_pcb: PcbModel) -> bool:
    """Check the applied action's expected post-fix state exists in the fresh model."""
    if command == "chamfer":
        p1 = action.get("p1_mil") or []
        p2 = action.get("p2_mil") or []
        if len(p1) != 2 or len(p2) != 2:
            return False
        for track in fresh_pcb.tracks:
            if track.net_name != action.get("net") or int(track.layer_id) != int(action.get("layerId", -1)):
                continue
            ends = {(track.x1, track.y1), (track.x2, track.y2)}
            if (abs(p1[0] - track.x1) <= 0.01 and abs(p1[1] - track.y1) <= 0.01
                    and abs(p2[0] - track.x2) <= 0.01 and abs(p2[1] - track.y2) <= 0.01):
                return True
            if (abs(p1[0] - track.x2) <= 0.01 and abs(p1[1] - track.y2) <= 0.01
                    and abs(p2[0] - track.x1) <= 0.01 and abs(p2[1] - track.y1) <= 0.01):
                return True
        return False
    if command == "silkscreen":
        to = action.get("to") or {}
        for comp in fresh_pcb.components.values():
            silk = comp.silkscreen
            if silk is None or silk.designator != action.get("designator"):
                continue
            return (abs(silk.x - float(to.get("x_mil", silk.x))) <= 0.01
                    and abs(silk.y - float(to.get("y_mil", silk.y))) <= 0.01
                    and abs((round(silk.angle) % 360) - (round(float(to.get("angle_deg", silk.angle))) % 360)) <= 0.1)
        return False
    if command in ("gnd-vias", "stitching-vias"):
        via_mil = action.get("via_mil") or []
        if len(via_mil) != 2:
            return False
        for via in fresh_pcb.vias:
            if (via.net_name == action.get("net")
                    and abs(via.x - float(via_mil[0])) <= 0.01
                    and abs(via.y - float(via_mil[1])) <= 0.01):
                return True
        return False
    return False


# --- Native DRC gate for selective fix (P0) ---------------------------------
# Reuses bridge.drc_gate capture/compare (same probe, isolated temp copy,
# multiset diff: pre-existing violations are distinguished from new ones)
# and the existing selective transaction manifest for whole-batch rollback.
# Unlike the bulk writers (which degrade to OFFLINE_SKIPPED when the EDA
# client is unreachable), an explicitly requested selective-fix DRC gate is
# fail-closed, mirroring the format-validator policy above: baseline
# unavailable/incomplete refuses before any write; new violations, an
# incomplete/failed/timed-out re-check, or a capture exception roll the
# whole batch back and never report success. A passing gate proves only
# "no new native-DRC violations vs baseline"; connectivity and electrical
# function stay not_verified.

def _drc_baseline_complete(snap: Any) -> bool:
    return bool(
        snap is not None and getattr(snap, "available", False)
        and getattr(snap, "ok", False)
        and not getattr(snap, "has_incomplete", True)
        and int(getattr(snap, "failed_items", 1) or 0) == 0
    )


def _capture_selective_drc(target: Any, pcbs: list, *, lceda_bin: str | None,
                           drc_cli: Any, rebuild_pours: bool = False):
    """(snapshot_or_None, error_or_None); capture exceptions never propagate."""
    try:
        snap = capture_drc_snapshot(
            target, cli=drc_cli, lceda_bin=lceda_bin,
            pcb_names=[p.title for p in pcbs if p.title] or None,
            rebuild_pours=rebuild_pours)
        return snap, None
    except Exception as exc:  # CLI missing/crash/timeout injected by fakes
        return None, f"{type(exc).__name__}: {exc}"


def _drc_gate_dict(before: Any, after: Any, *, passed: bool | None = None,
                   status: str | None = None, reason: str | None = None,
                   rolled_back: bool = False) -> dict[str, Any]:
    gate = compare_drc_snapshots(before, after).to_dict()
    if passed is not None:
        gate["passed"] = passed
    if status:
        gate["status"] = status
    if reason:
        gate["reason"] = reason
        gate["notices"] = [reason]
    gate["rolled_back"] = bool(rolled_back)
    gate["verification_scope"]["drc"] = "verified" if gate["passed"] else "not_verified"
    return gate


def _manifest_hash_evidence(txn: dict[str, Any] | None) -> list[dict[str, Any]]:
    evidence = []
    for entry in (txn or {}).get("manifest") or []:
        current = file_sha256(entry["path"])
        evidence.append({
            "pcb_title": entry.get("pcb_title"), "path": entry.get("path"),
            "sha256_before": entry.get("sha256_before"),
            "sha256_current": current,
            "restored": current == entry.get("sha256_before"),
            "backup_path": entry.get("backup_path"),
        })
    return evidence


def _apply_selective_drc_gate(result: dict[str, Any], txn: dict[str, Any] | None,
                              *, before: Any, target: Any, pcbs: list,
                              lceda_bin: str | None, drc_cli: Any,
                              request_id: str | None) -> dict[str, Any]:
    """Post-write DRC comparison; any non-pass rolls back the whole batch.

    Runs after _selective_transaction_finish. If that already rolled back
    (critical item failure), no post-write capture is taken on the restored
    board and the gate is reported as skipped, never as passed.
    keep_partial_success does not exempt the DRC gate: it pre-declares
    keeping item-level partial success, not keeping a change that added
    DRC violations or could not be re-verified.
    """
    txn_out = result.get("transaction") if isinstance(result.get("transaction"), dict) else {}
    txn_state = str(txn_out.get("state") or "")
    if txn_state in ("ROLLED_BACK", "ROLLBACK_FAILED_STATE_UNKNOWN"):
        result["drc_gate"] = _drc_gate_dict(
            before, None, passed=None,
            status="SKIPPED_ALREADY_ROLLED_BACK" if txn_state == "ROLLED_BACK"
                   else "SKIPPED_STATE_UNKNOWN",
            reason="整批已因关键失败回滚（或回滚状态未知），未在恢复后的板上再跑"
                   "写回后 DRC；门禁未通过、未报告成功。",
            rolled_back=txn_state == "ROLLED_BACK")
        return result
    evidence_before = _manifest_hash_evidence(txn)
    changed = any(not e["restored"] for e in evidence_before)
    if not changed:
        gate = _drc_gate_dict(before, before)
        if gate["passed"]:
            gate["status"] = "PASS_NO_CHANGES"
            gate["reason"] = ("本次修复未产生落盘变化（文件哈希与修改前一致），"
                              "最终状态即 DRC 基线，无新增违例。")
        gate["hash_evidence"] = evidence_before
        result["drc_gate"] = gate
        return result
    need_rebuild = any(
        bool(batch.get("pour_rebuild_status"))
        for board in result.get("boards") or [] if isinstance(board, dict)
        for batch in board.get("batches") or [] if isinstance(batch, dict))
    after, capture_error = _capture_selective_drc(
        target, pcbs, lceda_bin=lceda_bin, drc_cli=drc_cli,
        rebuild_pours=need_rebuild)
    if capture_error is not None:
        status = "DRC_TIMEOUT" if "Timeout" in capture_error else "DRC_FAILED"
        gate = _drc_gate_dict(
            before, None, passed=False, status=status,
            reason=f"写回后原生 DRC 复验未能完成（{capture_error}），整批回滚。")
    else:
        gate = _drc_gate_dict(before, after)
        if after is not None and getattr(after, "status", "") == "TIMEOUT":
            gate["status"] = "DRC_TIMEOUT"
    if gate["passed"] is True:
        gate["hash_evidence"] = evidence_before
        result["drc_gate"] = gate
        return result
    # Non-pass: whole-batch rollback via the existing transaction manifest,
    # then hash-verify every board file against its pre-write state.
    rollback = _transaction_rollback(txn) if txn is not None else {
        "rolled_back_boards": [], "unknown_boards": [{"pcb_title": None}]}
    evidence = _manifest_hash_evidence(txn)
    rollback_ok = bool(evidence) and all(e["restored"] for e in evidence) \
        and not rollback.get("unknown_boards")
    gate["rolled_back"] = rollback_ok
    gate["rollback"] = rollback
    gate["hash_evidence"] = evidence
    result["drc_gate"] = gate
    result["ok"] = False
    applied_ids: list[str] = []
    for board in result.get("boards") or []:
        if not isinstance(board, dict):
            continue
        board["ok"] = False
        for r in board.get("results") or []:
            if isinstance(r, dict) and str(r.get("status") or "").startswith("APPLIED"):
                applied_ids.append(str(r.get("finding_id")))
                if rollback_ok:
                    r["status"] = "ROLLED_BACK"
                    r["detail"] = (str(r.get("detail") or "")
                                   + "；原生 DRC 门禁未通过，已整批回滚，未保留部分成功")
                    scope = verification_scope("ROLLBACK_VERIFIED")
                else:
                    r["status"] = "STATE_UNKNOWN"
                    r["detail"] = (str(r.get("detail") or "")
                                   + "；原生 DRC 门禁未通过且整批回滚失败，"
                                     "文件状态未知，需对账（reconcile）")
                    scope = verification_scope("STATE_UNKNOWN")
                r["verification_scope"] = scope
                r["not_verified"] = scope["not_verified"]
    if isinstance(result.get("transaction"), dict):
        result["transaction"]["state"] = (
            "ROLLED_BACK" if rollback_ok else "ROLLBACK_FAILED_STATE_UNKNOWN")
        result["transaction"]["rolled_back"] = (
            applied_ids if rollback_ok else result["transaction"].get("rolled_back") or [])
        result["transaction"]["applied"] = [] if rollback_ok else applied_ids
        result["transaction"]["unknown"] = rollback.get("unknown_boards") or []
        result["transaction"]["rolled_back_boards"] = rollback.get("rolled_back_boards") or []
    if rollback_ok:
        result["error_code"] = "DRC_GATE_FAILED"
        result["error"] = "原生 DRC 门禁未通过，已整批回滚到修改前状态（哈希已核对）"
    else:
        result["error_code"] = "DRC_ROLLBACK_FAILED"
        result["error"] = "原生 DRC 门禁未通过且整批回滚失败，文件状态未知，需对账"
        result["transaction_status"] = "STATE_UNKNOWN"
        result["reconcile_required"] = True
    # The per-board idempotency registry stored pre-gate APPLIED results;
    # evict them so a retry cannot replay a rolled-back success.
    if request_id:
        with _SELECTIVE_REGISTRY_LOCK:
            for pcb in pcbs:
                _SELECTIVE_RESULT_REGISTRY.pop(
                    f"{Path(pcb.pcb_path).resolve()}|{request_id}", None)
    return result


def _upgrade_selective_drc_scope(result: dict[str, Any]) -> None:
    """Raise only the drc level; connectivity/electrical stay not_verified."""
    scopes: list[dict[str, Any]] = []
    if isinstance(result.get("verification_scope"), dict):
        scopes.append(result["verification_scope"])
    for board in result.get("boards") or []:
        if not isinstance(board, dict):
            continue
        if isinstance(board.get("verification_scope"), dict):
            scopes.append(board["verification_scope"])
        for r in board.get("results") or []:
            if (isinstance(r, dict)
                    and str(r.get("status") or "").startswith("APPLIED")
                    and isinstance(r.get("verification_scope"), dict)):
                scopes.append(r["verification_scope"])
    for scope in scopes:
        scope["levels"]["drc"] = "verified"
        scope["verified"] = [k for k, v in scope["levels"].items() if v == "verified"]
        scope["not_verified"] = [k for k, v in scope["levels"].items() if v != "verified"]
        scope["note"] = ("原生 DRC 门禁已验证写回未新增违例（相对写回前基线、隔离副本）；"
                         "连通性/电气功能未经验证，不得作为投板签核")
    if isinstance(result.get("verification_scope"), dict):
        result["not_verified"] = result["verification_scope"]["not_verified"]
    for board in result.get("boards") or []:
        if isinstance(board, dict) and isinstance(board.get("verification_scope"), dict):
            board["not_verified"] = board["verification_scope"]["not_verified"]
        for r in (board.get("results") or []) if isinstance(board, dict) else []:
            if isinstance(r, dict) and isinstance(r.get("verification_scope"), dict):
                r["not_verified"] = r["verification_scope"]["not_verified"]

def _run_selective_board(
    pcb: PcbModel,
    schematic: Any,
    *,
    finding_ids: list[str] | None,
    select_all_fixable_flag: bool,
    skip_ids: list[str] | None,
    dry_run: bool,
    live: bool,
    request_id: str | None,
    cancel_after: int | None,
    cancel_check: Any,
    lceda_bin: str | None,
    audit_opts: dict[str, Any],
    optimizer_opts: dict[str, Any],
    format_validation: str = "lceda-pro",
    validation_note: str = "",
    baseline_override: Any = None,
    verify_drc: bool = False,
    repair_auth: RepairAuthorization | None = None,
    layout_gate_approved: bool = False,
    layout_gate_approved_hashes: Any = None,
    permission_mode: str = "authorized",
    permission_store: Any = None,
    permission_session_id: str = "unspecified",
    human_decisions: dict[str, str] | None = None,
    record_experience: bool = False,
) -> dict[str, Any]:
    """Selective fix for one PCB. See :func:`run_selective_fix`."""
    baseline = baseline_override if baseline_override is not None else collect_findings(pcb, schematic, **audit_opts)
    by_id = baseline.by_id()
    # Idempotency: a repeated request_id returns the stored result untouched.
    # This must run BEFORE validate_selection: after a successful fix the
    # selected findings no longer exist on the board, so re-validating the
    # repeat against the fresh board would wrongly raise "unknown finding_id".
    req_params: dict[str, Any] = {
        "finding_ids": sorted(_split_ids(finding_ids)),
        "skip_ids": sorted(_split_ids(skip_ids)),
        "select_all_fixable": bool(select_all_fixable_flag),
        "dry_run": bool(dry_run),
        "live": bool(live),
        "verify_drc": bool(verify_drc),
        "repair_authorization": (repair_auth or parse_repair_authorization()).to_dict(),
        "layout_gate_approved": bool(layout_gate_approved),
        "layout_gate_approved_hashes": sorted(_split_ids(layout_gate_approved_hashes)),
        "permission_mode": permission_mode,
        "human_decisions": dict(sorted((human_decisions or {}).items())),
    }
    registry_key = ""
    if request_id and not dry_run:
        registry_key = f"{Path(pcb.pcb_path).resolve()}|{request_id}"
        with _SELECTIVE_REGISTRY_LOCK:
            stored = _SELECTIVE_RESULT_REGISTRY.get(registry_key)
        if stored is not None:
            if stored["params"] != req_params:
                raise ValueError(
                    f"request_id {request_id} 已被用于不同的修复请求，拒绝重复提交"
                )
            replayed = copy.deepcopy(stored["result"])
            replayed["replayed"] = True
            return replayed
    if select_all_fixable_flag:
        selection = select_all_fixable(baseline.findings)
    else:
        selection, unknown, unfixable = validate_selection(baseline.findings, finding_ids, skip_ids)
        if unknown:
            raise ValueError(f"未知的 finding_id（未执行任何修复）：{', '.join(unknown)}")
    if skip_ids and not select_all_fixable_flag:
        selection.skipped |= {i for i in _split_ids(skip_ids) if i in by_id}
    if select_all_fixable_flag and skip_ids:
        selection.skipped |= {i for i in _split_ids(skip_ids) if i in by_id}
        selection.selected -= selection.skipped

    results: dict[str, dict[str, Any]] = {}

    def _record(fid: str, status: str, detail: str, batch: str | None = None) -> None:
        scope = verification_scope(status, format_validation=format_validation, live=live)
        results[fid] = {"finding_id": fid,
                        "legacy_finding_id": by_id[fid].legacy_finding_id if fid in by_id else "",
                        "status": status, "detail": detail,
                        "batch": batch, "verification_scope": scope,
                        "not_verified": scope["not_verified"]}

    # Layout-judgment gate (stage 3): classify selected decoupling /
    # return findings routing- vs layout-level before any repair.
    # Layout-level items need hash confirmation of the impact
    # assessment; the bare boolean never approves an assessment.
    _gate_hashes = set(_split_ids(layout_gate_approved_hashes))
    _assessments = {
        fid: assess_layout_gate(
            by_id[fid], pcb, board_fingerprint=baseline.fingerprint,
            approved_hashes=_gate_hashes)
        for fid in sorted(set(selection.selected)
                          | set(_split_ids(finding_ids)))
        if fid in by_id and is_layout_gate_relevant(by_id[fid])
    }
    # Unfixable items the user explicitly selected are BLOCKED, never queued.
    auth = repair_auth or parse_repair_authorization()
    if not select_all_fixable_flag:
        _sel, _unk, unfixable = validate_selection(baseline.findings, finding_ids, skip_ids)
        for fid in unfixable:
            detail = f"不可自动修复：{by_id[fid].unfixable_reason}"
            action_id = action_for_finding(by_id[fid])
            assessment = _assessments.get(fid)
            if action_id:
                decision = authorize_action(
                    action_id, auth, verify_drc=verify_drc,
                    layout_gate=assessment,
                    layout_gate_approved=layout_gate_approved)
                if not decision.allowed:
                    detail += f"；且未授权：{decision.reason}"
            if assessment is not None and assessment.is_layout_level:
                detail += "；" + assessment_summary(assessment)
                if assessment.requires_confirmation:
                    detail += ("；布局判断门未确认，未执行任何布局级动作："
                               "确认评估后以 --layout-gate-approved-hash "
                               f"{assessment.assessment_hash} 重提交"
                               "（旧 --layout-gate-approved 布尔不单独放行）")
                else:
                    detail += ("；布局判断门已确认（评估哈希绑定），但布局移动"
                               "修复器未实现，未执行、未计已修复")
            _record(fid, "BLOCKED", detail)
    for fid in sorted(selection.skipped):
        _record(fid, "SKIPPED", "用户主动跳过")

    # Precheck against a freshly re-loaded model (never the collection-time object).
    fresh_pcb = load_pcb_file(Path(pcb.pcb_path))
    fresh = collect_findings(fresh_pcb, schematic, **audit_opts)
    precheck = precheck_selection(baseline, fresh_pcb, fresh, selection)
    for item in precheck.items:
        if not item.ok:
            _record(item.finding_id, "BLOCKED", f"预检失败（{item.code}）：{item.detail}")

    board: dict[str, Any] = {
        "pcb_title": pcb.title,
        "pcb_path": str(pcb.pcb_path),
        "fingerprint": baseline.fingerprint,
        "total_findings": len(baseline.findings),
        "fixable_findings": sum(1 for f in baseline.findings if f.fixable),
        "selected": sorted(selection.selected),
        "skipped": sorted(selection.skipped),
        "dependency_groups": precheck.dependency_groups,
        "precheck": precheck.to_dict(),
        "live": live,
        "dry_run": dry_run,
        "replayed": False,
        "format_validation": format_validation,
        "notices": [validation_note] if validation_note else [],
        "authorization_violation": False,
        "repair_authorization": auth.to_dict(),
        "layout_gate_assessments": [a.to_dict() for a in _assessments.values()],
        "permission_mode": permission_mode,
        "permission_decisions": [],
        "authorization_decisions": [],
        "regressions": [],
        "shared_resolutions": [],
        "batches": [],
        "results": [],
    }
    if precheck.pcb_changed:
        board["results"] = [results[fid] for fid in sorted(results)]
        board["ok"] = False
        board["error_code"] = "PCB_CHANGED"
        board["error"] = "PCB 文件已变化，与检查时不一致，整批阻止执行"
        return board
    if getattr(pcb, "board_outline_status", "") == "open":
        for fid in sorted(selection.selected):
            if fid in results:
                continue
            _record(
                fid,
                "BLOCKED",
                "板框存在未闭合线段；依赖板边/板框的修复已拒绝",
            )
        board["results"] = [results[fid] for fid in sorted(results)]
        board["ok"] = False
        board["error_code"] = "BOARD_OUTLINE_OPEN"
        board["error"] = "板框存在未闭合线段；依赖板边/板框的修复已拒绝"
        return board

    executable = sorted(precheck.ok_ids)
    # Repair-mode authorization gate (2026-12-20): every selected fix
    # must be inside the manual switches / auto-level whitelist.
    # Unauthorized items are BLOCKED naming the missing switch/level;
    # they never reach an optimizer.
    authorized_executable: list[str] = []
    for fid in executable:
        action_id = action_for_finding(by_id[fid])
        assessment = _assessments.get(fid)
        if assessment is not None and assessment.requires_confirmation:
            board["authorization_decisions"].append({
                "finding_id": fid, "allowed": False,
                "action_id": action_id or "layout_move",
                "reason": "布局级修复未经布局判断门确认",
                "missing": "layout_gate_confirmation",
                "layout_gate": assessment.to_dict()})
            _record(fid, "BLOCKED",
                    "布局判断门未确认，未执行布局级动作；"
                    + assessment_summary(assessment)
                    + "；确认后以 --layout-gate-approved-hash "
                    + assessment.assessment_hash + " 重提交",
                    batch=by_id[fid].fix_command)
            continue
        # Permission four-mode gate (stage 4): read_only / authorized /
        # auto_review (experience buckets) / full_access.  Hard-list
        # and REVIEW/UNKNOWN items fall back to per-item approval.
        _perm = PermissionDecision(
            True, permission_mode, permission_mode,
            "只读模式预演：只算不落，零写", "",
            {"decision": "read_only_preview"}) if (
            permission_mode == "read_only" and dry_run and not live
        ) else evaluate_permission(
            permission_mode, action_id=action_id or "",
            verdict=str(by_id[fid].verdict or ""),
            store=permission_store,
            human_decision=(human_decisions or {}).get(fid),
            explicit_selected=bool(
                fid in set(_split_ids(finding_ids))
                and not select_all_fixable_flag),
            batch_selected=bool(select_all_fixable_flag),
            manual_switches=auth.switches)
        board["permission_decisions"].append(
            {"finding_id": fid, **_perm.to_dict()})
        if record_experience and action_id and (
                (human_decisions or {}).get(fid)
                or (fid in set(_split_ids(finding_ids))
                    and not select_all_fixable_flag)):
            _decision = (human_decisions or {}).get(fid) or "approve"
            _board_key = hashlib.sha256(
                str(Path(pcb.pcb_path).resolve()).encode()).hexdigest()[:16]
            _rec = permission_store.record_human_decision(
                action_id=action_id, verdict=str(by_id[fid].verdict or ""),
                decision=_decision, session_id=permission_session_id,
                board_key=_board_key, finding_id=fid)
            board["permission_decisions"][-1]["experience_record"] = _rec
        if not _perm.allowed:
            _record(fid, "BLOCKED", f"权限模式未放行：{_perm.reason}",
                    batch=by_id[fid].fix_command)
            continue
        if action_id is None:
            authorized_executable.append(fid)
            continue
        decision = authorize_action(
            action_id, auth, verify_drc=verify_drc,
            layout_gate=assessment,
            layout_gate_approved=layout_gate_approved)
        entry = {"finding_id": fid, **decision.to_dict()}
        if assessment is not None:
            entry["layout_gate"] = assessment.to_dict()
        board["authorization_decisions"].append(entry)
        if decision.allowed:
            authorized_executable.append(fid)
        else:
            _record(fid, "BLOCKED", f"未授权修复动作：{decision.reason}",
                    batch=by_id[fid].fix_command)
    executable = authorized_executable
    batches_done = 0
    cancelled = False
    # finding_ids whose batch actually started (results for a started batch
    # are only recorded at verification time, so the cancel handler must not
    # treat them as "remaining").
    started_batch_ids: set[str] = set()
    # action finding_id -> applied action dict (for post-fix verification)
    applied_by_finding: dict[str, dict[str, Any]] = {}
    pour_unverified_ids: set[str] = set()
    applied_action_by_finding: dict[str, tuple[str, dict[str, Any]]] = {}
    canvas_ops_batches: list[dict[str, Any]] = []
    disk_changed = False

    for command in _SELECTIVE_BATCH_ORDER:
        batch_ids = [fid for fid in executable if by_id[fid].fix_command == command]
        if not batch_ids:
            continue
        if cancel_after is not None and batches_done >= cancel_after:
            cancelled = True
            break
        if cancel_check is not None and bool(cancel_check()):
            cancelled = True
            break
        started_batch_ids.update(batch_ids)
        allow = allowlist_for_command(baseline.findings, Selection(selected=set(batch_ids)), command)
        batch_pcb = load_pcb_file(Path(pcb.pcb_path))
        batch_info: dict[str, Any] = {"command": command, "finding_ids": batch_ids, "ok": True}
        try:
            if command == "chamfer":
                report = chamfer_pcb(
                    batch_pcb, dry_run=dry_run or live, lceda_bin=lceda_bin,
                    only_finding_ids=set(batch_ids), **_filter_opts(optimizer_opts, _OPTIMIZER_OPTS["chamfer"]),
                ).to_dict()
            elif command == "gnd-vias":
                report = place_gnd_vias(
                    batch_pcb, schematic=schematic, dry_run=dry_run or live, lceda_bin=lceda_bin,
                    only_designators=allow, **_filter_opts(optimizer_opts, _OPTIMIZER_OPTS["gnd-vias"]),
                ).to_dict()
            elif command == "stitching-vias":
                report = place_stitching_vias(
                    batch_pcb, dry_run=dry_run or live, lceda_bin=lceda_bin,
                    only_event_via_ids=allow,
                    **_filter_opts(optimizer_opts, _OPTIMIZER_OPTS["stitching-vias"]),
                ).to_dict()
            else:  # silkscreen
                report = optimize_silkscreen(
                    batch_pcb, dry_run=dry_run or live, lceda_bin=lceda_bin,
                    only_designators=allow, **_filter_opts(optimizer_opts, _OPTIMIZER_OPTS["silkscreen"]),
                ).to_dict()
        except Exception as exc:  # one batch failing must not hide the others
            batch_info["ok"] = False
            batch_info["error"] = str(exc)
            board["batches"].append(batch_info)
            for fid in batch_ids:
                _record(fid, "FAILED", f"执行批次异常：{exc}", batch=command)
            batches_done += 1
            continue
        batch_info["report_summary"] = report.get("summary") or {}
        if command in ("chamfer", "gnd-vias", "stitching-vias") and report.get("pour_rebuild_status") not in (
                None, "NOT_REQUIRED"):
            batch_info["pour_rebuild_status"] = report["pour_rebuild_status"]
            pour_unverified_ids.update(batch_ids)
        _wb = report.get("writeback") if isinstance(report.get("writeback"), dict) else {}
        batch_info["writeback"] = {
            k: _wb.get(k) for k in (
                "snapshot_path", "changed", "validated", "format_ok",
                "rolled_back", "file_sha256_before", "file_sha256_after")
        } if _wb else None
        if _wb.get("snapshot_path"):
            board.setdefault("snapshot_paths", []).append(_wb["snapshot_path"])
        if (_wb.get("changed") is True
                or (_wb.get("file_sha256_before") and _wb.get("file_sha256_after")
                    and _wb.get("file_sha256_before") != _wb.get("file_sha256_after"))):
            disk_changed = True
        if live:
            ops = report.get("canvas_ops") or {}
            if isinstance(ops, dict) and int(ops.get("total_ops", 0) or 0) > 0:
                canvas_ops_batches.append({"command": command, "finding_ids": batch_ids, "canvas_ops": ops})
        elif dry_run:
            preview_ops = report.get("canvas_ops") or {}
            if isinstance(preview_ops, dict) and int(preview_ops.get("total_ops", 0) or 0) > 0:
                batch_info["preview_canvas_ops"] = preview_ops
        applied_actions = report.get("applied") or report.get("placed") or []
        # Defense in depth: the optimizer must not touch anything outside the allowlist.
        for action in applied_actions:
            mapped = _action_finding_ids(command, action, baseline.findings, set(batch_ids))
            if not mapped:
                batch_info["ok"] = False
                batch_info["error"] = (
                    f"优化器产出了未授权的动作（{command} {action.get('designator') or action.get('line_ids')}），"
                    "整批结果不可信"
                )
                board["authorization_violation"] = True
                for fid in batch_ids:
                    _record(fid, "FAILED", "优化器产出未授权动作，整批作废", batch=command)
                break
            if command == "gnd-vias" and action.get("lands_on_ref_pour") is not True:
                # Defense in depth (2026-12-20): a GND via that does not
                # land on a same-net plane only shortens the measured
                # distance. It must never count as a repair, even if an
                # optimizer regression produced one.
                batch_info["ok"] = False
                batch_info.setdefault("downgraded_no_ref_pour", []).append(
                    str(action.get("designator") or ""))
                for fid in mapped:
                    _record(fid, "FAILED",
                            "降级：地过孔未落同网地平面（仅缩短距离未接平面），不计已修复",
                            batch=command)
                continue
            for fid in mapped:
                applied_by_finding[fid] = action
                applied_action_by_finding[fid] = (command, action)
        else:
            # Skipped-by-optimizer actions surface as FAILED at verification time
            # (their finding stays present); record the skip reasons for the report.
            skipped_reasons: dict[str, str] = {}
            for skip in report.get("skipped") or []:
                if command == "chamfer":
                    lids = skip.get("line_ids") or []
                    if len(lids) == 2:
                        wanted = {str(lids[0]), str(lids[1])}
                        for f in baseline.findings:
                            if (f.module == "M2" and set(f.target_ids) == wanted
                                    and f.finding_id in batch_ids):
                                skipped_reasons[f.finding_id] = (
                                    f"{skip.get('reason_code')}: {skip.get('detail')}")
                elif command == "stitching-vias":
                    event_via_id = str(skip.get("event_via_id") or "")
                    for f in baseline.findings:
                        if (f.fix_command == "stitching-vias"
                                and str(f.before_state.get("via_id") or "") == event_via_id
                                and f.finding_id in batch_ids):
                            skipped_reasons[f.finding_id] = (
                                f"{skip.get('reason_code')}: {skip.get('detail')}")
                else:
                    des = str(skip.get("designator") or "")
                    for f in findings_for_designator(baseline.findings, des, command):
                        if f.finding_id in batch_ids:
                            skipped_reasons[f.finding_id] = (
                                f"{skip.get('reason_code')}: {skip.get('detail')}")
            batch_info["skipped_reasons"] = skipped_reasons
            for fid in batch_ids:
                if fid in skipped_reasons:
                    _record(fid, "FAILED", f"优化器跳过：{skipped_reasons[fid]}", batch=command)
        board["batches"].append(batch_info)
        batches_done += 1

    if cancelled:
        remaining = [fid for fid in executable if fid not in results and fid not in started_batch_ids]
        for fid in remaining:
            _record(fid, "SKIPPED", "用户中途取消，未执行")
        board["cancelled"] = True

    if live:
        board["canvas_ops_batches"] = canvas_ops_batches
        for fid in executable:
            if fid not in results:
                _record(fid, "APPLIED_UNVERIFIED", "已生成待应用 canvas_ops，待画布应用后对账确认", batch=by_id[fid].fix_command)
        board["applied_actions"] = [
            {"finding_id": fid, "command": applied_action_by_finding[fid][0],
             "action": applied_action_by_finding[fid][1]}
            for fid in sorted(applied_action_by_finding)]
        board["results"] = [results[fid] for fid in sorted(results)]
        board["ok"] = not board["authorization_violation"] and all(b.get("ok", True) for b in board["batches"])
        if registry_key:
            with _SELECTIVE_REGISTRY_LOCK:
                _SELECTIVE_RESULT_REGISTRY[registry_key] = {
                    "result": copy.deepcopy(board), "params": req_params}
        return board

    if dry_run:
        for fid in executable:
            if fid not in results:
                if fid in applied_by_finding:
                    _record(fid, "APPLIED_UNVERIFIED", "dry-run 预演：优化器可生成该修复动作，未写回磁盘",
                            batch=by_id[fid].fix_command)
                else:
                    _record(fid, "FAILED", "dry-run 预演未生成修复动作", batch=by_id[fid].fix_command)
        board["applied_actions"] = [
            {"finding_id": fid, "command": applied_action_by_finding[fid][0],
             "action": applied_action_by_finding[fid][1]}
            for fid in sorted(applied_action_by_finding)]
        board["results"] = [results[fid] for fid in sorted(results)]
        board["ok"] = not board["authorization_violation"] and all(b.get("ok", True) for b in board["batches"])
        return board

    # Post-fix verification: reload from disk and re-run the checkers.
    verify_pcb = load_pcb_file(Path(pcb.pcb_path))
    verify = collect_findings(verify_pcb, schematic, **audit_opts)
    verify_ids = set(verify.by_id())
    for fid in executable:
        if fid in results:
            continue
        finding = by_id[fid]
        if fid in verify_ids:
            _record(fid, "FAILED", "修复后重新检查，原问题仍然存在", batch=finding.fix_command)
            continue
        cmd, action = applied_action_by_finding.get(fid, (finding.fix_command or "", {}))
        if cmd and action and _expected_state_found(cmd, action, verify_pcb):
            if format_validation != "lceda-pro":
                _record(fid, "APPLIED_UNVERIFIED_FORMAT",
                        "修复后重新检查原问题已解决，但未做官方 format validate，不计入 verified",
                        batch=finding.fix_command)
            elif fid in pour_unverified_ids:
                _record(fid, "APPLIED_UNVERIFIED",
                        "修复后原问题已解决，但受影响铺铜重建状态未验证"
                        "（需在 EDA 重建铺铜后重读核对），不计入 verified",
                        batch=finding.fix_command)
            else:
                _record(fid, "APPLIED_VERIFIED", "修复后重新检查，原问题已解决且目标对象状态与预期一致",
                        batch=finding.fix_command)
        else:
            _record(fid, "APPLIED_UNVERIFIED", "原问题已消失，但目标对象状态与预期修复动作对不上，未敢认定成功",
                    batch=finding.fix_command)

    # Regressions + authorization check on unselected findings.
    baseline_ids = set(by_id)
    for fid in sorted(verify_ids - baseline_ids):
        new_finding = verify.by_id()[fid]
        targets = {str(t) for t in new_finding.target_ids}
        touched = any(
            targets & {str(t) for t in by_id[s].target_ids}
            for s in executable
        )
        if touched:
            board["regressions"].append({"finding_id": fid, "title": new_finding.title, "detail": new_finding.detail})
            for s in executable:
                if targets & {str(t) for t in by_id[s].target_ids} and results.get(s, {}).get("status") in ("APPLIED_VERIFIED", "APPLIED_UNVERIFIED_FORMAT"):
                    results[s]["status"] = "APPLIED_UNVERIFIED"
                    _scope = verification_scope("APPLIED_UNVERIFIED",
                                                format_validation=format_validation)
                    results[s]["verification_scope"] = _scope
                    results[s]["not_verified"] = _scope["not_verified"]
                    results[s]["detail"] += f"；注意：修复引入了同目标新问题 {fid}"
    for fid in sorted(baseline_ids - verify_ids):
        if fid in selection.selected:
            continue
        gone = by_id[fid]
        # Explained only when the disappeared finding shares its physical fix
        # target with an executed finding (same silkscreen / same via pad /
        # same track). Anything else disappearing is an unauthorized change.
        explained = False
        for s in executable:
            other = by_id[s]
            if gone.module == "M1" and other.module == "M1" and (
                str(gone.before_state.get("designator") or "")
                == str(other.before_state.get("designator") or "")
            ):
                explained = True
            elif gone.fix_command == "gnd-vias" and other.fix_command == "gnd-vias" and (
                str(gone.before_state.get("fix_designator") or "")
                == str(other.before_state.get("fix_designator") or "")
            ):
                explained = True
            elif gone.module == "M2" and other.module == "M2" and (
                set(gone.target_ids) & set(other.target_ids)
            ):
                explained = True
            elif gone.fix_command == "stitching-vias" and other.fix_command == "stitching-vias" and (
                str(gone.before_state.get("via_id") or "")
                == str(other.before_state.get("via_id") or "")
            ):
                explained = True
        if explained:
            board["shared_resolutions"].append({
                "finding_id": fid,
                "detail": "与已选修复共享同一物理动作而一并解决（非静默：见 dependency_groups）",
            })
            continue
        board["authorization_violation"] = True
        board.setdefault("authorization_violations", []).append({
            "finding_id": fid, "detail": "未选中的问题在修复后消失，但无共享动作解释——存在未授权修改",
        })

    board["applied_actions"] = [
        {"finding_id": fid, "command": applied_action_by_finding[fid][0],
         "action": applied_action_by_finding[fid][1]}
        for fid in sorted(applied_action_by_finding)]
    board["results"] = [results[fid] for fid in sorted(results)]
    selected_results = [
        r for r in board["results"] if r["finding_id"] in selection.selected
    ]
    applied_results = [
        r for r in selected_results if str(r.get("status") or "").startswith("APPLIED")
    ]
    failed_results = [r for r in selected_results if r.get("status") == "FAILED"]
    if board.get("authorization_violation"):
        board["error_code"] = "AUTHORIZATION_VIOLATION"
        board["ok"] = False
        board.setdefault("error", "优化器产出了未授权改动，整批结果不可信")
    elif failed_results:
        board["error_code"] = "ITEM_FAILED"
        board["ok"] = False
        board.setdefault("error", "存在修复失败的选中项")
    elif not applied_results or not disk_changed:
        for r in applied_results:
            r["status"] = "FAILED"
            r["detail"] = (str(r.get("detail") or "")
                           + "；未检测到实际写盘或提交证据，不计入成功")
        board["error_code"] = "NO_WRITE"
        board["ok"] = False
        board.setdefault("error", "修复流程结束但没有任何实际写盘或提交证据")
    else:
        board["ok"] = all(
            r["status"] in ("APPLIED_VERIFIED", "APPLIED_UNVERIFIED_FORMAT", "SKIPPED", "BLOCKED")
            for r in selected_results
        )
        if not board["ok"]:
            board.setdefault("error", "存在未通过验证的选中项")
    if registry_key:
        with _SELECTIVE_REGISTRY_LOCK:
            _SELECTIVE_RESULT_REGISTRY[registry_key] = {
                "result": copy.deepcopy(board), "params": req_params}
    return board


def run_selective_fix(
    target: str | Path,
    *,
    finding_ids: list[str] | set[str] | str | None = None,
    select_all_fixable: bool = False,
    skip_ids: list[str] | set[str] | str | None = None,
    dry_run: bool = False,
    live: bool = False,
    request_id: str | None = None,
    cancel_after: int | None = None,
    cancel_check: Any = None,
    lceda_bin: str | None = None,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
    max_decouple_mm: float = 5.0,
    max_gnd_via_mm: float = 3.0,
    max_skew_mm: float | None = None,
    board_margin_mil: float = 8.0,
    timeout: int = 35,
    baseline: FindingCollection | list[FindingCollection] | None = None,
    constraint_sheets: ConstraintSheetStore | None = None,
    allow_unvalidated_write: bool = False,
    execution_token: str | None = None,
    require_execution_token: bool = False,
    expected_fingerprint: str | None = None,
    verify_drc: bool = False,
    drc_cli: Any = None,
    repair_mode: Any = None,
    auto_level: Any = None,
    manual_switches: Any = None,
    layout_gate_approved: bool = False,
    layout_gate_approved_hashes: Any = None,
    permission_mode: Any = None,
    permission_session_id: Any = None,
    experience_store: Any = None,
    human_decisions: Any = None,
    include_m6: bool = False,
    **opts: Any,
) -> dict[str, Any]:
    """Execute ONLY the user-selected findings, with precheck + per-item verification.

    This is the single selective-fix service used by CLI, Studio/Bridge and
    MCP alike; there is no second decision path. The legacy one-click
    workflow (``run_workflow_pipeline`` / ``full_polish``) is untouched and
    remains available as an explicit bulk operation; ``select_all_fixable=True``
    here is the finding-level equivalent of "select all fixable".

    Flow per board: collect findings -> validate selection (unknown ids raise,
    unfixable ids are BLOCKED) -> re-load + precheck (failures BLOCKED, a
    changed PCB blocks the whole batch) -> execute per-command batches in
    dependency order (chamfer -> gnd-vias -> silkscreen) through the existing
    optimizers with allowlists -> per-item post-fix verification by re-running
    the checkers on the re-loaded model. ``live=True`` only generates
    filtered ``canvas_ops`` batches for the JS side to apply; those items stay
    ``APPLIED_UNVERIFIED`` until the existing live apply-report/reconcile
    flow confirms them. Callers may pass a pre-collected ``baseline`` (the UI
    flow: list findings -> user picks -> execute against THAT baseline); the
    precheck still re-loads from disk and re-checks against it, so edits made
    between listing and execution are caught (whole-batch ``PCB_CHANGED`` on
    disk, per-item codes in the precheck unit path).

    ``verify_drc=True`` (CLI ``--verify-drc``)接入既有原生 DRC 门禁且
    fail-closed：写租约内先在隔离副本采集写回前基线，基线不可用/不完整
    则未改盘拒绝（``DRC_UNAVAILABLE`` / ``DRC_BASELINE_INCOMPLETE``）；
    写回并完成逐项复检后采集写回后快照并做多重集比对（区分已有违例与
    新增违例），新增违例、复验不完整/失败/超时一律整批回滚到修改前
    哈希并报告失败（``keep_partial_success`` 不豁免 DRC 门禁）。
    ``dry_run`` 预演不写原板、门禁记 ``DRY_RUN_SKIPPED``；``live`` 画布
    模式不落盘，显式要求 DRC 时拒绝（``DRC_LIVE_UNSUPPORTED``），不静默
    降级。门禁通过只证明未新增原生 DRC 违例，不证明连通性/电气功能。
    ``drc_cli`` 为测试注入点（mock/fake），生产走 ``lceda_bin``。

    Repair modes (2026-12-20, ``repair_modes``): ``repair_mode``
    manual/auto + ``manual_switches`` (AGND/DGND 连接 / 地网合并 /
    未确认铺铜 / 参考层） or ``auto_level``
    conservative/balanced/aggressive whitelist. Default
    auto/conservative = previously verified fixers only. The
    authorization object is bound into the execution token and written
    to the audit log; unauthorized actions are BLOCKED naming the
    missing switch/level. ``include_m6=True`` collects M6 findings so
    evidence-sufficient stitching events can be selected/repaired.
    """
    if finding_ids is None and not select_all_fixable:
        raise ValueError("必须指定 finding_ids 或 select_all_fixable=True")
    if request_id is None:
        request_id = uuid.uuid4().hex
    verify_drc = bool(verify_drc or opts.pop("verify_drc", False))
    # Repair authorization: explicit kwargs win, Studio/MCP pass via opts.
    if repair_mode is None:
        repair_mode = opts.pop("repair_mode", None)
    else:
        opts.pop("repair_mode", None)
    if auto_level is None:
        auto_level = opts.pop("auto_level", None)
    else:
        opts.pop("auto_level", None)
    if manual_switches is None:
        manual_switches = opts.pop("manual_switches", None)
    else:
        opts.pop("manual_switches", None)
    layout_gate_approved = bool(
        layout_gate_approved or opts.pop("layout_gate_approved", False))
    if layout_gate_approved_hashes is None:
        layout_gate_approved_hashes = opts.pop("layout_gate_approved_hashes", None)
    else:
        opts.pop("layout_gate_approved_hashes", None)
    layout_gate_approved_hashes = _split_ids(layout_gate_approved_hashes)
    include_m6 = bool(include_m6 or opts.pop("include_m6", False))
    repair_auth = parse_repair_authorization(repair_mode, auto_level, manual_switches)
    # Permission four modes (stage 4).  Default authorized; experience
    # recording only when the caller explicitly enters the permission
    # system (mode / store / env) and this is a real execution --
    # legacy library calls and dry-run previews never learn.
    if permission_mode is None:
        permission_mode = opts.pop("permission_mode", None)
    else:
        opts.pop("permission_mode", None)
    if permission_session_id is None:
        permission_session_id = opts.pop("permission_session_id", None)
    else:
        opts.pop("permission_session_id", None)
    if experience_store is None:
        experience_store = opts.pop("experience_store", None)
    else:
        opts.pop("experience_store", None)
    if human_decisions is None:
        human_decisions = opts.pop("human_decisions", None)
    else:
        opts.pop("human_decisions", None)
    _perm_mode, _perm_explicit = parse_permission_mode(permission_mode)
    _perm_store = experience_store if isinstance(
        experience_store, ExperienceStore) else ExperienceStore(experience_store)
    _human_decisions: dict[str, str] = {}
    if isinstance(human_decisions, dict):
        _human_decisions = {str(k): str(v) for k, v in human_decisions.items()}
    elif isinstance(human_decisions, (list, tuple)):
        for _item in human_decisions:
            if isinstance(_item, dict) and _item.get("finding_id"):
                _human_decisions[str(_item["finding_id"])] = str(
                    _item.get("decision") or "")
    _decision_aliases = {"approved": "approve", "rejected": "reject",
                         "modified_approve": "modified"}
    for _fid, _dec in list(_human_decisions.items()):
        _dec = _decision_aliases.get(_dec.strip().lower(), _dec.strip().lower())
        if _dec not in ("approve", "reject", "modified"):
            raise ValueError(f"未知人工决定 {_dec}（finding {_fid}）")
        _human_decisions[_fid] = _dec
    _record_experience = bool(
        (_perm_explicit or experience_store is not None
         or os.environ.get("LAYOUT_POLISH_EXPERIENCE_FILE"))
        and not dry_run and not live)
    _perm_summary = {
        "mode": _perm_mode, "explicit": _perm_explicit,
        "session_id": str(permission_session_id or "unspecified"),
        "recording_enabled": _record_experience,
        "experience": _perm_store.summary(),
    }
    if _perm_mode == "read_only" and (not dry_run or live):
        return {
            "ok": False, "error_code": "PERMISSION_READ_ONLY",
            "error": "未改盘：只读模式零写，拒绝执行修复；"
                     "请以 dry_run 预演，或切换授权更改/自动审查/完全权限",
            "dry_run": dry_run, "live": live, "request_id": request_id,
            "board_count": 0, "boards": [], "permission": _perm_summary,
            "repair_authorization": repair_auth.to_dict(),
        }
    if drc_cli is None:
        drc_cli = opts.pop("drc_cli", None)
    else:
        opts.pop("drc_cli", None)
    if verify_drc and live:
        return {
            "ok": False, "error_code": "DRC_LIVE_UNSUPPORTED",
            "error": "未改盘：live 画布模式不落盘，无法做写回前后原生 DRC 门禁；"
                     "请改用落盘 selective-fix --verify-drc，或去掉 verify_drc "
                     "走画布应用后对账（结果保持 APPLIED_UNVERIFIED）。",
            "dry_run": dry_run, "live": live, "request_id": request_id,
            "board_count": 0, "boards": [],
            "drc_gate": {"available": False, "status": "LIVE_UNSUPPORTED",
                         "passed": False, "rolled_back": False,
                         "before_count": 0, "after_count": 0,
                         "new_count": 0, "resolved_count": 0,
                         "verification_scope": {"drc": "not_verified",
                                                "connectivity": "not_verified",
                                                "electrical_function": "not_verified"}},
        }
    _audit = _pop_audit_opts(opts)
    _prior_auth = _audit.get("authorization") if isinstance(
        _audit.get("authorization"), dict) else {}
    _audit["authorization"] = {
        **_prior_auth,
        "mode": _prior_auth.get("mode") or "explicit_entrypoint",
        "entrypoint": _audit.get("entrypoint", "service"),
        "repair_authorization": repair_auth.to_dict(),
        "layout_gate_approved": bool(layout_gate_approved),
        "layout_gate_approved_hashes": list(layout_gate_approved_hashes),
        "permission": _perm_summary,
        "human_decisions": dict(sorted(_human_decisions.items())),
    }
    keep_partial_success = bool(opts.pop("keep_partial_success", False))
    # P0-3 fail-closed: a disk write without the official format gate is
    # only allowed on explicit opt-in (allow_unvalidated_write), and its
    # per-item status is then downgraded to APPLIED_UNVERIFIED_FORMAT.
    # Missing lceda-pro must never silently degrade to an unvalidated write.
    validation_note = ""
    allow_unvalidated_write = bool(
        allow_unvalidated_write or opts.pop("allow_unvalidated_write", False))
    if not dry_run and not live:
        validate_requested = bool(opts.get("validate", True))
        validator_available = False
        if validate_requested:
            try:
                from layout_polish.bridge.lceda_cli import LcedaCli

                LcedaCli(executable=lceda_bin)  # raises when missing
                validator_available = True
            except Exception:
                validator_available = False
        if not validator_available:
            if not allow_unvalidated_write:
                return {
                    "ok": False,
                    "error_code": "FORMAT_VALIDATOR_UNAVAILABLE",
                    "error": "未改盘：未找到 lceda-pro，无法完成官方 format validate；"
                             "默认拒绝无校验写盘。显式 allow_unvalidated_write"
                             "（CLI: --allow-unvalidated-write）才可继续，结果将降级为未验证。",
                    "dry_run": dry_run, "live": live, "request_id": request_id,
                    "board_count": 0, "boards": [],
                    "notices": ["FORMAT_VALIDATOR_UNAVAILABLE: zero writes"],
                }
            opts["validate"] = False
            validation_note = (
                "显式允许无校验写盘（allow_unvalidated_write）：未做官方 format validate，"
                "逐项状态降级为 APPLIED_UNVERIFIED_FORMAT，不计入 verified"
            )
        else:
            opts["validate"] = True
    name, proj, pcbs, schematic = _resolve_project_models(target)
    if pcbs and (pcb_index is not None or (pcb_title is not None and pcb_title.strip())):
        pcbs = [p for _idx, p in _select_pcbs_for_report(pcbs, pcb_index=pcb_index, pcb_title=pcb_title)]
    _sel_vendor = str(opts.pop("vendor", "rules") or "rules")
    _sel_allow_egress = bool(opts.pop("allow_cloud_egress", False))
    _sel_egress_ids = opts.pop("egress_confirmation_ids", None)
    _sel_egress_ep = str(opts.pop("egress_entrypoint", None) or _audit.get("entrypoint", "service"))
    _sel_consent = opts.pop("consent_store", None)
    _sel_modules = normalize_requested_modules(opts.pop("modules", None))
    _sel_endpoint = None if _sel_vendor.lower() == "rules" else resolve_endpoint(_sel_vendor)
    if _sel_vendor.lower() != "rules" and _sel_endpoint is None:
        raise ValueError(f"未知模型厂商：{_sel_vendor}")
    _sel_endpoint, _sel_egress_info = _egress_gate(
        _sel_endpoint, purpose="audit_semantics", pcbs=pcbs,
        allow_cloud_egress=_sel_allow_egress,
        egress_confirmation_ids=_sel_egress_ids,
        audit_log=_audit.get("log"),
        entrypoint=_sel_egress_ep,
        consent_store=_sel_consent)
    _sel_effective_vendor = _sel_vendor if _sel_endpoint is not None else "rules"
    audit_opts = {
        "max_decouple_mm": max_decouple_mm,
        "max_gnd_via_mm": max_gnd_via_mm,
        "max_skew_mm": max_skew_mm,
        "board_margin_mil": board_margin_mil,
        "endpoint": _sel_endpoint,
        "timeout": timeout,
        "constraint_sheets": constraint_sheets,
        "include_m6": bool(include_m6),
    }
    # Optional pre-collected baseline (the UI flow: list findings -> user
    # picks -> execute against THAT baseline). A list must align with the
    # boards; a single collection only supports single-board projects.
    if baseline is not None and not isinstance(baseline, list):
        if len(pcbs) != 1:
            raise ValueError("传入单个 baseline 只支持单板工程，多板工程请传与板一一对应的 baseline 列表")
        baselines: list[FindingCollection | None] = [baseline]
    elif isinstance(baseline, list):
        if len(baseline) != len(pcbs):
            raise ValueError(f"baseline 列表长度 {len(baseline)} 与板数 {len(pcbs)} 不一致")
        baselines = list(baseline)
    else:
        baselines = [None] * len(pcbs)
    _sel_binding, _sel_refusal = _token_gate(
        "selective-fix", pcbs,
        {
            "finding_ids": sorted(_split_ids(finding_ids)),
            "select_all_fixable": bool(select_all_fixable),
            "skip_ids": sorted(_split_ids(skip_ids)),
            "pcb_index": pcb_index, "pcb_title": pcb_title,
            "vendor": _sel_effective_vendor,
            "audit_opts": {k: v for k, v in audit_opts.items()
                           if k not in ("constraint_sheets", "endpoint")},
            "optimizer_opts": {k: v for k, v in opts.items() if k != "validate"},
            "allow_unvalidated_write": bool(allow_unvalidated_write),
            "keep_partial_success": keep_partial_success,
            "verify_drc": bool(verify_drc),
            "repair_authorization": repair_auth.to_dict(),
            "layout_gate_approved": bool(layout_gate_approved),
            "layout_gate_approved_hashes": list(layout_gate_approved_hashes),
            "permission_mode": _perm_mode,
            "permission_session_id": _perm_summary["session_id"],
            "human_decisions": dict(sorted(_human_decisions.items())),
            "experience_snapshot_hash":
                _perm_summary["experience"]["snapshot_hash"],
            "include_m6": bool(include_m6),
        },
        dry_run=dry_run or live, execution_token=execution_token,
        require_execution_token=require_execution_token and not live,
        expected_fingerprint=expected_fingerprint)
    if _sel_refusal is not None:
        return {"project": name, "dry_run": dry_run, "live": live,
                "request_id": request_id, **_sel_refusal}
    if _sel_modules is not None:
        audit_opts["modules"] = _sel_modules
        audit_opts["_defer_cross_doc"] = True
    _claim_params = {
        "command": "selective-fix",
        "finding_ids": sorted(_split_ids(finding_ids)),
        "skip_ids": sorted(_split_ids(skip_ids)),
        "select_all_fixable": bool(select_all_fixable),
        "keep_partial_success": bool(keep_partial_success),
        "verify_drc": bool(verify_drc),
        "repair_authorization": repair_auth.to_dict(),
        "layout_gate_approved": bool(layout_gate_approved),
        "layout_gate_approved_hashes": list(layout_gate_approved_hashes),
        "permission_mode": _perm_mode,
        "permission_session_id": _perm_summary["session_id"],
        "human_decisions": dict(sorted(_human_decisions.items())),
        "experience_snapshot_hash":
            _perm_summary["experience"]["snapshot_hash"],
        "include_m6": bool(include_m6),
        "pcb_index": pcb_index,
        "pcb_title": pcb_title,
    }
    _gate, _replay, _gref = _enter_disk_write_gate(
        command="selective-fix", pcbs=pcbs, audit=_audit, binding=_sel_binding,
        request_id=request_id, claim_params=_claim_params, execution_token=execution_token,
        finding_ids=_split_ids(finding_ids), lease_holder="selective-fix",
        dry_run=dry_run, live=live, expected_fingerprint=expected_fingerprint,
    )
    if _replay is not None:
        return _replay
    if _gref is not None:
        ref_out = {"project": name, "dry_run": dry_run, "live": live,
                   "request_id": request_id, **_gref}
        return _attach_state_snapshot(
            ref_out, pcbs, entrypoint=str(_audit.get("entrypoint") or "service"),
            audit_log=_audit.get("log"), dry_run=False,
        )
    assert _gate is not None
    _claim = _gate.get("claim")
    _lease = _gate.get("lease")
    _actx = _gate.get("actx")
    # Native DRC baseline, inside the write lease and before any write:
    # explicitly requested verification that cannot produce a complete
    # baseline refuses with zero writes instead of degrading silently.
    _drc_before_snap = None
    if verify_drc and not dry_run and not live:
        _drc_before_snap, _drc_capture_error = _capture_selective_drc(
            target, pcbs, lceda_bin=lceda_bin, drc_cli=drc_cli)
        if _drc_capture_error is not None or not _drc_baseline_complete(_drc_before_snap):
            if _drc_capture_error is not None:
                _gate_status = ("DRC_TIMEOUT" if "Timeout" in _drc_capture_error
                                else "DRC_FAILED")
                _reason = f"原生 DRC 基线采集失败（{_drc_capture_error}）"
                _code = "DRC_UNAVAILABLE"
            elif not getattr(_drc_before_snap, "available", False):
                _gate_status = str(getattr(_drc_before_snap, "status", "OFFLINE_SKIPPED"))
                _reason = (getattr(_drc_before_snap, "offline_reason", None)
                           or getattr(_drc_before_snap, "error", None)
                           or "原生 DRC 不可用（lceda-pro/EDA 客户端未就绪）")
                _code = "DRC_UNAVAILABLE"
            else:
                _gate_status = str(getattr(_drc_before_snap, "status", "INCOMPLETE"))
                _reason = (getattr(_drc_before_snap, "error", None)
                           or f"基线不完整 failedItems={_drc_before_snap.failed_items}, "
                              f"state={_drc_before_snap.state}")
                _code = "DRC_BASELINE_INCOMPLETE"
            refusal = {
                "project": name, "dry_run": False, "live": False,
                "request_id": request_id, "ok": False, "error_code": _code,
                "error": f"未改盘：已显式要求原生 DRC 门禁，但{_reason}；"
                         "默认拒绝无 DRC 基线写盘（fail-closed）。",
                "board_count": 0, "boards": [],
                "drc_gate": _drc_gate_dict(
                    _drc_before_snap, None, passed=False,
                    status=_gate_status, reason=_reason),
                "notices": [f"{_code}: zero writes"],
            }
            final = _audit_finish(_actx, attach_scope(refusal))
            _attach_state_snapshot(
                final, pcbs, entrypoint=str(_audit.get("entrypoint") or "service"),
                audit_log=_audit.get("log"), baseline_fp=_gate["baseline_fp"],
                dry_run=False)
            if _claim is not None:
                _claim.abandon("RELEASED")
            if _lease is not None:
                _lease.release()
            return final
    _txn = None if (dry_run or live) else _transaction_begin(pcbs, request_id)
    try:
        boards = [
            _run_selective_board(
                pcb,
                # Same per-board schematic as list_findings: the baseline,
                # fresh and verify collect_findings calls inside all share
                # this one schematic, so they agree by construction and the
                # precheck never sees a stale-baseline false BLOCKED.
                _board_schematic(proj, pcb) if proj is not None else schematic,
                finding_ids=_split_ids(finding_ids),
                select_all_fixable_flag=select_all_fixable,
                skip_ids=_split_ids(skip_ids),
                dry_run=dry_run,
                live=live,
                request_id=request_id,
                cancel_after=cancel_after,
                cancel_check=cancel_check,
                lceda_bin=lceda_bin,
                audit_opts=audit_opts,
                optimizer_opts=opts,
                format_validation="lceda-pro" if opts.get("validate", True) else "unvalidated-explicit-opt-in",
                validation_note=validation_note,
                baseline_override=baselines[idx],
                verify_drc=verify_drc,
                repair_auth=repair_auth,
                layout_gate_approved=layout_gate_approved,
                layout_gate_approved_hashes=layout_gate_approved_hashes,
                permission_mode=_perm_mode,
                permission_store=_perm_store,
                permission_session_id=_perm_summary["session_id"],
                human_decisions=_human_decisions,
                record_experience=_record_experience,
            )
            for idx, pcb in enumerate(pcbs)
        ]
    except Exception as exc:
        _handle_write_exception(_gate, pcbs, exc)
        if _lease is not None:
            _lease.release()
        raise
    result = {
        "project": name,
        "vendor": _sel_effective_vendor,
        "requested_vendor": _sel_vendor,
        "egress": _sel_egress_info,
        "dry_run": dry_run,
        "live": live,
        "request_id": request_id,
        "board_count": len(boards),
        "boards": boards,
        "repair_authorization": repair_auth.to_dict(),
        "layout_gate_approved_hashes": list(layout_gate_approved_hashes),
        "permission": _perm_summary,
        "notices": [n for n in (_sel_egress_info.get("notice"), validation_note) if n],
    }
    result["ok"] = all(bool(b.get("ok", True)) for b in boards)
    first_error_code = next(
        (str(b.get("error_code")) for b in boards if isinstance(b, dict) and b.get("error_code")),
        None,
    )
    if first_error_code:
        result["error_code"] = first_error_code
    if dry_run or live:
        if verify_drc and dry_run:
            # Preview never writes the original board and never captures
            # DRC; the gate is honestly reported as skipped, not passed.
            result["drc_gate"] = {
                "available": False, "status": "DRY_RUN_SKIPPED",
                "passed": None, "rolled_back": False,
                "before_count": 0, "after_count": 0,
                "new_count": 0, "resolved_count": 0,
                "reason": "dry-run 预演未写原板，跳过写回前后原生 DRC 门禁；"
                          "正式执行需同样带 --verify-drc（绑定执行令牌）。",
                "notices": [],
                "verification_scope": {"drc": "not_verified",
                                       "connectivity": "not_verified",
                                       "electrical_function": "not_verified"},
            }
        if _lease is not None:
            _lease.release()
        preview = _audit_preview(_actx, _attach_execution_token(attach_scope(result, live=live), _sel_binding))
        return _attach_state_snapshot(
            preview, pcbs, entrypoint=str(_audit.get("entrypoint") or "service"),
            audit_log=_audit.get("log"), baseline_fp=_gate["baseline_fp"], dry_run=True,
        )
    try:
        result = _selective_transaction_finish(
            result, _txn, keep_partial_success=keep_partial_success)
        if verify_drc:
            result = _apply_selective_drc_gate(
                result, _txn, before=_drc_before_snap, target=target,
                pcbs=pcbs, lceda_bin=lceda_bin, drc_cli=drc_cli,
                request_id=request_id)
        attach_scope(result)
        if (verify_drc and result.get("ok")
                and (result.get("drc_gate") or {}).get("passed") is True):
            _upgrade_selective_drc_scope(result)
        final = _audit_finish(_actx, result)
        _attach_state_snapshot(
            final, pcbs, entrypoint=str(_audit.get("entrypoint") or "service"),
            audit_log=_audit.get("log"), baseline_fp=_gate["baseline_fp"], dry_run=False,
        )
        if _claim is not None:
            all_precheck_blocked = (
                bool(final.get("boards"))
                and all(bool((b.get("precheck") or {}).get("pcb_changed"))
                        for b in final["boards"] if isinstance(b, dict))
                and not any((b.get("applied_actions") or [])
                            for b in final["boards"] if isinstance(b, dict))
            )
            if (final.get("error_code") == "STATE_UNKNOWN"
                    or (final.get("transaction") or {}).get("state") == "ROLLBACK_FAILED_STATE_UNKNOWN"):
                _claim.abandon("STATE_UNKNOWN")
            elif all_precheck_blocked:
                _claim.abandon("RELEASED")
            else:
                _claim.finish(final)
        return final
    finally:
        if _lease is not None:
            _lease.release()
