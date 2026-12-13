"""M3 entry point for datasheet-constraint checks.

``check_ic_constraints`` runs the decoupling-relevant subset of a chip's
constraint sheet for one IC: pin-net match, exposed-pad GND, tab not
grounded, INPUT cap value, and the input-cap-close measurement.
"""

from __future__ import annotations

import math
from typing import Any

from ..parser.eprj3_loader import ComponentItem, PcbModel
from .constraint_checks import (
    ConstraintFinding,
    ConstraintResolutionContext,
    _capability_measurements,
    _capability_verdict,
    _caps_on_net,
    _check_cap_value,
    _check_exposed_pad,
    _check_pin_net_match,
    _check_tab,
    _measurement,
    _needs_note,
    _pads_by_num,
    _pin_net,
    resolve_sheet_for_component,
)
from .constraint_sheet import ConstraintSheet
from .power_graph import MIL_TO_MM

__all__ = ["check_ic_constraints"]

# ------------------------------------------------------------ M3 entry point

def check_ic_constraints(
    pcb: PcbModel,
    comp: ComponentItem,
    sheet: ConstraintSheet,
    *,
    values_by_des: dict[str, str] | None = None,
    gnd_names: set[str] | None = None,
    resolution_ctx: ConstraintResolutionContext | None = None,
    user_constraints: Any = None,
    resolution_log: Any = None,
) -> tuple[list[ConstraintFinding], list[dict[str, Any]]]:
    """M3 entry: pin-net match, exposed-pad GND, tab not grounded, INPUT cap
    value, and the input-cap-close measurement for one IC."""
    sheet, _applied = resolve_sheet_for_component(
        sheet, comp.designator, resolution_ctx=resolution_ctx,
        user_constraints=user_constraints, resolution_log=resolution_log,
    )
    findings: list[ConstraintFinding] = []
    measurements: list[dict[str, Any]] = []

    pin_findings, fitting_package, pin_needs = _check_pin_net_match(
        comp, sheet, gnd_names
    )
    findings.extend(pin_findings)
    if pin_needs is not None:
        measurements.append(pin_needs)
    if fitting_package is not None:
        measurements.append({
            "kind": "pin_net_match",
            "constraint_id": "pin_map",
            "designator": comp.designator,
            "datasheet": f"{sheet.mpn} Pin Assignment",
            "verdict": "MEASURED",
            "measured": {"package": fitting_package},
            "note": f"Pin assignment matches the {fitting_package} variant.",
        })
    elif not pin_findings and pin_needs is None:
        measurements.append({
            "kind": "pin_net_match",
            "constraint_id": "pin_map",
            "designator": comp.designator,
            "datasheet": f"{sheet.mpn} Pin Assignment",
            "verdict": "CANNOT_JUDGE",
            "measured": {},
            "note": "封装中无法识别任何已记录封装变体的引脚——引脚网络检查无法执行。",
        })

    ep_findings, ep_measurement = _check_exposed_pad(comp, sheet, gnd_names)
    findings.extend(ep_findings)
    if ep_measurement is not None:
        measurements.append(ep_measurement)

    tab_findings, tab_measurement = _check_tab(comp, sheet, gnd_names)
    findings.extend(tab_findings)
    if tab_measurement is not None:
        measurements.append(tab_measurement)

    pin_map = sheet.pin_map_for(fitting_package)
    vin_net = _pin_net(comp, pin_map, "power_input") if pin_map else None
    for constraint in sheet.checks_of_kind("cap_value_min"):
        if constraint["check"]["net_role"] != "input":
            continue
        cap_findings, cap_measurement = _check_cap_value(
            pcb, comp, sheet, constraint, vin_net, values_by_des
        )
        findings.extend(cap_findings)
        measurements.append(cap_measurement)

    for constraint in sheet.checks_of_kind("input_cap_close"):
        measurements.append(_measure_input_cap_close(
            pcb, comp, sheet, constraint, vin_net
        ))

    # Reference-only requirements that need a simulation or a bench
    # measurement (temperature rise, ripple, EMI) are reported here, once
    # per chip -- M5 does not repeat them (every sheet-matched chip
    # passes through this M3 entry point).
    measurements.extend(_capability_measurements(sheet, comp.designator))
    return findings, measurements


def _measure_input_cap_close(
    pcb: PcbModel,
    comp: ComponentItem,
    sheet: ConstraintSheet,
    constraint: dict,
    vin_net: str | None,
) -> dict[str, Any]:
    verdict = _capability_verdict(constraint)
    if verdict is not None:
        return _measurement(
            "input_cap_close", constraint, sheet, comp.designator,
            verdict, {"net": vin_net}, _needs_note(constraint, verdict),
        )
    if vin_net is None:
        return _measurement(
            "input_cap_close", constraint, sheet, comp.designator,
            "CANNOT_JUDGE", {},
            "无法从芯片引脚识别 VIN 网络。",
        )
    pads = _pads_by_num(comp)
    vin_pad = None
    for pin_map in sheet.pin_maps:
        for pin in pin_map.get("pins", []):
            if pin.get("role") == "power_input":
                vin_pad = pads.get(str(pin.get("num", "")).strip().upper())
                if vin_pad is not None:
                    break
        if vin_pad is not None:
            break
    if vin_pad is None:
        return _measurement(
            "input_cap_close", constraint, sheet, comp.designator,
            "CANNOT_JUDGE", {},
            "封装中没有 VIN 引脚焊盘。",
        )
    caps = _caps_on_net(pcb, vin_net)
    if not caps:
        return _measurement(
            "input_cap_close", constraint, sheet, comp.designator,
            "CANNOT_JUDGE", {"net": vin_net},
            f"VIN 网络 '{vin_net}' 上没有电容——无可测量的距离。",
        )
    best = min(
        caps,
        key=lambda c: min(
            math.hypot(p.x - vin_pad.x, p.y - vin_pad.y) for p in c.pads
        ),
    )
    dist_mil = min(
        math.hypot(p.x - vin_pad.x, p.y - vin_pad.y) for p in best.pads
    )
    measured: dict[str, Any] = {
        "net": vin_net,
        "nearest_cap": best.designator,
        "distance_mm": round(dist_mil * MIL_TO_MM, 3),
    }
    typical = constraint["check"].get("typical_input_cap_uF")
    if typical is not None:
        measured["typical_input_cap_uF"] = typical
    return _measurement(
        "input_cap_close", constraint, sheet, comp.designator,
        "MEASURED", measured,
        "最近输入电容到 VIN 引脚的距离（焊盘中心到焊盘中心）。数据手册只说“靠近”，"
        "未给出数值阈值——这是测量值，不是判定。",
    )


