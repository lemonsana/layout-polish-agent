"""AI + deterministic semantic enrichment layer for M4 differential pairs.

Strictly adheres to ADR-001:
- Deterministic `.esch2` device/pin rules provide full offline capability with zero
  network dependency.
- Optional LLM enrichment (`Google-Gemini` default via `llm_client.py`, compatible
  with all OpenAI-compatible vendors) refines ambiguous implicit pairs and analog
  exclusions, always validated against real PCB nets before returning.
- Never computes or fabricates physical lengths; all length/skew math stays in
  `checkers/diff_pair.py`.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from layout_polish.agent.context_budget import (
    LLM_STATUS_FALLBACK_RULES,
    LLM_STATUS_OFFLINE_RULES,
    LLM_STATUS_SKIPPED_UNCONFIGURED,
    LLM_STATUS_SUCCEEDED,
    LLM_STATUS_SUCCEEDED_PARTIAL,
    budget_list,
    budget_nets,
    score_component_text,
    select_priority_pins,
)
from layout_polish.agent.llm_client import (
    ModelEndpoint,
    call_chat_completion,
    is_endpoint_configured,
)
from layout_polish.common import is_power_or_gnd_net as _is_power_or_gnd_net
from layout_polish.parser.eprj3_loader import PcbModel
from layout_polish.parser.esch2_loader import SchComponent, SchematicModel

# Analog amplifier / current-sense / comparator part-number patterns
_ANALOG_AMP_PART_RE = re.compile(
    r"(?:^|[^A-Z0-9])("
    r"LM324|LM358|LM2904|LM2902|LM393|LM339|LMV321|LMV358|LMV324|"
    r"INA1[89]\d|INA2[0124]\d|INA3\d\d|TP181|TP199|TP15\d|TP2[0-9]\d|"
    r"OPA\d{3,4}|OP07|OP27|OP37|TL07\d|TL08\d|NE5532|AD822\d|AD860\d|AD854\d|"
    r"MCP600\d|MCP602\d|TLV237\d|TLV900\d|TLV906\d|TLV350\d|SGM855\d|SGM826\d|"
    r"MAX408\d|MAX417\d|GS855\d|COS72\d"
    r")",
    re.I,
)
_ANALOG_AMP_DESC_KEYWORDS = (
    "放大器数",
    "共模电压",
    "增益带宽积",
    "输入失调电压",
    "压摆率",
    "运算放大器",
    "运放",
    "电流检测",
    "比较器",
    "opamp",
    "op-amp",
    "operational amplifier",
    "current sense",
    "comparator",
    "instrumentation amplifier",
)
_HIGHSPEED_DESC_KEYWORDS = (
    "usb",
    "can ",
    "can总线",
    "rs485",
    "rs-485",
    "485",
    "lvds",
    "hdmi",
    "mipi",
    "ethernet",
    "以太网",
    "480mbps",
    "100mbps",
    "1000mbps",
    "gigabit",
    "transceiver",
    "收发器",
)

# Transceiver / interface IC families for implicit differential pair recognition
_USB_PART_RE = re.compile(
    r"(?:TYPE-?C|USB|CH34[01234]|CH33[45]|GL823|CP210\d|FT232|FT2232|PL2303|"
    r"TUSB\d|FE1\.1|SL2\.1|USBLC6|SRV05|AF\s*90|MICRO[-_ ]?USB|MINI[-_ ]?USB)",
    re.I,
)
_CAN_PART_RE = re.compile(
    r"(?:TJA10[45]\d|SN65HVD23\d|MCP25[56]\d|SIT10[45]\d|ISO10[45]\d|"
    r"ADM305\d|TCAN10[45]\d|VP230|ATA656\d|CAN[-_ ]?TRANSCEIVER)",
    re.I,
)
_RS485_PART_RE = re.compile(
    r"(?:MAX485|MAX3485|MAX1348\d|SP3485|SP485|SIT308\d|SIT485|THVD14\d\d|"
    r"SN65HVD7\d|SN75176|ADM248\d|ADM485|ISO308\d|TD301D485|RS485|485[-_ ]?TRANSCEIVER)",
    re.I,
)
_MCU_USB_PART_RE = re.compile(r"(?:STM32[FGHLUW]\d|GD32[FE]\d|CH32[FV]\d|APM32|AT32|MM32)", re.I)

_ALLOWED_PROTOCOLS = {"USB", "CAN", "RS485", "ETH", "LVDS", "HDMI", "MIPI", "PCIE", "HIGH_SPEED"}


def extract_json_object(raw_text: str) -> dict[str, Any] | None:
    """Extract a JSON object from raw LLM text (handles `<think>`, ```json fences, and prose wrappers)."""
    text = (raw_text or "").strip()
    if not text:
        return None
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S | re.I).strip()
    # Strip markdown code fences if present
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S | re.I)
    if fence:
        try:
            obj = json.loads(fence.group(1))
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    # Fallback: outermost brace slice
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        try:
            obj = json.loads(text[start : end + 1])
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return None


@dataclass
class SemanticDiffPair:
    protocol: str
    pos_net: str
    neg_net: str
    source: str  # "sch_rules" | "<vendor>"
    confidence: float
    reason: str
    confidence_level: str = "medium"
    confidence_basis: str = "确定性器件/引脚语义规则"
    adjudication: str = "accepted"

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol": self.protocol,
            "pos_net": self.pos_net,
            "neg_net": self.neg_net,
            "source": self.source,
            "confidence": round(self.confidence, 2),
            "confidence_level": self.confidence_level,
            "confidence_basis": self.confidence_basis,
            "adjudication": self.adjudication,
            "reason": self.reason,
        }


@dataclass
class ExcludedAnalogPair:
    pos_net: str
    neg_net: str
    source: str
    reason: str
    components: list[str] = field(default_factory=list)
    confidence_level: str = "medium"
    confidence_basis: str = "确定性模拟器件/引脚证据"
    adjudication: str = "accepted"

    def to_dict(self) -> dict[str, Any]:
        return {
            "pos_net": self.pos_net,
            "neg_net": self.neg_net,
            "source": self.source,
            "reason": self.reason,
            "components": self.components,
            "confidence_level": self.confidence_level,
            "confidence_basis": self.confidence_basis,
            "adjudication": self.adjudication,
        }


@dataclass
class DiffPairSemanticResult:
    implicit_pairs: list[SemanticDiffPair] = field(default_factory=list)
    excluded_analog_pairs: list[ExcludedAnalogPair] = field(default_factory=list)
    source: str = "rules"
    notices: list[str] = field(default_factory=list)
    adjudications: list[dict[str, Any]] = field(default_factory=list)
    llm_status: str = LLM_STATUS_OFFLINE_RULES
    context_budget: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out = {
            "source": self.source,
            "llm_status": self.llm_status,
            "implicit_pairs": [p.to_dict() for p in self.implicit_pairs],
            "excluded_analog_pairs": [e.to_dict() for e in self.excluded_analog_pairs],
            "notices": self.notices,
            "adjudications": list(self.adjudications),
        }
        if self.context_budget:
            out["context_budget"] = dict(self.context_budget)
        return out


def _comp_text(comp: SchComponent) -> str:
    return " ".join(
        s for s in (comp.part_number, comp.device_title, comp.symbol_title, comp.value, comp.description, comp.block_title)
        if s
    )


def _is_highspeed_digital_comp(comp: SchComponent) -> bool:
    blob = _comp_text(comp)
    low = blob.lower()
    if _USB_PART_RE.search(blob) or _CAN_PART_RE.search(blob) or _RS485_PART_RE.search(blob):
        return True
    return any(kw in low for kw in _HIGHSPEED_DESC_KEYWORDS)


def _is_analog_amp_comp(comp: SchComponent) -> bool:
    if _is_highspeed_digital_comp(comp):
        return False
    blob = _comp_text(comp)
    low = blob.lower()
    if _ANALOG_AMP_PART_RE.search(blob):
        return True
    return any(kw in low for kw in _ANALOG_AMP_DESC_KEYWORDS)


def _build_pcb_pin_net_lookup(pcb: PcbModel) -> tuple[dict[tuple[str, str], str], dict[str, list[tuple[str, str]]]]:
    pin_to_net: dict[tuple[str, str], str] = {}
    net_to_pins: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for comp in pcb.components.values():
        if not comp.designator:
            continue
        for pad in comp.pads:
            if pad.net_name:
                pin_to_net[(comp.designator, pad.pad_num)] = pad.net_name
                net_to_pins[pad.net_name].append((comp.designator, pad.pad_num))
    return pin_to_net, dict(net_to_pins)


def _resolve_pin_pcb_net(
    des: str,
    pnum: str,
    pin_to_pcb_net: dict[tuple[str, str], str],
    schematic: SchematicModel,
) -> str:
    pcb_net = pin_to_pcb_net.get((des, pnum), "")
    if pcb_net:
        return pcb_net
    return schematic.get_pin_net(des, pnum)


def _detect_analog_exclusions_by_rules(
    rule_pairs: list[tuple[str, str, str]],
    pcb: PcbModel,
    schematic: SchematicModel,
    net_to_pcb_pins: dict[str, list[tuple[str, str]]],
) -> list[ExcludedAnalogPair]:
    """Identify rule-matched pairs (e.g. IN+/IN-) that are actually op-amp/current-sense analog inputs."""
    excluded: list[ExcludedAnalogPair] = []
    for proto, pos_net, neg_net in rule_pairs:
        if proto in ("USB", "CAN", "RS485"):
            continue
        pos_comps = {des for des, _ in net_to_pcb_pins.get(pos_net, [])}
        neg_comps = {des for des, _ in net_to_pcb_pins.get(neg_net, [])}
        # Also include schematic-level pins in case a net exists in schematic
        for pref in schematic.get_net_pins(pos_net):
            pos_comps.add(pref.designator)
        for pref in schematic.get_net_pins(neg_net):
            neg_comps.add(pref.designator)

        shared = sorted(pos_comps & neg_comps)
        all_involved = sorted(pos_comps | neg_comps)

        # If any involved component is a high-speed digital transceiver/USB/CAN/485, never exclude
        if any(
            (sc := schematic.get_component(d)) is not None and _is_highspeed_digital_comp(sc)
            for d in all_involved
        ):
            continue

        amp_hits: list[str] = []
        for d in shared:
            sc = schematic.get_component(d)
            if sc is not None and _is_analog_amp_comp(sc):
                amp_hits.append(f"{d}({sc.display_model})")

        # Also check non-shared analog amps if both nets feed analog amplifier input pins
        if not amp_hits:
            pos_amps = [d for d in pos_comps if (sc := schematic.get_component(d)) is not None and _is_analog_amp_comp(sc)]
            neg_amps = [d for d in neg_comps if (sc := schematic.get_component(d)) is not None and _is_analog_amp_comp(sc)]
            if pos_amps and neg_amps:
                amp_hits = [
                    f"{d}({schematic.components[d].display_model})"
                    for d in sorted(set(pos_amps) | set(neg_amps))
                ]

        if amp_hits:
            excluded.append(
                ExcludedAnalogPair(
                    pos_net=pos_net,
                    neg_net=neg_net,
                    source="sch_rules",
                    reason=f"连接模拟运放/电流检测放大器 {', '.join(amp_hits)}，属于低频模拟差分输入而非高速数字差分对",
                    components=amp_hits,
                )
            )
    return excluded


def _match_pin_name_pairs(comp: SchComponent, pin_to_pcb_net: dict[tuple[str, str], str], schematic: SchematicModel) -> list[SemanticDiffPair]:
    """Detect differential pairs attached to a single component using its model & pin semantics."""
    if _is_analog_amp_comp(comp):
        return []

    blob = _comp_text(comp)
    is_usb = bool(_USB_PART_RE.search(blob))
    is_can = bool(_CAN_PART_RE.search(blob))
    is_485 = bool(_RS485_PART_RE.search(blob))
    is_mcu_usb = bool(_MCU_USB_PART_RE.search(blob))

    # Build normalized pin_name -> list of PCB net names
    by_pin_name: dict[str, list[str]] = defaultdict(list)
    for pnum, pin in comp.pins.items():
        net = _resolve_pin_pcb_net(comp.designator, pnum, pin_to_pcb_net, schematic)
        if _is_power_or_gnd_net(net):
            continue
        pname = pin.pin_name.strip().upper()
        if pname and net not in by_pin_name[pname]:
            by_pin_name[pname].append(net)

    found: list[SemanticDiffPair] = []
    seen_pairs: set[frozenset[str]] = set()

    def _add(proto: str, pnet: str, nnet: str, reason: str, conf: float = 0.95) -> None:
        if not pnet or not nnet or pnet == nnet:
            return
        if _is_power_or_gnd_net(pnet) or _is_power_or_gnd_net(nnet):
            return
        key = frozenset((pnet, nnet))
        if key in seen_pairs:
            return
        seen_pairs.add(key)
        found.append(
            SemanticDiffPair(
                protocol=proto,
                pos_net=pnet,
                neg_net=nnet,
                source="sch_rules",
                confidence=conf,
                reason=reason,
            )
        )

    # 1. USB connector / USB chip pins (including Type-C DP1/DP2 + DN1/DN2, CH340 UD+/UD-, CH334 DPx/DMx)
    if is_usb:
        usb_pos_names = ("D+", "DP", "DP1", "DP2", "UD+", "USB_D+", "USB_DP", "USBD+", "USBDP", "DP_U", "DP_IN", "HSD+")
        usb_neg_names = ("D-", "DM", "DN", "DN1", "DN2", "DM1", "DM2", "UD-", "USB_D-", "USB_DM", "USBD-", "USBDM", "DM_U", "DM_IN", "HSD-")
        # Numbered port matching first (DP1/DM1, DP1/DN1, DP2/DM2, DP2/DN2, etc.)
        for pname, pnets in by_pin_name.items():
            m = re.match(r"^(.*?)DP(\d+)$", pname)
            if m:
                prefix, idx = m.group(1), m.group(2)
                for neg_prefix in (f"{prefix}DM{idx}", f"{prefix}DN{idx}"):
                    if neg_prefix in by_pin_name:
                        _add("USB", pnets[0], by_pin_name[neg_prefix][0], f"原理图器件 {comp.designator}({comp.display_model}) USB 引脚 {pname}/{neg_prefix}")
            m2 = re.match(r"^(.*?)D\+(\d*)$", pname)
            if m2:
                cand = f"{m2.group(1)}D-{m2.group(2)}"
                if cand in by_pin_name:
                    _add("USB", pnets[0], by_pin_name[cand][0], f"原理图器件 {comp.designator}({comp.display_model}) USB 引脚 {pname}/{cand}")
        # Type-C fallback: any DP* pin paired with DN* pin on the same USB connector
        pos_all = [n for k in usb_pos_names for n in by_pin_name.get(k, [])]
        neg_all = [n for k in usb_neg_names for n in by_pin_name.get(k, [])]
        if len(set(pos_all)) == 1 and len(set(neg_all)) == 1:
            _add("USB", pos_all[0], neg_all[0], f"原理图 USB 接口/芯片 {comp.designator}({comp.display_model}) D+/D- 引脚对")

    # 2. CAN transceiver bus pins (strictly CANH/CANL, NOT single-ended TXD/RXD!)
    if is_can:
        for p_k, n_k in (("CANH", "CANL"), ("CAN_H", "CAN_L"), ("CAN+", "CAN-"), ("H", "L")):
            if p_k in by_pin_name and n_k in by_pin_name:
                _add("CAN", by_pin_name[p_k][0], by_pin_name[n_k][0], f"原理图 CAN 收发器 {comp.designator}({comp.display_model}) 总线引脚 {p_k}/{n_k}")

    # 3. RS485 transceiver bus pins (strictly A/B or Y/Z, NOT single-ended RO/DI/RE/DE!)
    if is_485:
        for p_k, n_k in (("A", "B"), ("485_A", "485_B"), ("RS485_A", "RS485_B"), ("D+", "D-"), ("Y", "Z"), ("A/Y", "B/Z")):
            if p_k in by_pin_name and n_k in by_pin_name:
                _add("RS485", by_pin_name[p_k][0], by_pin_name[n_k][0], f"原理图 RS485 收发器 {comp.designator}({comp.display_model}) 总线引脚 {p_k}/{n_k}")

    # 4. MCU dedicated USB pins (STM32/GD32 PA12=USB_DP, PA11=USB_DM) if explicitly named USB in pin name
    if is_mcu_usb:
        dp_net = ""
        dm_net = ""
        for pname, pnets in by_pin_name.items():
            if any(tok in pname for tok in ("USB_DP", "OTG_FS_DP", "OTG_HS_DP", "USBDP")):
                dp_net = pnets[0]
            elif any(tok in pname for tok in ("USB_DM", "OTG_FS_DM", "OTG_HS_DM", "USBDM")):
                dm_net = pnets[0]
        if dp_net and dm_net:
            _add("USB", dp_net, dm_net, f"原理图 MCU {comp.designator}({comp.display_model}) USB D+/D- 引脚")

    # 5. Generic digital IC/PHY pin-name pairs (TX+/TX-, RX+/RX-, TD+/TD-, RD+/RD-, CANH/CANL, USB_DP/USB_DM, LVDS/HDMI/MIPI)
    generic_pin_suffixes = (
        ("USB", "USB_DP", "USB_DM"),
        ("USB", "USB_D+", "USB_D-"),
        ("USB", "UD+", "UD-"),
        ("CAN", "CANH", "CANL"),
        ("CAN", "CAN_H", "CAN_L"),
        ("RS485", "485_A", "485_B"),
        ("RS485", "RS485_A", "RS485_B"),
        ("ETH", "TX+", "TX-"),
        ("ETH", "RX+", "RX-"),
        ("ETH", "TD+", "TD-"),
        ("ETH", "RD+", "RD-"),
        ("ETH", "TXP", "TXN"),
        ("ETH", "RXP", "RXN"),
        ("HIGH_SPEED", "_P", "_N"),
    )
    for pname, pnets in by_pin_name.items():
        for proto, psuf, nsuf in generic_pin_suffixes:
            if pname.endswith(psuf):
                prefix = pname[: len(pname) - len(psuf)]
                if psuf in ("_P",) and not prefix:
                    continue
                # Skip single-pin power/analog labels like VIN_P / VREF_P
                if proto == "HIGH_SPEED" and prefix in ("V", "VIN", "VREF", "AIN", "IN", "OP", "AMP", "OUT"):
                    continue
                cand = prefix + nsuf
                if cand in by_pin_name:
                    _add(
                        proto,
                        pnets[0],
                        by_pin_name[cand][0],
                        f"原理图器件 {comp.designator}({comp.display_model}) 差分引脚 {pname}/{cand}",
                        conf=0.92,
                    )

    return found


def _expand_through_series_resistors(
    pairs: list[SemanticDiffPair],
    pcb: PcbModel,
    schematic: SchematicModel,
    pin_to_pcb_net: dict[tuple[str, str], str],
    net_to_pcb_pins: dict[str, list[tuple[str, str]]],
) -> list[SemanticDiffPair]:
    """If a diff pair passes through matched 2-pin series resistors (e.g. 22Ω USB damping), include the far side too."""
    extras: list[SemanticDiffPair] = []
    known = {frozenset((p.pos_net, p.neg_net)) for p in pairs}

    def _series_resistor_other_net(net: str) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for des, pnum in net_to_pcb_pins.get(net, []):
            if not des.upper().startswith("R"):
                continue
            comp = pcb.components.get(des) or next((c for c in pcb.components.values() if c.designator == des), None)
            if comp is None or len(comp.pads) != 2:
                continue
            # Check if it's a low-ohm series resistor (avoid pull-up/pull-down/shunt > 200 ohm if value known)
            sc = schematic.get_component(des)
            val_txt = (sc.value or sc.display_model) if sc else ""
            if re.search(r"\b\d+(?:\.\d+)?\s*[kKmM]", val_txt):
                continue
            other_pads = [p for p in comp.pads if p.pad_num != pnum]
            if other_pads and not _is_power_or_gnd_net(other_pads[0].net_name):
                out.append((des, other_pads[0].net_name))
        return out

    for pair in pairs:
        pos_hops = _series_resistor_other_net(pair.pos_net)
        neg_hops = _series_resistor_other_net(pair.neg_net)
        if len(pos_hops) == 1 and len(neg_hops) == 1:
            r_pos, next_pos = pos_hops[0]
            r_neg, next_neg = neg_hops[0]
            if r_pos != r_neg and next_pos != next_neg and frozenset((next_pos, next_neg)) not in known:
                known.add(frozenset((next_pos, next_neg)))
                extras.append(
                    SemanticDiffPair(
                        protocol=pair.protocol,
                        pos_net=next_pos,
                        neg_net=next_neg,
                        source=pair.source,
                        confidence=max(0.85, pair.confidence - 0.05),
                        reason=f"经串联匹配电阻 {r_pos}/{r_neg} 与 {pair.pos_net}/{pair.neg_net} ({pair.protocol}) 相连的隐藏差分段",
                    )
                )
    return extras


def _build_diff_llm_context_with_budget(
    pcb: PcbModel,
    schematic: SchematicModel,
    rule_pairs: list[tuple[str, str, str]],
    pin_to_pcb_net: dict[tuple[str, str], str],
    *,
    max_components: int = 24,
    max_pins_per_comp: int = 32,
    max_nets: int = 160,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build a priority-budgeted schematic summary for LLM implicit diff-pair reasoning."""
    rule_nets = {n for _, p, q in rule_pairs for n in (p, q) if n}
    active_comps: list[dict[str, Any]] = []
    comp_scores: dict[str, int] = {}
    dropped_pins_total = 0

    for des in sorted(schematic.components):
        comp = schematic.components[des]
        # Include ICs, connectors, transceivers, headers — skip passive R/C/L/LED/D/SW/SCREW
        if re.match(r"^(?:C|R|L|FB|LED|D|Q|SW|SCREW|FID|TP|MH)\d+", des, re.I):
            continue
        pin_rows = []
        for pnum, pin in sorted(comp.pins.items(), key=lambda kv: (int(kv[0]) if kv[0].isdigit() else 9999, kv[0])):
            net = _resolve_pin_pcb_net(des, pnum, pin_to_pcb_net, schematic)
            if _is_power_or_gnd_net(net):
                continue
            pin_rows.append({"pin": pnum, "name": pin.pin_name, "net": net})
        if not pin_rows:
            continue
        kept_pins, dropped_pins = select_priority_pins(
            pin_rows, max_pins=max_pins_per_comp, priority_nets=rule_nets
        )
        dropped_pins_total += dropped_pins
        score = score_component_text(comp.display_model, comp.description, comp.block_title)
        if _is_highspeed_digital_comp(comp) or _MCU_USB_PART_RE.search(_comp_text(comp)):
            score += 3
        if any(r.get("net") in rule_nets for r in kept_pins):
            score += 2
        comp_scores[des] = score
        active_comps.append(
            {
                "designator": des,
                "model": comp.display_model,
                "description": comp.description[:120],
                "block": comp.block_title,
                "pins": kept_pins,
            }
        )

    kept_comps, dropped_comps = budget_list(
        active_comps,
        max_items=max_components,
        score_fn=lambda item: comp_scores.get(str(item.get("designator") or ""), 1),
    )
    referenced_nets = {
        str(p.get("net") or "")
        for c in kept_comps
        for p in c.get("pins") or []
        if p.get("net")
    } | rule_nets
    all_sig_nets = [n for n in pcb.nets if not _is_power_or_gnd_net(n)]
    kept_nets, dropped_nets = budget_nets(
        all_sig_nets, priority_nets=referenced_nets, max_nets=max_nets
    )
    budget_meta = {
        "kept_components": len(kept_comps),
        "dropped_components": dropped_comps,
        "dropped_pins": dropped_pins_total,
        "kept_nets": len(kept_nets),
        "dropped_nets": dropped_nets,
        "truncated": bool(dropped_comps or dropped_pins_total or dropped_nets),
    }
    ctx = {
        "pcb_nets": kept_nets,
        "rule_detected_pairs": [{"protocol": pr, "pos_net": p, "neg_net": n} for pr, p, n in rule_pairs],
        "active_components": kept_comps,
    }
    return ctx, budget_meta


def _build_diff_llm_context(
    pcb: PcbModel,
    schematic: SchematicModel,
    rule_pairs: list[tuple[str, str, str]],
    pin_to_pcb_net: dict[tuple[str, str], str],
) -> dict[str, Any]:
    """Build a concise, priority-budgeted schematic summary for LLM implicit diff-pair reasoning."""
    ctx, _budget = _build_diff_llm_context_with_budget(pcb, schematic, rule_pairs, pin_to_pcb_net)
    return ctx


def _shared_pin_evidence(schematic, net_to_pcb_pins, pos_net, neg_net):
    pos = {(d, p) for d, p in net_to_pcb_pins.get(pos_net, [])}
    neg = {(d, p) for d, p in net_to_pcb_pins.get(neg_net, [])}
    shared = sorted({d for d, _ in pos} & {d for d, _ in neg})
    rows = []
    for des in shared:
        comp = schematic.components.get(des)
        if comp is None:
            continue
        pos_pins = [(p, comp.pins[p].pin_name if p in comp.pins else "") for d, p in pos if d == des]
        neg_pins = [(p, comp.pins[p].pin_name if p in comp.pins else "") for d, p in neg if d == des]
        rows.append({"designator": des, "model": comp.display_model,
                     "description": comp.description, "pos_pins": pos_pins,
                     "neg_pins": neg_pins})
    return rows


def _llm_pair_evidence(schematic, net_to_pcb_pins, pos_net, neg_net, protocol):
    rows = _shared_pin_evidence(schematic, net_to_pcb_pins, pos_net, neg_net)
    for row in rows:
        text = f"{row['model']} {row['description']}".lower()
        pin_names = [n.upper() for _, n in row["pos_pins"] + row["neg_pins"]]
        complementary = any(
            (a.endswith(("+", "_P", "P", "H", "A")) and b.endswith(("-", "_N", "N", "L", "B")))
            or (b.endswith(("+", "_P", "P", "H", "A")) and a.endswith(("-", "_N", "N", "L", "B")))
            for a in pin_names for b in pin_names if a != b
        )
        adjacent = any(
            p.isdigit() and q.isdigit() and abs(int(p) - int(q)) == 1
            for p, _ in row["pos_pins"] for q, _ in row["neg_pins"]
        )
        highspeed = protocol in _ALLOWED_PROTOCOLS and any(
            kw in text for kw in ("high-speed", "high speed", "高速", "lvds", "usb", "can", "rs485", "ethernet", "serdes")
        )
        if complementary or (adjacent and highspeed):
            return row
    return None


def _llm_analog_exclusion_evidence(schematic, net_to_pcb_pins, pos_net, neg_net):
    for row in _shared_pin_evidence(schematic, net_to_pcb_pins, pos_net, neg_net):
        text = f"{row['model']} {row['description']}"
        pin_names = {n.upper() for _, n in row["pos_pins"] + row["neg_pins"]}
        if (_ANALOG_AMP_PART_RE.search(text)
                or any(kw in text.lower() for kw in _ANALOG_AMP_DESC_KEYWORDS)
                or {"IN+", "IN-"} <= pin_names):
            return row
    return None


def infer_semantic_diff_pairs(
    pcb: PcbModel,
    schematic: SchematicModel | None,
    rule_pairs: list[tuple[str, str, str]],
    *,
    endpoint: ModelEndpoint | None = None,
    timeout: int = 35,
) -> DiffPairSemanticResult:
    """Identify hidden implicit differential pairs and analog op-amp false positives.

    Combines deterministic `.esch2` component/pin semantics with optional LLM reasoning
    (with strict zero-hallucination net validation and automatic offline fallback).
    """
    if schematic is None:
        return DiffPairSemanticResult(source="rules")

    pin_to_pcb_net, net_to_pcb_pins = _build_pcb_pin_net_lookup(pcb)
    valid_pcb_nets = set(pcb.nets)

    # 1. Deterministic analog op-amp exclusion
    excluded = _detect_analog_exclusions_by_rules(rule_pairs, pcb, schematic, net_to_pcb_pins)
    excluded_keys = {frozenset((e.pos_net, e.neg_net)) for e in excluded}

    # 2. Deterministic implicit diff-pair discovery from .esch2 component & pin semantics
    rule_keys = {frozenset((p, n)) for _, p, n in rule_pairs}
    discovered: list[SemanticDiffPair] = []
    seen_keys: set[frozenset[str]] = set()
    for des in sorted(schematic.components):
        comp = schematic.components[des]
        for pair in _match_pin_name_pairs(comp, pin_to_pcb_net, schematic):
            if pair.pos_net not in valid_pcb_nets or pair.neg_net not in valid_pcb_nets:
                continue
            key = frozenset((pair.pos_net, pair.neg_net))
            if key in seen_keys or key in excluded_keys:
                continue
            seen_keys.add(key)
            discovered.append(pair)

    # Trace matched series resistors (e.g. 22R USB damping resistors)
    for hop_pair in _expand_through_series_resistors(discovered, pcb, schematic, pin_to_pcb_net, net_to_pcb_pins):
        key = frozenset((hop_pair.pos_net, hop_pair.neg_net))
        if hop_pair.pos_net in valid_pcb_nets and hop_pair.neg_net in valid_pcb_nets and key not in seen_keys:
            seen_keys.add(key)
            discovered.append(hop_pair)

    # Filter out pairs already detected by naming rules
    implicit_pairs = [p for p in discovered if frozenset((p.pos_net, p.neg_net)) not in rule_keys]

    source = "sch_rules"
    llm_status = LLM_STATUS_OFFLINE_RULES
    context_budget: dict[str, Any] = {}
    notices: list[str] = []
    adjudications: list[dict[str, Any]] = []

    # 3. Optional LLM semantic enhancement
    if endpoint is not None:
        if not is_endpoint_configured(endpoint):
            llm_status = LLM_STATUS_SKIPPED_UNCONFIGURED
            notices.append(f"未配置 {endpoint.vendor}（{endpoint.api_key_env}），M4 隐式差分对识别已自动回退至离线原理图规则引擎。")
        else:
            ctx, context_budget = _build_diff_llm_context_with_budget(pcb, schematic, rule_pairs, pin_to_pcb_net)
            if context_budget.get("truncated"):
                notices.append(
                    f"M4 LLM 上下文按优先级裁剪：保留 {context_budget['kept_components']} 器件/"
                    f"{context_budget['kept_nets']} 网络（省略 {context_budget['dropped_components']} 器件、"
                    f"{context_budget['dropped_pins']} 低优先引脚、{context_budget['dropped_nets']} 网络）。"
                )
            sys_prompt = (
                "你是资深高速 PCB 硬件工程师。根据真实原理图器件型号、引脚名和网络映射，完成两件事：\n"
                "1. 识别隐式命名（如 PA11/PA12、NET_1/NET_2、$1N1/$1N2 等）的真正高速/总线差分对（USB、CANH/CANL、RS485 A/B、ETH、LVDS、HDMI、MIPI）；注意不要把 CAN_TX/CAN_RX 或 UART_TX/RX 或 I2C SCL/SDA 当成差分对！\n"
                "2. 检查 rule_detected_pairs 中是否有误判为高速差分对的模拟运放/电流检测输入对（如 INA199/LM324/LMV321 的 IN+/IN-），若有则放入 exclude_analog_pairs。\n"
                "严禁编造不在 pcb_nets 中的网络名！严格仅输出 JSON 对象：\n"
                '{"implicit_pairs":[{"protocol":"USB","pos_net":"...","neg_net":"...","confidence":0.95,"reason":"..."}],'
                '"exclude_analog_pairs":[{"pos_net":"...","neg_net":"...","reason":"..."}]}'
            )
            user_prompt = json.dumps(ctx, ensure_ascii=False)
            try:
                res = call_chat_completion(endpoint, sys_prompt, user_prompt, temperature=0.05, timeout=timeout)
                parsed = extract_json_object(str(res.get("content") or ""))
                if parsed is not None:
                    source = endpoint.vendor
                    llm_status = (
                        LLM_STATUS_SUCCEEDED_PARTIAL if context_budget.get("truncated") else LLM_STATUS_SUCCEEDED
                    )
                    # Process LLM analog exclusions with strict guardrails
                    for item in parsed.get("exclude_analog_pairs") or []:
                        if not isinstance(item, dict):
                            continue
                        pnet = str(item.get("pos_net") or "").strip()
                        nnet = str(item.get("neg_net") or "").strip()
                        key = frozenset((pnet, nnet))
                        if pnet in valid_pcb_nets and nnet in valid_pcb_nets and pnet != nnet and key not in excluded_keys:
                            # Never let LLM exclude confirmed USB/CAN/RS485 pairs
                            if any(frozenset((rp, rn)) == key and rpr in ("USB", "CAN", "RS485") for rpr, rp, rn in rule_pairs):
                                adjudications.append({"kind": "exclude_analog_pair", "pos_net": pnet, "neg_net": nnet,
                                    "source": endpoint.vendor, "model": endpoint.model,
                                    "decision": "rejected", "alert_class": "D",
                                    "reason": "与确定性 USB/CAN/RS485 规则冲突，规则优先"})
                                continue
                            evidence_row = _llm_analog_exclusion_evidence(schematic, net_to_pcb_pins, pnet, nnet)
                            if evidence_row is None:
                                adjudications.append({"kind": "exclude_analog_pair", "pos_net": pnet, "neg_net": nnet,
                                    "source": endpoint.vendor, "model": endpoint.model,
                                    "decision": "candidate", "alert_class": "D",
                                    "confidence_level": "unknown",
                                    "reason": "缺少确定性模拟器件/引脚证据，未删除规则风险"})
                                continue
                            adjudications.append({"kind": "exclude_analog_pair", "pos_net": pnet, "neg_net": nnet,
                                "source": endpoint.vendor, "model": endpoint.model,
                                "decision": "accepted", "alert_class": "B",
                                "confidence_level": "medium", "evidence": evidence_row,
                                "reason": "模拟器件/引脚证据通过确定性门"})
                            excluded_keys.add(key)
                            excluded.append(
                                ExcludedAnalogPair(
                                    pos_net=pnet,
                                    neg_net=nnet,
                                    source=endpoint.vendor,
                                    reason=str(item.get("reason") or "大模型语义判定为低频模拟差分输入对"),
                                )
                            )
                    # Process LLM implicit pairs with strict guardrails
                    existing_implicit = {frozenset((p.pos_net, p.neg_net)) for p in implicit_pairs}
                    for item in parsed.get("implicit_pairs") or []:
                        if not isinstance(item, dict):
                            continue
                        proto = str(item.get("protocol") or "HIGH_SPEED").strip().upper()
                        if proto not in _ALLOWED_PROTOCOLS:
                            proto = "HIGH_SPEED"
                        pnet = str(item.get("pos_net") or "").strip()
                        nnet = str(item.get("neg_net") or "").strip()
                        key = frozenset((pnet, nnet))
                        if (
                            pnet in valid_pcb_nets
                            and nnet in valid_pcb_nets
                            and pnet != nnet
                            and not _is_power_or_gnd_net(pnet)
                            and not _is_power_or_gnd_net(nnet)
                            and key not in rule_keys
                            and key not in existing_implicit
                            and key not in excluded_keys
                        ):
                            evidence_row = _llm_pair_evidence(
                                schematic, net_to_pcb_pins, pnet, nnet, proto)
                            if evidence_row is None:
                                adjudications.append({"kind": "implicit_pair", "protocol": proto,
                                    "pos_net": pnet, "neg_net": nnet,
                                    "source": endpoint.vendor, "model": endpoint.model,
                                    "decision": "candidate", "alert_class": "D",
                                    "confidence_level": "unknown",
                                    "llm_self_reported_confidence_ignored": item.get("confidence"),
                                    "reason": "网络存在但缺少同器件互补引脚/高速器件证据，未进入确定性集合"})
                                continue
                            existing_implicit.add(key)
                            adjudications.append({"kind": "implicit_pair", "protocol": proto,
                                "pos_net": pnet, "neg_net": nnet,
                                "source": endpoint.vendor, "model": endpoint.model,
                                "decision": "accepted", "alert_class": "B",
                                "confidence_level": "medium", "evidence": evidence_row,
                                "llm_self_reported_confidence_ignored": item.get("confidence"),
                                "reason": "同器件引脚与高速语义证据通过确定性门"})
                            implicit_pairs.append(
                                SemanticDiffPair(
                                    protocol=proto,
                                    pos_net=pnet,
                                    neg_net=nnet,
                                    source=endpoint.vendor,
                                    confidence=0.75,
                                    reason=str(item.get("reason") or f"{endpoint.vendor} 语义识别为 {proto} 隐式差分对"),
                                    confidence_level="medium",
                                    confidence_basis="LLM 候选 + 同器件引脚/高速器件确定性证据；自报分数已忽略",
                                )
                            )
                        else:
                            adjudications.append({"kind": "implicit_pair", "protocol": proto,
                                "pos_net": pnet, "neg_net": nnet,
                                "source": endpoint.vendor, "model": endpoint.model,
                                "decision": "rejected", "alert_class": "D",
                                "confidence_level": "unknown",
                                "reason": "对象不存在、为电源/地网、重复或与确定性排除冲突"})
                else:
                    llm_status = LLM_STATUS_FALLBACK_RULES
                    notices.append(f"{endpoint.vendor} 返回内容无法解析为 JSON，已自动保留离线原理图规则结果。")
            except Exception as exc:
                llm_status = LLM_STATUS_FALLBACK_RULES
                notices.append(f"{endpoint.vendor} 语义调用失败，已自动回退至离线原理图规则：{exc}")

    return DiffPairSemanticResult(
        implicit_pairs=implicit_pairs,
        excluded_analog_pairs=excluded,
        source=source,
        notices=notices,
        adjudications=adjudications,
        llm_status=llm_status,
        context_budget=context_budget,
    )
