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
    a = angle_deg % 360.0
    if a <= 1e-9 or a >= 360.0 - 1e-9:
        return dx, dy
    if abs(a - 90.0) <= 1e-9:
        return dy, -dx
    if abs(a - 180.0) <= 1e-9:
        return -dx, -dy
    if abs(a - 270.0) <= 1e-9:
        return -dy, dx
    rad = math.radians(-angle_deg)
    ca, sa = math.cos(rad), math.sin(rad)
    return dx * ca - dy * sa, dx * sa + dy * ca


def point_to_pad_distance(px: float, py: float, pad: PadWorld) -> float:
    """Exact analytical Euclidean distance from point `(px, py)` to oriented rectangle of `pad`."""
    lx, ly = to_local_rect(px, py, pad.x, pad.y, pad.angle)
    dx = abs(lx) - pad.width * 0.5
    dy = abs(ly) - pad.height * 0.5
    if dx <= 0.0:
        return 0.0 if dy <= 0.0 else dy
    if dy <= 0.0:
        return dx
    return math.hypot(dx, dy)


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


def arc_center_radius_two_point(
    sx: float,
    sy: float,
    ex: float,
    ey: float,
    angle_deg: float,
) -> tuple[float, float, float] | None:
    """Return `(cx, cy, radius)` for a 2-point circular arc (CCW positive), or None if degenerate."""
    dx, dy = ex - sx, ey - sy
    chord = math.hypot(dx, dy)
    if chord <= 1e-9 or abs(angle_deg) <= 1e-6 or abs(angle_deg) >= 359.999:
        return None
    half_rad = math.radians(angle_deg) * 0.5
    sin_half = math.sin(half_rad)
    if abs(sin_half) <= 1e-9:
        return None
    # cos/sin avoids tan(±pi/2) overflow at ±180° semicircles while preserving exact sign for (-360, 360)
    h = (chord * 0.5) * math.cos(half_rad) / sin_half
    mx, my = (sx + ex) * 0.5, (sy + ey) * 0.5
    cx = mx + (-dy / chord) * h
    cy = my + (dx / chord) * h
    radius = (chord * 0.5) / abs(sin_half)
    return (cx, cy, radius)


def arc_length_two_point(
    sx: float,
    sy: float,
    ex: float,
    ey: float,
    angle_deg: float,
) -> float:
    """Return exact mathematical arc length (in mil) of a 2-point circular arc."""
    geom = arc_center_radius_two_point(sx, sy, ex, ey, angle_deg)
    if geom is None:
        return math.hypot(ex - sx, ey - sy)
    _cx, _cy, radius = geom
    return radius * abs(math.radians(angle_deg))


def sample_two_point_arc(
    sx: float,
    sy: float,
    ex: float,
    ey: float,
    angle_deg: float,
    segments: int = 8,
) -> list[tuple[float, float]]:
    """Sample intermediate + endpoint vertices along a 2-point circular arc (CCW positive)."""
    geom = arc_center_radius_two_point(sx, sy, ex, ey, angle_deg)
    if geom is None:
        return [(ex, ey)]
    cx, cy, radius = geom
    start_ang = math.atan2(sy - cy, sx - cx)
    sweep_rad = math.radians(angle_deg)
    steps = max(2, min(segments, max(2, int(math.ceil(abs(angle_deg) / 15.0)))))
    pts = [
        (
            cx + radius * math.cos(start_ang + sweep_rad * (k / steps)),
            cy + radius * math.sin(start_ang + sweep_rad * (k / steps)),
        )
        for k in range(1, steps)
    ]
    pts.append((ex, ey))
    return pts


def _extract_polygon_vertices(sub_path: list[Any]) -> list[tuple[float, float]]:
    """Extract ordered 2D polygon vertices from an EasyEDA path token list (L / M / ARC / CARC)."""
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
            elif (
                cmd in ("ARC", "CARC")
                and i + 3 < n
                and isinstance(sub_path[i + 1], (int, float))
                and isinstance(sub_path[i + 2], (int, float))
                and isinstance(sub_path[i + 3], (int, float))
            ):
                ang = float(sub_path[i + 1])
                ex, ey = float(sub_path[i + 2]), float(sub_path[i + 3])
                if pts:
                    pts.extend(sample_two_point_arc(pts[-1][0], pts[-1][1], ex, ey, ang))
                else:
                    pts.append((ex, ey))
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
    """Return True if `(px, py)` lies inside (or within `margin` of boundary of) `polygon`.

    The `margin == 0` fast path is the same ray-casting arithmetic as the
    general loop, only with the per-edge margin branch hoisted out and the
    previous vertex carried in locals instead of re-unpacked.
    """
    n = len(polygon)
    if n < 3:
        return False
    if margin > 0.0:
        inside = False
        j = n - 1
        for i in range(n):
            xi, yi = polygon[i]
            xj, yj = polygon[j]
            if point_to_segment_distance(px, py, xj, yj, xi, yi) <= margin:
                return True
            if ((yi > py) != (yj > py)) and (px < (xj - xi) * (py - yi) / (yj - yi + 1e-18) + xi):
                inside = not inside
            j = i
        return inside
    inside = False
    xj, yj = polygon[n - 1]
    for xi, yi in polygon:
        if ((yi > py) != (yj > py)) and (px < (xj - xi) * (py - yi) / (yj - yi + 1e-18) + xi):
            inside = not inside
        xj, yj = xi, yi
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


def extract_path_polylines(path: Any, circle_segments: int = 24) -> list[tuple[list[tuple[float, float]], bool]]:
    """Decode an EasyEDA `POLY`/`POUR` path into `(points, closed)` polylines (keeps 2-point open lines)."""
    if not isinstance(path, list) or not path:
        return []
    out: list[tuple[list[tuple[float, float]], bool]] = []
    subpaths = path if isinstance(path[0], list) else [path]
    for sub in subpaths:
        if not isinstance(sub, list) or not sub:
            continue
        if sub[0] == "R":
            corners = _rect_subpath_corners(sub)
            if corners and len(corners) >= 3:
                out.append((corners, True))
        elif sub[0] == "CIRCLE":
            verts = _circle_subpath_vertices(sub, segments=circle_segments)
            if verts and len(verts) >= 3:
                out.append((verts, True))
        else:
            pts = _extract_polygon_vertices(sub)
            if len(pts) >= 2:
                closed = len(pts) >= 3 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) <= 1.0
                if closed and len(pts) > 3 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) <= 1e-4:
                    pts = pts[:-1]
                out.append((pts, closed))
    return out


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
    """Decode `PcbModel.board_outline` / `board_cutouts` entries into closed 2D polygon vertex lists."""
    polys: list[list[tuple[float, float]]] = []
    for path in outline_paths:
        if isinstance(path, list) and path and isinstance(path[0], tuple):
            # Already-decoded vertex list (e.g., stitched layer-11 outline polygon)
            if len(path) >= 3:
                polys.append([(float(p[0]), float(p[1])) for p in path])
        else:
            polys.extend(_iter_pour_polygons(path))
    return polys


def stitch_segments_to_polygons(
    polylines: list[list[tuple[float, float]]],
    tol: float = 1.5,
    open_out: list[list[tuple[float, float]]] | None = None,
) -> list[list[tuple[float, float]]]:
    """Stitch unordered open 2D line/arc polylines (e.g. Layer 11 BoardOutLine) into closed polygons.

    When ``open_out`` is provided, any chains that do not close are appended to
    it so callers can degrade explicitly instead of silently losing geometry.
    """
    remaining = [list(pl) for pl in polylines if len(pl) >= 2]
    loops: list[list[tuple[float, float]]] = []
    tol_sq = tol * tol

    def _close(a: tuple[float, float], b: tuple[float, float]) -> bool:
        return (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 <= tol_sq

    while remaining:
        chain = remaining.pop(0)
        progressed = True
        while progressed and not (len(chain) >= 3 and _close(chain[0], chain[-1])):
            progressed = False
            for idx, seg in enumerate(remaining):
                if _close(chain[-1], seg[0]):
                    chain.extend(seg[1:])
                    remaining.pop(idx)
                    progressed = True
                    break
                if _close(chain[-1], seg[-1]):
                    chain.extend(reversed(seg[:-1]))
                    remaining.pop(idx)
                    progressed = True
                    break
                if _close(chain[0], seg[-1]):
                    chain = seg[:-1] + chain
                    remaining.pop(idx)
                    progressed = True
                    break
                if _close(chain[0], seg[0]):
                    chain = list(reversed(seg[1:])) + chain
                    remaining.pop(idx)
                    progressed = True
                    break
        if len(chain) >= 3 and _close(chain[0], chain[-1]):
            cleaned = chain[:-1] if _close(chain[0], chain[-1]) else chain
            if len(cleaned) >= 3:
                loops.append(cleaned)
        elif open_out is not None:
            open_out.append(chain)
    return loops


def polygon_area(polygon: list[tuple[float, float]]) -> float:
    """Compute unsigned area (in mil^2) of a closed 2D polygon via the shoelace formula."""
    n = len(polygon)
    if n < 3:
        return 0.0
    acc = 0.0
    for i in range(n):
        x1, y1 = polygon[i]
        x2, y2 = polygon[(i + 1) % n]
        acc += x1 * y2 - x2 * y1
    return abs(acc) * 0.5


def classify_board_polygons(
    polygons: list[list[tuple[float, float]]],
) -> tuple[list[list[tuple[float, float]]], list[list[tuple[float, float]]]]:
    """Split decoded layer-11/outline polygons into `(outer_outlines, inner_cutouts)` by containment."""
    if len(polygons) <= 1:
        return (list(polygons), [])
    ordered = sorted(polygons, key=polygon_area, reverse=True)
    outers: list[list[tuple[float, float]]] = []
    cutouts: list[list[tuple[float, float]]] = []
    for poly in ordered:
        # A polygon strictly enclosed by a larger outer outline is a board cutout / internal slot
        is_hole = any(
            all(point_in_polygon(vx, vy, outer, margin=0.0) for vx, vy in poly)
            for outer in outers
        )
        if is_hole:
            cutouts.append(poly)
        else:
            outers.append(poly)
    return (outers, cutouts)


def box_intersects_polygon(
    box: tuple[float, float, float, float],
    polygon: list[tuple[float, float]],
    margin: float = 0.0,
) -> bool:
    """Return True if AABB `box` overlaps (or comes within `margin` of) closed `polygon` (e.g. cutout)."""
    n = len(polygon)
    if n < 3:
        return False
    x1, y1, x2, y2 = box
    ex1, ey1, ex2, ey2 = x1 - margin, y1 - margin, x2 + margin, y2 + margin
    # Fast AABB rejection
    px_min = min(p[0] for p in polygon)
    px_max = max(p[0] for p in polygon)
    py_min = min(p[1] for p in polygon)
    py_max = max(p[1] for p in polygon)
    if px_max < ex1 or px_min > ex2 or py_max < ey1 or py_min > ey2:
        return False
    # Any box corner (or box center) inside polygon
    bcx, bcy = (x1 + x2) * 0.5, (y1 + y2) * 0.5
    for cx, cy in ((bcx, bcy), (x1, y1), (x2, y1), (x2, y2), (x1, y2)):
        if point_in_polygon(cx, cy, polygon, margin=margin):
            return True
    # Any polygon vertex inside expanded box
    for vx, vy in polygon:
        if ex1 < vx < ex2 and ey1 < vy < ey2:
            return True
    # Edge proximity / intersection
    box_edges = ((x1, y1, x2, y1), (x2, y1, x2, y2), (x2, y2, x1, y2), (x1, y2, x1, y1))
    for i in range(n):
        px1, py1 = polygon[i]
        px2, py2 = polygon[(i + 1) % n]
        if max(px1, px2) < ex1 or min(px1, px2) > ex2 or max(py1, py2) < ey1 or min(py1, py2) > ey2:
            continue
        for bx1, by1, bx2, by2 in box_edges:
            if margin > 0.0:
                if segment_to_segment_distance(bx1, by1, bx2, by2, px1, py1, px2, py2) < margin - 1e-9:
                    return True
            elif segments_intersect(bx1, by1, bx2, by2, px1, py1, px2, py2):
                return True
    return False


def min_box_to_polygon_edge_distance(
    box: tuple[float, float, float, float],
    polygon: list[tuple[float, float]],
) -> float:
    """Return exact minimum Euclidean distance from AABB `box` edges to edges of `polygon`."""
    n = len(polygon)
    if n < 3:
        return float("inf")
    x1, y1, x2, y2 = box
    box_edges = ((x1, y1, x2, y1), (x2, y1, x2, y2), (x2, y2, x1, y2), (x1, y2, x1, y1))
    best = float("inf")
    for i in range(n):
        px1, py1 = polygon[i]
        px2, py2 = polygon[(i + 1) % n]
        for bx1, by1, bx2, by2 in box_edges:
            d = segment_to_segment_distance(bx1, by1, bx2, by2, px1, py1, px2, py2)
            if d < best:
                best = d
                if best <= 0.0:
                    return 0.0
    return best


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
    """Return the symmetric overlap area (mil^2) after expanding both AABBs by ``margin / 2``.

    The previous implementation expanded only ``a``, so the result depended on
    argument order.  The expansion is now split symmetrically, and a gap smaller
    than ``margin`` yields a positive overlap area, matching
    :func:`aabb_intersects_aabb`.
    """
    half = max(0.0, margin) * 0.5
    ox = min(a[2] + half, b[2] + half) - max(a[0] - half, b[0] - half)
    if ox <= 0.0:
        return 0.0
    oy = min(a[3] + half, b[3] + half) - max(a[1] - half, b[1] - half)
    if oy <= 0.0:
        return 0.0
    return ox * oy


def aabb_distance(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    """Exact minimum Euclidean distance between two AABBs (0.0 if overlapping or touching)."""
    dx = max(0.0, b[0] - a[2], a[0] - b[2])
    dy = max(0.0, b[1] - a[3], a[1] - b[3])
    return math.hypot(dx, dy)


class PolygonSlabIndex:
    """Horizontal scanline slab index for exact, fast even-odd point-in-polygon tests.

    Partitions a polygon ring's Y extent into uniform horizontal slabs containing only
    non-horizontal edges that straddle each slab, preserving the exact ray-casting
    parity of :func:`point_in_polygon` (including the ``1e-18`` denominator guard)
    while reducing queries on 10k-25k vertex PCB pours from linear scans to ~10-50 edges.
    """

    __slots__ = ("bbox", "_y0", "_inv_h", "_n_slabs", "_slabs", "_is_aa_rect")

    def __init__(self, polygon: list[tuple[float, float]], max_slabs: int = 128) -> None:
        n = len(polygon)
        if n < 3:
            self.bbox = (0.0, 0.0, -1.0, -1.0)
            self._y0 = 0.0
            self._inv_h = 0.0
            self._n_slabs = 0
            self._slabs: list[list[tuple[float, float, float, float, float, float, float]]] = []
            self._is_aa_rect = False
            return
        min_x = max_x = polygon[0][0]
        min_y = max_y = polygon[0][1]
        for px, py in polygon[1:]:
            if px < min_x:
                min_x = px
            elif px > max_x:
                max_x = px
            if py < min_y:
                min_y = py
            elif py > max_y:
                max_y = py
        self.bbox = (min_x, min_y, max_x, max_y)
        # AA-rect fast path requires 4 distinct corners joined by
        # axis-aligned edges; corner membership alone also matches
        # bow-tie / duplicate-corner rings whose even-odd interior is
        # not the bbox rectangle.
        self._is_aa_rect = (
            n == 4
            and max_x > min_x
            and max_y > min_y
            and len({(round(px, 9), round(py, 9)) for px, py in polygon}) == 4
            and all(
                (abs(p[0] - min_x) <= 1e-9 or abs(p[0] - max_x) <= 1e-9)
                and (abs(p[1] - min_y) <= 1e-9 or abs(p[1] - max_y) <= 1e-9)
                for p in polygon
            )
            and all(
                abs(polygon[i][0] - polygon[(i + 1) % 4][0]) <= 1e-9
                or abs(polygon[i][1] - polygon[(i + 1) % 4][1]) <= 1e-9
                for i in range(4)
            )
        )
        span_y = max_y - min_y
        if self._is_aa_rect or span_y <= 1e-9 or n < 24:
            # Small polygons or AA rectangles don't need slab binning overhead
            self._y0 = min_y
            self._inv_h = 0.0
            self._n_slabs = 1
            edges: list[tuple[float, float, float, float, float, float, float]] = []
            xj, yj = polygon[n - 1]
            for xi, yi in polygon:
                if yi != yj:
                    ymin, ymax = (yi, yj) if yi < yj else (yj, yi)
                    xmin, xmax = (xi, xj) if xi < xj else (xj, xi)
                    edges.append((ymin, ymax, xmin, xmax, xi, yi, (xj - xi) / (yj - yi + 1e-18)))
                xj, yj = xi, yi
            self._slabs = [edges]
            return
        # Target ~16 edges per slab, bounded to [16, max_slabs]
        n_slabs = max(16, min(max_slabs, n // 16))
        slab_h = span_y / n_slabs
        inv_h = 1.0 / slab_h
        slabs: list[list[tuple[float, float, float, float, float, float, float]]] = [[] for _ in range(n_slabs)]
        last_idx = n_slabs - 1
        xj, yj = polygon[n - 1]
        for xi, yi in polygon:
            if yi != yj:
                ymin, ymax = (yi, yj) if yi < yj else (yj, yi)
                xmin, xmax = (xi, xj) if xi < xj else (xj, xi)
                edge = (ymin, ymax, xmin, xmax, xi, yi, (xj - xi) / (yj - yi + 1e-18))
                s0 = int((ymin - min_y) * inv_h)
                s1 = int((ymax - min_y) * inv_h)
                if s0 < 0:
                    s0 = 0
                if s1 > last_idx:
                    s1 = last_idx
                for s in range(s0, s1 + 1):
                    slabs[s].append(edge)
            xj, yj = xi, yi
        self._y0 = min_y
        self._inv_h = inv_h
        self._n_slabs = n_slabs
        self._slabs = slabs

    def contains(self, px: float, py: float) -> bool:
        bx1, by1, bx2, by2 = self.bbox
        if px < bx1 or px > bx2 or py < by1 or py > by2:
            return False
        if self._is_aa_rect:
            return px < bx2 and py < by2
        if self._n_slabs == 1:
            bucket = self._slabs[0]
        else:
            s = int((py - self._y0) * self._inv_h)
            if s < 0 or s >= self._n_slabs:
                return False
            bucket = self._slabs[s]
        inside = False
        for ymin, ymax, xmin, xmax, xi, yi, inv_slope in bucket:
            # Strict (yi > py) != (yj > py) matches ymin <= py < ymax
            if ymin <= py < ymax and px < xmax:
                if px < xmin or px < (py - yi) * inv_slope + xi:
                    inside = not inside
        return inside


def is_axis_aligned_rect(polygon: list[tuple[float, float]]) -> tuple[float, float, float, float] | None:
    """Return ``(min_x, min_y, max_x, max_y)`` if `polygon` is an axis-aligned rectangle, else None."""
    if len(polygon) != 4:
        return None
    xs = {round(p[0], 6) for p in polygon}
    ys = {round(p[1], 6) for p in polygon}
    if len(xs) != 2 or len(ys) != 2:
        return None
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    # Reject degenerate bow-tie / duplicate corners by requiring 4 distinct corners
    if len({(round(p[0], 6), round(p[1], 6)) for p in polygon}) != 4:
        return None
    return (min_x, min_y, max_x, max_y)


def pad_world_aabb(pad: PadWorld, margin: float = 0.0) -> tuple[float, float, float, float]:
    """Return exact world-space AABB of rotated `pad` expanded by `margin` in local axes."""
    a = pad.angle % 360.0
    phw = pad.width * 0.5 + margin
    phh = pad.height * 0.5 + margin
    if a <= 1e-9 or a >= 360.0 - 1e-9 or abs(a - 180.0) <= 1e-9:
        return (pad.x - phw, pad.y - phh, pad.x + phw, pad.y + phh)
    if abs(a - 90.0) <= 1e-9 or abs(a - 270.0) <= 1e-9:
        return (pad.x - phh, pad.y - phw, pad.x + phh, pad.y + phw)
    rad = math.radians(pad.angle)
    ca, sa = abs(math.cos(rad)), abs(math.sin(rad))
    hw = phw * ca + phh * sa
    hh = phw * sa + phh * ca
    return (pad.x - hw, pad.y - hh, pad.x + hw, pad.y + hh)


def aabb_intersects_oriented_pad(
    box: tuple[float, float, float, float],
    pad: PadWorld,
    margin: float = 0.0,
) -> bool:
    """Exact SAT intersection between axis-aligned `box` and rotated rectangular `pad` + `margin`."""
    a = pad.angle % 360.0
    phw = pad.width * 0.5 + margin
    phh = pad.height * 0.5 + margin
    if a <= 1e-9 or a >= 360.0 - 1e-9 or abs(a - 180.0) <= 1e-9:
        return not (
            box[2] <= pad.x - phw
            or pad.x + phw <= box[0]
            or box[3] <= pad.y - phh
            or pad.y + phh <= box[1]
        )
    if abs(a - 90.0) <= 1e-9 or abs(a - 270.0) <= 1e-9:
        return not (
            box[2] <= pad.x - phh
            or pad.x + phh <= box[0]
            or box[3] <= pad.y - phw
            or pad.y + phw <= box[1]
        )
    rad = math.radians(pad.angle)
    ca, sa = math.cos(rad), math.sin(rad)
    aca, asa = abs(ca), abs(sa)
    hw = phw * aca + phh * asa
    hh = phw * asa + phh * aca
    if box[2] <= pad.x - hw or pad.x + hw <= box[0] or box[3] <= pad.y - hh or pad.y + hh <= box[1]:
        return False
    if aca * asa <= 1e-9:
        return True
    bx = (box[0] + box[2]) * 0.5
    by = (box[1] + box[3]) * 0.5
    bhw = (box[2] - box[0]) * 0.5
    bhh = (box[3] - box[1]) * 0.5
    dx, dy = bx - pad.x, by - pad.y
    # Test pad local X axis (ca, sa) and local Y axis (-sa, ca)
    if abs(dx * ca + dy * sa) >= phw + bhw * aca + bhh * asa:
        return False
    if abs(-dx * sa + dy * ca) >= phh + bhw * asa + bhh * aca:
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


PolygonEdge = tuple[float, float, float, float, float, float, float, float]


def polygon_edges(polygon: list[tuple[float, float]]) -> tuple[PolygonEdge, ...]:
    """Precompute `(x1, y1, x2, y2, min_x, max_x, min_y, max_y)` per edge.

    Hot callers that test many boxes against one fixed polygon (board
    outline / cutouts in the M1 obstacle map) build this once instead of
    re-deriving every edge's endpoints and min/max per query. Values are
    exactly the ones the per-query code computed, so results are
    bit-identical.
    """
    n = len(polygon)
    edges: list[PolygonEdge] = []
    for i in range(n):
        px1, py1 = polygon[i]
        px2, py2 = polygon[(i + 1) % n]
        edges.append((
            px1, py1, px2, py2,
            px1 if px1 <= px2 else px2,
            px1 if px1 >= px2 else px2,
            py1 if py1 <= py2 else py2,
            py1 if py1 >= py2 else py2,
        ))
    return tuple(edges)


def box_inside_polygon(
    box: tuple[float, float, float, float],
    polygon: list[tuple[float, float]],
    margin: float = 0.0,
    edges: tuple[PolygonEdge, ...] | None = None,
) -> bool:
    """Return True if AABB `box` lies completely inside `polygon` with at least `margin` clearance.

    `edges` may carry :func:`polygon_edges` precomputed for `polygon`;
    the arithmetic is identical either way.
    """
    n = len(polygon)
    if n < 3:
        return False
    if edges is None:
        edges = polygon_edges(polygon)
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
    for px1, py1, px2, py2, emin_x, emax_x, emin_y, emax_y in edges:
        # Fast AABB rejection for this polygon edge against expanded box
        if emax_x < ex1 or emin_x > ex2 or emax_y < ey1 or emin_y > ey2:
            continue
        for bx1, by1, bx2, by2 in box_edges:
            if margin > 0.0:
                if segment_to_segment_distance(bx1, by1, bx2, by2, px1, py1, px2, py2) < margin - 1e-9:
                    return False
            elif segments_intersect(bx1, by1, bx2, by2, px1, py1, px2, py2):
                return False
    return True


def point_in_pour(px: float, py: float, pour_path: Any, margin: float = 1.0) -> bool:
    """Return True if point `(px, py)` falls inside an EasyEDA `POUR.path` (rect or polygon).

    A `POUR.path` may contain an outer ring followed by hole rings.  Multi-ring
    paths follow the even-odd rule: a point enclosed by an odd number of rings is
    inside, while a point inside a hole is outside.  Points within `margin` of
    any ring edge also count as inside (same edge tolerance as before).
    """
    rings = _iter_pour_polygons(pour_path)
    if sum(1 for poly in rings if point_in_polygon(px, py, poly, margin=0.0)) % 2 == 1:
        return True
    if margin > 0.0:
        for poly in rings:
            n = len(poly)
            for i in range(n):
                x1, y1 = poly[i]
                x2, y2 = poly[(i + 1) % n]
                if point_to_segment_distance(px, py, x1, y1, x2, y2) <= margin:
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
    """Compute the net area (in mil^2) of an EasyEDA `POUR.path` via the shoelace formula.

    Sub-paths are treated as outer rings plus holes using the even-odd nesting
    rule: a ring nested inside an odd number of larger rings is a hole and
    subtracts its area instead of adding to it.
    """
    rings: list[tuple[float, list[tuple[float, float]]]] = []
    for poly in _iter_pour_polygons(pour_path):
        if len(poly) >= 3:
            rings.append((polygon_area(poly), poly))
    total = 0.0
    for area, poly in rings:
        px, py = poly[0]
        depth = sum(
            1
            for other_area, other in rings
            if other_area > area + 1e-9 and point_in_polygon(px, py, other, margin=0.0)
        )
        total += area if depth % 2 == 0 else -area
    return max(0.0, total)


def polygon_bbox(polygon: list[tuple[float, float]]) -> tuple[float, float, float, float]:
    """Return `(min_x, min_y, max_x, max_y)` for a non-empty 2D polygon."""
    xs = [p[0] for p in polygon]
    ys = [p[1] for p in polygon]
    return (min(xs), min(ys), max(xs), max(ys))


def decode_poured_fill_regions(
    pour_fill: list[dict[str, Any]],
    scale: float = 10.0,
) -> list[tuple[list[tuple[float, float]], list[list[tuple[float, float]]]]]:
    """Decode EasyEDA `POURED.pourFill` solid entries (stored in 10 mil) into `(outer, holes)` in mil."""
    regions: list[tuple[list[tuple[float, float]], list[list[tuple[float, float]]]]] = []
    for item in pour_fill:
        if not isinstance(item, dict):
            continue
        if item.get("fill") is False:
            continue
        paths = item.get("path") or []
        if not isinstance(paths, list):
            continue
        sub_polys: list[list[tuple[float, float]]] = []
        for sub in paths:
            if not isinstance(sub, list) or not sub:
                continue
            pts = _extract_polygon_vertices(sub)
            if len(pts) >= 3:
                sub_polys.append([(x * scale, y * scale) for x, y in pts])
        if sub_polys:
            regions.append((sub_polys[0], sub_polys[1:]))
    return regions


def decode_poured_thermal_spokes(
    pour_fill: list[dict[str, Any]],
    scale: float = 10.0,
) -> list[tuple[list[tuple[float, float]], float]]:
    """Decode EasyEDA `POURED.pourFill` thermal-relief spokes (`fill=False`, stored in 10 mil).

    Returns a list of `(points_mil, stroke_width_mil)` polylines.
    """
    spokes: list[tuple[list[tuple[float, float]], float]] = []
    for item in pour_fill:
        if not isinstance(item, dict) or item.get("fill") is not False:
            continue
        paths = item.get("path") or []
        if not isinstance(paths, list):
            continue
        raw_sw = item.get("strokeWidth", 1.0)
        try:
            sw_mil = max(1.0, float(raw_sw or 1.0) * scale)
        except (TypeError, ValueError):
            sw_mil = max(1.0, scale)
        for sub in paths:
            if not isinstance(sub, list) or not sub:
                continue
            pts = _extract_polygon_vertices(sub)
            if len(pts) >= 2:
                scaled = [(x * scale, y * scale) for x, y in pts]
                # Skip degenerate zero-length spokes
                if any(
                    math.hypot(scaled[i + 1][0] - scaled[i][0], scaled[i + 1][1] - scaled[i][1]) > 1e-6
                    for i in range(len(scaled) - 1)
                ):
                    spokes.append((scaled, sw_mil))
    return spokes


def segment_to_polygon_distance(
    ax1: float,
    ay1: float,
    ax2: float,
    ay2: float,
    polygon: list[tuple[float, float]],
    *,
    closed: bool = True,
) -> float:
    """Exact minimum Euclidean distance from 2D segment `(a1, a2)` to `polygon` (0.0 if overlapping)."""
    n = len(polygon)
    if n < 2:
        return float("inf")
    if closed and n >= 3:
        if point_in_polygon(ax1, ay1, polygon, margin=0.0) or point_in_polygon(ax2, ay2, polygon, margin=0.0):
            return 0.0
    edge_count = n if (closed and n >= 3) else (n - 1)
    best = float("inf")
    for i in range(edge_count):
        px1, py1 = polygon[i]
        px2, py2 = polygon[(i + 1) % n]
        d = segment_to_segment_distance(ax1, ay1, ax2, ay2, px1, py1, px2, py2)
        if d < best:
            best = d
            if best <= 0.0:
                return 0.0
    return best


def segment_inside_polygon(
    ax1: float,
    ay1: float,
    ax2: float,
    ay2: float,
    polygon: list[tuple[float, float]],
    margin: float = 0.0,
) -> bool:
    """Return True if segment `(a1, a2)` lies strictly inside `polygon` with >= `margin` edge clearance."""
    n = len(polygon)
    if n < 3:
        return False
    if not point_in_polygon(ax1, ay1, polygon, margin=0.0) or not point_in_polygon(ax2, ay2, polygon, margin=0.0):
        return False
    s_min_x = min(ax1, ax2) - margin
    s_max_x = max(ax1, ax2) + margin
    s_min_y = min(ay1, ay2) - margin
    s_max_y = max(ay1, ay2) + margin
    for i in range(n):
        px1, py1 = polygon[i]
        px2, py2 = polygon[(i + 1) % n]
        if max(px1, px2) < s_min_x or min(px1, px2) > s_max_x or max(py1, py2) < s_min_y or min(py1, py2) > s_max_y:
            continue
        if margin > 0.0:
            if segment_to_segment_distance(ax1, ay1, ax2, ay2, px1, py1, px2, py2) < margin - 1e-9:
                return False
        elif segments_intersect(ax1, ay1, ax2, ay2, px1, py1, px2, py2):
            return False
    return True


def point_in_filled_region(
    px: float,
    py: float,
    outer: list[tuple[float, float]],
    holes: list[list[tuple[float, float]]],
    margin: float = 0.0,
) -> bool:
    """Return True if `(px, py)` lies inside solid copper region `(outer, holes)`."""
    if not point_in_polygon(px, py, outer, margin=margin):
        return False
    for hole in holes:
        if len(hole) >= 3 and point_in_polygon(px, py, hole, margin=0.0):
            return False
    return True


def segment_to_filled_region_distance(
    ax1: float,
    ay1: float,
    ax2: float,
    ay2: float,
    outer: list[tuple[float, float]],
    holes: list[list[tuple[float, float]]],
) -> float:
    """Exact minimum Euclidean distance from segment `(a1, a2)` to solid copper region `(outer, holes)`."""
    if len(outer) < 3:
        return float("inf")
    if point_in_filled_region(ax1, ay1, outer, holes) or point_in_filled_region(ax2, ay2, outer, holes):
        return 0.0
    best = segment_to_polygon_distance(ax1, ay1, ax2, ay2, outer, closed=False)
    if len(outer) >= 3:
        # Include closing edge (outer[-1] -> outer[0])
        d_close = segment_to_segment_distance(ax1, ay1, ax2, ay2, outer[-1][0], outer[-1][1], outer[0][0], outer[0][1])
        if d_close < best:
            best = d_close
    if best <= 0.0:
        return 0.0
    for hole in holes:
        nh = len(hole)
        if nh < 3:
            continue
        for i in range(nh):
            hx1, hy1 = hole[i]
            hx2, hy2 = hole[(i + 1) % nh]
            d = segment_to_segment_distance(ax1, ay1, ax2, ay2, hx1, hy1, hx2, hy2)
            if d < best:
                best = d
                if best <= 0.0:
                    return 0.0
    return best


class SpatialHash2D:
    """Lightweight uniform-grid 2D spatial index supporting fast AABB queries and keyed updates."""

    def __init__(self, cell_size: float = 100.0) -> None:
        self.cell_size = max(10.0, float(cell_size))
        self._cells: dict[tuple[int, int], list[int]] = {}
        self._items: list[tuple[tuple[float, float, float, float], Any] | None] = []
        self._key_to_idx: dict[Any, int] = {}
        self._idx_cells: dict[int, list[tuple[int, int]]] = {}

    def _cell_range(self, box: tuple[float, float, float, float]) -> tuple[int, int, int, int]:
        inv = 1.0 / self.cell_size
        return (
            math.floor(box[0] * inv),
            math.floor(box[1] * inv),
            math.floor(box[2] * inv),
            math.floor(box[3] * inv),
        )

    def insert(self, box: tuple[float, float, float, float], obj: Any, *, key: Any = None) -> int:
        if key is not None and key in self._key_to_idx:
            return self.upsert(key, box, obj)
        idx = len(self._items)
        self._items.append((box, obj))
        cx1, cy1, cx2, cy2 = self._cell_range(box)
        coords: list[tuple[int, int]] = []
        for gx in range(cx1, cx2 + 1):
            for gy in range(cy1, cy2 + 1):
                c = (gx, gy)
                self._cells.setdefault(c, []).append(idx)
                coords.append(c)
        if key is not None:
            self._key_to_idx[key] = idx
            self._idx_cells[idx] = coords
        return idx

    def remove(self, key: Any) -> None:
        idx = self._key_to_idx.pop(key, None)
        if idx is None:
            return
        self._items[idx] = None
        for c in self._idx_cells.pop(idx, ()):
            bucket = self._cells.get(c)
            if bucket is not None:
                try:
                    bucket.remove(idx)
                except ValueError:
                    pass
                if not bucket:
                    self._cells.pop(c, None)

    def upsert(self, key: Any, box: tuple[float, float, float, float], obj: Any) -> int:
        if key in self._key_to_idx:
            self.remove(key)
        return self.insert(box, obj, key=key)

    def query(self, box: tuple[float, float, float, float], margin: float = 0.0) -> list[Any]:
        qx1 = box[0] - margin
        qy1 = box[1] - margin
        qx2 = box[2] + margin
        qy2 = box[3] + margin
        inv = 1.0 / self.cell_size
        floor = math.floor
        cx1 = floor(qx1 * inv)
        cy1 = floor(qy1 * inv)
        cx2 = floor(qx2 * inv)
        cy2 = floor(qy2 * inv)
        cells = self._cells
        items = self._items
        if cx1 == cx2 and cy1 == cy2:
            bucket = cells.get((cx1, cy1))
            if not bucket:
                return []
            out: list[Any] = []
            for idx in bucket:
                entry = items[idx]
                if entry is None:
                    continue
                ib, obj = entry
                if ib[2] > qx1 and qx2 > ib[0] and ib[3] > qy1 and qy2 > ib[1]:
                    out.append(obj)
            return out
        seen: set[int] = set()
        out = []
        for gx in range(cx1, cx2 + 1):
            for gy in range(cy1, cy2 + 1):
                bucket = cells.get((gx, gy))
                if not bucket:
                    continue
                for idx in bucket:
                    if idx in seen:
                        continue
                    seen.add(idx)
                    entry = items[idx]
                    if entry is None:
                        continue
                    ib, obj = entry
                    if ib[2] > qx1 and qx2 > ib[0] and ib[3] > qy1 and qy2 > ib[1]:
                        out.append(obj)
        return out
