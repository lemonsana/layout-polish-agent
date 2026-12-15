"""Read-only KiCad `.kicad_pcb` -> `PcbModel` adapter (limitations item 8).

This is the smallest useful step toward the RESEARCH.md P0 blocker (no
KiCad import path): a stdlib-only reader for the KiCad S-expression board
format, sufficient to extract layers, stackup, traces, vias, zones
(pours) and footprint pads into the project's existing `PcbModel`, so the
read-only role module (`checkers.layer_roles`) and cross-layer topology
module (`checkers.cross_layer`) can run on a KiCad board.

Scope -- what is converted:
- `general/thickness`, `layers`, `setup/stackup` (copper / dielectric /
  mask / silk / paste, thickness, material, epsilon_r, loss tangent);
- `segment` and track `arc` (start/mid/end, width, layer, net);
- `via` (position, size, drill, layer list, net, optional `(type ...)`);
- `zone` (net, single/multi-layer, priority, outline, filled rings);
- `footprint` / `pad` (reference, position, rotation, pad centres, nets);
- board outline from `gr_rect` / `gr_poly` / chained `gr_line` + `gr_arc`
  on `Edge.Cuts`.

Scope -- what is NOT converted (counted in `KicadParseReport`, never
silently dropped):
- `gr_circle` outlines, `dimension`, `gr_text` and any other top-level
  head (counted per head);
- footprint graphics (`fp_line`, `fp_rect`, `fp_text`, `fp_circle`,
  `fp_poly`, `fp_arc`), 3-D `model` blocks, schematic metadata;
- zone fill settings (`hatch`, `connect_pads`, `min_thickness`, thermal
  settings): the filled geometry is converted, the settings are not;
- custom-pad `primitives` shapes: the pad centre/size convert, the
  custom copper shape does not (4 pads on the ErdemA33 board).

Honest limits, recorded in the report rather than guessed:
- Net identity: KiCad >= 8 writes `(net "<name>")` references verbatim.
  KiCad <= 7 writes numeric references `(net <id>)` plus declarations
  `(net <id> "<name>")` (top level), `(net <id> "<name>")` on pads and
  `(net_name "<name>")` on zones; the adapter builds an id -> name map
  from those file-stated declarations and resolves every numeric
  reference (segment / via / zone / pad) through it. A numeric id with
  no declaration, or with conflicting names, is NEVER guessed: it keeps
  a clearly-marked synthetic identity (`__unresolved_net_<id>__`) and is
  counted in `report.net_resolution`, which `selective.collect_findings`
  surfaces as a PARSER D-class degradation notice (semantic checks
  limited) instead of silent false-clean output. Net id 0 is KiCad's
  declared unconnected net and resolves to `""`. `pcb.nets` remains the
  set of resolved net names seen on segments, vias, zones and pads.
- Silkscreen text (`gr_text` / `fp_text` / Reference properties) is NOT
  converted, so M1 does not apply to KiCad input: candidates are counted
  in `report.silkscreen` and surfaced as a PARSER D-class coverage
  notice; M1 = 0 on a KiCad board must never read as "no conflicts".
- KiCad coordinates are millimetres, Y-down in the file. The adapter
  scales mm -> mil and preserves file coordinates verbatim (no Y flip):
  every module fed from here (role identification, cross-layer topology)
  uses only distances, areas and containment, which are flip-invariant.
  Ground-truth coordinates in TEST-4L-STM32F405FC.md are file
  coordinates, so they compare directly.
- A KiCad `filled_polygon` ring already encodes its clearance holes as
  bridged detours in the single ring, so the ring's shoelace area IS the
  net filled area; it is stored as `(outer, holes=[])`, not split into
  outer + holes (there is no separate hole ring in the file to split).
- Via span is DECLARED by the file: a KiCad via's `(layers ...)` list
  states its start/end layers, so the adapter fills
  `ViaItem.declared_layers` (model copper ids, physical order) and the
  topology module records `span_basis="declared_layers"`. `via_type` is
  derived from the same list (full span -> `"NORMAL"`, otherwise
  `"BLIND"` / `"BURIED"`), overridden by an explicit `(type ...)` token
  when present.
- Pad world positions mirror local X for `B.Cu` footprints, then rotate
  by the footprint angle with KiCad's board-view convention (the
  transpose of the usual matrix in Y-down file coordinates); the
  rotation convention is validated empirically in
  `tests/test_kicad_erdem.py` by pad/track endpoint coincidence.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from layout_polish.parser import kicad_sexpr as sx
from layout_polish.parser.eprj3_loader import (
    ComponentItem,
    CopperPour,
    PadWorld,
    PcbModel,
    TrackArc,
    TrackSegment,
    ViaItem,
)
from layout_polish.parser.degradation import DegradationReport
from layout_polish.parser.stackup import Stackup, StackupLayer

MM_TO_MIL = 1.0 / 0.0254

# Copper layers, physical (top-to-bottom) order: first -> 1 (Top), last ->
# 2 (Bottom), inners -> 15, 16, ... -- the same ids the EDA loader uses
# (Lin Hai 4-layer boards are [1, 15, 16, 2]).
_INNER_COPPER_IDS = tuple(range(15, 47))

# Top-level heads that carry no copper and are ignored by design.
_METADATA_TOP_LEVEL = frozenset(
    {"version", "generator", "generator_version", "general", "paper", "layers", "setup", "embedded_fonts"}
)

# Child heads consumed as fields (not copper constructs) inside each type.
_SEGMENT_FIELDS = frozenset({"start", "end", "width", "layer", "net", "uuid"})
_ARC_FIELDS = frozenset({"start", "mid", "end", "width", "layer", "net", "uuid"})
_VIA_FIELDS = frozenset({"at", "size", "drill", "layers", "layers_locked", "net", "uuid", "type", "remove_unused_layers", "zone_layer"})
_ZONE_FIELDS = frozenset(
    {"net", "net_name", "layer", "layers", "uuid", "priority", "polygon",
     "filled_polygon", "hatch", "connect_pads", "min_thickness", "fill",
     "tstamp", "locked"}
)
_FOOTPRINT_FIELDS = frozenset(
    {"layer", "uuid", "at", "descr", "tags", "property", "path", "sheetname",
     "sheetfile", "units", "attr", "duplicate_pad_numbers_are_jumpers",
     "embedded_fonts", "model", "fp_line", "fp_rect", "fp_text", "fp_circle",
     "fp_poly", "fp_arc", "pad", "tstamp", "locked", "solder_mask_margin"}
)
_PAD_FIELDS = frozenset(
    {"at", "size", "layers", "net", "uuid", "drill", "remove_unused_layers",
     "pinfunction", "pintype", "roundrect_rratio", "solder_mask_margin",
     "options", "primitives", "property", "tstamp", "locked", "zone_layer",
     "thermal_bridge_angle", "thermal_gap", "chamfer", "die_length"}
)

# Nested heads inside a footprint that are graphics/metadata, not copper.
# Counted in the report, never converted.
_FOOTPRINT_NON_COPPER = frozenset(
    {"fp_line", "fp_rect", "fp_text", "fp_circle", "fp_poly", "fp_arc",
     "model", "descr", "tags", "path", "sheetname", "sheetfile", "units",
     "attr", "duplicate_pad_numbers_are_jumpers", "embedded_fonts"}
)


class KicadPcbError(ValueError):
    """The file is not a readable KiCad board, or has no usable copper."""


@dataclass
class KicadParseReport:
    """What the adapter converted, skipped and left unparsed (all counted)."""

    source_name: str
    kicad_version: int | None = None
    generator: str | None = None
    thickness_mm: float | None = None
    stackup_total_mm: float | None = None
    copper_layer_map: dict[str, int] = field(default_factory=dict)
    layer_order_source: str = "unknown"  # "stackup" | "layers-list"
    net_list_present: bool = False
    net_resolution: dict[str, Any] = field(default_factory=dict)
    silkscreen: dict[str, Any] = field(default_factory=dict)
    converted: dict[str, int] = field(default_factory=dict)
    skipped: dict[str, int] = field(default_factory=dict)
    unparsed_top_level: dict[str, int] = field(default_factory=dict)
    unconverted_nested: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def loss_report(self) -> dict[str, Any]:
        """Structured parse loss (P2-4): what was not converted, how
        much, which checkers it can affect, and whether it is critical
        (copper objects whose absence can change conclusions)."""
        critical_kinds = {
            "arc_track_not_converted", "arc_missing_geometry",
            "arc_unknown_layer", "arc_missing_net", "pad_missing_geometry",
            "segment_missing_geometry", "segment_unknown_layer",
            "segment_missing_net", "via_missing_geometry",
            "via_missing_layers", "via_unknown_layers", "via_missing_net",
            "zone_missing_net_or_layer", "zone_bad_outline",
            "zone_without_filled_polygon", "footprint_missing_at",
        }
        module_map = {
            "arc_track_not_converted": ["M2", "M4", "M5"],
            "arc_missing_geometry": ["M2", "M4", "M5"],
            "arc_unknown_layer": ["M2", "M4", "M5"],
            "arc_missing_net": ["M2", "M4", "M5"],
            "pad_missing_geometry": ["M3", "M5"],
            "custom_pad_primitives_not_converted": ["M3", "M5"],
        }
        entries = []
        critical_total = 0
        for kind, count in sorted(self.skipped.items()):
            critical = kind in critical_kinds
            if critical:
                critical_total += count
            entries.append({
                "kind": kind, "count": count, "critical": critical,
                "affected_modules": module_map.get(
                    kind, ["M2", "M3", "M4", "M5"] if critical else []),
            })
        for kind, count in sorted(self.unparsed_top_level.items()):
            entries.append({"kind": f"unparsed_top_level:{kind}", "count": count,
                            "critical": False, "affected_modules": []})
        converted_copper = sum(self.converted.get(k, 0)
                               for k in ("segments", "arcs", "vias", "zones", "pads"))
        denom = converted_copper + critical_total
        return {
            "source": "kicad",
            "entries": entries,
            "critical_loss_count": critical_total,
            "converted_copper_objects": converted_copper,
            "parse_coverage_pct": round(100.0 * converted_copper / denom, 2) if denom else 100.0,
            "warnings": list(self.warnings),
            "net_resolution": dict(self.net_resolution),
            "silkscreen": dict(self.silkscreen),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_name": self.source_name,
            "kicad_version": self.kicad_version,
            "generator": self.generator,
            "thickness_mm": self.thickness_mm,
            "stackup_total_mm": self.stackup_total_mm,
            "copper_layer_map": dict(self.copper_layer_map),
            "layer_order_source": self.layer_order_source,
            "net_list_present": self.net_list_present,
            "net_resolution": dict(self.net_resolution),
            "silkscreen": dict(self.silkscreen),
            "converted": dict(self.converted),
            "skipped": dict(self.skipped),
            "unparsed_top_level": dict(self.unparsed_top_level),
            "unconverted_nested": dict(self.unconverted_nested),
            "warnings": list(self.warnings),
            "loss_report": self.loss_report(),
        }

    def degradation_report(self) -> DegradationReport:
        """Convert parse-loss entries and warnings to the unified parser report."""
        report = DegradationReport()
        for entry in self.loss_report()["entries"]:
            severity = "warning" if entry["critical"] else "info"
            report.add(
                f"KICAD_{str(entry['kind']).upper()}",
                f"KiCad 解析跳过/未转换对象: {entry['kind']}",
                severity=severity,
                source="kicad",
                count=int(entry["count"]),
            )
        for warning in self.warnings:
            report.add(
                "KICAD_PARSE_WARNING",
                str(warning),
                severity="warning",
                source="kicad",
            )
        return report


def _as_float(value: Any) -> float | None:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _bump(counter: dict[str, int], key: str, n: int = 1) -> None:
    counter[key] = counter.get(key, 0) + n


def _warn(report: KicadParseReport, message: str) -> None:
    if len(report.warnings) < 20:
        report.warnings.append(message)


def _xy_atoms(node: list | None) -> tuple[float, float] | None:
    if node is None or len(node) < 3:
        return None
    x, y = _as_float(node[1]), _as_float(node[2])
    if x is None or y is None:
        return None
    return (x, y)


def _single_atom(node: list | None) -> str | None:
    if node is None or len(node) < 2 or not isinstance(node[1], str):
        return None
    return node[1]


def _net_id(atom: str | None) -> int | None:
    """Numeric net id atom -> int, else None (named-net reference)."""
    if atom is None or not atom.isdigit():
        return None
    return int(atom)


class _NetResolver:
    """KiCad <= 7 numeric net id -> declared name; never guesses.

    Declarations are collected from every file-stated source: top-level
    `(net <id> "<name>")`, pad `(net <id> "<name>")` and zone
    `(net <id>) (net_name "<name>")`. Duplicate declarations with the
    same name are fine; conflicting names for one id, or a referenced id
    with no declaration, resolve to a synthetic identity and are counted
    so the degradation is reported (PARSER D-class), not silent.
    Named references (KiCad >= 8 `(net "<name>")`) pass through verbatim.
    """

    def __init__(self, root: list) -> None:
        self._names: dict[int, set[str]] = {}
        self.declaration_count = 0
        self.numeric_refs = 0
        self.resolved_refs = 0
        self.named_refs = 0
        self.unconnected_refs = 0
        self.unresolved_ids: set[int] = set()
        self.conflicting_ids: set[int] = set()
        for node in sx.children(root, "net"):
            self._declare(node)
        for node in sx.children(root, "zone"):
            net_node = sx.first_child(node, "net")
            name = _single_atom(sx.first_child(node, "net_name"))
            nid = _net_id(_single_atom(net_node))
            if nid is not None and name:
                self._add(nid, name)
        for head in ("footprint", "module"):
            for fp in sx.children(root, head):
                for pad in sx.children(fp, "pad"):
                    self._declare(sx.first_child(pad, "net"))

    def _add(self, nid: int, name: str) -> None:
        self._names.setdefault(nid, set()).add(name)
        self.declaration_count += 1

    def _declare(self, net_node: list | None) -> None:
        if net_node is None or len(net_node) < 3:
            return
        nid = _net_id(net_node[1] if isinstance(net_node[1], str) else None)
        if nid is not None and isinstance(net_node[2], str) and net_node[2]:
            self._add(nid, net_node[2])

    def resolve(self, net_node: list | None,
                net_name_node: list | None = None) -> str | None:
        """Net node -> model net name; None only when the node is absent."""
        if net_node is None or len(net_node) < 2 or not isinstance(net_node[1], str):
            return None
        atom = net_node[1]
        nid = _net_id(atom)
        if nid is None:
            self.named_refs += 1
            return atom
        self.numeric_refs += 1
        if nid == 0:
            # KiCad's declared unconnected net; a non-empty declared name
            # for id 0 contradicts the format and is reported, not used.
            self.unconnected_refs += 1
            if self._names.get(0):
                self.conflicting_ids.add(0)
            return ""
        inline = None
        if len(net_node) >= 3 and isinstance(net_node[2], str) and net_node[2]:
            inline = net_node[2]
        if inline is None and net_name_node is not None:
            inline = _single_atom(net_name_node) or None
        names = set(self._names.get(nid, ()))
        if inline:
            names.add(inline)
        if len(names) == 1:
            self.resolved_refs += 1
            return next(iter(names))
        if len(names) > 1:
            self.conflicting_ids.add(nid)
        else:
            self.unresolved_ids.add(nid)
        return f"__unresolved_net_{nid}__"

    def summary(self) -> dict[str, Any]:
        degraded = bool(self.unresolved_ids or self.conflicting_ids)
        return {
            "declaration_count": self.declaration_count,
            "declared_net_ids": len(self._names),
            "numeric_refs": self.numeric_refs,
            "resolved_refs": self.resolved_refs,
            "named_refs": self.named_refs,
            "unconnected_refs": self.unconnected_refs,
            "unresolved_net_ids": sorted(self.unresolved_ids),
            "conflicting_net_ids": sorted(self.conflicting_ids),
            "degraded": degraded,
        }


def _rotate_local_to_world(
    cx: float, cy: float, angle_deg: float, lx: float, ly: float, bottom: bool
) -> tuple[float, float]:
    """Footprint-local -> board coords; mirrors local X on B.Cu first.

    KiCad angles are counter-clockwise in the board-view frame, while the
    file's coordinates are Y-down, so in file coordinates the rotation is
    the transpose of the usual matrix (``x' = lx*cos + ly*sin``,
    ``y' = -lx*sin + ly*cos``). Validated empirically on the ErdemA33
    board: 360/440 netted pads coincide with a same-net track endpoint
    with this convention vs 207/440 with the untransposed one; the 80
    remaining pads are pour-connected (GND/power) or unconnected, not
    rotation errors (see tests/test_kicad_erdem.py). This is NOT the same
    convention as `eprj3_loader._rotate_local_to_world` (EDA files are
    Y-up); do not "fix" it to match.
    """
    if bottom:
        lx = -lx
    rad = math.radians(angle_deg)
    ca, sa = math.cos(rad), math.sin(rad)
    return (cx + lx * ca + ly * sa, cy - lx * sa + ly * ca)


def _copper_layer_order(root: list, report: KicadParseReport) -> list[str]:
    """Copper layer names, top-to-bottom. Stackup order wins; layers-list order is the fallback.

    Never inferred from KiCad layer ids (prompt section II.4).
    """
    setup = sx.first_child(root, "setup")
    if setup is not None:
        stackup = sx.first_child(setup, "stackup")
        if stackup is not None:
            names = [
                layer[1]
                for layer in sx.children(stackup, "layer")
                if len(layer) >= 2 and isinstance(layer[1], str) and layer[1].endswith(".Cu")
            ]
            if names:
                report.layer_order_source = "stackup"
                return names
    layers_node = sx.first_child(root, "layers")
    names = []
    if layers_node is not None:
        for entry in layers_node[1:]:
            if isinstance(entry, list) and len(entry) >= 3 and isinstance(entry[1], str):
                if entry[1].endswith(".Cu"):
                    names.append(entry[1])
    if names:
        report.layer_order_source = "layers-list"
    return names


def _map_copper_layers(names: list[str]) -> dict[str, int]:
    """KiCad copper name -> project model id (first 1, last 2, inners 15+)."""
    mapping: dict[str, int] = {}
    for idx, name in enumerate(names):
        if idx == 0:
            mapping[name] = 1
        elif idx == len(names) - 1:
            mapping[name] = 2
        else:
            mapping[name] = _INNER_COPPER_IDS[idx - 1]
    return mapping


def _build_stackup(root: list, copper_map: dict[str, int], report: KicadParseReport) -> Stackup:
    """Build the declared `Stackup` from `(setup (stackup ...))`."""
    setup = sx.first_child(root, "setup")
    stackup_node = sx.first_child(setup, "stackup") if setup is not None else None
    if stackup_node is None:
        return Stackup(completeness="unknown", missing=["no (setup (stackup ...)) block in file"])
    layers: list[StackupLayer] = []
    missing: list[str] = []
    total_mm = 0.0
    total_known = True
    kind_by_type = {
        "copper": "copper",
        "core": "dielectric",
        "prepreg": "dielectric",
        "top solder mask": "solder_mask",
        "bottom solder mask": "solder_mask",
        "top silk screen": "silkscreen",
        "bottom silk screen": "silkscreen",
        "top solder paste": "paste",
        "bottom solder paste": "paste",
    }
    for z_index, entry in enumerate(sx.children(stackup_node, "layer")):
        name = entry[1] if len(entry) >= 2 and isinstance(entry[1], str) else f"layer-{z_index}"
        type_raw = _single_atom(sx.first_child(entry, "type"))
        thickness = _as_float(_single_atom(sx.first_child(entry, "thickness")))
        material = _single_atom(sx.first_child(entry, "material"))
        epsilon_r = _as_float(_single_atom(sx.first_child(entry, "epsilon_r")))
        loss = _as_float(_single_atom(sx.first_child(entry, "loss_tangent")))
        kind = kind_by_type.get((type_raw or "").lower(), "other")
        layer_id = copper_map.get(name) if kind == "copper" else None
        # Completeness (Stackup contract) only requires copper + dielectric
        # layers to carry a thickness: silk / paste / mask entries without
        # one are normal in KiCad, not missing data. The total sums every
        # thickness present (mask included: 2 x 0.01 mm on this board).
        if kind in ("copper", "dielectric") and (thickness is None or thickness <= 0):
            missing.append(f"stackup layer {name!r}: missing or non-positive thickness")
            total_known = False
        if thickness is not None and thickness > 0:
            total_mm += thickness
        layers.append(
            StackupLayer(
                phys_id=z_index,
                kind=kind,
                layer_id=layer_id,
                material=material,
                thickness_mil=(thickness * MM_TO_MIL) if thickness is not None else None,
                z_index=z_index,
                permittivity_raw=epsilon_r,
                loss_tangent_raw=loss,
                layer_type=type_raw,
                layer_name=name,
                use=None,
            )
        )
    report.stackup_total_mm = total_mm if total_known else None
    copper_layers = [layer.layer_id for layer in layers if layer.kind == "copper" and layer.layer_id is not None]
    return Stackup(
        layers=layers,
        copper_layers=copper_layers,
        total_thickness_mil=(total_mm * MM_TO_MIL) if total_known else None,
        template_code=None,
        template_status="absent",
        completeness="complete" if not missing else "incomplete",
        missing=missing,
        dielectric_constant=None,
    )


def _pts_mil(pts_node: list | None) -> list[tuple[float, float]]:
    """`(pts (xy x y) ...)` -> [(x, y)] in mil; skips malformed points."""
    out: list[tuple[float, float]] = []
    if pts_node is None:
        return out
    for xy in sx.children(pts_node, "xy"):
        pt = _xy_atoms(xy)
        if pt is not None:
            out.append((pt[0] * MM_TO_MIL, pt[1] * MM_TO_MIL))
    return out


def _convert_segment(node: list, idx: int, copper_map: dict[str, int], report: KicadParseReport, nets: _NetResolver) -> TrackSegment | None:
    start = _xy_atoms(sx.first_child(node, "start"))
    end = _xy_atoms(sx.first_child(node, "end"))
    width = _as_float(_single_atom(sx.first_child(node, "width")))
    layer_name = _single_atom(sx.first_child(node, "layer"))
    net = nets.resolve(sx.first_child(node, "net"))
    if start is None or end is None or width is None:
        _warn(report, f"segment #{idx}: missing start/end/width, skipped")
        _bump(report.skipped, "segment_missing_geometry")
        return None
    if layer_name is None or layer_name not in copper_map:
        _warn(report, f"segment #{idx}: layer {layer_name!r} is not a mapped copper layer, skipped")
        _bump(report.skipped, "segment_unknown_layer")
        return None
    if net is None:
        _warn(report, f"segment #{idx}: missing net, skipped")
        _bump(report.skipped, "segment_missing_net")
        return None
    uuid = _single_atom(sx.first_child(node, "uuid")) or f"seg-{idx}"
    return TrackSegment(
        line_id=uuid,
        net_name=net,
        layer_id=copper_map[layer_name],
        x1=start[0] * MM_TO_MIL,
        y1=start[1] * MM_TO_MIL,
        x2=end[0] * MM_TO_MIL,
        y2=end[1] * MM_TO_MIL,
        width=width * MM_TO_MIL,
    )


def _three_point_arc(
    start: tuple[float, float], mid: tuple[float, float], end: tuple[float, float]
) -> tuple[list[tuple[float, float]], float, float] | None:
    """Sample the circular arc through start/mid/end (KiCad arc form).

    Returns (points_mm, signed_sweep_rad, radius_mm). The sweep direction
    is the one that passes through ``mid``; this matters for arcs over
    180 degrees, where start/end alone would choose the wrong side.
    Coordinates stay in KiCad file space (Y-down), like every other
    object in this adapter.
    """
    (x1, y1), (x2, y2), (x3, y3) = start, mid, end
    d = 2.0 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    if abs(d) < 1e-12:
        return None
    sq1, sq2, sq3 = x1 * x1 + y1 * y1, x2 * x2 + y2 * y2, x3 * x3 + y3 * y3
    cx = (sq1 * (y2 - y3) + sq2 * (y3 - y1) + sq3 * (y1 - y2)) / d
    cy = (sq1 * (x3 - x2) + sq2 * (x1 - x3) + sq3 * (x2 - x1)) / d
    radius = math.hypot(x1 - cx, y1 - cy)
    if radius <= 0:
        return None
    a1 = math.atan2(y1 - cy, x1 - cx)
    a2 = math.atan2(y2 - cy, x2 - cx)
    a3 = math.atan2(y3 - cy, x3 - cx)
    ccw_to_mid = (a2 - a1) % (2.0 * math.pi)
    ccw_to_end = (a3 - a1) % (2.0 * math.pi)
    sweep = ccw_to_end if ccw_to_mid <= ccw_to_end else ccw_to_end - 2.0 * math.pi
    if abs(sweep) < 1e-12:
        sweep = 2.0 * math.pi if ccw_to_mid > 0 else -2.0 * math.pi
    steps = max(2, min(72, int(math.ceil(abs(math.degrees(sweep)) / 7.5))))
    points = [
        (cx + radius * math.cos(a1 + sweep * k / steps),
         cy + radius * math.sin(a1 + sweep * k / steps))
        for k in range(steps + 1)
    ]
    points[0], points[-1] = start, end
    return points, sweep, radius


def _convert_arc(node: list, idx: int, copper_map: dict[str, int], report: KicadParseReport, nets: _NetResolver) -> TrackArc | None:
    start = _xy_atoms(sx.first_child(node, "start"))
    mid = _xy_atoms(sx.first_child(node, "mid"))
    end = _xy_atoms(sx.first_child(node, "end"))
    width = _as_float(_single_atom(sx.first_child(node, "width")))
    layer_name = _single_atom(sx.first_child(node, "layer"))
    net = nets.resolve(sx.first_child(node, "net"))
    if start is None or mid is None or end is None or width is None:
        _warn(report, f"arc #{idx}: missing start/mid/end/width, skipped")
        _bump(report.skipped, "arc_missing_geometry")
        return None
    if layer_name is None or layer_name not in copper_map:
        _warn(report, f"arc #{idx}: layer {layer_name!r} is not a mapped copper layer, skipped")
        _bump(report.skipped, "arc_unknown_layer")
        return None
    if net is None:
        _warn(report, f"arc #{idx}: missing net, skipped")
        _bump(report.skipped, "arc_missing_net")
        return None
    sampled = _three_point_arc(start, mid, end)
    if sampled is None:
        _warn(report, f"arc #{idx}: degenerate three-point arc, skipped")
        _bump(report.skipped, "arc_missing_geometry")
        return None
    points_mm, sweep, radius_mm = sampled
    uuid = _single_atom(sx.first_child(node, "uuid")) or f"arc-{idx}"
    return TrackArc(
        arc_id=uuid, net_name=net, layer_id=copper_map[layer_name],
        start_x=start[0] * MM_TO_MIL, start_y=start[1] * MM_TO_MIL,
        end_x=end[0] * MM_TO_MIL, end_y=end[1] * MM_TO_MIL,
        angle=math.degrees(sweep), width=width * MM_TO_MIL,
        arc_type="KICAD", arc_length=radius_mm * abs(sweep) * MM_TO_MIL,
        points=[(x * MM_TO_MIL, y * MM_TO_MIL) for x, y in points_mm],
    )


def _convert_via(node: list, idx: int, copper_map: dict[str, int], report: KicadParseReport, nets: _NetResolver) -> ViaItem | None:
    at = _xy_atoms(sx.first_child(node, "at"))
    size = _as_float(_single_atom(sx.first_child(node, "size")))
    drill = _as_float(_single_atom(sx.first_child(node, "drill")))
    layers = sx.child_atoms(node, "layers")
    net = nets.resolve(sx.first_child(node, "net"))
    if at is None or size is None or drill is None:
        _warn(report, f"via #{idx}: missing at/size/drill, skipped")
        _bump(report.skipped, "via_missing_geometry")
        return None
    if not layers:
        _warn(report, f"via #{idx}: missing layers list, skipped")
        _bump(report.skipped, "via_missing_layers")
        return None
    declared = [copper_map[name] for name in layers if name in copper_map]
    if not declared:
        _warn(report, f"via #{idx}: layers {layers!r} contain no mapped copper layer, skipped")
        _bump(report.skipped, "via_unknown_layers")
        return None
    if net is None:
        _warn(report, f"via #{idx}: missing net, skipped")
        _bump(report.skipped, "via_missing_net")
        return None
    raw_type = _single_atom(sx.first_child(node, "type"))
    # Physical order for span purposes: top, inners in order, bottom.
    ordered_copper = [copper_map[n] for n in _copper_names_in_order(copper_map)]
    # KiCad's `(layers ...)` names the via's ENDPOINT layers only: the
    # span is the contiguous copper range between them, not the two names.
    # ("F.Cu" "B.Cu") on a 4-layer board spans [1, 15, 16, 2], not [1, 2];
    # recording only the endpoints would silently drop the inner layers
    # from the span and from pour-contact judgement.
    first = min(ordered_copper.index(lid) for lid in declared)
    last = max(ordered_copper.index(lid) for lid in declared)
    declared_span = ordered_copper[first : last + 1]
    if raw_type is not None:
        via_type = raw_type
    elif declared_span == ordered_copper:
        via_type = "NORMAL"
    elif ordered_copper[0] in declared_span or ordered_copper[-1] in declared_span:
        via_type = "BLIND"
    else:
        via_type = "BURIED"
    unused = [lid for lid in ordered_copper if lid not in set(declared_span)]
    uuid = _single_atom(sx.first_child(node, "uuid")) or f"via-{idx}"
    return ViaItem(
        via_id=uuid,
        net_name=net,
        x=at[0] * MM_TO_MIL,
        y=at[1] * MM_TO_MIL,
        diameter=size * MM_TO_MIL,
        hole_diameter=drill * MM_TO_MIL,
        via_type=via_type,
        unused_inner_layers=unused,
        declared_layers=declared_span,
    )


def _copper_names_in_order(copper_map: dict[str, int]) -> list[str]:
    """KiCad copper names in physical order: Top (1), inners (15..), Bottom (2)."""
    return sorted(copper_map, key=lambda n: (0 if copper_map[n] == 1 else (2 if copper_map[n] == 2 else 1), copper_map[n]))


def _convert_zone(node: list, idx: int, copper_map: dict[str, int], report: KicadParseReport, nets: _NetResolver) -> list[CopperPour]:
    """Convert one KiCad zone to one pour per copper layer it occupies."""
    net = nets.resolve(sx.first_child(node, "net"), sx.first_child(node, "net_name"))
    layer_names = sx.child_atoms(node, "layers")
    single_layer = _single_atom(sx.first_child(node, "layer"))
    if single_layer:
        layer_names = [single_layer]
    copper_names = [name for name in layer_names if name in copper_map]
    if sx.first_child(node, "keepout") is not None and not net:
        _bump(report.skipped, "zone_keepout_not_converted")
        return []
    if net is None or not copper_names:
        _warn(report, f"zone #{idx}: missing net/layer or non-copper layers {layer_names!r}, skipped")
        _bump(report.skipped, "zone_missing_net_or_layer")
        return []
    polygon = sx.first_child(node, "polygon")
    outline = _pts_mil(sx.first_child(polygon, "pts") if polygon is not None else None)
    if len(outline) < 3:
        _warn(report, f"zone #{idx} ({net} on {copper_names!r}): outline has <3 points, skipped")
        _bump(report.skipped, "zone_bad_outline")
        return []
    filled_by_layer: dict[str, list[tuple[list[tuple[float, float]], list[list[tuple[float, float]]]]]] = {name: [] for name in copper_names}
    unlayered: list[tuple[list[tuple[float, float]], list[list[tuple[float, float]]]]] = []
    for filled_node in sx.children(node, "filled_polygon"):
        ring = _pts_mil(sx.first_child(filled_node, "pts"))
        if len(ring) < 3:
            continue
        ring_layer = _single_atom(sx.first_child(filled_node, "layer"))
        if ring_layer in filled_by_layer:
            filled_by_layer[ring_layer].append((ring, []))
        elif ring_layer is None:
            unlayered.append((ring, []))
    if unlayered:
        for name in copper_names:
            if not filled_by_layer[name]:
                filled_by_layer[name].extend(unlayered)
    if not any(filled_by_layer.values()):
        _bump(report.skipped, "zone_without_filled_polygon")
    uuid = _single_atom(sx.first_child(node, "uuid")) or f"zone-{idx}"
    flat = ["L"]
    for x, y in outline:
        flat.extend([x, y])
    return [
        CopperPour(
            pour_id=uuid if len(copper_names) == 1 else f"{uuid}:{name}",
            net_name=net, layer_id=copper_map[name], name=net,
            path=[list(flat)], filled_regions=filled_by_layer[name],
        )
        for name in copper_names
    ]


def _convert_pad(
    node: list, comp: ComponentItem, fp_x: float, fp_y: float, fp_angle: float,
    bottom: bool, copper_map: dict[str, int], report: KicadParseReport, nets: _NetResolver,
) -> PadWorld | None:
    pad_num = node[1] if len(node) >= 2 and isinstance(node[1], str) else ""
    pad_type = node[2] if len(node) >= 3 and isinstance(node[2], str) else ""
    pad_shape = node[3] if len(node) >= 4 and isinstance(node[3], str) else "rect"
    at = _xy_atoms(sx.first_child(node, "at"))
    size = sx.first_child(node, "size")
    size_xy = _xy_atoms(size) if size is not None else None
    layers = sx.child_atoms(node, "layers")
    if at is None or size_xy is None:
        _warn(report, f"pad {pad_num!r} on {comp.designator}: missing at/size, skipped")
        _bump(report.skipped, "pad_missing_geometry")
        return None
    layer_id: int | None = None
    is_through_hole = pad_type in ("thru_hole", "np_thru_hole")
    if "F.Cu" in layers:
        layer_id = copper_map.get("F.Cu", 1)
    elif "B.Cu" in layers:
        layer_id = copper_map.get("B.Cu", 2)
    elif "*.Cu" in layers:
        layer_id = copper_map.get("F.Cu", 1)  # nominal top; is_through_hole=True
    if layer_id is None:
        _warn(report, f"pad {pad_num!r} on {comp.designator}: no copper layer in {layers!r}, skipped")
        _bump(report.skipped, "pad_no_copper_layer")
        return None
    if sx.first_child(node, "primitives") is not None:
        _bump(report.skipped, "custom_pad_primitives_not_converted")
    wx, wy = _rotate_local_to_world(fp_x, fp_y, fp_angle, at[0], at[1], bottom)
    drill_node = sx.first_child(node, "drill")
    hole_w = hole_h = 0.0
    if drill_node is not None:
        nums = [_as_float(a) for a in drill_node[1:] if isinstance(a, str)]
        nums = [v for v in nums if v is not None]
        if nums:
            hole_w = nums[0] * MM_TO_MIL
            hole_h = (nums[1] if len(nums) > 1 else nums[0]) * MM_TO_MIL
    at_node = sx.first_child(node, "at")
    local_rot = _as_float(at_node[3]) if at_node is not None and len(at_node) > 3 else 0.0
    world_angle = (fp_angle - local_rot) % 360.0 if bottom else (fp_angle + (local_rot or 0.0)) % 360.0
    uuid = _single_atom(sx.first_child(node, "uuid")) or f"pad-{comp.designator}-{pad_num}"
    return PadWorld(
        component_id=comp.comp_id,
        designator=comp.designator,
        pad_id=uuid,
        pad_num=pad_num,
        net_name=nets.resolve(sx.first_child(node, "net")) or "",
        layer_id=layer_id,
        x=wx * MM_TO_MIL,
        y=wy * MM_TO_MIL,
        width=size_xy[0] * MM_TO_MIL,
        height=size_xy[1] * MM_TO_MIL,
        is_through_hole=is_through_hole,
        angle=world_angle,
        hole_width=hole_w,
        hole_height=hole_h,
        shape=pad_shape,
    )


def _convert_footprint(node: list, idx: int, copper_map: dict[str, int], report: KicadParseReport, nets: _NetResolver) -> ComponentItem | None:
    layer_name = _single_atom(sx.first_child(node, "layer"))
    at = _xy_atoms(sx.first_child(node, "at"))
    if at is None:
        _warn(report, f"footprint #{idx}: missing at, skipped")
        _bump(report.skipped, "footprint_missing_at")
        return None
    designator = ""
    for prop in sx.children(node, "property"):
        if len(prop) >= 3 and prop[1] == "Reference" and isinstance(prop[2], str):
            designator = prop[2]
            break
    bottom = layer_name == "B.Cu"
    if layer_name == "F.Cu":
        layer_id = copper_map.get("F.Cu", 1)
    elif bottom:
        layer_id = copper_map.get("B.Cu", 2)
    else:
        layer_id = copper_map.get(layer_name, 1) if layer_name in copper_map else 1
    uuid = _single_atom(sx.first_child(node, "uuid")) or f"fp-{idx}"
    fp_angle = 0.0
    at_node = sx.first_child(node, "at")
    if at_node is not None and len(at_node) > 3:
        fp_angle = _as_float(at_node[3]) or 0.0
    comp = ComponentItem(
        comp_id=uuid,
        designator=designator,
        footprint_uuid=uuid,
        layer_id=layer_id,
        x=at[0] * MM_TO_MIL,
        y=at[1] * MM_TO_MIL,
        angle=fp_angle,
    )
    for child in node[1:]:
        if not isinstance(child, list):
            continue
        h = sx.head(child)
        if h == "pad":
            pad = _convert_pad(child, comp, at[0], at[1], fp_angle, bottom, copper_map, report, nets)
            if pad is not None:
                comp.pads.append(pad)
        elif h in _FOOTPRINT_NON_COPPER:
            _bump(report.unconverted_nested, h)
        elif h not in _FOOTPRINT_FIELDS:
            _bump(report.unconverted_nested, h or "?")
    return comp


_SILK_LAYERS = frozenset({"F.SilkS", "B.SilkS"})


def _silkscreen_coverage(root: list) -> dict[str, Any]:
    """Count silkscreen text candidates the adapter does NOT convert.

    M1 audits component designators; KiCad carries them as `fp_text
    reference` (<= 7) or a Reference `property` (>= 8), plus standalone
    `gr_text`. None are converted (anchor/justify/font semantics differ
    from the EDA model and M1 findings are fixable/writeback-shaped, so
    a half conversion would manufacture findings). Counting them lets
    the audit say "M1 not applicable" instead of a false-clean zero.
    """
    counts = {"gr_text": 0, "fp_text": 0, "reference_property": 0}
    for node in sx.children(root, "gr_text"):
        if _single_atom(sx.first_child(node, "layer")) in _SILK_LAYERS:
            counts["gr_text"] += 1
    for head in ("footprint", "module"):
        for fp in sx.children(root, head):
            for child in fp[1:]:
                if not isinstance(child, list):
                    continue
                h = sx.head(child)
                if h == "fp_text" and _single_atom(sx.first_child(child, "layer")) in _SILK_LAYERS:
                    counts["fp_text"] += 1
                elif h == "property" and len(child) >= 2 and child[1] == "Reference":
                    counts["reference_property"] += 1
    total = sum(counts.values())
    return {
        "candidates": counts,
        "candidate_total": total,
        "converted": 0,
        "m1_applicable": False,
        "degraded": total > 0,
    }


def parse_kicad_pcb_text(text: str, *, source_name: str = "<text>") -> tuple[PcbModel, KicadParseReport]:
    """Parse KiCad board text into `(PcbModel, KicadParseReport)`."""
    report = KicadParseReport(source_name=source_name)
    root = sx.parse(text)
    if sx.head(root) != "kicad_pcb":
        raise KicadPcbError(f"top-level head is {sx.head(root)!r}, expected 'kicad_pcb'")
    report.kicad_version = int(_as_float(_single_atom(sx.first_child(root, "version"))) or 0) or None
    report.generator = _single_atom(sx.first_child(root, "generator"))
    general = sx.first_child(root, "general")
    if general is not None:
        report.thickness_mm = _as_float(_single_atom(sx.first_child(general, "thickness")))

    copper_names = _copper_layer_order(root, report)
    if not copper_names:
        raise KicadPcbError("no copper layers found (no .Cu layers in stackup or layers list)")
    copper_map = _map_copper_layers(copper_names)
    report.copper_layer_map = dict(copper_map)
    stackup = _build_stackup(root, copper_map, report)
    if (
        report.thickness_mm is not None
        and report.stackup_total_mm is not None
        and abs(report.thickness_mm - report.stackup_total_mm) > 0.01
    ):
        _warn(
            report,
            f"general thickness {report.thickness_mm} mm != stackup total {report.stackup_total_mm:.6f} mm",
        )

    resolver = _NetResolver(root)
    nets: list[str] = []
    seen_nets: set[str] = set()

    def _note_net(name: str | None) -> None:
        if name and name not in seen_nets:
            seen_nets.add(name)
            nets.append(name)

    tracks: list[TrackSegment] = []
    for idx, node in enumerate(sx.children(root, "segment")):
        seg = _convert_segment(node, idx, copper_map, report, resolver)
        if seg is not None:
            tracks.append(seg)
            _note_net(seg.net_name)
        for child in node[1:]:
            if isinstance(child, list) and sx.head(child) not in _SEGMENT_FIELDS:
                _bump(report.unconverted_nested, f"segment:{sx.head(child)}")
    _bump(report.converted, "segments", len(tracks))

    arcs: list[TrackArc] = []
    for idx, node in enumerate(sx.children(root, "arc")):
        arc = _convert_arc(node, idx, copper_map, report, resolver)
        if arc is not None:
            arcs.append(arc)
            tracks.extend(arc.to_segments())
            _note_net(arc.net_name)
        for child in node[1:]:
            if isinstance(child, list) and sx.head(child) not in _ARC_FIELDS:
                _bump(report.unconverted_nested, f"arc:{sx.head(child)}")
    _bump(report.converted, "arcs", len(arcs))

    vias: list[ViaItem] = []
    for idx, node in enumerate(sx.children(root, "via")):
        via = _convert_via(node, idx, copper_map, report, resolver)
        if via is not None:
            vias.append(via)
            _note_net(via.net_name)
        for child in node[1:]:
            if isinstance(child, list) and sx.head(child) not in _VIA_FIELDS:
                _bump(report.unconverted_nested, f"via:{sx.head(child)}")
    _bump(report.converted, "vias", len(vias))

    pours: list[CopperPour] = []
    for idx, node in enumerate(sx.children(root, "zone")):
        zone_pours = _convert_zone(node, idx, copper_map, report, resolver)
        if zone_pours:
            pours.extend(zone_pours)
            _note_net(zone_pours[0].net_name)
        for child in node[1:]:
            if isinstance(child, list):
                h = sx.head(child)
                # Fill settings are not converted (only the geometry is).
                if h not in _ZONE_FIELDS or h in ("hatch", "connect_pads", "min_thickness", "fill"):
                    _bump(report.unconverted_nested, f"zone:{h}")
    _bump(report.converted, "zones", len(pours))

    components: dict[str, ComponentItem] = {}
    for idx, node in enumerate(sx.children(root, "footprint")):
        comp = _convert_footprint(node, idx, copper_map, report, resolver)
        if comp is not None:
            components[comp.comp_id] = comp
            for pad in comp.pads:
                _note_net(pad.net_name)
    _bump(report.converted, "footprints", len(components))
    _bump(report.converted, "pads", sum(len(c.pads) for c in components.values()))

    # Board outline: Edge.Cuts graphics only. gr_rect -> "R" subpath,
    # gr_poly -> "L" subpath (EDA token format, see geometry2d).
    # gr_line/gr_arc edges are chained by matching endpoints so a
    # normal KiCad outline (lines + corner/notch arcs) becomes polygons.
    outline: list[Any] = []
    outline_edges: list[list[tuple[float, float]]] = []
    for node in root[1:]:
        if not isinstance(node, list):
            continue
        h = sx.head(node)
        if h in ("segment", "arc", "via", "zone", "footprint", "net") or h in _METADATA_TOP_LEVEL:
            continue
        if h == "gr_rect":
            layer = _single_atom(sx.first_child(node, "layer"))
            start = _xy_atoms(sx.first_child(node, "start"))
            end = _xy_atoms(sx.first_child(node, "end"))
            if layer == "Edge.Cuts" and start is not None and end is not None:
                x0, x1 = sorted((start[0], end[0]))
                y0, y1 = sorted((start[1], end[1]))
                outline.append([["R", x0 * MM_TO_MIL, y1 * MM_TO_MIL,
                      (x1 - x0) * MM_TO_MIL, (y1 - y0) * MM_TO_MIL, 0, 0]])
                _bump(report.converted, "outline_rects")
            else:
                _bump(report.skipped, "gr_rect_not_edge_cuts_or_bad_geometry")
        elif h == "gr_poly":
            layer = _single_atom(sx.first_child(node, "layer"))
            pts = _pts_mil(sx.first_child(node, "pts"))
            if layer == "Edge.Cuts" and len(pts) >= 3:
                flat: list[Any] = ["L"]
                for x, y in pts:
                    flat.extend([x, y])
                outline.append([flat])
                _bump(report.converted, "outline_polys")
            else:
                _bump(report.skipped, "gr_poly_not_edge_cuts_or_bad_geometry")
        elif h == "gr_line":
            layer = _single_atom(sx.first_child(node, "layer"))
            start = _xy_atoms(sx.first_child(node, "start"))
            end = _xy_atoms(sx.first_child(node, "end"))
            if layer == "Edge.Cuts" and start is not None and end is not None:
                outline_edges.append([(start[0] * MM_TO_MIL, start[1] * MM_TO_MIL),
                                      (end[0] * MM_TO_MIL, end[1] * MM_TO_MIL)])
                _bump(report.converted, "outline_lines")
            else:
                _bump(report.skipped, "gr_line_not_edge_cuts_or_bad_geometry")
        elif h == "gr_arc":
            layer = _single_atom(sx.first_child(node, "layer"))
            start = _xy_atoms(sx.first_child(node, "start"))
            mid = _xy_atoms(sx.first_child(node, "mid"))
            end = _xy_atoms(sx.first_child(node, "end"))
            sampled = _three_point_arc(start, mid, end) if start and mid and end else None
            if layer == "Edge.Cuts" and sampled is not None:
                outline_edges.append([(x * MM_TO_MIL, y * MM_TO_MIL) for x, y in sampled[0]])
                _bump(report.converted, "outline_arcs")
            else:
                _bump(report.skipped, "gr_arc_not_edge_cuts_or_bad_geometry")
        else:
            _bump(report.unparsed_top_level, h or "?")
    def _same_point(a: tuple[float, float], b: tuple[float, float]) -> bool:
        return abs(a[0] - b[0]) < 0.01 and abs(a[1] - b[1]) < 0.01
    while outline_edges:
        chain = outline_edges.pop(0)
        changed = True
        while changed and outline_edges:
            changed = False
            for i, edge in enumerate(outline_edges):
                if _same_point(chain[-1], edge[0]):
                    chain.extend(edge[1:])
                elif _same_point(chain[-1], edge[-1]):
                    chain.extend(reversed(edge[:-1]))
                elif _same_point(chain[0], edge[-1]):
                    chain = edge[:-1] + chain
                elif _same_point(chain[0], edge[0]):
                    chain = list(reversed(edge[1:])) + chain
                else:
                    continue
                outline_edges.pop(i)
                changed = True
                break
        if len(chain) >= 3:
            flat = ["L"]
            for x, y in chain:
                flat.extend([x, y])
            outline.append([flat])
    if not outline:
        _warn(report, "no Edge.Cuts outline converted; board area will fall back to tracks/components bbox")

    # Top-level (net <id> "<name>") declarations: KiCad <= 7 only;
    # KiCad >= 8 writes named references and no declaration list.
    report.net_list_present = sx.first_child(root, "net") is not None
    report.net_resolution = resolver.summary()
    report.silkscreen = _silkscreen_coverage(root)
    if report.net_resolution["degraded"]:
        _warn(
            report,
            "numeric net ids without a unique declared name: "
            f"unresolved={report.net_resolution['unresolved_net_ids']} "
            f"conflicting={report.net_resolution['conflicting_net_ids']}; "
            "semantic (name-based) checks are limited for those nets",
        )

    layers_table: dict[int, dict[str, Any]] = {}
    for name, lid in copper_map.items():
        layer_type = "TOP" if lid == 1 else ("BOTTOM" if lid == 2 else "SIGNAL")
        layers_table[lid] = {
            "layerId": lid,
            "layerName": name,
            "layerType": layer_type,
            "use": True,
        }
    ordered_copper = [copper_map[n] for n in copper_names]

    model = PcbModel(
        pcb_path=Path(source_name),
        title=Path(source_name).stem,
        components=components,
        tracks=tracks,
        arcs=arcs,
        vias=vias,
        pours=pours,
        nets=nets,
        board_outline=outline,
        layers=layers_table,
        active_copper_layers=ordered_copper,
        stackup=stackup,
        parse_loss=report.loss_report(),
        degradation=report.degradation_report(),
    )
    return model, report


def parse_kicad_pcb_file(path: str | Path) -> tuple[PcbModel, KicadParseReport]:
    """Read a `.kicad_pcb` file (UTF-8) and parse it. Read-only; no code from the file is executed."""
    path = Path(path)
    return parse_kicad_pcb_text(path.read_text(encoding="utf-8"), source_name=str(path))
