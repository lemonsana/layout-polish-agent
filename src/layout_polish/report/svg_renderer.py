"""Zero-dependency SVG renderer for JLCEDA Pro `PcbModel` and M1-M5 diagnostic redlines.

Maps EasyEDA PCB world coordinates (mil, Cartesian Y-up) to SVG (Y-down) via `(x, -y)`.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

from layout_polish.checkers.copper_index import deduplicate_layer_regions, deduplicate_layer_thermal_spokes
from layout_polish.common import escape_html as _esc
from layout_polish.optimizers.geometry2d import (
    _iter_pour_polygons,
    arc_center_radius_two_point,
    decode_outline_polygons,
    pad_world_aabb,
)
from layout_polish.parser.eprj3_loader import PcbModel, TrackArc

if TYPE_CHECKING:
    from layout_polish.checkers.decoupling import DecouplingAuditSummary
    from layout_polish.checkers.diff_pair import DiffPairAuditResult
    from layout_polish.checkers.ground_plane import GroundAuditSummary
    from layout_polish.checkers.right_angle import CornerIssue
    from layout_polish.optimizers.silkscreen import SilkscreenAuditReport


def _poly_to_d(pts: list[tuple[float, float]]) -> str:
    if len(pts) < 3:
        return ""
    parts = [f"M{pts[0][0]:.1f},{-pts[0][1]:.1f}"]
    parts.extend(f"L{x:.1f},{-y:.1f}" for x, y in pts[1:])
    parts.append("Z")
    return " ".join(parts)


def _arc_to_svg_d(arc: TrackArc) -> str:
    """Build an SVG path `d` string for a PCB copper `TrackArc` in `(x, -y)` coordinates."""
    geom = arc_center_radius_two_point(arc.start_x, arc.start_y, arc.end_x, arc.end_y, arc.angle)
    if geom is not None:
        _cx, _cy, radius = geom
        large_arc = 1 if abs(arc.angle) > 180.0 else 0
        # PCB Y-up CCW (angle > 0) stays visually CCW in SVG (x, -y) -> sweep-flag = 0; CW (angle < 0) -> 1
        sweep = 1 if arc.angle < 0.0 else 0
        return (
            f"M{arc.start_x:.1f},{-arc.start_y:.1f} "
            f"A{radius:.2f},{radius:.2f} 0 {large_arc},{sweep} {arc.end_x:.1f},{-arc.end_y:.1f}"
        )
    if len(arc.points) >= 2:
        parts = [f"M{arc.points[0][0]:.1f},{-arc.points[0][1]:.1f}"]
        parts.extend(f"L{x:.1f},{-y:.1f}" for x, y in arc.points[1:])
        return " ".join(parts)
    return ""


def _points_to_svg_str(pts: list[tuple[float, float]]) -> str:
    return " ".join(f"{x:.1f},{-y:.1f}" for x, y in pts)


def _compute_view_box(pcb: PcbModel) -> tuple[float, float, float, float]:
    xs: list[float] = []
    ys: list[float] = []

    for poly in decode_outline_polygons(pcb.board_outline):
        for x, y in poly:
            xs.append(x)
            ys.append(y)
    for comp in pcb.components.values():
        for p in comp.pads:
            bx1, by1, bx2, by2 = pad_world_aabb(p)
            xs.extend((bx1, bx2))
            ys.extend((by1, by2))
        if comp.silkscreen is not None and comp.silkscreen.visible:
            sb = comp.silkscreen.approx_bbox()
            xs.extend((sb[0], sb[2]))
            ys.extend((sb[1], sb[3]))
    for tr in pcb.tracks:
        xs.extend((tr.x1, tr.x2))
        ys.extend((tr.y1, tr.y2))
    for arc in getattr(pcb, "arcs", ()):
        for px, py in arc.points:
            xs.append(px)
            ys.append(py)
    for v in pcb.vias:
        xs.extend((v.x - v.diameter * 0.5, v.x + v.diameter * 0.5))
        ys.extend((v.y - v.diameter * 0.5, v.y + v.diameter * 0.5))

    if not xs or not ys:
        return (-100.0, -900.0, 1000.0, 1000.0)

    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    span_x = max(120.0, max_x - min_x)
    span_y = max(120.0, max_y - min_y)
    pad = max(80.0, 0.06 * max(span_x, span_y))
    vx = min_x - pad
    vy = -(max_y + pad)
    vw = span_x + 2.0 * pad
    vh = span_y + 2.0 * pad
    return (vx, vy, vw, vh)


def _pour_color(net_name: str, layer_id: int) -> tuple[str, str]:
    up = (net_name or "").upper()
    if up in ("AGND", "GNDA", "VSSA"):
        return ("#0ea5e9", "0.24")
    if up in ("DGND", "GNDD", "VSSD"):
        return ("#3b82f6", "0.24")
    if up in ("PGND", "GNDP"):
        return ("#f97316", "0.24")
    if layer_id == 2:
        return ("#1d4ed8", "0.24")
    if layer_id == 1:
        return ("#b91c1c", "0.18")
    return ("#10b981", "0.20")


def _track_color(layer_id: int) -> str:
    if layer_id == 1:
        return "#ef4444"
    if layer_id == 2:
        return "#3b82f6"
    palette = {15: "#eab308", 16: "#22c55e", 17: "#06b6d4", 18: "#a855f7"}
    return palette.get(layer_id, "#10b981")


def _render_svg_board_outline(out, pcb, stroke_scale, vx: float, vy: float, vw: float, vh: float) -> None:
    # 1. Board outline, cutouts, and copper keepout regions
    out.append('<g data-layer="board-outline">')
    outlines = decode_outline_polygons(pcb.board_outline)
    if outlines:
        for poly in outlines:
            d = _poly_to_d(poly)
            if d:
                out.append(
                    f'<path d="{d}" fill="#0c1b15" stroke="#94a3b8" stroke-width="{2.4 * stroke_scale:.1f}" '
                    f'stroke-linejoin="round"/>'
                )
    else:
        out.append(
            f'<rect x="{vx + 40:.1f}" y="{vy + 40:.1f}" width="{max(40.0, vw - 80):.1f}" '
            f'height="{max(40.0, vh - 80):.1f}" fill="#0c1b15" stroke="#475569" '
            f'stroke-dasharray="{8 * stroke_scale:.1f},{6 * stroke_scale:.1f}" stroke-width="{1.5 * stroke_scale:.1f}"/>'
        )
    for cut in decode_outline_polygons(pcb.board_cutouts):
        d = _poly_to_d(cut)
        if d:
            out.append(f'<path d="{d}" fill="#070b12" stroke="#64748b" stroke-width="{1.6 * stroke_scale:.1f}"/>')
    for kr in pcb.keepout_regions:
        for poly in _iter_pour_polygons(kr.path):
            d = _poly_to_d(poly)
            if d:
                out.append(
                    f'<path d="{d}" fill="#f59e0b" fill-opacity="0.10" stroke="#f59e0b" '
                    f'stroke-width="{1.6 * stroke_scale:.1f}" stroke-dasharray="{6 * stroke_scale:.1f},{4 * stroke_scale:.1f}">'
                    f'<title>Keepout L{kr.layer_id} {",".join(kr.prohibit_types)}</title></path>'
                )
    out.append("</g>")


def _render_svg_pours(out, pcb, stroke_scale) -> None:
    # 2. Copper pours grouped by Bottom (L2), Inner (15..46), Top (L1)
    pour_layers = sorted({p.layer_id for p in pcb.pours})
    layer_groups: list[tuple[str, list[int]]] = [
        ("pours-L2", [2] if 2 in pour_layers else []),
        ("pours-inner", [lid for lid in pour_layers if 15 <= lid <= 46]),
        ("pours-L1", [1] if 1 in pour_layers else []),
    ]
    for grp_name, lids in layer_groups:
        out.append(f'<g data-layer="{grp_name}">')
        for lid in lids:
            regions, _ = deduplicate_layer_regions(pcb, lid, allowed_nets=None)
            for reg in regions:
                d_parts = [_poly_to_d(reg.outer)]
                for hole in reg.holes:
                    hd = _poly_to_d(hole)
                    if hd:
                        d_parts.append(hd)
                d_full = " ".join(p for p in d_parts if p)
                if not d_full:
                    continue
                fill_c, fill_op = _pour_color(reg.net_name, lid)
                out.append(
                    f'<path d="{d_full}" fill="{fill_c}" fill-opacity="{fill_op}" '
                    f'fill-rule="evenodd" stroke="{fill_c}" stroke-opacity="0.45" stroke-width="{0.8 * stroke_scale:.1f}">'
                    f'<title>POUR L{lid}: {_esc(reg.net_name)}</title></path>'
                )
            for sp_net, sp_pts, sp_w in deduplicate_layer_thermal_spokes(pcb, lid, allowed_nets=None):
                if len(sp_pts) < 2:
                    continue
                sp_d = " ".join(
                    [f"M{sp_pts[0][0]:.1f},{-sp_pts[0][1]:.1f}"]
                    + [f"L{x:.1f},{-y:.1f}" for x, y in sp_pts[1:]]
                )
                fill_c, _ = _pour_color(sp_net, lid)
                out.append(
                    f'<path d="{sp_d}" fill="none" stroke="{fill_c}" stroke-width="{max(2.0, sp_w):.1f}" '
                    f'stroke-linecap="butt" stroke-opacity="0.72" data-primitive="pour-spoke">'
                    f'<title>POUR SPOKE L{lid}: {_esc(sp_net)}</title></path>'
                )
        out.append("</g>")


def _render_svg_tracks(out, pcb, stroke_scale) -> tuple[list, set]:
    # 3. Copper tracks & copper ARCs grouped by L2 / inner / L1
    pcb_arcs = list(getattr(pcb, "arcs", ()))
    rendered_arc_ids = {a.arc_id for a in pcb_arcs}
    tracks_l2 = [t for t in pcb.tracks if t.layer_id == 2 and not (t.is_arc and t.source_arc_id in rendered_arc_ids)]
    tracks_in = [
        t for t in pcb.tracks if 15 <= t.layer_id <= 46 and not (t.is_arc and t.source_arc_id in rendered_arc_ids)
    ]
    tracks_l1 = [t for t in pcb.tracks if t.layer_id == 1 and not (t.is_arc and t.source_arc_id in rendered_arc_ids)]
    arcs_l2 = [a for a in pcb_arcs if a.layer_id == 2]
    arcs_in = [a for a in pcb_arcs if 15 <= a.layer_id <= 46]
    arcs_l1 = [a for a in pcb_arcs if a.layer_id == 1]
    for grp_name, tr_list, arc_list in (
        ("tracks-L2", tracks_l2, arcs_l2),
        ("tracks-inner", tracks_in, arcs_in),
        ("tracks-L1", tracks_l1, arcs_l1),
    ):
        out.append(f'<g data-layer="{grp_name}">')
        for t in tr_list:
            col = _track_color(t.layer_id)
            w = max(2.5, t.width or 6.0)
            out.append(
                f'<line x1="{t.x1:.1f}" y1="{-t.y1:.1f}" x2="{t.x2:.1f}" y2="{-t.y2:.1f}" '
                f'stroke="{col}" stroke-width="{w:.1f}" stroke-linecap="round" stroke-opacity="0.88">'
                f'<title>{_esc(t.net_name)} (L{t.layer_id}, w={w:.1f}mil)</title></line>'
            )
        for arc in arc_list:
            d = _arc_to_svg_d(arc)
            if not d:
                continue
            col = _track_color(arc.layer_id)
            w = max(2.5, arc.width or 6.0)
            out.append(
                f'<path d="{d}" fill="none" stroke="{col}" stroke-width="{w:.1f}" '
                f'stroke-linecap="round" stroke-opacity="0.88" data-primitive="arc">'
                f'<title>{_esc(arc.net_name)} ARC (L{arc.layer_id}, w={w:.1f}mil, len={arc.arc_length:.1f}mil)</title></path>'
            )
        out.append("</g>")
    return pcb_arcs, rendered_arc_ids


def _render_svg_pads(out, pcb) -> None:
    # 4. Pads
    out.append('<g data-layer="pads">')
    for comp in pcb.components.values():
        for p in comp.pads:
            if p.is_through_hole:
                col = "#eab308"
            elif p.layer_id == 2:
                col = "#60a5fa"
            else:
                col = "#f87171"
            pw = max(4.0, p.width)
            ph = max(4.0, p.height)
            sx, sy = p.x, -p.y
            rot = f' transform="rotate({-p.angle:.1f} {sx:.1f} {sy:.1f})"' if abs(p.angle) > 0.1 else ""
            out.append(
                f'<rect x="{sx - pw * 0.5:.1f}" y="{sy - ph * 0.5:.1f}" width="{pw:.1f}" height="{ph:.1f}" '
                f'rx="{min(pw, ph) * 0.18:.1f}" fill="{col}" fill-opacity="0.90"{rot}>'
                f'<title>{_esc(p.designator)}.{_esc(p.pad_num)} [{_esc(p.net_name)}]</title></rect>'
            )
            if p.is_through_hole:
                hr = max(2.0, min(pw, ph) * 0.28)
                out.append(f'<circle cx="{sx:.1f}" cy="{sy:.1f}" r="{hr:.1f}" fill="#070b12"/>')
    out.append("</g>")


def _render_svg_vias(out, pcb) -> None:
    # 5. Vias
    out.append('<g data-layer="vias">')
    for v in pcb.vias:
        vr = max(3.0, v.diameter * 0.5)
        hr = max(1.5, v.hole_diameter * 0.5)
        out.append(
            f'<circle cx="{v.x:.1f}" cy="{-v.y:.1f}" r="{vr:.1f}" fill="#34d399" fill-opacity="0.85">'
            f'<title>VIA {_esc(v.net_name)}</title></circle>'
            f'<circle cx="{v.x:.1f}" cy="{-v.y:.1f}" r="{hr:.1f}" fill="#070b12"/>'
        )
    out.append("</g>")


def _render_svg_silkscreen(out, pcb) -> None:
    # 6. Silkscreen footprint outlines, designators & standalone STRING labels
    out.append('<g data-layer="silkscreen">')
    for comp in pcb.components.values():
        for gfx in getattr(comp, "outline_graphics", ()):
            if gfx.layer_id not in (3, 4) or len(gfx.points) < 2:
                continue
            col = "#cbd5e1" if gfx.layer_id == 3 else "#38bdf8"
            gw = max(1.5, min(8.0, gfx.width or 4.0))
            if gfx.closed and len(gfx.points) >= 3:
                d = _poly_to_d(gfx.points)
                if d:
                    out.append(
                        f'<path d="{d}" fill="none" stroke="{col}" stroke-width="{gw:.1f}" '
                        f'stroke-opacity="0.32" stroke-linejoin="round"/>'
                    )
            else:
                out.append(
                    f'<polyline points="{_points_to_svg_str(gfx.points)}" fill="none" stroke="{col}" '
                    f'stroke-width="{gw:.1f}" stroke-opacity="0.32" stroke-linecap="round" stroke-linejoin="round"/>'
                )
    for comp in pcb.components.values():
        sk = comp.silkscreen
        if sk is None or not sk.visible or not sk.designator:
            continue
        bx1, by1, bx2, by2 = sk.approx_bbox()
        cx, sy = (bx1 + bx2) * 0.5, -((by1 + by2) * 0.5)
        fs = max(14.0, sk.font_size * 0.92)
        col = "#f8fafc" if sk.layer_id == 3 else "#38bdf8"
        rot = f' transform="rotate({-sk.angle:.1f} {cx:.1f} {sy:.1f})"' if abs(sk.angle) > 0.1 else ""
        out.append(
            f'<text x="{cx:.1f}" y="{sy:.1f}" fill="{col}" font-size="{fs:.1f}" '
            f'font-family="monospace" text-anchor="middle" dominant-baseline="central" fill-opacity="0.9"{rot}>'
            f'{_esc(sk.designator)}</text>'
        )
    for st in pcb.silkscreen_texts:
        bx1, by1, bx2, by2 = st.approx_bbox()
        cx, sy = (bx1 + bx2) * 0.5, -((by1 + by2) * 0.5)
        fs = max(14.0, st.font_size * 0.92)
        rot = f' transform="rotate({-st.angle:.1f} {cx:.1f} {sy:.1f})"' if abs(st.angle) > 0.1 else ""
        out.append(
            f'<text x="{cx:.1f}" y="{sy:.1f}" fill="#fde047" font-size="{fs:.1f}" '
            f'font-family="monospace" text-anchor="middle" dominant-baseline="central" fill-opacity="0.92"{rot}>'
            f'{_esc(st.text)}</text>'
        )
    out.append("</g>")


def _render_svg_overlay_m1(out, pcb, silk_audit, stroke_scale) -> None:
    # 7. Overlay M1: Silkscreen conflicts
    out.append('<g data-layer="overlay-M1">')
    if silk_audit is not None:
        comp_by_des = {c.designator: c for c in pcb.components.values() if c.designator}
        flagged: dict[str, list[str]] = {}
        for kind, rows in (
            ("压焊盘", silk_audit.pad_overlaps),
            ("互叠", silk_audit.silk_overlaps),
            ("出板框", silk_audit.out_of_board),
            ("非标角", silk_audit.non_standard_angles),
        ):
            for row in rows:
                d = str(row.get("designator") or row.get("a") or "")
                if d:
                    flagged.setdefault(d, []).append(kind)
                d2 = str(row.get("b") or "")
                if d2:
                    flagged.setdefault(d2, []).append(kind)
        for des, kinds in flagged.items():
            comp = comp_by_des.get(des)
            if comp is None or comp.silkscreen is None:
                continue
            x1, y1, x2, y2 = comp.silkscreen.approx_bbox()
            out.append(
                f'<rect x="{x1 - 4:.1f}" y="{-y2 - 4:.1f}" width="{max(8.0, x2 - x1 + 8):.1f}" '
                f'height="{max(8.0, y2 - y1 + 8):.1f}" fill="#ef4444" fill-opacity="0.18" '
                f'stroke="#ff3b5c" stroke-width="{2.2 * stroke_scale:.1f}" stroke-dasharray="{5 * stroke_scale:.1f},{3 * stroke_scale:.1f}">'
                f'<title>M1 {_esc(des)}: {_esc(", ".join(sorted(set(kinds))))}</title></rect>'
            )
    out.append("</g>")


def _render_svg_overlay_m2(out, angles, stroke_scale) -> None:
    # 8. Overlay M2: Right/Acute corners
    out.append('<g data-layer="overlay-M2">')
    if angles:
        r_mark = 12.0 * stroke_scale
        for ang in angles:
            col = "#ff2e63" if ang.severity == "ACUTE" else "#fb7185"
            out.append(
                f'<circle cx="{ang.x:.1f}" cy="{-ang.y:.1f}" r="{r_mark:.1f}" fill="none" '
                f'stroke="{col}" stroke-width="{2.2 * stroke_scale:.1f}">'
                f'<title>M2 {ang.severity} {ang.angle_deg:.1f}° ({_esc(ang.net_name)})</title></circle>'
            )
    out.append("</g>")


def _render_svg_overlay_m3(out, decouple_audit, stroke_scale) -> None:
    # 9. Overlay M3: Decoupling issues
    out.append('<g data-layer="overlay-M3">')
    if decouple_audit is not None:
        d_sz = 14.0 * stroke_scale
        for iss in decouple_audit.issues:
            if iss.x_mil is None or iss.y_mil is None:
                continue
            sx, sy = iss.x_mil, -iss.y_mil
            col = "#f43f5e" if iss.severity == "ERROR" else "#f59e0b"
            out.append(
                f'<polygon points="{sx:.1f},{sy - d_sz:.1f} {sx + d_sz:.1f},{sy:.1f} '
                f'{sx:.1f},{sy + d_sz:.1f} {sx - d_sz:.1f},{sy:.1f}" '
                f'fill="{col}" fill-opacity="0.25" stroke="{col}" stroke-width="{2.2 * stroke_scale:.1f}">'
                f'<title>M3 {iss.issue_type} {_esc(iss.ic_designator)}.{_esc(iss.ic_pad_num)} ({_esc(iss.power_net)})</title></polygon>'
            )
    out.append("</g>")


def _render_svg_overlay_m4(out, pcb, diff_audit, stroke_scale, pcb_arcs, rendered_arc_ids) -> None:
    # 10. Overlay M4: Differential pairs & decoupled split risk segments
    out.append('<g data-layer="overlay-M4">')
    if diff_audit is not None:
        warn_nets: set[str] = set()
        ok_nets: set[str] = set()
        for pair in diff_audit.pairs:
            target = warn_nets if pair.status == "WARN" else ok_nets
            target.add(pair.pos_net)
            target.add(pair.neg_net)
        for tr in pcb.tracks:
            if tr.is_arc and tr.source_arc_id in rendered_arc_ids:
                continue
            if tr.net_name in warn_nets:
                out.append(
                    f'<line x1="{tr.x1:.1f}" y1="{-tr.y1:.1f}" x2="{tr.x2:.1f}" y2="{-tr.y2:.1f}" '
                    f'stroke="#fb923c" stroke-width="{max(8.0, (tr.width or 6.0) + 6.0):.1f}" stroke-opacity="0.55" stroke-linecap="round">'
                    f'<title>M4 WARN 差分对 {_esc(tr.net_name)}</title></line>'
                )
            elif tr.net_name in ok_nets:
                out.append(
                    f'<line x1="{tr.x1:.1f}" y1="{-tr.y1:.1f}" x2="{tr.x2:.1f}" y2="{-tr.y2:.1f}" '
                    f'stroke="#22d3ee" stroke-width="{max(6.0, (tr.width or 6.0) + 4.0):.1f}" stroke-opacity="0.35" stroke-linecap="round"/>'
                )
        for arc in pcb_arcs:
            if arc.net_name not in warn_nets and arc.net_name not in ok_nets:
                continue
            d = _arc_to_svg_d(arc)
            if not d:
                continue
            is_w = arc.net_name in warn_nets
            col = "#fb923c" if is_w else "#22d3ee"
            sw = max(8.0, (arc.width or 6.0) + 6.0) if is_w else max(6.0, (arc.width or 6.0) + 4.0)
            op = "0.55" if is_w else "0.35"
            out.append(
                f'<path d="{d}" fill="none" stroke="{col}" stroke-width="{sw:.1f}" '
                f'stroke-opacity="{op}" stroke-linecap="round">'
                f'<title>M4 差分圆弧 {_esc(arc.net_name)}</title></path>'
            )
        # Highlight decoupled / split risk sections along differential pairs
        for pair in diff_audit.pairs:
            coupling = getattr(pair, "coupling", None)
            if coupling is None or not coupling.decoupled_segments:
                continue
            for seg in coupling.decoupled_segments:
                pts = seg.points_mil if len(seg.points_mil) >= 2 else [
                    (seg.start_x_mil, seg.start_y_mil),
                    (seg.end_x_mil, seg.end_y_mil),
                ]
                mid_pt = pts[len(pts) // 2]
                title = (
                    f"M4 解耦分叉风险 {pair.pos_net}/{pair.neg_net} ({pair.protocol}): "
                    f"长度 {seg.length_mm:.2f}mm, 最大间距 {seg.max_spacing_mm:.2f}mm"
                )
                out.append(
                    f'<polyline points="{_points_to_svg_str(pts)}" fill="none" stroke="#f43f5e" '
                    f'stroke-width="{4.2 * stroke_scale:.1f}" stroke-dasharray="{8 * stroke_scale:.1f},{4 * stroke_scale:.1f}" '
                    f'stroke-linecap="round" stroke-linejoin="round" data-m4-kind="decoupled">'
                    f'<title>{_esc(title)}</title></polyline>'
                    f'<circle cx="{mid_pt[0]:.1f}" cy="{-mid_pt[1]:.1f}" r="{6.5 * stroke_scale:.1f}" '
                    f'fill="#f43f5e" fill-opacity="0.85" stroke="#fff" stroke-width="{1.2 * stroke_scale:.1f}">'
                    f'<title>{_esc(title)}</title></circle>'
                )
    out.append("</g>")


def _render_svg_overlay_m5(out, ground_audit, stroke_scale) -> None:
    # 11. Overlay M5: Power modules, analog zones, split-plane crossings, and mixing redlines
    out.append('<g data-layer="overlay-M5">')
    if ground_audit is not None:
        # Analog zone outline (if present)
        az = ground_audit.domain_zones.get("ANALOG")
        if az and az.get("bbox_mil"):
            ax1, ay1, ax2, ay2 = az["bbox_mil"]
            out.append(
                f'<rect x="{ax1 - 16:.1f}" y="{-ay2 - 16:.1f}" width="{(ax2 - ax1) + 32:.1f}" '
                f'height="{(ay2 - ay1) + 32:.1f}" fill="#a855f7" fill-opacity="0.06" stroke="#c084fc" '
                f'stroke-width="{2.0 * stroke_scale:.1f}" stroke-dasharray="{10 * stroke_scale:.1f},{6 * stroke_scale:.1f}">'
                f'<title>模拟功能区 ({az.get("count", 0)} 器件)</title></rect>'
            )

        # Power module envelopes + GND coverage badges
        for pm in ground_audit.power_modules:
            bx1, by1, bx2, by2 = pm.bbox_mil
            col = "#f97316" if pm.module_type == "DCDC" else "#eab308"
            if pm.status == "ERROR":
                col = "#ff2e4c"
            out.append(
                f'<rect x="{bx1 - 14:.1f}" y="{-by2 - 14:.1f}" width="{(bx2 - bx1) + 28:.1f}" '
                f'height="{(by2 - by1) + 28:.1f}" fill="{col}" fill-opacity="0.12" stroke="{col}" '
                f'stroke-width="{2.6 * stroke_scale:.1f}" rx="{8 * stroke_scale:.1f}">'
                f'<title>M5 {pm.designator}({pm.model}) GND={pm.ic_gnd_coverage_pct:.1f}%</title></rect>'
            )
            lbl = f"{pm.designator} {pm.module_type} GND:{pm.ic_gnd_coverage_pct:.0f}%"
            out.append(
                f'<text x="{bx1 - 10:.1f}" y="{-by2 - 22:.1f}" fill="{col}" font-size="{16 * stroke_scale:.1f}" '
                f'font-weight="700" font-family="sans-serif">{_esc(lbl)}</text>'
            )

        # Split-plane crossing redlines
        xr = 11.0 * stroke_scale
        for sc in ground_audit.split_crossings[:40]:
            col = "#ff1f4b" if sc.severity == "ERROR" else "#fb7185"
            out.append(
                f'<line x1="{sc.entry_x_mil:.1f}" y1="{-sc.entry_y_mil:.1f}" '
                f'x2="{sc.exit_x_mil:.1f}" y2="{-sc.exit_y_mil:.1f}" '
                f'stroke="{col}" stroke-width="{4.0 * stroke_scale:.1f}" stroke-linecap="round">'
                f'<title>M5 {_esc(sc.kind)}: {_esc(sc.detail)}</title></line>'
            )
            sx, sy = sc.x_mil, -sc.y_mil
            out.append(
                f'<line x1="{sx - xr:.1f}" y1="{sy - xr:.1f}" x2="{sx + xr:.1f}" y2="{sy + xr:.1f}" '
                f'stroke="{col}" stroke-width="{2.6 * stroke_scale:.1f}"/>'
                f'<line x1="{sx - xr:.1f}" y1="{sy + xr:.1f}" x2="{sx + xr:.1f}" y2="{sy - xr:.1f}" '
                f'stroke="{col}" stroke-width="{2.6 * stroke_scale:.1f}"/>'
            )

        # Analog / power mixing redlines
        for dm in ground_audit.domain_mixing[:15]:
            sx1, sy1 = dm.x_mil, -dm.y_mil
            sx2, sy2 = dm.power_x_mil, -dm.power_y_mil
            mx, my = (sx1 + sx2) * 0.5, (sy1 + sy2) * 0.5
            out.append(
                f'<line x1="{sx1:.1f}" y1="{sy1:.1f}" x2="{sx2:.1f}" y2="{sy2:.1f}" '
                f'stroke="#ff2e4c" stroke-width="{2.8 * stroke_scale:.1f}" stroke-dasharray="{8 * stroke_scale:.1f},{5 * stroke_scale:.1f}">'
                f'<title>M5 混排告警: {_esc(dm.detail)}</title></line>'
                f'<circle cx="{sx1:.1f}" cy="{sy1:.1f}" r="{7 * stroke_scale:.1f}" fill="#ff2e4c"/>'
                f'<text x="{mx:.1f}" y="{my - 6 * stroke_scale:.1f}" fill="#fda4af" font-size="{14 * stroke_scale:.1f}" '
                f'font-weight="700" text-anchor="middle">{_esc(dm.analog_item)}↔{_esc(dm.power_item)} {dm.distance_mm:.1f}mm</text>'
            )
    out.append("</g>")


def _render_svg_overlay_diff(out, diff_highlights, stroke_scale) -> None:
    # 12. Overlay Diff: Before/After changes (moved silkscreen, added pin labels, chamfered segments)
    out.append('<g data-layer="overlay-diff">')
    if diff_highlights:
        for mv in diff_highlights.get("moved_silkscreen") or []:
            ox1, oy1, ox2, oy2 = mv["old_bbox"]
            nx1, ny1, nx2, ny2 = mv["new_bbox"]
            ocx, ocy = (ox1 + ox2) * 0.5, -((oy1 + oy2) * 0.5)
            ncx, ncy = (nx1 + nx2) * 0.5, -((ny1 + ny2) * 0.5)
            out.append(
                f'<line x1="{ocx:.1f}" y1="{ocy:.1f}" x2="{ncx:.1f}" y2="{ncy:.1f}" '
                f'stroke="#34d399" stroke-width="{1.8 * stroke_scale:.1f}" stroke-dasharray="{4 * stroke_scale:.1f},{3 * stroke_scale:.1f}"/>'
                f'<rect x="{nx1 - 3:.1f}" y="{-ny2 - 3:.1f}" width="{max(6.0, nx2 - nx1 + 6):.1f}" '
                f'height="{max(6.0, ny2 - ny1 + 6):.1f}" fill="#10b981" fill-opacity="0.22" stroke="#34d399" '
                f'stroke-width="{1.8 * stroke_scale:.1f}"><title>M1 已优化位号: {_esc(mv["designator"])}</title></rect>'
            )
        for added_str in diff_highlights.get("added_strings") or []:
            bx1, by1, bx2, by2 = added_str["bbox"]
            out.append(
                f'<rect x="{bx1 - 3:.1f}" y="{-by2 - 3:.1f}" width="{max(6.0, bx2 - bx1 + 6):.1f}" '
                f'height="{max(6.0, by2 - by1 + 6):.1f}" fill="#06b6d4" fill-opacity="0.22" stroke="#22d3ee" '
                f'stroke-width="{1.8 * stroke_scale:.1f}"><title>M1 新增标脚: {_esc(added_str["text"])}</title></rect>'
            )
        for seg in diff_highlights.get("added_tracks") or []:
            out.append(
                f'<line x1="{seg["x1"]:.1f}" y1="{-seg["y1"]:.1f}" x2="{seg["x2"]:.1f}" y2="{-seg["y2"]:.1f}" '
                f'stroke="#4ade80" stroke-width="{max(8.0, seg.get("width", 8.0) + 5.0):.1f}" stroke-linecap="round">'
                f'<title>M2 新增 45° 倒角段 ({_esc(seg.get("net", ""))})</title></line>'
            )
    out.append("</g>")

    out.append("</svg>")


def render_board_svg(
    pcb: PcbModel,
    *,
    silk_audit: SilkscreenAuditReport | None = None,
    angles: list[CornerIssue] | None = None,
    decouple_audit: DecouplingAuditSummary | None = None,
    diff_audit: DiffPairAuditResult | None = None,
    ground_audit: GroundAuditSummary | None = None,
    diff_highlights: dict[str, Any] | None = None,
    svg_id: str = "pcb-svg-main",
) -> str:
    """Render PCB geometry + M1-M5 diagnostic redlines into a self-contained `<svg>` string."""
    vx, vy, vw, vh = _compute_view_box(pcb)
    stroke_scale = max(1.0, min(8.0, max(vw, vh) / 500.0))
    out: list[str] = [
        f'<svg id="{_esc(svg_id)}" class="pcb-svg" viewBox="{vx:.1f} {vy:.1f} {vw:.1f} {vh:.1f}" '
        f'xmlns="http://www.w3.org/2000/svg" preserveAspectRatio="xMidYMid meet">'
    ]

    _render_svg_board_outline(out, pcb, stroke_scale, vx, vy, vw, vh)
    _render_svg_pours(out, pcb, stroke_scale)
    pcb_arcs, rendered_arc_ids = _render_svg_tracks(out, pcb, stroke_scale)
    _render_svg_pads(out, pcb)
    _render_svg_vias(out, pcb)
    _render_svg_silkscreen(out, pcb)
    _render_svg_overlay_m1(out, pcb, silk_audit, stroke_scale)
    _render_svg_overlay_m2(out, angles, stroke_scale)
    _render_svg_overlay_m3(out, decouple_audit, stroke_scale)
    _render_svg_overlay_m4(out, pcb, diff_audit, stroke_scale, pcb_arcs, rendered_arc_ids)
    _render_svg_overlay_m5(out, ground_audit, stroke_scale)
    _render_svg_overlay_diff(out, diff_highlights, stroke_scale)

    return "\n".join(out)
