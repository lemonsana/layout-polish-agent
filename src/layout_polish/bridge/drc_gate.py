"""Native JLCEDA Pro DRC gate (`PCB_Drc.checkDetailed()`) for writeback verification.

Always executes native DRC inside an isolated temporary copy of the `.eprj3`
project so open GUI sessions or original project folders are never mutated,
and closes only the headless session created by this module.  The live
channel (open/invoke/close) stays behind today's experimental-CLI gate
(``LAYOUT_POLISH_ENABLE_EXPERIMENTAL_CLI=1``); without it, or without a
connected client, capture degrades to ``OFFLINE_SKIPPED`` honestly.

Scope honesty: a passing gate proves only "no new native-DRC violations
vs the pre-write baseline on the temp copy".  It records exactly one
verification-scope item (``drc``) and never claims connectivity or
electrical-function verification.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

from layout_polish.bridge.drc_models import (
    BoardDrcResult,
    DrcGateReport,
    DrcSnapshot,
    DrcViolation,
)
from layout_polish.bridge.drc_probe import _PROBE_DRC_JS_TEMPLATE
from layout_polish.bridge.lceda_cli import LcedaCli, resolve_project_manifest

__all__ = [
    "BoardDrcResult", "DrcGateReport", "DrcSnapshot", "DrcViolation",
    "capture_drc_snapshot", "compare_drc_snapshots",
]

_SKIP_COPY_DIRS = {".layout_polish_backups", ".git", "__pycache__", ".pytest_cache"}

def _copy_project_tree_ignore(_directory: str, names: list[str]) -> set[str]:
    return {name for name in names if name in _SKIP_COPY_DIRS}


def _extract_session_id(open_value: Any) -> str | None:
    if not isinstance(open_value, dict):
        return None
    for key in ("sessionId", "session_id", "id"):
        val = open_value.get(key)
        if val:
            return str(val)
    return None


def _parse_boards_payload(raw_value: Any) -> tuple[bool, list[BoardDrcResult], str | None]:
    payload = raw_value
    if isinstance(payload, dict) and "result" in payload and isinstance(payload["result"], dict):
        payload = payload["result"]
    if not isinstance(payload, dict):
        return False, [], f"DRC 脚本返回值格式异常: {type(raw_value).__name__}"

    raw_boards = payload.get("boards")
    if not isinstance(raw_boards, list) or not raw_boards:
        err = str(payload.get("error") or "DRC 未返回任何 PCB 检查结果")
        return False, [], err

    boards: list[BoardDrcResult] = []
    for item in raw_boards:
        if not isinstance(item, dict):
            continue
        pcb_name = str(item.get("pcbName") or item.get("name") or "PCB")
        raw_violations = item.get("violations") if isinstance(item.get("violations"), list) else []
        violations = [DrcViolation.from_eda_dict(pcb_name, v) for v in raw_violations if isinstance(v, dict)]
        boards.append(
            BoardDrcResult(
                pcb_name=pcb_name,
                pcb_uuid=str(item.get("pcbUuid") or ""),
                state=str(item.get("state") or "unknown"),
                total_count=int(item.get("totalCount") or len(violations)),
                failed_items=int(item.get("failedItems") or 0),
                violations=violations,
                groups=list(item.get("groups") or []),
                error=str(item["error"]) if item.get("error") is not None else None,
                checked_at=item.get("checkedAt"),
            )
        )
    all_complete = bool(payload.get("ok")) and bool(boards) and all(b.is_complete for b in boards)
    return all_complete, boards, (str(payload.get("error")) if payload.get("error") else None)


def capture_drc_snapshot(
    target_path: str | Path,
    *,
    cli: Any = None,
    lceda_bin: str | None = None,
    pcb_names: list[str] | None = None,
    rebuild_pours: bool = False,
    wait_timeout_ms: int = 20000,
    invoke_timeout_ms: int = 90000,
) -> DrcSnapshot:
    """Capture a live native `PCB_Drc.checkDetailed()` snapshot on a temp copy.

    Gracefully returns ``DrcSnapshot(available=False, status='OFFLINE_SKIPPED', ...)``
    when the target has no `.eprj3` manifest or no JLCEDA Pro client is reachable.
    """
    manifest = resolve_project_manifest(target_path)
    if manifest is None or not manifest.is_file():
        return DrcSnapshot(
            available=False,
            status="OFFLINE_SKIPPED",
            ok=False,
            project_manifest=None,
            rebuilt_pours=rebuild_pours,
            offline_reason="未找到 .eprj3 工程清单文件，已跳过原生 DRC 门禁。",
        )

    client = cli
    if client is None:
        try:
            client = LcedaCli(executable=lceda_bin, timeout=max(60, invoke_timeout_ms // 1000 + 15))
        except FileNotFoundError as exc:
            return DrcSnapshot(
                available=False,
                status="OFFLINE_SKIPPED",
                ok=False,
                project_manifest=str(manifest),
                rebuilt_pours=rebuild_pours,
                offline_reason=str(exc),
            )

    try:
        doc = client.doctor()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return DrcSnapshot(
            available=False,
            status="OFFLINE_SKIPPED",
            ok=False,
            project_manifest=str(manifest),
            rebuilt_pours=rebuild_pours,
            offline_reason=f"lceda-pro doctor 执行异常，按离线模式跳过原生 DRC：{exc}",
        )

    doc_val = doc.value if isinstance(getattr(doc, "value", None), dict) else {}
    if not getattr(doc, "ok", False) or doc_val.get("connected") is False:
        reason = doc_val.get("message") or getattr(doc, "error", None) or "JLCEDA Pro 客户端未在线连接"
        return DrcSnapshot(
            available=False,
            status="OFFLINE_SKIPPED",
            ok=False,
            project_manifest=str(manifest),
            rebuilt_pours=rebuild_pours,
            offline_reason=f"客户端未就绪，已离线降级跳过原生 DRC：{reason}",
        )

    project_dir = manifest.parent
    tmp_dir = Path(tempfile.mkdtemp(prefix="layout_polish_drc_"))
    session_id: str | None = None
    try:
        copied_dir = tmp_dir / project_dir.name
        shutil.copytree(project_dir, copied_dir, ignore=_copy_project_tree_ignore)
        copied_manifest = copied_dir / manifest.name
        probe_js = tmp_dir / "_lp_drc_probe.js"
        cfg_json = json.dumps(
            {
                "pcbNames": pcb_names,
                "rebuildPours": rebuild_pours,
                "waitTimeoutMs": wait_timeout_ms,
            },
            ensure_ascii=False,
        )
        probe_js.write_text(
            _PROBE_DRC_JS_TEMPLATE.replace("__DRC_CFG_JSON__", cfg_json),
            encoding="utf-8",
            newline="\n",
        )

        open_res = client.open_project(copied_manifest, headless=True)
        if not getattr(open_res, "ok", False):
            err_msg = str(getattr(open_res, "error", None) or "headless open failed")
            return DrcSnapshot(
                available=False,
                status="OPEN_FAILED",
                ok=False,
                project_manifest=str(manifest),
                rebuilt_pours=rebuild_pours,
                error=err_msg,
                offline_reason=f"headless 打开临时工程副本失败：{err_msg}",
            )

        session_id = _extract_session_id(getattr(open_res, "value", None))
        if not session_id:
            return DrcSnapshot(
                available=False,
                status="OPEN_FAILED",
                ok=False,
                project_manifest=str(manifest),
                rebuilt_pours=rebuild_pours,
                error="MISSING_SESSION_ID",
                offline_reason="open_project 未返回有效 sessionId。",
            )

        inv_res = client.invoke_code_file(
            session_id,
            probe_js,
            args_obj=None,
            timeout_ms=invoke_timeout_ms,
        )
        if not getattr(inv_res, "ok", False):
            err_msg = str(getattr(inv_res, "error", None) or "invoke_code_file failed")
            return DrcSnapshot(
                available=True,
                status="INCOMPLETE",
                ok=False,
                project_manifest=str(manifest),
                rebuilt_pours=rebuild_pours,
                error=err_msg,
            )

        complete, boards, payload_err = _parse_boards_payload(getattr(inv_res, "value", None))
        all_violations = [v for b in boards for v in b.violations]
        return DrcSnapshot(
            available=True,
            status="COMPLETED" if complete else "INCOMPLETE",
            ok=complete,
            project_manifest=str(manifest),
            boards=boards,
            violations=all_violations,
            rebuilt_pours=rebuild_pours,
            error=payload_err,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return DrcSnapshot(
            available=True,
            status=("TIMEOUT" if isinstance(
                exc, (subprocess.TimeoutExpired, TimeoutError)) else "ERROR"),
            ok=False,
            project_manifest=str(manifest),
            rebuilt_pours=rebuild_pours,
            error=str(exc),
        )
    finally:
        if session_id:
            try:
                client.close_session(session_id, destroy=True)
            except (OSError, subprocess.SubprocessError):
                pass
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _multiset_diff(source: list[DrcViolation], subtract: list[DrcViolation]) -> list[DrcViolation]:
    sub_counts = Counter(v.signature() for v in subtract)
    diff: list[DrcViolation] = []
    for item in source:
        sig = item.signature()
        if sub_counts[sig] > 0:
            sub_counts[sig] -= 1
        else:
            diff.append(item)
    return diff


def compare_drc_snapshots(
    before: DrcSnapshot | None,
    after: DrcSnapshot | None,
    *,
    rolled_back: bool = False,
) -> DrcGateReport:
    """Compare before/after DRC snapshots strictly by zero new violations."""
    if before is None or not before.available:
        reason = (before.offline_reason if before else None) or "离线模式未执行写回前原生 DRC。"
        return DrcGateReport(
            available=False,
            status="OFFLINE_SKIPPED",
            passed=None,
            rolled_back=False,
            before=before,
            after=after,
            reason=reason,
            notices=[reason],
        )

    if after is None or not after.available:
        err = (after.error if after else None) or (after.offline_reason if after else None) or "写回后原生 DRC 未完成"
        return DrcGateReport(
            available=True,
            status="DRC_FAILED",
            passed=False,
            rolled_back=rolled_back,
            before=before,
            after=after,
            reason=f"写回后未能完成原生 DRC 复验：{err}",
            notices=[f"原生 DRC 复验失败：{err}"],
        )

    if not after.ok or after.has_incomplete or after.failed_items > 0:
        err = after.error or f"failedItems={after.failed_items}, state={after.state}"
        return DrcGateReport(
            available=True,
            status="INCOMPLETE",
            passed=False,
            rolled_back=rolled_back,
            before=before,
            after=after,
            reason=f"原生 DRC 存在未完成或失败的检查项（不轻信 ok:true）：{err}",
            notices=[f"DRC 结果不完整：{err}"],
        )

    if not before.ok or before.has_incomplete or before.failed_items > 0:
        err = before.error or f"before failedItems={before.failed_items}, state={before.state}"
        return DrcGateReport(
            available=True,
            status="INCOMPLETE",
            passed=False,
            rolled_back=rolled_back,
            before=before,
            after=after,
            reason=f"写回前原生 DRC 基线不完整，拒绝放行写回：{err}",
            notices=[f"DRC 基线不完整：{err}"],
        )

    new_v = _multiset_diff(after.violations, before.violations)
    resolved_v = _multiset_diff(before.violations, after.violations)
    passed = len(new_v) == 0

    notices: list[str] = []
    if after.rebuilt_pours:
        notices.append("写回后已在隔离临时副本执行 rebuildAllCopperRegions() 重建铺铜后运行 DRC 复验。")
    if passed:
        status = "PASS"
        reason = (
            f"原生 DRC 复验通过：写回前 {before.total_violations} 条 -> "
            f"写回后 {after.total_violations} 条（新增 0 条，消除 {len(resolved_v)} 条）。"
        )
    else:
        status = "NEW_VIOLATIONS"
        reason = (
            f"原生 DRC 检测到 {len(new_v)} 条新增违例（写回前 {before.total_violations} 条 -> "
            f"写回后 {after.total_violations} 条），阻断写回并回滚。"
        )
        notices.append(reason)

    return DrcGateReport(
        available=True,
        status=status,
        passed=passed,
        rolled_back=rolled_back,
        before=before,
        after=after,
        new_violations=new_v,
        resolved_violations=resolved_v,
        reason=reason,
        notices=notices,
    )
