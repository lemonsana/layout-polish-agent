"""M2: Safe 45-degree auto-chamfer optimizer for PCB right-angle / acute-angle trace bends.

Uses 2D spatial hash indices (`SpatialHash2D`) for fast exact obstacle clearance pre-checks
against other-net copper (tracks/arcs, rotated pads, vias, and real `POURED` solid copper),
board outline inset / internal cutouts, and `REGION` copper keepouts before writing back
via `Epcb2Writer` (snapshot + LF + `lceda-pro format validate`), while reporting any
affected same-layer copper pours that require rebuild in JLCEDA Pro.
"""

from __future__ import annotations

import copy
import math
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from layout_polish.bridge.lceda_cli import LcedaCli
from layout_polish.checkers.right_angle import CornerIssue, check_right_angles
from layout_polish.optimizers.canvas_ops import build_chamfer_canvas_ops
from layout_polish.optimizers.geometry2d import (
    SpatialHash2D,
    _iter_pour_polygons,
    classify_board_polygons,
    decode_outline_polygons,
    pad_world_aabb,
    point_in_filled_region,
    point_inside_pad,
    point_to_segment_distance,
    polygon_bbox,
    segment_inside_polygon,
    segment_to_pad_distance,
    segment_to_polygon_distance,
    segment_to_segment_distance,
)
from layout_polish.parser.epcb2_writer import Epcb2Writer, WriteBackResult
from layout_polish.parser.eprj3_loader import CopperPour, PadWorld, PcbModel, TrackSegment, load_pcb_file

BBox = tuple[float, float, float, float]


@dataclass
class AffectedPour:
    """Same-layer copper pour whose clearance relief is impacted by an applied chamfer."""

    pour_id: str
    net_name: str
    layer_id: int
    name: str
    affected_corners: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "pour_id": self.pour_id,
            "net": self.net_name,
            "layerId": self.layer_id,
            "name": self.name,
            "affected_corners": self.affected_corners,
        }


@dataclass
class ChamferAction:
    net_name: str
    layer_id: int
    corner_x: float
    corner_y: float
    original_angle_deg: float
    severity: str
    line_ids: tuple[str, str]
    chamfer_line_id: str
    chamfer_setback_mil: float
    p1: tuple[float, float]
    p2: tuple[float, float]
    width_mil: float
    min_clearance_mil: float | None
    affected_pour_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "net": self.net_name,
            "layerId": self.layer_id,
            "corner_mil": [round(self.corner_x, 3), round(self.corner_y, 3)],
            "original_angle_deg": round(self.original_angle_deg, 1),
            "severity": self.severity,
            "line_ids": list(self.line_ids),
            "chamfer_line_id": self.chamfer_line_id,
            "chamfer_setback_mil": round(self.chamfer_setback_mil, 3),
            "p1_mil": [round(self.p1[0], 3), round(self.p1[1], 3)],
            "p2_mil": [round(self.p2[0], 3), round(self.p2[1], 3)],
            "width_mil": round(self.width_mil, 3),
            "min_clearance_mil": round(self.min_clearance_mil, 3) if self.min_clearance_mil is not None else None,
        }
        if self.affected_pour_ids:
            out["affected_pour_ids"] = list(self.affected_pour_ids)
        return out


@dataclass
class ChamferSkipped:
    net_name: str
    layer_id: int
    corner_x: float
    corner_y: float
    angle_deg: float
    severity: str
    line_ids: tuple[str, str]
    reason_code: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "net": self.net_name,
            "layerId": self.layer_id,
            "corner_mil": [round(self.corner_x, 3), round(self.corner_y, 3)],
            "angle_deg": round(self.angle_deg, 1),
            "severity": self.severity,
            "line_ids": list(self.line_ids),
            "reason_code": self.reason_code,
            "detail": self.detail,
        }


@dataclass
class ChamferReport:
    pcb_path: str
    dry_run: bool
    before_total_corners: int
    before_right_angles: int
    before_acute_angles: int
    after_total_corners: int
    after_right_angles: int
    after_acute_angles: int
    applied: list[ChamferAction] = field(default_factory=list)
    skipped: list[ChamferSkipped] = field(default_factory=list)
    affected_pours: list[AffectedPour] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    clearance_threshold_mil: float = 6.0
    clearance_threshold_source: str = "default"
    limitations: list[str] = field(default_factory=list)
    canvas_ops: dict[str, Any] = field(default_factory=dict)
    writeback: WriteBackResult | None = None

    @property
    def rebuild_pour_required(self) -> bool:
        return bool(self.affected_pours)

    @property
    def pour_rebuild_status(self) -> str:
        """P2-3: rebuild state is never claimed verified offline."""
        if not self.affected_pours:
            return "NOT_REQUIRED"
        return ("WOULD_REQUIRE_REBUILD_UNVERIFIED" if self.dry_run
                else "UNVERIFIED_REBUILD_REQUIRED")

    def to_dict(self) -> dict[str, Any]:
        return {
            "pcb_path": self.pcb_path,
            "dry_run": self.dry_run,
            "before": {
                "total": self.before_total_corners,
                "right_angle_count": self.before_right_angles,
                "acute_count": self.before_acute_angles,
            },
            "after": {
                "total": self.after_total_corners,
                "right_angle_count": self.after_right_angles,
                "acute_count": self.after_acute_angles,
            },
            "summary": {
                "applied_count": len(self.applied),
                "skipped_count": len(self.skipped),
                "skip_reasons": dict(Counter(s.reason_code for s in self.skipped)),
                "affected_pour_count": len(self.affected_pours),
                "rebuild_pour_required": self.rebuild_pour_required,
            },
            "applied": [a.to_dict() for a in self.applied],
            "skipped": [s.to_dict() for s in self.skipped],
            "affected_pours": [p.to_dict() for p in self.affected_pours],
            "rebuild_pour_required": self.rebuild_pour_required,
            "pour_rebuild_status": self.pour_rebuild_status,
            "clearance_threshold_mil": self.clearance_threshold_mil,
            "clearance_threshold_source": self.clearance_threshold_source,
            "limitations": list(self.limitations),
            "notices": list(self.notices),
            "canvas_ops": self.canvas_ops or build_chamfer_canvas_ops([], [], self.affected_pours),
            "writeback": self.writeback.to_dict() if self.writeback is not None else None,
        }


@dataclass(frozen=True)
class _PouredRegionObs:
    pour_id: str
    pour_name: str
    net_name: str
    outer: list[tuple[float, float]]
    holes: list[list[tuple[float, float]]]
    bbox: BBox


@dataclass(frozen=True)
class _PouredEdgeObs:
    x1: float
    y1: float
    x2: float
    y2: float
    net_name: str
    pour_name: str
    pour_id: str


@dataclass(frozen=True)
class _KeepoutPolyObs:
    region_id: str
    name: str
    layer_id: int
    polygon: list[tuple[float, float]]
    bbox: BBox


@dataclass(frozen=True)
class _PourZoneObs:
    pour: CopperPour
    polygons: list[list[tuple[float, float]]]
    bbox: BBox


def _seg_aabb(seg: TrackSegment) -> BBox:
    hw = max(0.0, seg.width) * 0.5
    return (
        min(seg.x1, seg.x2) - hw,
        min(seg.y1, seg.y2) - hw,
        max(seg.x1, seg.x2) + hw,
        max(seg.y1, seg.y2) + hw,
    )


class _ChamferObstacleIndex:
    """2D spatial-hashed obstacle index for M2 topology & clearance safety pre-checks."""

    def __init__(
        self,
        pcb: PcbModel,
        live_tracks: dict[str, TrackSegment],
        *,
        cell_size_mil: float = 120.0,
    ) -> None:
        self.cell_size = cell_size_mil
        self._track_grids: dict[int, SpatialHash2D] = {}
        self._pad_grids: dict[int, SpatialHash2D] = {}
        self._th_pad_grid = SpatialHash2D(cell_size_mil)
        self._via_grid = SpatialHash2D(cell_size_mil)
        self._poured_region_grids: dict[int, SpatialHash2D] = {}
        self._poured_edge_grids: dict[int, SpatialHash2D] = {}
        self._keepout_grids: dict[int, SpatialHash2D] = {}
        self._multi_keepout_grid = SpatialHash2D(cell_size_mil)
        self._pour_zones_by_layer: dict[int, list[_PourZoneObs]] = {}
        self._max_track_hw: float = 10.0

        # 1. Index live tracks (including discretized copper ARC segments)
        seen_arc_ids: set[str] = set()
        for seg in live_tracks.values():
            if seg.is_arc and seg.source_arc_id:
                seen_arc_ids.add(seg.source_arc_id)
            self.upsert_track(seg)
        for arc in getattr(pcb, "arcs", ()):
            if arc.arc_id in seen_arc_ids:
                continue
            for seg in arc.to_segments():
                self.upsert_track(seg)

        # 2. Index pads (SMD per layer, TH in shared multi-layer grid)
        for comp in pcb.components.values():
            for pad in comp.pads:
                pbox = pad_world_aabb(pad, 0.0)
                if pad.is_through_hole:
                    self._th_pad_grid.insert(pbox, pad)
                else:
                    self._pad_grids.setdefault(pad.layer_id, SpatialHash2D(cell_size_mil)).insert(pbox, pad)

        # 3. Index vias
        for via in pcb.vias:
            r = via.diameter * 0.5
            self._via_grid.insert((via.x - r, via.y - r, via.x + r, via.y + r), via)

        # 4. Index real POURED solid copper regions & boundary edges + pour rebuild zones
        for pour in pcb.pours:
            lid = pour.layer_id
            zone_polys = _iter_pour_polygons(pour.path)
            if not zone_polys and pour.filled_regions:
                zone_polys = [outer for outer, _holes in pour.filled_regions if len(outer) >= 3]
            if zone_polys:
                zboxes = [polygon_bbox(p) for p in zone_polys]
                zbbox = (
                    min(b[0] for b in zboxes),
                    min(b[1] for b in zboxes),
                    max(b[2] for b in zboxes),
                    max(b[3] for b in zboxes),
                )
                self._pour_zones_by_layer.setdefault(lid, []).append(_PourZoneObs(pour, zone_polys, zbbox))

            if not pour.filled_regions:
                continue
            rgrid = self._poured_region_grids.setdefault(lid, SpatialHash2D(cell_size_mil * 2.0))
            egrid = self._poured_edge_grids.setdefault(lid, SpatialHash2D(cell_size_mil))
            for outer, holes in pour.filled_regions:
                if len(outer) < 3:
                    continue
                obbox = polygon_bbox(outer)
                rgrid.insert(
                    obbox,
                    _PouredRegionObs(
                        pour_id=pour.pour_id,
                        pour_name=pour.name,
                        net_name=pour.net_name,
                        outer=outer,
                        holes=holes,
                        bbox=obbox,
                    ),
                )
                self._insert_ring_edges(egrid, outer, pour.net_name, pour.name, pour.pour_id)
                for hole in holes:
                    if len(hole) >= 3:
                        self._insert_ring_edges(egrid, hole, pour.net_name, pour.name, pour.pour_id)

        # 5. Index REGION copper keepouts
        for kr in pcb.keepout_regions:
            prohibits_u = [p.upper() for p in kr.prohibit_types]
            if prohibits_u and not any(p in ("COPPER", "TRACK", "LINE", "ROUTING", "ALL") for p in prohibits_u):
                continue
            for poly in _iter_pour_polygons(kr.path):
                if len(poly) < 3:
                    continue
                kbbox = polygon_bbox(poly)
                obs = _KeepoutPolyObs(kr.region_id, kr.name, kr.layer_id, poly, kbbox)
                if kr.layer_id == 12:
                    self._multi_keepout_grid.insert(kbbox, obs)
                else:
                    self._keepout_grids.setdefault(kr.layer_id, SpatialHash2D(cell_size_mil)).insert(kbbox, obs)

        # 6. Decode board outer outlines & inner cutouts
        raw_outlines = decode_outline_polygons(pcb.board_outline)
        outer_polys, inferred_cutouts = classify_board_polygons(raw_outlines)
        explicit_cutouts = decode_outline_polygons(getattr(pcb, "board_cutouts", []))
        self.outer_outlines: list[tuple[list[tuple[float, float]], BBox]] = [
            (poly, polygon_bbox(poly)) for poly in outer_polys if len(poly) >= 3
        ]
        self.cutout_polygons: list[tuple[list[tuple[float, float]], BBox]] = [
            (poly, polygon_bbox(poly)) for poly in (inferred_cutouts + explicit_cutouts) if len(poly) >= 3
        ]

    @staticmethod
    def _insert_ring_edges(
        grid: SpatialHash2D,
        ring: list[tuple[float, float]],
        net_name: str,
        pour_name: str,
        pour_id: str,
    ) -> None:
        n = len(ring)
        for i in range(n):
            x1, y1 = ring[i]
            x2, y2 = ring[(i + 1) % n]
            grid.insert(
                (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)),
                _PouredEdgeObs(x1, y1, x2, y2, net_name, pour_name, pour_id),
            )

    def upsert_track(self, seg: TrackSegment) -> None:
        hw = max(0.0, seg.width) * 0.5
        if hw > self._max_track_hw:
            self._max_track_hw = hw
        grid = self._track_grids.setdefault(seg.layer_id, SpatialHash2D(self.cell_size))
        grid.upsert(seg.line_id, _seg_aabb(seg), seg)

    def query_tracks(self, layer_id: int, box: BBox, margin: float) -> list[TrackSegment]:
        grid = self._track_grids.get(layer_id)
        if grid is None:
            return []
        return grid.query(box, margin=margin)

    def query_pads(self, layer_id: int, box: BBox, margin: float) -> list[PadWorld]:
        out: list[PadWorld] = list(self._th_pad_grid.query(box, margin=margin))
        lgrid = self._pad_grids.get(layer_id)
        if lgrid is not None:
            out.extend(lgrid.query(box, margin=margin))
        return out

    def query_vias(self, box: BBox, margin: float) -> list[Any]:
        return self._via_grid.query(box, margin=margin)

    def query_keepouts(self, layer_id: int, box: BBox, margin: float) -> list[_KeepoutPolyObs]:
        out: list[_KeepoutPolyObs] = list(self._multi_keepout_grid.query(box, margin=margin))
        lgrid = self._keepout_grids.get(layer_id)
        if lgrid is not None:
            out.extend(lgrid.query(box, margin=margin))
        return out

    def check_board_outline(
        self,
        p1: tuple[float, float],
        p2: tuple[float, float],
        half_w: float,
        board_margin_mil: float,
    ) -> str | None:
        """Return Chinese violation detail if chamfer violates board outline inset or cutouts, else None."""
        if not self.outer_outlines or board_margin_mil < 0.0:
            return None
        x1, y1 = p1
        x2, y2 = p2
        req_margin = half_w + board_margin_mil
        sx1, sy1, sx2, sy2 = min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)

        inside_any = False
        for poly, ob in self.outer_outlines:
            if sx1 < ob[0] + req_margin - 1e-9 or sx2 > ob[2] - req_margin + 1e-9:
                continue
            if sy1 < ob[1] + req_margin - 1e-9 or sy2 > ob[3] - req_margin + 1e-9:
                continue
            if segment_inside_polygon(x1, y1, x2, y2, poly, margin=req_margin):
                inside_any = True
                break
        if not inside_any:
            min_edge = min(
                segment_to_polygon_distance(x1, y1, x2, y2, poly, closed=False) for poly, _ in self.outer_outlines
            )
            edge_clr = max(0.0, min_edge - half_w)
            return f"倒角段超出板框或距板边仅 {edge_clr:.2f} mil < 安全内缩 {board_margin_mil:.1f} mil"

        for cut, cb in self.cutout_polygons:
            if sx2 < cb[0] - req_margin or sx1 > cb[2] + req_margin or sy2 < cb[1] - req_margin or sy1 > cb[3] + req_margin:
                continue
            d_cut = segment_to_polygon_distance(x1, y1, x2, y2, cut, closed=True)
            if d_cut < req_margin - 1e-9:
                cut_clr = max(0.0, d_cut - half_w)
                return f"倒角段侵入板内挖槽区域（距槽边 {cut_clr:.2f} mil < 安全内缩 {board_margin_mil:.1f} mil）"
        return None

    def check_keepout_regions(
        self,
        p1: tuple[float, float],
        p2: tuple[float, float],
        half_w: float,
        layer_id: int,
        keepout_margin_mil: float = 0.0,
    ) -> str | None:
        """Return Chinese violation detail if chamfer enters a `REGION` copper keepout zone, else None."""
        x1, y1 = p1
        x2, y2 = p2
        req = half_w + max(0.0, keepout_margin_mil)
        sbox: BBox = (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))
        for kobs in self.query_keepouts(layer_id, sbox, margin=req + 1.0):
            d = segment_to_polygon_distance(x1, y1, x2, y2, kobs.polygon, closed=True)
            if d < req - 1e-9:
                label = kobs.name or kobs.region_id
                return f"倒角段侵入铜禁布区 REGION({label}, L{kobs.layer_id})"
        return None

    def evaluate_copper_clearance(
        self,
        p1: tuple[float, float],
        p2: tuple[float, float],
        width: float,
        layer_id: int,
        net_name: str,
        search_margin: float,
        min_clearance_mil: float = 0.0,
    ) -> tuple[float | None, str]:
        """Return `(min_edge_clearance_mil, obstacle_label)` across other-net tracks, pads, vias & POURED.

        When both a hard discrete obstacle (track/pad/via) and an other-net `POURED` copper pour
        violate `min_clearance_mil`, prefers reporting the hard discrete obstacle as the primary cause.
        """
        x1, y1 = p1
        x2, y2 = p2
        sbox: BBox = (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))
        half_w = width * 0.5
        discrete_clr: float | None = None
        discrete_label = ""

        # 1. Other-net tracks (and discretized copper arcs)
        for seg in self.query_tracks(layer_id, sbox, margin=search_margin + half_w + self._max_track_hw + 1.0):
            if seg.net_name == net_name:
                continue
            clr = segment_to_segment_distance(x1, y1, x2, y2, seg.x1, seg.y1, seg.x2, seg.y2) - half_w - seg.width * 0.5
            if discrete_clr is None or clr < discrete_clr:
                discrete_clr = clr
                kind = "ARC" if seg.is_arc else "TRACK"
                ref_id = seg.source_arc_id if seg.is_arc else seg.line_id
                discrete_label = f"{kind}({seg.net_name or 'NO_NET'}, id={ref_id})"

        # 2. Other-net pads
        for pad in self.query_pads(layer_id, sbox, margin=search_margin + half_w + 1.0):
            if pad.net_name == net_name:
                continue
            clr = segment_to_pad_distance(x1, y1, x2, y2, pad) - half_w
            if discrete_clr is None or clr < discrete_clr:
                discrete_clr = clr
                discrete_label = f"PAD({pad.designator}.{pad.pad_num}, net={pad.net_name or 'NO_NET'})"

        # 3. Other-net vias
        for via in self.query_vias(sbox, margin=search_margin + half_w + 1.0):
            if via.net_name == net_name:
                continue
            clr = point_to_segment_distance(via.x, via.y, x1, y1, x2, y2) - half_w - via.diameter * 0.5
            if discrete_clr is None or clr < discrete_clr:
                discrete_clr = clr
                discrete_label = f"VIA({via.net_name or 'NO_NET'}, id={via.via_id})"

        # 4. Other-net real POURED solid copper (interior point test + exact boundary edge distances)
        pour_clr: float | None = None
        pour_label = ""
        rgrid = self._poured_region_grids.get(layer_id)
        if rgrid is not None:
            mx, my = (x1 + x2) * 0.5, (y1 + y2) * 0.5
            for reg in rgrid.query(sbox, margin=half_w + 1.0):
                if reg.net_name == net_name:
                    continue
                if (
                    point_in_filled_region(x1, y1, reg.outer, reg.holes)
                    or point_in_filled_region(mx, my, reg.outer, reg.holes)
                    or point_in_filled_region(x2, y2, reg.outer, reg.holes)
                ):
                    clr = -half_w
                    if pour_clr is None or clr < pour_clr:
                        pour_clr = clr
                        pour_label = f"POURED({reg.net_name or 'NO_NET'}, {reg.pour_name or reg.pour_id})"

        egrid = self._poured_edge_grids.get(layer_id)
        if egrid is not None:
            for edge in egrid.query(sbox, margin=search_margin + half_w + 1.0):
                if edge.net_name == net_name:
                    continue
                clr = segment_to_segment_distance(x1, y1, x2, y2, edge.x1, edge.y1, edge.x2, edge.y2) - half_w
                if pour_clr is None or clr < pour_clr:
                    pour_clr = clr
                    pour_label = f"POURED({edge.net_name or 'NO_NET'}, {edge.pour_name or edge.pour_id})"

        # If a hard discrete obstacle violates min_clearance_mil, prioritize reporting it
        if discrete_clr is not None and discrete_clr < min_clearance_mil:
            return discrete_clr, discrete_label
        if pour_clr is not None and (discrete_clr is None or pour_clr < discrete_clr):
            return pour_clr, pour_label
        return discrete_clr, discrete_label

    def find_affected_pours(
        self,
        layer_id: int,
        vx: float,
        vy: float,
        p1: tuple[float, float],
        p2: tuple[float, float],
        margin_mil: float,
    ) -> list[CopperPour]:
        """Return same-layer `CopperPour`s whose fill boundary covers or borders the chamfered corner."""
        zones = self._pour_zones_by_layer.get(layer_id)
        if not zones:
            return []
        min_x = min(vx, p1[0], p2[0]) - margin_mil
        max_x = max(vx, p1[0], p2[0]) + margin_mil
        min_y = min(vy, p1[1], p2[1]) - margin_mil
        max_y = max(vy, p1[1], p2[1]) + margin_mil
        affected: list[CopperPour] = []
        for z in zones:
            zb = z.bbox
            if max_x < zb[0] or min_x > zb[2] or max_y < zb[1] or min_y > zb[3]:
                continue
            for poly in z.polygons:
                if (
                    segment_to_polygon_distance(p1[0], p1[1], p2[0], p2[1], poly, closed=True) <= margin_mil
                    or segment_to_polygon_distance(vx, vy, vx, vy, poly, closed=True) <= margin_mil
                ):
                    affected.append(z.pour)
                    break
        return affected


def _candidate_setbacks(d_max: float, min_chamfer: float) -> list[float]:
    ratios = (1.0, 0.85, 0.70, 0.55, 0.40)
    raw = [round(d_max * r, 4) for r in ratios if d_max * r >= min_chamfer - 1e-6]
    raw.append(round(min_chamfer, 4))
    out = sorted({round(max(min_chamfer, min(d_max, v)), 4) for v in raw if v >= min_chamfer - 1e-6}, reverse=True)
    return out


def _endpoint_at_vertex(seg: TrackSegment, vx: float, vy: float, tol: float = 1.0) -> str | None:
    d1 = math.hypot(seg.x1 - vx, seg.y1 - vy)
    d2 = math.hypot(seg.x2 - vx, seg.y2 - vy)
    if d1 <= tol and d1 <= d2:
        return "start"
    return "end" if d2 <= tol else None


def _count_corners(issues: list[CornerIssue]) -> tuple[int, int, int]:
    return (
        len(issues),
        sum(1 for a in issues if a.severity == "RIGHT_ANGLE"),
        sum(1 for a in issues if a.severity == "ACUTE"),
    )


def _check_topology_safety(
    issue: CornerIssue,
    seg_a: TrackSegment | None,
    seg_b: TrackSegment | None,
    obs_index: _ChamferObstacleIndex,
    include_acute: bool,
) -> tuple[str, str] | None:
    """Return `(reason_code, detail)` if corner cannot be safely chamfered, else None."""
    if issue.severity == "ACUTE" and not include_acute:
        return ("ACUTE_EXCLUDED", "配置为仅倒角直角拐点（include_acute=False）")
    if seg_a is None or seg_b is None:
        return ("MISSING_SEGMENT", "未能定位对应导线图元")
    if seg_a.is_arc or seg_b.is_arc:
        return ("ARC_SEGMENT", "拐点相邻图元为圆弧走线（ARC），不可按直线段原地斜切")
    if seg_a.locked or seg_b.locked:
        return ("LOCKED_TRACK", "拐点相邻导线已锁定（locked=true），禁止自动修改")

    vbox: BBox = (issue.x, issue.y, issue.x, issue.y)
    for pad in obs_index.query_pads(issue.layer_id, vbox, margin=2.0):
        if point_inside_pad(issue.x, issue.y, pad, 1.0):
            return (
                "ANCHORED_ON_PAD",
                f"拐点位于焊盘 {pad.designator}.{pad.pad_num}（网络 {pad.net_name or 'NO_NET'}）上，倒角会导致开路",
            )
    for via in obs_index.query_vias(vbox, margin=2.0):
        if math.hypot(via.x - issue.x, via.y - issue.y) <= via.diameter * 0.5 + 1.0:
            return (
                "ANCHORED_ON_VIA",
                f"拐点位于过孔 {via.via_id}（网络 {via.net_name or 'NO_NET'}）上，倒角会导致开路",
            )

    max_w = max(seg_a.width, seg_b.width)
    nearby_tracks = obs_index.query_tracks(issue.layer_id, vbox, margin=max_w + obs_index._max_track_hw + 3.0)
    incident = [
        s for s in nearby_tracks
        if s.net_name == issue.net_name and _endpoint_at_vertex(s, issue.x, issue.y, tol=1.0) is not None
    ]
    if len(incident) != 2:
        return ("MULTI_BRANCH_JUNCTION", f"拐点连接了 {len(incident)} 条同网走线（T型/星型分支），不可直接斜切")

    id_a, id_b = issue.line_ids
    for s in nearby_tracks:
        if s.line_id in (id_a, id_b) or s.net_name != issue.net_name:
            continue
        if point_to_segment_distance(issue.x, issue.y, s.x1, s.y1, s.x2, s.y2) <= (s.width + max_w) * 0.5 + 0.5:
            return ("UNSPLIT_TEE_JUNCTION", f"拐点落在同网连续走线 {s.line_id} 中段上（非分割 T 节点），不可直接斜切")
    return None


def chamfer_pcb(
    pcb: PcbModel | str | Path,
    *,
    chamfer_mil: float | None = None,
    min_chamfer_mil: float = 4.0,
    min_remaining_mil: float = 3.0,
    min_clearance_mil: float | None = None,
    board_margin_mil: float = 10.0,
    keepout_margin_mil: float = 0.0,
    min_seg_mil: float = 3.0,
    include_acute: bool = True,
    dry_run: bool = False,
    validate: bool = True,
    allow_preexisting_errors: bool = True,
    allow_active_session: bool = False,
    backup_dir: str | Path | None = None,
    cli: LcedaCli | None = None,
    lceda_bin: str | None = None,
    only_finding_ids: set[str] | frozenset[str] | None = None,
) -> ChamferReport:
    """Detect and safely 45°-chamfer PCB right-angle/acute trace corners, with snapshot writeback.

    ``only_finding_ids`` restricts the repair to the given M2 finding ids
    (``<board>|M2:<line_id_a>:<line_id_b>``, legacy board-less form also
    accepted); ``None`` keeps the legacy
    whole-board behaviour. Unselected corners are left untouched and are
    NOT recorded as skipped -- the selective-fix layer reports them.
    """
    model = load_pcb_file(Path(pcb)) if isinstance(pcb, (str, Path)) else pcb
    # P2-3 threshold resolution: explicit > caller-set design rule >
    # default.  Parsed RULE safeSpacing matrices are recorded on the
    # model but their axis semantics are unverified, so they are not
    # silently consumed; the limitation is reported instead.
    clearance_limitations: list[str] = []
    if min_clearance_mil is not None:
        clearance_source = "explicit"
    elif (model.design_rules or {}).get("chamfer_clearance_mil") is not None:
        min_clearance_mil = float(model.design_rules["chamfer_clearance_mil"])
        clearance_source = "design_rule"
    else:
        min_clearance_mil = 6.0
        clearance_source = "default"
        if (model.design_rules or {}).get("rules"):
            clearance_limitations.append(
                "工程含 RULE 安全间距矩阵，但其对象轴语义未经验证，未消费为倒角阈值；"
                "当前使用默认 6.0 mil，不宣称满足工程 design rule")
        else:
            clearance_limitations.append(
                "工程未提供可读 design rule 间距；当前使用默认 6.0 mil")
    before_issues = check_right_angles(model, min_seg_mil=min_seg_mil)
    before_total, before_right, before_acute = _count_corners(before_issues)

    live_tracks: dict[str, TrackSegment] = {t.line_id: copy.copy(t) for t in model.tracks}
    orig_tracks: dict[str, tuple[float, float, float, float]] = {
        t.line_id: (t.x1, t.y1, t.x2, t.y2) for t in model.tracks
    }
    obs_index = _ChamferObstacleIndex(model, live_tracks)
    new_chamfers: list[TrackSegment] = []
    modified_ids: set[str] = set()
    applied: list[ChamferAction] = []
    skipped: list[ChamferSkipped] = []
    affected_pour_map: dict[str, AffectedPour] = {}

    for issue in before_issues:
        id_a, id_b = issue.line_ids
        if only_finding_ids is not None:
            # Accept board-domain ids (``<board>|M2:<a>:<b>``) and the
            # legacy board-less form.
            suffix = f"M2:{min(id_a, id_b)}:{max(id_a, id_b)}"
            if not any(fid == suffix or fid.endswith("|" + suffix)
                       or fid.startswith(suffix + "#")
                       or ("|" + suffix + "#") in fid
                       for fid in only_finding_ids):
                continue
        seg_a, seg_b = live_tracks.get(id_a), live_tracks.get(id_b)

        def _record_skip(code: str, detail: str) -> None:
            skipped.append(
                ChamferSkipped(
                    issue.net_name, issue.layer_id, issue.x, issue.y,
                    issue.angle_deg, issue.severity, issue.line_ids, code, detail,
                )
            )

        block = _check_topology_safety(issue, seg_a, seg_b, obs_index, include_acute)
        if block is not None:
            _record_skip(*block)
            continue
        assert seg_a is not None and seg_b is not None

        end_a = _endpoint_at_vertex(seg_a, issue.x, issue.y, tol=1.0)
        end_b = _endpoint_at_vertex(seg_b, issue.x, issue.y, tol=1.0)
        if end_a is None or end_b is None:
            _record_skip("SEGMENT_SHIFTED", "相邻拐点调整后该顶点已变更")
            continue

        vx, vy = (seg_a.x1, seg_a.y1) if end_a == "start" else (seg_a.x2, seg_a.y2)
        ox_a, oy_a = (seg_a.x2, seg_a.y2) if end_a == "start" else (seg_a.x1, seg_a.y1)
        ox_b, oy_b = (seg_b.x2, seg_b.y2) if end_b == "start" else (seg_b.x1, seg_b.y1)
        len_a, len_b = math.hypot(ox_a - vx, oy_a - vy), math.hypot(ox_b - vx, oy_b - vy)
        if len_a < 1e-6 or len_b < 1e-6:
            _record_skip("SEGMENT_TOO_SHORT", "相邻线段长度为 0")
            continue

        uax, uay = (ox_a - vx) / len_a, (oy_a - vy) / len_a
        ubx, uby = (ox_b - vx) / len_b, (oy_b - vy) / len_b
        live_angle = math.degrees(math.acos(max(-1.0, min(1.0, uax * ubx + uay * uby))))
        if live_angle < 15.0 or live_angle > 95.0:
            _record_skip("DEGENERATE_ANGLE", f"拐角角度 {live_angle:.1f}° 超出可安全倒角范围 [15°, 95°]")
            continue

        chamfer_w = min(seg_a.width, seg_b.width)
        half_w = chamfer_w * 0.5
        preferred = chamfer_mil if chamfer_mil is not None else max(12.0, chamfer_w)
        d_max = min(preferred, len_a - min_remaining_mil - 0.01, len_b - min_remaining_mil - 0.01)
        if d_max < min_chamfer_mil:
            _record_skip(
                "SEGMENT_TOO_SHORT",
                f"相邻段长 ({len_a:.1f}, {len_b:.1f} mil) 扣除最小保留段 {min_remaining_mil:.1f} mil 后不足最小倒角 {min_chamfer_mil:.1f} mil",
            )
            continue

        chosen: tuple[float, tuple[float, float], tuple[float, float], float | None] | None = None
        last_block_code = "CLEARANCE_CONFLICT"
        last_block_detail = ""
        for d in _candidate_setbacks(d_max, min_chamfer_mil):
            p1 = (round(vx + d * uax, 4), round(vy + d * uay, 4))
            p2 = (round(vx + d * ubx, 4), round(vy + d * uby, 4))
            if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) < 1.0:
                continue

            board_err = obs_index.check_board_outline(p1, p2, half_w, board_margin_mil)
            if board_err is not None:
                last_block_code = "BOARD_EDGE_CONFLICT"
                last_block_detail = board_err
                continue

            keepout_err = obs_index.check_keepout_regions(p1, p2, half_w, issue.layer_id, keepout_margin_mil)
            if keepout_err is not None:
                last_block_code = "KEEPOUT_CONFLICT"
                last_block_detail = keepout_err
                continue

            min_clr, worst_obj = obs_index.evaluate_copper_clearance(
                p1,
                p2,
                chamfer_w,
                issue.layer_id,
                issue.net_name,
                min_clearance_mil + 4.0,
                min_clearance_mil=min_clearance_mil,
            )
            if min_clr is None or min_clr >= min_clearance_mil:
                chosen = (d, p1, p2, min_clr)
                break
            clr_txt = f"{min_clr:.2f} mil"
            if worst_obj.startswith("POURED("):
                last_block_code = "POUR_CLEARANCE_CONFLICT"
                last_block_detail = (
                    f"异网实铺铜避让冲突：即使缩小至 {d:.1f} mil 倒角，与异网 {worst_obj} 间距仅 {clr_txt} < 安全阈值 {min_clearance_mil:.1f} mil"
                )
            else:
                last_block_code = "CLEARANCE_CONFLICT"
                last_block_detail = (
                    f"狭窄冲突区：即使缩小至 {min_chamfer_mil:.1f} mil 倒角，与异网 {worst_obj} 间距仅 {clr_txt} < 安全阈值 {min_clearance_mil:.1f} mil"
                )

        if chosen is None:
            _record_skip(last_block_code, last_block_detail or "倒角安全预检未通过")
            continue

        d_ok, p1, p2, min_clr = chosen
        if end_a == "start":
            seg_a.x1, seg_a.y1 = p1
        else:
            seg_a.x2, seg_a.y2 = p1
        if end_b == "start":
            seg_b.x1, seg_b.y1 = p2
        else:
            seg_b.x2, seg_b.y2 = p2

        modified_ids.update((id_a, id_b))
        temp_id = f"dry_chamfer_{len(applied) + 1}"
        new_seg = TrackSegment(temp_id, issue.net_name, issue.layer_id, p1[0], p1[1], p2[0], p2[1], chamfer_w, False)
        new_chamfers.append(new_seg)
        # Keep spatial index synchronized for subsequent chained corners
        obs_index.upsert_track(seg_a)
        obs_index.upsert_track(seg_b)
        obs_index.upsert_track(new_seg)

        hit_pours = obs_index.find_affected_pours(
            issue.layer_id, vx, vy, p1, p2, margin_mil=half_w + min_clearance_mil + 20.0
        )
        hit_ids: list[str] = []
        for pr in hit_pours:
            hit_ids.append(pr.pour_id)
            if pr.pour_id in affected_pour_map:
                affected_pour_map[pr.pour_id].affected_corners += 1
            else:
                affected_pour_map[pr.pour_id] = AffectedPour(
                    pour_id=pr.pour_id,
                    net_name=pr.net_name,
                    layer_id=pr.layer_id,
                    name=pr.name or pr.pour_id,
                    affected_corners=1,
                )

        applied.append(
            ChamferAction(
                issue.net_name, issue.layer_id, vx, vy, live_angle, issue.severity,
                (id_a, id_b), temp_id, d_ok, p1, p2, chamfer_w, min_clr,
                affected_pour_ids=hit_ids,
            )
        )

    affected_pours = sorted(
        affected_pour_map.values(),
        key=lambda p: (p.layer_id, p.net_name, p.name, p.pour_id),
    )
    notices: list[str] = []
    if affected_pours:
        pour_desc = "、".join(f"L{p.layer_id}:{p.name}({p.net_name or 'NO_NET'})" for p in affected_pours)
        notices.append(
            f"本次倒角共影响 {len(affected_pours)} 处同层铺铜（{pour_desc}），写回后请在嘉立创 EDA 中执行「重建铺铜」（Shift+B）以更新铺铜避让间隙。"
        )

    writeback_res: WriteBackResult | None = None
    if not dry_run and applied:
        writer = Epcb2Writer(model.pcb_path)
        for lid in sorted(modified_ids):
            seg = live_tracks[lid]
            writer.update_record("LINE", lid, {"startX": seg.x1, "startY": seg.y1, "endX": seg.x2, "endY": seg.y2})
        for action in applied:
            template = writer.get_record("LINE", action.line_ids[0]) or {}
            payload = {
                "partitionId": template.get("partitionId", ""),
                "groupId": 0,
                "netName": action.net_name,
                "layerId": action.layer_id,
                "startX": action.p1[0],
                "startY": action.p1[1],
                "endX": action.p2[0],
                "endY": action.p2[1],
                "width": action.width_mil,
                "locked": False,
                "zIndex": -1,
            }
            action.chamfer_line_id, _ = writer.add_record("LINE", payload)

        writeback_res = writer.commit(
            backup_dir=backup_dir,
            validate=validate,
            lenient=True,
            allow_preexisting_errors=allow_preexisting_errors,
            allow_active_session=allow_active_session,
            cli=cli,
            lceda_bin=lceda_bin,
        )
        after_issues = check_right_angles(load_pcb_file(model.pcb_path), min_seg_mil=min_seg_mil)
    else:
        sim_pcb = copy.copy(model)
        sim_pcb.tracks = list(live_tracks.values()) + new_chamfers
        after_issues = check_right_angles(sim_pcb, min_seg_mil=min_seg_mil)

    after_total, after_right, after_acute = _count_corners(after_issues)
    modify_line_ops: list[dict[str, Any]] = []
    for lid in sorted(modified_ids):
        seg = live_tracks[lid]
        ox1, oy1, ox2, oy2 = orig_tracks.get(lid, (seg.x1, seg.y1, seg.x2, seg.y2))
        modify_line_ops.append(
            {
                "primitiveId": lid,
                "net": seg.net_name,
                "layer": int(seg.layer_id),
                "lineWidth": round(float(seg.width), 4),
                # R4-01: chamfer never changes a segment's width, so the
                # old width equals the new one; recording it lets
                # reconcile's isOld branch compare width symmetrically
                # with isNew instead of judging by endpoints alone.
                "oldLineWidth": round(float(seg.width), 4),
                "oldStartX": round(float(ox1), 4),
                "oldStartY": round(float(oy1), 4),
                "oldEndX": round(float(ox2), 4),
                "oldEndY": round(float(oy2), 4),
                "startX": round(float(seg.x1), 4),
                "startY": round(float(seg.y1), 4),
                "endX": round(float(seg.x2), 4),
                "endY": round(float(seg.y2), 4),
            }
        )
    create_line_ops: list[dict[str, Any]] = [
        {
            "net": act.net_name,
            "layer": int(act.layer_id),
            "startX": round(float(act.p1[0]), 4),
            "startY": round(float(act.p1[1]), 4),
            "endX": round(float(act.p2[0]), 4),
            "endY": round(float(act.p2[1]), 4),
            "lineWidth": round(float(act.width_mil), 4),
            "primitiveLock": False,
        }
        for act in applied
    ]
    chamfer_canvas_ops = build_chamfer_canvas_ops(modify_line_ops, create_line_ops, affected_pours)

    return ChamferReport(
        pcb_path=str(model.pcb_path),
        dry_run=dry_run,
        before_total_corners=before_total,
        before_right_angles=before_right,
        before_acute_angles=before_acute,
        after_total_corners=after_total,
        after_right_angles=after_right,
        after_acute_angles=after_acute,
        applied=applied,
        skipped=skipped,
        affected_pours=affected_pours,
        notices=notices,
        canvas_ops=chamfer_canvas_ops,
        writeback=writeback_res,
        clearance_threshold_mil=float(min_clearance_mil),
        clearance_threshold_source=clearance_source,
        limitations=clearance_limitations,
    )
