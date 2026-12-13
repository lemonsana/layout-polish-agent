"""Standardized 7-class cross-module engineering evidence correlation engine.

Pure deterministic Layer-2 module (zero LLM calls, zero ``services``/``selective``
runtime imports). Provides 7-type relations, 4-level confidence grading, 3 closed
engineering loops, and an LLM grounding gate capped at ``POTENTIAL``/``UNVERIFIED``.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable

from layout_polish.checkers.evidence_correlation_rules import (
    bbox_gap_mil,
    finding_anchors,
    fval,
    is_ground_net,
    is_power_net,
    role_map,
    rule_diff_pair_cross_layer_return,
    rule_power_domain_and_datasheet_closure,
    rule_silkscreen_semantic_priority,
)

RELATION_TYPES = (
    "SAME_NET", "SAME_COMPONENT", "SAME_SPATIAL_REGION", "SAME_LAYER_CHANGE_EVENT",
    "SAME_POWER_DOMAIN", "SAME_REFERENCE_PLANE", "DATASHEET_CONSTRAINT_BINDING",
)
CORRELATION_CONFIDENCE_LEVELS = ("CONFIRMED", "HIGH", "POTENTIAL", "UNVERIFIED")
VERIFICATION_STATUSES = (
    "DETERMINISTIC_GEOMETRY", "DETERMINISTIC_TOPOLOGY", "CROSS_DOCUMENT",
    "HEURISTIC_SEMANTIC", "LLM_PROPOSED_POTENTIAL", "INSUFFICIENT_DATA",
)
FIX_PERMISSION_NO_UPGRADE = "READ_ONLY_NO_UPGRADE"
_UNJUDGEABLE_DS = frozenset({"DS_CANNOT_JUDGE", "DS_NEEDS_SIMULATION", "DS_NEEDS_MEASUREMENT"})


def _sstrs(items: Iterable[Any]) -> tuple[str, ...]:
    return tuple(sorted({str(x).strip() for x in items if str(x or "").strip()}))


def _sints(items: Iterable[Any]) -> tuple[int, ...]:
    return tuple(sorted({x for x in items if isinstance(x, int) and not isinstance(x, bool)}))


def make_relation_id(relation_type: str, kind: str, anchors: Iterable[str]) -> str:
    payload = "|".join(_sstrs(anchors)) or kind
    h = hashlib.sha256(f"{relation_type}|{kind}|{payload}".encode("utf-8")).hexdigest()[:8]
    return f"REL:{relation_type}:{kind or 'GENERIC'}:{h}"


@dataclass(frozen=True)
class EvidenceRelation:
    relation_id: str
    relation_type: str
    secondary_relation_types: tuple[str, ...] = ()
    kind: str = ""
    source_modules: tuple[str, ...] = ()
    finding_ids: tuple[str, ...] = ()
    evidence_ids: tuple[str, ...] = ()
    related_designators: tuple[str, ...] = ()
    related_nets: tuple[str, ...] = ()
    related_layers: tuple[int, ...] = ()
    reference_layers: tuple[int, ...] = ()
    power_domains: tuple[str, ...] = ()
    via_ids: tuple[str, ...] = ()
    confidence_level: str = "POTENTIAL"
    confidence_basis: str = ""
    verification_status: str = "DETERMINISTIC_GEOMETRY"
    limitations: tuple[str, ...] = ()
    requires_human_review: bool = True
    fix_permission_impact: str = FIX_PERMISSION_NO_UPGRADE
    detail: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.relation_type not in RELATION_TYPES:
            raise ValueError(f"Unsupported relation_type: {self.relation_type}")
        conf = self.confidence_level if self.confidence_level in CORRELATION_CONFIDENCE_LEVELS else "UNVERIFIED"
        vstat = self.verification_status if self.verification_status in VERIFICATION_STATUSES else "INSUFFICIENT_DATA"
        object.__setattr__(self, "confidence_level", conf)
        object.__setattr__(self, "verification_status", vstat)
        object.__setattr__(self, "fix_permission_impact", FIX_PERMISSION_NO_UPGRADE)
        if conf in ("POTENTIAL", "UNVERIFIED"):
            object.__setattr__(self, "requires_human_review", True)
        for attr in ("finding_ids", "evidence_ids", "related_designators", "related_nets", "via_ids", "power_domains", "source_modules"):
            object.__setattr__(self, attr, _sstrs(getattr(self, attr)))
        for attr in ("related_layers", "reference_layers"):
            object.__setattr__(self, attr, _sints(getattr(self, attr)))
        sec = tuple(t for t in _sstrs(self.secondary_relation_types) if t in RELATION_TYPES and t != self.relation_type)
        object.__setattr__(self, "secondary_relation_types", sec)

    def to_dict(self) -> dict[str, Any]:
        return {
            k: list(v) if isinstance(v, tuple) else (dict(v) if isinstance(v, dict) else v)
            for k, v in asdict(self).items()
        }


@dataclass
class CorrelationReport:
    evidence_relations: list[EvidenceRelation] = field(default_factory=list)
    closed_loops: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    silkscreen_priorities: list[dict[str, Any]] = field(default_factory=list)
    correlation_summary: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"evidence_relations": [r.to_dict() for r in self.evidence_relations],
                "closed_loops": {k: list(v) for k, v in self.closed_loops.items()},
                "silkscreen_priorities": list(self.silkscreen_priorities),
                "correlation_summary": dict(self.correlation_summary)}


def build_evidence_relation(**kwargs: Any) -> EvidenceRelation:
    rtype, kind = str(kwargs["relation_type"]), str(kwargs.get("kind") or "GENERIC")
    anchors = [
        *(kwargs.get("finding_ids") or ()), *(kwargs.get("evidence_ids") or ()),
        *(kwargs.get("related_designators") or ()), *(kwargs.get("related_nets") or ()),
        *(kwargs.get("via_ids") or ()), *(kwargs.get("power_domains") or ()),
        *(f"L{l}" for l in (kwargs.get("reference_layers") or ())),
    ]
    rid = str(kwargs.get("relation_id") or make_relation_id(rtype, kind, anchors))
    return EvidenceRelation(relation_id=rid, **{k: v for k, v in kwargs.items() if k != "relation_id"})


def _fallback_refs(findings: list[Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for f in findings:
        fid = str(fval(f, "finding_id", ""))
        loc, bs, ev = fval(f, "location") or {}, fval(f, "before_state") or {}, fval(f, "evidence") or {}
        ds = _sstrs([loc.get("designator"), bs.get("designator"), bs.get("ic"), bs.get("nearest_cap"),
                     bs.get("fix_designator"), ev.get("designator"), *(ev.get("related_caps") or ()), *(ev.get("related_designators") or ())])
        ns = _sstrs([loc.get("net_name"), loc.get("paired_net_name"), bs.get("net"), bs.get("net_name"),
                     ev.get("net_name"), ev.get("power_net"), ev.get("pos_net"), ev.get("neg_net")])
        bbox = list(loc["bbox_mil"]) if isinstance(loc.get("bbox_mil"), (list, tuple)) and len(loc["bbox_mil"]) == 4 else None
        if bbox is None and loc.get("x_mil") is not None and loc.get("y_mil") is not None:
            bbox = [float(loc["x_mil"]), float(loc["y_mil"]), float(loc["x_mil"]), float(loc["y_mil"])]
        out[fid] = {"designators": list(ds), "nets": list(ns), "bbox_mil": bbox}
    return out


def _general_finding_specs(
    findings: list[Any], refs_by_id: dict[str, dict[str, Any]], *,
    spatial_proximity_mil: float, role_table: Any, has_power_modules: bool,
) -> list[dict[str, Any]]:
    specs: list[dict[str, Any]] = []
    by_des, by_net, by_via, by_ref_l = {}, {}, {}, {}
    roles = role_map(role_table)
    for f in findings:
        r = refs_by_id.get(str(fval(f, "finding_id", ""))) or {}
        for d in r.get("designators") or (): by_des.setdefault(d, []).append(f)
        for n in r.get("nets") or ():
            if not is_ground_net(n): by_net.setdefault(n, []).append(f)
        _, rl, vs, _, _ = finding_anchors(f)
        for v in vs: by_via.setdefault(v, []).append(f)
        for lid in rl: by_ref_l.setdefault(lid, []).append(f)

    for net, grp in sorted(by_net.items()):  # A: SAME_NET
        mods = sorted({str(fval(f, "module", "")) for f in grp})
        if len(mods) < 2: continue
        fids = [str(fval(f, "finding_id", "")) for f in grp]
        vias, trks = sorted({v for f in grp for v in finding_anchors(f)[2]}), sorted({t for f in grp for t in finding_anchors(f)[3]})
        unj = net.startswith("__unresolved_net_") or any(fval(f, "alert_class") == "D" for f in grp)
        conf = "UNVERIFIED" if unj else ("CONFIRMED" if (vias or trks) else "HIGH")
        specs.append({
            "relation_type": "SAME_NET", "kind": "CROSS_MODULE_SAME_NET", "source_modules": tuple(mods),
            "finding_ids": tuple(fids), "evidence_ids": tuple([f"net:{net}", *(f"via:{v}" for v in vias), *(f"track:{t}" for t in trks)]),
            "related_nets": (net,), "via_ids": tuple(vias), "confidence_level": conf,
            "confidence_basis": f"跨模块共享网络 {net}", "verification_status": "INSUFFICIENT_DATA" if unj else "DETERMINISTIC_GEOMETRY",
            "requires_human_review": conf != "CONFIRMED", "detail": f"网络 {net} 涉及 {', '.join(mods)}（{len(fids)} 条）。",
        })

    for des, grp in sorted(by_des.items()):  # B: SAME_COMPONENT
        mods = sorted({str(fval(f, "module", "")) for f in grp})
        if len(mods) < 2: continue
        fids = [str(fval(f, "finding_id", "")) for f in grp]
        vias, cids = sorted({v for f in grp for v in finding_anchors(f)[2]}), sorted({c for f in grp for c in finding_anchors(f)[4]})
        all_d = all(fval(f, "alert_class") == "D" for f in grp)
        conf = "UNVERIFIED" if all_d else ("CONFIRMED" if (vias or cids or {"SCH", "BOM"} & set(mods)) else "HIGH")
        specs.append({
            "relation_type": "SAME_COMPONENT", "kind": "CROSS_MODULE_SAME_COMPONENT", "source_modules": tuple(mods),
            "finding_ids": tuple(fids), "evidence_ids": tuple([f"comp:{des}", *(f"via:{v}" for v in vias), *(f"ds:{c}" for c in cids)]),
            "related_designators": (des,), "via_ids": tuple(vias), "confidence_level": conf,
            "confidence_basis": f"跨模块共享位号 {des}", "verification_status": "CROSS_DOCUMENT" if {"SCH", "BOM", "DS"} & set(mods) else "DETERMINISTIC_GEOMETRY",
            "requires_human_review": conf != "CONFIRMED", "detail": f"器件 {des} 在 {', '.join(mods)} 共有 {len(fids)} 条互印证发现。",
        })

    seen_sp: set[tuple[str, str]] = set()
    for i, fa in enumerate(findings):  # C: SAME_SPATIAL_REGION (proximity only -> POTENTIAL)
        fida, ma = str(fval(fa, "finding_id", "")), str(fval(fa, "module", ""))
        ra = refs_by_id.get(fida) or {}
        if ma not in ("M3", "M5", "M6", "DS") or ra.get("bbox_mil") is None: continue
        da, na = set(ra.get("designators") or ()), set(ra.get("nets") or ())
        for fb in findings[i + 1:]:
            fidb, mb = str(fval(fb, "finding_id", "")), str(fval(fb, "module", ""))
            if ma == mb or mb not in ("M3", "M5", "M6", "DS") or (fida, fidb) in seen_sp or (fidb, fida) in seen_sp: continue
            rb = refs_by_id.get(fidb) or {}
            if (da & set(rb.get("designators") or ())) or (na & set(rb.get("nets") or ())): continue
            gap = bbox_gap_mil(ra.get("bbox_mil"), rb.get("bbox_mil"))
            if gap is not None and gap <= spatial_proximity_mil:
                seen_sp.add((fida, fidb))
                ds_u = sorted(da | set(rb.get("designators") or ()))
                specs.append({
                    "relation_type": "SAME_SPATIAL_REGION", "kind": "SPATIAL_PROXIMITY_ONLY",
                    "source_modules": tuple(sorted({ma, mb})), "finding_ids": (fida, fidb),
                    "evidence_ids": tuple(f"comp:{d}" for d in ds_u), "related_designators": tuple(ds_u),
                    "confidence_level": "POTENTIAL", "verification_status": "DETERMINISTIC_GEOMETRY",
                    "confidence_basis": f"仅 2D 空间包络邻近（gap={gap:.1f} mil <= {spatial_proximity_mil:.1f} mil），无同器件/同网络锚点",
                    "requires_human_review": True, "detail": f"{ma} 与 {mb} 存在空间邻近潜在权衡（间距 {gap:.1f} mil），需人工复核。",
                    "metadata": {"bbox_gap_mil": round(gap, 2)},
                })

    for vid, grp in sorted(by_via.items()):  # D: SAME_LAYER_CHANGE_EVENT
        mods = sorted({str(fval(f, "module", "")) for f in grp})
        if len(grp) < 2 and "M6" not in mods: continue
        fids = [str(fval(f, "finding_id", "")) for f in grp]
        unj = any(fval(f, "rule") == "STITCHING_UNJUDGEABLE" or fval(f, "alert_class") == "D" for f in grp)
        specs.append({
            "relation_type": "SAME_LAYER_CHANGE_EVENT", "kind": "VIA_LAYER_CHANGE_BINDING",
            "source_modules": tuple(mods), "finding_ids": tuple(fids), "evidence_ids": (f"via:{vid}",),
            "via_ids": (vid,), "confidence_level": "UNVERIFIED" if unj else ("CONFIRMED" if len(mods) >= 2 else "HIGH"),
            "confidence_basis": f"过孔 {vid} 换层拓扑绑定", "verification_status": "INSUFFICIENT_DATA" if unj else "DETERMINISTIC_TOPOLOGY",
            "requires_human_review": True, "detail": f"换层过孔 {vid} 关联 {', '.join(mods)}（{len(fids)} 条）。",
        })

    if not has_power_modules:  # E: SAME_POWER_DOMAIN fallback
        for net, grp in sorted(by_net.items()):
            if not is_power_net(net): continue
            pmods = sorted({str(fval(f, "module", "")) for f in grp if str(fval(f, "module", "")) in ("M3", "M5", "M6", "DS")})
            if len(pmods) < 2: continue
            fids = [str(fval(f, "finding_id", "")) for f in grp]
            ds = sorted({d for f in grp for d in (refs_by_id.get(str(fval(f, "finding_id", ""))) or {}).get("designators") or ()})
            specs.append({
                "relation_type": "SAME_POWER_DOMAIN", "kind": "POWER_NET_DOMAIN_LINK", "source_modules": tuple(pmods),
                "finding_ids": tuple(fids), "evidence_ids": tuple([f"net:{net}", *(f"comp:{d}" for d in ds)]),
                "related_designators": tuple(ds), "related_nets": (net,), "power_domains": (f"NET:{net}",),
                "confidence_level": "HIGH", "confidence_basis": f"电源网络 {net} 跨模块关联",
                "verification_status": "DETERMINISTIC_TOPOLOGY", "requires_human_review": True,
                "detail": f"电源域网络 {net} 在 {', '.join(pmods)} 关联 {len(fids)} 条发现。",
            })

    for lid, grp in sorted(by_ref_l.items()):  # F: SAME_REFERENCE_PLANE
        mods = sorted({str(fval(f, "module", "")) for f in grp})
        if len(mods) < 2 and roles.get(lid) != "UNKNOWN": continue
        fids = [str(fval(f, "finding_id", "")) for f in grp]
        unk = roles.get(lid) == "UNKNOWN" or any(fval(f, "rule") in ("LAYER_ROLE_UNKNOWN", "STITCHING_UNJUDGEABLE") for f in grp)
        specs.append({
            "relation_type": "SAME_REFERENCE_PLANE", "kind": "SHARED_REFERENCE_PLANE",
            "source_modules": tuple(mods), "finding_ids": tuple(fids), "evidence_ids": (f"layer:{lid}",),
            "reference_layers": (lid,), "confidence_level": "UNVERIFIED" if unk else ("CONFIRMED" if len(mods) >= 2 else "HIGH"),
            "confidence_basis": f"参考平面 L{lid}（角色={roles.get(lid, 'UNKNOWN')}）",
            "verification_status": "INSUFFICIENT_DATA" if unk else "DETERMINISTIC_GEOMETRY",
            "requires_human_review": unk or len(mods) >= 2, "detail": f"参考平面 L{lid} 关联 {', '.join(mods)}（{len(fids)} 条）。",
        })

    if not has_power_modules:  # G: DATASHEET_CONSTRAINT_BINDING fallback
        for f in findings:
            if not (fval(f, "module") == "DS" or str(fval(f, "rule", "")).startswith("DS_")): continue
            fid = str(fval(f, "finding_id", ""))
            r = refs_by_id.get(fid) or {}
            ds_s, ns_s = set(r.get("designators") or ()), set(r.get("nets") or ())
            peers = [g for g in findings if str(fval(g, "finding_id", "")) != fid and (
                (ds_s & set((refs_by_id.get(str(fval(g, "finding_id", ""))) or {}).get("designators") or ()))
                or (ns_s & set((refs_by_id.get(str(fval(g, "finding_id", ""))) or {}).get("nets") or ()))
            )]
            if not peers: continue
            cids, unj = sorted(finding_anchors(f)[4]), str(fval(f, "rule", "")) in _UNJUDGEABLE_DS
            specs.append({
                "relation_type": "DATASHEET_CONSTRAINT_BINDING", "kind": "DATASHEET_FINDING_BINDING",
                "source_modules": tuple(sorted({str(fval(x, "module", "")) for x in (f, *peers)})),
                "finding_ids": tuple(str(fval(x, "finding_id", "")) for x in (f, *peers)),
                "evidence_ids": tuple([*(f"ds:{c}" for c in cids), *(f"comp:{d}" for d in sorted(ds_s))]),
                "related_designators": tuple(sorted(ds_s)), "related_nets": tuple(sorted(ns_s)),
                "confidence_level": "UNVERIFIED" if unj else "CONFIRMED",
                "confidence_basis": f"数据手册约束 {', '.join(cids) or fval(f, 'rule')} 绑定实体",
                "verification_status": "INSUFFICIENT_DATA" if unj else "CROSS_DOCUMENT",
                "requires_human_review": True, "detail": f"数据手册约束 {fval(f, 'rule')} 与 {', '.join(sorted(ds_s | ns_s))} 绑定。",
            })
    return specs


def correlate_engineering_evidence(
    findings: list[Any], *, pcb: Any = None, refs_by_finding: dict[str, dict[str, Any]] | None = None,
    spatial_proximity_mil: float = 250.0, role_table: Any = None, topology: Any = None,
    stitching_report: Any = None, diff_audit: Any = None, decouple_audit: Any = None,
    ground_audit: Any = None, schematic: Any = None, constraint_sheets: Any = None,
) -> CorrelationReport:
    """Run all 7 relation rules + 3 closed-loop builders deterministically."""
    _ = constraint_sheets
    refs = refs_by_finding if refs_by_finding is not None else _fallback_refs(findings)
    s1, loop_diff = rule_diff_pair_cross_layer_return(
        findings, refs, role_table=role_table, topology=topology,
        stitching_report=stitching_report, diff_audit=diff_audit, ground_audit=ground_audit,
    )
    s2, loop_pwr = rule_power_domain_and_datasheet_closure(
        findings, refs, decouple_audit=decouple_audit, ground_audit=ground_audit,
    )
    s3, silk_prio, loop_silk = rule_silkscreen_semantic_priority(
        findings, pcb=pcb, schematic=schematic, ground_audit=ground_audit,
    )
    has_pms = bool(fval(ground_audit, "power_modules")) if ground_audit is not None else False
    s_gen = _general_finding_specs(
        findings, refs, spatial_proximity_mil=spatial_proximity_mil, role_table=role_table,
        has_power_modules=has_pms,
    )
    by_rid: dict[str, EvidenceRelation] = {}
    for spec in [*s1, *s2, *s3, *s_gen]:
        rel = build_evidence_relation(**spec)
        by_rid.setdefault(rel.relation_id, rel)
    rels = sorted(by_rid.values(), key=lambda r: (r.relation_type, r.kind, r.relation_id))
    by_type = {rt: sum(1 for r in rels if r.relation_type == rt) for rt in RELATION_TYPES}
    by_conf = {lv: sum(1 for r in rels if r.confidence_level == lv) for lv in CORRELATION_CONFIDENCE_LEVELS}
    closed_loops = {"diff_return": loop_diff, "power_decoupling_ds": loop_pwr, "silkscreen_priority": loop_silk}
    summary = {"total_relations": len(rels), "by_relation_type": by_type, "by_confidence_level": by_conf,
               "closed_loop_counts": {k: len(v) for k, v in closed_loops.items()}}
    return CorrelationReport(evidence_relations=rels, closed_loops=closed_loops, silkscreen_priorities=silk_prio, correlation_summary=summary)


def gate_llm_cross_module_relations(
    proposals: Any, *, known_finding_ids: Iterable[str] = (), known_designators: Iterable[str] = (),
    known_nets: Iterable[str] = (), known_via_ids: Iterable[str] = (), known_evidence_ids: Iterable[str] = (),
    deterministic_relations: Iterable[EvidenceRelation] = (),
) -> dict[str, Any]:
    """Deterministic grounding gate for LLM-proposed cross-module relations."""
    det_list = list(deterministic_relations)
    if isinstance(proposals, str):
        try:
            proposals = json.loads(proposals)
        except Exception:
            proposals = []
    if isinstance(proposals, dict):
        proposals = proposals.get("cross_module_relations") or proposals.get("relations") or []
    raw_items = list(proposals) if isinstance(proposals, (list, tuple)) else []
    valid_fids = {str(x).strip() for x in known_finding_ids if str(x or "").strip()}
    valid_des = {str(x).strip().upper() for x in known_designators if str(x or "").strip()}
    valid_nets = {str(x).strip() for x in known_nets if str(x or "").strip()}
    valid_vias = {str(x).strip() for x in known_via_ids if str(x or "").strip()}
    valid_ev = {str(x).strip() for x in known_evidence_ids if str(x or "").strip()}
    for r in det_list:
        valid_fids.update(r.finding_ids); valid_des.update(d.upper() for d in r.related_designators)
        valid_nets.update(r.related_nets); valid_vias.update(r.via_ids); valid_ev.update(r.evidence_ids)
    for d in valid_des:
        valid_ev.update((f"comp:{d}", f"comp:{d.upper()}", f"comp:{d.lower()}"))
    valid_ev.update(f"via:{v}" for v in valid_vias)
    valid_ev.update(f"net:{n}" for n in valid_nets)

    accepted, rejected, downgraded = [], [], 0
    for item in raw_items:
        if not isinstance(item, dict):
            rejected.append({"proposal": item, "reason": "INVALID_FORMAT", "missing_entities": []}); continue
        rtype = str(item.get("relation_type") or "SAME_SPATIAL_REGION").strip().upper()
        if rtype not in RELATION_TYPES:
            rejected.append({"proposal": item, "reason": "INVALID_RELATION_TYPE", "missing_entities": [rtype]}); continue
        fids, des, nets = _sstrs(item.get("finding_ids") or ()), _sstrs(item.get("related_designators") or ()), _sstrs(item.get("related_nets") or ())
        vias, evs = _sstrs(item.get("via_ids") or ()), _sstrs(item.get("evidence_ids") or ())
        if not (fids or des or nets or vias or evs):
            rejected.append({"proposal": item, "reason": "UNGROUNDED_EMPTY_PROPOSAL", "missing_entities": []}); continue
        missing = [
            *(f"finding:{x}" for x in fids if x not in valid_fids), *(f"comp:{x}" for x in des if x.upper() not in valid_des),
            *(f"net:{x}" for x in nets if x not in valid_nets), *(f"via:{x}" for x in vias if x not in valid_vias),
            *(f"evidence:{x}" for x in evs if x not in valid_ev),
        ]
        if missing:
            rejected.append({"proposal": item, "reason": "UNGROUNDED_ENTITY", "missing_entities": missing}); continue
        raw_conf = str(item.get("confidence_level") or "POTENTIAL").strip().upper()
        conf = "POTENTIAL" if (evs and raw_conf in ("CONFIRMED", "HIGH", "POTENTIAL")) else "UNVERIFIED"
        if raw_conf in ("CONFIRMED", "HIGH") or conf != raw_conf:
            downgraded += 1
        accepted.append(build_evidence_relation(
            relation_type=rtype, kind=str(item.get("kind") or "LLM_PROPOSED_RELATION"),
            source_modules=tuple(item.get("source_modules") or ("LLM",)),
            finding_ids=fids, evidence_ids=evs, related_designators=des, related_nets=nets, via_ids=vias,
            confidence_level=conf, confidence_basis="LLM 提议经确定性实体门禁核验（上限强制为 POTENTIAL/UNVERIFIED）",
            verification_status="LLM_PROPOSED_POTENTIAL",
            limitations=("由 LLM 提议的候选关联，未经过确定性规则印证前仅作人工参考",),
            requires_human_review=True, detail=str(item.get("detail") or ""),
        ))
    return {"accepted_relations": [r.to_dict() for r in accepted], "rejected_proposals": rejected,
            "deterministic_relations_preserved": len(det_list), "downgraded_count": downgraded, "rejected_count": len(rejected)}
