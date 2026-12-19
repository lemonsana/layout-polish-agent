"""Audit-log event helpers for service orchestration (extracted from services.py)."""
from __future__ import annotations

import uuid
from typing import Any

from layout_polish.audit_log import AuditLog, AuditLogError, file_sha256, project_stream_key, token_hash
from layout_polish.execution_token import fingerprint_paths
from layout_polish.service_contracts import AuditFinishOutcome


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
        # Stage 3/4 basis in the audit hash chain: why each item was
        # allowed / fell back, and the layout-gate assessments.
        "repair_authorization": board.get("repair_authorization"),
        "permission_mode": board.get("permission_mode"),
        "permission_decisions": board.get("permission_decisions") or [],
        "authorization_decisions": board.get("authorization_decisions") or [],
        "layout_gate_assessments": board.get("layout_gate_assessments") or [],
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
    outcome = AuditFinishOutcome(
        status=final_status,
        ok=ok_claim and final_status not in ("FAILED", "STATE_UNKNOWN", "ROLLED_BACK"),
        reconcile_required=final_status == "STATE_UNKNOWN",
    )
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
        "reconcile_required": outcome.reconcile_required,
        "status": outcome.status,
        "ok": outcome.ok,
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
