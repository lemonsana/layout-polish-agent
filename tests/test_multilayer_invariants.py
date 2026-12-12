"""Multilayer hardening invariants (credibility program Phase 3).

SYNTHETIC stackups only (2/4/6/8 copper layers constructed in code).
These tests pin the *invariants* of layer-role inference and
layer-change events, not accuracy on real boards: the 29-board KiCad
corpus has no human layer-role ground truth (see
docs/VERIFICATION-LEVELS.md, 6/8L = L2).

Invariants under test:
  1. Role never comes from layer index alone: the same layer id with
     different pour/net evidence gets a different (or UNKNOWN) role,
     and the same evidence on a different inner id gets the same role.
  2. Basis + confidence are preserved in the output structure: every
     entry carries evidence (pour fractions, track stats, notes) and a
     confidence of derived / unknown / human-annotated; UNKNOWN always
     pairs with confidence "unknown".
  3. Human annotation overrides the machine role, is labelled
     human-annotated, keeps the machine role + evidence, and emits a
     structured disagreement.
  4. UNKNOWN is retained when evidence is absent or conflicting --
     never forced into a guessed role.
  5. Blind/buried vias: declared span (KiCad declared_layers) produces
     layer-change events with span_basis recorded; a blind/buried via
     without declared span stays span-unknown, never assumed.
  6. No electromagnetic / electrical-safety claim language in the
     multilayer output structures.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.checkers.cross_layer import build_cross_layer_topology  # noqa: E402
from layout_polish.checkers.layer_roles import identify_layer_roles  # noqa: E402
from layout_polish.checkers.role_overrides import (  # noqa: E402
    RoleOverride,
    RoleOverrideFile,
)
from layout_polish.parser.eprj3_loader import (  # noqa: E402
    CopperPour,
    PcbModel,
    TrackSegment,
    ViaItem,
)
from layout_polish.parser.stackup import Stackup, StackupLayer  # noqa: E402

OUTLINE = [["R", 0.0, 4000.0, 4000.0, 4000.0, 0, 0]]  # synthetic board


def _stackup(copper: list[int]) -> Stackup:
    layers: list[StackupLayer] = []
    for i, lid in enumerate(copper):
        layers.append(StackupLayer(
            phys_id=i, kind="copper", layer_id=lid, material="copper",
            thickness_mil=1.4, z_index=i * 2, permittivity_raw=None,
            loss_tangent_raw=None, layer_type=None, layer_name=f"L{lid}",
            use=True))
        if i < len(copper) - 1:
            layers.append(StackupLayer(
                phys_id=100 + i, kind="dielectric", layer_id=None,
                material="FR4", thickness_mil=8.0, z_index=i * 2 + 1,
                permittivity_raw=None, loss_tangent_raw=None,
                layer_type=None, layer_name=None, use=True))
    return Stackup(layers=layers, copper_layers=list(copper),
                   completeness="complete")


def _pour(net: str, layer: int, frac: float = 1.0) -> CopperPour:
    w = 4000.0 * frac
    ring = [(0.0, 0.0), (w, 0.0), (w, 4000.0), (0.0, 4000.0)]
    return CopperPour(f"p_{net}_{layer}", net, layer, net,
                      [["R", 0.0, 4000.0, 4000.0, 4000.0, 0, 0]],
                      filled_regions=[(ring, [])])


def _sig_tracks(layer: int, n: int = 12) -> list[TrackSegment]:
    return [TrackSegment(f"t{layer}_{i}", f"SIG_{i}", layer,
                         0.0, i * 300.0, 3900.0, i * 300.0, 8.0)
            for i in range(n)]


def _board(copper, planes: dict[int, str] | None = None, extra_pours=(),
           tracks=None, vias=()) -> PcbModel:
    planes = planes or {}
    if tracks is None:
        tracks = [t for lid in copper if lid not in planes
                  for t in _sig_tracks(lid)]
    pours = [_pour(net, lid) for lid, net in planes.items()] + list(extra_pours)
    nets = sorted({p.net_name for p in pours} | {t.net_name for t in tracks})
    return PcbModel(
        pcb_path=Path("synthetic-multilayer.epcb2"),
        title=f"synthetic-{len(copper)}L",
        tracks=list(tracks), vias=list(vias), pours=pours, nets=nets,
        board_outline=list(OUTLINE), active_copper_layers=list(copper),
        stackup=_stackup(copper))


def _roles(pcb, **kw):
    return {lid: e.role for lid, e in identify_layer_roles(pcb, **kw).layers.items()}


class TestRoleNeverFromIndexAloneSynthetic(unittest.TestCase):
    def test_same_inner_index_different_evidence_different_role(self):
        copper = [1, 15, 16, 2]
        gnd_plane = _board(copper, planes={15: "GND", 16: "+3V3"})
        all_signal = _board(copper, planes={})
        self.assertEqual(_roles(gnd_plane)[15], "GROUND_PLANE")
        self.assertEqual(_roles(all_signal)[15], "SIGNAL")
        self.assertNotEqual(_roles(gnd_plane)[15], _roles(all_signal)[15])

    def test_same_evidence_different_inner_index_same_role(self):
        # GND plane evidence on L15 vs on L16: role follows evidence.
        a = _board([1, 15, 16, 2], planes={15: "GND", 16: "+3V3"})
        b = _board([1, 15, 16, 2], planes={15: "+3V3", 16: "GND"})
        self.assertEqual(_roles(a)[15], _roles(b)[16])
        self.assertEqual(_roles(a)[16], _roles(b)[15])

    def test_textbook_stackups_2_4_6_8_synthetic(self):
        cases = [
            ([1, 2], {}, {1: "SIGNAL", 2: "SIGNAL"}),
            ([1, 15, 16, 2], {15: "GND", 16: "+3V3"},
             {1: "SIGNAL", 15: "GROUND_PLANE", 16: "POWER_PLANE", 2: "SIGNAL"}),
            ([1, 15, 16, 17, 18, 2], {15: "GND", 18: "+3V3"},
             {15: "GROUND_PLANE", 18: "POWER_PLANE", 16: "SIGNAL", 17: "SIGNAL"}),
            ([1, 15, 16, 17, 18, 19, 20, 2], {15: "GND", 16: "+3V3", 19: "GND"},
             {15: "GROUND_PLANE", 16: "POWER_PLANE", 19: "GROUND_PLANE",
              17: "SIGNAL", 20: "SIGNAL"}),
        ]
        for copper, planes, expected in cases:
            roles = _roles(_board(copper, planes=planes))
            for lid, role in expected.items():
                self.assertEqual(roles[lid], role, f"{len(copper)}L layer {lid}")


class TestBasisConfidencePreservedSynthetic(unittest.TestCase):
    def test_every_entry_carries_evidence_and_confidence(self):
        table = identify_layer_roles(
            _board([1, 15, 16, 17, 18, 2], planes={15: "GND", 18: "+3V3"}))
        payload = table.to_dict()
        for lid, entry in payload["layers"].items():
            self.assertIn(entry["confidence"],
                          ("derived", "unknown", "human-annotated"), lid)
            ev = entry["evidence"]
            for key in ("pour_by_net", "track_segments", "track_length_mm",
                        "routing_significant", "declared_in_stackup"):
                self.assertIn(key, ev, (lid, key))
            if entry["role"] == "UNKNOWN":
                self.assertEqual(entry["confidence"], "unknown", lid)
            else:
                self.assertNotEqual(entry["confidence"], "unknown", lid)

    def test_unknown_retained_on_conflicting_pour_mix(self):
        # GND 30% + signal pour 30%, no routing: matches no role rule.
        pcb = _board([1, 15, 16, 2], planes={16: "+3V3"},
                     extra_pours=[_pour("GND", 15, 0.3), _pour("SIG_X", 15, 0.3)],
                     tracks=_sig_tracks(1) + _sig_tracks(2))
        table = identify_layer_roles(pcb)
        entry = table.layers[15]
        self.assertEqual(entry.role, "UNKNOWN")
        self.assertEqual(entry.confidence, "unknown")
        self.assertTrue(entry.evidence.get("notes"),
                        "UNKNOWN must carry its reason in evidence notes")

    def test_unknown_and_unused_distinguished_when_evidence_absent(self):
        # Declared inner layer with no copper at all: UNUSED_DECLARED
        # (declared fact), not a guessed plane/signal role.
        pcb = _board([1, 15, 16, 2], planes={15: "GND"},
                     tracks=_sig_tracks(1) + _sig_tracks(2))
        self.assertEqual(_roles(pcb)[16], "UNUSED_DECLARED")


class TestHumanAnnotationOverridesSynthetic(unittest.TestCase):
    def test_human_role_wins_and_is_labelled(self):
        pcb = _board([1, 15, 16, 2], planes={15: "GND", 16: "+3V3"})
        overrides = RoleOverrideFile(
            overrides={15: RoleOverride(15, "SIGNAL",
                                        asserted_by="synthetic-human",
                                        note="invariant test")},
            source_path="synthetic", stackup_validated=True)
        table = identify_layer_roles(pcb, role_overrides=overrides)
        entry = table.layers[15]
        self.assertEqual(entry.role, "SIGNAL")  # human wins
        self.assertEqual(entry.confidence, "human-annotated")
        self.assertEqual(entry.evidence["machine_role"], "GROUND_PLANE")
        self.assertEqual(
            entry.evidence["human_annotation"]["asserted_by"],
            "synthetic-human")
        # Machine evidence is kept, not overwritten.
        self.assertIn("GND", entry.evidence["pour_by_net"])
        # Disagreement is structured, with both sides.
        self.assertEqual(len(table.role_disagreements), 1)
        d = table.role_disagreements[0]
        self.assertEqual((d.human_role, d.machine_role),
                         ("SIGNAL", "GROUND_PLANE"))
        self.assertIn("role_disagreements", table.to_dict())

    def test_agreeing_annotation_emits_no_disagreement(self):
        pcb = _board([1, 15, 16, 2], planes={15: "GND", 16: "+3V3"})
        overrides = RoleOverrideFile(
            overrides={15: RoleOverride(15, "GROUND_PLANE",
                                        asserted_by="synthetic-human")},
            source_path="synthetic", stackup_validated=True)
        table = identify_layer_roles(pcb, role_overrides=overrides)
        self.assertEqual(table.layers[15].confidence, "human-annotated")
        self.assertEqual(table.role_disagreements, [])


class TestBlindBuriedViaEventsSynthetic(unittest.TestCase):
    def _via_board(self):
        copper = [1, 15, 16, 2]
        tracks = [
            TrackSegment("a", "SIG_A", 1, 0, 2000, 2000, 2000, 8.0),
            TrackSegment("b", "SIG_A", 15, 2000, 2000, 3900, 2000, 8.0),
            TrackSegment("c", "SIG_B", 15, 0, 1000, 2000, 1000, 8.0),
            TrackSegment("d", "SIG_B", 16, 2000, 1000, 3900, 1000, 8.0),
        ]
        vias = [
            ViaItem("v1", "SIG_A", 2000, 2000, 24, 12,
                    via_type="BLIND", declared_layers=[1, 15]),
            ViaItem("v2", "SIG_B", 2000, 1000, 24, 12,
                    via_type="BURIED", declared_layers=[15, 16]),
            ViaItem("v3", "SIG_C", 500, 500, 24, 12, via_type=""),
            ViaItem("v4", "SIG_D", 600, 600, 24, 12, via_type="BLIND"),
        ]
        return _board(copper, planes={15: "GND", 16: "+3V3"},
                      tracks=tracks, vias=vias)

    def test_declared_blind_buried_spans_and_events(self):
        topo = build_cross_layer_topology(self._via_board())
        spans = {s.via_id: s for s in topo.via_spans}
        self.assertEqual(spans["v1"].type_class, "blind")
        self.assertEqual(spans["v1"].span_layers, [1, 15])
        self.assertEqual(spans["v1"].span_basis, "declared_layers")
        self.assertEqual(spans["v2"].type_class, "buried")
        self.assertEqual(spans["v2"].span_layers, [15, 16])
        events = {(e.net, e.from_layer, e.to_layer) for e in topo.events}
        self.assertIn(("SIG_A", 1, 15), events)
        self.assertIn(("SIG_B", 15, 16), events)
        for e in topo.events:
            self.assertEqual(e.span_basis, "declared_layers")
            self.assertIn(e.reference_plane_change, ("yes", "no", "unknown"))

    def test_undeclared_blind_and_unknown_via_span_stays_unknown(self):
        topo = build_cross_layer_topology(self._via_board())
        spans = {s.via_id: s for s in topo.via_spans}
        # Blind via with no declared span: never assumed through-hole.
        self.assertIsNone(spans["v4"].span_layers)
        self.assertEqual(spans["v4"].span_basis, "unknown")
        # Missing via type: type and span both unknown.
        self.assertEqual(spans["v3"].type_class, "unknown")
        self.assertIsNone(spans["v3"].span_layers)

    def test_no_em_or_electrical_safety_claim_language(self):
        pcb = self._via_board()
        blob = json.dumps({
            "roles": identify_layer_roles(pcb).to_dict(),
            "topology": build_cross_layer_topology(pcb).to_dict(),
        }, ensure_ascii=False)
        for banned in ("电磁兼容已", "EMC 通过", "电气安全已", "阻抗已验证",
                       "信号完整性已验证", "electrically safe"):
            self.assertNotIn(banned, blob)


if __name__ == "__main__":
    unittest.main()
