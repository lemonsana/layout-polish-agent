"""Native JLCEDA Pro DRC gate (`PCB_Drc.checkDetailed()`) for writeback verification.

Always executes native DRC inside an isolated temporary copy of the `.eprj3`
project so open GUI sessions or original project folders are never mutated,
and closes only the headless session created by this module.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from layout_polish.bridge.lceda_cli import LcedaCli, resolve_project_manifest

_SKIP_COPY_DIRS = {".layout_polish_backups", ".git", "__pycache__", ".pytest_cache"}

_PROBE_DRC_JS_TEMPLATE = """
const cfg = __DRC_CFG_JSON__;
const targetNames = Array.isArray(cfg.pcbNames) ? cfg.pcbNames.map((s) => String(s)) : null;
const rebuildPours = Boolean(cfg.rebuildPours);
const waitMs = Number(cfg.waitTimeoutMs || 20000);
const deadline = Date.now() + waitMs;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

let ready = false;
let pcbs = [];
while (Date.now() < deadline) {
  try {
    ready = Boolean(await eda.dmt_Project.waitForReady(undefined, 2000));
  } catch (_e) {
    ready = false;
  }
  try {
    const list = await eda.dmt_Pcb.getAllPcbsInfo();
    if (Array.isArray(list) && list.length > 0) {
      pcbs = list;
      if (ready) break;
    }
  } catch (_e) {}
  await sleep(300);
}

if (!pcbs.length) {
  return { ok: false, error: "PROJECT_NO_PCBS_OR_NOT_READY", boards: [] };
}

const filtered = targetNames && targetNames.length
  ? pcbs.filter((p) => targetNames.includes(String(p.name || "")))
  : pcbs;
const runList = filtered.length ? filtered : pcbs;

const boards = [];
for (const pcb of runList) {
  const boardName = String(pcb.name || pcb.uuid || "PCB");
  const tabId = await eda.dmt_EditorControl.openDocument(pcb.uuid);
  const docDeadline = Date.now() + waitMs;
  while (Date.now() < docDeadline) {
    try {
      const docReady = await eda.dmt_EditorControl.waitForDocumentReady(tabId || pcb.uuid, 2000);
      if (docReady) break;
    } catch (_e) {}
    await sleep(250);
  }
  await sleep(150);
  if (
    rebuildPours &&
    eda.pcb_PrimitivePour &&
    typeof eda.pcb_PrimitivePour.rebuildAllCopperRegions === "function"
  ) {
    await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
    await sleep(150);
  }
  try {
    const drc = await eda.pcb_Drc.checkDetailed({ includeGroups: true });
    boards.push({
      pcbName: boardName,
      pcbUuid: String(pcb.uuid || ""),
      state: String(drc?.state || "unknown"),
      totalCount: Number(drc?.totalCount || 0),
      failedItems: Number(drc?.failedItems || 0),
      checkedAt: drc?.checkedAt ?? null,
      groups: Array.isArray(drc?.groups) ? drc.groups : [],
      violations: Array.isArray(drc?.violations) ? drc.violations : [],
    });
  } catch (err) {
    boards.push({
      pcbName: boardName,
      pcbUuid: String(pcb.uuid || ""),
      state: "incomplete",
      totalCount: 0,
      failedItems: 1,
      groups: [],
      violations: [],
      error: String(err && err.message ? err.message : err),
    });
  }
}

return { ok: true, boards };
""".strip()


@dataclass(frozen=True)
class DrcViolation:
    """Single normalized DRC violation returned by `PCB_Drc.checkDetailed()`."""

    pcb_name: str
    rule_name: str
    error_type: str
    layer_ids: tuple[str, ...]
    x: float
    y: float
    obj1: str
    obj1_type: str
    obj2: str = ""
    obj2_type: str = ""
    explanation: str = ""
    min_distance: float | None = None
    clearance: float | None = None

    @classmethod
    def from_eda_dict(cls, pcb_name: str, raw: dict[str, Any]) -> DrcViolation:
        pos = raw.get("position") if isinstance(raw.get("position"), dict) else {}
        raw_layers = raw.get("layerIds") if isinstance(raw.get("layerIds"), list) else []
        min_d = raw.get("minDistance")
        clr = raw.get("clearance")
        return cls(
            pcb_name=str(pcb_name),
            rule_name=str(raw.get("ruleName") or ""),
            error_type=str(raw.get("errorType") or ""),
            layer_ids=tuple(str(x) for x in raw_layers),
            x=round(float(pos.get("x") or 0.0), 3),
            y=round(float(pos.get("y") or 0.0), 3),
            obj1=str(raw.get("obj1") or ""),
            obj1_type=str(raw.get("obj1Type") or ""),
            obj2=str(raw.get("obj2") or ""),
            obj2_type=str(raw.get("obj2Type") or ""),
            explanation=str(raw.get("explanation") or ""),
            min_distance=float(min_d) if min_d is not None else None,
            clearance=float(clr) if clr is not None else None,
        )

    def signature(self) -> tuple[Any, ...]:
        """Stable comparison key excluding transient `globalIndex`."""
        return (
            self.pcb_name,
            self.rule_name,
            self.error_type,
            self.layer_ids,
            self.obj1,
            self.obj1_type,
            self.obj2,
            self.obj2_type,
            round(self.x, 2),
            round(self.y, 2),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "pcb_name": self.pcb_name,
            "rule_name": self.rule_name,
            "error_type": self.error_type,
            "layer_ids": list(self.layer_ids),
            "position": {"x": self.x, "y": self.y},
            "obj1": self.obj1,
            "obj1_type": self.obj1_type,
            "obj2": self.obj2 or None,
            "obj2_type": self.obj2_type or None,
            "explanation": self.explanation,
            "min_distance": self.min_distance,
            "clearance": self.clearance,
        }


@dataclass
class BoardDrcResult:
    """Native DRC check result for a single PCB document."""

    pcb_name: str
    pcb_uuid: str
    state: str
    total_count: int
    failed_items: int
    violations: list[DrcViolation] = field(default_factory=list)
    groups: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    checked_at: Any = None

    @property
    def is_complete(self) -> bool:
        return self.state in ("passed", "failed") and self.failed_items == 0 and self.error is None

    def to_dict(self) -> dict[str, Any]:
        return {
            "pcb_name": self.pcb_name,
            "pcb_uuid": self.pcb_uuid,
            "state": self.state,
            "complete": self.is_complete,
            "total_count": self.total_count,
            "failed_items": self.failed_items,
            "violation_count": len(self.violations),
            "groups": list(self.groups),
            "error": self.error,
            "checked_at": self.checked_at,
        }


@dataclass
class DrcSnapshot:
    """Aggregated pre- or post-writeback native DRC snapshot."""

    available: bool
    status: str
    ok: bool
    project_manifest: str | None
    boards: list[BoardDrcResult] = field(default_factory=list)
    violations: list[DrcViolation] = field(default_factory=list)
    rebuilt_pours: bool = False
    offline_reason: str | None = None
    error: str | None = None

    @property
    def total_violations(self) -> int:
        return len(self.violations)

    @property
    def failed_items(self) -> int:
        return sum(b.failed_items for b in self.boards)

    @property
    def has_incomplete(self) -> bool:
        return (not self.boards and self.available) or any(not b.is_complete for b in self.boards)

    @property
    def state(self) -> str:
        if not self.available:
            return self.status
        if not self.ok or self.has_incomplete:
            return "incomplete"
        if any(b.state == "failed" or b.total_count > 0 for b in self.boards) or self.violations:
            return "failed"
        return "passed"

    def to_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "status": self.status,
            "ok": self.ok,
            "state": self.state,
            "project_manifest": self.project_manifest,
            "rebuilt_pours": self.rebuilt_pours,
            "board_count": len(self.boards),
            "violation_count": len(self.violations),
            "failed_items": self.failed_items,
            "has_incomplete": self.has_incomplete,
            "offline_reason": self.offline_reason,
            "error": self.error,
            "boards": [b.to_dict() for b in self.boards],
        }


@dataclass
class DrcGateReport:
    """Comparison report between before/after native PCB DRC snapshots."""

    available: bool
    status: str
    passed: bool | None
    rolled_back: bool
    before: DrcSnapshot | None
    after: DrcSnapshot | None
    new_violations: list[DrcViolation] = field(default_factory=list)
    resolved_violations: list[DrcViolation] = field(default_factory=list)
    reason: str = ""
    notices: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        before_v = [v.to_dict() for v in self.before.violations] if self.before else []
        after_v = [v.to_dict() for v in self.after.violations] if self.after else []
        return {
            "available": self.available,
            "status": self.status,
            "passed": self.passed,
            "rolled_back": self.rolled_back,
            "before_count": len(before_v),
            "after_count": len(after_v),
            "new_count": len(self.new_violations),
            "resolved_count": len(self.resolved_violations),
            "before_violations": before_v,
            "after_violations": after_v,
            "new_violations": [v.to_dict() for v in self.new_violations],
            "resolved_violations": [v.to_dict() for v in self.resolved_violations],
            "before_snapshot": self.before.to_dict() if self.before else None,
            "after_snapshot": self.after.to_dict() if self.after else None,
            "reason": self.reason,
            "notices": list(self.notices),
        }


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
            status="ERROR",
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
