"""2D spatial obstacle grid & collision evaluator for M1 PCB silkscreen layout.

Shared single source of truth between `audit_silkscreen` and `solve_silkscreen_layout`,
covering oriented copper pads (including solder mask expansion and mounting holes),
rounded/polygonal board outlines & cutouts, standalone silkscreen `STRING` primitives,
locked designators, and component body envelopes (small vias are intentionally excluded).
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from layout_polish.optimizers.geometry2d import (
    aabb_distance,
    aabb_intersects_aabb,
    aabb_intersects_oriented_pad,
    aabb_overlap_area,
    box_inside_polygon,
    box_intersects_polygon,
    classify_board_polygons,
    decode_outline_polygons,
    is_axis_aligned_rect,
    min_box_to_polygon_edge_distance,
    pad_world_aabb,
    point_to_segment_distance,
    polygon_bbox,
    polygon_edges,
)
from layout_polish.parser.eprj3_loader import ComponentItem, PadWorld, PcbModel, SilkscreenItem

BBox = tuple[float, float, float, float]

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
    """2D obstacle map indexing pads, board outlines, static silk texts, and component bodies."""

    def __init__(
        self,
        pcb: PcbModel,
        *,
        pad_margin_mil: float = 2.0,
        silk_margin_mil: float = 2.0,
        board_margin_mil: float = 8.0,
        mounting_hole_margin_mil: float = 12.0,
        use_solder_mask_expansion: bool = True,
        cell_size_mil: float = 100.0,
        locked_designators: list[SilkscreenItem] | None = None,
    ) -> None:
        self.pad_margin_mil = max(0.0, float(pad_margin_mil))
        self.silk_margin_mil = max(0.0, float(silk_margin_mil))
        self.board_margin_mil = max(0.0, float(board_margin_mil))
        self.mounting_hole_margin_mil = max(0.0, float(mounting_hole_margin_mil))
        self.use_solder_mask_expansion = bool(use_solder_mask_expansion)
        self._max_pad_extra_margin = 0.0

        # Flat inline cell caches (no `items[idx]` indirection, no `aabb_overlap_area` call overhead).
        # (The parallel SpatialHash2D grids that used to be built here were
        # never queried -- every lookup goes through these flat caches --
        # so they were removed; stage3 dead-grid finding.)
        self._cell_size = max(10.0, float(cell_size_mil))
        self._inv_cell = 1.0 / self._cell_size
        # Pad entries carry precomputed axis-aligned half extents
        # (hx, hy) for pads at a multiple of 90 degrees, else None:
        # find_pad_overlap then decides those with the exact same
        # arithmetic as aabb_intersects_oriented_pad's axis-aligned
        # branch, without the angle modulo / SAT call per candidate.
        self._pad_flat: dict[int, dict[tuple[int, int], list[tuple[float, float, float, float, PadObstacle, tuple[float, float] | None]]]] = {
            1: {},
            2: {},
        }
        self._silk_flat: dict[int, dict[tuple[int, int], list[tuple[float, float, float, float, StaticSilkObstacle]]]] = {
            3: {},
            4: {},
        }
        self._body_flat: dict[int, dict[tuple[int, int], list[tuple[float, float, float, float, str]]]] = {
            1: {},
            2: {},
        }
        self.comp_bodies: dict[str, BBox] = {}
        self.comp_sides: dict[str, int] = {}

        inv_cs = self._inv_cell
        floor = math.floor

        def _insert_flat(grid: dict[tuple[int, int], list[Any]], bb: BBox, entry: Any) -> None:
            gx1 = floor(bb[0] * inv_cs)
            gy1 = floor(bb[1] * inv_cs)
            gx2 = floor(bb[2] * inv_cs)
            gy2 = floor(bb[3] * inv_cs)
            for gx in range(gx1, gx2 + 1):
                for gy in range(gy1, gy2 + 1):
                    ck = (gx, gy)
                    bkt = grid.get(ck)
                    if bkt is None:
                        grid[ck] = [entry]
                    else:
                        bkt.append(entry)

        # Index copper pads by side (through-hole pads block both sides)
        for comp in pcb.components.values():
            body = component_body_bbox(comp)
            self.comp_bodies[comp.comp_id] = body
            c_side = 2 if comp.layer_id == 2 else 1
            self.comp_sides[comp.comp_id] = c_side
            b_entry = (body[0], body[1], body[2], body[3], comp.comp_id)
            _insert_flat(self._body_flat[c_side], body, b_entry)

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
                ang = pad.angle % 360.0
                if ang <= 1e-9 or ang >= 360.0 - 1e-9 or abs(ang - 180.0) <= 1e-9:
                    axis_half: tuple[float, float] | None = (
                        pad.width * 0.5, pad.height * 0.5)
                elif abs(ang - 90.0) <= 1e-9 or abs(ang - 270.0) <= 1e-9:
                    axis_half = (pad.height * 0.5, pad.width * 0.5)
                else:
                    axis_half = None
                p_entry = (pbox[0], pbox[1], pbox[2], pbox[3], obs, axis_half)
                if pad.is_through_hole:
                    _insert_flat(self._pad_flat[1], pbox, p_entry)
                    _insert_flat(self._pad_flat[2], pbox, p_entry)
                elif pad.layer_id in (1, 2):
                    _insert_flat(self._pad_flat[pad.layer_id], pbox, p_entry)

        # Index standalone silkscreen STRING primitives
        for st in pcb.silkscreen_texts:
            if st.layer_id in self._silk_flat:
                sbox = st.approx_bbox()
                obs = StaticSilkObstacle(
                    label=f"STRING({st.text[:16]})",
                    layer_id=st.layer_id,
                    aabb=sbox,
                    source_type="STRING",
                )
                _insert_flat(self._silk_flat[st.layer_id], sbox, (sbox[0], sbox[1], sbox[2], sbox[3], obs))

        # Optionally index locked designators as immovable static silkscreen obstacles
        if locked_designators:
            for item in locked_designators:
                if item.layer_id in self._silk_flat:
                    sbox = item.approx_bbox()
                    obs = StaticSilkObstacle(
                        label=item.designator,
                        layer_id=item.layer_id,
                        aabb=sbox,
                        source_type="LOCKED_DESIGNATOR",
                    )
                    _insert_flat(self._silk_flat[item.layer_id], sbox, (sbox[0], sbox[1], sbox[2], sbox[3], obs))

        # Decode board outlines & inner cutouts (slots/holes)
        raw_outline_polys = decode_outline_polygons(pcb.board_outline)
        outer_polys, inferred_cutouts = classify_board_polygons(raw_outline_polys)
        explicit_cutouts = decode_outline_polygons(getattr(pcb, "board_cutouts", []))
        self.outline_polygons: list[list[tuple[float, float]]] = outer_polys
        self.cutout_polygons: list[list[tuple[float, float]]] = inferred_cutouts + explicit_cutouts
        self.outline_aabbs: list[BBox] = [
            polygon_bbox(poly) for poly in self.outline_polygons
        ]
        self.cutout_aabbs: list[BBox] = [
            polygon_bbox(poly) for poly in self.cutout_polygons
        ]
        # Precomputed polygon edges (endpoints + per-edge min/max) so the
        # per-candidate board checks never re-derive them (stage3).
        self._outline_edges = [polygon_edges(poly) for poly in self.outline_polygons]
        self._cutout_edges = [polygon_edges(poly) for poly in self.cutout_polygons]
        # Exact fast-path metadata: axis-aligned rectangular outlines and an
        # inscribed safe box for rounded-rect / chamfered PCB outlines so
        # interior silkscreen candidates pass `is_inside_board` in O(1).
        self._outline_aa_rects: list[BBox | None] = [
            is_axis_aligned_rect(poly) for poly in self.outline_polygons
        ]
        self._outline_inscribed_rects: list[BBox | None] = [
            self._compute_inscribed_safe_rect(poly, bb, aa)
            for poly, bb, aa in zip(self.outline_polygons, self.outline_aabbs, self._outline_aa_rects)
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

    @staticmethod
    def _compute_inscribed_safe_rect(
        poly: list[tuple[float, float]],
        bb: BBox,
        aa: BBox | None,
    ) -> BBox | None:
        if aa is not None:
            return aa
        # If every vertex lies near the outer bbox sides (typical rounded-rect PCB),
        # shrink each side inward past the corner-arc inset to get a strictly
        # interior safe rectangle (verified once at init).
        bx1, by1, bx2, by2 = bb
        bw, bh = bx2 - bx1, by2 - by1
        if bw <= 0.0 or bh <= 0.0:
            return None
        # Compute maximum corner inset from the bbox corners for vertices inside corner bands
        max_inset = 0.0
        half_w, half_h = bw * 0.45, bh * 0.45
        for vx, vy in poly:
            dx = min(vx - bx1, bx2 - vx)
            dy = min(vy - by1, by2 - vy)
            if dx > 1e-4 and dy > 1e-4:
                if dx > half_w or dy > half_h:
                    return None
                inset = max(dx, dy)
                if inset > max_inset:
                    max_inset = inset
        if max_inset <= 0.0 or max_inset * 2.0 >= min(bw, bh) * 0.9:
            return None
        cand = (bx1 + max_inset, by1 + max_inset, bx2 - max_inset, by2 - max_inset)
        if cand[2] > cand[0] and cand[3] > cand[1] and box_inside_polygon(cand, poly, margin=0.0):
            return cand
        return None

    def find_pad_overlap(
        self,
        box: BBox,
        silk_layer_id: int,
        margin: float | None = None,
    ) -> PadObstacle | None:
        m = self.pad_margin_mil if margin is None else margin
        side = 2 if silk_layer_id == 4 else 1
        qm = m + self._max_pad_extra_margin + 1.0
        qx1, qy1, qx2, qy2 = box[0] - qm, box[1] - qm, box[2] + qm, box[3] + qm
        inv_cs = self._inv_cell
        floor = math.floor
        cx1, cy1, cx2, cy2 = floor(qx1 * inv_cs), floor(qy1 * inv_cs), floor(qx2 * inv_cs), floor(qy2 * inv_cs)
        grid = self._pad_flat[side]
        if cx1 == cx2 and cy1 == cy2:
            bucket = grid.get((cx1, cy1))
            if not bucket:
                return None
            for px1, py1, px2, py2, obs, axis_half in bucket:
                if px2 > qx1 and qx2 > px1 and py2 > qy1 and qy2 > py1:
                    if axis_half is not None:
                        mt = m + obs.extra_margin_mil
                        phw = axis_half[0] + mt
                        phh = axis_half[1] + mt
                        pad = obs.pad
                        if not (box[2] <= pad.x - phw or pad.x + phw <= box[0]
                                or box[3] <= pad.y - phh or pad.y + phh <= box[1]):
                            return obs
                    elif aabb_intersects_oriented_pad(box, obs.pad, margin=m + obs.extra_margin_mil):
                        return obs
            return None
        seen_ids: set[int] = set()
        for gx in range(cx1, cx2 + 1):
            for gy in range(cy1, cy2 + 1):
                bucket = grid.get((gx, gy))
                if not bucket:
                    continue
                for px1, py1, px2, py2, obs, axis_half in bucket:
                    oid = id(obs)
                    if oid in seen_ids:
                        continue
                    if px2 > qx1 and qx2 > px1 and py2 > qy1 and qy2 > py1:
                        seen_ids.add(oid)
                    if axis_half is not None:
                        mt = m + obs.extra_margin_mil
                        phw = axis_half[0] + mt
                        phh = axis_half[1] + mt
                        pad = obs.pad
                        if not (box[2] <= pad.x - phw or pad.x + phw <= box[0]
                                or box[3] <= pad.y - phh or pad.y + phh <= box[1]):
                            return obs
                    elif aabb_intersects_oriented_pad(box, obs.pad, margin=m + obs.extra_margin_mil):
                        return obs
        return None

    def find_static_silk_overlap(
        self,
        box: BBox,
        silk_layer_id: int,
        margin: float | None = None,
    ) -> StaticSilkObstacle | None:
        m = self.silk_margin_mil if margin is None else margin
        grid = self._silk_flat.get(silk_layer_id)
        if not grid:
            return None
        bx1, by1, bx2, by2 = box
        qx1, qy1, qx2, qy2 = bx1 - m, by1 - m, bx2 + m, by2 + m
        inv_cs = self._inv_cell
        floor = math.floor
        cx1, cy1, cx2, cy2 = floor(qx1 * inv_cs), floor(qy1 * inv_cs), floor(qx2 * inv_cs), floor(qy2 * inv_cs)
        for gx in range(cx1, cx2 + 1):
            for gy in range(cy1, cy2 + 1):
                bucket = grid.get((gx, gy))
                if not bucket:
                    continue
                for sx1, sy1, sx2, sy2, obs in bucket:
                    if sx2 > qx1 and qx2 > sx1 and sy2 > qy1 and qy2 > sy1:
                        return obs
        return None

    def is_inside_board(self, box: BBox, margin: float | None = None) -> bool:
        """Return True if `box` lies completely inside board outline and outside all board cutouts."""
        if not self.outline_polygons:
            return True
        m = self.board_margin_mil if margin is None else margin
        bx1, by1, bx2, by2 = box
        inside_outer = False
        for poly, poly_aabb, aa, safe, edges in zip(
            self.outline_polygons,
            self.outline_aabbs,
            self._outline_aa_rects,
            self._outline_inscribed_rects,
            self._outline_edges,
        ):
            if (
                bx1 < poly_aabb[0] + m - 1e-9
                or by1 < poly_aabb[1] + m - 1e-9
                or bx2 > poly_aabb[2] - m + 1e-9
                or by2 > poly_aabb[3] - m + 1e-9
            ):
                continue
            if aa is not None:
                inside_outer = True
                break
            if safe is not None and (
                bx1 >= safe[0] + m - 1e-9
                and by1 >= safe[1] + m - 1e-9
                and bx2 <= safe[2] - m + 1e-9
                and by2 <= safe[3] - m + 1e-9
            ):
                inside_outer = True
                break
            if box_inside_polygon(box, poly, margin=m, edges=edges):
                inside_outer = True
                break
        if not inside_outer:
            return False
        for cutout, cbb in zip(self.cutout_polygons, self.cutout_aabbs):
            if (
                cbb[2] < bx1 - m
                or cbb[0] > bx2 + m
                or cbb[3] < by1 - m
                or cbb[1] > by2 + m
            ):
                continue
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
        silk_margin: float | None = None,
        board_margin: float | None = None,
    ) -> bool:
        """Fast boolean feasibility check against board outline, pads, and static silkscreen."""
        if not self.is_inside_board(box, margin=board_margin):
            return True
        if self.find_pad_overlap(box, silk_layer_id, margin=pad_margin) is not None:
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
        side = 2 if silk_layer_id == 4 else 1
        bx1, by1, bx2, by2 = box
        inv_cs = self._inv_cell
        floor = math.floor
        hypot = math.hypot

        pm = cap_mil + self._max_pad_extra_margin
        qx1, qy1, qx2, qy2 = bx1 - pm, by1 - pm, bx2 + pm, by2 + pm
        pgrid = self._pad_flat[side]
        for gx in range(floor(qx1 * inv_cs), floor(qx2 * inv_cs) + 1):
            for gy in range(floor(qy1 * inv_cs), floor(qy2 * inv_cs) + 1):
                bucket = pgrid.get((gx, gy))
                if not bucket:
                    continue
                for px1, py1, px2, py2, obs, _axis_half in bucket:
                    if px2 <= qx1 or qx2 <= px1 or py2 <= qy1 or qy2 <= py1:
                        continue
                    dx = px1 - bx2 if px1 > bx2 else (bx1 - px2 if bx1 > px2 else 0.0)
                    dy = py1 - by2 if py1 > by2 else (by1 - py2 if by1 > py2 else 0.0)
                    raw_d = hypot(dx, dy) if (dx > 0.0 and dy > 0.0) else (dx if dx >= dy else dy)
                    d = raw_d - obs.extra_margin_mil
                    if d < best:
                        if d <= 0.0:
                            return 0.0
                        best = d

        sgrid = self._silk_flat.get(silk_layer_id)
        if sgrid:
            sqx1, sqy1, sqx2, sqy2 = bx1 - best, by1 - best, bx2 + best, by2 + best
            for gx in range(floor(sqx1 * inv_cs), floor(sqx2 * inv_cs) + 1):
                for gy in range(floor(sqy1 * inv_cs), floor(sqy2 * inv_cs) + 1):
                    bucket = sgrid.get((gx, gy))
                    if not bucket:
                        continue
                    for sx1, sy1, sx2, sy2, _obs in bucket:
                        if sx2 <= sqx1 or sqx2 <= sx1 or sy2 <= sqy1 or sqy2 <= sy1:
                            continue
                        dx = sx1 - bx2 if sx1 > bx2 else (bx1 - sx2 if bx1 > sx2 else 0.0)
                        dy = sy1 - by2 if sy1 > by2 else (by1 - sy2 if by1 > sy2 else 0.0)
                        d = hypot(dx, dy) if (dx > 0.0 and dy > 0.0) else (dx if dx >= dy else dy)
                        if d < best:
                            if d <= 0.0:
                                return 0.0
                            best = d

        # Distance from box corners to board outline & cutout edges (O(1) skip when deeply inside)
        if self.outline_polygons or self.cutout_polygons:
            x1, y1, x2, y2 = box
            skip_outer = False
            if len(self._outline_inscribed_rects) == 1:
                safe = self._outline_inscribed_rects[0]
                if (
                    safe is not None
                    and x1 >= safe[0] + best
                    and y1 >= safe[1] + best
                    and x2 <= safe[2] - best
                    and y2 <= safe[3] - best
                ):
                    skip_outer = True
            if not skip_outer:
                for poly_aabb, aa, edges in zip(
                    self.outline_aabbs, self._outline_aa_rects, self._outline_edges
                ):
                    if (
                        aa is not None
                        and x1 >= poly_aabb[0] + best
                        and y1 >= poly_aabb[1] + best
                        and x2 <= poly_aabb[2] - best
                        and y2 <= poly_aabb[3] - best
                    ):
                        continue
                    for ax, ay, bx, by, emin_x, emax_x, emin_y, emax_y in edges:
                        if (
                            emax_x < x1 - best
                            or emin_x > x2 + best
                            or emax_y < y1 - best
                            or emin_y > y2 + best
                        ):
                            continue
                        for cx, cy in ((x1, y1), (x2, y1), (x2, y2), (x1, y2)):
                            d = point_to_segment_distance(cx, cy, ax, ay, bx, by)
                            if d < best:
                                best = d
            for cbb, edges in zip(self.cutout_aabbs, self._cutout_edges):
                if (
                    cbb[2] < x1 - best
                    or cbb[0] > x2 + best
                    or cbb[3] < y1 - best
                    or cbb[1] > y2 + best
                ):
                    continue
                for ax, ay, bx, by, emin_x, emax_x, emin_y, emax_y in edges:
                    if (
                        emax_x < x1 - best
                        or emin_x > x2 + best
                        or emax_y < y1 - best
                        or emin_y > y2 + best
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
        bx1, by1, bx2, by2 = box
        box_area = (bx2 - bx1) * (by2 - by1)
        if box_area < 1e-6:
            box_area = 1e-6
        own_body = self.comp_bodies.get(own_comp_id)
        if own_body is not None:
            ox = (bx2 if bx2 < own_body[2] else own_body[2]) - (bx1 if bx1 > own_body[0] else own_body[0])
            oy = (by2 if by2 < own_body[3] else own_body[3]) - (by1 if by1 > own_body[1] else own_body[1])
            own_ov = (ox * oy) / box_area if (ox > 0.0 and oy > 0.0) else 0.0
        else:
            own_ov = 0.0

        other_ov_area = 0.0
        nearest_other = float("inf")
        side = 2 if silk_layer_id == 4 else 1
        qx1, qy1, qx2, qy2 = bx1 - search_radius, by1 - search_radius, bx2 + search_radius, by2 + search_radius
        inv_cs = self._inv_cell
        floor = math.floor
        hypot = math.hypot
        grid = self._body_flat[side]
        seen_cids: set[str] = {own_comp_id}
        for gx in range(floor(qx1 * inv_cs), floor(qx2 * inv_cs) + 1):
            for gy in range(floor(qy1 * inv_cs), floor(qy2 * inv_cs) + 1):
                bucket = grid.get((gx, gy))
                if not bucket:
                    continue
                for cx1, cy1, cx2, cy2, cid in bucket:
                    if cid in seen_cids or cx2 <= qx1 or qx2 <= cx1 or cy2 <= qy1 or qy2 <= cy1:
                        continue
                    seen_cids.add(cid)
                    ox = (bx2 if bx2 < cx2 else cx2) - (bx1 if bx1 > cx1 else cx1)
                    if ox > 0.0:
                        oy = (by2 if by2 < cy2 else cy2) - (by1 if by1 > cy1 else cy1)
                        if oy > 0.0:
                            other_ov_area += ox * oy
                            nearest_other = 0.0
                            continue
                    dx = cx1 - bx2 if cx1 > bx2 else (bx1 - cx2 if bx1 > cx2 else 0.0)
                    dy = cy1 - by2 if cy1 > by2 else (by1 - cy2 if by1 > cy2 else 0.0)
                    d = hypot(dx, dy) if (dx > 0.0 and dy > 0.0) else (dx if dx >= dy else dy)
                    if d < nearest_other:
                        nearest_other = d
        ratio = other_ov_area / box_area
        return (own_ov, ratio if ratio < 1.0 else 1.0, nearest_other)
