"""Read-only multilayer layer-role identification (Phase 2).

Implements DESIGN-DISPATCH-BY-LAYER.md §11.6 (role model) and §11.7
(minimal safe first step): given a `PcbModel`, output one role table per
PCB -- per-layer role with evidence + confidence, per-net role
cross-referenced with the existing `_classify_signal` net classifier, and
a reference map derived from `zIndex` adjacency.

No checker consumes this table yet in this phase; it is output only. The
table is the input Phase 3 will use for the reference-layer lookup and the
"inner layer is a power plane" replacement.

Role values (see §11.6.1): `SIGNAL`, `GROUND_PLANE`, `GROUND_PLANE_CUT`,
`POWER_PLANE`, `SPLIT_POWER`, `MIXED_SIGNAL_POUR`, `MIXED_GND_ROUTING`,
`MIXED_POWER_GND`, `UNUSED_DECLARED`, `UNKNOWN`.

Calibrated thresholds (all explicit here, none hidden; §11.9 -- calibrated
on the Lin Hai boards + the synthetic 4-layer benchmark, needs a human
re-check before Phase 3 relies on them):
- a pour is significant at >= 20% of board area (mirrors the Tier-1 20%
  rule in `power_graph.py`); a net dominates a layer's pours at >= 80%;
- a power layer is `POWER_PLANE` when one power net holds >= 50% of the
  layer's pour area, else `SPLIT_POWER` (benchmark L16: +3V3 holds 73% ->
  POWER_PLANE; ErdemA33 L3: four zones, largest ~37% -> SPLIT_POWER).
  The 50% value is a MACHINE-CHECK DEFAULT ONLY (limitations chunk 1): it
  decides what the machine infers, never what a human annotation says. A
  human annotation overrides it -- the disagreement is reported as a
  `RoleDisagreement`, the threshold value itself is unchanged;
- a ground plane is continuous when its largest connected copper island
  holds >= 80% of its filled area, else `GROUND_PLANE_CUT`;
- routing is significant when a layer's total track length reaches the
  board diagonal ("board-diagonal magnitude", §11.6.1).

Human annotation (limitations chunk 1, DESIGN §12 config separation):
`identify_layer_roles` accepts an optional `role_overrides`
(`checkers.role_overrides.RoleOverrideFile`, JSON, stdlib only). An
annotated layer's REPORTED role is the human role (ground truth); the
machine inference still runs on every layer, and every disagreement is
emitted as a structured `RoleDisagreement` carrying both sides' evidence.
With no overrides passed, output is byte-identical to the Phase 2/3
baseline: the `role_disagreements` key is omitted from `to_dict()` unless
at least one disagreement exists, and no entry gains annotation fields.

Connectivity note: `POURED` fill items are emitted per connected copper
island (verified: the independent TEST-4L-LINHAI-FC "group" counts equal
the fill-item counts on every pour checked), so the largest connected
component is the largest fill item, with items sharing an exact boundary
vertex merged first. No polygon union is attempted; overlapping same-net
pours are de-duplicated by `deduplicate_layer_regions`, and a total fill
above 100% of the board area is reported (capped) as suspected overlap
rather than silently summed.

Net-name note: power/ground roles use the `power_graph` name patterns,
extended here by one local voltage-rail pattern. The existing
`POWER_NET_RE` misses real rails whose names carry a letter prefix or a
digit after the volt marker (`D5V`, `4V5`, `F5V`, `3V3-BARO` on the Lin
Hai boards) -- a known net-name fragility (ARCH-REVIEW E6/R4). The
extension lives only in this read-only module and changes no checker;
which pattern matched is recorded in each net entry's evidence.
KiCad hierarchical nets add a second fragility (limitations item 8):
names carry a leading `/` path (`/VIN`, `/+5V_SERVO`), which the
anchored patterns never match -- on the ErdemA33 board that left the
whole In2 power layer `UNKNOWN` until classification stripped the path
prefix (`_base_net_name`). The file name is kept verbatim in the model;
only classification sees the last path component.

Trace-width evidence (DESIGN-DISPATCH-BY-LAYER.md §13, evidence only):
`_layer_stats` also records per-net-class track-width statistics
(`track_width_by_class`, keyed POWER / GROUND / SIGNAL) plus
`max_power_trace_mm`, from `TrackSegment.width` (mil) on LINE/ARC
records. Width is evidence only -- `_decide_role` never reads it, and
no role can change because of it (a dedicated regression test re-runs
the role table over all 10 runnable boards). Two deliberate limits:
- Length share (`length_share_of_layer`) is the preferred metric, not
  segment-count share: wide power traces are usually also long, so the
  count share understates them (Lin Hai main L2: 12V is 42.9% by count
  but 56.6% by length).
- The overall (all-class) median width is NOT recorded as evidence: on
  the Lin Hai board it is 0.13 mm on every layer, dominated by signal
  traces, and has no discriminating power.
- The >=1 mm / >=2 mm widths that appear in the Lin Hai main board
  (4V5 2.0 mm, 12V 2.0 mm) are calibrated on that one board family
  only. They are NOT cross-board universal thresholds and must never be
  written into decision logic; this module records raw widths and lets
  the reviewer apply thresholds, if any, per board family.
"""

from __future__ import annotations

import math
import re
import statistics
from dataclasses import dataclass, field
from typing import Any

from layout_polish.checkers.copper_index import deduplicate_layer_regions
from layout_polish.checkers.multilayer_config import MultilayerConfig
from layout_polish.checkers.power_graph import GND_NET_RE, MIL_TO_MM, POWER_NET_RE
from layout_polish.checkers.role_overrides import (
    LAYER_ROLES,
    RoleOverrideFile,
    validate_override_layers,
)
from layout_polish.checkers.split_plane_audit import _classify_signal
from layout_polish.optimizers.geometry2d import polygon_area, pour_path_bbox
from layout_polish.parser.eprj3_loader import PcbModel
from layout_polish.parser.stackup import Stackup

# Calibrated thresholds (see module docstring). POWER_SINGLE_NET_SHARE is a
# MACHINE-CHECK DEFAULT ONLY (limitations chunk 1): a human role annotation
# overrides whatever it infers; the value itself is unchanged.
POUR_SIGNIFICANT_FRAC = 0.20
POUR_DOMINANT_SHARE = 0.80
POWER_SINGLE_NET_SHARE = 0.50
CONNECTED_FRAC = 0.80
POUR_PRESENT_FRAC = 0.05

NET_ROLES = ("GROUND", "POWER", "HIGH_SPEED", "SWITCHING", "ANALOG", "CLOCK", "GENERAL")

# Voltage-rail names `POWER_NET_RE` misses: an optional 1-2 letter prefix
# (D/F/...), a voltage number, `V`, an optional trailing digit, then a
# separator (`D5V`, `4V5`, `F5V`, `3V3-BARO`, `12V`). Anchored, so signal
# names such as `PWM10`, `BOOT0`, `USB_DP`, `I2C1_SDA` do not match.
_VOLTAGE_RAIL_RE = re.compile(r"^(?:[+-]?|[A-Z]{1,2})?\d+V\d*(?:$|[-_]|\d)", re.I)


def _base_net_name(net_name: str) -> str:
    """Net name without a KiCad hierarchical path prefix, for classification only.

    KiCad nets from a hierarchical schematic carry a leading `/` path
    (`/VIN`, `/+5V_SERVO`, `/USB_DM`); the file name is kept verbatim in
    the model (ground truth compares against it), but the anchored
    power/ground name patterns only match the last path component. EDA
    net names contain no `/`, so this is a no-op for every EDA board.
    """
    return net_name.rsplit("/", 1)[-1]


def _is_ground_net(net_name: str) -> bool:
    return bool(GND_NET_RE.match(_base_net_name(net_name)))


def _is_power_net(net_name: str) -> bool:
    base = _base_net_name(net_name)
    return bool(POWER_NET_RE.match(base) or _VOLTAGE_RAIL_RE.match(base))


def _power_evidence(net_name: str) -> str:
    base = _base_net_name(net_name)
    if POWER_NET_RE.match(base):
        return "power_graph.POWER_NET_RE name pattern"
    return "layer_roles voltage-rail name pattern (D5V/4V5/F5V style)"


@dataclass
class LayerRoleEntry:
    layer_id: int
    role: str
    confidence: str  # "derived" | "unknown" (no template matching in Phase 2)
    evidence: dict[str, Any] = field(default_factory=dict)
    sources: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id, "role": self.role, "confidence": self.confidence,
            "evidence": self.evidence, "sources": self.sources,
        }


@dataclass
class NetRoleEntry:
    net: str
    role: str
    evidence: str
    confidence: str = "derived"

    def to_dict(self) -> dict[str, Any]:
        return {"net": self.net, "role": self.role, "evidence": self.evidence, "confidence": self.confidence}


@dataclass
class RoleDisagreement:
    """Machine inference vs human annotation on one layer (limitations chunk 1).

    The human role is ground truth for the reported table; this finding
    exists so a wrong human annotation stays visible instead of being
    hidden by the override. Both sides carry their evidence: the human
    side its assertion metadata, the machine side the numbers that produced
    its role (pour fractions, routing significance, decision notes).
    """

    layer_id: int
    human_role: str
    machine_role: str
    human_assertion: dict[str, Any]  # asserted_by / asserted_at / note (+ source)
    machine_evidence: dict[str, Any]  # compact summary of the machine entry

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "human_role": self.human_role,
            "machine_role": self.machine_role,
            "human_assertion": self.human_assertion,
            "machine_evidence": self.machine_evidence,
        }


def _machine_evidence_summary(entry: LayerRoleEntry) -> dict[str, Any]:
    """Compact machine evidence for a disagreement finding (both sides visible)."""
    evidence = entry.evidence
    return {
        "role": entry.role,
        "confidence": entry.confidence,
        "pour_area_frac_of_board": {
            net: stats["area_frac_of_board"]
            for net, stats in evidence.get("pour_by_net", {}).items()
        },
        "track_segments": evidence.get("track_segments"),
        "track_length_mm": evidence.get("track_length_mm"),
        "routing_significant": evidence.get("routing_significant"),
        "notes": list(evidence.get("notes", [])),
    }


@dataclass
class LayerRoleTable:
    board_title: str
    stackup_status: str  # Stackup.completeness: complete | incomplete | unknown
    declared_copper_layers: list[int] | None  # None when the stackup is unknown
    layers: dict[int, LayerRoleEntry] = field(default_factory=dict)
    net_roles: dict[str, NetRoleEntry] = field(default_factory=dict)
    reference_map: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    # Human-vs-machine disagreements (limitations chunk 1). Empty when no
    # overrides were passed or every annotation agreed with the machine.
    role_disagreements: list[RoleDisagreement] = field(default_factory=list)

    @property
    def declared_layer_count(self) -> int | None:
        return len(self.declared_copper_layers) if self.declared_copper_layers is not None else None

    def role_of(self, layer_id: int) -> str:
        entry = self.layers.get(layer_id)
        return entry.role if entry is not None else "UNKNOWN"

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "board_title": self.board_title,
            "stackup_status": self.stackup_status,
            "declared_copper_layers": self.declared_copper_layers,
            "declared_layer_count": self.declared_layer_count,
            "layers": {str(lid): e.to_dict() for lid, e in sorted(self.layers.items())},
            "net_roles": {net: e.to_dict() for net, e in sorted(self.net_roles.items())},
            "reference_map": {str(lid): refs for lid, refs in sorted(self.reference_map.items())},
            "notes": list(self.notes),
        }
        # Only present when at least one disagreement exists. With no
        # overrides passed this key is absent, so the no-annotation output
        # is byte-identical to the Phase 2/3 baseline.
        if self.role_disagreements:
            payload["role_disagreements"] = [d.to_dict() for d in self.role_disagreements]
        return payload


def _board_bbox(pcb: PcbModel) -> tuple[float, float, float, float] | None:
    """Board outline bbox `(x1, y1, x2, y2)` in mil (tracks/components fallback)."""
    xs: list[float] = []
    ys: list[float] = []
    for outline in pcb.board_outline:
        bbox = pour_path_bbox(outline)
        if bbox is not None:
            xs.extend((bbox[0], bbox[2]))
            ys.extend((bbox[1], bbox[3]))
    if not xs:
        for comp in pcb.components.values():
            xs.append(comp.x)
            ys.append(comp.y)
        for seg in pcb.tracks:
            xs.extend((seg.x1, seg.x2))
            ys.extend((seg.y1, seg.y2))
    if len(xs) < 2:
        return None
    return (min(xs), min(ys), max(xs), max(ys))


def _is_copper_layer(layer_id: int) -> bool:
    return layer_id in (1, 2) or 15 <= layer_id <= 46


def _merge_shared_vertex_areas(
    areas: list[float], outers: list[list[tuple[float, float]]]
) -> list[float]:
    """Merge fill-item areas sharing an exact boundary vertex (one island split in two)."""
    parent = list(range(len(areas)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    by_vertex: dict[tuple[float, float], int] = {}
    for idx, outer in enumerate(outers):
        for x, y in outer:
            key = (round(x, 6), round(y, 6))
            other = by_vertex.setdefault(key, idx)
            if other != idx:
                ra, rb = find(idx), find(other)
                if ra != rb:
                    parent[rb] = ra
    merged: dict[int, float] = {}
    for idx, area in enumerate(areas):
        root = find(idx)
        merged[root] = merged.get(root, 0.0) + area
    return list(merged.values())


def _layer_stats(pcb: PcbModel, layer_id: int) -> dict[str, Any]:
    """Per-net filled-copper stats + track stats for one layer (de-duplicated)."""
    regions, _exclusions = deduplicate_layer_regions(pcb, layer_id)
    by_net: dict[str, dict[str, Any]] = {}
    for region in regions:
        area = polygon_area(region.outer) - sum(polygon_area(h) for h in region.holes)
        if area <= 0.0:
            continue
        slot = by_net.setdefault(region.net_name, {"areas": [], "outers": []})
        slot["areas"].append(area)
        slot["outers"].append(region.outer)
    pours: dict[str, Any] = {}
    for net, slot in by_net.items():
        components = _merge_shared_vertex_areas(slot["areas"], slot["outers"])
        total = sum(components)
        pours[net] = {
            "area_mil2": total,
            "largest_component_mil2": max(components),
            "largest_component_frac": (max(components) / total) if total > 0 else 0.0,
            "n_regions": len(slot["areas"]),
            "n_components": len(components),
        }
    segments = 0
    total_length_mil = 0.0
    by_track_net: dict[str, int] = {}
    # §13 trace-width evidence: widths + lengths per net class. This is
    # evidence only -- `_decide_role` must never read these fields.
    _widths_by_class: dict[str, list[float]] = {}
    _length_by_class: dict[str, float] = {}
    for seg in pcb.tracks:
        if seg.layer_id != layer_id or not seg.net_name:
            continue
        segments += 1
        total_length_mil += seg.length
        by_track_net[seg.net_name] = by_track_net.get(seg.net_name, 0) + 1
        if _is_power_net(seg.net_name):
            net_class = "POWER"
        elif _is_ground_net(seg.net_name):
            net_class = "GROUND"
        else:
            net_class = "SIGNAL"
        _widths_by_class.setdefault(net_class, []).append(seg.width * MIL_TO_MM)
        _length_by_class[net_class] = _length_by_class.get(net_class, 0.0) + seg.length
    track_width_by_class: dict[str, dict[str, Any]] = {}
    for net_class in ("POWER", "GROUND", "SIGNAL"):
        widths = _widths_by_class.get(net_class)
        if not widths:
            continue  # class absent on this layer: no evidence, not a zero
        class_length_mil = _length_by_class[net_class]
        track_width_by_class[net_class] = {
            "n_segments": len(widths),
            "median_mm": round(statistics.median(widths), 3),
            "max_mm": round(max(widths), 3),
            "length_mm": round(class_length_mil * MIL_TO_MM, 1),
            # Preferred metric (§13.7.5): length share, not count share.
            "length_share_of_layer": (
                round(class_length_mil / total_length_mil, 4) if total_length_mil > 0 else 0.0
            ),
        }
    power_widths = _widths_by_class.get("POWER")
    return {
        "pours": pours,
        "fill_source": (
            "POURED"
            if any(p.filled_regions for p in pcb.pours if p.layer_id == layer_id)
            else ("border-fallback" if pours else "none")
        ),
        "track_segments": segments,
        "track_length_mil": total_length_mil,
        "track_length_mm": total_length_mil * MIL_TO_MM,
        "track_nets": len(by_track_net),
        "top_track_nets": [[n, c] for n, c in sorted(by_track_net.items(), key=lambda kv: (-kv[1], kv[0]))[:5]],
        "track_width_by_class": track_width_by_class,
        "max_power_trace_mm": round(max(power_widths), 3) if power_widths else None,
    }


def _decide_role(
    *,
    layer_id: int,
    declared: bool,
    stats: dict[str, Any],
    board_area_mil2: float,
    diagonal_mil: float,
    role_thresholds: dict[str, float] | None = None,
) -> tuple[str, list[str]]:
    """Decide one layer's role from its pour + track evidence. Returns (role, notes).

    Decision inputs are pour net/area/connectivity + routing significance
    ONLY. The §13 trace-width evidence (`track_width_by_class`,
    `max_power_trace_mm`) is present in `stats` but is NEVER read here:
    width is evidence for the reviewer, not a decision input (a wide
    power trace can run on a ground layer, and a whole power board can
    route at 0.254 mm -- see DESIGN §13.4/§13.5).

    `role_thresholds` (Phase 4, config separation) overrides the module
    constants below with the values from a `MultilayerConfig`; when
    omitted the constants apply, so the defaults are byte-for-byte the
    values the code uses today.
    """
    thr = role_thresholds or {}
    pour_significant = thr.get("pour_significant_frac", POUR_SIGNIFICANT_FRAC)
    pour_dominant = thr.get("pour_dominant_share", POUR_DOMINANT_SHARE)
    power_single_share = thr.get("power_single_net_share", POWER_SINGLE_NET_SHARE)
    connected_frac = thr.get("connected_frac", CONNECTED_FRAC)
    pour_present = thr.get("pour_present_frac", POUR_PRESENT_FRAC)
    notes: list[str] = []
    pours = stats["pours"]
    total_pour = sum(net["area_mil2"] for net in pours.values())
    total_frac = (total_pour / board_area_mil2) if board_area_mil2 > 0 else 0.0
    if total_frac > 1.0:
        notes.append(
            f"pour fill totals {total_frac:.2f} of board area (>1.0): "
            "overlapping same-net pours suspected, fractions capped at 1.0"
        )
        total_frac = 1.0

    def frac(pred) -> float:
        area = sum(net["area_mil2"] for name, net in pours.items() if pred(name))
        return (area / board_area_mil2) if board_area_mil2 > 0 else 0.0

    def share(pred) -> float:
        area = sum(net["area_mil2"] for name, net in pours.items() if pred(name))
        return (area / total_pour) if total_pour > 0 else 0.0

    gnd_frac, gnd_share = frac(_is_ground_net), share(_is_ground_net)
    pwr_frac, pwr_share = frac(_is_power_net), share(_is_power_net)
    routing = stats["track_segments"] > 0 and diagonal_mil > 0 and stats["track_length_mil"] >= diagonal_mil
    has_copper = bool(pours) or stats["track_segments"] > 0

    if declared and not has_copper:
        return "UNUSED_DECLARED", notes
    if not has_copper:
        return "UNKNOWN", notes + ["no pours and no tracks on this layer"]
    if routing:
        if 15 <= layer_id <= 46 and gnd_share >= pour_dominant and gnd_frac >= pour_significant:
            return "MIXED_GND_ROUTING", notes
        if total_frac >= pour_present:
            return "MIXED_SIGNAL_POUR", notes
        return "SIGNAL", notes
    if total_frac < pour_present:
        return "SIGNAL", notes + ["routing below significance threshold and no significant pour"]
    if gnd_share >= pour_dominant and gnd_frac >= pour_significant:
        largest_cc = max(net["largest_component_frac"] for name, net in pours.items() if _is_ground_net(name))
        if largest_cc >= connected_frac:
            return "GROUND_PLANE", notes
        return "GROUND_PLANE_CUT", notes + [
            f"largest GND connected island is {largest_cc:.2f} of GND fill (< {connected_frac})"
        ]
    if pwr_share >= pour_dominant and pwr_frac >= pour_significant:
        pwr_nets = {name: net for name, net in pours.items() if _is_power_net(name)}
        largest_share = max(net["area_mil2"] for net in pwr_nets.values()) / total_pour
        if largest_share >= power_single_share:
            return "POWER_PLANE", notes
        return "SPLIT_POWER", notes + [
            f"largest power net holds {largest_share:.2f} of pour area "
            f"(< {power_single_share}); {len(pwr_nets)} power nets share the layer"
        ]
    if gnd_frac >= pour_present and pwr_frac >= pour_present:
        return "MIXED_POWER_GND", notes
    return "UNKNOWN", notes + ["pour mix matches no role rule; evidence recorded, no guess made"]


def _reference_map(
    stackup: Stackup,
    ordered_copper: list[int],
    roles: dict[int, LayerRoleEntry],
    track_layers: set[int],
) -> dict[int, list[dict[str, Any]]]:
    """Adjacent copper layers per routed layer, from physical (zIndex) order.

    Each neighbour records its role and the dielectric thickness between the
    two copper layers (sum of the physical layers strictly between them in
    the stackup). Thickness is None (unknown) when the stackup is missing
    or an intermediate layer carries no usable thickness -- never guessed.
    """
    if not ordered_copper:
        return {}
    position = {lid: i for i, lid in enumerate(ordered_copper)}
    phys_order = stackup.layers  # zIndex order; empty when stackup unknown

    def dielectric_between(a: int, b: int) -> float | None:
        if not phys_order:
            return None
        pos = {layer.layer_id: i for i, layer in enumerate(phys_order) if layer.layer_id is not None}
        if a not in pos or b not in pos:
            return None
        lo, hi = min(pos[a], pos[b]), max(pos[a], pos[b])
        between = phys_order[lo + 1 : hi]
        if not between or any(layer.thickness_mil is None or layer.thickness_mil <= 0 for layer in between):
            return None
        return sum(layer.thickness_mil or 0.0 for layer in between)

    ref_map: dict[int, list[dict[str, Any]]] = {}
    for lid in sorted(track_layers):
        if lid not in position:
            continue
        idx = position[lid]
        neighbours: list[dict[str, Any]] = []
        for nidx, direction in ((idx - 1, "above"), (idx + 1, "below")):
            if 0 <= nidx < len(ordered_copper):
                nid = ordered_copper[nidx]
                neighbours.append(
                    {
                        "layer_id": nid,
                        "direction": direction,
                        "role": roles[nid].role if nid in roles else "UNKNOWN",
                        "dielectric_mil": dielectric_between(lid, nid),
                    }
                )
        ref_map[lid] = neighbours
    return ref_map


def _apply_role_overrides(
    layers: dict[int, LayerRoleEntry],
    role_overrides: RoleOverrideFile,
    stackup: Stackup,
    notes: list[str],
) -> list[RoleDisagreement]:
    """Apply human annotations as ground truth over machine-inferred roles.

    The machine inference has already run and its evidence is untouched:
    each annotated entry keeps its full machine evidence, gains a
    `human_annotation` record and a `machine_role` field, and reports the
    human role with confidence `"human-annotated"`. Every disagreement
    (human role != machine role, including machine `UNKNOWN`) is returned
    as a structured finding with evidence on both sides. The reference map
    is built after this runs, so it reads the reported (human) roles.
    """
    # Defense in depth: the file was validated at load time, but it may
    # have been loaded against another board's stackup. Re-check here.
    validate_override_layers(
        role_overrides.overrides, stackup,
        source_desc=f"file {role_overrides.source_path}" if role_overrides.source_path else "in-memory overrides",
    )
    if not role_overrides.stackup_validated:
        notes.append(
            "role overrides were NOT validated against a declared stackup "
            "(stackup unknown); layer existence was checked against the "
            "copper layer id range (1, 2, 15..46) only"
        )
    disagreements: list[RoleDisagreement] = []
    for lid in sorted(role_overrides.overrides):
        override = role_overrides.overrides[lid]
        human_assertion: dict[str, Any] = {
            "asserted_by": override.asserted_by,
            "asserted_at": override.asserted_at,
            "note": override.note,
            "source": role_overrides.source_path,
        }
        entry = layers.get(lid)
        if entry is not None:
            machine_role = entry.role
            machine_evidence = _machine_evidence_summary(entry)
            entry.role = override.role
            entry.confidence = "human-annotated"
            entry.evidence["human_annotation"] = human_assertion
            entry.evidence["machine_role"] = machine_role
        else:
            # Declared (validated) layer with no pour/track data: the
            # machine has no evidence at all, so its role is UNKNOWN and
            # the annotation is the only role this layer gets.
            machine_role = "UNKNOWN"
            machine_evidence = {
                "role": "UNKNOWN",
                "confidence": "unknown",
                "pour_area_frac_of_board": {},
                "track_segments": 0,
                "track_length_mm": 0.0,
                "routing_significant": False,
                "notes": ["no pour/track data on this layer; machine inference had no evidence"],
            }
            layers[lid] = LayerRoleEntry(
                layer_id=lid, role=override.role, confidence="human-annotated",
                evidence={
                    "human_annotation": human_assertion,
                    "machine_role": machine_role,
                    "machine_evidence": machine_evidence,
                    "declared_in_stackup": True,
                    "notes": ["layer has no pour/track data; role is the human annotation only"],
                },
                sources=["HUMAN_ANNOTATION"],
            )
        if override.role != machine_role:
            disagreements.append(
                RoleDisagreement(
                    layer_id=lid, human_role=override.role, machine_role=machine_role,
                    human_assertion=human_assertion, machine_evidence=machine_evidence,
                )
            )
            notes.append(
                f"layer {lid}: human annotation {override.role} disagrees with "
                f"machine inference {machine_role}; human role is reported, "
                "machine evidence is kept in the entry and the disagreement finding"
            )
    return disagreements


def identify_layer_roles(
    pcb: PcbModel,
    *,
    high_speed_nets: set[str] | None = None,
    analog_nets: set[str] | None = None,
    switching_nets: set[str] | None = None,
    clock_nets: set[str] | None = None,
    role_overrides: RoleOverrideFile | None = None,
    config: MultilayerConfig | None = None,
) -> LayerRoleTable:
    """Build the read-only layer-role table for one PCB.

    Net signal classes come from the caller-provided sets (as computed by
    `check_ground_system`); when they are not provided, signal nets fall
    back to GENERAL with an explicit note. GND/POWER net roles come from
    the `power_graph` name patterns, matching the existing checkers.

    `role_overrides` (optional, limitations chunk 1): human annotations
    loaded by `role_overrides.load_role_overrides`. An annotated layer's
    reported role is the human role; machine inference still runs and any
    disagreement is emitted in `table.role_disagreements`. With
    `role_overrides=None` the output is identical to the Phase 2/3 baseline.

    `config` (optional, Phase 4): a `MultilayerConfig` whose
    role thresholds drive `_decide_role`. With `config=None` the module
    constants apply, so the output is identical to the Phase 2/3
    baseline.
    """
    stackup = pcb.stackup if isinstance(pcb.stackup, Stackup) else Stackup()
    notes: list[str] = []
    if stackup.completeness == "unknown":
        notes.append("stackup unknown: no LAYER_PHYS records; declared layer list unavailable")
    elif stackup.completeness == "incomplete":
        notes.append(f"stackup incomplete: {'; '.join(stackup.missing)}")

    bbox = _board_bbox(pcb)
    if bbox is None:
        board_area, diagonal = 0.0, 0.0
        notes.append("board area unknown: no outline and no track/component bbox")
    else:
        board_area = (bbox[2] - bbox[0]) * (bbox[3] - bbox[1])
        diagonal = math.hypot(bbox[2] - bbox[0], bbox[3] - bbox[1])

    declared = stackup.copper_layers if stackup.completeness != "unknown" else None
    declared_set = set(declared) if declared is not None else set()
    usage_layers = {
        lid
        for lid in ({pour.layer_id for pour in pcb.pours} | {seg.layer_id for seg in pcb.tracks})
        if _is_copper_layer(lid)
    }
    if declared is None:
        notes.append("declared copper layers derived from usage (tracks/pours), not from the stackup")
        extra = {lid for lid in pcb.active_copper_layers if _is_copper_layer(lid)}
    else:
        extra = set()
    table_layers = sorted(declared_set | usage_layers | extra)
    for lid in sorted(usage_layers - declared_set):
        if declared is not None:
            notes.append(f"layer {lid} is used by tracks/pours but is not in the declared stackup")

    layers: dict[int, LayerRoleEntry] = {}
    # Phase 4 config separation: thresholds come from the config when one
    # is given, else the module constants (identical values).
    role_thresholds: dict[str, float] | None = None
    if config is not None:
        role_thresholds = {
            "pour_significant_frac": config.pour_significant_frac,
            "pour_dominant_share": config.pour_dominant_share,
            "power_single_net_share": config.power_single_net_share,
            "connected_frac": config.connected_frac,
            "pour_present_frac": config.pour_present_frac,
        }
    for lid in table_layers:
        stats = _layer_stats(pcb, lid)
        role, role_notes = _decide_role(
            layer_id=lid, declared=lid in declared_set, stats=stats,
            board_area_mil2=board_area, diagonal_mil=diagonal,
            role_thresholds=role_thresholds,
        )
        evidence: dict[str, Any] = {
            "pour_by_net": {
                net: {
                    "area_frac_of_board": round(net_stat["area_mil2"] / board_area, 4) if board_area > 0 else 0.0,
                    "area_mil2": round(net_stat["area_mil2"], 1),
                    "largest_component_frac": round(net_stat["largest_component_frac"], 3),
                    "n_regions": net_stat["n_regions"],
                    "n_components": net_stat["n_components"],
                }
                for net, net_stat in sorted(stats["pours"].items())
            },
            "fill_source": stats["fill_source"],
            "track_segments": stats["track_segments"],
            "track_length_mm": round(stats["track_length_mm"], 1),
            "track_nets": stats["track_nets"],
            "top_track_nets": stats["top_track_nets"],
            # §13 trace-width evidence (read-only; never a decision input).
            "track_width_by_class": stats["track_width_by_class"],
            "max_power_trace_mm": stats["max_power_trace_mm"],
            "board_area_mil2": round(board_area, 1),
            "board_diagonal_mm": round(diagonal * MIL_TO_MM, 1),
            "routing_significant": bool(
                stats["track_segments"] > 0 and diagonal > 0 and stats["track_length_mil"] >= diagonal
            ),
            "declared_in_stackup": lid in declared_set,
        }
        if role_notes:
            evidence["notes"] = role_notes
        if lid in pcb.layers:
            if pcb.layers[lid].get("layerType") is not None:
                evidence["layer_type"] = pcb.layers[lid]["layerType"]
            if pcb.layers[lid].get("layerName") is not None:
                evidence["layer_name"] = pcb.layers[lid]["layerName"]
        layers[lid] = LayerRoleEntry(
            layer_id=lid, role=role,
            confidence="unknown" if role == "UNKNOWN" else "derived",
            evidence=evidence, sources=["LAYER_PHYS", "LAYER", "POUR", "POURED", "LINE", "ARC"],
        )

    # Human annotations (limitations chunk 1): applied AFTER the machine
    # inference above, BEFORE the reference map below, so the map reads the
    # reported (human) roles. Machine evidence is untouched.
    disagreements: list[RoleDisagreement] = []
    if role_overrides is not None and len(role_overrides) > 0:
        disagreements = _apply_role_overrides(layers, role_overrides, stackup, notes)

    all_nets = sorted(
        set(pcb.nets)
        | {seg.net_name for seg in pcb.tracks if seg.net_name}
        | {pour.net_name for pour in pcb.pours if pour.net_name}
    )
    sets_provided = not (
        high_speed_nets is None and analog_nets is None and switching_nets is None and clock_nets is None
    )
    net_roles: dict[str, NetRoleEntry] = {}
    for net in all_nets:
        if _is_ground_net(net):
            net_roles[net] = NetRoleEntry(net, "GROUND", "power_graph.GND_NET_RE name pattern")
        elif _is_power_net(net):
            net_roles[net] = NetRoleEntry(net, "POWER", _power_evidence(net))
        else:
            sig_cls = _classify_signal(
                net, high_speed_nets=high_speed_nets or set(), analog_nets=analog_nets or set(),
                switching_nets=switching_nets or set(), clock_nets=clock_nets or set(),
            )
            note = "split_plane_audit._classify_signal"
            if not sets_provided:
                note += " (signal-class sets not provided; HIGH_SPEED/SWITCHING/ANALOG/CLOCK may be missed)"
            net_roles[net] = NetRoleEntry(net, sig_cls, note)

    ordered_copper = list(declared) if declared is not None else list(pcb.active_copper_layers)
    if not ordered_copper:
        ordered_copper = sorted(usage_layers, key=lambda lid: (lid != 1, lid == 2, lid))
    track_layers = {seg.layer_id for seg in pcb.tracks if seg.net_name and _is_copper_layer(seg.layer_id)}
    ref_map = _reference_map(stackup, ordered_copper, layers, track_layers)

    return LayerRoleTable(
        board_title=pcb.title, stackup_status=stackup.completeness,
        declared_copper_layers=declared, layers=layers, net_roles=net_roles,
        reference_map=ref_map, notes=notes, role_disagreements=disagreements,
    )
