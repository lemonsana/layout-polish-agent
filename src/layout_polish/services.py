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
from layout_polish.board_context import board_context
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
from layout_polish.checkers.constraint_sheet import ConstraintSheetStore, assess_constraint_coverage
from layout_polish.checkers.cross_layer import build_cross_layer_topology
from layout_polish.checkers.decoupling import _ic_chip_models, audit_decoupling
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
from layout_polish.layout_gate import assess_layout_gate, is_layout_gate_relevant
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
            # B-line (M345): UNROUTED pairs are CI errors, and coupling /
            # end-to-end WARN conclusions must not be lost in CI totals.
            totals["M4"]["error"] += sum(
                1
                for p in pairs
                if isinstance(p, dict)
                and str(p.get("status", "")).upper() in ("ERROR", "UNROUTED")
            )
            totals["M4"]["warn"] += sum(
                1
                for p in pairs
                if isinstance(p, dict)
                and (
                    str(p.get("status", "")).upper() == "WARN"
                    or str((p.get("coupling") or {}).get("coupling_status", "")).upper()
                    in ("WARN", "UNROUTED", "UNKNOWN")
                    or str(p.get("end_to_end_status", "")).upper() == "WARN"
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
    return AuditExitVerdict(
        fail_on=mode,
        passed=not blocked,
        exit_code=1 if blocked else 0,
        error_count=total_errors,
        warn_count=total_warns,
        by_module=totals,
    ).to_dict()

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
            "reason_counts": dict(getattr(stitch, "reason_counts", {}) or {}),
            "non_intact_count": len(non_intact),
            "assessments": non_intact[:50],
            # Compact all-events list (incl. intact A) for the Studio
            # M6c layer-change heat layer; verdict A/B/C per event.
            "events": [
                {"x": round(a.x, 2), "y": round(a.y, 2),
                 "net": a.net, "via_id": a.via_id,
                 "from_layer": a.from_layer, "to_layer": a.to_layer,
                 "verdict": a.verdict}
                for a in stitch.assessments
            ],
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
    # DS coverage is always reported (enabled or not): default-off must
    # not read as "datasheet-checked, no problems".
    board_summary["datasheet_coverage"] = assess_constraint_coverage(
        ds_active, _ic_chip_models(pcb, comp_models))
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
        with board_context(pcb):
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
            "datasheet_coverage": assess_constraint_coverage(
                eff_sheets, _ic_chip_models(pcb, comp_models)),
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
        # Stage 3: routing- vs layout-level gate assessments for
        # decoupling/return findings, so the user can confirm an
        # assessment hash before any layout-level repair is attempted.
        board_dict["layout_gate_assessments"] = [
            assess_layout_gate(f, pcb,
                               board_fingerprint=coll.fingerprint).to_dict()
            for f in coll.findings if is_layout_gate_relevant(f)
        ]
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


from layout_polish.service_report import (  # noqa: E402,F401  (public service facade re-exports)
    _resolve_multilayer_config_arg,
    _board_schematic,
    _schematic_model_maps,
    _audit_single_snapshot,
    _slugify_board_name,
    _select_pcbs_for_report,
    _match_after_pcb,
    _aggregate_metrics,
    _write_multi_board_index_html,
    run_report,
    run_advise,
)
from layout_polish.service_writes import (  # noqa: E402,F401  (public service facade re-exports)
    _enter_disk_write_gate,
    _board_schematic_status,
    _finish_bulk_write,
    _handle_write_exception,
    run_pin_labels,
    run_silkscreen,
    run_chamfer,
    run_gnd_vias,
)
from layout_polish.service_selective import (  # noqa: E402,F401  (public service facade re-exports)
    _SELECTIVE_RESULT_REGISTRY,
    _SELECTIVE_REGISTRY_LOCK,
    _SELECTIVE_BATCH_ORDER,
    _OPTIMIZER_OPTS,
    _GND_NETS,
    _filter_opts,
    _split_ids,
    _action_finding_ids,
    _expected_state_found,
    _run_selective_board,
    run_selective_fix,
)
from layout_polish.service_tools import (  # noqa: E402,F401  (public service facade re-exports)
    LCEDA_INSTALL_HINT,
    run_validate,
    run_tapeout_check,
    _project_dir_for_target,
    run_schematic_check,
    run_bom_gate,
    _doctor_config_info,
    run_doctor,
    _project_entry,
    discover_projects,
    run_smt_cost,
    run_assembly,
    _resolve_audit_log_arg,
    get_project_state_snapshot,
    reconcile_project_state,
    _build_workflow_adapter,
    run_staged_workflow,
    build_board_cross_module_bundle,
    resume_staged_workflow,
)
from layout_polish.service_workflow import (  # noqa: E402,F401  (public service facade re-exports)
    _normalize_workflow_steps,
    _snapshot_target_for_compare,
    run_workflow_pipeline,
)
