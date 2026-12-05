"""M2: Right-angle (90°) and acute-angle (<90°) PCB trace corner detector."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from layout_polish.optimizers.geometry2d import point_inside_pad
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
        }


def _pt_key(x: float, y: float, grid: float = 0.5) -> tuple[int, int]:
    return (round(x / grid), round(y / grid))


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

    for seg in pcb.tracks:
        if not seg.net_name or seg.length < min_seg_mil:
            continue
        dx = seg.x2 - seg.x1
        dy = seg.y2 - seg.y1
        k1 = (seg.layer_id, seg.net_name, _pt_key(seg.x1, seg.y1))
        k2 = (seg.layer_id, seg.net_name, _pt_key(seg.x2, seg.y2))
        vertex_map.setdefault(k1, []).append((seg, dx, dy, seg.x1, seg.y1))
        vertex_map.setdefault(k2, []).append((seg, -dx, -dy, seg.x2, seg.y2))

    all_pads: list[PadWorld] = [p for c in pcb.components.values() for p in c.pads] if ignore_pad_via_hubs else []
    issues: list[CornerIssue] = []
    seen_pairs: set[tuple[str, str]] = set()

    for (layer_id, net_name, _vk), entries in vertex_map.items():
        # Skip T-junctions / star pads (degree >= 3) from pure right-angle bend warnings
        # unless two branches form an acute acid-trap angle (< 82 deg)
        n = len(entries)
        if n < 2:
            continue
        vx0, vy0 = entries[0][3], entries[0][4]
        if ignore_pad_via_hubs and _is_on_pad_or_via(vx0, vy0, layer_id, all_pads, pcb.vias):
            continue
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
                if angle < 82.0:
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
                        )
                    )
                elif not is_tee and 82.0 <= angle <= 95.0:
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
                        )
                    )

    return issues
