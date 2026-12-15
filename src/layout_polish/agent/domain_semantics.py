"""AI + deterministic power-module & functional-domain semantic enrichment for M5.

Strictly adheres to ADR-001 & ADR-009:
- Deterministic `.esch2` + PCB pad/inductor rules provide full offline capability.
- Optional LLM labels are compared with rule evidence for review only.
  They cannot reclassify a net or component used by the M5 measurements.
- Never computes or fabricates 2D coverage/distance numbers; all geometric math stays
  in `checkers/power_plane.py` & `checkers/copper_index.py`.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from typing import Any

from layout_polish.agent.context_budget import (
    LLM_STATUS_FALLBACK_RULES,
    LLM_STATUS_OFFLINE_RULES,
    LLM_STATUS_SKIPPED_UNCONFIGURED,
    LLM_STATUS_SUCCEEDED,
    LLM_STATUS_SUCCEEDED_PARTIAL,
    budget_list,
    score_component_text,
)
from layout_polish.agent.llm_client import (
    ModelEndpoint,
    call_chat_completion,
    is_endpoint_configured,
)
from layout_polish.agent.semantic import (
    _ANALOG_AMP_DESC_KEYWORDS,
    _ANALOG_AMP_PART_RE,
    extract_json_object,
)
from layout_polish.checkers.power_graph import GND_NET_RE, MIL_TO_MM, POWER_NET_RE
from layout_polish.checkers.recognition import build_recognition_coverage, is_dnp
from layout_polish.parser.eprj3_loader import ComponentItem, PcbModel
from layout_polish.parser.esch2_loader import SchComponent, SchematicModel

_DCDC_PART_RE = re.compile(
    r"(?:^|[^A-Z0-9])("
    r"SY8\d{3}|MT3608\w*|MP1[456]\d\d|MP2[1234]\d\d|TPS5[46]\d+|TPS6[123]\d+|"
    r"LM25[79]6|XL[1246]\d{3}|SX1308|ETA\d{4}|RY\d{4}|JW5\d{3}|TMI\d{4}|"
    r"SGM6\d{3}|RT8\d{3}|AOZ12\d\d|FP629\d|B628\d|LTC3\d{3}|MAX17\d+|LM2575|"
    r"MC34063|EG11\d\d|ME31\d\d|HX1\d{3}|AX3\d{3}|LM51\d\d|LM50\d\d"
    r")",
    re.I,
)
_LDO_PART_RE = re.compile(
    r"(?:^|[^A-Z0-9])("
    r"TLV7\d{3}|LP5907|LP2985|AMS1117|LM1117|XC6206|XC6220|ME6210|ME6211|ME6206|"
    r"RT9013|RT9193|AP2112|SPX3819|HT7[35]\d\d|SGM2[02]\d\d|LD1117|NCP1117|"
    r"AZ1117|TPS7\d{3}|MIC52\d\d|LM78\d\d|78L\d\d|LM317|MCP170\d|HT7333|CJ78\d\d"
    r")",
    re.I,
)
_REGULATOR_EXCLUDE_RE = re.compile(
    r"(?:CH21[37]\w*|SY6280|TPS20\d\d|CH34\d\w*|CH33\d\w*|GL823\w*|STM32\w*|GD32\w*|"
    r"SN74\w*|74HC\w*|74LVC\w*|CD74\w*|TPS229\w*|AP228\w*|RT974\w*)",
    re.I,
)
_DCDC_DESC_KW = ("降压型", "升压型", "升降压", "dc-dc", "dcdc", "buck", "boost", "开关稳压", "switching regulator")
_LDO_DESC_KW = ("psrr", "电源纹波抑制比", "ldo", "线性稳压", "低压差稳压")

_ANALOG_IC_EXTRA_RE = re.compile(
    r"(?:^|[^A-Z0-9])(GP8[24]\d\d|ADS1[012]\d\d|MCP3\d{3}|MCP4\d{3}|DAC\d{3,4}|"
    r"ADC\d{3,4}|REF\d{4}|TL431|LM4040|AD7\d{3}|AD8\d{3}|INA\d{3}|MAX4\d{3})",
    re.I,
)
_ANALOG_DESC_EXTRA_KW = ("分辨率(位)", "dac", "adc", "基准电压", "voltage reference", "电流输出", "电压采集")
_ANALOG_BLOCK_RE = re.compile(r"(模拟|采集|运放|电流输出|电压采集|传感器|afe|adc|dac|analog|audio|sensor)", re.I)
_DIGITAL_BUS_NET_RE = re.compile(
    r"^(?:USB|DP\d*|DM\d*|SCL|SDA|I2C|SPI|SCK|MISO|MOSI|NSS|CS|UART|TXD?|RXD?|"
    r"SWDIO|SWCLK|JTAG|NRST|BOOT\d*|PA\d+|PB\d+|PC\d+|PD\d+|PE\d+|PF\d+|GPIO\d*|"
    r"\w+_SCL|\w+_SDA|\w+_UART\w*|\w+_BOOT\w*|\w+_RST\w*|\w+_EN|KEY\d*|LED\d*|EN\d*|OVCUR)",
    re.I,
)
_NON_ANALOG_POWER_NET_RE = re.compile(
    r"^(?:VBUS\d*|VIN\d*|VBAT\d*|VSYS\d*|VOUT\d*|\+?\d+V\d*)$", re.I)
_CLOCK_NET_RE = re.compile(r"^(?:OSC_?IN|OSC_?OUT|XTAL\w*|MCLK|BCLK|LRCLK|SWCLK|SD_?SCK|SD_?CLK|XO|XI|\w*CLK\d*)$", re.I)

_ALLOWED_DOMAINS = {"POWER_SWITCHING", "POWER_LINEAR", "ANALOG", "DIGITAL", "INTERFACE"}


@dataclass
class PowerModuleCandidate:
    designator: str
    model: str
    module_type: str  # "DCDC" | "LDO"
    topology: str     # "BUCK" | "BOOST" | "BUCK_BOOST" | "LINEAR"
    inductor: str | None = None
    catch_diode: str | None = None
    sw_net: str = ""
    vin_net: str = ""
    vout_net: str = ""
    gnd_net: str = ""
    fb_net: str = ""
    input_caps: list[str] = field(default_factory=list)
    output_caps: list[str] = field(default_factory=list)
    thermal_pad_nums: list[str] = field(default_factory=list)
    source: str = "rules"
    reason: str = ""
    confidence_level: str = "medium"
    confidence_basis: str = "模型/描述/拓扑确定性识别"
    # "confirmed" needs independent evidence (model/description/SW pin
    # semantics); topology-only DCDC guesses stay "unconfirmed" (UNKNOWN)
    # and must not run the full power-module audit (connector U3 defect).
    classification: str = "confirmed"
    classification_evidence: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "designator": self.designator,
            "model": self.model,
            "module_type": self.module_type,
            "topology": self.topology,
            "inductor": self.inductor,
            "catch_diode": self.catch_diode,
            "sw_net": self.sw_net,
            "vin_net": self.vin_net,
            "vout_net": self.vout_net,
            "gnd_net": self.gnd_net,
            "fb_net": self.fb_net,
            "input_caps": list(self.input_caps),
            "output_caps": list(self.output_caps),
            "thermal_pad_nums": list(self.thermal_pad_nums),
            "source": self.source,
            "reason": self.reason,
            "confidence_level": self.confidence_level,
            "confidence_basis": self.confidence_basis,
        }


@dataclass
class DomainSemanticsResult:
    power_modules: list[PowerModuleCandidate] = field(default_factory=list)
    component_domains: dict[str, str] = field(default_factory=dict)
    analog_nets: set[str] = field(default_factory=set)
    switching_nets: set[str] = field(default_factory=set)
    clock_nets: set[str] = field(default_factory=set)
    source: str = "rules"
    notices: list[str] = field(default_factory=list)
    adjudications: list[dict[str, Any]] = field(default_factory=list)
    recognition_coverage: dict[str, Any] = field(default_factory=dict)
    llm_status: str = LLM_STATUS_OFFLINE_RULES
    context_budget: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out = {
            "source": self.source,
            "llm_status": self.llm_status,
            "power_modules": [m.to_dict() for m in self.power_modules],
            "component_domains": dict(self.component_domains),
            "analog_nets": sorted(self.analog_nets),
            "switching_nets": sorted(self.switching_nets),
            "clock_nets": sorted(self.clock_nets),
            "notices": list(self.notices),
            "adjudications": list(self.adjudications),
            "recognition_coverage": dict(self.recognition_coverage),
        }
        if self.context_budget:
            out["context_budget"] = dict(self.context_budget)
        return out


def _comp_blob(pcb_comp: ComponentItem, sc: SchComponent | None) -> tuple[str, str, str]:
    """Return `(model_name, full_text_blob, block_title)`."""
    attr_parts = [
        str(pcb_comp.attrs.get(k) or "")
        for k in ("Manufacturer Part", "Name", "Value", "Description", "Comment")
    ]
    if sc is not None:
        model = sc.display_model
        parts = [sc.part_number, sc.device_title, sc.symbol_title, sc.value, sc.description, sc.block_title] + attr_parts
        block = sc.block_title
    else:
        model = next((p.strip() for p in attr_parts if p.strip()), pcb_comp.designator)
        parts = attr_parts
        block = ""
    return model, " ".join(p for p in parts if p).strip(), block


def _pin_name_for_pad(sc: SchComponent | None, pad_num: str) -> str:
    if sc is None:
        return ""
    pin = sc.pins.get(pad_num)
    return pin.pin_name.strip() if pin is not None else ""


def _thermal_pad_nums(pcb_comp: ComponentItem, sc: SchComponent | None) -> list[str]:
    areas = sorted(p.width * p.height for p in pcb_comp.pads if p.width > 0 and p.height > 0)
    med_area = areas[len(areas) // 2] if areas else 0.0
    out: list[str] = []
    for pad in pcb_comp.pads:
        pname = _pin_name_for_pad(sc, pad.pad_num).upper()
        is_gnd = bool(GND_NET_RE.match(pad.net_name))
        if pname in {"EP", "EPAD", "PAD", "EXP", "THERMAL", "TH", "HEAT", "SLUG"}:
            out.append(pad.pad_num)
        elif is_gnd and med_area > 0 and (pad.width * pad.height) >= med_area * 2.8:
            out.append(pad.pad_num)
    return out


def _cap_nets(comp: ComponentItem) -> tuple[str, str] | None:
    if not comp.designator.upper().startswith("C") or len(comp.pads) != 2:
        return None
    nets = [p.net_name for p in comp.pads]
    gnds = [n for n in nets if GND_NET_RE.match(n)]
    others = [n for n in nets if n and not GND_NET_RE.match(n)]
    if len(gnds) == 1 and len(others) == 1:
        return others[0], gnds[0]
    return None


def _find_associated_caps(
    target_net: str,
    anchor_pts: list[tuple[float, float]],
    target_block: str,
    comp_by_des: dict[str, ComponentItem],
    schematic: SchematicModel | None,
    *,
    max_dist_mm: float,
) -> list[str]:
    if not target_net or not anchor_pts:
        return []
    same_block: list[tuple[float, str]] = []
    nearby: list[tuple[float, str]] = []
    for des, comp in comp_by_des.items():
        if is_dnp(comp, schematic.get_component(des) if schematic else None):
            continue  # DNP cap is not return/decoupling evidence
        pair = _cap_nets(comp)
        if pair is None or pair[0] != target_net:
            continue
        d_mm = min(math.hypot(comp.x - ax, comp.y - ay) for ax, ay in anchor_pts) * MIL_TO_MM
        sc = schematic.get_component(des) if schematic else None
        c_block = sc.block_title if sc else ""
        if target_block and c_block == target_block and d_mm <= 30.0:
            same_block.append((d_mm, des))
        elif d_mm <= max_dist_mm:
            nearby.append((d_mm, des))
    chosen = same_block if same_block else nearby
    chosen.sort()
    return [des for _, des in chosen]


def _detect_power_modules(
    pcb: PcbModel,
    schematic: SchematicModel | None,
    comp_by_des: dict[str, ComponentItem],
) -> list[PowerModuleCandidate]:
    inductors = [
        c for d, c in comp_by_des.items()
        if re.match(r"^L\d", d, re.I) and len(c.pads) == 2
    ]
    diodes = [
        c for d, c in comp_by_des.items()
        if re.match(r"^D\d", d, re.I) and len(c.pads) == 2
    ]
    inductor_by_net: dict[str, list[ComponentItem]] = {}
    for ind in inductors:
        for p in ind.pads:
            if p.net_name and not GND_NET_RE.match(p.net_name):
                inductor_by_net.setdefault(p.net_name, []).append(ind)

    modules: list[PowerModuleCandidate] = []
    for des in sorted(comp_by_des):
        if not re.match(r"^(?:U|IC|VR|REG|PS|LDO)\d", des, re.I):
            continue
        comp = comp_by_des[des]
        if len(comp.pads) < 3 or len(comp.pads) > 16:
            continue
        sc = schematic.get_component(des) if schematic else None
        model, blob, block = _comp_blob(comp, sc)
        if _REGULATOR_EXCLUDE_RE.search(blob) or "负载开关" in blob or "逻辑门" in blob:
            continue
        if re.search(r"(connector|socket|header|receptacle|连接器|插座|排针|端子)", blob, re.I):
            continue  # connector masquerading as U/IC: coverage D, not a module

        low = blob.lower()
        # Gather pin semantics
        sw_net = ""
        vin_net = ""
        vout_net = ""
        gnd_net = ""
        fb_net = ""
        for pad in comp.pads:
            pname = _pin_name_for_pad(sc, pad.pad_num).upper()
            pnet = pad.net_name
            if not gnd_net and (GND_NET_RE.match(pnet) or pname in {"GND", "PGND", "AGND", "VSS", "EP", "EPAD"}):
                if GND_NET_RE.match(pnet):
                    gnd_net = pnet
            if pname in {"SW", "LX", "PH", "PHASE"} and pnet and not GND_NET_RE.match(pnet):
                sw_net = pnet
            elif pname in {"IN", "VIN", "PVIN", "VCC", "VDD"} and pnet and not GND_NET_RE.match(pnet):
                vin_net = pnet
            elif pname in {"OUT", "VOUT", "VO", "OUTPUT"} and pnet and not GND_NET_RE.match(pnet):
                vout_net = pnet
            elif pname in {"FB", "VFB", "ADJ", "SENSE"} and pnet:
                fb_net = pnet

        sw_from_pin_name = bool(sw_net)
        # Fallback inductor linkage on any non-power/non-GND pad (handles missing schematic)
        if not sw_net:
            for pad in comp.pads:
                if pad.net_name and not GND_NET_RE.match(pad.net_name) and not POWER_NET_RE.match(pad.net_name):
                    if pad.net_name in inductor_by_net:
                        sw_net = pad.net_name
                        break

        linked_ind = inductor_by_net.get(sw_net, [None])[0] if sw_net else None
        is_dcdc_sig = bool(_DCDC_PART_RE.search(blob)) or any(k in low for k in _DCDC_DESC_KW)
        is_ldo_sig = (
            bool(_LDO_PART_RE.search(blob))
            or any(k in low for k in _LDO_DESC_KW)
            or bool(re.match(r"^LDO\d+", des, re.I))
        )

        if linked_ind is not None and (is_dcdc_sig or not is_ldo_sig):
            module_type = "DCDC"
        elif is_dcdc_sig and not is_ldo_sig:
            module_type = "DCDC"
        elif is_ldo_sig:
            module_type = "LDO"
        else:
            continue

        if not gnd_net:
            for pad in comp.pads:
                if GND_NET_RE.match(pad.net_name):
                    gnd_net = pad.net_name
                    break

        if not vin_net:
            for pad in comp.pads:
                if pad.net_name and pad.net_name not in (gnd_net, sw_net, fb_net, vout_net) and POWER_NET_RE.match(pad.net_name):
                    vin_net = pad.net_name
                    break

        ind_des: str | None = linked_ind.designator if linked_ind else None
        diode_des: str | None = None
        topology = "LINEAR"
        anchor_pts: list[tuple[float, float]] = [(comp.x, comp.y)]

        if module_type == "DCDC":
            if linked_ind is not None:
                anchor_pts.append((linked_ind.x, linked_ind.y))
                ind_other = next((p.net_name for p in linked_ind.pads if p.net_name and p.net_name != sw_net), "")
                # Boost: inductor feeds SW from VIN and catch diode rectifies SW -> VOUT
                catch = next(
                    (
                        d for d in diodes
                        if any(p.net_name == sw_net for p in d.pads)
                        and any(p.net_name and p.net_name != sw_net for p in d.pads)
                    ),
                    None,
                )
                # Phase 4 (BSD defect 1): a diode on SW alone does not make
                # a boost. Its other end decides: GND -> buck freewheeling
                # diode (the buck's catch diode; vout is the inductor's
                # other end, never the diode's). A power net -> boost
                # rectifier (vout is the diode's other end). Any other net
                # leaves the diode's role to the remaining boost signals
                # (description, inductor VIN->SW): if the module is a boost
                # on those grounds, the diode is its rectifier -- a boost
                # output is often an anonymous $1N net, so the diode's other
                # end is the output net whatever it is named -- and vout
                # comes from the diode. If no boost signal fires, the module
                # is a buck and an unclassified diode is not recorded (the
                # ambiguity is not guessed). Before this fix any SW diode
                # forced BOOST and set vout_net to the diode's other end --
                # for the BSD buck that was GND, so output_caps was empty and
                # the output half was never audited (verdict C "for the
                # wrong reason").
                catch_other = ""
                if catch is not None:
                    catch_other = next(
                        (p.net_name for p in catch.pads if p.net_name and p.net_name != sw_net),
                        "",
                    )
                catch_freewheeling = bool(catch is not None and catch_other and GND_NET_RE.match(catch_other))
                catch_rectifier = bool(catch is not None and catch_other and POWER_NET_RE.match(catch_other))
                boost_by_other = bool(
                    "升压" in low or "boost" in low or (ind_other and ind_other == vin_net)
                )
                if catch_rectifier or boost_by_other:
                    topology = "BOOST"
                    if catch is not None and not catch_freewheeling:
                        diode_des = catch.designator
                        anchor_pts.append((catch.x, catch.y))
                        if not vout_net:
                            vout_net = catch_other
                else:
                    topology = "BUCK"
                    if catch_freewheeling:
                        diode_des = catch.designator
                        anchor_pts.append((catch.x, catch.y))
                    if not vout_net:
                        vout_net = ind_other
            elif "升压" in low or "boost" in low:
                topology = "BOOST"
            elif "升降压" in low or "buck-boost" in low or "buck_boost" in low:
                topology = "BUCK_BOOST"
            else:
                topology = "BUCK"

        in_caps = _find_associated_caps(vin_net, anchor_pts, block, comp_by_des, schematic, max_dist_mm=12.0)
        out_caps = _find_associated_caps(vout_net, anchor_pts, block, comp_by_des, schematic, max_dist_mm=14.0)
        t_pads = _thermal_pad_nums(comp, sc)
        evidence: list[str] = []
        if is_dcdc_sig or is_ldo_sig:
            evidence.append("model/description")
        if sw_from_pin_name:
            evidence.append("sw-pin-name")
        if linked_ind is not None:
            evidence.append("inductor-topology")
        classification = "confirmed" if (
            is_dcdc_sig or is_ldo_sig or sw_from_pin_name
        ) else "unconfirmed"
        reason = (
            f"原理图/器件型号 {model} 识别为 {module_type}({topology})"
            + (f"，关联电感 {ind_des}" if ind_des else "")
            + (f" 与续流二极管 {diode_des}" if diode_des else "")
        )
        modules.append(
            PowerModuleCandidate(
                designator=des,
                model=model,
                module_type=module_type,
                topology=topology,
                inductor=ind_des,
                catch_diode=diode_des,
                sw_net=sw_net,
                vin_net=vin_net,
                vout_net=vout_net,
                gnd_net=gnd_net,
                fb_net=fb_net,
                input_caps=in_caps,
                output_caps=out_caps,
                thermal_pad_nums=t_pads,
                source="sch_rules" if sc is not None else "rules",
                reason=reason,
                classification=classification,
                classification_evidence=evidence,
                confidence_level="unknown" if classification == "unconfirmed" else "medium",
            )
        )
    return modules


def _classify_domains_and_nets(
    pcb: PcbModel,
    schematic: SchematicModel | None,
    comp_by_des: dict[str, ComponentItem],
    power_modules: list[PowerModuleCandidate],
) -> tuple[dict[str, str], set[str], set[str], set[str]]:
    domains: dict[str, str] = {}
    switching_nets: set[str] = set()
    analog_nets: set[str] = set()
    clock_nets: set[str] = set()

    # 1. Seed power domains from detected DCDC/LDO modules and their passives
    for mod in power_modules:
        dom = "POWER_SWITCHING" if mod.module_type == "DCDC" else "POWER_LINEAR"
        domains[mod.designator] = dom
        for d in [mod.inductor, mod.catch_diode, *mod.input_caps, *mod.output_caps]:
            if d:
                domains[d] = dom
        if mod.sw_net:
            switching_nets.add(mod.sw_net)
        if mod.fb_net:
            switching_nets.add(mod.fb_net)
        # Also mark feedback divider resistors in same power block
        ic_sc = schematic.get_component(mod.designator) if schematic else None
        ic_block = ic_sc.block_title if ic_sc else ""
        if ic_block:
            for d, c in comp_by_des.items():
                if d not in domains and not re.match(r"^(?:SCREW|MH|TP|FID)\d", d, re.I):
                    sc = schematic.get_component(d) if schematic else None
                    if sc is not None and sc.block_title == ic_block:
                        domains[d] = dom

    # 2. Identify ANALOG ICs and analog functional blocks
    analog_ics: list[str] = []
    for des in sorted(comp_by_des):
        if des in domains:
            continue
        if re.match(r"^(?:SCREW|MH|FID|TP|H|J|CN|USB)\d", des, re.I):
            continue
        comp = comp_by_des[des]
        sc = schematic.get_component(des) if schematic else None
        _model, blob, block = _comp_blob(comp, sc)
        low = blob.lower()
        is_analog_ic = (
            bool(_ANALOG_AMP_PART_RE.search(blob))
            or bool(_ANALOG_IC_EXTRA_RE.search(blob))
            or any(kw in low for kw in _ANALOG_AMP_DESC_KEYWORDS)
            or any(kw in low for kw in _ANALOG_DESC_EXTRA_KW)
        )
        is_analog_block = bool(block and _ANALOG_BLOCK_RE.search(block))
        touches_agnd = any(re.match(r"^(?:AGND|GNDA|VSSA|AIN|VREF|SENSE)", p.net_name, re.I) for p in comp.pads if p.net_name)

        if is_analog_ic or (is_analog_block and re.match(r"^(?:U|IC|Q|D|R|C|L)\d", des, re.I)) or touches_agnd:
            domains[des] = "ANALOG"
            if re.match(r"^(?:U|IC)\d", des, re.I) or is_analog_ic:
                analog_ics.append(des)
        elif re.match(r"^(?:USB|J|CN|RJ|ETH|HDMI|SD)\d", des, re.I):
            domains[des] = "INTERFACE"
        elif re.match(r"^(?:U|IC|Y|X)\d", des, re.I):
            domains[des] = "DIGITAL"

    # 3. Extract sensitive analog nets connected to ANALOG ICs (exclude digital buses & power rails)
    for des in analog_ics:
        comp = comp_by_des.get(des)
        if comp is None:
            continue
        sc = schematic.get_component(des) if schematic else None
        for pad in comp.pads:
            net = pad.net_name
            if not net or GND_NET_RE.match(net) or POWER_NET_RE.match(net):
                continue
            pname = _pin_name_for_pad(sc, pad.pad_num).upper()
            if _DIGITAL_BUS_NET_RE.match(net) and not re.match(r"^PA[0-5]$", net, re.I):
                continue
            if any(tok in pname for tok in ("SCL", "SDA", "SCLK", "MOSI", "MISO", "TX", "RX", "SWD")):
                continue
            # Ensure net is actually routed on PCB
            analog_nets.add(net)

    for net in pcb.nets:
        if _CLOCK_NET_RE.match(net):
            clock_nets.add(net)
        elif (
            re.search(r"(?:^|_)(?:SENSE|ADC|AIN|ANALOG|OP_?OUT|I_?OUT)\d*(?:_|$)", net, re.I)
            and not (GND_NET_RE.match(net) or POWER_NET_RE.match(net) or _DIGITAL_BUS_NET_RE.match(net))
            and net not in switching_nets
        ):
            analog_nets.add(net)

    return domains, analog_nets, switching_nets, clock_nets


def _build_domain_llm_context_with_budget(
    pcb: PcbModel,
    schematic: SchematicModel | None,
    comp_by_des: dict[str, ComponentItem],
    *,
    priority_designators: set[str] | frozenset[str] = frozenset(),
    max_components: int = 28,
    max_nets_per_comp: int = 16,
) -> tuple[dict[str, Any], dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    scores: dict[str, int] = {}
    dropped_nets_total = 0

    for des in sorted(comp_by_des):
        if re.match(r"^(?:C|R|FB|LED|SW|SCREW|FID|TP|MH)\d", des, re.I):
            continue
        comp = comp_by_des[des]
        sc = schematic.get_component(des) if schematic else None
        model, blob, block = _comp_blob(comp, sc)
        raw_nets = sorted({p.net_name for p in comp.pads if p.net_name})
        kept_nets, dropped_nets = budget_list(
            raw_nets,
            max_items=max_nets_per_comp,
            score_fn=lambda n: 0 if (GND_NET_RE.match(n) or POWER_NET_RE.match(n)) else 2,
        )
        dropped_nets_total += dropped_nets
        score = score_component_text(model, blob, block)
        if des in priority_designators:
            score += 4
        if _ANALOG_IC_EXTRA_RE.search(blob) or _ANALOG_BLOCK_RE.search(block):
            score += 3
        scores[des] = score
        rows.append(
            {
                "designator": des,
                "model": model,
                "block": block,
                "description": (sc.description[:100] if sc else ""),
                "nets": kept_nets,
            }
        )

    kept_rows, dropped_comps = budget_list(
        rows,
        max_items=max_components,
        score_fn=lambda r: scores.get(str(r.get("designator") or ""), 1),
    )
    budget_meta = {
        "kept_components": len(kept_rows),
        "dropped_components": dropped_comps,
        "dropped_nets": dropped_nets_total,
        "truncated": bool(dropped_comps or dropped_nets_total),
    }
    return {
        "pcb_title": pcb.title,
        "components": kept_rows,
    }, budget_meta


def _build_domain_llm_context(
    pcb: PcbModel,
    schematic: SchematicModel | None,
    comp_by_des: dict[str, ComponentItem],
) -> dict[str, Any]:
    ctx, _budget = _build_domain_llm_context_with_budget(pcb, schematic, comp_by_des)
    return ctx


def infer_domain_semantics(
    pcb: PcbModel,
    schematic: SchematicModel | None = None,
    *,
    endpoint: ModelEndpoint | None = None,
    timeout: int = 35,
) -> DomainSemanticsResult:
    """Identify DCDC/LDO power modules and ANALOG/POWER/DIGITAL functional domains."""
    comp_by_des = {c.designator: c for c in pcb.components.values() if c.designator}
    modules = _detect_power_modules(pcb, schematic, comp_by_des)
    domains, analog_nets, switching_nets, clock_nets = _classify_domains_and_nets(
        pcb, schematic, comp_by_des, modules
    )
    source = "sch_rules" if schematic is not None else "rules"
    llm_status = LLM_STATUS_OFFLINE_RULES
    context_budget: dict[str, Any] = {}
    notices: list[str] = []
    adjudications: list[dict[str, Any]] = []

    if endpoint is not None and comp_by_des:
        if not is_endpoint_configured(endpoint):
            llm_status = LLM_STATUS_SKIPPED_UNCONFIGURED
            notices.append(
                f"未配置 {endpoint.vendor}（{endpoint.api_key_env}），M5 功能域语义识别已自动回退至离线规则引擎。"
            )
        else:
            prio_des = {m.designator for m in modules}
            ctx, context_budget = _build_domain_llm_context_with_budget(
                pcb, schematic, comp_by_des, priority_designators=prio_des
            )
            if context_budget.get("truncated"):
                notices.append(
                    f"M5 LLM 上下文按优先级裁剪：保留 {context_budget['kept_components']} 器件"
                    f"（省略 {context_budget['dropped_components']} 低优先器件、"
                    f"{context_budget['dropped_nets']} 器件网络）。"
                )
            sys_prompt = (
                "你是资深硬件 PCB Layout 工程师。根据器件位号、型号、原理图功能框和连接网络，"
                "标注各核心器件所属功能域（POWER_SWITCHING / POWER_LINEAR / ANALOG / DIGITAL / INTERFACE），"
                "并列出敏感模拟信号网络。\n"
                "重要护栏：analog_nets 仅填写运放/电流检测/DAC/ADC/传感器等真实模拟信号网络；"
                "严禁填入任何电源或地网络（如 GND/AGND/PGND/+3V3/+5V/VCC/VDD/VBUS/VBUS1/VBUS2/VIN/VBAT/VSYS）或数字/USB 总线网络；"
                "若输入为纯数字或 USB 接口板，analog_nets 必须输出 []；严禁编造不在输入中的位号或网络名。\n"
                "严格仅输出 JSON 对象：\n"
                '{"component_domains":{"U1":"POWER_SWITCHING"},"analog_nets":["PA5"]}'
            )
            try:
                res = call_chat_completion(
                    endpoint,
                    sys_prompt,
                    json.dumps(ctx, ensure_ascii=False),
                    temperature=0.05,
                    timeout=timeout,
                )
                parsed = extract_json_object(str(res.get("content") or ""))
                if (
                    parsed is not None
                    and isinstance(parsed.get("component_domains", {}), dict)
                    and isinstance(parsed.get("analog_nets", []), list)
                ):
                    source = endpoint.vendor
                    llm_status = (
                        LLM_STATUS_SUCCEEDED_PARTIAL if context_budget.get("truncated") else LLM_STATUS_SUCCEEDED
                    )
                    valid_nets = set(pcb.nets)
                    dom_map = parsed.get("component_domains") or {}
                    if isinstance(dom_map, dict):
                        for des, dom_val in dom_map.items():
                            d_clean = str(des).strip()
                            v_clean = str(dom_val).strip().upper()
                            if d_clean not in comp_by_des or v_clean not in _ALLOWED_DOMAINS:
                                adjudications.append({"kind": "component_domain", "designator": d_clean,
                                    "candidate": v_clean, "source": endpoint.vendor,
                                    "model": endpoint.model, "decision": "rejected",
                                    "alert_class": "D", "reason": "对象不存在或功能域非法"})
                                continue
                            if d_clean in domains:
                                if domains[d_clean] != v_clean:
                                    adjudications.append({"kind": "component_domain", "designator": d_clean,
                                        "candidate": v_clean, "rule_value": domains[d_clean],
                                        "source": endpoint.vendor, "model": endpoint.model,
                                        "decision": "rejected", "alert_class": "D",
                                        "reason": "与确定性规则冲突，规则优先"})
                                continue
                            comp = comp_by_des[d_clean]
                            sc = schematic.get_component(d_clean) if schematic is not None else None
                            _model, blob, block = _comp_blob(comp, sc)
                            nets = [pad.net_name for pad in comp.pads]
                            module = next((m for m in modules if m.designator == d_clean), None)
                            evidence = ""
                            if v_clean == "POWER_SWITCHING" and module is not None and module.module_type == "DCDC":
                                evidence = "确定性电源模块拓扑为 DCDC"
                            elif v_clean == "POWER_LINEAR" and module is not None and module.module_type == "LDO":
                                evidence = "确定性电源模块拓扑为 LDO"
                            elif v_clean == "ANALOG" and (_ANALOG_IC_EXTRA_RE.search(blob) or _ANALOG_BLOCK_RE.search(block) or any(kw in blob.lower() for kw in _ANALOG_DESC_EXTRA_KW)):
                                evidence = "型号/描述/功能框含模拟证据"
                            elif v_clean == "DIGITAL" and any(_DIGITAL_BUS_NET_RE.match(n or "") or _CLOCK_NET_RE.match(n or "") for n in nets):
                                evidence = "连接网络含数字总线/时钟证据"
                            elif v_clean == "INTERFACE" and re.match(r"^(?:H|J|CN|USB|TYPE)", d_clean, re.I):
                                evidence = "位号/器件类型为接口类"
                            if not evidence:
                                adjudications.append({"kind": "component_domain", "designator": d_clean,
                                    "candidate": v_clean, "source": endpoint.vendor,
                                    "model": endpoint.model, "decision": "candidate",
                                    "alert_class": "D", "confidence_level": "unknown",
                                    "reason": "缺少确定性功能域证据，未改变规则集合"})
                                continue
                            adjudications.append({"kind": "component_domain", "designator": d_clean,
                                "candidate": v_clean, "source": endpoint.vendor,
                                "model": endpoint.model, "decision": "candidate",
                                "alert_class": "D", "confidence_level": "unknown",
                                "reason": evidence + "；仅供复核，不改变 M5 规则集合"})
                    for net in parsed.get("analog_nets") or []:
                        n_clean = str(net).strip()
                        if (n_clean not in valid_nets or GND_NET_RE.match(n_clean)
                                or POWER_NET_RE.match(n_clean)
                                or _NON_ANALOG_POWER_NET_RE.match(n_clean)):
                            adjudications.append({"kind": "analog_net", "net": n_clean,
                                "source": endpoint.vendor, "model": endpoint.model,
                                "decision": "rejected", "alert_class": "D",
                                "reason": "网络不存在或为电源/地网"})
                            continue
                        if n_clean not in analog_nets:
                            adjudications.append({"kind": "analog_net", "net": n_clean,
                                "source": endpoint.vendor, "model": endpoint.model,
                                "decision": "candidate", "alert_class": "D",
                                "confidence_level": "unknown",
                                "reason": "未被离线规则确认，不改变 M5 信号分类"})
                            continue
                        adjudications.append({"kind": "analog_net", "net": n_clean,
                            "source": endpoint.vendor, "model": endpoint.model,
                            "decision": "accepted", "alert_class": "B",
                            "confidence_level": "medium",
                            "reason": "模拟器件连接或网络语义证据通过确定性门"})
                else:
                    llm_status = LLM_STATUS_FALLBACK_RULES
                    notices.append(f"{endpoint.vendor} 返回内容无法解析为 JSON，已自动保留离线规则结果。")
            except Exception as exc:
                llm_status = LLM_STATUS_FALLBACK_RULES
                notices.append(f"{endpoint.vendor} M5 语义调用失败，已自动回退离线规则：{exc}")

    return DomainSemanticsResult(
        power_modules=modules,
        component_domains=domains,
        analog_nets=analog_nets,
        switching_nets=switching_nets,
        clock_nets=clock_nets,
        source=source,
        notices=notices,
        adjudications=adjudications,
        recognition_coverage=build_recognition_coverage(pcb, schematic, modules, domains),
        llm_status=llm_status,
        context_budget=context_budget,
    )
