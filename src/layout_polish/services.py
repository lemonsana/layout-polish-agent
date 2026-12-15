"""Shared high-level orchestration helpers for LayoutPolish CLI Agent and Skill workflows.

Every function returns a JSON-serialisable ``dict`` built from real `.eprj3` data
and real engine output (no fabricated metrics).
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

REPO_ROOT = Path(__file__).resolve().parents[2]


def _token_gate(command, pcbs, binding_opts, *, dry_run, execution_token,
                require_execution_token, expected_fingerprint: str | None = None):
    """P0-1 binding + gate. Returns (binding, refusal_dict_or_None)."""
    clean_opts = {k: v for k, v in dict(binding_opts).items()
                  if k not in ("validate", "dry_run", "execution_token",
                               "require_execution_token", "expected_fingerprint",
                               "request_id")}
    binding = {
        "kind": command,
        "targets_hash": canonical_hash([str(Path(p.pcb_path).resolve()) for p in pcbs]),
        "fingerprint": fingerprint_paths([p.pcb_path for p in pcbs]),
        "boards": [p.title for p in pcbs],
        "opts": clean_opts,
    }
    if dry_run:
        return binding, None
    if require_execution_token or execution_token:
        if not execution_token:
            return binding, {
                "ok": False, "error_code": "AUTHORIZATION_TOKEN_MISSING",
                "error": "未改盘：执行令牌校验失败（AUTHORIZATION_TOKEN_MISSING）——请先预演确认。",
                "board_count": 0, "boards": [],
            }
        if is_token_nonce_consumed(execution_token):
            return binding, {
                "ok": False, "error_code": "AUTHORIZATION_TOKEN_REPLAYED",
                "error": "未改盘：执行令牌已使用过（重放拒绝），请重新预演确认。",
                "board_count": 0, "boards": [],
            }
    fp_refusal = _check_expected_fingerprint(pcbs, expected_fingerprint, dry_run=False)
    if fp_refusal is not None:
        return binding, fp_refusal
    if require_execution_token or execution_token:
        ok, code = verify_token(execution_token, binding)
        if not ok:
            return binding, {
                "ok": False, "error_code": code,
                "error": f"未改盘：执行令牌校验失败（{code}）——批准的预演与当前工程/参数不一致，请重新预演确认。",
                "board_count": 0, "boards": [],
            }
    return binding, None


def _attach_execution_token(result, binding):
    result_ops_hash = ops_hash(result)
    result["execution_token"] = issue_token(binding, ops_hash=result_ops_hash)
    result["ops_hash"] = result_ops_hash
    if isinstance(binding, dict) and binding.get("fingerprint"):
        result.setdefault("baseline_fingerprint", binding["fingerprint"])
    return result


def _resolve_bulk_unvalidated_opt(
    opts: dict[str, Any],
    *,
    dry_run: bool,
    lceda_bin: str | None,
) -> tuple[str | None, str | None]:
    """Honor explicit ``allow_unvalidated_write=True`` on bulk writeback commands.

    Default ``False`` keeps existing fail-closed ``Epcb2Writer`` rollback +
    ``LCEDA_NOT_FOUND`` behavior unchanged. When ``allow_unvalidated_write=True``
    and ``lceda-pro`` is unavailable, explicitly downgrade validation and return
    ``("unvalidated-explicit-opt-in", notice)``.
    """
    allow_unval = bool(opts.pop("allow_unvalidated_write", False))
    if dry_run or not allow_unval or not opts.get("validate", True):
        return None, None
    try:
        LcedaCli(executable=lceda_bin)
        return None, None
    except Exception:
        opts["validate"] = False
        return (
            "unvalidated-explicit-opt-in",
            "显式允许无校验写盘（allow_unvalidated_write）：未找到 lceda-pro，"
            "未做官方 format validate，结果降级为未验证",
        )


# ---- P1-7 persistent audit log integration -------------------------------
# Entry points (CLI/MCP/server) pass ``audit_log`` (AuditLog | path | True
# for the per-user default) plus ``audit_entrypoint`` /
# ``audit_authorization`` through opts. Direct library calls without an
# audit log stay unaudited (tests, embedding); every shipped entry point
# supplies one. A configured-but-unwritable log refuses the write before
# any disk change (fail-closed); a finish-record failure downgrades the
# result so nothing unaudited is reported verified.

def _pop_audit_opts(opts: dict[str, Any]) -> dict[str, Any]:
    raw = opts.pop("audit_log", None)
    log: AuditLog | None
    if raw is None or raw is False:
        log = None
    elif isinstance(raw, AuditLog):
        log = raw
    elif raw is True:
        log = AuditLog()
    else:
        log = AuditLog(raw)
    return {
        "log": log,
        "entrypoint": str(opts.pop("audit_entrypoint", "service") or "service"),
        "authorization": opts.pop("audit_authorization", None),
    }


def _egress_gate(endpoint, *, purpose: str, pcbs, allow_cloud_egress: bool = False,
                 egress_confirmation_ids=None, audit_log=None,
                 entrypoint: str = "service", consent_store=None):
    """P1-12 gate: (endpoint_or_None, egress_info).

    Unconfirmed non-local egress falls back to offline rules (endpoint
    None) and reports the manifest + reason; it never sends first and
    asks later.  ``audit_log`` may be an AuditLog, True (default log),
    a path, or None (default log for non-local decisions).
    """
    if endpoint is None:
        return None, {"status": "offline_rules", "manifest": None}
    counts = {
        "boards": len(pcbs or []),
        "components": sum(len(getattr(b, "components", {}) or {}) for b in (pcbs or [])),
        "nets": sum(len(getattr(b, "nets", []) or []) for b in (pcbs or [])),
    }
    fingerprint = fingerprint_paths([b.pcb_path for b in (pcbs or [])]) if pcbs else "no-project"
    manifest = manifest_for_endpoint(
        endpoint, purpose=purpose, project_fingerprint=fingerprint, counts=counts)
    if manifest["is_local"]:
        return endpoint, {"status": "loopback", "manifest": manifest,
                          "consent_source": "loopback"}
    log = None
    if isinstance(audit_log, AuditLog):
        log = audit_log
    elif audit_log is True:
        log = AuditLog()
    elif audit_log:
        log = AuditLog(audit_log)
    decision = authorize_egress(
        manifest, explicit=bool(allow_cloud_egress),
        confirmation_ids=egress_confirmation_ids,
        entrypoint=entrypoint, audit_log=log, consent_store=consent_store)
    if decision["allowed"]:
        return authorized_endpoint(endpoint, decision), {
            "status": "authorized", "manifest": manifest,
            "consent_source": decision["consent_source"]}
    return None, {
        "status": "confirmation_required_fallback_rules",
        "manifest": manifest,
        "consent_source": decision["consent_source"],
        "reason": decision["reason"],
        "notice": ("云端数据出境未确认，已回退离线 rules，未发送任何工程数据到 "
                   f"{manifest['destination_origin']}。确认 egress 清单后重试，"
                   "或在 CLI/MCP 显式传 allow_cloud_egress。"),
        **({"audit_error": decision["audit_error"]} if decision.get("audit_error") else {}),
    }


def _audit_boards_before(pcbs) -> list[dict[str, Any]]:
    return [{
        "pcb_title": p.title,
        "pcb_path": str(p.pcb_path),
        "sha256_before": file_sha256(p.pcb_path),
    } for p in pcbs]


def _audit_begin(audit: dict[str, Any], command: str, pcbs, *,
                 request_id: str | None, execution_token: str | None,
                 finding_ids: list[str] | None = None,
                 dry_run: bool = False, live: bool = False,
                 binding: dict[str, Any] | None = None):
    """Append execution_started (or authorization_issued for previews).

    Returns (context_or_None, refusal_or_None)."""
    log: AuditLog | None = audit.get("log")
    if log is None:
        return None, None
    fingerprint = fingerprint_paths([p.pcb_path for p in pcbs])
    stream = project_stream_key([p.pcb_path for p in pcbs])
    ctx = {
        "log": log, "command": command, "fingerprint": fingerprint,
        "project_stream": stream,
        "request_id": request_id or uuid.uuid4().hex,
        "entrypoint": audit.get("entrypoint", "service"),
        "boards_before": _audit_boards_before(pcbs),
        "finding_ids": sorted(finding_ids or []),
        "token_hash": token_hash(execution_token),
        "binding": binding or {},
        "dry_run": dry_run, "live": live,
    }
    authorization = audit.get("authorization") or {
        "mode": "execution_token" if execution_token else "explicit_entrypoint",
        "entrypoint": ctx["entrypoint"],
    }
    ctx["authorization"] = authorization
    if dry_run or live:
        return ctx, None
    try:
        log.prune()
        log.append({
            "event_type": "execution_started",
            "request_id": ctx["request_id"],
            "command": command,
            "entrypoint": ctx["entrypoint"],
            "project_fingerprint": fingerprint,
            "project_stream": stream,
            "finding_ids": ctx["finding_ids"],
            "execution_token_hash": ctx["token_hash"],
            "ops_hash": (binding or {}).get("ops_hash"),
            "human_authorization": authorization,
            "boards_before": ctx["boards_before"],
            "dry_run": dry_run, "live": live,
            "status": "PREVIEW" if (dry_run or live) else "STARTED",
        })
    except AuditLogError as exc:
        return None, {
            "ok": False, "error_code": "AUDIT_LOG_UNAVAILABLE",
            "error": f"未改盘：审计日志不可写，拒绝未审计写操作（{exc}）",
            "board_count": 0, "boards": [],
        }
    return ctx, None


def _board_audit_summary(board: dict[str, Any], before: dict[str, Any]) -> dict[str, Any]:
    wb = board.get("writeback") if isinstance(board.get("writeback"), dict) else {}
    actions = board.get("applied_actions") or board.get("applied") or board.get("placed") or []
    results = board.get("results") or []
    return {
        "pcb_title": board.get("pcb_title") or before.get("pcb_title"),
        "pcb_path": board.get("pcb_path") or before.get("pcb_path"),
        "sha256_before": before.get("sha256_before"),
        "sha256_after": file_sha256(board.get("pcb_path") or before.get("pcb_path") or ""),
        "changed": bool(wb.get("changed")) if wb else None,
        "snapshot_path": wb.get("snapshot_path") or (
            (board.get("snapshot_paths") or [None])[0]),
        "format_validation": board.get("format_validation") or (
            "lceda-pro" if wb.get("validated") else None),
        "format_ok": wb.get("format_ok"),
        "rolled_back": bool(wb.get("rolled_back")) if wb else False,
        "field_diff": actions,
        "results": [
            {k: r.get(k) for k in ("finding_id", "legacy_finding_id", "status", "batch",
                                   "verification_scope", "not_verified")}
            for r in results if isinstance(r, dict)
        ],
        "authorization_violation": bool(board.get("authorization_violation")),
        "ok": board.get("ok"),
        "error_code": board.get("error_code"),
        "status": board.get("status"),
        "transaction_status": board.get("transaction_status"),
        "verification_scope": board.get("verification_scope"),
        "not_verified": board.get("not_verified"),
    }


def _audit_finish(ctx: dict[str, Any] | None, result: dict[str, Any]) -> dict[str, Any]:
    """Append execution_finished; on failure downgrade verified claims."""
    if ctx is None:
        return result
    boards = result.get("boards") or []
    summaries = [
        _board_audit_summary(b, ctx["boards_before"][i] if i < len(ctx["boards_before"]) else {})
        for i, b in enumerate(boards) if isinstance(b, dict)
    ]
    statuses = [r.get("status") for s in summaries for r in s["results"]]
    txn_state = str((result.get("transaction") or {}).get("state") or "")
    has_unverified = any(s in ("APPLIED_UNVERIFIED", "APPLIED_UNVERIFIED_FORMAT") for s in statuses)
    has_applied = any(str(s or "").startswith("APPLIED") for s in statuses)
    has_changed = any(
        s.get("changed") is True
        or (s.get("sha256_before") and s.get("sha256_after")
            and s.get("sha256_before") != s.get("sha256_after"))
        for s in summaries
    ) or bool((result.get("transaction") or {}).get("applied"))
    ok_claim = bool(result.get("ok", True)) and not result.get("error_code")
    if ("STATE_UNKNOWN" in statuses
            or result.get("transaction_status") == "STATE_UNKNOWN"
            or result.get("error_code") in ("STATE_UNKNOWN", "DRC_ROLLBACK_FAILED")
            or txn_state == "ROLLBACK_FAILED_STATE_UNKNOWN"):
        final_status = "STATE_UNKNOWN"
    elif (txn_state == "ROLLED_BACK"
          or result.get("error_code") == "PARTIAL_FAILURE_ROLLED_BACK"
          or bool((result.get("drc_gate") or {}).get("rolled_back"))):
        final_status = "ROLLED_BACK"
    elif (result.get("transaction_status") == "PARTIAL"
          or txn_state in ("PARTIAL_SUCCESS", "PARTIAL_SUCCESS_KEPT")):
        final_status = "PARTIAL"
    elif not ok_claim:
        final_status = "FAILED"
    elif has_unverified and has_changed:
        final_status = "APPLIED_UNVERIFIED_FORMAT"
    elif (statuses and has_applied and has_changed
          and all(s in ("APPLIED_VERIFIED", "SKIPPED", "BLOCKED") for s in statuses)):
        final_status = "APPLIED_VERIFIED"
    elif statuses:
        final_status = "FAILED"
    elif has_changed:
        final_status = "APPLIED_VERIFIED"
    else:
        final_status = "COMPLETED"
    unchanged = [s["pcb_title"] for s in summaries
                 if s["sha256_before"] and s["sha256_before"] == s["sha256_after"]]
    event = {
        "event_type": "execution_finished",
        "request_id": ctx["request_id"],
        "command": ctx["command"],
        "entrypoint": ctx["entrypoint"],
        "project_fingerprint": ctx["fingerprint"],
        "project_stream": ctx["project_stream"],
        "finding_ids": ctx["finding_ids"],
        "execution_token_hash": ctx["token_hash"],
        "ops_hash": result.get("ops_hash") or ctx["binding"].get("ops_hash"),
        "human_authorization": ctx["authorization"],
        "boards": summaries,
        "unchanged_boards": unchanged,
        "snapshot_paths": [s["snapshot_path"] for s in summaries if s["snapshot_path"]],
        "rollback": {
            "rolled_back_boards": [s["pcb_title"] for s in summaries if s["rolled_back"]],
            "transaction_status": result.get("transaction_status"),
            "rollback_result": result.get("rollback_result"),
        },
        "transaction": result.get("transaction"),
        "verification_scope": result.get("verification_scope"),
        "not_verified": result.get("not_verified"),
        "drc_gate": (
            {k: result["drc_gate"].get(k) for k in (
                "available", "status", "passed", "rolled_back",
                "before_count", "after_count", "new_count")}
            if isinstance(result.get("drc_gate"), dict) else None),
        "reconcile_required": final_status == "STATE_UNKNOWN",
        "status": final_status,
        "ok": ok_claim and final_status not in ("FAILED", "STATE_UNKNOWN", "ROLLED_BACK"),
        "error_code": result.get("error_code"),
    }
    result["ok"] = bool(event["ok"])
    try:
        stored = ctx["log"].append(event)
    except AuditLogError as exc:
        result["audit_error"] = str(exc)
        result["ok"] = False
        for board in boards:
            if isinstance(board, dict):
                board["ok"] = False
                for r in board.get("results") or []:
                    if isinstance(r, dict) and r.get("status") == "APPLIED_VERIFIED":
                        r["status"] = "APPLIED_UNVERIFIED"
                        r["detail"] = (str(r.get("detail") or "")
                                       + "；审计日志写入失败，未审计结果不计入 verified")
        return result
    result["audit"] = {
        "request_id": ctx["request_id"],
        "project_fingerprint": ctx["fingerprint"],
        "project_stream": ctx["project_stream"],
        "log_path": str(ctx["log"].path_for(ctx["fingerprint"])),
        "event_hash": stored.get("event_hash"),
        "stream_seq": stored.get("stream_seq"),
    }
    return result


def _audit_preview(ctx: dict[str, Any] | None, result: dict[str, Any]) -> dict[str, Any]:
    """Record the issued token hash + ops hash for a preview."""
    if ctx is None:
        return result
    try:
        ctx["log"].append({
            "event_type": "authorization_issued",
            "request_id": ctx["request_id"],
            "command": ctx["command"],
            "entrypoint": ctx["entrypoint"],
            "project_fingerprint": ctx["fingerprint"],
            "project_stream": ctx["project_stream"],
            "finding_ids": ctx["finding_ids"],
            "execution_token_hash": token_hash(result.get("execution_token")),
            "ops_hash": result.get("ops_hash"),
            "human_authorization": ctx["authorization"],
            "status": "PREVIEW",
        })
    except AuditLogError as exc:
        result["audit_error"] = str(exc)
    result["audit"] = {
        "request_id": ctx["request_id"],
        "project_fingerprint": ctx["fingerprint"],
        "project_stream": ctx["project_stream"],
        "log_path": str(ctx["log"].path_for(ctx["fingerprint"])),
    }
    return result


def run_audit_log(
    action: str = "verify",
    *,
    project: str | Path | None = None,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
    audit_dir: str | Path | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Read-only inspection and hash-chain verification for persistent audit logs."""
    act = (action or "verify").strip().lower()
    if act not in ("list", "show", "verify"):
        raise ValueError(f"不支持的 audit-log 操作：{action}（可选 list / show / verify）")
    log = AuditLog(audit_dir) if audit_dir is not None else AuditLog()
    stream: str | None = None
    if project is not None:
        _name, pcbs = resolve_pcbs(project)
        if pcbs and (pcb_index is not None or (pcb_title is not None and pcb_title.strip())):
            pcbs = [p for _idx, p in _select_pcbs_for_report(pcbs, pcb_index=pcb_index, pcb_title=pcb_title)]
        stream = project_stream_key([p.pcb_path for p in pcbs])
    if act == "list":
        shards = log.list_logs()
        if stream is not None:
            shards = [s for s in shards if stream in s["project_streams"]]
        return {
            "ok": all(s["chain_ok"] for s in shards),
            "action": "list",
            "audit_dir": str(log.base_dir),
            "project_stream": stream,
            "shard_count": len(shards),
            "shards": shards,
        }
    if act == "show":
        if stream is not None:
            events = log.read_project_history(stream)
            verdict = log.verify_project_chain(stream)
            return {
                "ok": verdict["ok"],
                "action": "show",
                "audit_dir": str(log.base_dir),
                "project_stream": stream,
                "total_events": len(events),
                "events": events[-max(1, int(limit)):],
                "verification": verdict,
            }
        all_events: list[dict[str, Any]] = []
        for path in log._iter_log_files():
            all_events.extend(log._read_path(path))
        all_events.sort(key=lambda e: float(e.get("at") or 0.0))
        verdict = log.verify_all()
        return {
            "ok": verdict["ok"],
            "action": "show",
            "audit_dir": str(log.base_dir),
            "total_events": len(all_events),
            "events": all_events[-max(1, int(limit)):],
            "verification": verdict,
        }
    if stream is not None:
        verdict = log.verify_project_chain(stream)
        return {"action": "verify", "audit_dir": str(log.base_dir), **verdict}
    return {"action": "verify", **log.verify_all()}



def evaluate_audit_exit_status(report: dict[str, Any], fail_on: str = "none") -> dict[str, Any]:
    """Compute CI gate summary and standardized exit code (0=pass, 1=blocked)."""
    mode = (fail_on or "none").strip().lower()
    if mode not in ("none", "error", "warn"):
        raise ValueError(f"无效的 --fail-on 级别：{fail_on}（可选：none, error, warn）")

    totals = {
        "M1": {"error": 0, "warn": 0},
        "M2": {"error": 0, "warn": 0},
        "M3": {"error": 0, "warn": 0},
        "M4": {"error": 0, "warn": 0},
        "M5": {"error": 0, "warn": 0},
        "M6": {"error": 0, "warn": 0},
        "SCH": {"error": 0, "warn": 0},
        "BOM": {"error": 0, "warn": 0},
        "CORR": {"error": 0, "warn": 0},
        "DS": {"error": 0, "warn": 0},
        "MODULE": {"error": 0, "warn": 0},
        "PARSER": {"error": 0, "warn": 0},
    }

    def _findings_severity(findings: Any) -> tuple[int, int]:
        errors = warns = 0
        for finding in findings or []:
            if not isinstance(finding, dict):
                continue
            severity = str(finding.get("severity", "")).upper()
            cls = str(finding.get("alert_class", "")).upper()
            if severity == "ERROR" or cls == "A":
                errors += 1
            else:
                warns += 1
        return errors, warns

    top_statuses = report.get("module_statuses")
    for board in report.get("boards", []) or []:
        if not isinstance(board, dict):
            continue
        m1 = board.get("M1_silkscreen_audit") or {}
        totals["M1"]["error"] += int(m1.get("pad_overlap_count", 0)) + int(m1.get("out_of_board_count", 0))
        totals["M1"]["warn"] += (
            int(m1.get("silk_overlap_count", 0))
            + int(m1.get("non_standard_angle_count", 0))
            + int(m1.get("undersized_text_count", 0))
        )

        m2 = board.get("M2_right_acute_angles") or {}
        totals["M2"]["error"] += int(m2.get("acute_count", 0))
        totals["M2"]["warn"] += int(m2.get("right_angle_count", 0))

        m3 = board.get("M3_decoupling_audit") or {}
        counts_by_type = m3.get("counts_by_type") or {}
        err_types = {"REVERSED_ORDER", "NO_CAP", "NO_CAP_FOUND", "MISSING_CAP", "UNROUTED"}
        for s in m3.get("samples") or []:
            if isinstance(s, dict) and str(s.get("severity", "")).upper() == "ERROR" and s.get("issue"):
                err_types.add(str(s["issue"]))
        m3_err = sum(int(v) for k, v in counts_by_type.items() if k in err_types)
        m3_total = int(m3.get("issue_count", 0))
        totals["M3"]["error"] += m3_err
        totals["M3"]["warn"] += max(0, m3_total - m3_err)

        m4 = board.get("M4_diff_pair_audit") or {}
        pairs = m4.get("pairs")
        if isinstance(pairs, list) and pairs:
            totals["M4"]["error"] += sum(
                1 for p in pairs if isinstance(p, dict) and str(p.get("status", "")).upper() == "ERROR"
            )
            totals["M4"]["warn"] += sum(
                1
                for p in pairs
                if isinstance(p, dict)
                and (
                    str(p.get("status", "")).upper() in ("WARN", "UNROUTED")
                    or str((p.get("coupling") or {}).get("coupling_status", "")).upper()
                    in ("WARN", "UNROUTED", "UNKNOWN")
                )
            )
        else:
            totals["M4"]["warn"] += int(m4.get("warn_count", 0)) + int(m4.get("coupling_warn_count", 0))

        m5 = board.get("M5_ground_system") or {}
        m5_err = int(m5.get("error_count", 0))
        m5_issues = int(m5.get("issue_count", 0))
        m5_warn = max(0, m5_issues - m5_err)
        if m5_issues == 0 and m5_err == 0:
            m5_warn += len(m5.get("warnings") or [])
        totals["M5"]["error"] += m5_err
        totals["M5"]["warn"] += m5_warn

        m6 = board.get("M6_multilayer") or {}
        m6_err, m6_warn = _findings_severity(m6.get("findings"))
        totals["M6"]["error"] += m6_err
        totals["M6"]["warn"] += m6_warn

        sch = board.get("SCH_schematic_audit") or {}
        totals["SCH"]["error"] += int(sch.get("error_count", 0))
        totals["SCH"]["warn"] += int(sch.get("warn_count", 0))

        bom = board.get("BOM_gate") or {}
        bom_err, bom_warn = _findings_severity(bom.get("findings"))
        totals["BOM"]["error"] += bom_err
        totals["BOM"]["warn"] += bom_warn

        corr = board.get("cross_module") or {}
        totals["CORR"]["warn"] += len(corr.get("conflicts") or [])

        ds_err = ds_warn = 0
        for finding in board.get("findings") or []:
            if not isinstance(finding, dict) or str(finding.get("module", "")).upper() != "DS":
                continue
            severity = str(finding.get("severity", "")).upper()
            cls = str(finding.get("alert_class", "")).upper()
            if severity == "ERROR" or cls == "A":
                ds_err += 1
            else:
                ds_warn += 1
        totals["DS"]["error"] += ds_err
        totals["DS"]["warn"] += ds_warn

        statuses = board.get("module_statuses")
        if isinstance(statuses, dict) and not isinstance(top_statuses, dict):
            for mid, entry in statuses.items():
                status = str((entry or {}).get("status", "")).upper() if isinstance(entry, dict) else str(entry or "").upper()
                if status in ("FAILED", "TIMED_OUT", "MISSING_DEPENDENCY"):
                    totals["MODULE"]["error"] += 1

        parse_loss = board.get("parse_loss")
        if isinstance(parse_loss, dict) and parse_loss:
            critical = int(parse_loss.get("critical_loss_count") or 0)
            totals["PARSER"]["error"] += critical
            entries = parse_loss.get("entries") or []
            noncritical = sum(
                int(e.get("count") or 0)
                for e in entries
                if isinstance(e, dict) and not e.get("critical")
            )
            if noncritical:
                totals["PARSER"]["warn"] += noncritical
            elif not entries and parse_loss.get("warnings"):
                totals["PARSER"]["warn"] += len(parse_loss.get("warnings") or [])

    if isinstance(top_statuses, dict):
        for mid, entry in top_statuses.items():
            status = str((entry or {}).get("status", "")).upper() if isinstance(entry, dict) else str(entry or "").upper()
            if status in ("FAILED", "TIMED_OUT", "MISSING_DEPENDENCY"):
                totals["MODULE"]["error"] += 1

    total_errors = sum(v["error"] for v in totals.values())
    total_warns = sum(v["warn"] for v in totals.values())
    blocked = (mode == "error" and total_errors > 0) or (mode == "warn" and (total_errors + total_warns) > 0)
    return {
        "fail_on": mode,
        "passed": not blocked,
        "exit_code": 1 if blocked else 0,
        "error_count": total_errors,
        "warn_count": total_warns,
        "by_module": totals,
    }



# ---- Stage 2c native DRC gate -------------------------------------------
# Opt-in per write command (verify_drc).  Runs only inside the existing
# token-gated, audited, leased write paths below: the token gate and
# audit-begin happen first, the pre-write snapshot is captured on an
# isolated temp copy, and a failing gate restores the writeback
# snapshots (SHA-256 verified) before audit-finish records the outcome.
# A pass upgrades exactly one verification-scope item (drc); it never
# claims connectivity/electrical verification.

def _drc_before(target, pcbs, *, verify_drc, dry_run, lceda_bin, drc_cli):
    if not verify_drc or dry_run:
        return None
    return capture_drc_snapshot(
        target, cli=drc_cli, lceda_bin=lceda_bin,
        pcb_names=[p.title for p in pcbs if p.title] or None,
        rebuild_pours=False)


def _upgrade_drc_scope(result: dict[str, Any]) -> None:
    for scope in [result.get("verification_scope")] + [
            b.get("verification_scope") for b in result.get("boards") or []
            if isinstance(b, dict)]:
        if not isinstance(scope, dict):
            continue
        scope["levels"]["drc"] = "verified"
        scope["verified"] = [k for k, v in scope["levels"].items() if v == "verified"]
        scope["not_verified"] = [k for k, v in scope["levels"].items() if v != "verified"]
        scope["note"] = (
            "原生 DRC 门禁已验证写回未新增违例；连通性/电气功能未经验证，"
            "不得作为投板签核")
    result["not_verified"] = result["verification_scope"]["not_verified"]
    for b in result.get("boards") or []:
        if isinstance(b, dict) and isinstance(b.get("verification_scope"), dict):
            b["not_verified"] = b["verification_scope"]["not_verified"]


def _apply_drc_gate(result, target, pcbs, *, verify_drc, dry_run, before,
                    lceda_bin, drc_cli):
    """Attach scope, run the DRC gate, roll back on failure. Returns result."""
    if not verify_drc:
        return attach_scope(result)
    if dry_run:
        gate = {
            "available": False, "status": "DRY_RUN_SKIPPED", "passed": None,
            "rolled_back": False, "before_count": 0, "after_count": 0,
            "new_count": 0, "resolved_count": 0,
            "reason": "dry-run 未改盘，跳过写回前后原生 DRC 门禁。",
            "notices": [],
            "verification_scope": {"drc": "not_verified",
                                   "connectivity": "not_verified",
                                   "electrical_function": "not_verified"},
        }
        result["drc_gate"] = gate
        return attach_scope(result)
    if before is None or not before.available:
        result["drc_gate"] = compare_drc_snapshots(before, None).to_dict()
        return attach_scope(result)
    changed = [b for b in result.get("boards") or []
               if isinstance(b, dict) and isinstance(b.get("writeback"), dict)
               and b["writeback"].get("changed")]
    if not changed:
        result["drc_gate"] = compare_drc_snapshots(before, before).to_dict()
        attach_scope(result)
        if result["drc_gate"]["passed"]:
            _upgrade_drc_scope(result)
        return result
    need_rebuild = any(
        bool(b["writeback"].get("rebuild_pour_recommended"))
        or bool(b.get("rebuild_pour_required")) for b in changed)
    after = capture_drc_snapshot(
        target, cli=drc_cli, lceda_bin=lceda_bin,
        pcb_names=[p.title for p in pcbs if p.title] or None,
        rebuild_pours=need_rebuild)
    gate = compare_drc_snapshots(before, after)
    if gate.passed is False:
        rollback_ok = True
        for b in changed:
            wb = b["writeback"]
            snap_p, pcb_p = wb.get("snapshot_path"), wb.get("pcb_path")
            if snap_p and pcb_p:
                try:
                    restore_snapshot(Path(snap_p), Path(pcb_p))
                    wb["rolled_back"] = True
                    wb["rollback_sha256_verified"] = (
                        file_sha256(pcb_p) == file_sha256(snap_p))
                    rollback_ok = rollback_ok and wb["rollback_sha256_verified"]
                except OSError as exc:
                    wb["rolled_back"] = False
                    wb["rollback_error"] = str(exc)
                    rollback_ok = False
        gate.rolled_back = rollback_ok
        result["ok"] = False
        result["error_code"] = ("DRC_GATE_FAILED" if rollback_ok
                                else "DRC_ROLLBACK_FAILED")
        if not rollback_ok:
            result["transaction_status"] = "STATE_UNKNOWN"
    result["drc_gate"] = gate.to_dict()
    attach_scope(result)
    if gate.passed:
        _upgrade_drc_scope(result)
    return result


def _m5_diff_nets(pcb: PcbModel, schematic: SchematicModel | None, audit: DiffPairAuditResult) -> set[str]:
    """Accepted M4 model additions/exclusions must not change M5 gap thresholds."""
    if any(row.get("decision") == "accepted" for row in audit.semantic_adjudications):
        audit = audit_diff_pairs(pcb, schematic=schematic, endpoint=None)
    return {net for pair in audit.pairs for net in (pair.pos_net, pair.neg_net)}


def resolve_pcbs(target: str | Path) -> tuple[str, list[PcbModel]]:
    """Accept an `.eprj3` directory / `.eprj3` file / single `.epcb2` and return `(name, pcbs)`."""
    name, pcbs, _sch = resolve_project_models(target)
    return name, pcbs


def resolve_project_models(target: str | Path) -> tuple[str, list[PcbModel], SchematicModel | None]:
    """Accept `.eprj3` directory / `.eprj3` file / `.epcb2` (or `.epcb2.bak`) and return `(name, pcbs, schematic)`."""
    name, _proj, pcbs, schematic = _resolve_project_models(target)
    return name, pcbs, schematic


def _resolve_project_models(
    target: str | Path,
) -> tuple[str, Eprj3Project | None, list[PcbModel], SchematicModel | None]:
    """Like :func:`resolve_project_models` but also returns the loaded project.

    Callers that audit per board need the project object to resolve each
    board's own schematic sheet (:func:`_board_schematic`) instead of the
    merged one. A single ``.epcb2`` target has no project (``None``) and no
    schematic.
    """
    path = Path(target)
    lower_name = path.name.lower()
    if path.is_file() and (lower_name.endswith(".epcb2") or lower_name.endswith(".epcb2.bak")):
        return path.stem, None, [load_pcb_file(path)], None
    proj = load_eprj3_project(path)
    return proj.name, proj, proj.pcbs, proj.schematic


def _validate_role_overrides_arg(role_overrides: Any) -> Any:
    """Validate an explicit ``role_overrides`` path/object early (fail loudly)."""
    if role_overrides is None or isinstance(role_overrides, RoleOverrideFile):
        return role_overrides
    if isinstance(role_overrides, (str, Path)):
        # Syntax/existence check upfront; per-board stackup layer validation runs
        # inside resolve_multilayer_context for each board's own stackup.
        load_role_overrides(role_overrides, stackup=None)
        return Path(role_overrides)
    raise TypeError(
        f"role_overrides must be a RoleOverrideFile, a path or None, got {type(role_overrides).__name__}"
    )


def _build_m6_multilayer_summary(
    pcb: PcbModel,
    *,
    mcfg: MultilayerConfig,
    role_table: Any,
    dispatch: Any,
    return_risks: list[Any] | None = None,
    topo: Any = None,
    stitch: Any = None,
) -> dict[str, Any]:
    """Build M6_multilayer summary (layer_roles, cross_layer, stitching, unified Findings)."""
    topo = topo if topo is not None else build_cross_layer_topology(pcb, role_table=role_table, config=mcfg)
    stitch = stitch if stitch is not None else assess_layer_change_stitching(pcb, topo, role_table=role_table, config=mcfg)
    dom = board_domain(pcb)
    m6_findings = finalize_finding_ids(
        project_m6_findings(
            role_table=role_table,
            stitching_report=stitch,
            return_risks=return_risks,
            pcb=pcb,
            domain=dom,
        )
    )
    non_intact = [a.to_dict() for a in stitch.assessments if a.verdict != "A"]
    return {
        "dispatch": dispatch.to_dict(),
        "layer_roles": {
            "declared_layer_count": role_table.declared_layer_count,
            "declared_copper_layers": role_table.declared_copper_layers,
            "stackup_status": role_table.stackup_status,
            "layers": {str(lid): e.to_dict() for lid, e in sorted(role_table.layers.items())},
            "reference_map": {str(lid): refs for lid, refs in sorted(role_table.reference_map.items())},
            "role_disagreements": [d.to_dict() for d in role_table.role_disagreements],
            "unknown_layers": [lid for lid, e in sorted(role_table.layers.items()) if e.role == "UNKNOWN"],
            "notes": list(role_table.notes),
        },
        "cross_layer": {
            "support_status": topo.support_status,
            "summary": dict(topo.summary),
            "event_count": len(topo.events),
            "via_count": len(topo.via_spans),
            "notes": list(topo.notes),
        },
        "stitching": {
            "window_mm": stitch.window_mm,
            "summary": dict(stitch.summary),
            "non_intact_count": len(non_intact),
            "assessments": non_intact[:50],
            "notes": list(stitch.notes),
        },
        "findings": [f.to_dict() for f in m6_findings],
        "alert_counts": alert_counts(m6_findings),
    }


def _build_modular_board_summary(
    proj: Eprj3Project,
    pcb: PcbModel,
    req_mods: list[str],
    *,
    max_decouple_mm: float,
    max_gnd_via_mm: float,
    max_skew_mm: float | None,
    board_margin_mil: float,
    endpoint: Any,
    timeout: int,
    constraint_sheets: ConstraintSheetStore | None,
    eff_sheets: ConstraintSheetStore | None,
    mcfg: MultilayerConfig | None,
    ov_arg: RoleOverrideFile | None,
    user_constraints: Any,
    resolution_log: Any,
    aggregate: bool,
) -> dict[str, Any]:
    """Run only the requested modules on one board and attach explicit module_statuses."""
    board_sch = _board_schematic(proj, pcb)
    need_ml = ("M6" in req_mods) or (mcfg is not None) or (ov_arg is not None)
    board_mcfg = board_role_table = board_dispatch = None
    if need_ml:
        board_mcfg, board_role_table, board_dispatch = resolve_multilayer_context(
            pcb, config=mcfg, role_overrides=ov_arg,
        )
    layer_count = max(
        len(pcb.active_copper_layers),
        len(getattr(pcb, "declared_layer_roles", {}) or {}),
        (board_role_table.declared_layer_count or 0) if board_role_table is not None else 0,
    )
    mod_res = resolve_requested_modules(
        req_mods,
        has_pcb=True,
        has_schematic=(board_sch is not None),
        layer_count=layer_count,
        has_constraint_sheets=(eff_sheets is not None),
        include_m6=("M6" in req_mods),
        aggregate=bool(aggregate),
        multilayer_override=bool(mcfg is not None or ov_arg is not None),
    )

    def _exec_mod(mid: str, fn: Any) -> Any:
        t0 = time.perf_counter()
        try:
            val = fn()
        except (TimeoutError, subprocess.TimeoutExpired) as exc:
            mod_res.mark_failed(mid, exc, timed_out=True, elapsed_ms=round((time.perf_counter() - t0) * 1000))
            return None
        except Exception as exc:
            mod_res.mark_failed(mid, exc, timed_out=False, elapsed_ms=round((time.perf_counter() - t0) * 1000))
            return None
        mod_res.mark_executed(mid, elapsed_ms=round((time.perf_counter() - t0) * 1000))
        return val

    ds_active = eff_sheets if mod_res.is_enabled("DS") else None
    comp_models, sch_values = _schematic_model_maps(board_sch, ds_active)
    silk = _exec_mod("M1", lambda: audit_silkscreen(pcb, board_margin_mil=board_margin_mil)) if mod_res.is_enabled("M1") else None
    angles = _exec_mod("M2", lambda: check_right_angles(pcb)) if mod_res.is_enabled("M2") else None
    decouple = _exec_mod("M3", lambda: audit_decoupling(
        pcb, max_dist_mm=max_decouple_mm, max_gnd_via_dist_mm=max_gnd_via_mm,
        constraint_sheets=ds_active, component_models=comp_models, schematic_values=sch_values,
        multilayer_config=mcfg, role_table=board_role_table,
    )) if mod_res.is_enabled("M3") else None
    diff_audit = _exec_mod("M4", lambda: audit_diff_pairs(
        pcb, schematic=board_sch, warn_skew_mm=max_skew_mm, endpoint=endpoint,
        timeout=timeout, multilayer_config=mcfg, role_table=board_role_table,
    )) if mod_res.is_enabled("M4") else None
    diff_nets = _m5_diff_nets(pcb, board_sch, diff_audit) if diff_audit is not None else set()
    gnd = _exec_mod("M5", lambda: check_ground_system(
        pcb, board_sch, diff_pair_nets=diff_nets if mod_res.is_enabled("M4") else None,
        endpoint=endpoint, timeout=timeout, constraint_sheets=ds_active,
        multilayer_config=board_mcfg, role_table=board_role_table, role_overrides=ov_arg,
    )) if mod_res.is_enabled("M5") else None

    board_summary: dict[str, Any] = {
        "pcb_title": pcb.title,
        "stats": {
            "components": len(pcb.components), "tracks": len(pcb.tracks),
            "vias": len(pcb.vias), "pours": len(pcb.pours), "nets": len(pcb.nets),
        },
        "M1_silkscreen_audit": silk.to_dict() if silk is not None else {
            "status": mod_res.statuses["M1"]["status"], "skipped": True,
            "total_conflict_count": 0, "total_issue_count": 0,
        },
        "M2_right_acute_angles": ({
            "total": len(angles), "acute_count": sum(1 for a in angles if a.severity == "ACUTE"),
            "right_angle_count": sum(1 for a in angles if a.severity == "RIGHT_ANGLE"),
            "chamferable_count": sum(1 for a in angles if not a.is_branch),
            "branch_acute_count": sum(1 for a in angles if a.is_branch),
            "samples": [a.to_dict() for a in angles[:10]],
        } if angles is not None else {
            "status": mod_res.statuses["M2"]["status"], "skipped": True,
            "total": 0, "acute_count": 0, "right_angle_count": 0,
            "chamferable_count": 0, "branch_acute_count": 0, "samples": [],
        }),
        "M3_decoupling_audit": decouple.to_dict() if decouple is not None else {
            "status": mod_res.statuses["M3"]["status"], "skipped": True,
            "issue_count": 0, "counts_by_type": {}, "samples": [],
        },
        "M4_diff_pairs": [d.to_dict() for d in diff_audit.pairs] if diff_audit is not None else [],
        "M4_diff_pair_audit": diff_audit.to_dict() if diff_audit is not None else {
            "status": mod_res.statuses["M4"]["status"], "skipped": True, "pairs": [],
        },
        "M5_ground_system": gnd.to_dict() if gnd is not None else {
            "status": mod_res.statuses["M5"]["status"], "skipped": True,
            "warnings": [], "issues": [], "power_modules": [], "split_crossings": [], "domain_mixing": [],
        },
        "parse_loss": pcb.parse_loss or None,
        "parse_coverage_pct": (pcb.parse_loss or {}).get("parse_coverage_pct"),
        "board_outline_status": pcb.board_outline_status,
        "degradation": pcb.degradation.to_dict() if pcb.degradation.degraded else None,
    }
    topo = stitch = None
    if mod_res.is_enabled("M6") and board_role_table is not None and board_dispatch is not None:
        def _run_m6() -> dict[str, Any]:
            nonlocal topo, stitch
            topo = build_cross_layer_topology(pcb, role_table=board_role_table, config=board_mcfg)
            stitch = assess_layer_change_stitching(pcb, topo, role_table=board_role_table, config=board_mcfg)
            rrs = [m.return_risk for m in gnd.power_modules if m.return_risk] if gnd is not None else []
            return _build_m6_multilayer_summary(
                pcb, mcfg=board_mcfg, role_table=board_role_table,
                dispatch=board_dispatch, return_risks=rrs, topo=topo, stitch=stitch,
            )
        m6_sum = _exec_mod("M6", _run_m6)
        if m6_sum is not None:
            board_summary["M6_multilayer"] = m6_sum
    if mod_res.is_enabled("SCH"):
        sch_rep = _exec_mod("SCH", lambda: audit_schematic(board_sch, pcb, project_name=proj.name))
        if sch_rep is not None:
            board_summary["SCH_schematic_audit"] = sch_rep.to_dict()
    if mod_res.is_enabled("BOM"):
        proj_dir = proj.manifest_path.parent if proj.manifest_path else Path(".")
        bom_rep = _exec_mod("BOM", lambda: audit_bom_gate(pcb, board_sch, project_name=proj.name, project_dir=proj_dir))
        if bom_rep is not None:
            board_summary["BOM_gate"] = bom_rep.to_dict()
    if mod_res.is_enabled("DS"):
        if (
            mod_res.statuses.get("M3", {}).get("status") == EXECUTED
            or mod_res.statuses.get("M5", {}).get("status") == EXECUTED
        ):
            mod_res.mark_executed("DS")
        else:
            _exec_mod("DS", lambda: collect_findings(
                pcb, board_sch, modules=["DS"], constraint_sheets=constraint_sheets,
                user_constraints=user_constraints, resolution_log=resolution_log,
            ))
    if mod_res.is_enabled("CORR"):
        def _run_corr() -> dict[str, Any]:
            agg_mods = [m for m in req_mods if m in ("M1", "M2", "M3", "M4", "M5", "M6", "DS")]
            if agg_mods:
                coll_agg = collect_findings(
                    pcb, board_sch, max_decouple_mm=max_decouple_mm, max_gnd_via_mm=max_gnd_via_mm,
                    max_skew_mm=max_skew_mm, board_margin_mil=board_margin_mil, endpoint=endpoint,
                    timeout=timeout, constraint_sheets=constraint_sheets, multilayer_config=mcfg,
                    role_overrides=ov_arg, user_constraints=user_constraints, resolution_log=resolution_log,
                    modules=agg_mods, _defer_cross_doc=True, silk_audit=silk, angles=angles,
                    decouple_audit=decouple, diff_audit=diff_audit, ground_audit=gnd,
                )
                corr_findings = coll_agg.findings
            else:
                corr_findings = []
            return aggregate_findings(
                corr_findings, pcb=pcb, role_table=board_role_table, topology=topo,
                stitching_report=stitch, diff_audit=diff_audit, decouple_audit=decouple,
                ground_audit=gnd, schematic=board_sch, constraint_sheets=ds_active,
            ).to_dict()
        cm = _exec_mod("CORR", _run_corr)
        if cm is not None:
            board_summary["cross_module"] = cm
    recs = build_board_recommendations(board_summary)
    if any(mod_res.statuses[m]["status"] != EXECUTED for m in ("M1", "M2", "M3", "M4", "M5")):
        recs = [r for r in recs if r.get("id") != "run_validate"]
    board_summary["recommendations"] = recs
    board_summary["module_statuses"] = copy.deepcopy(mod_res.statuses)
    return board_summary


def build_audit_report(
    project: str | Path,
    *,
    max_decouple_mm: float = 5.0,
    max_gnd_via_mm: float = 3.0,
    max_skew_mm: float | None = None,
    board_margin_mil: float = 8.0,
    vendor: str = "rules",
    timeout: int = 35,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
    constraint_sheets: ConstraintSheetStore | None = None,
    multilayer_config: MultilayerConfig | str | Path | None = None,
    role_overrides: RoleOverrideFile | str | Path | None = None,
    user_constraints: Any = None,
    resolution_log: Any = None,
    allow_cloud_egress: bool = False,
    egress_confirmation_ids: Any = None,
    audit_log: Any = None,
    egress_entrypoint: str = "service",
    consent_store: Any = None,
    aggregate: bool = False,
    modules: Any = None,
) -> dict[str, Any]:
    """Run the read-only 4+1 audit (M1 silkscreen scan + M2..M5 checkers + M6 on 4+ layers)."""
    proj = load_eprj3_project(project)
    return build_audit_report_for_project(
        proj,
        max_decouple_mm=max_decouple_mm,
        max_gnd_via_mm=max_gnd_via_mm,
        max_skew_mm=max_skew_mm,
        board_margin_mil=board_margin_mil,
        vendor=vendor,
        timeout=timeout,
        pcb_index=pcb_index,
        pcb_title=pcb_title,
        constraint_sheets=constraint_sheets,
        multilayer_config=multilayer_config,
        role_overrides=role_overrides,
        user_constraints=user_constraints,
        resolution_log=resolution_log,
        allow_cloud_egress=allow_cloud_egress,
        egress_confirmation_ids=egress_confirmation_ids,
        audit_log=audit_log,
        egress_entrypoint=egress_entrypoint,
        consent_store=consent_store,
        aggregate=aggregate,
        modules=modules,
    )


def build_audit_report_for_project(
    proj: Eprj3Project,
    *,
    max_decouple_mm: float = 5.0,
    max_gnd_via_mm: float = 3.0,
    max_skew_mm: float | None = None,
    board_margin_mil: float = 8.0,
    vendor: str = "rules",
    timeout: int = 35,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
    constraint_sheets: ConstraintSheetStore | None = None,
    multilayer_config: MultilayerConfig | str | Path | None = None,
    role_overrides: RoleOverrideFile | str | Path | None = None,
    user_constraints: Any = None,
    resolution_log: Any = None,
    allow_cloud_egress: bool = False,
    egress_confirmation_ids: Any = None,
    audit_log: Any = None,
    egress_entrypoint: str = "service",
    consent_store: Any = None,
    aggregate: bool = False,
    modules: Any = None,
) -> dict[str, Any]:
    """Same 4+1 audit as :func:`build_audit_report`, but reuses an already-loaded project.

    Lets callers that already parsed the project (e.g. the fixed eval suite,
    which audits the same boards for several cases) skip the redundant
    re-parse + re-load of the `.eprj3` directory.
    """
    endpoint = None if vendor.lower() == "rules" else resolve_endpoint(vendor)
    if vendor.lower() != "rules" and endpoint is None:
        raise ValueError(f"未知模型厂商：{vendor}")
    endpoint, egress_info = _egress_gate(
        endpoint, purpose="audit_semantics", pcbs=proj.pcbs,
        allow_cloud_egress=allow_cloud_egress,
        egress_confirmation_ids=egress_confirmation_ids,
        audit_log=audit_log, entrypoint=egress_entrypoint,
        consent_store=consent_store)
    mcfg = _resolve_multilayer_config_arg(multilayer_config)
    ov_arg = _validate_role_overrides_arg(role_overrides)
    res_ctx = build_constraint_resolution_context(
        constraint_sheets,
        user_constraints=user_constraints,
        resolution_log=resolution_log,
    )
    eff_sheets = (
        constraint_sheets.with_resolution_context(res_ctx)
        if (constraint_sheets is not None and res_ctx is not None)
        else constraint_sheets
    )
    if res_ctx is not None:
        go = res_ctx.generic_overrides
        if "m3_max_decouple_mm" in go and max_decouple_mm == 5.0:
            max_decouple_mm = go["m3_max_decouple_mm"]
        if "m3_max_gnd_via_mm" in go and max_gnd_via_mm == 3.0:
            max_gnd_via_mm = go["m3_max_gnd_via_mm"]
        if "m4_max_skew_mm" in go and max_skew_mm is None:
            max_skew_mm = go["m4_max_skew_mm"]
    target_pcbs = (
        [p for _idx, p in _select_pcbs_for_report(proj.pcbs, pcb_index=pcb_index, pcb_title=pcb_title)]
        if proj.pcbs and (pcb_index is not None or (pcb_title is not None and pcb_title.strip()))
        else list(proj.pcbs)
    )
    report: dict[str, Any] = {
        "project": proj.name,
        "manifest": str(proj.manifest_path),
        "pcb_count": len(proj.pcbs),
        "schematic_count": len(proj.schematics),
        "schematic_stats": proj.schematic.stats() if proj.schematic is not None else None,
        "boards": [],
        "egress": egress_info,
        "notices": [egress_info["notice"]] if egress_info.get("notice") else [],
    }
    req_mods = normalize_requested_modules(modules)
    board_statuses_all: list[dict[str, dict[str, Any]]] = []
    if res_ctx is not None:
        report["constraint_resolutions"] = res_ctx.summary()
    for pcb in target_pcbs:
        if req_mods is not None:
            bs = _build_modular_board_summary(
                proj, pcb, req_mods,
                max_decouple_mm=max_decouple_mm, max_gnd_via_mm=max_gnd_via_mm,
                max_skew_mm=max_skew_mm, board_margin_mil=board_margin_mil,
                endpoint=endpoint, timeout=timeout,
                constraint_sheets=constraint_sheets, eff_sheets=eff_sheets,
                mcfg=mcfg, ov_arg=ov_arg, user_constraints=user_constraints,
                resolution_log=resolution_log, aggregate=bool(aggregate),
            )
            board_statuses_all.append(bs["module_statuses"])
            report["boards"].append(bs)
            continue
        board_mcfg, board_role_table, board_dispatch = resolve_multilayer_context(
            pcb, config=mcfg, role_overrides=ov_arg,
        )
        silk = audit_silkscreen(pcb, board_margin_mil=board_margin_mil)
        angles = check_right_angles(pcb)
        # Per-board schematic (onsite pipeline pairing): multi-board
        # projects repeat designators across boards (main-board U1 is
        # AT7456E, top-board U1 is ME6210), and the merged schematic keeps
        # only the first sheet's component -- so model resolution, and the
        # M3/M5 datasheet checks built on it, would use the wrong chip.
        # _board_schematic falls back to the merged schematic when the
        # board does not pair, so single-board projects are byte-identical.
        board_sch = _board_schematic(proj, pcb)
        comp_models, sch_values = _schematic_model_maps(board_sch, eff_sheets)
        decouple = audit_decoupling(
            pcb,
            max_dist_mm=max_decouple_mm,
            max_gnd_via_dist_mm=max_gnd_via_mm,
            constraint_sheets=eff_sheets,
            component_models=comp_models,
            schematic_values=sch_values,
            multilayer_config=mcfg,
            role_table=board_role_table,
        )
        diff_audit = audit_diff_pairs(
            pcb,
            schematic=board_sch,
            warn_skew_mm=max_skew_mm,
            endpoint=endpoint,
            timeout=timeout,
            multilayer_config=mcfg,
            role_table=board_role_table,
        )
        diff_nets = _m5_diff_nets(pcb, board_sch, diff_audit)
        gnd = check_ground_system(
            pcb,
            board_sch,
            diff_pair_nets=diff_nets,
            endpoint=endpoint,
            timeout=timeout,
            constraint_sheets=eff_sheets,
            multilayer_config=board_mcfg,
            role_table=board_role_table,
            role_overrides=ov_arg,
        )
        board_summary = {
            "pcb_title": pcb.title,
            "stats": {
                "components": len(pcb.components),
                "tracks": len(pcb.tracks),
                "vias": len(pcb.vias),
                "pours": len(pcb.pours),
                "nets": len(pcb.nets),
            },
            "M1_silkscreen_audit": silk.to_dict(),
            "M2_right_acute_angles": {
                "total": len(angles),
                "acute_count": sum(1 for a in angles if a.severity == "ACUTE"),
                "right_angle_count": sum(1 for a in angles if a.severity == "RIGHT_ANGLE"),
                "chamferable_count": sum(1 for a in angles if not a.is_branch),
                "branch_acute_count": sum(1 for a in angles if a.is_branch),
                "samples": [a.to_dict() for a in angles[:10]],
            },
            "M3_decoupling_audit": decouple.to_dict(),
            "M4_diff_pairs": [d.to_dict() for d in diff_audit.pairs],
            "M4_diff_pair_audit": diff_audit.to_dict(),
            "M5_ground_system": gnd.to_dict(),
            "parse_loss": pcb.parse_loss or None,
            "parse_coverage_pct": (pcb.parse_loss or {}).get("parse_coverage_pct"),
        }
        declared_layers = board_role_table.declared_layer_count or 0
        is_ml = board_dispatch.route == "multilayer" or declared_layers >= 4
        topo = None
        stitch = None
        if is_ml:
            topo = build_cross_layer_topology(pcb, role_table=board_role_table, config=board_mcfg)
            stitch = assess_layer_change_stitching(pcb, topo, role_table=board_role_table, config=board_mcfg)
            rrs = [m.return_risk for m in gnd.power_modules if m.return_risk]
            board_summary["M6_multilayer"] = _build_m6_multilayer_summary(
                pcb,
                mcfg=board_mcfg,
                role_table=board_role_table,
                dispatch=board_dispatch,
                return_risks=rrs,
                topo=topo,
                stitch=stitch,
            )
        if aggregate:
            if topo is None and pcb.vias and diff_audit.pairs:
                topo = build_cross_layer_topology(pcb, role_table=board_role_table, config=board_mcfg)
                stitch = assess_layer_change_stitching(pcb, topo, role_table=board_role_table, config=board_mcfg)
            coll_agg = collect_findings(
                pcb,
                board_sch,
                max_decouple_mm=max_decouple_mm,
                max_gnd_via_mm=max_gnd_via_mm,
                max_skew_mm=max_skew_mm,
                board_margin_mil=board_margin_mil,
                endpoint=endpoint,
                timeout=timeout,
                constraint_sheets=constraint_sheets,
                multilayer_config=mcfg,
                role_overrides=ov_arg,
                user_constraints=user_constraints,
                resolution_log=resolution_log,
                include_m6=is_ml,
                silk_audit=silk,
                angles=angles,
                decouple_audit=decouple,
                diff_audit=diff_audit,
                ground_audit=gnd,
            )
            board_summary["cross_module"] = aggregate_findings(
                coll_agg.findings,
                pcb=pcb,
                role_table=board_role_table,
                topology=topo,
                stitching_report=stitch,
                diff_audit=diff_audit,
                decouple_audit=decouple,
                ground_audit=gnd,
                schematic=board_sch,
                constraint_sheets=eff_sheets,
            ).to_dict()
        board_summary["recommendations"] = build_board_recommendations(board_summary)
        report["boards"].append(board_summary)
    if req_mods is not None:
        report["module_statuses"] = aggregate_board_module_statuses(board_statuses_all)
    report["degradation"] = (
        proj.degradation.to_dict() if proj.degradation.degraded else None
    )
    return report


# --- P1-9 transaction semantics -------------------------------------------
def _transaction_begin(pcbs: list, request_id: str | None) -> dict[str, Any]:
    """Snapshot manifest for every target board before any write."""
    import hashlib as _hl
    import shutil as _sh
    import uuid as _uuid
    entries = []
    txn_id = (request_id or _uuid.uuid4().hex[:12]).replace("/", "_")
    for pcb in pcbs:
        path = Path(pcb.pcb_path)
        if not path.is_file():
            continue
        backup_dir = path.parent / ".layout_polish_backups" / f"txn_{txn_id}"
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup = backup_dir / path.name
        _sh.copy2(path, backup)
        entries.append({
            "pcb_title": pcb.title, "path": str(path),
            "sha256_before": _hl.sha256(path.read_bytes()).hexdigest(),
            "backup_path": str(backup),
        })
    return {"transaction_id": txn_id, "manifest": entries}


def _transaction_rollback(txn: dict[str, Any]) -> dict[str, Any]:
    """Reverse-order compensating rollback; verify hashes restored."""
    import hashlib as _hl
    rolled, unknown = [], []
    for entry in reversed(txn.get("manifest") or []):
        path = Path(entry["path"])
        try:
            current = _hl.sha256(path.read_bytes()).hexdigest()
        except OSError:
            current = None
        if current == entry["sha256_before"]:
            continue
        try:
            path.write_bytes(Path(entry["backup_path"]).read_bytes())
            invalidate_parse_cache(path)
            restored = _hl.sha256(path.read_bytes()).hexdigest()
        except OSError:
            invalidate_parse_cache(path)
            restored = None
        if restored == entry["sha256_before"]:
            rolled.append(entry["pcb_title"])
        else:
            unknown.append({"pcb_title": entry["pcb_title"], "path": entry["path"],
                            "backup_path": entry["backup_path"]})
    return {"rolled_back_boards": rolled, "unknown_boards": unknown}


def _selective_transaction_finish(
    result: dict[str, Any], txn: dict[str, Any] | None,
    *, keep_partial_success: bool,
) -> dict[str, Any]:
    """Explicit partial-success terminal state (P1-9).

    Default is all-or-nothing: authorization violation or a FAILED item
    after some boards/batches already wrote triggers compensating
    rollback of every changed board. Keeping a partial success is only
    possible when declared up front (bound into the execution token).
    BLOCKED/SKIPPED items alone are a declared partial success, not a
    critical failure.
    """
    boards = [b for b in result.get("boards") or [] if isinstance(b, dict)]
    applied, failed, blocked = [], [], []
    critical = False
    for board in boards:
        if board.get("authorization_violation") or board.get("error_code"):
            critical = True
        for r in board.get("results") or []:
            status = str(r.get("status") or "")
            if status.startswith("APPLIED"):
                applied.append(r.get("finding_id"))
            elif status == "FAILED":
                failed.append(r.get("finding_id"))
                critical = True
            elif status in ("BLOCKED", "SKIPPED"):
                blocked.append(r.get("finding_id"))
    state = "COMMITTED"
    rollback: dict[str, Any] = {"rolled_back_boards": [], "unknown_boards": []}
    if critical and applied and not keep_partial_success and txn is not None:
        rollback = _transaction_rollback(txn)
        if rollback["unknown_boards"]:
            state = "ROLLBACK_FAILED_STATE_UNKNOWN"
            result["ok"] = False
            result["error_code"] = "STATE_UNKNOWN"
            result["reconcile_required"] = True
        else:
            state = "ROLLED_BACK"
            result["ok"] = False
            result["error_code"] = "PARTIAL_FAILURE_ROLLED_BACK"
            for board in boards:
                for r in board.get("results") or []:
                    if str(r.get("status") or "").startswith("APPLIED"):
                        r["status"] = "ROLLED_BACK"
                        r["detail"] = (str(r.get("detail") or "")
                                       + "；因同批关键失败已整批回滚，未保留部分成功")
                        scope = verification_scope("ROLLBACK_VERIFIED")
                        r["verification_scope"] = scope
                        r["not_verified"] = scope["not_verified"]
                board["ok"] = False
    elif critical and applied and keep_partial_success:
        state = "PARTIAL_SUCCESS_KEPT"
        result["ok"] = False
    elif critical:
        state = "FAILED_NO_CHANGES" if not applied else "PARTIAL_SUCCESS_KEPT"
        result["ok"] = False
    elif not applied:
        state = "FAILED_NO_CHANGES"
        result["ok"] = False
    elif blocked and applied:
        state = "PARTIAL_SUCCESS"
    result["transaction"] = {
        "mode": "keep_partial_success" if keep_partial_success else "all_or_nothing",
        "state": state,
        "applied": applied if state != "ROLLED_BACK" else [],
        "rolled_back": applied if state == "ROLLED_BACK" else [],
        "failed": failed,
        "blocked_or_skipped": blocked,
        "unknown": rollback["unknown_boards"],
        "rolled_back_boards": rollback["rolled_back_boards"],
        "manifest": (txn or {}).get("manifest") or [],
        "transaction_id": (txn or {}).get("transaction_id"),
    }
    return result


def _lease_key(pcbs: list) -> str:
    return "|".join(sorted(str(Path(p.pcb_path).resolve()) for p in pcbs))


def _acquire_write_lease(pcbs: list, command: str, token: str | None):
    """(lease, refusal) — cross-process exclusion for disk writes."""
    from layout_polish.audit_log import token_hash as _th
    try:
        lease = acquire_lease(_lease_key(pcbs), holder=command,
                              token_hash=_th(token or ""))
        return lease, None
    except LeaseBusy as exc:
        return None, {
            "ok": False, "error_code": "WRITE_LEASE_BUSY",
            "error": "同一工程已有写事务在其他进程执行，未改盘；请等待其完成",
            "lease_holder": {k: exc.holder.get(k) for k in ("holder", "pid", "acquired_at")},
            "boards": [], "board_count": 0,
        }
    except LeaseExpiredUnknown as exc:
        return None, {
            "ok": False, "error_code": "WRITE_LEASE_EXPIRED_STATE_UNKNOWN",
            "error": "写租约已过期，持有者可能在写盘中途崩溃；拒绝自动接管，"
                     "请先核对工程状态（reconcile）后再重试",
            "reconcile_required": True,
            "lease_holder": {k: exc.holder.get(k) for k in ("holder", "pid", "acquired_at")},
            "boards": [], "board_count": 0,
        }
    except OSError as exc:
        return None, {
            "ok": False, "error_code": "WRITE_LEASE_UNAVAILABLE",
            "error": f"写租约不可用，未改盘：{exc}",
            "boards": [], "board_count": 0,
        }


def _lease_release(lease, value):
    if lease is not None:
        lease.release()
    return value


def _check_expected_fingerprint(
    pcbs: list, expected_fingerprint: str | None, *, dry_run: bool = False
) -> dict[str, Any] | None:
    if dry_run or not expected_fingerprint or not str(expected_fingerprint).strip():
        return None
    exp = str(expected_fingerprint).strip()
    current = fingerprint_paths([p.pcb_path for p in pcbs])
    if exp != current:
        return {
            "ok": False,
            "error_code": "PCB_CHANGED",
            "error": "未改盘：工程 PCB 指纹已变化，与预期基线不一致，请重新预演确认。",
            "expected_fingerprint": exp,
            "current_fingerprint": current,
            "board_count": 0,
            "boards": [],
        }
    return None


def _attach_state_snapshot(
    result: dict[str, Any],
    pcbs: list,
    *,
    entrypoint: str,
    audit_log: AuditLog | None,
    baseline_fp: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    if not pcbs or not isinstance(result, dict):
        return result
    pcb_paths = [Path(p.pcb_path) for p in pcbs]
    txn_state = str((result.get("transaction") or {}).get("state") or "")
    err_code = str(result.get("error_code") or "")
    drc_gate = result.get("drc_gate") if isinstance(result.get("drc_gate"), dict) else {}
    raw_state = "PREVIEW" if dry_run else None
    ok_flag: bool | None = True if dry_run else bool(result.get("ok", not err_code))
    if not dry_run:
        if (err_code in ("STATE_UNKNOWN", "WRITE_LEASE_EXPIRED_STATE_UNKNOWN", "DRC_ROLLBACK_FAILED")
                or txn_state == "ROLLBACK_FAILED_STATE_UNKNOWN"
                or result.get("transaction_status") == "STATE_UNKNOWN"):
            raw_state, ok_flag = "STATE_UNKNOWN", False
        elif txn_state == "ROLLED_BACK" or err_code == "PARTIAL_FAILURE_ROLLED_BACK" or drc_gate.get("rolled_back"):
            raw_state, ok_flag = "ROLLED_BACK", False
        elif err_code or result.get("ok") is False:
            raw_state, ok_flag = "FAILED", False
        elif txn_state in ("PARTIAL_SUCCESS", "PARTIAL_SUCCESS_KEPT"):
            raw_state = txn_state
        else:
            boards = [b for b in (result.get("boards") or []) if isinstance(b, dict)]
            item_statuses = [str(r.get("status") or "") for b in boards for r in (b.get("results") or []) if isinstance(r, dict)]
            applied_items = [s for s in item_statuses if s.startswith("APPLIED")]
            txn_applied = bool((result.get("transaction") or {}).get("applied"))
            writeback_changed = any(
                (isinstance(b.get("writeback"), dict) and b["writeback"].get("changed") is True)
                or (
                    isinstance(b.get("writeback"), dict)
                    and b["writeback"].get("file_sha256_before")
                    and b["writeback"].get("file_sha256_after")
                    and b["writeback"].get("file_sha256_before") != b["writeback"].get("file_sha256_after")
                )
                for b in boards
            )
            file_changed = bool(baseline_fp) and fingerprint_paths(pcb_paths) != baseline_fp
            disk_changed = bool(txn_applied or writeback_changed or file_changed)
            unverified_item = any(s in ("APPLIED_UNVERIFIED", "APPLIED_UNVERIFIED_FORMAT") for s in item_statuses)
            unverified_bulk = (
                result.get("format_validation") == "unvalidated-explicit-opt-in"
                or any(
                    isinstance(b.get("writeback"), dict) and b["writeback"].get("changed") and not b["writeback"].get("validated")
                    for b in boards
                )
            )
            if item_statuses and not (applied_items and disk_changed):
                raw_state, ok_flag = "FAILED", False
                result["error_code"] = str(result.get("error_code") or "NO_WRITE")
            elif not item_statuses and not disk_changed:
                raw_state = "APPLIED_UNVERIFIED"
                ok_flag = bool(result.get("ok", True))
            elif unverified_item or unverified_bulk:
                raw_state, ok_flag = "APPLIED_UNVERIFIED_FORMAT", True
            else:
                raw_state, ok_flag = "APPLIED_VERIFIED", True
    snap = build_project_state_snapshot(
        pcb_paths=pcb_paths,
        board_title=pcbs[0].title if pcbs else "",
        entrypoint=entrypoint,
        baseline_fingerprint=baseline_fp,
        raw_state=raw_state,
        ok=ok_flag,
        audit_log=audit_log,
    )
    if not dry_run:
        result["ok"] = bool(ok_flag)
    result["state_snapshot"] = snap.to_dict()
    result["canonical_state"] = snap.canonical_state
    return result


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


def _open_outline_refusal(
    project: str,
    pcbs: list[PcbModel],
    *,
    dry_run: bool,
) -> dict[str, Any] | None:
    """Return a fail-closed refusal when any target board has an open outline."""
    bad = [p for p in pcbs if getattr(p, "board_outline_status", "") == "open"]
    if not bad:
        return None
    boards = [
        {
            "pcb_title": p.title,
            "status": "BLOCKED",
            "error_code": "BOARD_OUTLINE_OPEN",
            "error": "板框存在未闭合线段；该操作依赖板边/板框，拒绝写入",
        }
        for p in bad
    ]
    return {
        "project": project,
        "dry_run": dry_run,
        "ok": False,
        "status": "BLOCKED",
        "error_code": "BOARD_OUTLINE_OPEN",
        "error": "板框存在未闭合线段；该操作依赖板边/板框，拒绝写入",
        "boards": boards,
    }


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


def _collect_cross_doc_findings_for_modules(
    coll: FindingCollection,
    pcb: PcbModel,
    board_sch: SchematicModel | None,
    *,
    explicit_modules: list[str] | None,
    project_name: str,
    project_dir: Path,
    include_cross_doc: bool = False,
    bom_path: str | Path | None = None,
    cpl_path: str | Path | None = None,
) -> FindingCollection:
    """Run SCH/BOM cross-doc projections when enabled and track explicit module statuses."""
    statuses = copy.deepcopy(coll.module_statuses) if coll.module_statuses is not None else None
    run_sch = (
        (statuses is not None and statuses.get("SCH", {}).get("status") == "PENDING")
        or (explicit_modules is None and include_cross_doc)
    )
    run_bom = (
        (statuses is not None and statuses.get("BOM", {}).get("status") == "PENDING")
        or (explicit_modules is None and include_cross_doc)
    )
    if not run_sch and not run_bom:
        return coll

    extra_findings: list[Finding] = []
    dom = board_domain(pcb)
    if run_sch:
        t0 = time.perf_counter()
        try:
            sch_rep = audit_schematic(board_sch, pcb, project_name=project_name)
            sch_f = project_schematic_findings(sch_rep, pcb, domain=dom)
            extra_findings.extend(sch_f)
            if statuses is not None:
                statuses["SCH"] = make_status_entry(
                    "SCH", EXECUTED, finding_count=len(sch_f),
                    elapsed_ms=round((time.perf_counter() - t0) * 1000),
                )
        except Exception as exc:
            if statuses is None:
                raise
            is_to = isinstance(exc, (TimeoutError, subprocess.TimeoutExpired))
            statuses["SCH"] = make_status_entry(
                "SCH", TIMED_OUT if is_to else FAILED, error=str(exc),
                reason=f"执行{'超时' if is_to else '失败'}：{exc}",
                elapsed_ms=round((time.perf_counter() - t0) * 1000),
            )
    if run_bom:
        t0 = time.perf_counter()
        try:
            bom_rep = audit_bom_gate(
                pcb, board_sch, project_name=project_name, project_dir=project_dir,
                bom_path=bom_path, cpl_path=cpl_path,
            )
            bom_f = project_bom_findings(bom_rep, pcb, domain=dom)
            extra_findings.extend(bom_f)
            if statuses is not None:
                statuses["BOM"] = make_status_entry(
                    "BOM", EXECUTED, finding_count=len(bom_f),
                    elapsed_ms=round((time.perf_counter() - t0) * 1000),
                )
        except Exception as exc:
            if statuses is None:
                raise
            is_to = isinstance(exc, (TimeoutError, subprocess.TimeoutExpired))
            statuses["BOM"] = make_status_entry(
                "BOM", TIMED_OUT if is_to else FAILED, error=str(exc),
                reason=f"执行{'超时' if is_to else '失败'}：{exc}",
                elapsed_ms=round((time.perf_counter() - t0) * 1000),
            )

    merged_findings = finalize_finding_ids([*coll.findings, *extra_findings]) if extra_findings else list(coll.findings)
    return FindingCollection(
        findings=merged_findings,
        pcb_title=coll.pcb_title,
        pcb_path=coll.pcb_path,
        fingerprint=coll.fingerprint,
        module_statuses=statuses,
    )


def list_findings(
    target: str | Path,
    *,
    max_decouple_mm: float = 5.0,
    max_gnd_via_mm: float = 3.0,
    max_skew_mm: float | None = None,
    board_margin_mil: float = 8.0,
    vendor: str = "rules",
    timeout: int = 35,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
    constraint_sheets: ConstraintSheetStore | None = None,
    multilayer_config: MultilayerConfig | str | Path | None = None,
    role_overrides: RoleOverrideFile | str | Path | None = None,
    user_constraints: Any = None,
    resolution_log: Any = None,
    include_cross_doc: bool = False,
    include_m6: bool = False,
    aggregate: bool | None = None,
    bom_path: str | Path | None = None,
    cpl_path: str | Path | None = None,
    allow_cloud_egress: bool = False,
    egress_confirmation_ids: Any = None,
    egress_entrypoint: str = "service",
    audit_log: Any = None,
    consent_store: Any = None,
    modules: Any = None,
) -> dict[str, Any]:
    """List every M1-M5 finding with a stable finding_id (read-only).

    This is the selection source for :func:`run_selective_fix`: users pick
    finding_ids from this output, never from free text. ``constraint_sheets``
    (default None = off) adds advice-only ``DS_*`` findings for chips whose
    model matches a sheet; it never changes the existing findings.

    Optional P1-6 / P1-8 switches (all default-off so existing output
    is byte-identical):
    - ``include_cross_doc=True`` projects read-only ``SCH`` / ``BOM`` / ``M6``
      findings into the unified list.
    - ``include_m6=True`` projects read-only ``M6`` multilayer findings.
    - ``aggregate=True`` (or default when cross-doc/M6 projection is enabled)
      attaches deterministic ``cross_module`` deduplication, conflict, and
      root-cause links with zero LLM overhead.
    - ``multilayer_config`` / ``role_overrides`` configure M6 multilayer context.
    - ``user_constraints`` / ``resolution_log`` apply resolved constraint overrides.
    - ``modules`` (optional) restricts execution to requested module IDs and
      emits explicit per-module status tracking (`module_statuses`).
    """
    mcfg = _resolve_multilayer_config_arg(multilayer_config)
    ov_arg = _validate_role_overrides_arg(role_overrides)
    req_mods = normalize_requested_modules(modules)
    res_ctx = build_constraint_resolution_context(
        constraint_sheets,
        user_constraints=user_constraints,
        resolution_log=resolution_log,
    )
    name, proj, pcbs, schematic = _resolve_project_models(target)
    if pcbs and (pcb_index is not None or (pcb_title is not None and pcb_title.strip())):
        pcbs = [p for _idx, p in _select_pcbs_for_report(pcbs, pcb_index=pcb_index, pcb_title=pcb_title)]
    endpoint = None if vendor.lower() == "rules" else resolve_endpoint(vendor)
    if vendor.lower() != "rules" and endpoint is None:
        raise ValueError(f"未知模型厂商：{vendor}")
    endpoint, egress_info = _egress_gate(
        endpoint, purpose="audit_semantics", pcbs=pcbs,
        allow_cloud_egress=allow_cloud_egress,
        egress_confirmation_ids=egress_confirmation_ids,
        audit_log=audit_log, entrypoint=egress_entrypoint,
        consent_store=consent_store)
    effective_vendor = vendor if endpoint is not None else "rules"
    run_agg = (
        ((include_cross_doc or include_m6) if aggregate is None else bool(aggregate))
        if req_mods is None
        else (bool(aggregate) or "CORR" in req_mods)
    )
    project_dir = _project_dir_for_target(Path(target))
    boards: list[dict[str, Any]] = []
    board_statuses_all: list[dict[str, dict[str, Any]]] = []
    for pcb in pcbs:
        board_sch = _board_schematic(proj, pcb) if proj is not None else schematic
        ctx_out: dict[str, Any] | None = {} if (run_agg or req_mods is not None) else None
        coll = collect_findings(
            pcb,
            board_sch,
            max_decouple_mm=max_decouple_mm,
            max_gnd_via_mm=max_gnd_via_mm,
            max_skew_mm=max_skew_mm,
            board_margin_mil=board_margin_mil,
            endpoint=endpoint,
            timeout=timeout,
            constraint_sheets=constraint_sheets,
            multilayer_config=mcfg,
            role_overrides=ov_arg,
            user_constraints=user_constraints,
            resolution_log=resolution_log,
            include_m6=bool(include_m6 or include_cross_doc),
            _audit_context_out=ctx_out,
            modules=req_mods,
            _defer_cross_doc=bool(req_mods is not None),
        )
        if req_mods is not None:
            coll = _collect_cross_doc_findings_for_modules(
                coll, pcb, board_sch,
                explicit_modules=req_mods,
                project_name=name,
                project_dir=project_dir,
                include_cross_doc=include_cross_doc,
                bom_path=bom_path,
                cpl_path=cpl_path,
            )
        else:
            extra_findings: list[Finding] = []
            dom = board_domain(pcb)
            if include_cross_doc:
                sch_rep = audit_schematic(board_sch, pcb, project_name=name)
                extra_findings.extend(project_schematic_findings(sch_rep, pcb, domain=dom))
                bom_rep = audit_bom_gate(
                    pcb, board_sch, project_name=name, project_dir=project_dir,
                    bom_path=bom_path, cpl_path=cpl_path,
                )
                extra_findings.extend(project_bom_findings(bom_rep, pcb, domain=dom))
            if extra_findings:
                coll = FindingCollection(
                    findings=finalize_finding_ids([*coll.findings, *extra_findings]),
                    pcb_title=coll.pcb_title,
                    pcb_path=coll.pcb_path,
                    fingerprint=coll.fingerprint,
                )
        corr_agg_dict: dict[str, Any] | None = None
        corr_related_map: dict[str, tuple[str, ...]] = {}
        if run_agg and ctx_out is not None:
            t_corr = time.perf_counter()
            try:
                role_tbl = ctx_out.get("role_table")
                topo = ctx_out.get("topology")
                stitch = ctx_out.get("stitching_report")
                diff_aud = ctx_out.get("diff_audit")
                if topo is None and pcb.vias and (
                    len(pcb.active_copper_layers) >= 4 or (diff_aud is not None and diff_aud.pairs)
                ):
                    if role_tbl is None:
                        bm, role_tbl, _bd = resolve_multilayer_context(pcb, config=mcfg, role_overrides=ov_arg)
                    else:
                        bm = ctx_out.get("multilayer_config") or mcfg
                    topo = build_cross_layer_topology(pcb, role_table=role_tbl, config=bm)
                    stitch = assess_layer_change_stitching(pcb, topo, role_table=role_tbl, config=bm)
                agg = aggregate_findings(
                    coll.findings,
                    pcb=pcb,
                    role_table=role_tbl,
                    topology=topo,
                    stitching_report=stitch,
                    diff_audit=diff_aud,
                    decouple_audit=ctx_out.get("decouple_audit"),
                    ground_audit=ctx_out.get("ground_audit"),
                    schematic=board_sch,
                    constraint_sheets=ctx_out.get("constraint_sheets"),
                )
                corr_agg_dict = agg.to_dict()
                corr_related_map = agg.related_by_finding
                if coll.module_statuses is not None:
                    coll.module_statuses["CORR"] = make_status_entry(
                        "CORR", EXECUTED, finding_count=len(agg.evidence_relations),
                        elapsed_ms=round((time.perf_counter() - t_corr) * 1000),
                    )
            except Exception as exc:
                if coll.module_statuses is None:
                    raise
                is_to = isinstance(exc, (TimeoutError, subprocess.TimeoutExpired))
                coll.module_statuses["CORR"] = make_status_entry(
                    "CORR", TIMED_OUT if is_to else FAILED, error=str(exc),
                    reason=f"执行{'超时' if is_to else '失败'}：{exc}",
                    elapsed_ms=round((time.perf_counter() - t_corr) * 1000),
                )
        board_dict = coll.to_dict()
        if corr_agg_dict is not None:
            board_dict["cross_module"] = corr_agg_dict
            for fd in board_dict["findings"]:
                rel = corr_related_map.get(fd["finding_id"])
                if rel:
                    fd["related_finding_ids"] = list(rel)
        if coll.module_statuses is not None:
            board_statuses_all.append(coll.module_statuses)
        boards.append(board_dict)
    out: dict[str, Any] = {
        "project": name,
        "vendor": effective_vendor,
        "requested_vendor": vendor,
        "egress": egress_info,
        "board_count": len(boards),
        "boards": boards,
    }
    if req_mods is not None:
        out["module_statuses"] = aggregate_board_module_statuses(board_statuses_all)
    if res_ctx is not None:
        out["constraint_resolutions"] = res_ctx.summary()
    if egress_info.get("notice"):
        out["notices"] = [egress_info["notice"]]
    return out


# In-memory idempotency registry for selective-fix requests, keyed by
# (resolved pcb path, request_id). The key deliberately does NOT include the
# pcb fingerprint: after a successful run the fingerprint changes, and a
# repeat submission must still find the stored result instead of
# re-validating against the already-fixed board. The stored request
# parameters are compared on repeat: a same-id request with different
# parameters is rejected (fail-closed) rather than replayed or re-executed.
# Dry-run previews never consult or populate the registry (side-effect-free;
# a preview must not consume an execution id), and blocked (PCB_CHANGED)
# runs are never stored either.
_SELECTIVE_RESULT_REGISTRY: dict[str, dict[str, Any]] = {}
_SELECTIVE_REGISTRY_LOCK = threading.Lock()

# Batch execution order: chamfer changes tracks first, GND vias second
# (new vias may need pour rebuild), silkscreen moves last (independent).
_SELECTIVE_BATCH_ORDER = ("chamfer", "gnd-vias", "silkscreen")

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
    if command == "gnd-vias":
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

    # Unfixable items the user explicitly selected are BLOCKED, never queued.
    if not select_all_fixable_flag:
        _sel, _unk, unfixable = validate_selection(baseline.findings, finding_ids, skip_ids)
        for fid in unfixable:
            _record(fid, "BLOCKED", f"不可自动修复：{by_id[fid].unfixable_reason}")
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
        if command in ("chamfer", "gnd-vias") and report.get("pour_rebuild_status") not in (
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
    """
    if finding_ids is None and not select_all_fixable:
        raise ValueError("必须指定 finding_ids 或 select_all_fixable=True")
    if request_id is None:
        request_id = uuid.uuid4().hex
    _audit = _pop_audit_opts(opts)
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
        final = _audit_finish(_actx, attach_scope(result))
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


def _resolve_multilayer_config_arg(
    value: MultilayerConfig | str | Path | None,
) -> MultilayerConfig | None:
    """Normalise the ``multilayer_config`` argument of the service entries.

    ``None`` = defaults; a ``MultilayerConfig`` is used as-is; a path is
    loaded from JSON (``load_multilayer_config`` raises
    ``MultilayerConfigError`` on a missing/invalid file, so a bad config
    fails loudly instead of silently degrading the audit).
    """
    if value is None or isinstance(value, MultilayerConfig):
        return value
    if isinstance(value, (str, Path)):
        config, _status = load_multilayer_config(value)
        return config
    raise TypeError(f"multilayer_config must be a MultilayerConfig, a path or None, got {type(value).__name__}")


def _board_schematic(proj: Eprj3Project, pcb: PcbModel) -> SchematicModel | None:
    """The schematic sheet for one PCB: its paired sheet when the project
    pairs by designator set, else the merged project schematic.

    Multi-board projects repeat designators across boards, and the merged
    schematic keeps only the first sheet's component per designator, so
    model resolution (and the M3/M5 datasheet checks built on it) would use
    the wrong chip -- e.g. on Lin Hai the main board's connector U4 was
    read as an ME6210 LDO and the power board's buck U1 as an LDO. Pairing
    per board fixes that. Single-board and unpaired projects fall back to
    the merged schematic and are byte-identical.
    """
    if proj.schematic is None:
        return None
    sheet, _pairing = pair_schematic(pcb, list(proj.schematics or []))
    return sheet if sheet is not None else proj.schematic


def _schematic_model_maps(
    schematic: SchematicModel | None,
    constraint_sheets: ConstraintSheetStore | None,
) -> tuple[dict[str, str] | None, dict[str, str] | None]:
    """Build (component_models, schematic_values) from a schematic.

    Returns (None, None) when no constraint store is passed, so the
    datasheet check stays fully off.  Models come from the schematic
    (``display_model``: part_number -> device_title -> symbol_title ->
    value); PCB components carry no model attrs.  Values are the schematic
    ``value`` strings ("10uF", "22uH") feeding the cap/inductor value
    checks.
    """
    if constraint_sheets is None or schematic is None:
        return None, None
    comp_models = {
        des: sc.display_model for des, sc in schematic.components.items()
    }
    sch_values = {
        des: sc.value for des, sc in schematic.components.items() if sc.value
    }
    return comp_models, sch_values


def _audit_single_snapshot(
    pcb: PcbModel,
    schematic: SchematicModel | None,
    *,
    max_decouple_mm: float = 5.0,
    max_gnd_via_mm: float = 3.0,
    max_skew_mm: float | None = None,
    board_margin_mil: float = 8.0,
    endpoint: Any = None,
    timeout: int = 35,
    constraint_sheets: ConstraintSheetStore | None = None,
    multilayer_config: MultilayerConfig | str | Path | None = None,
) -> BoardAuditSnapshot:
    mcfg = _resolve_multilayer_config_arg(multilayer_config)
    silk = audit_silkscreen(pcb, board_margin_mil=board_margin_mil)
    angles = check_right_angles(pcb)
    comp_models, sch_values = _schematic_model_maps(schematic, constraint_sheets)
    decouple = audit_decoupling(
        pcb,
        max_dist_mm=max_decouple_mm,
        max_gnd_via_dist_mm=max_gnd_via_mm,
        constraint_sheets=constraint_sheets,
        component_models=comp_models,
        schematic_values=sch_values,
        multilayer_config=mcfg,
    )
    diff_audit = audit_diff_pairs(
        pcb,
        schematic=schematic,
        warn_skew_mm=max_skew_mm,
        endpoint=endpoint,
        timeout=timeout,
        multilayer_config=mcfg,
    )
    diff_nets = _m5_diff_nets(pcb, schematic, diff_audit)
    gnd = check_ground_system(
        pcb,
        schematic,
        diff_pair_nets=diff_nets,
        endpoint=endpoint,
        timeout=timeout,
        constraint_sheets=constraint_sheets,
        multilayer_config=mcfg,
    )
    return BoardAuditSnapshot(
        pcb=pcb,
        silk=silk,
        angles=angles,
        decouple=decouple,
        diff_audit=diff_audit,
        ground=gnd,
    )


def _slugify_board_name(name: str, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", (name or "").strip()).strip("_")
    return cleaned or fallback


def _select_pcbs_for_report(
    pcbs: list[PcbModel],
    *,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
    all_boards: bool | None = None,
) -> list[tuple[int, PcbModel]]:
    """Select one target PCB (by index/title) or all PCBs for multi-board report output."""
    idx_match: int | None = None
    title_match: int | None = None

    if pcb_index is not None:
        if pcb_index < 0 or pcb_index >= len(pcbs):
            titles = [p.title for p in pcbs]
            raise ValueError(f"pcb_index 超出范围：{pcb_index}（有效范围 0..{len(pcbs) - 1}，可用板卡：{titles}）")
        idx_match = pcb_index

    if pcb_title is not None and pcb_title.strip():
        needle = pcb_title.strip().lower()
        for i, p in enumerate(pcbs):
            candidates = {p.title.strip().lower(), p.pcb_path.stem.lower(), p.pcb_path.name.lower()}
            if needle in candidates:
                title_match = i
                break
        if title_match is None:
            titles = [p.title for p in pcbs]
            raise ValueError(f"未找到匹配的 PCB 板卡：{pcb_title}（可用板卡：{titles}）")

    if idx_match is not None and title_match is not None and idx_match != title_match:
        raise ValueError(
            f"pcb_index={idx_match}({pcbs[idx_match].title}) 与 pcb_title={pcb_title!r}({pcbs[title_match].title}) 指向不同板卡"
        )

    chosen = idx_match if idx_match is not None else title_match
    if chosen is not None and all_boards is not True:
        return [(chosen, pcbs[chosen])]
    if all_boards is False:
        return [(0, pcbs[0])]
    return list(enumerate(pcbs))


def _match_after_pcb(before_idx: int, before_pcb: PcbModel, after_pcbs: list[PcbModel]) -> PcbModel:
    """Match a board from `compare_after` by filename (unique in project), title, index, or single fallback."""
    b_name = before_pcb.pcb_path.name.lower()
    for p in after_pcbs:
        if p.pcb_path.name.lower() == b_name:
            return p
    b_title = before_pcb.title.strip().lower()
    title_hits = [p for p in after_pcbs if p.title.strip().lower() == b_title]
    if len(title_hits) == 1:
        return title_hits[0]
    if 0 <= before_idx < len(after_pcbs):
        return after_pcbs[before_idx]
    if len(after_pcbs) == 1:
        return after_pcbs[0]
    raise ValueError(f"对比目标中无法匹配板卡 {before_pcb.title} (index={before_idx})")


def _aggregate_metrics(items: list[dict[str, Any]]) -> dict[str, Any]:
    totals: dict[str, Any] = {}
    for m in items:
        for k, v in m.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                totals[k] = totals.get(k, 0) + v
    return totals


def _write_multi_board_index_html(
    *,
    out_path: Path,
    project_name: str,
    board_reports: list[dict[str, Any]],
    compare_mode: bool,
    before_totals: dict[str, Any],
    after_totals: dict[str, Any] | None,
) -> int:
    """Generate a zero-CDN standalone HTML summary index linking each per-board HTML report."""
    esc = lambda v: html.escape(str(v), quote=True)
    rows: list[str] = []
    for br in board_reports:
        bm = br.get("before_metrics") or {}
        am = br.get("after_metrics") or {}
        rel_href = Path(str(br["out"])).name

        def _fmt(key: str) -> str:
            bv = bm.get(key, 0)
            if compare_mode and am:
                av = am.get(key, bv)
                return f"{bv} → <b>{av}</b>" if av != bv else str(bv)
            return str(bv)

        rows.append(
            "<tr>"
            f"<td>#{br['pcb_index']}</td>"
            f"<td><b>{esc(br['board_title'])}</b></td>"
            f"<td>{_fmt('silk_conflicts')}</td>"
            f"<td>{_fmt('angles_total')}</td>"
            f"<td>{_fmt('decouple_issues')}</td>"
            f"<td>{_fmt('diff_warns')}</td>"
            f"<td>{_fmt('m5_issues')}</td>"
            f'<td><a href="{esc(rel_href)}">查看分板报告</a></td>'
            "</tr>"
        )

    mode_badge = "多板前后对比汇总" if compare_mode else "多板红线诊断汇总"
    doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>LayoutPolish 多板汇总报告 — {esc(project_name)}</title>
<style>
  body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; background:#070b12; color:#e2e8f0; }}
  .wrap {{ max-width:1180px; margin:0 auto; padding:24px; }}
  h1 {{ margin:0 0 6px; font-size:20px; }}
  .meta {{ color:#94a3b8; font-size:13px; margin-bottom:18px; }}
  .card {{ background:#0f172a; border:1px solid #1e293b; border-radius:10px; padding:16px; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; }}
  th, td {{ text-align:left; padding:10px 12px; border-bottom:1px solid #1e293b; }}
  th {{ color:#94a3b8; background:#0b1220; }}
  a {{ color:#38bdf8; text-decoration:none; font-weight:600; }}
  a:hover {{ text-decoration:underline; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>LayoutPolish Agent — {esc(mode_badge)}</h1>
  <div class="meta">工程：<b>{esc(project_name)}</b> · 板卡数量：{len(board_reports)} · 丝印冲突汇总：{before_totals.get('silk_conflicts', 0)}{f" → {after_totals.get('silk_conflicts', 0)}" if after_totals else ""} · M5 告警汇总：{before_totals.get('m5_issues', 0)}</div>
  <div class="card">
    <table>
      <thead><tr><th>序号</th><th>板卡名称</th><th>M1 丝印冲突</th><th>M2 直角/锐角</th><th>M3 去耦</th><th>M4 差分超差</th><th>M5 地平面</th><th>详情</th></tr></thead>
      <tbody>{"".join(rows)}</tbody>
    </table>
  </div>
</div>
</body>
</html>
"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(doc, encoding="utf-8", newline="\n")
    return len(doc.encode("utf-8"))


def run_report(
    target: str | Path,
    *,
    out: str | Path,
    compare_after: str | Path | None = None,
    max_decouple_mm: float = 5.0,
    max_gnd_via_mm: float = 3.0,
    max_skew_mm: float | None = None,
    board_margin_mil: float = 8.0,
    vendor: str = "rules",
    timeout: int = 35,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
    all_boards: bool | None = None,
    multilayer_config: MultilayerConfig | str | Path | None = None,
    allow_cloud_egress: bool = False,
    egress_confirmation_ids: Any = None,
    audit_log: Any = None,
    egress_entrypoint: str = "service",
    consent_store: Any = None,
) -> dict[str, Any]:
    """Generate standalone SVG/HTML diagnostic/comparison report(s) with multi-PCB support."""
    endpoint = None if vendor.lower() == "rules" else resolve_endpoint(vendor)
    if vendor.lower() != "rules" and endpoint is None:
        raise ValueError(f"未知模型厂商：{vendor}")

    proj_name, before_proj, before_pcbs, before_sch = _resolve_project_models(target)
    if not before_pcbs:
        raise FileNotFoundError(f"工程 {target} 中未找到 PCB 文件")

    selected = _select_pcbs_for_report(
        before_pcbs,
        pcb_index=pcb_index,
        pcb_title=pcb_title,
        all_boards=all_boards,
    )

    after_proj: Eprj3Project | None = None
    after_pcbs: list[PcbModel] | None = None
    after_sch: SchematicModel | None = None
    if compare_after is not None:
        after_name, after_proj, after_pcbs, after_sch = _resolve_project_models(compare_after)
        if not after_pcbs:
            raise FileNotFoundError(f"对比目标 {compare_after} 中未找到 PCB 文件")
        if before_sch is None and after_sch is not None:
            before_sch = after_sch
            proj_name = after_name

    endpoint, egress_info = _egress_gate(
        endpoint, purpose="audit_semantics", pcbs=before_pcbs,
        allow_cloud_egress=allow_cloud_egress,
        egress_confirmation_ids=egress_confirmation_ids,
        audit_log=audit_log, entrypoint=egress_entrypoint,
        consent_store=consent_store)
    out_path = Path(out)
    audit_kw = {
        "max_decouple_mm": max_decouple_mm,
        "max_gnd_via_mm": max_gnd_via_mm,
        "max_skew_mm": max_skew_mm,
        "board_margin_mil": board_margin_mil,
        "endpoint": endpoint,
        "timeout": timeout,
        "multilayer_config": multilayer_config,
    }

    if len(selected) == 1:
        b_idx, before_pcb = selected[0]
        # Per-board schematic (same pattern as build_audit_report_for_project):
        # the merged schematic misresolves repeated designators across boards
        # (Lin Hai main-board connector U4 read as an ME6210 LDO). Single-board
        # and unpaired projects fall back to the merged schematic and are
        # byte-identical. The compare-after board pairs against its own project.
        before_board_sch = _board_schematic(before_proj, before_pcb) if before_proj is not None else before_sch
        before_snap = _audit_single_snapshot(before_pcb, before_board_sch, **audit_kw)
        after_snap: BoardAuditSnapshot | None = None
        if after_pcbs is not None:
            after_pcb = _match_after_pcb(b_idx, before_pcb, after_pcbs)
            after_board_sch = (
                _board_schematic(after_proj, after_pcb)
                if after_proj is not None
                else (after_sch if after_sch is not None else before_sch)
            )
            after_snap = _audit_single_snapshot(after_pcb, after_board_sch, **audit_kw)
        res = generate_html_report(project_name=proj_name, before=before_snap, out_path=out_path, after=after_snap)
        payload = res.to_dict()
        payload["pcb_count"] = len(before_pcbs)
        payload["selected_pcb_index"] = b_idx
        payload["multi_board"] = False
        payload["boards"] = [{**res.to_dict(), "pcb_index": b_idx}]
        payload["egress"] = egress_info
        payload["notices"] = [egress_info["notice"]] if egress_info.get("notice") else []
        return payload

    # Multi-PCB project: emit one standalone report per board + an index HTML summary at `out`
    board_reports: list[dict[str, Any]] = []
    suffix = out_path.suffix or ".html"
    stem = out_path.stem or "layout_polish_report"
    for b_idx, before_pcb in selected:
        before_board_sch = _board_schematic(before_proj, before_pcb) if before_proj is not None else before_sch
        before_snap = _audit_single_snapshot(before_pcb, before_board_sch, **audit_kw)
        after_snap = None
        if after_pcbs is not None:
            after_pcb = _match_after_pcb(b_idx, before_pcb, after_pcbs)
            after_board_sch = (
                _board_schematic(after_proj, after_pcb)
                if after_proj is not None
                else (after_sch if after_sch is not None else before_sch)
            )
            after_snap = _audit_single_snapshot(after_pcb, after_board_sch, **audit_kw)
        slug = _slugify_board_name(before_pcb.title, f"pcb{b_idx + 1}")
        board_out = out_path.parent / f"{stem}_board{b_idx + 1}_{slug}{suffix}"
        res = generate_html_report(project_name=proj_name, before=before_snap, out_path=board_out, after=after_snap)
        item = res.to_dict()
        item["pcb_index"] = b_idx
        board_reports.append(item)

    before_totals = _aggregate_metrics([b["before_metrics"] for b in board_reports])
    after_totals = (
        _aggregate_metrics([b["after_metrics"] for b in board_reports if b.get("after_metrics")])
        if after_pcbs is not None
        else None
    )
    delta_totals = (
        {k: after_totals[k] - before_totals[k] for k in before_totals if k in after_totals}
        if after_totals is not None
        else None
    )
    index_bytes = _write_multi_board_index_html(
        out_path=out_path,
        project_name=proj_name,
        board_reports=board_reports,
        compare_mode=after_pcbs is not None,
        before_totals=before_totals,
        after_totals=after_totals,
    )
    return {
        "ok": True,
        "project": proj_name,
        "board_title": ", ".join(b["board_title"] for b in board_reports),
        "out": str(out_path),
        "compare_mode": after_pcbs is not None,
        "html_bytes": index_bytes,
        "multi_board": True,
        "pcb_count": len(before_pcbs),
        "board_count": len(board_reports),
        "egress": egress_info,
        "notices": [egress_info["notice"]] if egress_info.get("notice") else [],
        "before_metrics": before_totals,
        "after_metrics": after_totals,
        "delta_metrics": delta_totals,
        "boards": board_reports,
    }


def run_advise(
    target: str | Path,
    *,
    focus: str = "M3",
    vendor: str = "rules",
    pcb_index: int | None = None,
    pcb_title: str | None = None,
    max_decouple_mm: float = 5.0,
    max_gnd_via_mm: float = 3.0,
    max_skew_mm: float | None = None,
    board_margin_mil: float = 8.0,
    timeout: int = 35,
    allow_cloud_egress: bool = False,
    egress_confirmation_ids: Any = None,
    audit_log: Any = None,
    egress_entrypoint: str = "service",
    consent_store: Any = None,
    aggregate: bool = False,
    context_packet: bool | dict[str, Any] | EngineeringContextPacket | None = None,
    target_finding_ids: Any = None,
    target_designators: Any = None,
    target_nets: Any = None,
    max_chars: int = 12000,
    constraint_sheets: ConstraintSheetStore | None = None,
    modules: Any = None,
) -> dict[str, Any]:
    """Generate zero-hallucination M2-M5 remediation advice for a target PCB board."""
    focus_u = focus.strip().upper()
    if focus_u not in {"M2", "M3", "M4", "M5"}:
        raise ValueError(f"不支持的聚焦模块：{focus}（可选：M2, M3, M4, M5）")
    endpoint = None if vendor.lower() == "rules" else resolve_endpoint(vendor)
    if vendor.lower() != "rules" and endpoint is None:
        raise ValueError(f"未知模型厂商：{vendor}")

    report = build_audit_report(
        target,
        max_decouple_mm=max_decouple_mm,
        max_gnd_via_mm=max_gnd_via_mm,
        max_skew_mm=max_skew_mm,
        board_margin_mil=board_margin_mil,
        timeout=timeout,
        constraint_sheets=constraint_sheets,
        aggregate=aggregate or bool(context_packet),
        modules=modules,
    )
    boards = report.get("boards") or []
    if not boards:
        raise FileNotFoundError(f"工程 {target} 中未找到 PCB 文件")

    chosen_idx = 0
    if pcb_index is not None:
        if pcb_index < 0 or pcb_index >= len(boards):
            raise ValueError(f"pcb_index 超出范围：{pcb_index}（有效范围 0..{len(boards) - 1}）")
        chosen_idx = pcb_index
    elif pcb_title is not None and pcb_title.strip():
        needle = pcb_title.strip().lower()
        found = next((i for i, b in enumerate(boards) if str(b.get("pcb_title", "")).strip().lower() == needle), None)
        if found is None:
            raise ValueError(f"未找到匹配的 PCB 板卡：{pcb_title}")
        chosen_idx = found

    _name, _proj, _pcbs, _sch = _resolve_project_models(target)
    endpoint, egress_info = _egress_gate(
        endpoint, purpose="advise", pcbs=_pcbs,
        allow_cloud_egress=allow_cloud_egress,
        egress_confirmation_ids=egress_confirmation_ids,
        audit_log=audit_log, entrypoint=egress_entrypoint,
        consent_store=consent_store)

    packet_extra: dict[str, Any] = {}
    if context_packet:
        target_pcb = _pcbs[chosen_idx] if chosen_idx < len(_pcbs) else _pcbs[0]
        target_sch = _board_schematic(_proj, target_pcb) if _proj is not None else _sch
        board_dict = boards[chosen_idx]
        if isinstance(context_packet, dict) and "packet_id" in context_packet:
            pkt_dict = dict(context_packet)
            batches_dicts = [pkt_dict]
        else:
            if isinstance(context_packet, EngineeringContextPacket):
                pkt = context_packet
                tr = pkt.traceability or {}
                fids_arg = target_finding_ids or tr.get("finding_ids")
                des_arg = target_designators or tr.get("anchor_designators")
                nets_arg = target_nets or tr.get("anchor_nets")
                batches = (
                    chunk_context_packets(
                        target_pcb, board_summary=board_dict, schematic=target_sch,
                        constraint_sheets=constraint_sheets, task_focus=focus_u,
                        target_finding_ids=fids_arg, target_designators=des_arg,
                        target_nets=nets_arg, max_chars=max_chars,
                    )
                    if pkt.char_count > max_chars else [pkt]
                )
            else:
                coll = collect_findings(
                    target_pcb, target_sch,
                    max_decouple_mm=max_decouple_mm, max_gnd_via_mm=max_gnd_via_mm,
                    max_skew_mm=max_skew_mm, board_margin_mil=board_margin_mil,
                    constraint_sheets=constraint_sheets, modules=modules, _defer_cross_doc=True,
                )
                pkt_kw = dict(
                    board_summary=board_dict, finding_collection=coll,
                    cross_module=board_dict.get("cross_module"),
                    schematic=target_sch, constraint_sheets=constraint_sheets,
                    task_focus=focus_u, target_finding_ids=target_finding_ids,
                    target_designators=target_designators, target_nets=target_nets,
                    max_chars=max_chars,
                )
                pkt = build_engineering_context_packet(target_pcb, **pkt_kw)
                batches = chunk_context_packets(target_pcb, **pkt_kw) if pkt.char_count > max_chars else [pkt]
            pkt_dict = pkt.to_dict()
            batches_dicts = [b.to_dict() for b in batches]
        packet_extra["context_packet"] = pkt_dict
        packet_extra["context_batches"] = batches_dicts
        packet_extra["context_batch_count"] = len(batches_dicts)
        packet_extra["traceability"] = pkt_dict.get("traceability") or {}

    if endpoint is not None and packet_extra.get("context_batches") and len(packet_extra["context_batches"]) > 1:
        batches_dicts = packet_extra["context_batches"]
        batch_advices = [
            generate_focused_advice({**boards[chosen_idx], "context_packet": b}, focus_u, endpoint=endpoint, timeout=timeout)
            for b in batches_dicts
        ]
        advice = dict(batch_advices[0])
        _cm = boards[chosen_idx].get("cross_module") or {}
        merged = merge_batch_summaries(
            batch_advices, batches_dicts,
            pcb=_pcbs[chosen_idx] if chosen_idx < len(_pcbs) else _pcbs[0],
            deterministic_relations=_cm.get("evidence_relations") or _cm.get("relations") or (),
        )
        if merged["merged_summary"]:
            advice["llm_advice"] = merged["merged_summary"]
        packet_extra["merged_batch_advice"] = merged
    else:
        advice = generate_focused_advice(boards[chosen_idx], focus_u, endpoint=endpoint, timeout=timeout)

    if egress_info.get("notice"):
        advice = {**advice, "notices": [egress_info["notice"], *(advice.get("notices") or [])]}
    return {
        "ok": True,
        "egress": egress_info,
        "project": report["project"],
        "pcb_index": chosen_idx,
        "pcb_title": boards[chosen_idx]["pcb_title"],
        "board_count": len(boards),
        **advice,
        **packet_extra,
    }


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
                    "report_out",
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


LCEDA_INSTALL_HINT = (
    "请安装嘉立创 EDA 专业版 V4.1.70+ 并将其加入 PATH，或设置环境变量 LCEDA_PRO_BIN / 传入 --lceda-bin；"
    "若仅做离线预览与体检，请使用 --dry-run 或 audit / report。"
)


def run_validate(project: str | Path, *, lceda_bin: str | None = None) -> dict[str, Any]:
    """Run official `lceda-pro format validate` on every `.epcb2` of the project."""
    proj = load_eprj3_project(project)
    try:
        cli = LcedaCli(executable=lceda_bin)
        files: list[dict[str, Any]] = []
        all_ok = True
        for pf in proj.pcb_files:
            r = cli.validate_format(pf, lenient=True)
            val_ok = bool(r.ok and isinstance(r.value, dict) and r.value.get("ok"))
            all_ok = all_ok and val_ok
            files.append(
                {
                    "file": str(pf),
                    "cli_ok": r.ok,
                    "format_ok": val_ok,
                    "summary": (r.value or {}).get("summary") if isinstance(r.value, dict) else r.error,
                }
            )
        return {"ok": all_ok, "project": proj.name, "all_ok": all_ok, "files": files}
    except FileNotFoundError as exc:
        return {
            "ok": False,
            "all_ok": False,
            "project": proj.name,
            "code": "LCEDA_NOT_FOUND",
            "error": f"未找到 lceda-pro 可执行文件：{exc}",
            "hint": LCEDA_INSTALL_HINT,
            "files": [],
        }


def run_tapeout_check(
    target: str | Path,
    *,
    bom_path: str | Path | None = None,
    cpl_path: str | Path | None = None,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
    cpl_pos_tol_mm: float = 1.5,
    rot_tol_deg: float = 5.0,
) -> dict[str, Any]:
    """Lightweight three-way tapeout signoff (`.esch2`/`.epcb2`/BOM/CPL) with tri-state output.

    Uses the board's own paired schematic sheet (``_board_schematic_status``),
    so multi-board projects do not cross-contaminate designators across boards.
    """
    target_path = Path(target)
    name, proj, pcbs, merged_sch = _resolve_project_models(target_path)
    if not pcbs:
        raise FileNotFoundError(f"工程 {target} 中未找到 PCB 文件")

    selected = _select_pcbs_for_report(pcbs, pcb_index=pcb_index, pcb_title=pcb_title, all_boards=False)
    _idx, pcb = selected[0]
    schematic, pairing = _board_schematic_status(proj, pcb) if proj is not None else (merged_sch, "none")

    report = audit_tapeout(
        pcb,
        schematic,
        project_name=name,
        project_dir=_project_dir_for_target(target_path),
        bom_path=bom_path,
        cpl_path=cpl_path,
        cpl_pos_tol_mm=cpl_pos_tol_mm,
        rot_tol_deg=rot_tol_deg,
    )
    out = report.to_dict()
    out["schematic_pairing"] = pairing
    if pairing == "unpaired-merged-fallback":
        out.setdefault("warnings", []).append(
            "多板工程该板未配对到独立原理图页，已降级使用合并原理图（可能存在跨板位号重叠风险）"
        )
    return out


def _project_dir_for_target(target_path: Path) -> Path:
    """Directory searched for BOM/CPL sidecar files for a project target."""
    if target_path.is_dir():
        return target_path
    if target_path.suffix.lower() == ".eprj3":
        return target_path.parent
    if target_path.parent.name.lower() == "pcb":
        return target_path.parent.parent
    return target_path.parent


def run_schematic_check(
    target: str | Path,
    *,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
) -> dict[str, Any]:
    """Schematic-level audit (S1/S2/S3/S4/S5/S7) for one board of a project.

    Uses the board's own paired schematic sheet (``_board_schematic_status``),
    not the merged project schematic, so multi-board projects audit each
    board against its own sheet.
    """
    target_path = Path(target)
    name, proj, pcbs, _merged = _resolve_project_models(target_path)
    if not pcbs:
        raise FileNotFoundError(f"工程 {target} 中未找到 PCB 文件")
    selected = _select_pcbs_for_report(pcbs, pcb_index=pcb_index, pcb_title=pcb_title, all_boards=False)
    _idx, pcb = selected[0]
    schematic, pairing = _board_schematic_status(proj, pcb) if proj is not None else (None, "none")
    out = audit_schematic(schematic, pcb, project_name=name).to_dict()
    out["schematic_pairing"] = pairing
    if pairing == "unpaired-merged-fallback":
        out.setdefault("warnings", []).append(
            "多板工程该板未配对到独立原理图页，已降级使用合并原理图（可能存在跨板位号重叠风险）"
        )
    return out


def run_bom_gate(
    target: str | Path,
    *,
    bom_path: str | Path | None = None,
    cpl_path: str | Path | None = None,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
    require_bom: bool = False,
    strict: bool = False,
    cpl_pos_tol_mm: float = 1.5,
    rot_tol_deg: float = 5.0,
) -> dict[str, Any]:
    """BOM gate (G1-G7) for one board; missing external BOM is UNMEASURED.

    Resolves the board's own paired schematic sheet (``_board_schematic_status``)
    and surfaces ``schematic_pairing`` in the output.
    """
    target_path = Path(target)
    name, proj, pcbs, _merged = _resolve_project_models(target_path)
    if not pcbs:
        raise FileNotFoundError(f"工程 {target} 中未找到 PCB 文件")
    selected = _select_pcbs_for_report(pcbs, pcb_index=pcb_index, pcb_title=pcb_title, all_boards=False)
    _idx, pcb = selected[0]
    schematic, pairing = _board_schematic_status(proj, pcb) if proj is not None else (None, "none")
    report = audit_bom_gate(
        pcb,
        schematic,
        project_name=name,
        project_dir=_project_dir_for_target(target_path),
        bom_path=bom_path,
        cpl_path=cpl_path,
        require_bom=require_bom,
        strict=strict,
        cpl_pos_tol_mm=cpl_pos_tol_mm,
        rot_tol_deg=rot_tol_deg,
    )
    out = report.to_dict()
    out["schematic_pairing"] = pairing
    if pairing == "unpaired-merged-fallback":
        out.setdefault("warnings", []).append(
            "多板工程该板未配对到独立原理图页，已降级使用合并原理图（可能存在跨板位号重叠风险）"
        )
    return out


def _doctor_config_info() -> dict[str, Any]:
    """Config source + endpoint origin for doctor (P2-5; no key values)."""
    from layout_polish.agent.llm_client import env_file_security, resolve_llm_endpoint
    from layout_polish.egress import endpoint_origin

    info = env_file_security()
    try:
        ep = resolve_llm_endpoint()
        info["endpoint_origin"] = endpoint_origin(ep.base_url)
        info["endpoint_is_local"] = ep.is_local
        info["model"] = ep.model
    except Exception:
        info["endpoint_origin"] = ""
    return info


def run_doctor(*, lceda_bin: str | None = None) -> dict[str, Any]:
    """Probe the local JLCEDA Pro CLI bridge (connection, run mode, sessions)."""
    try:
        cli = LcedaCli(executable=lceda_bin)
        doc_res = cli.doctor()
        mode_res = cli.mode_query()
        sess_res = cli.session_list()
        from layout_polish.bridge.lceda_cli import assess_cli_version, parse_cli_version

        return {
            "executable": cli.executable,
            "ok": doc_res.ok,
            "doctor": doc_res.value if doc_res.ok else doc_res.error,
            "mode": mode_res.value if mode_res.ok else mode_res.error,
            "sessions": sess_res.value if sess_res.ok else sess_res.error,
            "compatibility": assess_cli_version(
                parse_cli_version(doc_res.value) if doc_res.ok else None),
            "compatibility_matrix": compatibility_matrix(),
            "config": _doctor_config_info(),
        }
    except FileNotFoundError as exc:
        return {
            "ok": False,
            "executable": None,
            "code": "LCEDA_NOT_FOUND",
            "error": f"未找到 lceda-pro 可执行文件：{exc}",
            "hint": LCEDA_INSTALL_HINT,
            "doctor": None,
            "mode": None,
            "sessions": None,
            "compatibility": None,
            "compatibility_matrix": compatibility_matrix(),
            "config": _doctor_config_info(),
        }


def _project_entry(manifest: Path, source: str, title: str | None = None) -> dict[str, Any]:
    return {
        "name": manifest.stem,
        "path": str(manifest.parent),
        "manifest": str(manifest),
        "source": source,
        "title": title,
    }


def discover_projects(
    *,
    samples_dirs: list[Path] | None = None,
    extra_paths: list[str] | None = None,
    lceda_bin: str | None = None,
    include_sessions: bool = True,
) -> list[dict[str, Any]]:
    """List candidate `.eprj3` projects: open EDA sessions first, then recent paths and samples."""
    found: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(manifest: Path, source: str, title: str | None = None) -> None:
        key = str(manifest.resolve()).lower()
        if key in seen or not manifest.is_file():
            return
        seen.add(key)
        found.append(_project_entry(manifest, source, title))

    if include_sessions:
        try:
            sess = LcedaCli(executable=lceda_bin, timeout=15).session_list()
            sessions = sess.value if sess.ok and isinstance(sess.value, list) else []
            for s in sessions:
                p = s.get("path") if isinstance(s, dict) else None
                if p and s.get("status") == "alive" and str(p).lower().endswith(".eprj3"):
                    add(Path(p), "eda-session", s.get("title"))
        except (OSError, ValueError, subprocess.SubprocessError):
            pass  # EDA not installed / not running: sessions are optional

    for raw in extra_paths or []:
        p = Path(raw)
        manifests = [p] if p.suffix.lower() == ".eprj3" else sorted(p.glob("*.eprj3")) if p.is_dir() else []
        for m in manifests:
            add(m, "recent")

    for sdir in samples_dirs if samples_dirs is not None else [REPO_ROOT / "samples", Path.cwd() / "samples"]:
        if sdir.is_dir():
            for m in sorted(sdir.glob("*/*.eprj3")):
                if not m.parent.name.startswith("_"):
                    add(m, "samples")
    return found


def run_smt_cost(
    target: str | Path,
    *,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
) -> dict[str, Any]:
    """Read-only SMT Extended-to-Basic savings advisor (static catalog
    snapshot, zero egress; savings are estimates for human verification)."""
    return analyze_project_smt_cost(target, pcb_index=pcb_index, pcb_title=pcb_title)


def run_assembly(
    target: str | Path,
    *,
    out: str | Path | None = None,
    side: str = "both",
    format: str | None = None,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
) -> dict[str, Any]:
    """Export an offline interactive SVG/HTML assembly drawing.

    Writes exactly one file at ``out`` (or cwd when omitted); never
    modifies the project.  Visualization only, not manufacturing sign-off.
    """
    return generate_assembly_drawing(
        target, out=out, side=side, format=format,
        pcb_index=pcb_index, pcb_title=pcb_title,
    )


def _resolve_audit_log_arg(audit_log: Any) -> AuditLog | None:
    if audit_log is None or audit_log is True:
        return AuditLog()
    if audit_log is False:
        return None
    return audit_log if isinstance(audit_log, AuditLog) else AuditLog(audit_log)


def get_project_state_snapshot(
    target: str | Path | None = None,
    *,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
    entrypoint: str = "service",
    audit_log: Any = None,
    baseline_fingerprint: str | None = None,
    raw_state: str | None = None,
    ok: bool | None = None,
    freeze_reason: str = "",
    live_snapshot: Any = None,
    live_state_store: Any = None,
    live_link_store: Any = None,
) -> dict[str, Any]:
    """Return unified ProjectStateSnapshot for a disk project or Live Canvas snapshot."""
    log = _resolve_audit_log_arg(audit_log)
    if live_snapshot is not None or live_state_store is not None:
        snap = build_project_state_snapshot(
            entrypoint=entrypoint,
            baseline_fingerprint=baseline_fingerprint,
            raw_state=raw_state,
            ok=ok,
            freeze_reason=freeze_reason,
            live_snapshot=live_snapshot,
            live_state_store=live_state_store,
            live_link_store=live_link_store,
        )
        return {
            "ok": True,
            "project": snap.project_id,
            "canonical_state": snap.canonical_state,
            "reconcile_required": snap.reconcile_required,
            "lease_state": snap.lease_state,
            "current_fingerprint": snap.current_fingerprint,
            "state_snapshot": snap.to_dict(),
        }
    if target is None:
        raise ValueError("需要指定 target 工程路径或 live_snapshot")
    name, _proj, pcbs, _sch = _resolve_project_models(target)
    if pcbs and (pcb_index is not None or (pcb_title is not None and pcb_title.strip())):
        pcbs = [p for _idx, p in _select_pcbs_for_report(pcbs, pcb_index=pcb_index, pcb_title=pcb_title)]
    snap = build_project_state_snapshot(
        pcb_paths=[Path(p.pcb_path) for p in pcbs],
        board_title=pcbs[0].title if pcbs else "",
        entrypoint=entrypoint,
        baseline_fingerprint=baseline_fingerprint,
        raw_state=raw_state,
        ok=ok,
        freeze_reason=freeze_reason,
        audit_log=log,
    )
    return {
        "ok": True,
        "project": name,
        "canonical_state": snap.canonical_state,
        "reconcile_required": snap.reconcile_required,
        "lease_state": snap.lease_state,
        "current_fingerprint": snap.current_fingerprint,
        "state_snapshot": snap.to_dict(),
    }


def reconcile_project_state(
    target: str | Path,
    *,
    confirmed_by: str,
    expected_fingerprint: str,
    restore_backup: str | Path | None = None,
    note: str = "",
    pcb_index: int | None = None,
    pcb_title: str | None = None,
    entrypoint: str = "service",
    audit_log: Any = None,
    validate_format: bool = False,
    lceda_bin: str | None = None,
) -> dict[str, Any]:
    """Re-read disk PCB, validate structure, record reconcile event, and clear expired leases."""
    name, _proj, pcbs, _sch = _resolve_project_models(target)
    if pcbs and (pcb_index is not None or (pcb_title is not None and pcb_title.strip())):
        pcbs = [p for _idx, p in _select_pcbs_for_report(pcbs, pcb_index=pcb_index, pcb_title=pcb_title)]
    log = _resolve_audit_log_arg(audit_log)
    res = reconcile_disk_state(
        [Path(p.pcb_path) for p in pcbs],
        confirmed_by=confirmed_by,
        expected_fingerprint=expected_fingerprint,
        restore_backup=restore_backup,
        note=note,
        entrypoint=entrypoint,
        audit_log=log,
        validate_format=validate_format,
        lceda_bin=lceda_bin,
        board_title=pcbs[0].title if pcbs else "",
    )
    return {"project": name, **res}


def _build_workflow_adapter():
    from layout_polish.agent.workflow_engine import WorkflowServiceAdapter

    return WorkflowServiceAdapter(
        resolve_project_models=_resolve_project_models,
        board_schematic=_board_schematic,
        select_pcbs=_select_pcbs_for_report,
        collect_findings=collect_findings,
        aggregate_findings=aggregate_findings,
        build_recommendations=build_board_recommendations,
        run_selective_fix=run_selective_fix,
        collect_cross_doc=_collect_cross_doc_findings_for_modules,
    )


def run_staged_workflow(target: str | Path, **kwargs: Any) -> dict[str, Any]:
    """Execute the 9-stage resumable workflow through WorkflowServiceAdapter."""
    from layout_polish.agent.workflow_engine import run_staged_workflow as _engine_run

    kwargs.setdefault("adapter", _build_workflow_adapter())
    return _engine_run(target, **kwargs)


def build_board_cross_module_bundle(
    pcb: Any,
    snap: Any,
    board_sch: Any,
    finding_col: FindingCollection,
    ctx_out: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    """Assemble Studio findings, 7-class cross-module correlation, and M6 summary."""
    role_tbl = ctx_out.get("role_table")
    mcfg = ctx_out.get("multilayer_config")
    dispatch = ctx_out.get("dispatch")
    topo = ctx_out.get("topology")
    stitch = ctx_out.get("stitching_report")
    if topo is None and role_tbl is not None and pcb.vias and snap.diff_audit.pairs:
        topo = build_cross_layer_topology(pcb, role_table=role_tbl, config=mcfg)
        stitch = assess_layer_change_stitching(pcb, topo, role_table=role_tbl, config=mcfg)
    m6_summary: dict[str, Any] | None = None
    if role_tbl is not None and dispatch is not None:
        declared = role_tbl.declared_layer_count or 0
        if dispatch.route == "multilayer" or declared >= 4:
            rrs = [m.return_risk for m in snap.ground.power_modules if m.return_risk]
            m6_summary = _build_m6_multilayer_summary(
                pcb, mcfg=mcfg, role_table=role_tbl, dispatch=dispatch,
                return_risks=rrs, topo=topo, stitch=stitch,
            )
    agg = aggregate_findings(
        finding_col.findings,
        pcb=pcb,
        role_table=role_tbl,
        topology=topo,
        stitching_report=stitch,
        diff_audit=snap.diff_audit,
        decouple_audit=snap.decouple,
        ground_audit=snap.ground,
        schematic=board_sch,
        constraint_sheets=ctx_out.get("constraint_sheets"),
    )
    agg_dict = agg.to_dict()
    findings_dict = finding_col.to_dict()
    for fd in findings_dict["findings"]:
        rel = agg.related_by_finding.get(fd["finding_id"])
        if rel:
            fd["related_finding_ids"] = list(rel)
    return findings_dict, agg_dict, m6_summary


def resume_staged_workflow(workflow_id: str, **kwargs: Any) -> dict[str, Any]:
    """Resume a Stage-6 paused workflow from Stages 7-9 after fingerprint verification."""
    from layout_polish.agent.workflow_engine import resume_workflow as _engine_resume

    kwargs.setdefault("adapter", _build_workflow_adapter())
    return _engine_resume(workflow_id, **kwargs)
