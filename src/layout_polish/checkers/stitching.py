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
role table and emits per-event assessments. No checker consumes it yet.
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
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "board_title": self.board_title,
            "window_mm": self.window_mm,
            "assessments": [a.to_dict() for a in self.assessments],
            "summary": dict(self.summary),
            "notes": list(self.notes),
        }


def _gnd_contact_layers(span: Any) -> set[int]:
    """Layers where a via's centre contacts a GND pour (geometric evidence)."""
    return {
        c.layer_id
        for c in (span.pour_contacts or [])
        if c.status == "contact" and c.pour_net is not None and _is_ground_net(c.pour_net)
    }


def _ref_contact_known(span: Any, ref_layers: set[int]) -> bool:
    """True when at least one reference layer has a determinate contact
    judgement (contact or no-contact) for this via's span."""
    for c in span.pour_contacts or []:
        if c.layer_id in ref_layers and c.status in ("contact", "no-contact"):
            return True
    return False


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

    # C: the reference sets are unknown or empty -- nothing to judge.
    if event.reference_plane_change == "unknown" or not before or not after:
        return StitchingAssessment(
            **base, verdict="C",
            reason=(
                "cannot judge: the reference-plane set of one or both "
                "layers is unknown, so no stitching question can be asked"
            ),
            evidence=evidence,
        )

    # Shared reference plane: the return current can stay on it, so no
    # stitching via is required. The verdict turns on its quality.
    if shared:
        shared_roles = {lid: role_table.role_of(lid) for lid in shared}
        evidence["shared_reference_roles"] = {str(k): v for k, v in sorted(shared_roles.items())}
        if any(role in _UNJUDGEABLE_ROLES for role in shared_roles.values()):
            bad = sorted(lid for lid, role in shared_roles.items() if role in _UNJUDGEABLE_ROLES)
            return StitchingAssessment(
                **base, verdict="C",
                reason=(
                    "cannot judge: shared reference layer(s) "
                    + ", ".join(f"L{lid}" for lid in bad)
                    + " have no established role"
                ),
                evidence=evidence,
            )
        if all(role == "GROUND_PLANE" for role in shared_roles.values()):
            return StitchingAssessment(
                **base, verdict="A",
                reason=(
                    "deterministic: reference sets share continuous GND "
                    "plane(s) "
                    + ", ".join(f"L{lid}" for lid in sorted(shared))
                    + "; the return current stays on the shared plane, "
                    "no stitching via is required"
                ),
                evidence=evidence,
            )
        degraded = sorted(
            f"L{lid} ({role})" for lid, role in shared_roles.items() if role != "GROUND_PLANE"
        )
        return StitchingAssessment(
            **base, verdict="B",
            reason=(
                "potential risk (not a violation, not a safety verdict): "
                "the shared reference plane is degraded ("
                + ", ".join(degraded)
                + "); the return current must detour around the cuts, "
                "and that detour is not established by this measurement"
            ),
            evidence=evidence,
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

    bridging: list[tuple[float, ViaItem, set[int], set[int]]] = []
    any_determinate = False
    for dist_mm, via in candidates:
        span = spans.get(via.via_id)
        if span is None:
            continue
        if _ref_contact_known(span, before | after):
            any_determinate = True
        contacts = _gnd_contact_layers(span)
        hit_before, hit_after = contacts & before, contacts & after
        if hit_before and hit_after:
            bridging.append((dist_mm, via, hit_before, hit_after))
    if bridging:
        bridging.sort(key=lambda item: item[0])
        dist_mm, via, hit_before, hit_after = bridging[0]
        landed = sorted(hit_before | hit_after)
        evidence["bridging_via_id"] = via.via_id
        evidence["bridging_via_mm"] = round(dist_mm, 2)
        evidence["bridging_contact_layers"] = landed
        landed_roles = {lid: role_table.role_of(lid) for lid in landed}
        evidence["bridging_contact_roles"] = {str(k): v for k, v in sorted(landed_roles.items())}
        if any(role in _UNJUDGEABLE_ROLES for role in landed_roles.values()):
            return StitchingAssessment(
                **base, verdict="C",
                reason=(
                    "cannot judge: bridging via "
                    f"{via.via_id} contacts a plane whose role is not "
                    "established"
                ),
                evidence=evidence,
            )
        if all(role == "GROUND_PLANE" for role in landed_roles.values()):
            return StitchingAssessment(
                **base, verdict="A",
                reason=(
                    "deterministic: GND via "
                    f"{via.via_id} within {dist_mm:.2f} mm bridges the "
                    "reference planes (contacts GND pour on "
                    + ", ".join(f"L{lid}" for lid in landed)
                    + ")"
                ),
                evidence=evidence,
            )
        degraded = sorted(
            f"L{lid} ({role})" for lid, role in landed_roles.items() if role != "GROUND_PLANE"
        )
        return StitchingAssessment(
            **base, verdict="B",
            reason=(
                "potential risk (not a violation, not a safety verdict): "
                f"GND via {via.via_id} bridges the reference planes, but "
                "lands on a degraded plane (" + ", ".join(degraded) + ")"
            ),
            evidence=evidence,
        )

    # No bridging via. If no candidate's contact could even be judged on
    # the reference layers, the question itself is unanswerable (C);
    # otherwise the file fact is "no bridge within the window" (B).
    if candidates and not any_determinate:
        return StitchingAssessment(
            **base, verdict="C",
            reason=(
                "cannot judge: GND via(s) exist within the window, but "
                "their contact with the reference planes is unknown (no "
                "usable pour data on the reference layers)"
            ),
            evidence=evidence,
        )
    if candidates:
        return StitchingAssessment(
            **base, verdict="B",
            reason=(
                "potential risk (not a violation, not a safety verdict): "
                f"{len(candidates)} GND via(s) within {window_mm:.1f} mm, "
                "but none bridges both reference planes -- the return "
                "current must find another path between "
                + ", ".join(f"L{lid}" for lid in sorted(before))
                + " and "
                + ", ".join(f"L{lid}" for lid in sorted(after))
                + "; proximity alone is not stitching"
            ),
            evidence=evidence,
        )
    return StitchingAssessment(
        **base, verdict="B",
        reason=(
            "potential risk (not a violation, not a safety verdict): no "
            f"GND via within {window_mm:.1f} mm bridges the reference "
            "planes "
            + ", ".join(f"L{lid}" for lid in sorted(before))
            + " and "
            + ", ".join(f"L{lid}" for lid in sorted(after))
            + "; the return current must find another path"
        ),
        evidence=evidence,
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
    return StitchingReport(
        board_title=topology.board_title,
        window_mm=cfg.stitch_window_mm,
        assessments=assessments,
        summary=summary,
        notes=notes,
    )
