"""Unit & end-to-end tests for M1 silkscreen global collision-free optimizer.

Covers:
1. Exact 2D geometry primitives (rounded/rotated board outline, oriented pad SAT, circle via,
   all 9 EAlign origins + bottom mirror round-trip, DEVICE->FOOTPRINT mounting hole loading).
2. Synthetic collision & boundary matrix (pad/via/board/cluster/static-STRING/non-standard angle/
   undersized typography/bottom-layer silkscreen/locked designator/unsolvable board/empty board/
   determinism/dry-run).
3. All 3 real `.eprj3` hardware boards (`stm32f405_board`, `current_0_20ma_board`, `usb_hub_board`)
   including CLI `silkscreen` subcommand, snapshot backup, `lceda-pro format validate` zero-new-ERROR
   gate, disk reload verification, and live headless `lceda-pro open` + `session close --destroy`.

All write tests run exclusively inside `tempfile.TemporaryDirectory()` so `samples/` is never modified.
Run with standard library only:
    PYTHONPATH=src python -m unittest discover -s tests -v
"""

from __future__ import annotations

import io
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.bridge.lceda_cli import LcedaCli
from layout_polish.cli import main as cli_main
from layout_polish.optimizers.geometry2d import (
    aabb_intersects_circle,
    aabb_intersects_oriented_pad,
    box_inside_polygon,
    decode_outline_polygons,
)
from layout_polish.optimizers.silkscreen import audit_silkscreen, optimize_silkscreen
from layout_polish.optimizers.silkscreen_grid import component_body_bbox
from layout_polish.parser.eprj3_loader import (
    ComponentItem,
    FootprintGraphic,
    PadWorld,
    PcbModel,
    SilkscreenItem,
    SilkscreenText,
    ViaItem,
    anchor_for_bbox_center,
    estimate_text_size,
    load_eprj3_project,
    load_pcb_file,
    silkscreen_bbox_for_pose,
)


def _get_live_cli() -> LcedaCli | None:
    import os
    if os.environ.get("LAYOUT_POLISH_OFFLINE_ONLY", "").strip().lower() in ("1", "true", "yes"):
        return None
    try:
        cli = LcedaCli()
        doc = cli.doctor()
        return cli if doc.ok else None
    except Exception:
        return None


LIVE_CLI = _get_live_cli()


def _make_comp(
    comp_id: str,
    designator: str,
    x: float,
    y: float,
    *,
    layer_id: int = 1,
    silk_x: float | None = None,
    silk_y: float | None = None,
    silk_angle: float = 0.0,
    font_size: float = 45.0,
    stroke_width: float = 6.0,
    origin: str = "LEFT_BOTTOM",
    locked: bool = False,
    pads: list[PadWorld] | None = None,
) -> ComponentItem:
    silk_layer = 4 if layer_id == 2 else 3
    sx = x if silk_x is None else silk_x
    sy = y if silk_y is None else silk_y
    if pads is None:
        pads = [
            PadWorld(comp_id, designator, f"{comp_id}_p1", "1", "N1", layer_id, x - 25.0, y, 24.0, 30.0, False, 0.0),
            PadWorld(comp_id, designator, f"{comp_id}_p2", "2", "N2", layer_id, x + 25.0, y, 24.0, 30.0, False, 0.0),
        ]
    return ComponentItem(
        comp_id=comp_id,
        designator=designator,
        footprint_uuid="fp_syn",
        layer_id=layer_id,
        x=x,
        y=y,
        angle=0.0,
        pads=pads,
        silkscreen=SilkscreenItem(
            attr_id=f"{comp_id}e1",
            component_id=comp_id,
            designator=designator,
            layer_id=silk_layer,
            x=sx,
            y=sy,
            angle=silk_angle,
            font_size=font_size,
            stroke_width=stroke_width,
            visible=True,
            origin=origin,
            locked=locked,
            mirror=(layer_id == 2),
        ),
    )


class TestSilkscreenGeometryAndGrid(unittest.TestCase):
    def test_rounded_rect_board_outline_and_rotation_slot(self) -> None:
        # EasyEDA format: ['R', x, y, width, height, rot, cornerRadius]
        polys = decode_outline_polygons([["R", 0.0, 1000.0, 1000.0, 1000.0, 0.0, 120.0]])
        self.assertEqual(len(polys), 1)
        poly = polys[0]
        # Box comfortably in interior -> inside
        self.assertTrue(box_inside_polygon((200.0, 200.0, 350.0, 260.0), poly, margin=2.0))
        # Box protruding past top edge -> outside
        self.assertFalse(box_inside_polygon((400.0, 980.0, 500.0, 1010.0), poly, margin=2.0))
        # Box inside square [0,1000]^2 but clipped by R=120 top-left corner fillet -> outside
        self.assertFalse(box_inside_polygon((5.0, 950.0, 40.0, 995.0), poly, margin=2.0))
        # Box inside the corner radius arc (center of arc is (120, 880)) -> inside
        self.assertTrue(box_inside_polygon((120.0, 880.0, 200.0, 930.0), poly, margin=2.0))

    def test_oriented_pad_sat_and_circle_via_primitives(self) -> None:
        # 90°-rotated rectangular pad: local width=20, height=60 -> world width=60, height=20
        pad90 = PadWorld("c1", "R1", "p1", "1", "N1", 1, 100.0, 100.0, 20.0, 60.0, False, 90.0)
        # World X spans [70, 130], World Y spans [90, 110]
        self.assertTrue(aabb_intersects_oriented_pad((125.0, 95.0, 160.0, 105.0), pad90, margin=2.0))
        self.assertFalse(aabb_intersects_oriented_pad((90.0, 115.0, 110.0, 135.0), pad90, margin=2.0))

        # 45°-rotated narrow pad: diagonal corner of AABB should NOT trigger false overlap
        pad45 = PadWorld("c2", "R2", "p2", "1", "N2", 1, 200.0, 200.0, 80.0, 10.0, False, 45.0)
        # Point (175, 225) is perpendicular to the 45° strip at distance ~35 mil (> 5 + 2)
        self.assertFalse(aabb_intersects_oriented_pad((170.0, 220.0, 180.0, 230.0), pad45, margin=2.0))
        self.assertTrue(aabb_intersects_oriented_pad((195.0, 195.0, 205.0, 205.0), pad45, margin=2.0))

        # Round via (radius=12, margin=1 -> effective radius=13)
        self.assertTrue(aabb_intersects_circle((110.0, 95.0, 130.0, 105.0), 100.0, 100.0, 12.0, margin=1.0))
        # Diagonal corner at (110, 110): distance = sqrt(200)=14.14 > 13 -> NO circle overlap
        self.assertFalse(aabb_intersects_circle((110.0, 110.0, 130.0, 130.0), 100.0, 100.0, 12.0, margin=1.0))

    def test_all_ealign_origins_and_mirror_anchor_roundtrip(self) -> None:
        origins = (
            "LEFT_BOTTOM", "CENTER_BOTTOM", "RIGHT_BOTTOM",
            "LEFT_MIDDLE", "CENTER_MIDDLE", "RIGHT_MIDDLE",
            "LEFT_TOP", "CENTER_TOP", "RIGHT_TOP",
        )
        for origin in origins:
            for mirror in (False, True):
                for angle in (0.0, 90.0):
                    for sw in (0.0, 6.0):
                        ax, ay = anchor_for_bbox_center(320.0, 480.0, "U12", angle, 45.0, origin=origin, mirror=mirror)
                        box = silkscreen_bbox_for_pose(
                            "U12", ax, ay, angle, 45.0, origin=origin, mirror=mirror, stroke_width=sw
                        )
                        self.assertAlmostEqual((box[0] + box[2]) * 0.5, 320.0, places=5)
                        self.assertAlmostEqual((box[1] + box[3]) * 0.5, 480.0, places=5)

    def test_ink_overhang_board_cutout_and_layer11_line_arc_outline(self) -> None:
        # 1) Ink overhang (stroke_width / 2 = 3 mil): centerline y=2.0 dips to y=-1.0 -> out of board!
        pcb = PcbModel(
            pcb_path=Path("edge_cases.epcb2"),
            title="EdgeCases",
            board_outline=[["R", 0.0, 800.0, 800.0, 800.0, 0.0, 0.0]],
            board_cutouts=[["R", 300.0, 500.0, 200.0, 200.0, 0.0, 0.0]],
        )
        # R7 grazing bottom edge y=0 (centerline y=2, ink bottom y=-1.0 < 0)
        c_edge = _make_comp("c_r7", "R7", 150.0, 70.0, silk_x=130.0, silk_y=2.0, stroke_width=6.0)
        # R8 inside inner board cutout [300..500, 300..500]
        c_cut = _make_comp("c_r8", "R8", 560.0, 400.0, silk_x=380.0, silk_y=390.0, stroke_width=6.0)
        pcb.components[c_edge.comp_id] = c_edge
        pcb.components[c_cut.comp_id] = c_cut

        aud0 = audit_silkscreen(pcb, board_margin_mil=0.0)
        self.assertEqual({e["designator"] for e in aud0.out_of_board}, {"R7", "R8"})

        aud_default = audit_silkscreen(pcb)  # default 8.0 mil margin
        self.assertEqual(len(aud_default.out_of_board), 2)
        details = {e["designator"]: e["detail"] for e in aud_default.out_of_board}
        self.assertIn("超出板框", details["R7"])
        self.assertIn("挖槽", details["R8"])

        rep = optimize_silkscreen(pcb, dry_run=True)
        self.assertEqual(rep.after.out_of_board, [])
        self.assertEqual(rep.after.total_conflicts, 0)

        # 2) Discrete Layer-11 LINE + ARC + TPcbBoard parsing from real .epcb2 log text
        with tempfile.TemporaryDirectory() as td:
            epcb = Path(td) / "line_arc_board.epcb2"
            lines = [
                '{"type":"DOCHEAD","ticket":1}||{"docType":"PCB","uuid":"pcb1"}|',
                '{"type":"LINE","ticket":2,"id":"l1"}||{"layerId":11,"netName":"","startX":50,"startY":0,"endX":600,"endY":0,"width":10}|',
                '{"type":"LINE","ticket":3,"id":"l2"}||{"layerId":11,"netName":"","startX":600,"startY":0,"endX":600,"endY":600,"width":10}|',
                '{"type":"LINE","ticket":4,"id":"l3"}||{"layerId":11,"netName":"","startX":600,"startY":600,"endX":0,"endY":600,"width":10}|',
                '{"type":"LINE","ticket":5,"id":"l4"}||{"layerId":11,"netName":"","startX":0,"startY":600,"endX":0,"endY":50,"width":10}|',
                '{"type":"ARC","ticket":6,"id":"a1"}||{"layerId":11,"startX":0,"startY":50,"endX":50,"endY":0,"angle":90,"width":10}|',
                '{"type":"COMPONENT","ticket":7,"id":"comp1"}||{"layerId":1,"x":200,"y":100,"angle":0,"attrs":{}}|',
                '{"type":"ATTR","ticket":8,"id":"comp1e1"}||{"parentId":"comp1","layerId":3,"x":180,"y":1,"key":"Designator","value":"R7","valueVisible":true,"fontSize":45,"strokeWidth":6,"origin":"LEFT_BOTTOM","angle":0,"mirror":false,"locked":false}|',
            ]
            epcb.write_text("\n".join(lines) + "\n", encoding="utf-8")
            loaded = load_pcb_file(epcb)
            self.assertEqual(len(loaded.board_outline), 1)
            aud_l11 = audit_silkscreen(loaded)
            self.assertEqual(len(aud_l11.out_of_board), 1)
            self.assertEqual(aud_l11.out_of_board[0]["designator"], "R7")

            # Verify TPcbBoard singleton record with outer contour + cutout
            epcb_b = Path(td) / "board_rec.epcb2"
            lines_b = [
                '{"type":"DOCHEAD","ticket":1}||{"docType":"PCB","uuid":"pcb2"}|',
                '{"type":"BOARD","ticket":2,"id":"BOARD"}||{"path":[["R",0,600,600,600,0,0],["R",200,400,150,150,0,0]]}|',
                '{"type":"COMPONENT","ticket":3,"id":"comp2"}||{"layerId":1,"x":420,"y":320,"angle":0,"attrs":{}}|',
                '{"type":"ATTR","ticket":4,"id":"comp2e1"}||{"parentId":"comp2","layerId":3,"x":230,"y":300,"key":"Designator","value":"R8","valueVisible":true,"fontSize":45,"strokeWidth":6,"origin":"LEFT_BOTTOM","angle":0,"mirror":false,"locked":false}|',
            ]
            epcb_b.write_text("\n".join(lines_b) + "\n", encoding="utf-8")
            loaded_b = load_pcb_file(epcb_b)
            self.assertEqual(len(loaded_b.board_outline), 1)
            self.assertEqual(len(loaded_b.board_cutouts), 1)
            aud_b = audit_silkscreen(loaded_b)
            self.assertEqual(len(aud_b.out_of_board), 1)
            self.assertIn("挖槽", aud_b.out_of_board[0]["detail"])

    def test_device_to_footprint_mounting_holes_loaded(self) -> None:
        proj = load_eprj3_project(ROOT / "samples" / "stm32f405_board")
        pcb = proj.pcbs[0]
        screws = [c for c in pcb.components.values() if c.designator.startswith("SCREW")]
        self.assertEqual(len(screws), 4)
        for sc in screws:
            self.assertEqual(len(sc.pads), 1)
            self.assertTrue(sc.pads[0].is_through_hole)
            self.assertGreaterEqual(sc.pads[0].width, 120.0)
            self.assertIsNotNone(sc.outline_bbox)
            assert sc.outline_bbox is not None
            # M3 screw silkscreen courtyard (Ø210 mil) is strictly larger than drill pad (Ø126 mil)
            self.assertGreater(sc.outline_bbox[2] - sc.outline_bbox[0], 190.0)

    def test_proportional_text_width_wide_narrow_and_cjk(self) -> None:
        w_narrow, h_narrow = estimate_text_size("II1", 40.0)
        w_std, h_std = estimate_text_size("R80", 40.0)
        w_wide, h_wide = estimate_text_size("MW8", 40.0)
        w_cjk, _ = estimate_text_size("测试A", 40.0)
        self.assertLess(w_narrow, w_std)
        self.assertLess(w_std, w_wide)
        self.assertLess(w_wide, w_cjk)
        self.assertAlmostEqual(h_narrow, h_std, places=5)
        self.assertAlmostEqual(h_std, h_wide, places=5)
        # Single-character ordering I < R < W
        self.assertLess(estimate_text_size("I", 40.0)[0], estimate_text_size("R", 40.0)[0])
        self.assertLess(estimate_text_size("R", 40.0)[0], estimate_text_size("W", 40.0)[0])
        # Anchor roundtrip stays exact for proportional wide & narrow labels
        for text in ("WM1", "I1l", "SWDIO"):
            ax, ay = anchor_for_bbox_center(200.0, 300.0, text, 90.0, 40.0, origin="CENTER_MIDDLE", mirror=True)
            bx1, by1, bx2, by2 = silkscreen_bbox_for_pose(
                text, ax, ay, 90.0, 40.0, origin="CENTER_MIDDLE", mirror=True, stroke_width=6.0
            )
            self.assertAlmostEqual((bx1 + bx2) * 0.5, 200.0, places=5)
            self.assertAlmostEqual((by1 + by2) * 0.5, 300.0, places=5)

    def test_footprint_outline_world_transform_and_body_avoidance(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            epcb = Path(td) / "fp_outline.epcb2"
            lines = [
                '{"type":"DOCHEAD","ticket":1}||{"docType":"FOOTPRINT","uuid":"fp_ind"}|',
                '{"type":"PAD","ticket":2,"id":"p1"}||{"layerId":1,"num":"1","centerX":-40,"centerY":0,"padAngle":0,"hole":null,"defaultPad":{"padType":"RECT","width":24,"height":24},"plated":true,"topSolderExpansion":2,"bottomSolderExpansion":2}|',
                '{"type":"PAD","ticket":3,"id":"p2"}||{"layerId":1,"num":"2","centerX":40,"centerY":0,"padAngle":0,"hole":null,"defaultPad":{"padType":"RECT","width":24,"height":24},"plated":true,"topSolderExpansion":2,"bottomSolderExpansion":2}|',
                # Tall body outline on Layer 3 via LINE + ARC + POLY (Y spans [-110, +110], far taller than 24 mil pads!)
                '{"type":"LINE","ticket":4,"id":"g1"}||{"layerId":3,"startX":-90,"startY":-110,"endX":90,"endY":-110,"width":6}|',
                '{"type":"ARC","ticket":5,"id":"g2"}||{"layerId":3,"startX":90,"startY":-110,"endX":90,"endY":110,"angle":180,"width":6,"arcType":"DOT"}|',
                '{"type":"POLY","ticket":6,"id":"g3"}||{"layerId":5,"width":4,"path":[-90,110,"L",-90,-110]}|',
                '{"type":"DOCHEAD","ticket":1}||{"docType":"PCB","uuid":"pcb_fp"}|',
                '{"type":"POLY","ticket":2,"id":"bo"}||{"layerId":11,"polyType":"BOARD_OUTLINE","path":["R",0,1200,1200,1200,0,0]}|',
                # Top component rotated 90° at (400, 600)
                '{"type":"COMPONENT","ticket":3,"id":"c_top"}||{"layerId":1,"x":400,"y":600,"angle":90,"attrs":{}}|',
                '{"type":"ATTR","ticket":4,"id":"a_des1"}||{"parentId":"c_top","layerId":3,"x":390,"y":600,"key":"Designator","value":"L1","valueVisible":true,"fontSize":40,"strokeWidth":6,"origin":"LEFT_BOTTOM","angle":0,"mirror":false,"locked":false}|',
                '{"type":"ATTR","ticket":5,"id":"a_fp1"}||{"parentId":"c_top","layerId":3,"key":"Footprint","value":"fp_ind","valueVisible":false}|',
                # Bottom component at (800, 600) angle 0 -> local Layer 3 mirrors to Layer 4 and X flips!
                '{"type":"COMPONENT","ticket":6,"id":"c_bot"}||{"layerId":2,"x":800,"y":600,"angle":0,"attrs":{}}|',
                '{"type":"ATTR","ticket":7,"id":"a_des2"}||{"parentId":"c_bot","layerId":4,"x":790,"y":600,"key":"Designator","value":"L2","valueVisible":true,"fontSize":40,"strokeWidth":6,"origin":"LEFT_BOTTOM","angle":0,"mirror":true,"locked":false}|',
                '{"type":"ATTR","ticket":8,"id":"a_fp2"}||{"parentId":"c_bot","layerId":4,"key":"Footprint","value":"fp_ind","valueVisible":false}|',
            ]
            epcb.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
            pcb = load_pcb_file(epcb)
            c_top = pcb.components["c_top"]
            c_bot = pcb.components["c_bot"]
            self.assertEqual(len(c_top.outline_graphics), 3)
            self.assertEqual({g.kind for g in c_top.outline_graphics}, {"LINE", "ARC", "POLY"})
            # Bottom component mirrors Layer 3 -> Layer 4 and Layer 5 -> Layer 6
            self.assertEqual({g.layer_id for g in c_bot.outline_graphics}, {4, 6})
            # Rotated 90° top component body must span much wider along X (~220+ mil) than its 24 mil pads
            body_top = component_body_bbox(c_top)
            self.assertGreater(body_top[2] - body_top[0], 200.0)
            # Bottom component X-mirrored arc extends to -X side (x < 800 - 150 = 650)
            body_bot = component_body_bbox(c_bot)
            self.assertLess(body_bot[0], 660.0)

            # Solver moves L1 & L2 completely outside their true physical body envelopes!
            rep = optimize_silkscreen(pcb, dry_run=True, repack_all=True)
            self.assertEqual(rep.after.total_conflicts, 0)
            for act in rep.applied:
                comp = c_top if act.designator == "L1" else c_bot
                b = component_body_bbox(comp)
                new_box = silkscreen_bbox_for_pose(
                    act.designator, act.new_x, act.new_y, act.new_angle, act.new_font_size,
                    origin="LEFT_BOTTOM", mirror=(comp.layer_id == 2), stroke_width=act.new_stroke_width,
                )
                # Must not sit inside the component body
                self.assertGreaterEqual(act.dist_to_comp_mil, 0.0)
                inside_x = new_box[0] >= b[0] and new_box[2] <= b[2]
                inside_y = new_box[1] >= b[1] and new_box[3] <= b[3]
                self.assertFalse(inside_x and inside_y)

    def test_solder_mask_expansion_and_mounting_hole_safety_margins(self) -> None:
        pcb = PcbModel(
            pcb_path=Path("margins.epcb2"),
            title="SolderMaskAndHoleMargins",
            board_outline=[["R", 0.0, 1000.0, 1000.0, 1000.0, 0.0, 0.0]],
        )
        # 1. SMD pad with 4.0 mil solder mask expansion: copper top edge is at y = 500 + 20 = 520,
        #    mask opening + 2.0 mil pad margin reaches y = 526.0. Place silkscreen ink bottom at y = 523.0!
        smd_pad = PadWorld(
            "c_sm", "R1", "p1", "1", "N1", 1, 300.0, 500.0, 40.0, 40.0,
            is_through_hole=False, angle=0.0, solder_mask_expansion=4.0,
        )
        # With stroke_width=6.0 (half=3.0), silk_y=526.0 -> ink bottom = 523.0 (3 mil from copper, < 2+4=6 mil!)
        c_sm = _make_comp("c_sm", "R1", 300.0, 500.0, silk_x=280.0, silk_y=526.0, pads=[smd_pad])
        pcb.components[c_sm.comp_id] = c_sm

        # 2. M3 mounting hole (Ø126 mil, hole=126, solder_mask_expansion=4.0): copper top edge at y=563,
        #    with pad_margin(2) + solder(4) + mounting_hole_margin(12) = 18 mil -> protected up to y=581!
        mh_pad = PadWorld(
            "c_mh", "SCREW1", "p_mh", "1", "GND", 12, 700.0, 500.0, 126.0, 126.0,
            is_through_hole=True, angle=0.0, hole_width=126.0, hole_height=126.0,
            solder_mask_expansion=4.0, plated=False,
        )
        # silk_y=576.0 -> ink bottom = 573.0 (10 mil from copper, would pass naive 2 mil, caught by mounting hole margin!)
        c_mh = _make_comp("c_mh", "SCREW1", 700.0, 500.0, silk_x=660.0, silk_y=576.0, pads=[mh_pad])
        pcb.components[c_mh.comp_id] = c_mh

        before = audit_silkscreen(pcb)
        hit_des = {h["designator"] for h in before.pad_overlaps}
        self.assertEqual(hit_des, {"R1", "SCREW1"})

        # Disabling solder mask + mounting hole margins drops both overlaps (proving they caused the detections)
        before_raw = audit_silkscreen(pcb, mounting_hole_margin_mil=0.0, use_solder_mask_expansion=False)
        self.assertEqual(before_raw.pad_overlaps, [])

        rep = optimize_silkscreen(pcb, dry_run=True)
        self.assertEqual(rep.after.total_conflicts, 0)
        self.assertEqual(rep.after.pad_overlaps, [])


class TestSilkscreenSyntheticSolver(unittest.TestCase):
    def test_synthetic_dense_cluster_all_obstacle_types_resolved_to_zero(self) -> None:
        """Dense synthetic PCB combining pad/via/out-of-board/cluster/STRING/angle/undersized/bottom/locked."""
        pcb = PcbModel(
            pcb_path=Path("synthetic.epcb2"),
            title="SyntheticM1",
            board_outline=[["R", 0.0, 1200.0, 1200.0, 1200.0, 0.0, 60.0]],
        )
        # 1. Six tightly spaced resistors with all silkscreens stacked on top of pads & each other
        for idx in range(6):
            rx = 300.0 + idx * 75.0
            ry = 600.0
            comp = _make_comp(
                f"c_r{idx + 1}",
                f"R{idx + 1}",
                rx,
                ry,
                silk_x=380.0,  # All stacked together in one collision pile!
                silk_y=600.0,
                silk_angle=270.0 if idx % 2 else 180.0,
                font_size=22.0 if idx == 0 else 45.0,      # Undersized font test
                stroke_width=3.5 if idx == 1 else 6.0,     # Undersized stroke test
            )
            pcb.components[comp.comp_id] = comp

        # 2. Out-of-board designator near top-left rounded corner
        c_edge = _make_comp("c_j1", "J1", 120.0, 1080.0, silk_x=10.0, silk_y=1185.0, silk_angle=45.0)
        pcb.components[c_edge.comp_id] = c_edge

        # 3. Bottom-layer mirrored component overlapping its own bottom pad (while top-only pad sits nearby)
        c_bot = _make_comp("c_b1", "C99", 800.0, 300.0, layer_id=2, silk_x=780.0, silk_y=295.0, silk_angle=180.0)
        pcb.components[c_bot.comp_id] = c_bot
        # Top-only pad near C99's bottom area (must NOT block bottom silkscreen!)
        c_top_only = _make_comp("c_t1", "R99", 800.0, 360.0, layer_id=1, silk_x=860.0, silk_y=390.0, silk_angle=0.0)
        pcb.components[c_top_only.comp_id] = c_top_only

        # 4. Locked designator (must remain untouched, while sibling R_NEAR moves out of its way)
        c_lock = _make_comp("c_lk", "U_LOCK", 900.0, 850.0, silk_x=900.0, silk_y=900.0, locked=True)
        c_near = _make_comp("c_nr", "R_NEAR", 960.0, 850.0, silk_x=905.0, silk_y=902.0)
        pcb.components[c_lock.comp_id] = c_lock
        pcb.components[c_near.comp_id] = c_near

        # 5. Vias surrounding the resistor bank + standalone static STRING label
        for vx in (300.0, 375.0, 450.0, 525.0, 600.0, 675.0):
            pcb.vias.append(ViaItem(f"v_{int(vx)}", "GND", vx, 645.0, 26.0, 12.0))
        pcb.silkscreen_texts.append(
            SilkscreenText("str_1", "POWER_BUS", 3, 420.0, 520.0, 0.0, 50.0, 6.0)
        )

        before = audit_silkscreen(pcb)
        self.assertGreaterEqual(before.total_conflicts, 10)
        self.assertGreaterEqual(len(before.non_standard_angles), 1)  # P1-5: 180/270 are standard; only non-cardinal counts
        self.assertGreaterEqual(len(before.undersized_text), 2)
        self.assertGreaterEqual(len(before.out_of_board), 1)

        rep1 = optimize_silkscreen(pcb, dry_run=True, seed=42)
        rep2 = optimize_silkscreen(pcb, dry_run=True, seed=42)

        # Deterministic reproducibility
        self.assertEqual(
            [(a.designator, a.new_x, a.new_y, a.new_angle) for a in rep1.applied],
            [(a.designator, a.new_x, a.new_y, a.new_angle) for a in rep2.applied],
        )

        # Every single conflict, angle, and undersized text resolved to ZERO!
        self.assertEqual(rep1.after.total_conflicts, 0, rep1.after.to_dict())
        self.assertEqual(rep1.after.total_issues, 0, rep1.after.to_dict())
        self.assertEqual(rep1.conflict_reduction_pct, 100.0)

        # Locked designator was skipped cleanly and never mutated
        locked_skips = [s for s in rep1.skipped if s.designator == "U_LOCK"]
        self.assertEqual(len(locked_skips), 1)
        self.assertEqual(locked_skips[0].reason_code, "LOCKED_SILKSCREEN")
        self.assertNotIn("U_LOCK", {a.designator for a in rep1.applied})

        # Undersized R1/R2 bumped to JLC readable specs
        applied_by_des = {a.designator: a for a in rep1.applied}
        self.assertGreaterEqual(applied_by_des["R1"].new_font_size, 31.5)
        self.assertGreaterEqual(applied_by_des["R2"].new_stroke_width, 5.5)
        # All moved angles strictly 0° or 90°
        for act in rep1.applied:
            self.assertIn(round(act.new_angle) % 360, (0, 90))

    def test_abnormal_boundaries_unsolvable_tiny_board_and_empty_board(self) -> None:
        # 1. Empty board without outline or components -> clean no-op
        empty = PcbModel(pcb_path=Path("empty.epcb2"), title="Empty")
        rep_empty = optimize_silkscreen(empty, dry_run=True)
        self.assertEqual(rep_empty.before.total_conflicts, 0)
        self.assertEqual(rep_empty.after.total_conflicts, 0)
        self.assertEqual(len(rep_empty.applied), 0)
        self.assertEqual(len(rep_empty.skipped), 0)

        # 2. Impossibly tiny board (30x30 mil) smaller than minimum readable silkscreen -> graceful skip
        tiny = PcbModel(
            pcb_path=Path("tiny.epcb2"),
            title="Tiny",
            board_outline=[["R", 0.0, 30.0, 30.0, 30.0, 0.0, 0.0]],
        )
        c = _make_comp("c1", "U100", 15.0, 15.0, silk_x=5.0, silk_y=5.0, font_size=45.0)
        tiny.components[c.comp_id] = c
        rep_tiny = optimize_silkscreen(tiny, dry_run=True)
        self.assertEqual(len(rep_tiny.applied), 0)
        self.assertEqual(len(rep_tiny.skipped), 1)
        self.assertEqual(rep_tiny.skipped[0].reason_code, "NO_COLLISION_FREE_SLOT")

    def test_uniform_typography_normalization_option(self) -> None:
        pcb = PcbModel(
            pcb_path=Path("typo.epcb2"),
            title="Typo",
            board_outline=[["R", 0.0, 600.0, 600.0, 600.0, 0.0, 0.0]],
        )
        c1 = _make_comp("c1", "R1", 200.0, 300.0, silk_x=180.0, silk_y=340.0, font_size=50.0, stroke_width=8.0)
        c2 = _make_comp("c2", "C1", 400.0, 300.0, silk_x=380.0, silk_y=340.0, font_size=35.0, stroke_width=5.0)
        pcb.components[c1.comp_id] = c1
        pcb.components[c2.comp_id] = c2

        rep = optimize_silkscreen(
            pcb,
            target_font_size_mil=40.0,
            target_stroke_mil=6.0,
            dry_run=True,
        )
        self.assertEqual(rep.after.total_issues, 0)
        self.assertEqual(len(rep.applied), 2)
        for act in rep.applied:
            self.assertAlmostEqual(act.new_font_size, 40.0, places=3)
            self.assertAlmostEqual(act.new_stroke_width, 6.0, places=3)

    def test_via_overlap_rule_removed_small_vias_do_not_displace_silkscreen(self) -> None:
        pcb = PcbModel(
            pcb_path=Path("via_ignored.epcb2"),
            title="ViaIgnored",
            board_outline=[["R", 0.0, 800.0, 800.0, 800.0, 0.0, 0.0]],
        )
        c1 = _make_comp("c1", "R1", 300.0, 300.0, silk_x=275.0, silk_y=325.0)
        pcb.components[c1.comp_id] = c1
        # Place a small via directly underneath R1's silkscreen text center
        box = c1.silkscreen.approx_bbox()  # type: ignore[union-attr]
        pcb.vias.append(ViaItem("v_under", "GND", (box[0] + box[2]) * 0.5, (box[1] + box[3]) * 0.5, 24.0, 12.0))

        aud = audit_silkscreen(pcb)
        self.assertEqual(aud.total_conflicts, 0)
        self.assertEqual(aud.total_issues, 0)

        rep = optimize_silkscreen(pcb, dry_run=True)
        self.assertEqual(rep.after.total_conflicts, 0)
        self.assertEqual(len(rep.applied), 0)

    def test_proximity_priority_hugs_component_and_pulls_far_label_close(self) -> None:
        pcb = PcbModel(
            pcb_path=Path("proximity.epcb2"),
            title="Proximity",
            board_outline=[["R", 0.0, 1000.0, 1000.0, 1000.0, 0.0, 0.0]],
        )
        # 1) R1 overlaps its pad; nearby pads restrict one side slightly, while far open area has high clearance
        c1 = _make_comp("c1", "R1", 400.0, 400.0, silk_x=370.0, silk_y=390.0)
        # 2) R2 is clean (no pad overlap), but stray 120 mil away from its body -> should be pulled close!
        c2 = _make_comp("c2", "R2", 700.0, 400.0, silk_x=680.0, silk_y=550.0)
        pcb.components[c1.comp_id] = c1
        pcb.components[c2.comp_id] = c2

        rep = optimize_silkscreen(pcb, dry_run=True)
        self.assertEqual(rep.after.total_conflicts, 0)
        by_des = {a.designator: a for a in rep.applied}
        self.assertIn("R1", by_des)
        self.assertIn("R2", by_des)
        self.assertLessEqual(by_des["R1"].dist_to_comp_mil, 10.0)
        self.assertLessEqual(by_des["R2"].dist_to_comp_mil, 10.0)
        self.assertLessEqual(rep.after_max_dist_to_comp_mil, 10.0)

    def test_unified_orientation_prefers_single_direction_with_tight_fallback(self) -> None:
        # Case A: Vertical elongated components on a 0°-dominant board unify to 0°
        pcb = PcbModel(
            pcb_path=Path("orient.epcb2"),
            title="Orient",
            board_outline=[["R", 0.0, 1200.0, 1200.0, 1200.0, 0.0, 0.0]],
        )
        vert_pads = lambda cid, des, x, y: [
            PadWorld(cid, des, f"{cid}_p1", "1", "N1", 1, x, y - 40.0, 30.0, 24.0, False, 0.0),
            PadWorld(cid, des, f"{cid}_p2", "2", "N2", 1, x, y + 40.0, 30.0, 24.0, False, 0.0),
        ]
        # 4 horizontal reference resistors at 0° + 2 vertical elongated resistors at 90°/270°
        for i in range(4):
            pcb.components[f"ch{i}"] = _make_comp(f"ch{i}", f"R{i+1}", 200.0 + i * 160.0, 300.0, silk_x=180.0 + i * 160.0, silk_y=330.0, silk_angle=0.0)
        pcb.components["cv1"] = _make_comp("cv1", "R10", 300.0, 600.0, silk_x=300.0, silk_y=600.0, silk_angle=90.0, pads=vert_pads("cv1", "R10", 300.0, 600.0))
        pcb.components["cv2"] = _make_comp("cv2", "R11", 500.0, 600.0, silk_x=500.0, silk_y=600.0, silk_angle=270.0, pads=vert_pads("cv2", "R11", 500.0, 600.0))

        rep0 = optimize_silkscreen(pcb, dry_run=True)
        self.assertEqual(rep0.after.total_issues, 0)
        self.assertEqual(rep0.preferred_angle_deg, 0.0)
        self.assertEqual(rep0.after_unified_orientation_pct, 100.0)
        for act in rep0.applied:
            self.assertEqual(round(act.new_angle) % 360, 0)
            self.assertLessEqual(act.dist_to_comp_mil, 12.0)

        # Case B: Explicit preferred_angle_deg=90.0 unifies movable designators to 90°
        rep90 = optimize_silkscreen(pcb, preferred_angle_deg=90.0, dry_run=True)
        self.assertEqual(rep90.after.total_issues, 0)
        self.assertEqual(rep90.preferred_angle_deg, 90.0)
        self.assertEqual(rep90.after_unified_orientation_pct, 100.0)

        # Case C: Ultra-narrow vertical corridor blocks 0° near component -> falls back to 90° right next to component
        corridor = PcbModel(
            pcb_path=Path("corridor.epcb2"),
            title="Corridor",
            board_outline=[["R", 0.0, 800.0, 800.0, 800.0, 0.0, 0.0]],
        )
        # Target resistor at (400, 400); huge pad blockers left/right/above/below leave a tall narrow vertical gap on the right
        c_tgt = _make_comp(
            "c_tgt", "R100", 400.0, 400.0,
            silk_x=380.0, silk_y=390.0, silk_angle=0.0,
            pads=vert_pads("c_tgt", "R100", 400.0, 400.0),
        )
        # Left wall pad and far-right wall pad create a ~65 mil wide vertical corridor at x=[420..485]
        wall_left = ComponentItem(
            "w_l", "W1", "fp", 1, 300.0, 400.0, 0.0,
            pads=[PadWorld("w_l", "W1", "wp1", "1", "N", 1, 300.0, 400.0, 160.0, 400.0, False, 0.0)],
        )
        wall_right = ComponentItem(
            "w_r", "W2", "fp", 1, 565.0, 400.0, 0.0,
            pads=[PadWorld("w_r", "W2", "wp2", "1", "N", 1, 565.0, 400.0, 160.0, 400.0, False, 0.0)],
        )
        # Top and bottom walls box in y=[220..580] -> 0° R100 (~118 mil wide) cannot fit in x=[420..485] (65 mil wide), but 90° R100 (~53 mil wide) fits snugly!
        wall_top = ComponentItem(
            "w_t", "W3", "fp", 1, 430.0, 580.0, 0.0,
            pads=[PadWorld("w_t", "W3", "wp3", "1", "N", 1, 430.0, 580.0, 400.0, 120.0, False, 0.0)],
        )
        wall_bot = ComponentItem(
            "w_b", "W4", "fp", 1, 430.0, 220.0, 0.0,
            pads=[PadWorld("w_b", "W4", "wp4", "1", "N", 1, 430.0, 220.0, 400.0, 120.0, False, 0.0)],
        )
        for comp in (c_tgt, wall_left, wall_right, wall_top, wall_bot):
            corridor.components[comp.comp_id] = comp

        rep_corr = optimize_silkscreen(corridor, preferred_angle_deg=0.0, dry_run=True)
        self.assertEqual(rep_corr.after.total_conflicts, 0)
        self.assertEqual(len(rep_corr.applied), 1)
        self.assertEqual(round(rep_corr.applied[0].new_angle) % 360, 90)
        self.assertLessEqual(rep_corr.applied[0].dist_to_comp_mil, 12.0)


class TestSilkscreenRealBoards(unittest.TestCase):
    def _verify_headless_open(self, manifest_path: Path) -> None:
        if LIVE_CLI is None:
            return
        open_res = LIVE_CLI.open_project(manifest_path, headless=True)
        session_id = (open_res.value or {}).get("sessionId") if isinstance(open_res.value, dict) else None
        try:
            self.assertTrue(open_res.ok, f"lceda-pro open --headless failed: {open_res}")
            self.assertIsNotNone(session_id)
        finally:
            if session_id:
                LIVE_CLI.close_session(session_id, destroy=True)

    def test_real_stm32f405_board_zero_conflicts_and_writeback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dst = Path(td) / "stm32f405_board"
            shutil.copytree(ROOT / "samples" / "stm32f405_board", dst)
            pcb_path = dst / "pcb" / "PCB1.epcb2"
            orig_bytes = pcb_path.read_bytes()

            # Dry-run must leave file untouched
            dry = optimize_silkscreen(pcb_path, dry_run=True)
            self.assertEqual(pcb_path.read_bytes(), orig_bytes)
            self.assertIsNone(dry.writeback)
            self.assertEqual(dry.after.total_conflicts, 0)

            # Real writeback + format validate + reload + headless open
            rep = optimize_silkscreen(
                pcb_path,
                dry_run=False,
                validate=(LIVE_CLI is not None),
                cli=LIVE_CLI,
            )
            self.assertGreaterEqual(rep.before.total_conflicts, 10)
            self.assertEqual(rep.after.total_conflicts, 0)
            self.assertEqual(rep.after.total_issues, 0)
            self.assertEqual(rep.conflict_reduction_pct, 100.0)
            self.assertGreaterEqual(rep.after_unified_orientation_pct, 95.0)
            self.assertLessEqual(rep.after_max_dist_to_comp_mil, 15.0)
            self.assertEqual(len(rep.skipped), 0)
            self.assertIsNotNone(rep.writeback)
            assert rep.writeback is not None
            self.assertTrue(rep.writeback.changed)
            self.assertIsNotNone(rep.writeback.snapshot_path)
            assert rep.writeback.snapshot_path is not None
            self.assertEqual(Path(rep.writeback.snapshot_path).read_bytes(), orig_bytes)
            self.assertNotIn(b"\r\n", pcb_path.read_bytes())

            # Ground-truth reload check
            reloaded = load_pcb_file(pcb_path)
            post = audit_silkscreen(reloaded)
            self.assertEqual(post.total_conflicts, 0)
            self.assertEqual(post.total_issues, 0)

            if LIVE_CLI is not None:
                self.assertTrue(rep.writeback.format_ok)
                self.assertEqual(rep.writeback.preexisting_error_count, 0)
                self._verify_headless_open(dst / "stm32f405_board.eprj3")

    def test_real_current_0_20ma_board_zero_conflicts_and_writeback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dst = Path(td) / "current_0_20ma_board"
            shutil.copytree(ROOT / "samples" / "current_0_20ma_board", dst)
            pcb_path = dst / "pcb" / "PCB1.epcb2"
            orig_bytes = pcb_path.read_bytes()

            rep = optimize_silkscreen(
                pcb_path,
                dry_run=False,
                validate=(LIVE_CLI is not None),
                allow_preexisting_errors=True,
                cli=LIVE_CLI,
            )
            self.assertGreaterEqual(rep.before.total_conflicts, 15)
            self.assertEqual(len(rep.before.non_standard_angles), 0)  # P1-5: cardinal 180/270 no longer flagged
            self.assertEqual(rep.after.total_conflicts, 0)
            self.assertEqual(rep.after.total_issues, 0)
            self.assertEqual(rep.conflict_reduction_pct, 100.0)
            self.assertGreaterEqual(rep.after_unified_orientation_pct, 95.0)
            self.assertLessEqual(rep.after_max_dist_to_comp_mil, 15.0)
            self.assertIsNotNone(rep.writeback)
            assert rep.writeback is not None
            self.assertTrue(rep.writeback.changed)
            assert rep.writeback.snapshot_path is not None
            self.assertEqual(Path(rep.writeback.snapshot_path).read_bytes(), orig_bytes)
            self.assertNotIn(b"\r\n", pcb_path.read_bytes())

            # Standalone STRING silkscreens remain intact & non-overlapping
            reloaded = load_pcb_file(pcb_path)
            self.assertEqual(len(reloaded.silkscreen_texts), 9)
            post = audit_silkscreen(reloaded)
            self.assertEqual(post.total_conflicts, 0)
            self.assertEqual(post.total_issues, 0)

            if LIVE_CLI is not None:
                self.assertTrue(rep.writeback.format_ok)
                self.assertEqual(rep.writeback.preexisting_error_count, 1)
                self._verify_headless_open(dst / "current_0_20ma_board.eprj3")

    def test_real_usb_hub_board_silkscreen_via_cli(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dst = Path(td) / "usb_hub_board"
            shutil.copytree(ROOT / "samples" / "usb_hub_board", dst)
            out_json = Path(td) / "silkscreen_report.json"

            argv = ["silkscreen", str(dst), "--out", str(out_json)]
            if LIVE_CLI is None:
                argv.append("--no-validate")
            pcb_bytes_before = (dst / "pcb" / "PCB1.epcb2").read_bytes()

            # P0-1: real write-back without a preview execution token is
            # refused (exit 1, zero writes).
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli_main(argv)
            self.assertEqual(code, 1)
            refused = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(refused["error_code"], "AUTHORIZATION_TOKEN_MISSING")
            self.assertEqual((dst / "pcb" / "PCB1.epcb2").read_bytes(), pcb_bytes_before)

            # Preview issues the token; executing with it proceeds.
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli_main([*argv, "--dry-run"])
            self.assertEqual(code, 0)
            preview = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual((dst / "pcb" / "PCB1.epcb2").read_bytes(), pcb_bytes_before)

            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli_main([*argv, "--execution-token", preview["execution_token"]])
            self.assertEqual(code, 0)

            payload = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(payload["project"], "usb_hub_board")
            self.assertEqual(payload["board_count"], 1)
            board = payload["boards"][0]
            self.assertGreaterEqual(board["before"]["total_conflict_count"], 20)
            self.assertEqual(board["after"]["total_conflict_count"], 0)
            self.assertEqual(board["after"]["total_issue_count"], 0)
            self.assertEqual(board["summary"]["conflict_reduction_pct"], 100.0)
            self.assertGreaterEqual(board["summary"]["after_unified_orientation_pct"], 95.0)
            self.assertLessEqual(board["summary"]["after_max_dist_to_comp_mil"], 15.0)
            self.assertIsNotNone(board["writeback"]["snapshot_path"])
            self.assertTrue(Path(board["writeback"]["snapshot_path"]).is_file())
            if LIVE_CLI is not None:
                self.assertTrue(board["writeback"]["format_ok"])
                self._verify_headless_open(dst / "usb_hub_board.eprj3")


if __name__ == "__main__":
    unittest.main()
