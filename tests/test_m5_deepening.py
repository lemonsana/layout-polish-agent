"""Phase 4 M5 deepening: ground inventory, bridge typing, chassis bonding,
DNP bridges, unconfirmed power modules. Five-case coverage."""
from __future__ import annotations

import unittest

from layout_polish.agent.domain_semantics import infer_domain_semantics
from layout_polish.checkers.ground_plane import check_ground_system
from layout_polish.checkers.ground_system import (
    classify_bridge_device, classify_ground_net, ground_system_inventory,
)
from layout_polish.parser.eprj3_loader import (
    ComponentItem, CopperPour, PadWorld, PcbModel, TrackSegment,
)

MM = 1.0 / 0.0254


def pad(cid, des, num, net, x, y):
    return PadWorld(component_id=cid, designator=des, pad_id=f"{cid}_p{num}",
                    pad_num=num, net_name=net, layer_id=1, x=x * MM, y=y * MM,
                    width=24, height=24)


def comp(des, pads, attrs=None, x=0.0, y=0.0):
    cid = f"c_{des}"
    return ComponentItem(comp_id=cid, designator=des, footprint_uuid="fp", layer_id=1,
                         x=x * MM, y=y * MM, angle=0, attrs=attrs or {},
                         pads=[pad(cid, des, str(i + 1), net, px, py)
                               for i, (net, px, py) in enumerate(pads)])


def board(comps, nets, pours=()):
    return PcbModel(title="synthetic", pcb_path="",
                    components={c.comp_id: c for c in comps},
                    nets=list(nets), pours=list(pours))


def gnd_pour(net="GND", layer=2):
    outer = [(-20 * MM, -20 * MM), (40 * MM, -20 * MM),
             (40 * MM, 20 * MM), (-20 * MM, 20 * MM)]
    return CopperPour(pour_id=f"p{net}{layer}", net_name=net, layer_id=layer,
                      name=net, path=None, filled_regions=[(outer, [])])


class TestGroundClassification(unittest.TestCase):
    def test_extended_names_classify(self):
        self.assertEqual(classify_ground_net("CHASSIS_GND"), "PE")
        self.assertEqual(classify_ground_net("EARTH_GND"), "PE")
        self.assertEqual(classify_ground_net("SGND"), "GND")
        self.assertEqual(classify_ground_net("GND_1"), "GND")
        self.assertEqual(classify_ground_net("AGND2"), "AGND")
        self.assertEqual(classify_ground_net("PGND"), "PGND")

    def test_bad_input_not_ground(self):
        self.assertIsNone(classify_ground_net("VCC"))
        self.assertIsNone(classify_ground_net(""))
        self.assertIsNone(classify_ground_net("GNDX_SIGNAL"))


class TestBridgeTyping(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual(classify_bridge_device(
            comp("R1", [("AGND", 0, 0), ("GND", 2, 0)], {"Value": "0R"})), "zero_ohm")
        self.assertEqual(classify_bridge_device(
            comp("FB1", [("AGND", 0, 0), ("GND", 2, 0)], {"Value": "磁珠"})), "ferrite_bead")
        self.assertEqual(classify_bridge_device(
            comp("NT1", [("AGND", 0, 0), ("GND", 2, 0)], {"Name": "Net-Tie"})), "net_tie")
        self.assertEqual(classify_bridge_device(
            comp("U1", [("AGND", 0, 0), ("GND", 2, 0), ("SIG", 4, 0)])),
            "dual_ground_device")

    def test_inventory_single_point_and_dnp(self):
        r1 = comp("R1", [("AGND", 0, 0), ("GND", 2, 0)], {"Value": "0R"})
        r2 = comp("R2", [("AGND", 10, 0), ("GND", 12, 0)], {"Value": "0R DNP"})
        pcb = board([r1, r2], ["AGND", "GND"], pours=[gnd_pour()])
        inv = ground_system_inventory(pcb, {"AGND": ["AGND"], "GND": ["GND"]},
                                      {("AGND", "GND"): [r1, r2]})
        self.assertEqual(inv["connection_style"], "single_point")
        self.assertEqual(inv["dnp_bridge_count"], 1)
        self.assertEqual(inv["intent"], "UNKNOWN")


class TestGroundSystemBehaviour(unittest.TestCase):
    def test_chassis_multipoint_bonding_not_loop_violation(self):
        comps = [comp(f"R{i}", [("CHASSIS_GND", i * 20, 0), ("GND", i * 20 + 2, 0)],
                      {"Value": "0R"}, x=i * 20) for i in (1, 2)]
        pcb = board(comps, ["CHASSIS_GND", "GND"], pours=[gnd_pour()])
        summary = check_ground_system(pcb)
        codes = [i.code for i in summary.issues]
        self.assertNotIn("MULTIPLE_GROUND_BRIDGES", codes)
        self.assertIn("PE", summary.ground_inventory["ground_classes"])

    def test_dnp_bridge_does_not_connect(self):
        r1 = comp("R1", [("AGND", 0, 0), ("GND", 2, 0)], {"Value": "0R DNP"})
        pcb = board([r1], ["AGND", "GND"], pours=[gnd_pour()])
        summary = check_ground_system(pcb)
        codes = [i.code for i in summary.issues]
        self.assertIn("MISSING_SINGLE_POINT_BRIDGE", codes)
        self.assertEqual(summary.ground_inventory["active_bridge_count"], 0)

    def test_agnd_dgnd_single_point_ok(self):
        r1 = comp("R1", [("AGND", 0, 0), ("DGND", 2, 0)], {"Value": "0R"})
        pcb = board([r1], ["AGND", "DGND"], pours=[gnd_pour("DGND")])
        summary = check_ground_system(pcb)
        codes = [i.code for i in summary.issues]
        self.assertNotIn("MISSING_SINGLE_POINT_BRIDGE", codes)
        self.assertEqual(summary.ground_inventory["connection_style"], "single_point")


class TestUnconfirmedPowerModule(unittest.TestCase):
    def _connector_board(self):
        # U3: VIN/GND + a net feeding an inductor, no model/description:
        # topology-only evidence must stay unconfirmed (connector defect).
        u3 = comp("U3", [("VIN", 0, 0), ("GND", 0, -2), ("NET_L", 2, 0), ("SIG", 4, 0)])
        l1 = comp("L1", [("NET_L", 6, 0), ("5V", 8, 0)])
        return board([u3, l1], ["VIN", "GND", "NET_L", "5V"], pours=[gnd_pour()])

    def test_topology_only_unconfirmed(self):
        sem = infer_domain_semantics(self._connector_board(), None)
        mods = [m for m in sem.power_modules if m.designator == "U3"]
        self.assertEqual(len(mods), 1)
        self.assertEqual(mods[0].classification, "unconfirmed")
        self.assertEqual(mods[0].confidence_level, "unknown")

    def test_unconfirmed_skips_full_audit_surfaces_review(self):
        summary = check_ground_system(self._connector_board())
        codes = [i.code for i in summary.issues]
        self.assertIn("POWER_MODULE_UNCONFIRMED", codes)
        self.assertNotIn("U3", [m.designator for m in summary.power_modules])

    def test_model_evidence_confirms(self):
        u3 = comp("U3", [("VIN", 0, 0), ("GND", 0, -2), ("NET_L", 2, 0), ("SIG", 4, 0)],
                  {"Manufacturer Part": "MP1584EN", "Description": "Buck converter"})
        l1 = comp("L1", [("NET_L", 6, 0), ("5V", 8, 0)])
        pcb = board([u3, l1], ["VIN", "GND", "NET_L", "5V"], pours=[gnd_pour()])
        sem = infer_domain_semantics(pcb, None)
        mods = [m for m in sem.power_modules if m.designator == "U3"]
        self.assertTrue(mods)
        self.assertEqual(mods[0].classification, "confirmed")


if __name__ == "__main__":
    unittest.main()
