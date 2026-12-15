"""FP/FN taxonomy tests for M1-M5 (credibility program Phase 2).

SYNTHETIC labeled cases only: every board here is constructed in code
with known ground truth by construction.  This proves the alert-class
semantics (A deterministic violation / B engineering risk / C suggestion
/ D insufficient information) behave per taxonomy on constructed cases;
it is NOT a Precision/Recall measurement on real boards (no per-finding
human annotation set exists -- see docs/VERIFICATION-LEVELS.md).

Case types per module:
  TN            normal design -> no finding for that module/rule
  TP            definite error -> finding, class per contract
  boundary      at / just-inside / just-outside the threshold
  special       legal-but-unusual design intent -> never A-class error;
                B/C/D or silence-with-D-coverage-notice acceptable
  missing       missing data -> D-class/UNKNOWN, never clean/PASS
  indeterminate cannot be decided from data -> D/NEEDS_REVIEW,
                never a forced verdict

Where current engine behaviour violates the taxonomy expectation the
test is marked @unittest.expectedFailure with a DEF-TAX defect id
(recorded in the Phase 2-3 report) instead of weakening the assertion.
An unexpected success will fail the suite and force the defect record
to be closed deliberately.

Assertions are semantic (alert class / severity / human-review /
fixable), not exact finding counts, except where the count itself is
the taxonomy statement (zero findings for TN).
"""

from __future__ import annotations

import math
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.parser.eprj3_loader import (  # noqa: E402
    ComponentItem,
    CopperPour,
    PadWorld,
    PcbModel,
    SilkscreenItem,
    TrackSegment,
    ViaItem,
)
from layout_polish.selective import collect_findings  # noqa: E402

MM = 1.0 / 0.0254  # 1 mm in mil
OUTLINE = [["R", 0.0, 4000.0, 4000.0, 4000.0, 0, 0]]  # synthetic 4000x4000 mil


def _pad(des: str, num: str, net: str, x: float, y: float) -> PadWorld:
    return PadWorld(f"c_{des}", des, f"c_{des}_p{num}", num, net, 1, x, y, 40.0, 40.0)


def _comp(des, pads, x=1000.0, y=1000.0, silk_xy=None, angle=0.0, font=40.0,
          visible=True, attrs=None) -> ComponentItem:
    silk = None
    if silk_xy is not None:
        silk = SilkscreenItem(f"a_{des}", f"c_{des}", des, 3, silk_xy[0], silk_xy[1],
                              angle, font, 6.0, visible=visible)
    return ComponentItem(f"c_{des}", des, "fp", 1, x, y, 0.0,
                         attrs=attrs or {}, pads=list(pads), silkscreen=silk)


def _board(comps=(), tracks=(), vias=(), pours=(), nets=(), outline=OUTLINE,
           active=(1, 2)) -> PcbModel:
    return PcbModel(
        pcb_path=Path("synthetic-taxonomy.epcb2"), title="synthetic-taxonomy",
        components={c.comp_id: c for c in comps}, tracks=list(tracks),
        vias=list(vias), pours=list(pours), nets=list(nets),
        board_outline=list(outline) if outline else [],
        active_copper_layers=list(active),
    )


def _findings(pcb, module=None):
    out = collect_findings(pcb, None).findings
    return [f for f in out if module is None or f.module == module]


def _rules(pcb, module):
    return {f.rule for f in _findings(pcb, module)}


class _TaxonomyCase(unittest.TestCase):
    def assertNoAClass(self, pcb, module=None):
        bad = [f for f in _findings(pcb, module) if f.alert_class == "A"]
        self.assertEqual(bad, [], f"unexpected A-class: {[(f.module, f.rule) for f in bad]}")

    def assertDClassPresent(self, pcb, rule=None):
        ds = [f for f in _findings(pcb) if f.alert_class == "D"
              and (rule is None or f.rule == rule)]
        self.assertTrue(ds, f"expected D-class {rule or ''}, got "
                            f"{[(f.module, f.rule, f.alert_class) for f in _findings(pcb)]}")
        for f in ds:
            self.assertTrue(f.requires_human_review)
            self.assertFalse(f.fixable)
            self.assertNotEqual(f.severity, "ERROR")


# ---------------------------------------------------------------- M1
class TestM1TaxonomySynthetic(_TaxonomyCase):
    def _silk_board(self, silk_xy=(900.0, 1200.0), **kw):
        u = _comp("U1", [_pad("U1", "1", "SIG", 1000.0, 1000.0)],
                  silk_xy=silk_xy, **kw)
        return _board([u], nets=["SIG"])

    def test_m1_tn_clear_silkscreen_no_finding(self):
        self.assertEqual(_findings(self._silk_board(), "M1"), [])

    def test_m1_tp_silk_on_pad_is_a_class_error(self):
        pcb = self._silk_board(silk_xy=(980.0, 990.0))
        hits = [f for f in _findings(pcb, "M1") if f.rule == "PAD_OVERLAP"]
        self.assertTrue(hits)
        self.assertEqual(hits[0].alert_class, "A")
        self.assertEqual(hits[0].severity, "ERROR")

    def test_m1_boundary_font_size_at_and_below_threshold(self):
        # min font 31.5 mil: at threshold is legal, just below is C-class.
        self.assertNotIn("UNDERSIZED_TEXT", _rules(self._silk_board(font=31.5), "M1"))
        hits = [f for f in _findings(self._silk_board(font=31.4), "M1")
                if f.rule == "UNDERSIZED_TEXT"]
        self.assertTrue(hits)
        self.assertEqual(hits[0].alert_class, "C")
        self.assertNotEqual(hits[0].severity, "ERROR")

    def test_m1_special_180deg_silk_is_legal_not_error(self):
        pcb = self._silk_board(angle=180.0)
        self.assertEqual(_findings(pcb, "M1"), [])
        self.assertNoAClass(pcb)

    def test_m1_special_45deg_silk_is_c_class_suggestion_only(self):
        pcb = self._silk_board(angle=45.0)
        hits = [f for f in _findings(pcb, "M1") if f.rule == "NON_STANDARD_ANGLE"]
        self.assertTrue(hits)
        self.assertEqual(hits[0].alert_class, "C")
        self.assertNoAClass(pcb, "M1")

    def test_m1_missing_no_visible_silk_is_d_class_never_clean(self):
        # Components exist, no silkscreen object at all: M1 did not run.
        u = _comp("U1", [_pad("U1", "1", "SIG", 1000.0, 1000.0)])
        pcb = _board([u], nets=["SIG"])
        self.assertEqual(_findings(pcb, "M1"), [])
        self.assertDClassPresent(pcb, "SILKSCREEN_COVERAGE_UNKNOWN")

    def test_m1_special_hidden_silk_is_d_class_not_a_class(self):
        # Intentionally hidden designators: legal, but coverage is
        # unknown, so D-class human review -- never A, never silent.
        pcb = self._silk_board(visible=False)
        self.assertNoAClass(pcb)
        self.assertDClassPresent(pcb, "SILKSCREEN_COVERAGE_UNKNOWN")

    def test_m1_indeterminate_no_board_outline_is_d_class(self):
        u = _comp("U1", [_pad("U1", "1", "SIG", 1000.0, 1000.0)],
                  silk_xy=(3900.0, 3900.0))
        pcb = _board([u], nets=["SIG"], outline=None)
        self.assertNotIn("OUT_OF_BOARD", _rules(pcb, "M1"))
        self.assertDClassPresent(pcb, "BOARD_OUTLINE_UNKNOWN")


# ---------------------------------------------------------------- M2
class TestM2TaxonomySynthetic(_TaxonomyCase):
    def _corner(self, theta_deg, net="SIG_A"):
        vx, vy, length = 2000.0, 2000.0, 1000.0
        rad = math.radians(theta_deg)
        tracks = [
            TrackSegment("a", net, 1, vx, vy, vx + length, vy, 10.0),
            TrackSegment("b", net, 1, vx, vy,
                         vx + length * math.cos(rad), vy + length * math.sin(rad), 10.0),
        ]
        return _board(tracks=tracks, nets=[net])

    def test_m2_tn_135deg_and_straight_no_finding(self):
        self.assertEqual(_findings(self._corner(135.0), "M2"), [])
        self.assertEqual(_findings(self._corner(180.0), "M2"), [])

    def test_m2_tp_right_angle_signal_is_not_a_class(self):
        hits = _findings(self._corner(90.0), "M2")
        self.assertTrue(hits)
        self.assertIn(hits[0].alert_class, ("B", "C"))
        self.assertNotEqual(hits[0].severity, "ERROR")

    def test_m2_tp_acute_angle_is_b_class(self):
        hits = [f for f in _findings(self._corner(45.0), "M2")
                if f.rule == "ACUTE_ANGLE"]
        self.assertTrue(hits)
        self.assertEqual(hits[0].alert_class, "B")

    def test_m2_boundary_95_in_96_out_and_82_81_split(self):
        self.assertIn("RIGHT_ANGLE", _rules(self._corner(95.0), "M2"))
        self.assertEqual(_findings(self._corner(96.0), "M2"), [])
        self.assertIn("RIGHT_ANGLE", _rules(self._corner(82.0), "M2"))
        self.assertIn("ACUTE_ANGLE", _rules(self._corner(81.0), "M2"))

    def test_m2_special_corner_on_pad_hub_is_legal(self):
        u = _comp("U1", [_pad("U1", "1", "SIG_A", 2000.0, 2000.0)],
                  x=2000.0, y=2000.0, silk_xy=(1900.0, 2200.0))
        tracks = [TrackSegment("a", "SIG_A", 1, 2000, 2000, 3000, 2000, 10.0),
                  TrackSegment("b", "SIG_A", 1, 2000, 2000, 2000, 3000, 10.0)]
        pcb = _board([u], tracks=tracks, nets=["SIG_A"])
        self.assertEqual(_findings(pcb, "M2"), [])

    def test_m2_special_45deg_fanout_on_diff_net_is_b_not_a(self):
        pcb = self._corner(45.0, net="ETH_TX_P")
        self.assertNoAClass(pcb, "M2")

    def test_m2_indeterminate_branch_acute_not_auto_fixable(self):
        tracks = [TrackSegment("a", "SIG_A", 1, 2000, 2000, 3000, 2000, 10.0),
                  TrackSegment("b", "SIG_A", 1, 2000, 2000, 1000, 2000, 10.0),
                  TrackSegment("c", "SIG_A", 1, 2000, 2000, 2707, 2707, 10.0)]
        pcb = _board(tracks=tracks, nets=["SIG_A"])
        hits = [f for f in _findings(pcb, "M2") if f.rule == "ACUTE_ANGLE"]
        self.assertTrue(hits)
        self.assertTrue(all(not f.fixable for f in hits))
        self.assertNoAClass(pcb, "M2")

    @unittest.expectedFailure
    def test_m2_special_collinear_overlap_is_not_a_bend_DEF_TAX_01(self):
        """DEF-TAX-01: overlapping collinear segments (0 deg) are duplicate/
        overlap geometry, not an acid-trap bend; corpus boards show these
        as ACUTE_ANGLE B-class noise. Expectation: no ACUTE_ANGLE."""
        tracks = [TrackSegment("a", "SIG_A", 1, 2000, 2000, 3000, 2000, 10.0),
                  TrackSegment("b", "SIG_A", 1, 2000, 2000, 2500, 2000, 10.0)]
        pcb = _board(tracks=tracks, nets=["SIG_A"])
        self.assertNotIn("ACUTE_ANGLE", _rules(pcb, "M2"))

    @unittest.expectedFailure
    def test_m2_missing_empty_net_tracks_surface_d_class_DEF_TAX_02(self):
        """DEF-TAX-02: tracks with empty net_name are silently skipped by
        M2; missing net data must surface as D-class, never silent."""
        tracks = [TrackSegment("a", "", 1, 1000, 1000, 2000, 1000, 10.0),
                  TrackSegment("b", "", 1, 2000, 1000, 2000, 2000, 10.0)]
        pcb = _board(tracks=tracks, nets=[])
        self.assertDClassPresent(pcb)


# ---------------------------------------------------------------- M3
class TestM3TaxonomySynthetic(_TaxonomyCase):
    def _power_board(self, cap_x_mm=10.0, ic_x_mm=12.5, net="+3V3",
                     cap=True, cap_attrs=None, gnd_via_dy_mm=1.0, tracks=True):
        comps = [
            _comp("J1", [_pad("J1", "1", net, 0.0, 0.0),
                         _pad("J1", "2", "GND", 0.0, -5 * MM)],
                  x=0.0, y=0.0, silk_xy=(-100.0, 150.0)),
            _comp("U1", [_pad("U1", "1", net, ic_x_mm * MM, 0.0),
                         _pad("U1", "2", "GND", ic_x_mm * MM, -4 * MM),
                         _pad("U1", "3", "SIG1", ic_x_mm * MM, -6 * MM),
                         _pad("U1", "4", "SIG2", ic_x_mm * MM, -8 * MM)],
                  x=ic_x_mm * MM, y=0.0, silk_xy=(ic_x_mm * MM - 100, 150.0)),
        ]
        vias = []
        if cap:
            comps.append(_comp(
                "C1", [_pad("C1", "1", net, cap_x_mm * MM, 0.0),
                       _pad("C1", "2", "GND", cap_x_mm * MM, -1.5 * MM)],
                x=cap_x_mm * MM, y=0.0, silk_xy=(cap_x_mm * MM - 100, 150.0),
                attrs=cap_attrs))
            if gnd_via_dy_mm is not None:
                vias.append(ViaItem("vg1", "GND", cap_x_mm * MM,
                                    (-1.5 - gnd_via_dy_mm) * MM, 24.0, 12.0))
        tr = [TrackSegment("t1", net, 1, 0.0, 0.0, ic_x_mm * MM, 0.0, 12.0)] \
            if tracks else []
        return _board(comps, tracks=tr, vias=vias,
                      nets=[net, "GND", "SIG1", "SIG2"])

    def test_m3_tn_close_cap_good_order_no_finding(self):
        self.assertEqual(_findings(self._power_board(), "M3"), [])

    def test_m3_tp_missing_cap_is_b_class_human_review_not_a(self):
        hits = [f for f in _findings(self._power_board(cap=False), "M3")
                if f.rule == "MISSING_CAP"]
        self.assertTrue(hits)
        self.assertEqual(hits[0].alert_class, "B")
        self.assertTrue(hits[0].requires_human_review)
        self.assertNotEqual(hits[0].severity, "ERROR")

    def test_m3_tp_unrouted_power_pin_is_a_class(self):
        hits = [f for f in _findings(self._power_board(tracks=False), "M3")
                if f.rule == "UNROUTED"]
        self.assertTrue(hits)
        self.assertEqual(hits[0].alert_class, "A")

    def test_m3_boundary_cap_distance_just_inside_and_at_threshold(self):
        # max_decouple_mm = 5.0; distance is cap-pad to IC-pin.
        inside = self._power_board(cap_x_mm=12.5 - 4.99)
        self.assertNotIn("TOO_FAR", _rules(inside, "M3"))
        at = self._power_board(cap_x_mm=12.5 - 5.0)
        hits = [f for f in _findings(at, "M3") if f.rule == "TOO_FAR"]
        self.assertTrue(hits, "at-threshold (>= 5.0mm) must report TOO_FAR")
        self.assertEqual(hits[0].alert_class, "B")

    def test_m3_boundary_gnd_via_distance(self):
        inside = self._power_board(gnd_via_dy_mm=2.99)
        self.assertNotIn("GND_VIA_TOO_FAR", _rules(inside, "M3"))
        at = self._power_board(gnd_via_dy_mm=3.0)
        self.assertIn("GND_VIA_TOO_FAR", _rules(at, "M3"))

    def test_m3_special_dnp_cap_is_not_decoupling_evidence(self):
        # Only cap is DNP (value carries the token): must not count as
        # decoupling; MISSING_CAP B-class and/or recognition D-class.
        pcb = self._power_board(cap_attrs={"Value": "100nF DNP"})
        self.assertNoAClass(pcb, "M3")
        self.assertTrue(
            "MISSING_CAP" in _rules(pcb, "M3")
            or any(f.alert_class == "D" for f in _findings(pcb)),
            [(f.module, f.rule, f.alert_class) for f in _findings(pcb)])

    def test_m3_missing_unrecognized_power_net_is_d_class(self):
        # +1V1 is not matched by the power-net heuristic: M3 must not
        # silently pass; recognition D-class must surface.
        pcb = self._power_board(net="+1V1")
        self.assertEqual(_findings(pcb, "M3"), [])
        self.assertDClassPresent(pcb, "UNRECOGNIZED_OBJECT")

    @unittest.expectedFailure
    def test_m3_indeterminate_ic_pin_empty_net_surfaces_d_DEF_TAX_05(self):
        """DEF-TAX-05: an IC pin with empty net may be intentional NC or
        missing data; the engine cannot distinguish, so a D-class notice
        is expected instead of silence."""
        u = _comp("U1", [_pad("U1", "1", "", 1000.0, 1000.0),
                         _pad("U1", "2", "GND", 1100.0, 1000.0),
                         _pad("U1", "3", "SIG1", 1200.0, 1000.0),
                         _pad("U1", "4", "SIG2", 1300.0, 1000.0)],
                  silk_xy=(900.0, 1200.0))
        pcb = _board([u], nets=["GND", "SIG1", "SIG2"])
        self.assertDClassPresent(pcb)


# ---------------------------------------------------------------- M4
class TestM4TaxonomySynthetic(_TaxonomyCase):
    def _pair_board(self, pos_mm=20.0, neg_mm=20.0,
                    pos="ETH_TX_P", neg="ETH_TX_N", copper=True):
        tracks = []
        if copper:
            tracks = [TrackSegment("p", pos, 1, 0.0, 0.0, pos_mm * MM, 0.0, 8.0),
                      TrackSegment("n", neg, 1, 0.0, 80.0, neg_mm * MM, 80.0, 8.0)]
        return _board(tracks=tracks, nets=[pos, neg])

    def test_m4_tn_equal_length_no_finding(self):
        # Equal length: no skew finding. (Coupling REVIEW is a separate
        # rule since Phase 3 stopped dropping coupling conclusions.)
        hits = [f for f in _findings(self._pair_board(), "M4")
                if f.rule == "SKEW_OR_COUPLING"]
        self.assertEqual(hits, [])

    def test_m4_tp_large_skew_is_b_class(self):
        hits = [f for f in _findings(self._pair_board(neg_mm=10.0), "M4")
                if f.rule == "SKEW_OR_COUPLING"]
        self.assertTrue(hits)
        self.assertEqual(hits[0].alert_class, "B")
        self.assertNotEqual(hits[0].severity, "ERROR")

    def test_m4_tp_one_side_unrouted_is_a_class(self):
        pcb = self._pair_board()
        pcb.tracks = pcb.tracks[:1]
        hits = [f for f in _findings(pcb, "M4") if f.rule == "UNROUTED"]
        self.assertTrue(hits)
        self.assertEqual(hits[0].alert_class, "A")

    def test_m4_boundary_skew_at_threshold_ok_just_outside_warns(self):
        # ETH/HIGH_SPEED threshold 2.0mm; skew == threshold is OK.
        self.assertEqual([f for f in _findings(self._pair_board(neg_mm=18.0), "M4")
                          if f.rule == "SKEW_OR_COUPLING"], [])
        hits = _findings(self._pair_board(neg_mm=17.99), "M4")
        self.assertTrue(any(f.rule == "SKEW_OR_COUPLING" for f in hits))

    def test_m4_special_can_skew_within_protocol_threshold_ok(self):
        # 5mm skew would fail ETH but is legal for CAN (10mm threshold):
        # protocol-aware threshold must not produce a B-class finding.
        pcb = self._pair_board(neg_mm=15.0, pos="CAN_H", neg="CAN_L")
        self.assertEqual([f for f in _findings(pcb, "M4")
                          if f.rule == "SKEW_OR_COUPLING"], [])

    def test_m4_missing_lone_diff_named_net_surfaces_d_DEF_TAX_03(self):
        """DEF-TAX-03 fixed Phase 3: lone diff-named net surfaces D-class
        ORPHAN_DIFF_NET (UNKNOWN), never a confirmed pair."""
        pcb = _board(tracks=[TrackSegment("p", "ETH_TX_P", 1, 0, 0, 20 * MM, 0, 8.0)],
                     nets=["ETH_TX_P"])
        self.assertDClassPresent(pcb)

    def test_m4_indeterminate_no_copper_at_all_is_not_clean(self):
        # Pair declared, zero copper anywhere: whatever the verdict, the
        # board must not read as clean -- D-class coverage notice present.
        pcb = self._pair_board(copper=False)
        self.assertDClassPresent(pcb, "NO_AUDITABLE_OBJECTS")

    @unittest.expectedFailure
    def test_m4_indeterminate_no_a_class_on_empty_board_DEF_TAX_04(self):
        """DEF-TAX-04: with no auditable objects at all, an A-class
        UNROUTED verdict is a forced verdict on missing data."""
        pcb = self._pair_board(copper=False)
        self.assertNoAClass(pcb, "M4")


# ---------------------------------------------------------------- M5
def _pour(net, layer=2):
    ring = [(0.0, 0.0), (4000.0, 0.0), (4000.0, 4000.0), (0.0, 4000.0)]
    return CopperPour(f"p_{net}_{layer}", net, layer, net,
                      [["R", 0.0, 4000.0, 4000.0, 4000.0, 0, 0]],
                      filled_regions=[(ring, [])])


class TestM5TaxonomySynthetic(_TaxonomyCase):
    def _ic(self, des, gnd_net, x=1000.0):
        return _comp(des, [_pad(des, "1", "+3V3", x, 1000.0),
                           _pad(des, "2", gnd_net, x + 100, 1000.0),
                           _pad(des, "3", "SIG1", x + 200, 1000.0),
                           _pad(des, "4", "SIG2", x + 300, 1000.0)],
                     x=x, silk_xy=(x - 100, 1200.0))

    def test_m5_tn_unified_ground_pour_no_m5_finding(self):
        pcb = _board([self._ic("U1", "GND")], pours=[_pour("GND")],
                     nets=["+3V3", "GND", "SIG1", "SIG2"])
        self.assertEqual(_findings(pcb, "M5"), [])

    def test_m5_tp_no_ground_pour_is_b_class(self):
        pcb = _board([self._ic("U1", "GND")],
                     nets=["+3V3", "GND", "SIG1", "SIG2"])
        hits = [f for f in _findings(pcb, "M5") if f.rule == "NO_GROUND_POUR"]
        self.assertTrue(hits)
        self.assertEqual(hits[0].alert_class, "B")

    def test_m5_tp_unbridged_agnd_dgnd_is_b_human_review_not_a(self):
        pcb = _board([self._ic("U1", "AGND"), self._ic("U2", "DGND", x=2000.0)],
                     pours=[_pour("AGND"), _pour("DGND", layer=1)],
                     nets=["+3V3", "AGND", "DGND", "SIG1", "SIG2"])
        hits = [f for f in _findings(pcb, "M5")
                if f.rule == "MISSING_SINGLE_POINT_BRIDGE"]
        self.assertTrue(hits)
        self.assertEqual(hits[0].alert_class, "B")
        self.assertTrue(hits[0].requires_human_review)
        self.assertNotEqual(hits[0].severity, "ERROR")

    def test_m5_boundary_two_bridges_separation(self):
        # Multiple bridges only flag when separation > 10mm.
        def board(dx_mil):
            comps = [self._ic("U1", "AGND"), self._ic("U2", "DGND", x=2000.0),
                     _comp("R1", [_pad("R1", "1", "AGND", 1000.0, 2000.0),
                                  _pad("R1", "2", "DGND", 1100.0, 2000.0)],
                           x=1000.0, y=2000.0, silk_xy=(900.0, 2200.0)),
                     _comp("R2", [_pad("R2", "1", "AGND", 1000.0 + dx_mil, 2000.0),
                                  _pad("R2", "2", "DGND", 1100.0 + dx_mil, 2000.0)],
                           x=1000.0 + dx_mil, y=2000.0,
                           silk_xy=(900.0 + dx_mil, 2200.0))]
            return _board(comps, pours=[_pour("AGND"), _pour("DGND", layer=1)],
                          nets=["+3V3", "AGND", "DGND", "SIG1", "SIG2"])
        self.assertNotIn("MULTIPLE_GROUND_BRIDGES", _rules(board(390.0), "M5"))
        hits = [f for f in _findings(board(400.0), "M5")
                if f.rule == "MULTIPLE_GROUND_BRIDGES"]
        self.assertTrue(hits)
        self.assertEqual(hits[0].alert_class, "B")

    def test_m5_special_isolated_ground_unbridged_is_d_class(self):
        # Legal isolation: never A, never a bridge instruction; D-class.
        pcb = _board([self._ic("U1", "GND"), self._ic("U2", "ISO_GND", x=2000.0)],
                     pours=[_pour("GND"), _pour("ISO_GND", layer=1)],
                     nets=["+3V3", "GND", "ISO_GND", "SIG1", "SIG2"])
        self.assertNoAClass(pcb, "M5")
        self.assertDClassPresent(pcb, "GROUND_ISOLATION_INTENT_UNKNOWN")

    def test_m5_missing_no_ground_net_at_all_not_clean(self):
        tracks = [TrackSegment("a", "SIG_A", 1, 0, 0, 1000, 0, 10.0)]
        pcb = _board(tracks=tracks, nets=["SIG_A"])
        self.assertIn("NO_GROUND_POUR", _rules(pcb, "M5"))

    def test_m5_missing_unknown_ground_name_surfaces_d(self):
        pcb = _board([self._ic("U1", "EARTH")],
                     nets=["+3V3", "EARTH", "SIG1", "SIG2"])
        self.assertDClassPresent(pcb, "UNRECOGNIZED_OBJECT")
        self.assertNoAClass(pcb, "M5")

    def test_m5_indeterminate_keepout_makes_bridge_intent_unknown(self):
        from layout_polish.parser.eprj3_loader import CopperKeepout
        pcb = _board([self._ic("U1", "AGND"), self._ic("U2", "DGND", x=2000.0)],
                     pours=[_pour("AGND"), _pour("DGND", layer=1)],
                     nets=["+3V3", "AGND", "DGND", "SIG1", "SIG2"])
        pcb.keepout_regions = [CopperKeepout(
            "ko1", 1, ["copper"], [["R", 1500.0, 4000.0, 100.0, 4000.0, 0, 0]])]
        self.assertDClassPresent(pcb, "GROUND_ISOLATION_INTENT_UNKNOWN")
        self.assertNotIn("MISSING_SINGLE_POINT_BRIDGE", _rules(pcb, "M5"))


# ------------------------------------------------------- cross-cutting
class TestCoverageHonestySynthetic(_TaxonomyCase):
    def test_empty_board_is_d_class_never_clean(self):
        pcb = _board(outline=None, active=())
        hits = _findings(pcb)
        self.assertTrue(hits, "empty board must not return zero findings")
        self.assertDClassPresent(pcb, "NO_AUDITABLE_OBJECTS")
        self.assertNoAClass(pcb)

    def test_d_class_findings_are_never_fixable_or_error(self):
        boards = [
            _board(outline=None, active=()),
            _board([_comp("U1", [_pad("U1", "1", "SIG", 1000.0, 1000.0)])],
                   nets=["SIG"]),
        ]
        for pcb in boards:
            for f in _findings(pcb):
                if f.alert_class == "D":
                    self.assertFalse(f.fixable)
                    self.assertNotEqual(f.severity, "ERROR")
                    self.assertTrue(f.requires_human_review)


if __name__ == "__main__":
    unittest.main()
