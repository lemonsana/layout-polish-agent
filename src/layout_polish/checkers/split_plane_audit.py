"""M5 sub-engine: Exact 2D trace-to-reference-plane split & slot crossing detection."""

from __future__ import annotations

import math

from layout_polish.checkers.copper_index import (
    CopperLayerIndex,
    find_reference_layer,
    stitch_net_tracks_to_polylines,
)
from layout_polish.checkers.power_graph import MIL_TO_MM
from layout_polish.checkers.power_plane_models import SplitPlaneCrossing
from layout_polish.parser.eprj3_loader import PcbModel


def _classify_signal(
    net_name: str,
    *,
    high_speed_nets: set[str],
    analog_nets: set[str],
    switching_nets: set[str],
    clock_nets: set[str],
) -> str:
    if net_name in switching_nets:
        return "SWITCHING"
    if net_name in high_speed_nets:
        return "HIGH_SPEED"
    if net_name in analog_nets:
        return "ANALOG"
    if net_name in clock_nets:
        return "CLOCK"
    return "GENERAL"


def audit_split_plane_crossings(
    pcb: PcbModel,
    gnd_indices_by_layer: dict[int, CopperLayerIndex],
    active_layers: list[int],
    all_gnd_names: set[str],
    *,
    high_speed_nets: set[str],
    analog_nets: set[str],
    switching_nets: set[str],
    clock_nets: set[str],
) -> list[SplitPlaneCrossing]:
    """Detect traces crossing distinct ground domains or reference-plane slots in exact 2D."""
    gnd_layers = set(gnd_indices_by_layer.keys())
    if not gnd_layers:
        return []

    raw_crossings: list[SplitPlaneCrossing] = []
    track_layers = sorted({tr.layer_id for tr in pcb.tracks if tr.net_name and tr.net_name not in all_gnd_names})

    for lid in track_layers:
        ref_layer = find_reference_layer(lid, active_layers, gnd_layers)
        if ref_layer is None or ref_layer not in gnd_indices_by_layer:
            continue
        ref_idx = gnd_indices_by_layer[ref_layer]
        polylines = stitch_net_tracks_to_polylines(pcb.tracks, lid, exclude_nets=all_gnd_names)

        for net_name, points, line_ids in polylines:
            runs = ref_idx.polyline_copper_runs(points, line_ids, step_mil=6.0)
            if len(runs) < 2:
                continue
            sig_cls = _classify_signal(
                net_name,
                high_speed_nets=high_speed_nets,
                analog_nets=analog_nets,
                switching_nets=switching_nets,
                clock_nets=clock_nets,
            )
            i = 0
            while i < len(runs):
                cur = runs[i]
                if cur.net_name is None:
                    i += 1
                    continue
                if i + 1 < len(runs) and runs[i + 1].net_name is not None:
                    nxt = runs[i + 1]
                    if cur.net_name != nxt.net_name:
                        cx, cy = cur.end_pt
                        raw_crossings.append(
                            SplitPlaneCrossing(
                                kind="CROSS_GROUND_DOMAIN",
                                severity="ERROR",
                                net_name=net_name,
                                signal_class=sig_cls,
                                layer_id=lid,
                                ref_layer_id=ref_layer,
                                x_mil=cx,
                                y_mil=cy,
                                entry_x_mil=cx,
                                entry_y_mil=cy,
                                exit_x_mil=nxt.start_pt[0],
                                exit_y_mil=nxt.start_pt[1],
                                gap_mm=0.0,
                                from_ground=cur.net_name,
                                to_ground=nxt.net_name,
                                line_id=cur.line_id or nxt.line_id,
                                detail=f"L{lid} 网络 {net_name}({sig_cls}) 在参考层 L{ref_layer} 跨越 {cur.net_name}->{nxt.net_name} 地分界",
                            )
                        )
                    i += 1
                    continue

                if i + 2 < len(runs) and runs[i + 1].net_name is None and runs[i + 2].net_name is not None:
                    void_run = runs[i + 1]
                    nxt = runs[i + 2]
                    gap_mm = void_run.length_mil * MIL_TO_MM
                    mx, my = void_run.mid_pt
                    if cur.net_name != nxt.net_name:
                        raw_crossings.append(
                            SplitPlaneCrossing(
                                kind="CROSS_GROUND_DOMAIN",
                                severity="ERROR",
                                net_name=net_name,
                                signal_class=sig_cls,
                                layer_id=lid,
                                ref_layer_id=ref_layer,
                                x_mil=mx,
                                y_mil=my,
                                entry_x_mil=void_run.start_pt[0],
                                entry_y_mil=void_run.start_pt[1],
                                exit_x_mil=void_run.end_pt[0],
                                exit_y_mil=void_run.end_pt[1],
                                gap_mm=gap_mm,
                                from_ground=cur.net_name,
                                to_ground=nxt.net_name,
                                line_id=void_run.line_id,
                                detail=f"L{lid} 网络 {net_name}({sig_cls}) 跨越参考层 L{ref_layer} 的 {cur.net_name}/{nxt.net_name} 分割沟槽（缝宽 {gap_mm:.2f}mm）",
                            )
                        )
                    else:
                        min_gap = (
                            0.45
                            if sig_cls in ("SWITCHING", "HIGH_SPEED")
                            else (0.55 if sig_cls in ("ANALOG", "CLOCK") else 1.5)
                        )
                        if gap_mm >= min_gap:
                            kind = "SW_NODE_SPLIT_CROSSING" if sig_cls == "SWITCHING" else "REF_PLANE_SLOT_CROSSING"
                            if sig_cls == "SWITCHING":
                                sev = "ERROR"
                            elif sig_cls == "HIGH_SPEED":
                                sev = "ERROR" if gap_mm >= 0.8 else "WARN"
                            elif sig_cls in ("ANALOG", "CLOCK"):
                                sev = "ERROR" if gap_mm >= 2.0 else "WARN"
                            else:
                                sev = "ERROR" if gap_mm >= 4.0 else "WARN"
                            raw_crossings.append(
                                SplitPlaneCrossing(
                                    kind=kind,
                                    severity=sev,
                                    net_name=net_name,
                                    signal_class=sig_cls,
                                    layer_id=lid,
                                    ref_layer_id=ref_layer,
                                    x_mil=mx,
                                    y_mil=my,
                                    entry_x_mil=void_run.start_pt[0],
                                    entry_y_mil=void_run.start_pt[1],
                                    exit_x_mil=void_run.end_pt[0],
                                    exit_y_mil=void_run.end_pt[1],
                                    gap_mm=gap_mm,
                                    from_ground=cur.net_name,
                                    to_ground=nxt.net_name,
                                    line_id=void_run.line_id,
                                    detail=f"L{lid} 网络 {net_name}({sig_cls}) 跨越参考层 L{ref_layer} {cur.net_name} 铜皮分割缝（{gap_mm:.2f}mm）",
                                )
                            )
                    i += 2
                    continue
                i += 1

    # Deduplicate nearby crossings of the same (net, layer, kind) within 1.0mm keeping widest gap
    deduped: list[SplitPlaneCrossing] = []
    for item in sorted(raw_crossings, key=lambda c: -c.gap_mm):
        if any(
            d.net_name == item.net_name
            and d.layer_id == item.layer_id
            and d.kind == item.kind
            and math.hypot(d.x_mil - item.x_mil, d.y_mil - item.y_mil) < 39.37
            for d in deduped
        ):
            continue
        deduped.append(item)

    cls_rank = {"SWITCHING": 0, "HIGH_SPEED": 1, "ANALOG": 2, "CLOCK": 3, "GENERAL": 4}
    deduped.sort(
        key=lambda c: (
            0 if c.kind == "CROSS_GROUND_DOMAIN" else 1,
            0 if c.severity == "ERROR" else 1,
            cls_rank.get(c.signal_class, 9),
            -c.gap_mm,
            c.net_name,
        )
    )
    return deduped
