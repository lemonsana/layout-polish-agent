"""Phase 2 optimizer-layer regression tests.

Covers four hardening fixes, all with synthetic fixtures (no external lceda-pro/network):

1. Silkscreen solver finalization: reverting an earlier item to its original footprint must
   re-validate every other placed item (cascade), so the reported result never introduces a
   new overlap between a changed candidate and a reverted/original item.
2. GND-via fanout board containment: via candidates and the pad->via fanout segment must stay
   strictly inside the board outline (including concave outlines) and clear all cutouts; an
   unusable/missing outline degrades to "no candidate" instead of placing free-floating vias.
3. Candidate search radius: `generate_candidates` / `expand_conflict_free_candidate` must obey
   `cfg.max_search_radius_mil` with no hidden 600 mil floor.
4. Geometry: `pour_path_area` / `point_in_pour` honor hole rings (even-odd nesting), and the
   rotated-rectangle decoder keeps EasyEDA's top-left-anchored 180/270 degree rotation contract.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.optimizers.geometry2d import (
    aabb_intersects_aabb,
    aabb_overlap_area,
    decode_outline_polygons,
    point_in_pour,
    pour_path_area,
)
from layout_polish.optimizers.gnd_vias import _ViaObstacleIndex, _find_best_via_candidate
from layout_polish.optimizers.silkscreen_candidates import (
    SilkCandidate,
    SilkscreenSolverConfig,
    expand_conflict_free_candidate,
    generate_candidates,
)
from layout_polish.optimizers.silkscreen_grid import SilkscreenObstacleMap
from layout_polish.optimizers.silkscreen_solver import (
    _finalize_layer_placements,
    _is_candidate_active,
    solve_silkscreen_layout,
)
from layout_polish.parser.eprj3_loader import (
    ComponentItem,
    PadWorld,
    PcbModel,
    SilkscreenItem,
)

MARGIN = 2.0


def _silk_item(
    designator: str,
    x: float,
    y: float,
    *,
    comp_id: str | None = None,
    angle: float = 0.0,
    font_size: float = 20.0,
    stroke_width: float = 3.0,
) -> SilkscreenItem:
    cid = comp_id or f"c_{designator}"
    return SilkscreenItem(
        attr_id=f"{cid}e1",
        component_id=cid,
        designator=designator,
        layer_id=3,
        x=x,
        y=y,
        angle=angle,
        font_size=font_size,
        stroke_width=stroke_width,
        visible=True,
    )


def _dummy_comp(item: SilkscreenItem) -> ComponentItem:
    return ComponentItem(
        comp_id=item.component_id,
        designator=item.designator,
        footprint_uuid="fp_syn",
        layer_id=1,
        x=item.x,
        y=item.y,
        angle=0.0,
    )


def _cand(x: float, y: float, box: tuple[float, float, float, float]) -> SilkCandidate:
    return SilkCandidate(
        x=x,
        y=y,
        angle=0.0,
        font_size=20.0,
        stroke_width=3.0,
        box=box,
        unary_cost=0.0,
        is_original=False,
    )


def _effective_box(item: SilkscreenItem, cand: SilkCandidate | None) -> tuple[float, float, float, float]:
    if cand is not None and _is_candidate_active(item, cand):
        return cand.box
    return item.approx_bbox()


def _pair_overlaps(boxes: list[tuple[float, float, float, float]], margin: float) -> list[tuple[int, int]]:
    return [
        (i, j)
        for i in range(len(boxes))
        for j in range(i + 1, len(boxes))
        if aabb_intersects_aabb(boxes[i], boxes[j], margin)
    ]


class TestSilkscreenFinalizationCascade(unittest.TestCase):
    """Item finalization must re-check all survivors after a conflicting candidate is undone."""

    def _entries(self, items: list[SilkscreenItem]) -> list[tuple[SilkscreenItem, ComponentItem, list[SilkCandidate], bool]]:
        return [(it, _dummy_comp(it), [], False) for it in items]

    def test_reverting_earlier_items_reverts_later_item_that_relied_on_their_new_pose(self) -> None:
        # A and B both move to overlapping candidates; C moves onto A's ORIGINAL footprint.
        # Old logic only reverted the initially conflicting pair (A, B), then kept C on A's
        # original location -> A (back at origin) and C (changed) overlap in the output.
        item_a = _silk_item("A", 100.0, 100.0)
        item_b = _silk_item("B", 400.0, 100.0)
        item_c = _silk_item("C", 700.0, 100.0)
        item_d = _silk_item("D", 1000.0, 100.0)
        items = [item_a, item_b, item_c, item_d]

        cand_a = _cand(2000.0, 100.0, (2000.0, 100.0, 2020.0, 120.0))
        cand_b = _cand(2500.0, 100.0, (2010.0, 100.0, 2030.0, 120.0))
        cand_c = _cand(1200.0, 100.0, item_a.approx_bbox())
        cand_d = _cand(3000.0, 500.0, (3000.0, 500.0, 3020.0, 520.0))
        # Precondition: if C's candidate were kept, it would collide with A's original pose.
        self.assertTrue(aabb_intersects_aabb(cand_c.box, item_a.approx_bbox(), MARGIN))

        placements, reverted, residual = _finalize_layer_placements(
            self._entries(items),
            [cand_a, cand_b, cand_c, cand_d],
            [],
            MARGIN,
        )

        self.assertEqual(reverted, {0, 1, 2})
        self.assertIsNone(placements[0])
        self.assertIsNone(placements[1])
        self.assertIsNone(placements[2])
        self.assertIs(placements[3], cand_d)
        self.assertEqual(residual, 0)

        final_boxes = [_effective_box(it, cand) for it, cand in zip(items, placements)]
        self.assertEqual(_pair_overlaps(final_boxes, MARGIN), [])

    def test_clean_candidates_survive_when_reverted_originals_do_not_conflict(self) -> None:
        item_a = _silk_item("A", 100.0, 100.0)
        item_b = _silk_item("B", 400.0, 100.0)
        cand_a = _cand(2000.0, 100.0, (2000.0, 100.0, 2020.0, 120.0))
        cand_b = _cand(2500.0, 100.0, (2500.0, 100.0, 2520.0, 120.0))

        placements, reverted, residual = _finalize_layer_placements(
            self._entries([item_a, item_b]),
            [cand_a, cand_b],
            [],
            MARGIN,
        )
        self.assertEqual(reverted, set())
        self.assertIs(placements[0], cand_a)
        self.assertIs(placements[1], cand_b)
        self.assertEqual(residual, 0)

    def test_residual_counts_only_overlaps_between_items_left_at_originals(self) -> None:
        # A and B originals already overlap; their only candidates also overlap -> both revert.
        item_a = _silk_item("A", 100.0, 100.0)
        item_b = _silk_item("B", 100.0, 100.0)
        cand_a = _cand(2000.0, 100.0, (2000.0, 100.0, 2020.0, 120.0))
        cand_b = _cand(2500.0, 100.0, (2010.0, 100.0, 2030.0, 120.0))

        placements, reverted, residual = _finalize_layer_placements(
            self._entries([item_a, item_b]),
            [cand_a, cand_b],
            [],
            MARGIN,
        )
        self.assertEqual(reverted, {0, 1})
        self.assertEqual(placements, [None, None])
        self.assertEqual(residual, 1)

        # Same pre-existing overlap, but non-overlapping candidates: both changes survive and
        # the residual drops to zero because both items moved away from their originals.
        cand_a2 = _cand(2000.0, 100.0, (2000.0, 100.0, 2020.0, 120.0))
        cand_b2 = _cand(2500.0, 100.0, (2500.0, 100.0, 2520.0, 120.0))
        placements, reverted, residual = _finalize_layer_placements(
            self._entries([item_a, item_b]),
            [cand_a2, cand_b2],
            [],
            MARGIN,
        )
        self.assertEqual(reverted, set())
        self.assertEqual(residual, 0)
        self.assertEqual(_pair_overlaps([c.box for c in placements if c is not None], MARGIN), [])

    def test_in_place_original_candidate_keeps_original_footprint_during_validation(self) -> None:
        # A's chosen candidate is the unchanged original pose; B moves onto A's original spot.
        item_a = _silk_item("A", 100.0, 100.0)
        item_b = _silk_item("B", 400.0, 100.0)
        cand_a_orig = SilkCandidate(
            x=item_a.x,
            y=item_a.y,
            angle=item_a.angle,
            font_size=item_a.font_size,
            stroke_width=item_a.stroke_width,
            box=item_a.approx_bbox(),
            unary_cost=0.0,
            is_original=True,
        )
        cand_b = _cand(1200.0, 100.0, item_a.approx_bbox())

        placements, reverted, residual = _finalize_layer_placements(
            self._entries([item_a, item_b]),
            [cand_a_orig, cand_b],
            [],
            MARGIN,
        )
        self.assertEqual(reverted, {1})
        self.assertIs(placements[0], cand_a_orig)
        self.assertIsNone(placements[1])
        self.assertEqual(residual, 0)
        final_boxes = [_effective_box(it, cand) for it, cand in zip([item_a, item_b], placements)]
        self.assertEqual(_pair_overlaps(final_boxes, MARGIN), [])

    def test_solver_outcomes_on_dense_cluster_are_collision_free(self) -> None:
        specs = [
            ("c1", "C1", 180.0, 160.0),
            ("c2", "C2", 240.0, 160.0),
            ("c3", "C3", 300.0, 160.0),
            ("c4", "C4", 180.0, 230.0),
            ("c5", "C5", 240.0, 230.0),
            ("c6", "C6", 300.0, 230.0),
        ]
        comps: dict[str, ComponentItem] = {}
        for comp_id, des, x, y in specs:
            pads = [
                PadWorld(comp_id, des, f"{comp_id}_p1", "1", "N1", 1, x - 18.0, y, 18.0, 24.0, False, 0.0),
                PadWorld(comp_id, des, f"{comp_id}_p2", "2", "N2", 1, x + 18.0, y, 18.0, 24.0, False, 0.0),
            ]
            silk = SilkscreenItem(
                attr_id=f"{comp_id}e1",
                component_id=comp_id,
                designator=des,
                layer_id=3,
                x=x,
                y=y,
                angle=0.0,
                font_size=45.0,
                stroke_width=6.0,
                visible=True,
            )
            comps[comp_id] = ComponentItem(
                comp_id=comp_id,
                designator=des,
                footprint_uuid="fp_syn",
                layer_id=1,
                x=x,
                y=y,
                angle=0.0,
                pads=pads,
                silkscreen=silk,
            )
        pcb = PcbModel(
            pcb_path=Path("synthetic_cluster.epcb2"),
            title="synthetic_cluster",
            components=comps,
            board_outline=[["R", 0.0, 520.0, 700.0, 520.0, 0.0, 0.0]],
        )
        cfg = SilkscreenSolverConfig(seed=7, sa_iterations=600, max_search_radius_mil=260.0)
        obs_map = SilkscreenObstacleMap(pcb)
        movable = [(comp.silkscreen, comp) for comp in pcb.components.values() if comp.silkscreen is not None]
        result = solve_silkscreen_layout(movable, obs_map, cfg)

        self.assertEqual(len(result.outcomes), len(movable))
        effective: list[tuple[float, float, float, float]] = []
        for outcome in result.outcomes:
            if outcome.skip_reason_code:
                self.assertIsNone(outcome.chosen, msg=outcome.skip_reason_code)
                self.assertFalse(outcome.changed)
            if outcome.changed:
                self.assertIsNotNone(outcome.chosen)
                assert outcome.chosen is not None
                effective.append(outcome.chosen.box)
            else:
                effective.append(outcome.item.approx_bbox())

        # Every changed placement must be collision-free against every other final footprint
        # (including items that stayed at or reverted to their original pose).
        for i, outcome in enumerate(result.outcomes):
            if not outcome.changed or outcome.chosen is None:
                continue
            for j, other_box in enumerate(effective):
                if i == j:
                    continue
                self.assertFalse(
                    aabb_intersects_aabb(outcome.chosen.box, other_box, cfg.silk_margin_mil),
                    msg=f"changed {outcome.item.designator} overlaps final footprint #{j}",
                )

        self.assertEqual(result.residual_silk_conflicts, len(_pair_overlaps(effective, cfg.silk_margin_mil)))
        self.assertGreaterEqual(sum(1 for o in result.outcomes if o.changed), 1)


def _gnd_comp(comp_id: str, designator: str, x: float, y: float, pad: PadWorld) -> ComponentItem:
    return ComponentItem(
        comp_id=comp_id,
        designator=designator,
        footprint_uuid="fp_syn",
        layer_id=1,
        x=x,
        y=y,
        angle=0.0,
        pads=[pad],
    )


def _gnd_pad(comp_id: str, designator: str, x: float, y: float, *, width: float = 20.0, height: float = 20.0) -> PadWorld:
    return PadWorld(comp_id, designator, f"{comp_id}_p1", "1", "GND", 1, x, y, width, height, False, 0.0)


def _pcb(
    comps: list[ComponentItem],
    board_outline: list[object],
    board_cutouts: list[object] | None = None,
) -> PcbModel:
    return PcbModel(
        pcb_path=Path("synthetic_gnd.epcb2"),
        title="synthetic_gnd",
        components={c.comp_id: c for c in comps},
        board_outline=board_outline,
        board_cutouts=list(board_cutouts or []),
    )


class TestGndViaBoardContainment(unittest.TestCase):
    """Via placement and pad->via fanout must stay inside the board and outside cutouts."""

    def test_missing_outline_is_unusable_and_places_no_via(self) -> None:
        pad = _gnd_pad("c1", "C1", 200.0, 200.0)
        comp = _gnd_comp("c1", "C1", 200.0, 200.0, pad)
        pcb = _pcb([comp], board_outline=[])
        obs = _ViaObstacleIndex(pcb)

        self.assertFalse(obs._inside_board(200.0, 200.0, 15.0))
        self.assertFalse(obs._segment_inside_board(200.0, 200.0, 260.0, 200.0, 20.0))
        cand = _find_best_via_candidate(
            comp,
            pad,
            obs,
            via_radius=12.0,
            fanout_width=12.0,
            min_clearance=6.0,
            board_margin=15.0,
            max_offset_mil=120.0,
        )
        self.assertIsNone(cand)

    def test_fanout_crossing_cutout_is_rejected_even_when_both_endpoints_are_inside(self) -> None:
        # Narrow strip board y in [120, 180] with a vertical slot x in [80, 100] and a GND pad
        # at (45, 150).  Only the far-right via at (135, 150) has enough barrel/edge clearance;
        # the pad->via fanout would cross the slot.  The old endpoint-only check accepted it.
        pad = _gnd_pad("c1", "C1", 45.0, 150.0)
        comp = _gnd_comp("c1", "C1", 45.0, 150.0, pad)
        pcb = _pcb(
            [comp],
            board_outline=[["R", 0.0, 180.0, 300.0, 60.0, 0.0, 0.0]],
            board_cutouts=[["R", 80.0, 178.0, 20.0, 56.0, 0.0, 0.0]],
        )
        obs = _ViaObstacleIndex(pcb)

        # Both endpoints themselves are inside the board and clear of the cutout...
        self.assertTrue(obs._inside_board(45.0, 150.0, 27.0))
        self.assertTrue(obs._inside_board(135.0, 150.0, 27.0))
        # ...but the fanout segment between them crosses the cutout.
        self.assertFalse(obs._segment_inside_board(45.0, 150.0, 135.0, 150.0, 21.0))
        self.assertFalse(obs.is_via_and_fanout_safe(pad, 135.0, 150.0, 12.0, 12.0, 6.0, 15.0))

        cand = _find_best_via_candidate(
            comp,
            pad,
            obs,
            via_radius=12.0,
            fanout_width=12.0,
            min_clearance=6.0,
            board_margin=15.0,
            max_offset_mil=120.0,
        )
        self.assertIsNone(cand)

    def test_concave_outline_rejects_fanout_that_leaves_board_between_its_endpoints(self) -> None:
        # U-shaped board: left arm x in [0, 100], right arm x in [300, 400], bottom bar y < 150.
        # Pad at (60, 250) and via at (340, 250) are both inside the arms, but the straight
        # fanout crosses the notch (outside the board), so it must be rejected.
        u_path = [
            "M", 0.0, 0.0,
            "L", 400.0, 0.0,
            400.0, 400.0,
            300.0, 400.0,
            300.0, 150.0,
            100.0, 150.0,
            100.0, 400.0,
            0.0, 400.0,
        ]
        pad = _gnd_pad("c1", "C1", 60.0, 250.0)
        comp = _gnd_comp("c1", "C1", 60.0, 250.0, pad)
        pcb = _pcb([comp], board_outline=[u_path])
        obs = _ViaObstacleIndex(pcb)

        self.assertTrue(obs._inside_board(60.0, 250.0, 27.0))
        self.assertTrue(obs._inside_board(340.0, 250.0, 27.0))
        self.assertFalse(obs._segment_inside_board(60.0, 250.0, 340.0, 250.0, 21.0))
        self.assertFalse(obs.is_via_and_fanout_safe(pad, 340.0, 250.0, 12.0, 12.0, 6.0, 15.0))

        # A short fanout that stays inside the left arm remains valid.
        self.assertTrue(obs._segment_inside_board(60.0, 250.0, 60.0, 300.0, 21.0))
        self.assertTrue(obs.is_via_and_fanout_safe(pad, 60.0, 300.0, 12.0, 12.0, 6.0, 15.0))


class TestCandidateSearchRadius(unittest.TestCase):
    """Candidate search must honor cfg.max_search_radius_mil (no hidden 600 mil floor)."""

    def _pcb_with_center_pad(self) -> PcbModel:
        # Large 400x400 copper pad centered at (700, 700) blocks every pose within ~200 mil of
        # the component, while the 1600x1600 board leaves plenty of free space farther away.
        big_pad = PadWorld("big", "BIG", "big_p1", "1", "X", 1, 700.0, 700.0, 400.0, 400.0, False, 0.0)
        big_comp = ComponentItem(
            comp_id="big",
            designator="BIG",
            footprint_uuid="fp_big",
            layer_id=1,
            x=700.0,
            y=700.0,
            angle=0.0,
            pads=[big_pad],
        )
        c1 = ComponentItem(
            comp_id="c1",
            designator="C1",
            footprint_uuid="fp_syn",
            layer_id=1,
            x=700.0,
            y=700.0,
            angle=0.0,
            silkscreen=SilkscreenItem(
                attr_id="c1e1",
                component_id="c1",
                designator="C1",
                layer_id=3,
                x=700.0,
                y=700.0,
                angle=0.0,
                font_size=45.0,
                stroke_width=6.0,
                visible=True,
            ),
        )
        return PcbModel(
            pcb_path=Path("synthetic_radius.epcb2"),
            title="synthetic_radius",
            components={"big": big_comp, "c1": c1},
            board_outline=[["R", 0.0, 1600.0, 1600.0, 1600.0, 0.0, 0.0]],
        )

    def test_generate_candidates_does_not_scan_beyond_configured_radius(self) -> None:
        pcb = self._pcb_with_center_pad()
        comp = pcb.components["c1"]
        item = comp.silkscreen
        assert item is not None
        obs_map = SilkscreenObstacleMap(pcb)

        tight = SilkscreenSolverConfig(max_search_radius_mil=60.0)
        cands, _ = generate_candidates(item, comp, obs_map, tight, preferred_angle=0.0)
        # Old code used max(cfg.max_search_radius_mil, 600.0) for its far fallback grid and
        # returned candidates ~300+ mil away from the component; with the configured radius
        # there is no valid slot within 60 mil and generation must return nothing.
        self.assertEqual(cands, [])

        wide = SilkscreenSolverConfig(max_search_radius_mil=300.0)
        cands, _ = generate_candidates(item, comp, obs_map, wide, preferred_angle=0.0)
        self.assertGreater(len(cands), 0)
        for cand in cands:
            self.assertFalse(
                aabb_intersects_aabb(cand.box, (500.0, 500.0, 900.0, 900.0), wide.silk_margin_mil),
                msg="candidate overlaps the blocking copper pad",
            )

    def test_expand_conflict_free_candidate_honors_radius(self) -> None:
        pcb = self._pcb_with_center_pad()
        comp = pcb.components["c1"]
        item = comp.silkscreen
        assert item is not None
        obs_map = SilkscreenObstacleMap(pcb)

        tight = SilkscreenSolverConfig(max_search_radius_mil=60.0)
        # Old code expanded over hard-coded spans 120 / 260 / 520 and would find a slot
        # beyond the blocking pad; clipping the spans to the configured radius yields none.
        self.assertIsNone(
            expand_conflict_free_candidate(item, comp, obs_map, tight, [], preferred_angle=0.0)
        )

        wide = SilkscreenSolverConfig(max_search_radius_mil=300.0)
        found = expand_conflict_free_candidate(item, comp, obs_map, wide, [], preferred_angle=0.0)
        self.assertIsNotNone(found)
        assert found is not None
        self.assertFalse(
            aabb_intersects_aabb(found.box, (500.0, 500.0, 900.0, 900.0), wide.silk_margin_mil)
        )


class TestGeometryAreaAndRectRotation(unittest.TestCase):
    """Signed/unsigned pour area with holes and 180/270 degree rect decoding contract."""

    def test_pour_with_hole_uses_net_area_and_even_odd_point_test(self) -> None:
        # 200x100 outer ring with a 50x50 hole: net area = 20000 - 2500 = 17500.
        outer = [["M", 0.0, 0.0, "L", 200.0, 0.0, 200.0, 100.0, 0.0, 100.0]]
        with_hole = [
            ["M", 0.0, 0.0, "L", 200.0, 0.0, 200.0, 100.0, 0.0, 100.0],
            ["M", 50.0, 25.0, "L", 100.0, 25.0, 100.0, 75.0, 50.0, 75.0],
        ]
        self.assertAlmostEqual(pour_path_area(outer), 20000.0)
        # Old code summed abs() of every ring: 20000 + 2500 = 22500.
        self.assertAlmostEqual(pour_path_area(with_hole), 17500.0)

        # A point in the hole is not copper; a point in the solid part is.
        self.assertFalse(point_in_pour(75.0, 50.0, with_hole, margin=0.0))
        self.assertTrue(point_in_pour(25.0, 50.0, with_hole, margin=0.0))
        self.assertFalse(point_in_pour(75.0, 50.0, with_hole, margin=5.0))

    def test_rect_rotation_180_and_270_match_easyeda_top_left_anchor_contract(self) -> None:
        # EasyEDA `TPcbSinglePolygon` R sub-path: ['R', x, y, w, h, rot, radius], (x, y) is the
        # top-left corner of the unrotated rect and `rot` rotates about that anchor (CCW):
        # local corners (0,0), (w,0), (w,-h), (0,-h); world = anchor + Rot(rot) * local.
        base = decode_outline_polygons([["R", 100.0, 300.0, 80.0, 40.0, 0.0, 0.0]])[0]
        self.assertAlmostEqual(min(p[0] for p in base), 100.0)
        self.assertAlmostEqual(max(p[0] for p in base), 180.0)
        self.assertAlmostEqual(min(p[1] for p in base), 260.0)
        self.assertAlmostEqual(max(p[1] for p in base), 300.0)

        rot180 = decode_outline_polygons([["R", 100.0, 300.0, 80.0, 40.0, 180.0, 0.0]])[0]
        self.assertAlmostEqual(min(p[0] for p in rot180), 20.0)
        self.assertAlmostEqual(max(p[0] for p in rot180), 100.0)
        self.assertAlmostEqual(min(p[1] for p in rot180), 300.0)
        self.assertAlmostEqual(max(p[1] for p in rot180), 340.0)

        rot270 = decode_outline_polygons([["R", 100.0, 300.0, 80.0, 40.0, 270.0, 0.0]])[0]
        self.assertAlmostEqual(min(p[0] for p in rot270), 60.0)
        self.assertAlmostEqual(max(p[0] for p in rot270), 100.0)
        self.assertAlmostEqual(min(p[1] for p in rot270), 220.0)
        self.assertAlmostEqual(max(p[1] for p in rot270), 300.0)

        # 90/270 are symmetric about the same anchor: swapping (w, h) and rotating by 90 gives
        # the mirrored-axis footprint with identical extents.
        rot90 = decode_outline_polygons([["R", 100.0, 300.0, 80.0, 40.0, 90.0, 0.0]])[0]
        self.assertAlmostEqual(min(p[0] for p in rot90), 100.0)
        self.assertAlmostEqual(max(p[0] for p in rot90), 140.0)
        self.assertAlmostEqual(min(p[1] for p in rot90), 300.0)
        self.assertAlmostEqual(max(p[1] for p in rot90), 380.0)

    def test_aabb_overlap_area_is_symmetric_with_margin(self) -> None:
        a = (0.0, 0.0, 10.0, 10.0)
        b = (14.0, 2.0, 24.0, 12.0)
        self.assertAlmostEqual(aabb_overlap_area(a, b, 6.0), aabb_overlap_area(b, a, 6.0))
        self.assertGreater(aabb_overlap_area(a, b, 6.0), 0.0)
        self.assertEqual(aabb_overlap_area(a, b, 3.0), 0.0)

    def test_180_and_270_original_pose_is_standard_and_not_penalized(self) -> None:
        from layout_polish.optimizers.silkscreen_candidates import _sample_candidates_for_font

        for angle, preferred in ((180.0, 0.0), (270.0, 90.0)):
            with self.subTest(angle=angle):
                item = _silk_item("R1", 0.0, 0.0, angle=angle)
                comp = _dummy_comp(item)
                pcb = PcbModel(
                    pcb_path=Path("synthetic_angle.epcb2"),
                    title="synthetic_angle",
                    components={comp.comp_id: comp},
                    board_outline=[["R", -500.0, 500.0, 1000.0, 1000.0, 0.0, 0.0]],
                )
                pcb.silkscreen = [item]
                obs_map = SilkscreenObstacleMap(pcb)
                cfg = SilkscreenSolverConfig(max_search_radius_mil=80.0)
                cands, orig_clean = _sample_candidates_for_font(
                    item, comp, obs_map, cfg, item.font_size, item.stroke_width,
                    preferred_angle=preferred,
                )
                self.assertTrue(any(c.is_original and c.angle == angle for c in cands))
                self.assertTrue(orig_clean)


if __name__ == "__main__":
    unittest.main()
