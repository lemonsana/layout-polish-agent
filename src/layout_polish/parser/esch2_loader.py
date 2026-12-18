"""Native parser for JLCEDA Pro `.esch2` schematic log documents.

Follows the official `easyeda-eprj3-format` and `TYAxisDirection` specifications:
- Resolves multi-`DOCHEAD` eventual-consistency logs via `parse_log_documents`.
- Unifies schematic-family coordinates (`SCH_PAGE`, `SYMBOL`) to Cartesian Y-up
  (unit: `10 mil` / `0.01 inch`) without flipping `rotation`, `isMirror`, or magnitudes.
- Merges multi-part components (e.g. `U4` split across `.1/.2/.3/.4`) by `Designator`.
- Resolves electrical connectivity across `WIRE`/`LINE` segments, T-junctions,
  wire `NET` labels, power/ground/netport symbols (`docType` 17/18/19), and
  `Short-Symbol` net ties (`docType` 22) into a unified `SchematicModel`.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from layout_polish.parser.eprj3_loader import parse_log_documents
from layout_polish.parser.degradation import DegradationReport

# EasyEDA Pro SYMBOL META.docType classifications verified against real `.esch2` exports:
# 2 = Regular component symbol, 17/19 = Net port / off-sheet port, 18 = Net flag (GND/Power),
# 20 = Drawing frame / title block, 21 = Non-electrical graphic, 22 = Short-Symbol (net tie).
_DOC_TYPE_COMPONENT = 2
_DOC_TYPE_NET_PORTS = (17, 18, 19)
_DOC_TYPE_SHORT_SYMBOL = 22

_GND_NET_RE = re.compile(r"^(?:[ADP]?GND\d*|GND_[A-Z0-9]+|PGND|AGND|DGND|SGND|VSS\d*|PE|EARTH|CHASSIS)$", re.I)
_PWR_NET_RE = re.compile(
    r"^(?:\+?\d+(?:[._V]\d+)?V\d*|V(?:CC|DD|BUS|IN|OUT|BAT|SYS|REF|REG|ANA|DIG|IO)[A-Z0-9_]*|3V3|5V0?|12V|24V|1V8|2V5|PWR[A-Z0-9_]*)$",
    re.I,
)


def _normalize_sch_y(value: Any, y_axis_direction: Any) -> float:
    """Normalize a schematic Y coordinate to Cartesian Y-up (`10 mil` units).

    Per official `TYAxisDirection` spec:
    - `"up"` means the coordinate in the local `.eprj3` file is already Y-up.
    - `"down"` or missing means screen-space Y-down; negate to convert to Y-up.
    """
    y = float(value or 0.0)
    return y if str(y_axis_direction or "").lower() == "up" else -y


def _transform_pin_to_world(
    cx: float,
    cy: float,
    rotation_deg: float,
    is_mirror: bool,
    lx: float,
    ly: float,
) -> tuple[float, float]:
    """Transform a symbol-local pin tip `(lx, ly)` into schematic sheet world `(wx, wy)`."""
    px = -lx if is_mirror else lx
    py = ly
    rad = math.radians(rotation_deg)
    ca = math.cos(rad)
    sa = math.sin(rad)
    if abs(ca) < 1e-12:
        ca = 0.0
    if abs(sa) < 1e-12:
        sa = 0.0
    return (cx + px * ca - py * sa, cy + px * sa + py * ca)


def _pt_key(x: float, y: float) -> tuple[str, float, float]:
    return ("PT", round(x * 2.0) / 2.0, round(y * 2.0) / 2.0)


def _point_on_segment(
    px: float,
    py: float,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    tol: float = 0.6,
) -> bool:
    if px < min(x1, x2) - tol or px > max(x1, x2) + tol:
        return False
    if py < min(y1, y2) - tol or py > max(y1, y2) + tol:
        return False
    dx = x2 - x1
    dy = y2 - y1
    seg_len = math.hypot(dx, dy)
    if seg_len < 1e-6:
        return math.hypot(px - x1, py - y1) <= tol
    dist = abs(dy * px - dx * py + x2 * y1 - y2 * x1) / seg_len
    return dist <= tol


def _is_ground_net_name(name: str) -> bool:
    return bool(name and _GND_NET_RE.match(name.strip()))


def _is_power_net_name(name: str) -> bool:
    return bool(name and (_PWR_NET_RE.match(name.strip()) or _is_ground_net_name(name)))


def _choose_canonical_net_name(names: set[str]) -> str:
    """Pick a deterministic canonical name when multiple labels touch one electrical node."""
    cleaned = [n.strip() for n in names if n and n.strip()]
    if not cleaned:
        return ""
    # Prefer ground/power rail names, then non-auto names, then lexicographically stable
    def _rank(n: str) -> tuple[int, int, str]:
        if _is_ground_net_name(n):
            return (0, len(n), n)
        if _is_power_net_name(n):
            return (1, len(n), n)
        if n.startswith("$") or n.startswith("N$"):
            return (3, len(n), n)
        return (2, len(n), n)

    return min(cleaned, key=_rank)


@dataclass
class SchPin:
    designator: str
    pin_id: str
    pin_number: str
    pin_name: str
    pin_type: str = "Undefined"
    net_name: str = ""
    x: float = 0.0
    y: float = 0.0
    no_connect: bool = False
    part_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "designator": self.designator,
            "pin_number": self.pin_number,
            "pin_name": self.pin_name,
            "pin_type": self.pin_type,
            "net_name": self.net_name,
            "no_connect": self.no_connect,
        }


@dataclass
class SchPinRef:
    designator: str
    pin_number: str
    pin_name: str
    device_name: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "designator": self.designator,
            "pin_number": self.pin_number,
            "pin_name": self.pin_name,
            "device_name": self.device_name,
        }


@dataclass
class SchComponent:
    designator: str
    comp_ids: list[str] = field(default_factory=list)
    part_ids: list[str] = field(default_factory=list)
    symbol_uuid: str = ""
    device_uuid: str = ""
    symbol_title: str = ""
    device_title: str = ""
    part_number: str = ""
    value: str = ""
    description: str = ""
    footprint_name: str = ""
    tags: list[str] = field(default_factory=list)
    block_title: str = ""
    x: float = 0.0
    y: float = 0.0
    attrs: dict[str, Any] = field(default_factory=dict)
    pins: dict[str, SchPin] = field(default_factory=dict)

    @property
    def display_model(self) -> str:
        """Best concise part model / device name for rules and LLM context."""
        for cand in (self.part_number, self.device_title, self.symbol_title, self.value):
            if cand and cand.strip():
                return cand.strip()
        return self.designator

    def to_dict(self) -> dict[str, Any]:
        return {
            "designator": self.designator,
            "model": self.display_model,
            "symbol_title": self.symbol_title,
            "device_title": self.device_title,
            "part_number": self.part_number,
            "value": self.value,
            "description": self.description,
            "footprint_name": self.footprint_name,
            "block_title": self.block_title,
            "pin_count": len(self.pins),
            "pins": [p.to_dict() for p in sorted(self.pins.values(), key=lambda x: (int(x.pin_number) if x.pin_number.isdigit() else 9999, x.pin_number))],
        }


@dataclass
class SchNet:
    name: str
    is_power: bool = False
    is_ground: bool = False
    is_unnamed: bool = False
    aliases: list[str] = field(default_factory=list)
    pins: list[SchPinRef] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "is_power": self.is_power,
            "is_ground": self.is_ground,
            "is_unnamed": self.is_unnamed,
            "aliases": self.aliases,
            "pins": [p.to_dict() for p in self.pins],
        }


@dataclass
class SchTextBlock:
    title: str
    x1: float
    y1: float
    x2: float
    y2: float


@dataclass
class SchematicModel:
    sch_path: Path
    title: str
    pages: list[str] = field(default_factory=list)
    components: dict[str, SchComponent] = field(default_factory=dict)
    nets: dict[str, SchNet] = field(default_factory=dict)
    pin_net_map: dict[tuple[str, str], str] = field(default_factory=dict)
    power_ports: list[dict[str, Any]] = field(default_factory=list)
    block_annotations: list[SchTextBlock] = field(default_factory=list)
    wire_count: int = 0
    degradation: DegradationReport = field(default_factory=DegradationReport)

    def get_pin_net(self, designator: str, pin_number: str) -> str:
        return self.pin_net_map.get((designator, str(pin_number)), "")

    def get_component(self, designator: str) -> SchComponent | None:
        return self.components.get(designator)

    def get_net_pins(self, net_name: str) -> list[SchPinRef]:
        net = self.nets.get(net_name)
        return list(net.pins) if net is not None else []

    def peer_pins_for_net(self, net_name: str, *, exclude_designator: str | None = None) -> list[tuple[SchComponent | None, SchPinRef]]:
        """Return `(component, pin_ref)` pairs connected to `net_name`."""
        out: list[tuple[SchComponent | None, SchPinRef]] = []
        for pref in self.get_net_pins(net_name):
            if exclude_designator and pref.designator == exclude_designator:
                continue
            out.append((self.components.get(pref.designator), pref))
        return out

    def stats(self) -> dict[str, Any]:
        named_nets = sum(1 for n in self.nets.values() if not n.is_unnamed)
        return {
            "title": self.title,
            "pages": len(self.pages) or 1,
            "components": len(self.components),
            "pins": len(self.pin_net_map),
            "nets": len(self.nets),
            "named_nets": named_nets,
            "power_ports": len(self.power_ports),
            "wires": self.wire_count,
            "blocks": [b.title for b in self.block_annotations],
        }


class _UnionFind:
    def __init__(self) -> None:
        self._parent: dict[Any, Any] = {}

    def find(self, x: Any) -> Any:
        while self._parent.get(x, x) != x:
            self._parent[x] = self._parent.get(self._parent[x], self._parent[x])
            x = self._parent[x]
        return x

    def union(self, a: Any, b: Any) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self._parent[ra] = rb


def _associate_blocks(
    rects: list[tuple[float, float, float, float]],
    texts: list[tuple[float, float, str]],
) -> list[SchTextBlock]:
    """Match schematic section `RECT` boxes with their nearest `TEXT` title labels."""
    blocks: list[SchTextBlock] = []
    for x1, y1, x2, y2 in rects:
        rx1, rx2 = min(x1, x2), max(x1, x2)
        ry1, ry2 = min(y1, y2), max(y1, y2)
        if (rx2 - rx1) < 30.0 or (ry2 - ry1) < 30.0:
            continue
        best_title = ""
        best_dist = 80.0
        for tx, ty, val in texts:
            clean = val.strip()
            if not clean:
                continue
            dx = max(rx1 - tx, 0.0, tx - rx2)
            dy = max(ry1 - ty, 0.0, ty - ry2)
            d = math.hypot(dx, dy)
            if d < best_dist:
                best_dist = d
                best_title = clean
        if best_title:
            blocks.append(SchTextBlock(title=best_title, x1=rx1, y1=ry1, x2=rx2, y2=ry2))
    return blocks


def _find_block_title(x: float, y: float, blocks: list[SchTextBlock]) -> str:
    best = ""
    best_area = float("inf")
    for b in blocks:
        if b.x1 - 5.0 <= x <= b.x2 + 5.0 and b.y1 - 5.0 <= y <= b.y2 + 5.0:
            area = (b.x2 - b.x1) * (b.y2 - b.y1)
            if area < best_area:
                best_area = area
                best = b.title
    return best


def load_schematic_file(esch2_path: str | Path) -> SchematicModel:
    """Parse a single `.esch2` schematic sheet into a unified `SchematicModel`."""
    path = Path(esch2_path)
    parse_loss = DegradationReport()
    docs = parse_log_documents(path, report=parse_loss)

    symbol_meta: dict[str, dict[str, Any]] = {}
    symbol_pins: dict[str, tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]] = {}
    device_meta: dict[str, dict[str, Any]] = {}
    sch_pages: list[tuple[str, list[tuple[str, str, dict[str, Any]]]]] = []

    for dtype, duuid, records in docs:
        if dtype == "SYMBOL":
            pins: dict[str, dict[str, Any]] = {}
            pin_attrs: dict[str, dict[str, Any]] = defaultdict(dict)
            for rec_type, rec_id, data in records:
                if rec_type == "META":
                    symbol_meta[duuid] = data
                elif rec_type == "PIN":
                    pins[rec_id] = data
                elif rec_type == "ATTR":
                    pid = str(data.get("parentId") or "")
                    key = str(data.get("key") or "")
                    if pid and key:
                        pin_attrs[pid][key] = data.get("value")
            symbol_pins[duuid] = (pins, dict(pin_attrs))
        elif dtype == "DEVICE":
            for rec_type, _rec_id, data in records:
                if rec_type == "META":
                    device_meta[duuid] = data
        elif dtype in ("SCH_PAGE", "SCH"):
            sch_pages.append((duuid, records))

    model = SchematicModel(sch_path=path, title=path.stem)
    model.degradation.extend(parse_loss)
    if not sch_pages:
        return model

    # Use all SCH_PAGE blocks present in the file (normally 1 per `.esch2`)
    uf = _UnionFind()
    named_net_nodes: set[tuple[str, str]] = set()
    power_net_names: set[str] = set()
    all_pin_instances: list[tuple[SchPin, tuple[str, float, float]]] = []
    no_connect_pts: set[tuple[str, float, float]] = set()

    for page_idx, (_page_uuid, sch_records) in enumerate(sch_pages):
        page_title = path.stem
        comps: dict[str, dict[str, Any]] = {}
        wires: dict[str, dict[str, Any]] = {}
        lines: list[tuple[str, dict[str, Any]]] = []
        attrs_by_parent: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
        rects: list[tuple[float, float, float, float]] = []
        texts: list[tuple[float, float, str]] = []

        for rec_type, rec_id, data in sch_records:
            if rec_type == "META":
                page_title = str(data.get("title") or page_title)
            elif rec_type == "COMPONENT":
                comps[rec_id] = data
            elif rec_type == "WIRE":
                wires[rec_id] = data
            elif rec_type == "LINE":
                lines.append((rec_id, data))
            elif rec_type == "ATTR":
                pid = str(data.get("parentId") or "")
                key = str(data.get("key") or "")
                if key == "NO_CONNECT":
                    nx = float(data.get("x", 0.0) or 0.0)
                    ny = _normalize_sch_y(data.get("y", 0.0), data.get("yAxisDirection"))
                    no_connect_pts.add(_pt_key(nx, ny))
                elif pid and key:
                    attrs_by_parent[pid][key] = data
            elif rec_type == "RECT":
                ydir = data.get("yAxisDirection")
                if data.get("dotX1") is not None and data.get("dotX2") is not None:
                    rects.append(
                        (
                            float(data["dotX1"]),
                            _normalize_sch_y(data.get("dotY1", 0.0), ydir),
                            float(data["dotX2"]),
                            _normalize_sch_y(data.get("dotY2", 0.0), ydir),
                        )
                    )
            elif rec_type == "TEXT":
                val = str(data.get("value") or "")
                if val.strip() and data.get("x") is not None:
                    texts.append(
                        (
                            float(data["x"]),
                            _normalize_sch_y(data.get("y", 0.0), data.get("yAxisDirection")),
                            val,
                        )
                    )

        model.pages.append(page_title)
        if page_idx == 0:
            model.title = page_title
        model.wire_count += len(wires)

        page_blocks = _associate_blocks(rects, texts)
        model.block_annotations.extend(page_blocks)

        # 1. Wire segments & explicit wire NET attributes
        wire_segments: list[tuple[float, float, float, float, Any]] = []
        for _lid, ldata in lines:
            lg = str(ldata.get("lineGroup") or "")
            if not lg or lg not in wires:
                continue
            ydir = ldata.get("yAxisDirection")
            x1 = float(ldata.get("startX", 0.0) or 0.0)
            y1 = _normalize_sch_y(ldata.get("startY", 0.0), ydir)
            x2 = float(ldata.get("endX", 0.0) or 0.0)
            y2 = _normalize_sch_y(ldata.get("endY", 0.0), ydir)
            p1 = (f"P{page_idx}", *_pt_key(x1, y1))
            p2 = (f"P{page_idx}", *_pt_key(x2, y2))
            wnode = ("WIRE", page_idx, lg)
            uf.union(p1, p2)
            uf.union(wnode, p1)
            wire_segments.append((x1, y1, x2, y2, p1))

            net_attr = attrs_by_parent.get(lg, {}).get("NET")
            if net_attr:
                net_val = str(net_attr.get("value") or "").strip()
                if net_val:
                    nnode = ("NET", net_val)
                    named_net_nodes.add(nnode)
                    uf.union(wnode, nnode)

        # 2. Place components, power/ground ports, and net-tie short symbols
        page_pin_points: list[tuple[float, float, Any]] = []
        for cid, cdata in comps.items():
            raw_attrs = attrs_by_parent.get(cid, {})
            ad = {k: v.get("value") for k, v in raw_attrs.items()}
            su = str(ad.get("Symbol") or "")
            du = str(ad.get("Device") or "")
            if su not in symbol_pins:
                continue

            smeta = symbol_meta.get(su, {})
            dmeta = device_meta.get(du, {})
            dattrs = dict(dmeta.get("attributes") or {})
            doc_type = smeta.get("docType")

            cx = float(cdata.get("x", 0.0) or 0.0)
            cy = _normalize_sch_y(cdata.get("y", 0.0), cdata.get("yAxisDirection"))
            rot = float(cdata.get("rotation", 0.0) or 0.0)
            is_mirror = bool(cdata.get("isMirror", False))
            part_id = str(cdata.get("partId") or "")

            sym_pin_defs, sym_pin_attrs = symbol_pins[su]
            matched_pins = [
                (pid, pdata)
                for pid, pdata in sym_pin_defs.items()
                if (not part_id or not pdata.get("partId") or str(pdata.get("partId")) == part_id)
            ]
            if not matched_pins:
                matched_pins = list(sym_pin_defs.items())

            world_pins: list[tuple[str, float, float, Any, dict[str, Any]]] = []
            for pid, pdata in matched_pins:
                lx = float(pdata.get("x", 0.0) or 0.0)
                ly = _normalize_sch_y(pdata.get("y", 0.0), pdata.get("yAxisDirection"))
                wx, wy = _transform_pin_to_world(cx, cy, rot, is_mirror, lx, ly)
                pk = (f"P{page_idx}", *_pt_key(wx, wy))
                page_pin_points.append((wx, wy, pk))
                world_pins.append((pid, wx, wy, pk, sym_pin_attrs.get(pid, {})))

            # Power / Ground / NetPort symbols
            if doc_type in _DOC_TYPE_NET_PORTS:
                gnet = str(ad.get("Global Net Name") or ad.get("Name") or ad.get("Net") or "").strip()
                if gnet:
                    nnode = ("NET", gnet)
                    named_net_nodes.add(nnode)
                    power_net_names.add(gnet)
                    for _, _, _, pk, _ in world_pins:
                        uf.union(pk, nnode)
                    model.power_ports.append(
                        {
                            "net_name": gnet,
                            "symbol_title": str(smeta.get("title") or ""),
                            "x": round(cx, 2),
                            "y": round(cy, 2),
                        }
                    )
                continue

            # Short-Symbol (net tie connecting its 2+ pins)
            if doc_type == _DOC_TYPE_SHORT_SYMBOL:
                if len(world_pins) >= 2:
                    anchor_pk = world_pins[0][3]
                    for _, _, _, pk, _ in world_pins[1:]:
                        uf.union(anchor_pk, pk)
                continue

            # Regular electrical component
            des = str(ad.get("Designator") or "").strip()
            if doc_type != _DOC_TYPE_COMPONENT or not des:
                continue

            comp_obj = model.components.get(des)
            if comp_obj is None:
                part_no = str(
                    ad.get("Manufacturer Part")
                    or dattrs.get("Manufacturer Part")
                    or dmeta.get("title")
                    or ad.get("Name")
                    or ""
                ).strip()
                val_str = str(ad.get("Value") or dattrs.get("Value") or ad.get("Name") or "").strip()
                desc_str = str(dattrs.get("Description") or dmeta.get("description") or smeta.get("description") or "").strip()
                fp_name = str(
                    dattrs.get("Footprint Name")
                    or dattrs.get("Supplier Footprint")
                    or ad.get("Footprint Name")
                    or ""
                ).strip()
                tags = [str(t) for t in (dmeta.get("tags") or smeta.get("tags") or []) if t]
                comp_obj = SchComponent(
                    designator=des,
                    symbol_uuid=su,
                    device_uuid=du,
                    symbol_title=str(smeta.get("title") or ""),
                    device_title=str(dmeta.get("title") or ""),
                    part_number=part_no,
                    value=val_str,
                    description=desc_str,
                    footprint_name=fp_name,
                    tags=tags,
                    block_title=_find_block_title(cx, cy, page_blocks),
                    x=cx,
                    y=cy,
                    attrs={k: v for k, v in ad.items() if v is not None},
                )
                model.components[des] = comp_obj
            elif not comp_obj.block_title:
                comp_obj.block_title = _find_block_title(cx, cy, page_blocks)

            comp_obj.comp_ids.append(cid)
            if part_id and part_id not in comp_obj.part_ids:
                comp_obj.part_ids.append(part_id)

            for pid, wx, wy, pk, pa in world_pins:
                pnum = str(pa.get("Pin Number") or "").strip()
                pname = str(pa.get("Pin Name") or pnum).strip()
                ptype = str(pa.get("Pin Type") or "Undefined").strip()
                if not pnum:
                    continue
                spin = SchPin(
                    designator=des,
                    pin_id=pid,
                    pin_number=pnum,
                    pin_name=pname,
                    pin_type=ptype,
                    x=wx,
                    y=wy,
                    no_connect=(_pt_key(wx, wy) in no_connect_pts),
                    part_id=part_id,
                )
                comp_obj.pins[pnum] = spin
                all_pin_instances.append((spin, pk))

        # 3. Resolve wire T-junctions & pin-on-wire contacts via 2D spatial grid
        seg_endpoints: list[tuple[float, float, Any]] = []
        wire_grid: dict[tuple[int, int], list[tuple[float, float, float, float, Any]]] = defaultdict(list)
        cell_size = 20.0  # schematic units (10 mil); typical wire lengths are 5-100 units
        inv_cell = 1.0 / cell_size
        tol = 0.6
        for x1, y1, x2, y2, sp in wire_segments:
            seg_endpoints.append((x1, y1, (f"P{page_idx}", *_pt_key(x1, y1))))
            seg_endpoints.append((x2, y2, (f"P{page_idx}", *_pt_key(x2, y2))))
            entry = (x1, y1, x2, y2, sp)
            gx1 = math.floor((min(x1, x2) - tol) * inv_cell)
            gx2 = math.floor((max(x1, x2) + tol) * inv_cell)
            gy1 = math.floor((min(y1, y2) - tol) * inv_cell)
            gy2 = math.floor((max(y1, y2) + tol) * inv_cell)
            # Guard huge diagonal/bus wires from spamming thousands of cells
            if (gx2 - gx1 + 1) * (gy2 - gy1 + 1) > 64:
                wire_grid[(-10**9, -10**9)].append(entry)
            else:
                for gx in range(gx1, gx2 + 1):
                    for gy in range(gy1, gy2 + 1):
                        wire_grid[(gx, gy)].append(entry)

        long_wires = wire_grid.get((-10**9, -10**9), ())
        for px, py, pk in page_pin_points + seg_endpoints:
            bucket = wire_grid.get((math.floor(px * inv_cell), math.floor(py * inv_cell)), ())
            if bucket:
                for x1, y1, x2, y2, sp in bucket:
                    if _point_on_segment(px, py, x1, y1, x2, y2, tol):
                        uf.union(pk, sp)
            if long_wires:
                for x1, y1, x2, y2, sp in long_wires:
                    if _point_on_segment(px, py, x1, y1, x2, y2, tol):
                        uf.union(pk, sp)

    # 4. Build final net table & pin-to-net mapping
    root_names: dict[Any, set[str]] = defaultdict(set)
    for nnode in named_net_nodes:
        root_names[uf.find(nnode)].add(nnode[1])

    root_pins: dict[Any, list[SchPin]] = defaultdict(list)
    for spin, pk in all_pin_instances:
        root_pins[uf.find(pk)].append(spin)

    # Deterministic naming for unnamed electrical clusters
    unnamed_roots: list[tuple[tuple[str, str], Any]] = []
    root_final_name: dict[Any, str] = {}
    root_is_unnamed: dict[Any, bool] = {}

    for root, pins_list in root_pins.items():
        names = root_names.get(root, set())
        if names:
            root_final_name[root] = _choose_canonical_net_name(names)
            root_is_unnamed[root] = False
        elif len(pins_list) >= 2:
            first_key = min((p.designator, p.pin_number) for p in pins_list)
            unnamed_roots.append((first_key, root))

    unnamed_roots.sort(key=lambda item: item[0])
    for idx, (_first_key, root) in enumerate(unnamed_roots, start=1):
        root_final_name[root] = f"N${idx}"
        root_is_unnamed[root] = True

    for root, pins_list in root_pins.items():
        net_name = root_final_name.get(root, "")
        if not net_name:
            continue
        aliases = sorted(n for n in root_names.get(root, set()) if n != net_name)
        is_unnamed = root_is_unnamed.get(root, False)
        is_gnd = _is_ground_net_name(net_name)
        is_pwr = (net_name in power_net_names) or _is_power_net_name(net_name)
        sch_net = model.nets.get(net_name)
        if sch_net is None:
            sch_net = SchNet(
                name=net_name,
                is_power=is_pwr,
                is_ground=is_gnd,
                is_unnamed=is_unnamed,
                aliases=aliases,
            )
            model.nets[net_name] = sch_net
        seen_refs = {(r.designator, r.pin_number) for r in sch_net.pins}
        for spin in sorted(pins_list, key=lambda p: (p.designator, int(p.pin_number) if p.pin_number.isdigit() else 9999, p.pin_number)):
            spin.net_name = net_name
            model.pin_net_map[(spin.designator, spin.pin_number)] = net_name
            key = (spin.designator, spin.pin_number)
            if key not in seen_refs:
                seen_refs.add(key)
                comp = model.components.get(spin.designator)
                sch_net.pins.append(
                    SchPinRef(
                        designator=spin.designator,
                        pin_number=spin.pin_number,
                        pin_name=spin.pin_name,
                        device_name=comp.display_model if comp else "",
                    )
                )

    return model


def merge_schematics(models: list[SchematicModel], project_name: str = "Schematic") -> SchematicModel | None:
    """Merge multi-sheet `.esch2` models into a single project-wide `SchematicModel`."""
    if not models:
        return None
    if len(models) == 1:
        return models[0]

    merged = SchematicModel(sch_path=models[0].sch_path.parent, title=project_name)
    for m in models:
        merged.pages.extend(m.pages)
        merged.wire_count += m.wire_count
        merged.power_ports.extend(m.power_ports)
        merged.block_annotations.extend(m.block_annotations)
        for des, comp in m.components.items():
            existing = merged.components.get(des)
            if existing is None:
                merged.components[des] = SchComponent(
                    designator=comp.designator,
                    comp_ids=list(comp.comp_ids),
                    part_ids=list(comp.part_ids),
                    symbol_uuid=comp.symbol_uuid,
                    device_uuid=comp.device_uuid,
                    symbol_title=comp.symbol_title,
                    device_title=comp.device_title,
                    part_number=comp.part_number,
                    value=comp.value,
                    description=comp.description,
                    footprint_name=comp.footprint_name,
                    tags=list(comp.tags),
                    block_title=comp.block_title,
                    x=comp.x,
                    y=comp.y,
                    attrs=dict(comp.attrs),
                    pins=dict(comp.pins),
                )
            else:
                existing.comp_ids.extend(cid for cid in comp.comp_ids if cid not in existing.comp_ids)
                existing.part_ids.extend(pid for pid in comp.part_ids if pid not in existing.part_ids)
                if not existing.block_title and comp.block_title:
                    existing.block_title = comp.block_title
                existing.pins.update(comp.pins)

        for (des, pnum), net_name in m.pin_net_map.items():
            # Avoid anonymous net name collisions across different sheets
            final_name = f"{m.title}_{net_name}" if net_name.startswith("N$") else net_name
            merged.pin_net_map[(des, pnum)] = final_name
            if des in merged.components and pnum in merged.components[des].pins:
                merged.components[des].pins[pnum].net_name = final_name

        for net_name, net_obj in m.nets.items():
            final_name = f"{m.title}_{net_name}" if net_obj.is_unnamed else net_name
            target = merged.nets.get(final_name)
            if target is None:
                merged.nets[final_name] = SchNet(
                    name=final_name,
                    is_power=net_obj.is_power,
                    is_ground=net_obj.is_ground,
                    is_unnamed=net_obj.is_unnamed,
                    aliases=list(net_obj.aliases),
                    pins=list(net_obj.pins),
                )
            else:
                seen = {(r.designator, r.pin_number) for r in target.pins}
                for pref in net_obj.pins:
                    if (pref.designator, pref.pin_number) not in seen:
                        seen.add((pref.designator, pref.pin_number))
                        target.pins.append(pref)
    return merged
