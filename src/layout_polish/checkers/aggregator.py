"""Lightweight pure-deterministic cross-module Finding projection & aggregation (P1-6).

Zero LLM calls, zero checker rewrites: this module only projects read-only
outputs from SCH / BOM / DS / M6 into the unified ``Finding`` contract and
indexes findings by ``(designator, net_name, bbox_mil)`` to emit:

1. Cross-module duplicate grouping & cross-references (e.g. M3
   ``GND_VIA_TOO_FAR`` <-> M5 ``FAR_CAP_GND_VIA`` on the same capacitor).
2. Cross-module suggestion conflicts & compound risks (e.g. M3 pull-closer
   decoupling advice vs M5 ``DOMAIN_MIXING`` / ``SPLIT_CROSSING``; M4
   differential-pair nets hitting M5 split crossings or M6c missing stitching).
3. Cross-document root-cause penetration (``SCH`` S1/S2/S3/S4/S5 and ``BOM``
   G1-G7 hits linked to downstream M3 / M4 / M5 / DS findings).
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

from layout_polish.checkers.evidence_correlation import correlate_engineering_evidence
from layout_polish.finding_contract import (
    map_return_risk_verdict,
    map_stitching_verdict,
)
from layout_polish.optimizers.geometry2d import pad_world_aabb
from layout_polish.parser.eprj3_loader import ComponentItem, PcbModel
from layout_polish.selective import Finding

_DES_RE = re.compile(r"^[A-Z]{1,4}\d+[A-Z0-9_]*$")
_M3_VIA_RULES = frozenset({"GND_VIA_TOO_FAR", "MISSING_GND_VIA"})
_M5_VIA_RULES = frozenset({"FAR_CAP_GND_VIA", "FAR_POWER_GND_VIA", "MISSING_POWER_GND_VIA"})
_M3_LAYOUT_RULES = frozenset({
    "TOO_FAR", "REVERSED_ORDER", "DAISY_CHAIN", "MISSING_CAP",
    "GND_VIA_TOO_FAR", "MISSING_GND_VIA",
})
_M5_CONFLICT_RULES = frozenset({
    "DOMAIN_MIXING", "UNIFIED_GND_ANALOG_POWER_MIX", "DOMAIN_ZONE_OVERLAP",
    "SPLIT_CROSSING", "CROSS_GROUND_DOMAIN", "SW_NODE_SPLIT_CROSSING",
    "REF_PLANE_SLOT_CROSSING",
})
_M5_SPLIT_RULES = frozenset({
    "SPLIT_CROSSING", "CROSS_GROUND_DOMAIN", "SW_NODE_SPLIT_CROSSING",
    "REF_PLANE_SLOT_CROSSING",
})
_M6_STITCH_RULES = frozenset({
    "STITCHING_MISSING", "STITCHING_DEGRADED_PLANE", "STITCHING_UNJUDGEABLE",
})
_SCH_ROOT_RULES = frozenset({
    "SCH_FLOATING_PIN", "SCH_DANGLING_NET", "SCH_PCB_PIN_COUNT",
    "SCH_PCB_NET_MISMATCH", "SCH_POWER_PIN_NET",
})


def _comp_map(pcb: PcbModel | None) -> dict[str, ComponentItem]:
    if pcb is None:
        return {}
    return {
        (c.designator or "").strip(): c
        for c in pcb.components.values()
        if (c.designator or "").strip()
    }


def _comp_bbox_mil(comp: ComponentItem | None) -> list[float] | None:
    if comp is None:
        return None
    if comp.pads:
        boxes = [pad_world_aabb(p) for p in comp.pads]
        return [
            round(min(b[0] for b in boxes), 2),
            round(min(b[1] for b in boxes), 2),
            round(max(b[2] for b in boxes), 2),
            round(max(b[3] for b in boxes), 2),
        ]
    return [round(comp.x, 2), round(comp.y, 2), round(comp.x, 2), round(comp.y, 2)]


def _prefix(domain: str) -> str:
    return f"{domain}|" if domain else ""


def _bom_check_designators(check: dict[str, Any]) -> list[str]:
    """Extract component designators referenced inside a BomGateReport check dict."""
    found: list[str] = []
    seen: set[str] = set()

    def _add(val: Any) -> None:
        s = str(val or "").strip()
        if s and s not in seen:
            seen.add(s)
            found.append(s)

    for key in ("only_in_sch", "only_in_pcb", "only_in_bom", "dnp_in_cpl", "missing_from_cpl"):
        for item in check.get(key) or []:
            _add(item)
    for key in ("mismatches", "qty_mismatches", "issues"):
        for entry in check.get(key) or []:
            if not isinstance(entry, dict):
                continue
            if entry.get("designator"):
                _add(entry["designator"])
            for d in entry.get("designators") or []:
                _add(d)
    return found


def project_schematic_findings(
    sch_report: Any,
    pcb: PcbModel | None = None,
    *,
    domain: str = "",
) -> list[Finding]:
    """Project a ``SchematicAuditReport`` (or dict) into read-only unified Findings."""
    if sch_report is None:
        return []
    raw_items = sch_report.get("findings") if isinstance(sch_report, dict) else getattr(sch_report, "findings", [])
    pcb_title = (
        str(sch_report.get("pcb_title") or "")
        if isinstance(sch_report, dict)
        else str(getattr(sch_report, "pcb_title", "") or "")
    ) or (pcb.title if pcb is not None else "")
    comps = _comp_map(pcb)
    pfx = _prefix(domain)
    out: list[Finding] = []
    for item in raw_items or []:
        d = item if isinstance(item, dict) else item.to_dict()
        code = str(d.get("code") or "SCH_UNMEASURED")
        des = str(d.get("designator") or "").strip()
        pin = str(d.get("pin_number") or "").strip()
        net = str(d.get("net_name") or d.get("sch_net_name") or "").strip()
        targets = tuple(x for x in (des, net) if x) or (pcb_title or "schematic",)
        loc = dict(d.get("location") or {})
        loc["pcb_title"] = pcb_title
        comp = comps.get(des) if des else None
        if comp is not None:
            loc.setdefault("x_mil", round(comp.x, 2))
            loc.setdefault("y_mil", round(comp.y, 2))
            loc.setdefault("layer_id", comp.layer_id)
            bbox = _comp_bbox_mil(comp)
            if bbox is not None:
                loc.setdefault("bbox_mil", bbox)
        ev = dict(d.get("evidence") or {})
        ev.setdefault("source", "rules")
        if d.get("recommendation"):
            ev.setdefault("recommendation", d["recommendation"])
        fid = f"{pfx}SCH:{code}:{des or '-'}:{pin or '-'}:{net or '-'}"
        out.append(Finding(
            finding_id=fid,
            module="SCH",
            rule=code,
            target_ids=targets,
            title=str(d.get("title") or code),
            detail=str(d.get("detail") or ""),
            severity=str(d.get("severity") or "WARN"),
            fixable=False,
            unfixable_reason="原理图检查为只读项，无自动改原理图写回器",
            before_state={"designator": des, "pin_number": pin, "net": net},
            pcb_title=pcb_title,
            alert_class=str(d.get("alert_class") or ""),
            evidence=ev,
            location=loc,
            limitations=list(d.get("limitations") or []),
            requires_human_review=bool(d.get("requires_human_review", False)),
        ))
    return out


def project_bom_findings(
    bom_report: Any,
    pcb: PcbModel | None = None,
    *,
    domain: str = "",
) -> list[Finding]:
    """Project non-PASS checks of a ``BomGateReport`` (or dict) into read-only Findings."""
    if bom_report is None:
        return []
    checks = bom_report.get("checks") if isinstance(bom_report, dict) else getattr(bom_report, "checks", {})
    pcb_title = (
        str(bom_report.get("pcb_title") or "")
        if isinstance(bom_report, dict)
        else str(getattr(bom_report, "pcb_title", "") or "")
    ) or (pcb.title if pcb is not None else "")
    comps = _comp_map(pcb)
    pfx = _prefix(domain)
    out: list[Finding] = []
    for key, check in (checks or {}).items():
        if not isinstance(check, dict):
            continue
        status = str(check.get("status") or "").upper()
        if status == "PASS":
            continue
        rule = {
            "FAIL": "BOM_GATE_FAIL",
            "WARN": "BOM_GATE_WARN",
            "UNMEASURED": "BOM_GATE_UNMEASURED",
        }.get(status, "BOM_GATE_UNMEASURED")
        des_list = _bom_check_designators(check)
        targets = tuple(des_list) if des_list else (str(key),)
        loc: dict[str, Any] = {"pcb_title": pcb_title, "check": str(key)}
        if len(des_list) == 1 and des_list[0] in comps:
            c = comps[des_list[0]]
            loc.update({"designator": c.designator, "x_mil": round(c.x, 2), "y_mil": round(c.y, 2)})
            bbox = _comp_bbox_mil(c)
            if bbox is not None:
                loc["bbox_mil"] = bbox
        ev: dict[str, Any] = {
            "check": str(key),
            "status": status,
            "reason": str(check.get("reason") or ""),
            "designators": des_list,
            "source": "rules",
        }
        out.append(Finding(
            finding_id=f"{pfx}BOM:{key}:{status}",
            module="BOM",
            rule=rule,
            target_ids=targets,
            title=f"BOM 门禁 {key} {status}",
            detail=str(check.get("reason") or f"{key} 状态为 {status}"),
            severity="ERROR" if status == "FAIL" else "WARN",
            fixable=False,
            unfixable_reason="BOM/CPL 门禁为只读项，无自动写回器",
            before_state={"check": str(key), "status": status},
            pcb_title=pcb_title,
            evidence=ev,
            location=loc,
        ))
    return out


def project_datasheet_findings(
    ds_findings: list[Any],
    pcb: PcbModel | None = None,
    *,
    domain: str = "",
) -> list[Finding]:
    """Project standalone ``ConstraintFinding`` items into read-only ``DS`` Findings."""
    if not ds_findings:
        return []
    pcb_title = pcb.title if pcb is not None else ""
    comps = _comp_map(pcb)
    pfx = _prefix(domain)
    out: list[Finding] = []
    for item in ds_findings:
        d = item if isinstance(item, dict) else item.to_dict()
        code = str(d.get("code") or "DS_CANNOT_JUDGE")
        des = str(d.get("designator") or "").strip()
        cid = str(d.get("constraint_id") or "").strip()
        net = str(d.get("net_name") or "").strip()
        loc: dict[str, Any] = {"pcb_title": pcb_title, "designator": des, "net_name": net}
        if d.get("x_mil") is not None:
            loc["x_mil"] = d["x_mil"]
        if d.get("y_mil") is not None:
            loc["y_mil"] = d["y_mil"]
        if d.get("layer_id") is not None:
            loc["layer_id"] = d["layer_id"]
        if des in comps:
            bbox = _comp_bbox_mil(comps[des])
            if bbox is not None:
                loc["bbox_mil"] = bbox
        out.append(Finding(
            finding_id=f"{pfx}DS:{code}:{des or '-'}:{cid or '-'}",
            module="DS",
            rule=code,
            target_ids=tuple(x for x in (des, net) if x) or (cid or code,),
            title=str(d.get("title") or code),
            detail=str(d.get("detail") or ""),
            severity=str(d.get("severity") or "WARN"),
            fixable=False,
            unfixable_reason="数据手册约束检查为只读建议项，无自动写回器",
            before_state={"designator": des, "net": net, "constraint_id": cid},
            pcb_title=pcb_title,
            constraint_type=str(d.get("constraint_type") or "ADVISORY"),
            fix_permission=str(d.get("fix_permission") or "DETECT_ONLY"),
            evidence={
                "constraint_id": cid,
                "datasheet_ref": str(d.get("datasheet_ref") or ""),
                "recommendation": str(d.get("recommendation") or ""),
                "source": "rules",
            },
            location=loc,
        ))
    return out


def project_m6_findings(
    *,
    role_table: Any = None,
    stitching_report: Any = None,
    return_risks: list[Any] | None = None,
    pcb: PcbModel | None = None,
    domain: str = "",
) -> list[Finding]:
    """Project M6 layer roles, stitching, and return-risk assessments into unified Findings.

    Every ``return_risk`` / ``stitching`` A/B/C verdict passes through
    :mod:`layout_polish.finding_contract` so intact ``A`` items never become
    class-A violations and unjudgeable ``C`` items map to unified class ``D``.
    """
    pcb_title = pcb.title if pcb is not None else ""
    comps = _comp_map(pcb)
    pfx = _prefix(domain)
    out: list[Finding] = []

    if role_table is not None:
        layers = (role_table.get("layers") if isinstance(role_table, dict) else getattr(role_table, "layers", {})) or {}
        for lid in sorted(layers, key=lambda k: int(k)):
            entry = layers[lid]
            role = entry.get("role") if isinstance(entry, dict) else getattr(entry, "role", "")
            if role == "UNKNOWN":
                ev = entry.get("evidence") if isinstance(entry, dict) else getattr(entry, "evidence", {})
                out.append(Finding(
                    finding_id=f"{pfx}M6:LAYER_ROLE_UNKNOWN:L{lid}",
                    module="M6",
                    rule="LAYER_ROLE_UNKNOWN",
                    target_ids=(f"layer:{lid}",),
                    title=f"铜层 L{lid} 角色无法确定（UNKNOWN）",
                    detail=f"铜层 L{lid} 的铺铜与走线证据未匹配确定性角色规则；建议通过 --role-overrides 显式标注",
                    severity="WARN",
                    fixable=False,
                    unfixable_reason="叠层角色需人工确认或通过 --role-overrides 声明",
                    pcb_title=pcb_title,
                    alert_class="D",
                    evidence={"layer_id": int(lid), "role": "UNKNOWN", "layer_evidence": dict(ev or {}), "source": "rules"},
                    location={"pcb_title": pcb_title, "layer_id": int(lid)},
                ))
        disagreements = (
            role_table.get("role_disagreements")
            if isinstance(role_table, dict)
            else getattr(role_table, "role_disagreements", [])
        ) or []
        for dis in disagreements:
            d = dis if isinstance(dis, dict) else dis.to_dict()
            lid = int(d["layer_id"])
            out.append(Finding(
                finding_id=f"{pfx}M6:LAYER_ROLE_DISAGREEMENT:L{lid}",
                module="M6",
                rule="LAYER_ROLE_DISAGREEMENT",
                target_ids=(f"layer:{lid}",),
                title=f"铜层 L{lid} 人工角色覆写与机器推断不一致",
                detail=f"L{lid} 人工标注为 {d['human_role']}，机器推断为 {d['machine_role']}（已按人工标注生效，保留双边证据）",
                severity="WARN",
                fixable=False,
                unfixable_reason="人工层角色覆写分歧仅作复核提示",
                pcb_title=pcb_title,
                alert_class="B",
                evidence={"layer_id": lid, "human_role": d["human_role"], "machine_role": d["machine_role"],
                          "human_assertion": d.get("human_assertion") or {}, "source": "rules"},
                location={"pcb_title": pcb_title, "layer_id": lid},
            ))

    if stitching_report is not None:
        assessments = (
            stitching_report.get("assessments")
            if isinstance(stitching_report, dict)
            else getattr(stitching_report, "assessments", [])
        ) or []
        for item in assessments:
            d = item if isinstance(item, dict) else item.to_dict()
            alert_cls = map_stitching_verdict(d)
            if alert_cls is None:
                continue  # verdict A (intact) -> PASS, not a Finding
            reason = str(d.get("reason") or "")
            ev = dict(d.get("evidence") or {})
            if alert_cls == "D":
                rule = "STITCHING_UNJUDGEABLE"
                title = f"换层缝合无法判定（{d.get('net', '')}）"
            elif ev.get("verdict_basis") in ("shared_degraded", "bridging_degraded") or (
                not ev.get("verdict_basis")
                and ("degraded" in reason.lower() or ev.get("bridging_via_id") or ev.get("shared_reference_layers"))
            ):
                rule = "STITCHING_DEGRADED_PLANE"
                title = f"换层参考面退化（{d.get('net', '')}）"
            else:
                rule = "STITCHING_MISSING"
                title = f"换层缺少桥接缝合地过孔（{d.get('net', '')}）"
            net = str(d.get("net") or "")
            via_id = str(d.get("via_id") or "")
            fl, tl = d.get("from_layer"), d.get("to_layer")
            ev.update({"stitching_verdict": d.get("verdict"), "via_id": via_id,
                       "from_layer": fl, "to_layer": tl, "net_name": net, "source": "rules"})
            # Stitching-via repair (2026-12-20): only evidence-sufficient
            # STITCHING_MISSING events are fixable (provably missing
            # bridge, continuous ground plane + same ground net pour on
            # both sides). Degraded/unjudgeable planes and cross-ground
            # bridges stay advice-only / manual-switch territory.
            fix_evidence: dict[str, Any] = {"eligible": False, "reason": ""}
            if rule == "STITCHING_MISSING" and pcb is not None:
                from layout_polish.checkers.stitching import stitching_fix_evidence

                fix_evidence = stitching_fix_evidence(d, pcb)
            ev["stitching_fix"] = fix_evidence
            stitch_fixable = bool(fix_evidence.get("eligible"))
            out.append(Finding(
                finding_id=f"{pfx}M6:{rule}:{net}:{via_id}:{fl}->{tl}",
                module="M6",
                rule=rule,
                target_ids=tuple(x for x in (net, via_id) if x) or (rule,),
                title=title,
                detail=reason,
                severity="WARN",
                fixable=stitch_fixable,
                fix_command="stitching-vias" if stitch_fixable else None,
                unfixable_reason=(
                    "" if stitch_fixable else
                    f"换层缝合自动修复证据不足：{fix_evidence.get('reason') or '参考面调整属多层规划'}"),
                before_state={"net": net, "via_id": via_id, "from_layer": fl, "to_layer": tl},
                pcb_title=pcb_title,
                alert_class=alert_cls,
                evidence=ev,
                location={"pcb_title": pcb_title, "layer_id": fl, "to_layer": tl,
                          "x_mil": d.get("x"), "y_mil": d.get("y"), "net_name": net},
            ))

    for rr in return_risks or []:
        d = rr if isinstance(rr, dict) else rr.to_dict()
        alert_cls = map_return_risk_verdict(d)
        if alert_cls is None:
            continue  # verdict A (complete) -> PASS, not a Finding
        des = str(d.get("designator") or "")
        rule = {
            "A": "RETURN_RISK_BROKEN",
            "B": "RETURN_RISK_POTENTIAL",
            "D": "RETURN_RISK_UNJUDGEABLE",
        }.get(alert_cls, "RETURN_RISK_UNJUDGEABLE")
        title = {
            "A": f"多层电源模块 {des} 回流路径断裂",
            "B": f"多层电源模块 {des} 回流完整性存在潜在风险",
            "D": f"多层电源模块 {des} 回流风险无法判定",
        }[alert_cls]
        loc: dict[str, Any] = {"pcb_title": pcb_title, "designator": des}
        comp = comps.get(des)
        if comp is not None:
            loc.update({"x_mil": round(comp.x, 2), "y_mil": round(comp.y, 2), "layer_id": comp.layer_id})
            bbox = _comp_bbox_mil(comp)
            if bbox is not None:
                loc["bbox_mil"] = bbox
        out.append(Finding(
            finding_id=f"{pfx}M6:{rule}:{des}",
            module="M6",
            rule=rule,
            target_ids=(des,) if des else (rule,),
            title=title,
            detail=str(d.get("reason") or ""),
            severity="ERROR" if alert_cls == "A" else "WARN",
            fixable=False,
            unfixable_reason="多层电源回流风险需结合布局与叠层人工调整",
            before_state={"designator": des, "verdict": d.get("verdict")},
            pcb_title=pcb_title,
            alert_class=alert_cls,
            evidence={"return_risk_verdict": d.get("verdict"), "input_half": d.get("input_half"),
                      "output_half": d.get("output_half"), "source": "rules"},
            location=loc,
        ))
    return out


def extract_finding_refs(
    finding: Finding,
    pcb: PcbModel | None = None,
    *,
    _comps: dict[str, ComponentItem] | None = None,
    _tracks: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministically extract ``(designators, nets, bbox_mil)`` anchors from one Finding."""
    comps = _comps if _comps is not None else _comp_map(pcb)
    tracks = _tracks if _tracks is not None else ({t.line_id: t for t in pcb.tracks} if pcb is not None else {})
    designators: set[str] = set()
    nets: set[str] = set()
    loc = finding.location or {}
    bs = finding.before_state or {}
    ev = finding.evidence or {}

    def _add_des(val: Any) -> None:
        s = str(val or "").strip()
        if not s:
            return
        if comps:
            if s in comps:
                designators.add(s)
            elif _DES_RE.match(s) and s not in nets:
                designators.add(s)
        elif _DES_RE.match(s):
            designators.add(s)

    def _add_net(val: Any) -> None:
        for part in str(val or "").split(","):
            s = part.strip()
            if s:
                nets.add(s)

    for src in (loc.get("net_name"), loc.get("paired_net_name"), bs.get("net"), bs.get("net_name"),
                ev.get("net_name"), ev.get("power_net"), ev.get("pos_net"), ev.get("neg_net"),
                ev.get("sch_net_name"), ev.get("pcb_net_name")):
        _add_net(src)
    if finding.module == "M4":
        for tid in finding.target_ids:
            _add_net(tid)

    for src in (loc.get("designator"), bs.get("designator"), bs.get("ic"), bs.get("nearest_cap"),
                bs.get("fix_designator"), bs.get("analog_item"), bs.get("power_item"),
                ev.get("designator"), ev.get("analog_item"), ev.get("power_item")):
        _add_des(src)
    for key in ("related_caps", "related_designators", "designators"):
        for item in ev.get(key) or []:
            _add_des(item)
    if finding.module != "M4" and not finding.rule.startswith("LAYER_ROLE_"):
        for tid in finding.target_ids:
            if tid in comps or (not comps and _DES_RE.match(tid) and tid not in nets):
                designators.add(tid)

    bbox: list[float] | None = None
    raw_bbox = loc.get("bbox_mil")
    if isinstance(raw_bbox, (list, tuple)) and len(raw_bbox) == 4:
        bbox = [float(v) for v in raw_bbox]
    elif comps and designators:
        boxes = [b for d in sorted(designators) if (b := _comp_bbox_mil(comps.get(d))) is not None]
        if boxes:
            bbox = [
                round(min(b[0] for b in boxes), 2), round(min(b[1] for b in boxes), 2),
                round(max(b[2] for b in boxes), 2), round(max(b[3] for b in boxes), 2),
            ]
    elif tracks:
        segs = [tracks[tid] for tid in finding.target_ids if tid in tracks]
        if segs:
            bbox = [
                round(min(min(s.x1, s.x2) for s in segs), 2), round(min(min(s.y1, s.y2) for s in segs), 2),
                round(max(max(s.x1, s.x2) for s in segs), 2), round(max(max(s.y1, s.y2) for s in segs), 2),
            ]
    if bbox is None and loc.get("x_mil") is not None and loc.get("y_mil") is not None:
        x, y = float(loc["x_mil"]), float(loc["y_mil"])
        bbox = [round(x, 2), round(y, 2), round(x, 2), round(y, 2)]

    return {"designators": sorted(designators), "nets": sorted(nets), "bbox_mil": bbox}


def _bbox_gap_mil(a: list[float] | None, b: list[float] | None) -> float | None:
    if a is None or b is None:
        return None
    dx = max(0.0, max(a[0] - b[2], b[0] - a[2]))
    dy = max(0.0, max(a[1] - b[3], b[1] - a[3]))
    return math.hypot(dx, dy)


def _cap_targets(f: Finding, refs: dict[str, Any]) -> set[str]:
    caps: set[str] = set()
    for src in (f.before_state.get("nearest_cap"), f.before_state.get("fix_designator"),
                f.before_state.get("designator")):
        s = str(src or "").strip()
        if s:
            caps.add(s)
    for c in (f.evidence.get("related_caps") or []):
        s = str(c or "").strip()
        if s:
            caps.add(s)
    return caps or set(refs["designators"])


@dataclass
class CrossModuleAggregation:
    """Deterministic cross-module deduplication, conflict & root-cause index."""

    duplicate_groups: list[dict[str, Any]] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    causal_links: list[dict[str, Any]] = field(default_factory=list)
    related_by_finding: dict[str, list[str]] = field(default_factory=dict)
    refs_by_finding: dict[str, dict[str, Any]] = field(default_factory=dict)
    hotspots: list[dict[str, Any]] = field(default_factory=list)
    index_summary: dict[str, int] = field(default_factory=dict)
    evidence_relations: list[dict[str, Any]] = field(default_factory=list)
    closed_loops: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    silkscreen_priorities: list[dict[str, Any]] = field(default_factory=list)
    correlation_summary: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "duplicate_groups": list(self.duplicate_groups),
            "conflicts": list(self.conflicts),
            "causal_links": list(self.causal_links),
            "related_by_finding": {k: list(v) for k, v in sorted(self.related_by_finding.items())},
            "hotspots": list(self.hotspots),
            "index_summary": dict(self.index_summary),
            "evidence_relations": list(self.evidence_relations),
            "closed_loops": {k: list(v) for k, v in self.closed_loops.items()},
            "silkscreen_priorities": list(self.silkscreen_priorities),
            "correlation_summary": dict(self.correlation_summary),
        }


def aggregate_findings(
    findings: list[Finding],
    *,
    pcb: PcbModel | None = None,
    spatial_proximity_mil: float = 250.0,
    role_table: Any = None,
    topology: Any = None,
    stitching_report: Any = None,
    diff_audit: Any = None,
    decouple_audit: Any = None,
    ground_audit: Any = None,
    schematic: Any = None,
    constraint_sheets: Any = None,
) -> CrossModuleAggregation:
    """Index unified Findings by ``(designator, net_name, bbox_mil)`` and link cross-module items."""
    comps = _comp_map(pcb)
    tracks = {t.line_id: t for t in pcb.tracks} if pcb is not None else {}
    refs_by_id: dict[str, dict[str, Any]] = {}
    by_des: dict[str, list[Finding]] = {}
    by_net: dict[str, list[Finding]] = {}
    spatial_count = 0

    for f in findings:
        refs = extract_finding_refs(f, pcb, _comps=comps, _tracks=tracks)
        refs_by_id[f.finding_id] = refs
        for d in refs["designators"]:
            by_des.setdefault(d, []).append(f)
        for n in refs["nets"]:
            by_net.setdefault(n, []).append(f)
        if refs["bbox_mil"] is not None:
            spatial_count += 1

    related: dict[str, set[str]] = {}

    def _link(a_id: str, b_id: str) -> None:
        if a_id != b_id:
            related.setdefault(a_id, set()).add(b_id)
            related.setdefault(b_id, set()).add(a_id)

    duplicate_groups: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    causal_links: list[dict[str, Any]] = []

    # 1. Duplicate / corroborated cross-references (M3 GND via <-> M5 cap/power GND via).
    m3_vias = [f for f in findings if f.module == "M3" and f.rule in _M3_VIA_RULES]
    m5_vias = [f for f in findings if f.module == "M5" and f.rule in _M5_VIA_RULES]
    via_buckets: dict[str, list[Finding]] = {}
    for f in m3_vias + m5_vias:
        for cap in sorted(_cap_targets(f, refs_by_id[f.finding_id])):
            via_buckets.setdefault(cap, []).append(f)
    for cap, group in sorted(via_buckets.items()):
        mods = {f.module for f in group}
        if {"M3", "M5"} <= mods:
            ids = [f.finding_id for f in group]
            for i in range(len(ids)):
                for j in range(i + 1, len(ids)):
                    _link(ids[i], ids[j])
            duplicate_groups.append({
                "kind": "DUPLICATE_CAP_GND_VIA",
                "fix_target": cap,
                "shared_designators": [cap],
                "primary_finding_id": ids[0],
                "finding_ids": ids,
                "detail": f"M3 与 M5 对同一器件 {cap} 均报出地过孔偏远/缺失，合并去重并在补孔计划中避免重复计数",
            })

    # Corroborated M5 return corridor <-> M6 return risk on the same module.
    m5_ret = [f for f in findings if f.module == "M5" and f.rule in ("RETURN_PATH_BROKEN", "RETURN_PATH_SPLIT")]
    m6_ret = [f for f in findings if f.module == "M6" and f.rule.startswith("RETURN_RISK_")]
    for f6 in m6_ret:
        d6 = set(refs_by_id[f6.finding_id]["designators"])
        matched = [f5 for f5 in m5_ret if d6 & set(refs_by_id[f5.finding_id]["designators"])]
        if matched:
            ids = [f6.finding_id, *[m.finding_id for m in matched]]
            for m in matched:
                _link(f6.finding_id, m.finding_id)
            duplicate_groups.append({
                "kind": "CORROBORATED_RETURN_RISK",
                "shared_designators": sorted(d6),
                "primary_finding_id": f6.finding_id,
                "finding_ids": ids,
                "detail": f"M6 多层回流评估与 M5 回流走廊检查在 {', '.join(sorted(d6))} 上互引印证",
            })

    # 2a. Advice conflict: M3 decoupling placement/via vs M5 domain mixing / split crossing.
    m3_layout = [f for f in findings if f.module == "M3" and f.rule in _M3_LAYOUT_RULES]
    m5_conf = [f for f in findings if f.module == "M5" and f.rule in _M5_CONFLICT_RULES]
    seen_c1: set[tuple[str, str]] = set()
    for f3 in m3_layout:
        r3 = refs_by_id[f3.finding_id]
        d3, n3, b3 = set(r3["designators"]), set(r3["nets"]), r3["bbox_mil"]
        for f5 in m5_conf:
            pair = (f3.finding_id, f5.finding_id)
            if pair in seen_c1:
                continue
            r5 = refs_by_id[f5.finding_id]
            shared_d = sorted(d3 & set(r5["designators"]))
            shared_n = sorted(n3 & set(r5["nets"]))
            gap = _bbox_gap_mil(b3, r5["bbox_mil"])
            spatial_hit = gap is not None and gap <= spatial_proximity_mil
            if not (shared_d or shared_n or spatial_hit):
                continue
            seen_c1.add(pair)
            _link(f3.finding_id, f5.finding_id)
            basis = []
            if shared_d:
                basis.append(f"共涉器件 {','.join(shared_d)}")
            if shared_n:
                basis.append(f"共涉网络 {','.join(shared_n)}")
            if spatial_hit and gap is not None:
                basis.append(f"空间邻近 {gap:.1f} mil")
            if shared_d and shared_n:
                rel_type, conf_lvl, conf_basis = "SAME_COMPONENT", "CONFIRMED", "共涉确定器件位号与网络"
            elif shared_d:
                rel_type, conf_lvl, conf_basis = "SAME_COMPONENT", "HIGH", "共涉确定器件位号"
            elif shared_n:
                rel_type, conf_lvl, conf_basis = "SAME_NET", "HIGH", "共涉确定网络"
            else:
                rel_type, conf_lvl = "SAME_SPATIAL_REGION", "POTENTIAL"
                conf_basis = f"仅空间邻近 {gap:.1f} mil <= {spatial_proximity_mil:.1f} mil，无同器件/同网络确定性关联"
            conflicts.append({
                "kind": "M3_VS_M5_LAYOUT_CONFLICT",
                "finding_ids": [f3.finding_id, f5.finding_id],
                "modules": ["M3", "M5"],
                "shared_designators": shared_d,
                "shared_nets": shared_n,
                "bbox_gap_mil": round(gap, 2) if gap is not None else None,
                "relation_type": rel_type,
                "correlation_confidence": conf_lvl,
                "confidence_basis": conf_basis,
                "requires_human_review": True,
                "fix_permission_impact": "READ_ONLY_NO_UPGRADE",
                "detail": (
                    f"M3 ({f3.rule}) 建议拉近去耦电容/补孔，与 M5 ({f5.rule}) 存在建议权衡冲突"
                    f"（{'；'.join(basis)}；关联等级 {conf_lvl}），请工程师人工权衡布局优先级避免加剧跨域混排或跨分割"
                ),
            })

    # 2b. Compound risk: M4 diff pair net hits M5 split crossing or M6c stitching issue.
    m4_items = [f for f in findings if f.module == "M4"]
    ret_items = [
        f for f in findings
        if (f.module == "M5" and f.rule in _M5_SPLIT_RULES)
        or (f.module == "M6" and f.rule in _M6_STITCH_RULES)
    ]
    for f4 in m4_items:
        n4 = set(refs_by_id[f4.finding_id]["nets"])
        if not n4:
            continue
        for fr in ret_items:
            shared_n = sorted(n4 & set(refs_by_id[fr.finding_id]["nets"]))
            if not shared_n:
                continue
            _link(f4.finding_id, fr.finding_id)
            conflicts.append({
                "kind": "M4_DIFF_PAIR_RETURN_COMPOUND_RISK",
                "finding_ids": [f4.finding_id, fr.finding_id],
                "modules": ["M4", fr.module],
                "shared_designators": [],
                "shared_nets": shared_n,
                "detail": (
                    f"M4 差分对网络 {', '.join(shared_n)} 同时命中 {fr.module}:{fr.rule}，"
                    "存在差分时序/耦合与参考面回流叠加风险，建议优先联合排查"
                ),
            })

    # 3. Cross-document root-cause links: SCH (S1-S5) and BOM (G1-G7) -> M3 / M4 / M5 / DS.
    downstream = [f for f in findings if f.module in ("M3", "M4", "M5", "DS") or f.rule.startswith("DS_")]
    for fs in (f for f in findings if f.module == "SCH" and f.rule in _SCH_ROOT_RULES):
        rs = refs_by_id[fs.finding_id]
        ds_set, ns_set = set(rs["designators"]), set(rs["nets"])
        hits: list[Finding] = []
        hit_d: set[str] = set()
        hit_n: set[str] = set()
        for fd in downstream:
            rd = refs_by_id[fd.finding_id]
            sd = ds_set & set(rd["designators"])
            sn = ns_set & set(rd["nets"])
            if sd or sn:
                hits.append(fd)
                hit_d.update(sd)
                hit_n.update(sn)
                _link(fs.finding_id, fd.finding_id)
        if hits:
            causal_links.append({
                "kind": "SCH_ROOT_CAUSE",
                "root_finding_id": fs.finding_id,
                "root_rule": fs.rule,
                "affected_finding_ids": [h.finding_id for h in hits],
                "shared_designators": sorted(hit_d),
                "shared_nets": sorted(hit_n),
                "detail": (
                    f"原理图 {fs.rule} 命中 {', '.join(sorted(hit_d | hit_n))}，"
                    f"可能是下游 {len(hits)} 条 PCB/数据手册告警的根因，建议先核对原理图并同步 ECO"
                ),
            })

    for fb in (f for f in findings if f.module == "BOM" and f.rule in ("BOM_GATE_FAIL", "BOM_GATE_WARN")):
        db_set = set(refs_by_id[fb.finding_id]["designators"])
        if not db_set:
            continue
        hits_b: list[Finding] = []
        hit_db: set[str] = set()
        for fd in downstream:
            sd = db_set & set(refs_by_id[fd.finding_id]["designators"])
            if sd:
                hits_b.append(fd)
                hit_db.update(sd)
                _link(fb.finding_id, fd.finding_id)
        if hits_b:
            causal_links.append({
                "kind": "BOM_ROOT_CAUSE",
                "root_finding_id": fb.finding_id,
                "root_rule": fb.rule,
                "affected_finding_ids": [h.finding_id for h in hits_b],
                "shared_designators": sorted(hit_db),
                "shared_nets": [],
                "detail": (
                    f"BOM 门禁命中器件 {', '.join(sorted(hit_db))}，"
                    f"可能影响下游 {len(hits_b)} 条 M3/M5/数据手册检查结论，建议优先核实 BOM/DNP"
                ),
            })

    hotspots: list[dict[str, Any]] = []
    for kind_lbl, bucket in (("designator", by_des), ("net", by_net)):
        for key, group in sorted(bucket.items()):
            mods = sorted({f.module for f in group})
            if len(mods) >= 2:
                hotspots.append({
                    "anchor_kind": kind_lbl,
                    "anchor": key,
                    "modules": mods,
                    "finding_ids": [f.finding_id for f in group],
                })

    corr = correlate_engineering_evidence(
        findings,
        pcb=pcb,
        refs_by_finding=refs_by_id,
        spatial_proximity_mil=spatial_proximity_mil,
        role_table=role_table,
        topology=topology,
        stitching_report=stitching_report,
        diff_audit=diff_audit,
        decouple_audit=decouple_audit,
        ground_audit=ground_audit,
        schematic=schematic,
        constraint_sheets=constraint_sheets,
    )
    for rel_obj in corr.evidence_relations:
        if rel_obj.confidence_level != "UNVERIFIED" and len(rel_obj.finding_ids) >= 2:
            fids = rel_obj.finding_ids
            for i in range(len(fids)):
                for j in range(i + 1, len(fids)):
                    _link(fids[i], fids[j])
    corr_dict = corr.to_dict()

    return CrossModuleAggregation(
        duplicate_groups=duplicate_groups,
        conflicts=conflicts,
        causal_links=causal_links,
        related_by_finding={k: sorted(v) for k, v in related.items()},
        refs_by_finding=refs_by_id,
        hotspots=hotspots,
        index_summary={
            "total_findings": len(findings),
            "indexed_designators": len(by_des),
            "indexed_nets": len(by_net),
            "spatial_indexed": spatial_count,
            "duplicate_group_count": len(duplicate_groups),
            "conflict_count": len(conflicts),
            "causal_link_count": len(causal_links),
            "hotspot_count": len(hotspots),
            "evidence_relation_count": len(corr.evidence_relations),
        },
        evidence_relations=corr_dict["evidence_relations"],
        closed_loops=corr_dict["closed_loops"],
        silkscreen_priorities=corr_dict["silkscreen_priorities"],
        correlation_summary=corr_dict["correlation_summary"],
    )
