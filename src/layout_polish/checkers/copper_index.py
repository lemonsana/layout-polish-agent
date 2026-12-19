"""Exact 2D copper polygon spatial index and trace-to-plane intersection analysis.

Pure Python standard library (`math`, `collections`, `dataclasses`). Used by M5
(`power_plane.py` & `ground_plane.py`) and SVG rendering (`report/svg_renderer.py`)
to evaluate poured copper coverage, keepout voids, and split-plane crossings.
"""

from __future__ import annotations

import hashlib
import math
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from layout_polish.optimizers.geometry2d import (
    PolygonSlabIndex,
    _iter_pour_polygons,
    decode_outline_polygons,
    point_in_polygon,
    point_to_segment_distance,
    polygon_bbox,
    segment_intersection_point,
)
from layout_polish.common import pt_key as _pt_key
from layout_polish.parser.eprj3_loader import PcbModel, TrackSegment

EdgeTuple = tuple[float, float, float, float]
BBox = tuple[float, float, float, float]


@dataclass
class CopperPolygonRegion:
    net_name: str
    outer: list[tuple[float, float]]
    holes: list[list[tuple[float, float]]] = field(default_factory=list)
    bbox: BBox = (0.0, 0.0, 0.0, 0.0)
    hole_bboxes: list[BBox] = field(default_factory=list)
    outer_slab: PolygonSlabIndex | None = field(default=None, repr=False, compare=False)
    hole_slabs: list[PolygonSlabIndex] = field(default_factory=list, repr=False, compare=False)


@dataclass
class CopperTransition:
    start_t: float
    end_t: float
    net_name: str | None
    start_pt: tuple[float, float]
    end_pt: tuple[float, float]
    length_mil: float


@dataclass
class PolylineCopperRun:
    net_name: str | None
    start_pt: tuple[float, float]
    end_pt: tuple[float, float]
    mid_pt: tuple[float, float]
    length_mil: float
    line_id: str


def resolve_active_copper_layers(pcb: PcbModel) -> list[int]:
    """Return ordered physical copper layers `[1, *sorted_inner, 2]`."""
    if pcb.active_copper_layers:
        return list(pcb.active_copper_layers)
    copper_set: set[int] = set()
    for lid, ldata in pcb.layers.items():
        if (lid in (1, 2) or 15 <= lid <= 46) and bool(ldata.get("use")):
            copper_set.add(lid)
    for tr in pcb.tracks:
        if tr.layer_id in (1, 2) or 15 <= tr.layer_id <= 46:
            copper_set.add(tr.layer_id)
    for pr in pcb.pours:
        if pr.layer_id in (1, 2) or 15 <= pr.layer_id <= 46:
            copper_set.add(pr.layer_id)
    if not copper_set and (pcb.components or pcb.vias):
        copper_set.update((1, 2))
    ordered: list[int] = []
    if 1 in copper_set:
        ordered.append(1)
    ordered.extend(sorted(lid for lid in copper_set if 15 <= lid <= 46))
    if 2 in copper_set:
        ordered.append(2)
    return ordered


def find_reference_layer(
    layer_id: int,
    active_layers: list[int],
    gnd_poured_layers: set[int],
) -> int | None:
    """Return the nearest copper reference layer (preferring layers with GND pours)."""
    if len(active_layers) <= 1 or layer_id not in active_layers:
        if gnd_poured_layers:
            candidates = sorted(lid for lid in gnd_poured_layers if lid != layer_id)
            return candidates[0] if candidates else None
        return None
    idx = active_layers.index(layer_id)
    others = [
        (abs(i - idx), lid)
        for i, lid in enumerate(active_layers)
        if i != idx
    ]
    if not others:
        return None
    gnd_others = [(dist, lid) for dist, lid in others if lid in gnd_poured_layers]
    if gnd_others:
        gnd_others.sort(key=lambda item: (item[0], item[1]))
        return gnd_others[0][1]
    others.sort(key=lambda item: (item[0], item[1]))
    return others[0][1]


def _region_signature(
    net_name: str,
    outer: list[tuple[float, float]],
    holes: list[list[tuple[float, float]]],
) -> tuple[str, bytes]:
    """Strong identity for one filled region: net + hash of *every* vertex.

    The previous signature (net, vertex count, first/mid point, bbox, hole
    count) collided for distinct regions sharing those summary fields, so a
    real region could be silently dropped as a "duplicate" and its copper
    reported as void (arch audit 2026-12-19, stage2 F1). Hashing all outer
    and hole vertices (rounded to 0.1 mil, as before, so re-decoded copies
    of the same fill still dedupe) makes the signature prove geometric
    identity up to that rounding. Cost is one O(V) hash, negligible next
    to building the edge grid over the same vertices.
    """
    h = hashlib.blake2b(digest_size=16)
    for ring in (outer, *holes):
        h.update(b"R")
        for x, y in ring:
            # +0.0 normalises -0.0 so jitter across zero still dedupes.
            h.update(f"{round(x, 1) + 0.0},{round(y, 1) + 0.0};".encode("ascii"))
    return (net_name, h.digest())


def deduplicate_layer_regions(
    pcb: PcbModel,
    layer_id: int,
    allowed_nets: set[str] | None = None,
) -> tuple[list[CopperPolygonRegion], list[tuple[list[tuple[float, float]], BBox]]]:
    """Extract deduplicated copper regions + fallback keepout polygons for `layer_id`."""
    regions: list[CopperPolygonRegion] = []
    seen_sigs: set[tuple[Any, ...]] = set()
    used_fallback_outline = False

    for pour in pcb.pours:
        if pour.layer_id != layer_id:
            continue
        if allowed_nets is not None and pour.net_name not in allowed_nets:
            continue
        if pour.filled_regions:
            raw_list = pour.filled_regions
        else:
            used_fallback_outline = True
            raw_list = [(poly, []) for poly in _iter_pour_polygons(pour.path)]
        for outer, holes in raw_list:
            if len(outer) < 3:
                continue
            bb = polygon_bbox(outer)
            sig = _region_signature(pour.net_name, outer, holes)
            if sig in seen_sigs:
                continue
            seen_sigs.add(sig)
            regions.append(
                CopperPolygonRegion(
                    net_name=pour.net_name,
                    outer=outer,
                    holes=holes,
                    bbox=bb,
                    hole_bboxes=[polygon_bbox(h) for h in holes if len(h) >= 3],
                )
            )

    exclusions: list[tuple[list[tuple[float, float]], BBox]] = []
    if used_fallback_outline:
        for kr in pcb.keepout_regions:
            if kr.layer_id in (layer_id, 12) and (not kr.prohibit_types or "COPPER" in kr.prohibit_types):
                for poly in _iter_pour_polygons(kr.path):
                    if len(poly) >= 3:
                        exclusions.append((poly, polygon_bbox(poly)))
        for cut in decode_outline_polygons(pcb.board_cutouts):
            if len(cut) >= 3:
                exclusions.append((cut, polygon_bbox(cut)))
    return regions, exclusions


def deduplicate_layer_thermal_spokes(
    pcb: PcbModel,
    layer_id: int,
    allowed_nets: set[str] | None = None,
) -> list[tuple[str, list[tuple[float, float]], float]]:
    """Extract deduplicated thermal-relief spoke polylines `(net_name, points_mil, width_mil)` for `layer_id`."""
    spokes: list[tuple[str, list[tuple[float, float]], float]] = []
    seen_sigs: set[tuple[Any, ...]] = set()

    for pour in pcb.pours:
        if pour.layer_id != layer_id:
            continue
        if allowed_nets is not None and pour.net_name not in allowed_nets:
            continue
        for pts, width in getattr(pour, "thermal_spokes", ()):
            if len(pts) < 2:
                continue
            fwd = tuple((round(x, 1), round(y, 1)) for x, y in pts)
            rev = tuple(reversed(fwd))
            canon = fwd if fwd <= rev else rev
            sig = (pour.net_name, round(float(width), 1), canon)
            if sig in seen_sigs:
                continue
            seen_sigs.add(sig)
            spokes.append((pour.net_name, pts, float(width)))
    return spokes


class CopperLayerIndex:
    """Spatial-hashed 2D copper polygon index on a single PCB layer."""

    def __init__(
        self,
        pcb: PcbModel,
        layer_id: int,
        allowed_nets: set[str] | None = None,
        *,
        edge_cell_mil: float = 150.0,
        region_cell_mil: float = 300.0,
    ) -> None:
        self.layer_id = layer_id
        self.edge_cell_mil = edge_cell_mil
        self.region_cell_mil = region_cell_mil
        self.regions, self.exclusions = deduplicate_layer_regions(pcb, layer_id, allowed_nets)
        self._exclusion_slabs: list[tuple[PolygonSlabIndex, BBox]] = [
            (PolygonSlabIndex(poly), pb) for poly, pb in self.exclusions
        ]
        self._edge_grid: dict[tuple[int, int], list[EdgeTuple]] = defaultdict(list)
        self._region_grid: dict[tuple[int, int], list[int]] = defaultdict(list)
        self._build_grids()

    def _add_edge_to_grid(self, ex1: float, ey1: float, ex2: float, ey2: float) -> None:
        cs = self.edge_cell_mil
        gx1 = math.floor(min(ex1, ex2) / cs)
        gx2 = math.floor(max(ex1, ex2) / cs)
        gy1 = math.floor(min(ey1, ey2) / cs)
        gy2 = math.floor(max(ey1, ey2) / cs)
        edge = (ex1, ey1, ex2, ey2)
        for gx in range(gx1, gx2 + 1):
            for gy in range(gy1, gy2 + 1):
                self._edge_grid[(gx, gy)].append(edge)

    def _index_ring(self, ring: list[tuple[float, float]]) -> None:
        n = len(ring)
        for i in range(n):
            p1 = ring[i]
            p2 = ring[(i + 1) % n]
            self._add_edge_to_grid(p1[0], p1[1], p2[0], p2[1])

    def _build_grids(self) -> None:
        rcs = self.region_cell_mil
        for idx, reg in enumerate(self.regions):
            if reg.outer_slab is None:
                reg.outer_slab = PolygonSlabIndex(reg.outer)
                reg.hole_slabs = [PolygonSlabIndex(h) for h in reg.holes if len(h) >= 3]
            x1, y1, x2, y2 = reg.bbox
            for gx in range(math.floor(x1 / rcs), math.floor(x2 / rcs) + 1):
                for gy in range(math.floor(y1 / rcs), math.floor(y2 / rcs) + 1):
                    self._region_grid[(gx, gy)].append(idx)
            self._index_ring(reg.outer)
            for hole in reg.holes:
                if len(hole) >= 3:
                    self._index_ring(hole)
        for poly, _pb in self.exclusions:
            self._index_ring(poly)

    def net_at_point(self, px: float, py: float, margin: float = 0.0) -> str | None:
        """Return copper pour net name at `(px, py)` (or None if void/keepout)."""
        if self._exclusion_slabs:
            for eslab, (ex1, ey1, ex2, ey2) in self._exclusion_slabs:
                if ex1 <= px <= ex2 and ey1 <= py <= ey2 and eslab.contains(px, py):
                    return None

        if margin > 0.0:
            candidate_indices = range(len(self.regions))
            for idx in candidate_indices:
                reg = self.regions[idx]
                bx1, by1, bx2, by2 = reg.bbox
                if px < bx1 - margin or px > bx2 + margin or py < by1 - margin or py > by2 + margin:
                    continue
                if not point_in_polygon(px, py, reg.outer, margin=margin):
                    continue
                in_hole = False
                for hslab, (hx1, hy1, hx2, hy2) in zip(reg.hole_slabs, reg.hole_bboxes):
                    if hx1 <= px <= hx2 and hy1 <= py <= hy2 and hslab.contains(px, py):
                        in_hole = True
                        break
                if not in_hole:
                    return reg.net_name
            return None

        key = (math.floor(px / self.region_cell_mil), math.floor(py / self.region_cell_mil))
        candidate_indices = self._region_grid.get(key, ())
        for idx in candidate_indices:
            reg = self.regions[idx]
            bx1, by1, bx2, by2 = reg.bbox
            if px < bx1 or px > bx2 or py < by1 or py > by2:
                continue
            outer_slab = reg.outer_slab
            if outer_slab is not None:
                if not outer_slab.contains(px, py):
                    continue
            elif not point_in_polygon(px, py, reg.outer, margin=0.0):
                continue
            in_hole = False
            for hslab, (hx1, hy1, hx2, hy2) in zip(reg.hole_slabs, reg.hole_bboxes):
                if hx1 <= px <= hx2 and hy1 <= py <= hy2 and hslab.contains(px, py):
                    in_hole = True
                    break
            if not in_hole:
                return reg.net_name
        return None

    def contains_point(self, px: float, py: float, margin: float = 0.0) -> bool:
        return self.net_at_point(px, py, margin=margin) is not None

    def box_coverage_ratio(self, box: BBox, grid_n: int = 9) -> float:
        """Return fraction `[0.0, 1.0]` of `box` covered by copper in this layer index."""
        if not self.regions:
            return 0.0
        x1, y1, x2, y2 = box
        if x2 - x1 < 4.0:
            cx = (x1 + x2) * 0.5
            x1, x2 = cx - 2.0, cx + 2.0
        if y2 - y1 < 4.0:
            cy = (y1 + y2) * 0.5
            y1, y2 = cy - 2.0, cy + 2.0
        hits = 0
        total = grid_n * grid_n
        dx = x2 - x1
        dy = y2 - y1
        for ix in range(grid_n):
            sx = x1 + dx * (ix + 0.5) / grid_n
            for iy in range(grid_n):
                sy = y1 + dy * (iy + 0.5) / grid_n
                if self.net_at_point(sx, sy) is not None:
                    hits += 1
        return hits / total

    def _candidate_edges_for_segment(self, x1: float, y1: float, x2: float, y2: float) -> set[EdgeTuple]:
        cs = self.edge_cell_mil
        gx1 = math.floor(min(x1, x2) / cs)
        gx2 = math.floor(max(x1, x2) / cs)
        gy1 = math.floor(min(y1, y2) / cs)
        gy2 = math.floor(max(y1, y2) / cs)
        edges: set[EdgeTuple] = set()
        for gx in range(gx1, gx2 + 1):
            for gy in range(gy1, gy2 + 1):
                cell_edges = self._edge_grid.get((gx, gy))
                if cell_edges:
                    edges.update(cell_edges)
        return edges

    def segment_copper_runs(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        step_mil: float = 6.0,
    ) -> list[CopperTransition]:
        """Split segment `(x1, y1)->(x2, y2)` into contiguous copper-net / void intervals."""
        seg_len = math.hypot(x2 - x1, y2 - y1)
        if seg_len <= 1e-6:
            net = self.net_at_point(x1, y1)
            return [CopperTransition(0.0, 1.0, net, (x1, y1), (x2, y2), 0.0)]

        t_values: list[float] = [0.0, 1.0]

        # Exact polygon-edge crossing parameters (all outer, hole, and exclusion
        # edges are indexed in `_edge_grid`, so copper state can only change at
        # these crossings — eliminating redundant uniform `step_mil` ray-casts).
        dx = x2 - x1
        dy = y2 - y1
        inv_len_sq = 1.0 / (dx * dx + dy * dy)
        sx_min, sx_max = (x1, x2) if x1 <= x2 else (x2, x1)
        sy_min, sy_max = (y1, y2) if y1 <= y2 else (y2, y1)
        for ex1, ey1, ex2, ey2 in self._candidate_edges_for_segment(x1, y1, x2, y2):
            if (ex1 if ex1 >= ex2 else ex2) < sx_min or (ex1 if ex1 <= ex2 else ex2) > sx_max:
                continue
            if (ey1 if ey1 >= ey2 else ey2) < sy_min or (ey1 if ey1 <= ey2 else ey2) > sy_max:
                continue
            r_x, r_y = dx, dy
            s_x, s_y = ex2 - ex1, ey2 - ey1
            denom = r_x * s_y - r_y * s_x
            if -1e-9 <= denom <= 1e-9:
                # Collinear boundary edge: clamp its endpoints onto [0, 1] in case
                # the segment touches a thin bridge/void strictly at an endpoint.
                if point_to_segment_distance(ex1, ey1, x1, y1, x2, y2) <= 1e-4:
                    te = ((ex1 - x1) * dx + (ey1 - y1) * dy) * inv_len_sq
                    if 1e-4 < te < 1.0 - 1e-4:
                        t_values.append(te)
                if point_to_segment_distance(ex2, ey2, x1, y1, x2, y2) <= 1e-4:
                    te = ((ex2 - x1) * dx + (ey2 - y1) * dy) * inv_len_sq
                    if 1e-4 < te < 1.0 - 1e-4:
                        t_values.append(te)
                continue
            qp_x, qp_y = ex1 - x1, ey1 - y1
            t_hit = (qp_x * s_y - qp_y * s_x) / denom
            if -1e-9 <= t_hit <= 1.0 + 1e-9:
                u_hit = (qp_x * r_y - qp_y * r_x) / denom
                if -1e-9 <= u_hit <= 1.0 + 1e-9 and 1e-4 < t_hit < 1.0 - 1e-4:
                    t_values.append(t_hit)

        t_values.sort()
        dedup_t: list[float] = [t_values[0]]
        for tv in t_values[1:]:
            if tv - dedup_t[-1] > 1e-4:
                dedup_t.append(tv)
        if dedup_t[-1] < 1.0 - 1e-4:
            dedup_t.append(1.0)
        else:
            dedup_t[-1] = 1.0

        runs: list[CopperTransition] = []
        for i in range(len(dedup_t) - 1):
            ta, tb = dedup_t[i], dedup_t[i + 1]
            tm = (ta + tb) * 0.5
            mx = x1 + dx * tm
            my = y1 + dy * tm
            net = self.net_at_point(mx, my)
            sa = (x1 + dx * ta, y1 + dy * ta)
            sb = (x1 + dx * tb, y1 + dy * tb)
            rlen = seg_len * (tb - ta)
            if runs and runs[-1].net_name == net:
                prev = runs[-1]
                runs[-1] = CopperTransition(
                    start_t=prev.start_t,
                    end_t=tb,
                    net_name=net,
                    start_pt=prev.start_pt,
                    end_pt=sb,
                    length_mil=prev.length_mil + rlen,
                )
            else:
                runs.append(CopperTransition(ta, tb, net, sa, sb, rlen))
        return runs

    def polyline_copper_runs(
        self,
        points: list[tuple[float, float]],
        line_ids: list[str],
        step_mil: float = 6.0,
    ) -> list[PolylineCopperRun]:
        """Evaluate contiguous copper-net / void runs along a stitched trace polyline."""
        if len(points) < 2:
            return []
        merged: list[PolylineCopperRun] = []
        for idx in range(len(points) - 1):
            x1, y1 = points[idx]
            x2, y2 = points[idx + 1]
            lid = line_ids[idx] if idx < len(line_ids) else ""
            for tr in self.segment_copper_runs(x1, y1, x2, y2, step_mil=step_mil):
                mid = (
                    (tr.start_pt[0] + tr.end_pt[0]) * 0.5,
                    (tr.start_pt[1] + tr.end_pt[1]) * 0.5,
                )
                if merged and merged[-1].net_name == tr.net_name:
                    prev = merged[-1]
                    total_len = prev.length_mil + tr.length_mil
                    merged[-1] = PolylineCopperRun(
                        net_name=prev.net_name,
                        start_pt=prev.start_pt,
                        end_pt=tr.end_pt,
                        mid_pt=(
                            (prev.start_pt[0] + tr.end_pt[0]) * 0.5,
                            (prev.start_pt[1] + tr.end_pt[1]) * 0.5,
                        ),
                        length_mil=total_len,
                        line_id=prev.line_id or lid,
                    )
                else:
                    merged.append(
                        PolylineCopperRun(
                            net_name=tr.net_name,
                            start_pt=tr.start_pt,
                            end_pt=tr.end_pt,
                            mid_pt=mid,
                            length_mil=tr.length_mil,
                            line_id=lid,
                        )
                    )
        return merged


def stitch_net_tracks_to_polylines(
    tracks: list[TrackSegment],
    layer_id: int,
    *,
    exclude_nets: set[str] | None = None,
) -> list[tuple[str, list[tuple[float, float]], list[str]]]:
    """Stitch degree-2 connected segments on `layer_id` into continuous `(net, points, line_ids)` polylines."""
    by_net: dict[str, list[TrackSegment]] = defaultdict(list)
    excl = exclude_nets or set()
    for seg in tracks:
        if seg.layer_id != layer_id or not seg.net_name or seg.net_name in excl or seg.length < 1.0:
            continue
        by_net[seg.net_name].append(seg)

    polylines: list[tuple[str, list[tuple[float, float]], list[str]]] = []
    for net_name in sorted(by_net):
        segs = by_net[net_name]
        adj: dict[tuple[int, int], list[tuple[TrackSegment, tuple[int, int], tuple[float, float], tuple[float, float]]]] = defaultdict(list)
        for seg in segs:
            k1 = _pt_key(seg.x1, seg.y1)
            k2 = _pt_key(seg.x2, seg.y2)
            p1 = (seg.x1, seg.y1)
            p2 = (seg.x2, seg.y2)
            adj[k1].append((seg, k2, p1, p2))
            adj[k2].append((seg, k1, p2, p1))

        visited: set[str] = set()

        def _walk_from(start_k: tuple[int, int], start_edge_idx: int) -> None:
            seg0, next_k, p0, p1 = adj[start_k][start_edge_idx]
            if seg0.line_id in visited:
                return
            visited.add(seg0.line_id)
            pts: list[tuple[float, float]] = [p0, p1]
            lids: list[str] = [seg0.line_id]
            cur_k = next_k
            while len(adj[cur_k]) == 2:
                progressed = False
                for nseg, nk, _cp, np in adj[cur_k]:
                    if nseg.line_id not in visited:
                        visited.add(nseg.line_id)
                        pts.append(np)
                        lids.append(nseg.line_id)
                        cur_k = nk
                        progressed = True
                        break
                if not progressed:
                    break
            polylines.append((net_name, pts, lids))

        # 1. Start at non-degree-2 vertices (endpoints and T/X junctions)
        for vk in sorted(adj):
            if len(adj[vk]) != 2:
                for idx in range(len(adj[vk])):
                    _walk_from(vk, idx)

        # 2. Trace any remaining closed degree-2 loops
        for vk in sorted(adj):
            for idx in range(len(adj[vk])):
                if adj[vk][idx][0].line_id not in visited:
                    _walk_from(vk, idx)

    return polylines
