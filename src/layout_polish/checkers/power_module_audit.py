"""M5 sub-engine: DCDC / LDO power-module GND return-plane & via auditing."""
from __future__ import annotations
import math
from typing import Any

from layout_polish.agent.domain_semantics import PowerModuleCandidate
from layout_polish.checkers.constraint_checks_m5 import apply_module_sheet
from layout_polish.checkers.constraint_sheet import ConstraintSheetStore
from layout_polish.checkers.copper_index import CopperLayerIndex, find_reference_layer
from layout_polish.checkers.power_graph import MIL_TO_MM
from layout_polish.checkers.power_plane_models import (
    BBox, GroundIssue, PowerModuleReport, _comp_pads_bbox)
from layout_polish.checkers.return_risk import attach_return_risks
from layout_polish.optimizers.geometry2d import pad_world_aabb, point_to_segment_distance
from layout_polish.parser.eprj3_loader import ComponentItem, PadWorld, PcbModel, TrackSegment, ViaItem
def _power_issue(
    code: str, severity: str, title: str, detail: str, recommendation: str,
    *, x_mil: float | None = None, y_mil: float | None = None,
    layer_id: int | None = None, net_name: str = "", designator: str = "",
    half: str = "", related_caps: list[str] | None = None,
    related_designators: list[str] | None = None,
) -> GroundIssue:
    return GroundIssue(
        code=code, severity=severity, category="POWER_PLANE", title=title,
        detail=detail, recommendation=recommendation, x_mil=x_mil, y_mil=y_mil,
        layer_id=layer_id, net_name=net_name, designator=designator,
        half=half, related_caps=list(related_caps or []),
        related_designators=list(related_designators or []))

def _segment_intersects_bbox(tr: TrackSegment, box: BBox) -> bool:
    x1, y1, x2, y2 = box
    if max(tr.x1, tr.x2) < x1 or min(tr.x1, tr.x2) > x2 or max(tr.y1, tr.y2) < y1 or min(tr.y1, tr.y2) > y2:
        return False
    cx, cy = (x1 + x2) * 0.5, (y1 + y2) * 0.5
    if (x1 <= tr.x1 <= x2 and y1 <= tr.y1 <= y2) or (x1 <= tr.x2 <= x2 and y1 <= tr.y2 <= y2):
        return True
    radius = math.hypot(x2 - x1, y2 - y1) * 0.5
    return point_to_segment_distance(cx, cy, tr.x1, tr.y1, tr.x2, tr.y2) <= radius

def _nearest_gnd_via(pads: list[PadWorld], gnd_vias: list[ViaItem], *,
                     within_mm: float = 3.0) -> tuple[float | None, int]:
    if not pads or not gnd_vias:
        return (None, 0)
    min_dists = [min(math.hypot(v.x - p.x, v.y - p.y) * MIL_TO_MM for p in pads) for v in gnd_vias]
    return (min(min_dists), sum(1 for d in min_dists if d <= within_mm))

def _closest_pad_pair(pads_a: list[PadWorld], pads_b: list[PadWorld]) -> tuple[PadWorld, PadWorld, float] | None:
    best: tuple[PadWorld, PadWorld, float] | None = None
    for pa in pads_a:
        for pb in pads_b:
            d_mm = math.hypot(pa.x - pb.x, pa.y - pb.y) * MIL_TO_MM
            if best is None or d_mm < best[2]:
                best = (pa, pb, d_mm)
    return best

def _corridor_has_split(
    pa: PadWorld,
    pb: PadWorld,
    ref_idx: CopperLayerIndex | None,
    same_idx: CopperLayerIndex | None,
    *,
    gap_threshold_mm: float = 1.2,
) -> tuple[bool, tuple[float, float] | None, float]:
    """Return `(is_split, mid_pt_mil, max_gap_mm)` between two GND pads."""
    if ref_idx is None or not ref_idx.regions:
        if same_idx is None or not same_idx.regions:
            return (
                True,
                ((pa.x + pb.x) * 0.5, (pa.y + pb.y) * 0.5),
                math.hypot(pa.x - pb.x, pa.y - pb.y) * MIL_TO_MM,
            )
        for r in same_idx.segment_copper_runs(pa.x, pa.y, pb.x, pb.y, step_mil=5.0):
            g_mm = r.length_mil * MIL_TO_MM
            if r.net_name is None and g_mm >= gap_threshold_mm:
                return (True, ((r.start_pt[0] + r.end_pt[0]) * 0.5, (r.start_pt[1] + r.end_pt[1]) * 0.5), g_mm)
        return (False, None, 0.0)

    for r in ref_idx.segment_copper_runs(pa.x, pa.y, pb.x, pb.y, step_mil=5.0):
        g_mm = r.length_mil * MIL_TO_MM
        if r.net_name is None and g_mm >= gap_threshold_mm:
            mid = ((r.start_pt[0] + r.end_pt[0]) * 0.5, (r.start_pt[1] + r.end_pt[1]) * 0.5)
            if same_idx is not None and same_idx.contains_point(mid[0], mid[1]):
                continue
            return (True, mid, g_mm)
    return (False, None, 0.0)

def _append_coverage_issues(
    issues: list[GroundIssue], mod: PowerModuleCandidate, ic: ComponentItem,
    ind_comp: ComponentItem | None, ref_layer: int | None, ic_cov: float,
    ind_cov: float | None, t_cov: float | None, intruding: set[str], is_dcdc: bool,
) -> None:
    ic_err_thr, ic_warn_thr = (50.0, 80.0) if is_dcdc else (40.0, 75.0)
    intr_text = ", ".join(sorted(intruding))
    if ic_cov < ic_err_thr:
        issues.append(
            _power_issue(
                "LOW_REF_GND_COVERAGE",
                "ERROR",
                f"{mod.designator}({mod.model}) 参考层 GND 覆盖不足（{ic_cov:.1f}%）",
                (
                    f"{mod.module_type} 芯片 {mod.designator} 正下方参考层 L{ref_layer} GND 铜皮覆盖率仅 {ic_cov:.1f}%，"
                    + (f"发现参考层被 {intr_text} 走线切割。" if intruding else "缺少完整地参考平面。")
                ),
                f"清理 {mod.designator} 正下方 L{ref_layer} 的非地走线（{intr_text or '分割空洞'}）并补全连续 GND 铜皮。",
                x_mil=ic.x, y_mil=ic.y, layer_id=ref_layer, net_name=mod.gnd_net, designator=mod.designator,
            )
        )
    elif ic_cov < ic_warn_thr:
        issues.append(
            _power_issue(
                "LOW_REF_GND_COVERAGE",
                "WARN",
                f"{mod.designator}({mod.model}) 参考层 GND 覆盖偏低（{ic_cov:.1f}%）",
                (
                    f"{mod.module_type} 芯片 {mod.designator} 下方 L{ref_layer} 地铜皮覆盖率为 {ic_cov:.1f}%"
                    + (f"，参考层存在 {intr_text} 走线穿过。" if intruding else "。")
                ),
                f"将 L{ref_layer} 上穿过 {mod.designator} 下方的 {intr_text or '非地线'} 绕避至模块外侧，恢复下方完整 GND 铜皮。",
                x_mil=ic.x, y_mil=ic.y, layer_id=ref_layer, net_name=mod.gnd_net, designator=mod.designator,
            )
        )

    if t_cov is not None and t_cov < 85.0:
        issues.append(
            _power_issue(
                "THERMAL_PAD_LOW_GND_COVERAGE",
                "ERROR" if t_cov < 50.0 else "WARN",
                f"{mod.designator} 散热焊盘下方 GND 铜皮不足（{t_cov:.1f}%）",
                f"散热焊盘 EP 下方参考层 L{ref_layer} 地铜皮覆盖率仅 {t_cov:.1f}%，影响散热与低阻抗回流。",
                f"在 {mod.designator} 散热焊盘区域及背面 L{ref_layer} 保持完整地铜皮并阵列打 2~4 颗散热地过孔。",
                x_mil=ic.x, y_mil=ic.y, layer_id=ref_layer, net_name=mod.gnd_net, designator=mod.designator,
            )
        )

    if ind_comp is not None and ind_cov is not None and ind_cov < 85.0:
        issues.append(
            _power_issue(
                "INDUCTOR_REF_PLANE_SPLIT",
                "ERROR" if ind_cov < 50.0 else "WARN",
                f"功率电感 {ind_comp.designator} 下方地平面被割裂（{ind_cov:.1f}%）",
                (
                    f"DCDC {mod.designator} 的功率电感 {ind_comp.designator} 下方 L{ref_layer} GND 覆盖率 {ind_cov:.1f}%"
                    + (f"，下方存在 {intr_text} 走线穿过磁场/回流区。" if intruding else "。")
                ),
                f"保持功率电感 {ind_comp.designator} 正下方参考层 GND 连续（或按高频磁屏蔽规范避开敏感信号线），勿在电感底面穿越 {intr_text or '信号/电源线'}。",
                x_mil=ind_comp.x, y_mil=ind_comp.y, layer_id=ref_layer, net_name=mod.gnd_net, designator=ind_comp.designator,
            )
        )

def _check_power_vias(
    pcb: PcbModel, comp_by_des: dict[str, ComponentItem], issues: list[GroundIssue],
    mod: PowerModuleCandidate, ic: ComponentItem, ic_gnd_pads: list[PadWorld],
    thermal_pads: list[PadWorld], target_gnd: str, all_gnd_names: set[str], is_dcdc: bool,
) -> tuple[float | None, int, float | None]:
    same_gnd_vias = [v for v in pcb.vias if v.net_name == target_gnd]
    smd_ic_gnd = [p for p in ic_gnd_pads if not p.is_through_hole]
    ic_gnd_via_mm, vias_nearby = _nearest_gnd_via(smd_ic_gnd or ic_gnd_pads, same_gnd_vias, within_mm=3.0)

    if smd_ic_gnd:
        via_thr = 2.5 if is_dcdc else 3.0
        if ic_gnd_via_mm is None:
            issues.append(
                _power_issue(
                    "MISSING_POWER_GND_VIA", "ERROR",
                    f"{mod.designator} 缺少同网络 {target_gnd} 回流过孔",
                    f"电源芯片 {mod.designator} 接地焊盘无同网络 {target_gnd} 过孔连接参考平面。",
                    f"紧贴 {mod.designator} GND 焊盘放置 1~2 颗 {target_gnd} 过孔直连参考地平面。",
                    x_mil=smd_ic_gnd[0].x, y_mil=smd_ic_gnd[0].y, layer_id=ic.layer_id, net_name=target_gnd, designator=mod.designator,
                )
            )
        elif ic_gnd_via_mm > via_thr:
            issues.append(
                _power_issue(
                    "FAR_POWER_GND_VIA", "WARN",
                    f"{mod.designator} GND 过孔偏远（{ic_gnd_via_mm:.2f}mm）",
                    f"{mod.designator} 接地焊盘距最近 {target_gnd} 过孔 {ic_gnd_via_mm:.2f}mm（建议 ≤ {via_thr:.1f}mm）。",
                    f"在 {mod.designator} GND 焊盘 1.5mm 内就近补打 {target_gnd} 过孔，缩短功率地回流回路。",
                    x_mil=smd_ic_gnd[0].x, y_mil=smd_ic_gnd[0].y, layer_id=ic.layer_id, net_name=target_gnd, designator=mod.designator,
                )
            )
        if thermal_pads and vias_nearby < 2:
            issues.append(
                _power_issue(
                    "INSUFFICIENT_THERMAL_VIAS", "WARN",
                    f"{mod.designator} 散热焊盘地过孔偏少（3mm 内仅 {vias_nearby} 颗）",
                    f"{mod.designator} 具备散热焊盘但 3mm 内仅检测到 {vias_nearby} 颗 {target_gnd} 过孔。",
                    f"在 {mod.designator} 散热焊盘区域补齐至少 2~4 颗 {target_gnd} 过孔至底层/内层地平面。",
                    x_mil=ic.x, y_mil=ic.y, layer_id=ic.layer_id, net_name=target_gnd, designator=mod.designator,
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
        d_mm, _ = _nearest_gnd_via(cg_pads, [v for v in pcb.vias if v.net_name == cg_pads[0].net_name])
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
        half = ("both" if cdes in mod.input_caps and cdes in mod.output_caps
                else "input" if cdes in mod.input_caps else "output")
        issues.append(
            _power_issue(
                "FAR_CAP_GND_VIA", "WARN",
                f"{mod.designator} 滤波电容 {cdes} 地过孔偏远（{d_mm:.2f}mm）",
                f"{mod.designator} 关联电容 {cdes} 的 GND 焊盘距最近同网地过孔 {d_mm:.2f}mm，"
                f"超过 {cap_via_thr:.1f}mm，易放大高频开关回流环路。",
                f"在 {cdes} 的 GND 焊盘旁 1.5mm 内就近补打 {pad.net_name} 过孔，"
                "使该电容地直接回流至地平面。",
                x_mil=pad.x, y_mil=pad.y, layer_id=ic.layer_id,
                net_name=pad.net_name, designator=cdes,
                half=half, related_caps=[cdes],
                related_designators=[mod.designator, cdes],
            )
        )
    return ic_gnd_via_mm, vias_nearby, cap_gnd_via_max

def _check_return_corridors(
    comp_by_des: dict[str, ComponentItem], issues: list[GroundIssue],
    mod: PowerModuleCandidate, ic: ComponentItem, ic_gnd_pads: list[PadWorld],
    target_gnd: str, all_gnd_names: set[str], ref_layer: int | None,
    ref_idx: CopperLayerIndex | None, same_idx: CopperLayerIndex | None, is_dcdc: bool,
) -> tuple[float | None, float | None, bool]:
    in_gnd = [p for cd in mod.input_caps for p in (comp_by_des[cd].pads if cd in comp_by_des else []) if p.net_name in all_gnd_names]
    out_gnd = [p for cd in mod.output_caps for p in (comp_by_des[cd].pads if cd in comp_by_des else []) if p.net_name in all_gnd_names]
    in_pair = _closest_pad_pair(in_gnd, ic_gnd_pads) if (in_gnd and ic_gnd_pads) else None
    out_pair = _closest_pad_pair(ic_gnd_pads, out_gnd) if (ic_gnd_pads and out_gnd) else None
    return_ok = True

    cap_gnd_nets = {p.net_name for p in in_gnd + out_gnd}
    if target_gnd and any(gn != target_gnd for gn in cap_gnd_nets):
        return_ok = False
        issues.append(
            _power_issue(
                "RETURN_PATH_BROKEN", "ERROR",
                f"{mod.designator} 输入/输出电容与芯片地网络不一致",
                f"{mod.designator} 使用 {target_gnd}，但其滤波电容接入了不同地网络 {sorted(cap_gnd_nets)}，破坏高频电流就近回流。",
                f"将 {mod.designator} 与其输入/输出滤波电容统一连接至同一功率参考地（如 {target_gnd}）。",
                x_mil=ic.x, y_mil=ic.y, layer_id=ic.layer_id, net_name=target_gnd, designator=mod.designator,
                half="both", related_caps=[*mod.input_caps, *mod.output_caps],
                related_designators=[mod.designator, *mod.input_caps, *mod.output_caps],
            )
        )

    for half, label, pair, half_caps in (
        ("input", "输入电容→芯片地", in_pair, mod.input_caps),
        ("output", "芯片地→输出电容", out_pair, mod.output_caps),
    ):
        if pair is None:
            continue
        pa, pb, dist_mm = pair
        is_split, mid_pt, gap_mm = _corridor_has_split(pa, pb, ref_idx, same_idx, gap_threshold_mm=1.2)
        if is_split:
            return_ok = False
            mx, my = mid_pt if mid_pt is not None else ((pa.x + pb.x) * 0.5, (pa.y + pb.y) * 0.5)
            issues.append(
                _power_issue(
                    "RETURN_PATH_SPLIT", "ERROR" if is_dcdc else "WARN",
                    f"{mod.designator} {label}地回流路径被分割（缺地 {gap_mm:.2f}mm）",
                    f"{pa.designator}.{pa.pad_num} 到 {pb.designator}.{pb.pad_num} 之间的回流走廊在参考层与表层均存在约 {gap_mm:.2f}mm 无地铜皮阻断。",
                    f"清除 ({mx:.0f}, {my:.0f}) mil 附近参考层分割槽或直接在表层补铺局部 GND 铜皮连接 {pa.designator} 与 {pb.designator} 地焊盘。",
                    x_mil=mx, y_mil=my, layer_id=ref_layer or ic.layer_id, net_name=target_gnd, designator=mod.designator,
                    half=half, related_caps=list(half_caps),
                    related_designators=[pa.designator, pb.designator],
                )
            )
        elif dist_mm > (12.0 if is_dcdc else 15.0):
            issues.append(
                _power_issue(
                    "LONG_GND_RETURN_LOOP", "WARN",
                    f"{mod.designator} {label}回流距离偏长（{dist_mm:.1f}mm）",
                    f"{pa.designator} 到 {pb.designator} 地焊盘间距达 {dist_mm:.1f}mm，增大功率地环路电感。",
                    f"将 {pa.designator} 或 {pb.designator} 移近至 8mm 内，保证输入地→芯片地→输出地紧耦合。",
                    x_mil=pa.x, y_mil=pa.y, layer_id=ic.layer_id, net_name=target_gnd, designator=mod.designator,
                    half=half, related_caps=list(half_caps),
                    related_designators=[pa.designator, pb.designator],
                )
            )
    return (in_pair[2] if in_pair else None), (out_pair[2] if out_pair else None), return_ok

def audit_power_modules(
    pcb: PcbModel,
    candidates: list[PowerModuleCandidate],
    gnd_indices_by_layer: dict[int, CopperLayerIndex],
    active_layers: list[int],
    all_gnd_names: set[str],
    constraint_sheets: ConstraintSheetStore | None = None,
    schematic_values: dict[str, str] | None = None,
    role_table: Any | None = None,
    multilayer_config: Any | None = None,
) -> list[PowerModuleReport]:
    """Audit reference-layer GND coverage, thermal/return vias, and Cin->IC->Cout continuity.

    When ``constraint_sheets`` is given, every module whose model matches a
    sheet is additionally checked against its datasheet constraints
    (OUTPUT cap value, inductor value, bootstrap cap, catch diode, FB
    clearance, loop area, thermal vias, tab copper area).  Default ``None``
    = the sheet check is off and the output is byte-identical to before.

    Phase 4: on known multilayer boards each report also carries the A/B/C
    return-risk assessment (``return_risk``); on 2-layer boards nothing is
    attached. ``role_table`` / ``multilayer_config`` avoid rebuilding them.
    """
    comp_by_des = {c.designator: c for c in pcb.components.values() if c.designator}
    gnd_layers = set(gnd_indices_by_layer.keys())
    reports: list[PowerModuleReport] = []

    for mod in candidates:
        ic = comp_by_des.get(mod.designator)
        if ic is None:
            continue
        ic_box = _comp_pads_bbox(ic)
        ref_layer = find_reference_layer(ic.layer_id, active_layers, gnd_layers)
        ref_idx = gnd_indices_by_layer.get(ref_layer) if ref_layer is not None else None
        same_idx = gnd_indices_by_layer.get(ic.layer_id)

        ic_cov = (ref_idx.box_coverage_ratio(ic_box) * 100.0) if ref_idx is not None else 0.0
        ind_comp = comp_by_des.get(mod.inductor) if mod.inductor else None
        ind_box = _comp_pads_bbox(ind_comp) if ind_comp is not None else None
        ind_cov = (
            (ref_idx.box_coverage_ratio(ind_box) * 100.0)
            if (ref_idx is not None and ind_box is not None)
            else (0.0 if ind_box is not None else None)
        )

        thermal_pads = [p for p in ic.pads if p.pad_num in set(mod.thermal_pad_nums)]
        t_cov: float | None = None
        if thermal_pads:
            t_boxes = [pad_world_aabb(p) for p in thermal_pads]
            t_box = (
                min(b[0] for b in t_boxes),
                min(b[1] for b in t_boxes),
                max(b[2] for b in t_boxes),
                max(b[3] for b in t_boxes),
            )
            t_cov = (ref_idx.box_coverage_ratio(t_box) * 100.0) if ref_idx is not None else 0.0

        intruding: set[str] = set()
        if ref_layer is not None:
            check_boxes = [ic_box] + ([ind_box] if ind_box is not None else [])
            for tr in pcb.tracks:
                if tr.layer_id == ref_layer and tr.net_name and tr.net_name not in all_gnd_names:
                    if any(_segment_intersects_bbox(tr, bx) for bx in check_boxes):
                        intruding.add(tr.net_name)

        issues: list[GroundIssue] = []
        is_dcdc = mod.module_type == "DCDC"
        _append_coverage_issues(issues, mod, ic, ind_comp, ref_layer, ic_cov, ind_cov, t_cov, intruding, is_dcdc)

        ic_gnd_pads = [p for p in ic.pads if p.net_name in all_gnd_names]
        target_gnd = mod.gnd_net or (ic_gnd_pads[0].net_name if ic_gnd_pads else "GND")
        ic_gnd_via_mm, vias_nearby, cap_gnd_via_max = _check_power_vias(
            pcb, comp_by_des, issues, mod, ic, ic_gnd_pads, thermal_pads, target_gnd, all_gnd_names, is_dcdc
        )
        in_to_ic_mm, ic_to_out_mm, return_ok = _check_return_corridors(
            comp_by_des, issues, mod, ic, ic_gnd_pads, target_gnd, all_gnd_names, ref_layer, ref_idx, same_idx, is_dcdc
        )

        # Datasheet-constraint sheet (M5 subset), gated on the store.
        sheet_mpn: str | None = None
        ds_measurements: list[dict[str, Any]] = []
        if constraint_sheets is not None:
            sheet = constraint_sheets.get_for(mod.model, mod.designator)
            if sheet is not None:
                sheet_mpn, ds_measurements = apply_module_sheet(
                    pcb, mod, ic, sheet, issues,
                    values_by_des=schematic_values, gnd_names=all_gnd_names,
                )

        status = "ERROR" if any(i.severity == "ERROR" for i in issues) else ("WARN" if issues else "OK")
        reports.append(
            PowerModuleReport(
                designator=mod.designator, model=mod.model, module_type=mod.module_type, topology=mod.topology,
                layer_id=ic.layer_id, ref_layer_id=ref_layer, bbox_mil=list(ic_box),
                inductor=mod.inductor, catch_diode=mod.catch_diode, sw_net=mod.sw_net,
                vin_net=mod.vin_net, vout_net=mod.vout_net, gnd_net=target_gnd,
                input_caps=list(mod.input_caps), output_caps=list(mod.output_caps),
                ic_gnd_coverage_pct=ic_cov, inductor_gnd_coverage_pct=ind_cov, thermal_pad_gnd_coverage_pct=t_cov,
                ic_gnd_via_mm=ic_gnd_via_mm, ic_gnd_vias_nearby=vias_nearby, cap_gnd_via_max_mm=cap_gnd_via_max,
                input_to_ic_gnd_mm=in_to_ic_mm, ic_to_output_gnd_mm=ic_to_out_mm,
                return_path_continuous=return_ok, ref_layer_intruding_nets=sorted(intruding),
                status=status, issues=issues,
                constraint_sheet_mpn=sheet_mpn, datasheet_measurements=ds_measurements,
            )
        )
    attach_return_risks(reports, pcb, role_table=role_table, config=multilayer_config)
    return reports
