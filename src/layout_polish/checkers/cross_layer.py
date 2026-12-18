"""Cross-layer net topology (Phase 3 of the multilayer upgrade, prompt §四).

Read-only: builds the via-span table and the structured "layer-change event"
stream for one PCB. No checker consumes this module yet, and no M1–M5
judgement semantics change here.

Connectivity rule (the one thing this module must get right)
------------------------------------------------------------
A via connects to a copper layer **iff a same-net track endpoint coincides
with the via centre, or a same-net track passes through the via centre**
(both within ``ENDPOINT_TOL_MIL`` = 1 mil, i.e. float-rounding tolerance).
That is how EasyEDA files represent a connection: routing snaps track
endpoints to via centres, and the project's own polyline stitching
(``copper_index._pt_key``) keys on exact coordinates.

What is deliberately NOT used:

- The ``power_graph`` / ``diff_pair`` radius tolerance (endpoint within
  ``via_radius + track_half_width``). Measured on the Lin Hai main board it
  over-counts layer-change vias 96 vs 85: the 11 extras are all wide power
  traces (4V5/F5V, 2.0 mm) whose endpoints merely end 2–50 mil from a via
  centre, or tracks ending near a via without snapping to it. A via 1.2 mil
  clear of a track's edge is not connected to that track.
- Spatial overlap / layer range. A via passing through a layer does NOT mean
  it connects to that layer's copper: only layers with a coincident track
  endpoint count as connected. Layers the via physically spans but does not
  connect to are listed per event as ``layers_spanned`` with an explicit note.
- Pour contact. Whether a via sits inside a same-net pour's filled region is
  geometric evidence, not net-graph connectivity, and is NOT used for event
  emission. Consequence, recorded honestly: stitching vias that join planes
  without any track (e.g. 285/297 vias on the Lin Hai power board) appear as
  "no track connection established", not as layer-change events. Modelling
  via-to-pour contact is a later phase.
- Pour contact (limitations chunk 2, item 3). Whether a via sits inside a
  same-net pour's filled region IS now modelled, per spanned layer, as
  ``ViaSpan.pour_contacts`` — but it remains geometric evidence, not
  net-graph connectivity: it never creates a layer-change event and never
  adds a connected layer (prompt §四). The test is the via *centre* inside
  the pour's filled region (``CopperLayerIndex.net_at_point``); a centre in
  a clearance hole or under another net's pour is "no-contact", and a layer
  with no pour data at all is "unknown", never guessed. This is the missing
  piece for the prompt §4 rule "a via passing through a layer does not mean
  it connects to that layer's copper": the stitching vias on the Lin Hai
  power board (285/297 with no track connection) mostly DO contact the GND
  pour on L1/L2 — geometrically — while still emitting no track event.

Via span / type
---------------
The file never states a via's start/end layers. ``viaType`` (``"NORMAL"`` /
``"SUTURE"`` in every real board checked so far) is only the file's own word
for the via; the span of a NORMAL/SUTURE via is therefore recorded as
``assumed_through_hole`` — an explicit assumption, never a declared fact.
``unusedInnerLayers`` is retained but its semantics are unvalidated: no
blind/buried via instance exists in any real board checked so far (900 vias
across the 3 two-layer samples + the 5 Lin Hai boards: all NORMAL/SUTURE,
``unusedInnerLayers`` all empty), so a BLIND/BURIED span cannot be validated
from file data and is reported as ``unknown``.

Limitations item 6 (synthetic blind/buried records): where the record
states a span through ``unusedInnerLayers`` (span = copper layers minus
the unused ones, ``span_basis="unused_inner_layers"``), that stated span
is recorded verbatim — never widened to an assumed through-hole. Where
the record states nothing, the span stays ``unknown`` and no pour
contacts are judged. Track coincidence is direct evidence and is still
honoured: if a track coincides with the via on a layer outside its
stated span, the layer-change event is emitted from the track evidence
and the contradiction is recorded as a note on the ``ViaSpan``.
Real-board validation of these semantics remains impossible until a
board with a real BLIND/BURIED via is available.

Limitations item 8 (KiCad, `ViaItem.declared_layers`): a KiCad via's
`(layers ...)` list DOES state its start/end layers, so the adapter
fills `declared_layers` with the contiguous copper range between them
and `via_span` records `span_basis="declared_layers"` -- a declared
fact, not an assumption. This branch is unreachable for EDA-loaded
vias (`declared_layers` is always empty there), so the paragraph above
still describes every EDA board exactly.

Support range (limitations item 7)
-----------------------------------
The multilayer audit scope covers 2/4/6/8 copper layers (user decision
2026-12-10; 16 layers explicitly out). ``layer_count_support`` reports
any other count as "not-supported": above 8 layers the board exceeds
the cap, odd counts (1/3/5/7/9) are non-standard stackups outside the
JLCPCB template set, and zero known copper layers cannot be judged at
all. The topology is still built for such boards — the flag (plus a
note) is the downgrade, and consumers must check ``support_status``
before treating the output as a supported-board audit. 6/8-layer
boards are verified against the JLCPCB templates JLC06161H-3313 and
JLC08161H-3313 (RESEARCH.md §4.2/§4.3) on synthetic boards only: no
real 6/8-layer board has been engine-tested yet (the identified
candidates are KiCad and need the KiCad parser, item 8).

Reference-plane change
-----------------------
Per event, the reference plane(s) of the from-layer and the to-layer are
taken from the Phase 2 role table (``layer_roles.reference_map``: adjacent
copper layers in ``zIndex`` order). ``reference_plane_change`` is ``"yes"``
when the two reference-layer sets differ, ``"no"`` when identical, and
``"unknown"`` when the role table has no reference entry for either layer
(stackup unknown, or a layer with no tracks). Roles are reported alongside
so the flag is auditable; no risk judgement is made here. Note the
structural limit (limitations item 5): adjacent-layer reference sets of
two distinct layers in a linear stack are always different — except on a
3-copper-layer board, where both outer layers reference the single inner
plane. So ``"no"`` via a *derived* role table is reachable exactly there;
on 4+ layer boards every real event is ``"yes"`` (86/86 on the Lin Hai
main board), and the ``"no"`` comparison logic itself is covered by a
hand-built-table unit test as well.
Traversal direction (limitations chunk 2, item 4)
------------------------------------------------
A layer-change event is stored in physical shallow -> deep order and says
nothing about which end the signal comes from. This module reconstructs
the direction *relative to a source pad* where the data supports it, and
reports "unknown" everywhere else — never guessed:

- A net's source is its component pad(s). When a net has exactly one
  distinct pad location (one (x, y), any layer — a through-hole pad on two
  layers is still one location), that pad is the source. When a net has
  zero or several pad locations, there is no unique source and the
  direction stays "unknown" — unless the caller designates one explicitly
  via ``source_pads={net: (x, y)}``.
- From the source, Dijkstra over the net's own copper graph (track
  segments and arc chords weighted by length; vias as zero-weight edges
  between their track-connected layers) gives the distance to each side
  of every layer-change via — measured with that via's own edges removed,
  so the via cannot trivially equalise its two sides. The side reached
  first is the traversal origin: ``traversal_direction`` reads e.g.
  ``"1->16"``. A side reachable only *through* the via itself counts as
  farther than the side reached without it. Equal distances, or both
  sides unreachable from the source, degrade to "unknown" with the reason
  in ``direction_basis``.

What this is NOT: it is source-relative ordering along copper, not
schematic signal flow. It cannot tell a driver from a receiver, and a net
whose routing forms a loop or a branch with equal-length paths to both
sides of a via is honestly "unknown". The USB DP/DM nets each have two
pads (CN3 and the MCU), so without a designated source their direction is
"unknown"; designating the CN3 pad reproduces Top -> Inner2 -> Top.
"""

from __future__ import annotations

import heapq
import math
from dataclasses import dataclass, field
from typing import Any

from layout_polish.board_context import get_copper_index
from layout_polish.checkers.copper_index import CopperLayerIndex
from layout_polish.checkers.layer_roles import LayerRoleTable, identify_layer_roles
from layout_polish.checkers.multilayer_config import MultilayerConfig
from layout_polish.parser.eprj3_loader import PcbModel, ViaItem

__all__ = [
    "ENDPOINT_TOL_MIL",
    "VIA_TYPE_NOTE",
    "SUPPORTED_COPPER_LAYER_COUNTS",
    "MAX_SUPPORTED_COPPER_LAYERS",
    "layer_count_support",
    "ViaSpan",
    "ViaPourContact",
    "LayerChangeEvent",
    "CrossLayerTopology",
    "classify_via_type",
    "via_span",
    "connected_layers",
    "build_cross_layer_topology",
    "reconstruct_event_directions",
]

#: Track-endpoint / on-track coincidence tolerance (mil). EDA routing snaps
#: track endpoints exactly to via centres; 1 mil absorbs float rounding only.
ENDPOINT_TOL_MIL = 1.0

#: Evidence statement about blind/buried via semantics (see module docstring).
VIA_TYPE_NOTE = (
    "Blind/buried via field semantics cannot be validated from file data: "
    "no blind/buried via instance exists in any real board checked so far "
    "(900 vias across the 3 two-layer samples + the 5 Lin Hai boards: all "
    "NORMAL/SUTURE, unusedInnerLayers all empty)."
)

#: Copper-layer counts the multilayer audit scope covers (user decision
#: 2026-12-10: 4-8 layers; 2-layer is the legacy baseline; 16 layers is
#: explicitly out). Counts outside this set are non-standard stackups or
#: beyond the cap and are reported "not-supported", never analysed as if
#: they were supported (limitations item 7).
SUPPORTED_COPPER_LAYER_COUNTS = frozenset({2, 4, 6, 8})
MAX_SUPPORTED_COPPER_LAYERS = 8


def layer_count_support(
    n_copper_layers: int,
    config: MultilayerConfig | None = None,
) -> tuple[str, str]:
    """Support status + reason for a board with `n_copper_layers` copper layers.

    Returns ("supported", reason) for 2/4/6/8 layers and ("not-supported",
    reason) otherwise. A board with no known copper layers cannot be
    judged at all; anything above 8 layers exceeds the cap; odd counts
    (1/3/5/7/9) are non-standard stackups outside the JLCPCB template set.
    The topology is still built for such boards — the flag is the
    downgrade, and consumers must check it before treating the output as
    a supported-board audit.

    `config` (Phase 4): a `MultilayerConfig` overriding the supported set
    / cap; with ``None`` the module constants apply (identical values).
    """
    cfg = config if config is not None else None
    supported = cfg.supported_copper_layer_counts if cfg is not None else SUPPORTED_COPPER_LAYER_COUNTS
    max_layers = cfg.max_supported_copper_layers if cfg is not None else MAX_SUPPORTED_COPPER_LAYERS
    scope = "/".join(str(c) for c in sorted(supported))
    if n_copper_layers in supported:
        return (
            "supported",
            f"{n_copper_layers}-layer board is within the supported "
            f"{scope}-layer scope",
        )
    if n_copper_layers <= 0:
        return (
            "not-supported",
            "no copper layers known; layer count cannot be judged",
        )
    if n_copper_layers > max_layers:
        return (
            "not-supported",
            f"{n_copper_layers} copper layers exceeds the {max_layers}-layer cap "
            "(user scope 2026-12-10); not supported, cannot be judged as "
            "a supported board",
        )
    return (
        "not-supported",
        f"{n_copper_layers} copper layers is outside the supported "
        f"{scope}-layer set (non-standard stackup); not supported, "
        "cannot be judged as a supported board",
    )

#: `viaType` raw values seen in real files, mapped to the class this module
#: reports. Anything else (including a missing value) is "unknown".
_VIA_TYPE_CLASSES = {
    "NORMAL": "through",
    "SUTURE": "suture",
    "BLIND": "blind",
    "BURIED": "buried",
    # KiCad microvias are blind by construction (outer-to-first-inner).
    "MICRO": "blind",
}


def classify_via_type(via_type_raw: str) -> str:
    """Map the file's raw ``viaType`` word to a type class (never guessed).

    ``"NORMAL"`` -> ``"through"`` and ``"SUTURE"`` -> ``"suture"`` repeat the
    file's own label; the *span* of such a via is still only an assumption
    (see :func:`via_span`). Missing or unrecognised values -> ``"unknown"``.
    """
    return _VIA_TYPE_CLASSES.get((via_type_raw or "").strip().upper(), "unknown")


def _point_on_segment(
    px: float, py: float,
    x1: float, y1: float, x2: float, y2: float,
    tol: float,
) -> bool:
    """True when point (px, py) lies on segment (x1,y1)-(x2,y2) within `tol`."""
    dx, dy = x2 - x1, y2 - y1
    seg_len2 = dx * dx + dy * dy
    if seg_len2 <= 0.0:
        return math.hypot(px - x1, py - y1) <= tol
    t = ((px - x1) * dx + (py - y1) * dy) / seg_len2
    t = max(0.0, min(1.0, t))
    cx, cy = x1 + t * dx, y1 + t * dy
    return math.hypot(px - cx, py - cy) <= tol


def connected_layers(pcb: PcbModel, via: ViaItem) -> list[int]:
    """Copper layers the via actually connects to, by track coincidence.

    A layer counts iff a same-net track endpoint coincides with the via
    centre, or a same-net track passes through the via centre (both within
    ``ENDPOINT_TOL_MIL``). Arcs are checked at their discretised points.
    The returned layers are sorted by the board's physical copper order
    (stackup ``zIndex`` order when known, else ``active_copper_layers``).
    A via passing through a layer without a coincident track is NOT listed.
    """
    found: set[int] = set()
    for seg in pcb.tracks:
        if seg.net_name != via.net_name or seg.layer_id in found:
            continue
        if (
            math.hypot(seg.x1 - via.x, seg.y1 - via.y) <= ENDPOINT_TOL_MIL
            or math.hypot(seg.x2 - via.x, seg.y2 - via.y) <= ENDPOINT_TOL_MIL
            or _point_on_segment(via.x, via.y, seg.x1, seg.y1, seg.x2, seg.y2, ENDPOINT_TOL_MIL)
        ):
            found.add(seg.layer_id)
    for arc in pcb.arcs:
        if arc.net_name != via.net_name or arc.layer_id in found:
            continue
        pts = list(arc.points) if getattr(arc, "points", None) else [
            (arc.start_x, arc.start_y), (arc.end_x, arc.end_y),
        ]
        for px, py in pts:
            if math.hypot(px - via.x, py - via.y) <= ENDPOINT_TOL_MIL:
                found.add(arc.layer_id)
                break
    order = _ordered_copper_layers(pcb)[0]
    position = {lid: i for i, lid in enumerate(order)}
    return sorted(found, key=lambda lid: (position.get(lid, len(order)), lid))


def _ordered_copper_layers(pcb: PcbModel) -> tuple[list[int], str]:
    """Physical copper order + where it came from (never guessed silently)."""
    stackup = getattr(pcb, "stackup", None)
    if stackup is not None and getattr(stackup, "completeness", "unknown") != "unknown":
        if stackup.copper_layers:
            return list(stackup.copper_layers), "stackup (zIndex order)"
    if pcb.active_copper_layers:
        return list(pcb.active_copper_layers), "active_copper_layers (layerId order)"
    used = sorted({seg.layer_id for seg in pcb.tracks} | {p.layer_id for p in pcb.pours})
    return used, "usage-derived (layerId order)"


@dataclass
class ViaPourContact:
    """Geometric pour evidence for one via on one spanned layer.

    ``status`` is ``"contact"`` when the via centre lies inside a filled
    region of a same-net pour on this layer, ``"no-contact"`` when pour data
    exists on the layer but the centre is not inside a same-net pour, and
    ``"unknown"`` when the layer carries no usable pour data at all. This
    is geometric evidence only: it is NOT net-graph connectivity and never
    creates a layer-change event or adds a connected layer (prompt §四).
    ``pour_net`` names the pour covering the centre when one does — a
    different net's pour (or a clearance hole, i.e. no pour) means
    "no-contact". The test is the via *centre* only: a centre inside a
    clearance hole whose pad rim touches pour is reported "no-contact"
    (documented limit, not a silent pass).
    """

    layer_id: int
    status: str  # "contact" | "no-contact" | "unknown"
    pour_net: str | None = None
    evidence: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id, "status": self.status,
            "pour_net": self.pour_net, "evidence": self.evidence,
        }


class _PourContactLookup:
    """Lazily built per-layer CopperLayerIndex for via-to-pour contact.

    One index per copper layer, built on first use and reused for every via
    on the board. A layer with no pour records (or pour records that decode
    to no regions) yields "unknown" for every via on it — never guessed.
    """

    def __init__(self, pcb: PcbModel) -> None:
        self._pcb = pcb
        self._indices: dict[int, CopperLayerIndex | None] = {}
        self._geometry_kind: dict[int, str] = {}

    def _index_for(self, layer_id: int) -> CopperLayerIndex | None:
        if layer_id not in self._indices:
            pours = [p for p in self._pcb.pours if p.layer_id == layer_id]
            if not pours:
                self._indices[layer_id] = None
                self._geometry_kind[layer_id] = "no pour data"
            else:
                index = get_copper_index(self._pcb, layer_id)
                if not index.regions:
                    # Pour records exist but decode to no usable geometry.
                    self._indices[layer_id] = None
                    self._geometry_kind[layer_id] = (
                        "pour records exist but decode to no regions"
                    )
                else:
                    self._indices[layer_id] = index
                    self._geometry_kind[layer_id] = (
                        "filled-region geometry"
                        if any(p.filled_regions for p in pours)
                        else "pour outline geometry (no filled regions decoded)"
                    )
        return self._indices[layer_id]

    def contact(self, via: ViaItem, layer_id: int) -> ViaPourContact:
        index = self._index_for(layer_id)
        if index is None:
            return ViaPourContact(
                layer_id, "unknown", None,
                f"no usable pour data on layer {layer_id} "
                f"({self._geometry_kind[layer_id]}); contact cannot be judged",
            )
        kind = self._geometry_kind[layer_id]
        net = index.net_at_point(via.x, via.y)
        where = f"via centre ({via.x:.2f}, {via.y:.2f}) on L{layer_id} ({kind})"
        if net == via.net_name:
            return ViaPourContact(
                layer_id, "contact", net,
                f"{where} inside same-net {net} pour",
            )
        if net is None:
            return ViaPourContact(
                layer_id, "no-contact", None,
                f"{where} inside no pour (clearance hole or empty area)",
            )
        return ViaPourContact(
            layer_id, "no-contact", net,
            f"{where} inside {net} pour, not {via.net_name}",
        )


@dataclass
class ViaSpan:
    """One via's type, span, and actually-connected layers."""

    via_id: str
    net: str
    x: float
    y: float
    via_type_raw: str
    type_class: str  # "through" | "suture" | "blind" | "buried" | "unknown"
    span_layers: list[int] | None  # None when the span cannot be established
    span_basis: str  # "assumed_through_hole" | "unused_inner_layers" | "declared_layers" | "unknown"
    unused_inner_layers: list[int] = field(default_factory=list)
    connected_layers: list[int] = field(default_factory=list)
    # Per spanned layer, geometric via-to-pour contact (item 3). Empty when
    # the span is unknown (no spanned layers to judge). Geometric evidence
    # only — never net-graph connectivity, never an event.
    pour_contacts: list[ViaPourContact] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "via_id": self.via_id, "net": self.net, "x": self.x, "y": self.y,
            "via_type_raw": self.via_type_raw, "type_class": self.type_class,
            "span_layers": self.span_layers, "span_basis": self.span_basis,
            "unused_inner_layers": list(self.unused_inner_layers),
            "connected_layers": list(self.connected_layers),
            "pour_contacts": [c.to_dict() for c in self.pour_contacts],
            "notes": list(self.notes),
        }


def via_span(via: ViaItem, copper_layers: list[int]) -> ViaSpan:
    """Classify one via and determine its span (assumption labelled as such)."""
    type_class = classify_via_type(via.via_type)
    unused = sorted(set(via.unused_inner_layers or []))
    notes: list[str] = []
    declared = getattr(via, "declared_layers", None) or []
    if declared and copper_layers:
        # Limitations item 8 (KiCad): the file states the via's start/end
        # layers, so the span is declared, not assumed. This branch is
        # unreachable for EDA-loaded vias (declared_layers is always empty
        # there), so existing span behaviour is unchanged.
        span = [lid for lid in copper_layers if lid in set(declared)]
        if not span:
            span, basis = None, "unknown"
            notes.append("declared via layers name no known copper layer; span unknown")
        else:
            basis = "declared_layers"
            notes.append("span declared by the file's via layer list, not assumed")
        return ViaSpan(
            via_id=via.via_id, net=via.net_name, x=via.x, y=via.y,
            via_type_raw=via.via_type, type_class=type_class,
            span_layers=span, span_basis=basis,
            unused_inner_layers=unused, connected_layers=[],
            notes=notes,
        )
    if not copper_layers:
        span, basis = None, "unknown"
        notes.append("no copper layers known for this board; span unknown")
    elif type_class in ("through", "suture"):
        if unused:
            span = [lid for lid in copper_layers if lid not in set(unused)]
            basis = "unused_inner_layers"
            notes.append(
                "span excludes unusedInnerLayers; field semantics unvalidated "
                "(no blind/buried via instance in any real board checked so far)"
            )
        else:
            span, basis = list(copper_layers), "assumed_through_hole"
            notes.append(
                "file states no start/end layers; span is ASSUMED through-hole "
                "from the viaType label, not declared"
            )
    elif type_class in ("blind", "buried"):
        if unused:
            span = [lid for lid in copper_layers if lid not in set(unused)]
            basis = "unused_inner_layers"
            notes.append(
                "span from unusedInnerLayers only; blind/buried start/end "
                "layers are not in the file and the field semantics are "
                "unvalidated (no real instance)"
            )
        else:
            span, basis = None, "unknown"
            notes.append(
                f"{type_class} via but the file carries no start/end layers "
                "and unusedInnerLayers is empty; span unknown"
            )
    else:
        span, basis = None, "unknown"
        notes.append("viaType missing or unrecognised; via type and span unknown")
    if type_class in ("blind", "buried"):
        notes.append(VIA_TYPE_NOTE)
    return ViaSpan(
        via_id=via.via_id, net=via.net_name, x=via.x, y=via.y,
        via_type_raw=via.via_type, type_class=type_class,
        span_layers=span, span_basis=basis,
        unused_inner_layers=unused, connected_layers=[],
        notes=notes,
    )


@dataclass
class LayerChangeEvent:
    """One net changing copper layer at one via (structured M6c input)."""

    net: str
    via_id: str
    x: float
    y: float
    from_layer: int
    to_layer: int
    from_role: str  # Phase 2 LayerRoleTable role, or "UNKNOWN"
    to_role: str
    reference_plane_change: str  # "yes" | "no" | "unknown"
    reference_before: list[int] = field(default_factory=list)
    reference_after: list[int] = field(default_factory=list)
    layers_spanned: list[int] = field(default_factory=list)
    span_basis: str = "assumed_through_hole"
    # Traversal direction relative to the net's source pad (item 4):
    # "{nearer_layer}->{farther_layer}" (e.g. "1->16"), or "unknown".
    # Source-relative ordering along copper, NOT schematic signal flow.
    traversal_direction: str = "unknown"
    # Method / limit note: how the direction was (or was not) determined.
    direction_basis: str = ""
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "net": self.net, "via_id": self.via_id, "x": self.x, "y": self.y,
            "from_layer": self.from_layer, "to_layer": self.to_layer,
            "from_role": self.from_role, "to_role": self.to_role,
            "reference_plane_change": self.reference_plane_change,
            "reference_before": list(self.reference_before),
            "reference_after": list(self.reference_after),
            "layers_spanned": list(self.layers_spanned),
            "span_basis": self.span_basis,
            "traversal_direction": self.traversal_direction,
            "direction_basis": self.direction_basis,
            "notes": list(self.notes),
        }


@dataclass
class CrossLayerTopology:
    """Read-only cross-layer topology of one PCB."""

    board_title: str
    ordered_copper_layers: list[int]
    layer_order_basis: str
    # Support range (limitations item 7): "supported" for 2/4/6/8 copper
    # layers, "not-supported" otherwise (see layer_count_support). The
    # topology is still built for unsupported boards — the flag is the
    # downgrade, and consumers must check it before treating the output
    # as a supported-board audit.
    support_status: str = "supported"
    support_note: str = ""
    via_spans: list[ViaSpan] = field(default_factory=list)
    events: list[LayerChangeEvent] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "board_title": self.board_title,
            "ordered_copper_layers": list(self.ordered_copper_layers),
            "layer_order_basis": self.layer_order_basis,
            "support_status": self.support_status,
            "support_note": self.support_note,
            "via_spans": [v.to_dict() for v in self.via_spans],
            "events": [e.to_dict() for e in self.events],
            "summary": dict(self.summary),
            "notes": list(self.notes),
        }


def _reference_change(
    role_table: LayerRoleTable, from_layer: int, to_layer: int,
) -> tuple[str, list[int], list[int]]:
    """Compare the reference-plane layer sets of two layers.

    Returns (flag, ref_before, ref_after); flag is "yes" when the sets
    differ, "no" when identical, "unknown" when the role table has no
    reference entry for either layer.
    """
    refs_before = role_table.reference_map.get(from_layer) or []
    refs_after = role_table.reference_map.get(to_layer) or []
    before = [r["layer_id"] for r in refs_before]
    after = [r["layer_id"] for r in refs_after]
    if not before or not after:
        return "unknown", before, after
    return ("no" if set(before) == set(after) else "yes"), before, after


def _node_key(x: float, y: float, layer_id: int) -> tuple[float, float, int]:
    """Graph node key: coordinates rounded to 0.001 mil (float noise only).

    Track endpoints in EDA files snap exactly to via centres and pad
    centres (Phase 3: exact coincidence is the connectivity rule), so no
    tolerance clustering is applied here — a 0.5 mil offset is a different
    node, and a direction that depends on it is honestly "unknown".
    """
    return (round(x, 3), round(y, 3), layer_id)


def _net_pad_centres(pcb: PcbModel, net: str) -> dict[tuple[float, float], str]:
    """Distinct component-pad centres of `net` -> "DESIGNATOR.PAD" label.

    One (x, y) is one source location even if the pad exists on several
    layers (through-hole pad); the label is the first pad found there.
    """
    centres: dict[tuple[float, float], str] = {}
    for comp in pcb.components.values():
        for pad in comp.pads:
            if pad.net_name != net:
                continue
            key = (round(pad.x, 3), round(pad.y, 3))
            if key not in centres:
                centres[key] = f"{pad.designator}.{pad.pad_num}"
    return centres


def _net_track_graph(
    pcb: PcbModel, net: str, connected_by_via: dict[str, list[int]],
) -> dict[
    tuple[float, float, int],
    list[tuple[tuple[float, float, int], float, str | None]],
]:
    """Undirected copper graph of one net: nodes are (x, y, layer) points.

    Edges: track segments and arc chords (weighted by copper length) plus
    zero-weight via edges between a via's track-connected layers at its
    centre. Each adjacency entry carries the via id that owns the edge
    (``None`` for track/arc edges) so direction reconstruction can exclude
    one via's own edges. Pour contact is deliberately NOT an edge: it is
    geometric evidence, not net-graph connectivity.
    """
    graph: dict[
        tuple[float, float, int],
        list[tuple[tuple[float, float, int], float, str | None]],
    ] = {}

    def add_edge(a, b, weight: float, via_id: str | None = None) -> None:
        if a == b:
            return
        graph.setdefault(a, []).append((b, weight, via_id))
        graph.setdefault(b, []).append((a, weight, via_id))

    for seg in pcb.tracks:
        if seg.net_name != net:
            continue
        add_edge(
            _node_key(seg.x1, seg.y1, seg.layer_id),
            _node_key(seg.x2, seg.y2, seg.layer_id),
            seg.length,
        )
    for arc in pcb.arcs:
        if arc.net_name != net:
            continue
        pts = list(arc.points) if getattr(arc, "points", None) else [
            (arc.start_x, arc.start_y), (arc.end_x, arc.end_y),
        ]
        for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
            add_edge(
                _node_key(x1, y1, arc.layer_id),
                _node_key(x2, y2, arc.layer_id),
                math.hypot(x2 - x1, y2 - y1),
            )
    for via in pcb.vias:
        if via.net_name != net:
            continue
        layers = connected_by_via.get(via.via_id, [])
        for i, a in enumerate(layers):
            for b in layers[i + 1:]:
                add_edge(
                    _node_key(via.x, via.y, a),
                    _node_key(via.x, via.y, b),
                    0.0,
                    via.via_id,
                )
    return graph


def _dijkstra(
    graph: dict[
        tuple[float, float, int],
        list[tuple[tuple[float, float, int], float, str | None]],
    ],
    sources: list[tuple[float, float, int]],
    *,
    blocked_via: str | None = None,
) -> dict[tuple[float, float, int], float]:
    """Shortest copper distance from any source node (Dijkstra, mil).

    Edges owned by ``blocked_via`` are excluded: when judging one via's
    traversal direction, that via's own edges must not carry the signal
    across it, or both sides would always read equidistant.
    """
    dist: dict[tuple[float, float, int], float] = {}
    heap: list[tuple[float, tuple[float, float, int]]] = []
    for node in sources:
        if node in graph and node not in dist:
            dist[node] = 0.0
            heapq.heappush(heap, (0.0, node))
    while heap:
        d, node = heapq.heappop(heap)
        if d > dist.get(node, math.inf):
            continue
        for neighbour, weight, via_id in graph.get(node, ()):
            if blocked_via is not None and via_id == blocked_via:
                continue
            nd = d + weight
            if nd < dist.get(neighbour, math.inf) - 1e-9:
                dist[neighbour] = nd
                heapq.heappush(heap, (nd, neighbour))
    return dist


def reconstruct_event_directions(
    pcb: PcbModel,
    events: list[LayerChangeEvent],
    via_spans: list[ViaSpan],
    *,
    source_pads: dict[str, tuple[float, float]] | None = None,
) -> tuple[int, int]:
    """Assign ``traversal_direction`` on events where the data supports it.

    A net's source is its single distinct pad location (auto-detected), or
    a caller-designated pad centre passed as ``source_pads[net] = (x, y)``.
    Nets with zero or several pad locations and no designation stay
    "unknown". Returns (n_known, n_unknown).
    """
    source_pads = source_pads or {}
    connected_by_via = {s.via_id: list(s.connected_layers) for s in via_spans}
    by_net: dict[str, list[LayerChangeEvent]] = {}
    for event in events:
        by_net.setdefault(event.net, []).append(event)
    n_known = 0
    for net, net_events in by_net.items():
        centres = _net_pad_centres(pcb, net)
        designated = source_pads.get(net)
        if designated is not None:
            source_xy = (round(designated[0], 3), round(designated[1], 3))
            source_label = (
                f"designated source pad ({designated[0]:.2f}, {designated[1]:.2f})"
            )
        elif len(centres) == 1:
            source_xy, label = next(iter(centres.items()))
            source_label = f"single pad {label} at ({source_xy[0]:.2f}, {source_xy[1]:.2f})"
        elif not centres:
            for event in net_events:
                event.traversal_direction = "unknown"
                event.direction_basis = (
                    "net has no component pads; no source to order from"
                )
            continue
        else:
            for event in net_events:
                event.traversal_direction = "unknown"
                event.direction_basis = (
                    f"net has {len(centres)} pad locations; no unique source "
                    "(designate one via source_pads to reconstruct direction)"
                )
            continue
        graph = _net_track_graph(pcb, net, connected_by_via)
        sources = [
            node for node in graph
            if (node[0], node[1]) == source_xy
        ]
        if not sources:
            for event in net_events:
                event.traversal_direction = "unknown"
                event.direction_basis = (
                    f"{source_label} touches no track endpoint of this net; "
                    "source is not on the copper graph"
                )
            continue
        # One Dijkstra per via (events sharing a via share it): distances
        # are measured with that via's own edges removed, so the via cannot
        # trivially equalise its two sides.
        dist_by_via: dict[str, dict[tuple[float, float, int], float]] = {}
        for event in net_events:
            if event.via_id not in dist_by_via:
                dist_by_via[event.via_id] = _dijkstra(
                    graph, sources, blocked_via=event.via_id,
                )
            dist = dist_by_via[event.via_id]
            d_from = dist.get(_node_key(event.x, event.y, event.from_layer))
            d_to = dist.get(_node_key(event.x, event.y, event.to_layer))
            if d_from is None and d_to is None:
                event.traversal_direction = "unknown"
                event.direction_basis = (
                    f"{source_label}: neither side of via {event.via_id} is "
                    "reachable from the source along this net's copper"
                )
            elif d_from is None:
                # Reachable only through the via itself: traversal must be
                # to_layer -> from_layer.
                event.traversal_direction = f"{event.to_layer}->{event.from_layer}"
                event.direction_basis = (
                    f"{source_label}: L{event.to_layer} side reached first "
                    f"along copper ({d_to:.2f} mil); L{event.from_layer} side "
                    "reachable only through this via"
                )
                n_known += 1
            elif d_to is None:
                event.traversal_direction = f"{event.from_layer}->{event.to_layer}"
                event.direction_basis = (
                    f"{source_label}: L{event.from_layer} side reached first "
                    f"along copper ({d_from:.2f} mil); L{event.to_layer} side "
                    "reachable only through this via"
                )
                n_known += 1
            elif abs(d_from - d_to) <= 1e-9:
                event.traversal_direction = "unknown"
                event.direction_basis = (
                    f"{source_label}: both sides of via {event.via_id} are "
                    "equidistant from the source; no order can be assigned"
                )
            else:
                nearer, farther = (
                    (event.from_layer, event.to_layer)
                    if d_from < d_to else (event.to_layer, event.from_layer)
                )
                event.traversal_direction = f"{nearer}->{farther}"
                event.direction_basis = (
                    f"{source_label}: L{nearer} side reached first along "
                    f"copper ({min(d_from, d_to):.2f} mil vs "
                    f"{max(d_from, d_to):.2f} mil)"
                )
                n_known += 1
    return n_known, len(events) - n_known


def build_cross_layer_topology(
    pcb: PcbModel,
    *,
    role_table: LayerRoleTable | None = None,
    source_pads: dict[str, tuple[float, float]] | None = None,
    config: MultilayerConfig | None = None,
) -> CrossLayerTopology:
    """Build the read-only cross-layer topology for one PCB.

    `role_table` is the Phase 2 layer-role table; when omitted it is built
    from this PCB (roles feed only the reference-plane-change flag and the
    per-event role labels — never the connectivity itself). `source_pads`
    optionally designates one source pad centre per net, ``{net: (x, y)}``
    in mil, for traversal-direction reconstruction; nets without a unique
    pad and without a designation keep direction "unknown" (see
    :func:`reconstruct_event_directions`).

    `config` (Phase 4): a `MultilayerConfig` driving the support range and
    the role thresholds; with ``None`` the module constants apply.
    """
    ordered, order_basis = _ordered_copper_layers(pcb)
    support_status, support_note = layer_count_support(len(ordered), config)
    if role_table is None:
        role_table = identify_layer_roles(pcb, config=config)
    position = {lid: i for i, lid in enumerate(ordered)}

    via_spans: list[ViaSpan] = []
    events: list[LayerChangeEvent] = []
    n_no_track = 0
    n_single_layer = 0
    pour_lookup = _PourContactLookup(pcb)
    for via in pcb.vias:
        span = via_span(via, ordered)
        connected = connected_layers(pcb, via)
        span.connected_layers = connected
        if span.span_layers is not None:
            # Track coincidence is direct evidence of a connection; when it
            # lands on a layer the record says this via does not span, the
            # two disagree. The event is still emitted from the track
            # evidence (never silently dropped), but the contradiction is
            # recorded on the span instead of being passed over — it matters
            # most for BLIND/BURIED vias, whose stated span is the only
            # span evidence the file carries (limitations item 6).
            outside = [lid for lid in connected if lid not in set(span.span_layers)]
            if outside:
                span.notes.append(
                    "track coincidence on layer(s) "
                    + ", ".join(str(lid) for lid in outside)
                    + " outside the via's stated span "
                    + str(span.span_layers)
                    + f" (span_basis={span.span_basis}); record and track "
                    "evidence disagree — the layer-change event is emitted "
                    "from the track evidence, not from the stated span"
                )
        span.pour_contacts = [
            pour_lookup.contact(via, lid) for lid in (span.span_layers or [])
        ]
        if not connected:
            n_no_track += 1
            contact_layers = [
                c.layer_id for c in span.pour_contacts if c.status == "contact"
            ]
            if contact_layers:
                span.notes.append(
                    "no same-net track endpoint coincides with this via; "
                    "its layer connections cannot be established from track "
                    "data, but geometrically its centre contacts a same-net "
                    "pour on layer(s) "
                    + ", ".join(str(lid) for lid in contact_layers)
                    + " (geometric evidence only, not net-graph connectivity; "
                    "no layer-change event is emitted)"
                )
            else:
                span.notes.append(
                    "no same-net track endpoint coincides with this via; "
                    "its layer connections cannot be established from track "
                    "data, and its centre contacts no same-net pour on any "
                    "spanned layer (see pour_contacts for the per-layer "
                    "geometric evidence)"
                )
        elif len(connected) == 1:
            n_single_layer += 1
        via_spans.append(span)
        for a, b in zip(connected, connected[1:]):
            flag, ref_before, ref_after = _reference_change(role_table, a, b)
            between = [
                lid for lid in ordered
                if position.get(a, -1) < position.get(lid, -1) < position.get(b, len(ordered))
            ] if a in position and b in position else []
            notes: list[str] = []
            if between:
                notes.append(
                    "via passes through layer(s) "
                    + ", ".join(str(lid) for lid in between)
                    + " without connecting there (no coincident track endpoint)"
                )
            if flag == "unknown":
                notes.append(
                    "reference-plane change unknown: role table has no "
                    "reference entry for one of the two layers"
                )
            events.append(LayerChangeEvent(
                net=via.net_name, via_id=via.via_id, x=via.x, y=via.y,
                from_layer=a, to_layer=b,
                from_role=role_table.role_of(a), to_role=role_table.role_of(b),
                reference_plane_change=flag,
                reference_before=ref_before, reference_after=ref_after,
                layers_spanned=between, span_basis=span.span_basis,
                notes=notes,
            ))

    n_change_vias = sum(1 for v in via_spans if len(v.connected_layers) >= 2)
    n_dir_known, n_dir_unknown = reconstruct_event_directions(
        pcb, events, via_spans, source_pads=source_pads,
    )
    summary = {
        "support_status": support_status,
        "n_vias": len(pcb.vias),
        "n_vias_by_type": {
            cls: sum(1 for v in via_spans if v.type_class == cls)
            for cls in ("through", "suture", "blind", "buried", "unknown")
        },
        "n_vias_by_span_basis": {
            basis: sum(1 for v in via_spans if v.span_basis == basis)
            for basis in ("assumed_through_hole", "unused_inner_layers", "declared_layers", "unknown")
        },
        "n_layer_change_vias": n_change_vias,
        "n_layer_change_events": len(events),
        "n_vias_no_track_connection": n_no_track,
        "n_vias_single_layer_track": n_single_layer,
        "n_events_reference_change_yes": sum(1 for e in events if e.reference_plane_change == "yes"),
        "n_events_reference_change_no": sum(1 for e in events if e.reference_plane_change == "no"),
        "n_events_reference_change_unknown": sum(1 for e in events if e.reference_plane_change == "unknown"),
        # Traversal direction (item 4): source-relative ordering only.
        "n_events_direction_known": n_dir_known,
        "n_events_direction_unknown": n_dir_unknown,
        # Via-to-pour contact is geometric evidence only (item 3): counts
        # are per (via, spanned layer); the via-level counts say how many
        # vias touch a same-net pour somewhere, including vias with no
        # track connection at all (plane stitching).
        "n_via_layer_pour_contacts": sum(
            1 for v in via_spans for c in v.pour_contacts if c.status == "contact"
        ),
        "n_via_layer_pour_no_contacts": sum(
            1 for v in via_spans for c in v.pour_contacts if c.status == "no-contact"
        ),
        "n_via_layer_pour_unknown": sum(
            1 for v in via_spans for c in v.pour_contacts if c.status == "unknown"
        ),
        "n_vias_with_pour_contact": sum(
            1 for v in via_spans
            if any(c.status == "contact" for c in v.pour_contacts)
        ),
        "n_vias_no_track_but_pour_contact": sum(
            1 for v in via_spans
            if not v.connected_layers
            and any(c.status == "contact" for c in v.pour_contacts)
        ),
    }
    notes = [
        VIA_TYPE_NOTE,
        "Span basis 'assumed_through_hole' is an assumption, not a file fact: "
        "the file never states a via's start/end layers.",
        "Connectivity is track-endpoint coincidence only (1 mil); a via "
        "passing through a layer is not connected to it without a coincident "
        "track endpoint. Via-to-pour contact is modelled per spanned layer "
        "as geometric evidence only (ViaSpan.pour_contacts: via centre "
        "inside a same-net pour's filled region); it never creates a "
        "layer-change event and never adds a connected layer.",
        "Event traversal direction is source-relative ordering along copper "
        "(single pad of the net, or a caller-designated source pad), not "
        "schematic signal flow; nets without a unique source report "
        "'unknown', never a guessed direction.",
    ]
    if support_status != "supported":
        notes.append(
            f"Support: {support_note} The via spans, pour contacts and "
            "layer-change events above are raw evidence from the file, "
            "not a supported-board audit — do not consume them as one."
        )
    return CrossLayerTopology(
        board_title=pcb.title,
        ordered_copper_layers=ordered,
        layer_order_basis=order_basis,
        support_status=support_status,
        support_note=support_note,
        via_spans=via_spans,
        events=events,
        summary=summary,
        notes=notes,
    )
