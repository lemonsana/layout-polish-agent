"""2D spatial obstacle grid & collision evaluator for M1 PCB silkscreen layout.

Shared single source of truth between `audit_silkscreen` and `solve_silkscreen_layout`,
covering oriented copper pads, round vias, rounded/polygonal board outlines, standalone
silkscreen `STRING` primitives, locked designators, and component body envelopes.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from layout_polish.optimizers.geometry2d import (
    SpatialHash2D,
    aabb_distance,
    aabb_intersects_aabb,
    aabb_intersects_circle,
    aabb_intersects_oriented_pad,
    aabb_overlap_area,
    box_inside_polygon,
    box_intersects_polygon,
    classify_board_polygons,
    decode_outline_polygons,
    min_box_to_polygon_edge_distance,
    pad_world_aabb,
    point_to_segment_distance,
)
from layout_polish.parser.eprj3_loader import ComponentItem, PadWorld, PcbModel, SilkscreenItem, ViaItem

BBox = tuple[float, float, float, float]
_SpatialHash2D = SpatialHash2D  # Backwards-compatible alias

_MOUNTING_HOLE_PREFIXES = ("SCREW", "MH", "HOLE", "MTG")


def is_mounting_hole_pad(pad: PadWorld) -> bool:
    """Return True if `pad` is a mechanical mounting / screw hole (NPTH or >=80 mil drill)."""
    if pad.is_through_hole:
        if max(pad.hole_width, pad.hole_height) >= 80.0 or not pad.plated:
            return True
    des_u = (pad.designator or "").strip().upper()
    if des_u.startswith(_MOUNTING_HOLE_PREFIXES) and (pad.is_through_hole or max(pad.width, pad.height) >= 80.0):
        return True
    return False


@dataclass(frozen=True)
class PadObstacle:
    label: str
    pad: PadWorld
    aabb: BBox
    extra_margin_mil: float = 0.0
    is_mounting_hole: bool = False


@dataclass(frozen=True)
class ViaObstacle:
    via_id: str
    via: ViaItem
    aabb: BBox


@dataclass(frozen=True)
class StaticSilkObstacle:
    label: str
    layer_id: int
    aabb: BBox
    source_type: str  # "STRING" | "LOCKED_DESIGNATOR"


def copper_side_for_silk_layer(silk_layer_id: int) -> int:
    """Map silkscreen layer (`3`=TopSilk, `4`=BotSilk) to copper layer (`1`=Top, `2`=Bottom)."""
    return 2 if silk_layer_id == 4 else 1


def component_body_bbox(comp: ComponentItem) -> BBox:
    """Compute component physical envelope in mil using parsed footprint outline graphics + pads."""
    boxes: list[BBox] = []
    if comp.outline_bbox is not None:
        boxes.append(comp.outline_bbox)
    elif comp.outline_graphics:
        xs: list[float] = []
        ys: list[float] = []
        for g in comp.outline_graphics:
            hw = min(max(0.0, g.width) * 0.5, 10.0)
            for px, py in g.points:
                xs.extend((px - hw, px + hw))
                ys.extend((py - hw, py + hw))
        if xs and ys:
            boxes.append((min(xs), min(ys), max(xs), max(ys)))
    for p in comp.pads:
        boxes.append(pad_world_aabb(p, 0.0))
    if boxes:
        return (
            min(b[0] for b in boxes),
            min(b[1] for b in boxes),
            max(b[2] for b in boxes),
            max(b[3] for b in boxes),
        )
    return (comp.x - 15.0, comp.y - 15.0, comp.x + 15.0, comp.y + 15.0)


class SilkscreenObstacleMap:
    """2D obstacle map indexing pads, vias, board outlines, static silk texts, and component bodies."""

    def __init__(
        self,
        pcb: PcbModel,
        *,
        pad_margin_mil: float = 2.0,
        via_margin_mil: float = 1.0,
        silk_margin_mil: float = 2.0,
        board_margin_mil: float = 8.0,
        mounting_hole_margin_mil: float = 12.0,
        use_solder_mask_expansion: bool = True,
        cell_size_mil: float = 100.0,
        locked_designators: list[SilkscreenItem] | None = None,
    ) -> None:
        self.pad_margin_mil = max(0.0, float(pad_margin_mil))
        self.via_margin_mil = max(0.0, float(via_margin_mil))
        self.silk_margin_mil = max(0.0, float(silk_margin_mil))
        self.board_margin_mil = max(0.0, float(board_margin_mil))
        self.mounting_hole_margin_mil = max(0.0, float(mounting_hole_margin_mil))
        self.use_solder_mask_expansion = bool(use_solder_mask_expansion)
        self._max_pad_extra_margin = 0.0

        self._pad_grids: dict[int, SpatialHash2D] = {
            1: SpatialHash2D(cell_size_mil),
            2: SpatialHash2D(cell_size_mil),
        }
        self._via_grid = SpatialHash2D(cell_size_mil)
        self._static_silk_grids: dict[int, SpatialHash2D] = {
            3: SpatialHash2D(cell_size_mil),
            4: SpatialHash2D(cell_size_mil),
        }
        self._body_grids: dict[int, SpatialHash2D] = {
            1: SpatialHash2D(cell_size_mil),
            2: SpatialHash2D(cell_size_mil),
        }
        self.comp_bodies: dict[str, BBox] = {}
        self.comp_sides: dict[str, int] = {}

        # Index copper pads by side (through-hole pads block both sides)
        for comp in pcb.components.values():
            body = component_body_bbox(comp)
            self.comp_bodies[comp.comp_id] = body
            c_side = 2 if comp.layer_id == 2 else 1
            self.comp_sides[comp.comp_id] = c_side
            self._body_grids[c_side].insert(body, (comp.comp_id, body))

            for pad in comp.pads:
                pbox = pad_world_aabb(pad, 0.0)
                is_mh = is_mounting_hole_pad(pad)
                solder_extra = max(0.0, float(pad.solder_mask_expansion)) if self.use_solder_mask_expansion else 0.0
                mh_extra = self.mounting_hole_margin_mil if is_mh else 0.0
                extra = solder_extra + mh_extra
                if extra > self._max_pad_extra_margin:
                    self._max_pad_extra_margin = extra
                obs = PadObstacle(
                    label=f"{comp.designator}.{pad.pad_num}" if comp.designator else pad.pad_id,
                    pad=pad,
                    aabb=pbox,
                    extra_margin_mil=extra,
                    is_mounting_hole=is_mh,
                )
                if pad.is_through_hole:
                    self._pad_grids[1].insert(pbox, obs)
                    self._pad_grids[2].insert(pbox, obs)
                elif pad.layer_id in (1, 2):
                    self._pad_grids[pad.layer_id].insert(pbox, obs)

        # Index vias (affect both top and bottom silkscreen)
        for via in pcb.vias:
            r = via.diameter * 0.5
            vbox = (via.x - r, via.y - r, via.x + r, via.y + r)
            self._via_grid.insert(vbox, ViaObstacle(via_id=via.via_id, via=via, aabb=vbox))

        # Index standalone silkscreen STRING primitives
        for st in pcb.silkscreen_texts:
            if st.layer_id in self._static_silk_grids:
                sbox = st.approx_bbox()
                obs = StaticSilkObstacle(
                    label=f"STRING({st.text[:16]})",
                    layer_id=st.layer_id,
                    aabb=sbox,
                    source_type="STRING",
                )
                self._static_silk_grids[st.layer_id].insert(sbox, obs)

        # Optionally index locked designators as immovable static silkscreen obstacles
        if locked_designators:
            for item in locked_designators:
                grid = self._static_silk_grids.get(item.layer_id)
                if grid is not None:
                    sbox = item.approx_bbox()
                    obs = StaticSilkObstacle(
                        label=item.designator,
                        layer_id=item.layer_id,
                        aabb=sbox,
                        source_type="LOCKED_DESIGNATOR",
                    )
                    grid.insert(sbox, obs)

        # Decode board outlines & inner cutouts (slots/holes)
        raw_outline_polys = decode_outline_polygons(pcb.board_outline)
        outer_polys, inferred_cutouts = classify_board_polygons(raw_outline_polys)
        explicit_cutouts = decode_outline_polygons(getattr(pcb, "board_cutouts", []))
        self.outline_polygons: list[list[tuple[float, float]]] = outer_polys
        self.cutout_polygons: list[list[tuple[float, float]]] = inferred_cutouts + explicit_cutouts
        self.outline_aabbs: list[BBox] = [
            (
                min(p[0] for p in poly),
                min(p[1] for p in poly),
                max(p[0] for p in poly),
                max(p[1] for p in poly),
            )
            for poly in self.outline_polygons
        ]
        if self.outline_aabbs:
            self.board_bbox: BBox | None = (
                min(b[0] for b in self.outline_aabbs),
                min(b[1] for b in self.outline_aabbs),
                max(b[2] for b in self.outline_aabbs),
                max(b[3] for b in self.outline_aabbs),
            )
        else:
            self.board_bbox = None

    def find_pad_overlap(
        self,
        box: BBox,
        silk_layer_id: int,
        margin: float | None = None,
    ) -> PadObstacle | None:
        m = self.pad_margin_mil if margin is None else margin
        side = copper_side_for_silk_layer(silk_layer_id)
        for obs in self._pad_grids[side].query(box, margin=m + self._max_pad_extra_margin + 1.0):
            if aabb_intersects_oriented_pad(box, obs.pad, margin=m + obs.extra_margin_mil):
                return obs
        return None

    def find_via_overlap(
        self,
        box: BBox,
        margin: float | None = None,
    ) -> ViaObstacle | None:
        m = self.via_margin_mil if margin is None else margin
        for obs in self._via_grid.query(box, margin=m + 1.0):
            if aabb_intersects_circle(box, obs.via.x, obs.via.y, obs.via.diameter * 0.5, margin=m):
                return obs
        return None

    def find_static_silk_overlap(
        self,
        box: BBox,
        silk_layer_id: int,
        margin: float | None = None,
    ) -> StaticSilkObstacle | None:
        m = self.silk_margin_mil if margin is None else margin
        grid = self._static_silk_grids.get(silk_layer_id)
        if grid is None:
            return None
        for obs in grid.query(box, margin=m + 1.0):
            if aabb_intersects_aabb(box, obs.aabb, margin=m):
                return obs
        return None

    def is_inside_board(self, box: BBox, margin: float | None = None) -> bool:
        """Return True if `box` lies completely inside board outline and outside all board cutouts."""
        if not self.outline_polygons:
            return True
        m = self.board_margin_mil if margin is None else margin
        inside_outer = False
        for poly, poly_aabb in zip(self.outline_polygons, self.outline_aabbs):
            if (
                box[0] < poly_aabb[0] + m - 1e-9
                or box[1] < poly_aabb[1] + m - 1e-9
                or box[2] > poly_aabb[2] - m + 1e-9
                or box[3] > poly_aabb[3] - m + 1e-9
            ):
                continue
            if box_inside_polygon(box, poly, margin=m):
                inside_outer = True
                break
        if not inside_outer:
            return False
        for cutout in self.cutout_polygons:
            if box_intersects_polygon(box, cutout, margin=m):
                return False
        return True

    def describe_board_violation(self, box: BBox, margin: float | None = None) -> tuple[float | None, str]:
        """Return `(edge_clearance_mil, chinese_detail)` for a box failing `is_inside_board`."""
        m = self.board_margin_mil if margin is None else margin
        if not self.outline_polygons:
            return (None, "")
        inside_raw = any(box_inside_polygon(box, poly, margin=0.0) for poly in self.outline_polygons)
        if not inside_raw:
            return (0.0, "超出板框边界")
        for cutout in self.cutout_polygons:
            if box_intersects_polygon(box, cutout, margin=0.0):
                return (0.0, "落入板内挖槽区域")
            if m > 0.0 and box_intersects_polygon(box, cutout, margin=m):
                clr = min_box_to_polygon_edge_distance(box, cutout)
                return (round(clr, 2), f"距板内挖槽仅 {clr:.1f} mil < 安全阈值 {m:.1f} mil")
        clr = min(min_box_to_polygon_edge_distance(box, poly) for poly in self.outline_polygons)
        return (round(clr, 2), f"距板框边沿仅 {clr:.1f} mil < 安全阈值 {m:.1f} mil")

    def has_static_conflict(
        self,
        box: BBox,
        silk_layer_id: int,
        *,
        pad_margin: float | None = None,
        via_margin: float | None = None,
        silk_margin: float | None = None,
        board_margin: float | None = None,
    ) -> bool:
        """Fast boolean feasibility check against board outline, pads, vias, and static silkscreen."""
        if not self.is_inside_board(box, margin=board_margin):
            return True
        if self.find_pad_overlap(box, silk_layer_id, margin=pad_margin) is not None:
            return True
        if self.find_via_overlap(box, margin=via_margin) is not None:
            return True
        if self.find_static_silk_overlap(box, silk_layer_id, margin=silk_margin) is not None:
            return True
        return False

    def static_conflict_reason(self, box: BBox, silk_layer_id: int) -> str | None:
        """Return a human-readable description of the first static obstacle blocking `box`, or None."""
        if not self.is_inside_board(box):
            _, detail = self.describe_board_violation(box)
            return detail or "超出板框边界"
        pad_hit = self.find_pad_overlap(box, silk_layer_id)
        if pad_hit is not None:
            return f"压焊盘 {pad_hit.label}"
        via_hit = self.find_via_overlap(box)
        if via_hit is not None:
            return f"压过孔 {via_hit.via_id}"
        silk_hit = self.find_static_silk_overlap(box, silk_layer_id)
        if silk_hit is not None:
            return f"与固定丝印 {silk_hit.label} 重叠"
        return None

    def estimate_static_clearance(
        self,
        box: BBox,
        silk_layer_id: int,
        cap_mil: float = 14.0,
    ) -> float:
        """Estimate minimum edge clearance (mil, capped at `cap_mil`) to nearby static obstacles."""
        best = cap_mil
        side = copper_side_for_silk_layer(silk_layer_id)

        for obs in self._pad_grids[side].query(box, margin=cap_mil + self._max_pad_extra_margin):
            d = max(0.0, aabb_distance(box, obs.aabb) - obs.extra_margin_mil)
            if d < best:
                best = d
                if best <= 0.0:
                    return 0.0

        for obs in self._via_grid.query(box, margin=cap_mil):
            px = max(box[0], min(obs.via.x, box[2]))
            py = max(box[1], min(obs.via.y, box[3]))
            d = max(0.0, math.hypot(obs.via.x - px, obs.via.y - py) - obs.via.diameter * 0.5)
            if d < best:
                best = d
                if best <= 0.0:
                    return 0.0

        sgrid = self._static_silk_grids.get(silk_layer_id)
        if sgrid is not None:
            for obs in sgrid.query(box, margin=cap_mil):
                d = aabb_distance(box, obs.aabb)
                if d < best:
                    best = d
                    if best <= 0.0:
                        return 0.0

        # Distance from box corners to board outline & cutout edges
        if self.outline_polygons or self.cutout_polygons:
            x1, y1, x2, y2 = box
            for poly in self.outline_polygons + self.cutout_polygons:
                n = len(poly)
                for i in range(n):
                    ax, ay = poly[i]
                    bx, by = poly[(i + 1) % n]
                    if (
                        max(ax, bx) < x1 - best
                        or min(ax, bx) > x2 + best
                        or max(ay, by) < y1 - best
                        or min(ay, by) > y2 + best
                    ):
                        continue
                    for cx, cy in ((x1, y1), (x2, y1), (x2, y2), (x1, y2)):
                        d = point_to_segment_distance(cx, cy, ax, ay, bx, by)
                        if d < best:
                            best = d
        return best

    def body_and_ambiguity_metrics(
        self,
        box: BBox,
        own_comp_id: str,
        silk_layer_id: int,
        search_radius: float = 160.0,
    ) -> tuple[float, float, float]:
        """Return `(own_body_overlap_ratio, other_body_overlap_ratio, nearest_other_comp_dist)`."""
        box_area = max((box[2] - box[0]) * (box[3] - box[1]), 1e-6)
        own_body = self.comp_bodies.get(own_comp_id)
        own_ov = aabb_overlap_area(box, own_body, 0.0) / box_area if own_body is not None else 0.0

        other_ov_area = 0.0
        nearest_other = float("inf")
        side = copper_side_for_silk_layer(silk_layer_id)
        for cid, cbody in self._body_grids[side].query(box, margin=search_radius):
            if cid == own_comp_id:
                continue
            ov = aabb_overlap_area(box, cbody, 0.0)
            if ov > 0.0:
                other_ov_area += ov
                nearest_other = 0.0
            else:
                d = aabb_distance(box, cbody)
                if d < nearest_other:
                    nearest_other = d
        return (own_ov, min(1.0, other_ov_area / box_area), nearest_other)
