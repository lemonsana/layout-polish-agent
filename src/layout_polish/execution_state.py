"""Unified execution state machine, project state envelope, persistent nonce registry, and disk reconcile.

Layer 0 contract module: zero dependencies on ``services`` or ``server`` to keep
the import graph strictly acyclic.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any

from layout_polish.audit_log import AuditLog, AuditLogError, file_sha256, project_stream_key
from layout_polish.execution_token import TOKEN_TTL_SECONDS, fingerprint_paths, token_nonce
from layout_polish.write_lease import clear_reconciled_lease_and_claims, has_unknown_claim_for_key, inspect_lease, lease_dir


class ExecutionState(str, Enum):
    """Canonical 8-state execution lifecycle shared across CLI, MCP, Studio, and Live Canvas."""

    PENDING, VALIDATING, APPLYING, APPLIED = "PENDING", "VALIDATING", "APPLYING", "APPLIED"
    APPLIED_VERIFIED, FAILED, ROLLED_BACK, STATE_UNKNOWN = "APPLIED_VERIFIED", "FAILED", "ROLLED_BACK", "STATE_UNKNOWN"


_EXACT_STATE_MAP: dict[str, ExecutionState] = {
    alias: canonical
    for canonical, aliases in (
        (ExecutionState.PENDING, ("PENDING", "PREVIEW", "QUEUED")),
        (ExecutionState.VALIDATING, ("VALIDATING", "STARTED", "IN_PROGRESS")),
        (ExecutionState.APPLYING, ("APPLYING", "DELIVERED", "DISPATCHED")),
        (ExecutionState.APPLIED, ("APPLIED", "APPLIED_UNVERIFIED", "APPLIED_UNVERIFIED_FORMAT", "PARTIAL_SUCCESS", "PARTIAL_SUCCESS_KEPT", "PARTIAL")),
        (ExecutionState.APPLIED_VERIFIED, ("APPLIED_VERIFIED", "COMMITTED", "RESTORED_VERIFIED", "COMPLETED", "SUCCEEDED")),
        (ExecutionState.FAILED, ("FAILED", "FAILED_NO_CHANGES", "BLOCKED", "SKIPPED", "CANCELLED", "VOID", "EXPIRED")),
        (ExecutionState.ROLLED_BACK, ("ROLLED_BACK", "ROLLBACK_VERIFIED", "PARTIAL_FAILURE_ROLLED_BACK")),
        (ExecutionState.STATE_UNKNOWN, ("STATE_UNKNOWN", "ROLLBACK_FAILED_STATE_UNKNOWN", "WRITE_LEASE_EXPIRED_STATE_UNKNOWN")),
    )
    for alias in aliases
}


def normalize_execution_state(raw_state: str | None, *, ok: bool | None = None) -> str:
    """Map legacy CLI/selective/live/link/sync states into the 8 canonical states (fail-closed)."""
    upper = (raw_state or "").strip().upper()
    if not upper:
        return ExecutionState.STATE_UNKNOWN.value
    if upper == "DONE":
        return ExecutionState.APPLIED_VERIFIED.value if ok is True else (ExecutionState.FAILED.value if ok is False else ExecutionState.STATE_UNKNOWN.value)
    mapped = _EXACT_STATE_MAP.get(upper)
    return mapped.value if mapped is not None else ExecutionState.STATE_UNKNOWN.value


@dataclass
class ProjectStateSnapshot:
    """Unified project state envelope across disk (CLI/MCP/Studio) and Live Canvas."""

    project_id: str
    board_title: str
    pcb_path: str
    pcb_uuid: str
    entrypoint: str
    baseline_fingerprint: str
    current_fingerprint: str
    snapshot_id: str | None = None
    last_snapshot_path: str | None = None
    canonical_state: str = ExecutionState.PENDING.value
    raw_state: str = ExecutionState.PENDING.value
    freeze_reason: str = ""
    lease_state: str = "NONE"  # NONE | ACTIVE | EXPIRED_UNKNOWN
    reconcile_required: bool = False
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _extract_nonce(token_or_nonce: str | None) -> str:
    raw = (token_or_nonce or "").strip()
    return "" if not raw else (token_nonce(raw) if "." in raw else raw)


def _token_expires_at(token_or_nonce: str | None, *, now: float | None = None) -> float:
    cur, raw = (time.time() if now is None else float(now)), (token_or_nonce or "").strip()
    if "." in raw:
        try:
            payload = json.loads(base64.urlsafe_b64decode(raw.rsplit(".", 1)[0].encode()).decode("utf-8"))
            issued, ttl = int(payload.get("issued_at") or 0), int(payload.get("ttl") or TOKEN_TTL_SECONDS)
            if issued > 0:
                return float(issued + ttl)
        except Exception:
            pass
    return cur + TOKEN_TTL_SECONDS


def _nonce_file(nonce: str) -> Path:
    return lease_dir() / "nonces" / f"{hashlib.sha256(nonce.encode('utf-8')).hexdigest()}.json"


def _prune_old_nonces(nonces_dir: Path, now: float) -> None:
    try:
        for item in nonces_dir.glob("*.json"):
            try:
                exp = float(json.loads(item.read_text(encoding="utf-8")).get("expires_at") or 0.0)
                if exp > 0 and exp + 86400.0 < now:
                    item.unlink()
            except (OSError, ValueError):
                continue
    except OSError:
        pass


def is_token_nonce_consumed(token_or_nonce: str | None, *, now: float | None = None) -> bool:
    """Read-only check: True if this token's nonce was already consumed on disk."""
    nonce = _extract_nonce(token_or_nonce)
    path = _nonce_file(nonce) if nonce else None
    if not path or not path.is_file():
        return False
    cur = time.time() if now is None else float(now)
    try:
        exp = json.loads(path.read_text(encoding="utf-8")).get("expires_at")
        return True if exp is None else float(exp) >= cur
    except (OSError, ValueError):
        return True


def consume_token_nonce(
    token_or_nonce: str | None, *, command: str = "", entrypoint: str = "",
    expires_at: float | None = None, now: float | None = None,
) -> tuple[bool, str]:
    """Atomically claim a token nonce across processes via O_EXCL + fsync."""
    nonce = _extract_nonce(token_or_nonce)
    if not nonce:
        return False, "AUTHORIZATION_TOKEN_INVALID"
    cur = time.time() if now is None else float(now)
    exp = float(expires_at) if expires_at is not None else _token_expires_at(token_or_nonce, now=cur)
    path = _nonce_file(nonce)
    path.parent.mkdir(parents=True, exist_ok=True)
    _prune_old_nonces(path.parent, cur)
    record = {"nonce": nonce, "command": str(command or ""), "entrypoint": str(entrypoint or ""), "consumed_at": cur, "expires_at": exp, "pid": os.getpid()}
    for attempt in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            try:
                existing_exp = json.loads(path.read_text(encoding="utf-8")).get("expires_at")
                if existing_exp is not None and float(existing_exp) < cur and attempt == 0:
                    path.unlink(missing_ok=True)
                    continue
            except (OSError, ValueError):
                pass
            return False, "AUTHORIZATION_TOKEN_REPLAYED"
    else:
        return False, "AUTHORIZATION_TOKEN_REPLAYED"
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(record, fh, ensure_ascii=False)
        fh.flush()
        os.fsync(fh.fileno())
    from layout_polish.execution_token import mark_operation_consumed
    mark_operation_consumed(nonce, consumed_at=cur)
    return True, ""


def _latest_disk_snapshot_path(pcb_paths: list[Path]) -> str | None:
    if not pcb_paths:
        return None
    from layout_polish.parser.epcb2_writer import default_backup_dir

    candidates = [
        item for p in pcb_paths for bdir in (default_backup_dir(p),)
        if bdir.is_dir() for item in bdir.glob("*.epcb2.bak")
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda item: item.stat().st_mtime, reverse=True)
    return str(candidates[0].resolve())


def _build_live_snapshot(
    *, board_title: str, project_id: str, pcb_uuid: str, entrypoint: str,
    baseline_fingerprint: str | None, snapshot_id: str | None, last_snapshot_path: str | None,
    raw_state: str | None, ok: bool | None, freeze_reason: str,
    live_snapshot: Any, live_state_store: Any, live_link_store: Any,
) -> ProjectStateSnapshot:
    eff_uuid = str(getattr(live_snapshot, "active_pcb_uuid", "") or pcb_uuid or "")
    eff_sid = str(getattr(live_snapshot, "snapshot_id", "") or snapshot_id or "") or None
    cur_fp = str(getattr(live_snapshot, "content_hash", "") or "")
    frozen = live_state_store.get_frozen(eff_uuid) if (live_state_store is not None and eff_uuid) else None
    eff_raw, eff_reason = raw_state, freeze_reason
    if frozen is not None:
        eff_raw = eff_raw or "STATE_UNKNOWN"
        eff_reason = eff_reason or str(frozen.get("reason") or "STATE_UNKNOWN")
    elif eff_raw is None and live_link_store is not None and eff_uuid:
        active_req = live_link_store.active_apply(eff_uuid)
        if active_req is not None:
            eff_raw = str(active_req.get("status") or "PENDING")
    eff_raw = eff_raw or ExecutionState.PENDING.value
    canonical = normalize_execution_state(eff_raw, ok=ok)
    return ProjectStateSnapshot(
        project_id=project_id or (f"live:{eff_sid}" if eff_sid else f"live:{eff_uuid}"),
        board_title=str(getattr(live_snapshot, "active_pcb_title", "") or board_title or ""),
        pcb_path=str(getattr(live_snapshot, "active_pcb_path", "") or ""), pcb_uuid=eff_uuid,
        entrypoint=entrypoint, baseline_fingerprint=baseline_fingerprint if baseline_fingerprint is not None else cur_fp,
        current_fingerprint=cur_fp, snapshot_id=eff_sid, last_snapshot_path=last_snapshot_path,
        canonical_state=canonical, raw_state=eff_raw, freeze_reason=eff_reason, lease_state="NONE",
        reconcile_required=frozen is not None or canonical == ExecutionState.STATE_UNKNOWN.value,
    )


def build_project_state_snapshot(
    *,
    pcb_paths: list[Path] | None = None, board_title: str = "", project_id: str = "",
    pcb_uuid: str = "", entrypoint: str = "service", baseline_fingerprint: str | None = None,
    snapshot_id: str | None = None, last_snapshot_path: str | None = None,
    raw_state: str | None = None, ok: bool | None = None, freeze_reason: str = "",
    audit_log: AuditLog | None = None, live_snapshot: Any = None,
    live_state_store: Any = None, live_link_store: Any = None,
) -> ProjectStateSnapshot:
    """Build a unified ProjectStateSnapshot for either disk or Live Canvas projects."""
    if live_snapshot is not None or (live_state_store is not None and pcb_uuid):
        return _build_live_snapshot(
            board_title=board_title, project_id=project_id, pcb_uuid=pcb_uuid, entrypoint=entrypoint,
            baseline_fingerprint=baseline_fingerprint, snapshot_id=snapshot_id,
            last_snapshot_path=last_snapshot_path, raw_state=raw_state, ok=ok, freeze_reason=freeze_reason,
            live_snapshot=live_snapshot, live_state_store=live_state_store, live_link_store=live_link_store,
        )

    resolved_pcbs = [Path(p).resolve() for p in (pcb_paths or [])]
    cur_fp = fingerprint_paths(resolved_pcbs) if resolved_pcbs else ""
    eff_proj = project_id or (project_stream_key(resolved_pcbs) if resolved_pcbs else "no-project")
    lease_key = "|".join(sorted(str(p) for p in resolved_pcbs))
    lease_state = str(inspect_lease(lease_key)["lease_state"]) if lease_key else "NONE"
    unknown_claim = has_unknown_claim_for_key(lease_key) if lease_key else False
    hist = audit_log.read_project_history(eff_proj) if (audit_log is not None and resolved_pcbs) else []
    last_ev = hist[-1] if hist else None

    eff_raw, eff_ok, eff_reason, reconcile_req = raw_state, ok, freeze_reason, False
    if lease_state == "EXPIRED_UNKNOWN":
        eff_raw, eff_reason, reconcile_req = eff_raw or "WRITE_LEASE_EXPIRED_STATE_UNKNOWN", eff_reason or "写租约已过期，持有者可能在写盘中途崩溃", True
    elif unknown_claim:
        eff_raw, eff_reason, reconcile_req = eff_raw or "STATE_UNKNOWN", eff_reason or "存在未收口的 STATE_UNKNOWN 写请求", True
    elif eff_raw is None:
        if lease_state == "ACTIVE":
            eff_raw = "APPLYING"
        elif last_ev is not None:
            eff_raw = str(last_ev.get("status") or ExecutionState.PENDING.value)
            eff_ok = last_ev.get("ok") if eff_ok is None else eff_ok
            if last_ev.get("reconcile_required"):
                reconcile_req, eff_reason = True, eff_reason or str(last_ev.get("error_code") or eff_raw)
        else:
            eff_raw = ExecutionState.PENDING.value

    canonical = normalize_execution_state(eff_raw, ok=eff_ok)
    reconcile_req = reconcile_req or (canonical == ExecutionState.STATE_UNKNOWN.value)
    snap_path = last_snapshot_path
    if snap_path is None and last_ev is not None:
        paths = last_ev.get("snapshot_paths") or []
        snap_path = str(paths[0]) if isinstance(paths, list) and paths else last_ev.get("pre_restore_backup")
    snap_path = snap_path or _latest_disk_snapshot_path(resolved_pcbs)
    return ProjectStateSnapshot(
        project_id=eff_proj, board_title=board_title,
        pcb_path=str(resolved_pcbs[0]) if resolved_pcbs else "", pcb_uuid=pcb_uuid, entrypoint=entrypoint,
        baseline_fingerprint=baseline_fingerprint if baseline_fingerprint is not None else cur_fp,
        current_fingerprint=cur_fp, snapshot_id=snapshot_id,
        last_snapshot_path=str(snap_path) if snap_path else None, canonical_state=canonical,
        raw_state=eff_raw, freeze_reason=eff_reason, lease_state=lease_state, reconcile_required=reconcile_req,
    )


def _resolve_owned_backup(pcb_paths: list[Path], restore_backup: str | Path) -> Path:
    from layout_polish.parser.epcb2_writer import default_backup_dir

    ref = str(restore_backup).strip()
    if not ref:
        raise ValueError("restore_backup 不能为空")
    allowed = [d for p in pcb_paths for d in (default_backup_dir(p), p.parent, p.parent.parent / ".layout_polish_backups")]
    candidates = [item.resolve() for d in allowed if d.is_dir() for item in d.glob("*.epcb2.bak") if item.is_file()]
    try:
        ref_resolved = Path(ref).resolve()
    except OSError:
        ref_resolved = None
    for cand in candidates:
        if cand.name == ref or str(cand) == ref or (ref_resolved is not None and cand == ref_resolved):
            return cand
    raise FileNotFoundError(f"未找到属于当前工程的合法 .epcb2.bak 备份：{restore_backup}")


def reconcile_disk_state(
    target_pcbs: list[Path], *, confirmed_by: str, expected_fingerprint: str,
    restore_backup: str | Path | None = None, note: str = "", entrypoint: str = "service",
    audit_log: AuditLog | None = None, validate_format: bool = False,
    lceda_bin: str | None = None, board_title: str = "",
) -> dict[str, Any]:
    """Re-read disk `.epcb2`, validate integrity, log reconcile, and clear expired leases/claims."""
    from layout_polish.parser.epcb2_writer import Epcb2Writer, _atomic_write_bytes, default_backup_dir, restore_snapshot
    from layout_polish.parser.eprj3_loader import invalidate_parse_cache, load_pcb_file

    pcb_paths = [Path(p).resolve() for p in target_pcbs]
    if not pcb_paths:
        raise FileNotFoundError("未找到需要核对的 .epcb2 文件")
    log = audit_log if audit_log is not None else AuditLog()

    def _fail(code: str, msg: str, *, req: bool = True, **extra: Any) -> dict[str, Any]:
        snap = build_project_state_snapshot(pcb_paths=pcb_paths, board_title=board_title, entrypoint=entrypoint, audit_log=log)
        return {"ok": False, "error_code": code, "error": msg, "reconcile_required": req, "state_snapshot": snap.to_dict(), **extra}

    confirmer = (confirmed_by or "").strip()
    if not confirmer:
        return _fail("RECONCILE_REJECTED", "对账需要非空确认人（confirmed_by）")

    reconcile_started_at = time.time()
    lease_key = "|".join(sorted(str(p) for p in pcb_paths))
    if inspect_lease(lease_key)["lease_state"] == "ACTIVE":
        return _fail("WRITE_LEASE_BUSY", "写租约仍在有效期内（另一进程可能正在写入），禁止对账清理",
                     req=build_project_state_snapshot(pcb_paths=pcb_paths, board_title=board_title, entrypoint=entrypoint, audit_log=log).reconcile_required)

    for p in pcb_paths:
        invalidate_parse_cache(p)
    current_fp = fingerprint_paths(pcb_paths)
    exp_fp = (expected_fingerprint or "").strip()
    if not exp_fp or exp_fp != current_fp:
        return _fail("RECONCILE_FINGERPRINT_MISMATCH", "磁盘当前指纹与 expected_fingerprint 不一致，请重新读取工程现况后再确认对账",
                     expected_fingerprint=exp_fp, current_fingerprint=current_fp)

    backup_used = target_restored = pre_restore_bytes = safety_path = None
    reconcile_status = ExecutionState.APPLIED_VERIFIED.value
    if restore_backup is not None and str(restore_backup).strip():
        backup_used = _resolve_owned_backup(pcb_paths, restore_backup)
        try:
            Epcb2Writer(backup_used); load_pcb_file(backup_used)
        except Exception as exc:
            return _fail("INVALID_SNAPSHOT_FORMAT", f"对账恢复备份校验失败：{exc}")
        matched = sorted((p for p in pcb_paths if backup_used.name.startswith((f"{p.stem}_", f"{p.stem}.epcb2"))), key=lambda p: len(p.stem), reverse=True)
        if not matched and len(pcb_paths) > 1:
            raise ValueError(f"备份 {backup_used.name} 无法唯一匹配多板工程中的目标 PCB，已拒绝恢复")
        target_restored = matched[0] if matched else pcb_paths[0]
        pre_restore_bytes = target_restored.read_bytes()
        bdir = default_backup_dir(target_restored)
        bdir.mkdir(parents=True, exist_ok=True)
        safety_path = (bdir / f"{target_restored.stem}_prereconcile_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.epcb2.bak").resolve()
        _atomic_write_bytes(safety_path, pre_restore_bytes)
        restore_snapshot(backup_used, target_restored)
        reconcile_status = ExecutionState.ROLLED_BACK.value

    def _revert_restored() -> None:
        if target_restored is not None and pre_restore_bytes is not None:
            _atomic_write_bytes(target_restored, pre_restore_bytes)
            invalidate_parse_cache(target_restored)

    try:
        for p in pcb_paths:
            load_pcb_file(p)
        if validate_format:
            from layout_polish.bridge.lceda_cli import LcedaCli
            cli = LcedaCli(executable=lceda_bin)
            for p in pcb_paths:
                vres = cli.validate_format(p, lenient=True, max_problems=50)
                if not vres.ok or not isinstance(vres.value, dict) or not vres.value.get("ok"):
                    raise ValueError(f"format validate 未通过：{p.name}")
    except Exception as exc:
        _revert_restored()
        return _fail("RECONCILE_VALIDATION_FAILED", f"对账重读校验失败，拒绝解除冻结：{exc}")

    after_fp = fingerprint_paths(pcb_paths)
    try:
        stored = log.append({
            "event_type": "reconcile", "entrypoint": entrypoint, "command": "reconcile",
            "project_fingerprint": after_fp, "project_stream": project_stream_key(pcb_paths),
            "before_fingerprint": current_fp, "after_fingerprint": after_fp, "confirmed_by": confirmer,
            "note": str(note or ""), "restore_backup": str(backup_used) if backup_used is not None else None,
            "pre_restore_backup": str(safety_path) if safety_path is not None else None,
            "file_sha256_after": file_sha256(pcb_paths[0]), "status": reconcile_status, "reconcile_required": False, "ok": True,
        })
    except AuditLogError as exc:
        _revert_restored()
        return _fail("AUDIT_LOG_UNAVAILABLE", f"审计日志不可写，拒绝清理过期租约：{exc}")

    cleared = clear_reconciled_lease_and_claims(
        lease_key, started_at=reconcile_started_at)
    snap = build_project_state_snapshot(
        pcb_paths=pcb_paths, board_title=board_title, entrypoint=entrypoint, baseline_fingerprint=after_fp,
        last_snapshot_path=str(safety_path or backup_used) if (safety_path or backup_used) else None,
        raw_state=reconcile_status, ok=True, audit_log=log,
    )
    return {
        "ok": True, "status": reconcile_status, "canonical_state": snap.canonical_state,
        "confirmed_by": confirmer, "before_fingerprint": current_fp, "current_fingerprint": after_fp,
        "restore_backup": str(backup_used) if backup_used is not None else None, "reconcile_required": False,
        **cleared, "state_snapshot": snap.to_dict(),
        "audit": {"event_hash": stored.get("event_hash"), "stream_seq": stored.get("stream_seq"), "log_path": str(log.path_for(after_fp))},
    }
