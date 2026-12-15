"""Phase 2 M3 deepening: routed distance, combinations, user constraints,
pour-direct GND exemption. Five-case coverage per new rule."""
from __future__ import annotations

import unittest

from layout_polish.checkers.decoupling import audit_decoupling
from layout_polish.checkers.decoupling_constraints import (
    DecouplingConstraint,
    combination_summary,
    evaluate_user_constraints,
)
from layout_polish.parser.eprj3_loader import (
    ComponentItem, CopperPour, PadWorld, PcbModel, TrackSegment, ViaItem,
)

MM = 1.0 / 0.0254


def pad(cid, des, num, net, x, y, layer=1, th=False):
    return PadWorld(component_id=cid, designator=des, pad_id=f"{cid}_p{num}",
                    pad_num=num, net_name=net, layer_id=layer,
                    x=x * MM, y=y * MM, width=24, height=24, is_through_hole=th)


def ic(des="U1", net="3V3", x=0.0, y=0.0):
    cid = f"c_{des}"
    pads = [pad(cid, des, "1", net, x, y), pad(cid, des, "2", "GND", x, y - 4),
            pad(cid, des, "3", "SIG1", x + 2, y - 4), pad(cid, des, "4", "SIG2", x + 4, y - 4)]
    return ComponentItem(comp_id=cid, designator=des, footprint_uuid="fp",
                         layer_id=1, x=x * MM, y=y * MM, angle=0, pads=pads)


def cap(des, x, y, value=None, net="3V3", gnd="GND"):
    cid = f"c_{des}"
    comp = ComponentItem(comp_id=cid, designator=des, footprint_uuid="fp", layer_id=1,
                         x=x * MM, y=y * MM, angle=0,
                         pads=[pad(cid, des, "1", net, x, y), pad(cid, des, "2", gnd, x, y - 2)])
    if value:
        comp.attrs = {"Value": value}
    return comp


_tid = [0]


def track(net, x1, y1, x2, y2, layer=1):
    _tid[0] += 1
    return TrackSegment(line_id=f"t{_tid[0]}", net_name=net, layer_id=layer,
                        x1=x1 * MM, y1=y1 * MM, x2=x2 * MM, y2=y2 * MM, width=20)


def board(comps, tracks=(), vias=(), pours=()):
    return PcbModel(title="synthetic", pcb_path="", components={c.comp_id: c for c in comps},
                    tracks=list(tracks), vias=list(vias), pours=list(pours))


def gnd_via(x, y, net="GND"):
    return ViaItem(via_id=f"v{x}_{y}", net_name=net, x=x * MM, y=y * MM, diameter=20, hole_diameter=10)


class TestRoutedDetour(unittest.TestCase):
    def test_normal_direct_route_no_detour(self):
        # source J1 -> cap C1 (2mm from IC) -> IC, straight copper
        j1 = ComponentItem(comp_id="c_J1", designator="J1", footprint_uuid="fp", layer_id=1,
                           x=-10 * MM, y=0, angle=0,
                           pads=[pad("c_J1", "J1", "1", "3V3", -10, 0)])
        pcb = board([ic(), cap("C1", -2, 0, "100nF"), j1],
                    tracks=[track("3V3", -10, 0, -2, 0), track("3V3", -2, 0, 0, 0)],
                    vias=[gnd_via(-2, -3)])
        s = audit_decoupling(pcb)
        self.assertNotIn("ROUTED_PATH_DETOUR", s.counts_by_type)
        self.assertNotIn("TOO_FAR", s.counts_by_type)

    def test_violation_geometric_near_routed_far(self):
        # cap 2mm away geometrically, copper detours 30mm around
        j1 = ComponentItem(comp_id="c_J1", designator="J1", footprint_uuid="fp", layer_id=1,
                           x=-10 * MM, y=0, angle=0,
                           pads=[pad("c_J1", "J1", "1", "3V3", -10, 0)])
        pcb = board([ic(), cap("C1", -2, 0, "100nF"), j1],
                    tracks=[track("3V3", -10, 0, -2, 0),
                            track("3V3", -2, 0, -2, 15), track("3V3", -2, 15, 0, 15),
                            track("3V3", 0, 15, 0, 0)],
                    vias=[gnd_via(-2, -3)])
        s = audit_decoupling(pcb)
        detours = [i for i in s.issues if i.issue_type == "ROUTED_PATH_DETOUR"]
        self.assertEqual(len(detours), 1)
        self.assertGreater(detours[0].routed_distance_mm, 25)
        self.assertEqual(detours[0].threshold_source, "experience")

    def test_boundary_small_detour_not_reported(self):
        j1 = ComponentItem(comp_id="c_J1", designator="J1", footprint_uuid="fp", layer_id=1,
                           x=-10 * MM, y=0, angle=0,
                           pads=[pad("c_J1", "J1", "1", "3V3", -10, 0)])
        pcb = board([ic(), cap("C1", -2, 0), j1],
                    tracks=[track("3V3", -10, 0, -2, 0), track("3V3", -2, 0, -2, 2),
                            track("3V3", -2, 2, 0, 2), track("3V3", 0, 2, 0, 0)],
                    vias=[gnd_via(-2, -3)])
        s = audit_decoupling(pcb)
        self.assertNotIn("ROUTED_PATH_DETOUR", s.counts_by_type)


class TestCombinationAndUserConstraints(unittest.TestCase):
    def _combo_board(self):
        return board([ic(), cap("C1", -2, 0, "100nF"), cap("C2", -3, 0, "10uF"),
                      cap("C3", -4, 0)],
                     tracks=[track("3V3", -4, 0, 0, 0)], vias=[gnd_via(-2, -3)])

    def test_combination_report_only_without_user_constraint(self):
        s = audit_decoupling(self._combo_board())
        combo = s.combinations_by_net["3V3"]
        self.assertEqual(combo["cap_count"], 3)
        self.assertEqual(combo["unknown_value_count"], 1)
        self.assertAlmostEqual(combo["total_known_uF"], 10.1)
        self.assertEqual(s.user_constraint_verdicts, [])
        self.assertNotIn("CAP_COMBINATION", s.counts_by_type)

    def test_user_constraint_pass(self):
        s = audit_decoupling(self._combo_board(), user_constraints=[
            DecouplingConstraint(power_net="3V3", min_cap_count=2, min_total_uF=5.0)])
        self.assertEqual(s.user_constraint_verdicts[0]["verdict"], "PASS")

    def test_user_constraint_violation_is_review(self):
        s = audit_decoupling(self._combo_board(), user_constraints=[
            DecouplingConstraint(power_net="3V3", min_cap_count=5)])
        self.assertEqual(s.user_constraint_verdicts[0]["verdict"], "REVIEW")
        self.assertIn("CAP_COMBINATION", s.counts_by_type)

    def test_missing_information_unknown_not_fail(self):
        # required value unseen but one cap value unknown -> UNKNOWN
        s = audit_decoupling(self._combo_board(), user_constraints=[
            DecouplingConstraint(power_net="3V3", required_values_uF=(47.0,))])
        self.assertEqual(s.user_constraint_verdicts[0]["verdict"], "UNKNOWN")
        self.assertNotIn("CAP_COMBINATION", s.counts_by_type)

    def test_bad_input_invalid_constraint_unknown(self):
        recs = evaluate_user_constraints(
            [DecouplingConstraint(power_net="", min_cap_count=-1)], {})
        self.assertEqual(recs[0]["verdict"], "UNKNOWN")
        recs = evaluate_user_constraints(
            [DecouplingConstraint(power_net="NOPE", min_cap_count=1)], {})
        self.assertEqual(recs[0]["verdict"], "UNKNOWN")

    def test_multi_domain_combination(self):
        u2 = ic("U2", net="5V", x=20)
        pcb = board([ic(), u2, cap("C1", -2, 0, "100nF"),
                     cap("C9", 18, 0, "1uF", net="5V")],
                    tracks=[track("3V3", -2, 0, 0, 0), track("5V", 18, 0, 20, 0)],
                    vias=[gnd_via(-2, -3), gnd_via(18, -3)])
        s = audit_decoupling(pcb)
        self.assertEqual(s.combinations_by_net["5V"]["total_known_uF"], 1.0)
        self.assertEqual(s.combinations_by_net["3V3"]["cap_count"], 1)


class TestPourDirectGnd(unittest.TestCase):
    def _pour(self):
        outer = [(-10 * MM, -10 * MM), (10 * MM, -10 * MM),
                 (10 * MM, 10 * MM), (-10 * MM, 10 * MM)]
        return CopperPour(pour_id="p1", net_name="GND", layer_id=1, name="GND",
                          path=None, filled_regions=[(outer, [])])

    def test_pad_on_pour_no_missing_via(self):
        pcb = board([ic(), cap("C1", -2, 0)],
                    tracks=[track("3V3", -2, 0, 0, 0)], pours=[self._pour()])
        s = audit_decoupling(pcb)
        self.assertNotIn("MISSING_GND_VIA", s.counts_by_type)

    def test_pad_off_pour_still_missing(self):
        pcb = board([ic(), cap("C1", -20, 0)],
                    tracks=[track("3V3", -20, 0, 0, 0)], pours=[self._pour()])
        s = audit_decoupling(pcb)
        self.assertIn("MISSING_GND_VIA", s.counts_by_type)


if __name__ == "__main__":
    unittest.main()
