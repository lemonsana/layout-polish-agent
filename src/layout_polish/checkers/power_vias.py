"""M5 power module ground-via distance and reference contact checks."""

from __future__ import annotations

import math
from typing import Any

from layout_polish.agent.domain_semantics import PowerModuleCandidate
from layout_polish.checkers.m5_reference import GroundPlanes
from layout_polish.checkers.power_graph import MIL_TO_MM
from layout_polish.checkers.power_plane_models import GroundIssue
from layout_polish.parser.eprj3_loader import ComponentItem, PadWorld, PcbModel, ViaItem


def _power_issue(
    code: str,
    severity: str,
    title: str,
    detail: str,
    recommendation: str,
    *,
    x_mil: float | None = None,
    y_mil: float | None = None,
    layer_id: int | None = None,
    net_name: str = "",
    designator: str = "",
    half: str = "",
    related_caps: list[str] | None = None,
    related_designators: list[str] | None = None,
) -> GroundIssue:
    return GroundIssue(
        code=code,
        severity=severity,
        category="POWER_PLANE",
        title=title,
        detail=detail,
        recommendation=recommendation,
        x_mil=x_mil,
        y_mil=y_mil,
        layer_id=layer_id,
        net_name=net_name,
        designator=designator,
        half=half,
        related_caps=list(related_caps or []),
        related_designators=list(related_designators or []),
    )


def _nearest_gnd_via(
    pads: list[PadWorld],
    gnd_vias: list[ViaItem],
    *,
    within_mm: float = 3.0,
) -> tuple[float | None, int]:
    if not pads or not gnd_vias:
        return (None, 0)
    min_dists = [min(math.hypot(v.x - p.x, v.y - p.y) * MIL_TO_MM for p in pads) for v in gnd_vias]
    return (min(min_dists), sum(1 for d in min_dists if d <= within_mm))


def _check_power_vias(
    pcb: PcbModel,
    comp_by_des: dict[str, ComponentItem],
    issues: list[GroundIssue],
    mod: PowerModuleCandidate,
    ic: ComponentItem,
    ic_gnd_pads: list[PadWorld],
    thermal_pads: list[PadWorld],
    target_gnd: str,
    all_gnd_names: set[str],
    is_dcdc: bool,
    planes: GroundPlanes | None = None,
    reference: int | None = None,
) -> tuple[float | None, int, float | None, dict[str, Any]]:
    same_gnd_vias = [v for v in pcb.vias if v.net_name == target_gnd]
    smd_ic_gnd = [p for p in ic_gnd_pads if not p.is_through_hole]
    evidence: dict[str, Any] = {}
    if planes is not None and reference is not None:
        same_gnd_vias, evidence = planes.return_vias(smd_ic_gnd or ic_gnd_pads, target_gnd, ic.layer_id, reference)
    ic_gnd_via_mm, vias_nearby = _nearest_gnd_via(smd_ic_gnd or ic_gnd_pads, same_gnd_vias, within_mm=3.0)

    if smd_ic_gnd:
        via_thr = 2.5 if is_dcdc else 3.0
        if planes and ic_gnd_via_mm is None and any(evidence["rejected"].values()):
            issues.append(
                GroundIssue(
                    "RETURN_VIA_UNVERIFIED",
                    "WARN",
                    "POWER_PLANE",
                    f"{mod.designator} 地过孔落层待核查",
                    f"未确认从 L{ic.layer_id} 到 L{reference} 且孔心落在 {target_gnd} 实铺铜内的过孔。",
                    "核对过孔起止层、避空和热焊盘连接，不能仅凭距离判断。",
                    x_mil=ic.x,
                    y_mil=ic.y,
                    layer_id=ic.layer_id,
                    net_name=target_gnd,
                    designator=mod.designator,
                    alert_class="D",
                    requires_human_review=True,
                )
            )
        elif ic_gnd_via_mm is None:
            issues.append(
                _power_issue(
                    "MISSING_POWER_GND_VIA",
                    "ERROR",
                    f"{mod.designator} 缺少同网络 {target_gnd} 回流过孔",
                    f"电源芯片 {mod.designator} 接地焊盘无同网络 {target_gnd} 过孔连接参考平面。",
                    f"紧贴 {mod.designator} GND 焊盘放置 1~2 颗 {target_gnd} 过孔直连参考地平面。",
                    x_mil=smd_ic_gnd[0].x,
                    y_mil=smd_ic_gnd[0].y,
                    layer_id=ic.layer_id,
                    net_name=target_gnd,
                    designator=mod.designator,
                )
            )
        elif ic_gnd_via_mm > via_thr:
            issues.append(
                _power_issue(
                    "FAR_POWER_GND_VIA",
                    "WARN",
                    f"{mod.designator} GND 过孔偏远（{ic_gnd_via_mm:.2f}mm）",
                    f"{mod.designator} 接地焊盘距最近 {target_gnd} 过孔 {ic_gnd_via_mm:.2f}mm（建议 ≤ {via_thr:.1f}mm）。",
                    f"在 {mod.designator} GND 焊盘 1.5mm 内就近补打 {target_gnd} 过孔，缩短功率地回流回路。",
                    x_mil=smd_ic_gnd[0].x,
                    y_mil=smd_ic_gnd[0].y,
                    layer_id=ic.layer_id,
                    net_name=target_gnd,
                    designator=mod.designator,
                )
            )
        if thermal_pads and vias_nearby < 2 and not (planes and ic_gnd_via_mm is None):
            issues.append(
                _power_issue(
                    "INSUFFICIENT_THERMAL_VIAS",
                    "WARN",
                    f"{mod.designator} 散热焊盘地过孔偏少（3mm 内仅 {vias_nearby} 颗）",
                    f"{mod.designator} 具备散热焊盘但 3mm 内仅检测到 {vias_nearby} 颗 {target_gnd} 过孔。",
                    f"在 {mod.designator} 散热焊盘区域补齐至少 2~4 颗 {target_gnd} 过孔至底层/内层地平面。",
                    x_mil=ic.x,
                    y_mil=ic.y,
                    layer_id=ic.layer_id,
                    net_name=target_gnd,
                    designator=mod.designator,
                )
            )

    cap_via_thr = 3.0 if is_dcdc else 3.5
    cap_dists: list[float] = []
    far_caps: list[tuple[str, float, PadWorld]] = []
    for cdes in mod.input_caps + mod.output_caps:
        ccomp = comp_by_des.get(cdes)
        if ccomp is None:
            continue
        cg_pads = [p for p in ccomp.pads if p.net_name in all_gnd_names and not p.is_through_hole]
        if not cg_pads:
            continue
        if planes and reference is not None:
            if cg_pads[0].net_name != target_gnd:
                continue  # The corridor check handles mismatched ground domains.
            candidates = same_gnd_vias
            if ccomp.layer_id != ic.layer_id:
                candidates, _ = planes.return_vias(cg_pads, target_gnd, ccomp.layer_id, reference)
            if not candidates:
                evidence.setdefault("unverified_caps", []).append(cdes)
                continue
        else:
            candidates = [v for v in pcb.vias if v.net_name == cg_pads[0].net_name]
        d_mm, _ = _nearest_gnd_via(cg_pads, candidates)
        if d_mm is not None:
            cap_dists.append(d_mm)
            if d_mm > cap_via_thr:
                far_caps.append((cdes, d_mm, cg_pads[0]))
    cap_gnd_via_max = max(cap_dists) if cap_dists else None
    # P2-2: one issue per far capacitor.  The old aggregate named the
    # worst cap, so fixing it silently re-anchored the finding to the
    # second-worst cap; per-cap issues keep identity and verification
    # per object.  Return-risk consumes structured half/related_caps.
    for cdes, d_mm, pad in sorted(far_caps, key=lambda x: x[0]):
        half = (
            "both"
            if cdes in mod.input_caps and cdes in mod.output_caps
            else "input"
            if cdes in mod.input_caps
            else "output"
        )
        issues.append(
            _power_issue(
                "FAR_CAP_GND_VIA",
                "WARN",
                f"{mod.designator} 滤波电容 {cdes} 地过孔偏远（{d_mm:.2f}mm）",
                f"{mod.designator} 关联电容 {cdes} 的 GND 焊盘距最近同网地过孔 {d_mm:.2f}mm，"
                f"超过 {cap_via_thr:.1f}mm，易放大高频开关回流环路。",
                f"在 {cdes} 的 GND 焊盘旁 1.5mm 内就近补打 {pad.net_name} 过孔，"
                "使该电容地直接回流至地平面。",
                x_mil=pad.x,
                y_mil=pad.y,
                layer_id=ic.layer_id,
                net_name=pad.net_name,
                designator=cdes,
                half=half,
                related_caps=[cdes],
                related_designators=[mod.designator, cdes],
            )
        )
    return ic_gnd_via_mm, vias_nearby, cap_gnd_via_max, evidence
