"""Disk write transactions, leases, fingerprint guards and state snapshots.

Extracted from services.py so write safety has a single responsibility module.
"""
from __future__ import annotations

import hashlib as _hl
import shutil as _sh
import uuid as _uuid
from pathlib import Path
from typing import Any

from layout_polish.audit_log import AuditLog, token_hash as _th
from layout_polish.execution_state import build_project_state_snapshot
from layout_polish.execution_token import fingerprint_paths
from layout_polish.parser.eprj3_loader import PcbModel, invalidate_parse_cache
from layout_polish.service_contracts import Refusal, SnapshotDecision, TransactionOutcome
from layout_polish.verification import verification_scope
from layout_polish.write_lease import (
    LeaseBusy,
    LeaseExpiredUnknown,
    LeaseStateError,
    acquire_lease,
)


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
            Refusal("STATE_UNKNOWN", reconcile_required=True).apply_to(result)
        else:
            state = "ROLLED_BACK"
            Refusal("PARTIAL_FAILURE_ROLLED_BACK").apply_to(result)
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
        Refusal("").apply_to(result)
    elif not applied:
        state = "FAILED_NO_CHANGES"
        Refusal("").apply_to(result)
    elif blocked and applied:
        state = "PARTIAL_SUCCESS"
    outcome = TransactionOutcome(
        mode="keep_partial_success" if keep_partial_success else "all_or_nothing",
        state=state,
        applied=applied if state != "ROLLED_BACK" else [],
        rolled_back=applied if state == "ROLLED_BACK" else [],
        failed=failed,
        blocked_or_skipped=blocked,
        unknown=rollback["unknown_boards"],
        rolled_back_boards=rollback["rolled_back_boards"],
        manifest=(txn or {}).get("manifest") or [],
        transaction_id=(txn or {}).get("transaction_id"),
    )
    result["transaction"] = outcome.to_dict()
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
        return None, Refusal(
            "WRITE_LEASE_BUSY",
            "同一工程已有写事务在其他进程执行，未改盘；请等待其完成",
            extras={
                "lease_holder": {k: exc.holder.get(k) for k in ("holder", "pid", "acquired_at")},
                "boards": [], "board_count": 0,
            },
        ).to_dict()
    except LeaseExpiredUnknown as exc:
        return None, Refusal(
            "WRITE_LEASE_EXPIRED_STATE_UNKNOWN",
            "写租约已过期，持有者可能在写盘中途崩溃；拒绝自动接管，"
            "请先核对工程状态（reconcile）后再重试",
            reconcile_required=True,
            extras={
                "lease_holder": {k: exc.holder.get(k) for k in ("holder", "pid", "acquired_at")},
                "boards": [], "board_count": 0,
            },
        ).to_dict()
    except LeaseStateError as exc:
        return None, Refusal(
            "WRITE_LEASE_UNAVAILABLE",
            f"{exc}；未改盘",
            extras={"boards": [], "board_count": 0},
        ).to_dict()
    except OSError as exc:
        return None, Refusal(
            "WRITE_LEASE_UNAVAILABLE",
            f"写租约不可用，未改盘：{exc}",
            extras={"boards": [], "board_count": 0},
        ).to_dict()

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
        return Refusal(
            "PCB_CHANGED",
            "未改盘：工程 PCB 指纹已变化，与预期基线不一致，请重新预演确认。",
            extras={
                "expected_fingerprint": exp,
                "current_fingerprint": current,
                "board_count": 0,
                "boards": [],
            },
        ).to_dict()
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
    if raw_state is None:
        raw_state = "FAILED"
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
    decision = SnapshotDecision(raw_state=raw_state, ok=bool(ok_flag))
    snap = build_project_state_snapshot(
        pcb_paths=pcb_paths,
        board_title=pcbs[0].title if pcbs else "",
        entrypoint=entrypoint,
        baseline_fingerprint=baseline_fp,
        raw_state=decision.raw_state,
        ok=decision.ok,
        audit_log=audit_log,
    )
    if not dry_run:
        result["ok"] = decision.ok
    result["state_snapshot"] = snap.to_dict()
    result["canonical_state"] = snap.canonical_state
    return result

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
    return Refusal(
        "BOARD_OUTLINE_OPEN",
        "板框存在未闭合线段；该操作依赖板边/板框，拒绝写入",
        extras={"project": project, "dry_run": dry_run, "status": "BLOCKED", "boards": boards},
    ).to_dict()
