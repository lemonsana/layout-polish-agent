"""T7-A: JLCPCB/LCSC SMT Extended-to-Basic passive cost-saving advisor.

Parses `.epcb2` and `.esch2` component attributes (`Supplier Part`, `JLCPCB Part Class`
with Chinese/English aliases `基础库`/`Basic Part` vs `扩展库`/`Extended Part`, passive
value, tolerance, voltage rating), strictly verifies physical imperial `0402`/`0603`/`0805`
2-pad SMD geometry to prevent wrong-footprint substitutions (e.g. metric `0603` = `0201`),
ignores 0-pad QR codes / fiducials / process marks, and matches against a verified catalog
of JLCPCB Basic Part resistors and MLCC capacitors (`¥20` feeder fee saved per unique group).
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from layout_polish.parser.eprj3_loader import (
    ComponentItem,
    PcbModel,
    load_eprj3_project,
    load_pcb_file,
    parse_log_documents,
)
from layout_polish.parser.esch2_loader import SchematicModel

SMT_EXTENDED_FEE_CNY = 20
_LCSC_CODE_RE = re.compile(r"\b(C\d{3,10})\b", re.I)
_VOLTAGE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*V(?:DC|AC)?\b", re.I)
_TOL_RE = re.compile(r"(?:±|\+/-)?\s*(\d+(?:\.\d+)?)\s*%")
_IMPERIAL_PKG_RE = re.compile(r"(?<![A-Za-z0-9])(?:[RC])?(0402|0603|0805)(?![0-9])", re.I)
_OTHER_PKG_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:[RC])?(01005|0201|1206|1210|1812|2010|2512)(?![0-9])",
    re.I,
)
_METRIC_HINT_RE = re.compile(r"(?:metric|公制|_M\b|\(1005\)|\(1608\)|\(2012\)|0603\s*\(\s*0201\s*\))", re.I)
_NON_SMT_DESIGNATOR_RE = re.compile(r"^(?:QR|FID|MARK|LOGO|BARCODE|MH|HOLE|SCREW|TP)\d*$", re.I)
_NON_SMT_TEXT_RE = re.compile(
    r"(?:qrcode|qr\s*code|barcode|fiducial|optical\s*mark|tooling\s*hole|"
    r"二维码|条形码|定位点|光学定位|基准点|工艺边|工艺标记|螺丝孔|测试点)",
    re.I,
)

# Disjoint imperial 2-pad SMD physical envelopes (mil): (pitch_min, pitch_max, pad_min_lo, pad_min_hi, pad_max_lo, pad_max_hi)
_IMPERIAL_PAD_ENVELOPES: dict[str, tuple[float, float, float, float, float, float]] = {
    "0402": (30.0, 48.0, 12.0, 36.0, 15.0, 42.0),
    "0603": (48.5, 69.0, 20.0, 48.0, 24.0, 54.0),
    "0805": (69.5, 98.0, 30.0, 72.0, 34.0, 78.0),
}
_METRIC_TO_IMPERIAL = {"1005": "0402", "1608": "0603", "2012": "0805"}


@dataclass(frozen=True)
class BasicPassivePart:
    category: str  # "R" | "C"
    package: str  # "0402" | "0603" | "0805"
    value_num: float  # Ohms for R, pF for C
    value_label: str
    lcsc_part: str
    mpn: str
    spec: str
    tolerance_pct: float = 1.0
    voltage_v: float | None = None
    dielectric: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "package": self.package,
            "value_label": self.value_label,
            "lcsc_part": self.lcsc_part,
            "mpn": self.mpn,
            "spec": self.spec,
            "tolerance_pct": self.tolerance_pct,
            "voltage_v": self.voltage_v,
            "dielectric": self.dielectric,
        }


# Verified against in-repo JLCPCB Basic Part .epcb2 libraries and official LCSC/JLCPCB listings.
VERIFIED_BASIC_PARTS: tuple[BasicPassivePart, ...] = (
    # ---- Resistors 0402 (±1%, 1/16W, UNI-ROYAL) ----
    BasicPassivePart("R", "0402", 0.0, "0Ω", "C17168", "0402WGF0000TCE", "0Ω ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 22.0, "22Ω", "C25092", "0402WGF220JTCE", "22Ω ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 100.0, "100Ω", "C25076", "0402WGF1000TCE", "100Ω ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 120.0, "120Ω", "C25079", "0402WGF1200TCE", "120Ω ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 200.0, "200Ω", "C25087", "0402WGF2000TCE", "200Ω ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 330.0, "330Ω", "C25104", "0402WGF3300TCE", "330Ω ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 470.0, "470Ω", "C25117", "0402WGF4700TCE", "470Ω ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 510.0, "510Ω", "C25122", "0402WGF5100TCE", "510Ω ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 1_000.0, "1kΩ", "C11702", "0402WGF1001TCE", "1kΩ ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 2_200.0, "2.2kΩ", "C25879", "0402WGF2201TCE", "2.2kΩ ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 4_700.0, "4.7kΩ", "C25900", "0402WGF4701TCE", "4.7kΩ ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 5_100.0, "5.1kΩ", "C25905", "0402WGF5101TCE", "5.1kΩ ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 6_800.0, "6.8kΩ", "C25917", "0402WGF6801TCE", "6.8kΩ ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 10_000.0, "10kΩ", "C25744", "0402WGF1002TCE", "10kΩ ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 22_000.0, "22kΩ", "C25768", "0402WGF2202TCE", "22kΩ ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 33_000.0, "33kΩ", "C25790", "0402WGF3302TCE", "33kΩ ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 47_000.0, "47kΩ", "C25792", "0402WGF4702TCE", "47kΩ ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 51_000.0, "51kΩ", "C25794", "0402WGF5102TCE", "51kΩ ±1% 62.5mW", 1.0),
    BasicPassivePart("R", "0402", 100_000.0, "100kΩ", "C25741", "0402WGF1003TCE", "100kΩ ±1% 62.5mW", 1.0),
    # ---- Resistors 0603 (±1%, 1/10W, UNI-ROYAL) ----
    BasicPassivePart("R", "0603", 0.0, "0Ω", "C21189", "0603WAF0000T5E", "0Ω ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 47.0, "47Ω", "C23182", "0603WAF470JT5E", "47Ω ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 100.0, "100Ω", "C22775", "0603WAF1000T5E", "100Ω ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 150.0, "150Ω", "C22808", "0603WAF1500T5E", "150Ω ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 220.0, "220Ω", "C22962", "0603WAF2200T5E", "220Ω ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 330.0, "330Ω", "C23138", "0603WAF3300T5E", "330Ω ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 1_000.0, "1kΩ", "C21190", "0603WAF1001T5E", "1kΩ ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 2_000.0, "2kΩ", "C22975", "0603WAF2001T5E", "2kΩ ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 2_700.0, "2.7kΩ", "C13167", "0603WAF2701T5E", "2.7kΩ ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 4_700.0, "4.7kΩ", "C23162", "0603WAF4701T5E", "4.7kΩ ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 5_100.0, "5.1kΩ", "C23186", "0603WAF5101T5E", "5.1kΩ ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 10_000.0, "10kΩ", "C25804", "0603WAF1002T5E", "10kΩ ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 20_000.0, "20kΩ", "C4184", "0603WAF2002T5E", "20kΩ ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 22_000.0, "22kΩ", "C31850", "0603WAF2202T5E", "22kΩ ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 51_000.0, "51kΩ", "C23196", "0603WAF5102T5E", "51kΩ ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 56_000.0, "56kΩ", "C23206", "0603WAF5602T5E", "56kΩ ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 100_000.0, "100kΩ", "C25803", "0603WAF1003T5E", "100kΩ ±1% 100mW", 1.0),
    BasicPassivePart("R", "0603", 1_000_000.0, "1MΩ", "C22935", "0603WAF1004T5E", "1MΩ ±1% 100mW", 1.0),
    # ---- Resistors 0805 (±1%, 1/8W, UNI-ROYAL) ----
    BasicPassivePart("R", "0805", 0.0, "0Ω", "C17477", "0805W8F0000T5E", "0Ω ±1% 125mW", 1.0),
    BasicPassivePart("R", "0805", 10.0, "10Ω", "C17415", "0805W8F100JT5E", "10Ω ±1% 125mW", 1.0),
    BasicPassivePart("R", "0805", 100.0, "100Ω", "C17408", "0805W8F1000T5E", "100Ω ±1% 125mW", 1.0),
    BasicPassivePart("R", "0805", 1_000.0, "1kΩ", "C17513", "0805W8F1001T5E", "1kΩ ±1% 125mW", 1.0),
    BasicPassivePart("R", "0805", 4_700.0, "4.7kΩ", "C17673", "0805W8F4701T5E", "4.7kΩ ±1% 125mW", 1.0),
    BasicPassivePart("R", "0805", 10_000.0, "10kΩ", "C17414", "0805W8F1002T5E", "10kΩ ±1% 125mW", 1.0),
    BasicPassivePart("R", "0805", 100_000.0, "100kΩ", "C17407", "0805W8F1003T5E", "100kΩ ±1% 125mW", 1.0),
    BasicPassivePart("R", "0805", 330_000.0, "330kΩ", "C17629", "0805W8F3303T5E", "330kΩ ±1% 125mW", 1.0),
    BasicPassivePart("R", "0805", 1_000_000.0, "1MΩ", "C17514", "0805W8F1004T5E", "1MΩ ±1% 125mW", 1.0),
    # ---- Capacitors 0402 (MLCC) ----
    BasicPassivePart("C", "0402", 22.0, "22pF", "C1555", "CL05C220JB5NNNC", "22pF ±5% 50V C0G", 5.0, 50.0, "C0G"),
    BasicPassivePart("C", "0402", 100.0, "100pF", "C1546", "0402CG101J500NT", "100pF ±5% 50V C0G", 5.0, 50.0, "C0G"),
    BasicPassivePart("C", "0402", 1_000.0, "1nF", "C1523", "0402B102K500NT", "1nF ±10% 50V X7R", 10.0, 50.0, "X7R"),
    BasicPassivePart("C", "0402", 4_700.0, "4.7nF", "C1538", "0402B472K500NT", "4.7nF ±10% 50V X7R", 10.0, 50.0, "X7R"),
    BasicPassivePart("C", "0402", 10_000.0, "10nF", "C15195", "CL05B103KB5NNNC", "10nF ±10% 50V X7R", 10.0, 50.0, "X7R"),
    BasicPassivePart("C", "0402", 22_000.0, "22nF", "C1532", "0402B223K500NT", "22nF ±10% 50V X7R", 10.0, 50.0, "X7R"),
    BasicPassivePart("C", "0402", 100_000.0, "100nF", "C1525", "CL05B104KO5NNNC", "100nF ±10% 16V X7R", 10.0, 16.0, "X7R"),
    BasicPassivePart("C", "0402", 1_000_000.0, "1uF", "C52923", "CL05A105KA5NQNC", "1uF ±10% 25V X5R", 10.0, 25.0, "X5R"),
    BasicPassivePart("C", "0402", 4_700_000.0, "4.7uF", "C23733", "CL05A475MP5NRNC", "4.7uF ±20% 10V X5R", 20.0, 10.0, "X5R"),
    BasicPassivePart("C", "0402", 10_000_000.0, "10uF", "C15525", "CL05A106MQ5NUNC", "10uF ±20% 6.3V X5R", 20.0, 6.3, "X5R"),
    # ---- Capacitors 0603 (MLCC) ----
    BasicPassivePart("C", "0603", 18.0, "18pF", "C1647", "CL10C180JB8NNNC", "18pF ±5% 50V C0G", 5.0, 50.0, "C0G"),
    BasicPassivePart("C", "0603", 22.0, "22pF", "C1653", "CL10C220JB8NNNC", "22pF ±5% 50V C0G", 5.0, 50.0, "C0G"),
    BasicPassivePart("C", "0603", 33.0, "33pF", "C1663", "CL10C330JB8NNNC", "33pF ±5% 50V C0G", 5.0, 50.0, "C0G"),
    BasicPassivePart("C", "0603", 1_000.0, "1nF", "C1588", "CL10B102KB8NNNC", "1nF ±10% 50V X7R", 10.0, 50.0, "X7R"),
    BasicPassivePart("C", "0603", 10_000.0, "10nF", "C1589", "CL10B103KB8NNNC", "10nF ±10% 50V X7R", 10.0, 50.0, "X7R"),
    BasicPassivePart("C", "0603", 22_000.0, "22nF", "C21122", "CL10B223KB8NNNC", "22nF ±10% 50V X7R", 10.0, 50.0, "X7R"),
    BasicPassivePart("C", "0603", 100_000.0, "100nF", "C14663", "CC0603KRX7R9BB104", "100nF ±10% 50V X7R", 10.0, 50.0, "X7R"),
    BasicPassivePart("C", "0603", 1_000_000.0, "1uF", "C15849", "CL10A105KB8NNNC", "1uF ±10% 50V X5R", 10.0, 50.0, "X5R"),
    BasicPassivePart("C", "0603", 2_200_000.0, "2.2uF", "C23630", "CL10A225KO8NNNC", "2.2uF ±10% 16V X5R", 10.0, 16.0, "X5R"),
    BasicPassivePart("C", "0603", 4_700_000.0, "4.7uF", "C19666", "CL10A475KO8NNNC", "4.7uF ±10% 16V X5R", 10.0, 16.0, "X5R"),
    BasicPassivePart("C", "0603", 10_000_000.0, "10uF", "C19702", "CL10A106KP8NNNC", "10uF ±10% 10V X5R", 10.0, 10.0, "X5R"),
    # ---- Capacitors 0805 (MLCC) ----
    BasicPassivePart("C", "0805", 100.0, "100pF", "C1790", "CL21C101JBANNNC", "100pF ±5% 50V C0G", 5.0, 50.0, "C0G"),
    BasicPassivePart("C", "0805", 10_000.0, "10nF", "C1710", "CL21B103KBANNNC", "10nF ±10% 50V X7R", 10.0, 50.0, "X7R"),
    BasicPassivePart("C", "0805", 100_000.0, "100nF", "C49678", "CC0805KRX7R9BB104", "100nF ±10% 50V X7R", 10.0, 50.0, "X7R"),
    BasicPassivePart("C", "0805", 1_000_000.0, "1uF", "C28323", "CL21B105KBFNNNE", "1uF ±10% 50V X7R", 10.0, 50.0, "X7R"),
    BasicPassivePart("C", "0805", 4_700_000.0, "4.7uF", "C1779", "CL21A475KAQNNNE", "4.7uF ±10% 25V X5R", 10.0, 25.0, "X5R"),
    BasicPassivePart("C", "0805", 10_000_000.0, "10uF", "C15850", "CL21A106KAYNNNE", "10uF ±10% 25V X5R", 10.0, 25.0, "X5R"),
    BasicPassivePart("C", "0805", 22_000_000.0, "22uF", "C45783", "CL21A226MAQNNNE", "22uF ±20% 25V X5R", 20.0, 25.0, "X5R"),
)
BASIC_PART_BY_CODE: dict[str, BasicPassivePart] = {p.lcsc_part: p for p in VERIFIED_BASIC_PARTS}


def _extract_lcsc_code(attrs: dict[str, Any]) -> str:
    for key in ("Supplier Part", "LCSC Part", "LCSC", "LCSC Part #", "立创编号", "立创商城编号", "BOM_Supplier Part"):
        val = str(attrs.get(key) or "").strip()
        if not val:
            continue
        m = _LCSC_CODE_RE.search(val)
        if m:
            return m.group(1).upper()
    return ""


def _classify_library(attrs: dict[str, Any], lcsc_part: str) -> str:
    """Return 'BASIC' | 'EXTENDED' | 'UNKNOWN' from bilingual JLCPCB library fields."""
    for key in ("JLCPCB Part Class", "Part Class", "SMT Type", "Library Type", "库别", "贴片库别", "立创贴片类型", "JLCPCB"):
        raw = str(attrs.get(key) or "").strip()
        if not raw:
            continue
        low = raw.lower()
        if "基础" in raw or "basic" in low:
            return "BASIC"
        if "扩展" in raw or "extended" in low:
            return "EXTENDED"
    if lcsc_part and lcsc_part in BASIC_PART_BY_CODE:
        return "BASIC"
    return "UNKNOWN"


def _parse_resistor_ohms(raw: str) -> float | None:
    text = (raw or "").strip()
    if not text:
        return None
    # Strip tolerance/power suffixes
    head = re.split(r"[±,;；\s]+(?=\d+%|\d+m?W|\d+V)", text, maxsplit=1)[0].strip()
    # BS-1852 notation e.g. 4k7, 2R2, 1M5, 10k, 100R, 0R
    m_bs = re.search(r"(?<![A-Za-z0-9.])(\d+)\s*([RrKkMmΩ]|Meg)\s*(\d*)(?![A-Za-z0-9])", head)
    m_std = re.search(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(mΩ|mOhm|mR|MΩ|MegΩ?|M|kΩ|kOhm|k|K|Ω|Ohm|R)?(?![A-Za-z0-9])", head)
    if m_bs and m_bs.group(3):
        unit = m_bs.group(2)
        val = float(f"{m_bs.group(1)}.{m_bs.group(3)}")
        mul = _res_unit_multiplier(unit)
        return val * mul if mul is not None else None
    if m_std:
        val = float(m_std.group(1))
        unit = m_std.group(2) or "Ω"
        mul = _res_unit_multiplier(unit)
        return val * mul if mul is not None else None
    return None


def _res_unit_multiplier(unit: str) -> float | None:
    u = unit.strip()
    if u in ("mΩ", "mOhm", "mR", "m"):
        return 1e-3
    if u in ("MΩ", "Meg", "MegΩ", "M"):
        return 1e6
    if u.lower() in ("k", "kω", "kohm"):
        return 1e3
    if u in ("Ω", "Ohm", "ohm", "R", "r", ""):
        return 1.0
    return None


def _parse_capacitor_pf(raw: str) -> float | None:
    text = (raw or "").strip()
    if not text:
        return None
    head = re.split(r"[±,;；\s]+(?=\d+%|\d+V|X[57]R|C0G|NP0)", text, maxsplit=1)[0].strip()
    m_bs = re.search(r"(?<![A-Za-z0-9.])(\d+)\s*([pPnNuUµμ])[Ff]?\s*(\d+)(?![A-Za-z0-9])", head)
    if m_bs:
        val = float(f"{m_bs.group(1)}.{m_bs.group(3)}")
        return val * _cap_unit_pf(m_bs.group(2))
    m_std = re.search(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*([pPnNuUµμ])[Ff]?(?![A-Za-z0-9])", head)
    if m_std:
        return float(m_std.group(1)) * _cap_unit_pf(m_std.group(2))
    m_code = re.fullmatch(r"(\d{2})(\d)", head)
    if m_code:
        return float(int(m_code.group(1)) * (10 ** int(m_code.group(2))))
    return None


def _cap_unit_pf(prefix: str) -> float:
    low = prefix.lower()
    if low == "p":
        return 1.0
    if low == "n":
        return 1_000.0
    if low in ("u", "µ", "μ"):
        return 1_000_000.0
    return 1.0


def _fmt_ohms(ohms: float) -> str:
    if ohms == 0.0:
        return "0Ω"
    if ohms >= 1e6:
        v = ohms / 1e6
        return f"{v:g}MΩ"
    if ohms >= 1e3:
        v = ohms / 1e3
        return f"{v:g}kΩ"
    if ohms < 1.0:
        return f"{ohms * 1e3:g}mΩ"
    return f"{ohms:g}Ω"


def _fmt_pf(pf: float) -> str:
    if pf >= 1_000_000.0:
        return f"{pf / 1_000_000.0:g}uF"
    if pf >= 1_000.0:
        return f"{pf / 1_000.0:g}nF"
    return f"{pf:g}pF"


def _extract_voltage_and_tol(attrs: dict[str, Any], raw_desc: str) -> tuple[float | None, float | None, bool]:
    volt: float | None = None
    for k in ("Voltage Rating", "Voltage", "额定电压", "LCSC Part Name", "Description"):
        s = str(attrs.get(k) or "")
        m = _VOLTAGE_RE.search(s)
        if m:
            volt = float(m.group(1))
            break
    if volt is None and raw_desc:
        m = _VOLTAGE_RE.search(raw_desc)
        if m:
            volt = float(m.group(1))

    tol: float | None = None
    for k in ("Tolerance", "精度", "LCSC Part Name", "Description"):
        s = str(attrs.get(k) or "")
        m = _TOL_RE.search(s)
        if m:
            tol = float(m.group(1))
            break
    is_thin_film = "薄膜" in raw_desc or "thin film" in raw_desc.lower() or str(attrs.get("Type") or "") == "薄膜电阻"
    return volt, tol, is_thin_film


def _is_ignored_non_smt(comp: ComponentItem, attrs: dict[str, Any], fp_title: str) -> str | None:
    """Return non-empty reason if component is a 0-pad mark/QR/non-BOM item that must never be flagged."""
    if len(comp.pads) == 0:
        return "0焊盘工艺/丝印/二维码标记"
    bom_flag = str(attrs.get("Add into BOM") or attrs.get("BOM") or "yes").strip().lower()
    if bom_flag in ("no", "false", "0", "否"):
        return "Add into BOM=no 非贴片料"
    des = (comp.designator or "").strip()
    blob = f"{des} {fp_title} {attrs.get('Name', '')} {attrs.get('Description', '')} {attrs.get('LCSC Part Name', '')}"
    if _NON_SMT_DESIGNATOR_RE.match(des) or _NON_SMT_TEXT_RE.search(blob):
        return "非阻容工艺/定位/二维码标记"
    return None


def _detect_passive_category(comp: ComponentItem, attrs: dict[str, Any], fp_title: str) -> str | None:
    """Return 'R' or 'C' strictly for 2-pad SMD resistors/capacitors."""
    if len(comp.pads) != 2 or any(p.is_through_hole for p in comp.pads):
        return None
    des = (comp.designator or "").strip().upper()
    fp_u = fp_title.upper()
    blob = f"{fp_u} {attrs.get('Type', '')} {attrs.get('LCSC Part Name', '')} {attrs.get('Description', '')}".upper()
    if any(tok in blob for tok in ("LED", "DIODE", "二极管", "发光", "IND", "电感", "FUSE", "保险丝", "BEAD", "磁珠", "电解", "TANT", "固态", "BD6.", "SMA", "SMB", "SOD")):
        return None
    if des.startswith(("L", "D", "LED", "FB", "F", "X", "Y", "Q", "U", "J", "H", "CN", "SW", "BT", "BZ")):
        return None
    if re.match(r"^R\d", des) or fp_u.startswith(("R0402", "R0603", "R0805", "RES-SMD")) or "电阻" in blob or "RESISTOR" in blob:
        return "R"
    if re.match(r"^C\d", des) or fp_u.startswith(("C0402", "C0603", "C0805", "CAP-SMD")) or "电容" in blob or "CAPACITOR" in blob or "MLCC" in blob:
        return "C"
    return None


def _verify_imperial_package(comp: ComponentItem, fp_title: str, sup_fp: str) -> tuple[str | None, str | None]:
    """Strictly verify imperial 0402/0603/0805 against physical 2-pad SMD geometry.

    Returns `(verified_imperial_pkg, skip_reason)`.
    """
    raw_pkg_blob = f"{sup_fp} {fp_title}".strip()
    if _METRIC_HINT_RE.search(raw_pkg_blob):
        for met, imp in _METRIC_TO_IMPERIAL.items():
            if met in raw_pkg_blob:
                text_pkg = imp
                break
        else:
            return None, f"封装标注为公制（{raw_pkg_blob}），防止与英制 0402/0603/0805 混淆"
    else:
        other_m = _OTHER_PKG_RE.search(raw_pkg_blob)
        imp_m = _IMPERIAL_PKG_RE.search(raw_pkg_blob)
        if other_m and not imp_m:
            return None, f"非 0402/0603/0805 目标封装（{other_m.group(1)}）"
        text_pkg = imp_m.group(1) if imp_m else None

    p0, p1 = comp.pads[0], comp.pads[1]
    pitch = math.hypot(p1.x - p0.x, p1.y - p0.y)
    pad_min = min(p0.width, p0.height, p1.width, p1.height)
    pad_max = max(p0.width, p0.height, p1.width, p1.height)

    geom_pkg: str | None = None
    for pkg, (p_lo, p_hi, mn_lo, mn_hi, mx_lo, mx_hi) in _IMPERIAL_PAD_ENVELOPES.items():
        if p_lo <= pitch <= p_hi and mn_lo <= pad_min <= mn_hi and mx_lo <= pad_max <= mx_hi:
            geom_pkg = pkg
            break

    if text_pkg is not None:
        if geom_pkg != text_pkg:
            return None, (
                f"封装文本标注 {text_pkg} 与实测焊盘中心距 {pitch:.1f} mil（匹配={geom_pkg or '无'}）不一致，"
                "已阻止错封装（如公制0603/0201）替换"
            )
        return text_pkg, None

    if geom_pkg is not None:
        return geom_pkg, None
    return None, f"焊盘几何（中心距 {pitch:.1f} mil）不在英制 0402/0603/0805 规范范围内"


def _collect_log_meta(file_path: Path | None) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    dev_attrs: dict[str, dict[str, Any]] = {}
    fp_titles: dict[str, str] = {}
    if file_path is None or not file_path.is_file():
        return dev_attrs, fp_titles
    for dtype, duuid, records in parse_log_documents(file_path):
        if dtype == "DEVICE":
            for rt, _rid, data in records:
                if rt == "META":
                    dev_attrs[duuid] = dict(data.get("attributes") or {})
        elif dtype == "FOOTPRINT":
            for rt, _rid, data in records:
                if rt == "META":
                    fp_titles[duuid] = str(data.get("title") or "")
    return dev_attrs, fp_titles


def _find_basic_match(
    category: str,
    package: str,
    value_num: float,
    voltage_v: float | None,
    tolerance_pct: float | None,
    is_thin_film: bool,
) -> tuple[BasicPassivePart | None, str, str | None]:
    """Return `(matched_part, match_kind, warning_or_none)`."""
    pool = [p for p in VERIFIED_BASIC_PARTS if p.category == category and p.package == package]
    if not pool:
        return None, "NONE", None

    def _rel_diff(a: float, b: float) -> float:
        if a == 0.0 and b == 0.0:
            return 0.0
        denom = max(abs(a), abs(b), 1e-12)
        return abs(a - b) / denom

    exact = [p for p in pool if _rel_diff(p.value_num, value_num) <= 1e-4]
    if exact:
        # Prefer higher voltage rating when multiple exist
        cand = sorted(exact, key=lambda p: (-(p.voltage_v or 0.0), p.tolerance_pct))[0]
        warnings: list[str] = []
        if category == "C" and voltage_v is not None and cand.voltage_v is not None and voltage_v > cand.voltage_v:
            return cand, "VOLTAGE_DOWNGRADE", f"原电容额定电压 {voltage_v:g}V 高于基础库件 {cand.voltage_v:g}V"
        if category == "R" and ((tolerance_pct is not None and tolerance_pct < cand.tolerance_pct) or is_thin_film):
            tol_txt = f"±{tolerance_pct:g}%" if tolerance_pct is not None else "薄膜"
            return (
                cand,
                "PRECISION_REVIEW",
                f"原电阻为 {tol_txt} 精密/薄膜电阻，基础库平替为 ±{cand.tolerance_pct:g}% 厚膜电阻，请确认非精密分压/采样后替换",
            )
        return cand, "EXACT", ("; ".join(warnings) if warnings else None)

    # Check near value within 3% (e.g. 22.1kΩ -> 22kΩ) for optional review only
    nearest = min(pool, key=lambda p: _rel_diff(p.value_num, value_num))
    diff_pct = _rel_diff(nearest.value_num, value_num) * 100.0
    if diff_pct <= 3.0:
        return (
            nearest,
            "NEAR_VALUE",
            f"阻/容值接近但不完全相等（相差 {diff_pct:.2f}%），请确认电路容差允许后再替换为 {nearest.value_label}",
        )
    return None, "NONE", None


@dataclass
class SmtReplacementGroup:
    group_key: str
    category: str
    package: str
    value_label: str
    current_lcsc: str
    current_mpn: str
    current_spec: str
    recommended_basic: BasicPassivePart
    match_kind: str  # "EXACT" | "PRECISION_REVIEW" | "VOLTAGE_DOWNGRADE" | "NEAR_VALUE"
    designators: list[str]
    quantity: int
    savings_cny: int
    warning: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_key": self.group_key,
            "category": self.category,
            "package": self.package,
            "value_label": self.value_label,
            "current_lcsc": self.current_lcsc,
            "current_mpn": self.current_mpn,
            "current_spec": self.current_spec,
            "recommended_basic": self.recommended_basic.to_dict(),
            "match_kind": self.match_kind,
            "designators": list(self.designators),
            "quantity": self.quantity,
            "savings_cny": self.savings_cny,
            "warning": self.warning,
        }


@dataclass
class SmtCostAuditResult:
    pcb_title: str
    total_components: int
    skipped_zero_pad_count: int
    ignored_marks: list[dict[str, str]] = field(default_factory=list)
    package_mismatch_skips: list[dict[str, str]] = field(default_factory=list)
    basic_passive_groups: int = 0
    extended_passive_groups: int = 0
    replaceable_group_count: int = 0
    replaceable_component_count: int = 0
    fee_per_group_cny: int = SMT_EXTENDED_FEE_CNY
    estimated_savings_cny: int = 0
    replaceable_groups: list[SmtReplacementGroup] = field(default_factory=list)
    conditional_groups: list[SmtReplacementGroup] = field(default_factory=list)
    unmatched_extended_passives: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pcb_title": self.pcb_title,
            "total_components": self.total_components,
            "skipped_zero_pad_count": self.skipped_zero_pad_count,
            "ignored_marks": list(self.ignored_marks),
            "package_mismatch_skips": list(self.package_mismatch_skips),
            "basic_passive_groups": self.basic_passive_groups,
            "extended_passive_groups": self.extended_passive_groups,
            "replaceable_group_count": self.replaceable_group_count,
            "replaceable_component_count": self.replaceable_component_count,
            "fee_per_group_cny": self.fee_per_group_cny,
            "estimated_savings_cny": self.estimated_savings_cny,
            "estimated_savings_rmb": self.estimated_savings_cny,
            "replaceable_groups": [g.to_dict() for g in self.replaceable_groups],
            "conditional_groups": [g.to_dict() for g in self.conditional_groups],
            "unmatched_extended_passives": list(self.unmatched_extended_passives),
        }


def audit_smt_cost(
    pcb: PcbModel,
    schematic: SchematicModel | None = None,
    *,
    sch_files: list[Path] | None = None,
) -> SmtCostAuditResult:
    """Analyze a `PcbModel` (+ optional `SchematicModel`) for JLCPCB Basic Part passive savings."""
    pcb_dev_attrs, fp_titles = _collect_log_meta(pcb.pcb_path)
    sch_dev_attrs: dict[str, dict[str, Any]] = {}
    for sf in sch_files or []:
        d_map, _ = _collect_log_meta(sf)
        sch_dev_attrs.update(d_map)

    ignored_marks: list[dict[str, str]] = []
    pkg_skips: list[dict[str, str]] = []
    zero_pad_cnt = 0
    basic_keys: set[str] = set()
    ext_keys: set[str] = set()

    exact_buckets: dict[str, dict[str, Any]] = {}
    cond_buckets: dict[str, dict[str, Any]] = {}
    unmatched_buckets: dict[str, dict[str, Any]] = {}

    for comp in sorted(pcb.components.values(), key=lambda c: c.designator or c.comp_id):
        des = comp.designator or comp.comp_id
        du = str(comp.attrs.get("Device") or "")
        sc = schematic.components.get(comp.designator) if schematic else None
        sdu = sc.device_uuid if sc else ""
        merged_attrs: dict[str, Any] = {}
        merged_attrs.update(sch_dev_attrs.get(sdu, {}))
        merged_attrs.update(pcb_dev_attrs.get(du, {}))
        if sc and sc.attrs:
            for k, v in sc.attrs.items():
                if v not in (None, ""):
                    merged_attrs.setdefault(k, v)
        for k, v in comp.attrs.items():
            if v not in (None, ""):
                merged_attrs[k] = v

        fp_title = fp_titles.get(comp.footprint_uuid, "")
        ignore_reason = _is_ignored_non_smt(comp, merged_attrs, fp_title)
        if ignore_reason is not None:
            if len(comp.pads) == 0:
                zero_pad_cnt += 1
            ignored_marks.append({"designator": des, "reason": ignore_reason})
            continue

        cat = _detect_passive_category(comp, merged_attrs, fp_title)
        if cat is None:
            continue

        lcsc_code = _extract_lcsc_code(merged_attrs)
        lib_cls = _classify_library(merged_attrs, lcsc_code)
        raw_val = str(
            merged_attrs.get("Value")
            or (sc.value if sc else "")
            or merged_attrs.get("LCSC Part Name")
            or merged_attrs.get("Name")
            or ""
        )
        raw_desc = " ".join(
            str(merged_attrs.get(k) or "")
            for k in ("LCSC Part Name", "Description", "Type", "Tolerance", "Voltage Rating")
        )
        val_num = _parse_resistor_ohms(raw_val) if cat == "R" else _parse_capacitor_pf(raw_val)
        if val_num is None:
            val_num = _parse_resistor_ohms(raw_desc) if cat == "R" else _parse_capacitor_pf(raw_desc)
        val_label = (_fmt_ohms(val_num) if cat == "R" else _fmt_pf(val_num)) if val_num is not None else (raw_val or "-")

        sup_fp = str(merged_attrs.get("Supplier Footprint") or (sc.footprint_name if sc else "") or "")
        group_id = lcsc_code or f"{cat}:{fp_title or sup_fp}:{val_label}"

        if lib_cls == "BASIC":
            basic_keys.add(group_id)
            continue
        if lib_cls != "EXTENDED":
            continue

        ext_keys.add(group_id)
        pkg, skip_reason = _verify_imperial_package(comp, fp_title, sup_fp)
        if pkg is None:
            pkg_skips.append({"designator": des, "lcsc_part": lcsc_code, "footprint": fp_title or sup_fp, "reason": skip_reason or "封装不匹配"})
            continue
        if val_num is None:
            unmatched_buckets.setdefault(
                group_id,
                {"lcsc_part": lcsc_code, "package": pkg, "category": cat, "value": raw_val, "designators": [], "reason": "未解析出阻容数值"},
            )["designators"].append(des)
            continue

        volt, tol, is_thin_film = _extract_voltage_and_tol(merged_attrs, raw_desc)
        match_part, match_kind, warn_msg = _find_basic_match(cat, pkg, val_num, volt, tol, is_thin_film)
        mpn = str(merged_attrs.get("Manufacturer Part") or (sc.part_number if sc else "") or "")
        spec = str(merged_attrs.get("LCSC Part Name") or raw_val or val_label)

        if match_part is None:
            unmatched_buckets.setdefault(
                group_id,
                {"lcsc_part": lcsc_code, "package": pkg, "category": cat, "value": val_label, "designators": [], "reason": "基础库暂无同规格收录"},
            )["designators"].append(des)
            continue

        target_map = exact_buckets if match_kind == "EXACT" else cond_buckets
        bucket = target_map.get(group_id)
        if bucket is None:
            bucket = {
                "group_key": group_id,
                "category": cat,
                "package": pkg,
                "value_label": val_label,
                "current_lcsc": lcsc_code or "-",
                "current_mpn": mpn,
                "current_spec": spec,
                "recommended_basic": match_part,
                "match_kind": match_kind,
                "designators": [],
                "warning": warn_msg,
            }
            target_map[group_id] = bucket
        bucket["designators"].append(des)

    replaceable_groups = [
        SmtReplacementGroup(
            **{k: v for k, v in b.items()},
            quantity=len(b["designators"]),
            savings_cny=SMT_EXTENDED_FEE_CNY,
        )
        for b in exact_buckets.values()
    ]
    conditional_groups = [
        SmtReplacementGroup(
            **{k: v for k, v in b.items()},
            quantity=len(b["designators"]),
            savings_cny=0,
        )
        for b in cond_buckets.values()
    ]
    rep_comp_cnt = sum(g.quantity for g in replaceable_groups)
    savings = len(replaceable_groups) * SMT_EXTENDED_FEE_CNY

    return SmtCostAuditResult(
        pcb_title=pcb.title,
        total_components=len(pcb.components),
        skipped_zero_pad_count=zero_pad_cnt,
        ignored_marks=ignored_marks,
        package_mismatch_skips=pkg_skips,
        basic_passive_groups=len(basic_keys),
        extended_passive_groups=len(ext_keys),
        replaceable_group_count=len(replaceable_groups),
        replaceable_component_count=rep_comp_cnt,
        fee_per_group_cny=SMT_EXTENDED_FEE_CNY,
        estimated_savings_cny=savings,
        replaceable_groups=replaceable_groups,
        conditional_groups=conditional_groups,
        unmatched_extended_passives=list(unmatched_buckets.values()),
    )


def analyze_project_smt_cost(
    target: str | Path,
    *,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
) -> dict[str, Any]:
    """Run T7-A SMT Extended-to-Basic cost-saving analysis on `.eprj3` or `.epcb2`."""
    path = Path(target)
    if path.is_file() and (path.name.lower().endswith(".epcb2") or path.name.lower().endswith(".epcb2.bak")):
        pcb = load_pcb_file(path)
        res = audit_smt_cost(pcb)
        d = res.to_dict()
        return {
            "ok": True,
            "project": path.stem,
            "pcb_count": 1,
            "selected_pcb_index": 0,
            **d,
            "boards": [d],
        }

    proj = load_eprj3_project(path)
    if not proj.pcbs:
        raise FileNotFoundError(f"工程 {target} 中未找到 PCB 文件")

    sel_idx = 0
    if pcb_index is not None:
        if pcb_index < 0 or pcb_index >= len(proj.pcbs):
            raise ValueError(f"pcb_index 超出范围：{pcb_index}")
        sel_idx = pcb_index
    elif pcb_title and pcb_title.strip():
        needle = pcb_title.strip().lower()
        found = next(
            (i for i, p in enumerate(proj.pcbs) if needle in {p.title.strip().lower(), p.pcb_path.stem.lower()}),
            None,
        )
        if found is None:
            raise ValueError(f"未找到匹配的 PCB 板卡：{pcb_title}")
        sel_idx = found

    pcb = proj.pcbs[sel_idx]
    res = audit_smt_cost(pcb, proj.schematic, sch_files=proj.sch_files)
    d = res.to_dict()
    return {
        "ok": True,
        "project": proj.name,
        "pcb_count": len(proj.pcbs),
        "selected_pcb_index": sel_idx,
        **d,
        "boards": [d],
    }
