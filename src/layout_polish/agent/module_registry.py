"""Explicit engineering module contract registry and on-demand module resolver.

Layer 3 base contract module: pure Python standard library only, zero runtime
dependencies on ``services``, ``selective``, or ``server``.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Iterable

EXECUTED = "EXECUTED"
SKIPPED_NOT_REQUESTED = "SKIPPED_NOT_REQUESTED"
MISSING_DEPENDENCY = "MISSING_DEPENDENCY"
FAILED = "FAILED"
TIMED_OUT = "TIMED_OUT"

MODULE_STATUSES: tuple[str, ...] = (
    EXECUTED,
    SKIPPED_NOT_REQUESTED,
    MISSING_DEPENDENCY,
    FAILED,
    TIMED_OUT,
)

PERMISSION_READ_ONLY = "READ_ONLY"
PERMISSION_SELECTIVE_FIX = "READ_AND_SELECTIVE_FIX"
CORE_ANALYSIS_MODULES: tuple[str, ...] = ("M1", "M2", "M3", "M4", "M5")


@dataclass(frozen=True)
class ModuleContract:
    """Declared contract for one registered LayoutPolish engineering module."""

    module_id: str
    title: str
    inputs: tuple[str, ...]
    outputs: tuple[str, ...]
    dependencies: tuple[str, ...] = ("pcb",)
    optional_dependencies: tuple[str, ...] = ()
    permission: str = PERMISSION_READ_ONLY
    failure_behavior: str = "RECORD_FAILED_CONTINUE"
    timeout_policy: str = "RECORD_TIMED_OUT_FALLBACK_RULES"
    verification_method: str = "DETERMINISTIC_REREAD"
    requires_min_layers: int = 1

    def __post_init__(self) -> None:
        if self.permission not in (PERMISSION_READ_ONLY, PERMISSION_SELECTIVE_FIX):
            raise ValueError(f"Unsupported module permission: {self.permission}")
        if self.requires_min_layers < 1:
            raise ValueError(f"requires_min_layers must be >= 1, got {self.requires_min_layers}")

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        for key in ("inputs", "outputs", "dependencies", "optional_dependencies"):
            data[key] = list(data[key])
        return data


def _c(
    mid: str, title: str, inputs: tuple[str, ...], outputs: tuple[str, ...], *,
    deps: tuple[str, ...] = ("pcb",), opt: tuple[str, ...] = (),
    perm: str = PERMISSION_READ_ONLY, fail: str = "RECORD_FAILED_CONTINUE",
    timeout: str = "DETERMINISTIC_BOUNDED", verify: str = "READ_ONLY_DETERMINISTIC",
    min_layers: int = 1,
) -> ModuleContract:
    return ModuleContract(
        module_id=mid, title=title, inputs=inputs, outputs=outputs,
        dependencies=deps, optional_dependencies=opt, permission=perm,
        failure_behavior=fail, timeout_policy=timeout,
        verification_method=verify, requires_min_layers=min_layers,
    )


_CONTRACTS: tuple[ModuleContract, ...] = (
    _c("M1", "丝印冲突扫描、无碰撞重排与排针标脚",
       ("pcb.components", "pcb.silkscreens", "pcb.pads", "pcb.board_outline"),
       ("silkscreen_audit", "M1_findings", "silkscreen_plan", "pin_labels_plan"),
       opt=("SCH",), perm=PERMISSION_SELECTIVE_FIX, fail="FAIL_CLOSED_NO_WRITE",
       timeout="OFFLINE_DETERMINISTIC_PIN_LABELS_FALLBACK", verify="REREAD_GEOMETRY_AND_FORMAT_VALIDATE"),
    _c("M2", "直角/锐角走线检测与安全 45° 倒角",
       ("pcb.tracks", "pcb.pads", "pcb.vias", "pcb.pours"),
       ("right_acute_angles", "M2_findings", "chamfer_plan"),
       perm=PERMISSION_SELECTIVE_FIX, fail="FAIL_CLOSED_NO_WRITE",
       timeout="DETERMINISTIC_BOUNDED_SEARCH", verify="REREAD_TRACK_ENDPOINTS_AND_FORMAT_VALIDATE"),
    _c("M3", "IC 去耦电容距离、铜线图拓扑与近地过孔体检",
       ("pcb.components", "pcb.tracks", "pcb.vias", "pcb.pours"),
       ("decoupling_audit", "M3_findings", "gnd_vias_plan"),
       opt=("SCH", "DS", "M6"), perm=PERMISSION_SELECTIVE_FIX,
       timeout="BOUNDED_GRAPH_BFS", verify="REREAD_VIA_PLACEMENT_AND_TOPOLOGY"),
    _c("M4", "隐式差分对识别、线长差与并行耦合体检",
       ("pcb.tracks", "pcb.components", "pcb.nets"),
       ("diff_pair_audit", "M4_findings"),
       opt=("SCH", "M6"), timeout="LLM_TIMEOUT_FALLBACK_RULES",
       verify="READ_ONLY_GEOMETRY_AND_SCHEMATIC_RULES"),
    _c("M5", "多地系统、电源模块回流平面与跨分割体检",
       ("pcb.pours", "pcb.tracks", "pcb.vias", "pcb.components"),
       ("ground_audit", "M5_findings", "power_gnd_vias_plan"),
       opt=("SCH", "DS", "M4", "M6"), perm=PERMISSION_SELECTIVE_FIX,
       timeout="LLM_TIMEOUT_FALLBACK_RULES", verify="REREAD_VIA_PLACEMENT_AND_2D_POUR_CHECK"),
    _c("M6", "多层叠层角色推断、换层拓扑与缝合地过孔评估",
       ("pcb.active_copper_layers", "pcb.tracks", "pcb.vias", "pcb.pours"),
       ("layer_role_table", "cross_layer_topology", "stitching_report", "M6_findings"),
       opt=("M5",), fail="RECORD_FAILED_EMIT_D_CLASS",
       verify="READ_ONLY_MULTILAYER_TOPOLOGY_AND_HUMAN_OVERRIDE", min_layers=4),
    _c("SCH", "原理图悬空引脚、单端网络与网表一致性体检",
       ("schematic", "pcb.components"), ("schematic_audit", "SCH_findings"),
       deps=("schematic", "pcb"), fail="MISSING_DEPENDENCY_OR_RECORD_FAILED",
       verify="READ_ONLY_CROSS_DOC_NETLIST"),
    _c("BOM", "BOM/CPL/原理图/PCB 三向投板一致性门禁",
       ("pcb.components",), ("bom_gate_report", "BOM_findings"),
       opt=("schematic", "bom_path", "cpl_path"), fail="RECORD_FAILED_EMIT_D_CLASS",
       verify="READ_ONLY_BOM_TRI_STATE_GATE"),
    _c("DS", "芯片数据手册约束单核查与实测/仿真界定",
       ("constraint_sheets", "pcb.components"), ("datasheet_measurements", "DS_findings"),
       deps=("constraint_sheets", "pcb"), opt=("schematic", "M3", "M5"),
       fail="MISSING_DEPENDENCY_OR_RECORD_FAILED", verify="READ_ONLY_DATASHEET_VERDICT"),
    _c("CORR", "跨模块 7 类确定性工程证据关联与闭环聚合",
       ("findings", "audit_intermediates"),
       ("evidence_relations", "closed_loops", "silkscreen_priorities"),
       opt=("M1", "M2", "M3", "M4", "M5", "M6", "SCH", "BOM", "DS"),
       verify="READ_ONLY_EVIDENCE_GROUNDING_GATE"),
)

MODULE_REGISTRY: dict[str, ModuleContract] = {c.module_id: c for c in _CONTRACTS}


def make_status_entry(
    module_id: str, status: str, *, reason: str = "", error: str = "",
    error_type: str = "", finding_count: int = 0, elapsed_ms: int | None = None,
) -> dict[str, Any]:
    """Build one serializable module execution status dictionary."""
    contract = MODULE_REGISTRY[module_id]
    entry: dict[str, Any] = {
        "module_id": module_id,
        "title": contract.title,
        "permission": contract.permission,
        "status": status,
        "reason": reason,
        "finding_count": int(finding_count),
    }
    if error:
        entry["error"] = error
    if error_type:
        entry["error_type"] = error_type
    if elapsed_ms is not None:
        entry["elapsed_ms"] = int(elapsed_ms)
    return entry


@dataclass
class ModuleResolution:
    """Resolved on-demand module plan and per-module status map."""

    requested_modules: tuple[str, ...]
    selected_modules: tuple[str, ...]
    legacy_mode: bool
    statuses: dict[str, dict[str, Any]] = field(default_factory=dict)

    def is_enabled(self, module_id: str) -> bool:
        return module_id in self.selected_modules

    def mark_executed(
        self, module_id: str, *, finding_count: int = 0,
        elapsed_ms: int | None = None, reason: str = "",
    ) -> None:
        self.statuses[module_id] = make_status_entry(
            module_id, EXECUTED, reason=reason, finding_count=finding_count, elapsed_ms=elapsed_ms
        )

    def mark_failed(
        self, module_id: str, exc: BaseException, *,
        timed_out: bool = False, elapsed_ms: int | None = None,
    ) -> None:
        status = TIMED_OUT if timed_out else FAILED
        msg = str(exc) or type(exc).__name__
        self.statuses[module_id] = make_status_entry(
            module_id, status,
            reason=f"模块执行超时：{msg}" if timed_out else f"模块执行异常：{msg}",
            error=msg, error_type=type(exc).__name__, elapsed_ms=elapsed_ms,
        )

    def finalize_remaining(self) -> dict[str, dict[str, Any]]:
        """Ensure every selected module carries a canonical terminal status."""
        for mid in self.selected_modules:
            if self.statuses.get(mid, {}).get("status") not in MODULE_STATUSES:
                self.mark_executed(mid)
        return self.statuses


def normalize_requested_modules(modules: Iterable[str] | str | None) -> list[str] | None:
    """Parse and validate requested module IDs; returns None for default legacy mode."""
    if modules is None:
        return None
    raw_items = (
        [part.strip() for part in modules.split(",") if part.strip()]
        if isinstance(modules, str)
        else [part.strip() for raw in modules for part in str(raw).split(",") if part.strip()]
    )
    if not raw_items:
        raise ValueError("modules 不能为空；省略或传 None 表示按默认全量执行")
    ordered, seen = [], set()
    for item in raw_items:
        mid = item.upper()
        if mid not in MODULE_REGISTRY:
            raise ValueError(f"未知模块：{item}（可选：{', '.join(MODULE_REGISTRY)}）")
        if mid not in seen:
            seen.add(mid)
            ordered.append(mid)
    return ordered


def resolve_requested_modules(
    modules: Iterable[str] | str | None = None, *,
    has_pcb: bool = True, has_schematic: bool = False, layer_count: int = 2,
    has_constraint_sheets: bool = False, include_m6: bool = False,
    include_cross_doc: bool = False, aggregate: bool = False,
    multilayer_override: bool = False,
) -> ModuleResolution:
    """Resolve requested modules against board/document dependencies.

    When ``modules is None``, preserves legacy selection behavior (M1-M5 always,
    plus M6/SCH/BOM/DS/CORR only when their legacy toggles are enabled).
    """
    normalized = normalize_requested_modules(modules)
    legacy_mode = normalized is None
    if legacy_mode:
        req_list = list(CORE_ANALYSIS_MODULES)
        if include_m6 or include_cross_doc:
            req_list.append("M6")
        if include_cross_doc:
            req_list.extend(["SCH", "BOM"])
        if has_constraint_sheets:
            req_list.append("DS")
        if aggregate:
            req_list.append("CORR")
    else:
        req_list = list(normalized or [])
        if aggregate and "CORR" not in req_list:
            req_list.append("CORR")

    req_set = set(req_list)
    selected: list[str] = []
    statuses: dict[str, dict[str, Any]] = {}
    for mid, contract in MODULE_REGISTRY.items():
        if mid not in req_set:
            statuses[mid] = make_status_entry(mid, SKIPPED_NOT_REQUESTED, reason="未在本次请求 modules 中指定")
            continue
        if not legacy_mode:
            if "pcb" in contract.dependencies and not has_pcb:
                statuses[mid] = make_status_entry(mid, MISSING_DEPENDENCY, reason="缺少有效 PCB 模型")
                continue
            if mid == "SCH" and not has_schematic:
                statuses[mid] = make_status_entry(mid, MISSING_DEPENDENCY, reason="工程未包含 .esch2 原理图")
                continue
            if mid == "DS" and not has_constraint_sheets:
                statuses[mid] = make_status_entry(mid, MISSING_DEPENDENCY, reason="未加载数据手册约束单（constraint_sheets）")
                continue
            if contract.requires_min_layers > 1 and layer_count < contract.requires_min_layers and not multilayer_override:
                statuses[mid] = make_status_entry(
                    mid, MISSING_DEPENDENCY, reason=f"需要至少 {contract.requires_min_layers} 层铜层（当前 {layer_count} 层）"
                )
                continue
        selected.append(mid)
        statuses[mid] = make_status_entry(mid, "PENDING", reason="等待执行")

    return ModuleResolution(
        requested_modules=tuple(req_list), selected_modules=tuple(selected),
        legacy_mode=legacy_mode, statuses=statuses,
    )


def infer_modules_from_focus(task_focus: str | None) -> list[str] | None:
    """Map a coarse task_focus token to default module list (None = all core modules)."""
    focus = (task_focus or "").strip().upper()
    if not focus or focus == "ALL":
        return None
    mapping = {
        "M1": ["M1"], "SILKSCREEN": ["M1", "SCH"], "SILKSCREEN_PRIORITY": ["M1", "SCH", "CORR"],
        "M2": ["M2"], "CHAMFER": ["M2"],
        "M3": ["M3"], "DECOUPLING": ["M3", "DS", "CORR"],
        "POWER": ["M3", "M5", "M6", "DS", "CORR"], "POWER_DECOUPLING": ["M3", "M5", "M6", "DS", "CORR"],
        "M4": ["M4"], "DIFF": ["M4", "M5", "M6", "CORR"], "M4_DIFF_RETURN": ["M4", "M5", "M6", "CORR"],
        "M5": ["M5"], "M6": ["M6", "M5"], "SCH": ["SCH"], "BOM": ["BOM"], "DS": ["DS"],
    }
    return mapping.get(focus)


def aggregate_board_module_statuses(
    board_statuses: list[dict[str, dict[str, Any]]],
) -> dict[str, dict[str, Any]]:
    """Roll up per-board module statuses into one project-level summary map."""
    if not board_statuses:
        return {}
    if len(board_statuses) == 1:
        return {k: dict(v) for k, v in board_statuses[0].items()}
    priority = {FAILED: 0, TIMED_OUT: 1, EXECUTED: 2, MISSING_DEPENDENCY: 3, SKIPPED_NOT_REQUESTED: 4}
    out: dict[str, dict[str, Any]] = {}
    for mid in MODULE_REGISTRY:
        entries = [bs[mid] for bs in board_statuses if mid in bs]
        if not entries:
            continue
        best = min(entries, key=lambda e: priority.get(str(e.get("status") or ""), 99))
        merged = dict(best)
        merged["finding_count"] = sum(int(e.get("finding_count") or 0) for e in entries)
        out[mid] = merged
    return out
