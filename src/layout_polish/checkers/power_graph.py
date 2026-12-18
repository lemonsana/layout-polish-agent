"""Copper-level power-network graph builder & BFS/shortest-path traversal engine for M3.

Builds an exact per-net connectivity graph over `PcbModel` tracks, pads, vias, and pours,
splitting tracks at every touching pad, via, T-junction, and crossing so traversal cannot
bypass a pad's copper footprint. Pure Python standard library, read-only, deterministic.
"""

from __future__ import annotations

import heapq
import math
import re
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Iterable

from layout_polish.common import seg_param as _seg_param
from layout_polish.optimizers.geometry2d import (
    PolygonSlabIndex,
    SpatialHash2D,
    _iter_pour_polygons,
    pad_world_aabb,
    point_in_pour,
    point_to_pad_distance,
    point_to_segment_distance,
    pour_path_area,
    pour_path_bbox,
    segment_intersection_point,
    segment_to_pad_distance,
)
from layout_polish.parser.eprj3_loader import ComponentItem, CopperPour, PadWorld, PcbModel, TrackSegment, ViaItem

MIL_TO_MM = 0.0254

POWER_NET_RE = re.compile(
    r"^([+-]?(?:3V3|3\.3V|5V|1V8|1\.8V|1V2|2V5|12V|24V|9V|15V)"
    r"|VCC|VDD|VBUS|AVCC|AVDD|DVCC|DVDD|VDDA|VDDD|VDDIO|VREF|VIN|VBAT|PVCC|PVDD|PWR|V3V3|V5V|V12V|V1V8)"
    r"(?:$|_|\d)",
    re.I,
)
GND_NET_RE = re.compile(
    r"^(GND|AGND|DGND|PGND|GNDA|GNDD|GNDP|VSS|VSSA|VSSD|SGND|0V)(?:$|_|\d)",
    re.I,
)
IC_DESIGNATOR_RE = re.compile(r"^(?:U|IC)\d+[A-Z]?$", re.I)
CONNECTOR_DESIGNATOR_RE = re.compile(r"^(?:USB|J|DC|CN|BAT|BT|PWR|CON)\d", re.I)
INDUCTOR_DESIGNATOR_RE = re.compile(r"^(?:L|FB)\d", re.I)
PASSIVE_REG_DESIGNATOR_RE = re.compile(r"^(?:D|F|FB|VR|REG|LDO)\d", re.I)
PWR_CTRL_NET_RE = re.compile(
    r"^(\$|\d*N\d|EN|CE|SHDN|ON|OFF|FB|VFB|ADJ|PG|PGOOD|SW|LX|PH|BST|BOOT|SS|COMP|ILIM|OC|OVCUR|FLT|FAULT|FLAG|SET|NC)",
    re.I,
)


@dataclass
class PowerGraphNode:
    node_id: str
    kind: str  # "PAD" | "VIA" | "POUR" | "VERTEX"
    label: str
    layer_id: int
    x: float
    y: float
    comp_id: str = ""
    designator: str = ""
    pad_id: str = ""
    pad_num: str = ""
    via_id: str = ""
    pour_id: str = ""


@dataclass
class PowerNetGraph:
    net_name: str
    nodes: dict[str, PowerGraphNode] = field(default_factory=dict)
    adj: dict[str, dict[str, float]] = field(default_factory=lambda: defaultdict(dict))
    edge_max_width: dict[tuple[str, str], float] = field(default_factory=dict)
    pad_node_by_key: dict[tuple[str, str], str] = field(default_factory=dict)
    via_node_ids: list[str] = field(default_factory=list)
    pour_node_ids: list[str] = field(default_factory=list)
    track_count: int = 0
    roots: list[str] = field(default_factory=list)
    root_reasons: dict[str, str] = field(default_factory=dict)
    source_pad_keys: set[tuple[str, str]] = field(default_factory=set)

    def add_edge(self, u: str, v: str, dist_mm: float, width_mil: float = 0.0) -> None:
        if u == v:
            return
        d = max(0.0, dist_mm)
        prev = self.adj[u].get(v)
        if prev is None or d < prev:
            self.adj[u][v] = d
            self.adj[v][u] = d
        ek = (u, v) if u < v else (v, u)
        if width_mil > self.edge_max_width.get(ek, 0.0):
            self.edge_max_width[ek] = width_mil


def is_ic_component(comp: ComponentItem) -> bool:
    """Return True if component is an IC (`U1`, `IC2`, etc., >= 4 pads; excludes `USB1` connectors)."""
    return bool(IC_DESIGNATOR_RE.match(comp.designator.strip())) and len(comp.pads) >= 4


def is_decoupling_cap(comp: ComponentItem) -> tuple[bool, str | None, PadWorld | None, PadWorld | None]:
    """Return `(True, power_net, power_pad, gnd_pad)` for a 2-pin power-to-ground capacitor."""
    des = comp.designator.strip().upper()
    # DNP/DNI as a whole token anywhere in Value/Comment ("100nF DNP")
    # counts, matching recognition.is_dnp; the short markers NP/NM/NO
    # stay exact-match only so ordinary values cannot false-trigger.
    if any(str(comp.attrs.get(k) or "").strip().upper() in {"DNP", "DNI", "NP", "NM", "NO", "FALSE", "0"}
           or re.search(r"(?<![A-Za-z0-9])(?:DNP|DNI)(?![A-Za-z0-9])",
                        str(comp.attrs.get(k) or ""), re.I)
           for k in ("Value", "Comment", "DNP", "Populate")):
        return False, None, None, None  # DNP: not effective decoupling evidence
    if not des.startswith("C") or des.startswith(("CN", "CON", "CARD", "CR")) or len(comp.pads) != 2:
        return False, None, None, None
    p0, p1 = comp.pads[0], comp.pads[1]
    if POWER_NET_RE.match(p0.net_name) and GND_NET_RE.match(p1.net_name):
        return True, p0.net_name, p0, p1
    if POWER_NET_RE.match(p1.net_name) and GND_NET_RE.match(p0.net_name):
        return True, p1.net_name, p1, p0
    return False, None, None, None


def parse_nominal_voltage(net_name: str) -> float | None:
    """Estimate nominal rail voltage in volts for ordering upstream vs downstream power rails."""
    u = net_name.upper().strip()
    m = re.match(r"^[+-]?V?(\d+)V(\d*)", u)
    if m:
        whole = int(m.group(1))
        frac = m.group(2)
        return whole + (int(frac) / (10 ** len(frac)) if frac else 0.0)
    m2 = re.match(r"^[+-]?V?(\d+\.\d+)V", u)
    if m2:
        return float(m2.group(1))
    if u.startswith("VBUS"):
        return 5.0
    if u in ("VIN", "VBAT", "PWR_IN", "PWR"):
        return 5.5
    return None


def _is_regulator_or_power_switch(comp: ComponentItem, pwr_net_set: set[str]) -> bool:
    des = comp.designator.strip().upper()
    if PASSIVE_REG_DESIGNATOR_RE.match(des):
        return True
    if not (IC_DESIGNATOR_RE.match(des) and len(comp.pads) <= 8):
        return False
    # Pure power stage (LDO, DCDC, load switch, ideal diode) has no general analog/digital signal pins.
    for pad in comp.pads:
        net = pad.net_name.strip()
        if not net or net in pwr_net_set or GND_NET_RE.match(net) or PWR_CTRL_NET_RE.match(net):
            continue
        return False
    return True


def _estimate_board_area(pcb: PcbModel) -> float:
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
        return 0.0
    return max(0.0, (max(xs) - min(xs)) * (max(ys) - min(ys)))


def build_power_net_graph(pcb: PcbModel, net_name: str) -> PowerNetGraph:
    """Build an exact split-segment copper connectivity graph for `net_name`."""
    graph = PowerNetGraph(net_name=net_name)

    net_pads: list[tuple[ComponentItem, PadWorld, str]] = []
    for comp in pcb.components.values():
        for pad in comp.pads:
            if pad.net_name == net_name:
                nid = f"PAD:{comp.comp_id}:{pad.pad_id}"
                graph.nodes[nid] = PowerGraphNode(
                    node_id=nid,
                    kind="PAD",
                    label=f"{comp.designator}.{pad.pad_num}",
                    layer_id=pad.layer_id,
                    x=pad.x,
                    y=pad.y,
                    comp_id=comp.comp_id,
                    designator=comp.designator,
                    pad_id=pad.pad_id,
                    pad_num=pad.pad_num,
                )
                graph.pad_node_by_key[(comp.comp_id, pad.pad_id)] = nid
                net_pads.append((comp, pad, nid))

    net_vias: list[tuple[ViaItem, str]] = []
    for via in pcb.vias:
        if via.net_name == net_name:
            nid = f"VIA:{via.via_id}"
            graph.nodes[nid] = PowerGraphNode(
                node_id=nid,
                kind="VIA",
                label=f"VIA:{via.via_id[:6]}",
                layer_id=0,
                x=via.x,
                y=via.y,
                via_id=via.via_id,
            )
            graph.via_node_ids.append(nid)
            net_vias.append((via, nid))

    net_pours: list[tuple[CopperPour, str]] = []
    for pour in pcb.pours:
        if pour.net_name == net_name:
            nid = f"POUR:{pour.pour_id}"
            bbox = pour_path_bbox(pour.path)
            cx = (bbox[0] + bbox[2]) * 0.5 if bbox else 0.0
            cy = (bbox[1] + bbox[3]) * 0.5 if bbox else 0.0
            graph.nodes[nid] = PowerGraphNode(
                node_id=nid,
                kind="POUR",
                label=f"POUR:{pour.name or pour.pour_id[:6]}",
                layer_id=pour.layer_id,
                x=cx,
                y=cy,
                pour_id=pour.pour_id,
            )
            graph.pour_node_ids.append(nid)
            net_pours.append((pour, nid))

    net_tracks: list[TrackSegment] = [t for t in pcb.tracks if t.net_name == net_name]
    graph.track_count = len(net_tracks)

    # Build lightweight spatial indices for this net so classify_point, track/pad/via
    # splitting, T-junction checks, and via-in-pad checks stay near O(N log N).
    pad_grid = SpatialHash2D(120.0)
    for comp, pad, nid in net_pads:
        pad_grid.insert(pad_world_aabb(pad, 0.0), (pad, nid))
    via_grid = SpatialHash2D(120.0)
    for via, nid in net_vias:
        vr = via.diameter * 0.5
        via_grid.insert((via.x - vr, via.y - vr, via.x + vr, via.y + vr), (via, nid))

    def ensure_vertex(layer_id: int, x: float, y: float) -> str:
        qx, qy = round(x), round(y)
        nid = f"V:{layer_id}:{qx}:{qy}"
        if nid not in graph.nodes:
            graph.nodes[nid] = PowerGraphNode(
                node_id=nid,
                kind="VERTEX",
                label=f"L{layer_id}({x:.0f},{y:.0f})",
                layer_id=layer_id,
                x=x,
                y=y,
            )
        return nid

    def classify_point(layer_id: int, x: float, y: float, track_w: float = 0.0) -> str:
        pad_tol = max(1.0, track_w * 0.5 + 0.5)
        best_pad: str | None = None
        best_pd = float("inf")
        pqbox = (x, y, x, y)
        for pad, nid in pad_grid.query(pqbox, margin=pad_tol):
            if not pad.is_through_hole and pad.layer_id != layer_id:
                continue
            d = point_to_pad_distance(x, y, pad)
            if d <= pad_tol and d < best_pd:
                best_pd = d
                best_pad = nid
        if best_pad is not None:
            return best_pad

        best_via: str | None = None
        best_vd = float("inf")
        via_extra = max(1.0, track_w * 0.5)
        for via, nid in via_grid.query(pqbox, margin=via_extra):
            d = math.hypot(x - via.x, y - via.y)
            if d <= via.diameter * 0.5 + via_extra and d < best_vd:
                best_vd = d
                best_via = nid
        if best_via is not None:
            return best_via

        return ensure_vertex(layer_id, x, y)

    track_splits: list[list[tuple[float, str]]] = [[] for _ in net_tracks]
    track_bboxes: list[tuple[float, float, float, float]] = []
    track_grids_by_layer: dict[int, SpatialHash2D] = {}

    for idx, seg in enumerate(net_tracks):
        pad_margin = max(1.0, seg.width * 0.5 + 0.5)
        x_min, x_max = (seg.x1, seg.x2) if seg.x1 <= seg.x2 else (seg.x2, seg.x1)
        y_min, y_max = (seg.y1, seg.y2) if seg.y1 <= seg.y2 else (seg.y2, seg.y1)
        sbox = (x_min, y_min, x_max, y_max)
        track_bboxes.append(sbox)
        tg = track_grids_by_layer.get(seg.layer_id)
        if tg is None:
            tg = SpatialHash2D(150.0)
            track_grids_by_layer[seg.layer_id] = tg
        tg.insert((x_min - pad_margin, y_min - pad_margin, x_max + pad_margin, y_max + pad_margin), idx)

        splits = track_splits[idx]
        splits.append((0.0, classify_point(seg.layer_id, seg.x1, seg.y1, seg.width)))
        splits.append((1.0, classify_point(seg.layer_id, seg.x2, seg.y2, seg.width)))

        for pad, nid in pad_grid.query(sbox, margin=pad_margin):
            if not pad.is_through_hole and pad.layer_id != seg.layer_id:
                continue
            if segment_to_pad_distance(seg.x1, seg.y1, seg.x2, seg.y2, pad) <= pad_margin:
                t = _seg_param(pad.x, pad.y, seg.x1, seg.y1, seg.x2, seg.y2)
                splits.append((t, nid))

        for via, nid in via_grid.query(sbox, margin=pad_margin):
            vr = via.diameter * 0.5 + pad_margin
            if point_to_segment_distance(via.x, via.y, seg.x1, seg.y1, seg.x2, seg.y2) <= vr:
                t = _seg_param(via.x, via.y, seg.x1, seg.y1, seg.x2, seg.y2)
                splits.append((t, nid))

    # Track-to-track T-junctions and proper crossings on the same layer (spatial-hashed)
    for i, s1 in enumerate(net_tracks):
        tg = track_grids_by_layer.get(s1.layer_id)
        if tg is None:
            continue
        b1 = track_bboxes[i]
        m1 = max(1.0, s1.width * 0.5 + 0.5)
        for j in tg.query(b1, margin=m1):
            if j <= i:
                continue
            s2 = net_tracks[j]
            tol = max(1.0, (s1.width + s2.width) * 0.25 + 0.5)
            b2 = track_bboxes[j]
            if b1[2] + tol < b2[0] or b2[2] + tol < b1[0] or b1[3] + tol < b2[1] or b2[3] + tol < b1[1]:
                continue

            for px, py in ((s2.x1, s2.y1), (s2.x2, s2.y2)):
                if point_to_segment_distance(px, py, s1.x1, s1.y1, s1.x2, s1.y2) <= tol:
                    nid = classify_point(s1.layer_id, px, py, max(s1.width, s2.width))
                    track_splits[i].append((_seg_param(px, py, s1.x1, s1.y1, s1.x2, s1.y2), nid))
                    track_splits[j].append((_seg_param(px, py, s2.x1, s2.y1, s2.x2, s2.y2), nid))

            for px, py in ((s1.x1, s1.y1), (s1.x2, s1.y2)):
                if point_to_segment_distance(px, py, s2.x1, s2.y1, s2.x2, s2.y2) <= tol:
                    nid = classify_point(s2.layer_id, px, py, max(s1.width, s2.width))
                    track_splits[i].append((_seg_param(px, py, s1.x1, s1.y1, s1.x2, s1.y2), nid))
                    track_splits[j].append((_seg_param(px, py, s2.x1, s2.y1, s2.x2, s2.y2), nid))

            inter = segment_intersection_point(s1.x1, s1.y1, s1.x2, s1.y2, s2.x1, s2.y1, s2.x2, s2.y2)
            if inter is not None:
                ix, iy = inter
                nid = classify_point(s1.layer_id, ix, iy, max(s1.width, s2.width))
                track_splits[i].append((_seg_param(ix, iy, s1.x1, s1.y1, s1.x2, s1.y2), nid))
                track_splits[j].append((_seg_param(ix, iy, s2.x1, s2.y1, s2.x2, s2.y2), nid))

    for idx, seg in enumerate(net_tracks):
        pts = sorted(track_splits[idx], key=lambda item: item[0])
        seg_len_mm = seg.length * MIL_TO_MM
        for k in range(len(pts) - 1):
            t1, u = pts[k]
            t2, v = pts[k + 1]
            if u == v:
                continue
            graph.add_edge(u, v, seg_len_mm * abs(t2 - t1), width_mil=seg.width)

    # Direct via-in-pad connections (spatial-hashed + analytical point_to_pad_distance)
    for _comp, pad, pid in net_pads:
        pbox = pad_world_aabb(pad, 1.0)
        for via, vid in via_grid.query(pbox, margin=0.0):
            if point_to_pad_distance(via.x, via.y, pad) <= via.diameter * 0.5 + 1.0:
                graph.add_edge(pid, vid, 0.0, width_mil=via.diameter)

    # Same-component / overlapping merged pads on same net (spatial-hashed)
    for i, (_c1, p1, nid1) in enumerate(net_pads):
        for p2, nid2 in pad_grid.query(pad_world_aabb(p1, 0.5), margin=0.0):
            if nid2 <= nid1:
                continue
            if not p1.is_through_hole and not p2.is_through_hole and p1.layer_id != p2.layer_id:
                continue
            if point_to_pad_distance(p1.x, p1.y, p2) <= 0.5:
                graph.add_edge(nid1, nid2, 0.0)

    # Pour connectivity: decode each pour ONCE with slab indices (eliminating repeated
    # `_iter_pour_polygons` decoding inside `point_in_pour`).
    def _point_in_compiled_pour(
        px: float,
        py: float,
        rings: list[tuple[list[tuple[float, float]], PolygonSlabIndex]],
        margin: float,
    ) -> bool:
        if (sum(1 for _poly, slab in rings if slab.contains(px, py)) & 1) == 1:
            return True
        if margin > 0.0:
            for poly, slab in rings:
                bx1, by1, bx2, by2 = slab.bbox
                if px < bx1 - margin or px > bx2 + margin or py < by1 - margin or py > by2 + margin:
                    continue
                n = len(poly)
                xj, yj = poly[n - 1]
                for xi, yi in poly:
                    if point_to_segment_distance(px, py, xj, yj, xi, yi) <= margin:
                        return True
                    xj, yj = xi, yi
        return False

    vertices_by_layer: dict[int, list[tuple[str, float, float]]] = defaultdict(list)
    for nid, node in graph.nodes.items():
        if node.kind == "VERTEX":
            vertices_by_layer[node.layer_id].append((nid, node.x, node.y))

    for pour, pour_nid in net_pours:
        raw_polys = _iter_pour_polygons(pour.path)
        if not raw_polys:
            continue
        compiled = [(poly, PolygonSlabIndex(poly)) for poly in raw_polys if len(poly) >= 3]
        if not compiled:
            continue
        px1 = min(s.bbox[0] for _, s in compiled)
        py1 = min(s.bbox[1] for _, s in compiled)
        px2 = max(s.bbox[2] for _, s in compiled)
        py2 = max(s.bbox[3] for _, s in compiled)
        for via, vid in net_vias:
            vm = via.diameter * 0.5 + 1.0
            if px1 - vm <= via.x <= px2 + vm and py1 - vm <= via.y <= py2 + vm:
                if _point_in_compiled_pour(via.x, via.y, compiled, margin=vm):
                    graph.add_edge(pour_nid, vid, 0.0)
        for _comp, pad, pid in net_pads:
            if not pad.is_through_hole and pad.layer_id != pour.layer_id:
                continue
            if px1 - 1.5 <= pad.x <= px2 + 1.5 and py1 - 1.5 <= pad.y <= py2 + 1.5:
                if _point_in_compiled_pour(pad.x, pad.y, compiled, margin=1.5):
                    graph.add_edge(pour_nid, pid, 0.0)
        for nid, vx, vy in vertices_by_layer.get(pour.layer_id, ()):
            if px1 - 1.5 <= vx <= px2 + 1.5 and py1 - 1.5 <= vy <= py2 + 1.5:
                if _point_in_compiled_pour(vx, vy, compiled, margin=1.5):
                    graph.add_edge(pour_nid, nid, 0.0)

    return graph


def _connected_components(graph: PowerNetGraph) -> list[set[str]]:
    visited: set[str] = set()
    comps: list[set[str]] = []
    for nid in graph.nodes:
        if nid in visited:
            continue
        comp: set[str] = set()
        q = deque([nid])
        visited.add(nid)
        while q:
            cur = q.popleft()
            comp.add(cur)
            for nb in graph.adj.get(cur, ()):
                if nb not in visited:
                    visited.add(nb)
                    q.append(nb)
        comps.append(comp)
    return comps


def identify_power_sources_for_pcb(
    pcb: PcbModel,
    graphs: dict[str, PowerNetGraph],
    power_source_hints: dict[str, list[str]] | None = None,
) -> None:
    """Populate `roots`, `root_reasons`, and `source_pad_keys` on every `PowerNetGraph`."""
    pwr_nets = set(graphs.keys()) | {n for n in pcb.nets if POWER_NET_RE.match(n)}
    net_comps: dict[str, list[ComponentItem]] = defaultdict(list)
    for comp in pcb.components.values():
        for n in {p.net_name for p in comp.pads if p.net_name}:
            net_comps[n].append(comp)

    board_area = _estimate_board_area(pcb)
    hints = power_source_hints or {}

    # Pass 1: External power connectors per power net
    conn_pads_by_net: dict[str, list[tuple[ComponentItem, PadWorld]]] = defaultdict(list)
    for net in pwr_nets:
        for comp in net_comps.get(net, ()):
            if CONNECTOR_DESIGNATOR_RE.match(comp.designator.strip()):
                for pad in comp.pads:
                    if pad.net_name == net:
                        conn_pads_by_net[net].append((comp, pad))

    # Pass 2: Iterative propagation across regulators / power switches / diodes / buck inductors
    reg_pads_by_net: dict[str, list[tuple[ComponentItem, PadWorld, str]]] = defaultdict(list)
    reg_seen: dict[str, set[tuple[str, str]]] = defaultdict(set)
    fed_nets: set[str] = {n for n, lst in conn_pads_by_net.items() if lst}

    for _ in range(5):
        changed = False
        for net in sorted(pwr_nets):
            v_net = parse_nominal_voltage(net)
            for comp in net_comps.get(net, ()):
                c_pwr = {p.net_name for p in comp.pads if p.net_name in pwr_nets}
                other_pwr = c_pwr - {net}
                if other_pwr and _is_regulator_or_power_switch(comp, pwr_nets):
                    for up_net in sorted(other_pwr):
                        v_up = parse_nominal_voltage(up_net)
                        flows_in = False
                        if v_up is not None and v_net is not None and v_up > v_net:
                            flows_in = True
                        elif (v_up == v_net or v_up is None or v_net is None) and up_net in fed_nets and not conn_pads_by_net.get(net):
                            flows_in = True
                        if flows_in:
                            for pad in comp.pads:
                                if pad.net_name == net and (comp.comp_id, pad.pad_id) not in reg_seen[net]:
                                    reg_seen[net].add((comp.comp_id, pad.pad_id))
                                    reg_pads_by_net[net].append((comp, pad, f"regulator:{comp.designator}.{pad.pad_num}<-{up_net}"))
                                    if net not in fed_nets:
                                        fed_nets.add(net)
                                        changed = True

                # Buck / LC filter inductor or ferrite bead (`L*`, `FB*`)
                if INDUCTOR_DESIGNATOR_RE.match(comp.designator.strip()) and len(comp.pads) == 2:
                    others = [p for p in comp.pads if p.net_name != net]
                    if len(others) == 1 and others[0].net_name and not GND_NET_RE.match(others[0].net_name):
                        other_net = others[0].net_name
                        ics_on_other = [ic for ic in net_comps.get(other_net, ()) if is_ic_component(ic)]
                        is_boost_input = any(any(pp.net_name == net for pp in ic.pads) for ic in ics_on_other)
                        if not is_boost_input:
                            for pad in comp.pads:
                                if pad.net_name == net and (comp.comp_id, pad.pad_id) not in reg_seen[net]:
                                    reg_seen[net].add((comp.comp_id, pad.pad_id))
                                    reg_pads_by_net[net].append((comp, pad, f"inductor:{comp.designator}.{pad.pad_num}<-{other_net}"))
                                    if net not in fed_nets:
                                        fed_nets.add(net)
                                        changed = True
        if not changed:
            break

    # Populate each graph with Tier 0 (hints) + Tier 1 (power planes) + Tier 2 (upstream comps) + Tier 3 (fallback)
    cap_comp_ids = {cid for cid, c in pcb.components.items() if is_decoupling_cap(c)[0]}
    ic_comp_ids = {cid for cid, c in pcb.components.items() if is_ic_component(c)}

    for net, graph in graphs.items():
        def add_root(nid: str, reason: str, pad_key: tuple[str, str] | None = None) -> None:
            if nid not in graph.nodes:
                return
            if nid not in graph.root_reasons:
                graph.roots.append(nid)
                graph.root_reasons[nid] = reason
            if pad_key is not None:
                graph.source_pad_keys.add(pad_key)

        # Tier 0: explicit caller hints
        hint_des = {d.strip().upper() for d in hints.get(net, ())}
        if hint_des:
            for (cid, pid), nid in graph.pad_node_by_key.items():
                comp = pcb.components.get(cid)
                if comp and comp.designator.strip().upper() in hint_des:
                    add_root(nid, f"hint:{graph.nodes[nid].label}", (cid, pid))

        # Tier 1: True power plane pours (inner layer OR >= 20% of board area)
        for pour in pcb.pours:
            if pour.net_name != net:
                continue
            pour_nid = f"POUR:{pour.pour_id}"
            is_inner = 15 <= pour.layer_id <= 46
            is_large = board_area > 0.0 and pour_path_area(pour.path) >= 0.20 * board_area
            if is_inner or is_large:
                add_root(pour_nid, f"power_plane:{pour.name or pour.pour_id[:6]}(L{pour.layer_id})")

        # Tier 2: Regulators / inductors / external connectors
        for comp, pad, reason in reg_pads_by_net.get(net, ()):
            nid = graph.pad_node_by_key.get((comp.comp_id, pad.pad_id))
            if nid:
                add_root(nid, reason, (comp.comp_id, pad.pad_id))
        for comp, pad in conn_pads_by_net.get(net, ()):
            nid = graph.pad_node_by_key.get((comp.comp_id, pad.pad_id))
            if nid:
                add_root(nid, f"connector:{comp.designator}.{pad.pad_num}", (comp.comp_id, pad.pad_id))

        # Tier 3: Structural fallback per connected component that has no root yet
        root_set = set(graph.roots)
        for cc in _connected_components(graph):
            if cc & root_set:
                continue
            if len(cc) <= 1:
                continue
            # 3a: non-IC, non-decoupling-cap pads (e.g. pass transistors Q*, headers H*, test points TP*)
            other_pads = sorted(
                nid
                for nid in cc
                if graph.nodes[nid].kind == "PAD"
                and graph.nodes[nid].comp_id not in ic_comp_ids
                and graph.nodes[nid].comp_id not in cap_comp_ids
            )
            if other_pads:
                for nid in other_pads:
                    n = graph.nodes[nid]
                    add_root(nid, f"feed_pad:{n.label}", (n.comp_id, n.pad_id))
                    root_set.add(nid)
                continue

            # 3b: power-entry vias (prefer vias not directly overlapping an IC or cap pad)
            cc_vias = sorted(nid for nid in cc if graph.nodes[nid].kind == "VIA")
            if cc_vias:
                free_vias = [
                    vid
                    for vid in cc_vias
                    if not any(
                        graph.nodes[nb].kind == "PAD" and dist <= 1e-6
                        for nb, dist in graph.adj.get(vid, {}).items()
                    )
                ]
                chosen_vias = free_vias or cc_vias
                for vid in chosen_vias:
                    add_root(vid, f"power_via:{graph.nodes[vid].label}")
                    root_set.add(vid)
                continue

            # 3c: open degree-1 trunk feed vertices (synthetic single-layer trunk tests)
            open_vertices = [
                nid for nid in cc if graph.nodes[nid].kind == "VERTEX" and len(graph.adj.get(nid, {})) == 1
            ]
            if open_vertices:
                # Prefer vertex with widest attached trace, breaking ties by node_id
                def _v_score(v_nid: str) -> tuple[float, str]:
                    nb = next(iter(graph.adj[v_nid]))
                    ek = (v_nid, nb) if v_nid < nb else (nb, v_nid)
                    return (-graph.edge_max_width.get(ek, 0.0), v_nid)

                open_vertices.sort(key=_v_score)
                best_v = open_vertices[0]
                add_root(best_v, f"trunk_entry:{graph.nodes[best_v].label}")
                root_set.add(best_v)


def bfs_reachable(
    graph: PowerNetGraph,
    starts: Iterable[str],
    blocked: set[str] | None = None,
) -> set[str]:
    """Pure BFS reachability set from `starts`, forbidden from entering any node in `blocked`."""
    barriers = blocked or set()
    visited: set[str] = set()
    q: deque[str] = deque()
    for s in starts:
        if s in graph.nodes and s not in barriers and s not in visited:
            visited.add(s)
            q.append(s)
    while q:
        cur = q.popleft()
        for nb in graph.adj.get(cur, ()):
            if nb not in barriers and nb not in visited:
                visited.add(nb)
                q.append(nb)
    return visited


def shortest_paths_from_roots(
    graph: PowerNetGraph,
    starts: Iterable[str],
    blocked: set[str] | None = None,
) -> tuple[dict[str, float], dict[str, str | None]]:
    """Compute shortest copper-length paths (mm) from `starts`, breaking ties by BFS hop depth."""
    barriers = blocked or set()
    dist: dict[str, tuple[float, int]] = {}
    prev: dict[str, str | None] = {}
    pq: list[tuple[float, int, str]] = []

    for s in starts:
        if s in graph.nodes and s not in barriers:
            dist[s] = (0.0, 0)
            prev[s] = None
            heapq.heappush(pq, (0.0, 0, s))

    while pq:
        d, hops, u = heapq.heappop(pq)
        if (d, hops) > dist.get(u, (float("inf"), 10**9)):
            continue
        for v, w in graph.adj.get(u, {}).items():
            if v in barriers:
                continue
            cand = (d + w, hops + 1)
            if cand < dist.get(v, (float("inf"), 10**9)):
                dist[v] = cand
                prev[v] = u
                heapq.heappush(pq, (cand[0], cand[1], v))

    return {k: v[0] for k, v in dist.items()}, prev


def reconstruct_path(prev: dict[str, str | None], target: str) -> list[str]:
    """Reconstruct node_id sequence from root to `target`."""
    if target not in prev:
        return []
    path: list[str] = []
    cur: str | None = target
    while cur is not None:
        path.append(cur)
        cur = prev.get(cur)
    path.reverse()
    return path
