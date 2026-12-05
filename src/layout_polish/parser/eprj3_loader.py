"""Native parser for JLCEDA Pro `.eprj3` directory projects (V3 log documents).

Resolves eventual-consistency `ticket` logs into clean in-memory PCB and Schematic
models with world-space pad coordinates (in mil).
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from layout_polish.parser.esch2_loader import SchematicModel


@dataclass
class PadWorld:
    component_id: str
    designator: str
    pad_id: str
    pad_num: str
    net_name: str
    layer_id: int
    x: float
    y: float
    width: float
    height: float
    is_through_hole: bool = False
    angle: float = 0.0


def estimate_text_size(text: str, font_size: float) -> tuple[float, float]:
    """Estimate rendered `(width, height)` in mil for EasyEDA PCB silkscreen text."""
    if not text:
        return (font_size * 0.7, font_size * 1.05)
    width_units = sum(1.05 if ord(ch) > 127 else 0.62 for ch in text)
    return (max(font_size * width_units, font_size * 0.7), font_size * 1.05)


def _local_text_extents(
    text_w: float,
    text_h: float,
    origin: str = "LEFT_BOTTOM",
    mirror: bool = False,
) -> tuple[float, float, float, float]:
    """Return unrotated local `(lx1, ly1, lx2, ly2)` of text relative to anchor `(0, 0)`."""
    org = (origin or "LEFT_BOTTOM").upper()
    if org.startswith("CENTER_"):
        lx1, lx2 = -text_w * 0.5, text_w * 0.5
    elif org.startswith("RIGHT_"):
        lx1, lx2 = -text_w, 0.0
    else:
        lx1, lx2 = 0.0, text_w

    if org.endswith("_MIDDLE"):
        ly1, ly2 = -text_h * 0.5, text_h * 0.5
    elif org.endswith("_TOP"):
        ly1, ly2 = -text_h, 0.0
    else:
        ly1, ly2 = 0.0, text_h

    if mirror:
        lx1, lx2 = -lx2, -lx1
    return (lx1, ly1, lx2, ly2)


def silkscreen_bbox_for_pose(
    text: str,
    x: float,
    y: float,
    angle: float,
    font_size: float,
    origin: str = "LEFT_BOTTOM",
    mirror: bool = False,
    stroke_width: float = 0.0,
) -> tuple[float, float, float, float]:
    """Return axis-aligned world ink bounding box `(x1, y1, x2, y2)` in mil for silkscreen text.

    Expands glyph centerline extents by `stroke_width * 0.5` on all 4 sides so actual rendered
    silkscreen ink overhang is accurately accounted for near pads, vias, and board edges.
    """
    text_w, text_h = estimate_text_size(text, font_size)
    lx1, ly1, lx2, ly2 = _local_text_extents(text_w, text_h, origin=origin, mirror=mirror)
    pad = max(0.0, float(stroke_width)) * 0.5
    lx1 -= pad
    ly1 -= pad
    lx2 += pad
    ly2 += pad
    rad = math.radians(angle)
    ca, sa = math.cos(rad), math.sin(rad)
    # Snap cardinal angles to avoid tiny floating-point trig noise
    if abs(ca) < 1e-12:
        ca = 0.0
    if abs(sa) < 1e-12:
        sa = 0.0
    xs: list[float] = []
    ys: list[float] = []
    for lx, ly in ((lx1, ly1), (lx2, ly1), (lx2, ly2), (lx1, ly2)):
        xs.append(x + lx * ca - ly * sa)
        ys.append(y + lx * sa + ly * ca)
    return (min(xs), min(ys), max(xs), max(ys))


def anchor_for_bbox_center(
    cx: float,
    cy: float,
    text: str,
    angle: float,
    font_size: float,
    origin: str = "LEFT_BOTTOM",
    mirror: bool = False,
) -> tuple[float, float]:
    """Invert `silkscreen_bbox_for_pose`: return EasyEDA anchor `(x, y)` centering text at `(cx, cy)`."""
    text_w, text_h = estimate_text_size(text, font_size)
    lx1, ly1, lx2, ly2 = _local_text_extents(text_w, text_h, origin=origin, mirror=mirror)
    lcx, lcy = (lx1 + lx2) * 0.5, (ly1 + ly2) * 0.5
    rad = math.radians(angle)
    ca, sa = math.cos(rad), math.sin(rad)
    if abs(ca) < 1e-12:
        ca = 0.0
    if abs(sa) < 1e-12:
        sa = 0.0
    return (cx - (lcx * ca - lcy * sa), cy - (lcx * sa + lcy * ca))


@dataclass
class SilkscreenItem:
    attr_id: str
    component_id: str
    designator: str
    layer_id: int
    x: float
    y: float
    angle: float
    font_size: float
    stroke_width: float
    visible: bool
    origin: str = "LEFT_BOTTOM"
    locked: bool = False
    mirror: bool = False

    def approx_bbox(self) -> tuple[float, float, float, float]:
        """Return approximate axis-aligned ink bounding box (x1, y1, x2, y2) in mil."""
        return silkscreen_bbox_for_pose(
            self.designator,
            self.x,
            self.y,
            self.angle,
            self.font_size,
            origin=self.origin,
            mirror=self.mirror,
            stroke_width=self.stroke_width,
        )


@dataclass
class SilkscreenText:
    """Standalone PCB `STRING` primitive on a silkscreen layer (3=TopSilk, 4=BotSilk)."""

    string_id: str
    text: str
    layer_id: int
    x: float
    y: float
    angle: float
    font_size: float
    stroke_width: float
    origin: str = "LEFT_BOTTOM"
    mirror: bool = False
    locked: bool = False

    def approx_bbox(self) -> tuple[float, float, float, float]:
        return silkscreen_bbox_for_pose(
            self.text,
            self.x,
            self.y,
            self.angle,
            self.font_size,
            origin=self.origin,
            mirror=self.mirror,
            stroke_width=self.stroke_width,
        )


@dataclass
class TrackSegment:
    line_id: str
    net_name: str
    layer_id: int
    x1: float
    y1: float
    x2: float
    y2: float
    width: float
    locked: bool = False

    @property
    def length(self) -> float:
        return math.hypot(self.x2 - self.x1, self.y2 - self.y1)


@dataclass
class ViaItem:
    via_id: str
    net_name: str
    x: float
    y: float
    diameter: float
    hole_diameter: float


@dataclass
class CopperKeepout:
    region_id: str
    layer_id: int
    prohibit_types: list[str]
    path: Any
    name: str = ""


@dataclass
class CopperPour:
    pour_id: str
    net_name: str
    layer_id: int
    name: str
    path: Any
    filled_regions: list[tuple[list[tuple[float, float]], list[list[tuple[float, float]]]]] = field(default_factory=list)


@dataclass
class ComponentItem:
    comp_id: str
    designator: str
    footprint_uuid: str
    layer_id: int
    x: float
    y: float
    angle: float
    attrs: dict[str, Any] = field(default_factory=dict)
    pads: list[PadWorld] = field(default_factory=list)
    silkscreen: SilkscreenItem | None = None


@dataclass
class PcbModel:
    pcb_path: Path
    title: str
    components: dict[str, ComponentItem] = field(default_factory=dict)
    tracks: list[TrackSegment] = field(default_factory=list)
    vias: list[ViaItem] = field(default_factory=list)
    pours: list[CopperPour] = field(default_factory=list)
    nets: list[str] = field(default_factory=list)
    board_outline: list[Any] = field(default_factory=list)
    board_cutouts: list[Any] = field(default_factory=list)
    layers: dict[int, dict[str, Any]] = field(default_factory=dict)
    silkscreen_texts: list[SilkscreenText] = field(default_factory=list)
    keepout_regions: list[CopperKeepout] = field(default_factory=list)
    active_copper_layers: list[int] = field(default_factory=list)


@dataclass
class Eprj3Project:
    root_dir: Path
    manifest_path: Path
    name: str
    manifest: dict[str, Any]
    pcb_files: list[Path] = field(default_factory=list)
    sch_files: list[Path] = field(default_factory=list)
    pcbs: list[PcbModel] = field(default_factory=list)
    schematics: list[SchematicModel] = field(default_factory=list)
    schematic: SchematicModel | None = None


def parse_log_documents(file_path: Path) -> list[tuple[str, str, list[tuple[str, str, dict[str, Any]]]]]:
    """Parse multi-DOCHEAD V3 log text file resolving final state per (type, id)."""
    raw = file_path.read_text(encoding="utf-8", errors="replace")
    docs_raw: list[tuple[str, str, list[tuple[str, str, int, Any]]]] = []
    cur_type = ""
    cur_uuid = ""
    cur_recs: list[tuple[str, str, int, Any]] = []

    for line in raw.splitlines():
        if not line.strip() or "||" not in line:
            continue
        outer_s, inner_s = line.split("||", 1)
        outer = json.loads(outer_s)
        rec_type = str(outer.get("type", ""))
        rec_id = str(outer.get("id", ""))
        ticket = int(outer.get("ticket", 0) or 0)
        inner_clean = inner_s[:-1] if inner_s.endswith("|") else inner_s
        inner = None if (not inner_clean or inner_clean == '""') else json.loads(inner_clean)

        if rec_type == "DOCHEAD":
            if cur_type:
                docs_raw.append((cur_type, cur_uuid, cur_recs))
            cur_type = str((inner or {}).get("docType", ""))
            cur_uuid = str((inner or {}).get("uuid", ""))
            cur_recs = []
        else:
            cur_recs.append((rec_type, rec_id, ticket, inner))

    if cur_type:
        docs_raw.append((cur_type, cur_uuid, cur_recs))

    resolved_docs: list[tuple[str, str, list[tuple[str, str, dict[str, Any]]]]] = []
    for dtype, duuid, recs in docs_raw:
        latest: dict[tuple[str, str], tuple[int, Any]] = {}
        order: list[tuple[str, str]] = []
        for rec_type, rec_id, ticket, inner in recs:
            key = (rec_type, rec_id)
            if key not in latest:
                order.append(key)
            prev = latest.get(key)
            if prev is None or ticket >= prev[0]:
                latest[key] = (ticket, inner)
        active = [
            (k[0], k[1], latest[k][1])
            for k in order
            if latest[k][1] is not None and isinstance(latest[k][1], dict)
        ]
        resolved_docs.append((dtype, duuid, active))
    return resolved_docs


def _rotate_local_to_world(cx: float, cy: float, angle_deg: float, lx: float, ly: float, bottom_layer: bool) -> tuple[float, float]:
    # Bottom-layer footprints are mirrored around local X axis in EasyEDA Pro
    if bottom_layer:
        lx = -lx
    rad = math.radians(angle_deg)
    ca, sa = math.cos(rad), math.sin(rad)
    wx = cx + lx * ca - ly * sa
    wy = cy + lx * sa + ly * ca
    return wx, wy


def load_pcb_file(epcb2_path: Path) -> PcbModel:
    docs = parse_log_documents(epcb2_path)
    footprints: dict[str, dict[str, dict[str, Any]]] = {}
    device_footprints: dict[str, str] = {}
    pcb_records: list[tuple[str, str, dict[str, Any]]] = []

    for dtype, duuid, records in docs:
        if dtype == "FOOTPRINT":
            fp_pads: dict[str, dict[str, Any]] = {}
            for rec_type, rec_id, data in records:
                if rec_type == "PAD":
                    fp_pads[rec_id] = data
            footprints[duuid] = fp_pads
        elif dtype == "DEVICE":
            for rec_type, _rec_id, data in records:
                if rec_type == "META":
                    fp_ref = str((data.get("attributes") or {}).get("Footprint") or "")
                    if fp_ref:
                        device_footprints[duuid] = fp_ref
        elif dtype == "PCB":
            pcb_records = records

    model = PcbModel(pcb_path=epcb2_path, title=epcb2_path.stem)
    comp_attrs: dict[str, dict[str, dict[str, Any]]] = {}
    pad_nets: dict[tuple[str, str], str] = {}
    layer11_segments: list[list[tuple[float, float]]] = []
    board_record_outlines: list[Any] = []
    board_record_cutouts: list[Any] = []
    poured_by_id: dict[str, list[dict[str, Any]]] = {}

    for rec_type, rec_id, data in pcb_records:
        if rec_type == "META":
            model.title = str(data.get("title") or epcb2_path.stem)
        elif rec_type == "LAYER":
            lid = data.get("layerId")
            if isinstance(lid, int):
                model.layers[lid] = data
        elif rec_type == "NET":
            try:
                parsed_id = json.loads(rec_id)
                if isinstance(parsed_id, list) and len(parsed_id) >= 2 and parsed_id[1]:
                    model.nets.append(str(parsed_id[1]))
            except Exception:
                if rec_id:
                    model.nets.append(rec_id)
        elif rec_type == "COMPONENT":
            model.components[rec_id] = ComponentItem(
                comp_id=rec_id,
                designator="",
                footprint_uuid="",
                layer_id=int(data.get("layerId", 1)),
                x=float(data.get("x", 0.0) or 0.0),
                y=float(data.get("y", 0.0) or 0.0),
                angle=float(data.get("angle", 0.0) or 0.0),
                attrs=dict(data.get("attrs") or {}),
            )
        elif rec_type == "ATTR":
            parent_id = str(data.get("parentId", ""))
            key = str(data.get("key", ""))
            if parent_id and key:
                comp_attrs.setdefault(parent_id, {})[key] = {"_id": rec_id, **data}
        elif rec_type == "PAD_NET":
            try:
                parsed_id = json.loads(rec_id)
                # ["PAD_NET", compId, padNum, padElemId]
                if isinstance(parsed_id, list) and len(parsed_id) >= 4:
                    pad_nets[(str(parsed_id[1]), str(parsed_id[3]))] = str(data.get("padNet", ""))
            except Exception:
                pass
        elif rec_type == "LINE":
            layer_id = int(data.get("layerId", 0) or 0)
            net_name = str(data.get("netName", "") or "")
            # Copper routing layers are typically 1 (Top), 2 (Bottom), 15..46 (Inner)
            if net_name or layer_id in (1, 2) or (15 <= layer_id <= 46):
                model.tracks.append(
                    TrackSegment(
                        line_id=rec_id,
                        net_name=net_name,
                        layer_id=layer_id,
                        x1=float(data.get("startX", 0.0) or 0.0),
                        y1=float(data.get("startY", 0.0) or 0.0),
                        x2=float(data.get("endX", 0.0) or 0.0),
                        y2=float(data.get("endY", 0.0) or 0.0),
                        width=float(data.get("width", 0.0) or 0.0),
                        locked=bool(data.get("locked", False)),
                    )
                )
            elif layer_id == 11:
                # BoardOutLine drawn with discrete LINE primitives
                layer11_segments.append(
                    [
                        (float(data.get("startX", 0.0) or 0.0), float(data.get("startY", 0.0) or 0.0)),
                        (float(data.get("endX", 0.0) or 0.0), float(data.get("endY", 0.0) or 0.0)),
                    ]
                )
        elif rec_type == "ARC":
            layer_id = int(data.get("layerId", 0) or 0)
            if layer_id == 11:
                from layout_polish.optimizers.geometry2d import sample_two_point_arc

                sx = float(data.get("startX", 0.0) or 0.0)
                sy = float(data.get("startY", 0.0) or 0.0)
                ex = float(data.get("endX", 0.0) or 0.0)
                ey = float(data.get("endY", 0.0) or 0.0)
                ang = float(data.get("angle", 0.0) or 0.0)
                pts = [(sx, sy)] + sample_two_point_arc(sx, sy, ex, ey, ang)
                layer11_segments.append(pts)
        elif rec_type == "VIA":
            model.vias.append(
                ViaItem(
                    via_id=rec_id,
                    net_name=str(data.get("netName", "") or ""),
                    x=float(data.get("centerX", 0.0) or 0.0),
                    y=float(data.get("centerY", 0.0) or 0.0),
                    diameter=float(data.get("viaDiameter", 24.0) or 24.0),
                    hole_diameter=float(data.get("holeDiameter", 12.0) or 12.0),
                )
            )
        elif rec_type == "POUR":
            model.pours.append(
                CopperPour(
                    pour_id=rec_id,
                    net_name=str(data.get("netName", "") or ""),
                    layer_id=int(data.get("layerId", 0) or 0),
                    name=str(data.get("name", "") or ""),
                    path=data.get("path"),
                )
            )
        elif rec_type == "POURED":
            try:
                parsed_id = json.loads(rec_id)
                if isinstance(parsed_id, list) and len(parsed_id) >= 2:
                    poured_by_id[str(parsed_id[1])] = list(data.get("pourFill") or [])
            except Exception:
                pass
        elif rec_type == "REGION":
            prohibits = [str(x) for x in (data.get("prohibitType") or []) if x]
            if data.get("regionType") == "PROHIBIT" or "COPPER" in prohibits:
                model.keepout_regions.append(
                    CopperKeepout(
                        region_id=rec_id,
                        layer_id=int(data.get("layerId", 0) or 0),
                        prohibit_types=prohibits,
                        path=data.get("path"),
                        name=str(data.get("name", "") or ""),
                    )
                )
        elif rec_type == "BOARD":
            bpath = data.get("path")
            if isinstance(bpath, list) and bpath:
                if isinstance(bpath[0], list):
                    board_record_outlines.append(bpath[0])
                    board_record_cutouts.extend(sub for sub in bpath[1:] if isinstance(sub, list) and sub)
                else:
                    board_record_outlines.append(bpath)
        elif rec_type == "POLY" and (data.get("polyType") == "BOARD_OUTLINE" or int(data.get("layerId", 0) or 0) == 11):
            ppath = data.get("path")
            if isinstance(ppath, list) and ppath:
                if ppath[0] in ("R", "CIRCLE"):
                    model.board_outline.append(ppath)
                else:
                    from layout_polish.optimizers.geometry2d import _extract_polygon_vertices

                    verts = _extract_polygon_vertices(ppath)
                    if len(verts) >= 3 and math.hypot(verts[0][0] - verts[-1][0], verts[0][1] - verts[-1][1]) <= 2.0:
                        model.board_outline.append(ppath)
                    elif len(verts) >= 2:
                        layer11_segments.append(verts)
                        if data.get("polyType") == "BOARD_OUTLINE" and len(verts) >= 3:
                            model.board_outline.append(ppath)
        elif rec_type == "STRING":
            layer_id = int(data.get("layerId", 0) or 0)
            text_val = str(data.get("text", "") or "")
            if layer_id in (3, 4) and text_val and data.get("x") is not None and data.get("y") is not None:
                model.silkscreen_texts.append(
                    SilkscreenText(
                        string_id=rec_id,
                        text=text_val,
                        layer_id=layer_id,
                        x=float(data["x"]),
                        y=float(data["y"]),
                        angle=float(data.get("angle", 0.0) or 0.0),
                        font_size=float(data.get("fontSize", 45.0) or 45.0),
                        stroke_width=float(data.get("strokeWidth", 6.0) or 6.0),
                        origin=str(data.get("origin", "LEFT_BOTTOM") or "LEFT_BOTTOM"),
                        mirror=bool(data.get("mirror", False)),
                        locked=bool(data.get("locked", False)),
                    )
                )

    # Finalize board outlines: prefer explicit BOARD / POLY outlines, plus stitched layer-11 LINE/ARC loops
    if board_record_outlines:
        model.board_outline.extend(board_record_outlines)
    if board_record_cutouts:
        model.board_cutouts.extend(board_record_cutouts)
    if layer11_segments:
        from layout_polish.optimizers.geometry2d import stitch_segments_to_polygons

        for loop in stitch_segments_to_polygons(layer11_segments):
            model.board_outline.append(loop)

    # Hydrate components with designator, footprint, silkscreen and world pads
    for comp_id, comp in model.components.items():
        attrs = comp_attrs.get(comp_id, {})
        des_attr = attrs.get("Designator")
        fp_attr = attrs.get("Footprint")
        if des_attr:
            comp.designator = str(des_attr.get("value", "") or "")
            if des_attr.get("x") is not None and des_attr.get("y") is not None:
                comp.silkscreen = SilkscreenItem(
                    attr_id=str(des_attr["_id"]),
                    component_id=comp_id,
                    designator=comp.designator,
                    layer_id=int(des_attr.get("layerId", 3) or 3),
                    x=float(des_attr["x"]),
                    y=float(des_attr["y"]),
                    angle=float(des_attr.get("angle", 0.0) or 0.0),
                    font_size=float(des_attr.get("fontSize", 45.0) or 45.0),
                    stroke_width=float(des_attr.get("strokeWidth", 6.0) or 6.0),
                    visible=bool(des_attr.get("valueVisible", True)),
                    origin=str(des_attr.get("origin", "LEFT_BOTTOM") or "LEFT_BOTTOM"),
                    locked=bool(des_attr.get("locked", False)),
                    mirror=bool(des_attr.get("mirror", False)),
                )
        if fp_attr:
            comp.footprint_uuid = str(fp_attr.get("value", "") or "")
        for k, v in attrs.items():
            if k not in ("Designator", "Footprint"):
                comp.attrs[k] = v.get("value")
        if not comp.footprint_uuid:
            dev_uuid = str(comp.attrs.get("Device") or "")
            if dev_uuid and dev_uuid in device_footprints:
                comp.footprint_uuid = device_footprints[dev_uuid]

        fp_pads = footprints.get(comp.footprint_uuid, {})
        is_bottom = comp.layer_id == 2
        for pad_elem_id, pdata in fp_pads.items():
            lx = float(pdata.get("centerX", 0.0) or 0.0)
            ly = float(pdata.get("centerY", 0.0) or 0.0)
            wx, wy = _rotate_local_to_world(comp.x, comp.y, comp.angle, lx, ly, is_bottom)
            dp = pdata.get("defaultPad") or {}
            pw = float(dp.get("width", 20.0) or 20.0)
            ph = float(dp.get("height", pw) or pw)
            pad_layer = int(pdata.get("layerId", comp.layer_id) or comp.layer_id)
            if is_bottom and pad_layer == 1:
                pad_layer = 2
            elif is_bottom and pad_layer == 2:
                pad_layer = 1
            pad_local_angle = float(pdata.get("padAngle", 0.0) or 0.0)
            world_pad_angle = (comp.angle - pad_local_angle) % 360.0 if is_bottom else (comp.angle + pad_local_angle) % 360.0
            comp.pads.append(
                PadWorld(
                    component_id=comp_id,
                    designator=comp.designator,
                    pad_id=pad_elem_id,
                    pad_num=str(pdata.get("num", "")),
                    net_name=pad_nets.get((comp_id, pad_elem_id), ""),
                    layer_id=pad_layer,
                    x=wx,
                    y=wy,
                    width=pw,
                    height=ph,
                    is_through_hole=bool(pdata.get("hole") or pad_layer == 12),
                    angle=world_pad_angle,
                )
            )

    if poured_by_id:
        from layout_polish.optimizers.geometry2d import decode_poured_fill_regions

        for pour in model.pours:
            raw_fills = poured_by_id.get(pour.pour_id)
            if raw_fills:
                pour.filled_regions = decode_poured_fill_regions(raw_fills, scale=10.0)

    copper_set: set[int] = set()
    for lid, ldata in model.layers.items():
        if (lid in (1, 2) or 15 <= lid <= 46) and bool(ldata.get("use")):
            copper_set.add(lid)
    for tr in model.tracks:
        if tr.layer_id in (1, 2) or 15 <= tr.layer_id <= 46:
            copper_set.add(tr.layer_id)
    for pr in model.pours:
        if pr.layer_id in (1, 2) or 15 <= pr.layer_id <= 46:
            copper_set.add(pr.layer_id)
    if not copper_set and (model.components or model.vias):
        copper_set.update((1, 2))
    inner_layers = sorted(lid for lid in copper_set if 15 <= lid <= 46)
    ordered_copper: list[int] = []
    if 1 in copper_set:
        ordered_copper.append(1)
    ordered_copper.extend(inner_layers)
    if 2 in copper_set:
        ordered_copper.append(2)
    model.active_copper_layers = ordered_copper

    return model


def load_eprj3_project(project_path: str | Path) -> Eprj3Project:
    """Load an `.eprj3` directory (or path to `<name>.eprj3` manifest)."""
    p = Path(project_path)
    if p.is_file() and p.suffix == ".eprj3":
        manifest_path = p
        root_dir = p.parent
    elif p.is_dir():
        manifests = list(p.glob("*.eprj3"))
        if not manifests:
            raise FileNotFoundError(f"目录 {p} 中未找到 .eprj3 工程索引文件")
        manifest_path = manifests[0]
        root_dir = p
    else:
        raise FileNotFoundError(f"无效的 .eprj3 工程路径: {p}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    pcb_files = sorted(root_dir.glob("pcb/*.epcb2"))
    sch_files = sorted(root_dir.glob("sch/**/*.esch2"))
    pcbs = [load_pcb_file(pf) for pf in pcb_files]
    from layout_polish.parser.esch2_loader import load_schematic_file, merge_schematics

    proj_name = str(manifest.get("name") or manifest_path.stem)
    schematics = [load_schematic_file(sf) for sf in sch_files]
    merged_sch = merge_schematics(schematics, project_name=proj_name)
    return Eprj3Project(
        root_dir=root_dir,
        manifest_path=manifest_path,
        name=proj_name,
        manifest=manifest,
        pcb_files=pcb_files,
        sch_files=sch_files,
        pcbs=pcbs,
        schematics=schematics,
        schematic=merged_sch,
    )
