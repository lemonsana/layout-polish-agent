"""M3: IC decoupling capacitor spatial, BFS copper-topology & GND-via auditor.

Detects:
  - MISSING_CAP     : Load IC power pin has no same-net decoupling capacitor.
  - TOO_FAR         : Nearest same-net decoupling cap exceeds `max_dist_mm`.
  - UNROUTED        : IC power pin is not electrically routed to the power trunk / cap.
  - REVERSED_ORDER  : Power trunk reaches IC power pin before its decoupling cap
                      (trunk -> IC -> cap instead of trunk -> cap -> IC).
  - DAISY_CHAIN     : Multiple decoupling caps chained in series along one copper path
                      (trunk -> C1 -> C2 [-> ...] -> IC or dead-end tail stub).
  - GND_VIA_TOO_FAR : SMD decoupling cap GND pad is farther than `max_gnd_via_dist_mm`
                      from the nearest same-net ground via.
  - MISSING_GND_VIA : SMD decoupling cap GND pad has no same-net ground via on the board.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

from layout_polish.checkers.constraint_checks_m3 import check_ic_constraints
from layout_polish.checkers.decoupling_constraints import (
    DecouplingConstraint,
    combination_summary,
    evaluate_user_constraints,
    gnd_pad_directly_on_pour,
)
from layout_polish.checkers.constraint_sheet import ConstraintSheetStore, assess_constraint_coverage
from layout_polish.checkers.multilayer_config import dispatch_note, resolve_multilayer_context
from layout_polish.checkers.power_graph import (
    GND_NET_RE,
    IC_DESIGNATOR_RE,
    MIL_TO_MM,
    POWER_NET_RE,
    PowerNetGraph,
    bfs_reachable,
    build_power_net_graph,
    identify_power_sources_for_pcb,
    is_decoupling_cap,
    is_ic_component,
    reconstruct_path,
    shortest_paths_from_roots,
)
from layout_polish.parser.eprj3_loader import ComponentItem, PadWorld, PcbModel, ViaItem


@dataclass
class DecouplingIssue:
    ic_designator: str
    ic_pad_num: str
    power_net: str
    nearest_cap: str | None
    distance_mm: float | None
    issue_type: str  # MISSING_CAP | TOO_FAR | UNROUTED | REVERSED_ORDER | DAISY_CHAIN | GND_VIA_TOO_FAR | MISSING_GND_VIA
    severity: str = "WARN"  # "ERROR" | "WARN"
    layer_id: int | None = None
    x_mil: float | None = None
    y_mil: float | None = None
    detail: str = ""
    routing_path: list[str] = field(default_factory=list)
    daisy_chain_caps: list[str] = field(default_factory=list)
    gnd_net: str | None = None
    gnd_via_distance_mm: float | None = None
    nearest_gnd_via_id: str | None = None
    # Datasheet-constraint provenance (DS_* findings only; "" otherwise).
    constraint_id: str = ""
    datasheet_ref: str = ""
    # Schema v2 (DS_* only; "" otherwise -- see constraint_sheet.py).
    constraint_type: str = ""
    fix_permission: str = ""
    # M3 deepening evidence: routed (copper-path) distance vs geometric,
    # and the threshold + its parameter source for distance rules.
    routed_distance_mm: float | None = None
    threshold_mm: float | None = None
    threshold_source: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ic": self.ic_designator,
            "pin": self.ic_pad_num,
            "net": self.power_net,
            "nearest_cap": self.nearest_cap,
            "distance_mm": round(self.distance_mm, 2) if self.distance_mm is not None else None,
            "issue": self.issue_type,
            "severity": self.severity,
        }
        if self.layer_id is not None:
            out["layerId"] = self.layer_id
        if self.x_mil is not None and self.y_mil is not None:
            out["x_mil"] = round(self.x_mil, 2)
            out["y_mil"] = round(self.y_mil, 2)
        if self.routing_path:
            out["routing_path"] = list(self.routing_path)
        if self.daisy_chain_caps:
            out["daisy_chain_caps"] = list(self.daisy_chain_caps)
        if self.gnd_net is not None:
            out["gnd_net"] = self.gnd_net
        if self.gnd_via_distance_mm is not None:
            out["gnd_via_distance_mm"] = round(self.gnd_via_distance_mm, 2)
        if self.nearest_gnd_via_id is not None:
            out["nearest_gnd_via_id"] = self.nearest_gnd_via_id
        if self.detail:
            out["detail"] = self.detail
        if self.constraint_id:
            out["constraint_id"] = self.constraint_id
        if self.datasheet_ref:
            out["datasheet_ref"] = self.datasheet_ref
        if self.constraint_type:
            out["constraint_type"] = self.constraint_type
        if self.fix_permission:
            out["fix_permission"] = self.fix_permission
        if self.routed_distance_mm is not None:
            out["routed_distance_mm"] = round(self.routed_distance_mm, 2)
        if self.threshold_mm is not None:
            out["threshold_mm"] = self.threshold_mm
            out["threshold_source"] = self.threshold_source
        return out


@dataclass
class DecouplingAuditSummary:
    issues: list[DecouplingIssue]
    checked_ic_pins: int
    checked_caps: int
    counts_by_type: dict[str, int]
    power_sources_by_net: dict[str, list[str]]
    cap_gnd_via_distances_mm: dict[str, float | None]
    # Datasheet-constraint results (empty when no store was passed).
    datasheet_measurements: list[dict[str, Any]] = field(default_factory=list)
    datasheet_checked_chips: list[str] = field(default_factory=list)
    # Per-chip DS coverage (covered vs named gaps); None = sheets not
    # loaded (default off), serialized only when sheets were passed.
    datasheet_coverage: dict[str, Any] | None = None
    # Multilayer dispatch note (Phase 4 hook; empty on the legacy 2-layer
    # route, so 2-layer output is byte-identical).
    dispatch_notes: list[str] = field(default_factory=list)
    # Per-power-net capacitor combination evidence + user-constraint verdicts
    # (empty verdicts when the user supplied no constraints: report only).
    combinations_by_net: dict[str, dict[str, Any]] = field(default_factory=dict)
    user_constraint_verdicts: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "issue_count": len(self.issues),
            "checked_ic_pins": self.checked_ic_pins,
            "checked_caps": self.checked_caps,
            "counts_by_type": dict(self.counts_by_type),
            "power_sources": dict(self.power_sources_by_net),
            "samples": [i.to_dict() for i in self.issues[:15]],
        }
        # Only present when a constraint sheet was applied, so boards without
        # a matching sheet serialize byte-identically to before.
        if self.datasheet_measurements:
            out["datasheet_measurements"] = list(self.datasheet_measurements)
        if self.datasheet_checked_chips:
            out["datasheet_checked_chips"] = list(self.datasheet_checked_chips)
        if self.datasheet_coverage is not None:
            out["datasheet_coverage"] = self.datasheet_coverage
        # Only present off the legacy 2-layer route (see field comment).
        if self.dispatch_notes:
            out["dispatch_notes"] = list(self.dispatch_notes)
        if self.combinations_by_net:
            out["combinations_by_net"] = dict(self.combinations_by_net)
        if self.user_constraint_verdicts:
            out["user_constraint_verdicts"] = list(self.user_constraint_verdicts)
        return out


# Backward-compatible private helpers (re-exported for callers/tests)
def _is_ic(comp: ComponentItem) -> bool:
    return is_ic_component(comp)


def _is_decoupling_cap(comp: ComponentItem) -> tuple[bool, str | None, PadWorld | None]:
    ok, net, pwr_pad, _gnd_pad = is_decoupling_cap(comp)
    return ok, net, pwr_pad


def _format_path_milestones(graph: PowerNetGraph, path_nids: list[str]) -> list[str]:
    out: list[str] = []
    root_set = set(graph.roots)
    for idx, nid in enumerate(path_nids):
        node = graph.nodes.get(nid)
        if node is None:
            continue
        if node.kind in ("PAD", "VIA", "POUR") or (idx == 0 and nid in root_set):
            if not out or out[-1] != node.label:
                out.append(node.label)
    return out


def _nearest_load_ic_pin(
    x: float,
    y: float,
    load_ic_pins: list[tuple[ComponentItem, PadWorld, str]],
) -> tuple[ComponentItem | None, PadWorld | None, float]:
    best_comp: ComponentItem | None = None
    best_pad: PadWorld | None = None
    best_mm = float("inf")
    for comp, pad, _nid in load_ic_pins:
        d_mm = math.hypot(x - pad.x, y - pad.y) * MIL_TO_MM
        if d_mm < best_mm:
            best_mm = d_mm
            best_comp = comp
            best_pad = pad
    return best_comp, best_pad, best_mm


def _is_pin_shielded_by_local_cap(
    graph: PowerNetGraph,
    ic_nid: str,
    same_ic_nids: set[str],
    local_cap_nids: set[str],
    path_to_ic: list[str],
    root_set: set[str],
) -> bool:
    """Return True if power enters a local decoupling cap before reaching `ic_nid`."""
    if not local_cap_nids or not path_to_ic:
        return False

    # Direct connection to a Tier-1 power plane pour (0mm plane entry) is not trace-reversed.
    for nb, dist in graph.adj.get(ic_nid, {}).items():
        if nb in root_set and graph.nodes[nb].kind == "POUR" and dist <= 1e-6:
            return True

    # Scan shortest path backward from ic_nid: if first encountered PAD before ic_nid is a local cap,
    # power flows Trunk -> ... -> local_cap -> ic_nid directly.
    for anc in reversed(path_to_ic[:-1]):
        if anc in local_cap_nids:
            return True
        if anc in same_ic_nids:
            return False
        node = graph.nodes.get(anc)
        if node is not None and node.kind == "PAD":
            # Passed through another component pad (e.g. another IC or resistor) before any local cap
            break

    # Cut-vertex shielding (handles parallel dual-cap stars: Root -> [C1 || C2] -> ic_nid)
    reach_no_local_caps = bfs_reachable(graph, graph.roots, blocked=local_cap_nids)
    if ic_nid not in reach_no_local_caps:
        # Ensure no other pad of the same IC sits strictly after the shielding local cap
        seen_cap = False
        for nid in path_to_ic[:-1]:
            if nid in local_cap_nids:
                seen_cap = True
            elif seen_cap and nid in same_ic_nids:
                seen_cap = False
        if seen_cap:
            return True

    return False


def _detect_daisy_chains(
    graph: PowerNetGraph,
    dist_from_root: dict[str, float],
    prev: dict[str, str | None],
    cap_nodes: dict[str, tuple[ComponentItem, PadWorld]],
    load_ic_pins: list[tuple[ComponentItem, PadWorld, str]],
    max_dist_mm: float,
) -> list[DecouplingIssue]:
    """Detect series-chained decoupling capacitors (`C1 -> C2 [-> ...]`) via blocked BFS."""
    if len(cap_nodes) < 2 or not load_ic_pins:
        return []

    root_set = set(graph.roots)
    load_ic_nids = {nid for _c, _p, nid in load_ic_pins}
    max_cap_hop_mm = max(max_dist_mm * 2.5, 12.0)

    # Identify direct confirmed series edges: prev_cap -> cap_nid
    parent_cap_of: dict[str, str] = {}
    children_caps_of: dict[str, list[str]] = defaultdict(list)

    for cap_nid in sorted(cap_nodes.keys()):
        if cap_nid not in dist_from_root:
            continue
        path = reconstruct_path(prev, cap_nid)
        if len(path) < 2:
            continue

        # Walk backward from cap_nid to find immediate preceding non-VERTEX milestone
        prev_cap: str | None = None
        for anc in reversed(path[:-1]):
            if anc in cap_nodes:
                prev_cap = anc
                break
            if anc in root_set:
                break
            node = graph.nodes.get(anc)
            if node is not None and node.kind in ("PAD", "POUR", "VIA"):
                break
        if prev_cap is None:
            continue

        # Must be a local copper link, not two distant caps on opposite ends of a long bus
        hop_mm = dist_from_root[cap_nid] - dist_from_root.get(prev_cap, 0.0)
        if hop_mm > max_cap_hop_mm:
            continue

        # Blocked-BFS independence check: confirm cap_nid has NO independent parallel trunk path
        prev_path = reconstruct_path(prev, prev_cap)
        behind_ic = any(n in load_ic_nids for n in prev_path)
        barriers = {prev_cap} if behind_ic else ({prev_cap} | load_ic_nids)
        reach = bfs_reachable(graph, graph.roots, blocked=barriers)
        if cap_nid in reach:
            continue

        parent_cap_of[cap_nid] = prev_cap
        children_caps_of[prev_cap].append(cap_nid)

    if not parent_cap_of:
        return []

    # Extract maximal chains starting at chain heads (caps that have children but no cap parent)
    chain_heads = sorted(c for c in children_caps_of if c not in parent_cap_of)
    maximal_chains: list[list[str]] = []

    def _dfs_chains(cur: str, acc: list[str]) -> None:
        kids = sorted(children_caps_of.get(cur, ()))
        if not kids:
            if len(acc) >= 2:
                maximal_chains.append(list(acc))
            return
        for k in kids:
            acc.append(k)
            _dfs_chains(k, acc)
            acc.pop()

    for head in chain_heads:
        _dfs_chains(head, [head])

    issues: list[DecouplingIssue] = []
    seen_chains: set[tuple[str, ...]] = set()

    for chain in maximal_chains:
        cap_des_list = [cap_nodes[nid][0].designator for nid in chain]
        chain_key = tuple(cap_des_list)
        if chain_key in seen_chains:
            continue
        seen_chains.add(chain_key)

        # Find nearest load IC pin (checking all caps in the chain)
        best_ic_comp: ComponentItem | None = None
        best_ic_pad: PadWorld | None = None
        best_ic_dist = float("inf")
        best_cap_for_ic = cap_des_list[-1]
        for nid in chain:
            c_comp, c_pad = cap_nodes[nid]
            ic_c, ic_p, d_mm = _nearest_load_ic_pin(c_pad.x, c_pad.y, load_ic_pins)
            if d_mm < best_ic_dist:
                best_ic_dist = d_mm
                best_ic_comp = ic_c
                best_ic_pad = ic_p
                best_cap_for_ic = c_comp.designator

        # Exclude distant regulator/connector output filter banks not associated with any load IC
        head_path = reconstruct_path(prev, chain[0])
        directly_off_source = False
        for anc in reversed(head_path[:-1]):
            node = graph.nodes.get(anc)
            if anc in root_set and node is not None and node.kind == "PAD":
                directly_off_source = True
                break
            if node is not None and node.kind in ("PAD", "VIA", "POUR"):
                break

        if directly_off_source and best_ic_dist > max_dist_mm:
            continue
        if best_ic_dist > max(max_dist_mm * 3.0, 15.0):
            continue

        tail_nid = chain[-1]
        tail_comp, tail_pad = cap_nodes[tail_nid]
        tail_path = _format_path_milestones(graph, reconstruct_path(prev, tail_nid))
        issues.append(
            DecouplingIssue(
                ic_designator=best_ic_comp.designator if best_ic_comp else "",
                ic_pad_num=best_ic_pad.pad_num if best_ic_pad else "",
                power_net=graph.net_name,
                nearest_cap=best_cap_for_ic,
                distance_mm=best_ic_dist if math.isfinite(best_ic_dist) else None,
                issue_type="DAISY_CHAIN",
                severity="WARN",
                layer_id=tail_pad.layer_id,
                x_mil=tail_pad.x,
                y_mil=tail_pad.y,
                routing_path=tail_path,
                daisy_chain_caps=cap_des_list,
                detail=(
                    f"检测到 {len(cap_des_list)} 颗去耦电容沿单一铜线串联（{' -> '.join(cap_des_list)}），"
                    f"建议改为从电源主干/铺铜独立分支或就近各自直连对应芯片电源脚。"
                ),
            )
        )

    return issues


def _collect_decoupling_caps(pcb: PcbModel) -> tuple[
    dict[str, list[tuple[ComponentItem, PadWorld, PadWorld]]],
    list[tuple[ComponentItem, str, PadWorld, PadWorld]],
]:
    """Collect decoupling capacitors grouped by power net."""
    # 1. Collect all decoupling capacitors grouped by power net
    caps_by_net: dict[str, list[tuple[ComponentItem, PadWorld, PadWorld]]] = defaultdict(list)
    all_caps: list[tuple[ComponentItem, str, PadWorld, PadWorld]] = []
    for comp in sorted(pcb.components.values(), key=lambda c: c.designator):
        ok, pnet, pwr_pad, gnd_pad = is_decoupling_cap(comp)
        if ok and pnet and pwr_pad and gnd_pad:
            caps_by_net[pnet].append((comp, pwr_pad, gnd_pad))
            all_caps.append((comp, pnet, pwr_pad, gnd_pad))
    return caps_by_net, all_caps


def _collect_load_ic_pins(
    pcb: PcbModel, graphs: dict[str, PowerNetGraph]
) -> tuple[
    dict[str, list[tuple[ComponentItem, PadWorld, str]]],
    dict[tuple[str, str], set[str]],
]:
    """Collect load IC power pins per power net (excluding power-source output pads)."""
    # Collect load IC power pins per power net (excluding power-source output pads like LDO VOUT)
    load_ic_pins_by_net: dict[str, list[tuple[ComponentItem, PadWorld, str]]] = defaultdict(list)
    ic_all_pad_nids_by_net: dict[tuple[str, str], set[str]] = defaultdict(set)

    for comp in sorted(pcb.components.values(), key=lambda c: c.designator):
        if not is_ic_component(comp):
            continue
        for pad in sorted(comp.pads, key=lambda p: p.pad_num):
            if not POWER_NET_RE.match(pad.net_name):
                continue
            graph = graphs[pad.net_name]
            if (comp.comp_id, pad.pad_id) in graph.source_pad_keys:
                continue
            ic_nid = graph.pad_node_by_key.get((comp.comp_id, pad.pad_id), "")
            load_ic_pins_by_net[pad.net_name].append((comp, pad, ic_nid))
            if ic_nid:
                ic_all_pad_nids_by_net[(pad.net_name, comp.comp_id)].add(ic_nid)
    return load_ic_pins_by_net, ic_all_pad_nids_by_net


@dataclass
class _NetAuditContext:
    """Per-power-net state shared by the single-pin M3 checks (3a-3d)."""

    graph: PowerNetGraph
    net: str
    net_caps: list[tuple[ComponentItem, PadWorld, PadWorld]]
    load_pins: list[tuple[ComponentItem, PadWorld, str]]
    cap_nodes: dict[str, tuple[ComponentItem, PadWorld]]
    cap_owner_ic: dict[str, str]
    ic_all_pad_nids_by_net: dict[tuple[str, str], set[str]]
    dist_from_root: dict[str, float]
    prev: dict[str, str | None]
    spt_children: dict[str, list[str]]
    load_ic_nid_set: set[str]
    root_set: set[str]
    has_copper: bool
    local_radius_mm: float
    max_dist_mm: float


def _prepare_net_context(
    graph: PowerNetGraph,
    net: str,
    net_caps: list[tuple[ComponentItem, PadWorld, PadWorld]],
    load_pins: list[tuple[ComponentItem, PadWorld, str]],
    ic_all_pad_nids_by_net: dict[tuple[str, str], set[str]],
    max_dist_mm: float,
) -> _NetAuditContext:
    """Build shortest-path state for one power net (cap nodes, roots, SPT children)."""
    local_radius_mm = max(max_dist_mm * 1.4, 7.0)
    cap_nodes: dict[str, tuple[ComponentItem, PadWorld]] = {}
    cap_owner_ic: dict[str, str] = {}
    for c_comp, c_ppad, _c_gpad in net_caps:
        cnid = graph.pad_node_by_key.get((c_comp.comp_id, c_ppad.pad_id))
        if cnid:
            cap_nodes[cnid] = (c_comp, c_ppad)
            owner_ic, _owner_pad, _owner_d = _nearest_load_ic_pin(c_ppad.x, c_ppad.y, load_pins)
            if owner_ic is not None:
                cap_owner_ic[cnid] = owner_ic.comp_id

    has_copper = graph.track_count > 0 or bool(graph.via_node_ids) or bool(graph.pour_node_ids)
    dist_from_root: dict[str, float] = {}
    prev: dict[str, str | None] = {}
    if has_copper and graph.roots:
        dist_from_root, prev = shortest_paths_from_roots(graph, graph.roots)

    # Build shortest-path tree children for dead-end stub detection
    spt_children: dict[str, list[str]] = defaultdict(list)
    for nid, p in prev.items():
        if p is not None:
            spt_children[p].append(nid)

    load_ic_nid_set = {nid for _c, _p, nid in load_pins if nid}
    root_set = set(graph.roots)
    return _NetAuditContext(
        graph=graph,
        net=net,
        net_caps=net_caps,
        load_pins=load_pins,
        cap_nodes=cap_nodes,
        cap_owner_ic=cap_owner_ic,
        ic_all_pad_nids_by_net=ic_all_pad_nids_by_net,
        dist_from_root=dist_from_root,
        prev=prev,
        spt_children=spt_children,
        load_ic_nid_set=load_ic_nid_set,
        root_set=root_set,
        has_copper=has_copper,
        local_radius_mm=local_radius_mm,
        max_dist_mm=max_dist_mm,
    )


def _audit_pin_presence_and_distance(
    ctx: _NetAuditContext,
    comp: ComponentItem,
    pad: PadWorld,
    ic_nid: str,
    issues: list[DecouplingIssue],
) -> bool:
    """Run M3 checks 3a-3c for one load IC power pin; return True if the 3d order check should run."""
    # 3a. Missing cap
    if not ctx.net_caps:
        issues.append(
            DecouplingIssue(
                ic_designator=comp.designator,
                ic_pad_num=pad.pad_num,
                power_net=ctx.net,
                nearest_cap=None,
                distance_mm=None,
                issue_type="MISSING_CAP",
                severity="ERROR",
                layer_id=pad.layer_id,
                x_mil=pad.x,
                y_mil=pad.y,
                detail=f"电源网络 {ctx.net} 未检测到任何去耦电容。",
            )
        )
        return False

    # 3b. Spatial distance to nearest decoupling cap
    best_cap_des: str | None = None
    best_mm = float("inf")
    for c_comp, c_ppad, _ in ctx.net_caps:
        d_mm = math.hypot(pad.x - c_ppad.x, pad.y - c_ppad.y) * MIL_TO_MM
        if d_mm < best_mm:
            best_mm = d_mm
            best_cap_des = c_comp.designator

    # Routed (copper-path) distance from IC pin to the nearest cap: the
    # graph already knows it; geometric distance alone hides detours.
    routed_mm: float | None = None
    if ic_nid and best_cap_des:
        dist_from_ic, _prev_ic = shortest_paths_from_roots(ctx.graph, [ic_nid])
        for cnid, (c_comp, _c_ppad) in ctx.cap_nodes.items():
            if c_comp.designator == best_cap_des and cnid in dist_from_ic:
                routed_mm = dist_from_ic[cnid]
                break
    if best_mm > ctx.max_dist_mm:
        issues.append(
            DecouplingIssue(
                ic_designator=comp.designator,
                ic_pad_num=pad.pad_num,
                power_net=ctx.net,
                nearest_cap=best_cap_des,
                distance_mm=best_mm,
                routed_distance_mm=routed_mm,
                threshold_mm=ctx.max_dist_mm,
                threshold_source="experience",
                issue_type="TOO_FAR",
                severity="WARN",
                layer_id=pad.layer_id,
                x_mil=pad.x,
                y_mil=pad.y,
                detail=f"最近去耦电容 {best_cap_des} 距 {comp.designator}.{pad.pad_num} 为 {best_mm:.2f}mm（超过 {ctx.max_dist_mm:.1f}mm）。",
            )
        )

    # 3b2. Geometric pass but routed detour: REVIEW-level risk only --
    # loop inductance follows the copper path, not the straight line.
    if (
        best_mm <= ctx.max_dist_mm
        and routed_mm is not None
        and routed_mm > ctx.max_dist_mm
        and routed_mm > max(3.0 * best_mm, best_mm + 10.0)
    ):
        issues.append(
            DecouplingIssue(
                ic_designator=comp.designator,
                ic_pad_num=pad.pad_num,
                power_net=ctx.net,
                nearest_cap=best_cap_des,
                distance_mm=best_mm,
                routed_distance_mm=routed_mm,
                threshold_mm=ctx.max_dist_mm,
                threshold_source="experience",
                issue_type="ROUTED_PATH_DETOUR",
                severity="WARN",
                layer_id=pad.layer_id,
                x_mil=pad.x,
                y_mil=pad.y,
                detail=(
                    f"去耦电容 {best_cap_des} 几何距 {comp.designator}.{pad.pad_num} "
                    f"{best_mm:.2f}mm，但铜路径长 {routed_mm:.2f}mm，存在明显绕行；"
                    "回路电感取决于实际路径，请人工复核（非高频性能结论）。"
                ),
            )
        )

    # 3c. Copper connectivity (UNROUTED)
    if not ctx.has_copper or not ic_nid or ic_nid not in ctx.dist_from_root:
        issues.append(
            DecouplingIssue(
                ic_designator=comp.designator,
                ic_pad_num=pad.pad_num,
                power_net=ctx.net,
                nearest_cap=best_cap_des,
                distance_mm=best_mm if math.isfinite(best_mm) else None,
                issue_type="UNROUTED",
                severity="ERROR",
                layer_id=pad.layer_id,
                x_mil=pad.x,
                y_mil=pad.y,
                detail=(
                    f"电源网络 {ctx.net} 尚未布线。"
                    if not ctx.has_copper
                    else f"{comp.designator}.{pad.pad_num} 在 {ctx.net} 铜线图中未连通至电源主干入口。"
                ),
            )
        )
        return False

    return True


def _audit_pin_topology_order(
    ctx: _NetAuditContext,
    comp: ComponentItem,
    pad: PadWorld,
    ic_nid: str,
    issues: list[DecouplingIssue],
) -> None:
    """Run M3 check 3d (BFS trunk -> cap -> IC order) for one load IC power pin."""
    # 3d. BFS topology order check (Trunk -> Cap -> IC vs Trunk -> IC -> Cap)
    local_caps: list[tuple[float, str, str]] = []
    for cnid, (c_comp, c_ppad) in ctx.cap_nodes.items():
        if cnid not in ctx.dist_from_root:
            continue
        d_mm = math.hypot(pad.x - c_ppad.x, pad.y - c_ppad.y) * MIL_TO_MM
        if d_mm <= ctx.max_dist_mm or (d_mm <= ctx.local_radius_mm and ctx.cap_owner_ic.get(cnid) == comp.comp_id):
            local_caps.append((d_mm, cnid, c_comp.designator))
    if not local_caps:
        return

    local_caps.sort(key=lambda item: (item[0], item[2]))
    local_cap_nids = {cnid for _, cnid, _ in local_caps}
    same_ic_nids = ctx.ic_all_pad_nids_by_net[(ctx.net, comp.comp_id)]
    path_to_ic = reconstruct_path(ctx.prev, ic_nid)

    if _is_pin_shielded_by_local_cap(ctx.graph, ic_nid, same_ic_nids, local_cap_nids, path_to_ic, ctx.root_set):
        return

    reach_without_ic = bfs_reachable(ctx.graph, ctx.graph.roots, blocked={ic_nid})
    reach_without_same_ic = (
        bfs_reachable(ctx.graph, ctx.graph.roots, blocked=same_ic_nids)
        if len(same_ic_nids) > 1
        else reach_without_ic
    )

    for cap_dist_mm, cap_nid, cap_des in local_caps:
        path_to_cap = reconstruct_path(ctx.prev, cap_nid)
        if not path_to_cap:
            continue

        # R1: Direct pin-before-cap (blocking this IC pin disconnects cap, or IC pin is on shortest path to cap)
        direct_reversed = (cap_nid not in reach_without_ic) or (ic_nid in path_to_cap)
        # R2: Same-IC-before-cap (power enters same IC first, then reaches cap further downstream)
        same_ic_reversed = (
            cap_nid not in reach_without_same_ic
            and ctx.dist_from_root[ic_nid] < ctx.dist_from_root[cap_nid]
        )
        # R3: Cap hangs off a long dead-end side stub farther from trunk than IC pin
        dead_end_stub = False
        if not direct_reversed and not same_ic_reversed and ctx.dist_from_root[ic_nid] + 0.5 < ctx.dist_from_root[cap_nid]:
            # Check if cap subtree contains zero load IC pins (pure dead-end stub)
            sub_stack = [cap_nid]
            has_downstream_ic = False
            while sub_stack:
                cur_n = sub_stack.pop()
                for ch in ctx.spt_children.get(cur_n, ()):
                    if ch in ctx.load_ic_nid_set:
                        has_downstream_ic = True
                        break
                    sub_stack.append(ch)
                if has_downstream_ic:
                    break
            if not has_downstream_ic:
                # Compute lowest common ancestor (branch junction) between path_to_ic and path_to_cap
                lca = path_to_ic[0]
                for a, b in zip(path_to_ic, path_to_cap):
                    if a == b:
                        lca = a
                    else:
                        break
                d_lca = ctx.dist_from_root.get(lca, 0.0)
                if (ctx.dist_from_root[cap_nid] - d_lca) > (ctx.dist_from_root[ic_nid] - d_lca) + 1.0:
                    dead_end_stub = True

        if direct_reversed or same_ic_reversed or dead_end_stub:
            milestones = _format_path_milestones(ctx.graph, path_to_cap)
            reason_text = (
                f"电源走线顺序反了：主干先经过芯片引脚 {comp.designator}.{pad.pad_num} 再到达去耦电容 {cap_des}"
                if (direct_reversed or same_ic_reversed)
                else f"去耦电容 {cap_des} 挂在芯片引脚 {comp.designator}.{pad.pad_num} 旁的长分支末端，主干先到达芯片再到达电容"
            )
            issues.append(
                DecouplingIssue(
                    ic_designator=comp.designator,
                    ic_pad_num=pad.pad_num,
                    power_net=ctx.net,
                    nearest_cap=cap_des,
                    distance_mm=cap_dist_mm,
                    issue_type="REVERSED_ORDER",
                    severity="ERROR",
                    layer_id=pad.layer_id,
                    x_mil=pad.x,
                    y_mil=pad.y,
                    routing_path=milestones,
                    detail=f"{reason_text}（路径: {' -> '.join(milestones)}）。",
                )
            )
            break


def _audit_single_load_pin(
    ctx: _NetAuditContext,
    comp: ComponentItem,
    pad: PadWorld,
    ic_nid: str,
    issues: list[DecouplingIssue],
) -> None:
    """Run M3 checks 3a-3d for one load IC power pin (missing cap, distance, unrouted, order)."""
    if _audit_pin_presence_and_distance(ctx, comp, pad, ic_nid, issues):
        _audit_pin_topology_order(ctx, comp, pad, ic_nid, issues)


def _audit_cap_gnd_vias(
    pcb: PcbModel,
    all_caps: list[tuple[ComponentItem, str, PadWorld, PadWorld]],
    load_ic_pins_by_net: dict[str, list[tuple[ComponentItem, PadWorld, str]]],
    max_dist_mm: float,
    max_gnd_via_dist_mm: float,
) -> tuple[list[DecouplingIssue], dict[str, float | None]]:
    """Check each decoupling cap GND pad against the nearest same-net ground via (step 4)."""
    issues: list[DecouplingIssue] = []
    # 4. Capacitor GND pad to nearest same-net ground via distance check
    vias_by_net: dict[str, list[ViaItem]] = defaultdict(list)
    for via in pcb.vias:
        if via.net_name and GND_NET_RE.match(via.net_name):
            vias_by_net[via.net_name].append(via)

    cap_gnd_via_distances_mm: dict[str, float | None] = {}
    for c_comp, pnet, pwr_pad, gnd_pad in all_caps:
        load_pins = load_ic_pins_by_net.get(pnet, [])
        assoc_ic, assoc_pad, assoc_dist = _nearest_load_ic_pin(pwr_pad.x, pwr_pad.y, load_pins)
        ic_des = assoc_ic.designator if (assoc_ic and assoc_dist <= max(max_dist_mm * 3.0, 15.0)) else ""
        ic_pin = assoc_pad.pad_num if (assoc_pad and ic_des) else ""

        if gnd_pad.is_through_hole:
            cap_gnd_via_distances_mm[c_comp.designator] = 0.0
            continue

        same_gnd_vias = vias_by_net.get(gnd_pad.net_name, [])
        if not same_gnd_vias and gnd_pad_directly_on_pour(pcb, gnd_pad):
            # Pad already sits on same-net filled pour: connected to the
            # reference plane; a via is not missing.
            cap_gnd_via_distances_mm[c_comp.designator] = 0.0
            continue
        if not same_gnd_vias:
            cap_gnd_via_distances_mm[c_comp.designator] = None
            issues.append(
                DecouplingIssue(
                    ic_designator=ic_des,
                    ic_pad_num=ic_pin,
                    power_net=pnet,
                    nearest_cap=c_comp.designator,
                    distance_mm=None,
                    issue_type="MISSING_GND_VIA",
                    severity="WARN",
                    layer_id=gnd_pad.layer_id,
                    x_mil=gnd_pad.x,
                    y_mil=gnd_pad.y,
                    gnd_net=gnd_pad.net_name,
                    gnd_via_distance_mm=None,
                    detail=f"去耦电容 {c_comp.designator} 的地焊盘（{gnd_pad.net_name}）在板内未检测到同网络地过孔。",
                )
            )
            continue

        best_via: ViaItem | None = None
        best_via_mm = float("inf")
        for via in same_gnd_vias:
            d_mm = math.hypot(via.x - gnd_pad.x, via.y - gnd_pad.y) * MIL_TO_MM
            if d_mm < best_via_mm:
                best_via_mm = d_mm
                best_via = via

        cap_gnd_via_distances_mm[c_comp.designator] = round(best_via_mm, 2)
        if best_via_mm > max_gnd_via_dist_mm:
            issues.append(
                DecouplingIssue(
                    ic_designator=ic_des,
                    ic_pad_num=ic_pin,
                    power_net=pnet,
                    nearest_cap=c_comp.designator,
                    distance_mm=best_via_mm,
                    issue_type="GND_VIA_TOO_FAR",
                    severity="WARN",
                    layer_id=gnd_pad.layer_id,
                    x_mil=gnd_pad.x,
                    y_mil=gnd_pad.y,
                    gnd_net=gnd_pad.net_name,
                    gnd_via_distance_mm=best_via_mm,
                    threshold_mm=max_gnd_via_dist_mm,
                    threshold_source="experience",
                    nearest_gnd_via_id=best_via.via_id if best_via else None,
                    detail=(
                        f"去耦电容 {c_comp.designator} 的 {gnd_pad.net_name} 焊盘到最近同网络地过孔距离为 "
                        f"{best_via_mm:.2f}mm（超过 {max_gnd_via_dist_mm:.1f}mm），建议就近打地过孔以减小回流环路电感。"
                    ),
                )
            )
    return issues, cap_gnd_via_distances_mm


def audit_decoupling(
    pcb: PcbModel,
    max_dist_mm: float = 5.0,
    max_gnd_via_dist_mm: float = 3.0,
    power_source_hints: dict[str, list[str]] | None = None,
    constraint_sheets: ConstraintSheetStore | None = None,
    component_models: dict[str, str] | None = None,
    schematic_values: dict[str, str] | None = None,
    multilayer_config: Any | None = None,
    role_table: Any | None = None,
    role_overrides: Any | None = None,
    user_constraints: list[DecouplingConstraint] | None = None,
) -> DecouplingAuditSummary:
    """Run full M3 decoupling audit (spatial distance, BFS topology order, daisy-chain, GND via).

    When ``constraint_sheets`` is given, every IC whose model matches a
    sheet is additionally checked against its datasheet constraints
    (pin-net match, exposed-pad GND, tab not grounded, INPUT cap value,
    input-cap-close measurement).  Default ``None`` = the sheet check is
    off and the output is byte-identical to before.

    Phase 4 hook: the multilayer dispatch runs at this entry (keyed by
    the role table, never by inferred layer count). On the legacy 2-layer
    route the dispatch records nothing and the audit is unchanged; on
    multilayer / unsupported / unknown routes a dispatch note is attached
    (`dispatch_notes`). No multilayer-specific M3 branch exists yet -- the
    hook is the routing decision, recorded for the branches to come.
    """
    _mcfg, _mtable, _mdispatch = resolve_multilayer_context(
        pcb, config=multilayer_config, role_table=role_table, role_overrides=role_overrides,
    )
    _dnote = dispatch_note(_mdispatch)
    caps_by_net, all_caps = _collect_decoupling_caps(pcb)

    # 2. Identify all power nets touched by ICs or decoupling caps and build their copper graphs
    relevant_pwr_nets: set[str] = set(caps_by_net.keys())
    for comp in pcb.components.values():
        if not is_ic_component(comp):
            continue
        for pad in comp.pads:
            if POWER_NET_RE.match(pad.net_name):
                relevant_pwr_nets.add(pad.net_name)

    graphs: dict[str, PowerNetGraph] = {
        net: build_power_net_graph(pcb, net) for net in sorted(relevant_pwr_nets)
    }
    identify_power_sources_for_pcb(pcb, graphs, power_source_hints=power_source_hints)

    power_sources_by_net: dict[str, list[str]] = {
        net: list(dict.fromkeys(graphs[net].root_reasons[r] for r in graphs[net].roots))
        for net in sorted(graphs.keys())
        if graphs[net].roots
    }

    issues: list[DecouplingIssue] = []
    checked_ic_pins = 0

    load_ic_pins_by_net, ic_all_pad_nids_by_net = _collect_load_ic_pins(pcb, graphs)

    # 3. Per-power-net spatial, connectivity, BFS order, and daisy-chain checks
    for net in sorted(relevant_pwr_nets):
        graph = graphs[net]
        net_caps = caps_by_net.get(net, [])
        load_pins = load_ic_pins_by_net.get(net, [])

        ctx = _prepare_net_context(
            graph, net, net_caps, load_pins, ic_all_pad_nids_by_net, max_dist_mm
        )
        for comp, pad, ic_nid in load_pins:
            checked_ic_pins += 1
            _audit_single_load_pin(ctx, comp, pad, ic_nid, issues)

        # 3e. Multi-capacitor series daisy-chain detection
        if ctx.has_copper and graph.roots:
            issues.extend(
                _detect_daisy_chains(
                    graph=graph,
                    dist_from_root=ctx.dist_from_root,
                    prev=ctx.prev,
                    cap_nodes=ctx.cap_nodes,
                    load_ic_pins=load_pins,
                    max_dist_mm=max_dist_mm,
                )
            )

    gnd_issues, cap_gnd_via_distances_mm = _audit_cap_gnd_vias(
        pcb, all_caps, load_ic_pins_by_net, max_dist_mm, max_gnd_via_dist_mm
    )
    issues.extend(gnd_issues)

    counts = dict(sorted(Counter(i.issue_type for i in issues).items()))
    ds_measurements: list[dict[str, Any]] = []
    ds_chips: list[str] = []
    ds_coverage = None
    if constraint_sheets is not None:
        ds_coverage = assess_constraint_coverage(
            constraint_sheets, _ic_chip_models(pcb, component_models))
        ds_issues, ds_measurements, ds_chips = _apply_constraint_sheets_m3(
            pcb, constraint_sheets, component_models, schematic_values
        )
        issues.extend(ds_issues)
        counts = dict(sorted(Counter(i.issue_type for i in issues).items()))
    combinations = {
        net: combination_summary(caps_by_net.get(net, []))
        for net in sorted(relevant_pwr_nets)
    }
    nearest_by_net: dict[str, float | None] = {}
    for net in sorted(relevant_pwr_nets):
        dists = [
            math.hypot(pad.x - c_ppad.x, pad.y - c_ppad.y) * MIL_TO_MM
            for _c, pad, _n in load_ic_pins_by_net.get(net, [])
            for _cc, c_ppad, _cg in caps_by_net.get(net, [])
        ]
        nearest_by_net[net] = min(dists) if dists else None
    verdicts = evaluate_user_constraints(user_constraints, combinations, nearest_by_net)
    for rec in verdicts:
        if rec["verdict"] == "REVIEW":
            issues.append(DecouplingIssue(
                ic_designator=rec["ic_designator"], ic_pad_num="",
                power_net=rec["power_net"], nearest_cap=None, distance_mm=None,
                issue_type="CAP_COMBINATION", severity="WARN",
                detail="用户去耦约束不满足：" + "; ".join(rec.get("problems", [])),
            ))
    counts = dict(sorted(Counter(i.issue_type for i in issues).items()))
    return DecouplingAuditSummary(
        issues=issues,
        checked_ic_pins=checked_ic_pins,
        checked_caps=len(all_caps),
        counts_by_type=counts,
        power_sources_by_net=power_sources_by_net,
        cap_gnd_via_distances_mm=cap_gnd_via_distances_mm,
        datasheet_measurements=ds_measurements,
        datasheet_checked_chips=ds_chips,
        datasheet_coverage=ds_coverage,
        dispatch_notes=[_dnote] if _dnote is not None else [],
        combinations_by_net=combinations,
        user_constraint_verdicts=verdicts,
    )


def _ic_chip_models(pcb, component_models):
    """(designator, model|None) for IC-designator components (DS scope)."""
    out = []
    for comp in pcb.components.values():
        if not IC_DESIGNATOR_RE.match(comp.designator.strip()):
            continue
        model = (component_models or {}).get(comp.designator) or (
            comp.attrs.get("Manufacturer Part")
            or comp.attrs.get("Name")
            or comp.attrs.get("Value")
        )
        out.append((comp.designator, model))
    return out


def _apply_constraint_sheets_m3(
    pcb: PcbModel,
    store: ConstraintSheetStore,
    component_models: dict[str, str] | None,
    schematic_values: dict[str, str] | None,
) -> tuple[list[DecouplingIssue], list[dict[str, Any]], list[str]]:
    """Check every IC with a matching constraint sheet (M3 subset).

    The model comes from the caller (schematic) when available; the PCB
    attrs fallback exists only for future loaders -- real ``.eprj3`` PCB
    components carry no model attrs, so without a schematic this finds
    nothing (by design: no model, no check, no guess).
    """
    issues: list[DecouplingIssue] = []
    measurements: list[dict[str, Any]] = []
    chips: list[str] = []
    for comp in pcb.components.values():
        # Designator test only (no >= 4-pad floor): 3-pin LDOs (SOT-223,
        # SOT23-3) are chips too, and the sheet match below is the real
        # gate -- a component whose model matches no sheet is skipped.
        if not IC_DESIGNATOR_RE.match(comp.designator.strip()):
            continue
        model = (component_models or {}).get(comp.designator)
        if not model:
            model = (
                comp.attrs.get("Manufacturer Part")
                or comp.attrs.get("Name")
                or comp.attrs.get("Value")
            )
        sheet = store.get_for(model, comp.designator) if model else None
        if sheet is None:
            continue
        findings, chip_measurements = check_ic_constraints(
            pcb, comp, sheet, values_by_des=schematic_values
        )
        chips.append(comp.designator)
        measurements.extend(chip_measurements)
        for f in findings:
            issues.append(
                DecouplingIssue(
                    ic_designator=f.designator,
                    ic_pad_num=f.pin_num,
                    power_net=f.net_name,
                    nearest_cap=None,
                    distance_mm=None,
                    issue_type=f.code,
                    severity=f.severity,
                    layer_id=f.layer_id,
                    x_mil=f.x_mil,
                    y_mil=f.y_mil,
                    detail=f"{f.detail} 建议：{f.recommendation}",
                    constraint_id=f.constraint_id,
                    datasheet_ref=f.datasheet_ref,
                    constraint_type=f.constraint_type,
                    fix_permission=f.fix_permission,
                )
            )
    return issues, measurements, chips


def check_decoupling(
    pcb: PcbModel,
    max_dist_mm: float = 5.0,
    max_gnd_via_dist_mm: float = 3.0,
    power_source_hints: dict[str, list[str]] | None = None,
) -> list[DecouplingIssue]:
    """Check IC decoupling proximity, BFS copper routing topology, daisy-chaining & GND vias."""
    return audit_decoupling(
        pcb,
        max_dist_mm=max_dist_mm,
        max_gnd_via_dist_mm=max_gnd_via_dist_mm,
        power_source_hints=power_source_hints,
    ).issues
