"""Phase 2 tests: read-only layer-role identification (DESIGN §11.6/§11.7).

Ground truth:
- 2-layer samples: L1/L2 MIXED_SIGNAL_POUR (GND pour + dominant routing).
- Lin Hai main board: L1 MIXED_SIGNAL_POUR, L2 MIXED_POWER_GND,
  L15/L16 MIXED_GND_ROUTING, no dedicated power plane layer.
- Lin Hai power board: declared 4-layer, L15/L16 UNUSED_DECLARED.
- Synthetic 4-layer benchmark: SIG / GND_PLANE / POWER_PLANE / SIG
  (textbook stackup, synthetic -- not a real board).
- ErdemA33 is KiCad and has no parser here; its expected roles
  (SIG / GND_PLANE / SPLIT_POWER / SIGNAL_NO_POUR) are recorded in the
  Phase 2 report as a hand-filled expectation, not run by this file.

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

from layout_polish.checkers.layer_roles import identify_layer_roles  # noqa: E402
from layout_polish.checkers.split_plane_audit import _classify_signal  # noqa: E402
from layout_polish.parser.eprj3_loader import (  # noqa: E402
    PcbModel,
    TrackSegment,
    load_eprj3_project,
    load_pcb_file,
)
from layout_polish.parser.epro2_unpacker import unpack_epro2_to_eprj3  # noqa: E402
from tests.test_four_layer_benchmark import _build_four_layer_high_density_board  # noqa: E402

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


def _roles(table) -> dict[int, str]:
    return {lid: entry.role for lid, entry in table.layers.items()}


class TestLayerRolesSamples(unittest.TestCase):
    def test_two_layer_samples(self) -> None:
        for name in SAMPLES:
            pcb = load_pcb_file(ROOT / "samples" / name / "pcb" / "PCB1.epcb2")
            table = identify_layer_roles(pcb)
            self.assertEqual(table.stackup_status, "complete", name)
            self.assertEqual(table.declared_copper_layers, [1, 2], name)
            self.assertEqual(table.declared_layer_count, 2, name)
            self.assertEqual(_roles(table), {1: "MIXED_SIGNAL_POUR", 2: "MIXED_SIGNAL_POUR"}, name)
            for lid in (1, 2):
                entry = table.layers[lid]
                self.assertTrue(entry.evidence["routing_significant"], (name, lid))
                self.assertEqual(entry.confidence, "derived", (name, lid))
            # Reference map: each outer layer references the other one.
            self.assertEqual([n["layer_id"] for n in table.reference_map[1]], [2], name)
            self.assertEqual([n["layer_id"] for n in table.reference_map[2]], [1], name)
            self.assertAlmostEqual(
                table.reference_map[1][0]["dielectric_mil"] or 0.0, 59.449, delta=0.01, msg=name
            )


class TestLayerRolesBenchmark(unittest.TestCase):
    def test_textbook_four_layer_benchmark(self) -> None:
        pcb = _build_four_layer_high_density_board()
        table = identify_layer_roles(pcb)
        self.assertEqual(table.stackup_status, "unknown")
        self.assertIsNone(table.declared_copper_layers)
        self.assertIsNone(table.declared_layer_count)
        self.assertEqual(
            _roles(table),
            {1: "SIGNAL", 15: "GROUND_PLANE", 16: "POWER_PLANE", 2: "SIGNAL"},
        )
        self.assertEqual(table.layers[15].evidence["pour_by_net"]["GND"]["largest_component_frac"], 1.0)
        # No stackup -> dielectric thickness is unknown, never guessed.
        for refs in table.reference_map.values():
            for ref in refs:
                self.assertIsNone(ref["dielectric_mil"])
        self.assertTrue(any("stackup unknown" in note for note in table.notes))

    def test_dual_gnd_benchmark_inner2_is_mixed(self) -> None:
        pcb = _build_four_layer_high_density_board(dual_gnd_planes=True)
        table = identify_layer_roles(pcb)
        self.assertEqual(table.layers[16].role, "MIXED_POWER_GND")
        self.assertEqual(table.layers[15].role, "GROUND_PLANE")


class TestLayerRolesMissingStackup(unittest.TestCase):
    def test_hand_built_board_degrades_to_unknown(self) -> None:
        pcb = PcbModel(
            pcb_path=Path("hand.epcb2"),
            title="hand",
            tracks=[TrackSegment("t1", "SIG_A", 1, 0.0, 0.0, 500.0, 0.0, 8.0)],
            board_outline=[["R", 0.0, 1000.0, 1000.0, 1000.0, 0, 0]],
            active_copper_layers=[1, 2],
        )
        table = identify_layer_roles(pcb)
        self.assertEqual(table.stackup_status, "unknown")
        self.assertIsNone(table.declared_copper_layers)
        self.assertEqual(table.layers[1].role, "SIGNAL")
        self.assertTrue(any("stackup unknown" in note for note in table.notes))

    def test_voltage_rail_names_beyond_power_net_re(self) -> None:
        """Lin Hai rails D5V/4V5/F5V/3V3-BARO are power; PWM10/BOOT0/USB_DP are not."""
        nets = ["D5V", "4V5", "F5V", "3V3-BARO", "PWM10", "BOOT0", "USB_DP", "+5V", "VBAT"]
        pcb = PcbModel(
            pcb_path=Path("hand.epcb2"),
            title="hand",
            tracks=[
                TrackSegment(f"t{i}", net, 1, 0.0, i * 100.0, 100.0, i * 100.0, 8.0)
                for i, net in enumerate(nets)
            ],
            board_outline=[["R", 0.0, 1000.0, 1000.0, 1000.0, 0, 0]],
            active_copper_layers=[1, 2],
        )
        table = identify_layer_roles(pcb)
        for net in ("D5V", "4V5", "F5V", "3V3-BARO", "+5V", "VBAT"):
            self.assertEqual(table.net_roles[net].role, "POWER", net)
        for net in ("PWM10", "BOOT0", "USB_DP"):
            self.assertEqual(table.net_roles[net].role, "GENERAL", net)
        self.assertIn("voltage-rail", table.net_roles["D5V"].evidence)
        self.assertIn("POWER_NET_RE", table.net_roles["+5V"].evidence)

    def test_net_roles_cross_reference_classify_signal(self) -> None:
        """Per-net roles agree with `_classify_signal` for non-power/ground nets."""
        pcb = PcbModel(
            pcb_path=Path("hand.epcb2"),
            title="hand",
            tracks=[
                TrackSegment("t1", "USB_DP", 1, 0.0, 0.0, 100.0, 0.0, 8.0),
                TrackSegment("t2", "GND", 1, 0.0, 100.0, 100.0, 100.0, 8.0),
                TrackSegment("t3", "+3V3", 1, 0.0, 200.0, 100.0, 200.0, 8.0),
                TrackSegment("t4", "CLK_50M", 1, 0.0, 300.0, 100.0, 300.0, 8.0),
            ],
            board_outline=[["R", 0.0, 1000.0, 1000.0, 1000.0, 0, 0]],
            active_copper_layers=[1, 2],
        )
        table = identify_layer_roles(
            pcb, high_speed_nets={"USB_DP"}, clock_nets={"CLK_50M"}
        )
        self.assertEqual(table.net_roles["GND"].role, "GROUND")
        self.assertEqual(table.net_roles["+3V3"].role, "POWER")
        self.assertEqual(table.net_roles["USB_DP"].role, "HIGH_SPEED")
        self.assertEqual(table.net_roles["CLK_50M"].role, "CLOCK")
        for net in ("USB_DP", "CLK_50M"):
            self.assertEqual(
                table.net_roles[net].role,
                _classify_signal(
                    net, high_speed_nets={"USB_DP"}, analog_nets=set(),
                    switching_nets=set(), clock_nets={"CLK_50M"},
                ),
            )
        # Without the signal-class sets, a high-speed net degrades to GENERAL.
        table2 = identify_layer_roles(pcb)
        self.assertEqual(table2.net_roles["USB_DP"].role, "GENERAL")
        self.assertIn("not provided", table2.net_roles["USB_DP"].evidence)


@unittest.skipUnless(_linhai_available(), "Lin Hai .epro2 evidence file not present")
class TestLayerRolesLinhai(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        manifest = unpack_epro2_to_eprj3(LINHAI_EPRO2, Path(cls._tmp.name), sanitize=True)
        cls.project = load_eprj3_project(manifest)
        cls.by_title = {pcb.title: pcb for pcb in cls.project.pcbs}

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_main_board_roles(self) -> None:
        main = self.by_title["主控板V2.1-4层"]
        table = identify_layer_roles(main)
        self.assertEqual(table.stackup_status, "complete")
        self.assertEqual(table.declared_copper_layers, [1, 15, 16, 2])
        self.assertEqual(table.declared_layer_count, 4)
        self.assertEqual(
            _roles(table),
            {
                1: "MIXED_SIGNAL_POUR",
                2: "MIXED_POWER_GND",
                15: "MIXED_GND_ROUTING",
                16: "MIXED_GND_ROUTING",
            },
        )
        self.assertNotIn("POWER_PLANE", set(_roles(table).values()))
        self.assertNotIn("UNUSED_DECLARED", set(_roles(table).values()))
        # Inner layers are NOT unused: heavy routing on both.
        self.assertEqual(table.layers[15].evidence["track_segments"], 170)
        self.assertEqual(table.layers[16].evidence["track_segments"], 284)
        # Net roles: GND/D5V/4V5 cross-reference.
        self.assertEqual(table.net_roles["GND"].role, "GROUND")
        self.assertEqual(table.net_roles["D5V"].role, "POWER")
        self.assertEqual(table.net_roles["4V5"].role, "POWER")
        # Reference map follows zIndex adjacency with real dielectric gaps.
        refs_1 = table.reference_map[1]
        self.assertEqual([(r["layer_id"], r["direction"]) for r in refs_1], [(15, "below")])
        self.assertAlmostEqual(refs_1[0]["dielectric_mil"] or 0.0, 8.283, delta=0.01)
        refs_15 = table.reference_map[15]
        self.assertEqual(
            [(r["layer_id"], r["direction"]) for r in refs_15], [(1, "above"), (16, "below")]
        )
        self.assertAlmostEqual(refs_15[0]["dielectric_mil"] or 0.0, 8.283, delta=0.01)
        self.assertAlmostEqual(refs_15[1]["dielectric_mil"] or 0.0, 41.929, delta=0.01)
        self.assertEqual(refs_15[1]["role"], "MIXED_GND_ROUTING")

    def test_power_board_is_four_layer_with_unused_inners(self) -> None:
        """V1 misclassification case: inner layers carry no traces/pours, still 4-layer."""
        power = self.by_title["电源板V2.0"]
        table = identify_layer_roles(power)
        self.assertEqual(table.declared_copper_layers, [1, 15, 16, 2])
        self.assertEqual(table.declared_layer_count, 4)
        self.assertEqual(table.layers[15].role, "UNUSED_DECLARED")
        self.assertEqual(table.layers[16].role, "UNUSED_DECLARED")
        self.assertEqual(table.layers[15].evidence["track_segments"], 0)
        self.assertEqual(table.layers[15].evidence["pour_by_net"], {})
        # Outer layers still get roles from their own evidence.
        self.assertEqual(table.layers[2].role, "MIXED_SIGNAL_POUR")
        self.assertEqual(table.layers[1].role, "GROUND_PLANE_CUT")

    def test_top_cover_and_usb_boards(self) -> None:
        top = self.by_title["顶盖板V2.0"]
        table = identify_layer_roles(top)
        self.assertEqual(table.declared_copper_layers, [1, 2])
        self.assertEqual(_roles(table), {1: "GROUND_PLANE", 2: "MIXED_SIGNAL_POUR"})
        for title in ("USB小板", "USB小板_1"):
            usb = self.by_title[title]
            usb_table = identify_layer_roles(usb)
            self.assertEqual(usb_table.declared_copper_layers, [1, 2], title)
            self.assertEqual(
                _roles(usb_table), {1: "MIXED_SIGNAL_POUR", 2: "GROUND_PLANE"}, title
            )


if __name__ == "__main__":
    unittest.main()
