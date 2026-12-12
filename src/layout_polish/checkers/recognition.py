"""Recognition coverage: heuristic candidates, recognized objects, and the
unrecognized inventory that must surface as D-class instead of silent misses."""
from __future__ import annotations

import re
from typing import Any

from layout_polish.checkers.power_graph import GND_NET_RE, POWER_NET_RE, is_decoupling_cap, is_ic_component
from layout_polish.parser.eprj3_loader import ComponentItem, PcbModel

_DNP_RE = re.compile(r"(?<![A-Za-z0-9])(DNP|DNI|NP|NM)(?![A-Za-z0-9])", re.I)
_SUSPECT_POWER_RE = re.compile(
    r"^(?:[+-]?\d+(?:\.\d+)?V\d*[A-Z]?|[+-]?\d+V\d+|V(?:CORE|CPU|ANA|IO|MAIN|SYS|EXT|INT|BATT|RAIL|SUPPLY|PWR\w*)|"
    r"(?:CORE|CPU|ANA|IO|MAIN|SYS)_(?:PWR|POWER|RAIL|SUPPLY)|.*(?:_RAIL|_SUPPLY|_POWER))$",
    re.I,
)
_SUSPECT_GND_RE = re.compile(r"^(?:EARTH|CHASSIS|SHIELD|RETURN|COM|COMMON|FG|PE)(?:$|_)", re.I)
_CONNECTOR_RE = re.compile(r"(connector|socket|header|receptacle|连接器|插座|排针|端子)", re.I)
_CAP_DESC_RE = re.compile(r"(capacitor|电容|ceramic cap|mlcc)", re.I)
_IC_DESC_RE = re.compile(r"(microcontroller|mcu|processor|amplifier|op.?amp|adc|dac|regulator|converter|芯片|单片机|运放|稳压器)", re.I)
_KNOWN_BASE_RE = re.compile(r"\b(MP1584EN|AMS1117-3\.3|ME6210)([A-Z0-9-]*)\b", re.I)
_ALLOWED_SUFFIX = {"", "-LF", "-Z", "-JSM", "S"}
_MECHANICAL_RE = re.compile(r"^(?:SCREW|MH|FID|TP|H\d|J\d|CN\d|USB\d|RJ\d|ETH\d|HDMI\d|SD\d)", re.I)


def is_dnp(comp: ComponentItem, schematic_comp: Any = None) -> bool:
    texts = [str(comp.attrs.get(k) or "") for k in ("Value", "Comment", "DNP", "Populate", "Assembly")]
    if schematic_comp is not None:
        texts += [schematic_comp.value, str(schematic_comp.attrs.get("DNP") or ""),
                  str(schematic_comp.attrs.get("Populate") or "")]
    for text in texts:
        if _DNP_RE.search(text) or text.strip().lower() in {"no", "false", "0", "否", "不贴"}:
            return True
    return False


def _blob(comp: ComponentItem, sc: Any) -> str:
    parts = [str(comp.attrs.get(k) or "") for k in ("Manufacturer Part", "Name", "Value", "Description", "Comment")]
    if sc is not None:
        parts += [sc.part_number, sc.device_title, sc.symbol_title, sc.description]
    return " ".join(p for p in parts if p)


def build_recognition_coverage(pcb: PcbModel, schematic: Any, power_modules: list[Any],
                               domains: dict[str, str]) -> dict[str, Any]:
    unrecognized: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    module_des = {m.designator for m in power_modules}
    # Nets
    net_candidates = net_recognized = 0
    for net in sorted(set(pcb.nets)):
        if POWER_NET_RE.match(net) or GND_NET_RE.match(net):
            net_candidates += 1; net_recognized += 1
        elif _SUSPECT_POWER_RE.match(net) or _SUSPECT_GND_RE.match(net):
            net_candidates += 1
            unrecognized.append({"kind": "net", "id": net, "reason": "疑似电源/地网络名未被电源/地启发式识别",
                                 "basis": "net_name_heuristic", "dnp": False, "value_source": "n/a"})
    # Components
    comp_candidates = comp_recognized = 0
    value_sources = {"schematic": 0, "pcb_attrs": 0, "unknown": 0}
    for comp in sorted(pcb.components.values(), key=lambda c: c.designator):
        des = comp.designator
        if not des:
            continue
        sc = schematic.get_component(des) if schematic is not None else None
        blob = _blob(comp, sc)
        dnp = is_dnp(comp, sc)
        is_cap_des = bool(re.match(r"^C\d", des, re.I))
        if is_cap_des:
            if sc is not None and sc.value:
                value_sources["schematic"] += 1
            elif comp.attrs.get("Value"):
                value_sources["pcb_attrs"] += 1
            else:
                value_sources["unknown"] += 1
        candidate = bool(
            re.match(r"^(?:U|IC|VR|REG|PS|C)\d", des, re.I)
            or _CAP_DESC_RE.search(blob) or _IC_DESC_RE.search(blob)
        )
        if not candidate:
            if _MECHANICAL_RE.match(des):
                excluded.append({"kind": "component", "id": des, "reason": "机械/接口/测试点位号，非电源/IC/电容候选"})
            continue
        comp_candidates += 1
        recognized = des in domains or des in module_des or is_ic_component(comp) or is_decoupling_cap(comp)[0]
        reasons: list[str] = []
        if dnp and (is_cap_des or re.match(r"^(?:U|IC)\d", des, re.I)):
            reasons.append("DNP 器件默认不计为有效去耦/回流证据，需人工确认装配变体")
        if re.match(r"^(?:U|IC)\d", des, re.I) and _CONNECTOR_RE.search(blob):
            reasons.append("U/IC 位号但型号/描述为连接器，拓扑与型号冲突")
            recognized = False
        if re.match(r"^(?:U|IC)\d", des, re.I) and len(comp.pads) < 4 and des not in module_des:
            reasons.append("U/IC 位号但焊盘少于 4 且未识别为电源模块")
        if not recognized and not re.match(r"^(?:U|IC|VR|REG|PS|C|R|L|D|Q|Y|X|FB)\d", des, re.I) and (_CAP_DESC_RE.search(blob) or _IC_DESC_RE.search(blob)):
            reasons.append("非标准位号但描述疑似电容/IC/稳压器，未进入对应检查")
            recognized = False
        if is_cap_des and len(comp.pads) == 2 and not is_decoupling_cap(comp)[0]:
            nets = [p.net_name for p in comp.pads]
            if any(GND_NET_RE.match(n) for n in nets) and any(_SUSPECT_POWER_RE.match(n) for n in nets):
                reasons.append("电容一端接地、另一端为未识别疑似电源网，未计入去耦")
        for m in _KNOWN_BASE_RE.finditer(blob):
            if m.group(2).upper() not in _ALLOWED_SUFFIX:
                reasons.append(f"型号 {m.group(0)} 后缀未经约束表验证")
        if reasons:
            unrecognized.append({"kind": "component", "id": des, "reason": "；".join(reasons),
                                 "basis": "designator/model/topology_heuristic", "dnp": dnp,
                                 "value_source": ("schematic" if sc is not None and sc.value else
                                                  "pcb_attrs" if comp.attrs.get("Value") else "unknown"),
                                 "x_mil": comp.x, "y_mil": comp.y, "layer_id": comp.layer_id})
        elif recognized:
            comp_recognized += 1
        else:
            # Candidate with no recognition and no specific suspicion: still
            # inventory it rather than silently dropping (e.g. plain cap not
            # power-to-ground is excluded with reason, not D).
            if is_cap_des:
                excluded.append({"kind": "component", "id": des, "reason": "电容非电源-地两端连接，非去耦候选"})
                comp_candidates -= 1
            else:
                unrecognized.append({"kind": "component", "id": des, "reason": "候选器件未被功能域/电源模块/IC 启发式识别",
                                     "basis": "designator_heuristic", "dnp": dnp,
                                     "value_source": "unknown", "x_mil": comp.x, "y_mil": comp.y,
                                     "layer_id": comp.layer_id})
    return {
        "nets": {"candidates": net_candidates, "recognized": net_recognized,
                 "unrecognized": sum(1 for u in unrecognized if u["kind"] == "net")},
        "components": {"candidates": comp_candidates, "recognized": comp_recognized,
                       "unrecognized": sum(1 for u in unrecognized if u["kind"] == "component")},
        "capacitor_value_sources": value_sources,
        "unrecognized": unrecognized,
        "excluded": excluded,
    }
