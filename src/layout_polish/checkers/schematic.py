"""Schematic-level audit checks: the `.esch2` as check subject, not just data.

Until now the schematic was only ever a data source (models/values for
M3/M5, netlist for M4, designator set for tapeout-check); no rule asked
whether the schematic itself is drawn correctly. These checks audit the
parsed schematic netlist directly. Read-only, deterministic, no LLM
(ADR-001): findings are computed from the parsed model only.

Rules (proposal ~/workspace/schematic-bom-gate/SCOPE-PROPOSAL.md §4):
  - S1 SCH_FLOATING_PIN      pin with no net and no NC mark        (WARN)
  - S2 SCH_DANGLING_NET      named net connected to a single pin   (WARN)
  - S3 SCH_PCB_PIN_COUNT     sch pin-number set != PCB pad-number
                             set for the same designator           (ERROR)
  - S4 SCH_PCB_NET_MISMATCH  same pin, schematic net != PCB pad
                             net (alias-aware)                     (ERROR)
  - S5 SCH_POWER_PIN_NET     Power-typed pin on a non-power net    (WARN)
  - S7 SCH_VALUE_UNPARSEABLE R/C/L value present but unparseable   (WARN)

S3 compares pin-number *sets*, not raw counts: connector shells and
transistor tabs legitimately repeat a pad number on the PCB (measured
on all 3 sample boards: TYPE-C shell pads 13/14 appear twice, SOT-89
pad 2 appears twice), so a count comparison would false-positive on
every such part while the number sets match exactly.

S4 is alias-aware via ``SchNet.aliases`` (measured: PB2/BOOT1 are one
net with two names; ignoring aliases yields 3 false positives on
stm32f405_board, honouring them yields 244 named comparisons with 0
mismatches). Auto-generated net names on either side (schematic
``N$...``, PCB ``$1N...``) are skipped, not reported as mismatches --
backfilling those is M4's job, not an inconsistency.

Status semantics mirror tapeout-check's tri-state (ADR-014) plus WARN:
FAIL (exit 1) when any ERROR finding exists; UNMEASURED (exit 2) when
the schematic (or the PCB, for S3/S4) was not available to check;
WARN (exit 0) when only WARN findings exist; PASS (exit 0) otherwise.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from layout_polish.checkers.constraint_sheet import (
    parse_capacitance_uF,
    parse_inductance_uH,
    parse_resistance_ohm,
)
from layout_polish.finding_contract import alert_counts, semantic_fields
from layout_polish.parser.eprj3_loader import PcbModel
from layout_polish.parser.esch2_loader import SchematicModel

STATUS_PASS = "PASS"
STATUS_WARN = "WARN"
STATUS_FAIL = "FAIL"
STATUS_UNMEASURED = "UNMEASURED"
EXIT_CODES: dict[str, int] = {
    STATUS_PASS: 0,
    STATUS_WARN: 0,
    STATUS_FAIL: 1,
    STATUS_UNMEASURED: 2,
}

SEVERITY_ERROR = "ERROR"
SEVERITY_WARN = "WARN"

# R/C/L designators only ("LED1" must not read as an inductor).
_RCL_DES_RE = re.compile(r"^([RCL])\d")
# DNP markers as standalone tokens. The trailing lookahead keeps "NP0"
# (capacitor dielectric) from matching "NP".
_DNP_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])(DNP|DNI|NP|NM)(?![A-Za-z0-9])", re.IGNORECASE)

_VALUE_PARSERS = {
    "R": ("resistance", "Ω", parse_resistance_ohm),
    "C": ("capacitance", "µF", parse_capacitance_uF),
    "L": ("inductance", "µH", parse_inductance_uH),
}


def is_dnp_marker(text: str | None) -> bool:
    """True when a value/BOM cell carries a do-not-populate marker token."""
    return bool(text and _DNP_TOKEN_RE.search(text))


def rcl_kind(designator: str) -> str | None:
    """'R'/'C'/'L' for plain R/C/L designators, else None."""
    m = _RCL_DES_RE.match((designator or "").strip().upper())
    return m.group(1) if m else None


def parse_rcl_value(kind: str, text: str | None) -> float | None:
    """Parse an R/C/L nominal value to its base unit (Ω / µF / µH)."""
    return _VALUE_PARSERS[kind][2](text)


@dataclass
class SchematicFinding:
    """One schematic-level finding, precisely locatable."""

    code: str  # SCH_* (e.g. SCH_PCB_NET_MISMATCH)
    severity: str  # ERROR | WARN
    title: str
    detail: str
    recommendation: str
    designator: str = ""
    pin_number: str = ""
    pin_name: str = ""
    net_name: str = ""
    sch_net_name: str = ""
    pcb_net_name: str = ""
    value: str = ""
    # Schematic sheet coordinates (10 mil units, Y-up) when known.
    x: float | None = None
    y: float | None = None
    alert_class: str = ""
    confidence: dict[str, Any] = field(default_factory=dict)
    evidence: dict[str, Any] = field(default_factory=dict)
    location: dict[str, Any] = field(default_factory=dict)
    limitations: list[str] = field(default_factory=list)
    requires_human_review: bool = False
    fixable: bool = False

    def __post_init__(self) -> None:
        evidence = dict(self.evidence) or {
            "designator": self.designator, "pin_number": self.pin_number,
            "pin_name": self.pin_name, "net_name": self.net_name,
            "sch_net_name": self.sch_net_name, "pcb_net_name": self.pcb_net_name,
            "value": self.value, "source": "rules",
        }
        location = dict(self.location) or {
            "designator": self.designator, "pin_number": self.pin_number,
            "net_name": self.net_name, "x_sch_10mil": self.x, "y_sch_10mil": self.y,
        }
        sem = semantic_fields("SCH", self.code, severity=self.severity,
                              evidence=evidence, location=location,
                              alert_class=self.alert_class,
                              confidence_level=str(self.confidence.get("level") or ""),
                              confidence_basis=str(self.confidence.get("basis") or ""),
                              limitations=self.limitations or None,
                              requires_human_review=self.requires_human_review or None)
        self.alert_class = sem["alert_class"]; self.confidence = sem["confidence"]
        self.evidence = sem["evidence"]; self.location = sem["location"]
        self.limitations = sem["limitations"]
        self.requires_human_review = sem["requires_human_review"]
        self.severity = sem["severity"]
        self.fixable = False

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "code": self.code,
            "severity": self.severity,
            "title": self.title,
            "detail": self.detail,
            "recommendation": self.recommendation,
            "designator": self.designator,
            "pin_number": self.pin_number,
            "pin_name": self.pin_name,
            "net_name": self.net_name,
            "alert_class": self.alert_class,
            "confidence": dict(self.confidence),
            "evidence": dict(self.evidence),
            "location": dict(self.location),
            "limitations": list(self.limitations),
            "requires_human_review": self.requires_human_review,
            "fixable": False,
        }
        if self.sch_net_name or self.pcb_net_name:
            out["sch_net_name"] = self.sch_net_name
            out["pcb_net_name"] = self.pcb_net_name
        if self.value:
            out["value"] = self.value
        if self.x is not None:
            out["x"] = round(self.x, 2)
        if self.y is not None:
            out["y"] = round(self.y, 2)
        return out


@dataclass
class SchematicAuditReport:
    project: str
    pcb_title: str
    status: str
    exit_code: int
    first_failure: str | None
    findings: list[SchematicFinding] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        by_code: dict[str, int] = {}
        for f in self.findings:
            by_code[f.code] = by_code.get(f.code, 0) + 1
        return {
            "ok": self.status in (STATUS_PASS, STATUS_WARN),
            "status": self.status,
            "exit_code": self.exit_code,
            "project": self.project,
            "pcb_title": self.pcb_title,
            "first_failure": self.first_failure,
            "finding_count": len(self.findings),
            "error_count": sum(1 for f in self.findings if f.severity == SEVERITY_ERROR),
            "warn_count": sum(1 for f in self.findings if f.severity == SEVERITY_WARN),
            "alert_counts": alert_counts(self.findings),
            "findings_by_code": by_code,
            "findings": [f.to_dict() for f in self.findings],
            "stats": self.stats,
        }


def _is_auto_net_name(name: str) -> bool:
    """Auto-generated net names carry no design intent to compare."""
    return not name or name.startswith("$") or name.startswith("N$")


def _check_floating_pins(schematic: SchematicModel) -> list[SchematicFinding]:
    findings: list[SchematicFinding] = []
    for des in sorted(schematic.components):
        comp = schematic.components[des]
        for pin in sorted(comp.pins.values(), key=lambda p: (p.pin_number, p.pin_name)):
            if pin.net_name or pin.no_connect:
                continue
            findings.append(
                SchematicFinding(
                    code="SCH_FLOATING_PIN",
                    severity=SEVERITY_WARN,
                    title="原理图引脚悬空（未连线且未标 NC）",
                    detail=f"{des} 引脚 {pin.pin_number}（{pin.pin_name or '无名'}）未连接任何网络，也没有 NC 标记",
                    recommendation="确认是漏连还是故意悬空；故意悬空请在原理图里标 NC，漏连请补线",
                    designator=des,
                    pin_number=pin.pin_number,
                    pin_name=pin.pin_name,
                    x=pin.x,
                    y=pin.y,
                )
            )
    return findings


def _check_dangling_nets(schematic: SchematicModel) -> list[SchematicFinding]:
    findings: list[SchematicFinding] = []
    for name in sorted(schematic.nets):
        net = schematic.nets[name]
        if net.is_unnamed or len(net.pins) != 1:
            continue
        only = net.pins[0]
        findings.append(
            SchematicFinding(
                code="SCH_DANGLING_NET",
                severity=SEVERITY_WARN,
                title="原理图具名网络只连 1 个引脚",
                detail=f"网络 {name} 只连接了 {only.designator} 引脚 {only.pin_number}，没有第二个端点",
                recommendation="通常是删器件后剩下的线标残留，或漏连了另一端；确认后删除线标或补连",
                designator=only.designator,
                pin_number=only.pin_number,
                pin_name=only.pin_name,
                net_name=name,
            )
        )
    return findings


def _pcb_components_by_designator(pcb: PcbModel) -> dict[str, Any]:
    return {
        (c.designator or "").strip(): c
        for c in pcb.components.values()
        if (c.designator or "").strip()
    }


def _check_pin_number_sets(
    schematic: SchematicModel, pcb: PcbModel
) -> tuple[list[SchematicFinding], dict[str, Any]]:
    pcb_by_des = _pcb_components_by_designator(pcb)
    findings: list[SchematicFinding] = []
    compared = 0
    for des in sorted(schematic.components):
        comp = pcb_by_des.get(des)
        if comp is None:
            continue
        compared += 1
        sch_nums = {str(k) for k in schematic.components[des].pins}
        pad_nums = {str(p.pad_num) for p in comp.pads}
        if sch_nums == pad_nums:
            continue
        only_sch = sorted(sch_nums - pad_nums)
        only_pcb = sorted(pad_nums - sch_nums)
        findings.append(
            SchematicFinding(
                code="SCH_PCB_PIN_COUNT",
                severity=SEVERITY_ERROR,
                title="原理图引脚号与 PCB 焊盘号不一致",
                detail=(
                    f"{des} 原理图引脚号 {sorted(sch_nums)} 与 PCB 焊盘号 {sorted(pad_nums)} 不一致"
                    f"（仅原理图有 {only_sch}，仅 PCB 有 {only_pcb}）"
                ),
                recommendation="符号与封装对不上：检查原理图符号选型与 PCB 封装是否同一器件，更新后重新同步到 PCB",
                designator=des,
            )
        )
    stats = {
        "pin_number_sets_compared": compared,
        "sch_only_designators": sorted(set(schematic.components) - set(pcb_by_des)),
        "pcb_only_designators": sorted(set(pcb_by_des) - set(schematic.components)),
    }
    return findings, stats


def _check_net_agreement(
    schematic: SchematicModel, pcb: PcbModel
) -> tuple[list[SchematicFinding], dict[str, Any]]:
    pcb_by_des = _pcb_components_by_designator(pcb)
    # alias -> canonical net name (aliases are the same electrical net).
    canonical: dict[str, str] = {}
    for net in schematic.nets.values():
        canonical[net.name] = net.name
        for alias in net.aliases:
            canonical[alias] = net.name

    findings: list[SchematicFinding] = []
    compared = 0
    skipped_auto = 0
    for (des, pin_number), sch_net in sorted(schematic.pin_net_map.items()):
        comp = pcb_by_des.get(des)
        if comp is None:
            continue
        pads = [p for p in comp.pads if str(p.pad_num) == str(pin_number)]
        if not pads:
            continue
        sch_named = not _is_auto_net_name(sch_net) and not (
            schematic.nets.get(sch_net) and schematic.nets[sch_net].is_unnamed
        )
        pad_nets = sorted({p.net_name for p in pads if not _is_auto_net_name(p.net_name)})
        if not sch_named or not pad_nets:
            skipped_auto += 1
            continue
        compared += 1
        disagreeing = [n for n in pad_nets if canonical.get(n, n) != sch_net]
        if not disagreeing:
            continue
        pin_name = ""
        sch_comp = schematic.components.get(des)
        if sch_comp is not None and pin_number in sch_comp.pins:
            pin_name = sch_comp.pins[pin_number].pin_name
        findings.append(
            SchematicFinding(
                code="SCH_PCB_NET_MISMATCH",
                severity=SEVERITY_ERROR,
                title="原理图与 PCB 网名不一致",
                detail=(
                    f"{des} 引脚 {pin_number} 原理图网络为 {sch_net}，"
                    f"PCB 焊盘网络为 {', '.join(disagreeing)}"
                ),
                recommendation="原理图与 PCB 脱节：确认哪边是最新设计意图，重新同步（ECO）后再复查",
                designator=des,
                pin_number=str(pin_number),
                pin_name=pin_name,
                net_name=sch_net,
                sch_net_name=sch_net,
                pcb_net_name=", ".join(disagreeing),
            )
        )
    stats = {"net_compared": compared, "net_skipped_auto_or_unnamed": skipped_auto}
    return findings, stats


def _check_values(schematic: SchematicModel) -> tuple[list[SchematicFinding], dict[str, Any]]:
    findings: list[SchematicFinding] = []
    checked = 0
    for des in sorted(schematic.components):
        kind = rcl_kind(des)
        if kind is None:
            continue
        value = (schematic.components[des].value or "").strip()
        if not value or is_dnp_marker(value):
            continue
        checked += 1
        if parse_rcl_value(kind, value) is not None:
            continue
        kind_name, unit, _parser = _VALUE_PARSERS[kind]
        findings.append(
            SchematicFinding(
                code="SCH_VALUE_UNPARSEABLE",
                severity=SEVERITY_WARN,
                title="原理图器件值不可解析",
                detail=f"{des} 的值 {value!r} 无法解析为{kind_name}（期望带单位写法，如 10kΩ / 100nF / 22uH）",
                recommendation="把值改成带单位的标称写法；裸数字无法判断数量级，体检只能判无法判断",
                designator=des,
                value=value,
            )
        )
    return findings, {"values_checked": checked}


def _check_power_pins(
    schematic: SchematicModel,
) -> tuple[list[SchematicFinding], dict[str, Any]]:
    """S5: Power-typed pins must land on a power/ground net.

    Pin-type coverage is poor in real exports (measured: Undefined
    dominates, usb_hub has zero Power-typed pins), so only pins the
    symbol actually typed as Power are judged; the rest are counted
    as cannot-judge in stats, never guessed.
    """
    findings: list[SchematicFinding] = []
    checked = 0
    cannot_judge = 0
    for des in sorted(schematic.components):
        comp = schematic.components[des]
        for pin in sorted(comp.pins.values(), key=lambda p: (p.pin_number, p.pin_name)):
            if pin.pin_type != "Power":
                cannot_judge += 1
                continue
            if not pin.net_name:
                continue  # floating is S1's report, not S5's
            net = schematic.nets.get(pin.net_name)
            if net is None or net.is_unnamed:
                # An unnamed net carries no power/ground intent to
                # judge against (measured: current_0_20ma U4 VCC sits
                # on N$5); count as cannot-judge, never guess.
                cannot_judge += 1
                continue
            checked += 1
            if net.is_power or net.is_ground:
                continue
            if pin.net_name == pin.pin_name:
                # Dedicated net named after the pin (measured: STM32
                # VCAP_1/VCAP_2 regulator-cap pins are Power-typed and
                # correctly land on VCAP_1/VCAP_2 nets, not a rail).
                continue
            findings.append(
                SchematicFinding(
                    code="SCH_POWER_PIN_NET",
                    severity=SEVERITY_WARN,
                    title="电源型引脚落在非电源网络",
                    detail=(
                        f"{des} 引脚 {pin.pin_number}（{pin.pin_name or '无名'}）是 Power 型引脚，"
                        f"却连接在非电源/非地网络 {pin.net_name} 上"
                    ),
                    recommendation="确认电源脚是否接错网络，或符号引脚类型标注是否错误",
                    designator=des,
                    pin_number=pin.pin_number,
                    pin_name=pin.pin_name,
                    net_name=pin.net_name,
                    x=pin.x,
                    y=pin.y,
                )
            )
    return findings, {"power_pins_checked": checked, "power_pin_cannot_judge": cannot_judge}


def audit_schematic(
    schematic: SchematicModel | None,
    pcb: PcbModel | None = None,
    *,
    project_name: str = "",
) -> SchematicAuditReport:
    """Run schematic-level checks S1/S2/S3/S4/S5/S7.

    ``pcb`` is required for S3/S4; without it those two checks are
    UNMEASURED (recorded in stats) and the overall status reflects that
    unless an ERROR finding already fails the audit.
    """
    pcb_title = pcb.title if pcb is not None else ""
    if schematic is None:
        return SchematicAuditReport(
            project=project_name,
            pcb_title=pcb_title,
            status=STATUS_UNMEASURED,
            exit_code=EXIT_CODES[STATUS_UNMEASURED],
            first_failure=None,
            findings=[SchematicFinding(
                code="SCH_UNMEASURED", severity=SEVERITY_WARN,
                title="原理图级检查信息不足",
                detail="未加载 .esch2 原理图，无法做原理图级检查",
                recommendation="提供原理图后重新检查；当前结果不是通过",
            )],
            stats={"reason": "未加载 .esch2 原理图，无法做原理图级检查"},
        )

    findings: list[SchematicFinding] = []
    findings.extend(_check_floating_pins(schematic))
    findings.extend(_check_dangling_nets(schematic))
    power_findings, power_stats = _check_power_pins(schematic)
    findings.extend(power_findings)
    value_findings, value_stats = _check_values(schematic)
    findings.extend(value_findings)

    stats: dict[str, Any] = {
        "sch_components": len(schematic.components),
        "sch_nets": len(schematic.nets),
        **power_stats,
        **value_stats,
    }
    unmeasured_checks: list[str] = []
    if pcb is None:
        unmeasured_checks.extend(["SCH_PCB_PIN_COUNT", "SCH_PCB_NET_MISMATCH"])
        stats["pcb_checks"] = "UNMEASURED（未提供 PCB 模型）"
    else:
        pin_findings, pin_stats = _check_pin_number_sets(schematic, pcb)
        net_findings, net_stats = _check_net_agreement(schematic, pcb)
        findings.extend(pin_findings)
        findings.extend(net_findings)
        stats.update(pin_stats)
        stats.update(net_stats)
    stats["unmeasured_checks"] = unmeasured_checks
    for code in unmeasured_checks:
        findings.append(SchematicFinding(
            code="SCH_UNMEASURED", severity=SEVERITY_WARN,
            title="原理图/PCB 对照检查信息不足",
            detail=f"{code} 未测量：未提供 PCB 模型",
            recommendation="提供 PCB 模型后重新检查；当前项目不是通过",
            evidence={"unmeasured_check": code, "source": "rules"},
        ))

    errors = [f for f in findings if f.severity == SEVERITY_ERROR]
    if errors:
        status = STATUS_FAIL
        first_failure = errors[0].detail
    elif unmeasured_checks:
        status = STATUS_UNMEASURED
        first_failure = None
    elif findings:
        status = STATUS_WARN
        first_failure = None
    else:
        status = STATUS_PASS
        first_failure = None

    # Deterministic order: ERROR first, then code/designator/pin.
    findings.sort(key=lambda f: (f.severity != SEVERITY_ERROR, f.code, f.designator, f.pin_number))
    return SchematicAuditReport(
        project=project_name,
        pcb_title=pcb_title,
        status=status,
        exit_code=EXIT_CODES[status],
        first_failure=first_failure,
        findings=findings,
        stats=stats,
    )
