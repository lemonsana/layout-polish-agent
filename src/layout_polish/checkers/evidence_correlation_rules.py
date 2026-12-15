"""Pure deterministic 3-loop engineering evidence correlation rules.

Implements Closed Loop 1 (diff pair + layer change + return path),
Closed Loop 2 (power domain + decoupling + datasheet constraints), and
Closed Loop 3 (silkscreen conflicts + component/schematic semantic priority).
"""

from __future__ import annotations

import math
import re
from typing import Any

DIFF_2D_BOUNDARY_LIMITATION = (
    "仅基于 2D 几何、换层拓扑与参考层角色证据，未计算差分阻抗且不作 SI/EMC 合格或失效结论"
)
SILK_NO_SCH_LIMITATION = (
    "未加载 .esch2 原理图，器件功能优先级仅依据 PCB 位号前缀与封装特征启发式判别"
)

_GND_RE = re.compile(r"^(?:[ADP]?GND\d*|GND_[A-Z0-9]+|PGND|AGND|DGND|SGND|VSS\d*|PE|EARTH|CHASSIS|0V)$", re.I)
_PWR_RE = re.compile(
    r"^(?:\+?\d+(?:[._V]\d+)?V\d*|V(?:CC|DD|BUS|IN|OUT|BAT|SYS|REF|REG|ANA|DIG|IO)[A-Z0-9_]*|"
    r"[DF]?\d+V\d*(?:[-_][A-Z0-9]+)?|3V3|5V0?|12V|24V|1V8|2V5|PWR[A-Z0-9_]*)$", re.I
)
_PASSIVE_RE = re.compile(r"^(?:R|C|L|FB|RN)\d+[A-Z0-9_]*$", re.I)
_IFACE_RE = re.compile(r"^(?:H|J|CN|CON|P|JP|HDR|SW|KEY|BTN|TP|DBG|USB|CAN|UART|I2C|SPI)\d*[A-Z0-9_]*$", re.I)
_ACTIVE_RE = re.compile(r"^(?:U|IC|D|LED|Q|Y|X|VR|REG)\d*[A-Z0-9_]*$", re.I)
_IFACE_KW = (
    "header", "hdr", "pinheader", "connector", "usb", "type-c", "rj45", "hdmi",
    "switch", "button", "key", "testpoint", "debug", "swd", "uart", "can", "rs485",
    "排针", "排母", "接插件", "端子", "开关", "按键", "测试点", "接口",
)
_IFACE_NET_RE = re.compile(
    r"(?:USB|D[+-]|DP\d*|DM\d*|CAN[HL_]?|485[AB]|SWD|SWDIO|SWCLK|SCL|SDA|TXD?\d*|RXD?\d*|MOSI|MISO|SCK|ETH|HDMI|LVDS|VBUS|VIN|GND)",
    re.I,
)
_SPLIT_RULES = frozenset({"SPLIT_CROSSING", "CROSS_GROUND_DOMAIN", "SW_NODE_SPLIT_CROSSING", "REF_PLANE_SLOT_CROSSING"})
_STITCH_RULES = frozenset({"STITCHING_MISSING", "STITCHING_DEGRADED_PLANE", "STITCHING_UNJUDGEABLE"})
_UNJ_DS = frozenset({"DS_CANNOT_JUDGE", "DS_NEEDS_SIMULATION", "DS_NEEDS_MEASUREMENT"})
_UNJ_VERDICTS = frozenset({"CANNOT_JUDGE", "NEEDS_SIMULATION", "NEEDS_MEASUREMENT"})


def fval(obj: Any, key: str, default: Any = None) -> Any:
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _fstr(obj: Any, key: str) -> str:
    val = fval(obj, key, "")
    return "" if val is None else str(val).strip()


def is_ground_net(name: str) -> bool:
    s = (name or "").strip().rsplit("/", 1)[-1]
    return bool(s and _GND_RE.match(s))


def is_power_net(name: str) -> bool:
    s = (name or "").strip().rsplit("/", 1)[-1]
    return bool(s and not is_ground_net(s) and _PWR_RE.match(s))


def bbox_gap_mil(a: list[float] | None, b: list[float] | None) -> float | None:
    if a is None or b is None:
        return None
    return math.hypot(max(0.0, max(a[0] - b[2], b[0] - a[2])), max(0.0, max(a[1] - b[3], b[1] - a[3])))


def role_map(role_table: Any) -> dict[int, str]:
    layers = (fval(role_table, "layers") or {}) if role_table is not None else {}
    out: dict[int, str] = {}
    for lid, entry in layers.items():
        try:
            out[int(lid)] = str(fval(entry, "role", "UNKNOWN") or "UNKNOWN")
        except (TypeError, ValueError):
            continue
    return out


def finding_anchors(f: Any) -> tuple[set[int], set[int], set[str], set[str], set[str]]:
    loc, ev, bs = fval(f, "location") or {}, fval(f, "evidence") or {}, fval(f, "before_state") or {}
    sig_l: set[int] = set()
    ref_l: set[int] = set()
    vias: set[str] = set()
    tracks: set[str] = set()
    cids: set[str] = set()
    for src in (loc, ev, bs):
        for k in ("layer_id", "layerId", "from_layer", "to_layer"):
            if isinstance(src.get(k), int):
                sig_l.add(src[k])
        for k in ("ref_layer_id", "ref_layerId"):
            if isinstance(src.get(k), int):
                ref_l.add(src[k])
    ref_l.update(v for v in (ev.get("shared_reference_layers") or []) if isinstance(v, int))
    if str(fval(f, "rule", "")).startswith("LAYER_ROLE_"):
        lid = ev.get("layer_id") or loc.get("layer_id")
        if isinstance(lid, int):
            ref_l.add(lid)
    for src in (ev, bs):
        for k in ("via_id", "bridging_via_id", "nearest_gnd_via_id"):
            if str(src.get(k) or "").strip():
                vias.add(str(src[k]).strip())
        if str(src.get("line_id") or "").strip():
            tracks.add(str(src["line_id"]).strip())
        if str(src.get("constraint_id") or "").strip():
            cids.add(str(src["constraint_id"]).strip())
    if str(fval(f, "module", "")) == "M2":
        tracks.update(str(t).strip() for t in (fval(f, "target_ids") or ()) if str(t).strip())
    return sig_l, ref_l, vias, tracks, cids


def _collect_diff_pairs(findings: list[Any], diff_audit: Any) -> list[tuple[str, str, str]]:
    pairs, seen = [], set()
    for p in (fval(diff_audit, "pairs") or []) if diff_audit is not None else []:
        pn, nn = str(fval(p, "pos_net", "")).strip(), str(fval(p, "neg_net", "")).strip()
        if pn and nn and (pn, nn) not in seen:
            seen.add((pn, nn))
            pairs.append((pn, nn, str(fval(p, "protocol", "DIFF") or "DIFF")))
    for f in findings:
        if fval(f, "module") == "M4":
            ev, loc = fval(f, "evidence") or {}, fval(f, "location") or {}
            pn = str(ev.get("pos_net") or loc.get("net_name") or "").strip()
            nn = str(ev.get("neg_net") or loc.get("paired_net_name") or "").strip()
            if pn and nn and (pn, nn) not in seen:
                seen.add((pn, nn))
                pairs.append((pn, nn, str(ev.get("protocol") or "DIFF")))
    return pairs


def rule_diff_pair_cross_layer_return(
    findings: list[Any], refs_by_id: dict[str, dict[str, Any]], *,
    role_table: Any = None, topology: Any = None, stitching_report: Any = None,
    diff_audit: Any = None, ground_audit: Any = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Closed Loop 1: Diff pair (even skew/coupling OK) + layer change + return path."""
    pairs = _collect_diff_pairs(findings, diff_audit)
    if not pairs:
        return [], []
    roles = role_map(role_table)
    ev_by_net: dict[str, list[Any]] = {}
    for ev in (fval(topology, "events") or []) if topology is not None else []:
        ev_by_net.setdefault(str(fval(ev, "net", "")), []).append(ev)
    st_by_net: dict[str, list[Any]] = {}
    for st in (fval(stitching_report, "assessments") or []) if stitching_report is not None else []:
        st_by_net.setdefault(str(fval(st, "net", "")), []).append(st)
    sc_by_net: dict[str, list[Any]] = {}
    for sc in (fval(ground_audit, "split_crossings") or []) if ground_audit is not None else []:
        sc_by_net.setdefault(str(fval(sc, "net_name", "") or fval(sc, "net", "")), []).append(sc)

    specs, loops = [], []
    for pn, nn, proto in pairs:
        p_ev, n_ev = ev_by_net.get(pn, []), ev_by_net.get(nn, [])
        all_ev, all_st, all_sc = p_ev + n_ev, st_by_net.get(pn, []) + st_by_net.get(nn, []), sc_by_net.get(pn, []) + sc_by_net.get(nn, [])
        matched_fids, mods, f_vias, f_tracks, f_sl, f_rl = set(), {"M4"}, set(), set(), set(), set()
        f_has_stitch = f_has_split = f_has_b_stitch = False
        for f in findings:
            mod, rule, fid = str(fval(f, "module", "")), str(fval(f, "rule", "")), str(fval(f, "finding_id", ""))
            if mod in ("M4", "M5", "M6") and (set((refs_by_id.get(fid) or {}).get("nets") or ()) & {pn, nn}):
                matched_fids.add(fid)
                mods.add(mod)
                sl, rl, vs, ts, _ = finding_anchors(f)
                f_sl |= sl; f_rl |= rl; f_vias |= vs; f_tracks |= ts
                f_has_stitch = f_has_stitch or (mod == "M6" and rule in _STITCH_RULES)
                f_has_b_stitch = f_has_b_stitch or (rule in ("STITCHING_MISSING", "STITCHING_DEGRADED_PLANE"))
                f_has_split = f_has_split or (mod == "M5" and rule in _SPLIT_RULES)

        cond1 = (
            any(fval(st, "verdict") in ("B", "C") for st in all_st)
            and (not all_ev or any(fval(e, "reference_plane_change") in ("yes", "unknown") for e in all_ev))
        ) or f_has_stitch
        cond2 = bool(all_sc) or f_has_split
        p_seq = [(fval(e, "from_layer"), fval(e, "to_layer"), tuple(fval(e, "reference_before") or ()), tuple(fval(e, "reference_after") or ())) for e in p_ev]
        n_seq = [(fval(e, "from_layer"), fval(e, "to_layer"), tuple(fval(e, "reference_before") or ()), tuple(fval(e, "reference_after") or ())) for e in n_ev]
        cond3 = (len(p_ev) != len(n_ev) or p_seq != n_seq) and (
            any(fval(e, "reference_plane_change") in ("yes", "unknown") for e in all_ev)
            or any(fval(e, "from_role") == "UNKNOWN" or fval(e, "to_role") == "UNKNOWN" for e in all_ev) or cond2
        )
        # Absence of layer-change / stitching / split evidence must not be
        # read as symmetry: emit an explicit insufficient-data relation below.
        no_evidence = not (cond1 or cond2 or cond3)

        via_ids = sorted(
            f_vias | {str(fval(e, "via_id", "")) for e in all_ev if fval(e, "via_id")}
            | {str(fval(st, "via_id", "")) for st in all_st if fval(st, "verdict") != "A" and fval(st, "via_id")}
            | {str((fval(st, "evidence") or {}).get("bridging_via_id") or "") for st in all_st} - {""}
        )
        sig_layers = sorted(
            f_sl | {int(x) for e in all_ev for x in (fval(e, "from_layer"), fval(e, "to_layer")) if isinstance(x, int)}
            | {int(fval(sc, "layer_id")) for sc in all_sc if isinstance(fval(sc, "layer_id"), int)}
        )
        ref_layers = sorted(
            f_rl | {int(l) for e in all_ev for l in (*(fval(e, "reference_before") or ()), *(fval(e, "reference_after") or ())) if isinstance(l, int)}
            | {int(l) for st in all_st for l in ((fval(st, "evidence") or {}).get("shared_reference_layers") or ()) if isinstance(l, int)}
            | {int(fval(sc, "ref_layer_id")) for sc in all_sc if isinstance(fval(sc, "ref_layer_id"), int)}
        )
        for f in findings:
            if fval(f, "rule") == "LAYER_ROLE_UNKNOWN" and (fval(f, "location") or {}).get("layer_id") in (*ref_layers, *sig_layers):
                matched_fids.add(str(fval(f, "finding_id", "")))
                mods.add("M6")
        if all_ev or all_st:
            mods.add("M6")
        if all_sc:
            mods.add("M5")
        unk = any(roles.get(l) == "UNKNOWN" for l in ref_layers) or any(
            fval(e, "from_role") == "UNKNOWN" or fval(e, "to_role") == "UNKNOWN" or fval(e, "reference_plane_change") == "unknown"
            for e in all_ev
        )
        only_c = bool(all_st) and all(fval(st, "verdict") == "C" for st in all_st) and not cond2
        concrete = any(fval(st, "verdict") == "B" for st in all_st) or f_has_b_stitch or cond2
        if no_evidence:
            conf, vstat = "UNVERIFIED", "INSUFFICIENT_DATA"
        elif unk or only_c:
            conf, vstat = "UNVERIFIED", "INSUFFICIENT_DATA"
        elif concrete and (via_ids or all_sc or f_tracks):
            conf, vstat = "CONFIRMED", ("DETERMINISTIC_TOPOLOGY" if (all_ev or all_st) else "DETERMINISTIC_GEOMETRY")
        else:
            conf, vstat = "HIGH", "DETERMINISTIC_TOPOLOGY"
        ev_ids = sorted(
            {f"diffpair:{pn}/{nn}"} | {f"via:{v}" for v in via_ids}
            | {f"track:{fval(sc, 'line_id')}" for sc in all_sc if fval(sc, "line_id")}
            | {f"track:{t}" for t in f_tracks} | {f"layer:{l}" for l in (*sig_layers, *ref_layers)}
        )
        primary = "SAME_LAYER_CHANGE_EVENT" if (all_ev or all_st) else ("SAME_NET" if no_evidence else "SAME_REFERENCE_PLANE")
        sec = tuple(t for t in ("SAME_NET", "SAME_REFERENCE_PLANE", "SAME_LAYER_CHANGE_EVENT") if t != primary)
        reasons = [r for ok, r in ((cond1, "换层参考面切换且缝合缺失/不可判"), (cond2, f"命中 {len(all_sc) or 1} 处参考层分割"), (cond3, f"正负线换层不对称({len(p_ev)} vs {len(n_ev)})"), (no_evidence, "缺少换层/参考层/缝合/跨分割证据，无法判定回流对称性与连续性（不做对称假设）")) if ok]
        lims = (DIFF_2D_BOUNDARY_LIMITATION,) + (("缺少换层/参考层/缝合/跨分割证据，无法判定回流对称性与连续性（不做对称假设）",) if no_evidence else ()) + (("存在 UNKNOWN 层角色或不可判缝合事件，需人工核对叠层",) if (unk or only_c) else ())
        specs.append({
            "relation_type": primary, "secondary_relation_types": sec, "kind": "DIFF_PAIR_CROSS_LAYER_RETURN",
            "source_modules": tuple(sorted(mods)), "finding_ids": tuple(sorted(matched_fids)), "evidence_ids": tuple(ev_ids),
            "related_nets": (pn, nn), "related_layers": tuple(sig_layers), "reference_layers": tuple(ref_layers),
            "via_ids": tuple(via_ids), "confidence_level": conf, "confidence_basis": "；".join(reasons),
            "verification_status": vstat, "limitations": lims, "requires_human_review": True,
            "detail": f"差分对 {pn}/{nn}({proto})：{'；'.join(reasons)}；过孔 {via_ids or ['无']}、参考层 {ref_layers or ['未知']}。",
            "metadata": {"protocol": proto, "pos_events": len(p_ev), "neg_events": len(n_ev), "split_crossings": len(all_sc), "asymmetric_layer_change": cond3, "evidence_available": not no_evidence},
        })
        loops.append({
            "kind": "DIFF_PAIR_CROSS_LAYER_RETURN", "pair": [pn, nn], "protocol": proto, "via_ids": via_ids,
            "reference_layers": ref_layers, "confidence_level": conf, "finding_ids": sorted(matched_fids),
            "evidence_ids": ev_ids, "limitation": DIFF_2D_BOUNDARY_LIMITATION,
        })
    return specs, loops


def rule_power_domain_and_datasheet_closure(
    findings: list[Any], refs_by_id: dict[str, dict[str, Any]], *,
    decouple_audit: Any = None, ground_audit: Any = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Closed Loop 2: Power module + decoupling topology + datasheet constraint sheets."""
    pms = list(fval(ground_audit, "power_modules") or []) if ground_audit is not None else []
    if not pms:
        return [], []
    dec_issues = list(fval(decouple_audit, "issues") or []) if decouple_audit is not None else []
    dec_ds = list(fval(decouple_audit, "datasheet_measurements") or []) if decouple_audit is not None else []
    specs, loops = [], []
    for pm in pms:
        pm_des = _fstr(pm, "designator")
        vin, vout = _fstr(pm, "vin_net"), _fstr(pm, "vout_net")
        sw, gnd = _fstr(pm, "sw_net"), _fstr(pm, "gnd_net")
        domain_id = f"{pm_des}:{vin or '-'}->{vout or '-'}"
        members = {pm_des} | {str(v).strip() for v in (fval(pm, "inductor"), fval(pm, "catch_diode"), *(fval(pm, "input_caps") or ()), *(fval(pm, "output_caps") or ())) if v and str(v).strip()}
        members.discard("")
        sig_nets = {n for n in (vin, vout, sw) if n and not is_ground_net(n)}
        via_ids = {str((fval(pm, "via_evidence") or {}).get("nearest_id") or "").strip()} - {""}
        matched_dec = []
        for iss in dec_issues:
            ic = _fstr(iss, "ic_designator") or _fstr(iss, "ic")
            cap = _fstr(iss, "nearest_cap")
            pnet = _fstr(iss, "power_net") or _fstr(iss, "net")
            if ic in members or (cap and cap in members) or (pnet and pnet in {vout, sw}):
                matched_dec.append(iss)
                members.update(x for x in (ic, cap, *(fval(iss, "daisy_chain_caps") or ())) if x and str(x).strip())
                gvid = _fstr(iss, "nearest_gnd_via_id")
                if gvid:
                    via_ids.add(gvid)
        matched_f = []
        for f in findings:
            if _fstr(f, "module") in ("M3", "M5", "M6", "DS", "SCH", "BOM"):
                r = refs_by_id.get(_fstr(f, "finding_id")) or {}
                if (set(r.get("designators") or ()) & members) or (set(r.get("nets") or ()) & sig_nets):
                    matched_f.append(f)
                    via_ids |= finding_anchors(f)[2]
        ds_meas = [m for m in [*(fval(pm, "datasheet_measurements") or ()), *dec_ds] if _fstr(m, "designator") in members]
        ds_f = [f for f in matched_f if fval(f, "module") == "DS" or _fstr(f, "rule").startswith("DS_")]
        pm_issues, rr_verdict = list(fval(pm, "issues") or []), str((fval(pm, "return_risk") or {}).get("verdict") or "")
        if not (matched_f or matched_dec or ds_meas or pm_issues or rr_verdict in ("B", "C")):
            continue

        mods = sorted({str(fval(f, "module", "")) for f in matched_f} | {"M5"} | ({"M3"} if matched_dec else set()) | ({"DS"} if (ds_meas or ds_f) else set()))
        fids = sorted({str(fval(f, "finding_id", "")) for f in matched_f})
        rel_l = [int(fval(pm, "layer_id"))] if isinstance(fval(pm, "layer_id"), int) else []
        ref_l = [int(fval(pm, "ref_layer_id"))] if isinstance(fval(pm, "ref_layer_id"), int) else []
        all_nets = sorted({n for n in (vin, vout, sw, gnd) if n})
        ev_ids = sorted({f"comp:{d}" for d in members} | {f"via:{v}" for v in via_ids} | {f"layer:{l}" for l in (*rel_l, *ref_l)})
        conf_dom = "CONFIRMED" if (len(mods) >= 2 and (via_ids or matched_dec)) else ("UNVERIFIED" if rr_verdict == "C" else "HIGH")
        specs.append({
            "relation_type": "SAME_POWER_DOMAIN", "secondary_relation_types": ("SAME_COMPONENT", "SAME_NET"),
            "kind": "POWER_DOMAIN_DECOUPLING_CLOSURE", "source_modules": tuple(mods), "finding_ids": tuple(fids),
            "evidence_ids": tuple(ev_ids), "related_designators": tuple(sorted(members)), "related_nets": tuple(all_nets),
            "related_layers": tuple(rel_l), "reference_layers": tuple(ref_l), "power_domains": (domain_id,),
            "via_ids": tuple(sorted(via_ids)), "confidence_level": conf_dom,
            "confidence_basis": f"电源域 {domain_id} 拓扑绑定（器件 {len(members)} 颗、过孔 {len(via_ids)} 个）",
            "verification_status": "DETERMINISTIC_TOPOLOGY", "limitations": ("仅依据 2D 铜图与参考层几何构建电源域，未做电源完整性或热仿真",),
            "requires_human_review": conf_dom != "CONFIRMED" or bool(ds_f),
            "detail": f"电源域 {domain_id} 关联 {len(fids)} 条告警（M3 去耦 {len(matched_dec)} 项、M5 问题 {len(pm_issues)} 项），成员 {', '.join(sorted(members))}。",
        })
        cids = sorted({_fstr(m, "constraint_id") for m in ds_meas} | {str((fval(f, "evidence") or {}).get("constraint_id") or "").strip() for f in ds_f} - {""})
        if ds_meas or ds_f:
            all_unj = all(str(fval(m, "verdict", "")) in _UNJ_VERDICTS for m in ds_meas) and all(str(fval(f, "rule", "")) in _UNJ_DS for f in ds_f)
            ds_conf = "UNVERIFIED" if all_unj else ("CONFIRMED" if cids and (fids or ds_meas) else "HIGH")
            specs.append({
                "relation_type": "DATASHEET_CONSTRAINT_BINDING", "secondary_relation_types": ("SAME_POWER_DOMAIN", "SAME_COMPONENT"),
                "kind": "POWER_DATASHEET_CONSTRAINT_CLOSURE", "source_modules": tuple(sorted(set(mods) | {"DS"})),
                "finding_ids": tuple(fids), "evidence_ids": tuple(sorted(set(ev_ids) | {f"ds:{c}" for c in cids})),
                "related_designators": tuple(sorted(members)), "related_nets": tuple(all_nets),
                "related_layers": tuple(rel_l), "reference_layers": tuple(ref_l), "power_domains": (domain_id,),
                "via_ids": tuple(sorted(via_ids)), "confidence_level": ds_conf,
                "confidence_basis": f"数据手册约束 {', '.join(cids) or 'constraint'} 绑定至电源域 {domain_id}",
                "verification_status": "INSUFFICIENT_DATA" if ds_conf == "UNVERIFIED" else "CROSS_DOCUMENT",
                "limitations": ("约束单仅作只读绑定，不提升 M5/DS 或任意不可修项的自动修复权限",), "requires_human_review": True,
                "detail": f"电源域 {domain_id} 绑定约束 {', '.join(cids) or 'constraint'}，保持 READ_ONLY_NO_UPGRADE。",
                "metadata": {"constraint_ids": cids, "measurement_count": len(ds_meas)},
            })
        loops.append({"kind": "POWER_DOMAIN_CLOSURE", "power_domain": domain_id, "designators": sorted(members),
                      "constraint_ids": cids, "finding_ids": fids, "via_ids": sorted(via_ids)})
    return specs, loops


def _classify_silk_tier(des: str, comp: Any, sch_comp: Any, power_mods: set[str]) -> dict[str, Any]:
    parts = [des]
    if comp is not None:
        attrs = fval(comp, "attrs") or {}
        parts.extend([str(attrs.get("Name") or ""), str(attrs.get("Value") or ""), str(attrs.get("Footprint Name") or "")])
    if sch_comp is not None:
        parts.extend([_fstr(sch_comp, k) for k in ("part_number", "device_title", "symbol_title", "description", "footprint_name")])
    blob = " ".join(p for p in parts if p).lower()
    pads = list(fval(comp, "pads") or []) if comp is not None else []
    sch_pins = (fval(sch_comp, "pins") or {}) if sch_comp is not None else {}
    iface_nets = sorted({str(n) for n in ([fval(p, "net_name", "") for p in pads] + [fval(sp, "net_name", "") for sp in sch_pins.values()]) if n and _IFACE_NET_RE.search(str(n))})
    is_passive = bool(_PASSIVE_RE.match(des)) and not any(k in blob for k in _IFACE_KW)
    if not is_passive and (_IFACE_RE.match(des) or any(k in blob for k in _IFACE_KW)
                           or (sch_comp is not None and not _ACTIVE_RE.match(des) and len(pads) < 8 and iface_nets)):
        tier, rank = "CRITICAL_INTERFACE", 1
    elif des in power_mods or _ACTIVE_RE.match(des) or len(pads) >= 8:
        tier, rank = "CORE_ACTIVE_POWER", 2
    else:
        tier, rank = "PASSIVE_AUX", 3
    return {"designator": des, "tier": tier, "rank": rank, "interface_nets": iface_nets[:8]}


def rule_silkscreen_semantic_priority(
    findings: list[Any], *, pcb: Any = None, schematic: Any = None, ground_audit: Any = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Closed Loop 3: M1 silkscreen conflicts + component/schematic semantic priority."""
    m1_list = [f for f in findings if fval(f, "module") == "M1"]
    if not m1_list:
        return [], [], []
    comps = {(fval(c, "designator") or "").strip(): c for c in (fval(pcb, "components") or {}).values() if fval(c, "designator")} if pcb is not None else {}
    sch_comps = dict(fval(schematic, "components") or {}) if schematic is not None else {}
    power_mods = {_fstr(m, "designator") for m in (fval(ground_audit, "power_modules") or [])} - {""}
    specs, priorities = [], []
    for f in m1_list:
        fid, rule, bs = str(fval(f, "finding_id", "")), str(fval(f, "rule", "")), fval(f, "before_state") or {}
        parts = fid.split("|", 1)[-1].split("#", 1)[0].split(":")
        des = str(bs.get("designator") or (parts[2] if len(parts) > 2 else "")).strip()
        partner = str(parts[3]).strip() if rule == "SILK_OVERLAP" and len(parts) > 3 else ""
        if not des:
            continue
        t_a = _classify_silk_tier(des, comps.get(des), sch_comps.get(des), power_mods)
        t_b = _classify_silk_tier(partner, comps.get(partner), sch_comps.get(partner), power_mods) if partner else None
        sch_ok = schematic is not None and des in sch_comps and (not partner or partner in sch_comps)
        if sch_ok:
            conf = "CONFIRMED" if (rule in ("PAD_OVERLAP", "OUT_OF_BOARD") and t_a["rank"] == 1) else "HIGH"
            vstat, review, lims, mods = "CROSS_DOCUMENT", (t_a["rank"] == 1), (), ("M1", "SCH") + (("M5",) if des in power_mods else ())
        else:
            conf, vstat, review, lims, mods = "POTENTIAL", "HEURISTIC_SEMANTIC", True, (SILK_NO_SCH_LIMITATION,), ("M1",) + (("M5",) if des in power_mods else ())
        ev_ids = [f"comp:{des}"] + ([f"comp:{partner}"] if partner else [])
        if sch_ok and des in sch_comps:
            ev_ids.extend(f"sch:{des}.{pn}" for pn in sorted((fval(sch_comps[des], "pins") or {}).keys())[:4])
        if t_b is not None:
            keep, move = (t_a, t_b) if t_a["rank"] <= t_b["rank"] else (t_b, t_a)
            arb, rel_des = f"保留 {keep['designator']}({keep['tier']}) 丝印贴近本体优先可读，建议优先移动 {move['designator']}({move['tier']})", tuple(sorted({des, partner}))
        else:
            keep, move, arb, rel_des = t_a, None, f"{des}({t_a['tier']}) 人工复核优先级 rank={t_a['rank']}", (des,)
        row = {
            "finding_id": fid, "rule": rule, "designator": des, "partner_designator": partner or None,
            "tier": t_a["tier"], "rank": t_a["rank"], "keep_designator": keep["designator"],
            "move_first_designator": move["designator"] if move else None, "arbitration": arb,
            "confidence_level": conf, "schematic_grounded": sch_ok,
        }
        priorities.append(row)
        specs.append({
            "relation_type": "SAME_COMPONENT", "secondary_relation_types": ("SAME_SPATIAL_REGION",) if partner else (),
            "kind": "SILKSCREEN_SEMANTIC_PRIORITY", "source_modules": mods, "finding_ids": (fid,),
            "evidence_ids": tuple(sorted(set(ev_ids))), "related_designators": rel_des, "confidence_level": conf,
            "confidence_basis": "原理图+PCB 双源语义分级" if sch_ok else "无原理图启发式位号/封装分级",
            "verification_status": vstat, "limitations": lims, "requires_human_review": review,
            "detail": arb, "metadata": row,
        })
    return specs, priorities, list(priorities)
