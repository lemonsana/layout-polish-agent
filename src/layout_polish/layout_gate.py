"""Layout-judgment gate: routing-level vs layout-level repair (stage 3).

Decoupling / return-path findings are classified *before* any repair:

- **routing-level** （布线级）: a via / stitch / reroute can fix it without
  moving a component (e.g. a landed GND via, a stitching via).
- **layout-level** （布局级）: fixing it needs component position /
  orientation / zoning changes (cap too far from the pin with no plane
  landing, reversed decoupling order, return corridor broken so a part
  must move, domain-zone overlap, ...).

A layout-level item only ever produces an *impact assessment* first --
which components would move, which nets are affected, the expected
benefit and the risks.  It may enter repair only after the user
confirms that exact assessment: confirmation is the assessment hash
(``--layout-gate-approved-hash``), bound into the selective-fix
execution token and audit log.  The legacy bare boolean
``layout_gate_approved`` is *not* sufficient on its own in the service
layer, and an unconfirmed layout-level action never executes.  The
layout-move fixer itself is still not implemented: a confirmed
assessment removes the gate refusal, it does not fabricate a repair.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Iterable

from layout_polish.repair_modes import LayoutGateAssessment

# Rules whose fix inherently moves / re-orients / re-zones components.
_LAYOUT_RULES = frozenset({
    "TOO_FAR", "REVERSED_ORDER", "DAISY_CHAIN", "MISSING_CAP", "UNROUTED",
    "LONG_GND_RETURN_LOOP", "DOMAIN_ZONE_OVERLAP", "DOMAIN_MIXING",
    "UNIFIED_GND_ANALOG_POWER_MIX",
})
# Return-corridor breaks are layout-level only when the evidence names
# the parts that would have to move; a pure net-name mismatch is a
# topology (ground-merge) question, not a layout move.
_RETURN_RULES = frozenset({"RETURN_PATH_BROKEN", "RETURN_PATH_SPLIT"})
_ROUTING_RULES = frozenset({
    "GND_VIA_TOO_FAR", "MISSING_GND_VIA", "FAR_CAP_GND_VIA",
    "FAR_POWER_GND_VIA", "MISSING_POWER_GND_VIA", "STITCHING_MISSING",
})
_RELEVANT_MODULES = frozenset({"M3", "M5", "M6"})
_DESIGNATOR_RE = re.compile(r"^[A-Za-z]{1,4}[0-9]+[A-Za-z]?$")


def is_layout_gate_relevant(finding: Any) -> bool:
    """Decoupling/return findings get a gate assessment; others don't."""
    module = str(getattr(finding, "module", "") or "")
    rule = str(getattr(finding, "rule", "") or "")
    if module not in _RELEVANT_MODULES:
        return False
    return rule in (_LAYOUT_RULES | _RETURN_RULES | _ROUTING_RULES
                    | {"MISSING_SINGLE_POINT_BRIDGE",
                       "GROUND_ISOLATION_INTENT_UNKNOWN",
                       "MULTIPLE_GROUND_BRIDGES", "NO_GROUND_POUR",
                       "LOW_REF_GND_COVERAGE", "REFERENCE_UNRESOLVED"})


def _strings(value: Any) -> list[str]:
    if isinstance(value, (list, tuple, set)):
        return [str(v) for v in value if str(v or "").strip()]
    return [str(value)] if str(value or "").strip() else []


def _designators(finding: Any, pcb: Any) -> tuple[list[str], list[str]]:
    """(affected, move_candidates) designators from finding evidence."""
    evidence = dict(getattr(finding, "evidence", {}) or {})
    before = dict(getattr(finding, "before_state", {}) or {})
    location = dict(getattr(finding, "location", {}) or {})
    known = {str(getattr(c, "designator", "") or "")
             for c in (getattr(pcb, "components", {}) or {}).values()} \
        if pcb is not None else set()
    known.discard("")

    def _is_des(value: str) -> bool:
        return value in known if known else bool(_DESIGNATOR_RE.match(value))

    affected: list[str] = []
    for value in (_strings(getattr(finding, "target_ids", ()))
                  + _strings(evidence.get("related_designators"))
                  + _strings(evidence.get("related_caps"))
                  + _strings(evidence.get("daisy_chain_caps"))
                  + _strings(before.get("nearest_cap"))
                  + _strings(before.get("ic"))
                  + _strings(before.get("designator"))
                  + _strings(location.get("designator"))
                  + _strings(evidence.get("analog_item"))
                  + _strings(evidence.get("power_item"))):
        if _is_des(value) and value not in affected:
            affected.append(value)
    # Move candidates: the cap / related parts, not the IC they serve.
    move: list[str] = []
    for value in (_strings(before.get("nearest_cap"))
                  + _strings(evidence.get("related_caps"))
                  + _strings(evidence.get("daisy_chain_caps"))
                  + _strings(evidence.get("analog_item"))):
        if _is_des(value) and value not in move:
            move.append(value)
    if not move and str(getattr(finding, "rule", "")) in _LAYOUT_RULES:
        move = [d for d in affected
                if d != str(before.get("ic") or "")]
    return affected, move


def _nets(finding: Any, pcb: Any, designators: Iterable[str]) -> list[str]:
    evidence = dict(getattr(finding, "evidence", {}) or {})
    before = dict(getattr(finding, "before_state", {}) or {})
    location = dict(getattr(finding, "location", {}) or {})
    nets: list[str] = []
    for value in (_strings(evidence.get("power_net"))
                  + _strings(evidence.get("gnd_net"))
                  + _strings(evidence.get("net_name"))
                  + _strings(before.get("net"))
                  + _strings(location.get("net_name"))):
        if value not in nets:
            nets.append(value)
    components = {str(getattr(c, "designator", "") or ""): c
                  for c in (getattr(pcb, "components", {}) or {}).values()} \
        if pcb is not None else {}
    for des in designators:
        comp = components.get(des)
        for pad in getattr(comp, "pads", []) or []:
            net = str(getattr(pad, "net_name", "") or "")
            if net and net not in nets:
                nets.append(net)
    return nets


def _classify(finding: Any, move: list[str],
              repair_evidence: dict[str, Any] | None) -> tuple[str, list[str]]:
    rule = str(getattr(finding, "rule", "") or "")
    evidence = dict(getattr(finding, "evidence", {}) or {})
    extra = dict(repair_evidence or {})
    # Optimizer evidence that no same-net plane landing exists turns a
    # nominally routing-level via fix into a layout problem: only
    # moving the part (or the pour) can create a landing.
    if (extra.get("reason_code") == "NO_REF_POUR_LANDING"
            or extra.get("lands_on_ref_pour") is False
            or evidence.get("reason_code") == "NO_REF_POUR_LANDING"):
        return "layout", ["无落同网地平面位置：布线级打孔无法接平面，"
                          "须移动器件/调整分区后才可能落平面"]
    if rule in _LAYOUT_RULES:
        reasons = {
            "TOO_FAR": "去耦电容离 IC 电源引脚过远，缩短回路须移动电容位置",
            "REVERSED_ORDER": "电容位于 IC 下游，须移动电容/改朝向恢复先电容后 IC 的顺序",
            "DAISY_CHAIN": "去耦串接链须移动电容拆链，布线微调无法消除串接",
            "MISSING_CAP": "缺去耦电容，新增器件属布局/BOM 变更",
            "UNROUTED": "去耦路径未连通且需重新布局布线",
            "LONG_GND_RETURN_LOOP": "地回流环路过长，须移动电容/器件缩短回流路径",
            "DOMAIN_ZONE_OVERLAP": "模拟区与电源包络重叠，须移动器件重新分区",
            "DOMAIN_MIXING": "模拟/电源域混排，须移动器件重新分区",
            "UNIFIED_GND_ANALOG_POWER_MIX": "统一地平面下模拟/电源混排，须移动器件重新分区",
        }
        return "layout", [reasons.get(rule, "修复须移动器件位置/朝向/分区")]
    if rule in _RETURN_RULES:
        if move:
            return "layout", ["回流走廊断裂且证据指明相关器件，"
                              "恢复回流连续性须移动器件/调整分区"]
        return "topology", ["回流断裂未指明需移动的器件，属地网拓扑问题，"
                            "不按布局移动处理（仍受地网合并手动开关约束）"]
    if rule in _ROUTING_RULES:
        return "routing", ["布线级：补打落平面过孔/缝合孔即可，不移动器件"]
    return "routing", ["未命中布局级规则，按布线级处理"]


def _benefit(finding: Any, classification: str) -> str:
    evidence = dict(getattr(finding, "evidence", {}) or {})
    dist, thr = evidence.get("distance_mm"), evidence.get("threshold_mm")
    if isinstance(dist, (int, float)) and isinstance(thr, (int, float)) and thr:
        return (f"当前距离 {dist:.2f} mm 超过阈值 {thr:.2f} mm；"
                "移动后预计可把该距离压回阈值内（几何收益，"
                "不构成电气性能改善的证明）")
    if classification == "layout":
        return ("预计消除该条布局级发现（移动后须重跑检查器复检确认，"
                "不预先声明电气改善）")
    return "布线级修复，预计消除该条发现（执行后逐项复检）"


def _risks(finding: Any, pcb: Any, move: list[str],
           nets: list[str], classification: str) -> list[str]:
    if classification != "layout":
        return []
    risks = ["移动器件后相关网络须重新布线，并重跑 DRC 与 M3/M5 复检",
             "铺铜重建结果未验证前不得声明回流改善"]
    components = {str(getattr(c, "designator", "") or ""): c
                  for c in (getattr(pcb, "components", {}) or {}).values()} \
        if pcb is not None else {}
    locked = [d for d in move if getattr(components.get(d), "locked", False)]
    if locked:
        risks.append(f"待移动器件含锁定对象：{', '.join(locked)}，须先人工解锁")
    if len(nets) > 4:
        risks.append(f"波及网络 {len(nets)} 个，重新布线影响面较大")
    if any(n.upper() in {"AGND", "DGND"} for n in nets):
        risks.append("波及 AGND/DGND：移动不得改变单点连接意图，"
                     "地网合并仍须手动开关")
    return risks


def assess_layout_gate(
    finding: Any,
    pcb: Any = None,
    *,
    board_fingerprint: str = "",
    approved_hashes: Iterable[str] = (),
    repair_evidence: dict[str, Any] | None = None,
) -> LayoutGateAssessment:
    """Deterministic routing/layout classification + impact assessment.

    The assessment hash covers the classification, affected/move
    designators, affected nets, benefit, risks and board fingerprint --
    confirming a hash confirms *that* assessment on *that* board state;
    any change re-hashes and needs a fresh confirmation.
    """
    affected, move = _designators(finding, pcb)
    classification, reasons = _classify(finding, move, repair_evidence)
    if classification != "layout":
        move = []
    # Affected nets are the move candidates' nets (+ evidence nets),
    # not every net of the IC the cap serves.
    nets = _nets(finding, pcb, move or affected)
    benefit = _benefit(finding, classification)
    risks = _risks(finding, pcb, move, nets, classification)
    body = {
        "finding_id": str(getattr(finding, "finding_id", "") or ""),
        "module": str(getattr(finding, "module", "") or ""),
        "rule": str(getattr(finding, "rule", "") or ""),
        "classification": classification,
        "reasons": reasons,
        "affected_designators": affected,
        "move_designators": move,
        "affected_nets": nets,
        "estimated_benefit": benefit,
        "risks": risks,
        "board_fingerprint": str(board_fingerprint or ""),
    }
    digest = hashlib.sha256(json.dumps(
        body, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    return LayoutGateAssessment(
        is_layout_level=classification == "layout",
        affected_designators=tuple(affected),
        affected_nets=tuple(nets),
        estimated_benefit=benefit,
        approved=digest in {str(h) for h in approved_hashes},
        finding_id=body["finding_id"], module=body["module"],
        rule=body["rule"], classification=classification,
        reasons=tuple(reasons), move_designators=tuple(move),
        risks=tuple(risks), assessment_hash=digest,
        board_fingerprint=str(board_fingerprint or ""))


def assessment_summary(assessment: LayoutGateAssessment) -> str:
    """One-line human summary naming impact + the hash to confirm."""
    move = ", ".join(assessment.move_designators) or "（未指明）"
    nets = ", ".join(assessment.affected_nets) or "（未指明）"
    return (f"布局判断门评估：{'; '.join(assessment.reasons)}；"
            f"预计移动 {len(assessment.move_designators)} 个器件（{move}），"
            f"波及网络 {len(assessment.affected_nets)} 个（{nets}）；"
            f"预计收益：{assessment.estimated_benefit}；"
            f"风险：{'; '.join(assessment.risks) or '无额外风险标注'}；"
            f"评估哈希 {assessment.assessment_hash}")
