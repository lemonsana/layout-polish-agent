"""T7-B: Zero-dependency interactive soldering assembly drawing & printable PDF/HTML/SVG exporter.

Generates standalone offline vector SVG/HTML assembly drawings with:
- Automatic Top / Bottom side views (Bottom view horizontally mirrored with upright
  forward-readable designators + `BOTTOM VIEW (MIRRORED)` badge)
- Component body outlines + Pin 1 polarity markers + readable designators
- Interactive soldering checklist grouped by value/package with bi-directional SVG highlighting
- Crisp `@media print` CSS for one-click high-resolution PDF saving via browser print
"""

from __future__ import annotations

import html
import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from layout_polish.checkers.smt_cost import _collect_log_meta, _extract_lcsc_code
from layout_polish.optimizers.geometry2d import decode_outline_polygons, pad_world_aabb
from layout_polish.parser.eprj3_loader import (
    ComponentItem,
    PadWorld,
    PcbModel,
    load_eprj3_project,
    load_pcb_file,
)
from layout_polish.parser.esch2_loader import SchematicModel
from layout_polish.report.svg_renderer import _compute_view_box, _points_to_svg_str, _poly_to_d

_NON_BOM_RE = re.compile(r"^(?:QR|FID|MARK|LOGO|BARCODE|MH|HOLE|SCREW)\d*$", re.I)
_PKG_CLEAN_RE = re.compile(r"(?<![A-Za-z0-9])([RC]?(?:0201|0402|0603|0805|1206|1210|2512))(?![0-9])", re.I)
_POLARIZED_DES_RE = re.compile(r"^(?:D|LED|ZD|TVS|U|IC|Q|M|J|CN|P|H|CON|BT|BAT|Y|X|BZ|LS)\d*", re.I)


def _esc(val: Any) -> str:
    return html.escape(str(val), quote=True)


def _clean_package(fp_title: str, sup_fp: str) -> str:
    raw = (sup_fp or fp_title or "").strip()
    if not raw:
        return "-"
    # Strip trailing footprint noise like CAP-SMD_L1.6-W0.8 or _C12345 if overly long
    if len(raw) <= 28:
        return raw
    m = _PKG_CLEAN_RE.search(raw)
    if m:
        return m.group(1).upper().lstrip("RC") if len(m.group(1)) == 5 and m.group(1)[0].upper() in ("R", "C") else m.group(1)
    return raw[:28] + "…"


def _extract_value_label(merged_attrs: dict[str, Any], sc_val: str, fp_title: str) -> str:
    for key in ("Value", "Resistance", "Capacitance", "标称值", "阻值", "容值", "参数", "Comment", "Name"):
        v = str(merged_attrs.get(key) or "").strip()
        if v and v not in ("?", "-", "None"):
            return v
    if sc_val and sc_val.strip():
        return sc_val.strip()
    for key in ("Manufacturer Part", "BOM_Manufacturer Part", "Device Name", "Title"):
        v = str(merged_attrs.get(key) or "").strip()
        if v and v not in ("?", "-", "None"):
            return v
    return fp_title or "-"


def _select_pin1_pad(pads: list[PadWorld]) -> PadWorld | None:
    if len(pads) < 2:
        return pads[0] if pads else None
    for preferred in ("1", "A1", "+", "A", "K", "P1"):
        for p in pads:
            if p.pad_num.strip().upper() == preferred:
                return p
    # Fallback: pad with lowest numeric id if available, else first pad
    numeric = []
    for p in pads:
        try:
            numeric.append((int(p.pad_num.strip()), p))
        except ValueError:
            pass
    if numeric:
        numeric.sort(key=lambda pair: pair[0])
        return numeric[0][1]
    return pads[0]


@dataclass
class AssemblyComponentInfo:
    comp_id: str
    designator: str
    layer_id: int
    side: str  # "top" | "bottom"
    x: float
    y: float
    angle: float
    value_label: str
    package: str
    lcsc_part: str
    mpn: str
    has_through_hole: bool
    pad_count: int
    is_polarized: bool
    group_key: str = ""
    attrs: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "comp_id": self.comp_id,
            "designator": self.designator,
            "layer_id": self.layer_id,
            "side": self.side,
            "x": round(self.x, 2),
            "y": round(self.y, 2),
            "angle": round(self.angle, 1),
            "value_label": self.value_label,
            "package": self.package,
            "lcsc_part": self.lcsc_part,
            "mpn": self.mpn,
            "has_through_hole": self.has_through_hole,
            "pad_count": self.pad_count,
            "group_key": self.group_key,
        }


@dataclass
class AssemblyBomGroup:
    group_key: str
    side: str  # "top" | "bottom"
    value_label: str
    package: str
    lcsc_part: str
    mpn: str
    quantity: int
    designators: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_key": self.group_key,
            "side": self.side,
            "value_label": self.value_label,
            "package": self.package,
            "lcsc_part": self.lcsc_part,
            "mpn": self.mpn,
            "quantity": self.quantity,
            "designators": list(self.designators),
        }


def build_assembly_data(
    pcb: PcbModel,
    schematic: SchematicModel | None = None,
    *,
    sch_files: list[Path] | None = None,
) -> tuple[dict[str, AssemblyComponentInfo], list[AssemblyBomGroup]]:
    """Collect enriched component metadata & value/package soldering BOM groups for a `PcbModel`."""
    pcb_dev_attrs, fp_titles = _collect_log_meta(pcb.pcb_path)
    sch_dev_attrs: dict[str, dict[str, Any]] = {}
    for sf in sch_files or []:
        d_map, _ = _collect_log_meta(sf)
        sch_dev_attrs.update(d_map)

    info_by_id: dict[str, AssemblyComponentInfo] = {}
    buckets: dict[str, dict[str, Any]] = {}

    for comp in sorted(pcb.components.values(), key=lambda c: c.designator or c.comp_id):
        des = (comp.designator or comp.comp_id).strip()
        du = str(comp.attrs.get("Device") or "")
        sc = schematic.components.get(comp.designator) if schematic else None
        sdu = sc.device_uuid if sc else ""

        merged_attrs: dict[str, Any] = {}
        merged_attrs.update(sch_dev_attrs.get(sdu, {}))
        merged_attrs.update(pcb_dev_attrs.get(du, {}))
        if sc and sc.attrs:
            for k, v in sc.attrs.items():
                if v not in (None, ""):
                    merged_attrs.setdefault(k, v)
        for k, v in comp.attrs.items():
            if v not in (None, ""):
                merged_attrs[k] = v

        fp_title = fp_titles.get(comp.footprint_uuid, "")
        sup_fp = str(merged_attrs.get("Supplier Footprint") or "")
        pkg = _clean_package(fp_title, sup_fp)
        val_label = _extract_value_label(merged_attrs, sc.value if sc else "", fp_title)
        lcsc = _extract_lcsc_code(merged_attrs) or "-"
        mpn = str(merged_attrs.get("Manufacturer Part") or merged_attrs.get("BOM_Manufacturer Part") or "").strip()

        side = "bottom" if comp.layer_id == 2 else "top"
        has_tht = any(p.is_through_hole for p in comp.pads)
        pad_nums_upper = {p.pad_num.strip().upper() for p in comp.pads}
        is_polarized = (
            len(comp.pads) >= 3
            or bool(_POLARIZED_DES_RE.match(des))
            or bool(pad_nums_upper & {"+", "-", "A", "K", "A1"})
        )

        # Exclude 0-pad graphics/QR codes and explicit Add into BOM=no parts from solder checklist
        bom_flag = str(merged_attrs.get("Add into BOM") or merged_attrs.get("BOM") or "yes").strip().lower()
        include_in_bom = len(comp.pads) > 0 and bom_flag not in ("no", "false", "0", "否") and not _NON_BOM_RE.match(des)

        group_key = f"{side}|{val_label}|{pkg}|{lcsc}" if include_in_bom else ""
        info = AssemblyComponentInfo(
            comp_id=comp.comp_id,
            designator=des,
            layer_id=comp.layer_id,
            side=side,
            x=comp.x,
            y=comp.y,
            angle=comp.angle,
            value_label=val_label,
            package=pkg,
            lcsc_part=lcsc,
            mpn=mpn,
            has_through_hole=has_tht,
            pad_count=len(comp.pads),
            is_polarized=is_polarized,
            group_key=group_key,
            attrs=merged_attrs,
        )
        info_by_id[comp.comp_id] = info

        if include_in_bom:
            b = buckets.get(group_key)
            if b is None:
                b = {
                    "group_key": group_key,
                    "side": side,
                    "value_label": val_label,
                    "package": pkg,
                    "lcsc_part": lcsc,
                    "mpn": mpn,
                    "designators": [],
                }
                buckets[group_key] = b
            b["designators"].append(des)

    groups = [
        AssemblyBomGroup(
            group_key=b["group_key"],
            side=b["side"],
            value_label=b["value_label"],
            package=b["package"],
            lcsc_part=b["lcsc_part"],
            mpn=b["mpn"],
            quantity=len(b["designators"]),
            designators=list(b["designators"]),
        )
        for b in sorted(
            buckets.values(),
            key=lambda x: (0 if x["side"] == "top" else 1, x["package"], x["value_label"], x["designators"][0]),
        )
    ]
    return info_by_id, groups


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


def generate_assembly_html(
    pcb: PcbModel,
    schematic: SchematicModel | None = None,
    *,
    sch_files: list[Path] | None = None,
    default_side: str = "top",
    project_name: str = "",
) -> str:
    """Generate a self-contained zero-CDN interactive assembly drawing & printable PDF HTML file."""
    info_by_id, groups = build_assembly_data(pcb, schematic, sch_files=sch_files)
    top_svg = render_assembly_svg(pcb, info_by_id, side="top", mirror=False, svg_id="svg-top")
    bot_svg = render_assembly_svg(pcb, info_by_id, side="bottom", mirror=True, svg_id="svg-bottom")

    top_cnt = sum(1 for c in info_by_id.values() if c.side == "top" and c.group_key)
    bot_cnt = sum(1 for c in info_by_id.values() if c.side == "bottom" and c.group_key)
    init_side = "bottom" if default_side == "bottom" and top_cnt == 0 else (
        default_side if default_side in ("top", "bottom", "both") else "top"
    )
    title_label = f"{project_name} · {pcb.title}" if project_name and project_name != pcb.title else pcb.title

    rows_html: list[str] = []
    for g in groups:
        gkey = _esc(g.group_key)
        side_badge = (
            '<span class="pill pill-bot">BOT (镜像)</span>'
            if g.side == "bottom"
            else '<span class="pill pill-top">TOP</span>'
        )
        des_chips = " ".join(
            f'<button type="button" class="des-chip" data-focus-des="{_esc(d)}" data-group="{gkey}">{_esc(d)}</button>'
            for d in g.designators
        )
        rows_html.append(
            f'<tr class="bom-row" data-group="{gkey}" data-side="{g.side}" '
            f'data-search="{_esc((g.value_label + " " + g.package + " " + g.lcsc_part + " " + " ".join(g.designators)).lower())}">'
            f'<td class="col-chk"><input type="checkbox" class="solder-chk" data-group="{gkey}" aria-label="标记已焊"/>'
            f'<span class="print-box">☐</span></td>'
            f'<td>{side_badge}</td>'
            f'<td class="col-val"><strong>{_esc(g.value_label)}</strong>'
            f'{f"<div class=sub>{_esc(g.mpn)}</div>" if g.mpn else ""}</td>'
            f'<td class="mono">{_esc(g.package)}</td>'
            f'<td class="mono">{_esc(g.lcsc_part)}</td>'
            f'<td class="col-qty">{g.quantity}</td>'
            f'<td class="col-des">{des_chips}</td>'
            f'</tr>'
        )

    rows_joined = "\n".join(rows_html) if rows_html else (
        '<tr><td colspan="7" style="text-align:center;color:#64748b;padding:20px;">未检出可装配 BOM 器件</td></tr>'
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>焊接装配位号图 - {_esc(title_label)}</title>
<style>
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    background: #f1f5f9;
    color: #0f172a;
  }}
  header.topbar {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 10px 18px;
    background: #ffffff;
    border-bottom: 1px solid #cbd5e1;
    position: sticky;
    top: 0;
    z-index: 20;
  }}
  .brand h1 {{ margin: 0; font-size: 16px; font-weight: 700; }}
  .brand .meta {{ font-size: 12px; color: #475569; margin-top: 2px; }}
  .controls {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }}
  .seg {{ display: inline-flex; background: #e2e8f0; border-radius: 8px; padding: 3px; gap: 2px; }}
  .seg button {{
    border: 0; background: transparent; padding: 5px 12px; border-radius: 6px;
    font-size: 12px; font-weight: 600; color: #334155; cursor: pointer;
  }}
  .seg button.active {{ background: #0f172a; color: #ffffff; }}
  .btn {{
    border: 1px solid #cbd5e1; background: #ffffff; color: #0f172a;
    padding: 6px 12px; border-radius: 7px; font-size: 12px; font-weight: 600; cursor: pointer;
  }}
  .btn:hover {{ background: #f8fafc; }}
  .btn-primary {{ background: #2563eb; border-color: #2563eb; color: #ffffff; }}
  .btn-primary:hover {{ background: #1d4ed8; }}
  main.workspace {{
    display: grid;
    grid-template-columns: minmax(0, 1.35fr) minmax(380px, 0.95fr);
    gap: 14px;
    padding: 14px;
    height: calc(100vh - 60px);
  }}
  .stage-card, .bom-card {{
    background: #ffffff;
    border: 1px solid #cbd5e1;
    border-radius: 10px;
    display: flex;
    flex-direction: column;
    overflow: hidden;
  }}
  .stage-bar {{
    display: flex; align-items: center; justify-content: space-between;
    padding: 8px 12px; border-bottom: 1px solid #e2e8f0; background: #f8fafc; font-size: 12px;
  }}
  .stage-viewport {{
    position: relative;
    flex: 1;
    overflow: hidden;
    background: #ffffff;
    cursor: grab;
    user-select: none;
  }}
  .stage-viewport:active {{ cursor: grabbing; }}
  .svg-grid {{
    width: 100%; height: 100%;
    transform-origin: 0 0;
    display: flex; gap: 16px; align-items: center; justify-content: center;
    padding: 10px;
  }}
  .svg-pane {{ flex: 1; height: 100%; min-width: 0; display: flex; flex-direction: column; }}
  .svg-pane.hidden {{ display: none; }}
  .inspector-chip {{
    position: absolute; left: 12px; bottom: 12px; z-index: 10;
    background: rgba(15, 23, 42, 0.92); color: #f8fafc;
    padding: 7px 12px; border-radius: 8px; font-size: 12px; display: none;
    box-shadow: 0 4px 12px rgba(0,0,0,0.18);
  }}
  .bom-toolbar {{
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 8px; padding: 10px 12px; border-bottom: 1px solid #e2e8f0; background: #f8fafc;
  }}
  .bom-toolbar input {{
    flex: 1; min-width: 150px; padding: 6px 10px; border: 1px solid #cbd5e1; border-radius: 6px; font-size: 12px;
  }}
  .bom-scroll {{ flex: 1; overflow: auto; }}
  table.bom {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
  table.bom thead th {{
    position: sticky; top: 0; background: #f1f5f9; text-align: left;
    padding: 7px 8px; border-bottom: 1px solid #cbd5e1; font-weight: 700; z-index: 5;
  }}
  table.bom td {{ padding: 6px 8px; border-bottom: 1px solid #e2e8f0; vertical-align: top; }}
  tr.bom-row {{ cursor: pointer; transition: background 0.12s; }}
  tr.bom-row:hover {{ background: #f8fafc; }}
  tr.bom-row.is-active {{ background: #fef9c3 !important; outline: 2px solid #eab308; outline-offset: -2px; }}
  tr.bom-row.is-done {{ opacity: 0.48; background: #f0fdf4; }}
  tr.bom-row.is-done .col-val strong {{ text-decoration: line-through; }}
  .mono {{ font-family: ui-monospace, Consolas, monospace; }}
  .sub {{ font-size: 11px; color: #64748b; margin-top: 1px; }}
  .pill {{ display: inline-block; padding: 2px 6px; border-radius: 4px; font-size: 10px; font-weight: 700; }}
  .pill-top {{ background: #fee2e2; color: #b91c1c; }}
  .pill-bot {{ background: #dbeafe; color: #1d4ed8; }}
  .des-chip {{
    display: inline-block; margin: 1px 2px 1px 0; padding: 1px 5px;
    border: 1px solid #cbd5e1; border-radius: 4px; background: #ffffff;
    font-family: ui-monospace, Consolas, monospace; font-size: 11px; cursor: pointer;
  }}
  .des-chip:hover {{ border-color: #2563eb; color: #1d4ed8; }}
  /* Interactive SVG highlighting */
  .asm-comp {{ cursor: pointer; transition: opacity 0.15s; }}
  .asm-comp.is-dimmed {{ opacity: 0.20 !important; }}
  .asm-comp.is-done .asm-body {{ fill: #bbf7d0 !important; stroke: #16a34a !important; }}
  .asm-comp.is-active .asm-body {{
    fill: #fef08a !important; fill-opacity: 0.85 !important;
    stroke: #ea580c !important; stroke-width: 7.5 !important;
  }}
  .asm-comp.is-active .asm-pad {{ fill: #f59e0b !important; stroke: #b45309 !important; }}
  .asm-comp.is-active .asm-des {{ fill: #b91c1c !important; }}
  .print-box {{ display: none; font-size: 14px; }}
  @media (max-width: 1024px) {{
    main.workspace {{ grid-template-columns: 1fr; height: auto; }}
    .stage-card {{ min-height: 440px; }}
  }}
  @media print {{
    @page {{ size: A4 landscape; margin: 10mm; }}
    body {{ background: #ffffff !important; color: #000000 !important; -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
    header.topbar .controls {{ display: none !important; }}
    header.topbar {{ position: static; border-bottom: 2px solid #000000; padding: 4px 0 8px; margin-bottom: 8px; }}
    main.workspace {{ display: block; height: auto; padding: 0; }}
    .stage-card {{ border: 1px solid #475569; margin-bottom: 12px; page-break-inside: avoid; }}
    .stage-bar, .bom-toolbar, .inspector-chip, .solder-chk {{ display: none !important; }}
    .print-box {{ display: inline !important; }}
    .stage-viewport {{ height: auto !important; overflow: visible !important; }}
    .svg-grid {{ transform: none !important; padding: 4px; flex-wrap: nowrap; }}
    .svg-pane {{ height: 420px; }}
    .bom-card {{ border: none; overflow: visible; }}
    .bom-scroll {{ overflow: visible; }}
    table.bom th {{ position: static; background: #e2e8f0 !important; }}
    .des-chip {{ border: none; padding: 0 3px 0 0; }}
  }}
</style>
</head>
<body>
<header class="topbar">
  <div class="brand">
    <h1>焊接装配位号图 · {_esc(title_label)}</h1>
    <div class="meta">共 {len(groups)} 组 BOM（顶面 {top_cnt} pcs · 底面 {bot_cnt} pcs）· 红点标记 1 脚极性 · 底面已自动水平镜像且位号正向可读</div>
  </div>
  <div class="controls">
    <div class="seg" id="side-switch">
      <button type="button" data-side="top" class="{'active' if init_side == 'top' else ''}">顶面 TOP</button>
      <button type="button" data-side="bottom" class="{'active' if init_side == 'bottom' else ''}">底面镜像 BOTTOM</button>
      <button type="button" data-side="both" class="{'active' if init_side == 'both' else ''}">双面并排 BOTH</button>
    </div>
    <button type="button" class="btn" id="btn-reset-view">复位缩放</button>
    <button type="button" class="btn" id="btn-clear-filter">清除高亮</button>
    <button type="button" class="btn btn-primary" onclick="window.print()">打印 / 另存高清 PDF</button>
  </div>
</header>

<main class="workspace">
  <section class="stage-card">
    <div class="stage-bar">
      <span>滚轮缩放 · 拖拽平移 · 点击图中器件或右侧 BOM 行双向高亮</span>
      <span id="zoom-readout" class="mono">100%</span>
    </div>
    <div class="stage-viewport" id="stage-viewport">
      <div class="svg-grid" id="svg-grid">
        <div class="svg-pane {'hidden' if init_side == 'bottom' else ''}" id="pane-top">{top_svg}</div>
        <div class="svg-pane {'hidden' if init_side == 'top' else ''}" id="pane-bottom">{bot_svg}</div>
      </div>
      <div class="inspector-chip" id="inspector-chip"></div>
    </div>
  </section>

  <section class="bom-card">
    <div class="bom-toolbar">
      <input type="search" id="bom-search" placeholder="搜索位号 (R12) / 阻容值 (100nF) / 封装 (0603)..."/>
      <span id="progress-badge" class="mono" style="font-size:12px;color:#0f172a;font-weight:700;">已焊 0 / {len(groups)} 组</span>
    </div>
    <div class="bom-scroll">
      <table class="bom">
        <thead>
          <tr>
            <th>已焊</th><th>面别</th><th>规格/值</th><th>封装</th><th>立创编号</th><th>数量</th><th>位号（点击定位高亮）</th>
          </tr>
        </thead>
        <tbody id="bom-tbody">
          {rows_joined}
        </tbody>
      </table>
    </div>
  </section>
</main>

<script>
(function() {{
  var activeGroup = "";
  var currentSide = {json.dumps(init_side)};
  var storageKey = "lp_asm_done_" + {json.dumps(pcb.title)};
  var doneMap = {{}};
  try {{ doneMap = JSON.parse(localStorage.getItem(storageKey) || "{{}}") || {{}}; }} catch (e) {{}}

  var paneTop = document.getElementById("pane-top");
  var paneBot = document.getElementById("pane-bottom");
  var grid = document.getElementById("svg-grid");
  var viewport = document.getElementById("stage-viewport");
  var chip = document.getElementById("inspector-chip");
  var zoomReadout = document.getElementById("zoom-readout");
  var searchInput = document.getElementById("bom-search");
  var progressBadge = document.getElementById("progress-badge");

  var scale = 1, tx = 0, ty = 0, dragging = false, sx = 0, sy = 0;
  function applyTransform() {{
    grid.style.transform = "translate(" + tx + "px, " + ty + "px) scale(" + scale + ")";
    zoomReadout.textContent = Math.round(scale * 100) + "%";
  }}
  viewport.addEventListener("wheel", function(ev) {{
    ev.preventDefault();
    var rect = viewport.getBoundingClientRect();
    var mx = ev.clientX - rect.left, my = ev.clientY - rect.top;
    var factor = ev.deltaY < 0 ? 1.15 : 0.87;
    var next = Math.max(0.4, Math.min(12, scale * factor));
    tx = mx - (mx - tx) * (next / scale);
    ty = my - (my - ty) * (next / scale);
    scale = next;
    applyTransform();
  }}, {{ passive: false }});
  viewport.addEventListener("mousedown", function(ev) {{
    if (ev.target.closest && ev.target.closest(".asm-comp")) return;
    dragging = true; sx = ev.clientX - tx; sy = ev.clientY - ty;
  }});
  window.addEventListener("mousemove", function(ev) {{
    if (!dragging) return;
    tx = ev.clientX - sx; ty = ev.clientY - sy; applyTransform();
  }});
  window.addEventListener("mouseup", function() {{ dragging = false; }});
  document.getElementById("btn-reset-view").addEventListener("click", function() {{
    scale = 1; tx = 0; ty = 0; applyTransform();
  }});

  function setSide(side) {{
    currentSide = side;
    paneTop.classList.toggle("hidden", side === "bottom");
    paneBot.classList.toggle("hidden", side === "top");
    document.querySelectorAll("#side-switch button").forEach(function(b) {{
      b.classList.toggle("active", b.getAttribute("data-side") === side);
    }});
    filterRows();
  }}
  document.querySelectorAll("#side-switch button").forEach(function(b) {{
    b.addEventListener("click", function() {{ setSide(b.getAttribute("data-side")); }});
  }});

  function syncDoneUI() {{
    var total = 0, done = 0;
    document.querySelectorAll("tr.bom-row").forEach(function(tr) {{
      total += 1;
      var gk = tr.getAttribute("data-group");
      var isDone = Boolean(doneMap[gk]);
      if (isDone) done += 1;
      tr.classList.toggle("is-done", isDone);
      var chk = tr.querySelector(".solder-chk");
      if (chk) chk.checked = isDone;
    }});
    document.querySelectorAll(".asm-comp").forEach(function(el) {{
      var gk = el.getAttribute("data-group");
      el.classList.toggle("is-done", Boolean(gk && doneMap[gk]));
    }});
    progressBadge.textContent = "已焊 " + done + " / " + total + " 组";
  }}

  function setActiveGroup(groupKey, scrollToRow) {{
    activeGroup = activeGroup === groupKey && !scrollToRow ? "" : groupKey;
    document.querySelectorAll("tr.bom-row").forEach(function(tr) {{
      var hit = Boolean(activeGroup && tr.getAttribute("data-group") === activeGroup);
      tr.classList.toggle("is-active", hit);
      if (hit && scrollToRow) tr.scrollIntoView({{ block: "nearest", behavior: "smooth" }});
    }});
    document.querySelectorAll(".asm-comp").forEach(function(el) {{
      var gk = el.getAttribute("data-group") || "";
      var hit = Boolean(activeGroup && gk === activeGroup);
      el.classList.toggle("is-active", hit);
      el.classList.toggle("is-dimmed", Boolean(activeGroup && gk !== activeGroup));
    }});
    if (!activeGroup) chip.style.display = "none";
  }}

  function filterRows() {{
    var q = (searchInput.value || "").trim().toLowerCase();
    document.querySelectorAll("tr.bom-row").forEach(function(tr) {{
      var side = tr.getAttribute("data-side");
      var hay = tr.getAttribute("data-search") || "";
      var sideOk = currentSide === "both" || side === currentSide;
      var qOk = !q || hay.indexOf(q) >= 0;
      tr.style.display = sideOk && qOk ? "" : "none";
    }});
  }}
  searchInput.addEventListener("input", filterRows);
  document.getElementById("btn-clear-filter").addEventListener("click", function() {{
    activeGroup = ""; setActiveGroup("", false); searchInput.value = ""; filterRows();
  }});

  document.querySelectorAll("tr.bom-row").forEach(function(tr) {{
    var gk = tr.getAttribute("data-group");
    var rowSide = tr.getAttribute("data-side");
    tr.addEventListener("click", function(ev) {{
      if (ev.target && ev.target.classList.contains("solder-chk")) return;
      if (currentSide !== "both" && rowSide && rowSide !== currentSide) setSide(rowSide);
      setActiveGroup(gk, false);
    }});
    var chk = tr.querySelector(".solder-chk");
    if (chk) {{
      chk.addEventListener("change", function() {{
        doneMap[gk] = chk.checked;
        try {{ localStorage.setItem(storageKey, JSON.stringify(doneMap)); }} catch (e) {{}}
        syncDoneUI();
      }});
    }}
  }});

  document.querySelectorAll(".asm-comp").forEach(function(el) {{
    el.addEventListener("click", function(ev) {{
      ev.stopPropagation();
      var gk = el.getAttribute("data-group") || "";
      var des = el.getAttribute("data-designator") || "";
      var val = el.getAttribute("data-value") || "";
      var pkg = el.getAttribute("data-package") || "";
      var lcsc = el.getAttribute("data-lcsc") || "-";
      chip.textContent = des + " · " + val + " · " + pkg + " · " + lcsc;
      chip.style.display = "block";
      if (gk) setActiveGroup(gk, true);
    }});
  }});

  syncDoneUI();
  filterRows();
}})();
</script>
</body>
</html>
"""


def _select_pcb_from_target(
    target: str | Path,
    *,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
) -> tuple[str, PcbModel, SchematicModel | None, list[Path], Path]:
    path = Path(target)
    if path.is_file() and (path.name.lower().endswith(".epcb2") or path.name.lower().endswith(".epcb2.bak")):
        pcb = load_pcb_file(path)
        return path.stem, pcb, None, [], path.parent

    proj = load_eprj3_project(path)
    if not proj.pcbs:
        raise FileNotFoundError(f"工程 {target} 中未找到 PCB 文件")

    sel_idx = 0
    if pcb_index is not None:
        if pcb_index < 0 or pcb_index >= len(proj.pcbs):
            raise ValueError(f"pcb_index 超出范围：{pcb_index}")
        sel_idx = pcb_index
    elif pcb_title and pcb_title.strip():
        needle = pcb_title.strip().lower()
        found = next(
            (i for i, p in enumerate(proj.pcbs) if needle in {p.title.strip().lower(), p.pcb_path.stem.lower()}),
            None,
        )
        if found is None:
            raise ValueError(f"未找到匹配的 PCB 板卡：{pcb_title}")
        sel_idx = found

    return proj.name, proj.pcbs[sel_idx], proj.schematic, proj.sch_files, proj.root_dir


def generate_assembly_drawing(
    target: str | Path,
    *,
    out: str | Path | None = None,
    side: str = "both",
    format: str | None = None,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
) -> dict[str, Any]:
    """Export interactive SVG/HTML soldering assembly drawing for `.eprj3` or `.epcb2`."""
    proj_name, pcb, schematic, sch_files, default_dir = _select_pcb_from_target(
        target, pcb_index=pcb_index, pcb_title=pcb_title
    )
    info_by_id, groups = build_assembly_data(pcb, schematic, sch_files=sch_files)

    fmt = (format or "").strip().lower()
    if not fmt and out is not None and str(out).lower().endswith(".svg"):
        fmt = "svg"
    if fmt not in ("svg", "html"):
        fmt = "html"

    side_norm = (side or "both").strip().lower()
    if side_norm not in ("top", "bottom", "both"):
        raise ValueError(f"不支持的 side 参数：{side}（支持 top / bottom / both）")

    safe_stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", pcb.title or "board")
    if out is None:
        suffix = f"_{side_norm}" if fmt == "svg" and side_norm != "both" else ""
        out_path = default_dir / f"{safe_stem}_assembly{suffix}.{fmt}"
    else:
        out_path = Path(out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if fmt == "svg":
        svg_side = "bottom" if side_norm == "bottom" else "top"
        content = render_assembly_svg(pcb, info_by_id, side=svg_side, mirror=(svg_side == "bottom"))
    else:
        content = generate_assembly_html(
            pcb,
            schematic,
            sch_files=sch_files,
            default_side=side_norm,
            project_name=proj_name,
        )

    out_path.write_text(content, encoding="utf-8", newline="\n")

    top_cnt = sum(1 for c in info_by_id.values() if c.side == "top" and c.group_key)
    bot_cnt = sum(1 for c in info_by_id.values() if c.side == "bottom" and c.group_key)
    return {
        "ok": True,
        "project": proj_name,
        "pcb_title": pcb.title,
        "format": fmt,
        "side": side_norm,
        "output_path": str(out_path.resolve()),
        "bytes": len(content.encode("utf-8")),
        "group_count": len(groups),
        "top_components": top_cnt,
        "bottom_components": bot_cnt,
        "groups": [g.to_dict() for g in groups],
    }
