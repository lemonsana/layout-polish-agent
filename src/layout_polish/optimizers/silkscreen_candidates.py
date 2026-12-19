"""Multi-ring silkscreen candidate pose generator & multi-objective unary scorer.

Generates statically collision-free `(x, y, angle, font_size, stroke_width)` candidates
normalized to 0°/90° and JLC readable typography, ranked by component proximity, ownership
unambiguity, body avoidance, orientation alignment, clearance, and stability.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from layout_polish.optimizers.geometry2d import aabb_distance, aabb_intersects_aabb
from layout_polish.optimizers.silkscreen_grid import BBox, SilkscreenObstacleMap
from layout_polish.parser.eprj3_loader import (
    ComponentItem,
    SilkscreenItem,
    anchor_for_bbox_center,
    estimate_text_size,
    silkscreen_bbox_for_pose,
)


@dataclass
class SilkscreenSolverConfig:
    pad_margin_mil: float = 2.0
    silk_margin_mil: float = 2.0
    board_margin_mil: float = 8.0
    min_font_size_mil: float = 31.5
    min_stroke_mil: float = 5.5
    target_font_size_mil: float | None = None
    target_stroke_mil: float | None = None
    allow_adaptive_font_shrink: bool = True
    preferred_angle_deg: float | None = None
    angle_mismatch_penalty: float = 180.0
    max_candidates_per_item: int = 60
    max_search_radius_mil: float = 520.0
    sa_iterations: int = 3200
    sa_t_start: float = 800.0
    sa_t_end: float = 1.0
    seed: int = 42
    preserve_clean_bonus: float = 140.0
    repack_all: bool = False


@dataclass(frozen=True)
class SilkCandidate:
    x: float
    y: float
    angle: float
    font_size: float
    stroke_width: float
    box: BBox
    unary_cost: float
    is_original: bool = False
    dist_to_comp: float = 0.0
    clearance_mil: float = 0.0


def box_center(box: BBox) -> tuple[float, float]:
    return ((box[0] + box[2]) * 0.5, (box[1] + box[3]) * 0.5)


def _same_readability_axis(angle: float, reference: float) -> bool:
    """Treat angles differing by 180 degrees as the same readable orientation."""
    return (round(angle) - round(reference)) % 180 == 0


def target_typography(item: SilkscreenItem, cfg: SilkscreenSolverConfig) -> tuple[float, float]:
    """Compute target `(font_size, stroke_width)` respecting JLC readable DFM minimums."""
    if cfg.target_font_size_mil is not None:
        fs = max(cfg.min_font_size_mil, float(cfg.target_font_size_mil))
    elif item.font_size < cfg.min_font_size_mil:
        fs = round(max(cfg.min_font_size_mil, 32.0), 3)
    else:
        fs = item.font_size

    if cfg.target_stroke_mil is not None:
        sw = max(cfg.min_stroke_mil, float(cfg.target_stroke_mil))
    elif item.stroke_width < cfg.min_stroke_mil:
        sw = round(max(cfg.min_stroke_mil, 6.0), 3)
    else:
        sw = item.stroke_width
    return (fs, sw)


def resolve_preferred_angle(
    movable_pairs: list[tuple[SilkscreenItem, ComponentItem]],
    locked_items: list[SilkscreenItem],
    cfg: SilkscreenSolverConfig,
) -> float:
    """Determine unified target silkscreen orientation (`0.0` or `90.0`), defaulting to `0.0`."""
    if cfg.preferred_angle_deg is not None:
        return 90.0 if round(cfg.preferred_angle_deg) % 180 == 90 else 0.0
    horiz = 0
    vert = 0
    for item in [p[0] for p in movable_pairs] + list(locked_items):
        ang = round(item.angle) % 180
        if ang == 90:
            vert += 1
        elif ang == 0:
            horiz += 1
    if vert >= 4 and vert > horiz * 2:
        return 90.0
    return 0.0


def score_candidate(
    item: SilkscreenItem,
    comp: ComponentItem,
    obs_map: SilkscreenObstacleMap,
    cfg: SilkscreenSolverConfig,
    ax: float,
    ay: float,
    angle: float,
    font_size: float,
    stroke_width: float,
    *,
    is_original: bool,
    orig_clean_static: bool,
    orig_center: tuple[float, float],
    preferred_angle: float = 0.0,
) -> SilkCandidate | None:
    """Validate candidate against static obstacles and compute its multi-objective unary cost."""
    box = silkscreen_bbox_for_pose(
        item.designator,
        ax,
        ay,
        angle,
        font_size,
        origin=item.origin,
        mirror=item.mirror,
        stroke_width=stroke_width,
    )
    if obs_map.has_static_conflict(box, item.layer_id):
        return None

    comp_body = obs_map.comp_bodies[comp.comp_id]
    bcx, bcy = box_center(comp_body)
    cx, cy = box_center(box)

    dist_to_comp = aabb_distance(box, comp_body)
    center_dist = math.hypot(cx - bcx, cy - bcy)
    # Mathematically exact narrowing: `nearest_other` only affects the cost when
    # `nearest_other < dist_to_comp - 2.0`, and `other_ov` only intersects `box`.
    amb_radius = dist_to_comp - 2.0 if dist_to_comp > 2.0 else 0.0
    own_ov, other_ov, nearest_other = obs_map.body_and_ambiguity_metrics(
        box, comp.comp_id, item.layer_id, search_radius=amb_radius
    )
    clr = obs_map.estimate_static_clearance(box, item.layer_id, cap_mil=8.0)

    # Snug proximity objective: sweet spot at 3.0 mil outside component body, steep penalty farther away
    if dist_to_comp < 3.0:
        prox_cost = 2.0 * (3.0 - dist_to_comp)
    else:
        excess = dist_to_comp - 3.0
        prox_cost = 4.0 * excess + 0.05 * (excess * excess)
    cost = prox_cost + 0.025 * center_dist

    if nearest_other < dist_to_comp - 2.0:
        cost += 12.0 * (dist_to_comp - nearest_other)
    if own_ov > 0.0:
        cost += 25.0 + 220.0 * own_ov
    if other_ov > 0.0:
        cost += 60.0 + 500.0 * other_ov

    # Unified orientation preference: penalize deviating from board's unified target orientation
    if not _same_readability_axis(angle, preferred_angle):
        cost += cfg.angle_mismatch_penalty

    # Gentle clearance tie-breaker (never overpowers component proximity)
    cost -= 0.25 * min(clr, 6.0)

    # Stability preference: preserve already-clean, unified-orientation, close spots
    disp_from_orig = math.hypot(cx - orig_center[0], cy - orig_center[1])
    if is_original and orig_clean_static and not cfg.repack_all:
        if _same_readability_axis(angle, preferred_angle) and dist_to_comp <= 20.0 and other_ov <= 0.10 and own_ov <= 0.25:
            cost -= cfg.preserve_clean_bonus
        elif _same_readability_axis(angle, preferred_angle) and other_ov <= 0.10:
            cost -= 35.0
    elif not cfg.repack_all:
        if disp_from_orig <= 1.5 and _same_readability_axis(angle, preferred_angle) and dist_to_comp <= 60.0 and other_ov <= 0.10:
            cost -= 45.0
        else:
            cost += 0.04 * disp_from_orig

    # Discourage adaptive font shrink unless needed
    if font_size < item.font_size - 1e-6 and cfg.target_font_size_mil is None:
        cost += 80.0 * (item.font_size - font_size)

    return SilkCandidate(
        x=ax,
        y=ay,
        angle=angle,
        font_size=font_size,
        stroke_width=stroke_width,
        box=box,
        unary_cost=cost,
        is_original=is_original,
        dist_to_comp=dist_to_comp,
        clearance_mil=clr,
    )


def _prune_diverse(
    raw: list[SilkCandidate],
    max_keep: int,
    min_sep_pref: float,
    min_sep_alt: float,
    preferred_angle: float,
) -> list[SilkCandidate]:
    raw_sorted = sorted(raw, key=lambda c: c.unary_cost)
    # box_center is pure; compute each candidate's centre once instead
    # of once per _fill pass that reaches it (identical floats).
    centers = {id(c): box_center(c.box) for c in raw_sorted}
    kept: list[SilkCandidate] = []
    kept_ctrs: list[tuple[float, float, float, float]] = []
    kept_ids: set[int] = set()

    orig = next((c for c in raw_sorted if c.is_original), None)
    if orig is not None:
        kept.append(orig)
        kept_ctrs.append((orig.angle, orig.font_size, *centers[id(orig)]))
        kept_ids.add(id(orig))

    def _fill(pool: list[SilkCandidate], limit: int, sep: float) -> None:
        sep_sq = sep * sep
        added = 0
        for cand in pool:
            if added >= limit or len(kept) >= max_keep:
                break
            if id(cand) in kept_ids:
                continue
            cx, cy = centers[id(cand)]
            if sep_sq > 0.0:
                too_close = False
                for pa, pfs, px, py in kept_ctrs:
                    if pa != cand.angle or abs(pfs - cand.font_size) > 0.5:
                        continue
                    if (cx - px) ** 2 + (cy - py) ** 2 < sep_sq:
                        too_close = True
                        break
                if too_close:
                    continue
            kept.append(cand)
            kept_ctrs.append((cand.angle, cand.font_size, cx, cy))
            kept_ids.add(id(cand))
            added += 1

    pref_pool = [c for c in raw_sorted if c.angle == preferred_angle]
    alt_pool = [c for c in raw_sorted if c.angle != preferred_angle]
    _fill(pref_pool, max(12, int(max_keep * 0.72)), min_sep_pref)
    _fill(alt_pool, max(8, int(max_keep * 0.25)), min_sep_alt)
    _fill(raw_sorted, max_keep - len(kept), 0.0)
    kept.sort(key=lambda c: c.unary_cost)
    return kept


def _fine_grid_scan(
    bcx: float,
    bcy: float,
    span: float,
    step: float,
    board_bbox: BBox | None,
    add_fn: object,
    *,
    angles: tuple[float, float] = (0.0, 90.0),
    max_cells: int = 1600,
) -> None:
    x_lo, x_hi = bcx - span, bcx + span
    y_lo, y_hi = bcy - span, bcy + span
    if board_bbox is not None:
        x_lo = max(x_lo, board_bbox[0])
        x_hi = min(x_hi, board_bbox[2])
        y_lo = max(y_lo, board_bbox[1])
        y_hi = min(y_hi, board_bbox[3])
    nx = max(1, int((x_hi - x_lo) / step))
    ny = max(1, int((y_hi - y_lo) / step))
    while (nx + 1) * (ny + 1) > max_cells:
        step *= 1.35
        nx = max(1, int((x_hi - x_lo) / step))
        ny = max(1, int((y_hi - y_lo) / step))
    for ix in range(nx + 1):
        px = x_lo + ix * step
        for iy in range(ny + 1):
            py = y_lo + iy * step
            add_fn(px, py, angles[0])  # type: ignore[operator]
            add_fn(px, py, angles[1])  # type: ignore[operator]


def _sample_candidates_for_font(
    item: SilkscreenItem,
    comp: ComponentItem,
    obs_map: SilkscreenObstacleMap,
    cfg: SilkscreenSolverConfig,
    font_size: float,
    stroke_width: float,
    *,
    preferred_angle: float = 0.0,
) -> tuple[list[SilkCandidate], bool]:
    alt_angle = 90.0 if preferred_angle == 0.0 else 0.0
    comp_body = obs_map.comp_bodies[comp.comp_id]
    bx1, by1, bx2, by2 = comp_body
    bcx, bcy = box_center(comp_body)
    bw, bh = bx2 - bx1, by2 - by1

    orig_norm_ang = round(item.angle) % 360
    orig_is_std = orig_norm_ang in (0, 90, 180, 270)
    orig_box = item.approx_bbox()
    orig_center = box_center(orig_box)
    same_typo = abs(font_size - item.font_size) <= 1e-6 and abs(stroke_width - item.stroke_width) <= 1e-6
    orig_clean_static = orig_is_std and same_typo and not obs_map.has_static_conflict(orig_box, item.layer_id)

    raw: list[SilkCandidate] = []
    seen_keys: set[tuple[int, int, int]] = set()

    def _add_center(cx: float, cy: float, ang: float, *, is_orig: bool = False, raw_xy: tuple[float, float] | None = None) -> None:
        if raw_xy is not None:
            ax, ay = raw_xy
        else:
            ax, ay = anchor_for_bbox_center(
                cx, cy, item.designator, ang, font_size, origin=item.origin, mirror=item.mirror
            )
            ax, ay = round(ax, 2), round(ay, 2)
        key = (round(ax * 2), round(ay * 2), int(ang))
        if not is_orig and key in seen_keys:
            return
        seen_keys.add(key)
        cand = score_candidate(
            item,
            comp,
            obs_map,
            cfg,
            ax,
            ay,
            ang,
            font_size,
            stroke_width,
            is_original=is_orig,
            orig_clean_static=orig_clean_static,
            orig_center=orig_center,
            preferred_angle=preferred_angle,
        )
        if cand is not None:
            raw.append(cand)

    # Tier 0: original pose + in-place canonicalized 0°/90° rotation
    if orig_is_std and same_typo:
        _add_center(orig_center[0], orig_center[1], float(orig_norm_ang), is_orig=True, raw_xy=(item.x, item.y))
    for ang in (preferred_angle, alt_angle):
        _add_center(orig_center[0], orig_center[1], ang)

    # Tier 1: Canonical compass & snug along-edge slots around component body
    raw_tw, raw_th = estimate_text_size(item.designator, font_size)
    base_tw, base_th = raw_tw + stroke_width, raw_th + stroke_width
    for ang in (preferred_angle, alt_angle):
        tw, th = (base_th, base_tw) if ang == 90.0 else (base_tw, base_th)
        xs_along = (
            [bx1 + bw * frac for frac in (0.15, 0.35, 0.5, 0.65, 0.85)]
            if bw > 130.0
            else [bcx, bx1 + tw * 0.5, bx2 - tw * 0.5, bx1, bx2]
        )
        ys_along = (
            [by1 + bh * frac for frac in (0.15, 0.35, 0.5, 0.65, 0.85)]
            if bh > 130.0
            else [bcy, by1 + th * 0.5, by2 - th * 0.5, by1, by2]
        )
        for gap in (3.0, 6.0, 11.0, 18.0, 28.0, 42.0):
            for sx in xs_along:
                _add_center(sx, by2 + gap + th * 0.5, ang)
                _add_center(sx, by1 - gap - th * 0.5, ang)
            for sy in ys_along:
                _add_center(bx2 + gap + tw * 0.5, sy, ang)
                _add_center(bx1 - gap - tw * 0.5, sy, ang)
        for gap in (3.0, 10.0, 22.0):
            _add_center(bx2 + gap + tw * 0.5, by2 + gap + th * 0.5, ang)
            _add_center(bx1 - gap - tw * 0.5, by2 + gap + th * 0.5, ang)
            _add_center(bx2 + gap + tw * 0.5, by1 - gap - th * 0.5, ang)
            _add_center(bx1 - gap - tw * 0.5, by1 - gap - th * 0.5, ang)
        _add_center(bcx, bcy, ang)

    # Tier 1.5: Tight local Cartesian grid scan BEFORE wide radial rings when snug preferred slots are scarce
    near_pref = sum(1 for c in raw if c.dist_to_comp <= 24.0 and c.angle == preferred_angle)
    if near_pref < 6:
        local_span = min(max(bw, bh) * 0.5 + 80.0, cfg.max_search_radius_mil)
        _fine_grid_scan(
            bcx,
            bcy,
            local_span,
            12.0,
            obs_map.board_bbox,
            _add_center,
            angles=(preferred_angle, alt_angle),
            max_cells=800,
        )

    # Tier 2: Expanding radial rings around component envelope
    ring_spec = (
        (35.0, 60.0, 95.0, 140.0, 200.0, 280.0, 380.0, 520.0)
        if (len(raw) < 24 or near_pref < 12)
        else (35.0, 65.0, 110.0)
    )
    radii = [r for r in ring_spec if r <= cfg.max_search_radius_mil + 1e-6]
    for r in radii:
        n_dirs = 16 if r <= 200.0 else 24
        for k in range(n_dirs):
            theta = 2.0 * math.pi * k / n_dirs
            px = bcx + (bw * 0.5 + r) * math.cos(theta)
            py = bcy + (bh * 0.5 + r) * math.sin(theta)
            _add_center(px, py, preferred_angle)
            _add_center(px, py, alt_angle)

    # Tier 3: Emergency wide Cartesian grid sweep when tight surroundings leave almost no slots
    if len(raw) < 4:
        _fine_grid_scan(
            bcx,
            bcy,
            float(cfg.max_search_radius_mil),
            32.0,
            obs_map.board_bbox,
            _add_center,
            angles=(preferred_angle, alt_angle),
            max_cells=1600,
        )

    min_sep_pref = min(base_tw, base_th) * 0.25
    min_sep_alt = min(base_tw, base_th) * 0.30
    return (_prune_diverse(raw, cfg.max_candidates_per_item, min_sep_pref, min_sep_alt, preferred_angle), orig_clean_static)


def generate_candidates(
    item: SilkscreenItem,
    comp: ComponentItem,
    obs_map: SilkscreenObstacleMap,
    cfg: SilkscreenSolverConfig,
    *,
    preferred_angle: float = 0.0,
) -> tuple[list[SilkCandidate], bool]:
    """Generate statically valid diverse candidates (with optional readable font-shrink fallback)."""
    base_fs, base_sw = target_typography(item, cfg)
    cands, orig_clean = _sample_candidates_for_font(
        item, comp, obs_map, cfg, base_fs, base_sw, preferred_angle=preferred_angle
    )
    if cands or not cfg.allow_adaptive_font_shrink or cfg.target_font_size_mil is not None:
        return (cands, orig_clean)

    if base_fs > cfg.min_font_size_mil + 0.5:
        for ratio in (0.82, 0.70):
            try_fs = round(max(cfg.min_font_size_mil, base_fs * ratio), 2)
            cands, _ = _sample_candidates_for_font(
                item, comp, obs_map, cfg, try_fs, base_sw, preferred_angle=preferred_angle
            )
            if cands:
                return (cands, False)
    return ([], orig_clean)


def expand_conflict_free_candidate(
    item: SilkscreenItem,
    comp: ComponentItem,
    obs_map: SilkscreenObstacleMap,
    cfg: SilkscreenSolverConfig,
    other_boxes: list[BBox],
    *,
    preferred_angle: float = 0.0,
) -> SilkCandidate | None:
    """Targeted live-grid search avoiding both static obstacles and active neighbor silk boxes."""
    alt_angle = 90.0 if preferred_angle == 0.0 else 0.0
    base_fs, base_sw = target_typography(item, cfg)
    comp_body = obs_map.comp_bodies[comp.comp_id]
    bcx, bcy = box_center(comp_body)
    orig_center = box_center(item.approx_bbox())
    font_trials = [base_fs]
    if cfg.allow_adaptive_font_shrink and cfg.target_font_size_mil is None and base_fs > cfg.min_font_size_mil + 0.5:
        font_trials.append(round(max(cfg.min_font_size_mil, 32.0), 2))

    best: SilkCandidate | None = None
    for fs in font_trials:
        spans: list[tuple[float, float]] = []
        for raw_span, step in ((120.0, 8.0), (260.0, 14.0), (520.0, 24.0)):
            span = min(raw_span, float(cfg.max_search_radius_mil))
            if span > 0.0 and all(abs(span - seen) > 1e-6 for seen, _ in spans):
                spans.append((span, step))
        for span, step in spans:
            x_lo, x_hi = bcx - span, bcx + span
            y_lo, y_hi = bcy - span, bcy + span
            if obs_map.board_bbox is not None:
                x_lo = max(x_lo, obs_map.board_bbox[0])
                x_hi = min(x_hi, obs_map.board_bbox[2])
                y_lo = max(y_lo, obs_map.board_bbox[1])
                y_hi = min(y_hi, obs_map.board_bbox[3])
            nx = max(1, int((x_hi - x_lo) / step))
            ny = max(1, int((y_hi - y_lo) / step))
            while (nx + 1) * (ny + 1) > 2500:
                step *= 1.3
                nx = max(1, int((x_hi - x_lo) / step))
                ny = max(1, int((y_hi - y_lo) / step))
            for ix in range(nx + 1):
                px = x_lo + ix * step
                for iy in range(ny + 1):
                    py = y_lo + iy * step
                    for ang in (preferred_angle, alt_angle):
                        ax, ay = anchor_for_bbox_center(
                            px, py, item.designator, ang, fs, origin=item.origin, mirror=item.mirror
                        )
                        cand = score_candidate(
                            item,
                            comp,
                            obs_map,
                            cfg,
                            round(ax, 2),
                            round(ay, 2),
                            ang,
                            fs,
                            base_sw,
                            is_original=False,
                            orig_clean_static=False,
                            orig_center=orig_center,
                            preferred_angle=preferred_angle,
                        )
                        if cand is None:
                            continue
                        if any(aabb_intersects_aabb(cand.box, ob, cfg.silk_margin_mil) for ob in other_boxes):
                            continue
                        if best is None or cand.unary_cost < best.unary_cost:
                            best = cand
            if best is not None:
                return best
    return best
