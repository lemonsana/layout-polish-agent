"""Server-side human approval queue for agent/LLM write operations.

Models may only propose a write (dry-run preview). The server stores the
canonical tool name + arguments + execution token in this queue keyed by an
opaque ``operation_id``. A human approves or rejects the operation through a
local CLI/HTTP surface; the model can then execute it by referencing only the
``operation_id``. Real-write calls are resolved from the stored record, never
from model-supplied paths, options or a ``yolo`` flag.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

from layout_polish.audit_log import default_audit_dir
from layout_polish.write_lease import _FileMutex

_OP_ID_RE = re.compile(r"^op_[0-9a-f]{16,32}$")
_WRITE_TOOLS = frozenset({
    "optimize_silkscreen",
    "generate_pin_labels",
    "chamfer_tracks",
    "add_ground_vias",
    "run_selective_fix",
    "run_workflow_pipeline",
})
_FORBIDDEN_KEYS = frozenset({"yolo", "yolo_authorized", "force", "skip_approval"})


class ApprovalError(Exception):
    """Deterministic approval-queue error with a machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def approval_dir() -> Path:
    override = os.environ.get("LAYOUT_POLISH_APPROVAL_DIR")
    if override:
        return Path(override).expanduser()
    return default_audit_dir().parent / "approvals"


def _ops_dir() -> Path:
    return approval_dir() / "operations"


def _lock_path(operation_id: str) -> Path:
    digest = hashlib.sha256(operation_id.encode("utf-8")).hexdigest()
    return approval_dir() / "locks" / f"{digest}.lock"


def _op_path(operation_id: str) -> Path:
    if not _OP_ID_RE.match(operation_id or ""):
        raise ApprovalError("APPROVAL_NOT_FOUND", f"无效的 operation_id：{operation_id}")
    return _ops_dir() / f"{operation_id}.json"


def _reject_forbidden_args(value: Any, path: str = "arguments") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).lower() in _FORBIDDEN_KEYS:
                raise ApprovalError(
                    "APPROVAL_FORBIDDEN_ARGUMENT",
                    f"不允许通过模型传入 {key}；写授权必须由服务端审批队列完成。",
                )
            _reject_forbidden_args(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _reject_forbidden_args(item, f"{path}[{index}]")


def _json_safe(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def _read(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_atomic(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as fh:
            json.dump(record, fh, ensure_ascii=False, indent=2, default=str)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _locked(operation_id: str):
    return _FileMutex(_lock_path(operation_id))


def _now(now: float | None) -> float:
    return float(now) if now is not None else time.time()


def _load(operation_id: str) -> dict[str, Any]:
    path = _op_path(operation_id)
    record = _read(path)
    if record is None:
        raise ApprovalError("APPROVAL_NOT_FOUND", f"审批记录不存在或损坏：{operation_id}")
    return record


def _public_view(record: dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
    view = copy.deepcopy(record)
    preview = view.get("preview")
    if isinstance(preview, dict):
        preview.pop("execution_token", None)
    if record.get("status") in ("pending", "approved") and float(record.get("expires_at") or 0) < _now(now):
        view["status"] = "expired"
    view.pop("result", None)
    return view


def is_write_tool(tool_name: str) -> bool:
    return tool_name in _WRITE_TOOLS


def create_operation(
    tool_name: str,
    arguments: dict[str, Any],
    preview: dict[str, Any],
    *,
    requested_by: str = "mcp",
    ttl_seconds: float = 1800.0,
    now: float | None = None,
) -> dict[str, Any]:
    """Persist a pending write operation derived from a dry-run preview."""
    if tool_name not in _WRITE_TOOLS:
        raise ApprovalError("APPROVAL_NOT_WRITE_TOOL", f"{tool_name} 不是写操作工具")
    if not isinstance(arguments, dict):
        raise ApprovalError("APPROVAL_INVALID_ARGUMENTS", "arguments 必须是对象")
    _reject_forbidden_args(arguments)
    execution_token = preview.get("execution_token")
    if not isinstance(execution_token, str) or not execution_token.strip():
        raise ApprovalError("APPROVAL_NO_PREVIEW_TOKEN", "预览结果缺少 execution_token，无法建立审批记录")
    created = _now(now)
    operation_id = f"op_{uuid.uuid4().hex[:24]}"
    record = {
        "v": 1,
        "operation_id": operation_id,
        "tool": tool_name,
        "arguments": _json_safe(copy.deepcopy(arguments)),
        "status": "pending",
        "requested_by": str(requested_by),
        "created_at": created,
        "expires_at": created + float(ttl_seconds),
        "approved_by": None,
        "approved_at": None,
        "approval_note": "",
        "started_at": None,
        "completed_at": None,
        "result_ok": None,
        "result_error_code": "",
        "preview": {
            "execution_token": execution_token,
            "ops_hash": preview.get("ops_hash"),
            "baseline_fingerprint": preview.get("baseline_fingerprint"),
            "status": preview.get("status"),
            "workflow_id": preview.get("workflow_id"),
            "candidate_fixable_ids": preview.get("candidate_fixable_ids"),
        },
    }
    with _locked(operation_id):
        _write_atomic(_op_path(operation_id), record)
    return _public_view(record, now=created)


def get_operation(operation_id: str, *, now: float | None = None) -> dict[str, Any]:
    with _locked(operation_id):
        return _public_view(_load(operation_id), now=now)


def list_operations(*, status: str | None = None, now: float | None = None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    directory = _ops_dir()
    if not directory.is_dir():
        return out
    for path in sorted(directory.glob("op_*.json")):
        record = _read(path)
        if record is None:
            continue
        view = _public_view(record, now=now)
        if status and view.get("status") != status:
            continue
        out.append(view)
    return out


def _transition(
    operation_id: str,
    *,
    expected: tuple[str, ...],
    new_status: str,
    now: float | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    current_time = _now(now)
    with _locked(operation_id):
        record = _load(operation_id)
        status = str(record.get("status") or "")
        if status not in expected:
            raise ApprovalError(
                "APPROVAL_STATE_CONFLICT",
                f"操作 {operation_id} 当前状态为 {status}，不能转为 {new_status}",
            )
        if status in ("pending", "approved") and float(record.get("expires_at") or 0) < current_time:
            raise ApprovalError("APPROVAL_EXPIRED", f"操作 {operation_id} 已过期，请重新预演")
        record["status"] = new_status
        if extra:
            record.update(extra)
        _write_atomic(_op_path(operation_id), record)
        return record


def approve_operation(
    operation_id: str,
    *,
    approver: str = "human",
    note: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    record = _transition(
        operation_id,
        expected=("pending",),
        new_status="approved",
        now=now,
        extra={
            "approved_by": str(approver),
            "approved_at": _now(now),
            "approval_note": str(note or ""),
        },
    )
    return _public_view(record, now=now)


def reject_operation(
    operation_id: str,
    *,
    approver: str = "human",
    note: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    record = _transition(
        operation_id,
        expected=("pending", "approved"),
        new_status="rejected",
        now=now,
        extra={
            "approved_by": str(approver),
            "approved_at": _now(now),
            "approval_note": str(note or ""),
        },
    )
    return _public_view(record, now=now)


def claim_operation(operation_id: str, *, now: float | None = None) -> dict[str, Any]:
    """Atomically claim an approved operation for execution (single winner)."""
    return _transition(
        operation_id,
        expected=("approved",),
        new_status="running",
        now=now,
        extra={"started_at": _now(now)},
    )


def complete_operation(
    operation_id: str,
    *,
    ok: bool,
    result: dict[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    summary = {
        "ok": bool(ok),
        "error_code": str((result or {}).get("error_code") or ""),
        "error": str((result or {}).get("error") or "")[:500],
    }
    record = _transition(
        operation_id,
        expected=("running",),
        new_status="consumed",
        now=now,
        extra={
            "completed_at": _now(now),
            "result_ok": bool(ok),
            "result_error_code": summary["error_code"],
            "result": summary,
        },
    )
    return _public_view(record, now=now)


def fail_operation(
    operation_id: str,
    *,
    error_code: str,
    error: str,
    now: float | None = None,
) -> dict[str, Any]:
    record = _transition(
        operation_id,
        expected=("running",),
        new_status="failed",
        now=now,
        extra={
            "completed_at": _now(now),
            "result_ok": False,
            "result_error_code": error_code,
            "result": {"ok": False, "error_code": error_code, "error": error[:500]},
        },
    )
    return _public_view(record, now=now)


def execution_token_for(operation_id: str, *, now: float | None = None) -> str:
    """Return the stored preview token; only callable while claiming/executing."""
    with _locked(operation_id):
        record = _load(operation_id)
        if str(record.get("status") or "") not in ("running",):
            raise ApprovalError("APPROVAL_STATE_CONFLICT", "操作尚未被领取或已结束")
        token = str((record.get("preview") or {}).get("execution_token") or "")
        if not token:
            raise ApprovalError("APPROVAL_NO_PREVIEW_TOKEN", "审批记录缺少预览令牌")
        return token


def get_execution_record(operation_id: str) -> dict[str, Any]:
    """Return the full stored record (including token) for the server executor."""
    with _locked(operation_id):
        return _load(operation_id)
