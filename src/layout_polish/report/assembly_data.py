"""Assembly-drawing component/BOM data collection.

Enriches parsed PCB components with value/package/LCSC metadata from
the paired schematic sheet (see ``board_select``) and groups them into
a soldering checklist.  Visualization data only -- not a manufacturing
sign-off.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from layout_polish.checkers.smt_parse import (
    collect_log_meta,
    extract_lcsc_code,
    merge_component_attrs,
)
from layout_polish.parser.eprj3_loader import PadWorld, PcbModel
from layout_polish.parser.esch2_loader import SchematicModel

_NON_BOM_RE = re.compile(r"^(?:QR|FID|MARK|LOGO|BARCODE|MH|HOLE|SCREW)\d*$", re.I)
_PKG_CLEAN_RE = re.compile(r"(?<![A-Za-z0-9])([RC]?(?:0201|0402|0603|0805|1206|1210|2512))(?![0-9])", re.I)
_POLARIZED_DES_RE = re.compile(r"^(?:D|LED|ZD|TVS|U|IC|Q|M|J|CN|P|H|CON|BT|BAT|Y|X|BZ|LS)\d*", re.I)

def _esc(val: Any) -> str:
    return html.escape(str(val), quote=True)


def _clean_package(fp_title: str, sup_fp: str) -> str:
    raw = (sup_fp or fp_title or "").strip()
    if not raw:
        return "-"
    # Strip trailing footprint noise like CAP-SMD_L1.6-W0.8 or _C12345 if overly long
    if len(raw) <= 28:
        return raw
    m = _PKG_CLEAN_RE.search(raw)
    if m:
        return m.group(1).upper().lstrip("RC") if len(m.group(1)) == 5 and m.group(1)[0].upper() in ("R", "C") else m.group(1)
    return raw[:28] + "…"


def _extract_value_label(merged_attrs: dict[str, Any], sc_val: str, fp_title: str) -> str:
    for key in ("Value", "Resistance", "Capacitance", "标称值", "阻值", "容值", "参数", "Comment", "Name"):
        v = str(merged_attrs.get(key) or "").strip()
        if v and v not in ("?", "-", "None"):
            return v
    if sc_val and sc_val.strip():
        return sc_val.strip()
    for key in ("Manufacturer Part", "BOM_Manufacturer Part", "Device Name", "Title"):
        v = str(merged_attrs.get(key) or "").strip()
        if v and v not in ("?", "-", "None"):
            return v
    return fp_title or "-"


def _select_pin1_pad(pads: list[PadWorld]) -> PadWorld | None:
    if len(pads) < 2:
        return pads[0] if pads else None
    for preferred in ("1", "A1", "+", "A", "K", "P1"):
        for p in pads:
            if p.pad_num.strip().upper() == preferred:
                return p
    # Fallback: pad with lowest numeric id if available, else first pad
    numeric = []
    for p in pads:
        try:
            numeric.append((int(p.pad_num.strip()), p))
        except ValueError:
            pass
    if numeric:
        numeric.sort(key=lambda pair: pair[0])
        return numeric[0][1]
    return pads[0]


@dataclass
class AssemblyComponentInfo:
    comp_id: str
    designator: str
    layer_id: int
    side: str  # "top" | "bottom"
    x: float
    y: float
    angle: float
    value_label: str
    package: str
    lcsc_part: str
    mpn: str
    has_through_hole: bool
    pad_count: int
    is_polarized: bool
    group_key: str = ""
    attrs: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "comp_id": self.comp_id,
            "designator": self.designator,
            "layer_id": self.layer_id,
            "side": self.side,
            "x": round(self.x, 2),
            "y": round(self.y, 2),
            "angle": round(self.angle, 1),
            "value_label": self.value_label,
            "package": self.package,
            "lcsc_part": self.lcsc_part,
            "mpn": self.mpn,
            "has_through_hole": self.has_through_hole,
            "pad_count": self.pad_count,
            "group_key": self.group_key,
        }


@dataclass
class AssemblyBomGroup:
    group_key: str
    side: str  # "top" | "bottom"
    value_label: str
    package: str
    lcsc_part: str
    mpn: str
    quantity: int
    designators: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_key": self.group_key,
            "side": self.side,
            "value_label": self.value_label,
            "package": self.package,
            "lcsc_part": self.lcsc_part,
            "mpn": self.mpn,
            "quantity": self.quantity,
            "designators": list(self.designators),
        }


def build_assembly_data(
    pcb: PcbModel,
    schematic: SchematicModel | None = None,
    *,
    sch_files: list[Path] | None = None,
) -> tuple[dict[str, AssemblyComponentInfo], list[AssemblyBomGroup]]:
    """Collect enriched component metadata & value/package soldering BOM groups for a `PcbModel`."""
    pcb_dev_attrs, fp_titles = collect_log_meta(pcb.pcb_path)
    sch_dev_attrs: dict[str, dict[str, Any]] = {}
    for sf in sch_files or []:
        d_map, _ = collect_log_meta(sf)
        sch_dev_attrs.update(d_map)

    info_by_id: dict[str, AssemblyComponentInfo] = {}
    buckets: dict[str, dict[str, Any]] = {}

    for comp in sorted(pcb.components.values(), key=lambda c: c.designator or c.comp_id):
        des = (comp.designator or comp.comp_id).strip()
        sc = schematic.components.get(comp.designator) if schematic else None
        merged_attrs = merge_component_attrs(
            comp,
            pcb_dev_attrs=pcb_dev_attrs,
            sch_dev_attrs=sch_dev_attrs,
            schematic_comp=sc,
        )

        fp_title = fp_titles.get(comp.footprint_uuid, "")
        sup_fp = str(merged_attrs.get("Supplier Footprint") or "")
        pkg = _clean_package(fp_title, sup_fp)
        val_label = _extract_value_label(merged_attrs, sc.value if sc else "", fp_title)
        lcsc = extract_lcsc_code(merged_attrs) or "-"
        mpn = str(merged_attrs.get("Manufacturer Part") or merged_attrs.get("BOM_Manufacturer Part") or "").strip()

        side = "bottom" if comp.layer_id == 2 else "top"
        has_tht = any(p.is_through_hole for p in comp.pads)
        pad_nums_upper = {p.pad_num.strip().upper() for p in comp.pads}
        is_polarized = (
            len(comp.pads) >= 3
            or bool(_POLARIZED_DES_RE.match(des))
            or bool(pad_nums_upper & {"+", "-", "A", "K", "A1"})
        )

        # Exclude 0-pad graphics/QR codes and explicit Add into BOM=no parts from solder checklist
        bom_flag = str(merged_attrs.get("Add into BOM") or merged_attrs.get("BOM") or "yes").strip().lower()
        include_in_bom = len(comp.pads) > 0 and bom_flag not in ("no", "false", "0", "否") and not _NON_BOM_RE.match(des)

        group_key = f"{side}|{val_label}|{pkg}|{lcsc}" if include_in_bom else ""
        info = AssemblyComponentInfo(
            comp_id=comp.comp_id,
            designator=des,
            layer_id=comp.layer_id,
            side=side,
            x=comp.x,
            y=comp.y,
            angle=comp.angle,
            value_label=val_label,
            package=pkg,
            lcsc_part=lcsc,
            mpn=mpn,
            has_through_hole=has_tht,
            pad_count=len(comp.pads),
            is_polarized=is_polarized,
            group_key=group_key,
            attrs=merged_attrs,
        )
        info_by_id[comp.comp_id] = info

        if include_in_bom:
            b = buckets.get(group_key)
            if b is None:
                b = {
                    "group_key": group_key,
                    "side": side,
                    "value_label": val_label,
                    "package": pkg,
                    "lcsc_part": lcsc,
                    "mpn": mpn,
                    "designators": [],
                }
                buckets[group_key] = b
            b["designators"].append(des)

    groups = [
        AssemblyBomGroup(
            group_key=b["group_key"],
            side=b["side"],
            value_label=b["value_label"],
            package=b["package"],
            lcsc_part=b["lcsc_part"],
            mpn=b["mpn"],
            quantity=len(b["designators"]),
            designators=list(b["designators"]),
        )
        for b in sorted(
            buckets.values(),
            key=lambda x: (0 if x["side"] == "top" else 1, x["package"], x["value_label"], x["designators"][0]),
        )
    ]
    return info_by_id, groups


