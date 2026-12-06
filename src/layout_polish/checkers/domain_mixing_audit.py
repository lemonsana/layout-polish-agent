"""M5 sub-engine: Analog / switching-power spatial mixing & zone-overlap auditing."""

from __future__ import annotations

import math

from layout_polish.agent.domain_semantics import DomainSemanticsResult
from layout_polish.checkers.power_graph import MIL_TO_MM
from layout_polish.checkers.power_plane_models import (
    DomainMixingIssue,
    PowerModuleReport,
    _comp_pads_bbox,
)
from layout_polish.optimizers.geometry2d import (
    aabb_intersects_aabb,
    point_to_segment_distance,
    segment_to_pad_distance,
    segment_to_segment_distance,
)
from layout_polish.parser.eprj3_loader import PadWorld, PcbModel, TrackSegment


def audit_analog_power_mixing(
    pcb: PcbModel,
    semantics: DomainSemanticsResult,
    power_reports: list[PowerModuleReport],
    ground_topology: str,
) -> list[DomainMixingIssue]:
    """Detect analog circuits/traces placed dangerously close to noisy DCDC switching zones."""
    dcdc_mods = [m for m in semantics.power_modules if m.module_type == "DCDC"]
    if not dcdc_mods:
        return []
    comp_by_des = {c.designator: c for c in pcb.components.values() if c.designator}
    analog_comps = [
        comp_by_des[d]
        for d, dom in sorted(semantics.component_domains.items())
        if dom == "ANALOG" and d in comp_by_des and comp_by_des[d].pads
    ]
    if not analog_comps and not semantics.analog_nets:
        return []

    findings: list[DomainMixingIssue] = []

    dcdc_sources: list[tuple[str, list[tuple[str, PadWorld]], list[tuple[str, PadWorld]], list[TrackSegment]]] = []
    for mod in dcdc_mods:
        core_pads: list[tuple[str, PadWorld]] = []
        cap_pads: list[tuple[str, PadWorld]] = []
        for des in (mod.designator, mod.inductor, mod.catch_diode):
            if des and des in comp_by_des:
                for p in comp_by_des[des].pads:
                    core_pads.append((des, p))
        for des in mod.input_caps + mod.output_caps:
            if des in comp_by_des:
                for p in comp_by_des[des].pads:
                    cap_pads.append((des, p))
        sw_tracks = [t for t in pcb.tracks if mod.sw_net and t.net_name == mod.sw_net]
        dcdc_sources.append((mod.designator, core_pads, cap_pads, sw_tracks))

    unified_note = (
        "当前为统一 GND 地平面，请勿盲目割裂地平面（避免制造地环路与跨缝）；"
        if ground_topology == "UNIFIED_GND"
        else ""
    )

    # 1. Analog components vs DCDC switching core/caps
    for acomp in analog_comps:
        best: tuple[float, str, str, float, float, float, float, str] | None = None
        for mod_des, core_pads, cap_pads, sw_tracks in dcdc_sources:
            for ap in acomp.pads:
                for pdes, pp in core_pads:
                    d_mm = math.hypot(ap.x - pp.x, ap.y - pp.y) * MIL_TO_MM
                    if best is None or d_mm < best[0]:
                        best = (d_mm, pdes, mod_des, ap.x, ap.y, pp.x, pp.y, "CORE")
                for pdes, pp in cap_pads:
                    d_mm = math.hypot(ap.x - pp.x, ap.y - pp.y) * MIL_TO_MM
                    if best is None or d_mm < best[0]:
                        best = (d_mm, pdes, mod_des, ap.x, ap.y, pp.x, pp.y, "CAP")
                for st in sw_tracks:
                    d_mm = point_to_segment_distance(ap.x, ap.y, st.x1, st.y1, st.x2, st.y2) * MIL_TO_MM
                    if best is None or d_mm < best[0]:
                        mx, my = (st.x1 + st.x2) * 0.5, (st.y1 + st.y2) * 0.5
                        best = (d_mm, f"{mod_des} SW({st.net_name})", mod_des, ap.x, ap.y, mx, my, "CORE")
        if best is None:
            continue
        d_mm, p_item, mod_des, ax, ay, px, py, src_kind = best
        thr = 10.0 if src_kind == "CORE" else 7.0
        if d_mm < thr:
            sev = "ERROR" if d_mm < 5.0 else "WARN"
            findings.append(
                DomainMixingIssue(
                    kind="UNIFIED_GND_ANALOG_POWER_MIX",
                    severity=sev,
                    analog_item=acomp.designator,
                    analog_kind="COMPONENT",
                    power_item=p_item,
                    power_module=mod_des,
                    distance_mm=d_mm,
                    x_mil=ax,
                    y_mil=ay,
                    power_x_mil=px,
                    power_y_mil=py,
                    detail=f"模拟器件 {acomp.designator} 距开关电源 {mod_des} 噪声节点 {p_item} 仅 {d_mm:.2f}mm，存在开关磁/电耦合干扰风险。",
                    recommendation=(
                        f"{unified_note}建议将 {acomp.designator} 等模拟链路与 {mod_des} 功率区拉开至 ≥ 10~15mm 分区布局，"
                        f"并在 {mod_des} 功率电容/电感旁就近打满 GND 过孔收敛高频电流环路。"
                    ),
                )
            )

    # 2. Sensitive analog tracks vs DCDC noisy core & SW node
    for net_name in sorted(semantics.analog_nets):
        net_tracks = [t for t in pcb.tracks if t.net_name == net_name and t.length >= 1.0]
        if not net_tracks:
            continue
        best_tr: tuple[float, str, str, float, float, float, float] | None = None
        for mod_des, core_pads, _cap_pads, sw_tracks in dcdc_sources:
            for tr in net_tracks:
                for pdes, pp in core_pads:
                    d_mm = segment_to_pad_distance(tr.x1, tr.y1, tr.x2, tr.y2, pp) * MIL_TO_MM
                    if best_tr is None or d_mm < best_tr[0]:
                        best_tr = (d_mm, pdes, mod_des, (tr.x1 + tr.x2) * 0.5, (tr.y1 + tr.y2) * 0.5, pp.x, pp.y)
                for st in sw_tracks:
                    d_mm = segment_to_segment_distance(tr.x1, tr.y1, tr.x2, tr.y2, st.x1, st.y1, st.x2, st.y2) * MIL_TO_MM
                    if best_tr is None or d_mm < best_tr[0]:
                        best_tr = (
                            d_mm,
                            f"{mod_des} SW({st.net_name})",
                            mod_des,
                            (tr.x1 + tr.x2) * 0.5,
                            (tr.y1 + tr.y2) * 0.5,
                            (st.x1 + st.x2) * 0.5,
                            (st.y1 + st.y2) * 0.5,
                        )
        if best_tr is not None and best_tr[0] < 8.0:
            d_mm, p_item, mod_des, ax, ay, px, py = best_tr
            sev = "ERROR" if d_mm < 3.5 else "WARN"
            findings.append(
                DomainMixingIssue(
                    kind="UNIFIED_GND_ANALOG_POWER_MIX",
                    severity=sev,
                    analog_item=net_name,
                    analog_kind="TRACK",
                    power_item=p_item,
                    power_module=mod_des,
                    distance_mm=d_mm,
                    x_mil=ax,
                    y_mil=ay,
                    power_x_mil=px,
                    power_y_mil=py,
                    detail=f"敏感模拟信号走线 {net_name} 距开关电源 {mod_des} 核心器件 {p_item} 仅 {d_mm:.2f}mm，易拾取开关纹波。",
                    recommendation=(
                        f"{unified_note}将模拟信号 {net_name} 绕离 {p_item}（保持 ≥ 8mm 间距），"
                        "并保持下方参考 GND 连续完整与两侧地线屏蔽。"
                    ),
                )
            )

    # 3. Domain bounding-box overlap check between individual analog ICs and DCDC cluster
    analog_ics = [c for c in analog_comps if c.designator.upper().startswith(("U", "IC"))]
    for mod in dcdc_mods:
        d_boxes = [
            _comp_pads_bbox(comp_by_des[d])
            for d in (mod.designator, mod.inductor, mod.catch_diode, *mod.input_caps, *mod.output_caps)
            if d and d in comp_by_des
        ]
        if not d_boxes:
            continue
        pbox = (
            min(b[0] for b in d_boxes),
            min(b[1] for b in d_boxes),
            max(b[2] for b in d_boxes),
            max(b[3] for b in d_boxes),
        )
        pcx, pcy = (pbox[0] + pbox[2]) * 0.5, (pbox[1] + pbox[3]) * 0.5
        for aic in analog_ics:
            abox = _comp_pads_bbox(aic)
            if aabb_intersects_aabb(abox, pbox, margin=80.0):
                acx, acy = (abox[0] + abox[2]) * 0.5, (abox[1] + abox[3]) * 0.5
                findings.append(
                    DomainMixingIssue(
                        kind="DOMAIN_ZONE_OVERLAP",
                        severity="ERROR",
                        analog_item=aic.designator,
                        analog_kind="ZONE",
                        power_item=f"{mod.designator}功率区",
                        power_module=mod.designator,
                        distance_mm=0.0,
                        x_mil=acx,
                        y_mil=acy,
                        power_x_mil=pcx,
                        power_y_mil=pcy,
                        detail=f"模拟器件 {aic.designator} 位于开关电源 {mod.designator} 模块包络区内（或距边界 <2mm），存在严重混排耦合风险。",
                        recommendation=(
                            f"{unified_note}建议重新按功能分区摆放：将 {mod.designator} 及其电感/电容收敛至供电区，"
                            f"{aic.designator} 等模拟器件独立布置在远端模拟区。"
                        ),
                    )
                )

    findings.sort(key=lambda f: (0 if f.severity == "ERROR" else 1, f.distance_mm, f.analog_item))
    return findings
