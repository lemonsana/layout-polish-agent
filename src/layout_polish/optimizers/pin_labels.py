"""M1: Collision-free header/interface functional pin silkscreen generator & safe writeback.

Combines `.esch2` + AI semantic pin labels (`agent/pin_semantics.py`) with the shared
`SilkscreenObstacleMap` 2D obstacle grid and `Epcb2Writer` (snapshot backup + LF output +
`lceda-pro format validate` zero-new-ERROR gate) to place crisp, readable `STRING` pin
labels (`GND`, `3V3`, `SWDIO`, `SWCLK`, `SCL`, `SDA`, `TX`, `RX`, ...) without touching
pads, board edges, or existing silkscreen.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from layout_polish.agent.llm_client import ModelEndpoint
from layout_polish.agent.pin_semantics import (
    HeaderLabelPlan,
    PinLabelPlan,
    infer_header_pin_labels,
)
from layout_polish.bridge.lceda_cli import LcedaCli
from layout_polish.optimizers.canvas_ops import build_pin_labels_canvas_ops
from layout_polish.optimizers.geometry2d import aabb_intersects_aabb, pad_world_aabb
from layout_polish.optimizers.silkscreen_grid import BBox, SilkscreenObstacleMap
from layout_polish.parser.epcb2_writer import Epcb2Writer, WriteBackResult
from layout_polish.parser.eprj3_loader import (
    ComponentItem,
    PadWorld,
    PcbModel,
    SilkscreenItem,
    anchor_for_bbox_center,
    estimate_text_size,
    load_pcb_file,
    silkscreen_bbox_for_pose,
)
from layout_polish.parser.esch2_loader import SchematicModel


@dataclass
class PlacedPinLabel:
    designator: str
    pin_number: str
    net_name: str
    label: str
    layer_id: int
    x: float
    y: float
    angle: float
    font_size: float
    stroke_width: float
    clearance_mil: float
    dist_to_pad_mil: float
    source: str
    confidence: float
    reason: str
    string_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "designator": self.designator,
            "pin_number": self.pin_number,
            "net_name": self.net_name,
            "label": self.label,
            "layerId": self.layer_id,
            "x_mil": round(self.x, 3),
            "y_mil": round(self.y, 3),
            "angle_deg": round(self.angle, 1),
            "fontSize_mil": round(self.font_size, 3),
            "strokeWidth_mil": round(self.stroke_width, 3),
            "clearance_mil": round(self.clearance_mil, 2),
            "dist_to_pad_mil": round(self.dist_to_pad_mil, 2),
            "source": self.source,
            "confidence": round(self.confidence, 2),
            "reason": self.reason,
            "string_id": self.string_id,
        }


@dataclass
class SkippedPinLabel:
    designator: str
    pin_number: str
    net_name: str
    label: str
    reason_code: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "designator": self.designator,
            "pin_number": self.pin_number,
            "net_name": self.net_name,
            "label": self.label,
            "reason_code": self.reason_code,
            "detail": self.detail,
        }


@dataclass
class PinLabelReport:
    pcb_path: str
    dry_run: bool
    semantic_source: str
    headers: list[dict[str, Any]] = field(default_factory=list)
    placed: list[PlacedPinLabel] = field(default_factory=list)
    skipped: list[SkippedPinLabel] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    writeback: WriteBackResult | None = None

    def to_dict(self) -> dict[str, Any]:
        total_pins = len(self.placed) + len(self.skipped)
        return {
            "pcb_path": self.pcb_path,
            "dry_run": self.dry_run,
            "semantic_source": self.semantic_source,
            "summary": {
                "header_count": len(self.headers),
                "total_target_pins": total_pins,
                "placed_count": len(self.placed),
                "skipped_count": len(self.skipped),
                "placement_rate_pct": round((len(self.placed) * 100.0 / total_pins), 2) if total_pins else 100.0,
                "skip_reasons": dict(Counter(s.reason_code for s in self.skipped)),
            },
            "headers": self.headers,
            "placed": [p.to_dict() for p in self.placed],
            "skipped": [s.to_dict() for s in self.skipped],
            "notices": self.notices,
            "canvas_ops": build_pin_labels_canvas_ops(self.placed),
            "writeback": self.writeback.to_dict() if self.writeback is not None else None,
        }


def _silk_layer_for_comp(comp: ComponentItem) -> int:
    return 4 if comp.layer_id == 2 else 3


def _build_string_record(label: PlacedPinLabel) -> dict[str, Any]:
    """Construct a schema-valid `TPcbString` record per official `lceda-pro doc format`."""
    return {
        "partitionId": "",
        "groupId": 0,
        "layerId": label.layer_id,
        "x": round(label.x, 4),
        "y": round(label.y, 4),
        "text": label.label,
        "fontFamily": "Arial",
        "fontSize": round(label.font_size, 4),
        "strokeWidth": round(label.stroke_width, 4),
        "bold": 0,
        "italic": 0,
        "origin": "LEFT_BOTTOM",
        "angle": round(label.angle, 4),
        "reverse": False,
        "expansion": 0,
        "mirror": bool(label.layer_id == 4),
        "locked": False,
        "zIndex": -1,
        "specialColor": None,
    }


def _already_labeled_nearby(
    pcb: PcbModel,
    text: str,
    layer_id: int,
    px: float,
    py: float,
    radius_mil: float = 150.0,
) -> bool:
    target_u = text.strip().upper()
    for st in pcb.silkscreen_texts:
        if st.layer_id != layer_id:
            continue
        if st.text.strip().upper() != target_u:
            continue
        box = st.approx_bbox()
        cx = (box[0] + box[2]) * 0.5
        cy = (box[1] + box[3]) * 0.5
        if math.hypot(cx - px, cy - py) <= radius_mil:
            return True
    return False


def _header_geometry(comp: ComponentItem) -> tuple[bool, bool, float, float, BBox]:
    """Analyze header pad geometry.

    Returns `(is_horizontal, is_dual_row, mid_x, mid_y, body_bbox)`.
    """
    boxes = [pad_world_aabb(p, 0.0) for p in comp.pads]
    bx1 = min(b[0] for b in boxes)
    by1 = min(b[1] for b in boxes)
    bx2 = max(b[2] for b in boxes)
    by2 = max(b[3] for b in boxes)
    xs = sorted(p.x for p in comp.pads)
    ys = sorted(p.y for p in comp.pads)
    span_x = xs[-1] - xs[0] if xs else 0.0
    span_y = ys[-1] - ys[0] if ys else 0.0
    is_horizontal = span_x >= span_y
    cross_span = span_y if is_horizontal else span_x
    is_dual_row = cross_span >= 55.0
    mid_x = (xs[0] + xs[-1]) * 0.5 if xs else comp.x
    mid_y = (ys[0] + ys[-1]) * 0.5 if ys else comp.y
    return is_horizontal, is_dual_row, mid_x, mid_y, (bx1, by1, bx2, by2)


def _pose_is_clear(
    box: BBox,
    layer_id: int,
    obs_map: SilkscreenObstacleMap,
    placed_boxes: list[BBox],
    silk_margin_mil: float,
) -> bool:
    if obs_map.has_static_conflict(box, layer_id):
        return False
    for pb in placed_boxes:
        if aabb_intersects_aabb(box, pb, margin=silk_margin_mil):
            return False
    return True


def _candidate_poses_for_pin(
    pad: PadWorld,
    label_text: str,
    layer_id: int,
    is_horizontal: bool,
    preferred_side: int,  # +1 or -1 along perpendicular axis
    body_bbox: BBox,
    font_sizes: list[float],
    stroke_width: float,
    pad_margin_mil: float,
) -> list[tuple[float, float, float, float, float, BBox]]:
    """Generate ordered `(x, y, angle, font_size, dist_to_pad, bbox)` candidates for one pin."""
    mirror = layer_id == 4
    pad_box = pad_world_aabb(pad, 0.0)
    pad_hx = (pad_box[2] - pad_box[0]) * 0.5
    pad_hy = (pad_box[3] - pad_box[1]) * 0.5
    primary_angle = 90.0 if is_horizontal else 0.0
    secondary_angle = 0.0 if is_horizontal else 90.0

    sides = [preferred_side, -preferred_side]
    out: list[tuple[float, float, float, float, float, BBox]] = []

    # Tier 1 & 2: Preferred side first (then opposite side), primary angle then secondary angle
    for side in sides:
        for angle in (primary_angle, secondary_angle):
            for fs in font_sizes:
                tw, th = estimate_text_size(label_text, fs)
                box_w = (th if angle == 90.0 else tw) + stroke_width
                box_h = (tw if angle == 90.0 else th) + stroke_width
                half_perp = (box_h * 0.5) if is_horizontal else (box_w * 0.5)
                pad_half_perp = pad_hy if is_horizontal else pad_hx
                # Outward distance from pad center to text center
                base_out = pad_half_perp + pad_margin_mil + half_perp + 4.0
                # Also test stepping outside the full header body when on the opposite side of dual-row
                body_edge = (
                    (body_bbox[3] - pad.y if side > 0 else pad.y - body_bbox[1])
                    if is_horizontal
                    else (body_bbox[2] - pad.x if side > 0 else pad.x - body_bbox[0])
                )
                extra_tier = max(base_out, body_edge + pad_margin_mil + half_perp + 6.0)
                out_offsets = [
                    base_out,
                    base_out + 10.0,
                    base_out + 22.0,
                    base_out + 38.0,
                    extra_tier,
                    extra_tier + 18.0,
                    extra_tier + 38.0,
                    extra_tier + 62.0,
                    extra_tier + 90.0,
                    extra_tier + 122.0,
                    extra_tier + 156.0,
                ]
                lateral_shifts = (0.0, 12.0, -12.0, 26.0, -26.0, 42.0, -42.0, 60.0, -60.0)
                for off in out_offsets:
                    for lat in lateral_shifts:
                        if is_horizontal:
                            cx = pad.x + lat
                            cy = pad.y + side * off
                        else:
                            cx = pad.x + side * off
                            cy = pad.y + lat
                        ax, ay = anchor_for_bbox_center(cx, cy, label_text, angle, fs, origin="LEFT_BOTTOM", mirror=mirror)
                        box = silkscreen_bbox_for_pose(
                            label_text,
                            ax,
                            ay,
                            angle,
                            fs,
                            origin="LEFT_BOTTOM",
                            mirror=mirror,
                            stroke_width=stroke_width,
                        )
                        dist = math.hypot(cx - pad.x, cy - pad.y)
                        out.append((ax, ay, angle, fs, dist, box))
    return out


def _choose_best_single_row_side(
    comp: ComponentItem,
    plan: HeaderLabelPlan,
    pad_map: dict[str, PadWorld],
    layer_id: int,
    is_horizontal: bool,
    body_bbox: BBox,
    obs_map: SilkscreenObstacleMap,
    placed_boxes: list[BBox],
    font_size: float,
    stroke_width: float,
    pad_margin_mil: float,
    silk_margin_mil: float,
) -> int:
    """Evaluate `+1` vs `-1` perpendicular sides for a single-row header so all pins align on one clean side."""
    best_side = 1
    best_score = (-1, -1.0)
    mirror = layer_id == 4
    primary_angle = 90.0 if is_horizontal else 0.0

    for side in (1, -1):
        sim_placed = list(placed_boxes)
        ok_cnt = 0
        total_clr = 0.0
        for pplan in plan.pin_plans:
            pad = pad_map.get(pplan.pin_number)
            if pad is None or not pplan.label:
                continue
            tw, th = estimate_text_size(pplan.label, font_size)
            box_w = (th if primary_angle == 90.0 else tw) + stroke_width
            box_h = (tw if primary_angle == 90.0 else th) + stroke_width
            pad_box = pad_world_aabb(pad, 0.0)
            pad_half = ((pad_box[3] - pad_box[1]) * 0.5) if is_horizontal else ((pad_box[2] - pad_box[0]) * 0.5)
            half_perp = (box_h * 0.5) if is_horizontal else (box_w * 0.5)
            for delta in (4.0, 14.0, 28.0, 46.0):
                off = pad_half + pad_margin_mil + half_perp + delta
                cx = pad.x if is_horizontal else pad.x + side * off
                cy = (pad.y + side * off) if is_horizontal else pad.y
                ax, ay = anchor_for_bbox_center(cx, cy, pplan.label, primary_angle, font_size, origin="LEFT_BOTTOM", mirror=mirror)
                box = silkscreen_bbox_for_pose(
                    pplan.label, ax, ay, primary_angle, font_size, origin="LEFT_BOTTOM", mirror=mirror, stroke_width=stroke_width
                )
                if _pose_is_clear(box, layer_id, obs_map, sim_placed, silk_margin_mil):
                    ok_cnt += 1
                    total_clr += obs_map.estimate_static_clearance(box, layer_id, cap_mil=16.0)
                    sim_placed.append(box)
                    break
        score = (ok_cnt, round(total_clr, 3))
        if score > best_score:
            best_score = score
            best_side = side
    return best_side


def generate_pin_labels(
    pcb: PcbModel | str | Path,
    schematic: SchematicModel | None = None,
    *,
    designators: list[str] | None = None,
    endpoint: ModelEndpoint | None = None,
    timeout: int = 35,
    font_size_mil: float = 35.0,
    min_font_size_mil: float = 31.5,
    stroke_width_mil: float = 6.0,
    pad_margin_mil: float = 2.0,
    silk_margin_mil: float = 2.0,
    board_margin_mil: float = 8.0,
    skip_existing: bool = True,
    dry_run: bool = False,
    validate: bool = True,
    allow_preexisting_errors: bool = True,
    allow_active_session: bool = False,
    backup_dir: str | Path | None = None,
    cli: LcedaCli | None = None,
    lceda_bin: str | None = None,
) -> PinLabelReport:
    """Generate collision-free silkscreen pin labels for headers/interfaces and safely write back."""
    model = load_pcb_file(Path(pcb)) if isinstance(pcb, (str, Path)) else pcb
    sem_res = infer_header_pin_labels(model, schematic, designators=designators, endpoint=endpoint, timeout=timeout)

    # Treat ALL existing visible component designators as fixed obstacles so new STRING labels never overlap them
    existing_designators: list[SilkscreenItem] = [
        c.silkscreen
        for c in model.components.values()
        if c.silkscreen is not None and c.silkscreen.visible and c.silkscreen.designator
    ]
    obs_map = SilkscreenObstacleMap(
        model,
        pad_margin_mil=pad_margin_mil,
        silk_margin_mil=silk_margin_mil,
        board_margin_mil=board_margin_mil,
        locked_designators=existing_designators,
    )

    comp_by_des = {c.designator: c for c in model.components.values() if c.designator}
    placed_boxes_by_layer: dict[int, list[BBox]] = {3: [], 4: []}
    placed: list[PlacedPinLabel] = []
    skipped: list[SkippedPinLabel] = []

    fs_primary = max(float(font_size_mil), float(min_font_size_mil))
    fs_min = max(31.5, float(min_font_size_mil))
    font_sizes = [fs_primary] if abs(fs_primary - fs_min) < 0.5 else [fs_primary, fs_min]
    stroke_w = max(5.5, float(stroke_width_mil))

    for hplan in sem_res.headers:
        comp = comp_by_des.get(hplan.designator)
        if comp is None or not comp.pads:
            for pplan in hplan.pin_plans:
                skipped.append(
                    SkippedPinLabel(
                        designator=hplan.designator,
                        pin_number=pplan.pin_number,
                        net_name=pplan.net_name,
                        label=pplan.label,
                        reason_code="COMPONENT_NOT_IN_PCB",
                        detail=f"PCB 中未找到位号 {hplan.designator} 或其焊盘数据",
                    )
                )
            continue

        layer_id = _silk_layer_for_comp(comp)
        pad_map: dict[str, PadWorld] = {}
        for pad in comp.pads:
            if pad.pad_num not in pad_map:
                pad_map[pad.pad_num] = pad

        is_horizontal, is_dual_row, mid_x, mid_y, body_bbox = _header_geometry(comp)
        row_side = 1
        if not is_dual_row:
            row_side = _choose_best_single_row_side(
                comp,
                hplan,
                pad_map,
                layer_id,
                is_horizontal,
                body_bbox,
                obs_map,
                placed_boxes_by_layer[layer_id],
                fs_primary,
                stroke_w,
                pad_margin_mil,
                silk_margin_mil,
            )

        for pplan in hplan.pin_plans:
            pad = pad_map.get(pplan.pin_number)
            if pad is None:
                skipped.append(
                    SkippedPinLabel(
                        designator=hplan.designator,
                        pin_number=pplan.pin_number,
                        net_name=pplan.net_name,
                        label=pplan.label,
                        reason_code="NO_PAD_FOUND",
                        detail=f"未在 {hplan.designator} 中找到引脚 {pplan.pin_number} 对应焊盘",
                    )
                )
                continue
            if not pplan.label:
                skipped.append(
                    SkippedPinLabel(
                        designator=hplan.designator,
                        pin_number=pplan.pin_number,
                        net_name=pplan.net_name,
                        label="",
                        reason_code="EMPTY_LABEL",
                        detail="未生成有效丝印标签文本",
                    )
                )
                continue
            dedup_radius = 340.0 if is_dual_row else 240.0
            if skip_existing and _already_labeled_nearby(model, pplan.label, layer_id, pad.x, pad.y, radius_mil=dedup_radius):
                skipped.append(
                    SkippedPinLabel(
                        designator=hplan.designator,
                        pin_number=pplan.pin_number,
                        net_name=pplan.net_name,
                        label=pplan.label,
                        reason_code="ALREADY_LABELED",
                        detail=f"焊盘 {hplan.designator}.{pplan.pin_number} 附近已存在相同丝印标签 {pplan.label}",
                    )
                )
                continue

            if is_dual_row:
                pref_side = (1 if pad.y >= mid_y else -1) if is_horizontal else (1 if pad.x >= mid_x else -1)
            else:
                pref_side = row_side

            candidates = _candidate_poses_for_pin(
                pad=pad,
                label_text=pplan.label,
                layer_id=layer_id,
                is_horizontal=is_horizontal,
                preferred_side=pref_side,
                body_bbox=body_bbox,
                font_sizes=font_sizes,
                stroke_width=stroke_w,
                pad_margin_mil=pad_margin_mil,
            )

            chosen: tuple[float, float, float, float, float, BBox] | None = None
            for cand in candidates:
                if _pose_is_clear(cand[5], layer_id, obs_map, placed_boxes_by_layer[layer_id], silk_margin_mil):
                    chosen = cand
                    break

            if chosen is None:
                # Diagnose the primary blocking reason for transparent reporting
                sample_box = candidates[0][5] if candidates else pad_world_aabb(pad, 0.0)
                block_reason = obs_map.static_conflict_reason(sample_box, layer_id) or "相邻引脚丝印密集无空位"
                skipped.append(
                    SkippedPinLabel(
                        designator=hplan.designator,
                        pin_number=pplan.pin_number,
                        net_name=pplan.net_name,
                        label=pplan.label,
                        reason_code="NO_COLLISION_FREE_SLOT",
                        detail=f"引脚 {hplan.designator}.{pplan.pin_number}({pplan.label}) 周边无无碰撞空位：{block_reason}",
                    )
                )
                continue

            ax, ay, ang, fs, dist, box = chosen
            clr = obs_map.estimate_static_clearance(box, layer_id, cap_mil=20.0)
            placed_boxes_by_layer[layer_id].append(box)
            placed.append(
                PlacedPinLabel(
                    designator=hplan.designator,
                    pin_number=pplan.pin_number,
                    net_name=pplan.net_name,
                    label=pplan.label,
                    layer_id=layer_id,
                    x=ax,
                    y=ay,
                    angle=ang,
                    font_size=fs,
                    stroke_width=stroke_w,
                    clearance_mil=clr,
                    dist_to_pad_mil=dist,
                    source=pplan.source,
                    confidence=pplan.confidence,
                    reason=pplan.reason,
                )
            )

    writeback_res: WriteBackResult | None = None
    if not dry_run and placed:
        writer = Epcb2Writer(model.pcb_path)
        for item in placed:
            elem_id, _ticket = writer.add_record("STRING", _build_string_record(item))
            item.string_id = elem_id
        writeback_res = writer.commit(
            backup_dir=backup_dir,
            validate=validate,
            lenient=True,
            allow_preexisting_errors=allow_preexisting_errors,
            allow_active_session=allow_active_session,
            cli=cli,
            lceda_bin=lceda_bin,
        )

    return PinLabelReport(
        pcb_path=str(model.pcb_path),
        dry_run=dry_run,
        semantic_source=sem_res.source,
        headers=[h.to_dict() for h in sem_res.headers],
        placed=placed,
        skipped=skipped,
        notices=list(sem_res.notices),
        writeback=writeback_res,
    )
