"""ErdemA33 end-to-end ground-truth checks (limitations item 8).

Board: ErdemA33/stm32f405-flight-controller, `entegre_fc/` (CERN-OHL-S
v2), fetched read-only from the public repo into /tmp (never copied into
the project tree or samples/). Ground truth is
`~/workspace/multilayer-cases/TEST-4L-STM32F405FC.md` -- stackup,
zones, USB measurements -- plus the hand-filled role expectation
(SIG / GROUND_PLANE / SPLIT_POWER / SIGNAL) from RESEARCH.md.

Skips cleanly when the board file is absent or its sha256 does not
match (same pattern as the Lin Hai tests in test_cross_layer.py).
Set ERDEM_KICAD_PCB to point at another copy of the same file.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.checkers.cross_layer import build_cross_layer_topology  # noqa: E402
from layout_polish.checkers.layer_roles import identify_layer_roles  # noqa: E402
from layout_polish.checkers.role_overrides import load_role_overrides  # noqa: E402
from layout_polish.parser.kicad_pcb import parse_kicad_pcb_file  # noqa: E402

ERDEM_KICAD_PCB = Path(
    os.environ.get(
        "ERDEM_KICAD_PCB",
        "/tmp/kicad-erdem/entegre_fc.kicad_pcb",
    )
)
ERDEM_SHA256 = "6f520bb7f1d0df0dabde2e0c2a8688968befd10b74cfb7c356c6a8e5d0e703e5"
MM_TO_MIL = 1.0 / 0.0254

# TEST-4L-STM32F405FC.md ground truth (mm, file coordinates).
EXPECTED_ZONES = [
    ("/VBAT", "F.Cu", 0),
    ("/VBAT_OUT", "F.Cu", 1),
    ("GND", "In1.Cu", 2),
    ("/VIN", "In2.Cu", 3),
    ("/+5V_SERVO", "In2.Cu", 4),
    ("/+5V_LOGIC", "In2.Cu", 5),
    ("+3V3", "In2.Cu", 6),
]
EXPECTED_ROLES = {1: "SIGNAL", 15: "GROUND_PLANE", 16: "SPLIT_POWER", 2: "SIGNAL"}
USB_VIAS_MM = {
    "/USB_DM": [(207.907873, 78.816386), (215.999997, 84.9)],
    "/USB_DP": [(207.878785, 78.016912), (216.8, 84.9)],
}


def _erdem_available() -> bool:
    if not ERDEM_KICAD_PCB.is_file():
        return False
    return hashlib.sha256(ERDEM_KICAD_PCB.read_bytes()).hexdigest() == ERDEM_SHA256


class TestErdemParseCounts(unittest.TestCase):
    @unittest.skipUnless(_erdem_available(), "ErdemA33 .kicad_pcb not present (see module docstring)")
    def test_parse_counts(self) -> None:
        pcb, report = parse_kicad_pcb_file(ERDEM_KICAD_PCB)
        self.assertEqual(report.kicad_version, 20260206)
        self.assertEqual(report.generator, "pcbnew")
        self.assertEqual(report.converted["segments"], 933)
        self.assertEqual(report.converted["vias"], 204)
        self.assertEqual(report.converted["zones"], 7)
        self.assertEqual(report.converted["footprints"], 129)
        self.assertEqual(report.converted["pads"], 457)
        self.assertEqual(len(pcb.nets), 103)
        self.assertFalse(report.net_list_present)
        # No copper-relevant construct was silently dropped: no top-level
        # head unparsed, no arc tracks in this file.
        self.assertEqual(report.unparsed_top_level, {})
        self.assertEqual(report.skipped.get("arc_track_not_converted"), None)
        # The 6 unconverted pads are paste/mask-only (no copper layer).
        self.assertEqual(report.skipped.get("pad_no_copper_layer"), 6)
        # 4 custom pads: centre/size converted, primitive shapes not.
        self.assertEqual(report.skipped.get("custom_pad_primitives_not_converted"), 4)

    @unittest.skipUnless(_erdem_available(), "ErdemA33 .kicad_pcb not present (see module docstring)")
    def test_stackup_f01(self) -> None:
        """F-01: file stackup facts -- 3 x 0.480066 mm dielectric, 1 oz copper."""
        pcb, report = parse_kicad_pcb_file(ERDEM_KICAD_PCB)
        self.assertEqual(pcb.stackup.completeness, "complete")
        self.assertEqual(report.thickness_mm, 1.600198)
        self.assertAlmostEqual(report.stackup_total_mm or 0.0, 1.600198, places=6)
        self.assertAlmostEqual((pcb.stackup.total_thickness_mil or 0.0) * 0.0254, 1.600198, places=6)
        self.assertEqual(pcb.stackup.copper_layers, [1, 15, 16, 2])
        dielectrics = [layer for layer in pcb.stackup.layers if layer.kind == "dielectric"]
        self.assertEqual(len(dielectrics), 3)
        for layer in dielectrics:
            self.assertAlmostEqual((layer.thickness_mil or 0.0) * 0.0254, 0.480066, places=6)
            self.assertEqual(layer.permittivity_raw, 4.5)
        coppers = [layer for layer in pcb.stackup.layers if layer.kind == "copper"]
        self.assertEqual(len(coppers), 4)
        for layer in coppers:
            self.assertAlmostEqual((layer.thickness_mil or 0.0) * 0.0254, 0.035, places=6)

    @unittest.skipUnless(_erdem_available(), "ErdemA33 .kicad_pcb not present (see module docstring)")
    def test_zones_f02(self) -> None:
        """F-02: 7 zones, nets/layers/priorities as TEST §3.3; none on B.Cu."""
        pcb, _ = parse_kicad_pcb_file(ERDEM_KICAD_PCB)
        layer_name = {1: "F.Cu", 15: "In1.Cu", 16: "In2.Cu", 2: "B.Cu"}
        got = sorted(
            (pour.net_name, layer_name[pour.layer_id]) for pour in pcb.pours
        )
        want = sorted((net, layer) for net, layer, _ in EXPECTED_ZONES)
        self.assertEqual(got, want)
        self.assertFalse(any(pour.layer_id == 2 for pour in pcb.pours))
        self.assertTrue(all(len(pour.filled_regions) == 1 for pour in pcb.pours))


class TestErdemRoles(unittest.TestCase):
    @unittest.skipUnless(_erdem_available(), "ErdemA33 .kicad_pcb not present (see module docstring)")
    def test_machine_roles_match_hand_filled_expectation(self) -> None:
        pcb, _ = parse_kicad_pcb_file(ERDEM_KICAD_PCB)
        roles = identify_layer_roles(pcb)
        self.assertEqual(
            {lid: entry.role for lid, entry in sorted(roles.layers.items())},
            EXPECTED_ROLES,
        )
        # Measured pour fractions behind the roles (TEST §3.3 cross-check).
        evidence = {lid: entry.evidence["pour_by_net"] for lid, entry in roles.layers.items()}
        self.assertAlmostEqual(evidence[15]["GND"]["area_frac_of_board"], 0.8822, places=3)
        self.assertAlmostEqual(evidence[16]["+3V3"]["area_frac_of_board"], 0.1355, places=3)
        self.assertAlmostEqual(evidence[16]["/VIN"]["area_frac_of_board"], 0.1328, places=3)
        self.assertAlmostEqual(evidence[1]["/VBAT"]["area_frac_of_board"], 0.0081, places=3)

    @unittest.skipUnless(_erdem_available(), "ErdemA33 .kicad_pcb not present (see module docstring)")
    def test_human_annotation_agrees_zero_disagreements(self) -> None:
        """Item 1 mechanism on a real KiCad board: the hand-filled roles
        as a human annotation file agree with the machine inference."""
        pcb, _ = parse_kicad_pcb_file(ERDEM_KICAD_PCB)
        annotation = {
            "version": 1,
            "overrides": {
                "1": {"role": "SIGNAL", "asserted_by": "TEST-4L-STM32F405FC hand-filled expectation"},
                "15": {"role": "GROUND_PLANE", "asserted_by": "TEST-4L-STM32F405FC hand-filled expectation"},
                "16": {"role": "SPLIT_POWER", "asserted_by": "TEST-4L-STM32F405FC hand-filled expectation"},
                "2": {"role": "SIGNAL", "asserted_by": "TEST-4L-STM32F405FC hand-filled expectation"},
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "erdem-roles.json"
            path.write_text(json.dumps(annotation))
            overrides = load_role_overrides(path, pcb.stackup)
            roles = identify_layer_roles(pcb, role_overrides=overrides)
        self.assertEqual(roles.role_disagreements, [])


class TestErdemTopology(unittest.TestCase):
    @unittest.skipUnless(_erdem_available(), "ErdemA33 .kicad_pcb not present (see module docstring)")
    def test_usb_layer_changes_f04(self) -> None:
        """F-04: each USB net changes F.Cu -> B.Cu twice, at the documented vias."""
        pcb, _ = parse_kicad_pcb_file(ERDEM_KICAD_PCB)
        roles = identify_layer_roles(pcb)
        topo = build_cross_layer_topology(pcb, role_table=roles)
        self.assertEqual(topo.support_status, "supported")
        self.assertEqual(topo.summary["n_vias"], 204)
        self.assertEqual(topo.summary["n_vias_by_type"], {
            "through": 204, "suture": 0, "blind": 0, "buried": 0, "unknown": 0,
        })
        self.assertEqual(topo.summary["n_vias_by_span_basis"], {
            "assumed_through_hole": 0, "unused_inner_layers": 0,
            "declared_layers": 204, "unknown": 0,
        })
        for net, vias_mm in USB_VIAS_MM.items():
            events = [e for e in topo.events if e.net == net]
            self.assertEqual(len(events), 2, net)
            for event, (x_mm, y_mm) in zip(sorted(events, key=lambda e: e.x), sorted(vias_mm)):
                self.assertEqual((event.from_layer, event.to_layer), (1, 2))
                self.assertAlmostEqual(event.x, x_mm * MM_TO_MIL, places=1)
                self.assertAlmostEqual(event.y, y_mm * MM_TO_MIL, places=1)
                self.assertEqual(event.span_basis, "declared_layers")
                self.assertEqual(event.reference_plane_change, "yes")

    @unittest.skipUnless(_erdem_available(), "ErdemA33 .kicad_pcb not present (see module docstring)")
    def test_usb_stitching_scan_f04_full_board(self) -> None:
        """Full-board GND-via scan around the USB layer changes.

        Corrects TEST §4 F-04, whose 'no GND via nearby' rested on two
        read windows: 2 of the 4 USB layer-change vias DO have a GND via
        within 3 mm (2.00 / 2.48 / 2.92 mm), and both contact the L2 GND
        plane. The other two have none within 3 mm.
        """
        pcb, _ = parse_kicad_pcb_file(ERDEM_KICAD_PCB)
        roles = identify_layer_roles(pcb)
        topo = build_cross_layer_topology(pcb, role_table=roles)
        gnd_vias = [v for v in pcb.vias if v.net_name == "GND"]
        spans = {s.via_id: s for s in topo.via_spans}
        expected = {
            (207.907873, 78.816386): [2.48],
            (215.999997, 84.9): [],
            (207.878785, 78.016912): [2.00, 2.92],
            (216.8, 84.9): [],
        }
        for (x_mm, y_mm), want_mm in expected.items():
            near = sorted(
                round(math.hypot(gv.x - x_mm * MM_TO_MIL, gv.y - y_mm * MM_TO_MIL) * 0.0254, 2)
                for gv in gnd_vias
                if math.hypot(gv.x - x_mm * MM_TO_MIL, gv.y - y_mm * MM_TO_MIL) * 0.0254 <= 3.0
            )
            self.assertEqual(near, want_mm, (x_mm, y_mm))
        # The nearby GND vias contact the L2 (In1) GND plane geometrically.
        near_ids = {"cf599f0b", "dd5230fa"}
        for span in topo.via_spans:
            if span.via_id[:8] in near_ids:
                contacts = {c.layer_id: c.status for c in span.pour_contacts}
                self.assertEqual(contacts.get(15), "contact")

    @unittest.skipUnless(_erdem_available(), "ErdemA33 .kicad_pcb not present (see module docstring)")
    def test_nrst_layer_change_f03(self) -> None:
        """/NRST changes F.Cu -> B.Cu at the documented via (183.7, 81.8) mm."""
        pcb, _ = parse_kicad_pcb_file(ERDEM_KICAD_PCB)
        topo = build_cross_layer_topology(pcb)
        events = [e for e in topo.events if e.net == "/NRST"]
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual((event.from_layer, event.to_layer), (1, 2))
        self.assertAlmostEqual(event.x, 183.7 * MM_TO_MIL, places=1)
        self.assertAlmostEqual(event.y, 81.8 * MM_TO_MIL, places=1)

    @unittest.skipUnless(_erdem_available(), "ErdemA33 .kicad_pcb not present (see module docstring)")
    def test_usb_widths_and_lengths_f05(self) -> None:
        """F-05 geometry: all USB segments 0.127 mm; DM ~28.0 mm, DP ~29.1 mm."""
        pcb, _ = parse_kicad_pcb_file(ERDEM_KICAD_PCB)
        lengths = {}
        for net in ("/USB_DM", "/USB_DP"):
            segs = [s for s in pcb.tracks if s.net_name == net]
            self.assertTrue(all(abs(s.width * 0.0254 - 0.127) < 1e-9 for s in segs), net)
            lengths[net] = sum(s.length for s in segs) * 0.0254
        self.assertAlmostEqual(lengths["/USB_DM"], 28.0, delta=0.5)
        self.assertAlmostEqual(lengths["/USB_DP"], 29.1, delta=0.5)
        self.assertAlmostEqual(lengths["/USB_DP"] - lengths["/USB_DM"], 1.1, delta=0.5)

    @unittest.skipUnless(_erdem_available(), "ErdemA33 .kicad_pcb not present (see module docstring)")
    def test_topology_counts(self) -> None:
        pcb, _ = parse_kicad_pcb_file(ERDEM_KICAD_PCB)
        topo = build_cross_layer_topology(pcb)
        self.assertEqual(topo.summary["n_layer_change_vias"], 68)
        self.assertEqual(topo.summary["n_layer_change_events"], 69)
        # 69 = 68 vias + 1 via (/MISO) joining tracks on three layers.
        self.assertEqual(topo.summary["n_vias_no_track_connection"], 3)
        self.assertEqual(topo.summary["n_vias_no_track_but_pour_contact"], 3)
        self.assertEqual(topo.summary["n_events_direction_known"], 0)
        self.assertEqual(topo.summary["n_events_direction_unknown"], 69)


class TestErdemPads(unittest.TestCase):
    @unittest.skipUnless(_erdem_available(), "ErdemA33 .kicad_pcb not present (see module docstring)")
    def test_pad_track_endpoint_coincidence(self) -> None:
        """Pad rotation convention: 360/440 netted pads coincide with a
        same-net track endpoint (1 mil). The 80 others are pour-connected
        (GND/power) or unconnected, not rotation errors."""
        pcb, _ = parse_kicad_pcb_file(ERDEM_KICAD_PCB)
        endpoints: dict[str, set[tuple[float, float]]] = {}
        for seg in pcb.tracks:
            endpoints.setdefault(seg.net_name, set()).add((round(seg.x1, 3), round(seg.y1, 3)))
            endpoints[seg.net_name].add((round(seg.x2, 3), round(seg.y2, 3)))
        match = 0
        total = 0
        for comp in pcb.components.values():
            for pad in comp.pads:
                if not pad.net_name:
                    continue
                total += 1
                if (round(pad.x, 3), round(pad.y, 3)) in endpoints.get(pad.net_name, ()):
                    match += 1
        self.assertEqual(total, 440)
        self.assertEqual(match, 360)

    @unittest.skipUnless(_erdem_available(), "ErdemA33 .kicad_pcb not present (see module docstring)")
    def test_u1_position(self) -> None:
        """U1 (STM32F405) footprint at the TEST-documented position."""
        pcb, _ = parse_kicad_pcb_file(ERDEM_KICAD_PCB)
        u1 = [c for c in pcb.components.values() if c.designator == "U1"]
        self.assertEqual(len(u1), 1)
        self.assertAlmostEqual(u1[0].x, 199.175 * MM_TO_MIL, places=1)
        self.assertAlmostEqual(u1[0].y, 80.25 * MM_TO_MIL, places=1)
        self.assertEqual(len(u1[0].pads), 64)


if __name__ == "__main__":
    unittest.main()
