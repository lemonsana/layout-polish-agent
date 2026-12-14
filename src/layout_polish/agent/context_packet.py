"""Task-scoped engineering context packet builder, budgeter, chunker, and merger.

Layer 3 orchestration helper: pure Python stdlib, reusing ``context_budget``
and ``evidence_correlation.gate_llm_cross_module_relations`` without any
top-level dependency on ``services``, ``selective``, or ``server``.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from types import SimpleNamespace
from typing import Any, Iterable

from layout_polish.agent.context_budget import (
    budget_list,
    budget_nets,
    score_component_text,
    select_priority_pins,
    verify_advice_grounding,
)
from layout_polish.checkers.evidence_correlation import gate_llm_cross_module_relations

_FOCUS_MODULES: dict[str, set[str]] = {
    "M1": {"M1", "SCH"}, "SILKSCREEN": {"M1", "SCH"}, "SILKSCREEN_PRIORITY": {"M1", "SCH"},
    "M2": {"M2"}, "CHAMFER": {"M2"},
    "M3": {"M3", "DS"}, "DECOUPLING": {"M3", "M5", "DS"},
    "POWER": {"M3", "M5", "M6", "DS"}, "POWER_DECOUPLING": {"M3", "M5", "M6", "DS"},
    "M4": {"M4", "M5", "M6"}, "DIFF": {"M4", "M5", "M6"}, "M4_DIFF_RETURN": {"M4", "M5", "M6"},
    "M5": {"M5", "M3", "M6", "DS"}, "M6": {"M6", "M4", "M5"},
    "SCH": {"SCH"}, "BOM": {"BOM"}, "DS": {"DS", "M3", "M5"},
}


def _attr(obj: Any, name: str, default: Any = None) -> Any:
    return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)


def _sints(items: Iterable[Any]) -> tuple[int, ...]:
    return tuple(sorted({int(x) for x in items if isinstance(x, int) and not isinstance(x, bool)}))


def _finding_dict(item: Any) -> dict[str, Any]:
    d = dict(item) if isinstance(item, dict) else (item.to_dict() if hasattr(item, "to_dict") else {})
    loc, bs, ev = dict(d.get("location") or {}), dict(d.get("before_state") or {}), dict(d.get("evidence") or {})
    return {
        "finding_id": str(d.get("finding_id") or ""), "module": str(d.get("module") or ""),
        "rule": str(d.get("rule") or ""), "severity": str(d.get("severity") or "WARN"),
        "alert_class": str(d.get("alert_class") or ""), "fixable": bool(d.get("fixable", False)),
        "target_ids": [str(x) for x in (d.get("target_ids") or ()) if x],
        "title": str(d.get("title") or ""), "detail": str(d.get("detail") or "")[:140],
        "location": {k: loc[k] for k in ("designator", "net_name", "paired_net_name", "layer_id") if k in loc},
        "designator": str(loc.get("designator") or bs.get("designator") or bs.get("ic") or ""),
        "net": str(loc.get("net_name") or bs.get("net") or ev.get("power_net") or ev.get("net_name") or ""),
        "via_id": str(ev.get("nearest_gnd_via_id") or ""), "constraint_id": str(ev.get("constraint_id") or ""),
    }


def _relation_dict(item: Any) -> dict[str, Any]:
    d = dict(item) if isinstance(item, dict) else (item.to_dict() if hasattr(item, "to_dict") else {})
    out = {k: list(d.get(k) or ()) for k in ("source_modules", "finding_ids", "evidence_ids", "related_designators", "related_nets", "power_domains", "via_ids")}
    if not out["source_modules"] and d.get("modules"):
        out["source_modules"] = list(d.get("modules") or ())
    for k in ("related_layers", "reference_layers"):
        out[k] = [int(x) for x in (d.get(k) or ()) if isinstance(x, int)]
    return {
        **out, "relation_id": str(d.get("relation_id") or ""), "relation_type": str(d.get("relation_type") or ""),
        "kind": str(d.get("kind") or ""), "confidence_level": str(d.get("confidence_level") or d.get("confidence") or "POTENTIAL"),
        "fix_permission_impact": str(d.get("fix_permission_impact") or "READ_ONLY_NO_UPGRADE"),
        "detail": str(d.get("detail") or "")[:140],
    }


def _finding_evidence_ids(fd: dict[str, Any]) -> set[str]:
    out = set()
    for prefix, val in (("comp", fd.get("designator")), ("net", fd.get("net")), ("via", fd.get("via_id")), ("ds", fd.get("constraint_id"))):
        if val:
            out.add(f"{prefix}:{val}")
    lid = (fd.get("location") or {}).get("layer_id")
    if isinstance(lid, int):
        out.add(f"layer:{lid}")
    if fd.get("module") == "M2":
        out.update(f"track:{tid}" for tid in fd.get("target_ids") or ())
    return out


def _extract_ds_constraints(
    findings: list[dict[str, Any]], relations: list[dict[str, Any]], raw_bsum: dict[str, Any],
    constraint_sheets: Any, anchor_des: set[str], comp_models: dict[str, str],
) -> list[dict[str, Any]]:
    rows, seen = [], set()
    def _add(cid: str, des: str, **extra: Any) -> None:
        if cid and (cid, des) not in seen:
            seen.add((cid, des))
            rows.append({"constraint_id": cid, "designator": des, **extra})
    for pm in ((raw_bsum.get("M5_ground_system") or {}).get("power_modules") or ()):
        if isinstance(pm, dict):
            pdes = str(pm.get("designator") or "")
            for m in pm.get("datasheet_measurements") or ():
                if isinstance(m, dict) and (not anchor_des or str(m.get("designator") or pdes) in anchor_des):
                    _add(str(m.get("constraint_id") or m.get("kind") or ""), str(m.get("designator") or pdes), verdict=m.get("verdict", ""))
    for fd in findings:
        if fd["module"] == "DS" or fd["rule"].startswith("DS_"):
            _add(fd.get("constraint_id") or fd["rule"], fd.get("designator") or "", verdict=fd["rule"], detail=fd["detail"])
    for rel in relations:
        if rel["relation_type"] == "DATASHEET_CONSTRAINT_BINDING":
            des = rel["related_designators"][0] if rel["related_designators"] else ""
            for ev in rel["evidence_ids"]:
                if ev.startswith("ds:"):
                    _add(ev[3:], des, verdict=rel["confidence_level"])
    if constraint_sheets is not None and hasattr(constraint_sheets, "lookup"):
        for des in sorted(anchor_des):
            sheet = constraint_sheets.lookup(comp_models.get(des, "")) if comp_models.get(des) else None
            for c in (getattr(sheet, "constraints", ())[:6] if sheet is not None else ()):
                _add(str(getattr(c, "constraint_id", "") or getattr(c, "id", "")), des, mpn=getattr(sheet, "mpn", ""), constraint_type=getattr(c, "constraint_type", ""))
    return rows


@dataclass
class EngineeringContextPacket:
    """Budgeted, traceable engineering slice ready for model-agnostic reasoning."""

    packet_id: str
    task_focus: str
    board_summary: dict[str, Any]
    anchor_designators: tuple[str, ...]
    anchor_nets: tuple[str, ...]
    related_layers: tuple[int, ...]
    components: list[dict[str, Any]]
    nets: list[str]
    findings: list[dict[str, Any]]
    evidence_relations: list[dict[str, Any]]
    datasheet_constraints: list[dict[str, Any]]
    traceability: dict[str, list[str]] = field(default_factory=dict)
    truncated_counts: dict[str, int] = field(default_factory=dict)
    batch_index: int = 0
    batch_total: int = 1
    char_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {k: list(v) if isinstance(v, tuple) else v for k, v in asdict(self).items()}

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, separators=(",", ":"))


def _prepare_scoped_inputs(
    pcb: Any, board_summary: dict[str, Any] | None, finding_collection: Any, cross_module: Any,
    schematic: Any, constraint_sheets: Any, task_focus: str,
    target_finding_ids: Iterable[str], target_designators: Iterable[str], target_nets: Iterable[str],
) -> dict[str, Any]:
    raw_bsum = dict(board_summary or {})
    stats = dict(raw_bsum.get("stats") or {}) or ({
        "components": len(_attr(pcb, "components", {}) or {}), "tracks": len(_attr(pcb, "tracks", ()) or ()),
        "vias": len(_attr(pcb, "vias", ()) or ()), "pours": len(_attr(pcb, "pours", ()) or ()),
        "nets": len(_attr(pcb, "nets", ()) or ()),
    } if pcb is not None else {})
    bsum = {
        "pcb_title": raw_bsum.get("pcb_title") or (_attr(pcb, "title", "") if pcb is not None else ""),
        "active_copper_layers": list(raw_bsum.get("active_copper_layers") or (_attr(pcb, "active_copper_layers", ()) if pcb is not None else ()) or ()),
        "stats": stats, **({"fingerprint": raw_bsum["fingerprint"]} if raw_bsum.get("fingerprint") else {}),
    }
    raw_f = _attr(finding_collection, "findings", None)
    if raw_f is None:
        raw_f = finding_collection if isinstance(finding_collection, (list, tuple)) else []
    findings = [_finding_dict(f) for f in raw_f]
    raw_rels = _attr(cross_module, "evidence_relations", None)
    if raw_rels is None and isinstance(cross_module, dict):
        raw_rels = cross_module.get("evidence_relations") or cross_module.get("relations") or []
    relations = [_relation_dict(r) for r in (raw_rels or ())]

    comp_models, comp_values, pin_rows = {}, {}, {}
    if schematic is not None:
        for des, sc in (_attr(schematic, "components", {}) or {}).items():
            comp_models[des] = str(_attr(sc, "display_model", "") or _attr(sc, "part_number", "") or "")
            comp_values[des] = str(_attr(sc, "value", "") or "")
            pin_rows[des] = [{"pin": str(_attr(p, "pin_number", k)), "name": str(_attr(p, "pin_name", "")), "net": str(_attr(p, "net_name", ""))} for k, p in (_attr(sc, "pins", {}) or {}).items()]
    if pcb is not None:
        for comp in (_attr(pcb, "components", {}) or {}).values():
            des = str(_attr(comp, "designator", "") or "")
            if not des:
                continue
            attrs = _attr(comp, "attrs", {}) or {}
            comp_models.setdefault(des, str(attrs.get("Manufacturer Part") or attrs.get("Name") or ""))
            pin_rows.setdefault(des, [{"pin": str(_attr(p, "pad_num", "")), "name": str(_attr(p, "pad_num", "")), "net": str(_attr(p, "net_name", ""))} for p in (_attr(comp, "pads", ()) or ())])

    def _sset(val: Iterable[str] | str | None) -> set[str]:
        items = val.split(",") if isinstance(val, str) else (val or ())
        return {str(x).strip() for x in items if str(x or "").strip()}
    f_set, d_set, n_set = _sset(target_finding_ids), _sset(target_designators), _sset(target_nets)
    focus_mods = _FOCUS_MODULES.get((task_focus or "ALL").strip().upper())
    if f_set or d_set or n_set:
        sel_f = [f for f in findings if f["finding_id"] in f_set or f["designator"] in d_set or f["net"] in n_set or (set(f["target_ids"]) & (d_set | n_set))]
        sel_fids = {f["finding_id"] for f in sel_f} | f_set
        sel_r = [r for r in relations if (set(r["finding_ids"]) & sel_fids) or (set(r["related_designators"]) & d_set) or (set(r["related_nets"]) & n_set)]
    elif focus_mods is not None:
        sel_f = [f for f in findings if f["module"] in focus_mods]
        sel_fids = {f["finding_id"] for f in sel_f}
        sel_r = [r for r in relations if (set(r["source_modules"]) & focus_mods) or (set(r["finding_ids"]) & sel_fids)]
    else:
        sel_f, sel_r = findings, relations
    anchor_d = set(d_set) | {f["designator"] for f in sel_f if f["designator"]} | {d for r in sel_r for d in r["related_designators"]}
    cons = _extract_ds_constraints(sel_f, sel_r, raw_bsum, constraint_sheets, anchor_d, comp_models)
    return {"bsum": bsum, "findings": sel_f, "relations": sel_r, "constraints": cons, "comp_models": comp_models, "comp_values": comp_values, "pin_rows": pin_rows, "d_set": d_set, "n_set": n_set}


def _assemble_packet(
    pcb: Any, prepared: dict[str, Any], findings: list[dict[str, Any]], relations: list[dict[str, Any]],
    constraints: list[dict[str, Any]], task_focus: str, *, max_components: int, max_nets: int,
    max_pins: int, max_constraints: int, batch_index: int = 0, batch_total: int = 1,
) -> EngineeringContextPacket:
    pin_rows, comp_models, comp_values = prepared["pin_rows"], prepared["comp_models"], prepared["comp_values"]
    anchor_des, anchor_nets = set(prepared["d_set"]), set(prepared["n_set"])
    layers = set(_sints(_attr(pcb, "active_copper_layers", ()) or () if pcb else ()))
    fids, rids, evs = [], [], set()
    for fd in findings:
        fids.append(fd["finding_id"])
        if fd["designator"]: anchor_des.add(fd["designator"])
        if fd["net"]: anchor_nets.add(fd["net"])
        anchor_des.update(t for t in fd["target_ids"] if t in pin_rows)
        loc = fd.get("location") or {}
        if isinstance(loc.get("layer_id"), int): layers.add(loc["layer_id"])
        if loc.get("paired_net_name"): anchor_nets.add(str(loc["paired_net_name"]))
        evs.update(_finding_evidence_ids(fd))
    for rel in relations:
        rids.append(rel["relation_id"])
        anchor_des.update(rel["related_designators"]); anchor_nets.update(rel["related_nets"])
        layers.update(rel["related_layers"]); layers.update(rel["reference_layers"])
        evs.update(rel["evidence_ids"]); evs.update(f"via:{v}" for v in rel["via_ids"])

    comp_by_des = {str(_attr(c, "designator", "")): c for c in ((_attr(pcb, "components", {}) or {}).values() if pcb is not None else ()) if _attr(c, "designator", "")}
    all_des = sorted(set(comp_by_des) | set(pin_rows))
    def _cscore(des: str) -> int:
        return score_component_text(comp_models.get(des, ""), comp_values.get(des, "")) + (10 if des in anchor_des else 0) + (4 if any(r.get("net") in anchor_nets for r in pin_rows.get(des, ())) else 0)

    kept_des, comps_drop = ([], len(all_des)) if max_components <= 0 else budget_list(all_des, max_items=max_components, score_fn=_cscore)
    comp_entries, pins_drop = [], 0
    for des in kept_des:
        kp, dp = select_priority_pins(pin_rows.get(des, []), max_pins=max_pins, priority_nets=anchor_nets)
        pins_drop += dp
        c_obj = comp_by_des.get(des)
        comp_entries.append({"designator": des, "layer_id": _attr(c_obj, "layer_id", 1) if c_obj else 1, "model": comp_models.get(des, ""), "value": comp_values.get(des, ""), "pins": kp})

    all_nets_union = set(_attr(pcb, "nets", ()) or () if pcb else ()) | anchor_nets
    kept_nets, nets_drop = ([], len(all_nets_union)) if max_nets <= 0 else budget_nets(all_nets_union, priority_nets=anchor_nets, max_nets=max_nets)
    kept_cons, cons_drop = budget_list(constraints, max_items=max(0, max_constraints))
    trace = {"finding_ids": sorted({x for x in fids if x}), "relation_ids": sorted({x for x in rids if x}), "evidence_ids": sorted({x for x in evs if x}), "anchor_designators": sorted(anchor_des), "anchor_nets": sorted(anchor_nets)}
    pid = f"PKT:{hashlib.sha256(f'{task_focus}|{batch_index}|{trace}'.encode('utf-8')).hexdigest()[:10]}"
    pkt = EngineeringContextPacket(
        packet_id=pid, task_focus=task_focus, board_summary=prepared["bsum"],
        anchor_designators=tuple(sorted(anchor_des)), anchor_nets=tuple(sorted(anchor_nets)), related_layers=tuple(sorted(layers)),
        components=comp_entries, nets=kept_nets, findings=findings, evidence_relations=relations, datasheet_constraints=kept_cons,
        traceability=trace, truncated_counts={"components_dropped": comps_drop, "nets_dropped": nets_drop, "pins_dropped": pins_drop, "findings_dropped": 0, "relations_dropped": 0, "constraints_dropped": cons_drop},
        batch_index=batch_index, batch_total=batch_total,
    )
    for _ in (1, 2, 3):
        pkt.char_count = len(pkt.to_json())
    return pkt


def build_engineering_context_packet(
    pcb: Any, *, board_summary: dict[str, Any] | None = None, finding_collection: Any = None,
    cross_module: Any = None, schematic: Any = None, constraint_sheets: Any = None,
    task_focus: str = "ALL", target_finding_ids: Iterable[str] = (), target_designators: Iterable[str] = (),
    target_nets: Iterable[str] = (), max_chars: int = 12000, max_components: int = 24,
    max_nets: int = 120, max_pins_per_component: int = 24, max_findings: int = 40,
    max_relations: int = 24, max_constraints: int = 24,
) -> EngineeringContextPacket:
    """Assemble one budgeted, traceable ``EngineeringContextPacket``."""
    prep = _prepare_scoped_inputs(pcb, board_summary, finding_collection, cross_module, schematic, constraint_sheets, task_focus, target_finding_ids, target_designators, target_nets)
    kept_f, f_drop = budget_list(prep["findings"], max_items=max_findings, score_fn=lambda x: 3 if x["severity"] == "ERROR" else 1)
    kept_r, r_drop = budget_list(prep["relations"], max_items=max_relations, score_fn=lambda x: 3 if x["confidence_level"] == "CONFIRMED" else 1)
    cc, nc, pc = max_components, max_nets, max_pins_per_component
    for _ in range(4):
        pkt = _assemble_packet(pcb, prep, kept_f, kept_r, prep["constraints"], task_focus, max_components=cc, max_nets=nc, max_pins=pc, max_constraints=max_constraints)
        pkt.truncated_counts["findings_dropped"], pkt.truncated_counts["relations_dropped"] = f_drop, r_drop
        if pkt.char_count <= max_chars or (cc <= 4 and nc <= 16):
            break
        cc, nc, pc = max(4, cc // 2), max(16, nc // 2), max(6, pc // 2)
    return pkt


def chunk_context_packets(
    pcb: Any, *, board_summary: dict[str, Any] | None = None, finding_collection: Any = None,
    cross_module: Any = None, schematic: Any = None, constraint_sheets: Any = None,
    task_focus: str = "ALL", target_finding_ids: Iterable[str] = (), target_designators: Iterable[str] = (),
    target_nets: Iterable[str] = (), max_chars: int = 12000, max_components_per_batch: int = 10,
    max_nets_per_batch: int = 32, max_pins_per_component: int = 12,
) -> list[EngineeringContextPacket]:
    """Split scoped findings & relations into <= ``max_chars`` batches without stripping traceability."""
    prep = _prepare_scoped_inputs(pcb, board_summary, finding_collection, cross_module, schematic, constraint_sheets, task_focus, target_finding_ids, target_designators, target_nets)
    sel_f, sel_r, all_cons = prep["findings"], prep["relations"], prep["constraints"]
    rel_by_fid: dict[str, list[dict[str, Any]]] = {}
    for rel in sel_r:
        for fid in rel["finding_ids"]:
            rel_by_fid.setdefault(fid, []).append(rel)

    def _fit(f_batch: list[dict[str, Any]], r_batch: list[dict[str, Any]], idx: int, total: int) -> EngineeringContextPacket:
        b_des = set(prep["d_set"]) | {f["designator"] for f in f_batch if f["designator"]} | {d for r in r_batch for d in r["related_designators"]}
        b_cons = [c for c in all_cons if not b_des or not c.get("designator") or c["designator"] in b_des]
        tiers = ((max_components_per_batch, max_nets_per_batch, max_pins_per_component, 120, 8), (4, 16, 8, 80, 6), (2, 8, 4, 48, 4), (1, 4, 2, 24, 2), (0, 0, 0, 24, 0))
        for c_cap, n_cap, p_cap, d_lim, k_cap in tiers:
            pkt = _assemble_packet(
                pcb, prep, [{**f, "detail": f["detail"][:d_lim]} for f in f_batch],
                [{**r, "detail": r["detail"][:d_lim]} for r in r_batch], b_cons, task_focus,
                max_components=c_cap, max_nets=n_cap, max_pins=p_cap, max_constraints=k_cap, batch_index=idx, batch_total=total,
            )
            if pkt.char_count <= max_chars:
                return pkt
        return pkt

    if not sel_f and not sel_r:
        return [_fit([], [], 0, 1)]
    ordered_f = sorted(sel_f, key=lambda x: (x["module"], x["designator"], x["net"], x["finding_id"]))
    batches, cur_f, cur_r, cur_r_ids, covered_r = [], [], [], set(), set()
    for f in ordered_f:
        if (cur_f or cur_r) and _fit([*cur_f, f], cur_r, max(100, len(batches)), max(100, len(batches) + 1)).char_count > max_chars:
            batches.append((cur_f, cur_r)); covered_r.update(r["relation_id"] for r in cur_r)
            cur_f, cur_r, cur_r_ids = [f], [], set()
        else:
            cur_f.append(f)
        for r in rel_by_fid.get(f["finding_id"], ()):
            if r["relation_id"] in covered_r or r["relation_id"] in cur_r_ids:
                continue
            if (cur_f or cur_r) and _fit(cur_f, [*cur_r, r], max(100, len(batches)), max(100, len(batches) + 1)).char_count > max_chars:
                batches.append((cur_f, cur_r)); covered_r.update(r["relation_id"] for r in cur_r)
                cur_f, cur_r, cur_r_ids = [], [r], {r["relation_id"]}
            else:
                cur_r.append(r); cur_r_ids.add(r["relation_id"])
    if cur_f or cur_r:
        batches.append((cur_f, cur_r)); covered_r.update(r["relation_id"] for r in cur_r)
    for r in (r for r in sel_r if r["relation_id"] not in covered_r):
        if batches and _fit(batches[-1][0], [*batches[-1][1], r], max(100, len(batches) - 1), max(100, len(batches))).char_count <= max_chars:
            batches[-1][1].append(r)
        else:
            batches.append(([], [r]))
    return [_fit(fb, rb, idx, len(batches)) for idx, (fb, rb) in enumerate(batches)]


def merge_batch_summaries(
    batch_outputs: Iterable[Any], packets: Iterable[EngineeringContextPacket | dict[str, Any]], *,
    pcb: Any = None, deterministic_relations: Iterable[Any] = (),
) -> dict[str, Any]:
    """Merge multi-batch LLM/rule summaries with grounding & cross-module relation gates."""
    pkt_dicts = [p.to_dict() if hasattr(p, "to_dict") else dict(p) for p in packets]
    all_fids, all_rids, all_eids, all_des, all_nets, all_vias = set(), set(), set(), set(), set(), set()
    comp_drop, net_drop, pin_drop = 0, 0, 0
    for p in pkt_dicts:
        tr = p.get("traceability") or {}
        for s, k in ((all_fids, "finding_ids"), (all_rids, "relation_ids"), (all_eids, "evidence_ids"), (all_des, "anchor_designators"), (all_nets, "anchor_nets")):
            s.update(str(x) for x in tr.get(k) or () if x)
        all_des.update(str(c["designator"]) for c in p.get("components") or () if isinstance(c, dict) and c.get("designator"))
        all_nets.update(str(n) for n in p.get("nets") or () if n)
        all_vias.update(str(v) for rel in p.get("evidence_relations") or () if isinstance(rel, dict) for v in rel.get("via_ids") or () if v)
        tc = p.get("truncated_counts") or {}
        comp_drop, net_drop = max(comp_drop, int(tc.get("components_dropped") or 0)), max(net_drop, int(tc.get("nets_dropped") or 0))
        pin_drop += int(tc.get("pins_dropped") or 0)
    if pcb is not None:
        all_des.update(str(_attr(c, "designator", "")) for c in (_attr(pcb, "components", {}) or {}).values() if _attr(c, "designator", ""))
        all_nets.update(str(n) for n in (_attr(pcb, "nets", ()) or ()) if n)
        all_vias.update(str(_attr(v, "via_id", "")) for v in (_attr(pcb, "vias", ()) or ()) if _attr(v, "via_id", ""))

    accepted_texts, rejected_summaries, proposed_rels = [], [], []
    det_steps = [f"{fd.get('finding_id')} {fd.get('designator')} {fd.get('net')} {fd.get('detail')}" for p in pkt_dicts for fd in (p.get("findings") or ())]
    for idx, item in enumerate(batch_outputs):
        if isinstance(item, str):
            text, rels = item.strip(), []
        elif isinstance(item, dict):
            parts = [str(item.get(k) or "").strip() for k in ("summary", "advice", "text") if item.get(k)]
            parts.extend(str(s).strip() for s in (item.get("steps") or ()) if str(s or "").strip())
            text, rels = "\n".join(parts).strip(), list(item.get("cross_module_relations") or item.get("relations") or ())
        else:
            continue
        proposed_rels.extend(r for r in rels if isinstance(r, dict))
        if not text:
            continue
        grounded, invented = verify_advice_grounding(text, context=pkt_dicts, deterministic_steps=det_steps, extra_allowed_designators=all_des)
        if not grounded:
            rejected_summaries.append({"batch_index": idx, "reason": "UNGROUNDED_DESIGNATOR", "invented_designators": invented, "excerpt": text[:200]})
        else:
            accepted_texts.append(text)

    norm_rels = [{**r, **({"confidence_level": r["confidence"]} if "confidence_level" not in r and "confidence" in r else {})} for r in proposed_rels]
    det_objs = [
        SimpleNamespace(**{k: tuple(r.get(k) or ()) for k in ("finding_ids", "related_designators", "related_nets", "via_ids", "evidence_ids")})
        if isinstance(r, dict) else r for r in deterministic_relations
    ]
    gate_res = gate_llm_cross_module_relations(norm_rels, known_finding_ids=all_fids, known_designators=all_des, known_nets=all_nets, known_via_ids=all_vias, known_evidence_ids=all_eids, deterministic_relations=det_objs)
    return {
        "ok": True, "batch_count": len(pkt_dicts), "accepted_batch_count": len(accepted_texts),
        "rejected_count": len(rejected_summaries), "rejected_summaries": rejected_summaries,
        "accepted_advice": accepted_texts, "merged_summary": "\n".join(accepted_texts),
        "accepted_llm_relations": gate_res["accepted_relations"], "rejected_relation_proposals": gate_res["rejected_proposals"],
        "downgraded_relation_count": gate_res["downgraded_count"],
        "traceability": {"finding_ids": sorted(all_fids), "relation_ids": sorted(all_rids), "evidence_ids": sorted(all_eids), "anchor_designators": sorted(all_des), "anchor_nets": sorted(all_nets)},
        "truncated_totals": {"max_components_dropped_per_batch": comp_drop, "max_nets_dropped_per_batch": net_drop, "pins_dropped_sum": pin_drop},
        "grounding_verified": len(rejected_summaries) == 0 and gate_res["rejected_count"] == 0,
    }
