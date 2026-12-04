"""Exact 2D Euclidean geometry primitives for PCB layout collision & clearance checks.

Zero third-party dependencies (pure Python standard library `math`), shared across
M1 silkscreen optimization, M2 chamfer clearance pre-checks, and M5 polygon checks.
"""

from __future__ import annotations

import math

from layout_polish.parser.eprj3_loader import PadWorld


def point_to_segment_distance(
    px: float,
    py: float,
    ax: float,
    ay: float,
    bx: float,
    by: float,
) -> float:
    """Exact minimum Euclidean distance from point `(px, py)` to segment `(a, b)`."""
    dx, dy = bx - ax, by - ay
    len_sq = dx * dx + dy * dy
    if len_sq <= 1e-12:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / len_sq))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _orient(ax: float, ay: float, bx: float, by: float, cx: float, cy: float) -> float:
    return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)


def _on_segment(ax: float, ay: float, bx: float, by: float, px: float, py: float, eps: float = 1e-9) -> bool:
    return (
        min(ax, bx) - eps <= px <= max(ax, bx) + eps
        and min(ay, by) - eps <= py <= max(ay, by) + eps
    )


def segments_intersect(
    ax1: float,
    ay1: float,
    ax2: float,
    ay2: float,
    bx1: float,
    by1: float,
    bx2: float,
    by2: float,
) -> bool:
    """Return True if closed 2D segments `a` and `b` intersect (including collinear overlap)."""
    o1 = _orient(ax1, ay1, ax2, ay2, bx1, by1)
    o2 = _orient(ax1, ay1, ax2, ay2, bx2, by2)
    o3 = _orient(bx1, by1, bx2, by2, ax1, ay1)
    o4 = _orient(bx1, by1, bx2, by2, ax2, ay2)
    eps = 1e-9

    if (o1 > eps and o2 < -eps or o1 < -eps and o2 > eps) and (
        o3 > eps and o4 < -eps or o3 < -eps and o4 > eps
    ):
        return True
    if abs(o1) <= eps and _on_segment(ax1, ay1, ax2, ay2, bx1, by1):
        return True
    if abs(o2) <= eps and _on_segment(ax1, ay1, ax2, ay2, bx2, by2):
        return True
    if abs(o3) <= eps and _on_segment(bx1, by1, bx2, by2, ax1, ay1):
        return True
    if abs(o4) <= eps and _on_segment(bx1, by1, bx2, by2, ax2, ay2):
        return True
    return False


def segment_to_segment_distance(
    ax1: float,
    ay1: float,
    ax2: float,
    ay2: float,
    bx1: float,
    by1: float,
    bx2: float,
    by2: float,
) -> float:
    """Exact minimum Euclidean distance between two 2D line segments."""
    if segments_intersect(ax1, ay1, ax2, ay2, bx1, by1, bx2, by2):
        return 0.0
    return min(
        point_to_segment_distance(ax1, ay1, bx1, by1, bx2, by2),
        point_to_segment_distance(ax2, ay2, bx1, by1, bx2, by2),
        point_to_segment_distance(bx1, by1, ax1, ay1, ax2, ay2),
        point_to_segment_distance(bx2, by2, ax1, ay1, ax2, ay2),
    )


def to_local_rect(px: float, py: float, cx: float, cy: float, angle_deg: float) -> tuple[float, float]:
    """Transform world point `(px, py)` into local frame of rectangle centered at `(cx, cy)`."""
    dx, dy = px - cx, py - cy
    rad = math.radians(-angle_deg)
    ca, sa = math.cos(rad), math.sin(rad)
    return dx * ca - dy * sa, dx * sa + dy * ca


def point_inside_pad(px: float, py: float, pad: PadWorld, margin: float = 1.0) -> bool:
    """Return True if point `(px, py)` falls inside the pad's oriented box expanded by `margin`."""
    lx, ly = to_local_rect(px, py, pad.x, pad.y, pad.angle)
    return abs(lx) <= pad.width * 0.5 + margin and abs(ly) <= pad.height * 0.5 + margin


def segment_to_pad_distance(ax1: float, ay1: float, ax2: float, ay2: float, pad: PadWorld) -> float:
    """Exact Euclidean distance from segment `(a1, a2)` to oriented rectangle of `pad`."""
    lx1, ly1 = to_local_rect(ax1, ay1, pad.x, pad.y, pad.angle)
    lx2, ly2 = to_local_rect(ax2, ay2, pad.x, pad.y, pad.angle)
    hw, hh = pad.width * 0.5, pad.height * 0.5
    if (abs(lx1) <= hw and abs(ly1) <= hh) or (abs(lx2) <= hw and abs(ly2) <= hh):
        return 0.0
    edges = (
        (-hw, -hh, hw, -hh),
        (hw, -hh, hw, hh),
        (hw, hh, -hw, hh),
        (-hw, hh, -hw, -hh),
    )
    best = float("inf")
    for ex1, ey1, ex2, ey2 in edges:
        d = segment_to_segment_distance(lx1, ly1, lx2, ly2, ex1, ey1, ex2, ey2)
        if d < best:
            best = d
            if best <= 0.0:
                return 0.0
    return best
