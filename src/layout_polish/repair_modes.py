"""Manual / auto repair authorization: action whitelist by reversibility+impact.

User design (2026-12-20): repair has two modes.

- **Manual**: four explicit switches -- AGND/DGND connection, ground-net
  merging, modifying unconfirmed pours, reference-layer changes. A switch
  is an explicit authorization object; it is recorded in the audit log
  (``human_authorization.repair_authorization``) and bound into the
  execution token, so a preview approved under one authorization cannot
  be executed under another.
- **Auto**: three levels with a hard-coded action whitelist (this module
  is the registry; the model never decides ad hoc what may be touched):
  - ``conservative`` 保守: silkscreen moves, 45° chamfer, GND vias that
    land on a same-net plane, stitching vias that bridge both reference
    planes. Minimal, safest, reversible changes only.
  - ``balanced`` 均衡: additionally pour / reference-layer changes, but
    only with a native DRC before/after comparison (the existing
    ``bridge.drc_gate`` via ``verify_drc``). DRC proves no new DRC
    violations, never electrical safety.
  - ``aggressive`` 激进: additionally layout moves, but only behind the
    layout-judgment gate (impact assessment + explicit approval). This
    stage defines the whitelist + gate interface; the layout-move fixer
    itself is not implemented yet and stays advice-only.

Never auto, at any level: AGND/DGND connection, ground-net merging and
modifying unconfirmed pours. Those need the manual switch, because the
design intent (isolation, single-point grounding, pour ownership)
cannot be inferred from geometry.

Default when the caller chooses nothing: ``auto/conservative`` -- exactly
the previously verified fixers, so existing selective-fix behaviour is
unchanged and nothing new becomes silently authorized.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

MANUAL_SWITCHES: dict[str, str] = {
    "agnd_dgnd_connection": "AGND/DGND 连接",
    "ground_net_merge": "地网合并",
    "unconfirmed_pour": "修改未确认铺铜",
    "reference_layer_change": "参考层变更",
}

AUTO_LEVELS = ("conservative", "balanced", "aggressive")
_LEVEL_RANK = {name: i for i, name in enumerate(AUTO_LEVELS)}
_LEVEL_ALIASES = {"保守": "conservative", "均衡": "balanced", "激进": "aggressive",
                  "手动": "manual", "自动": "auto"}


@dataclass(frozen=True)
class ActionSpec:
    """One repair action class in the whitelist registry."""

    action_id: str
    label: str
    reversibility: str  # high | medium | low
    impact: str  # local | plane | layout | topology
    # Lowest auto level that may perform it; None = never auto (manual
    # switch required regardless of level).
    min_auto_level: str | None
    manual_switch: str | None = None
    requires_drc_compare: bool = False
    requires_layout_gate: bool = False
    implemented: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_id": self.action_id, "label": self.label,
            "reversibility": self.reversibility, "impact": self.impact,
            "min_auto_level": self.min_auto_level,
            "manual_switch": self.manual_switch,
            "requires_drc_compare": self.requires_drc_compare,
            "requires_layout_gate": self.requires_layout_gate,
            "implemented": self.implemented,
        }


ACTION_REGISTRY: dict[str, ActionSpec] = {s.action_id: s for s in (
    ActionSpec("silkscreen_move", "丝印移动", "high", "local", "conservative"),
    ActionSpec("chamfer_45", "直角/锐角倒角", "high", "local", "conservative"),
    ActionSpec("gnd_via_landed", "补打落同网地平面的地过孔", "high", "local",
               "conservative"),
    ActionSpec("stitching_via", "换层缝合过孔（桥接双侧参考平面）", "high",
               "local", "conservative"),
    ActionSpec("pour_modify", "修改已确认铺铜", "medium", "plane", "balanced",
               requires_drc_compare=True, implemented=False),
    ActionSpec("reference_layer_change", "参考层变更", "medium", "plane",
               "balanced", manual_switch="reference_layer_change",
               requires_drc_compare=True, implemented=False),
    ActionSpec("layout_move", "布局移动（器件位置/朝向/分区）", "low", "layout",
               "aggressive", requires_layout_gate=True, implemented=False),
    ActionSpec("agnd_dgnd_connection", "AGND/DGND 连接", "low", "topology", None,
               manual_switch="agnd_dgnd_connection", implemented=False),
    ActionSpec("ground_net_merge", "地网合并", "low", "topology", None,
               manual_switch="ground_net_merge", implemented=False),
    ActionSpec("unconfirmed_pour_modify", "修改未确认铺铜", "low", "plane", None,
               manual_switch="unconfirmed_pour", implemented=False),
    # Hard list (stage 4): never auto, never learned, no fixer exists.
    ActionSpec("capacitor_value_change", "改电容值", "low", "topology", None,
               implemented=False),
    ActionSpec("power_net_change", "改电源网", "low", "topology", None,
               implemented=False),
)}


@dataclass(frozen=True)
class RepairAuthorization:
    """Explicit authorization object for one repair request."""

    mode: str = "auto"  # manual | auto
    level: str = "conservative"
    switches: frozenset[str] = frozenset()
    source: str = "default"  # default | explicit

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "level": self.level if self.mode == "auto" else None,
            "manual_switches": sorted(self.switches),
            "manual_switch_labels": [MANUAL_SWITCHES[s] for s in sorted(self.switches)],
            "source": self.source,
        }


def parse_repair_authorization(
    mode: Any = None,
    level: Any = None,
    switches: Any = None,
) -> RepairAuthorization:
    """Parse caller input (CLI/MCP/Studio) into an authorization object.

    Unknown modes/levels/switches raise ``ValueError`` (fail closed:
    a typo must never widen authorization). ``None`` everywhere yields
    the default ``auto/conservative``.
    """
    if isinstance(mode, RepairAuthorization):
        return mode
    if isinstance(mode, dict):  # Studio/MCP object form
        level = mode.get("level", level)
        switches = mode.get("manual_switches", mode.get("switches", switches))
        mode = mode.get("mode")
    explicit = mode is not None or level is not None or bool(switches)
    mode_s = _LEVEL_ALIASES.get(str(mode).strip(), str(mode).strip().lower()) if mode else None
    level_s = _LEVEL_ALIASES.get(str(level).strip(), str(level).strip().lower()) if level else None
    if mode_s is not None and mode_s not in ("manual", "auto"):
        raise ValueError(f"未知修复模式：{mode}（可选 manual/auto）")
    if level_s is not None and level_s not in AUTO_LEVELS:
        raise ValueError(f"未知自动档位：{level}（可选 {'/'.join(AUTO_LEVELS)}）")
    if isinstance(switches, str):
        switches = [s.strip() for s in switches.split(",") if s.strip()]
    switch_set = frozenset(str(s).strip() for s in (switches or []))
    unknown = sorted(switch_set - set(MANUAL_SWITCHES))
    if unknown:
        raise ValueError(
            f"未知手动开关：{', '.join(unknown)}（可选 {', '.join(MANUAL_SWITCHES)}）")
    if mode_s is None:
        # Switches without a mode mean manual; a level means auto.
        mode_s = "manual" if switch_set else "auto"
    return RepairAuthorization(
        mode=mode_s, level=level_s or "conservative", switches=switch_set,
        source="explicit" if explicit else "default")


@dataclass
class LayoutGateAssessment:
    """Layout-judgment gate assessment (filled by ``layout_gate``).

    A layout-level repair may only proceed when an assessment exists --
    which components move, which nets are affected, expected benefit,
    risks -- and the user has confirmed *that* assessment by its hash.
    ``approved`` is set only when the assessment hash was explicitly
    confirmed; a bare boolean flag never approves an assessment.
    """

    is_layout_level: bool
    affected_designators: tuple[str, ...] = ()
    affected_nets: tuple[str, ...] = ()
    estimated_benefit: str = ""
    approved: bool = False
    finding_id: str = ""
    module: str = ""
    rule: str = ""
    classification: str = ""  # routing | layout | topology
    reasons: tuple[str, ...] = ()
    move_designators: tuple[str, ...] = ()
    risks: tuple[str, ...] = ()
    assessment_hash: str = ""
    board_fingerprint: str = ""

    @property
    def requires_confirmation(self) -> bool:
        return self.is_layout_level and not self.approved

    def to_dict(self) -> dict[str, Any]:
        return {
            "finding_id": self.finding_id, "module": self.module,
            "rule": self.rule, "classification": self.classification,
            "is_layout_level": self.is_layout_level,
            "reasons": list(self.reasons),
            "affected_designators": list(self.affected_designators),
            "move_designators": list(self.move_designators),
            "move_component_count": len(self.move_designators),
            "affected_nets": list(self.affected_nets),
            "estimated_benefit": self.estimated_benefit,
            "risks": list(self.risks),
            "assessment_hash": self.assessment_hash,
            "board_fingerprint": self.board_fingerprint,
            "requires_confirmation": self.requires_confirmation,
            "approved": self.approved,
        }


@dataclass
class AuthorizationDecision:
    allowed: bool
    action_id: str
    reason: str
    missing: str = ""  # manual_switch:<id> | auto_level:<level> | drc_compare | layout_gate | unknown_action

    def to_dict(self) -> dict[str, Any]:
        return {"allowed": self.allowed, "action_id": self.action_id,
                "reason": self.reason, "missing": self.missing}


def authorize_action(
    action_id: str,
    auth: RepairAuthorization,
    *,
    verify_drc: bool = False,
    layout_gate: LayoutGateAssessment | None = None,
    layout_gate_approved: bool = False,
) -> AuthorizationDecision:
    """Decide whether ``auth`` permits one action class. Fail closed."""
    spec = ACTION_REGISTRY.get(str(action_id or ""))
    if spec is None:
        return AuthorizationDecision(
            False, str(action_id), f"未知修复动作 {action_id}，不在白名单内，拒绝",
            "unknown_action")
    # An assessment, when present, is authoritative: only its own
    # hash-confirmed ``approved`` opens the gate.  The legacy boolean
    # only applies to callers that carry no assessment at all.
    gate_ok = (bool(layout_gate.approved) if layout_gate is not None
               else bool(layout_gate_approved))
    if auth.mode == "manual":
        if spec.manual_switch and spec.manual_switch not in auth.switches:
            label = MANUAL_SWITCHES[spec.manual_switch]
            return AuthorizationDecision(
                False, spec.action_id,
                f"手动模式未授权：{spec.label} 需要打开手动开关「{label}」"
                f"（--manual-switch {spec.manual_switch}）",
                f"manual_switch:{spec.manual_switch}")
        if spec.requires_layout_gate and not gate_ok:
            return AuthorizationDecision(
                False, spec.action_id,
                f"{spec.label} 属布局级修复，须先过布局判断门"
                "（影响面评估 + 用户确认）后才可执行",
                "layout_gate")
        return AuthorizationDecision(
            True, spec.action_id, f"手动模式已授权：{spec.label}")
    # Auto mode: hard whitelist by level.
    if spec.min_auto_level is None:
        if not spec.manual_switch:
            return AuthorizationDecision(
                False, spec.action_id,
                f"自动模式任何档位都不允许{spec.label}：硬清单动作，"
                "只能逐项人工确认（且当前无修复器）", "hard_list")
        label = MANUAL_SWITCHES.get(spec.manual_switch, spec.label)
        return AuthorizationDecision(
            False, spec.action_id,
            f"自动模式任何档位都不允许{spec.label}：设计意图无法由几何推断，"
            f"须切换手动模式并打开开关「{label}」"
            f"（--repair-mode manual --manual-switch {spec.manual_switch}）",
            f"manual_switch:{spec.manual_switch}")
    if _LEVEL_RANK[auth.level] < _LEVEL_RANK[spec.min_auto_level]:
        return AuthorizationDecision(
            False, spec.action_id,
            f"自动{auth.level}档不允许{spec.label}：需要自动{spec.min_auto_level}档"
            f"（--auto-level {spec.min_auto_level}）"
            + ("，或手动模式打开对应开关" if spec.manual_switch else ""),
            f"auto_level:{spec.min_auto_level}")
    if spec.requires_drc_compare and not verify_drc:
        return AuthorizationDecision(
            False, spec.action_id,
            f"自动{auth.level}档的{spec.label}须做原生 DRC 前后对比："
            "请带 --verify-drc（DRC 通过只证明未新增违例，不证明电气安全）",
            "drc_compare")
    if spec.requires_layout_gate and not gate_ok:
        return AuthorizationDecision(
            False, spec.action_id,
            f"自动激进档的{spec.label}仍须先过布局判断门"
            "（影响面评估 + 用户确认）后才可执行",
            "layout_gate")
    return AuthorizationDecision(
        True, spec.action_id, f"自动{auth.level}档白名单内：{spec.label}")


_FIX_COMMAND_ACTIONS = {
    "silkscreen": "silkscreen_move",
    "chamfer": "chamfer_45",
    "gnd-vias": "gnd_via_landed",
    "stitching-vias": "stitching_via",
}

# Advice-only findings whose repair would need a gated action class; used
# so a refusal can name the missing switch/level instead of a bare
# "unfixable".
_RULE_ACTIONS = {
    "MISSING_SINGLE_POINT_BRIDGE": "agnd_dgnd_connection",
    "GROUND_ISOLATION_INTENT_UNKNOWN": "agnd_dgnd_connection",
    "MULTIPLE_GROUND_BRIDGES": "agnd_dgnd_connection",
    "RETURN_PATH_BROKEN": "ground_net_merge",
    "REFERENCE_UNRESOLVED": "reference_layer_change",
    "STITCHING_DEGRADED_PLANE": "reference_layer_change",
    "STITCHING_UNJUDGEABLE": "unconfirmed_pour_modify",
    "NO_GROUND_POUR": "pour_modify",
    "LOW_REF_GND_COVERAGE": "pour_modify",
    "RETURN_PATH_SPLIT": "pour_modify",
    "REF_PLANE_SLOT_CROSSING": "pour_modify",
    "TOO_FAR": "layout_move",
    "REVERSED_ORDER": "layout_move",
    "DAISY_CHAIN": "layout_move",
    "MISSING_CAP": "layout_move",
    "UNROUTED": "layout_move",
    "DOMAIN_MIXING": "layout_move",
    "LONG_GND_RETURN_LOOP": "layout_move",
    "DOMAIN_ZONE_OVERLAP": "layout_move",
    "UNIFIED_GND_ANALOG_POWER_MIX": "layout_move",
}


def action_for_finding(finding: Any) -> str | None:
    """Map a Finding (duck-typed) to its repair action class, if any."""
    command = getattr(finding, "fix_command", None)
    if command in _FIX_COMMAND_ACTIONS:
        return _FIX_COMMAND_ACTIONS[command]
    return _RULE_ACTIONS.get(str(getattr(finding, "rule", "") or ""))
