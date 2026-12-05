"""M5 sub-engine: Power module GND return-plane, 2D split-plane crossing & domain mixing."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from layout_polish.agent.domain_semantics import DomainSemanticsResult, PowerModuleCandidate
from layout_polish.checkers.copper_index import (
    CopperLayerIndex,
    find_reference_layer,
    stitch_net_tracks_to_polylines,
)
from layout_polish.checkers.power_graph import GND_NET_RE, MIL_TO_MM
from layout_polish.optimizers.geometry2d import (
    aabb_intersects_aabb,
    pad_world_aabb,
    point_to_segment_distance,
    segment_to_pad_distance,
    segment_to_segment_distance,
)
from layout_polish.parser.eprj3_loader import ComponentItem, PadWorld, PcbModel, TrackSegment, ViaItem

BBox = tuple[float, float, float, float]


@dataclass
class GroundIssue:
    code: str
    severity: str  # "ERROR" | "WARN"
    category: str  # "POWER_PLANE" | "SPLIT_CROSSING" | "MULTI_GROUND" | "DOMAIN_MIXING"
    title: str
    detail: str
    recommendation: str
    x_mil: float | None = None
    y_mil: float | None = None
    layer_id: int | None = None
    net_name: str = ""
    designator: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "code": self.code,
            "severity": self.severity,
            "category": self.category,
            "title": self.title,
            "detail": self.detail,
            "recommendation": self.recommendation,
        }
        if self.x_mil is not None and self.y_mil is not None:
            out["x_mil"] = round(self.x_mil, 2)
            out["y_mil"] = round(self.y_mil, 2)
        if self.layer_id is not None:
            out["layerId"] = self.layer_id
        if self.net_name:
            out["net"] = self.net_name
        if self.designator:
            out["designator"] = self.designator
        return out


@dataclass
class PowerModuleReport:
    designator: str
    model: str
    module_type: str
    topology: str
    layer_id: int
    ref_layer_id: int | None
    bbox_mil: list[float]
    inductor: str | None
    catch_diode: str | None
    sw_net: str
    vin_net: str
    vout_net: str
    gnd_net: str
    input_caps: list[str]
    output_caps: list[str]
    ic_gnd_coverage_pct: float
    inductor_gnd_coverage_pct: float | None
    thermal_pad_gnd_coverage_pct: float | None
    ic_gnd_via_mm: float | None
    ic_gnd_vias_nearby: int
    cap_gnd_via_max_mm: float | None
    input_to_ic_gnd_mm: float | None
    ic_to_output_gnd_mm: float | None
    return_path_continuous: bool
    ref_layer_intruding_nets: list[str]
    status: str  # "OK" | "WARN" | "ERROR"
    issues: list[GroundIssue] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "designator": self.designator,
            "model": self.model,
            "module_type": self.module_type,
            "topology": self.topology,
            "layerId": self.layer_id,
            "ref_layerId": self.ref_layer_id,
            "bbox_mil": [round(v, 2) for v in self.bbox_mil],
            "inductor": self.inductor,
            "catch_diode": self.catch_diode,
            "sw_net": self.sw_net,
            "vin_net": self.vin_net,
            "vout_net": self.vout_net,
            "gnd_net": self.gnd_net,
            "input_caps": list(self.input_caps),
            "output_caps": list(self.output_caps),
            "ic_gnd_coverage_pct": round(self.ic_gnd_coverage_pct, 1),
            "inductor_gnd_coverage_pct": (
                round(self.inductor_gnd_coverage_pct, 1)
                if self.inductor_gnd_coverage_pct is not None
                else None
            ),
            "thermal_pad_gnd_coverage_pct": (
                round(self.thermal_pad_gnd_coverage_pct, 1)
                if self.thermal_pad_gnd_coverage_pct is not None
                else None
            ),
            "ic_gnd_via_mm": round(self.ic_gnd_via_mm, 2) if self.ic_gnd_via_mm is not None else None,
            "ic_gnd_vias_nearby": self.ic_gnd_vias_nearby,
            "cap_gnd_via_max_mm": round(self.cap_gnd_via_max_mm, 2) if self.cap_gnd_via_max_mm is not None else None,
            "input_to_ic_gnd_mm": round(self.input_to_ic_gnd_mm, 2) if self.input_to_ic_gnd_mm is not None else None,
            "ic_to_output_gnd_mm": round(self.ic_to_output_gnd_mm, 2) if self.ic_to_output_gnd_mm is not None else None,
            "return_path_continuous": self.return_path_continuous,
            "ref_layer_intruding_nets": list(self.ref_layer_intruding_nets),
            "status": self.status,
            "issues": [i.to_dict() for i in self.issues],
        }


@dataclass
class SplitPlaneCrossing:
    kind: str  # "CROSS_GROUND_DOMAIN" | "REF_PLANE_SLOT_CROSSING" | "SW_NODE_SPLIT_CROSSING"
    severity: str  # "ERROR" | "WARN"
    net_name: str
    signal_class: str  # "HIGH_SPEED" | "SWITCHING" | "ANALOG" | "CLOCK" | "GENERAL"
    layer_id: int
    ref_layer_id: int
    x_mil: float
    y_mil: float
    entry_x_mil: float
    entry_y_mil: float
    exit_x_mil: float
    exit_y_mil: float
    gap_mm: float
    from_ground: str
    to_ground: str
    line_id: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "severity": self.severity,
            "net": self.net_name,
            "signal_class": self.signal_class,
            "layerId": self.layer_id,
            "ref_layerId": self.ref_layer_id,
            "x_mil": round(self.x_mil, 2),
            "y_mil": round(self.y_mil, 2),
            "entry_x_mil": round(self.entry_x_mil, 2),
            "entry_y_mil": round(self.entry_y_mil, 2),
            "exit_x_mil": round(self.exit_x_mil, 2),
            "exit_y_mil": round(self.exit_y_mil, 2),
            "gap_mm": round(self.gap_mm, 2),
            "from_ground": self.from_ground,
            "to_ground": self.to_ground,
            "line_id": self.line_id,
            "detail": self.detail,
        }


@dataclass
class DomainMixingIssue:
    kind: str  # "UNIFIED_GND_ANALOG_POWER_MIX" | "DOMAIN_ZONE_OVERLAP"
    severity: str
    analog_item: str
    analog_kind: str  # "COMPONENT" | "TRACK" | "ZONE"
    power_item: str
    power_module: str
    distance_mm: float
    x_mil: float
    y_mil: float
    power_x_mil: float
    power_y_mil: float
    detail: str
    recommendation: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "severity": self.severity,
            "analog_item": self.analog_item,
            "analog_kind": self.analog_kind,
            "power_item": self.power_item,
            "power_module": self.power_module,
            "distance_mm": round(self.distance_mm, 2),
            "x_mil": round(self.x_mil, 2),
            "y_mil": round(self.y_mil, 2),
            "power_x_mil": round(self.power_x_mil, 2),
            "power_y_mil": round(self.power_y_mil, 2),
            "detail": self.detail,
            "recommendation": self.recommendation,
        }


def _comp_pads_bbox(comp: ComponentItem) -> BBox:
    if not comp.pads:
        return (comp.x - 20.0, comp.y - 20.0, comp.x + 20.0, comp.y + 20.0)
    boxes = [pad_world_aabb(p) for p in comp.pads]
    return (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )


def _segment_intersects_bbox(tr: TrackSegment, box: BBox) -> bool:
    x1, y1, x2, y2 = box
    if max(tr.x1, tr.x2) < x1 or min(tr.x1, tr.x2) > x2 or max(tr.y1, tr.y2) < y1 or min(tr.y1, tr.y2) > y2:
        return False
    # Check 4 points + center distance for fast exact-enough box crossing
    cx, cy = (x1 + x2) * 0.5, (y1 + y2) * 0.5
    if x1 <= tr.x1 <= x2 and y1 <= tr.y1 <= y2:
        return True
    if x1 <= tr.x2 <= x2 and y1 <= tr.y2 <= y2:
        return True
    radius = math.hypot(x2 - x1, y2 - y1) * 0.5
    return point_to_segment_distance(cx, cy, tr.x1, tr.y1, tr.x2, tr.y2) <= radius


def _nearest_gnd_via(
    pads: list[PadWorld],
    gnd_vias: list[ViaItem],
    *,
    within_mm: float = 3.0,
) -> tuple[float | None, int]:
    if not pads or not gnd_vias:
        return (None, 0)
    min_dists = [
        min(math.hypot(v.x - p.x, v.y - p.y) * MIL_TO_MM for p in pads)
        for v in gnd_vias
    ]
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
            return (True, ((pa.x + pb.x) * 0.5, (pa.y + pb.y) * 0.5), math.hypot(pa.x - pb.x, pa.y - pb.y) * MIL_TO_MM)
        runs = same_idx.segment_copper_runs(pa.x, pa.y, pb.x, pb.y, step_mil=5.0)
        for r in runs:
            g_mm = r.length_mil * MIL_TO_MM
            if r.net_name is None and g_mm >= gap_threshold_mm:
                return (True, ((r.start_pt[0] + r.end_pt[0]) * 0.5, (r.start_pt[1] + r.end_pt[1]) * 0.5), g_mm)
        return (False, None, 0.0)

    runs = ref_idx.segment_copper_runs(pa.x, pa.y, pb.x, pb.y, step_mil=5.0)
    for r in runs:
        g_mm = r.length_mil * MIL_TO_MM
        if r.net_name is None and g_mm >= gap_threshold_mm:
            mid = ((r.start_pt[0] + r.end_pt[0]) * 0.5, (r.start_pt[1] + r.end_pt[1]) * 0.5)
            # If same layer has continuous GND copper right across that gap, return path is bridged
            if same_idx is not None and same_idx.contains_point(mid[0], mid[1]):
                continue
            return (True, mid, g_mm)
    return (False, None, 0.0)


def audit_power_modules(
    pcb: PcbModel,
    candidates: list[PowerModuleCandidate],
    gnd_indices_by_layer: dict[int, CopperLayerIndex],
    active_layers: list[int],
    all_gnd_names: set[str],
) -> list[PowerModuleReport]:
    """Audit reference-layer GND coverage, thermal/return vias, and Cin->IC->Cout continuity."""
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
            (ref_idx.box_coverage_ratio(ind_box) * 100.0) if (ref_idx is not None and ind_box is not None)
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

        # Non-GND tracks on reference layer intruding directly under IC / inductor
        intruding: set[str] = set()
        if ref_layer is not None:
            check_boxes = [ic_box] + ([ind_box] if ind_box is not None else [])
            for tr in pcb.tracks:
                if tr.layer_id == ref_layer and tr.net_name and tr.net_name not in all_gnd_names:
                    if any(_segment_intersects_bbox(tr, bx) for bx in check_boxes):
                        intruding.add(tr.net_name)

        issues: list[GroundIssue] = []
        is_dcdc = mod.module_type == "DCDC"

        # 1. Coverage checks
        ic_err_thr, ic_warn_thr = (50.0, 80.0) if is_dcdc else (40.0, 75.0)
        if ic_cov < ic_err_thr:
            issues.append(
                GroundIssue(
                    code="LOW_REF_GND_COVERAGE",
                    severity="ERROR",
                    category="POWER_PLANE",
                    title=f"{mod.designator}({mod.model}) 参考层 GND 覆盖不足（{ic_cov:.1f}%）",
                    detail=(
                        f"{mod.module_type} 芯片 {mod.designator} 正下方参考层 L{ref_layer} GND 铜皮覆盖率仅 {ic_cov:.1f}%，"
                        + (f"发现参考层被 {', '.join(sorted(intruding))} 走线切割。" if intruding else "缺少完整地参考平面。")
                    ),
                    recommendation=(
                        f"清理 {mod.designator} 正下方 L{ref_layer} 的非地走线"
                        f"（{', '.join(sorted(intruding)) or '分割空洞'}）并补全连续 GND 铜皮。"
                    ),
                    x_mil=ic.x,
                    y_mil=ic.y,
                    layer_id=ref_layer,
                    net_name=mod.gnd_net,
                    designator=mod.designator,
                )
            )
        elif ic_cov < ic_warn_thr:
            issues.append(
                GroundIssue(
                    code="LOW_REF_GND_COVERAGE",
                    severity="WARN",
                    category="POWER_PLANE",
                    title=f"{mod.designator}({mod.model}) 参考层 GND 覆盖偏低（{ic_cov:.1f}%）",
                    detail=(
                        f"{mod.module_type} 芯片 {mod.designator} 下方 L{ref_layer} 地铜皮覆盖率为 {ic_cov:.1f}%"
                        + (f"，参考层存在 {', '.join(sorted(intruding))} 走线穿过。" if intruding else "。")
                    ),
                    recommendation=f"将 L{ref_layer} 上穿过 {mod.designator} 下方的 {', '.join(sorted(intruding)) or '非地线'} 绕避至模块外侧，恢复下方完整 GND 铜皮。",
                    x_mil=ic.x,
                    y_mil=ic.y,
                    layer_id=ref_layer,
                    net_name=mod.gnd_net,
                    designator=mod.designator,
                )
            )

        if t_cov is not None and t_cov < 85.0:
            issues.append(
                GroundIssue(
                    code="THERMAL_PAD_LOW_GND_COVERAGE",
                    severity="ERROR" if t_cov < 50.0 else "WARN",
                    category="POWER_PLANE",
                    title=f"{mod.designator} 散热焊盘下方 GND 铜皮不足（{t_cov:.1f}%）",
                    detail=f"散热焊盘 EP 下方参考层 L{ref_layer} 地铜皮覆盖率仅 {t_cov:.1f}%，影响散热与低阻抗回流。",
                    recommendation=f"在 {mod.designator} 散热焊盘区域及背面 L{ref_layer} 保持完整地铜皮并阵列打 2~4 颗散热地过孔。",
                    x_mil=ic.x,
                    y_mil=ic.y,
                    layer_id=ref_layer,
                    net_name=mod.gnd_net,
                    designator=mod.designator,
                )
            )

        if ind_comp is not None and ind_cov is not None and ind_cov < 85.0:
            issues.append(
                GroundIssue(
                    code="INDUCTOR_REF_PLANE_SPLIT",
                    severity="ERROR" if ind_cov < 50.0 else "WARN",
                    category="POWER_PLANE",
                    title=f"功率电感 {ind_comp.designator} 下方地平面被割裂（{ind_cov:.1f}%）",
                    detail=(
                        f"DCDC {mod.designator} 的功率电感 {ind_comp.designator} 下方 L{ref_layer} GND 覆盖率 {ind_cov:.1f}%"
                        + (f"，下方存在 {', '.join(sorted(intruding))} 走线穿过磁场/回流区。" if intruding else "。")
                    ),
                    recommendation=f"保持功率电感 {ind_comp.designator} 正下方参考层 GND 连续（或按高频磁屏蔽规范避开敏感信号线），勿在电感底面穿越 {', '.join(sorted(intruding)) or '信号/电源线'}。",
                    x_mil=ind_comp.x,
                    y_mil=ind_comp.y,
                    layer_id=ref_layer,
                    net_name=mod.gnd_net,
                    designator=ind_comp.designator,
                )
            )

        # 2. Ground via checks (same GND net, SMD pads)
        ic_gnd_pads = [p for p in ic.pads if p.net_name in all_gnd_names]
        target_gnd = mod.gnd_net or (ic_gnd_pads[0].net_name if ic_gnd_pads else "GND")
        same_gnd_vias = [v for v in pcb.vias if v.net_name == target_gnd]
        ic_gnd_via_mm, vias_nearby = _nearest_gnd_via(
            [p for p in ic_gnd_pads if not p.is_through_hole] or ic_gnd_pads,
            same_gnd_vias,
            within_mm=3.0,
        )
        smd_ic_gnd = [p for p in ic_gnd_pads if not p.is_through_hole]
        if smd_ic_gnd:
            via_thr = 2.5 if is_dcdc else 3.0
            if ic_gnd_via_mm is None:
                issues.append(
                    GroundIssue(
                        code="MISSING_POWER_GND_VIA",
                        severity="ERROR",
                        category="POWER_PLANE",
                        title=f"{mod.designator} 缺少同网络 {target_gnd} 回流过孔",
                        detail=f"电源芯片 {mod.designator} 接地焊盘无同网络 {target_gnd} 过孔连接参考平面。",
                        recommendation=f"紧贴 {mod.designator} GND 焊盘放置 1~2 颗 {target_gnd} 过孔直连参考地平面。",
                        x_mil=smd_ic_gnd[0].x,
                        y_mil=smd_ic_gnd[0].y,
                        layer_id=ic.layer_id,
                        net_name=target_gnd,
                        designator=mod.designator,
                    )
                )
            elif ic_gnd_via_mm > via_thr:
                issues.append(
                    GroundIssue(
                        code="FAR_POWER_GND_VIA",
                        severity="WARN",
                        category="POWER_PLANE",
                        title=f"{mod.designator} GND 过孔偏远（{ic_gnd_via_mm:.2f}mm）",
                        detail=f"{mod.designator} 接地焊盘距最近 {target_gnd} 过孔 {ic_gnd_via_mm:.2f}mm（建议 ≤ {via_thr:.1f}mm）。",
                        recommendation=f"在 {mod.designator} GND 焊盘 1.5mm 内就近补打 {target_gnd} 过孔，缩短功率地回流回路。",
                        x_mil=smd_ic_gnd[0].x,
                        y_mil=smd_ic_gnd[0].y,
                        layer_id=ic.layer_id,
                        net_name=target_gnd,
                        designator=mod.designator,
                    )
                )
            if thermal_pads and vias_nearby < 2:
                issues.append(
                    GroundIssue(
                        code="INSUFFICIENT_THERMAL_VIAS",
                        severity="WARN",
                        category="POWER_PLANE",
                        title=f"{mod.designator} 散热焊盘地过孔偏少（3mm 内仅 {vias_nearby} 颗）",
                        detail=f"{mod.designator} 具备散热焊盘但 3mm 内仅检测到 {vias_nearby} 颗 {target_gnd} 过孔。",
                        recommendation=f"在 {mod.designator} 散热焊盘区域补齐至少 2~4 颗 {target_gnd} 过孔至底层/内层地平面。",
                        x_mil=ic.x,
                        y_mil=ic.y,
                        layer_id=ic.layer_id,
                        net_name=target_gnd,
                        designator=mod.designator,
                    )
                )

        # Check input/output capacitor GND vias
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
            cvias = [v for v in pcb.vias if v.net_name == cg_pads[0].net_name]
            d_mm, _ = _nearest_gnd_via(cg_pads, cvias)
            if d_mm is not None:
                cap_dists.append(d_mm)
                if d_mm > cap_via_thr:
                    far_caps.append((cdes, d_mm, cg_pads[0]))
        cap_gnd_via_max = max(cap_dists) if cap_dists else None
        if far_caps:
            worst_c, worst_d, worst_pad = max(far_caps, key=lambda x: x[1])
            cap_summary = "、".join(f"{cd}({d:.2f}mm)" for cd, d, _ in far_caps[:4])
            issues.append(
                GroundIssue(
                    code="FAR_CAP_GND_VIA",
                    severity="WARN",
                    category="POWER_PLANE",
                    title=f"{mod.designator} 电源滤波电容地过孔偏远（最远 {worst_c} {worst_d:.2f}mm）",
                    detail=f"{mod.designator} 关联电容 {cap_summary} 的 GND 焊盘距最近同网地过孔超过 {cap_via_thr:.1f}mm，易放大高频开关回流环路。",
                    recommendation=f"在 {cap_summary} 的 GND 焊盘旁 1.5mm 内就近补打 {worst_pad.net_name} 过孔，使输入/输出电容地直接回流至地平面。",
                    x_mil=worst_pad.x,
                    y_mil=worst_pad.y,
                    layer_id=ic.layer_id,
                    net_name=worst_pad.net_name,
                    designator=worst_c,
                )
            )

        # 3. Cin GND -> IC GND -> Cout GND return continuity check
        in_gnd_pads = [
            p for cd in mod.input_caps for p in (comp_by_des[cd].pads if cd in comp_by_des else [])
            if p.net_name in all_gnd_names
        ]
        out_gnd_pads = [
            p for cd in mod.output_caps for p in (comp_by_des[cd].pads if cd in comp_by_des else [])
            if p.net_name in all_gnd_names
        ]
        in_pair = _closest_pad_pair(in_gnd_pads, ic_gnd_pads) if (in_gnd_pads and ic_gnd_pads) else None
        out_pair = _closest_pad_pair(ic_gnd_pads, out_gnd_pads) if (ic_gnd_pads and out_gnd_pads) else None
        in_to_ic_mm = in_pair[2] if in_pair is not None else None
        ic_to_out_mm = out_pair[2] if out_pair is not None else None
        return_ok = True

        # Mismatched ground net between Cin/IC/Cout without bridge check
        cap_gnd_nets = {p.net_name for p in in_gnd_pads + out_gnd_pads}
        if target_gnd and any(gn != target_gnd for gn in cap_gnd_nets):
            return_ok = False
            issues.append(
                GroundIssue(
                    code="RETURN_PATH_BROKEN",
                    severity="ERROR",
                    category="POWER_PLANE",
                    title=f"{mod.designator} 输入/输出电容与芯片地网络不一致",
                    detail=f"{mod.designator} 使用 {target_gnd}，但其滤波电容接入了不同地网络 {sorted(cap_gnd_nets)}，破坏高频电流就近回流。",
                    recommendation=f"将 {mod.designator} 与其输入/输出滤波电容统一连接至同一功率参考地（如 {target_gnd}）。",
                    x_mil=ic.x,
                    y_mil=ic.y,
                    layer_id=ic.layer_id,
                    net_name=target_gnd,
                    designator=mod.designator,
                )
            )

        for label, pair in (("输入电容→芯片地", in_pair), ("芯片地→输出电容", out_pair)):
            if pair is None:
                continue
            pa, pb, dist_mm = pair
            is_split, mid_pt, gap_mm = _corridor_has_split(pa, pb, ref_idx, same_idx, gap_threshold_mm=1.2)
            if is_split:
                return_ok = False
                mx, my = mid_pt if mid_pt is not None else ((pa.x + pb.x) * 0.5, (pa.y + pb.y) * 0.5)
                issues.append(
                    GroundIssue(
                        code="RETURN_PATH_SPLIT",
                        severity="ERROR" if is_dcdc else "WARN",
                        category="POWER_PLANE",
                        title=f"{mod.designator} {label}地回流路径被分割（缺地 {gap_mm:.2f}mm）",
                        detail=f"{pa.designator}.{pa.pad_num} 到 {pb.designator}.{pb.pad_num} 之间的回流走廊在参考层与表层均存在约 {gap_mm:.2f}mm 无地铜皮阻断。",
                        recommendation=f"清除 ({mx:.0f}, {my:.0f}) mil 附近参考层分割槽或直接在表层补铺局部 GND 铜皮连接 {pa.designator} 与 {pb.designator} 地焊盘。",
                        x_mil=mx,
                        y_mil=my,
                        layer_id=ref_layer or ic.layer_id,
                        net_name=target_gnd,
                        designator=mod.designator,
                    )
                )
            elif dist_mm > (12.0 if is_dcdc else 15.0):
                issues.append(
                    GroundIssue(
                        code="LONG_GND_RETURN_LOOP",
                        severity="WARN",
                        category="POWER_PLANE",
                        title=f"{mod.designator} {label}回流距离偏长（{dist_mm:.1f}mm）",
                        detail=f"{pa.designator} 到 {pb.designator} 地焊盘间距达 {dist_mm:.1f}mm，增大功率地环路电感。",
                        recommendation=f"将 {pa.designator} 或 {pb.designator} 移近至 8mm 内，保证输入地→芯片地→输出地紧耦合。",
                        x_mil=pa.x,
                        y_mil=pa.y,
                        layer_id=ic.layer_id,
                        net_name=target_gnd,
                        designator=mod.designator,
                    )
                )

        status = "OK"
        if any(i.severity == "ERROR" for i in issues):
            status = "ERROR"
        elif issues:
            status = "WARN"

        reports.append(
            PowerModuleReport(
                designator=mod.designator,
                model=mod.model,
                module_type=mod.module_type,
                topology=mod.topology,
                layer_id=ic.layer_id,
                ref_layer_id=ref_layer,
                bbox_mil=list(ic_box),
                inductor=mod.inductor,
                catch_diode=mod.catch_diode,
                sw_net=mod.sw_net,
                vin_net=mod.vin_net,
                vout_net=mod.vout_net,
                gnd_net=target_gnd,
                input_caps=list(mod.input_caps),
                output_caps=list(mod.output_caps),
                ic_gnd_coverage_pct=ic_cov,
                inductor_gnd_coverage_pct=ind_cov,
                thermal_pad_gnd_coverage_pct=t_cov,
                ic_gnd_via_mm=ic_gnd_via_mm,
                ic_gnd_vias_nearby=vias_nearby,
                cap_gnd_via_max_mm=cap_gnd_via_max,
                input_to_ic_gnd_mm=in_to_ic_mm,
                ic_to_output_gnd_mm=ic_to_out_mm,
                return_path_continuous=return_ok,
                ref_layer_intruding_nets=sorted(intruding),
                status=status,
                issues=issues,
            )
        )
    return reports


def _classify_signal(
    net_name: str,
    *,
    high_speed_nets: set[str],
    analog_nets: set[str],
    switching_nets: set[str],
    clock_nets: set[str],
) -> str:
    if net_name in switching_nets:
        return "SWITCHING"
    if net_name in high_speed_nets:
        return "HIGH_SPEED"
    if net_name in analog_nets:
        return "ANALOG"
    if net_name in clock_nets:
        return "CLOCK"
    return "GENERAL"


def audit_split_plane_crossings(
    pcb: PcbModel,
    gnd_indices_by_layer: dict[int, CopperLayerIndex],
    active_layers: list[int],
    all_gnd_names: set[str],
    *,
    high_speed_nets: set[str],
    analog_nets: set[str],
    switching_nets: set[str],
    clock_nets: set[str],
) -> list[SplitPlaneCrossing]:
    """Detect traces crossing distinct ground domains or reference-plane slots in exact 2D."""
    gnd_layers = set(gnd_indices_by_layer.keys())
    if not gnd_layers:
        return []

    raw_crossings: list[SplitPlaneCrossing] = []
    track_layers = sorted({tr.layer_id for tr in pcb.tracks if tr.net_name and tr.net_name not in all_gnd_names})

    for lid in track_layers:
        ref_layer = find_reference_layer(lid, active_layers, gnd_layers)
        if ref_layer is None or ref_layer not in gnd_indices_by_layer:
            continue
        ref_idx = gnd_indices_by_layer[ref_layer]
        polylines = stitch_net_tracks_to_polylines(pcb.tracks, lid, exclude_nets=all_gnd_names)

        for net_name, points, line_ids in polylines:
            runs = ref_idx.polyline_copper_runs(points, line_ids, step_mil=6.0)
            if len(runs) < 2:
                continue
            sig_cls = _classify_signal(
                net_name,
                high_speed_nets=high_speed_nets,
                analog_nets=analog_nets,
                switching_nets=switching_nets,
                clock_nets=clock_nets,
            )
            i = 0
            while i < len(runs):
                cur = runs[i]
                if cur.net_name is None:
                    i += 1
                    continue
                # Look ahead across optional single void run to next copper run
                if i + 1 < len(runs) and runs[i + 1].net_name is not None:
                    nxt = runs[i + 1]
                    if cur.net_name != nxt.net_name:
                        cx, cy = cur.end_pt
                        raw_crossings.append(
                            SplitPlaneCrossing(
                                kind="CROSS_GROUND_DOMAIN",
                                severity="ERROR",
                                net_name=net_name,
                                signal_class=sig_cls,
                                layer_id=lid,
                                ref_layer_id=ref_layer,
                                x_mil=cx,
                                y_mil=cy,
                                entry_x_mil=cx,
                                entry_y_mil=cy,
                                exit_x_mil=nxt.start_pt[0],
                                exit_y_mil=nxt.start_pt[1],
                                gap_mm=0.0,
                                from_ground=cur.net_name,
                                to_ground=nxt.net_name,
                                line_id=cur.line_id or nxt.line_id,
                                detail=f"L{lid} 网络 {net_name}({sig_cls}) 在参考层 L{ref_layer} 跨越 {cur.net_name}->{nxt.net_name} 地分界",
                            )
                        )
                    i += 1
                    continue

                if i + 2 < len(runs) and runs[i + 1].net_name is None and runs[i + 2].net_name is not None:
                    void_run = runs[i + 1]
                    nxt = runs[i + 2]
                    gap_mm = void_run.length_mil * MIL_TO_MM
                    mx, my = void_run.mid_pt
                    if cur.net_name != nxt.net_name:
                        raw_crossings.append(
                            SplitPlaneCrossing(
                                kind="CROSS_GROUND_DOMAIN",
                                severity="ERROR",
                                net_name=net_name,
                                signal_class=sig_cls,
                                layer_id=lid,
                                ref_layer_id=ref_layer,
                                x_mil=mx,
                                y_mil=my,
                                entry_x_mil=void_run.start_pt[0],
                                entry_y_mil=void_run.start_pt[1],
                                exit_x_mil=void_run.end_pt[0],
                                exit_y_mil=void_run.end_pt[1],
                                gap_mm=gap_mm,
                                from_ground=cur.net_name,
                                to_ground=nxt.net_name,
                                line_id=void_run.line_id,
                                detail=f"L{lid} 网络 {net_name}({sig_cls}) 跨越参考层 L{ref_layer} 的 {cur.net_name}/{nxt.net_name} 分割沟槽（缝宽 {gap_mm:.2f}mm）",
                            )
                        )
                    else:
                        min_gap = 0.45 if sig_cls in ("SWITCHING", "HIGH_SPEED") else (0.55 if sig_cls in ("ANALOG", "CLOCK") else 1.5)
                        if gap_mm >= min_gap:
                            kind = "SW_NODE_SPLIT_CROSSING" if sig_cls == "SWITCHING" else "REF_PLANE_SLOT_CROSSING"
                            if sig_cls == "SWITCHING":
                                sev = "ERROR"
                            elif sig_cls == "HIGH_SPEED":
                                sev = "ERROR" if gap_mm >= 0.8 else "WARN"
                            elif sig_cls in ("ANALOG", "CLOCK"):
                                sev = "ERROR" if gap_mm >= 2.0 else "WARN"
                            else:
                                sev = "ERROR" if gap_mm >= 4.0 else "WARN"
                            raw_crossings.append(
                                SplitPlaneCrossing(
                                    kind=kind,
                                    severity=sev,
                                    net_name=net_name,
                                    signal_class=sig_cls,
                                    layer_id=lid,
                                    ref_layer_id=ref_layer,
                                    x_mil=mx,
                                    y_mil=my,
                                    entry_x_mil=void_run.start_pt[0],
                                    entry_y_mil=void_run.start_pt[1],
                                    exit_x_mil=void_run.end_pt[0],
                                    exit_y_mil=void_run.end_pt[1],
                                    gap_mm=gap_mm,
                                    from_ground=cur.net_name,
                                    to_ground=nxt.net_name,
                                    line_id=void_run.line_id,
                                    detail=f"L{lid} 网络 {net_name}({sig_cls}) 跨越参考层 L{ref_layer} {cur.net_name} 铜皮分割缝（{gap_mm:.2f}mm）",
                                )
                            )
                    i += 2
                    continue
                i += 1

    # Deduplicate nearby crossings of the same (net, layer, kind) within 1.0mm keeping widest gap
    deduped: list[SplitPlaneCrossing] = []
    for item in sorted(raw_crossings, key=lambda c: -c.gap_mm):
        if any(
            d.net_name == item.net_name
            and d.layer_id == item.layer_id
            and d.kind == item.kind
            and math.hypot(d.x_mil - item.x_mil, d.y_mil - item.y_mil) < 39.37
            for d in deduped
        ):
            continue
        deduped.append(item)

    cls_rank = {"SWITCHING": 0, "HIGH_SPEED": 1, "ANALOG": 2, "CLOCK": 3, "GENERAL": 4}
    deduped.sort(
        key=lambda c: (
            0 if c.kind == "CROSS_GROUND_DOMAIN" else 1,
            0 if c.severity == "ERROR" else 1,
            cls_rank.get(c.signal_class, 9),
            -c.gap_mm,
            c.net_name,
        )
    )
    return deduped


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

    # Build noisy source primitives per DCDC module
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
                            f"{unified_note}建议重新按功能分区摆放：将 {mod.designator} 及其电感/电容收敛至供电区，{aic.designator} 等模拟器件独立布置在远端模拟区。"
                        ),
                    )
                )

    findings.sort(key=lambda f: (0 if f.severity == "ERROR" else 1, f.distance_mm, f.analog_item))
    return findings
