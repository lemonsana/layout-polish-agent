"""Phase 3 tests: cross-layer net topology (prompt §四, read-only module).

Ground truth:
- Lin Hai main board (TEST-4L-LINHAI-FC.md §8.4/§8.5): 85 layer-change vias;
  USB OTG_FS_DP/DM two layer changes each, Top -> Inner2 -> Top, vias at
  CN3 side (750/790, 1115) mil and MCU side (868/898, 650) mil.
- 2-layer samples: every layer-change event must be between layers 1 and 2
  (through-hole vias between the two outer layers).
- Synthetic 4-layer benchmark board: vias carry no `viaType`, so type/span
  must be "unknown" (never guessed), and no net changes layer through a via.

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
    build_cross_layer_topology,
    classify_via_type,
    connected_layers,
    layer_count_support,
    via_span,
)
from layout_polish.checkers.layer_roles import identify_layer_roles  # noqa: E402
from layout_polish.checkers.layer_roles import LayerRoleEntry, LayerRoleTable  # noqa: E402
from layout_polish.parser.eprj3_loader import PcbModel, TrackSegment, ViaItem  # noqa: E402
from layout_polish.parser.eprj3_loader import _on_pcb_via, _PcbLoadState  # noqa: E402
from layout_polish.parser.eprj3_loader import ComponentItem, CopperPour, PadWorld  # noqa: E402
from layout_polish.parser.eprj3_loader import load_eprj3_project, load_pcb_file  # noqa: E402
from layout_polish.parser.epro2_unpacker import unpack_epro2_to_eprj3  # noqa: E402
from test_four_layer_benchmark import _build_four_layer_high_density_board  # noqa: E402
from test_stackup import _jlc_stackup  # noqa: E402

LINHAI_EPRO2 = Path(
    os.environ.get(
        "LINHAI_EPRO2",
        str(Path.home() / "workspace/multilayer-cases/evidence"
            / "linhai-feikong-087c7b347c3244579c76167bc487ca72.epro2"),
    )
)
LINHAI_SHA256 = "04ef9897fad544d1985b743af4c13b0a61e46726d550cd17e0beaab36eba1bee"

SAMPLES = ("stm32f405_board", "usb_hub_board", "current_0_20ma_board")


def _linhai_available() -> bool:
    if not LINHAI_EPRO2.is_file():
        return False
    return hashlib.sha256(LINHAI_EPRO2.read_bytes()).hexdigest() == LINHAI_SHA256


def _load_linhai_project(tmp_dir: Path):
    manifest = unpack_epro2_to_eprj3(LINHAI_EPRO2, tmp_dir, sanitize=True)
    return load_eprj3_project(manifest)


def _track(line_id, net, layer, x1, y1, x2, y2, width=5.0):
    return TrackSegment(line_id, net, layer, x1, y1, x2, y2, width)


def _four_layer_board():
    """Minimal in-memory 4-layer board: one via joining L1 and L16 tracks."""
    return PcbModel(
        pcb_path=Path("synth4.epcb2"),
        title="Synth4",
        tracks=[
            _track("t1a", "SIG", 1, 100.0, 100.0, 200.0, 100.0),
            _track("t1b", "SIG", 16, 200.0, 100.0, 300.0, 100.0),
            _track("t2a", "PWR", 1, 100.0, 200.0, 150.0, 200.0),
        ],
        vias=[
            ViaItem("v1", "SIG", 200.0, 100.0, 20.0, 10.0, via_type="NORMAL"),
            ViaItem("v2", "PWR", 150.0, 200.0, 20.0, 10.0, via_type="NORMAL"),
        ],
        active_copper_layers=[1, 15, 16, 2],
    )


class TestViaTypeParsing(unittest.TestCase):
    def test_samples_retain_via_type(self) -> None:
        """Phase 3 parser step: viaType/unusedInnerLayers retained, read-only."""
        expected = {
            "stm32f405_board": {"NORMAL": 96, "SUTURE": 43},
            "usb_hub_board": {"NORMAL": 150},
            "current_0_20ma_board": {"NORMAL": 77, "SUTURE": 85},
        }
        for name, counts in expected.items():
            pcb = load_pcb_file(ROOT / "samples" / name / "pcb" / "PCB1.epcb2")
            got: dict[str, int] = {}
            for via in pcb.vias:
                got[via.via_type] = got.get(via.via_type, 0) + 1
                self.assertEqual(via.unused_inner_layers, [], (name, via.via_id))
            self.assertEqual(got, counts, name)

    def test_classify_via_type(self) -> None:
        self.assertEqual(classify_via_type("NORMAL"), "through")
        self.assertEqual(classify_via_type("SUTURE"), "suture")
        self.assertEqual(classify_via_type("BLIND"), "blind")
        self.assertEqual(classify_via_type("BURIED"), "buried")
        self.assertEqual(classify_via_type(""), "unknown")
        self.assertEqual(classify_via_type("SOMETHING_ELSE"), "unknown")


class TestViaSpan(unittest.TestCase):
    def test_normal_is_assumed_through_hole(self) -> None:
        span = via_span(
            ViaItem("v", "SIG", 0.0, 0.0, 20.0, 10.0, via_type="NORMAL"),
            [1, 15, 16, 2],
        )
        self.assertEqual(span.type_class, "through")
        self.assertEqual(span.span_layers, [1, 15, 16, 2])
        self.assertEqual(span.span_basis, "assumed_through_hole")
        self.assertTrue(any("ASSUMED" in n for n in span.notes))

    def test_suture_is_assumed_through_hole(self) -> None:
        span = via_span(
            ViaItem("v", "GND", 0.0, 0.0, 20.0, 10.0, via_type="SUTURE"),
            [1, 2],
        )
        self.assertEqual(span.type_class, "suture")
        self.assertEqual(span.span_layers, [1, 2])
        self.assertEqual(span.span_basis, "assumed_through_hole")

    def test_missing_via_type_is_unknown(self) -> None:
        span = via_span(ViaItem("v", "SIG", 0.0, 0.0, 20.0, 10.0), [1, 2])
        self.assertEqual(span.type_class, "unknown")
        self.assertIsNone(span.span_layers)
        self.assertEqual(span.span_basis, "unknown")

    def test_blind_span_unknown_without_unused_layers(self) -> None:
        span = via_span(
            ViaItem("v", "SIG", 0.0, 0.0, 20.0, 10.0, via_type="BLIND"),
            [1, 15, 16, 2],
        )
        self.assertEqual(span.type_class, "blind")
        self.assertIsNone(span.span_layers)
        self.assertEqual(span.span_basis, "unknown")
        self.assertTrue(any("Blind/buried" in n for n in span.notes))

    def test_unused_inner_layers_excluded_with_unvalidated_note(self) -> None:
        span = via_span(
            ViaItem("v", "SIG", 0.0, 0.0, 20.0, 10.0,
                    via_type="NORMAL", unused_inner_layers=[15]),
            [1, 15, 16, 2],
        )
        self.assertEqual(span.span_layers, [1, 16, 2])
        self.assertEqual(span.span_basis, "unused_inner_layers")
        self.assertTrue(any("unvalidated" in n for n in span.notes))


def _blind_buried_board():
    """4-layer board with BLIND/BURIED vias (limitations item 6).

    No real board checked so far carries a BLIND/BURIED via (900 vias,
    all NORMAL/SUTURE, `unusedInnerLayers` all empty), so these records
    are synthetic: each span is stated by the record itself through
    `unusedInnerLayers` and is recorded verbatim — never widened to an
    assumed through-hole. Copper order [1, 15, 16, 2].

    - vb1 BLIND, unused [16, 2]: stated span L1-L15.
    - vb2 BURIED, unused [1, 2]: stated span L15-L16.
    - vb3 BLIND, unused []: the record states no span -> unknown.
    - vb4 NORMAL, unused [15]: stated span L1/L16/L2 (control).
    - vb5 BLIND, unused [16, 2]: claims L1-L15, but a track coincides
      on L16 too — record and track evidence disagree; the event is
      still emitted from the track evidence and the contradiction is
      noted on the span, never hidden.
    A small GND pour on L1 covers vb3's centre (200, 300): vb3's span
    is unknown, so it still gets no pour contacts at all.
    """
    pour = [(180.0, 280.0), (220.0, 280.0), (220.0, 320.0), (180.0, 320.0)]
    return PcbModel(
        pcb_path=Path("synth-blind.epcb2"),
        title="SynthBlind",
        tracks=[
            _track("b1a", "BLIND_SIG", 1, 100.0, 100.0, 200.0, 100.0),
            _track("b1b", "BLIND_SIG", 15, 200.0, 100.0, 300.0, 100.0),
            _track("b2a", "BURIED_SIG", 15, 100.0, 200.0, 200.0, 200.0),
            _track("b2b", "BURIED_SIG", 16, 200.0, 200.0, 300.0, 200.0),
            _track("b3", "BLIND_UNK", 1, 100.0, 300.0, 200.0, 300.0),
            _track("b4", "NORM", 1, 100.0, 150.0, 150.0, 150.0),
            _track("b5a", "BLIND_BAD", 1, 100.0, 250.0, 200.0, 250.0),
            _track("b5b", "BLIND_BAD", 16, 200.0, 250.0, 300.0, 250.0),
        ],
        vias=[
            ViaItem("vb1", "BLIND_SIG", 200.0, 100.0, 20.0, 10.0,
                    via_type="BLIND", unused_inner_layers=[16, 2]),
            ViaItem("vb2", "BURIED_SIG", 200.0, 200.0, 20.0, 10.0,
                    via_type="BURIED", unused_inner_layers=[1, 2]),
            ViaItem("vb3", "BLIND_UNK", 200.0, 300.0, 20.0, 10.0,
                    via_type="BLIND"),
            ViaItem("vb4", "NORM", 150.0, 150.0, 20.0, 10.0,
                    via_type="NORMAL", unused_inner_layers=[15]),
            ViaItem("vb5", "BLIND_BAD", 200.0, 250.0, 20.0, 10.0,
                    via_type="BLIND", unused_inner_layers=[16, 2]),
        ],
        pours=[
            CopperPour("pgnd", "GND", 1, "POUR_GND", [],
                       filled_regions=[(pour, [])]),
        ],
        active_copper_layers=[1, 15, 16, 2],
    )


def _span_by_id(topo, via_id):
    return [v for v in topo.via_spans if v.via_id == via_id][0]


class TestBlindBuriedVias(unittest.TestCase):
    def test_parser_retains_blind_buried_fields(self) -> None:
        """Item 6: the loader keeps viaType/unusedInnerLayers verbatim
        for BLIND/BURIED records (the only span evidence the file has)."""
        model = PcbModel(pcb_path=Path("x.epcb2"), title="x")
        _on_pcb_via(model, _PcbLoadState(), "v1", {
            "netName": "SIG", "centerX": 100.0, "centerY": 200.0,
            "viaDiameter": 20.0, "holeDiameter": 10.0,
            "viaType": " blind ", "unusedInnerLayers": [16, 2],
        })
        via = model.vias[0]
        self.assertEqual(via.via_type, "blind")
        self.assertEqual(via.unused_inner_layers, [16, 2])
        self.assertEqual(classify_via_type(via.via_type), "blind")
        # Malformed unusedInnerLayers values are skipped, not guessed:
        # numeric strings coerce, non-numeric entries drop out.
        _on_pcb_via(model, _PcbLoadState(), "v2", {
            "netName": "SIG", "centerX": 0.0, "centerY": 0.0,
            "viaType": "BURIED", "unusedInnerLayers": ["15", "x", 2],
        })
        self.assertEqual(model.vias[1].unused_inner_layers, [15, 2])
        # A non-list unusedInnerLayers is not a span statement at all.
        _on_pcb_via(model, _PcbLoadState(), "v3", {
            "netName": "SIG", "centerX": 0.0, "centerY": 0.0,
            "viaType": "BLIND", "unusedInnerLayers": "15",
        })
        self.assertEqual(model.vias[2].unused_inner_layers, [])

    def test_blind_span_recorded_as_stated_not_through_hole(self) -> None:
        span = via_span(
            ViaItem("v", "SIG", 0.0, 0.0, 20.0, 10.0,
                    via_type="BLIND", unused_inner_layers=[16, 2]),
            [1, 15, 16, 2],
        )
        self.assertEqual(span.type_class, "blind")
        self.assertEqual(span.span_layers, [1, 15])
        self.assertEqual(span.span_basis, "unused_inner_layers")
        self.assertNotEqual(span.span_basis, "assumed_through_hole")

    def test_buried_span_recorded_as_stated(self) -> None:
        span = via_span(
            ViaItem("v", "SIG", 0.0, 0.0, 20.0, 10.0,
                    via_type="BURIED", unused_inner_layers=[1, 2]),
            [1, 15, 16, 2],
        )
        self.assertEqual(span.type_class, "buried")
        self.assertEqual(span.span_layers, [15, 16])
        self.assertEqual(span.span_basis, "unused_inner_layers")

    def test_blind_without_stated_span_is_unknown(self) -> None:
        span = via_span(
            ViaItem("v", "SIG", 0.0, 0.0, 20.0, 10.0, via_type="BLIND"),
            [1, 15, 16, 2],
        )
        self.assertEqual(span.type_class, "blind")
        self.assertIsNone(span.span_layers)
        self.assertEqual(span.span_basis, "unknown")

    def test_topology_marks_blind_buried_spans(self) -> None:
        """Item 6: full topology over the synthetic board — no crash,
        stated spans recorded verbatim, unstated span unknown, and no
        BLIND/BURIED via is ever widened to an assumed through-hole."""
        topo = build_cross_layer_topology(_blind_buried_board())
        self.assertEqual(topo.summary["n_vias"], 5)
        self.assertEqual(topo.summary["n_vias_by_type"], {
            "through": 1, "suture": 0, "blind": 3, "buried": 1, "unknown": 0,
        })
        self.assertEqual(topo.summary["n_vias_by_span_basis"], {
            "assumed_through_hole": 0, "unused_inner_layers": 4,
            # Item 8: the summary also counts the KiCad "declared_layers"
            # basis; no via on this EDA-style board declares one.
            "declared_layers": 0, "unknown": 1,
        })
        vb1 = _span_by_id(topo, "vb1")
        self.assertEqual((vb1.type_class, vb1.span_layers, vb1.span_basis),
                         ("blind", [1, 15], "unused_inner_layers"))
        self.assertEqual(vb1.connected_layers, [1, 15])
        vb2 = _span_by_id(topo, "vb2")
        self.assertEqual((vb2.type_class, vb2.span_layers, vb2.span_basis),
                         ("buried", [15, 16], "unused_inner_layers"))
        self.assertEqual(vb2.connected_layers, [15, 16])
        vb3 = _span_by_id(topo, "vb3")
        self.assertEqual((vb3.type_class, vb3.span_layers, vb3.span_basis),
                         ("blind", None, "unknown"))
        self.assertEqual(vb3.connected_layers, [1])
        # No BLIND/BURIED span is ever recorded as assumed through-hole.
        for span in topo.via_spans:
            if span.type_class in ("blind", "buried"):
                self.assertNotEqual(span.span_basis, "assumed_through_hole")

    def test_blind_buried_events_carry_stated_span_basis(self) -> None:
        topo = build_cross_layer_topology(_blind_buried_board())
        self.assertEqual(topo.summary["n_layer_change_events"], 3)
        self.assertEqual(topo.summary["n_layer_change_vias"], 3)
        by_via = {e.via_id: e for e in topo.events}
        self.assertEqual((by_via["vb1"].from_layer, by_via["vb1"].to_layer),
                         (1, 15))
        self.assertEqual(by_via["vb1"].span_basis, "unused_inner_layers")
        self.assertEqual(by_via["vb1"].reference_plane_change, "yes")
        self.assertEqual(by_via["vb1"].layers_spanned, [])
        self.assertEqual((by_via["vb2"].from_layer, by_via["vb2"].to_layer),
                         (15, 16))
        self.assertEqual(by_via["vb2"].span_basis, "unused_inner_layers")
        self.assertEqual(by_via["vb2"].reference_plane_change, "yes")
        # vb3 (unknown span, single connected layer) emits no event.
        self.assertNotIn("vb3", by_via)
        # vb4 (NORMAL, stated span, single connected layer) emits no event.
        self.assertNotIn("vb4", by_via)

    def test_pour_contacts_restricted_to_stated_span(self) -> None:
        """Pour contact is judged only on the stated span layers — never
        on layers the record says the via does not reach — and not at all
        when the span is unknown (even under a covering pour)."""
        topo = build_cross_layer_topology(_blind_buried_board())
        vb1 = _span_by_id(topo, "vb1")
        self.assertEqual([c.layer_id for c in vb1.pour_contacts], [1, 15])
        self.assertEqual(_contacts_by_layer(vb1)[1].status, "no-contact")
        self.assertIsNone(_contacts_by_layer(vb1)[1].pour_net)
        self.assertEqual(_contacts_by_layer(vb1)[15].status, "unknown")
        vb2 = _span_by_id(topo, "vb2")
        self.assertEqual([c.layer_id for c in vb2.pour_contacts], [15, 16])
        # vb3's centre sits inside the L1 GND pour, but its span is
        # unknown: no layers to judge, so no contacts — not a guess.
        vb3 = _span_by_id(topo, "vb3")
        self.assertEqual(vb3.pour_contacts, [])

    def test_track_outside_stated_span_is_flagged_not_hidden(self) -> None:
        """vb5 claims L1-L15 but a track coincides on L16: the event is
        still emitted from the track evidence, and the contradiction is
        recorded on the span instead of being silently passed over."""
        topo = build_cross_layer_topology(_blind_buried_board())
        vb5 = _span_by_id(topo, "vb5")
        self.assertEqual(vb5.span_layers, [1, 15])
        self.assertEqual(vb5.connected_layers, [1, 16])
        self.assertTrue(
            any("outside the via's stated span" in n for n in vb5.notes),
            vb5.notes,
        )
        event = [e for e in topo.events if e.via_id == "vb5"][0]
        self.assertEqual((event.from_layer, event.to_layer), (1, 16))
        self.assertEqual(event.span_basis, "unused_inner_layers")
        self.assertEqual(event.layers_spanned, [15])


class TestConnectedLayers(unittest.TestCase):
    def test_endpoint_coincidence_only(self) -> None:
        """A track ending 40 mil from a via centre is NOT connected to it.

        Regression case from the Lin Hai main board (via e112, 4V5): the
        power_graph radius tolerance counts it; exact coincidence does not.
        """
        pcb = _four_layer_board()
        via = pcb.vias[0]
        self.assertEqual(connected_layers(pcb, via), [1, 16])
        # Move the L16 track end 40 mil away from the via centre: no longer
        # connected on L16, so the via stops being a layer-change via.
        pcb.tracks[1] = _track("t1b", "SIG", 16, 240.0, 100.0, 300.0, 100.0)
        self.assertEqual(connected_layers(pcb, via), [1])

    def test_track_passing_through_via_centre_counts(self) -> None:
        pcb = _four_layer_board()
        # Replace the L16 stub with one long track passing through the via.
        pcb.tracks[1] = _track("t1b", "SIG", 16, 150.0, 100.0, 300.0, 100.0)
        self.assertEqual(connected_layers(pcb, pcb.vias[0]), [1, 16])

    def test_wide_track_near_miss_not_connected(self) -> None:
        """A 2 mm wide track ending near a via is not connected to it."""
        pcb = PcbModel(
            pcb_path=Path("synth.epcb2"), title="Synth",
            tracks=[_track("w", "4V5", 15, 985.0, 845.0, 1255.0, 845.0, width=78.74)],
            vias=[ViaItem("v", "4V5", 1293.7, 832.68, 24.0, 12.0, via_type="NORMAL")],
            active_copper_layers=[1, 15, 16, 2],
        )
        self.assertEqual(connected_layers(pcb, pcb.vias[0]), [])


class TestLayerChangeEvents(unittest.TestCase):
    def test_synthetic_four_layer_event(self) -> None:
        topo = build_cross_layer_topology(_four_layer_board())
        self.assertEqual(topo.summary["n_layer_change_vias"], 1)
        self.assertEqual(topo.summary["n_layer_change_events"], 1)
        event = topo.events[0]
        self.assertEqual((event.net, event.via_id), ("SIG", "v1"))
        self.assertEqual((event.from_layer, event.to_layer), (1, 16))
        # The via passes through L15 without connecting there.
        self.assertEqual(event.layers_spanned, [15])
        self.assertEqual(event.span_basis, "assumed_through_hole")
        # Reference planes: L1 -> {L15}, L16 -> {L15, L2}: they differ.
        self.assertEqual(event.reference_plane_change, "yes")
        self.assertEqual(event.reference_before, [15])
        self.assertEqual(event.reference_after, [15, 2])

    def test_three_layer_via_emits_two_events(self) -> None:
        pcb = _four_layer_board()
        pcb.tracks.append(_track("t1c", "SIG", 15, 200.0, 100.0, 250.0, 150.0))
        topo = build_cross_layer_topology(pcb)
        sig_events = [e for e in topo.events if e.net == "SIG"]
        self.assertEqual([(e.from_layer, e.to_layer) for e in sig_events],
                         [(1, 15), (15, 16)])
        self.assertEqual(topo.summary["n_layer_change_vias"], 1)
        self.assertEqual(topo.summary["n_layer_change_events"], 2)

    def test_single_layer_via_emits_no_event(self) -> None:
        topo = build_cross_layer_topology(_four_layer_board())
        self.assertNotIn("PWR", [e.net for e in topo.events])
        pwr = [v for v in topo.via_spans if v.net == "PWR"][0]
        self.assertEqual(pwr.connected_layers, [1])
        self.assertEqual(pwr.span_basis, "assumed_through_hole")

    def test_reference_change_no_and_unknown(self) -> None:
        pcb = _four_layer_board()
        table = LayerRoleTable(
            board_title="Synth4", stackup_status="complete",
            declared_copper_layers=[1, 15, 16, 2],
            layers={
                1: LayerRoleEntry(1, "MIXED_SIGNAL_POUR", "derived"),
                15: LayerRoleEntry(15, "GROUND_PLANE", "derived"),
                16: LayerRoleEntry(16, "MIXED_GND_ROUTING", "derived"),
                2: LayerRoleEntry(2, "MIXED_SIGNAL_POUR", "derived"),
            },
            # Both L1 and L16 reference the same plane L15 -> no change.
            reference_map={1: [{"layer_id": 15}], 16: [{"layer_id": 15}]},
        )
        topo = build_cross_layer_topology(pcb, role_table=table)
        self.assertEqual(topo.events[0].reference_plane_change, "no")
        # No reference entries at all -> unknown, never guessed.
        empty_table = LayerRoleTable(
            board_title="Synth4", stackup_status="unknown",
            declared_copper_layers=None, layers={}, reference_map={},
        )
        topo2 = build_cross_layer_topology(pcb, role_table=empty_table)
        self.assertEqual(topo2.events[0].reference_plane_change, "unknown")
        self.assertEqual(topo2.events[0].from_role, "UNKNOWN")

    def test_topology_notes_record_assumptions(self) -> None:
        topo = build_cross_layer_topology(_four_layer_board())
        joined = " ".join(topo.notes)
        self.assertIn("assumed_through_hole", joined)
        self.assertIn("Blind/buried", joined)
        # Pour contact is geometric evidence only (limitations item 3).
        self.assertIn("geometric evidence only", joined)

    def test_benchmark_board_unknown_span_no_events(self) -> None:
        """Synthetic benchmark vias carry no viaType: type/span stay unknown."""
        bench = _build_four_layer_high_density_board()
        topo = build_cross_layer_topology(bench)
        self.assertEqual(topo.summary["n_vias_by_type"]["unknown"], len(bench.vias))
        self.assertEqual(topo.summary["n_vias_by_span_basis"]["unknown"], len(bench.vias))
        self.assertEqual(topo.summary["n_layer_change_events"], 0)


def _pour_board():
    """4-layer board with pours, for via-to-pour contact (item 3).

    GND pours on L1 (with a clearance hole around (300, 300)) and L15;
    a 5V pour on L16; no pours on L2. No tracks at all, so no via has a
    track connection — pour contact must never create one.
    """
    outer = [(0.0, 0.0), (400.0, 0.0), (400.0, 400.0), (0.0, 400.0)]
    hole = [(290.0, 290.0), (310.0, 290.0), (310.0, 310.0), (290.0, 310.0)]
    return PcbModel(
        pcb_path=Path("synth-pour.epcb2"),
        title="SynthPour",
        tracks=[],
        vias=[
            ViaItem("v_contact", "GND", 100.0, 100.0, 20.0, 10.0, via_type="NORMAL"),
            ViaItem("v_other_net", "SIG", 100.0, 100.0, 20.0, 10.0, via_type="NORMAL"),
            ViaItem("v_hole", "GND", 300.0, 300.0, 20.0, 10.0, via_type="NORMAL"),
        ],
        pours=[
            CopperPour("p1", "GND", 1, "POUR1", [],
                       filled_regions=[(outer, [hole])]),
            CopperPour("p15", "GND", 15, "POUR15", [],
                       filled_regions=[(outer, [])]),
            CopperPour("p16", "5V", 16, "POUR16", [],
                       filled_regions=[(outer, [])]),
        ],
        active_copper_layers=[1, 15, 16, 2],
    )


def _contacts_by_layer(span):
    return {c.layer_id: c for c in span.pour_contacts}


def _direction_board(*, two_pads: bool = False):
    """Single net SIG routed L1 -> L16 -> L1 through two vias.

    Pads: U1.1 at (100, 100) L1 (the source end); optionally U2.1 at
    (400, 100) L1 (the far end). With one pad the traversal direction is
    determinable: v1 1->16, v2 16->1 (Top -> Inner2 -> Top, like USB).
    With two pads there is no unique source and direction is unknown
    unless the caller designates one pad.
    """
    pads_u1 = [PadWorld("U1", "U1", "1", "1", "SIG", 1, 100.0, 100.0, 20.0, 20.0)]
    comps = {"U1": ComponentItem("U1", "U1", "fp1", 1, 100.0, 100.0, 0.0, pads=pads_u1)}
    if two_pads:
        pads_u2 = [PadWorld("U2", "U2", "1", "1", "SIG", 1, 400.0, 100.0, 20.0, 20.0)]
        comps["U2"] = ComponentItem("U2", "U2", "fp2", 1, 400.0, 100.0, 0.0, pads=pads_u2)
    return PcbModel(
        pcb_path=Path("synth-dir.epcb2"),
        title="SynthDir",
        components=comps,
        tracks=[
            _track("t1", "SIG", 1, 100.0, 100.0, 200.0, 100.0),
            _track("t2", "SIG", 16, 200.0, 100.0, 300.0, 100.0),
            _track("t3", "SIG", 1, 300.0, 100.0, 400.0, 100.0),
        ],
        vias=[
            ViaItem("v1", "SIG", 200.0, 100.0, 20.0, 10.0, via_type="NORMAL"),
            ViaItem("v2", "SIG", 300.0, 100.0, 20.0, 10.0, via_type="NORMAL"),
        ],
        active_copper_layers=[1, 15, 16, 2],
    )


def _direction_by_via(topo, net="SIG"):
    events = sorted(
        (e for e in topo.events if e.net == net), key=lambda e: e.x)
    return [(e.via_id, e.traversal_direction) for e in events]


def _three_copper_layer_board():
    """3-copper-layer board (item 5): two outer signal layers sharing one
    inner ground plane.

    Copper order [1, 15, 2]: L1 and L2 are both SIGNAL, L15 is a full
    GROUND_PLANE pour. The adjacent-copper reference set of L1 is {15}
    and of L2 is {15} — identical — so a layer change between them must
    report reference_plane_change == "no" through the *derived* role
    table (not a hand-built one). This is the only stackup shape where
    "no" is reachable via derived tables: on 4+ copper layers the
    adjacent-layer sets of two distinct layers are always different.
    """
    outer = [(0.0, 0.0), (400.0, 0.0), (400.0, 400.0), (0.0, 400.0)]
    return PcbModel(
        pcb_path=Path("synth3.epcb2"),
        title="Synth3",
        board_outline=[["R", 0.0, 0.0, 400.0, 400.0, 0, 0]],
        tracks=[
            _track("t1", "SIG", 1, 100.0, 100.0, 200.0, 100.0),
            _track("t2", "SIG", 2, 200.0, 100.0, 300.0, 100.0),
        ],
        vias=[
            ViaItem("v1", "SIG", 200.0, 100.0, 20.0, 10.0, via_type="NORMAL"),
        ],
        pours=[
            CopperPour("p15", "GND", 15, "POUR15", [],
                       filled_regions=[(outer, [])]),
        ],
        active_copper_layers=[1, 15, 2],
    )


class TestReferenceChangeNo(unittest.TestCase):
    def test_shared_ground_plane_reports_no(self) -> None:
        topo = build_cross_layer_topology(_three_copper_layer_board())
        self.assertEqual(topo.summary["n_layer_change_events"], 1)
        self.assertEqual(topo.summary["n_events_reference_change_no"], 1)
        self.assertEqual(topo.summary["n_events_reference_change_yes"], 0)
        event = topo.events[0]
        self.assertEqual((event.from_layer, event.to_layer), (1, 2))
        self.assertEqual(event.reference_plane_change, "no")
        self.assertEqual(event.reference_before, [15])
        self.assertEqual(event.reference_after, [15])
        # The via passes through the shared plane layer without connecting.
        self.assertEqual(event.layers_spanned, [15])
        self.assertEqual((event.from_role, event.to_role),
                         ("SIGNAL", "SIGNAL"))

    def test_no_comes_from_derived_role_table(self) -> None:
        """The 'no' above is not a hand-built table: the derived role
        table itself gives L1 and L2 the same reference set {15}, and
        L15 is genuinely a ground plane."""
        from layout_polish.checkers.layer_roles import identify_layer_roles
        pcb = _three_copper_layer_board()
        table = identify_layer_roles(pcb)
        self.assertEqual(table.role_of(15), "GROUND_PLANE")
        self.assertEqual(
            {k: [r["layer_id"] for r in v]
             for k, v in table.reference_map.items()},
            {1: [15], 2: [15]},
        )
        topo = build_cross_layer_topology(pcb, role_table=table)
        self.assertEqual(topo.events[0].reference_plane_change, "no")


class TestTraversalDirection(unittest.TestCase):
    def test_single_pad_source_determines_direction(self) -> None:
        topo = build_cross_layer_topology(_direction_board())
        self.assertEqual(_direction_by_via(topo),
                         [("v1", "1->16"), ("v2", "16->1")])
        self.assertEqual(topo.summary["n_events_direction_known"], 2)
        self.assertEqual(topo.summary["n_events_direction_unknown"], 0)
        v1 = [e for e in topo.events if e.via_id == "v1"][0]
        self.assertIn("single pad U1.1", v1.direction_basis)
        self.assertIn("100.00 mil", v1.direction_basis)

    def test_two_pads_no_unique_source_stays_unknown(self) -> None:
        topo = build_cross_layer_topology(_direction_board(two_pads=True))
        self.assertEqual(_direction_by_via(topo),
                         [("v1", "unknown"), ("v2", "unknown")])
        self.assertEqual(topo.summary["n_events_direction_known"], 0)
        v1 = [e for e in topo.events if e.via_id == "v1"][0]
        self.assertIn("2 pad locations", v1.direction_basis)

    def test_designated_source_pad_restores_direction(self) -> None:
        topo = build_cross_layer_topology(
            _direction_board(two_pads=True),
            source_pads={"SIG": (100.0, 100.0)},
        )
        self.assertEqual(_direction_by_via(topo),
                         [("v1", "1->16"), ("v2", "16->1")])
        v1 = [e for e in topo.events if e.via_id == "v1"][0]
        self.assertIn("designated source pad", v1.direction_basis)

    def test_designated_source_off_copper_stays_unknown(self) -> None:
        topo = build_cross_layer_topology(
            _direction_board(two_pads=True),
            source_pads={"SIG": (999.0, 999.0)},
        )
        self.assertEqual(_direction_by_via(topo),
                         [("v1", "unknown"), ("v2", "unknown")])
        v1 = [e for e in topo.events if e.via_id == "v1"][0]
        self.assertIn("touches no track endpoint", v1.direction_basis)

    def test_equidistant_sides_stay_unknown(self) -> None:
        """Both sides of via v are exactly 400 mil from the single source
        pad (400 mil detour on L1 vs 100 + via w + 300 mil on L16)."""
        pcb = PcbModel(
            pcb_path=Path("synth-eq.epcb2"), title="SynthEq",
            components={"U1": ComponentItem(
                "U1", "U1", "fp1", 1, 100.0, 100.0, 0.0,
                pads=[PadWorld("U1", "U1", "1", "1", "SIG", 1,
                               100.0, 100.0, 20.0, 20.0)])},
            tracks=[
                _track("a1", "SIG", 1, 100.0, 100.0, 100.0, 200.0),
                _track("a2", "SIG", 1, 100.0, 200.0, 300.0, 200.0),
                _track("a3", "SIG", 1, 300.0, 200.0, 300.0, 100.0),
                _track("b1", "SIG", 1, 100.0, 100.0, 200.0, 100.0),
                _track("b2", "SIG", 16, 200.0, 100.0, 200.0, 200.0),
                _track("b3", "SIG", 16, 200.0, 200.0, 300.0, 200.0),
                _track("b4", "SIG", 16, 300.0, 200.0, 300.0, 100.0),
            ],
            vias=[
                ViaItem("v", "SIG", 300.0, 100.0, 20.0, 10.0, via_type="NORMAL"),
                ViaItem("w", "SIG", 200.0, 100.0, 20.0, 10.0, via_type="NORMAL"),
            ],
            active_copper_layers=[1, 15, 16, 2],
        )
        topo = build_cross_layer_topology(pcb)
        by_via = dict(_direction_by_via(topo))
        self.assertEqual(by_via["v"], "unknown")
        v = [e for e in topo.events if e.via_id == "v"][0]
        self.assertIn("equidistant", v.direction_basis)
        # The other via is still determinable (1->16).
        self.assertEqual(by_via["w"], "1->16")

    def test_via_unreachable_from_source_stays_unknown(self) -> None:
        """Same net name, two disjoint copper fragments: the via's fragment
        has no path to the source pad at all."""
        pcb = _direction_board()
        # Move the whole routed chain away from the pad, but leave a stub
        # track touching the pad so the source IS on the copper graph while
        # the via fragment is disconnected from it.
        pcb.tracks = [
            _track(t.line_id, t.net_name, t.layer_id,
                   t.x1 + 1000.0, t.y1, t.x2 + 1000.0, t.y2)
            for t in pcb.tracks
        ]
        pcb.tracks.append(_track("stub", "SIG", 1, 100.0, 100.0, 150.0, 100.0))
        pcb.vias = [
            ViaItem(v.via_id, v.net_name, v.x + 1000.0, v.y,
                    v.diameter, v.hole_diameter, via_type=v.via_type)
            for v in pcb.vias
        ]
        topo = build_cross_layer_topology(pcb)
        self.assertEqual(_direction_by_via(topo),
                         [("v1", "unknown"), ("v2", "unknown")])
        v1 = [e for e in topo.events if e.via_id == "v1"][0]
        self.assertIn("neither side", v1.direction_basis)


class TestViaPourContact(unittest.TestCase):
    def test_via_centred_in_same_net_pour_is_contact(self) -> None:
        topo = build_cross_layer_topology(_pour_board())
        span = [v for v in topo.via_spans if v.via_id == "v_contact"][0]
        contacts = _contacts_by_layer(span)
        self.assertEqual(contacts[1].status, "contact")
        self.assertEqual(contacts[1].pour_net, "GND")
        self.assertEqual(contacts[15].status, "contact")
        self.assertEqual(contacts[15].pour_net, "GND")
        self.assertIn("same-net GND pour", contacts[1].evidence)

    def test_via_under_other_net_pour_is_no_contact(self) -> None:
        topo = build_cross_layer_topology(_pour_board())
        span = [v for v in topo.via_spans if v.via_id == "v_contact"][0]
        # L16 carries a 5V pour over this via: not the via's net.
        self.assertEqual(_contacts_by_layer(span)[16].status, "no-contact")
        self.assertEqual(_contacts_by_layer(span)[16].pour_net, "5V")
        # Same point, SIG via: under GND pours on L1/L15 -> no-contact.
        sig = [v for v in topo.via_spans if v.via_id == "v_other_net"][0]
        self.assertEqual(_contacts_by_layer(sig)[1].status, "no-contact")
        self.assertEqual(_contacts_by_layer(sig)[1].pour_net, "GND")

    def test_via_centre_in_clearance_hole_is_no_contact(self) -> None:
        topo = build_cross_layer_topology(_pour_board())
        span = [v for v in topo.via_spans if v.via_id == "v_hole"][0]
        # Centre (300, 300) sits in the pour's clearance hole, not in copper.
        self.assertEqual(_contacts_by_layer(span)[1].status, "no-contact")
        self.assertIsNone(_contacts_by_layer(span)[1].pour_net)

    def test_layer_with_no_pour_data_is_unknown(self) -> None:
        topo = build_cross_layer_topology(_pour_board())
        for span in topo.via_spans:
            contact = _contacts_by_layer(span)[2]
            self.assertEqual(contact.status, "unknown")
            self.assertIn("no usable pour data", contact.evidence)

    def test_pour_contact_never_creates_connection_or_event(self) -> None:
        """Geometric evidence only: a contacting via with no tracks stays
        unconnected and emits no layer-change event (prompt §四)."""
        topo = build_cross_layer_topology(_pour_board())
        for span in topo.via_spans:
            self.assertEqual(span.connected_layers, [])
        self.assertEqual(topo.summary["n_layer_change_events"], 0)
        # v_contact contacts GND on L1+L15; v_hole contacts GND on L15
        # (its L1 centre is in the clearance hole, but L15 has no hole).
        self.assertEqual(topo.summary["n_vias_with_pour_contact"], 2)
        self.assertEqual(topo.summary["n_vias_no_track_but_pour_contact"], 2)
        self.assertEqual(topo.summary["n_via_layer_pour_contacts"], 3)
        self.assertEqual(topo.summary["n_via_layer_pour_unknown"], 3)

    def test_unknown_span_via_has_no_pour_contacts(self) -> None:
        """A via whose span cannot be established has no spanned layers to
        judge, so pour_contacts stays empty rather than guessing a layer."""
        pcb = _pour_board()
        pcb.vias.append(ViaItem("v_unk", "GND", 100.0, 100.0, 20.0, 10.0))
        topo = build_cross_layer_topology(pcb)
        span = [v for v in topo.via_spans if v.via_id == "v_unk"][0]
        self.assertIsNone(span.span_layers)
        self.assertEqual(span.pour_contacts, [])


class TestCrossLayerSamples(unittest.TestCase):
    def test_two_layer_events_only_between_outer_layers(self) -> None:
        expected_counts = {
            "stm32f405_board": 56,
            "usb_hub_board": 62,
            "current_0_20ma_board": 53,
        }
        for name, n_events in expected_counts.items():
            pcb = load_pcb_file(ROOT / "samples" / name / "pcb" / "PCB1.epcb2")
            topo = build_cross_layer_topology(pcb)
            self.assertEqual(len(topo.events), n_events, name)
            self.assertEqual(
                topo.summary["n_layer_change_events"],
                topo.summary["n_layer_change_vias"], name,
            )
            for event in topo.events:
                self.assertEqual({event.from_layer, event.to_layer}, {1, 2}, name)
                self.assertEqual(event.span_basis, "assumed_through_hole", name)
                self.assertEqual(event.reference_plane_change, "yes", name)
                self.assertEqual(event.layers_spanned, [], name)
            # Every via is NORMAL/SUTURE with an assumed through-hole span.
            self.assertEqual(
                topo.summary["n_vias_by_span_basis"]["assumed_through_hole"],
                len(pcb.vias), name,
            )
            self.assertEqual(
                topo.summary["n_vias_by_span_basis"]["unknown"], 0, name,
            )


@unittest.skipUnless(_linhai_available(), "Lin Hai .epro2 evidence file not present")
class TestCrossLayerLinhai(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.project = _load_linhai_project(Path(cls._tmp.name))
        cls.by_title = {pcb.title: pcb for pcb in cls.project.pcbs}
        cls.topos = {
            title: build_cross_layer_topology(pcb)
            for title, pcb in cls.by_title.items()
        }

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_main_board_matches_manual_m6c_count(self) -> None:
        """TEST-4L-LINHAI-FC.md §8.4: 85 layer-change vias (manual count)."""
        topo = self.topos["主控板V2.1-4层"]
        self.assertEqual(topo.summary["n_layer_change_vias"], 85)
        # One via (USART2_RX e1480) connects 3 layers -> 2 events, so 86.
        self.assertEqual(topo.summary["n_layer_change_events"], 86)
        self.assertEqual(topo.summary["n_vias"], 152)
        self.assertEqual(topo.summary["n_vias_by_type"], {
            "through": 152, "suture": 0, "blind": 0, "buried": 0, "unknown": 0,
        })
        self.assertEqual(
            topo.summary["n_vias_by_span_basis"]["assumed_through_hole"], 152)

    def test_main_board_usb_two_layer_changes_each(self) -> None:
        """TEST-4L-LINHAI-FC.md §8.5: DP/DM two layer changes each, Top->Inner2->Top."""
        topo = self.topos["主控板V2.1-4层"]
        expected_coords = {
            "OTG_FS_DP": {(750.31, 1115.0), (867.92, 650.0)},
            "OTG_FS_DM": {(790.0, 1115.0), (897.92, 650.0)},
        }
        for net, coords in expected_coords.items():
            events = [e for e in topo.events if e.net == net]
            self.assertEqual(len(events), 2, net)
            # Both vias join Top (1) and Inner2 (16); the module reports the
            # transition in physical order (shallow -> deep). Traversal
            # direction is "unknown" without a designated source: DP/DM
            # each have two pads (CN3 and the MCU), so there is no unique
            # source (item 4; see test_usb_direction_* below).
            self.assertTrue(
                all((e.from_layer, e.to_layer) == (1, 16) for e in events), net)
            self.assertTrue(
                all(e.traversal_direction == "unknown" for e in events), net)
            self.assertEqual(
                {(round(e.x, 2), round(e.y, 2)) for e in events}, coords, net)
            self.assertTrue(
                all(e.reference_plane_change == "yes" for e in events), net)

    def test_main_board_event_layer_pairs(self) -> None:
        topo = self.topos["主控板V2.1-4层"]
        pairs: dict[tuple[int, int], int] = {}
        for event in topo.events:
            key = (event.from_layer, event.to_layer)
            pairs[key] = pairs.get(key, 0) + 1
        self.assertEqual(pairs, {(1, 16): 49, (1, 15): 29, (15, 16): 4,
                                 (15, 2): 1, (1, 2): 3})
        # Every event's reference plane changes (no two layers share a ref set).
        self.assertEqual(topo.summary["n_events_reference_change_yes"], 86)
        self.assertEqual(topo.summary["n_events_reference_change_no"], 0)
        self.assertEqual(topo.summary["n_events_reference_change_unknown"], 0)

    def test_power_board_mostly_unconnected_stitching(self) -> None:
        topo = self.topos["电源板V2.0"]
        self.assertEqual(topo.summary["n_vias"], 297)
        self.assertEqual(topo.summary["n_layer_change_vias"], 3)
        self.assertEqual(topo.summary["n_layer_change_events"], 3)
        # 285 vias have no coincident track endpoint: plane stitching vias
        # whose only connection is via-to-pour (item 3 models that contact
        # as geometric evidence; see test_pour_contact_power_board).
        self.assertEqual(topo.summary["n_vias_no_track_connection"], 285)

    def test_usb_direction_unknown_without_designation(self) -> None:
        """Item 4: no net on the main board has a unique pad among nets
        with events, so all 86 directions are honestly 'unknown'."""
        topo = self.topos["主控板V2.1-4层"]
        self.assertEqual(topo.summary["n_events_direction_known"], 0)
        self.assertEqual(topo.summary["n_events_direction_unknown"], 86)

    def test_usb_direction_with_cn3_designated(self) -> None:
        """Item 4: designating the CN3 pad as the source reproduces the
        §8.5 path Top -> Inner2 -> Top for DP and DM: the CN3-side via
        reads 1->16, the MCU-side via reads 16->1."""
        pcb = self.by_title["主控板V2.1-4层"]
        source_pads: dict[str, tuple[float, float]] = {}
        for net in ("OTG_FS_DP", "OTG_FS_DM"):
            cn3 = [(p.x, p.y) for comp in pcb.components.values()
                   for p in comp.pads
                   if p.net_name == net and p.designator == "CN3"]
            self.assertEqual(len(cn3), 1, net)
            source_pads[net] = cn3[0]
        topo = build_cross_layer_topology(pcb, source_pads=source_pads)
        self.assertEqual(topo.summary["n_events_direction_known"], 4)
        self.assertEqual(topo.summary["n_events_direction_unknown"], 82)
        expected = {
            "OTG_FS_DP": {(750.31, 1115.0): "1->16", (867.92, 650.0): "16->1"},
            "OTG_FS_DM": {(790.0, 1115.0): "1->16", (897.92, 650.0): "16->1"},
        }
        for net, by_coord in expected.items():
            for event in [e for e in topo.events if e.net == net]:
                key = (round(event.x, 2), round(event.y, 2))
                self.assertEqual(event.traversal_direction, by_coord[key], (net, key))
                self.assertIn("designated source pad", event.direction_basis)

    def test_pour_contact_main_board(self) -> None:
        """Item 3: per-layer geometric pour contact, main board.

        121 (via, layer) contacts; 39 vias touch a same-net pour on at
        least one layer, 37 of them with no track connection at all.
        Layer-change events are unchanged (86) — pour contact never
        creates an event.
        """
        topo = self.topos["主控板V2.1-4层"]
        self.assertEqual(topo.summary["n_via_layer_pour_contacts"], 121)
        self.assertEqual(topo.summary["n_via_layer_pour_no_contacts"], 487)
        self.assertEqual(topo.summary["n_via_layer_pour_unknown"], 0)
        self.assertEqual(topo.summary["n_vias_with_pour_contact"], 39)
        self.assertEqual(topo.summary["n_vias_no_track_but_pour_contact"], 37)
        self.assertEqual(topo.summary["n_layer_change_events"], 86)
        per_layer: dict[tuple[int, str], int] = {}
        for span in topo.via_spans:
            for c in span.pour_contacts:
                key = (c.layer_id, c.status)
                per_layer[key] = per_layer.get(key, 0) + 1
        self.assertEqual(
            {k: v for k, v in per_layer.items() if v and k[1] == "contact"},
            {(1, "contact"): 39, (15, "contact"): 34,
             (16, "contact"): 34, (2, "contact"): 14},
        )

    def test_pour_contact_power_board(self) -> None:
        """Item 3: power board stitching vias, geometric evidence.

        203 of the 285 no-track vias contact the GND pour on L1/L2 — the
        plane stitching the track-only view could not see. L15/L16 carry
        no pours on this board, so contact there is "unknown", never
        guessed. Events stay at 3.
        """
        topo = self.topos["电源板V2.0"]
        self.assertEqual(topo.summary["n_vias_with_pour_contact"], 206)
        self.assertEqual(topo.summary["n_vias_no_track_but_pour_contact"], 203)
        self.assertEqual(topo.summary["n_via_layer_pour_contacts"], 412)
        self.assertEqual(topo.summary["n_via_layer_pour_unknown"], 594)
        self.assertEqual(topo.summary["n_layer_change_events"], 3)
        per_layer: dict[tuple[int, str], int] = {}
        for span in topo.via_spans:
            for c in span.pour_contacts:
                key = (c.layer_id, c.status)
                per_layer[key] = per_layer.get(key, 0) + 1
        self.assertEqual(per_layer[(15, "unknown")], 297)
        self.assertEqual(per_layer[(16, "unknown")], 297)
        self.assertEqual(per_layer[(1, "contact")], 206)
        self.assertEqual(per_layer[(2, "contact")], 206)

    def test_usb_and_top_boards_have_no_events(self) -> None:
        for title in ("USB小板", "USB小板_1", "顶盖板V2.0"):
            topo = self.topos[title]
            self.assertEqual(topo.summary["n_vias"], 0, title)
            self.assertEqual(topo.summary["n_layer_change_events"], 0, title)


def _full_board_pour(pour_id, net, layer_id):
    """One pour covering the whole 400x400 mil synthetic board."""
    outer = [(0.0, 0.0), (400.0, 0.0), (400.0, 400.0), (0.0, 400.0)]
    return CopperPour(pour_id, net, layer_id, pour_id, [],
                      filled_regions=[(outer, [])])


def _synth_layers(copper_ids):
    """Minimal LAYER records for a synthetic board (type/name/use only)."""
    layers = {}
    for i, lid in enumerate(copper_ids):
        if lid == 1:
            layers[lid] = {"layerType": "TOP", "layerName": "Top Layer",
                           "use": True}
        elif lid == 2:
            layers[lid] = {"layerType": "BOTTOM", "layerName": "Bottom Layer",
                           "use": True}
        else:
            layers[lid] = {"layerType": "SIGNAL", "layerName": f"Inner{i}",
                           "use": True}
    return layers


def _six_layer_board():
    """Synthetic 6-layer board, JLC06161H-3313 (RESEARCH.md §4.2).

    SIG/GND/SIG/SIG/PWR/SIG on copper [1, 15, 16, 17, 18, 2]. Synthetic:
    the stackup, roles and layer-change events are verified against the
    JLCPCB template, but this is NOT real-board validation (item 7) — no
    real 6-layer board has been engine-tested yet.
    """
    return PcbModel(
        pcb_path=Path("synth6.epcb2"),
        title="Synth6",
        board_outline=[["R", 0.0, 0.0, 400.0, 400.0, 0, 0]],
        tracks=[
            _track("s1a", "SIG_A", 1, 50.0, 100.0, 200.0, 100.0),
            _track("s1b", "SIG_A", 16, 200.0, 100.0, 350.0, 100.0),
            _track("s2", "SIG_B", 17, 50.0, 200.0, 350.0, 200.0),
            _track("s3", "SIG_C", 2, 50.0, 300.0, 350.0, 300.0),
        ],
        vias=[
            ViaItem("v6a", "SIG_A", 200.0, 100.0, 20.0, 10.0, via_type="NORMAL"),
        ],
        pours=[
            _full_board_pour("p15", "GND", 15),
            _full_board_pour("p18", "+3V3", 18),
        ],
        layers=_synth_layers([1, 15, 16, 17, 18, 2]),
        active_copper_layers=[1, 15, 16, 17, 18, 2],
        stackup=_jlc_stackup([1, 15, 16, 17, 18, 2], "JLC06161H-3313"),
    )


def _eight_layer_board():
    """Synthetic 8-layer board, JLC08161H-3313 (RESEARCH.md §4.3).

    SIG/GND/SIG/PWR/GND/SIG/PWR/SIG on copper
    [1, 15, 16, 17, 18, 19, 20, 2]. Synthetic, not real-board validation.
    """
    return PcbModel(
        pcb_path=Path("synth8.epcb2"),
        title="Synth8",
        board_outline=[["R", 0.0, 0.0, 400.0, 400.0, 0, 0]],
        tracks=[
            _track("s1a", "SIG_D", 1, 50.0, 100.0, 200.0, 100.0),
            _track("s1b", "SIG_D", 16, 200.0, 100.0, 300.0, 100.0),
            _track("s1c", "SIG_D", 19, 300.0, 100.0, 350.0, 100.0),
            _track("s2", "SIG_E", 2, 50.0, 300.0, 350.0, 300.0),
        ],
        vias=[
            ViaItem("v8a", "SIG_D", 200.0, 100.0, 20.0, 10.0, via_type="NORMAL"),
            ViaItem("v8b", "SIG_D", 300.0, 100.0, 20.0, 10.0, via_type="NORMAL"),
        ],
        pours=[
            _full_board_pour("p15", "GND", 15),
            _full_board_pour("p17", "+3V3", 17),
            _full_board_pour("p18", "GND", 18),
            _full_board_pour("p20", "+5V", 20),
        ],
        layers=_synth_layers([1, 15, 16, 17, 18, 19, 20, 2]),
        active_copper_layers=[1, 15, 16, 17, 18, 19, 20, 2],
        stackup=_jlc_stackup([1, 15, 16, 17, 18, 19, 20, 2], "JLC08161H-3313"),
    )


def _ten_layer_board():
    """Synthetic 10-layer board: above the 8-layer cap (user scope
    2026-12-10). The stackup parser still reads it (it is neutral about
    layer count), but the topology must downgrade it to not-supported —
    never analysed as if it were a supported board. No template code is
    invented for it."""
    return PcbModel(
        pcb_path=Path("synth10.epcb2"),
        title="Synth10",
        board_outline=[["R", 0.0, 0.0, 400.0, 400.0, 0, 0]],
        tracks=[
            _track("s1a", "SIG_F", 1, 50.0, 100.0, 200.0, 100.0),
            _track("s1b", "SIG_F", 16, 200.0, 100.0, 350.0, 100.0),
        ],
        vias=[
            ViaItem("v10a", "SIG_F", 200.0, 100.0, 20.0, 10.0, via_type="NORMAL"),
        ],
        pours=[_full_board_pour("p15", "GND", 15)],
        layers=_synth_layers([1, 15, 16, 17, 18, 19, 20, 21, 22, 2]),
        active_copper_layers=[1, 15, 16, 17, 18, 19, 20, 21, 22, 2],
        stackup=_jlc_stackup([1, 15, 16, 17, 18, 19, 20, 21, 22, 2], None),
    )


class TestSixEightLayerBoards(unittest.TestCase):
    def test_six_layer_roles_match_template(self) -> None:
        """Item 7: the role module reads the 6-layer template order —
        SIG/GND/SIG/SIG/PWR/SIG — off the synthetic board."""
        table = identify_layer_roles(_six_layer_board())
        self.assertEqual(table.declared_layer_count, 6)
        self.assertEqual(
            {lid: table.role_of(lid) for lid in (1, 15, 16, 17, 18, 2)},
            {1: "SIGNAL", 15: "GROUND_PLANE", 16: "SIGNAL", 17: "SIGNAL",
             18: "POWER_PLANE", 2: "SIGNAL"},
        )

    def test_six_layer_topology_event_and_reference_change(self) -> None:
        topo = build_cross_layer_topology(_six_layer_board())
        self.assertEqual(topo.support_status, "supported")
        self.assertEqual(topo.ordered_copper_layers, [1, 15, 16, 17, 18, 2])
        self.assertEqual(topo.summary["n_layer_change_events"], 1)
        event = topo.events[0]
        self.assertEqual((event.net, event.via_id), ("SIG_A", "v6a"))
        self.assertEqual((event.from_layer, event.to_layer), (1, 16))
        # The via passes through the GND plane L15 without connecting.
        self.assertEqual(event.layers_spanned, [15])
        self.assertEqual((event.from_role, event.to_role),
                         ("SIGNAL", "SIGNAL"))
        # L1 references {L15}, L16 references {L15, L17}: they differ.
        self.assertEqual(event.reference_plane_change, "yes")
        self.assertEqual(event.reference_before, [15])
        self.assertEqual(event.reference_after, [15, 17])

    def test_eight_layer_roles_match_template(self) -> None:
        """Item 7: SIG/GND/SIG/PWR/GND/SIG/PWR/SIG on the 8-layer board —
        every signal layer sits against a reference plane, as the
        JLC08161H-3313 template promises."""
        table = identify_layer_roles(_eight_layer_board())
        self.assertEqual(table.declared_layer_count, 8)
        self.assertEqual(
            {lid: table.role_of(lid)
             for lid in (1, 15, 16, 17, 18, 19, 20, 2)},
            {1: "SIGNAL", 15: "GROUND_PLANE", 16: "SIGNAL",
             17: "POWER_PLANE", 18: "GROUND_PLANE", 19: "SIGNAL",
             20: "POWER_PLANE", 2: "SIGNAL"},
        )

    def test_eight_layer_topology_events(self) -> None:
        topo = build_cross_layer_topology(_eight_layer_board())
        self.assertEqual(topo.support_status, "supported")
        self.assertEqual(topo.ordered_copper_layers,
                         [1, 15, 16, 17, 18, 19, 20, 2])
        self.assertEqual(topo.summary["n_layer_change_events"], 2)
        self.assertEqual(topo.summary["n_events_reference_change_yes"], 2)
        by_via = {e.via_id: e for e in topo.events}
        self.assertEqual((by_via["v8a"].from_layer, by_via["v8a"].to_layer),
                         (1, 16))
        self.assertEqual(by_via["v8a"].layers_spanned, [15])
        self.assertEqual(by_via["v8a"].reference_before, [15])
        self.assertEqual(by_via["v8a"].reference_after, [15, 17])
        self.assertEqual((by_via["v8b"].from_layer, by_via["v8b"].to_layer),
                         (16, 19))
        # L16 references {L15, L17}, L19 references {L18, L20}.
        self.assertEqual(by_via["v8b"].layers_spanned, [17, 18])
        self.assertEqual(by_via["v8b"].reference_before, [15, 17])
        self.assertEqual(by_via["v8b"].reference_after, [18, 20])

    def test_six_eight_layer_boards_are_multilayer_not_two_layer(self) -> None:
        """Item 7: 6/8-layer boards are recognised as multilayer — their
        ordered copper lists have 6/8 entries and the topology is
        supported, not silently treated as a 2-layer board."""
        for builder, n in ((_six_layer_board, 6), (_eight_layer_board, 8)):
            topo = build_cross_layer_topology(builder())
            self.assertEqual(len(topo.ordered_copper_layers), n)
            self.assertEqual(topo.support_status, "supported")
            self.assertEqual(topo.summary["support_status"], "supported")
            self.assertEqual(topo.to_dict()["support_status"], "supported")


class TestSupportRange(unittest.TestCase):
    def test_supported_counts(self) -> None:
        for n in (2, 4, 6, 8):
            status, _reason = layer_count_support(n)
            self.assertEqual(status, "supported", n)

    def test_above_cap_is_not_supported(self) -> None:
        for n in (9, 10, 12, 16):
            status, reason = layer_count_support(n)
            self.assertEqual(status, "not-supported", n)
            self.assertIn("8-layer cap", reason, n)

    def test_nonstandard_counts_are_not_supported(self) -> None:
        for n in (1, 3, 5, 7):
            status, reason = layer_count_support(n)
            self.assertEqual(status, "not-supported", n)
            self.assertIn("outside the supported 2/4/6/8-layer set", reason, n)

    def test_no_copper_layers_cannot_be_judged(self) -> None:
        status, reason = layer_count_support(0)
        self.assertEqual(status, "not-supported")
        self.assertIn("cannot be judged", reason)

    def test_ten_layer_board_is_downgraded_not_analysed_as_supported(self) -> None:
        """Item 7: a 10-layer board is rejected/downgraded to
        'not supported / cannot judge'. The topology is still built —
        the flag (plus a note) is the downgrade — but nothing in the
        output may present it as a supported-board audit."""
        topo = build_cross_layer_topology(_ten_layer_board())
        self.assertEqual(len(topo.ordered_copper_layers), 10)
        self.assertEqual(topo.support_status, "not-supported")
        self.assertEqual(topo.summary["support_status"], "not-supported")
        self.assertEqual(topo.to_dict()["support_status"], "not-supported")
        self.assertIn("10 copper layers", topo.support_note)
        self.assertIn("8-layer cap", topo.support_note)
        self.assertIn("cannot be judged", topo.support_note)
        self.assertTrue(any("Support:" in n for n in topo.notes), topo.notes)
        # The raw event is still present as file evidence (track
        # coincidence is a fact), but the board is flagged throughout,
        # so no consumer can mistake it for a supported analysis.
        self.assertEqual(topo.summary["n_layer_change_events"], 1)

    def test_three_layer_board_is_not_supported(self) -> None:
        """The item-5 3-copper-layer probe board is a structural probe,
        not a supported board class: 3 layers is outside the 2/4/6/8
        template set, so it is flagged, not silently supported."""
        topo = build_cross_layer_topology(_three_copper_layer_board())
        self.assertEqual(topo.support_status, "not-supported")
        self.assertEqual(topo.summary["n_layer_change_events"], 1)

    def test_two_layer_samples_are_supported(self) -> None:
        for name in SAMPLES:
            pcb = load_pcb_file(ROOT / "samples" / name / "pcb" / "PCB1.epcb2")
            topo = build_cross_layer_topology(pcb)
            self.assertEqual(topo.support_status, "supported", name)
            self.assertEqual(len(topo.ordered_copper_layers), 2, name)


if __name__ == "__main__":
    unittest.main()
