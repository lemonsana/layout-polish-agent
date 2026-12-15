"""M4: Differential pair recognizer, copper-graph length/skew & parallel coupling auditor.

Combines naming rules + `.esch2`/LLM semantics with exact copper-graph main-path tracing
(excluding short stubs, including copper `ARC` true arc lengths, and tracing matched series
damping resistors for end-to-end length) plus protocol-tiered Skew thresholds and parallel
coupling/decoupling-split analysis.
"""

from __future__ import annotations

import heapq
import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from layout_polish.common import is_power_or_gnd_net as _is_power_or_gnd_net, pt_key as _pt_key_2d, seg_param as _seg_param_coords
from layout_polish.checkers.diff_profiles import (
    DiffProtocolProfile,
    find_orphan_diff_nets,
    identification_basis,
    net_topology_metrics,
    resolve_profile,
    topology_asymmetry,
)
from layout_polish.checkers.multilayer_config import dispatch_note, resolve_multilayer_context
from layout_polish.optimizers.geometry2d import (
    point_to_segment_distance,
    segment_intersection_point,
    segment_to_pad_distance,
)
from layout_polish.parser.eprj3_loader import ComponentItem, PadWorld, PcbModel, TrackSegment

if TYPE_CHECKING:
    from layout_polish.agent.llm_client import ModelEndpoint
    from layout_polish.agent.semantic import DiffPairSemanticResult, ExcludedAnalogPair
    from layout_polish.parser.esch2_loader import SchematicModel

MIL_TO_MM = 0.0254

PROTOCOL_SKEW_THRESHOLDS_MM: dict[str, float] = {
    "USB_HS": 0.5,
    "USB3": 0.25,
    "HDMI": 0.5,
    "MIPI": 0.5,
    "PCIE": 0.5,
    "LVDS": 1.0,
    "USB": 2.0,
    "USB_FS": 2.0,
    "ETH": 2.0,
    "HIGH_SPEED": 2.0,
    "CAN": 10.0,
    "RS485": 10.0,
}
DEFAULT_SKEW_THRESHOLD_MM = 2.0

PROTOCOL_COUPLING_THRESHOLDS_MM: dict[str, float] = {
    "USB_HS": 1.2,
    "USB3": 1.0,
    "HDMI": 1.2,
    "MIPI": 1.2,
    "PCIE": 1.2,
    "LVDS": 1.2,
    "USB": 1.5,
    "USB_FS": 1.5,
    "ETH": 1.5,
    "HIGH_SPEED": 1.5,
    "CAN": 2.5,
    "RS485": 2.5,
}
DEFAULT_COUPLING_THRESHOLD_MM = 1.5

_HIGH_OHM_RE = re.compile(r"(?:^|[^A-Z0-9])(\d+(?:\.\d+)?)\s*([kKmM])(?:\s*Ω|OHM|R|$|[^A-Z])")
_SHUNT_OR_TP_DES_RE = re.compile(r"^(?:TP|TVS|ESD|D|Z|C|FID|MH|SCREW)\d", re.I)
_USB_HS_NET_RE = re.compile(r"(?:USB[_-]?HS|USBHS|OTG[_-]?HS|HS[_-]?USB|^HS[_-]?D[PM+-])", re.I)


def resolve_skew_threshold_mm(
    protocol: str,
    warn_skew_mm: float | None = None,
    protocol_thresholds_mm: dict[str, float] | None = None,
) -> float:
    """Resolve effective Skew warning threshold (mm) with explicit override > custom table > protocol default."""
    if warn_skew_mm is not None:
        return float(warn_skew_mm)
    proto_u = (protocol or "").strip().upper()
    if protocol_thresholds_mm:
        for k, v in protocol_thresholds_mm.items():
            if k.strip().upper() == proto_u:
                return float(v)
    return PROTOCOL_SKEW_THRESHOLDS_MM.get(proto_u, DEFAULT_SKEW_THRESHOLD_MM)


def skew_threshold_source(
    protocol: str,
    warn_skew_mm: float | None = None,
    protocol_thresholds_mm: dict[str, float] | None = None,
) -> str:
    """Where the effective skew threshold came from: explicit/custom/protocol/default."""
    if warn_skew_mm is not None:
        return "explicit"
    proto_u = (protocol or "").strip().upper()
    if protocol_thresholds_mm and any(k.strip().upper() == proto_u for k in protocol_thresholds_mm):
        return "custom"
    return "protocol" if proto_u in PROTOCOL_SKEW_THRESHOLDS_MM else "default"


def resolve_coupling_threshold_mm(
    protocol: str,
    max_coupling_spacing_mm: float | None = None,
) -> float:
    """Resolve maximum coupled center-to-center spacing (mm) for a differential pair protocol."""
    if max_coupling_spacing_mm is not None:
        return float(max_coupling_spacing_mm)
    proto_u = (protocol or "").strip().upper()
    return PROTOCOL_COUPLING_THRESHOLDS_MM.get(proto_u, DEFAULT_COUPLING_THRESHOLD_MM)


@dataclass
class DecoupledSegment:
    """Contiguous uncoupled / split section along a differential pair's positive path."""

    start_x_mil: float
    start_y_mil: float
    end_x_mil: float
    end_y_mil: float
    layer_id: int
    length_mm: float
    avg_spacing_mm: float
    max_spacing_mm: float
    points_mil: list[tuple[float, float]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "layerId": self.layer_id,
            "start_mil": [round(self.start_x_mil, 2), round(self.start_y_mil, 2)],
            "end_mil": [round(self.end_x_mil, 2), round(self.end_y_mil, 2)],
            "length_mm": round(self.length_mm, 3),
            "avg_spacing_mm": round(self.avg_spacing_mm, 3),
            "max_spacing_mm": round(self.max_spacing_mm, 3),
        }


@dataclass
class DiffPairCouplingMetrics:
    """Structured parallel-coupling metrics sampled along the positive path to the negative path."""

    sample_count: int = 0
    avg_spacing_mm: float = 0.0
    median_spacing_mm: float = 0.0
    max_spacing_mm: float = 0.0
    avg_gap_mm: float = 0.0
    max_gap_mm: float = 0.0
    coupling_threshold_mm: float = DEFAULT_COUPLING_THRESHOLD_MM
    coupled_ratio_pct: float = 100.0
    uncoupled_length_mm: float = 0.0
    max_uncoupled_run_mm: float = 0.0
    unmeasured_length_mm: float = 0.0
    unmeasured_ratio_pct: float = 0.0
    limitations: tuple[str, ...] = ()
    decoupled_segments: list[DecoupledSegment] = field(default_factory=list)
    coupling_status: str = "OK"  # "OK" | "WARN" | "UNROUTED" | "UNKNOWN"

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_count": self.sample_count,
            "avg_spacing_mm": round(self.avg_spacing_mm, 3),
            "median_spacing_mm": round(self.median_spacing_mm, 3),
            "max_spacing_mm": round(self.max_spacing_mm, 3),
            "avg_gap_mm": round(self.avg_gap_mm, 3),
            "max_gap_mm": round(self.max_gap_mm, 3),
            "coupling_threshold_mm": round(self.coupling_threshold_mm, 3),
            "coupled_ratio_pct": round(self.coupled_ratio_pct, 1),
            "uncoupled_length_mm": round(self.uncoupled_length_mm, 3),
            "max_uncoupled_run_mm": round(self.max_uncoupled_run_mm, 3),
            "unmeasured_length_mm": round(self.unmeasured_length_mm, 2),
            "unmeasured_ratio_pct": round(self.unmeasured_ratio_pct, 1),
            "limitations": list(self.limitations),
            "decoupled_segment_count": len(self.decoupled_segments),
            "decoupled_segments": [s.to_dict() for s in self.decoupled_segments],
            "coupling_status": self.coupling_status,
        }


@dataclass
class DiffPairReport:
    protocol: str
    pos_net: str
    neg_net: str
    pos_length_mm: float
    neg_length_mm: float
    skew_mm: float
    status: str  # "OK" | "WARN" | "UNROUTED"
    source: str = "rules"
    reason: str = ""
    skew_threshold_mm: float = DEFAULT_SKEW_THRESHOLD_MM
    skew_threshold_source: str = "default"
    pos_raw_length_mm: float = 0.0
    neg_raw_length_mm: float = 0.0
    pos_stub_length_mm: float = 0.0
    neg_stub_length_mm: float = 0.0
    pos_arc_length_mm: float = 0.0
    neg_arc_length_mm: float = 0.0
    series_components: list[str] = field(default_factory=list)
    chained_pos_nets: list[str] = field(default_factory=list)
    chained_neg_nets: list[str] = field(default_factory=list)
    end_to_end_pos_length_mm: float = 0.0
    end_to_end_neg_length_mm: float = 0.0
    end_to_end_skew_mm: float = 0.0
    end_to_end_status: str = ""
    coupling: DiffPairCouplingMetrics | None = None
    semantic_confidence_level: str = "high"
    semantic_confidence_basis: str = "确定性命名/器件引脚规则"
    identification_basis: str = ""
    topology: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "protocol": self.protocol,
            "pos_net": self.pos_net,
            "neg_net": self.neg_net,
            "pos_length_mm": round(self.pos_length_mm, 3),
            "neg_length_mm": round(self.neg_length_mm, 3),
            "skew_mm": round(self.skew_mm, 3),
            "skew_threshold_mm": round(self.skew_threshold_mm, 3),
            "skew_threshold_source": self.skew_threshold_source,
            "status": self.status,
            "source": self.source,
            "semantic_confidence_level": self.semantic_confidence_level,
            "semantic_confidence_basis": self.semantic_confidence_basis,
            "pos_raw_length_mm": round(self.pos_raw_length_mm, 3),
            "neg_raw_length_mm": round(self.neg_raw_length_mm, 3),
            "pos_stub_length_mm": round(self.pos_stub_length_mm, 3),
            "neg_stub_length_mm": round(self.neg_stub_length_mm, 3),
        }
        if self.pos_arc_length_mm > 0.0 or self.neg_arc_length_mm > 0.0:
            out["pos_arc_length_mm"] = round(self.pos_arc_length_mm, 3)
            out["neg_arc_length_mm"] = round(self.neg_arc_length_mm, 3)
        if self.series_components:
            out["series_components"] = list(self.series_components)
            out["chained_pos_nets"] = list(self.chained_pos_nets)
            out["chained_neg_nets"] = list(self.chained_neg_nets)
            out["end_to_end_pos_length_mm"] = round(self.end_to_end_pos_length_mm, 3)
            out["end_to_end_neg_length_mm"] = round(self.end_to_end_neg_length_mm, 3)
            out["end_to_end_skew_mm"] = round(self.end_to_end_skew_mm, 3)
            out["end_to_end_status"] = self.end_to_end_status or self.status
        if self.coupling is not None:
            out["coupling"] = self.coupling.to_dict()
        if self.reason:
            out["reason"] = self.reason
        if self.identification_basis:
            out["identification_basis"] = self.identification_basis
        if self.topology:
            out["topology"] = self.topology
        return out


@dataclass
class DiffPairAuditResult:
    pairs: list[DiffPairReport] = field(default_factory=list)
    excluded_analog_pairs: list[ExcludedAnalogPair] = field(default_factory=list)
    semantic_source: str = "rules"
    notices: list[str] = field(default_factory=list)
    end_to_end_chains: list[dict[str, Any]] = field(default_factory=list)
    semantic_adjudications: list[dict[str, Any]] = field(default_factory=list)
    orphan_diff_nets: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "semantic_source": self.semantic_source,
            "pair_count": len(self.pairs),
            "implicit_pair_count": sum(1 for p in self.pairs if p.source != "rules"),
            "warn_count": sum(1 for p in self.pairs if p.status == "WARN"),
            "coupling_warn_count": sum(
                1
                for p in self.pairs
                if p.coupling is not None
                and p.coupling.coupling_status in ("WARN", "UNKNOWN")
            ),
            "excluded_analog_count": len(self.excluded_analog_pairs),
            "pairs": [p.to_dict() for p in self.pairs],
            "end_to_end_chains": list(self.end_to_end_chains),
            "excluded_analog_pairs": [e.to_dict() for e in self.excluded_analog_pairs],
            "semantic_adjudications": list(self.semantic_adjudications),
            "notices": self.notices,
            "orphan_diff_nets": list(self.orphan_diff_nets),
        }


def _find_diff_pairs_by_rules(nets: list[str]) -> list[tuple[str, str, str]]:
    net_set = set(nets)
    pairs: list[tuple[str, str, str]] = []
    used: set[str] = set()

    # Exact high-confidence suffix pairs first
    suffix_rules = [
        ("USB", "D+", "D-"),
        ("USB", "DP", "DM"),
        ("USB", "_DP", "_DM"),
        ("CAN", "CANH", "CANL"),
        ("CAN", "CAN_H", "CAN_L"),
        ("RS485", "485_A", "485_B"),
        ("RS485", "RS485_A", "RS485_B"),
        ("ETH", "TX+", "TX-"),
        ("ETH", "RX+", "RX-"),
        ("ETH", "TD+", "TD-"),
        ("ETH", "RD+", "RD-"),
        ("HIGH_SPEED", "_P", "_N"),
        ("HIGH_SPEED", "+", "-"),
    ]

    for proto, pos_suf, neg_suf in suffix_rules:
        for n in sorted(nets):
            if n in used:
                continue
            upper = n.upper()
            if upper.endswith(pos_suf):
                prefix = n[: len(n) - len(pos_suf)]
                # Avoid matching "+3V3" or "+5V"
                if pos_suf == "+" and not prefix:
                    continue
                # Crystal nets (XTAL_P/N, OSC_P/N, X1_P/N) are not diff pairs.
                if proto == "HIGH_SPEED" and (
                    "XTAL" in upper or "OSC" in upper or re.match(r"^X\d*$", prefix, re.I)
                ):
                    continue
                cand = prefix + neg_suf
                for target in net_set:
                    if target != n and target not in used and target.upper() == cand.upper():
                        eff_proto = proto
                        if proto == "USB" and (_USB_HS_NET_RE.search(n) or _USB_HS_NET_RE.search(target)):
                            eff_proto = "USB_HS"
                        pairs.append((eff_proto, n, target))
                        used.add(n)
                        used.add(target)
                        break

    # Numbered DPx / DMx (e.g., DP1/DM1, DP2/DM2)
    for n in sorted(nets):
        if n in used:
            continue
        m = re.match(r"^(.*?)DP(\d+)$", n, re.I)
        if m:
            cand = f"{m.group(1)}DM{m.group(2)}"
            for target in net_set:
                if target not in used and target.upper() == cand.upper():
                    eff_proto = "USB_HS" if (_USB_HS_NET_RE.search(n) or _USB_HS_NET_RE.search(target)) else "USB"
                    pairs.append((eff_proto, n, target))
                    used.add(n)
                    used.add(target)
                    break

    return pairs


def _collect_copper_segments_by_net(pcb: PcbModel) -> dict[str, list[TrackSegment]]:
    """Collect all copper segments per net, including `pcb.arcs` without double-counting."""
    by_net: dict[str, list[TrackSegment]] = defaultdict(list)
    seen_arc_ids: set[str] = set()
    for seg in pcb.tracks:
        if seg.is_arc and seg.source_arc_id:
            seen_arc_ids.add(seg.source_arc_id)
        if seg.net_name:
            by_net[seg.net_name].append(seg)
    for arc in getattr(pcb, "arcs", ()):
        if arc.arc_id in seen_arc_ids or not arc.net_name:
            continue
        by_net[arc.net_name].extend(arc.to_segments())
    return dict(by_net)


def _pt_key(layer_id: int, x: float, y: float, grid: float = 0.5) -> tuple[int, int, int]:
    return (layer_id, *_pt_key_2d(x, y, grid))


def _seg_param(px: float, py: float, seg: TrackSegment) -> float:
    return _seg_param_coords(px, py, seg.x1, seg.y1, seg.x2, seg.y2)


@dataclass
class _NetPathSummary:
    main_length_mm: float
    raw_length_mm: float
    stub_length_mm: float
    arc_length_mm: float
    main_segments: list[TrackSegment]
    all_segments: list[TrackSegment]


def _dijkstra_path(
    adj: dict[Any, list[tuple[Any, float, TrackSegment | None]]],
    starts: list[Any],
) -> tuple[dict[Any, float], dict[Any, tuple[Any, TrackSegment | None]]]:
    dist: dict[Any, float] = {}
    prev: dict[Any, tuple[Any, TrackSegment | None]] = {}
    pq: list[tuple[float, int, Any]] = []
    seq = 0
    for s in starts:
        if s not in dist:
            dist[s] = 0.0
            heapq.heappush(pq, (0.0, seq, s))
            seq += 1
    while pq:
        d, _ord, u = heapq.heappop(pq)
        if d > dist.get(u, float("inf")) + 1e-12:
            continue
        for nb, w, seg in adj.get(u, ()):
            nd = d + w
            if nd + 1e-12 < dist.get(nb, float("inf")):
                dist[nb] = nd
                prev[nb] = (u, seg)
                heapq.heappush(pq, (nd, seq, nb))
                seq += 1
    return dist, prev


def _reconstruct_segments(
    prev: dict[Any, tuple[Any, TrackSegment | None]],
    target: Any,
) -> list[TrackSegment]:
    segs: list[TrackSegment] = []
    cur = target
    while cur in prev:
        parent, seg = prev[cur]
        if seg is not None:
            segs.append(seg)
        cur = parent
    segs.reverse()
    return segs


def _extract_net_main_path(
    pcb: PcbModel,
    net_name: str,
    segs: list[TrackSegment],
) -> _NetPathSummary:
    """Compute exact source-to-destination copper-graph main path (pruning stubs, keeping arc lengths)."""
    if not segs:
        return _NetPathSummary(0.0, 0.0, 0.0, 0.0, [], [])

    raw_mm = sum(s.length for s in segs) * MIL_TO_MM
    arc_mm = sum(s.length for s in segs if s.is_arc) * MIL_TO_MM

    net_pads: list[tuple[ComponentItem, PadWorld]] = [
        (c, p) for c in pcb.components.values() for p in c.pads if p.net_name == net_name
    ]
    net_vias = [v for v in pcb.vias if v.net_name == net_name]

    n_segs = len(segs)
    splits: list[list[tuple[float, float, float]]] = [
        [(0.0, s.x1, s.y1), (1.0, s.x2, s.y2)] for s in segs
    ]
    bboxes = [(min(s.x1, s.x2), min(s.y1, s.y2), max(s.x1, s.x2), max(s.y1, s.y2)) for s in segs]

    # Split at same-layer T-junctions & proper crossings
    for i in range(n_segs):
        s1 = segs[i]
        b1 = bboxes[i]
        for j in range(i + 1, n_segs):
            s2 = segs[j]
            if s1.layer_id != s2.layer_id:
                continue
            tol = max(1.0, (s1.width + s2.width) * 0.25 + 0.5)
            b2 = bboxes[j]
            if b1[2] + tol < b2[0] or b2[2] + tol < b1[0] or b1[3] + tol < b2[1] or b2[3] + tol < b1[1]:
                continue

            for px, py in ((s2.x1, s2.y1), (s2.x2, s2.y2)):
                if point_to_segment_distance(px, py, s1.x1, s1.y1, s1.x2, s1.y2) <= tol:
                    t = _seg_param(px, py, s1)
                    if 1e-3 < t < 1.0 - 1e-3:
                        splits[i].append((t, s1.x1 + t * (s1.x2 - s1.x1), s1.y1 + t * (s1.y2 - s1.y1)))
            for px, py in ((s1.x1, s1.y1), (s1.x2, s1.y2)):
                if point_to_segment_distance(px, py, s2.x1, s2.y1, s2.x2, s2.y2) <= tol:
                    t = _seg_param(px, py, s2)
                    if 1e-3 < t < 1.0 - 1e-3:
                        splits[j].append((t, s2.x1 + t * (s2.x2 - s2.x1), s2.y1 + t * (s2.y2 - s2.y1)))
            inter = segment_intersection_point(s1.x1, s1.y1, s1.x2, s1.y2, s2.x1, s2.y1, s2.x2, s2.y2)
            if inter is not None:
                ix, iy = inter
                t1 = _seg_param(ix, iy, s1)
                t2 = _seg_param(ix, iy, s2)
                if 1e-3 < t1 < 1.0 - 1e-3:
                    splits[i].append((t1, ix, iy))
                if 1e-3 < t2 < 1.0 - 1e-3:
                    splits[j].append((t2, ix, iy))

    # Split at vias touching segment interior
    for via in net_vias:
        vr = via.diameter * 0.5 + 1.5
        for i, s in enumerate(segs):
            b = bboxes[i]
            if via.x < b[0] - vr or via.x > b[2] + vr or via.y < b[1] - vr or via.y > b[3] + vr:
                continue
            if point_to_segment_distance(via.x, via.y, s.x1, s.y1, s.x2, s.y2) <= vr + s.width * 0.5:
                t = _seg_param(via.x, via.y, s)
                if 1e-3 < t < 1.0 - 1e-3:
                    splits[i].append((t, s.x1 + t * (s.x2 - s.x1), s.y1 + t * (s.y2 - s.y1)))

    # If a pad is touched mid-segment (pass-through) with no endpoint on the pad, add ONE projection split
    for _comp, pad in net_pads:
        pad_tol = max(2.0, min(pad.width, pad.height) * 0.15)
        has_endpoint = any(
            (pad.is_through_hole or s.layer_id == pad.layer_id)
            and (
                segment_to_pad_distance(s.x1, s.y1, s.x1, s.y1, pad) <= pad_tol
                or segment_to_pad_distance(s.x2, s.y2, s.x2, s.y2, pad) <= pad_tol
            )
            for s in segs
        )
        if not has_endpoint:
            best_idx = -1
            best_d = float("inf")
            for i, s in enumerate(segs):
                if not pad.is_through_hole and s.layer_id != pad.layer_id:
                    continue
                d = segment_to_pad_distance(s.x1, s.y1, s.x2, s.y2, pad)
                if d <= pad_tol + s.width * 0.5 and d < best_d:
                    best_d = d
                    best_idx = i
            if best_idx >= 0:
                s = segs[best_idx]
                t = _seg_param(pad.x, pad.y, s)
                if 1e-3 < t < 1.0 - 1e-3:
                    splits[best_idx].append((t, s.x1 + t * (s.x2 - s.x1), s.y1 + t * (s.y2 - s.y1)))

    # Assemble undirected weighted graph preserving exact centerline & true arc lengths
    adj: dict[Any, list[tuple[Any, float, TrackSegment | None]]] = defaultdict(list)
    vcoords: dict[tuple[int, int, int], tuple[float, float]] = {}

    for idx, seg in enumerate(segs):
        pts = sorted(splits[idx], key=lambda item: item[0])
        seg_mm = seg.length * MIL_TO_MM
        for k in range(len(pts) - 1):
            t1, x1, y1 = pts[k]
            t2, x2, y2 = pts[k + 1]
            dt = abs(t2 - t1)
            if dt <= 1e-6:
                continue
            u = _pt_key(seg.layer_id, x1, y1)
            v = _pt_key(seg.layer_id, x2, y2)
            vcoords[u] = (x1, y1)
            vcoords[v] = (x2, y2)
            if u == v:
                continue
            d_mm = seg_mm * dt
            sub_fwd = TrackSegment(
                line_id=f"{seg.line_id}#{k}",
                net_name=seg.net_name,
                layer_id=seg.layer_id,
                x1=x1,
                y1=y1,
                x2=x2,
                y2=y2,
                width=seg.width,
                locked=seg.locked,
                is_arc=seg.is_arc,
                source_arc_id=seg.source_arc_id,
                true_length=seg.length * dt,
            )
            sub_rev = TrackSegment(
                line_id=f"{seg.line_id}#{k}",
                net_name=seg.net_name,
                layer_id=seg.layer_id,
                x1=x2,
                y1=y2,
                x2=x1,
                y2=y1,
                width=seg.width,
                locked=seg.locked,
                is_arc=seg.is_arc,
                source_arc_id=seg.source_arc_id,
                true_length=seg.length * dt,
            )
            adj[u].append((v, d_mm, sub_fwd))
            adj[v].append((u, d_mm, sub_rev))

    # Vias bridge copper layers
    for via in net_vias:
        vnode = ("VIA", via.via_id)
        vr = via.diameter * 0.5 + 2.0
        for vk, (vx, vy) in vcoords.items():
            if math.hypot(vx - via.x, vy - via.y) <= vr:
                adj[vnode].append((vk, 0.0, None))
                adj[vk].append((vnode, 0.0, None))

    # Attach each pad to its single closest touching vertex (preserving full pad-center centerline length)
    comp_nodes: dict[str, list[Any]] = defaultdict(list)
    comp_des: dict[str, str] = {}
    for comp, pad in net_pads:
        pad_tol = max(2.0, min(pad.width, pad.height) * 0.15)
        best_vk: Any = None
        best_dc = float("inf")
        for vk, (vx, vy) in vcoords.items():
            if not pad.is_through_hole and vk[0] != pad.layer_id:
                continue
            if segment_to_pad_distance(vx, vy, vx, vy, pad) <= pad_tol:
                dc = math.hypot(vx - pad.x, vy - pad.y)
                if dc < best_dc:
                    best_dc = dc
                    best_vk = vk
        if best_vk is not None:
            if best_vk not in comp_nodes[comp.comp_id]:
                comp_nodes[comp.comp_id].append(best_vk)
            comp_des[comp.comp_id] = comp.designator

    # Strategy 1: Component-to-component main signal path (prefer non-TP/non-ESD primary terminals)
    all_cids = sorted(comp_nodes.keys())
    primary_cids = [cid for cid in all_cids if not _SHUNT_OR_TP_DES_RE.match(comp_des.get(cid, ""))]
    candidate_cids = primary_cids if len(primary_cids) >= 2 else all_cids

    best_len = -1.0
    best_path_segs: list[TrackSegment] = []
    if len(candidate_cids) >= 2:
        for i in range(len(candidate_cids)):
            cid_a = candidate_cids[i]
            dist, prev = _dijkstra_path(adj, comp_nodes[cid_a])
            for j in range(i + 1, len(candidate_cids)):
                cid_b = candidate_cids[j]
                reach = [(dist[n], n) for n in comp_nodes[cid_b] if n in dist]
                if not reach:
                    continue
                d_ab, target_node = min(reach, key=lambda item: item[0])
                if d_ab > best_len:
                    best_len = d_ab
                    best_path_segs = _reconstruct_segments(prev, target_node)

    if best_len > 0.0:
        return _NetPathSummary(
            main_length_mm=best_len,
            raw_length_mm=raw_mm,
            stub_length_mm=max(0.0, raw_mm - best_len),
            arc_length_mm=arc_mm,
            main_segments=best_path_segs,
            all_segments=segs,
        )

    # Strategy 2 (unanchored synthetic tracks / single-component traces): sum tree diameters per component
    visited: set[Any] = set()
    total_diam = 0.0
    diam_segs: list[TrackSegment] = []
    all_vertices = sorted(vcoords.keys())
    for start_v in all_vertices:
        if start_v in visited:
            continue
        # Discover connected component
        dist0, _ = _dijkstra_path(adj, [start_v])
        cc_nodes = [n for n in dist0 if isinstance(n, tuple) and len(n) == 3]
        visited.update(cc_nodes)
        if len(cc_nodes) <= 1:
            continue
        # Endpoints (degree 1) are exact diameter terminals for trees; fallback to double-sweep
        endpoints = [n for n in cc_nodes if len(adj[n]) == 1]
        if 2 <= len(endpoints) <= 24:
            cc_best = 0.0
            cc_segs: list[TrackSegment] = []
            for idx_a, ep_a in enumerate(endpoints):
                da, pa = _dijkstra_path(adj, [ep_a])
                for ep_b in endpoints[idx_a + 1 :]:
                    d_ab = da.get(ep_b, -1.0)
                    if d_ab > cc_best:
                        cc_best = d_ab
                        cc_segs = _reconstruct_segments(pa, ep_b)
            total_diam += cc_best
            diam_segs.extend(cc_segs)
        else:
            far1 = max(cc_nodes, key=lambda n: dist0.get(n, 0.0))
            d1, p1 = _dijkstra_path(adj, [far1])
            far2 = max(cc_nodes, key=lambda n: d1.get(n, 0.0))
            total_diam += d1.get(far2, 0.0)
            diam_segs.extend(_reconstruct_segments(p1, far2))

    if total_diam <= 0.0:
        total_diam = raw_mm
        diam_segs = list(segs)

    return _NetPathSummary(
        main_length_mm=total_diam,
        raw_length_mm=raw_mm,
        stub_length_mm=max(0.0, raw_mm - total_diam),
        arc_length_mm=arc_mm,
        main_segments=diam_segs,
        all_segments=segs,
    )


def _is_low_ohm_series_resistor(comp: ComponentItem, schematic: SchematicModel | None) -> bool:
    des = comp.designator.strip().upper()
    if not des.startswith("R") or des.startswith("RN") or len(comp.pads) != 2:
        return False
    val_parts: list[str] = []
    for k in ("Value", "Name", "Manufacturer Part", "Comment"):
        v = comp.attrs.get(k)
        if v:
            val_parts.append(str(v))
    if schematic is not None:
        sc = schematic.get_component(comp.designator)
        if sc is not None:
            for s in (sc.value, sc.display_model, sc.part_number):
                if s:
                    val_parts.append(s)
    val_txt = " ".join(val_parts)
    if val_txt and _HIGH_OHM_RE.search(val_txt):
        return False
    return True


def _build_series_resistor_map(
    pcb: PcbModel,
    schematic: SchematicModel | None,
) -> dict[str, list[tuple[str, str]]]:
    """Map `net_name -> [(resistor_designator, other_side_net)]` for low-ohm 2-pin series resistors."""
    hops: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for comp in pcb.components.values():
        if not _is_low_ohm_series_resistor(comp, schematic):
            continue
        p0, p1 = comp.pads[0], comp.pads[1]
        n0, n1 = p0.net_name.strip(), p1.net_name.strip()
        if not n0 or not n1 or n0 == n1:
            continue
        if _is_power_or_gnd_net(n0) or _is_power_or_gnd_net(n1):
            continue
        hops[n0].append((comp.designator, n1))
        hops[n1].append((comp.designator, n0))
    return dict(hops)


def _trace_series_chain(
    pos_net: str,
    neg_net: str,
    res_hops: dict[str, list[tuple[str, str]]],
) -> tuple[list[str], list[str], list[str]]:
    """Trace matched 2-pin series damping resistors in both directions from `(pos_net, neg_net)`."""
    pos_chain: list[str] = [pos_net]
    neg_chain: list[str] = [neg_net]
    series_comps: list[str] = []
    visited: set[str] = {pos_net, neg_net}

    def _step(cur_p: str, cur_n: str) -> tuple[str, str, str, str] | None:
        p_cands = [(r, nxt) for r, nxt in res_hops.get(cur_p, ()) if nxt not in visited]
        n_cands = [(r, nxt) for r, nxt in res_hops.get(cur_n, ()) if nxt not in visited]
        if len(p_cands) == 1 and len(n_cands) == 1:
            rp, np_ = p_cands[0]
            rn, nn = n_cands[0]
            if rp != rn and np_ != nn:
                return (rp, rn, np_, nn)
        return None

    # Walk forward
    for _ in range(4):
        nxt = _step(pos_chain[-1], neg_chain[-1])
        if nxt is None:
            break
        rp, rn, np_, nn = nxt
        visited.update((np_, nn))
        pos_chain.append(np_)
        neg_chain.append(nn)
        series_comps.extend((rp, rn))

    # Walk backward from original start
    for _ in range(4):
        prv = _step(pos_chain[0], neg_chain[0])
        if prv is None:
            break
        rp, rn, np_, nn = prv
        visited.update((np_, nn))
        pos_chain.insert(0, np_)
        neg_chain.insert(0, nn)
        series_comps = [rp, rn] + series_comps

    return pos_chain, neg_chain, series_comps


def _evaluate_parallel_coupling(
    pos_segs: list[TrackSegment],
    neg_segs: list[TrackSegment],
    protocol: str,
    *,
    max_coupling_spacing_mm: float | None = None,
    sample_step_mil: float = 8.0,
    min_decoupled_run_mm: float = 1.5,
) -> DiffPairCouplingMetrics:
    """Sample positive path against negative path to measure spacing and decoupled split sections."""
    threshold_mm = resolve_coupling_threshold_mm(protocol, max_coupling_spacing_mm)
    if not pos_segs or not neg_segs:
        return DiffPairCouplingMetrics(
            coupling_threshold_mm=threshold_mm,
            coupled_ratio_pct=0.0,
            coupling_status="UNROUTED",
        )

    neg_by_layer: dict[int, list[TrackSegment]] = defaultdict(list)
    for ns in neg_segs:
        neg_by_layer[ns.layer_id].append(ns)

    # Only same-layer copper is comparable: never fall back to the negative
    # path on another layer (that would silently assume cross-layer symmetry).
    pos_len_by_layer: dict[int, float] = defaultdict(float)
    for seg in pos_segs:
        pos_len_by_layer[seg.layer_id] += seg.length
    total_pos_len_mm = sum(pos_len_by_layer.values()) * MIL_TO_MM
    unmeasured_len_mm = sum(
        length for layer, length in pos_len_by_layer.items() if not neg_by_layer.get(layer)
    ) * MIL_TO_MM
    unmeasured_pct = 100.0 * unmeasured_len_mm / max(total_pos_len_mm, 1e-9)
    limitations: list[str] = []
    if unmeasured_len_mm > 0.0:
        limitations.append(
            f"正端有 {unmeasured_pct:.1f}% 长度所在层无同层负端走线，未参与耦合度测量（不做跨层假设）"
        )

    # Samples: (px, py, layer_id, spacing_mm, gap_mm, step_mm)
    samples: list[tuple[float, float, int, float, float, float]] = []
    step_mil = max(2.0, float(sample_step_mil))

    for seg in pos_segs:
        geom_len = math.hypot(seg.x2 - seg.x1, seg.y2 - seg.y1)
        if geom_len <= 1e-6:
            continue
        target_neg = neg_by_layer.get(seg.layer_id, [])
        if not target_neg:
            continue
        n_steps = max(1, int(math.ceil(geom_len / step_mil)))
        sub_mm = (seg.length / n_steps) * MIL_TO_MM
        for k in range(n_steps):
            t = (k + 0.5) / n_steps
            px = seg.x1 + t * (seg.x2 - seg.x1)
            py = seg.y1 + t * (seg.y2 - seg.y1)
            best_d = float("inf")
            best_g = float("inf")
            for ns in target_neg:
                d = point_to_segment_distance(px, py, ns.x1, ns.y1, ns.x2, ns.y2)
                if d < best_d:
                    best_d = d
                    best_g = max(0.0, d - (seg.width + ns.width) * 0.5)
            samples.append((px, py, seg.layer_id, best_d * MIL_TO_MM, best_g * MIL_TO_MM, sub_mm))

    if not samples:
        return DiffPairCouplingMetrics(
            coupling_threshold_mm=threshold_mm,
            coupled_ratio_pct=0.0,
            coupling_status="UNKNOWN" if unmeasured_len_mm > 0.0 else "UNROUTED",
            unmeasured_length_mm=unmeasured_len_mm,
            unmeasured_ratio_pct=unmeasured_pct,
            limitations=tuple(limitations) or (
                "正端与负端无同层走线可比对；M4 不做跨层对称/连续性假设，耦合度不可判定",
            ),
        )

    total_len_mm = sum(s[5] for s in samples)
    avg_spacing = sum(s[3] * s[5] for s in samples) / max(total_len_mm, 1e-9)
    avg_gap = sum(s[4] * s[5] for s in samples) / max(total_len_mm, 1e-9)
    sorted_sp = sorted(s[3] for s in samples)
    median_spacing = sorted_sp[len(sorted_sp) // 2]
    max_spacing = sorted_sp[-1]
    max_gap = max(s[4] for s in samples)

    # Extract contiguous decoupled split runs
    decoupled: list[DecoupledSegment] = []
    cur_run: list[tuple[float, float, int, float, float, float]] = []

    def _flush_run() -> None:
        if not cur_run:
            return
        run_len = sum(item[5] for item in cur_run)
        if run_len >= min_decoupled_run_mm:
            run_avg = sum(item[3] * item[5] for item in cur_run) / max(run_len, 1e-9)
            run_max = max(item[3] for item in cur_run)
            pts = [(item[0], item[1]) for item in cur_run]
            decoupled.append(
                DecoupledSegment(
                    start_x_mil=pts[0][0],
                    start_y_mil=pts[0][1],
                    end_x_mil=pts[-1][0],
                    end_y_mil=pts[-1][1],
                    layer_id=cur_run[0][2],
                    length_mm=run_len,
                    avg_spacing_mm=run_avg,
                    max_spacing_mm=run_max,
                    points_mil=pts,
                )
            )
        cur_run.clear()

    for s in samples:
        if s[3] > threshold_mm:
            if cur_run:
                prev = cur_run[-1]
                if prev[2] != s[2] or math.hypot(s[0] - prev[0], s[1] - prev[1]) > max(40.0, step_mil * 4.0):
                    _flush_run()
            cur_run.append(s)
        else:
            _flush_run()
    _flush_run()

    uncoupled_len = sum(d.length_mm for d in decoupled)
    max_run = max((d.length_mm for d in decoupled), default=0.0)
    coupled_pct = max(0.0, min(100.0, (1.0 - uncoupled_len / max(total_len_mm, 1e-9)) * 100.0))
    coupling_status = (
        "WARN"
        if (uncoupled_len >= 3.0 or (coupled_pct < 75.0 and uncoupled_len >= min_decoupled_run_mm))
        else "OK"
    )
    if unmeasured_len_mm > 0.0 and coupling_status == "OK":
        # Part of the positive path had no same-layer negative copper; the
        # measured part is coupled, but the pair as a whole cannot be called OK.
        coupling_status = "UNKNOWN"
    return DiffPairCouplingMetrics(
        sample_count=len(samples),
        avg_spacing_mm=avg_spacing,
        median_spacing_mm=median_spacing,
        max_spacing_mm=max_spacing,
        avg_gap_mm=avg_gap,
        max_gap_mm=max_gap,
        coupling_threshold_mm=threshold_mm,
        coupled_ratio_pct=coupled_pct,
        uncoupled_length_mm=uncoupled_len,
        max_uncoupled_run_mm=max_run,
        unmeasured_length_mm=unmeasured_len_mm,
        unmeasured_ratio_pct=unmeasured_pct,
        limitations=tuple(limitations),
        decoupled_segments=decoupled,
        coupling_status=coupling_status,
    )


def audit_diff_pairs(
    pcb: PcbModel,
    *,
    schematic: SchematicModel | None = None,
    extra_pairs: list[tuple[str, str, str]] | None = None,
    semantic_result: DiffPairSemanticResult | None = None,
    warn_skew_mm: float | None = None,
    protocol_thresholds_mm: dict[str, float] | None = None,
    max_coupling_spacing_mm: float | None = None,
    aggregate_series: bool = False,
    endpoint: ModelEndpoint | None = None,
    timeout: int = 35,
    multilayer_config: Any | None = None,
    role_table: Any | None = None,
    role_overrides: Any | None = None,
    user_profiles: dict[str, DiffProtocolProfile] | None = None,
) -> DiffPairAuditResult:
    """Audit differential pairs for copper-graph main-path length skew & parallel coupling.

    Phase 4 hook: the multilayer dispatch runs at this entry (keyed by
    the role table, never by inferred layer count). On the legacy 2-layer
    route the dispatch records nothing and the audit is unchanged; on
    multilayer / unsupported / unknown routes a dispatch note is appended
    to `notices`. No multilayer-specific M4 branch exists yet -- the hook
    is the routing decision, recorded for the branches to come.
    """
    _mcfg, _mtable, _mdispatch = resolve_multilayer_context(
        pcb, config=multilayer_config, role_table=role_table, role_overrides=role_overrides,
    )
    _dnote = dispatch_note(_mdispatch)
    segs_by_net = _collect_copper_segments_by_net(pcb)
    rule_pairs = _find_diff_pairs_by_rules(pcb.nets)

    sem = semantic_result
    if sem is None and schematic is not None:
        from layout_polish.agent.semantic import infer_semantic_diff_pairs

        sem = infer_semantic_diff_pairs(pcb, schematic, rule_pairs, endpoint=endpoint, timeout=timeout)

    excluded_keys = {frozenset((e.pos_net, e.neg_net)) for e in (sem.excluded_analog_pairs if sem else [])}

    # Build deduplicated candidate list: (protocol, pos_net, neg_net, source, reason)
    final_entries: list[tuple[str, str, str, str, str, str, str]] = []
    seen_keys: set[frozenset[str]] = set()

    for proto, p, n in rule_pairs:
        key = frozenset((p, n))
        if key in excluded_keys or key in seen_keys:
            continue
        seen_keys.add(key)
        final_entries.append((proto, p, n, "rules", "", "high", "确定性命名规则"))

    if sem is not None:
        for sp in sem.implicit_pairs:
            key = frozenset((sp.pos_net, sp.neg_net))
            if key in excluded_keys or key in seen_keys:
                continue
            seen_keys.add(key)
            final_entries.append((sp.protocol, sp.pos_net, sp.neg_net, sp.source, sp.reason, sp.confidence_level, sp.confidence_basis))

    for proto, p, n in (extra_pairs or []):
        if not p or not n or p == n:
            continue  # invalid user pair: never fabricate a verdict
        key = frozenset((p, n))
        # User specification wins over naming: replace any rule entry for
        # the same nets so protocol/threshold follow the user's intent.
        final_entries = [e for e in final_entries if frozenset((e[1], e[2])) != key]
        seen_keys.add(key)
        final_entries.append((proto, p, n, "manual", "用户显式指定差分对", "high", "人工指定"))

    path_cache: dict[str, _NetPathSummary] = {}

    def _get_path(net: str) -> _NetPathSummary:
        if net not in path_cache:
            path_cache[net] = _extract_net_main_path(pcb, net, segs_by_net.get(net, []))
        return path_cache[net]

    res_hops = _build_series_resistor_map(pcb, schematic)
    reports: list[DiffPairReport] = []
    chains_seen: set[frozenset[str]] = set()
    end_to_end_chains: list[dict[str, Any]] = []
    emitted_chain_keys: set[frozenset[str]] = set()

    for proto, pos_net, neg_net, source, reason, sem_level, sem_basis in final_entries:
        profile = resolve_profile(proto, user_profiles)
        if warn_skew_mm is None and not protocol_thresholds_mm and user_profiles:
            threshold_mm = profile.max_skew_mm
        else:
            threshold_mm = resolve_skew_threshold_mm(proto, warn_skew_mm, protocol_thresholds_mm)
        p_chain, n_chain, series_comps = _trace_series_chain(pos_net, neg_net, res_hops)
        chain_sig = frozenset(p_chain + n_chain)

        if aggregate_series and len(p_chain) > 1:
            if chain_sig in emitted_chain_keys:
                continue
            emitted_chain_keys.add(chain_sig)

        p_sum = _get_path(pos_net)
        n_sum = _get_path(neg_net)

        e2e_p_sums = [_get_path(n) for n in p_chain]
        e2e_n_sums = [_get_path(n) for n in n_chain]
        e2e_pos_mm = sum(s.main_length_mm for s in e2e_p_sums)
        e2e_neg_mm = sum(s.main_length_mm for s in e2e_n_sums)
        e2e_skew_mm = abs(e2e_pos_mm - e2e_neg_mm)
        if e2e_pos_mm == 0.0 or e2e_neg_mm == 0.0:
            e2e_status = "UNROUTED"
        elif e2e_skew_mm > threshold_mm:
            e2e_status = "WARN"
        else:
            e2e_status = "OK"

        if series_comps and chain_sig not in chains_seen:
            chains_seen.add(chain_sig)
            end_to_end_chains.append(
                {
                    "protocol": proto,
                    "pos_nets": list(p_chain),
                    "neg_nets": list(n_chain),
                    "series_components": list(series_comps),
                    "end_to_end_pos_length_mm": round(e2e_pos_mm, 3),
                    "end_to_end_neg_length_mm": round(e2e_neg_mm, 3),
                    "end_to_end_skew_mm": round(e2e_skew_mm, 3),
                    "skew_threshold_mm": round(threshold_mm, 3),
                    "skew_threshold_source": skew_threshold_source(proto, warn_skew_mm, protocol_thresholds_mm),
                    "status": e2e_status,
                }
            )

        if aggregate_series and len(p_chain) > 1:
            lp = e2e_pos_mm
            ln = e2e_neg_mm
            raw_p = sum(s.raw_length_mm for s in e2e_p_sums)
            raw_n = sum(s.raw_length_mm for s in e2e_n_sums)
            stub_p = sum(s.stub_length_mm for s in e2e_p_sums)
            stub_n = sum(s.stub_length_mm for s in e2e_n_sums)
            arc_p = sum(s.arc_length_mm for s in e2e_p_sums)
            arc_n = sum(s.arc_length_mm for s in e2e_n_sums)
            coup_pos_segs = [seg for s in e2e_p_sums for seg in s.main_segments]
            coup_neg_segs = [seg for s in e2e_n_sums for seg in s.main_segments]
        else:
            lp = p_sum.main_length_mm
            ln = n_sum.main_length_mm
            raw_p = p_sum.raw_length_mm
            raw_n = n_sum.raw_length_mm
            stub_p = p_sum.stub_length_mm
            stub_n = n_sum.stub_length_mm
            arc_p = p_sum.arc_length_mm
            arc_n = n_sum.arc_length_mm
            coup_pos_segs = p_sum.main_segments
            coup_neg_segs = n_sum.main_segments

        skew = abs(lp - ln)
        if lp == 0.0 or ln == 0.0:
            status = "UNROUTED"
        elif skew > threshold_mm:
            status = "WARN"
        else:
            status = "OK"

        coupling = _evaluate_parallel_coupling(
            coup_pos_segs,
            coup_neg_segs,
            proto,
            max_coupling_spacing_mm=max_coupling_spacing_mm,
        )

        reports.append(
            DiffPairReport(
                protocol=proto,
                pos_net=pos_net,
                neg_net=neg_net,
                pos_length_mm=lp,
                neg_length_mm=ln,
                skew_mm=skew,
                status=status,
                source=source,
                reason=reason,
                skew_threshold_mm=threshold_mm,
                skew_threshold_source=skew_threshold_source(proto, warn_skew_mm, protocol_thresholds_mm),
                pos_raw_length_mm=raw_p,
                neg_raw_length_mm=raw_n,
                pos_stub_length_mm=stub_p,
                neg_stub_length_mm=stub_n,
                pos_arc_length_mm=arc_p,
                neg_arc_length_mm=arc_n,
                series_components=series_comps,
                chained_pos_nets=p_chain if series_comps else [],
                chained_neg_nets=n_chain if series_comps else [],
                end_to_end_pos_length_mm=e2e_pos_mm if series_comps else lp,
                end_to_end_neg_length_mm=e2e_neg_mm if series_comps else ln,
                end_to_end_skew_mm=e2e_skew_mm if series_comps else skew,
                end_to_end_status=e2e_status if series_comps else status,
                coupling=coupling,
                semantic_confidence_level=identification_basis(proto, source)[1]
                if source == "rules" else sem_level,
                semantic_confidence_basis=sem_basis,
                identification_basis=identification_basis(proto, source)[0],
                topology=topology_asymmetry(
                    net_topology_metrics(pcb, pos_net),
                    net_topology_metrics(pcb, neg_net),
                    profile, stub_p, stub_n,
                ),
            )
        )

    return DiffPairAuditResult(
        pairs=reports,
        excluded_analog_pairs=list(sem.excluded_analog_pairs) if sem else [],
        semantic_source=sem.source if sem else "rules",
        notices=(list(sem.notices) if sem else []) + ([_dnote] if _dnote is not None else []),
        end_to_end_chains=end_to_end_chains,
        semantic_adjudications=list(sem.adjudications) if sem else [],
        orphan_diff_nets=find_orphan_diff_nets(
            list(pcb.nets), {n for r in reports for n in (r.pos_net, r.neg_net)}
        ),
    )


def check_diff_pairs(
    pcb: PcbModel,
    extra_pairs: list[tuple[str, str, str]] | None = None,
    warn_skew_mm: float | None = None,
    *,
    schematic: SchematicModel | None = None,
    semantic_result: DiffPairSemanticResult | None = None,
    protocol_thresholds_mm: dict[str, float] | None = None,
    max_coupling_spacing_mm: float | None = None,
    aggregate_series: bool = False,
    endpoint: ModelEndpoint | None = None,
    timeout: int = 35,
) -> list[DiffPairReport]:
    """Audit detected differential pairs for length skew & coupling (returns list of `DiffPairReport`)."""
    return audit_diff_pairs(
        pcb,
        schematic=schematic,
        extra_pairs=extra_pairs,
        semantic_result=semantic_result,
        warn_skew_mm=warn_skew_mm,
        protocol_thresholds_mm=protocol_thresholds_mm,
        max_coupling_spacing_mm=max_coupling_spacing_mm,
        aggregate_series=aggregate_series,
        endpoint=endpoint,
        timeout=timeout,
    ).pairs
