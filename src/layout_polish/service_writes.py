"""Deterministic disk write services for silkscreen, pin labels, chamfer and ground vias.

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
    _apply_drc_gate,
    _attach_execution_token,
    _drc_before,
    _egress_gate,
    _pop_audit_opts,
    _resolve_bulk_unvalidated_opt,
    _resolve_project_models,
    _token_gate,
    resolve_pcbs,
)
from layout_polish.service_report import (
    _select_pcbs_for_report,
)

def _enter_disk_write_gate(
    *,
    command: str,
    pcbs: list,
    audit: dict[str, Any],
    binding: dict[str, Any],
    request_id: str | None,
    claim_params: dict[str, Any],
    execution_token: str | None,
    finding_ids: list[str] | None = None,
    lease_holder: str = "bulk",
    dry_run: bool = False,
    live: bool = False,
    expected_fingerprint: str | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    """Enforce expected_fingerprint -> claim -> lease -> audit_begin -> consume_token_nonce without leaks."""
    baseline_fp = fingerprint_paths([p.pcb_path for p in pcbs]) if pcbs else ""
    if dry_run or live:
        _actx, _aref = _audit_begin(
            audit, command, pcbs, request_id=request_id, execution_token=execution_token,
            finding_ids=finding_ids, dry_run=dry_run, live=live, binding=binding,
        )
        return {"actx": _actx, "claim": None, "lease": None, "baseline_fp": baseline_fp}, None, _aref

    fp_refusal = _check_expected_fingerprint(pcbs, expected_fingerprint, dry_run=False)
    if fp_refusal is not None:
        return None, None, fp_refusal

    _claim = None
    _lease_k = _lease_key(pcbs)
    if request_id:
        _params_hash = canonical_hash(claim_params)
        _claim, _existing = claim_request(
            f"{request_id}|{_lease_k}", params_hash=_params_hash, lease_key=_lease_k,
        )
        if _claim is None:
            existing_hash = str((_existing or {}).get("params_hash") or "")
            if existing_hash and existing_hash != _params_hash:
                return None, None, {
                    "ok": False, "error_code": "REQUEST_ID_CONFLICT", "request_id": request_id,
                    "error": f"request_id {request_id} 已被用于不同参数的请求，拒绝跨进程复用",
                    "boards": [], "board_count": 0,
                }
            ex_state = str((_existing or {}).get("state") or "")
            if ex_state == "COMPLETED":
                cached = dict((_existing or {}).get("result") or {})
                cached["idempotent_replay"] = True
                for _b in cached.get("boards") or []:
                    if isinstance(_b, dict):
                        _b["replayed"] = True
                return None, cached, None
            if ex_state == "STATE_UNKNOWN":
                return None, None, {
                    "ok": False, "error_code": "STATE_UNKNOWN", "reconcile_required": True,
                    "request_id": request_id,
                    "error": "相同 request_id 处于 STATE_UNKNOWN，请先对账（reconcile）后再重试",
                    "boards": [], "board_count": 0,
                }
            return None, None, {
                "ok": False, "error_code": "REQUEST_IN_PROGRESS", "request_id": request_id,
                "error": "相同 request_id 已在执行（或状态未知），未重复执行",
                "boards": [], "board_count": 0,
            }

    _lease, _lease_refusal = _acquire_write_lease(pcbs, lease_holder, execution_token)
    if _lease_refusal is not None:
        if _claim is not None:
            _claim.abandon("RELEASED")
        return None, None, _lease_refusal

    _actx, _aref = _audit_begin(
        audit, command, pcbs, request_id=request_id, execution_token=execution_token,
        finding_ids=finding_ids, dry_run=False, live=False, binding=binding,
    )
    if _aref is not None:
        if _claim is not None:
            _claim.abandon("RELEASED")
        _lease.release()
        return None, None, _aref

    if execution_token:
        ok_nonce, code_nonce = consume_token_nonce(
            execution_token, command=command, entrypoint=str(audit.get("entrypoint") or "service"),
        )
        if not ok_nonce:
            if _actx is not None:
                _audit_finish(_actx, {"ok": False, "error_code": code_nonce, "boards": []})
            if _claim is not None:
                _claim.abandon("RELEASED")
            _lease.release()
            return None, None, {
                "ok": False, "error_code": code_nonce,
                "error": "未改盘：执行令牌已使用过（重放拒绝），请重新预演确认。",
                "boards": [], "board_count": 0,
            }

    return {"actx": _actx, "claim": _claim, "lease": _lease, "baseline_fp": baseline_fp}, None, None


def _board_schematic_status(proj, pcb):
    """(schematic, pairing_status) for one board.

    pairing_status: "none" (no schematic), "paired" (own sheet),
    "single-board" (merged == the only sheet), or
    "unpaired-merged-fallback" (multi-board, no paired sheet: model
    resolution would come from another board's components -- P0-5).
    """
    if proj is None or proj.schematic is None:
        return None, "none"
    sheet, _pairing = pair_schematic(pcb, list(proj.schematics or []))
    if sheet is not None:
        return sheet, "paired"
    if len(proj.pcbs) <= 1:
        return proj.schematic, "single-board"
    return proj.schematic, "unpaired-merged-fallback"


def _finish_bulk_write(
    gate: dict[str, Any],
    result: dict[str, Any],
    pcbs: list,
    audit: dict[str, Any],
) -> dict[str, Any]:
    final = _audit_finish(gate["actx"], result)
    _attach_state_snapshot(
        final, pcbs,
        entrypoint=str(audit.get("entrypoint") or "service"),
        audit_log=audit.get("log"),
        baseline_fp=gate["baseline_fp"],
        dry_run=False,
    )
    claim = gate.get("claim")
    if claim is not None:
        if final.get("error_code") in ("STATE_UNKNOWN", "DRC_ROLLBACK_FAILED"):
            claim.abandon("STATE_UNKNOWN")
        else:
            claim.finish(final)
    return final


def _handle_write_exception(gate: dict[str, Any], pcbs: list, exc: Exception) -> None:
    claim = gate.get("claim")
    if claim is not None:
        if isinstance(exc, Epcb2ValidationError):
            claim.abandon("STATE_UNKNOWN" if exc.code == "STATE_UNKNOWN" else "RELEASED")
        else:
            cur_fp = fingerprint_paths([p.pcb_path for p in pcbs]) if pcbs else ""
            claim.abandon("RELEASED" if cur_fp == gate.get("baseline_fp") else "STATE_UNKNOWN")


def run_pin_labels(
    target: str | Path,
    *,
    vendor: str = "rules",
    designators: list[str] | None = None,
    lceda_bin: str | None = None,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
    request_id: str | None = None,
    expected_fingerprint: str | None = None,
    **opts: Any,
) -> dict[str, Any]:
    """M1 `.esch2` + AI semantic header/interface pin silkscreen labeling & safe writeback."""
    name, proj, pcbs, schematic = _resolve_project_models(target)
    if pcbs and (pcb_index is not None or (pcb_title is not None and pcb_title.strip())):
        pcbs = [p for _idx, p in _select_pcbs_for_report(pcbs, pcb_index=pcb_index, pcb_title=pcb_title)]
    endpoint = None if vendor.lower() == "rules" else resolve_endpoint(vendor)
    if vendor.lower() != "rules" and endpoint is None:
        raise ValueError(f"未知模型厂商：{vendor}")
    dry_run = bool(opts.pop("dry_run", False))
    _tok = opts.pop("execution_token", None)
    _drc_cli = opts.pop("drc_cli", None)
    _req = bool(opts.pop("require_execution_token", False))
    _unval_mode, _unval_note = _resolve_bulk_unvalidated_opt(
        opts, dry_run=dry_run, lceda_bin=lceda_bin)
    _allow_egress = bool(opts.pop("allow_cloud_egress", False))
    _egress_ids = opts.pop("egress_confirmation_ids", None)
    _egress_entrypoint = opts.pop("egress_entrypoint", None)
    _consent_store = opts.pop("consent_store", None)
    _audit = _pop_audit_opts(opts)
    endpoint, egress_info = _egress_gate(
        endpoint, purpose="pin_labels", pcbs=pcbs,
        allow_cloud_egress=_allow_egress, egress_confirmation_ids=_egress_ids,
        audit_log=_audit.get("log"),
        entrypoint=_egress_entrypoint or _audit.get("entrypoint", "service"),
        consent_store=_consent_store)
    effective_vendor = vendor if endpoint is not None else "rules"
    _binding, _refusal = _token_gate(
        "pin-labels", pcbs, {"vendor": effective_vendor, "designators": designators, **opts},
        dry_run=dry_run, execution_token=_tok, require_execution_token=_req,
        expected_fingerprint=expected_fingerprint)
    if _refusal is not None:
        return {"project": name, "dry_run": dry_run, **_refusal}
    _outline_refusal = _open_outline_refusal(name, pcbs, dry_run=dry_run)
    if _outline_refusal is not None:
        return _outline_refusal
    _claim_params = {"command": "pin-labels", "vendor": effective_vendor, "designators": designators, "pcb_index": pcb_index, "pcb_title": pcb_title, "opts": dict(opts)}
    _gate, _replay, _gref = _enter_disk_write_gate(
        command="pin-labels", pcbs=pcbs, audit=_audit, binding=_binding,
        request_id=request_id, claim_params=_claim_params, execution_token=_tok,
        lease_holder="bulk", dry_run=dry_run, expected_fingerprint=expected_fingerprint,
    )
    if _replay is not None:
        return _replay
    if _gref is not None:
        return {"project": name, "dry_run": dry_run, **_gref}
    assert _gate is not None
    try:
        _verify_drc = bool(opts.pop("verify_drc", False))
        _drc_before_snap = _drc_before(target, pcbs, verify_drc=_verify_drc,
                                       dry_run=dry_run, lceda_bin=lceda_bin, drc_cli=_drc_cli)
        reports = []
        for pcb in pcbs:
            board_sch, pairing = _board_schematic_status(proj, pcb) if proj is not None else (schematic, "none")
            if pairing == "unpaired-merged-fallback" and not dry_run:
                reports.append({
                    "pcb_title": pcb.title, "schematic_pairing": pairing,
                    "status": "BLOCKED", "error_code": "SCHEMATIC_PAIRING_UNVERIFIED",
                    "error": "多板工程该板未配对到自己的原理图，拒绝用合并原理图写标脚（dry-run 可预览）",
                })
                continue
            rep = generate_pin_labels(
                pcb, board_sch, designators=designators, endpoint=endpoint,
                dry_run=dry_run, lceda_bin=lceda_bin, **opts,
            ).to_dict()
            rep["schematic_pairing"] = pairing
            reports.append(rep)
        result = {
            "project": name,
            "vendor": effective_vendor,
            "requested_vendor": vendor,
            "egress": egress_info,
            "notices": [n for n in (egress_info.get("notice"), _unval_note) if n],
            "has_schematic": schematic is not None,
            "dry_run": dry_run,
            "board_count": len(reports),
            "boards": reports,
        }
        if request_id:
            result["request_id"] = request_id
        if _unval_mode:
            result["format_validation"] = _unval_mode
        if dry_run:
            preview = _audit_preview(_gate["actx"], _attach_execution_token(
                _apply_drc_gate(result, target, pcbs, verify_drc=_verify_drc,
                                dry_run=dry_run, before=_drc_before_snap,
                                lceda_bin=lceda_bin, drc_cli=_drc_cli), _binding))
            return _attach_state_snapshot(
                preview, pcbs, entrypoint=str(_audit.get("entrypoint") or "service"),
                audit_log=_audit.get("log"), baseline_fp=_gate["baseline_fp"], dry_run=True,
            )
        return _finish_bulk_write(
            _gate,
            _apply_drc_gate(
                result, target, pcbs, verify_drc=_verify_drc, dry_run=dry_run,
                before=_drc_before_snap, lceda_bin=lceda_bin, drc_cli=_drc_cli),
            pcbs, _audit,
        )
    except Exception as exc:
        _handle_write_exception(_gate, pcbs, exc)
        raise
    finally:
        if _gate.get("lease") is not None:
            _gate["lease"].release()


def run_silkscreen(
    target: str | Path,
    *,
    lceda_bin: str | None = None,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
    request_id: str | None = None,
    expected_fingerprint: str | None = None,
    **opts: Any,
) -> dict[str, Any]:
    """M1 collision-free silkscreen re-layout (`dry_run=True` previews without touching disk)."""
    name, pcbs = resolve_pcbs(target)
    if pcbs and (pcb_index is not None or (pcb_title is not None and pcb_title.strip())):
        pcbs = [p for _idx, p in _select_pcbs_for_report(pcbs, pcb_index=pcb_index, pcb_title=pcb_title)]
    dry_run = bool(opts.pop("dry_run", False))
    _tok = opts.pop("execution_token", None)
    _drc_cli = opts.pop("drc_cli", None)
    _req = bool(opts.pop("require_execution_token", False))
    _unval_mode, _unval_note = _resolve_bulk_unvalidated_opt(
        opts, dry_run=dry_run, lceda_bin=lceda_bin)
    _audit = _pop_audit_opts(opts)
    _binding, _refusal = _token_gate(
        "silkscreen", pcbs, dict(opts), dry_run=dry_run,
        execution_token=_tok, require_execution_token=_req,
        expected_fingerprint=expected_fingerprint)
    if _refusal is not None:
        return {"project": name, "dry_run": dry_run, **_refusal}
    _outline_refusal = _open_outline_refusal(name, pcbs, dry_run=dry_run)
    if _outline_refusal is not None:
        return _outline_refusal
    _claim_params = {"command": "silkscreen", "pcb_index": pcb_index, "pcb_title": pcb_title, "opts": dict(opts)}
    _gate, _replay, _gref = _enter_disk_write_gate(
        command="silkscreen", pcbs=pcbs, audit=_audit, binding=_binding,
        request_id=request_id, claim_params=_claim_params, execution_token=_tok,
        lease_holder="bulk", dry_run=dry_run, expected_fingerprint=expected_fingerprint,
    )
    if _replay is not None:
        return _replay
    if _gref is not None:
        return {"project": name, "dry_run": dry_run, **_gref}
    assert _gate is not None
    try:
        _verify_drc = bool(opts.pop("verify_drc", False))
        _drc_before_snap = _drc_before(target, pcbs, verify_drc=_verify_drc,
                                       dry_run=dry_run, lceda_bin=lceda_bin, drc_cli=_drc_cli)
        reports = [optimize_silkscreen(pcb, dry_run=dry_run, lceda_bin=lceda_bin, **opts).to_dict() for pcb in pcbs]
        result = {"project": name, "dry_run": dry_run, "board_count": len(reports), "boards": reports}
        if request_id:
            result["request_id"] = request_id
        if _unval_mode:
            result["format_validation"] = _unval_mode
            result["notices"] = [_unval_note]
        if dry_run:
            preview = _audit_preview(_gate["actx"], _attach_execution_token(
                _apply_drc_gate(result, target, pcbs, verify_drc=_verify_drc,
                                dry_run=dry_run, before=_drc_before_snap,
                                lceda_bin=lceda_bin, drc_cli=_drc_cli), _binding))
            return _attach_state_snapshot(
                preview, pcbs, entrypoint=str(_audit.get("entrypoint") or "service"),
                audit_log=_audit.get("log"), baseline_fp=_gate["baseline_fp"], dry_run=True,
            )
        return _finish_bulk_write(
            _gate,
            _apply_drc_gate(
                result, target, pcbs, verify_drc=_verify_drc, dry_run=dry_run,
                before=_drc_before_snap, lceda_bin=lceda_bin, drc_cli=_drc_cli),
            pcbs, _audit,
        )
    except Exception as exc:
        _handle_write_exception(_gate, pcbs, exc)
        raise
    finally:
        if _gate.get("lease") is not None:
            _gate["lease"].release()


def run_chamfer(
    target: str | Path,
    *,
    lceda_bin: str | None = None,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
    request_id: str | None = None,
    expected_fingerprint: str | None = None,
    **opts: Any,
) -> dict[str, Any]:
    """M2 safe 45° chamfer repair (`dry_run=True` previews without touching disk)."""
    name, pcbs = resolve_pcbs(target)
    if pcbs and (pcb_index is not None or (pcb_title is not None and pcb_title.strip())):
        pcbs = [p for _idx, p in _select_pcbs_for_report(pcbs, pcb_index=pcb_index, pcb_title=pcb_title)]
    dry_run = bool(opts.pop("dry_run", False))
    _tok = opts.pop("execution_token", None)
    _drc_cli = opts.pop("drc_cli", None)
    _req = bool(opts.pop("require_execution_token", False))
    _unval_mode, _unval_note = _resolve_bulk_unvalidated_opt(
        opts, dry_run=dry_run, lceda_bin=lceda_bin)
    _audit = _pop_audit_opts(opts)
    _binding, _refusal = _token_gate(
        "chamfer", pcbs, dict(opts), dry_run=dry_run,
        execution_token=_tok, require_execution_token=_req,
        expected_fingerprint=expected_fingerprint)
    if _refusal is not None:
        return {"project": name, "dry_run": dry_run, **_refusal}
    _outline_refusal = _open_outline_refusal(name, pcbs, dry_run=dry_run)
    if _outline_refusal is not None:
        return _outline_refusal
    _claim_params = {"command": "chamfer", "pcb_index": pcb_index, "pcb_title": pcb_title, "opts": dict(opts)}
    _gate, _replay, _gref = _enter_disk_write_gate(
        command="chamfer", pcbs=pcbs, audit=_audit, binding=_binding,
        request_id=request_id, claim_params=_claim_params, execution_token=_tok,
        lease_holder="bulk", dry_run=dry_run, expected_fingerprint=expected_fingerprint,
    )
    if _replay is not None:
        return _replay
    if _gref is not None:
        return {"project": name, "dry_run": dry_run, **_gref}
    assert _gate is not None
    try:
        _verify_drc = bool(opts.pop("verify_drc", False))
        _drc_before_snap = _drc_before(target, pcbs, verify_drc=_verify_drc,
                                       dry_run=dry_run, lceda_bin=lceda_bin, drc_cli=_drc_cli)
        reports = [chamfer_pcb(pcb, dry_run=dry_run, lceda_bin=lceda_bin, **opts).to_dict() for pcb in pcbs]
        result = {"project": name, "dry_run": dry_run, "board_count": len(reports), "boards": reports}
        if request_id:
            result["request_id"] = request_id
        if _unval_mode:
            result["format_validation"] = _unval_mode
            result["notices"] = [_unval_note]
        if dry_run:
            preview = _audit_preview(_gate["actx"], _attach_execution_token(
                _apply_drc_gate(result, target, pcbs, verify_drc=_verify_drc,
                                dry_run=dry_run, before=_drc_before_snap,
                                lceda_bin=lceda_bin, drc_cli=_drc_cli), _binding))
            return _attach_state_snapshot(
                preview, pcbs, entrypoint=str(_audit.get("entrypoint") or "service"),
                audit_log=_audit.get("log"), baseline_fp=_gate["baseline_fp"], dry_run=True,
            )
        return _finish_bulk_write(
            _gate,
            _apply_drc_gate(
                result, target, pcbs, verify_drc=_verify_drc, dry_run=dry_run,
                before=_drc_before_snap, lceda_bin=lceda_bin, drc_cli=_drc_cli),
            pcbs, _audit,
        )
    except Exception as exc:
        _handle_write_exception(_gate, pcbs, exc)
        raise
    finally:
        if _gate.get("lease") is not None:
            _gate["lease"].release()


def run_gnd_vias(
    target: str | Path,
    *,
    lceda_bin: str | None = None,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
    request_id: str | None = None,
    expected_fingerprint: str | None = None,
    **opts: Any,
) -> dict[str, Any]:
    """M3/M5 collision-safe capacitor & power-module GND via placement (`dry_run=True` previews)."""
    name, proj, pcbs, schematic = _resolve_project_models(target)
    if pcbs and (pcb_index is not None or (pcb_title is not None and pcb_title.strip())):
        pcbs = [p for _idx, p in _select_pcbs_for_report(pcbs, pcb_index=pcb_index, pcb_title=pcb_title)]
    dry_run = bool(opts.pop("dry_run", False))
    _tok = opts.pop("execution_token", None)
    _drc_cli = opts.pop("drc_cli", None)
    _req = bool(opts.pop("require_execution_token", False))
    _unval_mode, _unval_note = _resolve_bulk_unvalidated_opt(
        opts, dry_run=dry_run, lceda_bin=lceda_bin)
    _audit = _pop_audit_opts(opts)
    _binding, _refusal = _token_gate(
        "gnd-vias", pcbs, dict(opts),
        dry_run=dry_run, execution_token=_tok, require_execution_token=_req,
        expected_fingerprint=expected_fingerprint)
    if _refusal is not None:
        return {"project": name, "dry_run": dry_run, **_refusal}
    _outline_refusal = _open_outline_refusal(name, pcbs, dry_run=dry_run)
    if _outline_refusal is not None:
        return _outline_refusal
    _claim_params = {"command": "gnd-vias", "pcb_index": pcb_index, "pcb_title": pcb_title, "opts": dict(opts)}
    _gate, _replay, _gref = _enter_disk_write_gate(
        command="gnd-vias", pcbs=pcbs, audit=_audit, binding=_binding,
        request_id=request_id, claim_params=_claim_params, execution_token=_tok,
        lease_holder="bulk", dry_run=dry_run, expected_fingerprint=expected_fingerprint,
    )
    if _replay is not None:
        return _replay
    if _gref is not None:
        return {"project": name, "dry_run": dry_run, **_gref}
    assert _gate is not None
    try:
        _verify_drc = bool(opts.pop("verify_drc", False))
        _drc_before_snap = _drc_before(target, pcbs, verify_drc=_verify_drc,
                                       dry_run=dry_run, lceda_bin=lceda_bin, drc_cli=_drc_cli)
        reports = []
        for pcb in pcbs:
            board_sch, pairing = _board_schematic_status(proj, pcb) if proj is not None else (schematic, "none")
            if pairing == "unpaired-merged-fallback" and not dry_run:
                reports.append({
                    "pcb_title": pcb.title, "schematic_pairing": pairing,
                    "status": "BLOCKED", "error_code": "SCHEMATIC_PAIRING_UNVERIFIED",
                    "error": "多板工程该板未配对到自己的原理图，拒绝用合并原理图加地过孔（dry-run 可预览）",
                })
                continue
            rep = place_gnd_vias(pcb, schematic=board_sch, dry_run=dry_run,
                                 lceda_bin=lceda_bin, **opts).to_dict()
            rep["schematic_pairing"] = pairing
            reports.append(rep)
        result = {"project": name, "dry_run": dry_run, "board_count": len(reports), "boards": reports}
        if request_id:
            result["request_id"] = request_id
        if _unval_mode:
            result["format_validation"] = _unval_mode
            result["notices"] = [_unval_note]
        if dry_run:
            preview = _audit_preview(_gate["actx"], _attach_execution_token(
                _apply_drc_gate(result, target, pcbs, verify_drc=_verify_drc,
                                dry_run=dry_run, before=_drc_before_snap,
                                lceda_bin=lceda_bin, drc_cli=_drc_cli), _binding))
            return _attach_state_snapshot(
                preview, pcbs, entrypoint=str(_audit.get("entrypoint") or "service"),
                audit_log=_audit.get("log"), baseline_fp=_gate["baseline_fp"], dry_run=True,
            )
        return _finish_bulk_write(
            _gate,
            _apply_drc_gate(
                result, target, pcbs, verify_drc=_verify_drc, dry_run=dry_run,
                before=_drc_before_snap, lceda_bin=lceda_bin, drc_cli=_drc_cli),
            pcbs, _audit,
        )
    except Exception as exc:
        _handle_write_exception(_gate, pcbs, exc)
        raise
    finally:
        if _gate.get("lease") is not None:
            _gate["lease"].release()
