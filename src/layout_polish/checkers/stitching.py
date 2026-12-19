"""M6c stitching rule (Phase 4, item 3): what counts as stitching for a
layer-change event, what it does NOT prove, and its verdict discipline.

This module REPLACES the overturned claim, it does not re-assert it. The
overturned claim (TEST-4L-STM32F405FC.md F-04, as written before the full
scan) was: "no GND via within 3 mm of a USB layer-change via, therefore
no stitching". The full scan overturned it on the facts -- 2 of the 4 USB
layer-change vias DO have a GND via within 3 mm -- and the ErdemA33
follow-up (LIMITATIONS-REPORT.md §8.5.7) showed the deeper problem: a
nearby GND via that only ties one plane to a pad ring does not bridge
anything. Proximity is not stitching. So the rule below defines stitching
by bridging, not by distance.

What counts as stitching
------------------------
For one layer-change event, with reference-plane sets ``before`` (the
from-layer's reference layers) and ``after`` (the to-layer's), a GND via
counts as stitching **iff all three hold**:

1. **Proximity (candidate).** The via is a GND-net via whose centre lies
   within ``stitch_window_mm`` (default 3.0 mm, from the multilayer
   config) of the layer-change via centre. The window only selects
   candidates; it proves nothing by itself.
2. **Span.** The via's span covers the layers it is supposed to bridge
   (through/suture vias span all copper layers; a blind/buried via whose
   stated span does not reach a reference layer cannot bridge to it --
   judged from the topology's ``ViaSpan``, never assumed).
3. **Bridging (the actual test).** The via geometrically contacts a GND
   pour on at least one layer of ``before`` **and** at least one layer of
   ``after`` (``ViaSpan.pour_contacts`` status ``"contact"`` on a GND
   pour). Contact is the via centre inside a same-net pour's filled
   region -- the same geometric evidence as limitations item 3, and the
   same centre-point limit applies (a centre in a clearance hole whose
   pad rim touches pour is ``"no-contact"``).

No stitching is required at all when the two reference sets share a
layer: the return current can stay on the shared plane. Then the verdict
turns on the shared plane's quality instead (see below).

What stitching does NOT prove
-----------------------------
- A GND via within the window proves nothing by itself: it may contact
  only one side's plane, or no plane at all, or a plane that is not a
  reference plane of this event.
- A bridging via does not prove signal integrity: it says nothing about
  impedance continuity, length matching, or whether the return current
  actually takes that path -- only that a bridge exists near the transition.
- Absence of a bridging via does not prove the board fails: the return
  current may use another path. That is why the verdict is "B"
  (potential risk), never a violation.

Verdict discipline (A/B/C -- design review only, never a violation,
never an electrical-safety verdict):

- ``"A"`` -- deterministic. Either (i) the reference sets share a
  continuous GND plane (every shared layer's role is ``GROUND_PLANE``),
  so no stitching is required; or (ii) a bridging GND via exists and
  every plane it lands on is a continuous GND plane.
- ``"B"`` -- potential risk. The return loop's completeness is not fully
  established: the shared reference plane is degraded
  (``GROUND_PLANE_CUT`` / ``MIXED_*`` / ``SPLIT_POWER`` / ...), or no
  bridging via exists within the window, or a bridging via exists but
  lands on a degraded plane. The reason names the exact condition.
- ``"C"`` -- cannot judge. The reference-plane sets are unknown or
  empty, a shared/bridged plane's role is ``UNKNOWN`` /
  ``UNUSED_DECLARED``, or every bridging judgement on the reference
  layers is ``"unknown"`` (no pour data to test contact against). A
  ``"C"`` says the data is missing, nothing about the board.

The assessment is read-only: it consumes a ``CrossLayerTopology`` and a
role table and emits per-event assessments. Consumers: the M6 audit
summary (``services._build_m6_multilayer_summary``, multilayer boards),
``selective.collect_findings(include_m6=True)`` projecting B/C verdicts
to ``STITCHING_*`` findings via ``checkers.aggregator.project_m6_findings``
(B -> alert B / REVIEW, C -> alert D / UNKNOWN, never FAIL, never
auto-fixable), and the cross-module evidence correlation. M5 itself does
not call this module; M6c is its sibling under M6.

Evidence grading: a verdict is only as strong as its reference-plane
evidence. If every reference layer on one side of a disjoint transition
is ``UNKNOWN``/``UNUSED_DECLARED``, that side's plane is unconfirmed and
the verdict is ``C``, not ``B`` (same grade as the shared/bridging paths
give that evidence). ``B`` ("no bridge") requires every in-window
candidate proven non-bridging; unknown contact could still bridge, so
that is ``C``. ``A`` is existential: one shared continuous GND plane, or
the best bridging via in the window landing on one per side, establishes
the path despite other degraded/unjudgeable contacts. Each assessment
records ``evidence["verdict_basis"]`` so B/C totals decompose by reason.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from layout_polish.checkers.cross_layer import CrossLayerTopology, LayerChangeEvent
from layout_polish.checkers.layer_roles import LayerRoleTable, _is_ground_net
from layout_polish.checkers.multilayer_config import MultilayerConfig
from layout_polish.checkers.power_graph import MIL_TO_MM
from layout_polish.parser.eprj3_loader import PcbModel, ViaItem

# Roles that mean "this plane's quality cannot be established".
_UNJUDGEABLE_ROLES = frozenset({"UNKNOWN", "UNUSED_DECLARED"})


@dataclass
class StitchingAssessment:
    """A/B/C stitching verdict for one layer-change event."""

    event_index: int
    net: str
    via_id: str
    x: float
    y: float
    from_layer: int
    to_layer: int
    verdict: str  # "A" | "B" | "C"
    reason: str
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_index": self.event_index,
            "net": self.net,
            "via_id": self.via_id,
            "x": round(self.x, 2),
            "y": round(self.y, 2),
            "from_layer": self.from_layer,
            "to_layer": self.to_layer,
            "verdict": self.verdict,
            "reason": self.reason,
            "evidence": dict(self.evidence),
        }


@dataclass
class StitchingReport:
    """Per-event stitching assessments for one board."""

    board_title: str
    window_mm: float
    assessments: list[StitchingAssessment] = field(default_factory=list)
    summary: dict[str, int] = field(default_factory=dict)
    notes: list[str] = field(default_factory=dict)
    # Decomposition of the A/B/C totals by evidence basis
    # (evidence["verdict_basis"]); a B/C total must never be quoted
    # without this split.
    reason_counts: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "board_title": self.board_title,
            "window_mm": self.window_mm,
            "assessments": [a.to_dict() for a in self.assessments],
            "summary": dict(self.summary),
            "reason_counts": dict(self.reason_counts),
            "notes": list(self.notes),
        }


def _gnd_contact_layers(span: Any) -> set[int]:
    """Layers where a via's centre contacts a GND pour (geometric evidence)."""
    return {
        c.layer_id
        for c in (span.pour_contacts or [])
        if c.status == "contact" and c.pour_net is not None and _is_ground_net(c.pour_net)
    }


def _side_grade(hit_layers: set[int], role_table: LayerRoleTable) -> str:
    """Grade one side of a bridging via from the layers it contacts.

    ``A`` when it lands on a continuous GND plane (extra contacts on
    degraded/unjudgeable layers do not undo that), ``C`` when every
    contacted layer's role is unjudgeable, else ``B`` (established but
    degraded plane).
    """
    roles = [role_table.role_of(lid) for lid in hit_layers]
    if any(role == "GROUND_PLANE" for role in roles):
        return "A"
    if all(role in _UNJUDGEABLE_ROLES for role in roles):
        return "C"
    return "B"


def _candidate_could_bridge(
    span: Any,
    established_before: set[int],
    established_after: set[int],
) -> bool:
    """True when a non-bridging candidate is not *proven* non-bridging.

    A candidate could still bridge when, on each side, at least one
    established reference layer either is actually contacted or its
    contact is unknown (unknown status, missing contact entry for a
    spanned layer, or unknown span). Contact with an unjudgeable-role
    layer does not count: that side's reference plane is unconfirmed
    and is graded separately, never as a proven bridge.
    """
    if span is None:
        return True
    contacts = {c.layer_id: c for c in (span.pour_contacts or [])}
    span_layers = getattr(span, "span_layers", None)

    def possible(side: set[int]) -> bool:
        for lid in side:
            contact = contacts.get(lid)
            if contact is None:
                if span_layers is None or lid in span_layers:
                    return True
            elif contact.status == "unknown":
                return True
            elif (
                contact.status == "contact"
                and contact.pour_net is not None
                and _is_ground_net(contact.pour_net)
            ):
                return True
        return False

    return possible(established_before) and possible(established_after)


def _assess_one_event(
    pcb: PcbModel,
    event: LayerChangeEvent,
    index: int,
    topology: CrossLayerTopology,
    role_table: LayerRoleTable,
    window_mm: float,
) -> StitchingAssessment:
    before = set(event.reference_before)
    after = set(event.reference_after)
    before_roles = {lid: role_table.role_of(lid) for lid in before}
    after_roles = {lid: role_table.role_of(lid) for lid in after}
    shared = before & after
    evidence: dict[str, Any] = {
        "reference_before": sorted(before),
        "reference_after": sorted(after),
        "reference_before_roles": {str(k): v for k, v in sorted(before_roles.items())},
        "reference_after_roles": {str(k): v for k, v in sorted(after_roles.items())},
        "shared_reference_layers": sorted(shared),
        "reference_plane_change": event.reference_plane_change,
        "window_mm": window_mm,
    }
    base = dict(
        event_index=index, net=event.net, via_id=event.via_id,
        x=event.x, y=event.y, from_layer=event.from_layer, to_layer=event.to_layer,
    )

    def done(verdict: str, basis: str, reason: str) -> StitchingAssessment:
        evidence["verdict_basis"] = basis
        return StitchingAssessment(**base, verdict=verdict, reason=reason, evidence=evidence)

    # C: the reference sets are unknown or empty -- nothing to judge.
    if event.reference_plane_change == "unknown" or not before or not after:
        return done(
            "C", "unknown_reference",
            "cannot judge: the reference-plane set of one or both "
            "layers is unknown, so no stitching question can be asked",
        )

    # Shared reference plane: the return current can stay on it, so no
    # stitching via is required. The verdict turns on its quality.
    # Existential: one shared continuous GND plane establishes the path
    # even if another shared layer is degraded or unjudgeable.
    if shared:
        shared_roles = {lid: role_table.role_of(lid) for lid in shared}
        evidence["shared_reference_roles"] = {str(k): v for k, v in sorted(shared_roles.items())}
        continuous = sorted(lid for lid, role in shared_roles.items() if role == "GROUND_PLANE")
        if continuous:
            return done(
                "A", "shared_continuous",
                "deterministic: reference sets share continuous GND "
                "plane(s) "
                + ", ".join(f"L{lid}" for lid in continuous)
                + "; the return current stays on the shared plane, "
                "no stitching via is required",
            )
        if all(role in _UNJUDGEABLE_ROLES for role in shared_roles.values()):
            return done(
                "C", "shared_unjudgeable",
                "cannot judge: shared reference layer(s) "
                + ", ".join(f"L{lid}" for lid in sorted(shared))
                + " have no established role",
            )
        degraded = sorted(
            f"L{lid} ({role})" for lid, role in shared_roles.items()
            if role not in _UNJUDGEABLE_ROLES
        )
        return done(
            "B", "shared_degraded",
            "potential risk (not a violation, not a safety verdict): "
            "the shared reference plane is degraded ("
            + ", ".join(degraded)
            + "); the return current must detour around the cuts, "
            "and that detour is not established by this measurement",
        )

    # Disjoint reference sets: the return current must move from one plane
    # to another, so a bridging GND via is the question.
    spans = {s.via_id: s for s in topology.via_spans}
    candidates: list[tuple[float, ViaItem]] = []
    nearest_mm: float | None = None
    for via in pcb.vias:
        if via.via_id == event.via_id or not _is_ground_net(via.net_name):
            continue
        dist_mm = math.hypot(via.x - event.x, via.y - event.y) * MIL_TO_MM
        if nearest_mm is None or dist_mm < nearest_mm:
            nearest_mm = dist_mm
        if dist_mm <= window_mm:
            candidates.append((dist_mm, via))
    evidence["nearest_gnd_via_mm"] = round(nearest_mm, 2) if nearest_mm is not None else None
    evidence["n_gnd_vias_within_window"] = len(candidates)

    bridging: list[tuple[str, float, ViaItem, set[int], set[int]]] = []
    for dist_mm, via in candidates:
        span = spans.get(via.via_id)
        if span is None:
            continue
        contacts = _gnd_contact_layers(span)
        hit_before, hit_after = contacts & before, contacts & after
        if hit_before and hit_after:
            grades = (_side_grade(hit_before, role_table), _side_grade(hit_after, role_table))
            grade = "A" if grades == ("A", "A") else ("C" if "C" in grades else "B")
            bridging.append((grade, dist_mm, via, hit_before, hit_after))
    evidence["n_bridging_vias_within_window"] = len(bridging)
    if bridging:
        # Best grade in the window decides (A before B before C), nearest
        # within that grade: a nearer degraded bridge does not hide a
        # farther continuous one, and vice versa.
        bridging.sort(key=lambda item: ({"A": 0, "B": 1, "C": 2}[item[0]], item[1]))
        grade, dist_mm, via, hit_before, hit_after = bridging[0]
        landed = sorted(hit_before | hit_after)
        evidence["bridging_via_id"] = via.via_id
        evidence["bridging_via_mm"] = round(dist_mm, 2)
        evidence["bridging_contact_layers"] = landed
        landed_roles = {lid: role_table.role_of(lid) for lid in landed}
        evidence["bridging_contact_roles"] = {str(k): v for k, v in sorted(landed_roles.items())}
        if grade == "C":
            return done(
                "C", "bridging_unjudgeable",
                "cannot judge: bridging via "
                f"{via.via_id} contacts a plane whose role is not "
                "established",
            )
        if grade == "A":
            return done(
                "A", "bridging_continuous",
                "deterministic: GND via "
                f"{via.via_id} within {dist_mm:.2f} mm bridges the "
                "reference planes (contacts GND pour on "
                + ", ".join(f"L{lid}" for lid in landed)
                + ")",
            )
        degraded = sorted(
            f"L{lid} ({role})" for lid, role in landed_roles.items()
            if role != "GROUND_PLANE" and role not in _UNJUDGEABLE_ROLES
        )
        return done(
            "B", "bridging_degraded",
            "potential risk (not a violation, not a safety verdict): "
            f"GND via {via.via_id} bridges the reference planes, but "
            "lands on a degraded plane (" + ", ".join(degraded) + ")",
        )

    # No bridging via. If every reference layer on one side is
    # unjudgeable, that side's reference plane is unconfirmed: the
    # stitching question cannot be asked (C), exactly as on the shared
    # and bridging paths -- absence of a bridge to an unconfirmed plane
    # is not stronger evidence than a bridge to one.
    established_before = {lid for lid in before if before_roles[lid] not in _UNJUDGEABLE_ROLES}
    established_after = {lid for lid in after if after_roles[lid] not in _UNJUDGEABLE_ROLES}
    if not established_before or not established_after:
        unconfirmed = sorted(
            (before if not established_before else set())
            | (after if not established_after else set())
        )
        return done(
            "C", "unjudgeable_reference",
            "cannot judge: reference layer(s) "
            + ", ".join(f"L{lid} ({role_table.role_of(lid)})" for lid in unconfirmed)
            + " have no established role, so the reference plane on "
            "that side is unconfirmed and no stitching verdict can be "
            "based on it (human layer-role annotation required)",
        )
    # B ("none bridges") requires every candidate proven non-bridging.
    # A candidate whose contact with an established reference layer is
    # unknown could still bridge: that is missing data (C), not risk.
    if any(
        _candidate_could_bridge(spans.get(via.via_id), established_before, established_after)
        for _dist, via in candidates
    ):
        return done(
            "C", "unjudgeable_contact",
            "cannot judge: GND via(s) exist within the window, but "
            "their contact with the reference planes is unknown (no "
            "usable pour data on the reference layers)",
        )
    if candidates:
        return done(
            "B", "missing_non_bridging",
            "potential risk (not a violation, not a safety verdict): "
            f"{len(candidates)} GND via(s) within {window_mm:.1f} mm, "
            "but none bridges both reference planes -- the return "
            "current must find another path between "
            + ", ".join(f"L{lid}" for lid in sorted(before))
            + " and "
            + ", ".join(f"L{lid}" for lid in sorted(after))
            + "; proximity alone is not stitching",
        )
    return done(
        "B", "missing_no_candidate",
        "potential risk (not a violation, not a safety verdict): no "
        f"GND via within {window_mm:.1f} mm bridges the reference "
        "planes "
        + ", ".join(f"L{lid}" for lid in sorted(before))
        + " and "
        + ", ".join(f"L{lid}" for lid in sorted(after))
        + "; the return current must find another path",
    )


def assess_layer_change_stitching(
    pcb: PcbModel,
    topology: CrossLayerTopology,
    *,
    role_table: LayerRoleTable | None = None,
    config: MultilayerConfig | None = None,
) -> StitchingReport:
    """Assess stitching for every layer-change event of one board.

    ``role_table`` is built from the PCB when omitted. The window comes
    from ``config`` (default 3.0 mm). Read-only: consumes the topology
    and the role table, emits per-event A/B/C assessments.
    """
    from layout_polish.checkers.layer_roles import identify_layer_roles

    cfg = config if config is not None else MultilayerConfig.defaults()
    table = role_table if role_table is not None else identify_layer_roles(pcb, config=cfg)
    assessments = [
        _assess_one_event(pcb, event, idx, topology, table, cfg.stitch_window_mm)
        for idx, event in enumerate(topology.events)
    ]
    summary = {
        "n_events": len(assessments),
        "n_verdict_A": sum(1 for a in assessments if a.verdict == "A"),
        "n_verdict_B": sum(1 for a in assessments if a.verdict == "B"),
        "n_verdict_C": sum(1 for a in assessments if a.verdict == "C"),
    }
    notes = [
        "Stitching is bridging, not proximity: a GND via counts only when "
        "it contacts a GND pour on a layer of each side's reference set. "
        "A/B/C are design-review verdicts, never violations and never "
        "electrical-safety verdicts.",
        "A shared reference plane needs no stitching via; the verdict then "
        "turns on the shared plane's quality (continuous GND plane -> A, "
        "degraded plane -> B).",
    ]
    reason_counts: dict[str, int] = {}
    for assessment in assessments:
        basis = str(assessment.evidence.get("verdict_basis") or "unknown_basis")
        reason_counts[basis] = reason_counts.get(basis, 0) + 1
    return StitchingReport(
        board_title=topology.board_title,
        window_mm=cfg.stitch_window_mm,
        assessments=assessments,
        summary=summary,
        notes=notes,
        reason_counts=dict(sorted(reason_counts.items())),
    )


def stitching_fix_evidence(assessment: Any, pcb: PcbModel) -> dict[str, Any]:
    """Whether a stitching assessment may be auto-repaired by adding a via.

    Evidence is sufficient only when ALL hold (2026-12-20 repair modes):

    - verdict ``B`` with basis ``missing_no_candidate`` /
      ``missing_non_bridging`` (a bridge is provably absent, not unknown);
    - the reference sets are disjoint and each side has at least one
      ``GROUND_PLANE`` reference layer (continuous plane, established
      role -- degraded/unjudgeable planes stay advice-only);
    - one and the same ground net has filled pour regions on a
      ground-plane reference layer of BOTH sides. Different ground nets
      per side (e.g. AGND vs DGND) would make the via a ground-net
      merge, which is manual-switch territory, never auto.

    Position safety (clearance, landing on both pours, no other-net
    pour piercing) is the optimizer's job; this predicate only gates
    whether attempting it is authorized by evidence.
    """
    d = assessment if isinstance(assessment, dict) else assessment.to_dict()
    ev = dict(d.get("evidence") or {})
    out: dict[str, Any] = {"eligible": False, "ground_net": "", "reason": ""}
    if d.get("verdict") != "B" or ev.get("verdict_basis") not in (
            "missing_no_candidate", "missing_non_bridging"):
        out["reason"] = "缝合证据不足（非确定缺桥接），仅建议"
        return out
    before = [int(x) for x in ev.get("reference_before") or []]
    after = [int(x) for x in ev.get("reference_after") or []]
    if not before or not after or set(before) & set(after):
        out["reason"] = "参考集不互斥或未知，无需/无法缝合修复"
        return out
    roles_before = ev.get("reference_before_roles") or {}
    roles_after = ev.get("reference_after_roles") or {}
    plane_before = [lid for lid in before if roles_before.get(str(lid)) == "GROUND_PLANE"]
    plane_after = [lid for lid in after if roles_after.get(str(lid)) == "GROUND_PLANE"]
    if not plane_before or not plane_after:
        out["reason"] = "双侧参考面非连续地平面（退化/未确认），仅建议"
        return out

    def _pour_nets(layers: list[int]) -> set[str]:
        return {
            p.net_name for p in pcb.pours
            if int(p.layer_id) in layers and p.net_name
            and _is_ground_net(p.net_name) and p.filled_regions
        }

    common = _pour_nets(plane_before) & _pour_nets(plane_after)
    if not common:
        out["reason"] = (
            "双侧地平面无同名地网铺铜：补孔将合并不同地网"
            "（如 AGND/DGND），须手动模式打开地网合并/AGND-DGND 开关，仅建议")
        return out
    out["eligible"] = True
    out["ground_net"] = "GND" if "GND" in common else sorted(common)[0]
    out["plane_layers_before"] = plane_before
    out["plane_layers_after"] = plane_after
    out["reason"] = "证据充分：确定缺桥接、双侧连续地平面、同名地网可落"
    return out
