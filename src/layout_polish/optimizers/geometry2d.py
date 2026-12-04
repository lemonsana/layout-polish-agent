"""Exact 2D Euclidean geometry primitives for PCB layout collision & clearance checks.

Zero third-party dependencies (pure Python standard library `math`), shared across
M1 silkscreen optimization, M2 chamfer clearance pre-checks, and M5 polygon checks.
"""

from __future__ import annotations

import math
from typing import Any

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


def segment_intersection_point(
    ax1: float,
    ay1: float,
    ax2: float,
    ay2: float,
    bx1: float,
    by1: float,
    bx2: float,
    by2: float,
    eps: float = 1e-9,
) -> tuple[float, float] | None:
    """Return exact intersection point `(ix, iy)` of two proper-crossing 2D segments, or None."""
    r_x, r_y = ax2 - ax1, ay2 - ay1
    s_x, s_y = bx2 - bx1, by2 - by1
    denom = r_x * s_y - r_y * s_x
    if abs(denom) <= eps:
        return None
    qp_x, qp_y = bx1 - ax1, by1 - ay1
    t = (qp_x * s_y - qp_y * s_x) / denom
    u = (qp_x * r_y - qp_y * r_x) / denom
    if -eps <= t <= 1.0 + eps and -eps <= u <= 1.0 + eps:
        t_c = max(0.0, min(1.0, t))
        return (ax1 + t_c * r_x, ay1 + t_c * r_y)
    return None


def _extract_polygon_vertices(sub_path: list[Any]) -> list[tuple[float, float]]:
    """Extract ordered 2D polygon vertices from an EasyEDA path token list."""
    pts: list[tuple[float, float]] = []
    i = 0
    n = len(sub_path)
    while i < n:
        tok = sub_path[i]
        if isinstance(tok, (int, float)) and i + 1 < n and isinstance(sub_path[i + 1], (int, float)):
            pts.append((float(tok), float(sub_path[i + 1])))
            i += 2
        elif isinstance(tok, str):
            cmd = tok.upper()
            if cmd in ("L", "M") and i + 2 < n:
                # Consume one or more (x, y) pairs following 'L'/'M'
                i += 1
                while i + 1 < n and isinstance(sub_path[i], (int, float)) and isinstance(sub_path[i + 1], (int, float)):
                    pts.append((float(sub_path[i]), float(sub_path[i + 1])))
                    i += 2
            elif cmd == "ARC" and i + 3 < n and isinstance(sub_path[i + 2], (int, float)) and isinstance(sub_path[i + 3], (int, float)):
                # EasyEDA path arc: ['ARC', angle, endX, endY] -> approximate with endpoint
                pts.append((float(sub_path[i + 2]), float(sub_path[i + 3])))
                i += 4
            else:
                i += 1
        else:
            i += 1
    return pts


def point_in_polygon(
    px: float,
    py: float,
    polygon: list[tuple[float, float]],
    margin: float = 0.0,
) -> bool:
    """Return True if `(px, py)` lies inside (or within `margin` of boundary of) `polygon`."""
    n = len(polygon)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = polygon[i]
        xj, yj = polygon[j]
        if margin > 0.0 and point_to_segment_distance(px, py, xj, yj, xi, yi) <= margin:
            return True
        if ((yi > py) != (yj > py)) and (px < (xj - xi) * (py - yi) / (yj - yi + 1e-18) + xi):
            inside = not inside
        j = i
    return inside


def _rect_subpath_corners(sub: list[Any], arc_segments: int = 6) -> list[tuple[float, float]] | None:
    """Decode EasyEDA `TPcbSinglePolygon` rect: `['R', x, y, width, height, rot, cornerRadius]`."""
    if len(sub) < 5 or sub[0] != "R":
        return None
    try:
        rx = float(sub[1])
        ry = float(sub[2])
        rw = float(sub[3])
        rh = float(sub[4])
        rot = float(sub[5]) if len(sub) >= 6 and sub[5] is not None else 0.0
        cr = float(sub[6]) if len(sub) >= 7 and sub[6] is not None else 0.0
    except (TypeError, ValueError):
        return None

    # EasyEDA PCB rect: top-left (rx, ry), width extends +X, height extends -Y (Y-up mil)
    cr = max(0.0, min(cr, abs(rw) * 0.5, abs(rh) * 0.5))
    if cr <= 1e-6 or rw <= 0.0 or rh <= 0.0:
        local_corners: list[tuple[float, float]] = [(0.0, 0.0), (rw, 0.0), (rw, -rh), (0.0, -rh)]
    else:
        local_corners = []
        corner_arcs = (
            (cr, -cr, 180.0, 90.0),                  # top-left
            (rw - cr, -cr, 90.0, 0.0),               # top-right
            (rw - cr, -rh + cr, 0.0, -90.0),         # bottom-right
            (cr, -rh + cr, -90.0, -180.0),           # bottom-left
        )
        steps = max(2, arc_segments)
        for cx, cy, a_start, a_end in corner_arcs:
            for k in range(steps + 1):
                ang = math.radians(a_start + (a_end - a_start) * (k / steps))
                pt = (cx + cr * math.cos(ang), cy + cr * math.sin(ang))
                if not local_corners or math.hypot(pt[0] - local_corners[-1][0], pt[1] - local_corners[-1][1]) > 1e-6:
                    local_corners.append(pt)

    if abs(rot) <= 1e-9:
        return [(rx + lx, ry + ly) for lx, ly in local_corners]
    rad = math.radians(rot)
    ca, sa = math.cos(rad), math.sin(rad)
    return [(rx + lx * ca - ly * sa, ry + lx * sa + ly * ca) for lx, ly in local_corners]


def _circle_subpath_vertices(sub: list[Any], segments: int = 32) -> list[tuple[float, float]] | None:
    if len(sub) < 4 or sub[0] != "CIRCLE":
        return None
    try:
        cx, cy, r = float(sub[1]), float(sub[2]), float(sub[3])
    except (TypeError, ValueError):
        return None
    if r <= 0.0:
        return None
    return [
        (cx + r * math.cos(2.0 * math.pi * i / segments), cy + r * math.sin(2.0 * math.pi * i / segments))
        for i in range(segments)
    ]


def _iter_pour_polygons(pour_path: Any) -> list[list[tuple[float, float]]]:
    """Decode an EasyEDA `POUR.path` / `POLY.path` into closed 2D polygon vertex lists."""
    if not isinstance(pour_path, list) or not pour_path:
        return []
    polys: list[list[tuple[float, float]]] = []
    # Could be list-of-subpaths (standard) or a single flat subpath
    subpaths = pour_path if isinstance(pour_path[0], list) else [pour_path]
    for sub in subpaths:
        if not isinstance(sub, list) or not sub:
            continue
        if sub[0] == "R":
            corners = _rect_subpath_corners(sub)
            if corners:
                polys.append(corners)
        elif sub[0] == "CIRCLE":
            verts = _circle_subpath_vertices(sub)
            if verts:
                polys.append(verts)
        else:
            pts = _extract_polygon_vertices(sub)
            if len(pts) >= 3:
                polys.append(pts)
    return polys


def decode_outline_polygons(outline_paths: list[Any]) -> list[list[tuple[float, float]]]:
    """Decode `PcbModel.board_outline` entries into closed 2D polygon vertex lists."""
    polys: list[list[tuple[float, float]]] = []
    for path in outline_paths:
        polys.extend(_iter_pour_polygons(path))
    return polys


def aabb_intersects_aabb(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    margin: float = 0.0,
) -> bool:
    """Return True if two AABBs overlap when expanded by `margin` (touching edges do not overlap)."""
    return not (
        a[2] + margin <= b[0]
        or b[2] + margin <= a[0]
        or a[3] + margin <= b[1]
        or b[3] + margin <= a[1]
    )


def aabb_overlap_area(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    margin: float = 0.0,
) -> float:
    """Return overlap area (in mil^2) between AABB `a` (expanded by `margin`) and AABB `b`."""
    ox = min(a[2] + margin, b[2]) - max(a[0] - margin, b[0])
    if ox <= 0.0:
        return 0.0
    oy = min(a[3] + margin, b[3]) - max(a[1] - margin, b[1])
    if oy <= 0.0:
        return 0.0
    return ox * oy


def aabb_distance(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    """Exact minimum Euclidean distance between two AABBs (0.0 if overlapping or touching)."""
    dx = max(0.0, b[0] - a[2], a[0] - b[2])
    dy = max(0.0, b[1] - a[3], a[1] - b[3])
    return math.hypot(dx, dy)


def pad_world_aabb(pad: PadWorld, margin: float = 0.0) -> tuple[float, float, float, float]:
    """Return exact world-space AABB of rotated `pad` expanded by `margin` in local axes."""
    rad = math.radians(pad.angle)
    ca, sa = abs(math.cos(rad)), abs(math.sin(rad))
    phw = pad.width * 0.5 + margin
    phh = pad.height * 0.5 + margin
    hw = phw * ca + phh * sa
    hh = phw * sa + phh * ca
    return (pad.x - hw, pad.y - hh, pad.x + hw, pad.y + hh)


def aabb_intersects_oriented_pad(
    box: tuple[float, float, float, float],
    pad: PadWorld,
    margin: float = 0.0,
) -> bool:
    """Exact SAT intersection between axis-aligned `box` and rotated rectangular `pad` + `margin`."""
    pbox = pad_world_aabb(pad, margin)
    if box[2] <= pbox[0] or pbox[2] <= box[0] or box[3] <= pbox[1] or pbox[3] <= box[1]:
        return False
    rad = math.radians(pad.angle)
    ca, sa = math.cos(rad), math.sin(rad)
    # Fast path for axis-aligned pads (0/90/180/270 deg)
    if abs(ca * sa) <= 1e-9:
        return True
    bx = (box[0] + box[2]) * 0.5
    by = (box[1] + box[3]) * 0.5
    bhw = (box[2] - box[0]) * 0.5
    bhh = (box[3] - box[1]) * 0.5
    dx, dy = bx - pad.x, by - pad.y
    phw = pad.width * 0.5 + margin
    phh = pad.height * 0.5 + margin
    # Test pad local X axis (ca, sa) and local Y axis (-sa, ca)
    if abs(dx * ca + dy * sa) >= phw + bhw * abs(ca) + bhh * abs(sa):
        return False
    if abs(-dx * sa + dy * ca) >= phh + bhw * abs(sa) + bhh * abs(ca):
        return False
    return True


def aabb_intersects_circle(
    box: tuple[float, float, float, float],
    cx: float,
    cy: float,
    radius: float,
    margin: float = 0.0,
) -> bool:
    """Exact intersection test between closed AABB `box` and open circle of radius `radius + margin`."""
    px = max(box[0], min(cx, box[2]))
    py = max(box[1], min(cy, box[3]))
    lim = radius + margin
    dx, dy = cx - px, cy - py
    return (dx * dx + dy * dy) < (lim * lim - 1e-12)


def box_inside_polygon(
    box: tuple[float, float, float, float],
    polygon: list[tuple[float, float]],
    margin: float = 0.0,
) -> bool:
    """Return True if AABB `box` lies completely inside `polygon` with at least `margin` clearance."""
    n = len(polygon)
    if n < 3:
        return False
    x1, y1, x2, y2 = box
    # All 4 corners must lie strictly inside polygon
    for cx, cy in ((x1, y1), (x2, y1), (x2, y2), (x1, y2)):
        if not point_in_polygon(cx, cy, polygon, margin=0.0):
            return False
    # No polygon vertex may poke into the expanded box interior
    ex1, ey1, ex2, ey2 = x1 - margin, y1 - margin, x2 + margin, y2 + margin
    for vx, vy in polygon:
        if ex1 < vx < ex2 and ey1 < vy < ey2:
            return False
    box_edges = (
        (x1, y1, x2, y1),
        (x2, y1, x2, y2),
        (x2, y2, x1, y2),
        (x1, y2, x1, y1),
    )
    for i in range(n):
        px1, py1 = polygon[i]
        px2, py2 = polygon[(i + 1) % n]
        # Fast AABB rejection for this polygon edge against expanded box
        if (
            max(px1, px2) < ex1
            or min(px1, px2) > ex2
            or max(py1, py2) < ey1
            or min(py1, py2) > ey2
        ):
            continue
        for bx1, by1, bx2, by2 in box_edges:
            if margin > 0.0:
                if segment_to_segment_distance(bx1, by1, bx2, by2, px1, py1, px2, py2) < margin - 1e-9:
                    return False
            elif segments_intersect(bx1, by1, bx2, by2, px1, py1, px2, py2):
                return False
    return True


def point_in_pour(px: float, py: float, pour_path: Any, margin: float = 1.0) -> bool:
    """Return True if point `(px, py)` falls inside an EasyEDA `POUR.path` (rect or polygon)."""
    for poly in _iter_pour_polygons(pour_path):
        if point_in_polygon(px, py, poly, margin=margin):
            return True
    return False


def pour_path_bbox(pour_path: Any) -> tuple[float, float, float, float] | None:
    """Return `(min_x, min_y, max_x, max_y)` of an EasyEDA `POUR.path`, or None if empty."""
    xs: list[float] = []
    ys: list[float] = []
    for poly in _iter_pour_polygons(pour_path):
        for x, y in poly:
            xs.append(x)
            ys.append(y)
    if not xs:
        return None
    return (min(xs), min(ys), max(xs), max(ys))


def pour_path_area(pour_path: Any) -> float:
    """Compute approximate total area (in mil^2) of an EasyEDA `POUR.path` via shoelace formula."""
    total = 0.0
    for poly in _iter_pour_polygons(pour_path):
        n = len(poly)
        if n < 3:
            continue
        acc = 0.0
        for i in range(n):
            x1, y1 = poly[i]
            x2, y2 = poly[(i + 1) % n]
            acc += x1 * y2 - x2 * y1
        total += abs(acc) * 0.5
    return total
