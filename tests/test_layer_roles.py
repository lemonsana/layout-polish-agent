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
from layout_polish.checkers.power_graph import MIL_TO_MM  # noqa: E402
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


class TestRoleTableUnchangedByWidthEvidence(unittest.TestCase):
    """§13 regression: width evidence must not change any role decision.

    Full role tables for the 10 runnable boards (3 samples + 5 Lin Hai +
    2 synthetic benchmarks), compared against the Phase 2 baseline
    (PHASE2-REPORT §3.1). That report tabulates 26 layer roles
    explicitly (the dual-gnd benchmark's L1/L2 SIGNAL roles are not
    tabulated there); this test asserts all 28 layer entries, which
    covers the 26.
    """

    def test_samples_and_benchmarks_unchanged(self) -> None:
        expected_samples = {1: "MIXED_SIGNAL_POUR", 2: "MIXED_SIGNAL_POUR"}
        for name in SAMPLES:
            pcb = load_pcb_file(ROOT / "samples" / name / "pcb" / "PCB1.epcb2")
            self.assertEqual(_roles(identify_layer_roles(pcb)), expected_samples, name)
        self.assertEqual(
            _roles(identify_layer_roles(_build_four_layer_high_density_board())),
            {1: "SIGNAL", 15: "GROUND_PLANE", 16: "POWER_PLANE", 2: "SIGNAL"},
        )
        self.assertEqual(
            _roles(identify_layer_roles(_build_four_layer_high_density_board(dual_gnd_planes=True))),
            {1: "SIGNAL", 15: "GROUND_PLANE", 16: "MIXED_POWER_GND", 2: "SIGNAL"},
        )

    def test_width_alone_cannot_flip_a_role(self) -> None:
        """Two boards identical except for track width must get identical roles.

        Unit-level proof that `_decide_role` never reads the §13 width
        evidence: 8 mil traces vs 80 mil traces, same geometry, same roles.
        """
        def build(width_mil: float) -> PcbModel:
            return PcbModel(
                pcb_path=Path("hand.epcb2"),
                title="hand",
                tracks=[
                    TrackSegment(f"t{i}", "SIG_A", 1, i * 100.0, 0.0, i * 100.0 + 90.0, 0.0, width_mil)
                    for i in range(12)
                ],
                board_outline=[["R", 0.0, 1000.0, 1000.0, 1000.0, 0, 0]],
                active_copper_layers=[1, 2],
            )
        thin = identify_layer_roles(build(8.0))
        wide = identify_layer_roles(build(80.0))
        self.assertEqual(_roles(thin), _roles(wide))
        self.assertEqual(thin.layers[1].role, "SIGNAL")
        # ...while the width evidence itself does record the difference.
        self.assertEqual(thin.layers[1].evidence["track_width_by_class"]["SIGNAL"]["max_mm"], 0.203)
        self.assertEqual(wide.layers[1].evidence["track_width_by_class"]["SIGNAL"]["max_mm"], 2.032)
        self.assertIsNone(thin.layers[1].evidence["max_power_trace_mm"])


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

    def test_linhai_role_tables_unchanged(self) -> None:
        """§13 regression: width evidence must not change any Lin Hai role."""
        expected = {
            "主控板V2.1-4层": {
                1: "MIXED_SIGNAL_POUR", 2: "MIXED_POWER_GND",
                15: "MIXED_GND_ROUTING", 16: "MIXED_GND_ROUTING",
            },
            "电源板V2.0": {
                1: "GROUND_PLANE_CUT", 2: "MIXED_SIGNAL_POUR",
                15: "UNUSED_DECLARED", 16: "UNUSED_DECLARED",
            },
            "顶盖板V2.0": {1: "GROUND_PLANE", 2: "MIXED_SIGNAL_POUR"},
            "USB小板": {1: "MIXED_SIGNAL_POUR", 2: "GROUND_PLANE"},
            "USB小板_1": {1: "MIXED_SIGNAL_POUR", 2: "GROUND_PLANE"},
        }
        for title, roles in expected.items():
            table = identify_layer_roles(self.by_title[title])
            self.assertEqual(_roles(table), roles, title)

    def test_main_board_l15_width_by_class(self) -> None:
        """§13.3.1: L15's 58 segments >=1 mm are all power nets; 112 signal
        segments are all 0.13 mm. Width separates net classes, not layers."""
        main = self.by_title["主控板V2.1-4层"]
        table = identify_layer_roles(main)
        l15 = table.layers[15].evidence
        width = l15["track_width_by_class"]
        self.assertEqual(width["POWER"]["n_segments"], 58)
        self.assertEqual(width["POWER"]["median_mm"], 2.0)
        self.assertEqual(width["POWER"]["max_mm"], 2.0)
        self.assertEqual(width["SIGNAL"]["n_segments"], 112)
        self.assertEqual(width["SIGNAL"]["median_mm"], 0.13)
        self.assertEqual(width["SIGNAL"]["max_mm"], 0.13)
        self.assertNotIn("GROUND", width)  # no GND tracks on L15
        self.assertEqual(l15["max_power_trace_mm"], 2.0)
        # Direct track scan: every >=1 mm segment on L15 is a power net,
        # and 4V5 reaches 2.0 mm (L-12: 4V5 runs 2 mm wide on a GND layer).
        wide = [
            s for s in main.tracks
            if s.layer_id == 15 and s.width * MIL_TO_MM >= 1.0
        ]
        self.assertEqual(len(wide), 58)
        self.assertEqual(
            {s.net_name for s in wide}, {"3V3_MCU", "4V5", "F5V"}
        )
        for seg in wide:
            self.assertEqual(table.net_roles[seg.net_name].role, "POWER", seg.net_name)
        four_v5 = [s for s in main.tracks if s.layer_id == 15 and s.net_name == "4V5"]
        self.assertEqual(max(round(s.width * MIL_TO_MM, 3) for s in four_v5), 2.0)
        self.assertEqual(
            sum(1 for s in four_v5 if round(s.width * MIL_TO_MM, 3) == 2.0), 35
        )

    def test_main_board_l2_length_share_beats_count_share(self) -> None:
        """§13.3.1: L2 12V is 56.6% of track length but only 42.9% by count."""
        main = self.by_title["主控板V2.1-4层"]
        table = identify_layer_roles(main)
        l2 = table.layers[2].evidence
        power = l2["track_width_by_class"]["POWER"]
        self.assertEqual(power["n_segments"], 9)
        self.assertEqual(power["median_mm"], 2.0)
        self.assertEqual(power["max_mm"], 2.0)
        self.assertAlmostEqual(power["length_share_of_layer"], 0.566, delta=0.005)
        self.assertAlmostEqual(power["n_segments"] / l2["track_segments"], 0.429, delta=0.005)
        self.assertGreater(
            power["length_share_of_layer"], power["n_segments"] / l2["track_segments"]
        )
        self.assertEqual(l2["max_power_trace_mm"], 2.0)
        # L16 is the same role as L15 but has no power traces at all (§13.6).
        l16 = table.layers[16].evidence
        self.assertEqual(l16["track_width_by_class"]["SIGNAL"]["max_mm"], 0.3)
        self.assertNotIn("POWER", l16["track_width_by_class"])
        self.assertIsNone(l16["max_power_trace_mm"])

    def test_power_board_width_is_empty_evidence(self) -> None:
        """§13.3.2: the power board routes everything at 0.254 mm -- width
        carries no power signal there; roles still come from pours."""
        power = self.by_title["电源板V2.0"]
        table = identify_layer_roles(power)
        for lid in (1, 2):
            width = table.layers[lid].evidence["track_width_by_class"]
            for cls_stats in width.values():
                self.assertEqual(cls_stats["max_mm"], 0.254, (lid, cls_stats))
        self.assertIsNone(table.layers[15].evidence["max_power_trace_mm"])
        self.assertEqual(table.layers[15].evidence["track_width_by_class"], {})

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
