"""AI + deterministic semantic pin-label inference for M1 header/interface silkscreen.

Combines `.esch2` schematic netlists (component model, peer IC pin names, functional
block titles, 2-hop passive tracing) with optional LLM refinement (`Google-Gemini`
default via `llm_client.py`) and strict offline deterministic fallback.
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
    chunk_headers,
)
from layout_polish.agent.llm_client import (
    ModelEndpoint,
    call_chat_completion,
    is_endpoint_configured,
)
from layout_polish.agent.semantic import extract_json_object
from layout_polish.parser.eprj3_loader import ComponentItem, PcbModel
from layout_polish.parser.esch2_loader import SchComponent, SchematicModel

_HEADER_PREFIX_RE = re.compile(r"^(?:H|J|CN|CON|P|JP|HDR|DBG|DEBUG|SWD|UART|I2C|SPI)\d*$", re.I)
_EXCLUDE_PREFIX_RE = re.compile(r"^(?:USB|TF|SD|SW|KEY|BTN|SCREW|MH|FID|TP|X|Y|U|R|C|L|D|Q|LED|FB)\d*", re.I)
_HEADER_MODEL_KEYWORDS = (
    "header",
    "hdr",
    "pinheader",
    "pz254",
    "2.54",
    "2.0mm",
    "1.27",
    "xh2.54",
    "ph2.0",
    "gh1.25",
    "sh1.0",
    "kf301",
    "kf128",
    "xy118",
    "排针",
    "排母",
    "插针",
    "插孔",
    "端子",
    "接插件",
)
_EXCLUDE_MODEL_KEYWORDS = ("type-c", "usb", "sd卡", "tf-", "tf卡", "microsd", "sim", "rj45", "hdmi", "button", "开关", "按键")

_POWER_NORMALIZE: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^(?:GND|GNDD|GND_D)$", re.I), "GND"),
    (re.compile(r"^AGND\d*$", re.I), "AGND"),
    (re.compile(r"^DGND\d*$", re.I), "DGND"),
    (re.compile(r"^PGND\d*$", re.I), "PGND"),
    (re.compile(r"^(?:\+?3V3|\+?3\.3V|VCC_?3V3|VDD_?3V3|3V3_?[A-Z0-9]*)$", re.I), "3V3"),
    (re.compile(r"^(?:\+?5V0?|\+?5\.0V|VCC_?5V|VDD_?5V|5V_?[A-Z0-9]*)$", re.I), "5V"),
    (re.compile(r"^(?:\+?12V|VCC_?12V)$", re.I), "12V"),
    (re.compile(r"^(?:\+?24V|VCC_?24V)$", re.I), "24V"),
    (re.compile(r"^(?:\+?1V8|\+?1\.8V|VCC_?1V8)$", re.I), "1V8"),
    (re.compile(r"^(?:\+?2V5|\+?2\.5V)$", re.I), "2V5"),
    (re.compile(r"^VBUS\d*$", re.I), "VBUS"),
    (re.compile(r"^VIN\d*$", re.I), "VIN"),
    (re.compile(r"^VBAT\d*$", re.I), "VBAT"),
    (re.compile(r"^VCC$", re.I), "VCC"),
    (re.compile(r"^VDD$", re.I), "VDD"),
]

_SIGNAL_EXACT_OR_SUFFIX: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?:^|_)(?:SWDIO|JTMS[-_ ]?SWDIO)$", re.I), "SWDIO"),
    (re.compile(r"(?:^|_)(?:SWCLK|JTCK[-_ ]?SWCLK)$", re.I), "SWCLK"),
    (re.compile(r"(?:^|_)(?:SWO|TRACESWO)$", re.I), "SWO"),
    (re.compile(r"(?:^|_)(?:NRST|NRESET|RESET|RST)$", re.I), "RST"),
    (re.compile(r"(?:^|_)(?:SCL|I2C\d*_SCL)$", re.I), "SCL"),
    (re.compile(r"(?:^|_)(?:SDA|I2C\d*_SDA)$", re.I), "SDA"),
    (re.compile(r"(?:^|_)(?:TXD?|UART\d*_TXD?|USART\d*_TXD?)$", re.I), "TX"),
    (re.compile(r"(?:^|_)(?:RXD?|UART\d*_RXD?|USART\d*_RXD?)$", re.I), "RX"),
    (re.compile(r"(?:^|_)(?:MOSI|SPI\d*_MOSI)$", re.I), "MOSI"),
    (re.compile(r"(?:^|_)(?:MISO|SPI\d*_MISO)$", re.I), "MISO"),
    (re.compile(r"(?:^|_)(?:SCLK|SCK|SPI\d*_SCK)$", re.I), "SCK"),
    (re.compile(r"(?:^|_)(?:NSS|CS|CSN|SPI\d*_CS)$", re.I), "CS"),
    (re.compile(r"(?:^|_)(?:CAN_?H|CANH)$", re.I), "CANH"),
    (re.compile(r"(?:^|_)(?:CAN_?L|CANL)$", re.I), "CANL"),
    (re.compile(r"(?:^|_)(?:RS?485_?A|485_?A)$", re.I), "485A"),
    (re.compile(r"(?:^|_)(?:RS?485_?B|485_?B)$", re.I), "485B"),
    (re.compile(r"(?:^|_)(?:USB_?D\+|USB_?DP|DP)$", re.I), "D+"),
    (re.compile(r"(?:^|_)(?:USB_?D-|USB_?DM|DM)$", re.I), "D-"),
    (re.compile(r"^BOOT0$", re.I), "BOOT0"),
    (re.compile(r"^BOOT1$", re.I), "BOOT1"),
]

_SAFE_SILK_RE = re.compile(r"^[A-Za-z0-9_+\-./]{1,8}$")


@dataclass
class PinLabelPlan:
    designator: str
    pin_number: str
    net_name: str
    label: str
    source: str  # "rules" | "<vendor>"
    confidence: float
    reason: str
    peers: list[str] = field(default_factory=list)
    confidence_level: str = "medium"
    confidence_basis: str = "确定性网络/引脚规则"
    adjudication: str = "accepted"

    def to_dict(self) -> dict[str, Any]:
        return {
            "designator": self.designator,
            "pin_number": self.pin_number,
            "net_name": self.net_name,
            "label": self.label,
            "source": self.source,
            "confidence": round(self.confidence, 2),
            "reason": self.reason,
            "peers": self.peers,
            "confidence_level": self.confidence_level,
            "confidence_basis": self.confidence_basis,
            "adjudication": self.adjudication,
        }


@dataclass
class HeaderLabelPlan:
    designator: str
    model: str
    block_title: str
    interface_type: str
    pin_plans: list[PinLabelPlan] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "designator": self.designator,
            "model": self.model,
            "block_title": self.block_title,
            "interface_type": self.interface_type,
            "pin_count": len(self.pin_plans),
            "pins": [p.to_dict() for p in self.pin_plans],
        }


@dataclass
class PinLabelSemanticResult:
    headers: list[HeaderLabelPlan] = field(default_factory=list)
    source: str = "rules"
    notices: list[str] = field(default_factory=list)
    adjudications: list[dict[str, Any]] = field(default_factory=list)
    llm_status: str = LLM_STATUS_OFFLINE_RULES
    context_budget: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out = {
            "source": self.source,
            "llm_status": self.llm_status,
            "header_count": len(self.headers),
            "total_pins": sum(len(h.pin_plans) for h in self.headers),
            "headers": [h.to_dict() for h in self.headers],
            "notices": self.notices,
            "adjudications": list(self.adjudications),
        }
        if self.context_budget:
            out["context_budget"] = dict(self.context_budget)
        return out


def sanitize_silkscreen_label(text: str, max_len: int = 8) -> str:
    """Clean a candidate label into concise ASCII PCB silkscreen text."""
    cleaned = re.sub(r"[^A-Za-z0-9_+\-./]", "", (text or "").strip().upper())
    if not cleaned:
        return ""
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len]
    return cleaned


def _is_unnamed_net(net_name: str) -> bool:
    n = (net_name or "").strip()
    return not n or n.startswith("$") or n.startswith("N$")


def _normalize_power_label(net_name: str) -> str | None:
    n = (net_name or "").strip()
    for pat, label in _POWER_NORMALIZE:
        if pat.match(n):
            return label
    return None


def _normalize_explicit_signal(net_name: str) -> str | None:
    n = (net_name or "").strip()
    for pat, label in _SIGNAL_EXACT_OR_SUFFIX:
        if pat.search(n):
            return label
    return None


def _is_header_component(comp: ComponentItem, sch_comp: SchComponent | None) -> bool:
    des = (comp.designator or "").strip()
    if not des or len(comp.pads) < 2:
        return False
    if _EXCLUDE_PREFIX_RE.match(des) and not _HEADER_PREFIX_RE.match(des):
        return False

    blob_parts = [
        str(comp.attrs.get("Name") or ""),
        str(comp.attrs.get("Value") or ""),
        str(comp.attrs.get("Footprint Name") or ""),
    ]
    if sch_comp is not None:
        blob_parts.extend([sch_comp.part_number, sch_comp.device_title, sch_comp.symbol_title, sch_comp.description, sch_comp.footprint_name])
    blob = " ".join(p for p in blob_parts if p).lower()

    if any(kw in blob for kw in _EXCLUDE_MODEL_KEYWORDS):
        return False
    if any(kw in blob for kw in _HEADER_MODEL_KEYWORDS):
        return True
    # Fallback: classic header/connector designator with through-hole or 2..40 pins
    if _HEADER_PREFIX_RE.match(des):
        return True
    return False


def detect_target_headers(
    pcb: PcbModel,
    schematic: SchematicModel | None = None,
    designators: list[str] | None = None,
) -> list[ComponentItem]:
    """Identify pin headers, debug ports, and terminal blocks eligible for silkscreen pin labeling."""
    wanted = {d.strip().upper() for d in (designators or []) if d and d.strip()}
    out: list[ComponentItem] = []
    for comp in sorted(pcb.components.values(), key=lambda c: (c.designator, c.comp_id)):
        if not comp.designator or not comp.pads:
            continue
        if wanted:
            if comp.designator.upper() in wanted:
                out.append(comp)
            continue
        sch_comp = schematic.get_component(comp.designator) if schematic is not None else None
        if _is_header_component(comp, sch_comp):
            out.append(comp)
    return out


def _build_pcb_net_peers(
    pcb: PcbModel,
    schematic: SchematicModel | None,
) -> dict[str, list[tuple[str, str, str, str]]]:
    """Map `net_name -> [(designator, pin_num, pin_name, model), ...]`."""
    peers: dict[str, list[tuple[str, str, str, str]]] = defaultdict(list)
    seen: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for comp in pcb.components.values():
        if not comp.designator:
            continue
        sc = schematic.get_component(comp.designator) if schematic is not None else None
        model = sc.display_model if sc is not None else str(comp.attrs.get("Name") or "")
        for pad in comp.pads:
            if not pad.net_name:
                continue
            key = (comp.designator, pad.pad_num)
            if key in seen[pad.net_name]:
                continue
            seen[pad.net_name].add(key)
            pname = sc.pins[pad.pad_num].pin_name if (sc is not None and pad.pad_num in sc.pins) else ""
            peers[pad.net_name].append((comp.designator, pad.pad_num, pname, model))
    return dict(peers)


def _trace_2hop_active_peers(
    start_net: str,
    exclude_des: str,
    pcb: PcbModel,
    net_peers: dict[str, list[tuple[str, str, str, str]]],
) -> list[tuple[str, str, str, str]]:
    """Collect direct active IC peers plus 2-hop peers across 2-pin series resistors.

    Skips power/ground rails (e.g., GND, +3V3) since every IC on the board shares them.
    """
    if not start_net or _normalize_power_label(start_net) is not None:
        return []
    direct = [p for p in net_peers.get(start_net, []) if p[0] != exclude_des]
    active = [p for p in direct if not re.match(r"^(?:R|C|L|D|FB|LED)\d+", p[0], re.I)]
    if active:
        return active

    comp_by_des = {c.designator: c for c in pcb.components.values() if c.designator}
    hopped: list[tuple[str, str, str, str]] = []
    for des, pnum, _pname, _model in direct:
        if not re.match(r"^(?:R|FB|L)\d+", des, re.I):
            continue
        rc = comp_by_des.get(des)
        if rc is None or len(rc.pads) != 2:
            continue
        other_pads = [p for p in rc.pads if p.pad_num != pnum and p.net_name]
        if not other_pads:
            continue
        other_net = other_pads[0].net_name
        if _normalize_power_label(other_net) is not None:
            continue
        for p2 in net_peers.get(other_net, []):
            if p2[0] not in (exclude_des, des) and not re.match(r"^(?:R|C|L|D|FB|LED)\d+", p2[0], re.I):
                hopped.append(p2)
    return hopped or direct


def _classify_header_interface(
    comp: ComponentItem,
    sch_comp: SchComponent | None,
    pin_nets: dict[str, str],
    pin_active_peers: dict[str, list[tuple[str, str, str, str]]],
) -> str:
    block = (sch_comp.block_title if sch_comp else "").lower()
    nets_u = {n.upper() for n in pin_nets.values() if n}
    peer_pnames = " ".join(p[2].upper() for plist in pin_active_peers.values() for p in plist)
    peer_models = " ".join(p[3].upper() for plist in pin_active_peers.values() for p in plist)

    if len(pin_nets) <= 6:
        if ("SWDIO" in nets_u and "SWCLK" in nets_u) or ("PA13" in nets_u and "PA14" in nets_u) or any(k in block for k in ("下载", "swd", "debug", "调试")):
            if "PA13" in nets_u or "SWDIO" in nets_u or "SWDIO" in peer_pnames:
                return "SWD"
        if any(k in block for k in ("oled", "屏幕", "显示", "i2c", "display")) or ("SCL" in " ".join(nets_u) and "SDA" in " ".join(nets_u)):
            return "I2C"
        if any(k in block for k in ("uart", "串口", "ttl", "rs232")) or any(k in peer_models for k in ("CH340", "CP210", "FT232")) or ("TX" in nets_u and "RX" in nets_u):
            return "UART"
        if any(k in peer_models for k in ("TJA105", "SN65HVD23", "MCP255")) or ("CANH" in nets_u and "CANL" in nets_u):
            return "CAN"
        if any(k in peer_models for k in ("MAX485", "SP3485", "MAX3485", "THVD14")) or ("485_A" in nets_u and "485_B" in nets_u):
            return "RS485"
        if any(k in block for k in ("电流输出", "current")):
            return "CURRENT_IO"
        if any(k in block for k in ("电压采集", "电压输入", "adc", "voltage")):
            return "ANALOG_IN"
    if len(pin_nets) >= 10:
        return "GPIO_HEADER"
    return "GENERIC_IO"


def _infer_single_pin_by_rules(
    designator: str,
    pnum: str,
    net_name: str,
    interface_type: str,
    block_title: str,
    active_peers: list[tuple[str, str, str, str]],
) -> PinLabelPlan:
    peer_strs = [f"{d}.{pn}({nm or model})" for d, pn, nm, model in active_peers[:4]]

    # 1. Power / Ground rails (highest confidence)
    pwr = _normalize_power_label(net_name)
    if pwr is not None:
        return PinLabelPlan(designator, pnum, net_name, pwr, "rules", 0.99, f"电源/地网络 {net_name} 归一化为 {pwr}", peer_strs)

    # 2. Explicit functional net names (OLED_SCL -> SCL, SWDIO -> SWDIO, UART1_TX -> TX, ...)
    sig = _normalize_explicit_signal(net_name)
    if sig is not None:
        return PinLabelPlan(designator, pnum, net_name, sig, "rules", 0.97, f"显式功能网络 {net_name} 提炼为 {sig}", peer_strs)

    net_u = (net_name or "").strip().upper()
    block_l = (block_title or "").lower()

    # 3. Context-aware MCU alternate functions (SWD / OLED I2C / UART)
    peer_pin_blob = " ".join(p[2].upper() for p in active_peers)
    peer_model_blob = " ".join(p[3].upper() for p in active_peers)

    if net_u == "PA13" or "SWDIO" in peer_pin_blob:
        return PinLabelPlan(designator, pnum, net_name, "SWDIO", "rules", 0.96, f"MCU 调试脚 {net_name} ({peer_strs[:1]}) 识别为 SWDIO", peer_strs)
    if net_u == "PA14" or "SWCLK" in peer_pin_blob:
        return PinLabelPlan(designator, pnum, net_name, "SWCLK", "rules", 0.96, f"MCU 调试脚 {net_name} ({peer_strs[:1]}) 识别为 SWCLK", peer_strs)

    if interface_type == "I2C":
        if net_u in ("PA9", "PB6", "PB8", "PB10"):
            return PinLabelPlan(designator, pnum, net_name, "SCL", "rules", 0.94, f"结合功能框「{block_title}」与 MCU 引脚 {net_name} 识别为 I2C 时钟 SCL", peer_strs)
        if net_u in ("PA10", "PB7", "PB9", "PB11"):
            return PinLabelPlan(designator, pnum, net_name, "SDA", "rules", 0.94, f"结合功能框「{block_title}」与 MCU 引脚 {net_name} 识别为 I2C 数据 SDA", peer_strs)

    if interface_type == "UART":
        if net_u in ("PA9", "PA2", "PB6") or any(p[2].upper() in ("TXD", "TX", "UTXD") for p in active_peers):
            return PinLabelPlan(designator, pnum, net_name, "TX", "rules", 0.94, f"结合串口上下文与对端引脚识别为 TX", peer_strs)
        if net_u in ("PA10", "PA3", "PB7") or any(p[2].upper() in ("RXD", "RX", "URXD") for p in active_peers):
            return PinLabelPlan(designator, pnum, net_name, "RX", "rules", 0.94, f"结合串口上下文与对端引脚识别为 RX", peer_strs)

    # 4. Transceiver / bridge direct peer pin names (even when net is unnamed $1N... or NET_1)
    for d, pn, pname, model in active_peers:
        pn_u = pname.strip().upper()
        mod_u = model.upper()
        if any(k in mod_u for k in ("CH340", "CP210", "FT232")):
            if pn_u in ("TXD", "TX", "TXO"):
                return PinLabelPlan(designator, pnum, net_name, "TX", "rules", 0.96, f"直连串口桥接芯片 {d}({model}).{pn}({pname})", peer_strs)
            if pn_u in ("RXD", "RX", "RXI"):
                return PinLabelPlan(designator, pnum, net_name, "RX", "rules", 0.96, f"直连串口桥接芯片 {d}({model}).{pn}({pname})", peer_strs)
        if any(k in mod_u for k in ("TJA10", "SN65HVD23", "MCP255", "SIT105")):
            if pn_u in ("CANH", "CAN_H", "H"):
                return PinLabelPlan(designator, pnum, net_name, "CANH", "rules", 0.97, f"直连 CAN 收发器 {d}({model}).{pn}({pname})", peer_strs)
            if pn_u in ("CANL", "CAN_L", "L"):
                return PinLabelPlan(designator, pnum, net_name, "CANL", "rules", 0.97, f"直连 CAN 收发器 {d}({model}).{pn}({pname})", peer_strs)
        if any(k in mod_u for k in ("MAX485", "SP3485", "MAX3485", "THVD14", "SIT308")):
            if pn_u in ("A", "485_A", "Y"):
                return PinLabelPlan(designator, pnum, net_name, "485A", "rules", 0.97, f"直连 RS485 收发器 {d}({model}).{pn}({pname})", peer_strs)
            if pn_u in ("B", "485_B", "Z"):
                return PinLabelPlan(designator, pnum, net_name, "485B", "rules", 0.97, f"直连 RS485 收发器 {d}({model}).{pn}({pname})", peer_strs)

    # 5. Analog / current-loop terminal blocks & unnamed auto-nets
    if _is_unnamed_net(net_name):
        if any(k in block_l for k in ("电流输出", "current out")) or "GP8212" in peer_model_blob:
            return PinLabelPlan(designator, pnum, net_name, "IOUT", "rules", 0.92, f"依据原理图功能框「{block_title}」及后级电路推断为电流输出 IOUT", peer_strs)
        if any(k in block_l for k in ("电压采集", "电压输入", "voltage", "adc")):
            return PinLabelPlan(designator, pnum, net_name, "VIN", "rules", 0.92, f"依据原理图功能框「{block_title}」及运放跟随器推断为电压输入 VIN", peer_strs)
        for d, pn, pname, model in active_peers:
            cand = sanitize_silkscreen_label(pname, max_len=6)
            if cand and not cand.isdigit() and cand not in ("+", "-"):
                return PinLabelPlan(designator, pnum, net_name, cand, "rules", 0.85, f"未命名网络通过直连器件 {d}({model}).{pn}({pname}) 推断", peer_strs)
        return PinLabelPlan(designator, pnum, net_name, f"P{pnum}", "rules", 0.65, "未命名且无明确语义对端，回退为引脚编号", peer_strs)

    if interface_type == "CURRENT_IO" and net_u in ("IN-", "IN+", "I_OUT", "IOUT"):
        return PinLabelPlan(designator, pnum, net_name, "IOUT", "rules", 0.92, f"依据功能框「{block_title}」与电流检测支路 {net_name} 推断为 IOUT", peer_strs)

    # 6. Clean GPIO / general named nets (PA0, PB12, PC3, BOOT1, etc.)
    clean = sanitize_silkscreen_label(net_name, max_len=6)
    if clean:
        return PinLabelPlan(designator, pnum, net_name, clean, "rules", 0.95, f"沿用简洁网络名 {clean}", peer_strs)
    return PinLabelPlan(designator, pnum, net_name, f"P{pnum}", "rules", 0.6, "回退为引脚编号", peer_strs)


def infer_header_pin_labels(
    pcb: PcbModel,
    schematic: SchematicModel | None = None,
    *,
    designators: list[str] | None = None,
    endpoint: ModelEndpoint | None = None,
    timeout: int = 35,
) -> PinLabelSemanticResult:
    """Infer concise silkscreen functional pin labels for headers/interfaces."""
    targets = detect_target_headers(pcb, schematic, designators=designators)
    if not targets:
        return PinLabelSemanticResult(headers=[], source="rules")

    net_peers = _build_pcb_net_peers(pcb, schematic)
    header_plans: list[HeaderLabelPlan] = []

    for comp in targets:
        sch_comp = schematic.get_component(comp.designator) if schematic is not None else None
        model = sch_comp.display_model if sch_comp is not None else str(comp.attrs.get("Name") or comp.designator)
        block_title = sch_comp.block_title if sch_comp is not None else ""

        # Deduplicate pads by pad_num (preserve sorted pin order)
        pad_by_num: dict[str, str] = {}
        for pad in sorted(comp.pads, key=lambda p: (int(p.pad_num) if p.pad_num.isdigit() else 9999, p.pad_num)):
            if pad.pad_num not in pad_by_num:
                pcb_net = pad.net_name or (schematic.get_pin_net(comp.designator, pad.pad_num) if schematic else "")
                pad_by_num[pad.pad_num] = pcb_net

        pin_active_peers = {
            pnum: _trace_2hop_active_peers(net, comp.designator, pcb, net_peers)
            for pnum, net in pad_by_num.items()
        }
        iface_type = _classify_header_interface(comp, sch_comp, pad_by_num, pin_active_peers)
        pin_plans = [
            _infer_single_pin_by_rules(comp.designator, pnum, net, iface_type, block_title, pin_active_peers[pnum])
            for pnum, net in pad_by_num.items()
        ]
        header_plans.append(
            HeaderLabelPlan(
                designator=comp.designator,
                model=model,
                block_title=block_title,
                interface_type=iface_type,
                pin_plans=pin_plans,
            )
        )

    source = "rules"
    llm_status = LLM_STATUS_OFFLINE_RULES
    context_budget: dict[str, Any] = {}
    notices: list[str] = []
    adjudications: list[dict[str, Any]] = []

    # Optional LLM refinement (bounded batches so multi-header boards never overflow context)
    if endpoint is not None and header_plans:
        if not is_endpoint_configured(endpoint):
            llm_status = LLM_STATUS_SKIPPED_UNCONFIGURED
            notices.append(f"未配置 {endpoint.vendor}（{endpoint.api_key_env}），排针语义标脚已自动回退至离线原理图规则引擎。")
        else:
            sys_prompt = (
                "你是资深 PCB Layout 硬件工程师。根据真实原理图排针/接口连接上下文，为每个排针引脚提炼最准确、简洁的 PCB 丝印标脚文字。\n"
                "规范要求：\n"
                "1. 仅允许 1~6 个大写 ASCII 字符（允许字母、数字、+、-），如 GND、3V3、5V、SWDIO、SWCLK、TX、RX、SCL、SDA、RST、IOUT、VIN、PA0。\n"
                "2. 严禁编造不存在的位号或引脚号；明确电源/地（GND/3V3/5V/VBUS）保持标准简写。\n"
                "3. 严格仅输出 JSON 对象：\n"
                '{"headers":[{"designator":"H1","interface_type":"I2C","pins":[{"pin":"1","label":"GND","confidence":0.99,"reason":"..."}]}]}'
            )
            batches = chunk_headers(
                header_plans,
                pin_count_fn=lambda h: len(h.pin_plans),
                max_headers_per_batch=6,
                max_pins_per_batch=48,
            )
            context_budget = {
                "header_count": len(header_plans),
                "total_pins": sum(len(h.pin_plans) for h in header_plans),
                "batch_count": len(batches),
                "chunked": len(batches) > 1,
            }
            succeeded_batches = 0
            failed_batches = 0
            for batch in batches:
                llm_payload = {
                    "headers": [
                        {
                            "designator": h.designator,
                            "model": h.model,
                            "block_title": h.block_title,
                            "interface_type": h.interface_type,
                            "pins": [
                                {
                                    "pin": p.pin_number,
                                    "net": p.net_name,
                                    "peers": p.peers[:3],
                                    "rule_label": p.label,
                                }
                                for p in h.pin_plans
                            ],
                        }
                        for h in batch
                    ]
                }
                try:
                    res = call_chat_completion(endpoint, sys_prompt, json.dumps(llm_payload, ensure_ascii=False), temperature=0.1, timeout=timeout)
                    parsed = extract_json_object(str(res.get("content") or ""))
                    if parsed is not None and isinstance(parsed.get("headers"), list):
                        succeeded_batches += 1
                        source = endpoint.vendor
                        by_des = {h.designator: h for h in batch}
                        for h_item in parsed["headers"]:
                            if not isinstance(h_item, dict):
                                continue
                            des = str(h_item.get("designator") or "").strip()
                            target_h = by_des.get(des)
                            if target_h is None:
                                continue
                            if h_item.get("interface_type"):
                                target_h.interface_type = str(h_item["interface_type"]).strip()[:24]
                            plan_by_pin = {p.pin_number: p for p in target_h.pin_plans}
                            for p_item in h_item.get("pins") or []:
                                if not isinstance(p_item, dict):
                                    continue
                                pnum = str(p_item.get("pin") or "").strip()
                                plan = plan_by_pin.get(pnum)
                                if plan is None:
                                    continue
                                # Guardrail: never let LLM corrupt unambiguous power/GND rails
                                if _normalize_power_label(plan.net_name) is not None:
                                    continue
                                cand = sanitize_silkscreen_label(str(p_item.get("label") or ""), max_len=8)
                                if not cand or not _SAFE_SILK_RE.match(cand):
                                    adjudications.append({"kind": "pin_label", "designator": des,
                                        "pin": pnum, "candidate": cand, "source": endpoint.vendor,
                                        "model": endpoint.model, "decision": "rejected",
                                        "alert_class": "D", "reason": "标签为空或不合丝印字符规范"})
                                    continue
                                evidence_text = f"{plan.net_name} {plan.label} {target_h.interface_type}".upper()
                                tokens = [t for t in re.split(r"[^A-Z0-9+]+", cand) if t]
                                evidence = bool(tokens) and any(
                                    t in evidence_text or evidence_text.replace("_", "").find(t) >= 0
                                    for t in tokens
                                )
                                if not evidence:
                                    adjudications.append({"kind": "pin_label", "designator": des,
                                        "pin": pnum, "candidate": cand, "rule_label": plan.label,
                                        "net": plan.net_name, "source": endpoint.vendor,
                                        "model": endpoint.model, "decision": "candidate",
                                        "alert_class": "D", "confidence_level": "unknown",
                                        "llm_self_reported_confidence_ignored": p_item.get("confidence"),
                                        "reason": "标签与网络/规则标签/接口类型无可验证关联，保留规则标签"})
                                    continue
                                plan.label = cand
                                plan.source = endpoint.vendor
                                plan.confidence = 0.75
                                plan.confidence_level = "medium"
                                plan.confidence_basis = "LLM 候选 + 网络/规则标签/接口类型关联证据；自报分数已忽略"
                                adjudications.append({"kind": "pin_label", "designator": des,
                                    "pin": pnum, "candidate": cand, "net": plan.net_name,
                                    "source": endpoint.vendor, "model": endpoint.model,
                                    "decision": "accepted", "alert_class": "C",
                                    "confidence_level": "medium",
                                    "llm_self_reported_confidence_ignored": p_item.get("confidence"),
                                    "reason": "标签与网络/接口语义证据通过确定性门"})
                                if p_item.get("reason"):
                                    plan.reason = str(p_item["reason"]).strip()[:120]
                    else:
                        failed_batches += 1
                        notices.append(f"{endpoint.vendor} 返回内容无法解析为 JSON，已自动保留离线原理图规则标脚。")
                except Exception as exc:
                    failed_batches += 1
                    notices.append(f"{endpoint.vendor} 语义调用失败，已自动回退至离线原理图规则标脚：{exc}")
            if succeeded_batches == len(batches):
                llm_status = LLM_STATUS_SUCCEEDED
            elif succeeded_batches > 0:
                llm_status = LLM_STATUS_SUCCEEDED_PARTIAL
            else:
                llm_status = LLM_STATUS_FALLBACK_RULES

    return PinLabelSemanticResult(
        headers=header_plans,
        source=source,
        notices=notices,
        adjudications=adjudications,
        llm_status=llm_status,
        context_budget=context_budget,
    )
