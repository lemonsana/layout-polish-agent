"""Selective fix: stable finding identities, selection, precheck, dependency analysis.

This module adds the identity layer the checkers never had: every audit result
becomes a :class:`Finding` with a deterministic, reproducible ``finding_id``
derived from stable object ids (``line_id`` / ``attr_id`` / designator / net),
never from natural-language text. Checkers and optimizers are NOT modified;
this module only maps their existing outputs.

Statuses (per item, carried in the service result, not on the Finding itself):
``APPLIED_VERIFIED / APPLIED_UNVERIFIED / FAILED / BLOCKED / SKIPPED``.
"""

from __future__ import annotations

import copy
import hashlib
import json
import subprocess
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from layout_polish.agent.module_registry import (
    ModuleResolution,
    normalize_requested_modules,
    resolve_requested_modules,
)

from layout_polish.checkers.constraint_checks import build_constraint_resolution_context
from layout_polish.checkers.constraint_sheet import ConstraintSheetStore, assess_constraint_coverage
from layout_polish.checkers.decoupling import audit_decoupling
from layout_polish.checkers.diff_pair import audit_diff_pairs
from layout_polish.checkers.ground_plane import check_ground_system
from layout_polish.checkers.multilayer_config import resolve_multilayer_context
from layout_polish.checkers.right_angle import check_right_angles
from layout_polish.optimizers.silkscreen import audit_silkscreen
from layout_polish.checkers.rule_registry import verdict_counts, verdict_for_alert
from layout_polish.finding_contract import alert_counts, semantic_fields
from layout_polish.parser.eprj3_loader import PcbModel

# Fixable issue types / codes. Everything else is advice-only by design:
# no fixer exists for it, so it must never enter an execution queue.
M3_VIA_ISSUE_TYPES = frozenset({"GND_VIA_TOO_FAR", "MISSING_GND_VIA"})
M5_VIA_ISSUE_CODES = frozenset({"FAR_CAP_GND_VIA", "FAR_POWER_GND_VIA"})

_M1_CATEGORY_SEVERITY = {
    "PAD_OVERLAP": "ERROR",
    "OUT_OF_BOARD": "ERROR",
    "SILK_OVERLAP": "WARN",
    "NON_STANDARD_ANGLE": "WARN",
    "UNDERSIZED_TEXT": "WARN",
}

# Precheck failure codes.
OK = "OK"
PCB_CHANGED = "PCB_CHANGED"
TARGET_MISSING = "TARGET_MISSING"
ISSUE_RESOLVED = "ISSUE_RESOLVED"
TARGET_CHANGED = "TARGET_CHANGED"
TARGET_LOCKED = "TARGET_LOCKED"
CONFLICT = "CONFLICT"


@dataclass(frozen=True)
class Finding:
    """One auditable problem, addressable by a stable id."""

    finding_id: str
    module: str  # M1..M5
    rule: str  # existing code / issue_type / kind
    target_ids: tuple[str, ...]  # underlying object ids (line_id/attr_id/designator/net)
    title: str
    detail: str
    severity: str  # ERROR | WARN
    fixable: bool
    unfixable_reason: str = ""
    fix_command: str | None = None  # silkscreen | chamfer | gnd-vias | stitching-vias | None
    before_state: dict[str, Any] = field(default_factory=dict)
    pcb_title: str = ""
    # Schema v2 datasheet provenance (DS_* findings only; "" otherwise).
    # fix_permission is advisory metadata from the constraint sheet: even
    # AUTO_FIX_ALLOWED never makes a DS finding fixable here, because no
    # fixer exists for power/ground/return/high-speed changes -- DS
    # findings stay advice-only (fixable=False) by design.
    constraint_type: str = ""
    fix_permission: str = ""
    alert_class: str = ""
    confidence: dict[str, Any] = field(default_factory=dict)
    evidence: dict[str, Any] = field(default_factory=dict)
    location: dict[str, Any] = field(default_factory=dict)
    limitations: list[str] = field(default_factory=list)
    requires_human_review: bool = False
    # Pre-Batch-E id (coordinate-bearing / board-less), kept as a
    # compatibility alias: selections may use it, audit records both.
    legacy_finding_id: str = ""
    # Four-state verdict derived from alert_class in __post_init__:
    # FAIL (A) / REVIEW (B,C) / UNKNOWN (D). PASS never appears on a
    # Finding. REVIEW/UNKNOWN never count as confirmed problems.
    verdict: str = ""

    def __post_init__(self) -> None:
        evidence = dict(self.evidence)
        if not evidence:
            evidence = {
                k: v for k, v in self.before_state.items()
                if k not in {"locked"} and not isinstance(v, (dict, list, tuple))
            }
        location = dict(self.location)
        location.setdefault("pcb_title", self.pcb_title)
        location.setdefault("target_ids", list(self.target_ids))
        for src, dst in (("x", "x_mil"), ("y", "y_mil"), ("x_mil", "x_mil"),
                         ("y_mil", "y_mil"), ("layer_id", "layer_id"),
                         ("net", "net_name"), ("designator", "designator")):
            if src in self.before_state and dst not in location:
                location[dst] = self.before_state[src]
        sem = semantic_fields(
            self.module, self.rule, severity=self.severity,
            evidence=evidence, location=location,
            alert_class=self.alert_class,
            confidence_level=str(self.confidence.get("level") or ""),
            confidence_basis=str(self.confidence.get("basis") or ""),
            source=str(self.confidence.get("source") or evidence.get("source") or "rules"),
            limitations=self.limitations or None,
            requires_human_review=self.requires_human_review or None,
            constraint_type=self.constraint_type,
        )
        object.__setattr__(self, "alert_class", sem["alert_class"])
        object.__setattr__(self, "confidence", sem["confidence"])
        object.__setattr__(self, "evidence", sem["evidence"])
        object.__setattr__(self, "location", sem["location"])
        object.__setattr__(self, "limitations", sem["limitations"])
        object.__setattr__(self, "requires_human_review", sem["requires_human_review"])
        object.__setattr__(self, "severity", sem["severity"])
        object.__setattr__(self, "verdict", verdict_for_alert(self.alert_class))
        # DS hard gate: no safe fixer exists for datasheet-constraint
        # findings (power/ground/return/high-speed changes), whatever the
        # sheet's fix_permission says -- AUTO_FIX_ALLOWED is advisory
        # metadata only.  DS stays REVIEW/advice-only until a fixer with
        # evidence + rollback exists for that specific rule.
        if (self.module == "DS" or self.rule.startswith("DS_")) and self.fixable:
            object.__setattr__(self, "fixable", False)
            object.__setattr__(self, "fix_command", None)
            if not self.unfixable_reason:
                object.__setattr__(self, "unfixable_reason",
                                   "DS 数据手册约束发现无安全自动修复路径，仅建议人工复核")
        if self.alert_class == "D" and self.fixable:
            object.__setattr__(self, "fixable", False)
            object.__setattr__(self, "fix_command", None)
            if not self.unfixable_reason:
                object.__setattr__(self, "unfixable_reason", "D 类信息不足，不可自动修复")

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "finding_id": self.finding_id,
            "module": self.module,
            "rule": self.rule,
            "target_ids": list(self.target_ids),
            "title": self.title,
            "detail": self.detail,
            "severity": self.severity,
            "fixable": self.fixable,
            "unfixable_reason": self.unfixable_reason,
            "fix_command": self.fix_command,
            "before_state": dict(self.before_state),
            "pcb_title": self.pcb_title,
            "alert_class": self.alert_class,
            "verdict": self.verdict,
            "confidence": dict(self.confidence),
            "evidence": dict(self.evidence),
            "location": dict(self.location),
            "limitations": list(self.limitations),
            "requires_human_review": self.requires_human_review,
            "legacy_finding_id": self.legacy_finding_id,
        }
        if self.constraint_type:
            out["constraint_type"] = self.constraint_type
        if self.fix_permission:
            out["fix_permission"] = self.fix_permission
        return out

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Finding":
        return cls(
            finding_id=str(raw["finding_id"]),
            module=str(raw["module"]),
            rule=str(raw["rule"]),
            target_ids=tuple(raw.get("target_ids") or ()),
            title=str(raw.get("title") or ""),
            detail=str(raw.get("detail") or ""),
            severity=str(raw.get("severity") or "WARN"),
            fixable=bool(raw.get("fixable", False)),
            unfixable_reason=str(raw.get("unfixable_reason") or ""),
            fix_command=raw.get("fix_command"),
            before_state=dict(raw.get("before_state") or {}),
            pcb_title=str(raw.get("pcb_title") or ""),
            constraint_type=str(raw.get("constraint_type") or ""),
            fix_permission=str(raw.get("fix_permission") or ""),
            alert_class=str(raw.get("alert_class") or ""),
            confidence=dict(raw.get("confidence") or {}),
            evidence=dict(raw.get("evidence") or {}),
            location=dict(raw.get("location") or {}),
            limitations=list(raw.get("limitations") or []),
            requires_human_review=bool(raw.get("requires_human_review", False)),
            legacy_finding_id=str(raw.get("legacy_finding_id") or ""),
        )


@dataclass
class FindingCollection:
    findings: list[Finding] = field(default_factory=list)
    pcb_title: str = ""
    pcb_path: str = ""
    fingerprint: str = ""  # sha256 of the .epcb2 file bytes at collection time
    module_statuses: dict[str, dict[str, Any]] | None = None

    def by_id(self) -> dict[str, Finding]:
        return {f.finding_id: f for f in self.findings}

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "pcb_title": self.pcb_title,
            "pcb_path": self.pcb_path,
            "fingerprint": self.fingerprint,
            "total": len(self.findings),
            "fixable_total": sum(1 for f in self.findings if f.fixable),
            "alert_counts": alert_counts(self.findings),
            "verdict_counts": verdict_counts(self.findings),
            "findings": [f.to_dict() for f in self.findings],
        }
        if self.module_statuses is not None:
            out["module_statuses"] = copy.deepcopy(self.module_statuses)
        return out

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "FindingCollection":
        return cls(
            findings=[Finding.from_dict(item) for item in (raw.get("findings") or ())],
            pcb_title=str(raw.get("pcb_title") or ""),
            pcb_path=str(raw.get("pcb_path") or ""),
            fingerprint=str(raw.get("fingerprint") or ""),
            module_statuses=raw.get("module_statuses"),
        )


def pcb_fingerprint(pcb: PcbModel) -> str:
    """sha256 of the .epcb2 file bytes; empty when the model has no on-disk file."""
    try:
        data = Path(pcb.pcb_path).read_bytes()
    except OSError:
        return ""
    return hashlib.sha256(data).hexdigest()


def _fmt_coord(value: float | None) -> str:
    return f"{value:.2f}" if value is not None else "0.00"


def board_domain(pcb: PcbModel) -> str:
    """Stable board domain: ``<title>@<project-folder>``.

    Title alone collides across projects (every sample board is
    ``PCB1``); the project folder name separates them while staying
    stable for copies of the same project.
    """
    path = Path(str(pcb.pcb_path))
    title = (pcb.title or "").strip() or path.stem or "board"
    hint = path.parent.parent.name if path.parent.name.lower() == "pcb" else path.parent.name
    raw = f"{title}@{hint}" if hint else title
    return urllib.parse.quote(raw, safe="-_.@")


_M3_TITLES = {
    "MISSING_CAP": "去耦电容缺失",
    "TOO_FAR": "去耦电容距离偏大",
    "UNROUTED": "去耦电容未布通",
    "REVERSED_ORDER": "去耦拓扑顺序反转",
    "DAISY_CHAIN": "去耦电容串联链",
    "GND_VIA_TOO_FAR": "去耦电容地过孔偏远",
    "MISSING_GND_VIA": "去耦电容缺少地过孔",
}


def _stable_collision_key(f: Finding) -> str:
    """Order-independent tie-breaker for duplicate base ids.

    Coordinates/distances are excluded from identity; they only break
    ties between otherwise indistinguishable objects (e.g. one line
    crossing the same split twice), sorted so traversal order and
    small moves that preserve relative order keep the same suffix.
    """
    def scrub(obj):
        if isinstance(obj, dict):
            return {k: scrub(v) for k, v in sorted(obj.items())
                    if k not in {"x", "y", "x_mil", "y_mil", "distance_mm",
                                 "gnd_via_distance_mm", "angle", "font_size"}}
        if isinstance(obj, (list, tuple)):
            return [scrub(v) for v in obj]
        return obj
    stable = json.dumps(
        {"targets": list(f.target_ids), "before": scrub(f.before_state),
         "evidence": scrub(f.evidence)},
        sort_keys=True, ensure_ascii=False, default=str)
    loc = f.location or {}
    return f"{stable}|{loc.get('x_mil') or 0:.3f}|{loc.get('y_mil') or 0:.3f}"


def finalize_finding_ids(findings: list[Finding]) -> list[Finding]:
    """Assign deterministic collision suffixes (never traversal order)."""
    groups: dict[str, list[Finding]] = {}
    for f in findings:
        groups.setdefault(f.finding_id, []).append(f)
    out: list[Finding] = []
    for f in findings:
        group = groups[f.finding_id]
        if len(group) == 1:
            out.append(f)
            continue
        ordered = sorted(group, key=_stable_collision_key)
        idx = ordered.index(f)
        if idx == 0:
            out.append(f)
        else:
            out.append(Finding(**{**f.__dict__,
                                  "finding_id": f"{f.finding_id}#{idx + 1}"}))
    return out


def _silk_pose(pcb: PcbModel, designator: str) -> dict[str, Any]:
    for comp in pcb.components.values():
        silk = comp.silkscreen
        if silk is not None and silk.designator == designator:
            return {
                "attr_id": silk.attr_id,
                "x": silk.x,
                "y": silk.y,
                "angle": silk.angle,
                "font_size": silk.font_size,
                "stroke_width": silk.stroke_width,
                "locked": bool(silk.locked),
            }
    return {}


def _schematic_model_maps(
    schematic: Any,
    constraint_sheets: ConstraintSheetStore | None,
) -> tuple[dict[str, str] | None, dict[str, str] | None]:
    """Build (component_models, schematic_values) from a schematic.

    Returns (None, None) when no constraint store is passed, so the
    datasheet check stays fully off. Mirrors
    :func:`layout_polish.services._schematic_model_maps` (kept local to
    avoid a services import cycle); keep the two in sync.
    """
    # Values/models are board evidence (M3 combinations use them); the
    # datasheet check itself stays gated by constraint_sheets downstream.
    if schematic is None:
        return None, None
    comp_models = {
        des: sc.display_model for des, sc in schematic.components.items()
    }
    sch_values = {
        des: sc.value for des, sc in schematic.components.items() if sc.value
    }
    return comp_models, sch_values


def collect_findings(
    pcb: PcbModel,
    schematic: Any = None,
    *,
    max_decouple_mm: float = 5.0,
    max_gnd_via_mm: float = 3.0,
    max_skew_mm: float | None = None,
    board_margin_mil: float = 8.0,
    endpoint: Any = None,
    timeout: int = 35,
    constraint_sheets: ConstraintSheetStore | None = None,
    multilayer_config: Any = None,
    role_overrides: Any = None,
    user_constraints: Any = None,
    resolution_log: Any = None,
    include_m6: bool = False,
    modules: Iterable[str] | str | None = None,
    _defer_cross_doc: bool = False,
    silk_audit: Any = None,
    angles: Any = None,
    decouple_audit: Any = None,
    diff_audit: Any = None,
    ground_audit: Any = None,
    _audit_context_out: dict[str, Any] | None = None,
) -> FindingCollection:
    """Run the existing M1-M5 checkers and map every result to a Finding.

    No checker is modified and no threshold is changed; this only reuses
    their outputs. M4 / non-via M3 / non-via M5 results are collected as
    advice-only findings (``fixable=False``) so the UI can show them as
    "仅建议" and they can never enter an execution queue. Datasheet
    (``DS_*``) findings are advice-only for the same reason: no fixer
    exists for them. ``constraint_sheets=None`` (default) keeps the
    datasheet check off and the output byte-identical to before.
    """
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

    requested_mods = normalize_requested_modules(modules)
    board_mcfg = None
    board_role_table = None
    board_dispatch = None
    if multilayer_config is not None or role_overrides is not None or include_m6 or (
        requested_mods is not None and "M6" in requested_mods
    ):
        board_mcfg, board_role_table, board_dispatch = resolve_multilayer_context(
            pcb, config=multilayer_config, role_overrides=role_overrides,
        )

    mod_res: ModuleResolution | None = None
    if requested_mods is not None:
        layer_count = max(
            len(pcb.active_copper_layers),
            len(getattr(pcb, "declared_layer_roles", {}) or {}),
            (board_role_table.declared_layer_count or 0) if board_role_table is not None else 0,
        )
        mod_res = resolve_requested_modules(
            requested_mods,
            has_pcb=True,
            has_schematic=(schematic is not None),
            layer_count=layer_count,
            has_constraint_sheets=(eff_sheets is not None),
            include_m6=include_m6,
            multilayer_override=bool(multilayer_config is not None or role_overrides is not None),
        )

    def _enabled(mid: str) -> bool:
        return True if mod_res is None else mod_res.is_enabled(mid)

    ds_sheets_active = eff_sheets if (mod_res is None or mod_res.is_enabled("DS")) else None
    comp_models, sch_values = _schematic_model_maps(schematic, ds_sheets_active)
    findings: list[Finding] = []
    domain = board_domain(pcb)

    parse_loss = pcb.parse_loss or {}
    critical_loss = int(parse_loss.get("critical_loss_count") or 0)
    net_resolution = parse_loss.get("net_resolution") or {}
    unresolved_net_ids = list(net_resolution.get("unresolved_net_ids") or [])
    conflicting_net_ids = list(net_resolution.get("conflicting_net_ids") or [])
    net_degraded = bool(unresolved_net_ids or conflicting_net_ids)
    silkscreen_coverage = parse_loss.get("silkscreen") or {}

    def _add(finding: Finding) -> None:
        extra_limitations = []
        if critical_loss and finding.module != "PARSER":
            extra_limitations.append(
                f"KiCad 解析损失 {critical_loss} 个关键铜对象未转换"
                f"（覆盖率 {parse_loss.get('parse_coverage_pct')}%），结论可能受影响")
        if net_degraded and finding.module != "PARSER":
            extra_limitations.append(
                f"{len(unresolved_net_ids) + len(conflicting_net_ids)} 个 numeric net "
                "无唯一声明名（合成身份保留），基于 net 名的语义检查对这些网受限")
        if extra_limitations:
            finding = Finding(**{**finding.__dict__, "limitations": [
                *finding.limitations, *extra_limitations,
            ]})
        # P2-1: identity = board domain + module/rule + stable object
        # key.  The id producers below already exclude coordinates;
        # the pre-Batch-E form is retained as legacy_finding_id.
        legacy = finding.legacy_finding_id or finding.finding_id
        finding = Finding(**{**finding.__dict__,
                             "finding_id": f"{domain}|{finding.finding_id}",
                             "legacy_finding_id": legacy})
        findings.append(finding)

    def _run_mod(mid: str, fn: Any) -> Any:
        if mod_res is None:
            return fn()
        t0 = time.perf_counter()
        before_cnt = len(findings)
        try:
            val = fn()
        except (TimeoutError, subprocess.TimeoutExpired) as exc:
            ms = round((time.perf_counter() - t0) * 1000)
            mod_res.mark_failed(mid, exc, timed_out=True, elapsed_ms=ms)
            _add(Finding(
                finding_id=f"{mid}:MODULE_TIMED_OUT", module=mid, rule="MODULE_TIMED_OUT",
                target_ids=(pcb.title,), title=f"{mid} 模块执行超时",
                detail=str(exc) or "模块超时未完成检查", severity="WARN", fixable=False,
                unfixable_reason="模块超时未完成检查，零命中不代表无问题", pcb_title=pcb.title,
                alert_class="D", requires_human_review=True,
            ))
            return None
        except Exception as exc:
            ms = round((time.perf_counter() - t0) * 1000)
            mod_res.mark_failed(mid, exc, timed_out=False, elapsed_ms=ms)
            _add(Finding(
                finding_id=f"{mid}:MODULE_EXECUTION_FAILED", module=mid, rule="MODULE_EXECUTION_FAILED",
                target_ids=(pcb.title,), title=f"{mid} 模块执行异常",
                detail=str(exc) or type(exc).__name__, severity="WARN", fixable=False,
                unfixable_reason="模块执行异常未完成检查，零命中不代表无问题", pcb_title=pcb.title,
                alert_class="D", requires_human_review=True,
            ))
            return None
        mod_res.mark_executed(
            mid, finding_count=len(findings) - before_cnt,
            elapsed_ms=round((time.perf_counter() - t0) * 1000),
        )
        return val

    # --- M1: silkscreen audit (dicts, no dataclass) ---
    def _step_m1() -> Any:
        rep = silk_audit if silk_audit is not None else audit_silkscreen(pcb, board_margin_mil=board_margin_mil)
        for hit in rep.pad_overlaps:
            des = str(hit["designator"])
            pose = _silk_pose(pcb, des)
            _add(Finding(
                finding_id=f"M1:PAD_OVERLAP:{des}:{hit.get('pad', '')}", legacy_finding_id=f"M1:PAD_OVERLAP:{des}:{_fmt_coord(hit.get('x_mil'))}:{_fmt_coord(hit.get('y_mil'))}",
                module="M1", rule="PAD_OVERLAP",
                target_ids=(pose.get("attr_id", des),) if pose else (des,),
                title="丝印与焊盘重叠", detail=f"{des} 丝印压 {hit.get('pad', '')} 焊盘",
                severity="ERROR", fixable=True, fix_command="silkscreen",
                before_state={**pose, "designator": des}, pcb_title=pcb.title,
            ))
        for hit in rep.silk_overlaps:
            des = str(hit["a"])
            pose = _silk_pose(pcb, des)
            _add(Finding(
                finding_id=f"M1:SILK_OVERLAP:{des}:{hit.get('b', '')}", legacy_finding_id=f"M1:SILK_OVERLAP:{des}:{_fmt_coord(hit.get('x_mil'))}:{_fmt_coord(hit.get('y_mil'))}",
                module="M1", rule="SILK_OVERLAP",
                target_ids=(pose.get("attr_id", des),) if pose else (des,),
                title="丝印互相重叠", detail=f"{hit.get('a')} 与 {hit.get('b')} 丝印重叠",
                severity="WARN", fixable=True, fix_command="silkscreen",
                before_state={**pose, "designator": des}, pcb_title=pcb.title,
            ))
        for hit in rep.non_standard_angles:
            des = str(hit["designator"])
            pose = _silk_pose(pcb, des)
            _add(Finding(
                finding_id=f"M1:NON_STANDARD_ANGLE:{des}", legacy_finding_id=f"M1:NON_STANDARD_ANGLE:{des}:{_fmt_coord(hit.get('x_mil'))}:{_fmt_coord(hit.get('y_mil'))}",
                module="M1", rule="NON_STANDARD_ANGLE",
                target_ids=(pose.get("attr_id", des),) if pose else (des,),
                title="丝印朝向不规范", detail=f"{des} 朝向 {hit.get('angle')}°，非 0°/90°/180°/270° 正交朝向（C 类可读性建议）",
                severity="WARN", fixable=True, fix_command="silkscreen",
                before_state={**pose, "designator": des}, pcb_title=pcb.title,
            ))
        for hit in rep.undersized_text:
            des = str(hit["designator"])
            pose = _silk_pose(pcb, des)
            _add(Finding(
                finding_id=f"M1:UNDERSIZED_TEXT:{des}", legacy_finding_id=f"M1:UNDERSIZED_TEXT:{des}:{_fmt_coord(hit.get('x_mil'))}:{_fmt_coord(hit.get('y_mil'))}",
                module="M1", rule="UNDERSIZED_TEXT",
                target_ids=(pose.get("attr_id", des),) if pose else (des,),
                title="丝印字号过小",
                detail=f"{des} 字高 {hit.get('fontSize_mil')} mil / 线宽 {hit.get('strokeWidth_mil')} mil 低于规范",
                severity="WARN", fixable=False,
                unfixable_reason="需全局字号归一化，会改动全部丝印，暂不支持单项修复",
                before_state={**pose, "designator": des}, pcb_title=pcb.title,
            ))
        for hit in rep.out_of_board:
            des = str(hit["designator"])
            pose = _silk_pose(pcb, des)
            _add(Finding(
                finding_id=f"M1:OUT_OF_BOARD:{des}", legacy_finding_id=f"M1:OUT_OF_BOARD:{des}:{_fmt_coord(hit.get('x_mil'))}:{_fmt_coord(hit.get('y_mil'))}",
                module="M1", rule="OUT_OF_BOARD",
                target_ids=(pose.get("attr_id", des),) if pose else (des,),
                title="丝印超出板框", detail=f"{des} 丝印超出板框（{hit.get('detail', '')}）",
                severity="ERROR", fixable=True, fix_command="silkscreen",
                before_state={**pose, "designator": des}, pcb_title=pcb.title,
            ))
        return rep

    silk_report = _run_mod("M1", _step_m1) if _enabled("M1") else None

    # --- M2: right/acute angles ---
    def _step_m2() -> Any:
        track_by_id = {t.line_id: t for t in pcb.tracks}
        alist = angles if angles is not None else check_right_angles(pcb)
        for issue in alist:
            a, b = sorted(issue.line_ids)
            fid = f"M2:{a}:{b}"
            seg_a, seg_b = track_by_id.get(a), track_by_id.get(b)
            before: dict[str, Any] = {"is_branch": issue.is_branch}
            if seg_a is not None:
                before["line_a"] = (seg_a.x1, seg_a.y1, seg_a.x2, seg_a.y2)
            if seg_b is not None:
                before["line_b"] = (seg_b.x1, seg_b.y1, seg_b.x2, seg_b.y2)
            _add(Finding(
                finding_id=fid, module="M2", rule="ACUTE_ANGLE" if issue.severity == "ACUTE" else "RIGHT_ANGLE",
                target_ids=(a, b),
                title="走线直角" if issue.severity == "RIGHT_ANGLE" else "走线锐角",
                detail=f"{issue.net_name} 在 ({issue.x:.1f}, {issue.y:.1f}) mil 处 {issue.angle_deg:.1f}°",
                severity="ERROR" if issue.severity == "ACUTE" else "WARN",
                fixable=not issue.is_branch,
                unfixable_reason="T/Y 分叉拐点不可安全倒角" if issue.is_branch else "",
                fix_command=None if issue.is_branch else "chamfer",
                before_state=before, pcb_title=pcb.title,
                evidence={"net_name": issue.net_name, "angle_deg": issue.angle_deg,
                          "is_branch": issue.is_branch, "net_class": issue.net_class,
                          "source": "rules"},
                alert_class=("B" if issue.severity == "ACUTE" or issue.net_class in
                             ("differential", "high_speed", "power") else "C"),
                location={"pcb_title": pcb.title, "layer_id": issue.layer_id,
                          "x_mil": issue.x, "y_mil": issue.y, "net_name": issue.net_name},
            ))
        return alist

    angle_list = _run_mod("M2", _step_m2) if _enabled("M2") else None

    # --- M3: decoupling ---
    def _step_m3() -> Any:
        dec = decouple_audit if decouple_audit is not None else audit_decoupling(
            pcb,
            max_dist_mm=max_decouple_mm,
            max_gnd_via_dist_mm=max_gnd_via_mm,
            constraint_sheets=ds_sheets_active,
            component_models=comp_models,
            schematic_values=sch_values,
            multilayer_config=multilayer_config,
            role_table=board_role_table,
        )
        for issue in dec.issues:
            fixable = issue.issue_type in M3_VIA_ISSUE_TYPES
            _add(Finding(
                finding_id=f"M3:{issue.ic_designator}:{issue.ic_pad_num}:{issue.issue_type}:{issue.nearest_cap or '-'}",
                module="M3", rule=issue.issue_type,
                target_ids=(issue.ic_designator, issue.nearest_cap or ""),
                title=_M3_TITLES.get(issue.issue_type, f"去耦问题（{issue.issue_type}）"),
                detail=issue.detail or f"{issue.ic_designator}.{issue.ic_pad_num} {issue.issue_type}",
                severity=issue.severity, fixable=fixable,
                unfixable_reason="" if fixable else "该类去耦问题无自动修复器，仅建议",
                fix_command="gnd-vias" if fixable else None,
                before_state={
                    "ic": issue.ic_designator, "pin": issue.ic_pad_num,
                    "nearest_cap": issue.nearest_cap, "distance_mm": issue.distance_mm,
                    "fix_designator": issue.nearest_cap or "",
                },
                pcb_title=pcb.title,
                constraint_type=issue.constraint_type,
                fix_permission=issue.fix_permission,
                evidence={"power_net": issue.power_net, "distance_mm": issue.distance_mm,
                          "routed_distance_mm": issue.routed_distance_mm,
                          "threshold_mm": issue.threshold_mm,
                          "threshold_source": issue.threshold_source,
                          "gnd_net": issue.gnd_net,
                          "daisy_chain_caps": list(issue.daisy_chain_caps),
                          "nearest_gnd_via_id": issue.nearest_gnd_via_id,
                          "gnd_via_distance_mm": issue.gnd_via_distance_mm,
                          "routing_path": list(issue.routing_path), "source": "rules"},
                location={"pcb_title": pcb.title, "layer_id": issue.layer_id,
                          "x_mil": issue.x_mil, "y_mil": issue.y_mil,
                          "designator": issue.ic_designator, "net_name": issue.power_net},
            ))
        return dec

    decouple = _run_mod("M3", _step_m3) if _enabled("M3") else None

    # --- M4: diff pairs (advice-only: no fixer exists) ---
    def _step_m4() -> tuple[Any, set[str]]:
        da = diff_audit if diff_audit is not None else audit_diff_pairs(
            pcb, schematic=schematic, warn_skew_mm=max_skew_mm, endpoint=endpoint, timeout=timeout,
            multilayer_config=multilayer_config, role_table=board_role_table,
        )
        if any(row.get("decision") == "accepted" for row in da.semantic_adjudications):
            _m5_diff = audit_diff_pairs(
                pcb, schematic=schematic, warn_skew_mm=max_skew_mm, endpoint=None, timeout=timeout,
                multilayer_config=multilayer_config, role_table=board_role_table,
            )
            dnets = {n for p in _m5_diff.pairs for n in (p.pos_net, p.neg_net)}
        else:
            dnets = {n for p in da.pairs for n in (p.pos_net, p.neg_net)}
        for pair in da.pairs:
            # Conclusions must not be lost when skew itself is OK: coupling,
            # end-to-end and topology asymmetry are separate REVIEW rules.
            extra_rules = []
            if pair.coupling is not None and pair.coupling.coupling_status == "WARN":
                extra_rules.append(("DECOUPLED_SPLIT", "差分对耦合分离段过长"))
            if pair.series_components and pair.end_to_end_status == "WARN" and pair.status == "OK":
                extra_rules.append(("END_TO_END_SKEW", "差分对端到端长度差超阈值"))
            if (pair.topology or {}).get("verdict") == "REVIEW":
                extra_rules.append(("TOPOLOGY_ASYMMETRY", "差分对拓扑不对称"))
            for rule_code, rule_title in extra_rules:
                _add(Finding(
                    finding_id=f"M4:{rule_code}:{pair.protocol}:{pair.pos_net}:{pair.neg_net}",
                    module="M4", rule=rule_code,
                    target_ids=(pair.pos_net, pair.neg_net),
                    title=rule_title,
                    detail=f"{pair.pos_net}/{pair.neg_net} {rule_title}（几何证据，电气影响需复核）",
                    severity="WARN", fixable=False,
                    unfixable_reason="差分对问题无自动修复器，仅建议",
                    before_state={"pos_length_mm": pair.pos_length_mm,
                                  "neg_length_mm": pair.neg_length_mm,
                                  "skew_mm": pair.skew_mm},
                    pcb_title=pcb.title,
                    evidence={"protocol": pair.protocol, "pos_net": pair.pos_net,
                              "neg_net": pair.neg_net,
                              "identification_basis": pair.identification_basis,
                              "topology": pair.topology,
                              "coupling": pair.coupling.to_dict() if pair.coupling else None,
                              "end_to_end_skew_mm": pair.end_to_end_skew_mm,
                              "source": pair.source},
                    location={"pcb_title": pcb.title, "net_name": pair.pos_net,
                              "paired_net_name": pair.neg_net},
                    confidence={"level": pair.semantic_confidence_level,
                                "basis": pair.semantic_confidence_basis,
                                "source": pair.source},
                ))
            if pair.status == "OK":
                continue
            _add(Finding(
                finding_id=f"M4:{pair.protocol}:{pair.pos_net}:{pair.neg_net}",
                module="M4", rule="UNROUTED" if pair.status != "WARN" else "SKEW_OR_COUPLING",
                target_ids=(pair.pos_net, pair.neg_net),
                title="差分对长度不匹配" if pair.status == "WARN" else "差分对未布通",
                detail=pair.reason or f"{pair.pos_net}/{pair.neg_net} skew {pair.skew_mm:.3f} mm",
                severity="WARN" if pair.status == "WARN" else "ERROR",
                fixable=False, unfixable_reason="差分对问题无自动修复器，仅建议",
                before_state={
                    "pos_length_mm": pair.pos_length_mm, "neg_length_mm": pair.neg_length_mm,
                    "skew_mm": pair.skew_mm,
                },
                pcb_title=pcb.title,
                evidence={"protocol": pair.protocol, "pos_net": pair.pos_net,
                          "neg_net": pair.neg_net, "pos_length_mm": pair.pos_length_mm,
                          "neg_length_mm": pair.neg_length_mm, "skew_mm": pair.skew_mm,
                          "threshold_mm": pair.skew_threshold_mm,
                          "threshold_source": pair.skew_threshold_source,
                          "semantic_source": pair.source,
                          "identification_basis": pair.identification_basis,
                          "topology": pair.topology,
                          "source": pair.source},
                location={"pcb_title": pcb.title, "net_name": pair.pos_net,
                          "paired_net_name": pair.neg_net},
                confidence={"level": pair.semantic_confidence_level,
                            "basis": pair.semantic_confidence_basis,
                            "source": pair.source},
            ))
        for orphan in getattr(da, "orphan_diff_nets", []) or []:
            _add(Finding(
                finding_id=f"M4:ORPHAN_DIFF_NET:{orphan.get('net','')}",
                module="M4", rule="ORPHAN_DIFF_NET",
                target_ids=(str(orphan.get("net") or ""),),
                title="疑似差分网无伙伴",
                detail=str(orphan.get("reason") or "仅名称证据，需人工确认"),
                severity="WARN", fixable=False,
                unfixable_reason="D 类信息不足，不可自动修复",
                before_state={"net": orphan.get("net", "")},
                pcb_title=pcb.title,
                evidence={"source": "rules", "identification_basis": "name-only-orphan"},
                location={"pcb_title": pcb.title, "net_name": orphan.get("net", "")},
                confidence={"level": "unknown", "basis": "仅名称证据",
                            "source": "rules"},
                requires_human_review=True,
            ))
        for adj in da.semantic_adjudications:
            if adj.get("decision") == "accepted":
                continue
            _add(Finding(
                finding_id=f"M4:SEMANTIC_CANDIDATE:{adj.get('pos_net','')}:{adj.get('neg_net','')}",
                module="M4", rule="SEMANTIC_CANDIDATE",
                target_ids=(str(adj.get("pos_net") or ""), str(adj.get("neg_net") or "")),
                title="LLM 语义候选未通过确定性证据门",
                detail=str(adj.get("reason") or "语义候选证据不足"),
                severity="WARN", fixable=False,
                unfixable_reason="D 类语义候选不可自动修复",
                before_state={"adjudication": adj.get("decision", "")},
                pcb_title=pcb.title,
                evidence={"source": adj.get("source", "llm"), "model": adj.get("model", ""),
                          "adjudication": adj},
                location={"pcb_title": pcb.title, "net_name": adj.get("pos_net", ""),
                          "paired_net_name": adj.get("neg_net", "")},
                confidence={"level": "unknown", "basis": "LLM 候选未经确定性证据准入",
                            "source": str(adj.get("source") or "llm")},
                requires_human_review=True,
            ))
        return da, dnets

    if _enabled("M4"):
        _m4_out = _run_mod("M4", _step_m4)
        diff_audit, diff_nets = _m4_out if _m4_out is not None else (None, set())
    else:
        diff_audit, diff_nets = None, set()

    # --- M5: ground system ---
    def _step_m5() -> Any:
        gnd = ground_audit if ground_audit is not None else check_ground_system(
            pcb,
            schematic,
            diff_pair_nets=diff_nets if _enabled("M4") else None,
            endpoint=endpoint,
            timeout=timeout,
            constraint_sheets=ds_sheets_active,
            multilayer_config=multilayer_config,
            role_table=board_role_table,
            role_overrides=role_overrides,
        )
        for issue in gnd.issues:
            if issue.finding_source == "summary_only":
                continue
            fixable = issue.code in M5_VIA_ISSUE_CODES
            anchor = issue.designator or issue.net_name or (f"L{issue.layer_id}" if issue.layer_id is not None else "")
            _add(Finding(
                finding_id=(f"M5:{issue.code}:{anchor}"
                            + (f":{issue.constraint_id}" if issue.constraint_id else "")
                            + (f":{','.join(sorted(issue.related_caps))}" if issue.related_caps else "")),
                legacy_finding_id=f"M5:{issue.code}:{anchor}:{_fmt_coord(issue.x_mil)}:{_fmt_coord(issue.y_mil)}",
                module="M5", rule=issue.code,
                target_ids=(issue.designator,) if issue.designator else ((issue.net_name,) if issue.net_name else (anchor,)),
                title=issue.title, detail=issue.detail,
                severity=issue.severity, fixable=fixable,
                unfixable_reason="" if fixable else "该类地回流问题无自动修复器，仅建议",
                fix_command="gnd-vias" if fixable else None,
                before_state={
                    "code": issue.code, "designator": issue.designator,
                    "net": issue.net_name, "fix_designator": issue.designator or "",
                },
                pcb_title=pcb.title,
                constraint_type=issue.constraint_type,
                fix_permission=issue.fix_permission,
                # Unknown stackup: legacy geometry conclusions downgrade
                # FAIL -> REVIEW; never present as deterministic violation.
                alert_class=("B" if getattr(gnd, "stackup_route", "") == "unknown"
                             and issue.severity == "ERROR"
                             and not issue.code.startswith("DS_")
                             else issue.alert_class),
                requires_human_review=issue.requires_human_review,
                evidence={"category": issue.category, "recommendation": issue.recommendation,
                          "stackup_route": getattr(gnd, "stackup_route", ""),
                          "constraint_id": issue.constraint_id,
                          "datasheet_ref": issue.datasheet_ref, "source": "rules",
                          "half": issue.half, "related_caps": list(issue.related_caps),
                          "related_designators": list(issue.related_designators)},
                location={"pcb_title": pcb.title, "layer_id": issue.layer_id,
                          "x_mil": issue.x_mil, "y_mil": issue.y_mil,
                          "designator": issue.designator, "net_name": issue.net_name},
            ))
        for cross in gnd.split_crossings:
            _add(Finding(
                finding_id=f"M5:{cross.kind}:{cross.net_name}:{cross.line_id}",
                legacy_finding_id=f"M5:{cross.kind}:{cross.net_name}:{cross.line_id}:{cross.x_mil:.2f}:{cross.y_mil:.2f}",
                module="M5", rule=cross.kind,
                target_ids=(cross.line_id,),
                title="走线跨地分割", detail=cross.detail,
                severity=cross.severity, fixable=False,
                unfixable_reason="跨分割走线无自动修复器，仅建议",
                before_state={"line_id": cross.line_id, "net": cross.net_name},
                pcb_title=pcb.title,
                evidence={"line_id": cross.line_id, "net_name": cross.net_name, "source": "rules"},
                location={"pcb_title": pcb.title, "layer_id": getattr(cross, "layer_id", None),
                          "x_mil": cross.x_mil, "y_mil": cross.y_mil, "net_name": cross.net_name},
            ))
        for mix in gnd.domain_mixing:
            _add(Finding(
                finding_id=f"M5:{mix.kind}:{mix.analog_item}:{mix.power_item}",
                module="M5", rule=mix.kind,
                target_ids=(mix.analog_item, mix.power_item),
                title="模拟/电源域混排", detail=mix.detail,
                severity=mix.severity, fixable=False,
                unfixable_reason="域混排无自动修复器，仅建议",
                before_state={"analog_item": mix.analog_item, "power_item": mix.power_item},
                pcb_title=pcb.title,
                evidence={"analog_item": mix.analog_item, "power_item": mix.power_item,
                          "analog_kind": getattr(mix, "analog_kind", ""),
                          "distance_mm": getattr(mix, "distance_mm", None),
                          "recommendation": getattr(mix, "recommendation", ""),
                          "source": "rules"},
                location={"pcb_title": pcb.title, "x_mil": getattr(mix, "x_mil", None),
                          "y_mil": getattr(mix, "y_mil", None)},
            ))
        return gnd

    ground = _run_mod("M5", _step_m5) if _enabled("M5") else None

    for item in ((ground.recognition_coverage or {}) if ground is not None else {}).get("unrecognized", []):
        _add(Finding(
            finding_id=f"RECOGNITION:UNRECOGNIZED_OBJECT:{item.get('kind')}:{item.get('id')}",
            module="RECOGNITION", rule="UNRECOGNIZED_OBJECT",
            target_ids=(str(item.get("id")),),
            title="疑似对象未被启发式识别",
            detail=f"{item.get('id')}：{item.get('reason')}",
            severity="WARN", fixable=False,
            unfixable_reason="识别信息不足，需人工确认对象类型/装配状态",
            before_state={"recognition": item}, pcb_title=pcb.title,
            evidence={"source": "rules", "recognition": item},
            location={"pcb_title": pcb.title, "x_mil": item.get("x_mil"),
                      "y_mil": item.get("y_mil"), "layer_id": item.get("layer_id"),
                      "designator": item.get("id") if item.get("kind") == "component" else "",
                      "net_name": item.get("id") if item.get("kind") == "net" else ""},
        ))

    if net_degraded:
        _add(Finding(
            finding_id="PARSER:NET_NAME_UNRESOLVED",
            module="PARSER", rule="NET_NAME_UNRESOLVED",
            target_ids=(pcb.title,),
            title="KiCad numeric net 名称未解析：语义检查降级",
            detail=(
                f"numeric net 引用 {net_resolution.get('numeric_refs')} 处，"
                f"已解析 {net_resolution.get('resolved_refs')} 处；"
                f"无声明名 net id {unresolved_net_ids}，"
                f"声明名冲突 net id {conflicting_net_ids}。"
                "这些网以合成身份 __unresolved_net_<id>__ 保留，"
                "电源/地/差分等基于 net 名的语义检查对它们不适用，"
                "相关模块零命中不等于无问题"),
            severity="WARN", fixable=False,
            unfixable_reason="源文件缺少唯一 net 名声明，需人工核对源文件",
            before_state={"net_resolution": net_resolution},
            pcb_title=pcb.title,
            evidence={"source": "rules", "net_resolution": net_resolution},
            location={"pcb_title": pcb.title},
            requires_human_review=True,
        ))
    if silkscreen_coverage.get("degraded"):
        _add(Finding(
            finding_id="PARSER:SILKSCREEN_NOT_CONVERTED",
            module="PARSER", rule="SILKSCREEN_NOT_CONVERTED",
            target_ids=(pcb.title,),
            title="KiCad 丝印未转换：M1 不适用",
            detail=(
                f"文件含 {silkscreen_coverage.get('candidate_total')} 个丝印文本对象"
                f"（{silkscreen_coverage.get('candidates')}），适配器未转换，"
                "M1 丝印审计未运行；M1 零命中不等于丝印无冲突"),
            severity="WARN", fixable=False,
            unfixable_reason="KiCad 丝印转换未实现，需人工在源 EDA 中核对丝印",
            before_state={"silkscreen": silkscreen_coverage},
            pcb_title=pcb.title,
            evidence={"source": "rules", "silkscreen": silkscreen_coverage},
            location={"pcb_title": pcb.title},
            requires_human_review=True,
        ))
    # --- Coverage honesty (UNKNOWN discipline): missing input data must
    # surface as D-class, never as a silently clean module.  Same pattern
    # as NET_NAME_UNRESOLVED / SILKSCREEN_NOT_CONVERTED above.
    if not (pcb.components or pcb.tracks or pcb.pours or pcb.vias):
        _add(Finding(
            finding_id="PARSER:NO_AUDITABLE_OBJECTS",
            module="PARSER", rule="NO_AUDITABLE_OBJECTS",
            target_ids=(pcb.title,),
            title="无可审计对象：审计未实际运行",
            detail=("板模型中无器件、走线、铺铜或过孔，M1–M5 均无对象可查；"
                    "零命中不等于审计通过，请确认工程文件是否完整解析"),
            severity="WARN", fixable=False,
            unfixable_reason="输入数据缺失，需人工确认工程文件完整性",
            before_state={"components": 0, "tracks": 0, "pours": 0, "vias": 0},
            pcb_title=pcb.title,
            evidence={"source": "rules"},
            location={"pcb_title": pcb.title},
            requires_human_review=True,
        ))
    elif (silk_report is not None and pcb.components and silk_report.total_visible == 0
          and not silkscreen_coverage.get("degraded")):
        # Components exist but no visible designator silkscreen was
        # audited (hidden by design, absent, or unconverted without a
        # parser coverage flag): M1 silence must not read as "no silk
        # conflicts".  KiCad boards with counted silk candidates already
        # carry SILKSCREEN_NOT_CONVERTED and are not double-reported.
        _add(Finding(
            finding_id="PARSER:SILKSCREEN_COVERAGE_UNKNOWN",
            module="PARSER", rule="SILKSCREEN_COVERAGE_UNKNOWN",
            target_ids=(pcb.title,),
            title="无可见位号丝印可审计：M1 覆盖未知",
            detail=(f"板上有 {len(pcb.components)} 个器件，但无可见位号丝印进入 M1 审计"
                    "（可能有意隐藏、源文件无丝印或未转换）；"
                    "M1 零命中不等于丝印无冲突"),
            severity="WARN", fixable=False,
            unfixable_reason="丝印覆盖信息不足，需人工确认是隐藏设计还是数据缺失",
            before_state={"components": len(pcb.components),
                          "visible_designators": 0},
            pcb_title=pcb.title,
            evidence={"source": "rules"},
            location={"pcb_title": pcb.title},
            requires_human_review=True,
        ))
    if silk_report is not None and silk_report.total_visible > 0 and not pcb.board_outline:
        _add(Finding(
            finding_id="PARSER:BOARD_OUTLINE_UNKNOWN",
            module="PARSER", rule="BOARD_OUTLINE_UNKNOWN",
            target_ids=(pcb.title,),
            title="无板框数据：丝印出板判定未知",
            detail=("板模型无板框（board_outline 为空），M1 无法判定丝印是否出板/距边过近；"
                    "OUT_OF_BOARD 零命中不等于丝印在板内"),
            severity="WARN", fixable=False,
            unfixable_reason="板框数据缺失，需人工核对源文件板框",
            before_state={"visible_designators": silk_report.total_visible},
            pcb_title=pcb.title,
            evidence={"source": "rules"},
            location={"pcb_title": pcb.title},
            requires_human_review=True,
        ))
    if critical_loss:
        _add(Finding(
            finding_id="PARSER:KICAD_PARSE_LOSS",
            module="PARSER", rule="KICAD_PARSE_LOSS",
            target_ids=(pcb.title,),
            title="KiCad 解析损失：关键铜对象未转换",
            detail=(f"{critical_loss} 个关键对象未转换，解析覆盖率 "
                    f"{parse_loss.get('parse_coverage_pct')}%；相关模块结论已附 limitations"),
            severity="WARN", fixable=False,
            unfixable_reason="解析信息不足，需人工核对源文件",
            before_state={"critical_loss_count": critical_loss},
            pcb_title=pcb.title,
            evidence={"source": "rules", "parse_loss": parse_loss},
            location={"pcb_title": pcb.title},
            requires_human_review=True,
        ))
    topo_obj: Any = None
    stitch_obj: Any = None
    run_m6 = (
        (include_m6 or (mod_res is not None and mod_res.is_enabled("M6")))
        and board_role_table is not None and board_dispatch is not None
    )
    if run_m6:
        def _step_m6() -> tuple[Any, Any]:
            from layout_polish.checkers.aggregator import project_m6_findings
            from layout_polish.checkers.cross_layer import build_cross_layer_topology
            from layout_polish.checkers.stitching import assess_layer_change_stitching

            t_obj, s_obj = None, None
            declared = board_role_table.declared_layer_count or 0
            if board_dispatch.route == "multilayer" or declared >= 4 or (mod_res is not None and mod_res.is_enabled("M6")):
                t_obj = build_cross_layer_topology(pcb, role_table=board_role_table, config=board_mcfg)
                s_obj = assess_layer_change_stitching(pcb, t_obj, role_table=board_role_table, config=board_mcfg)
                rrs = [m.return_risk for m in ground.power_modules if m.return_risk] if ground is not None else []
                findings.extend(
                    project_m6_findings(
                        role_table=board_role_table,
                        stitching_report=s_obj,
                        return_risks=rrs,
                        pcb=pcb,
                        domain=domain,
                    )
                )
            elif board_role_table.role_disagreements:
                findings.extend(project_m6_findings(role_table=board_role_table, pcb=pcb, domain=domain))
            return t_obj, s_obj

        _m6_out = _run_mod("M6", _step_m6)
        if isinstance(_m6_out, tuple):
            topo_obj, stitch_obj = _m6_out
    if ds_sheets_active is not None and (mod_res is None or mod_res.is_enabled("DS")):
        # Opted-in sheets but uncovered chips must not be silent: one
        # UNKNOWN/human-review gap finding per uncovered IC.
        from layout_polish.checkers.decoupling import _ic_chip_models
        for gap in assess_constraint_coverage(
                ds_sheets_active, _ic_chip_models(pcb, comp_models))["gaps"]:
            _add(Finding(
                finding_id=f"DS:DS_COVERAGE_GAP:{gap['designator']}:{gap['reason']}",
                module="DS", rule="DS_COVERAGE_GAP",
                target_ids=(gap["designator"],),
                title="数据手册约束单覆盖缺口",
                detail=gap["detail"] + "；零 DS 命中不代表该芯片符合数据手册。",
                severity="WARN", fixable=False,
                unfixable_reason="覆盖缺口需人工补约束单/型号，不可自动修复",
                before_state={"designator": gap["designator"],
                              "model": gap.get("model") or ""},
                pcb_title=pcb.title, alert_class="D",
                requires_human_review=True,
                evidence={"reason": gap["reason"], "model": gap.get("model"),
                          "mpn": gap.get("mpn"), "source": "rules"},
                location={"pcb_title": pcb.title,
                          "designator": gap["designator"]},
            ))
    if mod_res is not None and mod_res.is_enabled("DS"):
        if _enabled("M3") or _enabled("M5"):
            ds_cnt = sum(1 for f in findings if f.module == "DS" or f.rule.startswith("DS_"))
            mod_res.mark_executed("DS", finding_count=ds_cnt)
        elif ds_sheets_active is not None:
            def _step_ds() -> None:
                from layout_polish.checkers.aggregator import project_datasheet_findings
                from layout_polish.checkers.constraint_checks_m3 import check_ic_constraints
                from layout_polish.checkers.power_graph import GND_NET_RE

                gnd_names = {n for n in pcb.nets if GND_NET_RE.match(n)} or {"GND"}
                ds_raw: list[Any] = []
                for comp in pcb.components.values():
                    model = (comp_models or {}).get(comp.designator) or comp.attrs.get("Manufacturer Part") or comp.attrs.get("Name") or ""
                    sheet = ds_sheets_active.get_for(model, comp.designator) if model else None
                    if sheet is None:
                        continue
                    cf, _meas = check_ic_constraints(
                        pcb, comp, sheet, values_by_des=sch_values, gnd_names=gnd_names,
                        resolution_ctx=res_ctx, user_constraints=user_constraints, resolution_log=resolution_log,
                    )
                    ds_raw.extend(cf)
                findings.extend(project_datasheet_findings(ds_raw, pcb=pcb, domain=domain))
            _run_mod("DS", _step_ds)
    if mod_res is not None and mod_res.is_enabled("SCH") and not _defer_cross_doc:
        def _step_sch() -> None:
            from layout_polish.checkers.aggregator import project_schematic_findings
            from layout_polish.checkers.schematic import audit_schematic

            sch_rep = audit_schematic(schematic, pcb, project_name=pcb.title)
            findings.extend(project_schematic_findings(sch_rep, pcb, domain=domain))
        _run_mod("SCH", _step_sch)
    if mod_res is not None and mod_res.is_enabled("CORR") and not _defer_cross_doc:
        def _step_corr() -> Any:
            from layout_polish.checkers.evidence_correlation import correlate_engineering_evidence

            return correlate_engineering_evidence(
                findings, pcb=pcb, role_table=board_role_table, topology=topo_obj,
                stitching_report=stitch_obj, diff_audit=diff_audit, decouple_audit=decouple,
                ground_audit=ground, schematic=schematic, constraint_sheets=ds_sheets_active,
            )
        corr_obj = _run_mod("CORR", _step_corr)
        if _audit_context_out is not None and corr_obj is not None:
            _audit_context_out["correlation_report"] = corr_obj
    if _audit_context_out is not None:
        _audit_context_out.update({
            "silk_audit": silk_report,
            "angles": angle_list,
            "decouple_audit": decouple,
            "diff_audit": diff_audit,
            "ground_audit": ground,
            "role_table": board_role_table,
            "multilayer_config": board_mcfg,
            "dispatch": board_dispatch,
            "topology": topo_obj,
            "stitching_report": stitch_obj,
            "constraint_sheets": ds_sheets_active,
            "module_resolution": mod_res,
        })
    return FindingCollection(
        findings=finalize_finding_ids(findings),
        pcb_title=pcb.title,
        pcb_path=str(pcb.pcb_path),
        fingerprint=pcb_fingerprint(pcb),
        module_statuses=copy.deepcopy(mod_res.statuses) if mod_res is not None else None,
    )


@dataclass
class Selection:
    """A user's explicit choice: finding ids to fix and ids to skip."""

    selected: set[str] = field(default_factory=set)
    skipped: set[str] = field(default_factory=set)

    def to_dict(self) -> dict[str, Any]:
        return {"selected": sorted(self.selected), "skipped": sorted(self.skipped)}


def select_all_fixable(findings: list[Finding]) -> Selection:
    """All fixable findings selected; unfixable ones are never selected."""
    return Selection(selected={f.finding_id for f in findings if f.fixable})


def validate_selection(
    findings: list[Finding],
    selected_ids: list[str] | set[str] | None,
    skipped_ids: list[str] | set[str] | None = None,
) -> tuple[Selection, list[str], list[str]]:
    """Split a raw id list into a valid Selection.

    Returns ``(selection, unknown_ids, unfixable_ids)``. Unknown ids are
    returned (not silently dropped) so the caller can fail fast; unfixable
    ids are returned and excluded from the selection.
    """
    by_id = {f.finding_id: f for f in findings}
    # Legacy (pre-Batch-E) ids resolve when unambiguous.
    legacy_map: dict[str, str] = {}
    for f in findings:
        if f.legacy_finding_id and f.legacy_finding_id not in by_id:
            if f.legacy_finding_id in legacy_map:
                legacy_map[f.legacy_finding_id] = ""  # ambiguous
            else:
                legacy_map[f.legacy_finding_id] = f.finding_id
    def _resolve(ids) -> set[str]:
        return {legacy_map.get(i) or i for i in (ids or [])}
    selected = _resolve(selected_ids)
    skipped = _resolve(skipped_ids)
    unknown = sorted(i for i in selected | skipped if i not in by_id)
    unfixable = sorted(i for i in selected if i in by_id and not by_id[i].fixable)
    selection = Selection(selected={i for i in selected if i in by_id and by_id[i].fixable},
                          skipped={i for i in skipped if i in by_id})
    return selection, unknown, unfixable


@dataclass
class PrecheckItem:
    finding_id: str
    ok: bool
    code: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {"finding_id": self.finding_id, "ok": self.ok, "code": self.code, "detail": self.detail}


@dataclass
class PrecheckResult:
    pcb_changed: bool
    items: list[PrecheckItem] = field(default_factory=list)
    dependency_groups: list[dict[str, Any]] = field(default_factory=list)

    @property
    def ok_ids(self) -> set[str]:
        return {i.finding_id for i in self.items if i.ok}

    @property
    def blocked_ids(self) -> set[str]:
        return {i.finding_id for i in self.items if not i.ok}

    def to_dict(self) -> dict[str, Any]:
        return {
            "pcb_changed": self.pcb_changed,
            "items": [i.to_dict() for i in self.items],
            "dependency_groups": self.dependency_groups,
        }


def _close(a: float | None, b: float | None, tol: float) -> bool:
    if a is None or b is None:
        return a is b
    return abs(a - b) <= tol


def _segments_equal(seg_a: tuple[float, ...] | None, seg_b: tuple[float, ...] | None) -> bool:
    if seg_a is None or seg_b is None:
        return seg_a is seg_b
    fwd = all(abs(x - y) <= 0.01 for x, y in zip(seg_a, seg_b))
    rev = all(abs(x - y) <= 0.01 for x, y in zip(seg_a, (seg_b[2], seg_b[3], seg_b[0], seg_b[1])))
    return fwd or rev


def _target_exists(finding: Finding, fresh_pcb: PcbModel) -> bool:
    if finding.module == "M1":
        des = str(finding.before_state.get("designator") or "")
        for comp in fresh_pcb.components.values():
            silk = comp.silkscreen
            if silk is not None and (silk.attr_id in finding.target_ids or (des and silk.designator == des)):
                return True
        return False
    if finding.module == "M2":
        track_ids = {t.line_id for t in fresh_pcb.tracks}
        return all(tid in track_ids for tid in finding.target_ids)
    if finding.module == "M3":
        return any(c.designator == finding.before_state.get("ic") for c in fresh_pcb.components.values())
    if finding.module == "M4":
        return all(n in fresh_pcb.nets for n in finding.target_ids)
    if finding.module == "M6":
        via_id = str(finding.before_state.get("via_id") or "")
        return bool(via_id) and any(v.via_id == via_id for v in fresh_pcb.vias)
    # M5
    if finding.rule in ("CROSS_GROUND_DOMAIN", "REF_PLANE_SLOT_CROSSING", "SW_NODE_SPLIT_CROSSING"):
        return finding.target_ids[0] in {t.line_id for t in fresh_pcb.tracks}
    des = finding.before_state.get("designator") or ""
    if des:
        return any(c.designator == des for c in fresh_pcb.components.values())
    return bool(finding.target_ids and finding.target_ids[0] in fresh_pcb.nets)


def _before_matches(baseline: Finding, fresh: Finding) -> bool:
    """Key attributes of the target must be unchanged since collection."""
    b, f = baseline.before_state, fresh.before_state
    if baseline.module == "M1":
        return (
            _close(b.get("x"), f.get("x"), 0.01)
            and _close(b.get("y"), f.get("y"), 0.01)
            and _close(b.get("angle"), f.get("angle"), 0.1)
            and _close(b.get("font_size"), f.get("font_size"), 0.01)
            and _close(b.get("stroke_width"), f.get("stroke_width"), 0.01)
        )
    if baseline.module == "M2":
        return _segments_equal(b.get("line_a"), f.get("line_a")) and _segments_equal(b.get("line_b"), f.get("line_b"))
    if baseline.module == "M3":
        return b.get("nearest_cap") == f.get("nearest_cap") and _close(b.get("distance_mm"), f.get("distance_mm"), 0.05)
    if baseline.module == "M4":
        return _close(b.get("skew_mm"), f.get("skew_mm"), 0.01)
    return True


def precheck_selection(
    baseline: FindingCollection,
    fresh_pcb: PcbModel,
    fresh: FindingCollection,
    selection: Selection,
    *,
    min_chamfer_mil: float = 4.0,
    min_remaining_mil: float = 3.0,
) -> PrecheckResult:
    """Re-read the real project state and gate every selected finding.

    ``fresh`` must be collected from a freshly re-loaded model (never the
    in-memory model used at collection time). Any failure blocks that item
    with a reason; a fingerprint mismatch blocks the whole batch.
    """
    result = PrecheckResult(pcb_changed=False)
    if baseline.fingerprint and fresh.fingerprint and baseline.fingerprint != fresh.fingerprint:
        result.pcb_changed = True
        for fid in sorted(selection.selected):
            result.items.append(PrecheckItem(fid, False, PCB_CHANGED, "PCB 文件已变化，与检查时不一致，整批阻止执行"))
        return result
    fresh_by_id = fresh.by_id()
    base_by_id = baseline.by_id()
    track_by_id = {t.line_id: t for t in fresh_pcb.tracks}

    for fid in sorted(selection.selected):
        finding = base_by_id.get(fid)
        if finding is None:
            result.items.append(PrecheckItem(fid, False, TARGET_MISSING, "基线中无此 finding_id"))
            continue
        if not _target_exists(finding, fresh_pcb):
            result.items.append(PrecheckItem(fid, False, TARGET_MISSING, "目标对象已不存在（被删除或改名）"))
            continue
        fresh_finding = fresh_by_id.get(fid)
        if fresh_finding is None:
            result.items.append(PrecheckItem(fid, False, ISSUE_RESOLVED, "原问题已不存在（可能已被修复）"))
            continue
        if finding.module == "M1":
            silk = None
            des = str(finding.before_state.get("designator") or "")
            for comp in fresh_pcb.components.values():
                s = comp.silkscreen
                if s is not None and (s.attr_id in finding.target_ids or (des and s.designator == des)):
                    silk = s
                    break
            if silk is not None and silk.locked:
                result.items.append(PrecheckItem(fid, False, TARGET_LOCKED, "目标丝印已被锁定"))
                continue
        if not _before_matches(finding, fresh_finding):
            result.items.append(PrecheckItem(fid, False, TARGET_CHANGED, "目标对象自检查后已被修改"))
            continue
        result.items.append(PrecheckItem(fid, True, OK, "预检通过"))

    # Dependency groups (informational) and true conflicts (blocking).
    groups: list[dict[str, Any]] = []
    by_id = base_by_id
    selected = [by_id[fid] for fid in sorted(selection.selected) if fid in by_id]
    m1_by_des: dict[str, list[str]] = {}
    for f in selected:
        if f.module == "M1":
            m1_by_des.setdefault(f.before_state.get("attr_id", f.target_ids[-1]), []).append(f.finding_id)
    for key, ids in m1_by_des.items():
        if len(ids) > 1:
            groups.append({"kind": "SHARED_SILKSCREEN", "key": key, "finding_ids": ids,
                           "detail": "同一丝印的多个问题共用一次移动修复动作"})
    via_by_des: dict[str, list[str]] = {}
    for f in selected:
        if f.fix_command == "gnd-vias" and f.before_state.get("fix_designator"):
            via_by_des.setdefault(str(f.before_state["fix_designator"]), []).append(f.finding_id)
    for key, ids in via_by_des.items():
        if len(ids) > 1:
            groups.append({"kind": "SHARED_GND_VIA_TARGET", "key": key, "finding_ids": ids,
                           "detail": "同一焊盘的一次补过孔动作同时解决多个问题"})
    # True conflict: two selected M2 corners share one track too short for both chamfers.
    m2_by_line: dict[str, list[Finding]] = {}
    for f in selected:
        if f.module == "M2":
            for line_id in f.target_ids:
                m2_by_line.setdefault(line_id, []).append(f)
    need = 2 * min_chamfer_mil + min_remaining_mil
    conflicted: set[str] = set()
    for line_id, fs in m2_by_line.items():
        if len(fs) < 2:
            continue
        seg = track_by_id.get(line_id)
        if seg is None:
            continue
        import math

        length = math.hypot(seg.x2 - seg.x1, seg.y2 - seg.y1)
        if length < need:
            for f in fs:
                conflicted.add(f.finding_id)
            groups.append({"kind": "CONFLICT_SHARED_TRACK", "key": line_id,
                           "finding_ids": [f.finding_id for f in fs],
                           "detail": f"共享走线 {line_id} 长 {length:.1f} mil，放不下两端倒角（需 ≥ {need:.1f} mil）"})
    if conflicted:
        for item in result.items:
            if item.finding_id in conflicted and item.ok:
                item.ok = False
                item.code = CONFLICT
                item.detail = "与另一选中修复共享同一走线且长度不足，两端倒角互相冲突"
    result.dependency_groups = groups
    return result


def allowlist_for_command(
    findings: list[Finding],
    selection: Selection,
    command: str,
) -> set[str]:
    """Optimizer allowlist for one fix command, derived only from the selection.

    - ``chamfer`` -> set of M2 finding_ids.
    - ``silkscreen`` / ``gnd-vias`` -> set of designators (fix targets).
    - ``stitching-vias`` -> set of layer-change via_ids (fix targets).
    """
    out: set[str] = set()
    for f in findings:
        if f.finding_id not in selection.selected or f.fix_command != command:
            continue
        if command == "chamfer":
            out.add(f.finding_id)
        elif command == "silkscreen":
            out.add(str(f.before_state.get("designator") or f.target_ids[-1]))
        elif command == "gnd-vias":
            des = str(f.before_state.get("fix_designator") or "")
            if des:
                out.add(des)
        elif command == "stitching-vias":
            via_id = str(f.before_state.get("via_id") or "")
            if via_id:
                out.add(via_id)
    return out


def findings_for_designator(findings: list[Finding], designator: str, command: str | None = None) -> list[Finding]:
    """Selected findings whose fix target is this designator (for action mapping)."""
    return [
        f for f in findings
        if (command is None or f.fix_command == command)
        and (str(f.before_state.get("designator") or "") == designator
             or str(f.before_state.get("fix_designator") or "") == designator)
    ]
