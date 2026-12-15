"""Phase 2 checker regression tests (M5 primary ground, M5 keepout degradation,
M4 cross-layer fallback, bootstrap pin_map selection).

All boards are synthetic ``PcbModel`` objects; no lceda-pro, network access,
or disk writes are involved.
"""

from __future__ import annotations

import copy
import dataclasses
import unittest
from pathlib import Path
import sys
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.agent.domain_semantics import PowerModuleCandidate
from layout_polish.checkers.constraint_checks_m5 import check_power_module_constraints
from layout_polish.checkers.constraint_sheet import ConstraintSheetStore
from layout_polish.checkers.diff_pair import _evaluate_parallel_coupling
from layout_polish.checkers.evidence_correlation import correlate_engineering_evidence
from layout_polish.checkers.ground_plane import check_ground_system
from layout_polish.parser.eprj3_loader import (
    ComponentItem,
    CopperKeepout,
    CopperPour,
    PadWorld,
    PcbModel,
    TrackSegment,
    ViaItem,
)

STORE = ConstraintSheetStore.load_bundled()
OUTLINE = [["R", 0.0, 0.0, 4000.0, 4000.0, 0, 0]]
RING = [(0.0, 0.0), (4000.0, 0.0), (4000.0, 4000.0), (0.0, 4000.0)]


def _pad(des: str, pnum: str, net: str, x: float, y: float,
         width: float = 24.0, height: float = 24.0) -> PadWorld:
    return PadWorld(
        component_id=des.lower(), designator=des, pad_id=f"{des.lower()}_p{pnum}",
        pad_num=pnum, net_name=net, layer_id=1, x=x, y=y, width=width, height=height,
    )


def _comp(des: str, pad_nets: list[str], x: float = 1000.0, y: float = 1000.0) -> ComponentItem:
    pads = [_pad(des, str(i + 1), net, x + i * 60.0, y) for i, net in enumerate(pad_nets)]
    return ComponentItem(
        comp_id=des.lower(), designator=des, footprint_uuid="", layer_id=1,
        x=x, y=y, angle=0.0, attrs={}, pads=pads,
    )


def _pour(net: str, layer: int = 2) -> CopperPour:
    return CopperPour(
        pour_id=f"pour_{net.lower()}_{layer}", net_name=net, layer_id=layer,
        name=net, path=[["R", 0.0, 0.0, 4000.0, 4000.0, 0, 0]],
        filled_regions=[(RING, [])],
    )


def _board(nets: list[str], comps: list[ComponentItem] | None = None,
           pours: list[CopperPour] | None = None,
           keepouts: list[CopperKeepout] | None = None) -> PcbModel:
    return PcbModel(
        pcb_path=Path("synthetic_phase2.epcb2"), title="Phase2",
        nets=list(nets), components={c.comp_id: c for c in (comps or [])},
        pours=list(pours or []), board_outline=list(OUTLINE),
        keepout_regions=list(keepouts or []), active_copper_layers=[1, 2],
    )


def _codes(issues: list) -> dict[str, list]:
    out: dict[str, list] = {}
    for issue in issues:
        out.setdefault(issue.code, []).append(issue)
    return out


class TestM5PrimaryGroundSelection(unittest.TestCase):
    def _bridged_multi_ground(self, extra_nets: list[str], extra_comps: list[ComponentItem],
                              base_count: int = 4) -> PcbModel:
        # AGND <-> DGND are bridged by R1, so the only real question is which
        # cluster is the main ground and which one is the isolated island.
        comps = [
            _comp("U1", ["AGND"]),
            _comp("U2", ["DGND"]),
            _comp("R1", ["AGND", "DGND"]),
            *extra_comps,
        ]
        return _board(["AGND", "DGND", *extra_nets], comps=comps)

    def test_generic_gnd_cluster_is_primary_not_first_sorted_cluster(self) -> None:
        board = self._bridged_multi_ground(
            ["GND"], [_comp("U3", ["GND"])],
        )
        go = check_ground_system(board)
        missing = _codes(go.issues).get("MISSING_SINGLE_POINT_BRIDGE", [])
        self.assertEqual(len(missing), 1)
        issue = missing[0]
        self.assertEqual(issue.severity, "ERROR")
        self.assertEqual(issue.net_name, "AGND")
        # The generic GND cluster is the main ground; AGND/DGND is the island.
        self.assertIn("主地 ['GND']", issue.detail)
        self.assertIn("孤立地岛 [['AGND', 'DGND']]", issue.detail)
        self.assertIn("依据：通用 GND 网络", issue.detail)

    def test_ambiguous_primary_ground_degrades_instead_of_guessing(self) -> None:
        # Two non-generic clusters with identical grounding evidence: AGND/DGND
        # (U1 + U2 + R1's two pads) vs PGND (U3..U6 = 4 pads), both without a
        # generic GND net. Picking sorted()-first AGND would be arbitrary.
        comps = [
            _comp("U1", ["AGND"]), _comp("U2", ["DGND"]),
            _comp("R1", ["AGND", "DGND"]),
            _comp("U3", ["PGND"]), _comp("U4", ["PGND"]),
            _comp("U5", ["PGND"]), _comp("U6", ["PGND"]),
        ]
        go = check_ground_system(_board(["AGND", "DGND", "PGND"], comps=comps))
        by_code = _codes(go.issues)
        self.assertNotIn("MISSING_SINGLE_POINT_BRIDGE", by_code)
        d = by_code.get("GROUND_ISOLATION_INTENT_UNKNOWN", [])
        self.assertEqual(len(d), 1)
        self.assertEqual((d[0].severity, d[0].alert_class, d[0].requires_human_review),
                         ("WARN", "D", True))
        self.assertIn("无法确定唯一主地", d[0].detail)
        self.assertIn("候选主地簇的接地证据相同", d[0].detail)
        self.assertTrue(any("无法确定唯一主地" in w for w in go.warnings))

    def test_primary_ground_breaks_tie_by_grounded_pad_evidence(self) -> None:
        # PGND cluster is grounded by 5 pads; AGND/DGND by 4. The larger
        # grounded cluster must be treated as main, not the sorted-first one.
        comps = [
            _comp("U1", ["AGND"]), _comp("U2", ["DGND"]),
            _comp("R1", ["AGND", "DGND"]),
            _comp("U3", ["PGND"]), _comp("U4", ["PGND"]),
            _comp("U5", ["PGND"]), _comp("U6", ["PGND"]), _comp("U7", ["PGND"]),
        ]
        go = check_ground_system(_board(["AGND", "DGND", "PGND"], comps=comps))
        missing = _codes(go.issues).get("MISSING_SINGLE_POINT_BRIDGE", [])
        self.assertEqual(len(missing), 1)
        issue = missing[0]
        self.assertEqual(issue.net_name, "AGND")
        self.assertIn("主地 ['PGND']", issue.detail)
        self.assertIn("孤立地岛 [['AGND', 'DGND']]", issue.detail)
        self.assertIn("依据：接地焊盘 5 个", issue.detail)


class TestM5KeepoutDegradation(unittest.TestCase):
    def _clean_board(self, keepouts: list[CopperKeepout] | None = None) -> PcbModel:
        # One IC on GND + a GND pour: without keepouts or multiple grounds the
        # M5 check has nothing to report.
        return _board(
            ["+3V3", "GND", "SIG1", "SIG2"],
            comps=[_comp("U1", ["+3V3", "GND", "SIG1", "SIG2"])],
            pours=[_pour("GND")],
            keepouts=keepouts,
        )

    def test_clean_board_without_keepout_has_no_issues(self) -> None:
        go = check_ground_system(self._clean_board())
        self.assertEqual([i.code for i in go.issues], [])
        self.assertEqual(go.ground_topology, "UNIFIED_GND")

    def test_copper_keepout_degrades_to_cannot_judge(self) -> None:
        keepout = CopperKeepout(
            "ko1", 12, ["COPPER"],
            [["R", 1000.0, 1500.0, 100.0, 300.0, 0, 0]],
        )
        go = check_ground_system(self._clean_board([keepout]))
        by_code = _codes(go.issues)
        self.assertNotIn("NO_GROUND_POUR", by_code)
        issues = by_code.get("GROUND_ISOLATION_INTENT_UNKNOWN", [])
        self.assertEqual(len(issues), 1)
        issue = issues[0]
        self.assertEqual((issue.severity, issue.alert_class, issue.requires_human_review),
                         ("WARN", "D", True))
        self.assertEqual(issue.net_name, "GND")
        self.assertIn("禁布区", issue.detail)
        self.assertIn("板上有 1 处铜皮禁布区", issue.detail)
        self.assertIn("不能视为通过", issue.detail)
        self.assertTrue(any("禁布区" in w for w in go.warnings))

    def test_non_copper_keepout_does_not_degrade(self) -> None:
        keepout = CopperKeepout(
            "ko1", 12, ["SILKSCREEN"],
            [["R", 1000.0, 1500.0, 100.0, 300.0, 0, 0]],
        )
        go = check_ground_system(self._clean_board([keepout]))
        self.assertEqual([i.code for i in go.issues], [])

    def test_keepout_plus_isolation_emits_single_explicit_degradation(self) -> None:
        keepout = CopperKeepout(
            "ko1", 12, ["COPPER"],
            [["R", 1500.0, 3000.0, 100.0, 300.0, 0, 0]],
        )
        board = _board(
            ["AGND", "DGND"],
            comps=[_comp("U1", ["AGND"]), _comp("U2", ["DGND"], x=2000.0)],
            pours=[_pour("AGND"), _pour("DGND", layer=1)],
            keepouts=[keepout],
        )
        go = check_ground_system(board)
        by_code = _codes(go.issues)
        self.assertNotIn("MISSING_SINGLE_POINT_BRIDGE", by_code)
        self.assertEqual(len(by_code.get("GROUND_ISOLATION_INTENT_UNKNOWN", [])), 1)


class TestM4CrossLayerFallback(unittest.TestCase):
    def test_coupling_does_not_assume_cross_layer_symmetry(self) -> None:
        pos = [TrackSegment("p1", "USB_DP", 1, 0.0, 0.0, 50.0, 0.0, 8.0)]
        neg = [TrackSegment("n1", "USB_DM", 2, 0.0, 0.0, 50.0, 0.0, 8.0)]
        m = _evaluate_parallel_coupling(pos, neg, "USB", min_decoupled_run_mm=5.0)
        self.assertEqual(m.coupling_status, "UNKNOWN")
        self.assertEqual(m.sample_count, 0)
        self.assertEqual(m.coupled_ratio_pct, 0.0)
        self.assertAlmostEqual(m.unmeasured_length_mm, 50.0 * 0.0254, places=4)
        self.assertAlmostEqual(m.unmeasured_ratio_pct, 100.0, places=1)
        self.assertTrue(m.limitations)
        self.assertIn("跨层", m.limitations[0])
        dump = m.to_dict()
        self.assertEqual(dump["coupling_status"], "UNKNOWN")
        self.assertIn("unmeasured_length_mm", dump)
        self.assertIn("limitations", dump)

    def test_coupling_partial_layer_coverage_degrades(self) -> None:
        pos = [
            TrackSegment("p1", "USB_DP", 1, 0.0, 0.0, 100.0, 0.0, 8.0),
            TrackSegment("p2", "USB_DP", 2, 100.0, 0.0, 200.0, 0.0, 8.0),
        ]
        neg = [TrackSegment("n1", "USB_DM", 1, 0.0, 5.0, 100.0, 5.0, 8.0)]
        m = _evaluate_parallel_coupling(pos, neg, "USB", min_decoupled_run_mm=5.0)
        self.assertGreater(m.sample_count, 0)
        self.assertEqual(m.coupling_status, "UNKNOWN")
        self.assertAlmostEqual(m.unmeasured_ratio_pct, 50.0, places=1)
        self.assertTrue(any("50.0%" in lim for lim in m.limitations))

    def test_coupling_same_layer_far_apart_still_warns(self) -> None:
        pos = [TrackSegment("p1", "USB_DP", 1, 0.0, 0.0, 400.0, 0.0, 8.0)]
        neg = [TrackSegment("n1", "USB_DM", 1, 0.0, 80.0, 400.0, 80.0, 8.0)]
        m = _evaluate_parallel_coupling(pos, neg, "USB", min_decoupled_run_mm=5.0)
        self.assertEqual(m.coupling_status, "WARN")
        self.assertGreater(m.sample_count, 0)
        self.assertEqual(m.unmeasured_length_mm, 0.0)
        self.assertEqual(m.limitations, ())

    def test_diff_pair_relation_explicitly_unknown_without_topology_or_stitching(self) -> None:
        diff_audit = SimpleNamespace(
            pairs=[SimpleNamespace(pos_net="USB_DP", neg_net="USB_DM", protocol="USB")],
        )
        report = correlate_engineering_evidence([], diff_audit=diff_audit)
        rels = [r for r in report.evidence_relations
                if r.kind == "DIFF_PAIR_CROSS_LAYER_RETURN"]
        self.assertEqual(len(rels), 1)
        rel = rels[0]
        self.assertEqual(rel.relation_type, "SAME_NET")
        self.assertEqual(rel.verification_status, "INSUFFICIENT_DATA")
        self.assertEqual(rel.confidence_level, "UNVERIFIED")
        self.assertTrue(rel.requires_human_review)
        self.assertIn("缺少换层/参考层/缝合/跨分割证据", rel.confidence_basis)
        self.assertTrue(any("缺少换层/参考层/缝合/跨分割证据" in lim for lim in rel.limitations))
        self.assertFalse(rel.metadata["evidence_available"])
        self.assertEqual(len(report.closed_loops["diff_return"]), 1)

    def test_diff_pair_relation_geometry_evidence_is_confirmed(self) -> None:
        diff_audit = SimpleNamespace(
            pairs=[SimpleNamespace(pos_net="USB_DP", neg_net="USB_DM", protocol="USB")],
        )
        ground_audit = SimpleNamespace(split_crossings=[
            SimpleNamespace(net_name="USB_DP", layer_id=2, ref_layer_id=1, line_id="t1"),
        ])
        report = correlate_engineering_evidence(
            [], diff_audit=diff_audit, ground_audit=ground_audit,
        )
        rel = next(r for r in report.evidence_relations
                   if r.kind == "DIFF_PAIR_CROSS_LAYER_RETURN")
        self.assertEqual(rel.relation_type, "SAME_REFERENCE_PLANE")
        self.assertEqual(rel.verification_status, "DETERMINISTIC_GEOMETRY")
        self.assertEqual(rel.confidence_level, "CONFIRMED")
        self.assertTrue(rel.metadata["evidence_available"])


def _make_comp(
    comp_id: str, designator: str, x: float, y: float,
    pads_spec: list[tuple[str, str, float, float, float, float]],
) -> ComponentItem:
    pads = [
        PadWorld(
            component_id=comp_id, designator=designator, pad_id=f"{comp_id}_p{pnum}",
            pad_num=pnum, net_name=net, layer_id=1, x=px, y=py, width=w, height=h,
        )
        for pnum, net, px, py, w, h in pads_spec
    ]
    return ComponentItem(
        comp_id=comp_id, designator=designator, footprint_uuid="", layer_id=1,
        x=x, y=y, angle=0.0, attrs={}, pads=pads,
    )


def _mp1584_pcb() -> tuple[PcbModel, dict[str, str]]:
    """MP1584EN buck used by the constraint-sheet tests (clean bootstrap)."""
    comps = {
        "u1": _make_comp("u1", "U1", 500.0, 530.0, [
            ("1", "SW", 460.0, 560.0, 24.0, 24.0), ("2", "EN", 460.0, 540.0, 24.0, 24.0),
            ("3", "COMP", 460.0, 520.0, 24.0, 24.0), ("4", "FB", 460.0, 500.0, 24.0, 24.0),
            ("5", "GND", 540.0, 560.0, 24.0, 24.0), ("6", "FREQ", 540.0, 540.0, 24.0, 24.0),
            ("7", "12V", 540.0, 520.0, 24.0, 24.0), ("8", "BST", 540.0, 500.0, 24.0, 24.0),
            ("EP", "GND", 500.0, 530.0, 100.0, 80.0),
        ]),
        "l1": _make_comp("l1", "L1", 725.0, 500.0, [
            ("1", "SW", 690.0, 500.0, 40.0, 40.0), ("2", "+5V", 760.0, 500.0, 40.0, 40.0),
        ]),
        "c1": _make_comp("c1", "C1", 600.0, 520.0, [
            ("1", "12V", 600.0, 550.0, 24.0, 24.0), ("2", "GND", 600.0, 490.0, 24.0, 24.0),
        ]),
        "c2": _make_comp("c2", "C2", 830.0, 500.0, [
            ("1", "+5V", 830.0, 530.0, 24.0, 24.0), ("2", "GND", 830.0, 470.0, 24.0, 24.0),
        ]),
        "c3": _make_comp("c3", "C3", 600.0, 460.0, [
            ("1", "BST", 600.0, 480.0, 24.0, 24.0), ("2", "SW", 600.0, 440.0, 24.0, 24.0),
        ]),
        "d1": _make_comp("d1", "D1", 460.0, 620.0, [
            ("1", "SW", 460.0, 640.0, 24.0, 24.0), ("2", "GND", 460.0, 600.0, 24.0, 24.0),
        ]),
    }
    pcb = PcbModel(
        pcb_path=Path("synthetic.epcb2"), title="Synthetic",
        nets=["GND", "12V", "+5V", "SW", "BST", "FB", "EN", "COMP", "FREQ"],
        board_outline=[["R", 0, 1000, 1000, 1000, 0, 0]],
        pours=[CopperPour("p1", "GND", 2, "P1", [["R", 20, 980, 960, 960, 0, 0]])],
        vias=[ViaItem("v1", "GND", 490.0, 530.0, 24.0, 12.0),
              ViaItem("v2", "GND", 510.0, 530.0, 24.0, 12.0)],
        tracks=[TrackSegment("fb1", "FB", 1, 650.0, 600.0, 750.0, 600.0, 8.0)],
        components=comps,
    )
    values = {"C1": "10uF", "C2": "22uF", "L1": "18uH", "C3": "100nF"}
    return pcb, values


def _mp1584_candidate() -> PowerModuleCandidate:
    return PowerModuleCandidate(
        designator="U1", model="MP1584EN", module_type="DCDC", topology="BUCK",
        inductor="L1", sw_net="SW", vin_net="12V", vout_net="+5V",
        gnd_net="GND", fb_net="FB",
    )


def _bootstrap(pcb: PcbModel, values: dict[str, str],
               sheet) -> tuple[list, dict]:
    findings, measurements = check_power_module_constraints(
        pcb, _mp1584_candidate(), pcb.components["u1"], sheet,
        values_by_des=values, gnd_names={"GND"},
    )
    boot = next(m for m in measurements if m["kind"] == "bootstrap_cap_present")
    return [f for f in findings if f.code == "DS_BOOTSTRAP_CAP_MISSING"], boot


def _remap(sheet, mapping: dict[str, str]):
    """Return a copy of the first pin_map with pin numbers remapped by role."""
    variant = copy.deepcopy(sheet.pin_maps[0])
    pins = []
    for pin in variant["pins"]:
        new = dict(pin)
        if new["role"] in mapping:
            new["num"] = mapping[new["role"]]
        pins.append(new)
    variant["pins"] = pins
    return variant


class TestBootstrapPinMapSelection(unittest.TestCase):
    def test_selects_variant_consistent_with_board_pinout(self) -> None:
        pcb, values = _mp1584_pcb()
        sheet = copy.deepcopy(STORE.get_for("MP1584EN", "U1"))
        correct = sheet.pin_maps[0]
        # Wrong variant listed first: bootstrap on pin 4 (FB pad), feedback on
        # pin 8 (BST pad). The old "first pin_map that exposes a bootstrap pin"
        # fallback picked it and reported a bogus missing bootstrap cap.
        wrong = _remap(sheet, {"bootstrap": "4", "feedback": "8"})
        wrong["package"] = "WRONG8"
        sheet = dataclasses.replace(sheet, pin_maps=[wrong, correct])
        missing, boot = _bootstrap(pcb, values, sheet)
        self.assertEqual(missing, [])
        self.assertEqual(boot["verdict"], "MEASURED")
        self.assertEqual(boot["measured"]["cap"], "C3")
        self.assertEqual(boot["measured"]["bst_net"], "BST")
        self.assertEqual(boot["measured"]["sw_net"], "SW")

    def test_ambiguous_pin_maps_degrade_to_cannot_judge(self) -> None:
        pcb, values = _mp1584_pcb()
        sheet = copy.deepcopy(STORE.get_for("MP1584EN", "U1"))
        correct = sheet.pin_maps[0]
        # Second variant: bootstrap on pin 2 (EN pad -> EN net), enable on pin
        # 8 (BST pad). Both variants look internally consistent, but they
        # disagree on the bootstrap net, so no variant may be chosen silently.
        other = _remap(sheet, {"bootstrap": "2", "enable": "8"})
        other["package"] = "ALT8"
        sheet = dataclasses.replace(sheet, pin_maps=[correct, other])
        missing, boot = _bootstrap(pcb, values, sheet)
        self.assertEqual(missing, [])
        self.assertEqual(boot["verdict"], "CANNOT_JUDGE")
        self.assertIn("不一致", boot["note"])
        self.assertIn("无法唯一确定封装变体", boot["note"])


if __name__ == "__main__":
    unittest.main()
