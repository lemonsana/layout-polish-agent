"""Stage-2 repair modes: manual switches + auto three-level whitelist.

Pins: default auto/conservative equals the previously verified fixers;
AGND/DGND connection, ground-net merge and unconfirmed-pour edits are
never auto; balanced pour/reference changes require the DRC
before/after gate; aggressive layout moves require the layout gate;
unauthorized selective-fix items are BLOCKED naming the missing
switch/level; the authorization object lands in the audit log; and the
stitching-via fixer only bridges evidence-sufficient events landing on
the same ground net on both reference planes.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish import services
from layout_polish.optimizers.stitching_vias import place_stitching_vias
from layout_polish.parser.eprj3_loader import (
    CopperPour,
    PcbModel,
    TrackSegment,
    ViaItem,
)
from layout_polish.parser.stackup import Stackup, StackupLayer
from layout_polish.repair_modes import (
    ACTION_REGISTRY,
    authorize_action,
    parse_repair_authorization,
)
from layout_polish.selective import collect_findings

SAMPLES = ROOT / "samples"


def _auth(mode=None, level=None, switches=None):
    return parse_repair_authorization(mode, level, switches)


class TestWhitelist(unittest.TestCase):
    def test_default_is_auto_conservative_verified_fixers_only(self) -> None:
        auth = _auth()
        self.assertEqual((auth.mode, auth.level, auth.source),
                         ("auto", "conservative", "default"))
        for action in ("silkscreen_move", "chamfer_45", "gnd_via_landed",
                       "stitching_via"):
            self.assertTrue(authorize_action(action, auth).allowed, action)
        for action in ("pour_modify", "reference_layer_change", "layout_move"):
            decision = authorize_action(action, auth, verify_drc=True,
                                        layout_gate_approved=True)
            self.assertFalse(decision.allowed, action)
            self.assertTrue(decision.missing.startswith("auto_level:"), action)

    def test_never_auto_actions_need_manual_switch(self) -> None:
        for action, switch in (
                ("agnd_dgnd_connection", "agnd_dgnd_connection"),
                ("ground_net_merge", "ground_net_merge"),
                ("unconfirmed_pour_modify", "unconfirmed_pour")):
            decision = authorize_action(
                action, _auth("auto", "aggressive"), verify_drc=True,
                layout_gate_approved=True)
            self.assertFalse(decision.allowed, action)
            self.assertEqual(decision.missing, f"manual_switch:{switch}")
            self.assertIn("手动", decision.reason)
            # Manual without the switch is still refused, naming it.
            decision = authorize_action(action, _auth("manual"))
            self.assertFalse(decision.allowed, action)
            self.assertEqual(decision.missing, f"manual_switch:{switch}")
            # Manual with the switch is the explicit authorization.
            self.assertTrue(authorize_action(
                action, _auth("manual", switches=[switch])).allowed, action)

    def test_balanced_requires_drc_compare(self) -> None:
        auth = _auth("auto", "balanced")
        decision = authorize_action("reference_layer_change", auth)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.missing, "drc_compare")
        self.assertIn("--verify-drc", decision.reason)
        self.assertTrue(authorize_action(
            "reference_layer_change", auth, verify_drc=True).allowed)
        # Manual reference-layer switch is its own authorization.
        self.assertTrue(authorize_action(
            "reference_layer_change",
            _auth("manual", switches=["reference_layer_change"])).allowed)
        self.assertFalse(authorize_action(
            "reference_layer_change", _auth("manual")).allowed)

    def test_aggressive_layout_move_requires_layout_gate(self) -> None:
        auth = _auth("auto", "aggressive")
        decision = authorize_action("layout_move", auth, verify_drc=True)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.missing, "layout_gate")
        self.assertTrue(authorize_action(
            "layout_move", auth, layout_gate_approved=True).allowed)
        # Layout fixer itself is interface-only this stage.
        self.assertFalse(ACTION_REGISTRY["layout_move"].implemented)

    def test_unknown_inputs_fail_closed(self) -> None:
        with self.assertRaises(ValueError):
            _auth("auto", "turbo")
        with self.assertRaises(ValueError):
            _auth("manual", switches=["everything"])
        with self.assertRaises(ValueError):
            _auth("yolo")
        self.assertFalse(authorize_action("delete_board", _auth()).allowed)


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


def _pour(net: str, layer: int) -> CopperPour:
    ring = [(0.0, 0.0), (4000.0, 0.0), (4000.0, 4000.0), (0.0, 4000.0)]
    return CopperPour(f"p_{net}_{layer}", net, layer, net,
                      [["R", 0.0, 4000.0, 4000.0, 4000.0, 0, 0]],
                      filled_regions=[(ring, [])])


def _board(pour_before: str, pour_after: str) -> PcbModel:
    copper = [1, 15, 16, 2]
    return PcbModel(
        pcb_path=Path("synth_stitch.epcb2"), title="SynthStitch",
        tracks=[TrackSegment("t1", "SIG_A", 1, 500.0, 2000.0, 2000.0, 2000.0, 8.0),
                TrackSegment("t2", "SIG_A", 2, 2000.0, 2000.0, 3500.0, 2000.0, 8.0)],
        vias=[ViaItem("v_sig", "SIG_A", 2000.0, 2000.0, 24.0, 12.0)],
        pours=[_pour(pour_before, 15), _pour(pour_after, 16)],
        nets=[pour_before, pour_after, "SIG_A"],
        board_outline=[["R", 0.0, 4000.0, 4000.0, 4000.0, 0, 0]],
        active_copper_layers=copper, stackup=_stackup(copper))


class TestStitchingViaFixer(unittest.TestCase):
    def test_same_ground_net_both_planes_bridges(self) -> None:
        pcb = _board("GND", "GND")
        rep = place_stitching_vias(pcb, dry_run=True)
        self.assertEqual(rep.before_missing, 1)
        self.assertEqual(len(rep.placed), 1)
        placed = rep.placed[0]
        self.assertEqual(placed.contact_layers_before, [15])
        self.assertEqual(placed.contact_layers_after, [16])
        self.assertTrue(placed.to_dict()["counts_as_fixed"])
        self.assertEqual(rep.after_missing, 0)
        coll = collect_findings(pcb, include_m6=True)
        stitch = [f for f in coll.findings if f.rule == "STITCHING_MISSING"]
        self.assertEqual(len(stitch), 1)
        self.assertTrue(stitch[0].fixable)
        self.assertEqual(stitch[0].fix_command, "stitching-vias")

    def test_agnd_dgnd_sides_are_never_auto_bridged(self) -> None:
        pcb = _board("AGND", "DGND")
        rep = place_stitching_vias(pcb, dry_run=True,
                                   only_event_via_ids={"v_sig"})
        self.assertEqual(len(rep.placed), 0)
        self.assertEqual(rep.skipped[0]["reason_code"],
                         "STITCHING_EVIDENCE_INSUFFICIENT")
        self.assertIn("地网", rep.skipped[0]["detail"])
        coll = collect_findings(pcb, include_m6=True)
        stitch = [f for f in coll.findings if f.rule == "STITCHING_MISSING"]
        self.assertTrue(stitch)
        self.assertFalse(stitch[0].fixable)

    def test_power_plane_side_is_advice_only(self) -> None:
        pcb = _board("GND", "+3V3")
        rep = place_stitching_vias(pcb, dry_run=True,
                                   only_event_via_ids={"v_sig"})
        self.assertEqual(len(rep.placed), 0)


class TestSelectiveAuthorizationGate(unittest.TestCase):
    def _too_far_id(self) -> str:
        listed = services.list_findings(SAMPLES / "usb_hub_board")
        for f in listed["boards"][0]["findings"]:
            if f["rule"] == "TOO_FAR":
                return f["finding_id"]
        self.fail("usb_hub sample lost its TOO_FAR finding")

    def test_unauthorized_layout_finding_blocked_naming_gate(self) -> None:
        fid = self._too_far_id()
        res = services.run_selective_fix(
            SAMPLES / "usb_hub_board", finding_ids=[fid], dry_run=True)
        board = res["boards"][0]
        self.assertEqual(res["repair_authorization"]["level"], "conservative")
        result = board["results"][0]
        self.assertEqual(result["status"], "BLOCKED")
        self.assertIn("未授权", result["detail"])
        self.assertIn("aggressive", result["detail"])

    def test_manual_switches_recorded_in_audit_log(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            res = services.run_selective_fix(
                SAMPLES / "usb_hub_board", select_all_fixable=True,
                dry_run=True, repair_mode="manual",
                manual_switches=["reference_layer_change"],
                audit_log=Path(td), audit_entrypoint="test")
            self.assertEqual(res["repair_authorization"]["mode"], "manual")
            self.assertEqual(res["repair_authorization"]["manual_switches"],
                             ["reference_layer_change"])
            log_path = Path(res["audit"]["log_path"])
            events = [json.loads(line) for line in
                      log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            issued = [e for e in events if e.get("event_type") == "authorization_issued"]
            self.assertTrue(issued)
            auth = issued[-1]["human_authorization"]["repair_authorization"]
            self.assertEqual(auth["manual_switches"], ["reference_layer_change"])
            self.assertIn("参考层变更", auth["manual_switch_labels"])


if __name__ == "__main__":
    unittest.main()
