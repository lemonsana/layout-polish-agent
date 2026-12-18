"""Structured PCB geometry & diagnostic overlay serializer for LayoutPolish Studio.

All PCB world coordinates stay in EasyEDA data-origin space (mil, Cartesian Y-up),
matching `PcbModel` and Hard Invariant #3. Frontend viewports perform Y-flip on render.
"""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any

from layout_polish.checkers.rule_registry import verdict_for_alert
from layout_polish.finding_contract import semantic_fields
from layout_polish.checkers.copper_index import (
    deduplicate_layer_regions,
    deduplicate_layer_thermal_spokes,
    resolve_active_copper_layers,
)
from layout_polish.optimizers.geometry2d import _iter_pour_polygons, decode_outline_polygons
from layout_polish.parser.eprj3_loader import PcbModel, silkscreen_bbox_for_pose
from layout_polish.report.svg_renderer import _compute_view_box

if TYPE_CHECKING:
    from layout_polish.checkers.decoupling import DecouplingAuditSummary
    from layout_polish.checkers.diff_pair import DiffPairAuditResult
    from layout_polish.checkers.ground_plane import GroundAuditSummary
    from layout_polish.checkers.right_angle import CornerIssue
    from layout_polish.optimizers.silkscreen import SilkscreenAuditReport

STUDIO_GEOMETRY_SCHEMA = "studio-geometry-v1"


def _round_pts(pts: list[tuple[float, float]]) -> list[list[float]]:
    return [[round(float(x), 1), round(float(y), 1)] for x, y in pts]


def _extract_finding_items(findings: Any) -> list[Any]:
    if findings is None:
        return []
    if hasattr(findings, "findings"):
        return list(findings.findings)
    if isinstance(findings, dict) and isinstance(findings.get("findings"), list):
        return list(findings["findings"])
    if isinstance(findings, (list, tuple)):
        return list(findings)
    return []


def _fval(item: Any, key: str, default: Any = None) -> Any:
    return item.get(key, default) if isinstance(item, dict) else getattr(item, key, default)


def _match_overlay_finding(
    full_base_id: str,
    ov: dict[str, Any],
    by_base: dict[str, list[Any]],
    used_ids: set[str],
) -> Any | None:
    candidates = [
        item for item in by_base.get(full_base_id, [])
        if str(_fval(item, "finding_id", "") or "") not in used_ids
    ]
    if not candidates:
        return None
    if len(candidates) == 1:
        chosen = candidates[0]
    else:
        ox = ov.get("x")
        oy = ov.get("y")

        def _dist(item: Any) -> tuple[float, str]:
            loc = _fval(item, "location") or {}
            lx = loc.get("x_mil")
            ly = loc.get("y_mil")
            if ox is not None and oy is not None and lx is not None and ly is not None:
                return ((float(lx) - float(ox)) ** 2 + (float(ly) - float(oy)) ** 2, str(_fval(item, "finding_id", "")))
            return (1e18, str(_fval(item, "finding_id", "")))

        chosen = min(candidates, key=_dist)
    used_ids.add(str(_fval(chosen, "finding_id", "") or ""))
    return chosen


def _build_overlays(
    pcb: PcbModel,
    *,
    silk_audit: SilkscreenAuditReport | None = None,
    angles: list[CornerIssue] | None = None,
    decouple_audit: DecouplingAuditSummary | None = None,
    diff_audit: DiffPairAuditResult | None = None,
    ground_audit: GroundAuditSummary | None = None,
    findings: Any = None,
) -> list[dict[str, Any]]:
    from layout_polish.selective import M3_VIA_ISSUE_TYPES, M5_VIA_ISSUE_CODES, board_domain

    overlays: list[dict[str, Any]] = []
    comp_by_des = {c.designator: c for c in pcb.components.values() if c.designator}
    domain = board_domain(pcb)
    finding_items = _extract_finding_items(findings)
    findings_by_base: dict[str, list[Any]] = {}
    for item in finding_items:
        fid = str(_fval(item, "finding_id", "") or "")
        if not fid:
            continue
        base = fid.split("#", 1)[0]
        findings_by_base.setdefault(base, []).append(item)

    # M1: Silkscreen issues
    if silk_audit is not None:
        m1_groups = (
            ("PAD_OVERLAP", "ERROR", "压焊盘/过孔", silk_audit.pad_overlaps),
            ("SILK_OVERLAP", "WARN", "丝印互叠", silk_audit.silk_overlaps),
            ("OUT_OF_BOARD", "ERROR", "出板框", silk_audit.out_of_board),
            ("NON_STANDARD_ANGLE", "WARN", "非标朝向", silk_audit.non_standard_angles),
            ("UNDERSIZED_TEXT", "WARN", "字高/线宽偏小", silk_audit.undersized_text),
        )
        for idx_g, (kind, sev, label, rows) in enumerate(m1_groups):
            for idx_r, row in enumerate(rows):
                des = str(row.get("designator") or row.get("a") or "")
                other = str(row.get("b") or "")
                comp = comp_by_des.get(des)
                bbox = (
                    [round(v, 2) for v in comp.silkscreen.approx_bbox()]
                    if comp is not None and comp.silkscreen is not None
                    else row.get("bbox_mil")
                )
                rx = row.get("x_mil")
                ry = row.get("y_mil")
                if (rx is None or ry is None) and bbox and len(bbox) == 4:
                    rx = round((bbox[0] + bbox[2]) * 0.5, 2)
                    ry = round((bbox[1] + bbox[3]) * 0.5, 2)
                detail_parts = []
                if row.get("pad"):
                    detail_parts.append(f"碰撞焊盘 {row['pad']}")
                if other:
                    detail_parts.append(f"与 {other} 重叠")
                if row.get("detail"):
                    detail_parts.append(str(row["detail"]))
                if row.get("angle") is not None:
                    detail_parts.append(f"角度 {row['angle']}°")
                if row.get("fontSize_mil") is not None:
                    detail_parts.append(
                        f"字高 {row['fontSize_mil']} mil / 线宽 {row.get('strokeWidth_mil', '')} mil"
                    )
                if kind == "PAD_OVERLAP":
                    base_id = f"M1:PAD_OVERLAP:{des}:{row.get('pad', '')}"
                elif kind == "SILK_OVERLAP":
                    base_id = f"M1:SILK_OVERLAP:{des}:{other}"
                else:
                    base_id = f"M1:{kind}:{des}"
                m1_fixable = kind != "UNDERSIZED_TEXT"
                m1_ev: dict[str, Any] = {
                    "kind": kind,
                    "designator": des,
                    "x_mil": rx,
                    "y_mil": ry,
                    "layer_id": row.get("layerId"),
                    "source": "rules",
                }
                if row.get("pad") is not None:
                    m1_ev["pad"] = row.get("pad")
                if other:
                    m1_ev["other_designator"] = other
                if row.get("angle") is not None:
                    m1_ev["angle"] = row.get("angle")
                if row.get("fontSize_mil") is not None:
                    m1_ev["fontSize_mil"] = row.get("fontSize_mil")
                if row.get("strokeWidth_mil") is not None:
                    m1_ev["strokeWidth_mil"] = row.get("strokeWidth_mil")
                title = f"{des} {label}".strip() if des else label
                overlays.append(
                    {
                        "id": f"M1-{idx_g}-{idx_r}",
                        "module": "M1",
                        "severity": sev,
                        "kind": kind,
                        "title": title,
                        "detail": "；".join(detail_parts) or label,
                        "x": rx,
                        "y": ry,
                        "bbox": bbox,
                        "designator": des,
                        "related_designators": [name for name in (other, str(row.get("pad") or "").rpartition(".")[0]) if name],
                        "layer_id": row.get("layerId"),
                        "_base_id": base_id,
                        "_fixable": m1_fixable,
                        "_fix_command": "silkscreen" if m1_fixable else None,
                        "_unfixable_reason": "" if m1_fixable else "需全局字号归一化，会改动全部丝印，暂不支持单项修复",
                        "_evidence": m1_ev,
                    }
                )

    # M2: Right / Acute angles
    if angles:
        for idx, ang in enumerate(angles):
            line_a, line_b = sorted(ang.line_ids)
            net_class = getattr(ang, "net_class", "")
            m2_alert_class = (
                "B"
                if ang.severity == "ACUTE" or net_class in ("differential", "high_speed", "power")
                else "C"
            )
            m2_fixable = not ang.is_branch
            overlays.append(
                {
                    "id": f"M2-{idx}",
                    "module": "M2",
                    "severity": "ERROR" if ang.severity == "ACUTE" else "WARN",
                    "kind": ang.severity,
                    "title": f"{ang.net_name or 'NO_NET'} {ang.angle_deg:.1f}° {'锐角' if ang.severity == 'ACUTE' else '直角'}",
                    "detail": (
                        f"层 L{ang.layer_id} 拐点 ({ang.x:.1f}, {ang.y:.1f}) mil"
                        + (" · T型分支" if ang.is_branch else " · 可自动 45° 倒角")
                    ),
                    "x": round(ang.x, 2),
                    "y": round(ang.y, 2),
                    "net": ang.net_name,
                    "layer_id": ang.layer_id,
                    "line_ids": [line_a, line_b],
                    "auto_chamferable": m2_fixable,
                    "_base_id": f"M2:{line_a}:{line_b}",
                    "_fixable": m2_fixable,
                    "_fix_command": "chamfer" if m2_fixable else None,
                    "_unfixable_reason": "T/Y 分叉拐点不可安全倒角" if ang.is_branch else "",
                    "_alert_class": m2_alert_class,
                    "_evidence": {
                        "kind": ang.severity,
                        "net_name": ang.net_name,
                        "angle_deg": round(float(ang.angle_deg), 2),
                        "is_branch": bool(ang.is_branch),
                        "net_class": net_class,
                        "line_ids": [line_a, line_b],
                        "layer_id": ang.layer_id,
                        "x_mil": round(ang.x, 2),
                        "y_mil": round(ang.y, 2),
                        "source": "rules",
                    },
                }
            )

    # M3: Decoupling issues
    if decouple_audit is not None:
        for idx, iss in enumerate(decouple_audit.issues):
            m3_fixable = iss.issue_type in M3_VIA_ISSUE_TYPES
            overlays.append(
                {
                    "id": f"M3-{idx}",
                    "module": "M3",
                    "severity": iss.severity,
                    "kind": iss.issue_type,
                    "title": f"{iss.ic_designator}.{iss.ic_pad_num} [{iss.power_net}] {iss.issue_type}",
                    "detail": iss.detail
                    or (
                        f"最近电容 {iss.nearest_cap or '无'}"
                        + (f" ({iss.distance_mm:.2f} mm)" if iss.distance_mm is not None else "")
                    ),
                    "x": round(iss.x_mil, 2) if iss.x_mil is not None else None,
                    "y": round(iss.y_mil, 2) if iss.y_mil is not None else None,
                    "designator": iss.ic_designator,
                    "related_designators": [name for name in (iss.nearest_cap, *iss.daisy_chain_caps) if name],
                    "net": iss.power_net,
                    "related_nets": [iss.gnd_net] if iss.gnd_net else [],
                    "layer_id": iss.layer_id,
                    "_base_id": f"M3:{iss.ic_designator}:{iss.ic_pad_num}:{iss.issue_type}:{iss.nearest_cap or '-'}",
                    "_fixable": m3_fixable,
                    "_fix_command": "gnd-vias" if m3_fixable else None,
                    "_unfixable_reason": "" if m3_fixable else "该类去耦问题无自动修复器，仅建议",
                    "_constraint_type": getattr(iss, "constraint_type", "") or "",
                    "_evidence": {
                        "kind": iss.issue_type,
                        "power_net": iss.power_net,
                        "gnd_net": iss.gnd_net,
                        "ic_designator": iss.ic_designator,
                        "ic_pad_num": iss.ic_pad_num,
                        "nearest_cap": iss.nearest_cap,
                        "distance_mm": iss.distance_mm,
                        "gnd_via_distance_mm": iss.gnd_via_distance_mm,
                        "routing_path": list(iss.routing_path),
                        "x_mil": round(iss.x_mil, 2) if iss.x_mil is not None else None,
                        "y_mil": round(iss.y_mil, 2) if iss.y_mil is not None else None,
                        "layer_id": iss.layer_id,
                        "source": "rules",
                    },
                }
            )

    # M4: Differential pairs & decoupled split segments
    if diff_audit is not None:
        for idx, pair in enumerate(diff_audit.pairs):
            coupling = getattr(pair, "coupling", None)
            if coupling is not None and coupling.decoupled_segments:
                for s_idx, seg in enumerate(coupling.decoupled_segments):
                    pts = (
                        seg.points_mil
                        if len(seg.points_mil) >= 2
                        else [(seg.start_x_mil, seg.start_y_mil), (seg.end_x_mil, seg.end_y_mil)]
                    )
                    mid = pts[len(pts) // 2]
                    overlays.append(
                        {
                            "id": f"M4-{idx}-dec-{s_idx}",
                            "module": "M4",
                            "severity": "WARN",
                            "kind": "DECOUPLED_SPLIT",
                            "title": f"{pair.pos_net}/{pair.neg_net} 解耦分叉 ({pair.protocol})",
                            "detail": f"失耦段长 {seg.length_mm:.2f} mm，最大间距 {seg.max_spacing_mm:.2f} mm",
                            "x": round(mid[0], 2),
                            "y": round(mid[1], 2),
                            "net": pair.pos_net,
                            "related_nets": [pair.pos_net, pair.neg_net],
                            "layer_id": seg.layer_id,
                            "points": _round_pts(pts),
                            "_base_id": None,
                            "_fixable": False,
                            "_fix_command": None,
                            "_unfixable_reason": "失耦分叉无自动修复器，仅建议",
                            "_evidence": {
                                "kind": "DECOUPLED_SPLIT",
                                "protocol": pair.protocol,
                                "pos_net": pair.pos_net,
                                "neg_net": pair.neg_net,
                                "length_mm": round(float(seg.length_mm), 3),
                                "max_spacing_mm": round(float(seg.max_spacing_mm), 3),
                                "layer_id": seg.layer_id,
                                "source": getattr(pair, "source", "rules") or "rules",
                            },
                        }
                    )
            if pair.status != "OK":
                # Pick first track midpoint on pos_net as focus coordinate
                focus_x, focus_y = None, None
                for tr in pcb.tracks:
                    if tr.net_name in (pair.pos_net, pair.neg_net):
                        focus_x = round((tr.x1 + tr.x2) * 0.5, 2)
                        focus_y = round((tr.y1 + tr.y2) * 0.5, 2)
                        break
                pair_source = getattr(pair, "source", "rules") or "rules"
                overlays.append(
                    {
                        "id": f"M4-{idx}",
                        "module": "M4",
                        "severity": "ERROR" if pair.status == "UNROUTED" else "WARN",
                        "kind": f"DIFF_{pair.status}",
                        "title": f"{pair.pos_net}/{pair.neg_net} ({pair.protocol}) "
                        + ("未布线" if pair.status == "UNROUTED" else f"长度差 {pair.skew_mm:.3f} mm"),
                        "detail": ("请先确认两侧连通。" if pair.status == "UNROUTED" else
                                   f"阈值 {pair.skew_threshold_mm:g} mm，超出 {pair.skew_mm - pair.skew_threshold_mm:.3f} mm。")
                        + (pair.reason or ""),
                        "x": focus_x,
                        "y": focus_y,
                        "net": pair.pos_net,
                        "related_nets": [pair.pos_net, pair.neg_net],
                        "_base_id": f"M4:{pair.protocol}:{pair.pos_net}:{pair.neg_net}",
                        "_fixable": False,
                        "_fix_command": None,
                        "_unfixable_reason": "差分对问题无自动修复器，仅建议",
                        "_confidence_level": getattr(pair, "semantic_confidence_level", "") or "",
                        "_confidence_basis": getattr(pair, "semantic_confidence_basis", "") or "",
                        "_source": pair_source,
                        "_evidence": {
                            "kind": f"DIFF_{pair.status}",
                            "protocol": pair.protocol,
                            "pos_net": pair.pos_net,
                            "neg_net": pair.neg_net,
                            "pos_length_mm": pair.pos_length_mm,
                            "neg_length_mm": pair.neg_length_mm,
                            "skew_mm": pair.skew_mm,
                            "threshold_mm": pair.skew_threshold_mm,
                            "threshold_source": pair.skew_threshold_source,
                            "semantic_source": pair_source,
                            "source": pair_source,
                        },
                    }
                )

    # M5: Power modules, split-plane crossings, analog/power mixing, ground issues
    if ground_audit is not None:
        for idx, pm in enumerate(ground_audit.power_modules):
            bx1, by1, bx2, by2 = pm.bbox_mil
            overlays.append(
                {
                    "id": f"M5-pm-{idx}",
                    "module": "M5",
                    "severity": pm.status if pm.status in ("ERROR", "WARN") else "INFO",
                    "kind": f"POWER_MODULE_{pm.module_type}",
                    "title": f"{pm.designator} ({pm.model}) GND 覆盖 {pm.coverage_label}",
                    "detail": (
                        f"{pm.module_type} · VIN={pm.vin_net or '-'} VOUT={pm.vout_net or '-'} "
                        f"· 参考 {pm.reference_label} · 回流{pm.return_label}"
                    ),
                    "x": round((bx1 + bx2) * 0.5, 2),
                    "y": round((by1 + by2) * 0.5, 2),
                    "bbox": [round(v, 2) for v in pm.bbox_mil],
                    "designator": pm.designator,
                    "related_nets": [net for net in (pm.vin_net, pm.vout_net) if net],
                    "layer_id": pm.layer_id,
                    "_base_id": None,
                    "_fixable": False,
                    "_fix_command": None,
                    "_unfixable_reason": "",
                    "_evidence": {
                        "kind": f"POWER_MODULE_{pm.module_type}",
                        "designator": pm.designator,
                        "model": pm.model,
                        "module_type": pm.module_type,
                        "vin_net": pm.vin_net,
                        "vout_net": pm.vout_net,
                        "ic_gnd_coverage_pct": pm.ic_gnd_coverage_pct,
                        "reference_evidence": dict(getattr(pm, "reference_evidence", {}) or {}),
                        "via_evidence": dict(getattr(pm, "via_evidence", {}) or {}),
                        "source": "rules",
                    },
                }
            )
        for idx, sc in enumerate(ground_audit.split_crossings):
            overlays.append(
                {
                    "id": f"M5-split-{idx}",
                    "module": "M5",
                    "severity": sc.severity,
                    "kind": sc.kind,
                    "title": f"{sc.net_name} 跨参考缝 ({sc.from_ground}→{sc.to_ground or '空洞'})",
                    "detail": sc.detail,
                    "x": round(sc.x_mil, 2),
                    "y": round(sc.y_mil, 2),
                    "segment": [
                        round(sc.entry_x_mil, 2),
                        round(sc.entry_y_mil, 2),
                        round(sc.exit_x_mil, 2),
                        round(sc.exit_y_mil, 2),
                    ],
                    "net": sc.net_name,
                    "layer_id": sc.layer_id,
                    "ref_layer_id": sc.ref_layer_id,
                    "signal_class": sc.signal_class,
                    "from_ground": sc.from_ground,
                    "to_ground": sc.to_ground,
                    "gap_mm": round(sc.gap_mm, 3),
                    "_base_id": f"M5:{sc.kind}:{sc.net_name}:{sc.line_id}",
                    "_fixable": False,
                    "_fix_command": None,
                    "_unfixable_reason": "跨分割走线无自动修复器，仅建议",
                    "_evidence": {
                        "kind": sc.kind,
                        "line_id": sc.line_id,
                        "net_name": sc.net_name,
                        "layer_id": sc.layer_id,
                        "ref_layer_id": sc.ref_layer_id,
                        "signal_class": sc.signal_class,
                        "from_ground": sc.from_ground,
                        "to_ground": sc.to_ground,
                        "gap_mm": round(sc.gap_mm, 3),
                        "x_mil": round(sc.x_mil, 2),
                        "y_mil": round(sc.y_mil, 2),
                        "source": "rules",
                    },
                }
            )
        for idx, dm in enumerate(ground_audit.domain_mixing):
            overlays.append(
                {
                    "id": f"M5-mix-{idx}",
                    "module": "M5",
                    "severity": dm.severity,
                    "kind": dm.kind,
                    "title": f"混排: {dm.analog_item} ↔ {dm.power_item} ({dm.distance_mm:.1f}mm)",
                    "detail": dm.detail,
                    "x": round(dm.x_mil, 2),
                    "y": round(dm.y_mil, 2),
                    "segment": [
                        round(dm.x_mil, 2),
                        round(dm.y_mil, 2),
                        round(dm.power_x_mil, 2),
                        round(dm.power_y_mil, 2),
                    ],
                    "designator": dm.analog_item if dm.analog_kind == "COMPONENT" else dm.power_module,
                    "related_designators": [dm.power_module],
                    "net": dm.analog_item if dm.analog_kind == "TRACK" else "",
                    "_base_id": f"M5:{dm.kind}:{dm.analog_item}:{dm.power_item}",
                    "_fixable": False,
                    "_fix_command": None,
                    "_unfixable_reason": "域混排无自动修复器，仅建议",
                    "_evidence": {
                        "kind": dm.kind,
                        "analog_item": dm.analog_item,
                        "power_item": dm.power_item,
                        "analog_kind": dm.analog_kind,
                        "distance_mm": dm.distance_mm,
                        "recommendation": dm.recommendation,
                        "x_mil": round(dm.x_mil, 2),
                        "y_mil": round(dm.y_mil, 2),
                        "source": "rules",
                    },
                }
            )
        for idx, gi in enumerate(i for i in ground_audit.issues if i.finding_source != "summary_only"):
            m5_fixable = gi.code in M5_VIA_ISSUE_CODES
            anchor = gi.designator or gi.net_name or (f"L{gi.layer_id}" if gi.layer_id is not None else "")
            m5_base = (
                f"M5:{gi.code}:{anchor}"
                + (f":{gi.constraint_id}" if gi.constraint_id else "")
                + (f":{','.join(sorted(gi.related_caps))}" if gi.related_caps else "")
            )
            overlays.append(
                {
                    "id": f"M5-iss-{idx}",
                    "module": "M5",
                    "severity": gi.severity,
                    "kind": gi.code,
                    "title": gi.title,
                    "detail": gi.detail,
                    "x": round(gi.x_mil, 2) if gi.x_mil is not None else None,
                    "y": round(gi.y_mil, 2) if gi.y_mil is not None else None,
                    "net": gi.net_name,
                    "designator": gi.designator,
                    "related_designators": gi.related_designators,
                    "layer_id": gi.layer_id,
                    "_base_id": m5_base,
                    "_fixable": m5_fixable,
                    "_fix_command": "gnd-vias" if m5_fixable else None,
                    "_unfixable_reason": "" if m5_fixable else "该类地回流问题无自动修复器，仅建议",
                    "_alert_class": getattr(gi, "alert_class", "") or "",
                    "_requires_human_review": getattr(gi, "requires_human_review", None),
                    "_constraint_type": getattr(gi, "constraint_type", "") or "",
                    "_evidence": {
                        "kind": gi.code,
                        "code": gi.code,
                        "category": gi.category,
                        "recommendation": gi.recommendation,
                        "constraint_id": gi.constraint_id,
                        "datasheet_ref": gi.datasheet_ref,
                        "half": gi.half,
                        "related_caps": list(gi.related_caps),
                        "related_designators": list(gi.related_designators),
                        "x_mil": round(gi.x_mil, 2) if gi.x_mil is not None else None,
                        "y_mil": round(gi.y_mil, 2) if gi.y_mil is not None else None,
                        "layer_id": gi.layer_id,
                        "source": "rules",
                    },
                }
            )

    # First resolve deterministic finding_ids for overlays (matching collect_findings / finalize_finding_ids).
    used_fids: set[str] = set()
    unmatched_by_base: dict[str, list[dict[str, Any]]] = {}
    for ov in overlays:
        base_id = ov.pop("_base_id", None)
        ev_raw = ov.pop("_evidence", None) or {}
        fixable_flag = bool(ov.pop("_fixable", False))
        fix_cmd = ov.pop("_fix_command", None)
        unfix_reason = str(ov.pop("_unfixable_reason", "") or "")
        preset_alert_class = str(ov.pop("_alert_class", "") or "")
        preset_conf_level = str(ov.pop("_confidence_level", "") or "")
        preset_conf_basis = str(ov.pop("_confidence_basis", "") or "")
        preset_source = str(ov.pop("_source", "") or ev_raw.get("source") or "rules")
        preset_hr = ov.pop("_requires_human_review", None)
        constraint_type = str(ov.pop("_constraint_type", "") or "")

        kind = str(ov.get("kind") or "")
        rule = {
            "ACUTE": "ACUTE_ANGLE", "RIGHT_ANGLE": "RIGHT_ANGLE",
            "DIFF_WARN": "SKEW_OR_COUPLING", "DIFF_UNROUTED": "UNROUTED",
        }.get(kind, kind)
        ev_merged = {"kind": kind, "detail": ov.get("detail", ""), **ev_raw}
        loc = {
            "x_mil": ov.get("x"),
            "y_mil": ov.get("y"),
            "layer_id": ov.get("layer_id"),
            "net_name": ov.get("net", ""),
            "designator": ov.get("designator", ""),
        }
        matched = (
            _match_overlay_finding(f"{domain}|{base_id}", ov, findings_by_base, used_fids)
            if base_id and findings_by_base
            else None
        )
        if matched is not None:
            m_ev = dict(_fval(matched, "evidence") or {})
            m_loc = dict(_fval(matched, "location") or {})
            m_fixable = bool(_fval(matched, "fixable", fixable_flag))
            ov.update({
                "finding_id": str(_fval(matched, "finding_id")),
                "alert_class": str(_fval(matched, "alert_class")),
                "verdict": str(_fval(matched, "verdict") or verdict_for_alert(str(_fval(matched, "alert_class")))),
                "confidence": dict(_fval(matched, "confidence") or {}),
                "evidence": {**ev_merged, **m_ev},
                "location": {**loc, **m_loc},
                "limitations": list(_fval(matched, "limitations") or []),
                "requires_human_review": bool(_fval(matched, "requires_human_review")),
                "fixable": m_fixable,
                "fix_command": _fval(matched, "fix_command") if m_fixable else None,
                "unfixable_reason": str(_fval(matched, "unfixable_reason") or ("" if m_fixable else unfix_reason)),
            })
            if ov.get("severity") != "INFO":
                ov["severity"] = str(_fval(matched, "severity") or ov.get("severity"))
        else:
            sem = semantic_fields(
                str(ov.get("module") or ""),
                rule,
                severity=str(ov.get("severity") or ""),
                evidence=ev_merged,
                location=loc,
                alert_class=preset_alert_class,
                confidence_level=preset_conf_level,
                confidence_basis=preset_conf_basis,
                source=preset_source,
                requires_human_review=preset_hr,
                constraint_type=constraint_type,
            )
            eff_fixable = fixable_flag and sem["alert_class"] != "D"
            if sem["alert_class"] == "D" and fixable_flag and not unfix_reason:
                unfix_reason = "D 类信息不足，不可自动修复"
            full_base = f"{domain}|{base_id}" if base_id else None
            ov.update({
                "finding_id": full_base,
                "alert_class": sem["alert_class"],
                "verdict": verdict_for_alert(sem["alert_class"]),
                "confidence": sem["confidence"],
                "evidence": sem["evidence"],
                "location": sem["location"],
                "limitations": sem["limitations"],
                "requires_human_review": sem["requires_human_review"],
                "fixable": eff_fixable,
                "fix_command": fix_cmd if eff_fixable else None,
                "unfixable_reason": "" if eff_fixable else unfix_reason,
            })
            if ov.get("severity") != "INFO":
                ov["severity"] = sem["severity"]
            if full_base is not None:
                unmatched_by_base.setdefault(full_base, []).append(ov)

    for full_base, group in unmatched_by_base.items():
        if len(group) <= 1:
            continue
        ordered = sorted(
            group,
            key=lambda item: (str(item.get("detail") or ""), float(item.get("x") or 0.0), float(item.get("y") or 0.0)),
        )
        for idx, item in enumerate(ordered):
            if idx > 0:
                item["finding_id"] = f"{full_base}#{idx + 1}"
    return overlays


def serialize_pcb_geometry(
    pcb: PcbModel,
    *,
    silk_audit: SilkscreenAuditReport | None = None,
    angles: list[CornerIssue] | None = None,
    decouple_audit: DecouplingAuditSummary | None = None,
    diff_audit: DiffPairAuditResult | None = None,
    ground_audit: GroundAuditSummary | None = None,
    findings: Any = None,
) -> dict[str, Any]:
    """Serialize `PcbModel` and M1-M5 diagnostic overlays into `studio-geometry-v1` JSON."""
    vx, vy, vw, vh = _compute_view_box(pcb)
    bounds = {
        "min_x": round(vx, 2),
        "min_y": round(-(vy + vh), 2),
        "max_x": round(vx + vw, 2),
        "max_y": round(-vy, 2),
        "width": round(vw, 2),
        "height": round(vh, 2),
        "svg_viewbox": [round(vx, 2), round(vy, 2), round(vw, 2), round(vh, 2)],
    }

    copper_layer_ids = resolve_active_copper_layers(pcb)
    copper_layers: list[dict[str, Any]] = []
    for index, lid in enumerate(copper_layer_ids):
        info = pcb.layers.get(lid, {}) if isinstance(pcb.layers, dict) else {}
        name = str(info.get("layerName") or info.get("name") or "")
        if not name:
            name = "Top" if lid == 1 else ("Bottom" if lid == 2 else f"Inner{index}")
        position = "top" if index == 0 else ("bottom" if index == len(copper_layer_ids) - 1 else "inner")
        short = name[:-3] if name.lower().endswith(".cu") else name
        if short.lower() in ("top", "toplayer"):
            short = "F"
        elif short.lower() in ("bottom", "bottomlayer"):
            short = "B"
        elif short.lower().startswith("inner") and short[5:].isdigit():
            short = f"In{short[5:]}"
        copper_layers.append({
            "id": int(lid),
            "name": name,
            "physical_index": index + 1,
            "label": short,
            "position": position,
        })

    outlines = [_round_pts(poly) for poly in decode_outline_polygons(pcb.board_outline) if len(poly) >= 3]
    cutouts = [_round_pts(poly) for poly in decode_outline_polygons(pcb.board_cutouts) if len(poly) >= 3]

    keepouts: list[dict[str, Any]] = []
    for kr in pcb.keepout_regions:
        polys = [_round_pts(poly) for poly in _iter_pour_polygons(kr.path) if len(poly) >= 3]
        if polys:
            keepouts.append(
                {
                    "layer_id": int(kr.layer_id),
                    "prohibit_types": list(kr.prohibit_types),
                    "polygons": polys,
                }
            )

    pours: list[dict[str, Any]] = []
    pour_spokes: list[dict[str, Any]] = []
    pour_layers = sorted({p.layer_id for p in pcb.pours})
    for lid in pour_layers:
        regions, _ = deduplicate_layer_regions(pcb, lid, allowed_nets=None)
        for reg in regions:
            outer = _round_pts(reg.outer)
            if len(outer) < 3:
                continue
            holes = [_round_pts(h) for h in reg.holes if len(h) >= 3]
            pours.append(
                {
                    "layer_id": int(lid),
                    "net": reg.net_name,
                    "outer": outer,
                    "holes": holes,
                }
            )
        for net_name, pts, width in deduplicate_layer_thermal_spokes(pcb, lid, allowed_nets=None):
            if len(pts) < 2:
                continue
            pour_spokes.append(
                {
                    "layer_id": int(lid),
                    "net": net_name,
                    "w": round(max(2.0, width), 2),
                    "points": _round_pts(pts),
                }
            )

    pcb_arcs = list(getattr(pcb, "arcs", ()))
    rendered_arc_ids = {a.arc_id for a in pcb_arcs}
    tracks: list[dict[str, Any]] = []
    for tr in pcb.tracks:
        if tr.is_arc and tr.source_arc_id in rendered_arc_ids:
            continue
        tracks.append(
            {
                "id": tr.line_id,
                "net": tr.net_name,
                "layer_id": int(tr.layer_id),
                "x1": round(tr.x1, 2),
                "y1": round(tr.y1, 2),
                "x2": round(tr.x2, 2),
                "y2": round(tr.y2, 2),
                "w": round(max(2.5, tr.width or 6.0), 2),
                "locked": bool(tr.locked),
            }
        )

    arcs: list[dict[str, Any]] = []
    for arc in pcb_arcs:
        arcs.append(
            {
                "id": arc.arc_id,
                "net": arc.net_name,
                "layer_id": int(arc.layer_id),
                "x1": round(arc.start_x, 2),
                "y1": round(arc.start_y, 2),
                "x2": round(arc.end_x, 2),
                "y2": round(arc.end_y, 2),
                "angle": round(arc.angle, 2),
                "w": round(max(2.5, arc.width or 6.0), 2),
                "length": round(arc.arc_length, 2),
                "points": _round_pts(arc.points),
            }
        )

    pads: list[dict[str, Any]] = []
    footprint_outlines: list[dict[str, Any]] = []
    designators: list[dict[str, Any]] = []
    for comp in pcb.components.values():
        for p in comp.pads:
            pads.append(
                {
                    # `pad_id` is only unique inside its FOOTPRINT document, so qualify it with the
                    # owning component to keep the id globally unique for frontend list keys.
                    "id": f"{p.component_id}:{p.pad_id}",
                    "comp_id": p.component_id,
                    "designator": p.designator,
                    "pad_num": p.pad_num,
                    "net": p.net_name,
                    "layer_id": int(p.layer_id),
                    "x": round(p.x, 2),
                    "y": round(p.y, 2),
                    "w": round(max(4.0, p.width), 2),
                    "h": round(max(4.0, p.height), 2),
                    "angle": round(p.angle, 2),
                    "tht": bool(p.is_through_hole),
                    "shape": str(getattr(p, "shape", "rect") or "rect"),
                    "hole_w": round(float(getattr(p, "hole_width", 0.0) or 0.0), 2),
                    "hole_h": round(float(getattr(p, "hole_height", 0.0) or 0.0), 2),
                    "layer_ids": list(copper_layer_ids) if p.is_through_hole else [int(p.layer_id)],
                }
            )
        for gfx in getattr(comp, "outline_graphics", ()):
            if gfx.layer_id not in (3, 4) or len(gfx.points) < 2:
                continue
            footprint_outlines.append(
                {
                    "designator": comp.designator,
                    "layer_id": int(gfx.layer_id),
                    "closed": bool(gfx.closed),
                    "w": round(max(1.5, min(8.0, gfx.width or 4.0)), 2),
                    "points": _round_pts(gfx.points),
                }
            )
        sk = comp.silkscreen
        if sk is not None and sk.visible and sk.designator:
            designators.append(
                {
                    "attr_id": sk.attr_id,
                    "comp_id": sk.component_id,
                    "designator": sk.designator,
                    "layer_id": int(sk.layer_id),
                    "x": round(sk.x, 2),
                    "y": round(sk.y, 2),
                    "angle": round(sk.angle, 2),
                    "font_size": round(sk.font_size, 2),
                    "stroke_width": round(sk.stroke_width, 2),
                    "origin": sk.origin,
                    "mirror": bool(sk.mirror),
                    "locked": bool(sk.locked),
                    "bbox": [round(v, 2) for v in sk.approx_bbox()],
                }
            )

    vias: list[dict[str, Any]] = []
    for v in pcb.vias:
        declared = [int(lid) for lid in (getattr(v, "declared_layers", None) or [])]
        if declared:
            via_layer_ids = declared
        else:
            unused = {int(lid) for lid in (getattr(v, "unused_inner_layers", None) or [])}
            via_layer_ids = [lid for lid in copper_layer_ids if lid not in unused] or list(copper_layer_ids)
        vias.append({
            "id": v.via_id,
            "net": v.net_name,
            "x": round(v.x, 2),
            "y": round(v.y, 2),
            "d": round(max(6.0, v.diameter), 2),
            "hole_d": round(max(3.0, v.hole_diameter), 2),
            "layer_ids": via_layer_ids,
            "via_type": str(getattr(v, "via_type", "") or ""),
        })

    strings: list[dict[str, Any]] = [
        {
            "string_id": st.string_id,
            "text": st.text,
            "layer_id": int(st.layer_id),
            "x": round(st.x, 2),
            "y": round(st.y, 2),
            "angle": round(st.angle, 2),
            "font_size": round(st.font_size, 2),
            "stroke_width": round(st.stroke_width, 2),
            "origin": st.origin,
            "mirror": bool(st.mirror),
            "locked": bool(st.locked),
            "bbox": [round(v, 2) for v in st.approx_bbox()],
        }
        for st in pcb.silkscreen_texts
    ]

    overlays = _build_overlays(
        pcb,
        silk_audit=silk_audit,
        angles=angles,
        decouple_audit=decouple_audit,
        diff_audit=diff_audit,
        ground_audit=ground_audit,
        findings=findings,
    )

    diff_nets: dict[str, str] = {}
    if diff_audit is not None:
        for pair in diff_audit.pairs:
            tag = "WARN" if pair.status != "OK" or (pair.coupling and pair.coupling.coupling_status == "WARN") else "OK"
            diff_nets[pair.pos_net] = tag
            diff_nets[pair.neg_net] = tag

    analog_zone = None
    if ground_audit is not None:
        az = ground_audit.domain_zones.get("ANALOG")
        if az and az.get("bbox_mil"):
            analog_zone = {
                "bbox": [round(float(v), 2) for v in az["bbox_mil"]],
                "count": int(az.get("count", 0) or 0),
                "designators": list(az.get("designators") or []),
            }

    return {
        "schema_version": STUDIO_GEOMETRY_SCHEMA,
        "pcb_title": pcb.title,
        "bounds": bounds,
        "stats": {
            "components": len(pcb.components),
            "tracks": len(tracks),
            "arcs": len(arcs),
            "vias": len(vias),
            "pads": len(pads),
            "copper_layers": len(copper_layers),
            "pours": len(pours),
            "nets": len(pcb.nets),
            "silkscreen_designators": len(designators),
            "silkscreen_strings": len(strings),
        },
        "copper_layers": copper_layers,
        "layers": [
            {"id": "board", "label": "板框与禁布区"},
            *[
                {"id": f"copper-{layer['id']}", "label": layer["label"]}
                for layer in copper_layers
            ],
            {"id": "pads", "label": "焊盘"},
            {"id": "vias", "label": "过孔"},
            {"id": "footprint-outlines", "label": "封装外框"},
            {"id": "silkscreen", "label": "丝印位号与标脚"},
            {"id": "overlays", "label": "M1–M5 诊断红线"},
        ],
        "outlines": outlines,
        "cutouts": cutouts,
        "keepouts": keepouts,
        "pours": pours,
        "pour_spokes": pour_spokes,
        "tracks": tracks,
        "arcs": arcs,
        "pads": pads,
        "vias": vias,
        "footprint_outlines": footprint_outlines,
        "silkscreen": {
            "designators": designators,
            "strings": strings,
        },
        "diff_nets": diff_nets,
        "analog_zone": analog_zone,
        "overlays": overlays,
    }


def apply_canvas_ops_to_geometry(
    base_geom: dict[str, Any],
    canvas_ops: dict[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Apply `live-canvas-ops-v1` changes in memory to produce `(after_geom, diff_meta)`."""
    after = dict(base_geom)
    after["silkscreen"] = {
        "designators": copy.deepcopy(base_geom.get("silkscreen", {}).get("designators", [])),
        "strings": copy.deepcopy(base_geom.get("silkscreen", {}).get("strings", [])),
    }
    after["tracks"] = copy.deepcopy(base_geom.get("tracks", []))
    after["vias"] = copy.deepcopy(base_geom.get("vias", []))
    after["stats"] = dict(base_geom.get("stats", {}))

    ops = canvas_ops or {}
    moved_designators: list[dict[str, Any]] = []
    added_strings: list[dict[str, Any]] = []
    modified_tracks: list[dict[str, Any]] = []
    added_tracks: list[dict[str, Any]] = []
    added_vias: list[dict[str, Any]] = []

    designators = after["silkscreen"]["designators"]
    by_attr_id = {str(d.get("attr_id", "")): d for d in designators if d.get("attr_id")}
    by_des = {str(d.get("designator", "")): d for d in designators if d.get("designator")}

    for mod in ops.get("modify_attributes") or []:
        if not isinstance(mod, dict):
            continue
        pid = str(mod.get("primitiveId") or "")
        des = str(mod.get("designator") or "")
        target = by_attr_id.get(pid) or by_des.get(des)
        if target is None:
            continue
        old_bbox = list(target.get("bbox") or [0.0, 0.0, 0.0, 0.0])
        old_cx = round((old_bbox[0] + old_bbox[2]) * 0.5, 2)
        old_cy = round((old_bbox[1] + old_bbox[3]) * 0.5, 2)
        old_angle = float(target.get("angle", 0.0))

        new_x = float(mod.get("x", target.get("x", 0.0)))
        new_y = float(mod.get("y", target.get("y", 0.0)))
        new_angle = float(mod.get("rotation", target.get("angle", 0.0)))
        new_fs = float(mod.get("fontSize", target.get("font_size", 35.0)))
        new_sw = float(mod.get("lineWidth", target.get("stroke_width", 6.0)))
        origin = str(mod.get("origin") or target.get("origin") or "LEFT_BOTTOM")
        mirror = bool(mod.get("mirror", target.get("mirror", False)))

        new_bbox = [
            round(v, 2)
            for v in silkscreen_bbox_for_pose(
                str(target.get("designator") or des),
                new_x,
                new_y,
                new_angle,
                new_fs,
                origin=origin,
                mirror=mirror,
                stroke_width=new_sw,
            )
        ]
        target["x"] = round(new_x, 2)
        target["y"] = round(new_y, 2)
        target["angle"] = round(new_angle, 2)
        target["font_size"] = round(new_fs, 2)
        target["stroke_width"] = round(new_sw, 2)
        target["origin"] = origin
        target["mirror"] = mirror
        target["bbox"] = new_bbox
        target["is_modified"] = True

        new_cx = round((new_bbox[0] + new_bbox[2]) * 0.5, 2)
        new_cy = round((new_bbox[1] + new_bbox[3]) * 0.5, 2)
        moved_designators.append(
            {
                "designator": str(target.get("designator") or des),
                "attr_id": str(target.get("attr_id") or pid),
                "from_cx": old_cx,
                "from_cy": old_cy,
                "to_cx": new_cx,
                "to_cy": new_cy,
                "from_angle": round(old_angle, 1),
                "to_angle": round(new_angle, 1),
                "old_bbox": old_bbox,
                "new_bbox": new_bbox,
            }
        )

    strings = after["silkscreen"]["strings"]
    for idx, cs in enumerate(ops.get("create_strings") or []):
        if not isinstance(cs, dict):
            continue
        text = str(cs.get("text") or "")
        x = float(cs.get("x", 0.0))
        y = float(cs.get("y", 0.0))
        angle = float(cs.get("rotation", 0.0))
        fs = float(cs.get("fontSize", 35.0))
        sw = float(cs.get("lineWidth", 6.0))
        origin = str(cs.get("origin") or "LEFT_BOTTOM")
        mirror = bool(cs.get("mirror", False))
        bbox = [
            round(v, 2)
            for v in silkscreen_bbox_for_pose(
                text,
                x,
                y,
                angle,
                fs,
                origin=origin,
                mirror=mirror,
                stroke_width=sw,
            )
        ]
        item = {
            "string_id": f"preview_str_{idx + 1}",
            "text": text,
            "layer_id": int(cs.get("layer", 3)),
            "x": round(x, 2),
            "y": round(y, 2),
            "angle": round(angle, 2),
            "font_size": round(fs, 2),
            "stroke_width": round(sw, 2),
            "origin": origin,
            "mirror": mirror,
            "locked": False,
            "bbox": bbox,
            "is_new": True,
        }
        strings.append(item)
        added_strings.append(
            {
                "designator": str(cs.get("designator") or ""),
                "pin_number": str(cs.get("pinNumber") or ""),
                "text": text,
                "x": round((bbox[0] + bbox[2]) * 0.5, 2),
                "y": round((bbox[1] + bbox[3]) * 0.5, 2),
                "bbox": bbox,
            }
        )

    tracks = after["tracks"]
    track_by_id = {str(t.get("id") or ""): t for t in tracks if t.get("id")}
    for ml in ops.get("modify_lines") or []:
        if not isinstance(ml, dict):
            continue
        lid = str(ml.get("primitiveId") or "")
        t = track_by_id.get(lid)
        if t is None:
            continue
        old_coords = [t["x1"], t["y1"], t["x2"], t["y2"]]
        t["x1"] = round(float(ml.get("startX", t["x1"])), 2)
        t["y1"] = round(float(ml.get("startY", t["y1"])), 2)
        t["x2"] = round(float(ml.get("endX", t["x2"])), 2)
        t["y2"] = round(float(ml.get("endY", t["y2"])), 2)
        t["is_modified"] = True
        modified_tracks.append(
            {
                "id": lid,
                "old": old_coords,
                "new": [t["x1"], t["y1"], t["x2"], t["y2"]],
            }
        )

    for idx, cl in enumerate(ops.get("create_lines") or []):
        if not isinstance(cl, dict):
            continue
        seg = {
            "id": f"preview_chamfer_{idx + 1}",
            "net": str(cl.get("net") or ""),
            "layer_id": int(cl.get("layer", 1)),
            "x1": round(float(cl.get("startX", 0.0)), 2),
            "y1": round(float(cl.get("startY", 0.0)), 2),
            "x2": round(float(cl.get("endX", 0.0)), 2),
            "y2": round(float(cl.get("endY", 0.0)), 2),
            "w": round(max(2.5, float(cl.get("lineWidth", 6.0))), 2),
            "locked": False,
            "is_new": True,
        }
        tracks.append(seg)
        added_tracks.append(
            {
                "x1": seg["x1"],
                "y1": seg["y1"],
                "x2": seg["x2"],
                "y2": seg["y2"],
                "w": seg["w"],
                "layer_id": seg["layer_id"],
                "net": seg["net"],
            }
        )

    vias = after["vias"]
    for idx, cv in enumerate(ops.get("create_vias") or []):
        if not isinstance(cv, dict):
            continue
        via_item = {
            "id": str(cv.get("viaId") or f"preview_via_{idx + 1}"),
            "net": str(cv.get("net") or "GND"),
            "x": round(float(cv.get("x", 0.0)), 2),
            "y": round(float(cv.get("y", 0.0)), 2),
            "d": round(max(6.0, float(cv.get("viaDiameter", 24.0))), 2),
            "hole_d": round(max(3.0, float(cv.get("holeDiameter", 12.0))), 2),
            "is_new": True,
        }
        vias.append(via_item)
        added_vias.append(
            {
                "id": via_item["id"],
                "designator": str(cv.get("designator") or ""),
                "pad_num": str(cv.get("padNum") or ""),
                "net": via_item["net"],
                "x": via_item["x"],
                "y": via_item["y"],
                "d": via_item["d"],
                "hole_d": via_item["hole_d"],
            }
        )

    after["stats"]["tracks"] = len(tracks)
    after["stats"]["vias"] = len(vias)
    after["stats"]["silkscreen_strings"] = len(strings)

    diff_meta = {
        "moved_designators": moved_designators,
        "added_strings": added_strings,
        "modified_tracks": modified_tracks,
        "added_tracks": added_tracks,
        "added_vias": added_vias,
        "summary": {
            "moved_count": len(moved_designators),
            "added_strings_count": len(added_strings),
            "modified_tracks_count": len(modified_tracks),
            "added_tracks_count": len(added_tracks),
            "added_vias_count": len(added_vias),
        },
    }
    return after, diff_meta
