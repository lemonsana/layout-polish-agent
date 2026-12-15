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
- Unverifiable from 2D PCB data -> NEEDS_SIMULATION / NEEDS_MEASUREMENT,
  never a violation and never CANNOT_JUDGE: when a constraint's
  ``verification_capability`` is ``needs_simulation`` or
  ``needs_measurement`` (temperature rise, ripple, EMI), the check
  short-circuits to that verdict instead of judging the board.  The two
  verdicts are distinct from CANNOT_JUDGE (data missing) -- they say the
  data exists in principle but the question needs a simulation or a bench
  measurement, not a 2D board read.
- Every finding carries the constraint's ``constraint_type`` (MANDATORY /
  RECOMMENDED / ADVISORY) and ``fix_permission`` (DETECT_ONLY /
  SUGGEST_FIX / AUTO_FIX_ALLOWED).  The type never changes the severity
  (a MANDATORY cap reminder stays WARN -- see constraint_sheet.py); it
  decides conflicts (item 4: MANDATORY datasheet constraints win over
  user overrides unless a human confirms with a recorded reason).
  ``fix_permission`` is advisory metadata: DS findings stay advice-only
  regardless, because no fixer exists for power/ground/return/high-speed
  changes -- AUTO_FIX_ALLOWED on a constraint never auto-fixes a board.

Split of responsibilities (so M3 and M5 never double-report the same rule):
- M3 (``constraint_checks_m3.check_ic_constraints``): pin-net match,
  exposed-pad GND, tab not grounded, INPUT cap value, input-cap-close.
- M5 (``constraint_checks_m5.check_power_module_constraints``): OUTPUT
  cap value, inductor value, bootstrap cap, catch diode, FB clearance,
  loop area, thermal vias, tab copper area.
"""

from __future__ import annotations

import copy
import math
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ..agent.domain_semantics import PowerModuleCandidate
from ..optimizers.geometry2d import aabb_distance, pad_world_aabb
from ..parser.eprj3_loader import ComponentItem, PadWorld, PcbModel
from .constraint_conflict import (
    GENERIC_RULES,
    Conflict,
    UserConstraint,
    apply_resolutions,
    detect_conflicts,
    load_resolution_log,
    load_user_constraints,
)
from .constraint_sheet import (
    ConstraintSheet,
    ConstraintSheetStore,
    normalize_model,
    parse_capacitance_uF,
    parse_inductance_uH,
    parse_nominal_voltage_v,
)
from .copper_index import CopperLayerIndex
from .power_graph import GND_NET_RE, MIL_TO_MM

__all__ = [
    "ConstraintFinding",
    "ConstraintResolutionContext",
    "NEEDS_SIMULATION",
    "NEEDS_MEASUREMENT",
    "build_constraint_resolution_context",
    "resolve_sheet_for_component",
    "_capability_measurements",
    "_capability_verdict",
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
    # Schema v2 provenance, carried from the constraint that produced this
    # finding (never a default guessed here -- the checkers pass the
    # constraint's own values through).
    constraint_type: str = "ADVISORY"  # MANDATORY | RECOMMENDED | ADVISORY
    fix_permission: str = "DETECT_ONLY"  # DETECT_ONLY | SUGGEST_FIX | AUTO_FIX_ALLOWED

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
            "constraint_type": self.constraint_type,
            "fix_permission": self.fix_permission,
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


def _pinout_violations(
    comp: ComponentItem, pin_map: dict, gnd_names: set[str] | None
) -> int:
    """Count pins whose net contradicts their documented power/ground class."""
    pads = _pads_by_num(comp)
    bad = 0
    for pin in pin_map.get("pins", []):
        pad = pads.get(str(pin.get("num", "")).strip().upper())
        if pad is None:
            continue
        on_gnd = _is_gnd(pad.net_name, gnd_names)
        if (pin.get("role") == "power_ground") != on_gnd:
            bad += 1
    return bad


def _select_role_pin_map(
    comp: ComponentItem,
    sheet: ConstraintSheet,
    gnd_names: set[str] | None,
    role: str,
    *,
    expected: dict[str, str | None] | None = None,
    distinct_from: str | None = None,
) -> tuple[dict | None, str | None, str]:
    """Select the package variant that documents ``role`` for this component.

    Returns ``(pin_map, role_net, note)``.  A single-map sheet is used as-is.
    With several variants, only those whose pinout does not contradict the
    board (power_ground pins on GND, all other pins off GND), whose expected
    nets agree, and whose role net differs from ``distinct_from`` are ranked
    first.  Tied variants that disagree on the role net are ambiguous: return
    None with an explicit note instead of silently taking the first map.
    """
    if not sheet.pin_maps:
        return None, None, "数据手册未提供引脚映射。"
    if len(sheet.pin_maps) == 1:
        pin_map = sheet.pin_maps[0]
        return pin_map, _pin_net(comp, pin_map, role), ""

    declaring: list[tuple[dict, str, bool, int]] = []
    for pin_map in sheet.pin_maps:
        role_net = _pin_net(comp, pin_map, role)
        if role_net is None:
            continue
        consistent = True
        for exp_role, exp_net in (expected or {}).items():
            got = _pin_net(comp, pin_map, exp_role)
            if exp_net and got is not None and got != exp_net:
                consistent = False
        if distinct_from:
            other = _pin_net(comp, pin_map, distinct_from)
            consistent = consistent and (other is None or other != role_net)
        violations = _pinout_violations(comp, pin_map, gnd_names)
        declaring.append((pin_map, role_net, consistent, violations))
    if not declaring:
        return None, None, f"数据手册的封装变体均未声明可识别的 {role} 引脚，无法判定。"
    best_key = min((not consistent, violations) for _, _, consistent, violations in declaring)
    pool = [item for item in declaring if (not item[2], item[3]) == best_key]
    nets = sorted({item[1] for item in pool})
    if len(nets) == 1:
        return pool[0][0], pool[0][1], ""
    return None, None, f"封装变体对 {role} 引脚的网络定义不一致（{nets}），无法唯一确定封装变体，未做判定。"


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


NEEDS_SIMULATION = "NEEDS_SIMULATION"
NEEDS_MEASUREMENT = "NEEDS_MEASUREMENT"


def _capability_verdict(constraint: dict) -> str | None:
    """NEEDS_SIMULATION / NEEDS_MEASUREMENT when the constraint's
    ``verification_capability`` says the requirement cannot be judged from
    2D PCB data; None when the board data can judge it (``pcb_2d``) or
    when the requirement is reference data (``not_verifiable`` -- those
    constraints have no check and produce no verdict at all)."""
    capability = constraint.get("verification_capability", "pcb_2d")
    if capability == "needs_simulation":
        return NEEDS_SIMULATION
    if capability == "needs_measurement":
        return NEEDS_MEASUREMENT
    return None


def _needs_note(constraint: dict, verdict: str) -> str:
    """Explanation attached to a NEEDS_* measurement (never a violation)."""
    what = (
        "仿真（如热仿真、纹波仿真）"
        if verdict == NEEDS_SIMULATION
        else "实测（如上电实测纹波、温升、EMI 扫描）"
    )
    return (
        f"该要求无法仅凭二维 PCB 数据验证，需要{what}才能判定——"
        "因此不作违规判定，也不记为 CANNOT_JUDGE（数据缺失）。"
        f"数据手册原文见 {constraint.get('id', '')}。"
    )


def _capability_measurements(
    sheet: ConstraintSheet, designator: str
) -> list[dict[str, Any]]:
    """NEEDS_* records for reference-only constraints that need a
    simulation or a bench measurement.

    Checked constraints short-circuit inside their own check helpers;
    reference_only constraints never reach a check, so without this they
    would vanish silently.  Emitted by the M3 per-chip entry point only
    (every sheet-matched chip passes through M3), so M5 never duplicates
    them.  ``not_verifiable`` reference constraints are deliberately
    absent: they are reference data (voltages, load currents), not
    something a simulation or a measurement on this board would settle.
    """
    out: list[dict[str, Any]] = []
    for constraint in sheet.constraints:
        if constraint.get("kind") != "reference_only":
            continue
        if not constraint.get("enabled", True):
            continue
        verdict = _capability_verdict(constraint)
        if verdict is None:
            continue
        out.append(
            _measurement(
                "verification_capability",
                constraint,
                sheet,
                designator,
                verdict,
                {"verification_capability": constraint.get("verification_capability")},
                _needs_note(constraint, verdict),
            )
        )
    return out


def _finding_meta(constraint: dict) -> dict[str, str]:
    """Schema v2 fields every ConstraintFinding carries."""
    return {
        "constraint_type": str(constraint.get("constraint_type", "ADVISORY")),
        "fix_permission": str(constraint.get("fix_permission", "DETECT_ONLY")),
    }


# ------------------------------------------------------- shared rule checks

def _check_pin_net_match(
    comp: ComponentItem, sheet: ConstraintSheet, gnd_names: set[str] | None
) -> tuple[list[ConstraintFinding], str | None, dict[str, Any] | None]:
    """Pin-net match over every documented package variant.

    A variant fits when every pin's pad sits on a net of the right role
    (power_ground pins on GND; every other pin NOT on GND).  Returns
    (findings, fitting package name, NEEDS_* measurement or None).  When
    the constraint's verification_capability says the requirement needs
    a simulation or a bench measurement, no board judgement is made at
    all -- the NEEDS_* measurement is returned instead of a finding.
    """
    constraint = next(iter(sheet.checks_of_kind("pin_net_match")), None)
    if constraint is None:
        return [], None, None
    verdict = _capability_verdict(constraint)
    if verdict is not None:
        return [], None, _measurement(
            "pin_net_match", constraint, sheet, comp.designator,
            verdict, {}, _needs_note(constraint, verdict),
        )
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
                        **_finding_meta(constraint),
                    )
                )
        if matched:
            any_matched = True
        if not failures and matched:
            return [], str(pin_map.get("package")), None
        if matched and (best is None or len(failures) < best[0]):
            best = (len(failures), pin_map, failures)
    if best is None:
        # No variant had even one identifiable pin: cannot judge at all.
        return [], None, None
    return best[2], None, None


def _check_exposed_pad(
    comp: ComponentItem, sheet: ConstraintSheet, gnd_names: set[str] | None
) -> tuple[list[ConstraintFinding], dict[str, Any] | None]:
    constraint = next(iter(sheet.checks_of_kind("exposed_pad_gnd")), None)
    if constraint is None or sheet.thermal_pad is None:
        return [], None
    verdict = _capability_verdict(constraint)
    if verdict is not None:
        return [], _measurement(
            "exposed_pad_gnd", constraint, sheet, comp.designator,
            verdict, {}, _needs_note(constraint, verdict),
        )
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
            **_finding_meta(constraint),
        )
    ], None


def _check_tab(
    comp: ComponentItem, sheet: ConstraintSheet, gnd_names: set[str] | None
) -> tuple[list[ConstraintFinding], dict[str, Any] | None]:
    constraint = next(iter(sheet.checks_of_kind("tab_not_grounded")), None)
    if constraint is None:
        return [], None
    verdict = _capability_verdict(constraint)
    if verdict is not None:
        return [], _measurement(
            "tab_not_grounded", constraint, sheet, comp.designator,
            verdict, {}, _needs_note(constraint, verdict),
        )
    pad = _tab_pad(comp, sheet)
    if pad is None:
        return [], None
    if not _is_gnd(pad.net_name, gnd_names):
        return [], None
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
            **_finding_meta(constraint),
        )
    ], None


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
    verdict = _capability_verdict(constraint)
    if verdict is not None:
        # Unverifiable from 2D PCB data (e.g. a ripple requirement that
        # only a simulation or a bench measurement can settle): downgrade
        # to NEEDS_* -- never a violation, never CANNOT_JUDGE.
        return [], _measurement(
            f"cap_value_{net_role}", constraint, sheet, comp.designator,
            verdict, {"net": net, "min_uF": min_uF},
            _needs_note(constraint, verdict),
        )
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
    override_meta = constraint.get("_effective_override")
    if isinstance(override_meta, dict):
        measured["effective_override"] = dict(override_meta)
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
        if isinstance(override_meta, dict):
            note = f"{net_role} 侧电容 {total}µF，满足裁决后阈值 {min_uF}µF（来源：{override_meta.get('source', 'user')}）。"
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
        **_finding_meta(constraint),
    )
    note = "低于数据手册值；见对应告警。"
    if isinstance(override_meta, dict):
        note = f"低于裁决后阈值 {min_uF}µF（来源：{override_meta.get('source', 'user')}）；见对应告警。"
    if unknown:
        note += f"（{', '.join(unknown)} 容值未知，未计入。）"
    return [finding], _measurement(
        f"cap_value_{net_role}", constraint, sheet, comp.designator,
        "MEASURED", measured, note,
    )


# ----------------------------------------- P1-8: UserConstraint & resolution_log


_DISABLE_TOKENS = frozenset({"false", "disable", "disabled", "waive", "skip"})
_ENABLE_TOKENS = frozenset({"true", "enable", "enabled"})


def _normalize_user_constraints(
    user_constraints: list[UserConstraint] | str | Path | None,
) -> list[UserConstraint]:
    if user_constraints is None:
        return []
    if isinstance(user_constraints, (str, Path)):
        return load_user_constraints(user_constraints)
    return list(user_constraints)


def _normalize_resolution_log(
    resolution_log: list[dict[str, Any]] | str | Path | None,
) -> list[dict[str, Any]]:
    if resolution_log is None:
        return []
    if isinstance(resolution_log, (str, Path)):
        return load_resolution_log(resolution_log)
    return list(resolution_log)


def _apply_override_value(c_copy: dict[str, Any], value: Any) -> bool:
    """Mutate ``c_copy`` in place according to a resolved UserConstraint value."""
    if value is False or (isinstance(value, str) and value.strip().lower() in _DISABLE_TOKENS):
        c_copy["enabled"] = False
        return True
    if value is True or (isinstance(value, str) and value.strip().lower() in _ENABLE_TOKENS):
        c_copy["enabled"] = True
        return True
    kind = str(c_copy.get("kind") or "")
    chk = c_copy.get("check")
    if not isinstance(chk, dict):
        return False
    if kind == "cap_value_min":
        new_uF: float | None = None
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            new_uF = float(value)
        elif isinstance(value, str):
            parsed = parse_capacitance_uF(value)
            if parsed is not None and parsed > 0:
                new_uF = float(parsed)
        elif isinstance(value, dict) and "min_uF" in value:
            cand = value["min_uF"]
            if isinstance(cand, (int, float)) and not isinstance(cand, bool) and cand > 0:
                new_uF = float(cand)
        if new_uF is not None:
            chk["min_uF"] = new_uF
            return True
        return False
    if kind == "inductor_value_range":
        if isinstance(value, (list, tuple)) and len(value) == 2:
            lo, hi = float(value[0]), float(value[1])
            if 0 < lo <= hi:
                chk["user_range_uH"] = [lo, hi]
                return True
        elif isinstance(value, dict) and "l_min_uH" in value and "l_max_uH" in value:
            lo, hi = float(value["l_min_uH"]), float(value["l_max_uH"])
            if 0 < lo <= hi:
                chk["user_range_uH"] = [lo, hi]
                return True
        return False
    if isinstance(value, dict):
        for k, v in value.items():
            if k != "type":
                chk[k] = v
        return bool(value)
    return False


@dataclass
class ConstraintResolutionContext:
    """Resolved runtime view of ``UserConstraint`` + ``resolution_log`` (P1-8).

    Precedence rules (strictly enforcing safety discipline):
    - ``mandatory_override`` (overriding a MANDATORY datasheet constraint):
      active ONLY when ``resolution_log`` explicitly records ``decision == "user"``
      for that ``conflict_id`` (``resolve --decision user --confirm --reason ...``).
    - ``device_override`` (RECOMMENDED/ADVISORY) & ``generic_vs_user``:
      active when ``resolution_log`` records ``decision == "user"``, OR when
      unresolved in the log and ``UserConstraint.confirmed=True`` with non-empty
      ``reason``.  A resolution deciding ``datasheet`` or ``generic`` always
      keeps the user override inactive.
    - ``device_vs_device`` (recorded datasheet revision variant):
      active when ``resolution_log`` records ``decision == "variant"``.
    """

    user_constraints: list[UserConstraint] = field(default_factory=list)
    resolution_log: list[dict[str, Any]] = field(default_factory=list)
    conflicts: list[Conflict] = field(default_factory=list)
    generic_overrides: dict[str, float] = field(default_factory=dict)
    active_device_overrides: list[tuple[UserConstraint, Conflict]] = field(default_factory=list)
    active_variant_resolutions: dict[tuple[str, str], tuple[dict[str, Any], Conflict]] = field(default_factory=dict)
    applied_overrides: list[dict[str, Any]] = field(default_factory=list)
    ignored_overrides: list[dict[str, Any]] = field(default_factory=list)

    def resolve_sheet(
        self, sheet: ConstraintSheet, designator: str = ""
    ) -> tuple[ConstraintSheet, list[dict[str, Any]]]:
        """Return ``(effective_sheet, applied_entries)`` without mutating ``sheet``."""
        norm_mpn = normalize_model(sheet.mpn)
        norm_des = (designator or "").strip().upper()
        new_constraints = copy.deepcopy(sheet.constraints)
        applied: list[dict[str, Any]] = []
        changed = False

        # 1. Resolved datasheet-variant conflicts (decision == "variant").
        for c in new_constraints:
            cid = str(c.get("id") or "")
            hit = self.active_variant_resolutions.get((norm_mpn, cid))
            if hit is None:
                continue
            entry, conflict = hit
            if c.get("kind") == "cap_value_min" and isinstance(c.get("check"), dict):
                val_uF = parse_capacitance_uF(str(entry.get("value") or ""))
                if val_uF is not None and val_uF > 0:
                    c["check"]["min_uF"] = float(val_uF)
                    meta = {
                        "source": f"variant:{entry.get('revision', '')}",
                        "conflict_id": conflict.conflict_id,
                        "decision": "variant",
                        "reason": str((conflict.resolution or {}).get("reason") or ""),
                    }
                    c["_effective_override"] = meta
                    applied.append({"mpn": sheet.mpn, "constraint_id": cid, "designator": designator, **meta})
                    changed = True

        # 2. Active user device_override / mandatory_override constraints.
        for uc, conflict in self.active_device_overrides:
            if not uc.target_mpn:
                continue
            if normalize_model(uc.target_mpn) != norm_mpn and not sheet.matches(uc.target_mpn):
                continue
            if uc.target_designator and uc.target_designator.strip().upper() != norm_des:
                continue
            for c in new_constraints:
                if str(c.get("id") or "") != uc.parameter:
                    continue
                if _apply_override_value(c, uc.value):
                    meta = {
                        "source": f"user:{uc.id}",
                        "conflict_id": conflict.conflict_id,
                        "decision": "user",
                        "value": uc.value,
                        "reason": str((conflict.resolution or {}).get("reason") or uc.reason),
                    }
                    c["_effective_override"] = meta
                    applied.append({
                        "mpn": sheet.mpn, "constraint_id": uc.parameter,
                        "designator": designator, **meta,
                    })
                    changed = True

        if not changed:
            return sheet, applied
        return replace(sheet, constraints=new_constraints), applied

    def summary(self) -> dict[str, Any]:
        return {
            "user_constraint_count": len(self.user_constraints),
            "resolution_log_count": len(self.resolution_log),
            "generic_overrides": dict(self.generic_overrides),
            "applied": list(self.applied_overrides),
            "ignored": list(self.ignored_overrides),
            "unresolved_conflicts": sum(1 for c in self.conflicts if c.resolution is None),
        }


def build_constraint_resolution_context(
    store: ConstraintSheetStore | None,
    *,
    user_constraints: list[UserConstraint] | str | Path | None = None,
    resolution_log: list[dict[str, Any]] | str | Path | None = None,
) -> ConstraintResolutionContext | None:
    """Load and evaluate ``UserConstraint`` + ``resolution_log`` against ``store``.

    Returns ``None`` when neither input is supplied, keeping default runs untouched.
    """
    if user_constraints is None and resolution_log is None:
        return None
    ucs = _normalize_user_constraints(user_constraints)
    log_entries = _normalize_resolution_log(resolution_log)
    if not ucs and not log_entries:
        return ConstraintResolutionContext()

    eff_store = store if store is not None else ConstraintSheetStore()
    conflicts = detect_conflicts(eff_store, ucs)
    apply_resolutions(conflicts, log_entries)

    ctx = ConstraintResolutionContext(
        user_constraints=ucs,
        resolution_log=log_entries,
        conflicts=conflicts,
    )

    # Index conflicts by matching criteria.
    conflict_by_id = {c.conflict_id: c for c in conflicts}
    uc_by_id = {uc.id: uc for uc in ucs}

    # 1. device_vs_device resolved to "variant".
    for sheet in eff_store.sheets:
        for c in sheet.constraints:
            cid = str(c.get("id") or "")
            for entry in c.get("conflicting_values") or []:
                rev = str(entry.get("revision") or "")
                for conf in conflicts:
                    if conf.kind != "device_vs_device":
                        continue
                    if conf.winner != "variant" or conf.resolution is None:
                        continue
                    if f"{sheet.mpn} {cid}" in conf.title and any(
                        s.get("side") == "variant" and s.get("label") == rev for s in conf.sides
                    ):
                        ctx.active_variant_resolutions[(normalize_model(sheet.mpn), cid)] = (entry, conf)
                        ctx.applied_overrides.append({
                            "kind": "device_vs_device",
                            "conflict_id": conf.conflict_id,
                            "mpn": sheet.mpn,
                            "constraint_id": cid,
                            "decision": "variant",
                            "revision": rev,
                        })

    # 2. User constraints (generic_override & device_override / mandatory_override).
    for conf in conflicts:
        if conf.kind == "generic_vs_user":
            uc_label = next((s.get("label", "") for s in conf.sides if s.get("side") == "user"), "")
            uc_id = uc_label.removeprefix("用户约束 ").strip()
            uc = uc_by_id.get(uc_id)
            if uc is None:
                continue
            if conf.resolution is not None:
                active = conf.winner == "user"
                inactive_reason = f"resolved_to_{conf.winner}"
            else:
                active = bool(uc.confirmed and uc.reason.strip())
                inactive_reason = "unconfirmed_generic_override"
            if active and isinstance(uc.value, (int, float)) and not isinstance(uc.value, bool) and uc.value > 0:
                ctx.generic_overrides[uc.parameter] = float(uc.value)
                ctx.applied_overrides.append({
                    "kind": "generic_override",
                    "conflict_id": conf.conflict_id,
                    "user_constraint_id": uc.id,
                    "parameter": uc.parameter,
                    "value": float(uc.value),
                    "basis": "resolution_log" if conf.resolution else "confirmed_user_constraint",
                })
            else:
                ctx.ignored_overrides.append({
                    "kind": "generic_override",
                    "conflict_id": conf.conflict_id,
                    "user_constraint_id": uc.id,
                    "parameter": uc.parameter,
                    "reason": inactive_reason if not active else "invalid_numeric_value",
                })
        elif conf.kind in ("mandatory_override", "device_override"):
            uc_label = next((s.get("label", "") for s in conf.sides if s.get("side") == "user"), "")
            uc_id = uc_label.removeprefix("用户约束 ").strip()
            uc = uc_by_id.get(uc_id)
            if uc is None:
                continue
            if conf.kind == "mandatory_override":
                # Hard safety invariant: MANDATORY datasheet constraints are NEVER
                # overridden without an explicit resolution_log entry deciding "user".
                active = conf.resolution is not None and conf.winner == "user"
                inactive_reason = (
                    f"resolved_to_{conf.winner}" if conf.resolution is not None
                    else "mandatory_requires_explicit_resolution"
                )
            else:
                if conf.resolution is not None:
                    active = conf.winner == "user"
                    inactive_reason = f"resolved_to_{conf.winner}"
                else:
                    active = bool(uc.confirmed and uc.reason.strip())
                    inactive_reason = "unconfirmed_device_override"
            if active:
                ctx.active_device_overrides.append((uc, conf))
                ctx.applied_overrides.append({
                    "kind": conf.kind,
                    "conflict_id": conf.conflict_id,
                    "user_constraint_id": uc.id,
                    "target_mpn": uc.target_mpn,
                    "target_designator": uc.target_designator,
                    "parameter": uc.parameter,
                    "value": uc.value,
                    "basis": "resolution_log" if conf.resolution else "confirmed_user_constraint",
                })
            else:
                ctx.ignored_overrides.append({
                    "kind": conf.kind,
                    "conflict_id": conf.conflict_id,
                    "user_constraint_id": uc.id,
                    "target_mpn": uc.target_mpn,
                    "parameter": uc.parameter,
                    "reason": inactive_reason,
                })

    _ = conflict_by_id
    return ctx


def resolve_sheet_for_component(
    sheet: ConstraintSheet,
    designator: str = "",
    *,
    resolution_ctx: ConstraintResolutionContext | None = None,
    user_constraints: list[UserConstraint] | str | Path | None = None,
    resolution_log: list[dict[str, Any]] | str | Path | None = None,
) -> tuple[ConstraintSheet, list[dict[str, Any]]]:
    """Resolve effective sheet constraints for one component (direct-call convenience)."""
    ctx = resolution_ctx
    if ctx is None and (user_constraints is not None or resolution_log is not None):
        ctx = build_constraint_resolution_context(
            ConstraintSheetStore([sheet]),
            user_constraints=user_constraints,
            resolution_log=resolution_log,
        )
    if ctx is None:
        return sheet, []
    return ctx.resolve_sheet(sheet, designator)

