"""Phase 3 M4 deepening: profiles, identification basis, topology,
orphans, conclusion preservation. Five-case coverage."""
from __future__ import annotations

import unittest

from layout_polish.checkers.diff_pair import audit_diff_pairs
from layout_polish.checkers.diff_profiles import (
    DiffProtocolProfile, find_orphan_diff_nets, identification_basis,
    net_topology_metrics, resolve_profile, topology_asymmetry,
)
from layout_polish.parser.eprj3_loader import PcbModel, TrackSegment, ViaItem
from layout_polish.services import evaluate_audit_exit_status

MM = 1.0 / 0.0254
_tid = [0]


def track(net, x1, y1, x2, y2, layer=1):
    _tid[0] += 1
    return TrackSegment(line_id=f"t{_tid[0]}", net_name=net, layer_id=layer,
                        x1=x1 * MM, y1=y1 * MM, x2=x2 * MM, y2=y2 * MM, width=8)


def board(tracks, nets, vias=()):
    return PcbModel(title="synthetic", pcb_path="", tracks=list(tracks),
                    vias=list(vias), nets=list(nets))


def pair_board(pos="USB_DP", neg="USB_DM", pos_mm=20.0, neg_mm=20.0, gap_mm=0.3):
    return board([track(pos, 0, 0, pos_mm, 0), track(neg, 0, gap_mm, neg_mm, gap_mm)],
                 [pos, neg])


class TestProfiles(unittest.TestCase):
    def test_normal_default_profile_experience_labelled(self):
        p = resolve_profile("LVDS")
        self.assertEqual(p.max_skew_mm, 1.0)
        self.assertEqual(p.parameter_source, "experience")
        self.assertIsNone(p.impedance_ohm)  # UNKNOWN, never assumed

    def test_user_profile_overrides_only_that_protocol(self):
        user = {"LVDS": DiffProtocolProfile("LVDS", 0.2, 1.0,
                                            parameter_source="user")}
        self.assertEqual(resolve_profile("LVDS", user).max_skew_mm, 0.2)
        self.assertEqual(resolve_profile("CAN", user).max_skew_mm, 10.0)

    def test_bad_input_invalid_profile_falls_back(self):
        user = {"LVDS": DiffProtocolProfile("LVDS", -1, 1.0)}
        self.assertEqual(resolve_profile("LVDS", user).max_skew_mm, 1.0)
        self.assertTrue(DiffProtocolProfile("", 1, 1).validate())

    def test_user_profile_applies_in_audit(self):
        pcb = pair_board(pos="LVDS_P", neg="LVDS_N", neg_mm=19.5)
        base = audit_diff_pairs(pcb, extra_pairs=[("LVDS", "LVDS_P", "LVDS_N")])
        self.assertEqual(base.pairs[0].status, "OK")  # 0.5 < 1.0
        strict = audit_diff_pairs(
            pcb, extra_pairs=[("LVDS", "LVDS_P", "LVDS_N")],
            user_profiles={"LVDS": DiffProtocolProfile("LVDS", 0.2, 1.2,
                                                       parameter_source="user")})
        self.assertEqual(strict.pairs[0].status, "WARN")


class TestIdentification(unittest.TestCase):
    def test_generic_name_only_medium_not_confirmed(self):
        basis, level = identification_basis("HIGH_SPEED", "rules")
        self.assertEqual((basis, level), ("name-only-generic", "medium"))
        pcb = pair_board(pos="SIG_P", neg="SIG_N")
        pair = audit_diff_pairs(pcb).pairs[0]
        self.assertEqual(pair.identification_basis, "name-only-generic")
        self.assertEqual(pair.semantic_confidence_level, "medium")

    def test_protocol_specific_name_high(self):
        pair = audit_diff_pairs(pair_board()).pairs[0]
        self.assertEqual(pair.identification_basis, "name-protocol-specific")
        self.assertEqual(pair.semantic_confidence_level, "high")

    def test_manual_overrides_naming_and_invalid_rejected(self):
        pcb = pair_board(pos="SIG_P", neg="SIG_N", neg_mm=19.0)
        pair = audit_diff_pairs(pcb, extra_pairs=[("CAN", "SIG_P", "SIG_N")]).pairs[0]
        self.assertEqual(pair.protocol, "CAN")  # user wins over HIGH_SPEED
        self.assertEqual(pair.status, "OK")  # CAN threshold 10mm
        res = audit_diff_pairs(pcb, extra_pairs=[("CAN", "SIG_P", "SIG_P")])
        self.assertEqual(len(res.pairs), 1)  # invalid pair not fabricated

    def test_orphan_strong_name_unknown_weak_name_ignored(self):
        orphans = find_orphan_diff_nets(["ETH_TX_P", "FOO_P", "GND"], set())
        self.assertEqual([o["net"] for o in orphans], ["ETH_TX_P"])
        self.assertEqual(orphans[0]["verdict"], "UNKNOWN")
        res = audit_diff_pairs(board([track("ETH_TX_P", 0, 0, 20, 0)], ["ETH_TX_P"]))
        self.assertEqual(len(res.orphan_diff_nets), 1)


class TestTopology(unittest.TestCase):
    def test_via_asymmetry_review(self):
        vias = [ViaItem(via_id=f"v{i}", net_name="USB_DP", x=i * MM, y=0,
                        diameter=20, hole_diameter=10) for i in range(5)]
        pcb = pair_board()
        pcb.vias = vias
        pair = audit_diff_pairs(pcb).pairs[0]
        self.assertEqual(pair.topology["via_count_diff"], 5)
        self.assertEqual(pair.topology["verdict"], "REVIEW")

    def test_symmetric_pass_and_serpentine_detected(self):
        tracks = [track("A_P", 0, 0, 5, 0), track("A_P", 5, 0, 5, 1),
                  track("A_P", 5, 1, 0, 1), track("A_P", 0, 1, 0, 2),
                  track("A_P", 0, 2, 5, 2)]
        pcb = board(tracks, ["A_P"])
        metrics = net_topology_metrics(pcb, "A_P")
        self.assertTrue(metrics["serpentine_detected"])
        asym = topology_asymmetry(metrics, metrics, resolve_profile("USB"))
        self.assertEqual(asym["verdict"], "PASS")

    def test_layer_distribution_recorded(self):
        pcb = board([track("A_P", 0, 0, 10, 0, layer=1),
                     track("A_P", 10, 0, 20, 0, layer=2)], ["A_P"])
        metrics = net_topology_metrics(pcb, "A_P")
        self.assertEqual(metrics["layers_used"], [1, 2])
        self.assertEqual(metrics["layer_lengths_mm"], {"1": 10.0, "2": 10.0})


class TestConclusionPreservation(unittest.TestCase):
    def test_ci_exit_counts_nested_coupling_and_unrouted(self):
        report = {"boards": [{"M4_diff_pair_audit": {"pairs": [
            {"status": "OK", "coupling": {"coupling_status": "WARN"}},
            {"status": "UNROUTED", "coupling": {"coupling_status": "OK"}},
        ]}}]}
        result = evaluate_audit_exit_status(report, fail_on="warn")
        self.assertEqual(result["by_module"]["M4"]["warn"], 1)
        self.assertEqual(result["by_module"]["M4"]["error"], 1)
        self.assertFalse(result["passed"])


if __name__ == "__main__":
    unittest.main()
