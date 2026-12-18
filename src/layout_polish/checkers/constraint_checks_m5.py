"""M5 entry point for datasheet-constraint checks.

``check_power_module_constraints`` runs the power-module subset of a chip's
constraint sheet for one power module: OUTPUT cap value, inductor value,
bootstrap cap, catch diode, FB clearance, loop area, thermal vias, and tab
copper area.
"""

from __future__ import annotations

from typing import Any

from ..agent.domain_semantics import PowerModuleCandidate
from ..board_context import get_copper_index
from ..optimizers.geometry2d import aabb_distance, pad_world_aabb
from ..parser.eprj3_loader import ComponentItem, PcbModel
from .constraint_checks import (
    ConstraintFinding,
    ConstraintResolutionContext,
    _bbox_union,
    _capability_verdict,
    _caps_on_net,
    _check_cap_value,
    _comp_bbox,
    _finding_meta,
    _is_cap,
    _is_diode,
    _is_gnd,
    _measurement,
    _needs_note,
    _pin_net,
    _select_role_pin_map,
    _tab_pad,
    _thermal_pad,
    resolve_sheet_for_component,
)
from .constraint_sheet import (
    ConstraintSheet,
    parse_capacitance_uF,
    parse_inductance_uH,
    parse_nominal_voltage_v,
)
from .copper_index import CopperLayerIndex
from .power_graph import MIL_TO_MM
from .power_plane_models import GroundIssue

__all__ = ["apply_module_sheet", "check_power_module_constraints"]


def _needs(
    kind: str,
    constraint: dict,
    sheet: ConstraintSheet,
    designator: str,
    measured: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """NEEDS_SIMULATION / NEEDS_MEASUREMENT measurement for a constraint
    whose verification_capability says the requirement cannot be judged
    from 2D PCB data; None when the board data can judge it.  Callers use
    this to short-circuit both the check and its measurement so the two
    never disagree (no finding, verdict NEEDS_*)."""
    verdict = _capability_verdict(constraint)
    if verdict is None:
        return None
    return _measurement(
        kind, constraint, sheet, designator, verdict,
        measured or {}, _needs_note(constraint, verdict),
    )


# ------------------------------------------------------------ M5 entry point

def apply_module_sheet(
    pcb: PcbModel,
    mod: PowerModuleCandidate,
    comp: ComponentItem,
    sheet: ConstraintSheet,
    issues: list[GroundIssue],
    *,
    values_by_des: dict[str, str] | None = None,
    gnd_names: set[str] | None = None,
    resolution_ctx: ConstraintResolutionContext | None = None,
    user_constraints: Any = None,
    resolution_log: Any = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Run the M5 sheet checks for one module and append the DS findings.

    Kept here (not in ``power_module_audit.py``) so that file stays under
    the 400-line guideline enforced by
    ``test_power_plane_refactor_compatibility_and_module_size``.
    Returns (sheet_mpn, measurements).
    """
    findings, measurements = check_power_module_constraints(
        pcb, mod, comp, sheet, values_by_des=values_by_des, gnd_names=gnd_names,
        resolution_ctx=resolution_ctx, user_constraints=user_constraints,
        resolution_log=resolution_log,
    )
    for f in findings:
        issues.append(
            GroundIssue(
                code=f.code,
                severity=f.severity,
                category="DATASHEET",
                title=f.title,
                detail=f"{f.detail} 建议：{f.recommendation}",
                recommendation=f.recommendation,
                x_mil=f.x_mil,
                y_mil=f.y_mil,
                layer_id=f.layer_id,
                net_name=f.net_name,
                designator=f.designator,
                constraint_id=f.constraint_id,
                datasheet_ref=f.datasheet_ref,
                constraint_type=f.constraint_type,
                fix_permission=f.fix_permission,
            )
        )
    return sheet.mpn, measurements


def check_power_module_constraints(
    pcb: PcbModel,
    mod: PowerModuleCandidate,
    comp: ComponentItem,
    sheet: ConstraintSheet,
    *,
    values_by_des: dict[str, str] | None = None,
    gnd_names: set[str] | None = None,
    resolution_ctx: ConstraintResolutionContext | None = None,
    user_constraints: Any = None,
    resolution_log: Any = None,
) -> tuple[list[ConstraintFinding], list[dict[str, Any]]]:
    """M5 entry: OUTPUT cap value, inductor value, bootstrap cap, catch
    diode, FB clearance, loop area, thermal vias, tab copper area."""
    sheet, _applied = resolve_sheet_for_component(
        sheet, comp.designator, resolution_ctx=resolution_ctx,
        user_constraints=user_constraints, resolution_log=resolution_log,
    )
    findings: list[ConstraintFinding] = []
    measurements: list[dict[str, Any]] = []

    for constraint in sheet.checks_of_kind("cap_value_min"):
        if constraint["check"]["net_role"] != "output":
            continue
        cap_findings, cap_measurement = _check_cap_value(
            pcb, comp, sheet, constraint, mod.vout_net, values_by_des
        )
        findings.extend(cap_findings)
        measurements.append(cap_measurement)

    for constraint in sheet.checks_of_kind("inductor_value_range"):
        findings.extend(_check_inductor(pcb, mod, comp, sheet, constraint, values_by_des))
        measurements.append(_measure_inductor(
            pcb, mod, comp, sheet, constraint, values_by_des
        ))

    for constraint in sheet.checks_of_kind("bootstrap_cap_present"):
        f, m = _check_bootstrap(
            pcb, mod, comp, sheet, constraint, values_by_des, gnd_names
        )
        findings.extend(f)
        measurements.append(m)

    for constraint in sheet.checks_of_kind("catch_diode_present"):
        f, m = _check_catch_diode(pcb, mod, comp, sheet, constraint)
        findings.extend(f)
        measurements.append(m)

    for constraint in sheet.checks_of_kind("fb_clearance"):
        measurements.append(_measure_fb_clearance(pcb, mod, comp, sheet, constraint))

    for constraint in sheet.checks_of_kind("loop_area"):
        measurements.append(_measure_loop_area(pcb, mod, comp, sheet, constraint))

    for constraint in sheet.checks_of_kind("thermal_vias"):
        measurements.append(_measure_thermal_vias(pcb, comp, sheet, constraint, gnd_names))

    for constraint in sheet.checks_of_kind("tab_copper_area"):
        measurements.append(_measure_tab_copper(pcb, comp, sheet, constraint))

    return findings, measurements


def _check_inductor(
    pcb: PcbModel,
    mod: PowerModuleCandidate,
    comp: ComponentItem,
    sheet: ConstraintSheet,
    constraint: dict,
    values_by_des: dict[str, str] | None,
) -> list[ConstraintFinding]:
    if _capability_verdict(constraint) is not None:
        return []
    if not mod.inductor:
        return []
    value = parse_inductance_uH((values_by_des or {}).get(mod.inductor))
    if value is None:
        return []
    vout_v = parse_nominal_voltage_v(mod.vout_net)
    user_range = constraint["check"].get("user_range_uH")
    if isinstance(user_range, (list, tuple)) and len(user_range) == 2:
        lo, hi = float(user_range[0]), float(user_range[1])
        basis = f"用户约束覆盖范围 {lo}–{hi}µH"
    else:
        rows = constraint["check"]["vout_table"]
        row = next((r for r in rows if vout_v is not None and abs(r["vout_v"] - vout_v) < 0.05), None)
        if row is not None:
            lo, hi = float(row["l_min_uH"]), float(row["l_max_uH"])
            basis = f"Table 3 对应行 VOUT={row['vout_v']}V（L {lo}–{hi}µH，C2 {row['c2_uF']}µF）"
        else:
            lo = min(float(r["l_min_uH"]) for r in rows)
            hi = max(float(r["l_max_uH"]) for r in rows)
            basis = (
                f"Table 3 并集范围 {lo}–{hi}µH"
                f"（输出电压 {vout_v}V 不在 Table 3 中，无精确对应行）"
            )
    if lo <= value <= hi:
        return []
    return [
        ConstraintFinding(
            code="DS_INDUCTOR_VALUE",
            severity="WARN",
            title=f"{comp.designator} 电感 {value}µH 超出数据手册 {basis}",
            detail=(
                f"电感 {mod.inductor} 为 {value}µH，位于 {mod.vout_net} 输出轨；"
                f"数据手册典型组合为 {basis}。Table 3 给出的是典型组合，不是"
                "上下限——这是一条提醒，不是违规。"
            ),
            recommendation=f"按本板输出电压核对 Table 3 对应行（本轨典型电感值见 {basis}）。",
            constraint_id=constraint.get("id", ""),
            datasheet_ref=sheet.datasheet_ref(constraint),
            designator=mod.inductor,
            x_mil=comp.x,
            y_mil=comp.y,
            layer_id=comp.layer_id,
            net_name=mod.vout_net or "",
            **_finding_meta(constraint),
        )
    ]


def _measure_inductor(
    pcb: PcbModel,
    mod: PowerModuleCandidate,
    comp: ComponentItem,
    sheet: ConstraintSheet,
    constraint: dict,
    values_by_des: dict[str, str] | None,
) -> dict[str, Any]:
    needs = _needs(
        "inductor_value_range", constraint, sheet, comp.designator,
        {"inductor": mod.inductor},
    )
    if needs is not None:
        return needs
    if not mod.inductor:
        return _measurement(
            "inductor_value_range", constraint, sheet, comp.designator,
            "CANNOT_JUDGE", {},
            "未识别出本电源模块的电感。",
        )
    value = parse_inductance_uH((values_by_des or {}).get(mod.inductor))
    if value is None:
        return _measurement(
            "inductor_value_range", constraint, sheet, comp.designator,
            "CANNOT_JUDGE", {"inductor": mod.inductor},
            f"电感 {mod.inductor} 没有可解析的感值——数值检查无法执行。",
        )
    vout_v = parse_nominal_voltage_v(mod.vout_net)
    return _measurement(
        "inductor_value_range", constraint, sheet, comp.designator,
        "MEASURED",
        {"inductor": mod.inductor, "value_uH": value, "vout_net": mod.vout_net, "vout_V": vout_v},
        f"电感 {mod.inductor} = {value}µH，位于 {mod.vout_net}。",
    )


def _check_bootstrap(
    pcb: PcbModel,
    mod: PowerModuleCandidate,
    comp: ComponentItem,
    sheet: ConstraintSheet,
    constraint: dict,
    values_by_des: dict[str, str] | None,
    gnd_names: set[str] | None = None,
) -> tuple[list[ConstraintFinding], dict[str, Any]]:
    needs = _needs(
        "bootstrap_cap_present", constraint, sheet, comp.designator,
        {"sw_net": mod.sw_net},
    )
    if needs is not None:
        return [], needs
    # Do not silently take the first package variant that happens to expose a
    # bootstrap pin: select it from pinout evidence and degrade when variants
    # disagree, so a wrong variant cannot fabricate or hide a missing cap.
    pin_map, bst_net, note = _select_role_pin_map(
        comp, sheet, gnd_names, "bootstrap",
        expected={
            "switch_node": mod.sw_net,
            "power_input": mod.vin_net,
            "feedback": mod.fb_net,
        },
        distinct_from="switch_node",
    )
    sw_net = None
    if pin_map is not None:
        sw_net = mod.sw_net or _pin_net(comp, pin_map, "switch_node")
    if pin_map is None or bst_net is None or not sw_net:
        return [], _measurement(
            "bootstrap_cap_present", constraint, sheet, comp.designator,
            "CANNOT_JUDGE", {"sw_net": mod.sw_net},
            note or "无法从芯片引脚识别 BST 或 SW 网络。",
        )
    for cand in pcb.components.values():
        if not _is_cap(cand):
            continue
        nets = {p.net_name for p in cand.pads}
        if bst_net in nets and sw_net in nets:
            value = parse_capacitance_uF((values_by_des or {}).get(cand.designator))
            return [], _measurement(
                "bootstrap_cap_present", constraint, sheet, comp.designator,
                "MEASURED",
                {"cap": cand.designator, "value_uF": value, "bst_net": bst_net, "sw_net": sw_net},
                f"自举电容 {cand.designator} 已接在 BST 与 SW 之间。",
            )
    return [
        ConstraintFinding(
            code="DS_BOOTSTRAP_CAP_MISSING",
            severity="ERROR",
            title=f"{comp.designator} BST 与 SW 之间缺少自举电容",
            detail=(
                f"没有任何电容连接 BST 网络 '{bst_net}' 与 SW 网络 '{sw_net}'。"
                "数据手册要求在 BST 与 SW 引脚之间接旁路电容；"
                "缺少它，内部高端驱动就没有浮动电源。"
            ),
            recommendation="在 BST 与 SW 之间靠近芯片处增加自举电容（典型值 100nF）。",
            constraint_id=constraint.get("id", ""),
            datasheet_ref=sheet.datasheet_ref(constraint),
            designator=comp.designator,
            x_mil=comp.x,
            y_mil=comp.y,
            layer_id=comp.layer_id,
            net_name=bst_net,
            **_finding_meta(constraint),
        )
    ], _measurement(
        "bootstrap_cap_present", constraint, sheet, comp.designator,
        "MEASURED", {"bst_net": bst_net, "sw_net": sw_net},
        "BST 与 SW 之间未找到电容——见对应告警。",
    )


def _check_catch_diode(
    pcb: PcbModel,
    mod: PowerModuleCandidate,
    comp: ComponentItem,
    sheet: ConstraintSheet,
    constraint: dict,
) -> tuple[list[ConstraintFinding], dict[str, Any]]:
    needs = _needs(
        "catch_diode_present", constraint, sheet, comp.designator,
        {"sw_net": mod.sw_net},
    )
    if needs is not None:
        return [], needs
    if not mod.sw_net:
        return [], _measurement(
            "catch_diode_present", constraint, sheet, comp.designator,
            "CANNOT_JUDGE", {},
            "无法识别本模块的 SW 网络。",
        )
    for cand in pcb.components.values():
        if not _is_diode(cand):
            continue
        nets = {p.net_name for p in cand.pads}
        if mod.sw_net in nets and any(_is_gnd(n, None) for n in nets):
            return [], _measurement(
                "catch_diode_present", constraint, sheet, comp.designator,
                "MEASURED",
                {"diode": cand.designator, "sw_net": mod.sw_net},
                f"续流二极管 {cand.designator} 已接在 SW 到地之间。",
            )
    return [
        ConstraintFinding(
            code="DS_CATCH_DIODE_MISSING",
            severity="ERROR",
            title=f"{comp.designator} SW 上缺少续流（肖特基）二极管",
            detail=(
                f"没有任何二极管连接 SW 网络 '{mod.sw_net}' 到地。数据手册要求"
                "在 SW 上接低正向压降肖特基二极管到地，且靠近 SW 引脚。"
            ),
            recommendation="在 SW 到 GND 之间靠近 SW 引脚处增加肖特基二极管；其反向耐压"
            "须高于最大输入电压，电流额定须高于最大负载电流。",
            constraint_id=constraint.get("id", ""),
            datasheet_ref=sheet.datasheet_ref(constraint),
            designator=comp.designator,
            x_mil=comp.x,
            y_mil=comp.y,
            layer_id=comp.layer_id,
            net_name=mod.sw_net,
            **_finding_meta(constraint),
        )
    ], _measurement(
        "catch_diode_present", constraint, sheet, comp.designator,
        "MEASURED", {"sw_net": mod.sw_net},
        "SW 到地之间未找到二极管——见对应告警。",
    )


def _measure_fb_clearance(
    pcb: PcbModel,
    mod: PowerModuleCandidate,
    comp: ComponentItem,
    sheet: ConstraintSheet,
    constraint: dict,
) -> dict[str, Any]:
    needs = _needs(
        "fb_clearance", constraint, sheet, comp.designator,
        {"fb_net": mod.fb_net, "inductor": mod.inductor},
    )
    if needs is not None:
        return needs
    if not mod.fb_net or not mod.inductor:
        return _measurement(
            "fb_clearance", constraint, sheet, comp.designator,
            "CANNOT_JUDGE", {"fb_net": mod.fb_net, "inductor": mod.inductor},
            "无法识别 FB 网络或电感。",
        )
    inductor = next(
        (c for c in pcb.components.values() if c.designator == mod.inductor), None
    )
    if inductor is None:
        return _measurement(
            "fb_clearance", constraint, sheet, comp.designator,
            "CANNOT_JUDGE", {"fb_net": mod.fb_net, "inductor": mod.inductor},
            f"电感 {mod.inductor} 不在板文件中。",
        )
    ind_box = _comp_bbox(inductor)
    if ind_box is None:
        return _measurement(
            "fb_clearance", constraint, sheet, comp.designator,
            "CANNOT_JUDGE", {"fb_net": mod.fb_net, "inductor": mod.inductor},
            "电感没有焊盘可供测量。",
        )
    fb_tracks = [t for t in pcb.tracks if t.net_name == mod.fb_net]
    if not fb_tracks:
        return _measurement(
            "fb_clearance", constraint, sheet, comp.designator,
            "CANNOT_JUDGE", {"fb_net": mod.fb_net, "inductor": mod.inductor},
            f"FB 网络 '{mod.fb_net}' 上没有走线——无可测量的对象。",
        )
    best = min(
        aabb_distance(
            (min(t.x1, t.x2) - t.width / 2, min(t.y1, t.y2) - t.width / 2,
             max(t.x1, t.x2) + t.width / 2, max(t.y1, t.y2) + t.width / 2),
            ind_box,
        )
        for t in fb_tracks
    )
    return _measurement(
        "fb_clearance", constraint, sheet, comp.designator,
        "MEASURED",
        {"fb_net": mod.fb_net, "inductor": mod.inductor,
         "min_distance_mm": round(best * MIL_TO_MM, 3)},
        "任一 FB 网络走线到电感封装的最小距离。数据手册只说“尽量远”，"
        "未给出数值阈值——这是测量值，不是判定。",
    )


def _measure_loop_area(
    pcb: PcbModel,
    mod: PowerModuleCandidate,
    comp: ComponentItem,
    sheet: ConstraintSheet,
    constraint: dict,
) -> dict[str, Any]:
    needs = _needs(
        "loop_area", constraint, sheet, comp.designator,
        {"vin_net": mod.vin_net, "sw_net": mod.sw_net},
    )
    if needs is not None:
        return needs
    boxes = [pad_world_aabb(p) for p in comp.pads]
    parts = ["IC"]
    missing: list[str] = []
    if mod.vin_net:
        caps = _caps_on_net(pcb, mod.vin_net)
        if caps:
            boxes.extend(pad_world_aabb(p) for c in caps for p in c.pads)
            parts.append(f"input caps {', '.join(c.designator for c in caps)}")
        else:
            missing.append("VIN 网络上无输入电容")
    diode = next(
        (c for c in pcb.components.values()
         if _is_diode(c)
         and mod.sw_net and any(p.net_name == mod.sw_net for p in c.pads)),
        None,
    )
    if diode is not None:
        boxes.extend(pad_world_aabb(p) for p in diode.pads)
        parts.append(f"diode {diode.designator}")
    else:
        missing.append("SW 上无续流二极管")
    box = _bbox_union(boxes)
    if box is None:
        return _measurement(
            "loop_area", constraint, sheet, comp.designator,
            "CANNOT_JUDGE", {},
            "芯片没有焊盘——开关回路无法测量。",
        )
    area_mm2 = (box[2] - box[0]) * MIL_TO_MM * (box[3] - box[1]) * MIL_TO_MM
    note = (
        "开关回路的外接矩形面积（芯片 + 输入电容 + 续流二极管："
        f"{'; '.join(parts)}）。数据手册只说“尽量减小回路面积”，未给出"
        "数值阈值——这是测量值，不是判定。"
    )
    if missing:
        note += f" 不完整：{'; '.join(missing)}。"
    return _measurement(
        "loop_area", constraint, sheet, comp.designator,
        "MEASURED",
        {"area_mm2": round(area_mm2, 2),
         "bbox_mil": [round(v, 1) for v in box]},
        note,
    )


def _measure_thermal_vias(
    pcb: PcbModel,
    comp: ComponentItem,
    sheet: ConstraintSheet,
    constraint: dict,
    gnd_names: set[str] | None,
) -> dict[str, Any]:
    needs = _needs("thermal_vias", constraint, sheet, comp.designator)
    if needs is not None:
        return needs
    pad = _thermal_pad(comp, sheet)
    if pad is None:
        return _measurement(
            "thermal_vias", constraint, sheet, comp.designator,
            "CANNOT_JUDGE", {},
            "未识别出散热焊盘——无法统计其下的散热过孔。",
        )
    box = pad_world_aabb(pad)
    hits = [
        v for v in pcb.vias
        if _is_gnd(v.net_name, gnd_names)
        and box[0] <= v.x <= box[2] and box[1] <= v.y <= box[3]
    ]
    return _measurement(
        "thermal_vias", constraint, sheet, comp.designator,
        "MEASURED",
        {"via_count": len(hits),
         "hole_diameters_mil": [v.hole_diameter for v in hits],
         "pad_area_mm2": round(
             (box[2] - box[0]) * MIL_TO_MM * (box[3] - box[1]) * MIL_TO_MM, 2)},
        "散热焊盘范围内的 GND 过孔。数据手册建议散热过孔阵列（15mil 孔径，约 40mil 间距），"
        "未规定最少数量——这是测量值，不是判定。",
    )


def _measure_tab_copper(
    pcb: PcbModel,
    comp: ComponentItem,
    sheet: ConstraintSheet,
    constraint: dict,
) -> dict[str, Any]:
    needs = _needs("tab_copper_area", constraint, sheet, comp.designator)
    if needs is not None:
        return needs
    pad = _tab_pad(comp, sheet)
    if pad is None:
        return _measurement(
            "tab_copper_area", constraint, sheet, comp.designator,
            "CANNOT_JUDGE", {},
            "封装中未识别出散热片焊盘。",
        )
    box = pad_world_aabb(pad)
    try:
        index = get_copper_index(pcb, comp.layer_id, allowed_nets={pad.net_name})
        ratio = index.box_coverage_ratio(box)
    except Exception:  # noqa: BLE001 -- measurement is best-effort by design
        return _measurement(
            "tab_copper_area", constraint, sheet, comp.designator,
            "CANNOT_JUDGE", {"net": pad.net_name},
            "无法为 TAB 所在层建立铜皮索引。",
        )
    area_mm2 = (box[2] - box[0]) * MIL_TO_MM * (box[3] - box[1]) * MIL_TO_MM
    return _measurement(
        "tab_copper_area", constraint, sheet, comp.designator,
        "MEASURED",
        {"net": pad.net_name, "tab_pad_area_mm2": round(area_mm2, 2),
         "pour_coverage_ratio": round(ratio, 3)},
        "TAB 焊盘上被本网络铜皮覆盖的比例（元件层）。数据手册把散热能力与板上铜皮"
        "挂钩，但未规定最小值——这是测量值，不是判定。",
    )
