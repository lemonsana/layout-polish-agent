"""M5 return-risk assessment (Phase 4, item 1): A/B/C judgement of a power
module's GND return loop, wired into the M5 audit on multilayer boards.

The explicitly authorised M5 logic change of this task -- and the only
one. It adds a structured assessment to each power-module report; it
changes no existing M5 threshold, issue, severity or count. On 2-layer
boards no assessment is attached, so the output is byte-identical.

Verdict convention (TEST-DCDC-BSD.md §5.6, BSD-board return-loop test,
2026-12-11): A/B/C qualifies the *assertion being made*; A does NOT mean
"good":

- ``"A"`` -- deterministic: the loop's state is established from measured
  facts, and the reason states which state: complete ("the loop is
  complete") or broken ("the path is broken at ..."). Reference case
  (BSD LDO U3): ``return_path_continuous=False`` with a 2.04 mm GND gap
  is verdict **A** -- deterministically broken. An A is never a safety
  claim and never a violation label; it states what the data proves.
- ``"B"`` -- potential risk: no deterministic break, but completeness is
  not fully established either (far GND vias, a split plane under the
  inductor, a degraded reference plane). B is a design-review note, not
  a violation and not a safety verdict; the reason names the condition(s).
- ``"C"`` -- cannot judge: the data needed is missing. Reference case
  (BSD buck U4 pre-fix): ``vout_net`` misjudged as GND, ``output_caps``
  empty, so the output half was never audited -- verdict **C**, "for the
  wrong reason" (the audit gap, not the board).

Per-half verdicts: input (Cin -> IC GND) and output (IC GND -> Cout,
incl. the inductor for a DCDC), because the halves can differ (BSD U4:
input B, output C). Overall ``"A"`` when any half is deterministically
broken (a chain with one broken link is broken), or when both halves are
deterministically complete AND the shared factors (reference-plane role,
IC GND coverage, IC GND via) are all good; overall ``"C"`` when no half
is broken but a half (or the reference plane) cannot be judged; overall
``"B"`` otherwise. The assessment does not measure impedance, loop area
or inductance, and does not re-derive the M5 checks -- it reads their
results, attributing per-half corridor issues by structured half/related_caps fields (titles are display-only).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from layout_polish.checkers.layer_roles import LayerRoleTable
from layout_polish.checkers.power_plane_models import GroundIssue, PowerModuleReport

# Reference-layer roles that mean "no reference plane can be established".
_UNJUDGEABLE_REF_ROLES = frozenset({"UNKNOWN", "UNUSED_DECLARED"})

# Corridor-issue titles carry the half label ("输入电容→芯片地" /
# "芯片地→输出电容"); RETURN_PATH_BROKEN has no half label (it is about
# the cap GND nets as a group) and counts as broken for both halves.
_INPUT_LABEL = "输入电容→芯片地"
_OUTPUT_LABEL = "芯片地→输出电容"
_SPLIT_CODES = ("RETURN_PATH_SPLIT", "RETURN_PATH_BROKEN")


@dataclass
class HalfVerdict:
    """A/B/C verdict for one half of a module's return loop.

    ``conclusion`` states what the verdict means without parsing the
    reason text: ``"complete"`` (A, corridor continuous), ``"broken"``
    (A, corridor split), ``"risk"`` (B), ``"unknown"`` (C).
    """

    verdict: str  # "A" | "B" | "C"
    reason: str
    conclusion: str = "unknown"  # "complete" | "broken" | "risk" | "unknown"

    def to_dict(self) -> dict[str, Any]:
        return {"verdict": self.verdict, "reason": self.reason, "conclusion": self.conclusion}


@dataclass
class ReturnRiskAssessment:
    """A/B/C return-risk verdict for one power module (design review only)."""

    designator: str
    model: str
    module_type: str
    verdict: str  # "A" | "B" | "C"
    reason: str
    input_half: HalfVerdict = field(default_factory=lambda: HalfVerdict("C", ""))
    output_half: HalfVerdict = field(default_factory=lambda: HalfVerdict("C", ""))
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "designator": self.designator,
            "model": self.model,
            "module_type": self.module_type,
            "verdict": self.verdict,
            "reason": self.reason,
            "input_half": self.input_half.to_dict(),
            "output_half": self.output_half.to_dict(),
            "evidence": dict(self.evidence),
        }


def _reference_dielectric(
    role_table: LayerRoleTable, module_layer: int, ref_layer: int | None
) -> float | None:
    """Dielectric thickness (mil) between the module layer and its reference.

    Read off the role table's reference map; ``None`` when the map has no
    entry for the pair (stackup unknown, or a layer with no tracks).
    Never guessed.
    """
    if ref_layer is None:
        return None
    for entry in role_table.reference_map.get(module_layer, []):
        if entry.get("layer_id") == ref_layer:
            return entry.get("dielectric_mil")
    return None


def _half_matches(issue: GroundIssue, name: str, label: str) -> bool:
    if issue.half:
        return issue.half in (name, "both")
    return label in issue.title  # legacy issues without structured half


def _split_issue_for(issues: list[GroundIssue], name: str, label: str) -> GroundIssue | None:
    """A corridor-split/broken issue attributed to one half (structured)."""
    for issue in issues:
        if issue.code == "RETURN_PATH_BROKEN" and _half_matches(issue, name, label) or (
            issue.code == "RETURN_PATH_BROKEN" and not issue.half
        ):
            return issue
        if issue.code == "RETURN_PATH_SPLIT" and _half_matches(issue, name, label):
            return issue
    return None


def _long_loop_issue_for(issues: list[GroundIssue], name: str, label: str) -> GroundIssue | None:
    for issue in issues:
        if issue.code == "LONG_GND_RETURN_LOOP" and _half_matches(issue, name, label):
            return issue
    return None


def _far_cap_on(issues: list[GroundIssue], caps: list[str]) -> GroundIssue | None:
    """A FAR_CAP_GND_VIA issue whose worst cap belongs to `caps`."""
    for issue in issues:
        if issue.code == "FAR_CAP_GND_VIA" and (
            set(issue.related_caps) & set(caps) or issue.designator in caps
        ):
            return issue
    return None


def _assess_half(
    *,
    name: str,
    caps: list[str],
    corridor_mm: float | None,
    issues: list[GroundIssue],
    label: str,
    extra_b: list[str],
) -> HalfVerdict:
    """Judge one half (input or output) of a module's return loop.

    - C: no capacitors associated with this half (the half was never
      audited), or the corridor distance could not be established.
    - A (broken): a corridor-split/broken issue names this half.
    - B: a long-loop issue, a far cap-GND-via, or an `extra_b` condition
      (e.g. the inductor sits over a split plane, output half only).
    - A (complete): caps exist, corridor continuous, nothing else flags.
    """
    if not caps:
        return HalfVerdict(
            "C",
            f"cannot judge: no {name} capacitors associated with this "
            "module, so this half was never audited",
            "unknown",
        )
    if corridor_mm is None:
        return HalfVerdict(
            "C",
            f"cannot judge: the {name} return corridor could not be "
            "established (no GND pad pair)",
            "unknown",
        )
    split = _split_issue_for(issues, name, label)
    if split is not None:
        return HalfVerdict(
            "A",
            f"deterministic: {name} return path broken -- {split.detail}",
            "broken",
        )
    risks: list[str] = list(extra_b)
    long_loop = _long_loop_issue_for(issues, name, label)
    if long_loop is not None:
        risks.append(f"return distance {corridor_mm:.1f} mm is long ({long_loop.detail})")
    far_cap = _far_cap_on(issues, caps)
    if far_cap is not None:
        risks.append(f"capacitor {far_cap.designator} GND via is far ({far_cap.detail})")
    if risks:
        return HalfVerdict(
            "B",
            "potential risk (not a violation, not a safety verdict): "
            + "; ".join(risks),
            "risk",
        )
    return HalfVerdict(
        "A",
        f"deterministic: {name} return corridor continuous "
        f"({corridor_mm:.1f} mm, caps {', '.join(caps)})",
        "complete",
    )


def assess_module_return_risk(
    report: PowerModuleReport,
    role_table: LayerRoleTable,
    *,
    dispatch_route: str = "multilayer",
) -> ReturnRiskAssessment:
    """Judge one power module's GND return loop as A (deterministic),
    B (potential risk) or C (cannot judge), per half + overall.

    Inputs are the module's own M5 measurements (``report``) plus the
    role table's reference-plane mapping -- nothing is re-measured here.
    """
    ref_layer = report.ref_layer_id
    ref_role = role_table.role_of(ref_layer) if ref_layer is not None else "UNKNOWN"
    module_role = role_table.role_of(report.layer_id)
    dielectric_mil = _reference_dielectric(role_table, report.layer_id, ref_layer)
    has_coverage_issue = any(
        issue.code == "LOW_REF_GND_COVERAGE" for issue in report.issues
    )
    evidence: dict[str, Any] = {
        "ref_layer": ref_layer,
        "ref_role": ref_role,
        "module_layer": report.layer_id,
        "module_layer_role": module_role,
        "ref_dielectric_mil": dielectric_mil,
        "ic_gnd_coverage_pct": round(report.ic_gnd_coverage_pct, 1) if report.ic_gnd_coverage_pct is not None else None,
        "inductor_gnd_coverage_pct": (
            round(report.inductor_gnd_coverage_pct, 1)
            if report.inductor_gnd_coverage_pct is not None
            else None
        ),
        "return_path_continuous": report.return_path_continuous,
        "ic_gnd_via_mm": (
            round(report.ic_gnd_via_mm, 2) if report.ic_gnd_via_mm is not None else None
        ),
        "has_low_ref_gnd_coverage_issue": has_coverage_issue,
        "m5_issue_codes": sorted({issue.code for issue in report.issues}),
        "stackup_status": role_table.stackup_status,
        "dispatch_route": dispatch_route,
    }
    if report.reference_evidence:
        evidence["reference_choice"] = report.reference_evidence
        evidence["via_evidence"] = report.via_evidence

    input_half = _assess_half(
        name="input", caps=list(report.input_caps),
        corridor_mm=report.input_to_ic_gnd_mm, issues=report.issues,
        label=_INPUT_LABEL, extra_b=[],
    )
    output_extra_b: list[str] = []
    if any(issue.code == "INDUCTOR_REF_PLANE_SPLIT" for issue in report.issues):
        output_extra_b.append(
            "inductor sits over a split reference plane "
            f"(coverage {report.inductor_gnd_coverage_pct}%)"
            if report.inductor_gnd_coverage_pct is not None
            else "inductor sits over a split reference plane"
        )
    output_half = _assess_half(
        name="output", caps=list(report.output_caps),
        corridor_mm=report.ic_to_output_gnd_mm, issues=report.issues,
        label=_OUTPUT_LABEL, extra_b=output_extra_b,
    )

    base = dict(
        designator=report.designator, model=report.model,
        module_type=report.module_type,
        input_half=input_half, output_half=output_half, evidence=evidence,
    )

    # A broken half breaks the loop deterministically, whatever the other
    # half says (BSD U3: output half broken -> overall A, "return
    # genuinely broken").
    broken = [
        (name, half)
        for name, half in (("input", input_half), ("output", output_half))
        if half.conclusion == "broken"
    ]
    if broken:
        name, half = broken[0]
        other = output_half if name == "input" else input_half
        suffix = (
            f"; the other half is {other.verdict} ({other.conclusion})"
            if other.conclusion != "complete"
            else ""
        )
        return ReturnRiskAssessment(
            **base, verdict="A",
            reason=(
                f"deterministic: return path broken at the {name} half -- "
                f"{half.reason.split(' -- ', 1)[-1]}{suffix}"
            ),
        )

    # C: the reference plane cannot be established, or a half could not be
    # judged and no half is broken (BSD U4 pre-fix: output half C).
    unjudgeable: list[str] = []
    if any(i.code == "RETURN_VIA_UNVERIFIED" for i in report.issues) or report.via_evidence.get("unverified_caps"):
        unjudgeable.append("same-net via span or reference copper contact unverified")
    if role_table.stackup_status == "unknown":
        unjudgeable.append("stackup unknown, so the reference-plane mapping has no declared basis")
    if ref_layer is None:
        unjudgeable.append("no reference layer could be established for this module")
    elif ref_role in _UNJUDGEABLE_REF_ROLES:
        unjudgeable.append(
            f"reference layer L{ref_layer} role is {ref_role} -- no usable "
            "GND reference plane is established"
        )
    if input_half.verdict == "C":
        unjudgeable.append(f"input half: {input_half.reason}")
    if output_half.verdict == "C":
        unjudgeable.append(f"output half: {output_half.reason}")
    if unjudgeable:
        return ReturnRiskAssessment(
            **base, verdict="C",
            reason="cannot judge: " + "; ".join(unjudgeable),
        )

    # A (complete): both halves deterministically complete AND the shared
    # factors good (continuous GND plane, coverage OK, IC GND via present).
    # Both conditions are required: a B half plus a good plane is B, not A
    # (BSD U4 post-fix has both halves B on a continuous GND plane).
    shared_ok = (
        input_half.conclusion == "complete" and output_half.conclusion == "complete"
        and ref_role == "GROUND_PLANE"
        and not has_coverage_issue
        and report.ic_gnd_via_mm is not None
        and not any(issue.code in (
            "FAR_POWER_GND_VIA", "MISSING_POWER_GND_VIA", "FAR_CAP_GND_VIA",
            "LONG_GND_RETURN_LOOP", "RETURN_PATH_SPLIT", "RETURN_PATH_BROKEN",
        ) for issue in report.issues)
    )
    if shared_ok:
        return ReturnRiskAssessment(
            **base, verdict="A",
            reason=(
                "deterministic: return loop complete -- both halves "
                "continuous, IC GND coverage meets the M5 threshold, "
                f"a nearby GND via is geometrically consistent with the reference plane (L{ref_layer}); electrical connectivity not verified"
            ),
        )

    # B: no deterministic break, but completeness is not fully established.
    risks: list[str] = []
    if ref_role != "GROUND_PLANE":
        risks.append(f"reference layer role is {ref_role}, not a continuous GND plane")
    if has_coverage_issue:
        risks.append("GND coverage under the IC is below the M5 warn threshold (LOW_REF_GND_COVERAGE)")
    if report.ic_gnd_via_mm is None:
        risks.append("no same-net GND via near the IC GND pads")
    elif any(issue.code == "FAR_POWER_GND_VIA" for issue in report.issues):
        risks.append(f"IC GND via is far ({report.ic_gnd_via_mm:.2f} mm)")
    for name, half in (("input", input_half), ("output", output_half)):
        if half.verdict == "B":
            risks.append(f"{name} half: {half.reason}")
    return ReturnRiskAssessment(
        **base, verdict="B",
        reason=(
            "potential risk (not a violation, not a safety verdict): the "
            "return loop's completeness is not fully established -- "
            + "; ".join(risks)
        ),
    )


def assess_power_module_return_risks(
    reports: list[PowerModuleReport],
    role_table: LayerRoleTable,
    *,
    dispatch_route: str = "multilayer",
) -> list[ReturnRiskAssessment]:
    """Assess every power-module report of one board (same order)."""
    return [
        assess_module_return_risk(report, role_table, dispatch_route=dispatch_route)
        for report in reports
    ]


def attach_return_risks(
    reports: list[PowerModuleReport],
    pcb: Any,
    *,
    role_table: LayerRoleTable | None = None,
    config: Any | None = None,
) -> list[PowerModuleReport]:
    """Attach A/B/C assessments to a board's module reports, in place.

    The single wiring point for the M5 audit: resolves the dispatch once
    (building the role table only when the caller did not supply one) and
    attaches assessments **only** when the dispatch route is
    ``"multilayer"`` and the config enables return-risk. Every other route
    (2-layer legacy, unsupported, unknown stackup) leaves the reports
    untouched, so their serialized output is byte-identical to before.
    """
    from layout_polish.checkers.multilayer_config import resolve_multilayer_context

    cfg, table, dispatch = resolve_multilayer_context(pcb, config=config, role_table=role_table)
    if dispatch.route != "multilayer" or not cfg.return_risk_enabled:
        return reports
    for assessment in assess_power_module_return_risks(
        reports, table, dispatch_route=dispatch.route
    ):
        for report in reports:
            if report.designator == assessment.designator:
                report.return_risk = assessment.to_dict()
    return reports
