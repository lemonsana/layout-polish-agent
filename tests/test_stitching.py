"""Phase 4 tests: M6c stitching rule (item 3).

The rule replaces the OVERTURNED USB layer-change GND-via proximity
"window" claim (TEST-4L-STM32F405FC.md F-04 as first written: "no GND
via within 3 mm, therefore no stitching" -- a full scan showed 2 of 4
USB layer-change vias DO have a GND via within 3 mm, and LIMITATIONS
§8.5.7 showed a nearby GND via that only ties one plane to a pad ring
bridges nothing). Proximity is not stitching.

The rule: a GND via counts as stitching iff (1) it is within the window
(candidate selection only); (2) its span covers the layers it must
bridge; (3) it geometrically contacts a GND pour on at least one layer
of the event's reference_before set AND at least one layer of
reference_after. No stitching is required when the two reference sets
share a layer -- the verdict then turns on the shared plane's quality.
Stitching proves nothing about signal integrity; absence of a bridge is
B, never a violation.

Lin Hai tests need the real `.epro2` (see test_stackup.py header); they
skip cleanly when the evidence file is absent.
"""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

from layout_polish.checkers.cross_layer import (  # noqa: E402
    CrossLayerTopology,
    LayerChangeEvent,
    ViaPourContact,
    ViaSpan,
    build_cross_layer_topology,
)
from layout_polish.checkers.layer_roles import LayerRoleEntry, LayerRoleTable  # noqa: E402
from layout_polish.checkers.multilayer_config import MultilayerConfig  # noqa: E402
from layout_polish.checkers.stitching import assess_layer_change_stitching  # noqa: E402
from layout_polish.parser.eprj3_loader import PcbModel, ViaItem  # noqa: E402
from layout_polish.parser.eprj3_loader import load_eprj3_project  # noqa: E402
from layout_polish.parser.epro2_unpacker import unpack_epro2_to_eprj3  # noqa: E402

LINHAI_EPRO2 = Path(
    os.environ.get(
        "LINHAI_EPRO2",
        str(Path.home() / "workspace/multilayer-cases/evidence"
            / "linhai-feikong-087c7b347c3244579c76167bc487ca72.epro2"),
    )
)
LINHAI_SHA256 = "04ef9897fad544d1985b743af4c13b0a61e46726d550cd17e0beaab36eba1bee"


def _linhai_available() -> bool:
    if not LINHAI_EPRO2.is_file():
        return False
    return hashlib.sha256(LINHAI_EPRO2.read_bytes()).hexdigest() == LINHAI_SHA256


def _table(roles: dict[int, str]) -> LayerRoleTable:
    layers = {lid: LayerRoleEntry(lid, role, "derived") for lid, role in roles.items()}
    return LayerRoleTable(
        board_title="Synth", stackup_status="complete",
        declared_copper_layers=sorted(roles), layers=layers,
    )


def _event(before, after, change="yes") -> LayerChangeEvent:
    return LayerChangeEvent(
        net="USB_DP", via_id="v_sig", x=1000.0, y=1000.0,
        from_layer=1, to_layer=16, from_role="MIXED_SIGNAL_POUR",
        to_role="MIXED_SIGNAL_POUR", reference_plane_change=change,
        reference_before=list(before), reference_after=list(after),
        layers_spanned=[1, 15, 16, 2], span_basis="assumed_through_hole",
    )


def _gnd_span(via_id: str, contacts: list[tuple[int, str]]) -> ViaSpan:
    return ViaSpan(
        via_id=via_id, net="GND", x=1050.0, y=1000.0,
        via_type_raw="NORMAL", type_class="through",
        span_layers=[1, 15, 16, 2], span_basis="assumed_through_hole",
        connected_layers=[1, 15, 16, 2],
        pour_contacts=[ViaPourContact(lid, status, "GND") for lid, status in contacts],
    )


def _board(vias) -> PcbModel:
    return PcbModel(
        pcb_path=Path("synth.epcb2"), title="Synth", vias=list(vias),
        active_copper_layers=[1, 15, 16, 2],
    )


def _topo(event, spans) -> CrossLayerTopology:
    return CrossLayerTopology(
        board_title="Synth", ordered_copper_layers=[1, 15, 16, 2],
        layer_order_basis="stackup", via_spans=list(spans), events=[event],
    )


class TestStitchingSynthetic(unittest.TestCase):
    def test_shared_continuous_gnd_plane_is_A_no_via_needed(self) -> None:
        pcb = _board([])
        table = _table({1: "MIXED_SIGNAL_POUR", 15: "GROUND_PLANE", 16: "SPLIT_POWER", 2: "MIXED_SIGNAL_POUR"})
        rep = assess_layer_change_stitching(pcb, _topo(_event([15], [15]), []), role_table=table)
        self.assertEqual(rep.assessments[0].verdict, "A")
        self.assertIn("no stitching via is required", rep.assessments[0].reason)

    def test_shared_degraded_plane_is_B(self) -> None:
        pcb = _board([])
        table = _table({1: "MIXED_SIGNAL_POUR", 15: "MIXED_GND_ROUTING", 16: "SPLIT_POWER", 2: "MIXED_SIGNAL_POUR"})
        rep = assess_layer_change_stitching(pcb, _topo(_event([15], [15]), []), role_table=table)
        self.assertEqual(rep.assessments[0].verdict, "B")
        self.assertIn("degraded", rep.assessments[0].reason)
        self.assertIn("not a violation", rep.assessments[0].reason)

    def test_bridging_gnd_via_is_A(self) -> None:
        gnd = ViaItem("g1", "GND", 1050.0, 1000.0, 20.0, 10.0, via_type="NORMAL")
        pcb = _board([gnd])
        table = _table({1: "MIXED_SIGNAL_POUR", 15: "GROUND_PLANE", 16: "GROUND_PLANE", 2: "MIXED_SIGNAL_POUR"})
        span = _gnd_span("g1", [(15, "contact"), (16, "contact")])
        rep = assess_layer_change_stitching(
            pcb, _topo(_event([15], [16]), [span]), role_table=table
        )
        a = rep.assessments[0]
        self.assertEqual(a.verdict, "A")
        self.assertEqual(a.evidence["bridging_via_id"], "g1")
        self.assertAlmostEqual(a.evidence["bridging_via_mm"], 1.27, delta=0.01)

    def test_gnd_via_in_window_without_bridge_is_B(self) -> None:
        """The overturned-claim case: proximity alone is not stitching.
        A GND via 1.27 mm away that contacts only one side's plane is B,
        and the reason says so."""
        gnd = ViaItem("g1", "GND", 1050.0, 1000.0, 20.0, 10.0, via_type="NORMAL")
        pcb = _board([gnd])
        table = _table({1: "MIXED_SIGNAL_POUR", 15: "GROUND_PLANE", 16: "GROUND_PLANE", 2: "MIXED_SIGNAL_POUR"})
        span = _gnd_span("g1", [(15, "contact"), (16, "no-contact")])
        rep = assess_layer_change_stitching(
            pcb, _topo(_event([15], [16]), [span]), role_table=table
        )
        a = rep.assessments[0]
        self.assertEqual(a.verdict, "B")
        self.assertIn("proximity alone is not stitching", a.reason)
        self.assertEqual(a.evidence["n_gnd_vias_within_window"], 1)

    def test_no_gnd_via_in_window_is_B(self) -> None:
        pcb = _board([])
        table = _table({1: "MIXED_SIGNAL_POUR", 15: "GROUND_PLANE", 16: "GROUND_PLANE", 2: "MIXED_SIGNAL_POUR"})
        rep = assess_layer_change_stitching(pcb, _topo(_event([15], [16]), []), role_table=table)
        self.assertEqual(rep.assessments[0].verdict, "B")
        self.assertIn("no GND via within 3.0 mm", rep.assessments[0].reason)

    def test_unknown_reference_sets_is_C(self) -> None:
        pcb = _board([])
        table = _table({1: "MIXED_SIGNAL_POUR", 15: "GROUND_PLANE", 16: "GROUND_PLANE", 2: "MIXED_SIGNAL_POUR"})
        rep = assess_layer_change_stitching(
            pcb, _topo(_event([], [], change="unknown"), []), role_table=table
        )
        self.assertEqual(rep.assessments[0].verdict, "C")

    def test_shared_plane_with_unknown_role_is_C(self) -> None:
        pcb = _board([])
        table = _table({1: "MIXED_SIGNAL_POUR", 15: "UNKNOWN", 16: "GROUND_PLANE", 2: "MIXED_SIGNAL_POUR"})
        rep = assess_layer_change_stitching(pcb, _topo(_event([15], [15]), []), role_table=table)
        self.assertEqual(rep.assessments[0].verdict, "C")

    def test_bridging_via_on_degraded_plane_is_B(self) -> None:
        gnd = ViaItem("g1", "GND", 1050.0, 1000.0, 20.0, 10.0, via_type="NORMAL")
        pcb = _board([gnd])
        table = _table({1: "MIXED_SIGNAL_POUR", 15: "GROUND_PLANE", 16: "MIXED_GND_ROUTING", 2: "MIXED_SIGNAL_POUR"})
        span = _gnd_span("g1", [(15, "contact"), (16, "contact")])
        rep = assess_layer_change_stitching(
            pcb, _topo(_event([15], [16]), [span]), role_table=table
        )
        self.assertEqual(rep.assessments[0].verdict, "B")
        self.assertIn("degraded plane", rep.assessments[0].reason)

    def test_gnd_via_with_unknown_contact_is_C(self) -> None:
        gnd = ViaItem("g1", "GND", 1050.0, 1000.0, 20.0, 10.0, via_type="NORMAL")
        pcb = _board([gnd])
        table = _table({1: "MIXED_SIGNAL_POUR", 15: "GROUND_PLANE", 16: "GROUND_PLANE", 2: "MIXED_SIGNAL_POUR"})
        span = _gnd_span("g1", [(15, "unknown"), (16, "unknown")])
        rep = assess_layer_change_stitching(
            pcb, _topo(_event([15], [16]), [span]), role_table=table
        )
        self.assertEqual(rep.assessments[0].verdict, "C")

    def test_window_comes_from_config(self) -> None:
        """A GND via 4.0 mm away is outside the default 3.0 mm window (B)
        but inside a 5.0 mm window -- where it bridges, the verdict is A."""
        gnd = ViaItem("g1", "GND", 1000.0 + 4.0 / 0.0254, 1000.0, 20.0, 10.0, via_type="NORMAL")
        pcb = _board([gnd])
        table = _table({1: "MIXED_SIGNAL_POUR", 15: "GROUND_PLANE", 16: "GROUND_PLANE", 2: "MIXED_SIGNAL_POUR"})
        span = ViaSpan(
            via_id="g1", net="GND", x=gnd.x, y=gnd.y,
            via_type_raw="NORMAL", type_class="through",
            span_layers=[1, 15, 16, 2], span_basis="assumed_through_hole",
            connected_layers=[1, 15, 16, 2],
            pour_contacts=[ViaPourContact(15, "contact", "GND"), ViaPourContact(16, "contact", "GND")],
        )
        topo = _topo(_event([15], [16]), [span])
        default = assess_layer_change_stitching(pcb, topo, role_table=table)
        self.assertEqual(default.assessments[0].verdict, "B")
        self.assertEqual(default.assessments[0].evidence["n_gnd_vias_within_window"], 0)
        wide = assess_layer_change_stitching(
            pcb, topo, role_table=table, config=MultilayerConfig(stitch_window_mm=5.0)
        )
        self.assertEqual(wide.assessments[0].verdict, "A")
        self.assertEqual(wide.window_mm, 5.0)

    def test_no_electrical_safety_wording(self) -> None:
        pcb = _board([])
        table = _table({1: "MIXED_SIGNAL_POUR", 15: "GROUND_PLANE", 16: "GROUND_PLANE", 2: "MIXED_SIGNAL_POUR"})
        rep = assess_layer_change_stitching(pcb, _topo(_event([15], [16]), []), role_table=table)
        self.assertNotIn("电气安全", repr(rep.to_dict()))


class TestStitchingEvidenceGrading(unittest.TestCase):
    """P1: verdict grade must not exceed reference-plane evidence."""

    def test_disjoint_unknown_reference_side_is_C_not_B(self) -> None:
        # No GND via at all, but the before-side reference layer role is
        # UNKNOWN: absence of a bridge to an unconfirmed plane is
        # cannot-judge, not potential risk.
        pcb = _board([])
        table = _table({1: "MIXED_SIGNAL_POUR", 15: "UNKNOWN", 16: "GROUND_PLANE", 2: "MIXED_SIGNAL_POUR"})
        rep = assess_layer_change_stitching(pcb, _topo(_event([15], [16]), []), role_table=table)
        a = rep.assessments[0]
        self.assertEqual(a.verdict, "C")
        self.assertEqual(a.evidence["verdict_basis"], "unjudgeable_reference")
        self.assertEqual(rep.reason_counts, {"unjudgeable_reference": 1})

    def test_disjoint_unused_reference_side_is_C_not_B(self) -> None:
        # Zynq 8L pattern: adjacent layer UNUSED_DECLARED (no copper),
        # so it cannot be the reference plane the verdict names.
        gnd = ViaItem("g1", "GND", 1050.0, 1000.0, 20.0, 10.0, via_type="NORMAL")
        pcb = _board([gnd])
        table = _table({1: "MIXED_SIGNAL_POUR", 15: "UNUSED_DECLARED", 16: "MIXED_SIGNAL_POUR", 2: "MIXED_SIGNAL_POUR"})
        span = _gnd_span("g1", [(15, "unknown"), (16, "contact")])
        rep = assess_layer_change_stitching(pcb, _topo(_event([15], [16]), [span]), role_table=table)
        self.assertEqual(rep.assessments[0].verdict, "C")
        self.assertEqual(rep.assessments[0].evidence["verdict_basis"], "unjudgeable_reference")

    def test_established_side_alongside_unknown_still_B(self) -> None:
        # before={UNKNOWN, GROUND_PLANE}: the question is askable via the
        # established plane, so no bridge remains B (not downgraded).
        pcb = _board([])
        table = _table({1: "MIXED_SIGNAL_POUR", 15: "UNKNOWN", 16: "GROUND_PLANE", 17: "GROUND_PLANE", 2: "MIXED_SIGNAL_POUR"})
        rep = assess_layer_change_stitching(pcb, _topo(_event([15, 17], [16]), []), role_table=table)
        self.assertEqual(rep.assessments[0].verdict, "B")
        self.assertEqual(rep.assessments[0].evidence["verdict_basis"], "missing_no_candidate")

    def test_candidate_with_unknown_contact_blocks_B(self) -> None:
        # One candidate proven non-bridging plus one whose after-side
        # contact is unknown: "none bridges" is not established -> C.
        g1 = ViaItem("g1", "GND", 1050.0, 1000.0, 20.0, 10.0, via_type="NORMAL")
        g2 = ViaItem("g2", "GND", 1100.0, 1000.0, 20.0, 10.0, via_type="NORMAL")
        pcb = _board([g1, g2])
        table = _table({1: "MIXED_SIGNAL_POUR", 15: "GROUND_PLANE", 16: "GROUND_PLANE", 2: "MIXED_SIGNAL_POUR"})
        spans = [
            _gnd_span("g1", [(15, "contact"), (16, "no-contact")]),
            _gnd_span("g2", [(15, "contact"), (16, "unknown")]),
        ]
        rep = assess_layer_change_stitching(pcb, _topo(_event([15], [16]), spans), role_table=table)
        self.assertEqual(rep.assessments[0].verdict, "C")
        self.assertEqual(rep.assessments[0].evidence["verdict_basis"], "unjudgeable_contact")

    def test_shared_continuous_plane_wins_over_unknown_shared(self) -> None:
        pcb = _board([])
        table = _table({1: "MIXED_SIGNAL_POUR", 15: "UNKNOWN", 16: "GROUND_PLANE", 2: "MIXED_SIGNAL_POUR"})
        rep = assess_layer_change_stitching(pcb, _topo(_event([15, 16], [15, 16]), []), role_table=table)
        self.assertEqual(rep.assessments[0].verdict, "A")
        self.assertEqual(rep.assessments[0].evidence["verdict_basis"], "shared_continuous")

    def test_best_bridging_via_wins_over_nearest_degraded(self) -> None:
        near = ViaItem("g_near", "GND", 1050.0, 1000.0, 20.0, 10.0, via_type="NORMAL")
        far = ViaItem("g_far", "GND", 1100.0, 1000.0, 20.0, 10.0, via_type="NORMAL")
        pcb = _board([near, far])
        table = _table({1: "MIXED_SIGNAL_POUR", 15: "GROUND_PLANE", 16: "GROUND_PLANE", 17: "MIXED_GND_ROUTING", 18: "MIXED_GND_ROUTING", 2: "MIXED_SIGNAL_POUR"})
        spans = [
            _gnd_span("g_near", [(17, "contact"), (18, "contact")]),
            _gnd_span("g_far", [(15, "contact"), (16, "contact")]),
        ]
        rep = assess_layer_change_stitching(
            pcb, _topo(_event([15, 17], [16, 18]), spans), role_table=table
        )
        a = rep.assessments[0]
        self.assertEqual(a.verdict, "A")
        self.assertEqual(a.evidence["bridging_via_id"], "g_far")
        self.assertEqual(a.evidence["n_bridging_vias_within_window"], 2)

    def test_extra_degraded_contact_does_not_undo_continuous_bridge(self) -> None:
        gnd = ViaItem("g1", "GND", 1050.0, 1000.0, 20.0, 10.0, via_type="NORMAL")
        pcb = _board([gnd])
        table = _table({1: "MIXED_SIGNAL_POUR", 15: "GROUND_PLANE", 16: "GROUND_PLANE", 17: "MIXED_SIGNAL_POUR", 2: "MIXED_SIGNAL_POUR"})
        span = _gnd_span("g1", [(15, "contact"), (17, "contact"), (16, "contact")])
        rep = assess_layer_change_stitching(
            pcb, _topo(_event([15, 17], [16]), [span]), role_table=table
        )
        self.assertEqual(rep.assessments[0].verdict, "A")
        self.assertEqual(rep.assessments[0].evidence["verdict_basis"], "bridging_continuous")

    def test_zynq_role_pattern_never_yields_A_or_B(self) -> None:
        """Constructed 8L board with the pinned Zynq role pattern
        (MSP/UNUSED/UNKNOWN/MSP/UNUSED/MSP/UNUSED/MSP, no GROUND_PLANE):
        every routed-layer transition is C -- A is structurally
        impossible and B would name an unconfirmed reference plane.
        This is the mechanism behind the historical A0/B405/C66."""
        ordered = [1, 15, 16, 17, 18, 19, 20, 2]
        roles = {1: "MIXED_SIGNAL_POUR", 15: "UNUSED_DECLARED", 16: "UNKNOWN",
                 17: "MIXED_SIGNAL_POUR", 18: "UNUSED_DECLARED",
                 19: "MIXED_SIGNAL_POUR", 20: "UNUSED_DECLARED",
                 2: "MIXED_SIGNAL_POUR"}
        refs = {lid: [ordered[j] for j in (i - 1, i + 1) if 0 <= j < len(ordered)]
                for i, lid in enumerate(ordered)}
        routed = [lid for lid in ordered if roles[lid] != "UNUSED_DECLARED"]
        events = []
        for a in routed:
            for b in routed:
                if a != b:
                    ev = _event(refs[a], refs[b])
                    ev.from_layer, ev.to_layer = a, b
                    events.append(ev)
        topo = CrossLayerTopology(
            board_title="Synth8L", ordered_copper_layers=ordered,
            layer_order_basis="stackup", via_spans=[], events=events,
        )
        rep = assess_layer_change_stitching(_board([]), topo, role_table=_table(roles))
        self.assertEqual(rep.summary["n_events"], 20)
        self.assertEqual(rep.summary["n_verdict_A"], 0)
        self.assertEqual(rep.summary["n_verdict_B"], 0)
        self.assertEqual(rep.summary["n_verdict_C"], 20)
        self.assertEqual(
            rep.reason_counts,
            {"shared_unjudgeable": 6, "unjudgeable_reference": 14},
        )


@unittest.skipUnless(_linhai_available(), "Lin Hai .epro2 evidence file not present")
class TestStitchingLinhai(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        manifest = unpack_epro2_to_eprj3(LINHAI_EPRO2, Path(cls._tmp.name), sanitize=True)
        project = load_eprj3_project(manifest)
        by_title = {p.title: p for p in project.pcbs}
        cls.main = by_title["主控板V2.1-4层"]
        cls.topo = build_cross_layer_topology(cls.main)
        cls.rep = assess_layer_change_stitching(cls.main, cls.topo)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_usb_events_are_B_via_shared_degraded_plane(self) -> None:
        """Reframes TEST L-10: the 4 USB layer-change vias share L15
        (MIXED_GND_ROUTING) across the transition, so the verdict is B
        (shared plane degraded) -- not the overturned "no via within
        3 mm" window claim."""
        usb = [a for a in self.rep.assessments if a.net in ("OTG_FS_DP", "OTG_FS_DM")]
        self.assertEqual(len(usb), 4)
        for a in usb:
            self.assertEqual(a.verdict, "B", a.net)
            self.assertEqual(a.evidence["shared_reference_layers"], [15])
            self.assertIn("degraded", a.reason)

    def test_summary_counts(self) -> None:
        self.assertEqual(self.rep.summary["n_events"], 86)
        self.assertEqual(self.rep.summary["n_verdict_A"], 0)
        self.assertEqual(self.rep.summary["n_verdict_B"], 86)
        self.assertEqual(self.rep.summary["n_verdict_C"], 0)


if __name__ == "__main__":
    unittest.main()
