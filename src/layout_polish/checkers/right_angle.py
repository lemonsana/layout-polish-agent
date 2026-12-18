"""M2: Right-angle (90°) and acute-angle (<90°) PCB trace corner detector."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any

from layout_polish.board_context import get_board_context, get_copper_index
from layout_polish.common import pt_key as _pt_key
from layout_polish.optimizers.geometry2d import SpatialHash2D, pad_world_aabb, point_inside_pad
from layout_polish.parser.eprj3_loader import PadWorld, PcbModel, TrackSegment


@dataclass
class CornerIssue:
    net_name: str
    layer_id: int
    x: float
    y: float
    angle_deg: float
    severity: str  # "ACUTE" (<82°) or "RIGHT_ANGLE" (82°..95°)
    line_ids: tuple[str, str]
    is_branch: bool = False  # True when degree >= 3 (T/Y-branch acute junction, not auto-chamferable)
    net_class: str = "signal"  # power|ground|differential|high_speed|signal

    def to_dict(self) -> dict[str, Any]:
        return {
            "net": self.net_name,
            "layerId": self.layer_id,
            "x_mil": round(self.x, 2),
            "y_mil": round(self.y, 2),
            "angle_deg": round(self.angle_deg, 1),
            "severity": self.severity,
            "line_ids": list(self.line_ids),
            "is_branch": self.is_branch,
            "auto_chamferable": not self.is_branch,
            "net_class": self.net_class,
        }


def classify_net(net_name: str) -> str:
    u = net_name.upper()
    if re.match(r"^(GND|AGND|DGND|PGND|VSS|0V)(?:$|_|\d)", u):
        return "ground"
    if re.match(r"^([+-]?(?:3V3|5V|12V|24V|1V8)|VCC|VDD|VBUS|VIN|VBAT|AVCC|AVDD|DVCC|DVDD)(?:$|_|\d)", u):
        return "power"
    if re.search(r"(?:_P|_N|\+|-|DP\d*|DM\d*|CAN_?H|CAN_?L|TX[+-]|RX[+-])$", u) or u.startswith(("USB_D", "ETH_", "HDMI")):
        return "differential"
    if re.search(r"(CLK|MCLK|BCLK|SD_?SCK|RGMII|SGMII|PCIE|LVDS)", u):
        return "high_speed"
    return "signal"


def _is_on_pad_or_via(
    vx: float,
    vy: float,
    layer_id: int,
    pads: list[PadWorld],
    vias: list[Any],
    margin: float = 1.0,
) -> bool:
    for pad in pads:
        if (pad.is_through_hole or pad.layer_id == layer_id) and point_inside_pad(vx, vy, pad, margin):
            return True
    for via in vias:
        if math.hypot(via.x - vx, via.y - vy) <= via.diameter * 0.5 + margin:
            return True
    return False


def check_right_angles(
    pcb: PcbModel,
    min_seg_mil: float = 3.0,
    *,
    ignore_pad_via_hubs: bool = True,
) -> list[CornerIssue]:
    """Detect <= 95° corners between connected copper tracks of the same net & layer.

    When `ignore_pad_via_hubs=True` (default), vertices sitting on a pad or via are excluded
    because traces entering a pad/via at 90°/45° are enclosed in copper rather than trace bends.
    """
    # Map (layer_id, net_name, vertex_key) -> list of (TrackSegment, outgoing_dx, outgoing_dy, vx, vy)
    vertex_map: dict[tuple[int, str, tuple[int, int]], list[tuple[TrackSegment, float, float, float, float]]] = {}

    seen_geometry: set[tuple[Any, ...]] = set()
    for seg in pcb.tracks:
        if not seg.net_name or seg.length < min_seg_mil:
            continue
        geom = (seg.layer_id, seg.net_name,
                tuple(sorted((_pt_key(seg.x1, seg.y1), _pt_key(seg.x2, seg.y2)))))
        if geom in seen_geometry:
            continue  # duplicate copper segment: one physical corner, not two
        seen_geometry.add(geom)
        dx = seg.x2 - seg.x1
        dy = seg.y2 - seg.y1
        k1 = (seg.layer_id, seg.net_name, _pt_key(seg.x1, seg.y1))
        k2 = (seg.layer_id, seg.net_name, _pt_key(seg.x2, seg.y2))
        vertex_map.setdefault(k1, []).append((seg, dx, dy, seg.x1, seg.y1))
        vertex_map.setdefault(k2, []).append((seg, -dx, -dy, seg.x2, seg.y2))

    ctx = get_board_context(pcb)
    pad_grids: dict[int, SpatialHash2D] = {}
    via_grid: SpatialHash2D | None = None
    if ignore_pad_via_hubs:
        if ctx is not None:
            via_grid = ctx.get_via_grid()
        else:
            via_grid = SpatialHash2D(120.0)
            for via in pcb.vias:
                r = via.diameter * 0.5
                via_grid.insert((via.x - r, via.y - r, via.x + r, via.y + r), via)
            # Through-hole pads span every copper layer: insert them into the
            # grid of each layer that can be queried (track layers + pad
            # layers + outer layers), matching BoardContext.get_pad_grid
            # semantics. Restricting TH pads to layers 1/2 made inner-layer
            # (e.g. L15/L16) hub vertices miss the ignore check.
            query_layers = {1, 2}
            query_layers.update(seg.layer_id for seg in pcb.tracks)
            for comp in pcb.components.values():
                for pad in comp.pads:
                    query_layers.add(pad.layer_id)
            for comp in pcb.components.values():
                for pad in comp.pads:
                    pbox = pad_world_aabb(pad, 0.0)
                    if pad.is_through_hole:
                        for lid in query_layers:
                            pad_grids.setdefault(lid, SpatialHash2D(120.0)).insert(pbox, pad)
                    else:
                        pad_grids.setdefault(pad.layer_id, SpatialHash2D(120.0)).insert(pbox, pad)

    def _get_pad_grid(lid: int) -> SpatialHash2D | None:
        if not ignore_pad_via_hubs:
            return None
        if ctx is not None:
            return ctx.get_pad_grid(lid)
        if lid in pad_grids:
            return pad_grids[lid]
        return None

    pour_nets_by_layer: dict[int, set[str]] = {}
    for p in pcb.pours:
        pour_nets_by_layer.setdefault(p.layer_id, set()).add(p.net_name)

    issues: list[CornerIssue] = []
    seen_pairs: set[tuple[str, str]] = set()
    seen_vertex_angle: set[tuple[int, str, tuple[int, int], str, int]] = set()
    pour_index_by_layer: dict[int, Any] = {}

    def _in_same_net_pour(layer_id: int, net_name: str, x: float, y: float) -> bool:
        if net_name not in pour_nets_by_layer.get(layer_id, ()):
            return False
        if layer_id not in pour_index_by_layer:
            pour_index_by_layer[layer_id] = get_copper_index(pcb, layer_id)
        return pour_index_by_layer[layer_id].net_at_point(x, y) == net_name

    for (layer_id, net_name, _vk), entries in vertex_map.items():
        # Skip T-junctions / star pads (degree >= 3) from pure right-angle bend warnings
        # unless two branches form an acute acid-trap angle (< 82 deg)
        n = len(entries)
        if n < 2:
            continue
        vx0, vy0 = entries[0][3], entries[0][4]
        if ignore_pad_via_hubs:
            qbox = (vx0 - 1.0, vy0 - 1.0, vx0 + 1.0, vy0 + 1.0)
            pgrid = _get_pad_grid(layer_id)
            hit_pad = pgrid is not None and any(
                point_inside_pad(vx0, vy0, pad, 1.0) for pad in pgrid.query(qbox)
            )
            if hit_pad:
                continue
            if via_grid is not None and any(
                math.hypot(via.x - vx0, via.y - vy0) <= via.diameter * 0.5 + 1.0
                for via in via_grid.query(qbox)
            ):
                continue
        if _in_same_net_pour(layer_id, net_name, vx0, vy0):
            continue  # corner enclosed in same-net pour copper is not a trace bend
        is_tee = n >= 3
        for i in range(n):
            seg_a, ax, ay, vx, vy = entries[i]
            la = math.hypot(ax, ay)
            if la < 1e-6:
                continue
            for j in range(i + 1, n):
                seg_b, bx, by, _, _ = entries[j]
                if seg_a.line_id == seg_b.line_id:
                    continue
                pair_key = tuple(sorted((seg_a.line_id, seg_b.line_id)))
                if pair_key in seen_pairs:
                    continue
                lb = math.hypot(bx, by)
                if lb < 1e-6:
                    continue
                cos_val = max(-1.0, min(1.0, (ax * bx + ay * by) / (la * lb)))
                angle = math.degrees(math.acos(cos_val))
                vkey = (layer_id, net_name, _pt_key(vx, vy),
                        "ACUTE" if angle < 82.0 else "RIGHT_ANGLE", round(angle))
                if angle < 82.0:
                    if vkey in seen_vertex_angle:
                        continue
                    seen_vertex_angle.add(vkey)
                    seen_pairs.add(pair_key)
                    issues.append(
                        CornerIssue(
                            net_name=net_name,
                            layer_id=layer_id,
                            x=vx,
                            y=vy,
                            angle_deg=angle,
                            severity="ACUTE",
                            line_ids=pair_key,
                            is_branch=is_tee,
                            net_class=classify_net(net_name),
                        )
                    )
                elif not is_tee and 82.0 <= angle <= 95.0:
                    if vkey in seen_vertex_angle:
                        continue
                    seen_vertex_angle.add(vkey)
                    seen_pairs.add(pair_key)
                    issues.append(
                        CornerIssue(
                            net_name=net_name,
                            layer_id=layer_id,
                            x=vx,
                            y=vy,
                            angle_deg=angle,
                            severity="RIGHT_ANGLE",
                            line_ids=pair_key,
                            is_branch=False,
                            net_class=classify_net(net_name),
                        )
                    )

    return issues
