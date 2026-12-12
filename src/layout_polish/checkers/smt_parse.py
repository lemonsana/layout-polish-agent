"""Parsing/classification helpers for the SMT Basic-Part advisor.

Pure and deterministic: attribute extraction, passive value parsing,
bilingual Basic/Extended library classification, and strict physical
imperial-package verification against measured 2-pad SMD geometry
(anti wrong-footprint, e.g. metric 0603 = imperial 0201).  No disk
writes, no network.
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

from layout_polish.checkers.smt_catalog import BASIC_PART_BY_CODE
from layout_polish.parser.eprj3_loader import ComponentItem, parse_log_documents
from layout_polish.parser.esch2_loader import SchComponent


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




def merge_component_attrs(
    comp: ComponentItem,
    *,
    pcb_dev_attrs: dict[str, dict[str, Any]],
    sch_dev_attrs: dict[str, dict[str, Any]],
    schematic_comp: SchComponent | None,
) -> dict[str, Any]:
    """Merge DEVICE attributes for one component.

    Precedence (lowest to highest): paired-schematic DEVICE attrs,
    PCB DEVICE attrs, schematic component attrs (fill-only), PCB
    component attrs.  Callers must pass only the *paired* sheet's
    attributes (see ``board_select.select_board``) so another board's
    parts never leak in.
    """
    merged: dict[str, Any] = {}
    if schematic_comp is not None:
        merged.update(sch_dev_attrs.get(schematic_comp.device_uuid, {}))
    merged.update(pcb_dev_attrs.get(str(comp.attrs.get("Device") or ""), {}))
    if schematic_comp is not None and schematic_comp.attrs:
        for key, val in schematic_comp.attrs.items():
            if val not in (None, ""):
                merged.setdefault(key, val)
    for key, val in comp.attrs.items():
        if val not in (None, ""):
            merged[key] = val
    return merged


# Public aliases for cross-module consumers (single implementation).
extract_lcsc_code = _extract_lcsc_code
collect_log_meta = _collect_log_meta
