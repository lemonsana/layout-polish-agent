"""Datasheet-constraint checks: compare the real board against a chip's
constraint sheet (see ``constraint_sheet.py`` for the data model).

Pure functions over a parsed ``PcbModel``; no disk writes, no network.
Severity discipline (the multilayer A/B/C discipline):
- Deterministic MUST contradictions -> ERROR: exposed pad not on GND, tab
  grounded, catch diode missing, bootstrap cap missing, pin-net mismatch.
- Numeric guidance without a hard minimum -> WARN: AMS1117 output cap
  below 22uF; ME6210 caps below the 10uF test-condition value (worded
  honestly as a test condition, never as a stated minimum); MP1584EN
  inductor outside the Table 3 union range.
- Qualitative "as close as possible" layout rules -> measurements only,
  never violations: input-cap-to-VIN distance, FB clearance vs inductor,
  switching-loop bbox area, thermal vias under the exposed pad, tab copper
  area.  A measurement carries verdict MEASURED or CANNOT_JUDGE, never a
  pass/fail.

Split of responsibilities (so M3 and M5 never double-report the same rule):
- M3 (``constraint_checks_m3.check_ic_constraints``): pin-net match,
  exposed-pad GND, tab not grounded, INPUT cap value, input-cap-close.
- M5 (``constraint_checks_m5.check_power_module_constraints``): OUTPUT
  cap value, inductor value, bootstrap cap, catch diode, FB clearance,
  loop area, thermal vias, tab copper area.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

from ..agent.domain_semantics import PowerModuleCandidate
from ..optimizers.geometry2d import aabb_distance, pad_world_aabb
from ..parser.eprj3_loader import ComponentItem, PadWorld, PcbModel
from .constraint_sheet import (
    ConstraintSheet,
    parse_capacitance_uF,
    parse_inductance_uH,
    parse_nominal_voltage_v,
)
from .copper_index import CopperLayerIndex
from .power_graph import GND_NET_RE, MIL_TO_MM

__all__ = [
    "ConstraintFinding",
    "_check_cap_value",
    "_check_exposed_pad",
    "_check_pin_net_match",
    "_check_tab",
    "_caps_on_net",
    "_cap_sum_uF",
    "_comp_bbox",
    "_is_cap",
    "_is_diode",
    "_is_gnd",
    "_measurement",
    "_pads_by_num",
    "_pin_net",
    "_tab_pad",
    "_thermal_pad",
]

_THERMAL_PAD_NUMS = frozenset({"EP", "PAD", "EXPOSED", "THERMAL", "9"})


@dataclass
class ConstraintFinding:
    """One datasheet-constraint violation found on the real board."""

    code: str  # DS_* (e.g. DS_BOOTSTRAP_CAP_MISSING)
    severity: str  # ERROR | WARN
    title: str
    detail: str
    recommendation: str
    constraint_id: str
    datasheet_ref: str
    designator: str = ""
    pin_num: str = ""  # datasheet pin number of the affected pad, "" when N/A
    x_mil: float | None = None
    y_mil: float | None = None
    layer_id: int | None = None
    net_name: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "code": self.code,
            "severity": self.severity,
            "title": self.title,
            "detail": self.detail,
            "recommendation": self.recommendation,
            "constraint_id": self.constraint_id,
            "datasheet_ref": self.datasheet_ref,
            "designator": self.designator,
            "net_name": self.net_name,
            "pin_num": self.pin_num,
        }
        if self.x_mil is not None:
            out["x_mil"] = self.x_mil
        if self.y_mil is not None:
            out["y_mil"] = self.y_mil
        if self.layer_id is not None:
            out["layer_id"] = self.layer_id
        return out


# ---------------------------------------------------------------- helpers

def _is_gnd(net: str | None, gnd_names: set[str] | None) -> bool:
    if not net:
        return False
    if gnd_names is not None and net in gnd_names:
        return True
    return GND_NET_RE.search(net) is not None


def _is_cap(comp: ComponentItem) -> bool:
    """Capacitor by designator (C1, C2...; not CN/CON connectors)."""
    des = comp.designator.strip().upper()
    return bool(re.match(r"^C\d", des)) and not des.startswith(("CN", "CON", "CARD", "CR"))


def _is_diode(comp: ComponentItem) -> bool:
    """Diode by designator, same convention as domain_semantics (D + 2 pads)."""
    return bool(re.match(r"^D\d", comp.designator.strip(), re.I)) and len(comp.pads) == 2


def _pads_by_num(comp: ComponentItem) -> dict[str, PadWorld]:
    return {p.pad_num.strip().upper(): p for p in comp.pads if p.pad_num}


def _bbox_union(boxes: list[tuple[float, float, float, float]]) -> tuple[float, float, float, float] | None:
    if not boxes:
        return None
    return (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )


def _comp_bbox(comp: ComponentItem) -> tuple[float, float, float, float] | None:
    return _bbox_union([pad_world_aabb(p) for p in comp.pads])


def _pin_net(comp: ComponentItem, pin_map: dict, role: str) -> str | None:
    pads = _pads_by_num(comp)
    for pin in pin_map.get("pins", []):
        if pin.get("role") == role:
            pad = pads.get(str(pin.get("num", "")).strip().upper())
            if pad is not None:
                return pad.net_name
    return None


def _caps_on_net(pcb: PcbModel, net: str) -> list[ComponentItem]:
    out: list[ComponentItem] = []
    for comp in pcb.components.values():
        if not _is_cap(comp):
            continue
        if any(p.net_name == net for p in comp.pads):
            out.append(comp)
    return out


def _cap_sum_uF(
    pcb: PcbModel, net: str, values_by_des: dict[str, str] | None
) -> tuple[float, list[tuple[str, float]], list[str]]:
    """Sum parseable cap values on a net. Returns (total, [(des, uF)], unknown)."""
    total = 0.0
    known: list[tuple[str, float]] = []
    unknown: list[str] = []
    for comp in _caps_on_net(pcb, net):
        value = parse_capacitance_uF((values_by_des or {}).get(comp.designator))
        if value is None:
            unknown.append(comp.designator)
        else:
            total += value
            known.append((comp.designator, value))
    return total, known, unknown


def _thermal_pad(comp: ComponentItem, sheet: ConstraintSheet) -> PadWorld | None:
    """Find the exposed/thermal pad: by pin number, else the dominant pad."""
    if sheet.thermal_pad is None:
        return None
    pads = _pads_by_num(comp)
    for num in _THERMAL_PAD_NUMS:
        if num in pads:
            return pads[num]
    if not comp.pads:
        return None
    areas = sorted((p.width * p.height for p in comp.pads), reverse=True)
    if len(areas) >= 2 and areas[0] >= 2.0 * areas[1]:
        return max(comp.pads, key=lambda p: p.width * p.height)
    return None


def _tab_pad(comp: ComponentItem, sheet: ConstraintSheet) -> PadWorld | None:
    pads = _pads_by_num(comp)
    for pin_map in sheet.pin_maps:
        for pin in pin_map.get("pins", []):
            if pin.get("is_tab"):
                pad = pads.get(str(pin.get("num", "")).strip().upper())
                if pad is not None:
                    return pad
    return None


def _measurement(
    kind: str,
    constraint: dict,
    sheet: ConstraintSheet,
    designator: str,
    verdict: str,
    measured: dict[str, Any],
    note: str = "",
) -> dict[str, Any]:
    return {
        "kind": kind,
        "constraint_id": constraint.get("id", ""),
        "designator": designator,
        "datasheet": sheet.datasheet_ref(constraint),
        "verdict": verdict,
        "measured": measured,
        "note": note,
    }


# ------------------------------------------------------- shared rule checks

def _check_pin_net_match(
    comp: ComponentItem, sheet: ConstraintSheet, gnd_names: set[str] | None
) -> tuple[list[ConstraintFinding], str | None]:
    """Pin-net match over every documented package variant.

    A variant fits when every pin's pad sits on a net of the right role
    (power_ground pins on GND; every other pin NOT on GND).  Returns the
    fitting package name, or findings for the best-fitting variant.
    """
    constraint = next(iter(sheet.checks_of_kind("pin_net_match")), None)
    if constraint is None:
        return [], None
    pads = _pads_by_num(comp)
    best: tuple[int, dict, list[ConstraintFinding]] | None = None
    any_matched = False
    for pin_map in sheet.pin_maps:
        failures: list[ConstraintFinding] = []
        matched = 0
        for pin in pin_map.get("pins", []):
            pad = pads.get(str(pin.get("num", "")).strip().upper())
            if pad is None:
                continue  # footprint renumbered / pin unconnected: cannot judge
            matched += 1
            role = pin.get("role")
            if role == "power_ground":
                bad = not _is_gnd(pad.net_name, gnd_names)
            else:
                bad = _is_gnd(pad.net_name, gnd_names)
            if bad:
                failures.append(
                    ConstraintFinding(
                        code="DS_PIN_NET_MISMATCH",
                        severity="ERROR",
                        title=f"{comp.designator} 引脚 {pin.get('num')}（{pin.get('name')}）所在网络与数据手册不符",
                        detail=(
                            f"引脚 {pin.get('num')} {pin.get('name')}（功能 {role}）落在网络 "
                            f"'{pad.net_name}' 上，与数据手册规定的引脚功能矛盾。"
                            f"封装变体：{pin_map.get('package')}。"
                        ),
                        recommendation=(
                            "对照数据手册引脚表核对封装引脚定义；引脚接错或对地短路是"
                            "板级错误，不是外观问题。"
                        ),
                        constraint_id=constraint.get("id", ""),
                        datasheet_ref=sheet.datasheet_ref(constraint),
                        designator=comp.designator,
                        pin_num=str(pin.get("num", "")),
                        x_mil=pad.x,
                        y_mil=pad.y,
                        layer_id=pad.layer_id,
                        net_name=pad.net_name,
                    )
                )
        if matched:
            any_matched = True
        if not failures and matched:
            return [], str(pin_map.get("package"))
        if matched and (best is None or len(failures) < best[0]):
            best = (len(failures), pin_map, failures)
    if best is None:
        # No variant had even one identifiable pin: cannot judge at all.
        return [], None
    return best[2], None


def _check_exposed_pad(
    comp: ComponentItem, sheet: ConstraintSheet, gnd_names: set[str] | None
) -> tuple[list[ConstraintFinding], dict[str, Any] | None]:
    constraint = next(iter(sheet.checks_of_kind("exposed_pad_gnd")), None)
    if constraint is None or sheet.thermal_pad is None:
        return [], None
    pad = _thermal_pad(comp, sheet)
    if pad is None:
        return [], _measurement(
            "exposed_pad_gnd", constraint, sheet, comp.designator,
            "CANNOT_JUDGE", {},
            "封装中未识别出散热焊盘（无 EP/PAD 引脚，也无明显大焊盘）——无法执行焊盘接地检查。",
        )
    if _is_gnd(pad.net_name, gnd_names):
        return [], _measurement(
            "exposed_pad_gnd", constraint, sheet, comp.designator,
            "MEASURED", {"net": pad.net_name},
            "散热焊盘已接地，符合要求。",
        )
    return [
        ConstraintFinding(
            code="DS_EXPOSED_PAD_GND",
            severity="ERROR",
            title=f"{comp.designator} 散热焊盘未接 GND",
            detail=(
                f"{sheet.mpn} 的散热焊盘落在网络 '{pad.net_name}' 上，不是地网络。"
                "数据手册要求该焊盘接 GND 平面以获得最佳散热性能。"
            ),
            recommendation="把散热焊盘接到 GND 平面，并按布线指南在焊盘下加散热过孔阵列。",
            constraint_id=constraint.get("id", ""),
            datasheet_ref=sheet.datasheet_ref(constraint),
            designator=comp.designator,
            pin_num="EP",
            x_mil=pad.x,
            y_mil=pad.y,
            layer_id=pad.layer_id,
            net_name=pad.net_name,
        )
    ], None


def _check_tab(
    comp: ComponentItem, sheet: ConstraintSheet, gnd_names: set[str] | None
) -> list[ConstraintFinding]:
    constraint = next(iter(sheet.checks_of_kind("tab_not_grounded")), None)
    if constraint is None:
        return []
    pad = _tab_pad(comp, sheet)
    if pad is None:
        return []
    if not _is_gnd(pad.net_name, gnd_names):
        return []
    tab_num = ""
    for pin_map in sheet.pin_maps:
        for pin in pin_map.get("pins", []):
            if pin.get("is_tab"):
                tab_num = str(pin.get("num", ""))
                break
        if tab_num:
            break
    return [
        ConstraintFinding(
            code="DS_TAB_GROUNDED",
            severity="ERROR",
            title=f"{comp.designator} 散热片接地——输出短路",
            detail=(
                f"{sheet.mpn} 的 SOT-223 TAB 是输出端（VOUT），但其焊盘（引脚 {tab_num}）"
                f"落在地网络 '{pad.net_name}' 上。TAB 接地等于把稳压器输出直接短路到地。"
            ),
            recommendation="把 TAB 焊盘从地网络移到 VOUT 网络；TAB 是输出端，不是接地端。",
            constraint_id=constraint.get("id", ""),
            datasheet_ref=sheet.datasheet_ref(constraint),
            designator=comp.designator,
            pin_num=tab_num,
            x_mil=pad.x,
            y_mil=pad.y,
            layer_id=pad.layer_id,
            net_name=pad.net_name,
        )
    ]


def _check_cap_value(
    pcb: PcbModel,
    comp: ComponentItem,
    sheet: ConstraintSheet,
    constraint: dict,
    net: str | None,
    values_by_des: dict[str, str] | None,
) -> tuple[list[ConstraintFinding], dict[str, Any]]:
    net_role = constraint["check"]["net_role"]
    min_uF = float(constraint["check"]["min_uF"])
    basis = constraint["check"]["basis"]
    if net is None:
        return [], _measurement(
            f"cap_value_{net_role}", constraint, sheet, comp.designator,
            "CANNOT_JUDGE", {},
            f"无法从 {comp.designator} 的引脚识别 {net_role} 侧网络——电容检查无法执行。",
        )
    total, known, unknown = _cap_sum_uF(pcb, net, values_by_des)
    measured = {
        "net": net,
        "total_uF": round(total, 4),
        "min_uF": min_uF,
        "caps": [f"{d}={v}µF" for d, v in known],
        "unknown_value_caps": unknown,
    }
    if values_by_des is None:
        return [], _measurement(
            f"cap_value_{net_role}", constraint, sheet, comp.designator,
            "CANNOT_JUDGE", measured,
            "未提供原理图容值，电容值未知——电容检查无法执行。",
        )
    if not known:
        return [], _measurement(
            f"cap_value_{net_role}", constraint, sheet, comp.designator,
            "CANNOT_JUDGE", measured,
            f"网络 '{net}' 上没有电容带有可解析的容值——电容检查无法执行。",
        )
    if total >= min_uF:
        note = f"{net_role} 侧电容 {total}µF，满足数据手册 {min_uF}µF。"
        if unknown:
            note += f"（{', '.join(unknown)} 容值未知，未计入。）"
        return [], _measurement(
            f"cap_value_{net_role}", constraint, sheet, comp.designator,
            "MEASURED", measured, note,
        )
    if basis == "requirement":
        detail = (
            f"{net_role} 侧网络 '{net}' 的总电容为 {total}µF "
            f"（{', '.join(f'{d}={v}µF' for d, v in known)}），低于数据手册"
            f"为保证全工况稳定而要求的 {min_uF}µF。"
        )
    else:  # test_condition -- worded honestly, never as a stated minimum
        detail = (
            f"{net_role} 侧网络 '{net}' 的总电容为 {total}µF "
            f"（{', '.join(f'{d}={v}µF' for d, v in known)}），低于数据手册"
            f"电气特性表的测试条件 {min_uF}µF。数据手册并未规定最小电容值——"
            "这是一条对照测试条件的提醒，不是违反明文规定的违规。"
        )
    finding = ConstraintFinding(
        code=f"DS_{net_role.upper()}_CAP_VALUE",
        severity="WARN",
        title=f"{comp.designator} {net_role} 侧电容 {total}µF，低于数据手册 {min_uF}µF",
        detail=detail,
        recommendation=(
            f"把 {net_role} 侧电容提高到至少 {min_uF}µF（见数据手册应用章节）。"
        ),
        constraint_id=constraint.get("id", ""),
        datasheet_ref=sheet.datasheet_ref(constraint),
        designator=comp.designator,
        x_mil=comp.x,
        y_mil=comp.y,
        layer_id=comp.layer_id,
        net_name=net,
    )
    note = "低于数据手册值；见对应告警。"
    if unknown:
        note += f"（{', '.join(unknown)} 容值未知，未计入。）"
    return [finding], _measurement(
        f"cap_value_{net_role}", constraint, sheet, comp.designator,
        "MEASURED", measured, note,
    )


