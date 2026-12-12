"""Assembly-drawing SVG renderer (top / mirrored bottom views).

Bottom view is horizontally mirrored with counter-compensated upright
designators and a ``BOTTOM VIEW (MIRRORED)`` badge.  Offline vector
output, zero external references.  Visualization only -- not a
manufacturing sign-off.
"""

from __future__ import annotations

import html
import math
from typing import Any

from layout_polish.optimizers.geometry2d import decode_outline_polygons, pad_world_aabb
from layout_polish.parser.eprj3_loader import ComponentItem, PcbModel
from layout_polish.report.assembly_data import (
    AssemblyComponentInfo,
    _select_pin1_pad,
    build_assembly_data,
)
from layout_polish.report.svg_renderer import _compute_view_box, _points_to_svg_str, _poly_to_d


def _esc(val: Any) -> str:
    return html.escape(str(val), quote=True)


def _component_body_bbox(comp: ComponentItem) -> tuple[float, float, float, float] | None:
    xs: list[float] = []
    ys: list[float] = []
    for gfx in getattr(comp, "outline_graphics", ()):
        for px, py in gfx.points:
            xs.append(px)
            ys.append(py)
    if xs and ys:
        return (min(xs), min(ys), max(xs), max(ys))
    if comp.outline_bbox is not None:
        return comp.outline_bbox
    for p in comp.pads:
        x1, y1, x2, y2 = pad_world_aabb(p)
        xs.extend((x1, x2))
        ys.extend((y1, y2))
    if xs and ys:
        pad = 6.0
        return (min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad)
    return None


def _assembly_label_pose(comp: ComponentItem, info: AssemblyComponentInfo) -> tuple[float, float, float, float]:
    """Compute crisp centered `(cx, cy, svg_rot_deg, font_size)` for an assembly drawing designator."""
    bbox = _component_body_bbox(comp)
    sk = comp.silkscreen
    if bbox is not None:
        bw = max(12.0, bbox[2] - bbox[0])
        bh = max(12.0, bbox[3] - bbox[1])
        bcx = (bbox[0] + bbox[2]) * 0.5
        bcy = (bbox[1] + bbox[3]) * 0.5
    else:
        bw, bh = 60.0, 40.0
        bcx, bcy = comp.x, comp.y

    if sk is not None and sk.visible:
        sx1, sy1, sx2, sy2 = sk.approx_bbox()
        scx = (sx1 + sx2) * 0.5
        scy = (sy1 + sy2) * 0.5
        dist = math.hypot(scx - bcx, scy - bcy)
        # Keep silkscreen center if it sits cleanly on or right beside the component
        if dist <= max(bw, bh) * 1.15 + 75.0:
            cx, cy = scx, scy
            rot = sk.angle
        else:
            cx, cy = bcx, bcy
            rot = comp.angle
        raw_fs = sk.font_size
    else:
        cx, cy = bcx, bcy
        rot = comp.angle
        raw_fs = min(max(min(bw, bh) * 0.42, 16.0), 48.0)

    # Normalize rotation to keep designators easily readable (-90..90 deg)
    norm_rot = ((rot + 180.0) % 360.0) - 180.0
    if norm_rot > 90.0:
        norm_rot -= 180.0
    elif norm_rot <= -90.0:
        norm_rot += 180.0

    # Fit text reasonably inside assembly view
    max_dim = max(bw, bh)
    n_chars = max(2, len(info.designator))
    fit_fs = min(max(raw_fs * 0.85, 16.0), max(18.0, (max_dim * 1.15) / (0.62 * n_chars)))
    return (cx, cy, norm_rot, fit_fs)


def render_assembly_svg(
    pcb: PcbModel,
    info_by_id: dict[str, AssemblyComponentInfo] | None = None,
    *,
    side: str = "top",
    mirror: bool | None = None,
    svg_id: str | None = None,
) -> str:
    """Render an offline high-clarity soldering assembly SVG for `top` or `bottom` (auto-mirrored)."""
    side_norm = "bottom" if str(side).lower().startswith("bot") else "top"
    do_mirror = (side_norm == "bottom") if mirror is None else bool(mirror)
    active_copper_layer = 2 if side_norm == "bottom" else 1
    active_silk_layers = {4} if side_norm == "bottom" else {3}

    if info_by_id is None:
        info_by_id, _ = build_assembly_data(pcb)

    vx, vy, vw, vh = _compute_view_box(pcb)
    cx_board = vx + vw * 0.5
    id_attr = f' id="{_esc(svg_id)}"' if svg_id else ""

    out: list[str] = [
        f'<svg{id_attr} xmlns="http://www.w3.org/2000/svg" viewBox="{vx:.1f} {vy:.1f} {vw:.1f} {vh:.1f}" '
        f'width="100%" height="100%" preserveAspectRatio="xMidYMid meet" '
        f'data-side="{side_norm}" data-mirrored="{str(do_mirror).lower()}" '
        f'style="background:#ffffff;display:block">'
    ]

    if do_mirror:
        out.append(
            f'<g data-layer="board-mirrored" data-mirrored="true" '
            f'transform="translate({2.0 * cx_board:.2f} 0) scale(-1 1)">'
        )
    else:
        out.append('<g data-layer="board-normal" data-mirrored="false">')

    # 1. Board outline & cutouts (high-contrast drafting sheet)
    out.append('<g data-layer="board-outline">')
    for poly in decode_outline_polygons(pcb.board_outline):
        d = _poly_to_d(poly)
        if d:
            out.append(
                f'<path d="{d}" fill="#f8fafc" stroke="#0f172a" stroke-width="{max(4.0, vw * 0.0022):.1f}" '
                f'stroke-linejoin="round"/>'
            )
    for cutout in pcb.board_cutouts:
        for poly in decode_outline_polygons([cutout]):
            d = _poly_to_d(poly)
            if d:
                out.append(
                    f'<path d="{d}" fill="#ffffff" stroke="#475569" stroke-width="3.0" '
                    f'stroke-dasharray="10,6" stroke-linejoin="round"/>'
                )
    out.append("</g>")

    # 2. Vias (subtle grey rings for spatial reference)
    out.append('<g data-layer="vias">')
    for v in pcb.vias:
        vr = max(2.5, v.diameter * 0.5)
        hr = max(1.2, v.hole_diameter * 0.5)
        out.append(
            f'<circle cx="{v.x:.1f}" cy="{-v.y:.1f}" r="{vr:.1f}" fill="#cbd5e1" fill-opacity="0.65"/>'
            f'<circle cx="{v.x:.1f}" cy="{-v.y:.1f}" r="{hr:.1f}" fill="#ffffff"/>'
        )
    out.append("</g>")

    # 3. Components visible on this side: active-layer SMD parts + any THT part
    visible_comps: list[tuple[ComponentItem, AssemblyComponentInfo, bool]] = []
    for comp in sorted(pcb.components.values(), key=lambda c: c.designator or c.comp_id):
        info = info_by_id.get(comp.comp_id)
        if info is None:
            continue
        is_primary_side = comp.layer_id == active_copper_layer
        has_side_pad = any(p.is_through_hole or p.layer_id == active_copper_layer for p in comp.pads)
        if not (is_primary_side or info.has_through_hole or has_side_pad):
            continue
        if info.pad_count == 0 and not is_primary_side:
            continue
        visible_comps.append((comp, info, is_primary_side))

    out.append('<g data-layer="assembly-components">')
    for comp, info, is_primary in visible_comps:
        des_esc = _esc(info.designator)
        grp_esc = _esc(info.group_key)
        opacity = "1.0" if is_primary or info.has_through_hole else "0.55"
        out.append(
            f'<g class="asm-comp" data-comp-id="{_esc(comp.comp_id)}" data-designator="{des_esc}" '
            f'data-group="{grp_esc}" data-value="{_esc(info.value_label)}" '
            f'data-package="{_esc(info.package)}" data-lcsc="{_esc(info.lcsc_part)}" '
            f'data-side="{side_norm}" opacity="{opacity}">'
            f'<title>{des_esc} | {_esc(info.value_label)} | {_esc(info.package)} | {_esc(info.lcsc_part)}</title>'
        )

        # 3a. Component body outline from silkscreen graphics + fallback pad courtyard box
        drew_outline = False
        for gfx in getattr(comp, "outline_graphics", ()):
            if len(gfx.points) < 2:
                continue
            if gfx.layer_id not in active_silk_layers and not info.has_through_hole:
                continue
            gw = max(2.2, min(6.5, gfx.width or 3.5))
            if gfx.closed and len(gfx.points) >= 3:
                d = _poly_to_d(gfx.points)
                if d:
                    out.append(
                        f'<path class="asm-body" d="{d}" fill="#e2e8f0" fill-opacity="0.22" '
                        f'stroke="#1e293b" stroke-width="{gw:.1f}" stroke-linejoin="round"/>'
                    )
                    drew_outline = True
            else:
                out.append(
                    f'<polyline class="asm-body" points="{_points_to_svg_str(gfx.points)}" fill="none" '
                    f'stroke="#1e293b" stroke-width="{gw:.1f}" stroke-linecap="round" stroke-linejoin="round"/>'
                )
                drew_outline = True

        body_box = _component_body_bbox(comp)
        if (not drew_outline) and body_box is not None:
            bx1, by1, bx2, by2 = body_box
            rx = min(4.0, max(1.0, min(bx2 - bx1, by2 - by1) * 0.1))
            out.append(
                f'<rect class="asm-body" x="{bx1:.1f}" y="{-by2:.1f}" width="{max(4.0, bx2 - bx1):.1f}" '
                f'height="{max(4.0, by2 - by1):.1f}" rx="{rx:.1f}" fill="#f1f5f9" fill-opacity="0.45" '
                f'stroke="#1e293b" stroke-width="2.6"/>'
            )

        # 3b. Pads (only pads belonging to this side or THT)
        pin1 = _select_pin1_pad(comp.pads)
        for p in comp.pads:
            if not (p.is_through_hole or p.layer_id == active_copper_layer):
                continue
            pw = max(4.0, p.width)
            ph = max(4.0, p.height)
            sx, sy = p.x, -p.y
            rot = f' transform="rotate({-p.angle:.1f} {sx:.1f} {sy:.1f})"' if abs(p.angle) > 0.1 else ""
            if p.is_through_hole:
                fill = "#fef08a"
                stroke = "#ca8a04"
            elif side_norm == "bottom":
                fill = "#bfdbfe"
                stroke = "#2563eb"
            else:
                fill = "#fecaca"
                stroke = "#dc2626"
            out.append(
                f'<rect class="asm-pad" x="{sx - pw * 0.5:.1f}" y="{sy - ph * 0.5:.1f}" '
                f'width="{pw:.1f}" height="{ph:.1f}" rx="{min(pw, ph) * 0.16:.1f}" '
                f'fill="{fill}" stroke="{stroke}" stroke-width="1.6"{rot}/>'
            )
            if p.is_through_hole:
                hr = max(1.8, min(pw, ph) * 0.28)
                out.append(f'<circle cx="{sx:.1f}" cy="{sy:.1f}" r="{hr:.1f}" fill="#ffffff" stroke="{stroke}" stroke-width="1.2"/>')

        # 3c. Pin 1 polarity marker
        if pin1 is not None and len(comp.pads) >= 2 and (pin1.is_through_hole or pin1.layer_id == active_copper_layer):
            p1x, p1y = pin1.x, -pin1.y
            pr = min(9.5, max(3.6, min(pin1.width, pin1.height) * (0.28 if info.is_polarized else 0.18)))
            marker_col = "#dc2626" if info.is_polarized else "#f97316"
            out.append(
                f'<circle class="asm-pin1" data-role="pin1-marker" data-pad="{_esc(pin1.pad_num)}" '
                f'cx="{p1x:.1f}" cy="{p1y:.1f}" r="{pr:.1f}" fill="{marker_col}" '
                f'stroke="#ffffff" stroke-width="1.4"/>'
            )

        # 3d. Designator label (counter-compensated when mirrored so glyphs remain forward-readable!)
        if info.designator:
            lcx, lcy, norm_rot, fs = _assembly_label_pose(comp, info)
            sx, sy = lcx, -lcy
            svg_rot = -norm_rot
            if do_mirror:
                # Inside outer scale(-1, 1): local scale(-1, 1) around (sx, sy) restores det=+1 upright glyphs!
                tfm = (
                    f"translate({sx:.1f} {sy:.1f}) scale(-1 1) rotate({norm_rot:.1f}) "
                    f"translate({-sx:.1f} {-sy:.1f})"
                )
                extra_attr = ' data-upright-mirrored="true"'
            else:
                tfm = f"rotate({svg_rot:.1f} {sx:.1f} {sy:.1f})" if abs(svg_rot) > 0.1 else ""
                extra_attr = ""
            tfm_attr = f' transform="{tfm}"' if tfm else ""
            out.append(
                f'<text class="asm-des" x="{sx:.1f}" y="{sy:.1f}" fill="#0f172a" '
                f'stroke="#ffffff" stroke-width="{max(2.0, fs * 0.18):.1f}" paint-order="stroke" '
                f'font-size="{fs:.1f}" font-weight="700" font-family="ui-monospace, Consolas, monospace" '
                f'text-anchor="middle" dominant-baseline="central"{extra_attr}{tfm_attr}>{des_esc}</text>'
            )

        out.append("</g>")
    out.append("</g>")

    # 4. Standalone board silkscreen strings on this side (keep upright in mirrored mode too)
    out.append('<g data-layer="board-strings" opacity="0.72">')
    for st in pcb.silkscreen_texts:
        if st.layer_id not in active_silk_layers:
            continue
        bx1, by1, bx2, by2 = st.approx_bbox()
        cx, sy = (bx1 + bx2) * 0.5, -((by1 + by2) * 0.5)
        fs = max(14.0, st.font_size * 0.85)
        if do_mirror:
            tfm_attr = (
                f' transform="translate({cx:.1f} {sy:.1f}) scale(-1 1) rotate({st.angle:.1f}) '
                f'translate({-cx:.1f} {-sy:.1f})" data-upright-mirrored="true"'
            )
        else:
            tfm_attr = f' transform="rotate({-st.angle:.1f} {cx:.1f} {sy:.1f})"' if abs(st.angle) > 0.1 else ""
        out.append(
            f'<text x="{cx:.1f}" y="{sy:.1f}" fill="#475569" font-size="{fs:.1f}" '
            f'font-family="ui-monospace, Consolas, monospace" text-anchor="middle" dominant-baseline="central"'
            f'{tfm_attr}>{_esc(st.text)}</text>'
        )
    out.append("</g>")

    out.append("</g>")  # End board-mirrored / board-normal

    # 5. Top-left viewport badge OUTSIDE the mirrored group so badge itself is always upright at top-left
    badge_x = vx + max(16.0, vw * 0.015)
    badge_y = vy + max(16.0, vh * 0.018)
    badge_fs = max(18.0, min(44.0, min(vw, vh) * 0.024))
    badge_text = "BOTTOM VIEW (MIRRORED)" if do_mirror else "TOP VIEW"
    badge_bg = "#1d4ed8" if do_mirror else "#0f172a"
    badge_w = len(badge_text) * badge_fs * 0.65 + badge_fs * 1.1
    badge_h = badge_fs * 1.65
    out.append(
        f'<g data-role="side-badge" data-side="{side_norm}">'
        f'<rect x="{badge_x:.1f}" y="{badge_y:.1f}" width="{badge_w:.1f}" height="{badge_h:.1f}" '
        f'rx="{badge_h * 0.2:.1f}" fill="{badge_bg}" fill-opacity="0.90"/>'
        f'<text x="{badge_x + badge_w * 0.5:.1f}" y="{badge_y + badge_h * 0.54:.1f}" fill="#ffffff" '
        f'font-size="{badge_fs:.1f}" font-weight="700" font-family="ui-monospace, Consolas, sans-serif" '
        f'text-anchor="middle" dominant-baseline="central">{badge_text}</text>'
        f'</g>'
    )

    out.append("</svg>")
    return "\n".join(out)

