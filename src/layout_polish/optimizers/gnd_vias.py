"""M3/M5: Collision-safe capacitor & power-module GND via auto-placement optimizer.

Finds SMD GND pads flagged by M3 (`GND_VIA_TOO_FAR` / `MISSING_GND_VIA`) and optionally
M5 power-module checks (`FAR_CAP_GND_VIA` / `FAR_POWER_GND_VIA`), searches concentric
candidate rings using 2D spatial hashing across all copper layers, places a through-hole
GND via plus a short same-layer fanout trace with full DRC clearance pre-checks, and
writes back safely via `Epcb2Writer` (snapshot + LF + `lceda-pro format validate`).

Repair-credibility rule (2026-12-20): a placed via only counts as a repair
when it lands on a same-net pour on another layer (`lands_on_ref_pour`).
A candidate that would merely shorten the pad-to-via distance without
connecting to a same-net plane is NOT placed and NOT counted as fixed; it
is reported as a downgraded skip (``NO_REF_POUR_LANDING`` /
「仅缩短距离未接平面」). The before/after counts use the same caliber:
only landed vias enter the after simulation, so floating vias can never
clear a finding count.
"""

from __future__ import annotations

import copy
import math
import statistics
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from layout_polish.bridge.lceda_cli import LcedaCli
from layout_polish.optimizers.canvas_ops import build_gnd_vias_canvas_ops
from layout_polish.optimizers.geometry2d import (
    SpatialHash2D,
    _iter_pour_polygons,
    classify_board_polygons,
    decode_outline_polygons,
    pad_world_aabb,
    point_in_filled_region,
    point_in_polygon,
    point_to_segment_distance,
    polygon_bbox,
    segment_inside_polygon,
    segment_to_pad_distance,
    segment_to_polygon_distance,
    segment_to_segment_distance,
)
from layout_polish.parser.epcb2_writer import Epcb2Writer, WriteBackResult
from layout_polish.parser.eprj3_loader import (
    ComponentItem,
    PadWorld,
    PcbModel,
    TrackSegment,
    ViaItem,
    load_pcb_file,
)

MIL_TO_MM = 0.0254
MM_TO_MIL = 1.0 / MIL_TO_MM
_GND_VIA_ISSUE_TYPES = frozenset({"GND_VIA_TOO_FAR", "MISSING_GND_VIA"})
_M5_VIA_ISSUE_CODES = frozenset({"FAR_CAP_GND_VIA", "FAR_POWER_GND_VIA"})


@dataclass
class PlacedGndVia:
    designator: str
    pad_num: str
    net_name: str
    layer_id: int
    pad_x: float
    pad_y: float
    via_id: str
    via_x: float
    via_y: float
    via_diameter_mil: float
    hole_diameter_mil: float
    fanout_line_id: str
    fanout_width_mil: float
    before_dist_mm: float | None
    after_dist_mm: float
    lands_on_ref_pour: bool = False
    source_module: str = "M3"

    def to_dict(self) -> dict[str, Any]:
        return {
            "designator": self.designator,
            "pad_num": self.pad_num,
            "net": self.net_name,
            "layerId": self.layer_id,
            "pad_mil": [round(self.pad_x, 3), round(self.pad_y, 3)],
            "via_id": self.via_id,
            "via_mil": [round(self.via_x, 3), round(self.via_y, 3)],
            "via_diameter_mil": round(self.via_diameter_mil, 3),
            "hole_diameter_mil": round(self.hole_diameter_mil, 3),
            "fanout_line_id": self.fanout_line_id,
            "fanout_width_mil": round(self.fanout_width_mil, 3),
            "before_dist_mm": round(self.before_dist_mm, 3) if self.before_dist_mm is not None else None,
            "after_dist_mm": round(self.after_dist_mm, 3),
            "lands_on_ref_pour": self.lands_on_ref_pour,
            # Only a via landing on a same-net plane counts as a repair.
            "repair_status": (
                "landed_on_ref_pour" if self.lands_on_ref_pour
                else "downgraded_no_ref_pour"
            ),
            "counts_as_fixed": bool(self.lands_on_ref_pour),
            "source_module": self.source_module,
        }


@dataclass
class SkippedGndVia:
    designator: str
    pad_num: str
    net_name: str
    layer_id: int
    pad_x: float
    pad_y: float
    reason_code: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "designator": self.designator,
            "pad_num": self.pad_num,
            "net": self.net_name,
            "layerId": self.layer_id,
            "pad_mil": [round(self.pad_x, 3), round(self.pad_y, 3)],
            "reason_code": self.reason_code,
            "detail": self.detail,
        }


@dataclass
class GndViaReport:
    pcb_path: str
    dry_run: bool
    max_gnd_via_mm: float
    before_far_vias: int
    after_far_vias: int
    before_m5_far_vias: int = 0
    after_m5_far_vias: int = 0
    placed: list[PlacedGndVia] = field(default_factory=list)
    skipped: list[SkippedGndVia] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    canvas_ops: dict[str, Any] = field(default_factory=dict)
    writeback: WriteBackResult | None = None

    @property
    def rebuild_pour_required(self) -> bool:
        return bool(self.placed)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pcb_path": self.pcb_path,
            "dry_run": self.dry_run,
            "max_gnd_via_mm": round(self.max_gnd_via_mm, 3),
            "before": {
                "m3_far_vias": self.before_far_vias,
                "m5_far_vias": self.before_m5_far_vias,
            },
            "after": {
                "m3_far_vias": self.after_far_vias,
                "m5_far_vias": self.after_m5_far_vias,
            },
            "summary": {
                "placed_count": len(self.placed),
                "landed_on_ref_pour_count": sum(
                    1 for p in self.placed if p.lands_on_ref_pour),
                "floating_count": sum(
                    1 for p in self.placed if not p.lands_on_ref_pour),
                "downgraded_no_ref_pour_count": sum(
                    1 for s in self.skipped
                    if s.reason_code == "NO_REF_POUR_LANDING"),
                "skipped_count": len(self.skipped),
                "fixed_m3_vias": max(0, self.before_far_vias - self.after_far_vias),
                "fixed_m5_vias": max(
                    0, self.before_m5_far_vias - self.after_m5_far_vias),
                "rebuild_pour_required": self.rebuild_pour_required,
            },
            "placed": [p.to_dict() for p in self.placed],
            "skipped": [s.to_dict() for s in self.skipped],
            "notices": list(self.notices),
            "canvas_ops": self.canvas_ops,
            "writeback": self.writeback.to_dict() if self.writeback is not None else None,
        }


class _ViaObstacleIndex:
    """Multi-layer 2D spatial hash for fast collision pre-checking of through-hole vias & fanouts."""

    def __init__(self, pcb: PcbModel) -> None:
        self.all_pads = SpatialHash2D(cell_size=120.0)
        self.all_vias = SpatialHash2D(cell_size=120.0)
        self.all_tracks = SpatialHash2D(cell_size=160.0)
        self.layer_tracks: dict[int, SpatialHash2D] = {}
        self.layer_pours: dict[int, list[tuple[str, list[tuple[float, float]], list[list[tuple[float, float]]], tuple[float, float, float, float]]]] = {}
        self.keepouts: list[tuple[int, list[tuple[float, float]], tuple[float, float, float, float]]] = []
        self.outer_outlines: list[list[tuple[float, float]]] = []
        self.cutouts: list[list[tuple[float, float]]] = []

        raw_outlines = [p for p in decode_outline_polygons(pcb.board_outline) if len(p) >= 3]
        self.outer_outlines, inner_cuts = classify_board_polygons(raw_outlines)
        self.cutouts = list(inner_cuts) + [p for p in decode_outline_polygons(pcb.board_cutouts) if len(p) >= 3]

        for kr in pcb.keepout_regions:
            if not kr.prohibit_types or "COPPER" in kr.prohibit_types or "VIA" in kr.prohibit_types:
                for poly in _iter_pour_polygons(kr.path):
                    if len(poly) >= 3:
                        self.keepouts.append((int(kr.layer_id), poly, polygon_bbox(poly)))

        for comp in pcb.components.values():
            for pad in comp.pads:
                box = pad_world_aabb(pad, margin=0.0)
                self.all_pads.insert(box, pad, key=(comp.comp_id, pad.pad_id))

        for v in pcb.vias:
            r = v.diameter * 0.5
            self.all_vias.insert((v.x - r, v.y - r, v.x + r, v.y + r), v, key=v.via_id)

        for tr in pcb.tracks:
            self.add_track(tr)

        for pr in pcb.pours:
            for outer, holes in pr.filled_regions:
                if len(outer) >= 3:
                    self.layer_pours.setdefault(int(pr.layer_id), []).append(
                        (pr.net_name, outer, holes, polygon_bbox(outer))
                    )

    def add_via(self, v: ViaItem) -> None:
        r = v.diameter * 0.5
        self.all_vias.insert((v.x - r, v.y - r, v.x + r, v.y + r), v, key=v.via_id)

    def add_track(self, tr: TrackSegment) -> None:
        hw = max(tr.width, 4.0) * 0.5
        box = (
            min(tr.x1, tr.x2) - hw,
            min(tr.y1, tr.y2) - hw,
            max(tr.x1, tr.x2) + hw,
            max(tr.y1, tr.y2) + hw,
        )
        self.all_tracks.insert(box, tr, key=tr.line_id)
        lhash = self.layer_tracks.setdefault(int(tr.layer_id), SpatialHash2D(cell_size=160.0))
        lhash.insert(box, tr, key=tr.line_id)

    def _inside_board(self, x: float, y: float, margin: float) -> bool:
        # Missing / unusable outline: never assume a point is safely inside the board.
        if not self.outer_outlines:
            return False
        in_any = False
        for poly in self.outer_outlines:
            if point_in_polygon(x, y, poly, margin=0.0):
                if segment_to_polygon_distance(x, y, x, y, poly, closed=False) >= margin:
                    # Check closing edge too
                    d_close = point_to_segment_distance(
                        x, y, poly[-1][0], poly[-1][1], poly[0][0], poly[0][1]
                    )
                    if d_close >= margin:
                        in_any = True
                        break
        if not in_any:
            return False
        for cut in self.cutouts:
            if point_in_polygon(x, y, cut, margin=margin):
                return False
        return True

    def _segment_inside_board(
        self, ax: float, ay: float, bx: float, by: float, margin: float
    ) -> bool:
        """Return True when segment a->b stays strictly inside the board and outside cutouts.

        A point-only check is insufficient: the fanout trace can leave a concave
        outline or cross a cutout between its two endpoints.
        """
        if not self.outer_outlines:
            return False
        in_any = False
        for poly in self.outer_outlines:
            if segment_inside_polygon(ax, ay, bx, by, poly, margin=margin):
                in_any = True
                break
        if not in_any:
            return False
        eps = 1e-6
        for cut in self.cutouts:
            if point_in_polygon(ax, ay, cut, margin=margin) or point_in_polygon(
                bx, by, cut, margin=margin
            ):
                return False
            d_cut = segment_to_polygon_distance(ax, ay, bx, by, cut, closed=True)
            if margin > 0.0:
                if d_cut < margin - eps:
                    return False
            elif d_cut <= eps:
                return False
        return True

    def is_via_and_fanout_safe(
        self,
        pad: PadWorld,
        vx: float,
        vy: float,
        via_radius: float,
        fanout_width: float,
        min_clearance: float,
        board_margin: float,
    ) -> bool:
        net = pad.net_name
        layer_id = int(pad.layer_id)
        via_need = via_radius + min_clearance
        fanout_half = fanout_width * 0.5

        if not self._inside_board(vx, vy, via_radius + board_margin):
            return False
        # The fanout copper (pad -> via) must stay inside the board outline and
        # clear every cutout too; endpoints alone do not prove a straight segment is safe.
        fanout_board_margin = fanout_half + board_margin
        if not self._segment_inside_board(pad.x, pad.y, vx, vy, fanout_board_margin):
            return False

        # Keepouts: via pierces all layers; fanout stays on pad.layer_id
        for klid, kpoly, kbox in self.keepouts:
            if kbox[0] - via_need <= vx <= kbox[2] + via_need and kbox[1] - via_need <= vy <= kbox[3] + via_need:
                if point_in_polygon(vx, vy, kpoly, margin=via_need):
                    return False
            if klid in (layer_id, 12):
                if segment_to_polygon_distance(pad.x, pad.y, vx, vy, kpoly, closed=True) < fanout_half + min_clearance:
                    return False

        # All pads on all layers must clear the via barrel (no via-in-pad);
        # other-net pads on pad.layer_id (or THT) must clear the fanout trace.
        qbox = (
            min(pad.x, vx) - via_need - 10.0,
            min(pad.y, vy) - via_need - 10.0,
            max(pad.x, vx) + via_need + 10.0,
            max(pad.y, vy) + via_need + 10.0,
        )
        for other_pad in self.all_pads.query(qbox, margin=min_clearance):
            if segment_to_pad_distance(vx, vy, vx, vy, other_pad) < via_need - 1e-6:
                return False
            if other_pad.net_name != net and (other_pad.is_through_hole or int(other_pad.layer_id) == layer_id):
                if segment_to_pad_distance(pad.x, pad.y, vx, vy, other_pad) < fanout_half + min_clearance - 1e-6:
                    return False

        # All existing / newly placed vias
        for other_via in self.all_vias.query(qbox, margin=via_need + 20.0):
            o_rad = other_via.diameter * 0.5
            if math.hypot(vx - other_via.x, vy - other_via.y) < via_radius + o_rad + min_clearance - 1e-6:
                return False
            if other_via.net_name != net:
                if (
                    point_to_segment_distance(other_via.x, other_via.y, pad.x, pad.y, vx, vy)
                    < fanout_half + o_rad + min_clearance - 1e-6
                ):
                    return False

        # All other-net tracks across ALL copper layers must clear the via barrel
        vbox = (vx - via_need - 12.0, vy - via_need - 12.0, vx + via_need + 12.0, vy + via_need + 12.0)
        for tr in self.all_tracks.query(vbox, margin=min_clearance):
            if tr.net_name == net:
                continue
            if point_to_segment_distance(vx, vy, tr.x1, tr.y1, tr.x2, tr.y2) < via_radius + tr.width * 0.5 + min_clearance - 1e-6:
                return False

        # Other-net tracks on pad.layer_id must clear the fanout trace
        lhash = self.layer_tracks.get(layer_id)
        if lhash is not None:
            fbox = (
                min(pad.x, vx) - fanout_half - min_clearance - 12.0,
                min(pad.y, vy) - fanout_half - min_clearance - 12.0,
                max(pad.x, vx) + fanout_half + min_clearance + 12.0,
                max(pad.y, vy) + fanout_half + min_clearance + 12.0,
            )
            for tr in lhash.query(fbox, margin=min_clearance):
                if tr.net_name == net:
                    continue
                if (
                    segment_to_segment_distance(pad.x, pad.y, vx, vy, tr.x1, tr.y1, tr.x2, tr.y2)
                    < fanout_half + tr.width * 0.5 + min_clearance - 1e-6
                ):
                    return False

        return True

    def is_via_safe(
        self,
        vx: float,
        vy: float,
        net: str,
        via_radius: float,
        min_clearance: float,
        board_margin: float,
    ) -> bool:
        """Clearance check for a bare through via (no fanout trace).

        Used by the stitching-via optimizer: board containment, keepouts
        on every layer, and barrel clearance against all pads, vias and
        other-net tracks on all copper layers.
        """
        via_need = via_radius + min_clearance
        if not self._inside_board(vx, vy, via_radius + board_margin):
            return False
        for _klid, kpoly, kbox in self.keepouts:
            if kbox[0] - via_need <= vx <= kbox[2] + via_need and kbox[1] - via_need <= vy <= kbox[3] + via_need:
                if point_in_polygon(vx, vy, kpoly, margin=via_need):
                    return False
        qbox = (vx - via_need - 10.0, vy - via_need - 10.0,
                vx + via_need + 10.0, vy + via_need + 10.0)
        for other_pad in self.all_pads.query(qbox, margin=min_clearance):
            if segment_to_pad_distance(vx, vy, vx, vy, other_pad) < via_need - 1e-6:
                return False
        for other_via in self.all_vias.query(qbox, margin=via_need + 20.0):
            o_rad = other_via.diameter * 0.5
            if math.hypot(vx - other_via.x, vy - other_via.y) < via_radius + o_rad + min_clearance - 1e-6:
                return False
        vbox = (vx - via_need - 12.0, vy - via_need - 12.0,
                vx + via_need + 12.0, vy + via_need + 12.0)
        for tr in self.all_tracks.query(vbox, margin=min_clearance):
            if tr.net_name == net:
                continue
            if point_to_segment_distance(vx, vy, tr.x1, tr.y1, tr.x2, tr.y2) < via_radius + tr.width * 0.5 + min_clearance - 1e-6:
                return False
        return True

    def evaluate_pour_stitch(self, vx: float, vy: float, pad_layer: int, net: str) -> tuple[bool, bool]:
        """Return `(lands_on_other_layer_same_net_pour, pierces_other_net_pour)`."""
        hits_ref_same = False
        hits_other_net = False
        for lid, regions in self.layer_pours.items():
            for pnet, outer, holes, pbox in regions:
                if not (pbox[0] <= vx <= pbox[2] and pbox[1] <= vy <= pbox[3]):
                    continue
                if point_in_filled_region(vx, vy, outer, holes):
                    if pnet == net:
                        if lid != pad_layer:
                            hits_ref_same = True
                    else:
                        hits_other_net = True
        return (hits_ref_same, hits_other_net)


def _infer_board_via_spec(pcb: PcbModel) -> tuple[float, float]:
    """Return median `(via_diameter_mil, hole_diameter_mil)` from existing board vias (or JLC defaults)."""
    diams = [v.diameter for v in pcb.vias if 12.0 <= v.diameter <= 48.0]
    holes = [v.hole_diameter for v in pcb.vias if 6.0 <= v.hole_diameter <= 28.0]
    via_d = round(float(statistics.median(diams)), 4) if diams else 24.0
    hole_d = round(float(statistics.median(holes)), 4) if holes else 12.0
    if hole_d >= via_d - 4.0:
        hole_d = max(6.0, via_d - 10.0)
    return (via_d, hole_d)


def _nearest_same_net_via_mm(pad: PadWorld, vias: list[ViaItem]) -> float | None:
    best: float | None = None
    for v in vias:
        if v.net_name != pad.net_name:
            continue
        d = math.hypot(v.x - pad.x, v.y - pad.y) * MIL_TO_MM
        if best is None or d < best:
            best = d
    return best


def _find_via_candidates(
    comp: ComponentItem,
    pad: PadWorld,
    obs: _ViaObstacleIndex,
    *,
    via_radius: float,
    fanout_width: float,
    min_clearance: float,
    board_margin: float,
    max_offset_mil: float,
) -> tuple[tuple[float, float, bool] | None, tuple[float, float, bool] | None]:
    """Return ``(landed, floating)`` best candidates.

    ``landed`` lands on a same-net pour on another layer and is the only
    kind that may be placed / counted as a repair. ``floating`` is the
    best clearance-safe candidate that does NOT land on a same-net plane;
    it is returned only so the caller can report the downgrade
    (「仅缩短距离未接平面」) — it must never be placed as a fix.
    """
    pad_box = pad_world_aabb(pad, margin=0.0)
    pad_half_x = (pad_box[2] - pad_box[0]) * 0.5
    pad_half_y = (pad_box[3] - pad_box[1]) * 0.5
    base_min_r = max(min(pad_half_x, pad_half_y) + via_radius + min_clearance + 2.0, 22.0)
    max_r = max(base_min_r + 12.0, max_offset_mil)

    radii = [
        base_min_r + (max_r - base_min_r) * (k / 6.0)
        for k in range(7)
    ]
    # 24 angles around the pad (every 15 deg), checking cardinal & 45 deg first
    angles_deg = [0.0, 90.0, 180.0, 270.0, 45.0, 135.0, 225.0, 315.0] + [
        float(a) for a in range(15, 360, 15) if a % 45 != 0
    ]

    best_landed: tuple[float, tuple[float, float, bool]] | None = None
    best_floating: tuple[float, tuple[float, float, bool]] | None = None
    body_box = comp.outline_bbox

    for r in radii:
        for deg in angles_deg:
            rad = math.radians(deg)
            vx = round(pad.x + r * math.cos(rad), 2)
            vy = round(pad.y + r * math.sin(rad), 2)
            if not obs.is_via_and_fanout_safe(
                pad, vx, vy, via_radius, fanout_width, min_clearance, board_margin
            ):
                continue
            hits_ref, hits_other = obs.evaluate_pour_stitch(vx, vy, int(pad.layer_id), pad.net_name)
            score = r
            if hits_other:
                score += 45.0
            if deg % 90.0 == 0.0:
                score -= 4.0
            elif deg % 45.0 == 0.0:
                score -= 2.0
            if body_box is not None:
                if body_box[0] <= vx <= body_box[2] and body_box[1] <= vy <= body_box[3]:
                    score += 10.0
            if hits_ref:
                if best_landed is None or score < best_landed[0]:
                    best_landed = (score, (vx, vy, True))
            elif best_floating is None or score < best_floating[0]:
                best_floating = (score, (vx, vy, False))
    return (
        best_landed[1] if best_landed is not None else None,
        best_floating[1] if best_floating is not None else None,
    )


def _find_best_via_candidate(
    comp: ComponentItem,
    pad: PadWorld,
    obs: _ViaObstacleIndex,
    *,
    via_radius: float,
    fanout_width: float,
    min_clearance: float,
    board_margin: float,
    max_offset_mil: float,
) -> tuple[float, float, bool] | None:
    """Best candidate that lands on a same-net plane, or ``None``.

    Floating candidates (distance-only, no plane connection) are never
    returned here: placing one would clear the distance checker without
    improving the return path — a fake repair.
    """
    landed, _floating = _find_via_candidates(
        comp, pad, obs,
        via_radius=via_radius, fanout_width=fanout_width,
        min_clearance=min_clearance, board_margin=board_margin,
        max_offset_mil=max_offset_mil,
    )
    return landed


def _collect_target_pads(
    pcb: PcbModel,
    *,
    max_gnd_via_mm: float,
    include_power_modules: bool,
    schematic: Any = None,
    only_designators: set[str] | frozenset[str] | None = None,
) -> tuple[list[tuple[ComponentItem, PadWorld, float | None, str]], int, int]:
    from layout_polish.checkers.decoupling import check_decoupling
    from layout_polish.checkers.ground_plane import check_ground_system

    comp_by_des = {c.designator: c for c in pcb.components.values() if c.designator}
    decouple = check_decoupling(pcb, max_gnd_via_dist_mm=max_gnd_via_mm)
    m3_far_issues = [i for i in decouple if i.issue_type in _GND_VIA_ISSUE_TYPES]

    m5_far_issues: list[Any] = []
    if include_power_modules:
        ground = check_ground_system(pcb, schematic=schematic)
        m5_far_issues = [i for i in ground.issues if i.code in _M5_VIA_ISSUE_CODES]

    targets: list[tuple[ComponentItem, PadWorld, float | None, str]] = []
    seen_pads: set[tuple[str, str]] = set()

    def _add_comp_gnd_pad(des: str, net_hint: str | None, dist_mm: float | None, source: str) -> None:
        comp = comp_by_des.get(des)
        if comp is None:
            return
        gnd_pads = [
            p for p in comp.pads
            if not p.is_through_hole
            and p.net_name
            and (
                (net_hint and p.net_name == net_hint)
                or p.net_name.upper() in ("GND", "AGND", "DGND", "PGND", "GNDA", "GNDD", "GNDP", "VSS", "VSSA", "VSSD")
            )
        ]
        if not gnd_pads:
            return
        # Pick the SMD GND pad farthest from existing same-net vias
        pad = max(
            gnd_pads,
            key=lambda p: _nearest_same_net_via_mm(p, pcb.vias) or 1e9,
        )
        key = (comp.comp_id, pad.pad_id)
        if key in seen_pads:
            return
        seen_pads.add(key)
        cur_d = _nearest_same_net_via_mm(pad, pcb.vias)
        targets.append((comp, pad, cur_d if cur_d is not None else dist_mm, source))

    for iss in m3_far_issues:
        if iss.nearest_cap:
            if only_designators is not None and iss.nearest_cap not in only_designators:
                continue
            _add_comp_gnd_pad(iss.nearest_cap, None, iss.distance_mm, "M3")

    for iss in m5_far_issues:
        if iss.designator:
            if only_designators is not None and iss.designator not in only_designators:
                continue
            _add_comp_gnd_pad(iss.designator, iss.net_name, None, "M5")

    return (targets, len(m3_far_issues), len(m5_far_issues))


def place_gnd_vias(
    pcb: PcbModel,
    *,
    schematic: Any = None,
    dry_run: bool = False,
    max_gnd_via_mm: float = 3.0,
    max_offset_mm: float = 1.6,
    via_diameter_mil: float | None = None,
    hole_diameter_mil: float | None = None,
    fanout_width_mil: float = 12.0,
    min_clearance_mil: float = 6.0,
    board_margin_mil: float = 15.0,
    include_power_modules: bool = True,
    validate: bool = True,
    allow_preexisting_errors: bool = True,
    allow_active_session: bool = False,
    backup_dir: str | Path | None = None,
    cli: LcedaCli | None = None,
    lceda_bin: str | None = None,
    only_designators: set[str] | frozenset[str] | None = None,
) -> GndViaReport:
    """Safely place nearby GND vias + short fanout traces for far-GND-via capacitors & power ICs.

    ``only_designators`` restricts via placement to the given component
    designators (the fix targets of the selected M3/M5 findings);
    ``None`` keeps the legacy whole-board behaviour.
    """
    default_vd, default_hd = _infer_board_via_spec(pcb)
    vd = float(via_diameter_mil) if via_diameter_mil is not None else default_vd
    hd = float(hole_diameter_mil) if hole_diameter_mil is not None else default_hd
    if hd >= vd - 4.0:
        hd = max(6.0, vd - 8.0)
    via_radius = vd * 0.5
    max_offset_mil = max(35.0, float(max_offset_mm) * MM_TO_MIL)

    targets, before_m3, before_m5 = _collect_target_pads(
        pcb,
        max_gnd_via_mm=max_gnd_via_mm,
        include_power_modules=include_power_modules,
        schematic=schematic,
        only_designators=only_designators,
    )

    obs = _ViaObstacleIndex(pcb)
    live_vias = list(pcb.vias)
    live_tracks = list(pcb.tracks)
    placed: list[PlacedGndVia] = []
    skipped: list[SkippedGndVia] = []

    for comp, pad, before_dist_mm, source_mod in targets:
        # Re-check whether an earlier newly placed via already satisfies this pad
        live_dist = _nearest_same_net_via_mm(pad, live_vias)
        if live_dist is not None and live_dist <= max_gnd_via_mm:
            continue

        fw = max(8.0, min(float(fanout_width_mil), max(8.0, min(pad.width, pad.height))))
        cand, floating = _find_via_candidates(
            comp,
            pad,
            obs,
            via_radius=via_radius,
            fanout_width=fw,
            min_clearance=float(min_clearance_mil),
            board_margin=float(board_margin_mil),
            max_offset_mil=max_offset_mil,
        )
        if cand is None:
            # One gentle retry expanding search radius up to 75% of max_gnd_via_mm
            expanded_max = max(max_offset_mil, min(max_gnd_via_mm * MM_TO_MIL * 0.75, 95.0))
            if expanded_max > max_offset_mil + 2.0:
                cand, floating2 = _find_via_candidates(
                    comp,
                    pad,
                    obs,
                    via_radius=via_radius,
                    fanout_width=fw,
                    min_clearance=float(min_clearance_mil),
                    board_margin=float(board_margin_mil),
                    max_offset_mil=expanded_max,
                )
                if floating is None:
                    floating = floating2

        if cand is None:
            if floating is not None:
                # Downgrade, never a fake repair: a clearance-safe spot
                # exists but no same-net plane to land on. Placing it
                # would only shorten the measured distance. Do not
                # place it and do not count the finding as fixed.
                fx, fy, _ = floating
                fdist = math.hypot(fx - pad.x, fy - pad.y) * MIL_TO_MM
                skipped.append(
                    SkippedGndVia(
                        designator=comp.designator,
                        pad_num=pad.pad_num,
                        net_name=pad.net_name,
                        layer_id=int(pad.layer_id),
                        pad_x=pad.x,
                        pad_y=pad.y,
                        reason_code="NO_REF_POUR_LANDING",
                        detail=(
                            f"{comp.designator}.{pad.pad_num} 附近无可落的同网地平面铺铜："
                            f"最近安全位置 ({fx:.1f}, {fy:.1f}) 距焊盘 {fdist:.2f}mm "
                            "仅缩短距离未接平面，未打孔、不计已修复；"
                            "需先有同网参考平面铺铜（或改布局/铺铜）再补孔。"
                        ),
                    )
                )
            else:
                skipped.append(
                    SkippedGndVia(
                        designator=comp.designator,
                        pad_num=pad.pad_num,
                        net_name=pad.net_name,
                        layer_id=int(pad.layer_id),
                        pad_x=pad.x,
                        pad_y=pad.y,
                        reason_code="NO_SAFE_CLEARANCE",
                        detail=f"{comp.designator}.{pad.pad_num} 周围 {max_offset_mm:.1f}mm 内无满足 {min_clearance_mil:.1f}mil 间距的安全打孔位置，已安全跳过。",
                    )
                )
            continue

        vx, vy, hits_ref = cand
        via_temp_id = f"dry_gnd_via_{len(placed) + 1}"
        line_temp_id = f"dry_gnd_fanout_{len(placed) + 1}"
        after_dist = math.hypot(vx - pad.x, vy - pad.y) * MIL_TO_MM

        new_via = ViaItem(
            via_id=via_temp_id,
            net_name=pad.net_name,
            x=vx,
            y=vy,
            diameter=vd,
            hole_diameter=hd,
        )
        new_line = TrackSegment(
            line_id=line_temp_id,
            net_name=pad.net_name,
            layer_id=int(pad.layer_id),
            x1=pad.x,
            y1=pad.y,
            x2=vx,
            y2=vy,
            width=fw,
            locked=False,
        )
        live_vias.append(new_via)
        live_tracks.append(new_line)
        obs.add_via(new_via)
        obs.add_track(new_line)

        placed.append(
            PlacedGndVia(
                designator=comp.designator,
                pad_num=pad.pad_num,
                net_name=pad.net_name,
                layer_id=int(pad.layer_id),
                pad_x=pad.x,
                pad_y=pad.y,
                via_id=via_temp_id,
                via_x=vx,
                via_y=vy,
                via_diameter_mil=vd,
                hole_diameter_mil=hd,
                fanout_line_id=line_temp_id,
                fanout_width_mil=fw,
                before_dist_mm=before_dist_mm,
                after_dist_mm=after_dist,
                lands_on_ref_pour=hits_ref,
                source_module=source_mod,
            )
        )

    # Invariant: every placed via lands on a same-net plane. Anything
    # else must have been downgraded to a skip above, never placed.
    assert all(p.lands_on_ref_pour for p in placed), "floating via placed"
    notices: list[str] = []
    downgraded = [s for s in skipped if s.reason_code == "NO_REF_POUR_LANDING"]
    if downgraded:
        notices.append(
            f"{len(downgraded)} 处因无同网地平面可落已降级为「仅缩短距离未接平面」："
            "未打孔、不计已修复，after 计数与 before 同口径（悬空孔不清零）。"
        )
    pour_layers = sorted({int(p.layer_id) for p in pcb.pours})
    if placed and pour_layers:
        notices.append(
            f"本次新增了 {len(placed)} 颗就近地过孔及扇出短线，写回后请在嘉立创 EDA 中执行「重建铺铜」（Shift+B）以生成铺铜连接与避让间隙。"
        )

    from layout_polish.checkers.decoupling import check_decoupling
    from layout_polish.checkers.ground_plane import check_ground_system

    writeback_res: WriteBackResult | None = None
    if not dry_run and placed:
        writer = Epcb2Writer(pcb.pcb_path)
        for item in placed:
            via_payload = {
                "partitionId": "",
                "groupId": 0,
                "netName": item.net_name,
                "ruleName": "",
                "centerX": item.via_x,
                "centerY": item.via_y,
                "holeDiameter": item.hole_diameter_mil,
                "viaDiameter": item.via_diameter_mil,
                "viaType": "NORMAL",
                "topSolderExpansion": None,
                "bottomSolderExpansion": None,
                "locked": False,
                "unusedInnerLayers": [],
            }
            item.via_id, _ = writer.add_record("VIA", via_payload)

            line_payload = {
                "partitionId": "",
                "groupId": 0,
                "netName": item.net_name,
                "layerId": item.layer_id,
                "startX": item.pad_x,
                "startY": item.pad_y,
                "endX": item.via_x,
                "endY": item.via_y,
                "width": item.fanout_width_mil,
                "locked": False,
                "zIndex": -1,
            }
            item.fanout_line_id, _ = writer.add_record("LINE", line_payload)

        writeback_res = writer.commit(
            backup_dir=backup_dir,
            validate=validate,
            lenient=True,
            allow_preexisting_errors=allow_preexisting_errors,
            allow_active_session=allow_active_session,
            cli=cli,
            lceda_bin=lceda_bin,
        )
        reloaded = load_pcb_file(pcb.pcb_path)
        after_dec = check_decoupling(reloaded, max_gnd_via_dist_mm=max_gnd_via_mm)
        after_m3 = sum(1 for i in after_dec if i.issue_type in _GND_VIA_ISSUE_TYPES)
        after_m5 = (
            sum(
                1
                for i in check_ground_system(reloaded, schematic=schematic).issues
                if i.code in _M5_VIA_ISSUE_CODES
            )
            if include_power_modules
            else 0
        )
    else:
        sim_pcb = copy.copy(pcb)
        sim_pcb.vias = live_vias
        sim_pcb.tracks = live_tracks
        after_dec = check_decoupling(sim_pcb, max_gnd_via_dist_mm=max_gnd_via_mm)
        after_m3 = sum(1 for i in after_dec if i.issue_type in _GND_VIA_ISSUE_TYPES)
        after_m5 = (
            sum(
                1
                for i in check_ground_system(sim_pcb, schematic=schematic).issues
                if i.code in _M5_VIA_ISSUE_CODES
            )
            if include_power_modules
            else 0
        )

    canvas_ops = build_gnd_vias_canvas_ops(placed, pour_layers)
    return GndViaReport(
        pcb_path=str(pcb.pcb_path),
        dry_run=dry_run,
        max_gnd_via_mm=max_gnd_via_mm,
        before_far_vias=before_m3,
        after_far_vias=after_m3,
        before_m5_far_vias=before_m5,
        after_m5_far_vias=after_m5,
        placed=placed,
        skipped=skipped,
        notices=notices,
        canvas_ops=canvas_ops,
        writeback=writeback_res,
    )
