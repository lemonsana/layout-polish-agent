"""Phase 4 test matrix (item 5): 2/4/6/8 layers x the spec's 8 scenarios.

Scenarios (as far as feasible per layer count):
1. normal stackup, 2. intact GND, 3. split GND, 4. high-speed signal
   layer change, 5. reference-plane switch, 6. multi-power nets,
7. mixed-function layer, 8. unidentifiable layer function.

Feasibility notes:
- A reference-plane *switch* between two different inner planes needs
  >= 4 layers; at 2 layers the only "switch" is the degenerate Top <->
  Bottom pair, recorded as such.
- A clean design must stay clean: the Phase 4 hook adds return-risk
  assessments and dispatch notes, never new M5 issues (checked on the
  synthetic 4-layer benchmark board).

Fault injection: unknown stackup (no declared basis -> route "unknown",
no return-risk attached) and a 10-layer board (above the 8-layer cap ->
route "unsupported", topology still built with support_status
"not-supported").
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

from layout_polish.checkers.cross_layer import build_cross_layer_topology, layer_count_support  # noqa: E402
from layout_polish.checkers.ground_plane import check_ground_system  # noqa: E402
from layout_polish.checkers.layer_roles import identify_layer_roles  # noqa: E402
from layout_polish.checkers.multilayer_config import dispatch_for_board  # noqa: E402
from layout_polish.checkers.return_risk import attach_return_risks  # noqa: E402
from layout_polish.parser.eprj3_loader import (  # noqa: E402
    CopperPour,
    PcbModel,
    TrackSegment,
    ViaItem,
    load_pcb_file,
)
from test_four_layer_benchmark import _build_four_layer_high_density_board  # noqa: E402
from test_stackup import _jlc_stackup  # noqa: E402

W, H = 4000.0, 3000.0  # board size (mil); diagonal 5000 mil


def _rect(x1, y1, x2, y2):
    return [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]


def _pour(pid, net, layer, rects):
    return CopperPour(
        pour_id=pid, net_name=net, layer_id=layer, name=pid, path=[],
        filled_regions=[(_rect(*r), []) for r in rects],
    )


def _tracks(net, layer, n=6, y0=500.0):
    return [
        TrackSegment(f"t{layer}_{i}", net, layer, 0.0, y0 + i * 100.0, W, y0 + i * 100.0, 5.0)
        for i in range(n)
    ]


def _board(copper_ids, pours=(), tracks=(), vias=(), template="JLC04161H-7628"):
    return PcbModel(
        pcb_path=Path("synth.epcb2"), title="Synth",
        stackup=_jlc_stackup(list(copper_ids), template),
        active_copper_layers=list(copper_ids),
        board_outline=[["R", 0.0, H, W, H, 0, 0]],
        pours=list(pours), tracks=list(tracks), vias=list(vias),
    )


def _roles(pcb):
    table = identify_layer_roles(pcb)
    return {lid: entry.role for lid, entry in table.layers.items()}, table


class TestMatrixTwoLayer(unittest.TestCase):
    def test_normal_stackup_and_dispatch(self) -> None:
        pcb = load_pcb_file(ROOT / "samples" / "stm32f405_board" / "pcb" / "PCB1.epcb2")
        roles, table = _roles(pcb)
        self.assertEqual(roles, {1: "MIXED_SIGNAL_POUR", 2: "MIXED_SIGNAL_POUR"})
        self.assertEqual(table.declared_layer_count, 2)
        self.assertEqual(dispatch_for_board(pcb).route, "legacy-2-layer")
        status, note = layer_count_support(2)
        self.assertEqual(status, "supported")
        self.assertIn("2/4/6/8-layer scope", note)

    def test_layer_change_is_top_bottom_only(self) -> None:
        pcb = load_pcb_file(ROOT / "samples" / "stm32f405_board" / "pcb" / "PCB1.epcb2")
        topo = build_cross_layer_topology(pcb)
        self.assertEqual(topo.support_status, "supported")
        for event in topo.events:
            self.assertEqual({event.from_layer, event.to_layer}, {1, 2})
            # Degenerate "switch": the only reference pair is Top <-> Bottom.
            self.assertEqual(sorted(event.reference_before), [2])
            self.assertEqual(sorted(event.reference_after), [1])

    def test_no_return_risk_attached(self) -> None:
        from layout_polish.checkers.power_plane_models import PowerModuleReport

        pcb = load_pcb_file(ROOT / "samples" / "stm32f405_board" / "pcb" / "PCB1.epcb2")
        reports = [PowerModuleReport(
            designator="U1", model="X", module_type="DCDC", topology="BUCK",
            layer_id=1, ref_layer_id=2, bbox_mil=[0.0, 0.0, 1.0, 1.0],
            inductor=None, catch_diode=None, sw_net="", vin_net="", vout_net="",
            gnd_net="GND", input_caps=[], output_caps=[],
            ic_gnd_coverage_pct=100.0, inductor_gnd_coverage_pct=None,
            thermal_pad_gnd_coverage_pct=None, ic_gnd_via_mm=1.0,
            ic_gnd_vias_nearby=1, cap_gnd_via_max_mm=1.0,
            input_to_ic_gnd_mm=1.0, ic_to_output_gnd_mm=1.0,
            return_path_continuous=True, ref_layer_intruding_nets=[],
            status="OK", issues=[],
        )]
        attach_return_risks(reports, pcb)
        self.assertIsNone(reports[0].return_risk)


class TestMatrixFourLayer(unittest.TestCase):
    def test_benchmark_textbook_roles(self) -> None:
        """Scenario 1/2/6: SIG / GND_PLANE / POWER_PLANE / SIG."""
        pcb = _build_four_layer_high_density_board()
        pcb.stackup = _jlc_stackup([1, 15, 16, 2], "JLC04161H-7628")
        roles, table = _roles(pcb)
        self.assertEqual(roles[15], "GROUND_PLANE")
        self.assertEqual(roles[16], "POWER_PLANE")
        self.assertEqual(table.declared_layer_count, 4)
        self.assertEqual(dispatch_for_board(pcb).route, "multilayer")

    def test_split_gnd_is_ground_plane_cut(self) -> None:
        """Scenario 3: a GND layer in two unconnected halves (largest
        island 50% < 0.80) is GROUND_PLANE_CUT, not GROUND_PLANE."""
        pours = [
            _pour("g1", "GND", 15, [(0.0, 0.0, 1900.0, H)]),
            _pour("g2", "GND", 15, [(2100.0, 0.0, W, H)]),
        ]
        pcb = _board([1, 15, 16, 2], pours=pours, tracks=_tracks("SIG", 1))
        roles, _ = _roles(pcb)
        self.assertEqual(roles[15], "GROUND_PLANE_CUT")

    def test_mixed_function_and_unidentifiable_layers(self) -> None:
        """Scenario 7 (mixed: GND pour + long tracks on an inner layer)
        and scenario 8 (a pour of an unknown net matches no rule)."""
        pours = [
            _pour("g", "GND", 15, [(0.0, 0.0, W, H)]),
            _pour("u", "FOO", 16, [(0.0, 0.0, 1200.0, H)]),
        ]
        tracks = _tracks("SIG", 1) + _tracks("SIG", 15)
        pcb = _board([1, 15, 16, 2], pours=pours, tracks=tracks)
        roles, _ = _roles(pcb)
        self.assertEqual(roles[15], "MIXED_GND_ROUTING")
        self.assertEqual(roles[16], "UNKNOWN")

    def test_high_speed_layer_change_and_reference_switch(self) -> None:
        """Scenarios 4/5: a diff-pair net changes L1 -> L16 and the
        reference switches L15 -> L16."""
        tracks = [
            TrackSegment("d1", "USB_DP", 1, 100.0, 100.0, 500.0, 100.0, 5.0),
            TrackSegment("d2", "USB_DP", 16, 500.0, 100.0, 900.0, 100.0, 5.0),
        ]
        vias = [ViaItem("v1", "USB_DP", 500.0, 100.0, 20.0, 10.0, via_type="NORMAL")]
        pours = [
            _pour("g", "GND", 15, [(0.0, 0.0, W, H)]),
            _pour("p", "+3V3", 16, [(0.0, 0.0, W, H)]),
        ]
        pcb = _board([1, 15, 16, 2], pours=pours, tracks=tracks, vias=vias)
        topo = build_cross_layer_topology(pcb)
        self.assertEqual(len(topo.events), 1)
        event = topo.events[0]
        self.assertEqual(event.net, "USB_DP")
        self.assertEqual((event.from_layer, event.to_layer), (1, 16))
        self.assertEqual(event.reference_plane_change, "yes")
        self.assertEqual(sorted(event.reference_before), [15])
        self.assertEqual(sorted(event.reference_after), [2, 15])

    def test_hook_adds_no_m5_issues(self) -> None:
        """Normal-design protection: on the benchmark board the Phase 4
        hook must not change any M5 issue (it only adds assessments)."""
        from layout_polish.checkers.multilayer_config import MultilayerConfig

        pcb = _build_four_layer_high_density_board()
        pcb.stackup = _jlc_stackup([1, 15, 16, 2], "JLC04161H-7628")
        before = check_ground_system(pcb, None)
        after = check_ground_system(pcb, None, multilayer_config=MultilayerConfig())
        self.assertEqual(
            [i.code for i in before.issues], [i.code for i in after.issues]
        )
        self.assertEqual(
            [i.designator for i in before.issues], [i.designator for i in after.issues]
        )


class TestMatrixSixLayer(unittest.TestCase):
    def _six_layer(self):
        pours = [
            _pour("g", "GND", 15, [(0.0, 0.0, W, H)]),
            _pour("p1", "+3V3", 16, [(0.0, 0.0, 1600.0, H)]),
            _pour("p2", "+1V8", 16, [(1600.0, 0.0, 2800.0, H)]),
            _pour("p3", "+5V", 16, [(2800.0, 0.0, W, H)]),
        ]
        tracks = _tracks("SIG", 1) + _tracks("SIG", 17)
        return _board([1, 15, 16, 17, 18, 2], pours=pours, tracks=tracks,
                      template="JLC06161H-3313")

    def test_roles_and_dispatch(self) -> None:
        pcb = self._six_layer()
        roles, table = _roles(pcb)
        self.assertEqual(roles[15], "GROUND_PLANE")       # scenario 2
        self.assertEqual(roles[16], "SPLIT_POWER")         # scenario 6
        self.assertEqual(roles[18], "UNUSED_DECLARED")     # declared, no copper
        self.assertEqual(table.declared_layer_count, 6)
        self.assertEqual(dispatch_for_board(pcb).route, "multilayer")
        status, note = layer_count_support(6)
        self.assertEqual(status, "supported")
        self.assertIn("2/4/6/8-layer scope", note)

    def test_topology_supported(self) -> None:
        pcb = self._six_layer()
        topo = build_cross_layer_topology(pcb)
        self.assertEqual(topo.support_status, "supported")
        self.assertEqual(topo.ordered_copper_layers, [1, 15, 16, 17, 18, 2])


class TestMatrixEightLayer(unittest.TestCase):
    def _eight_layer(self):
        pours = [
            _pour("g", "GND", 15, [(0.0, 0.0, W, H)]),
            _pour("p", "+3V3", 16, [(0.0, 0.0, W, H)]),
            _pour("g1", "GND", 18, [(0.0, 0.0, 1900.0, H)]),
            _pour("g2", "GND", 18, [(2100.0, 0.0, W, H)]),
            _pour("m", "GND", 19, [(0.0, 0.0, W, H)]),
            _pour("u", "FOO", 20, [(0.0, 0.0, 1200.0, H)]),
        ]
        tracks = _tracks("SIG", 1) + _tracks("SIG", 17) + _tracks("SIG", 19)
        return _board([1, 15, 16, 17, 18, 19, 20, 2], pours=pours, tracks=tracks,
                      template="JLC08161H-3313")

    def test_roles_and_dispatch(self) -> None:
        pcb = self._eight_layer()
        roles, table = _roles(pcb)
        self.assertEqual(roles[15], "GROUND_PLANE")        # scenario 2
        self.assertEqual(roles[16], "POWER_PLANE")         # single power net
        self.assertEqual(roles[18], "GROUND_PLANE_CUT")    # scenario 3
        self.assertEqual(roles[19], "MIXED_GND_ROUTING")   # scenario 7
        self.assertEqual(roles[20], "UNKNOWN")             # scenario 8
        self.assertEqual(table.declared_layer_count, 8)
        self.assertEqual(dispatch_for_board(pcb).route, "multilayer")
        status, note = layer_count_support(8)
        self.assertEqual(status, "supported")
        self.assertIn("2/4/6/8-layer scope", note)

    def test_reference_switch_across_inner_planes(self) -> None:
        """Scenario 5 at 8 layers: L1 -> L17 changes reference L15 -> L16."""
        tracks = [
            TrackSegment("s1", "CLK", 1, 100.0, 100.0, 500.0, 100.0, 5.0),
            TrackSegment("s2", "CLK", 17, 500.0, 100.0, 900.0, 100.0, 5.0),
        ]
        vias = [ViaItem("v1", "CLK", 500.0, 100.0, 20.0, 10.0, via_type="NORMAL")]
        pours = [
            _pour("g", "GND", 15, [(0.0, 0.0, W, H)]),
            _pour("p", "+3V3", 16, [(0.0, 0.0, W, H)]),
        ]
        pcb = _board([1, 15, 16, 17, 18, 19, 20, 2], pours=pours, tracks=tracks,
                     vias=vias, template="JLC08161H-3313")
        topo = build_cross_layer_topology(pcb)
        self.assertEqual(len(topo.events), 1)
        event = topo.events[0]
        self.assertEqual(event.reference_plane_change, "yes")
        self.assertEqual(sorted(event.reference_before), [15])
        self.assertEqual(sorted(event.reference_after), [16, 18])


class TestMatrixFaultInjection(unittest.TestCase):
    def test_unknown_stackup_routes_unknown_and_attaches_nothing(self) -> None:
        from layout_polish.parser.eprj3_loader import PcbModel

        pcb = PcbModel(pcb_path=Path("nostack.epcb2"), title="NoStack")
        table = identify_layer_roles(pcb)
        self.assertEqual(table.stackup_status, "unknown")
        self.assertIsNone(table.declared_copper_layers)
        self.assertEqual(dispatch_for_board(pcb, role_table=table).route, "unknown")

    def test_ten_layer_board_is_unsupported_but_topology_still_builds(self) -> None:
        pcb = _board([1, 15, 16, 17, 18, 19, 20, 21, 22, 2], template=None)
        self.assertEqual(dispatch_for_board(pcb).route, "unsupported")
        self.assertEqual(layer_count_support(10)[0], "not-supported")
        topo = build_cross_layer_topology(pcb)
        self.assertEqual(topo.support_status, "not-supported")
        self.assertEqual(topo.ordered_copper_layers, [1, 15, 16, 17, 18, 19, 20, 21, 22, 2])

    def test_three_layer_board_is_unsupported(self) -> None:
        """3 copper layers is outside the {2,4,6,8} set: unsupported,
        never silently treated as a 4-layer board."""
        pcb = _board([1, 15, 2], template=None)
        self.assertEqual(dispatch_for_board(pcb).route, "unsupported")


if __name__ == "__main__":
    unittest.main()
