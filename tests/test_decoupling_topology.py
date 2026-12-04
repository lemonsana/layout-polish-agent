"""Unit tests for M3 decoupling BFS copper-topology & GND-via checker.

Covers:
  1. Synthetic fault-injection & clean-baseline topology matrices (good order, reversed order
     across single/multi-layer & side-stub, series daisy-chains vs parallel stars & 4-layer
     power planes, multi-ground GND via distances, power source tiers, empty/unrouted boards).
  2. Regression verification on all 3 real `.eprj3` hardware boards + CLI `audit` output.

Run with standard library only:
    PYTHONPATH=src python -m unittest discover -s tests -v
"""

from __future__ import annotations

import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.checkers.decoupling import audit_decoupling, check_decoupling
from layout_polish.cli import main as cli_main
from layout_polish.parser.eprj3_loader import (
    ComponentItem,
    CopperPour,
    PadWorld,
    PcbModel,
    TrackSegment,
    ViaItem,
    load_eprj3_project,
)

MM_TO_MIL = 1.0 / 0.0254


def _mm(val_mm: float) -> float:
    return val_mm * MM_TO_MIL


def _make_pad(
    comp_id: str,
    des: str,
    pad_num: str,
    net: str,
    x_mm: float,
    y_mm: float,
    layer_id: int = 1,
    width_mil: float = 24.0,
    height_mil: float = 24.0,
    is_th: bool = False,
) -> PadWorld:
    return PadWorld(
        component_id=comp_id,
        designator=des,
        pad_id=f"{comp_id}_p{pad_num}",
        pad_num=pad_num,
        net_name=net,
        layer_id=layer_id,
        x=_mm(x_mm),
        y=_mm(y_mm),
        width=width_mil,
        height=height_mil,
        is_through_hole=is_th,
    )


def _make_ic(
    des: str,
    pwr_pins: list[tuple[str, str, float, float]],
    gnd_xy: tuple[float, float] = (0.0, -4.0),
    gnd_net: str = "GND",
    layer_id: int = 1,
) -> ComponentItem:
    cid = f"comp_{des}"
    pads = [_make_pad(cid, des, num, net, x, y, layer_id=layer_id) for num, net, x, y in pwr_pins]
    # Pad up to >= 4 pads so component qualifies as an IC
    pads.append(_make_pad(cid, des, "GND", gnd_net, gnd_xy[0], gnd_xy[1], layer_id=layer_id))
    idx = 10
    while len(pads) < 4:
        pads.append(_make_pad(cid, des, str(idx), f"SIG_{des}_{idx}", gnd_xy[0] + idx, gnd_xy[1] - 2.0, layer_id=layer_id))
        idx += 1
    cx = pwr_pins[0][2] if pwr_pins else 0.0
    cy = pwr_pins[0][3] if pwr_pins else 0.0
    return ComponentItem(
        comp_id=cid,
        designator=des,
        footprint_uuid="fp_ic",
        layer_id=layer_id,
        x=_mm(cx),
        y=_mm(cy),
        angle=0.0,
        pads=pads,
    )


def _make_cap(
    des: str,
    pwr_net: str,
    pwr_xy: tuple[float, float],
    gnd_xy: tuple[float, float],
    gnd_net: str = "GND",
    layer_id: int = 1,
    is_th: bool = False,
) -> ComponentItem:
    cid = f"comp_{des}"
    p1 = _make_pad(cid, des, "1", pwr_net, pwr_xy[0], pwr_xy[1], layer_id=layer_id, is_th=is_th)
    p2 = _make_pad(cid, des, "2", gnd_net, gnd_xy[0], gnd_xy[1], layer_id=layer_id, is_th=is_th)
    return ComponentItem(
        comp_id=cid,
        designator=des,
        footprint_uuid="fp_cap",
        layer_id=layer_id,
        x=_mm((pwr_xy[0] + gnd_xy[0]) * 0.5),
        y=_mm((pwr_xy[1] + gnd_xy[1]) * 0.5),
        angle=0.0,
        pads=[p1, p2],
    )


def _make_connector(des: str, net: str, xy: tuple[float, float], gnd_xy: tuple[float, float] = (0.0, -5.0)) -> ComponentItem:
    cid = f"comp_{des}"
    return ComponentItem(
        comp_id=cid,
        designator=des,
        footprint_uuid="fp_conn",
        layer_id=1,
        x=_mm(xy[0]),
        y=_mm(xy[1]),
        angle=0.0,
        pads=[
            _make_pad(cid, des, "1", net, xy[0], xy[1], is_th=True),
            _make_pad(cid, des, "2", "GND", gnd_xy[0], gnd_xy[1], is_th=True),
        ],
    )


def _make_ldo(des: str, vin_net: str, vout_net: str, vin_xy: tuple[float, float], vout_xy: tuple[float, float]) -> ComponentItem:
    cid = f"comp_{des}"
    return ComponentItem(
        comp_id=cid,
        designator=des,
        footprint_uuid="fp_ldo",
        layer_id=1,
        x=_mm(vout_xy[0]),
        y=_mm(vout_xy[1]),
        angle=0.0,
        pads=[
            _make_pad(cid, des, "1", vin_net, vin_xy[0], vin_xy[1]),
            _make_pad(cid, des, "2", "GND", vin_xy[0], vin_xy[1] - 2.0),
            _make_pad(cid, des, "3", "EN", vin_xy[0], vin_xy[1] + 2.0),
            _make_pad(cid, des, "4", "", vout_xy[0], vout_xy[1] - 2.0),
            _make_pad(cid, des, "5", vout_net, vout_xy[0], vout_xy[1]),
        ],
    )


def _make_track(
    tid: str,
    net: str,
    p1_mm: tuple[float, float],
    p2_mm: tuple[float, float],
    layer_id: int = 1,
    width_mil: float = 12.0,
) -> TrackSegment:
    return TrackSegment(
        line_id=tid,
        net_name=net,
        layer_id=layer_id,
        x1=_mm(p1_mm[0]),
        y1=_mm(p1_mm[1]),
        x2=_mm(p2_mm[0]),
        y2=_mm(p2_mm[1]),
        width=width_mil,
    )


def _make_via(vid: str, net: str, xy_mm: tuple[float, float], diameter: float = 24.0) -> ViaItem:
    return ViaItem(
        via_id=vid,
        net_name=net,
        x=_mm(xy_mm[0]),
        y=_mm(xy_mm[1]),
        diameter=diameter,
        hole_diameter=12.0,
    )


def _build_pcb(
    comps: list[ComponentItem],
    tracks: list[TrackSegment],
    vias: list[ViaItem],
    pours: list[CopperPour] | None = None,
    nets: list[str] | None = None,
) -> PcbModel:
    comp_map = {c.comp_id: c for c in comps}
    inferred_nets: set[str] = set(nets or [])
    for c in comps:
        for p in c.pads:
            if p.net_name:
                inferred_nets.add(p.net_name)
    for t in tracks:
        if t.net_name:
            inferred_nets.add(t.net_name)
    return PcbModel(
        pcb_path=Path("synthetic.epcb2"),
        title="SyntheticBoard",
        components=comp_map,
        tracks=tracks,
        vias=vias,
        pours=list(pours or []),
        nets=sorted(inferred_nets),
    )


class TestDecouplingSyntheticTopology(unittest.TestCase):
    def test_good_order_trunk_cap_ic_and_close_gnd_via_has_zero_issues(self) -> None:
        """Ideal routing: J1 -> C1 -> U1.1 (both segmented & single pass-through trace) + close GND via."""
        # Case A: segmented trace J1(0,0) -> C1(10,0) -> U1.1(12.5,0)
        j1 = _make_connector("J1", "+3V3", (0.0, 0.0))
        c1 = _make_cap("C1", "+3V3", (10.0, 0.0), (10.0, -1.5))
        u1 = _make_ic("U1", [("1", "+3V3", 12.5, 0.0)])
        v_gnd = _make_via("vg1", "GND", (10.0, -2.5))  # 1.0mm from C1 GND pad
        pcb = _build_pcb(
            [j1, c1, u1],
            [_make_track("t1", "+3V3", (0.0, 0.0), (10.0, 0.0)), _make_track("t2", "+3V3", (10.0, 0.0), (12.5, 0.0))],
            [v_gnd],
        )
        res = audit_decoupling(pcb, max_dist_mm=5.0, max_gnd_via_dist_mm=3.0)
        self.assertEqual(res.issues, [])
        self.assertEqual(res.checked_ic_pins, 1)
        self.assertEqual(res.checked_caps, 1)
        self.assertAlmostEqual(res.cap_gnd_via_distances_mm["C1"] or 0.0, 1.0, places=1)

        # Case B: single continuous unsplit track passing straight through C1 into U1.1
        pcb_unsplit = _build_pcb(
            [j1, c1, u1],
            [_make_track("t_full", "+3V3", (0.0, 0.0), (12.5, 0.0))],
            [v_gnd],
        )
        self.assertEqual(check_decoupling(pcb_unsplit), [])

        # Case C: LDO U2 (+5V -> +3V3) output pad is identified as source, NOT load pin
        j_in = _make_connector("J1", "+5V", (0.0, 0.0))
        c_in = _make_cap("C1", "+5V", (4.0, 0.0), (4.0, -1.5))
        ldo = _make_ldo("U2", "+5V", "+3V3", (6.5, 0.0), (10.0, 0.0))
        c_dec = _make_cap("C2", "+3V3", (20.0, 0.0), (20.0, -1.5))
        u_load = _make_ic("U1", [("1", "+3V3", 22.0, 0.0)])
        pcb_ldo = _build_pcb(
            [j_in, c_in, ldo, c_dec, u_load],
            [
                _make_track("t1", "+5V", (0.0, 0.0), (4.0, 0.0)),
                _make_track("t2", "+5V", (4.0, 0.0), (6.5, 0.0)),
                _make_track("t3", "+3V3", (10.0, 0.0), (20.0, 0.0)),
                _make_track("t4", "+3V3", (20.0, 0.0), (22.0, 0.0)),
            ],
            [_make_via("vg1", "GND", (4.0, -2.5)), _make_via("vg2", "GND", (20.0, -2.5))],
        )
        res_ldo = audit_decoupling(pcb_ldo)
        self.assertEqual(res_ldo.issues, [])
        self.assertTrue(any("regulator:U2.5" in s for s in res_ldo.power_sources_by_net.get("+3V3", [])))

    def test_reversed_order_trunk_ic_cap_detected_single_multi_layer_and_stub(self) -> None:
        """Detect Trunk -> IC -> Cap across segmented, unsplit, 2-layer via-bridged, and long side-stub routing."""
        # 1. Single-layer continuous pass-through trace: J1(0,0) -> U1.1(10,0) -> C1(12.5,0)
        j1 = _make_connector("J1", "+3V3", (0.0, 0.0))
        u1 = _make_ic("U1", [("1", "+3V3", 10.0, 0.0)])
        c1 = _make_cap("C1", "+3V3", (12.5, 0.0), (12.5, -1.5))
        v_gnd = _make_via("vg1", "GND", (12.5, -2.5))
        pcb_rev = _build_pcb(
            [j1, u1, c1],
            [_make_track("t_full", "+3V3", (0.0, 0.0), (12.5, 0.0))],
            [v_gnd],
        )
        issues = check_decoupling(pcb_rev)
        rev_issues = [i for i in issues if i.issue_type == "REVERSED_ORDER"]
        self.assertEqual(len(rev_issues), 1)
        self.assertEqual(rev_issues[0].ic_designator, "U1")
        self.assertEqual(rev_issues[0].nearest_cap, "C1")
        self.assertEqual(rev_issues[0].severity, "ERROR")
        self.assertEqual(rev_issues[0].routing_path, ["J1.1", "U1.1", "C1.1"])

        # 2. Two-layer routing: J1(L1) -> via1 -> (L2) -> via2 -> U1.1(L1) -> C1(L1)
        pcb_2l = _build_pcb(
            [j1, u1, c1],
            [
                _make_track("t1", "+3V3", (0.0, 0.0), (3.0, 0.0), layer_id=1),
                _make_track("t2", "+3V3", (3.0, 0.0), (8.0, 0.0), layer_id=2),
                _make_track("t3", "+3V3", (8.0, 0.0), (10.0, 0.0), layer_id=1),
                _make_track("t4", "+3V3", (10.0, 0.0), (12.5, 0.0), layer_id=1),
            ],
            [_make_via("vp1", "+3V3", (3.0, 0.0)), _make_via("vp2", "+3V3", (8.0, 0.0)), v_gnd],
        )
        rev_2l = [i for i in check_decoupling(pcb_2l) if i.issue_type == "REVERSED_ORDER"]
        self.assertEqual(len(rev_2l), 1)
        self.assertIn("U1.1", rev_2l[0].routing_path)
        self.assertIn("C1.1", rev_2l[0].routing_path)
        self.assertLess(rev_2l[0].routing_path.index("U1.1"), rev_2l[0].routing_path.index("C1.1"))

        # 3. Long dead-end side-stub: J1(0,0) -> junction(9,0) -> U1.1(9.8,0) (0.8mm), junction -> C1(9,3.5) (3.5mm)
        u_stub = _make_ic("U1", [("1", "+3V3", 9.8, 0.0)])
        c_stub = _make_cap("C1", "+3V3", (9.0, 3.5), (9.0, 5.0))
        pcb_stub = _build_pcb(
            [j1, u_stub, c_stub],
            [
                _make_track("t1", "+3V3", (0.0, 0.0), (9.0, 0.0)),
                _make_track("t2", "+3V3", (9.0, 0.0), (9.8, 0.0)),
                _make_track("t3", "+3V3", (9.0, 0.0), (9.0, 3.5)),
            ],
            [_make_via("vg_s", "GND", (9.0, 5.8))],
        )
        rev_stub = [i for i in check_decoupling(pcb_stub) if i.issue_type == "REVERSED_ORDER"]
        self.assertEqual(len(rev_stub), 1)

    def test_daisy_chained_capacitors_detected_and_parallel_star_and_plane_allowed(self) -> None:
        """Detect series daisy-chain (C1->C2->C3) while allowing parallel stars & 4-layer power planes."""
        j1 = _make_connector("J1", "+3V3", (0.0, 0.0))
        c1 = _make_cap("C1", "+3V3", (6.0, 0.0), (6.0, -1.5))
        c2 = _make_cap("C2", "+3V3", (9.0, 0.0), (9.0, -1.5))
        c3 = _make_cap("C3", "+3V3", (12.0, 0.0), (12.0, -1.5))
        u1 = _make_ic("U1", [("1", "+3V3", 14.0, 0.0)])
        vias = [
            _make_via("vg1", "GND", (6.0, -2.5)),
            _make_via("vg2", "GND", (9.0, -2.5)),
            _make_via("vg3", "GND", (12.0, -2.5)),
        ]
        # 1. Three caps chained in series before IC: J1 -> C1 -> C2 -> C3 -> U1.1
        pcb_chain = _build_pcb(
            [j1, c1, c2, c3, u1],
            [
                _make_track("t1", "+3V3", (0.0, 0.0), (6.0, 0.0)),
                _make_track("t2", "+3V3", (6.0, 0.0), (9.0, 0.0)),
                _make_track("t3", "+3V3", (9.0, 0.0), (12.0, 0.0)),
                _make_track("t4", "+3V3", (12.0, 0.0), (14.0, 0.0)),
            ],
            vias,
        )
        issues_chain = check_decoupling(pcb_chain)
        daisy = [i for i in issues_chain if i.issue_type == "DAISY_CHAIN"]
        self.assertEqual(len(daisy), 1)
        self.assertEqual(daisy[0].daisy_chain_caps, ["C1", "C2", "C3"])
        self.assertEqual(daisy[0].ic_designator, "U1")
        self.assertEqual([i for i in issues_chain if i.issue_type == "REVERSED_ORDER"], [])

        # 2. Combined fault: reversed order + tail daisy-chain (J1 -> U1.1 -> C1 -> C2)
        u_rev = _make_ic("U1", [("1", "+3V3", 6.0, 0.0)])
        c_tail1 = _make_cap("C1", "+3V3", (8.5, 0.0), (8.5, -1.5))
        c_tail2 = _make_cap("C2", "+3V3", (11.0, 0.0), (11.0, -1.5))
        pcb_both = _build_pcb(
            [j1, u_rev, c_tail1, c_tail2],
            [
                _make_track("t1", "+3V3", (0.0, 0.0), (6.0, 0.0)),
                _make_track("t2", "+3V3", (6.0, 0.0), (8.5, 0.0)),
                _make_track("t3", "+3V3", (8.5, 0.0), (11.0, 0.0)),
            ],
            [_make_via("vg1", "GND", (8.5, -2.5)), _make_via("vg2", "GND", (11.0, -2.5))],
        )
        both_types = {i.issue_type for i in check_decoupling(pcb_both)}
        self.assertIn("REVERSED_ORDER", both_types)
        self.assertIn("DAISY_CHAIN", both_types)

        # 3. Parallel star (GOOD): J1 -> split(8,0) -> [C1(10,1.5) || C2(10,-1.5)] -> merge(12,0) -> U1(13.5,0)
        c_p1 = _make_cap("C1", "+3V3", (10.0, 1.5), (10.0, 3.0))
        c_p2 = _make_cap("C2", "+3V3", (10.0, -1.5), (10.0, -3.0))
        u_par = _make_ic("U1", [("1", "+3V3", 13.5, 0.0)])
        pcb_par = _build_pcb(
            [j1, c_p1, c_p2, u_par],
            [
                _make_track("t0", "+3V3", (0.0, 0.0), (8.0, 0.0)),
                _make_track("t1", "+3V3", (8.0, 0.0), (10.0, 1.5)),
                _make_track("t2", "+3V3", (8.0, 0.0), (10.0, -1.5)),
                _make_track("t3", "+3V3", (10.0, 1.5), (12.0, 0.0)),
                _make_track("t4", "+3V3", (10.0, -1.5), (12.0, 0.0)),
                _make_track("t5", "+3V3", (12.0, 0.0), (13.5, 0.0)),
            ],
            [_make_via("vg1", "GND", (10.0, 3.8)), _make_via("vg2", "GND", (10.0, -3.8))],
        )
        self.assertEqual(check_decoupling(pcb_par), [])

        # 4. 4-layer inner power plane (L15 POUR): independent vias -> C1 -> U1.1 and C2 -> U1.2 (GOOD)
        pour_3v3 = CopperPour(
            pour_id="pour_l15",
            net_name="+3V3",
            layer_id=15,
            name="PWR_3V3",
            path=[["R", _mm(-5.0), _mm(25.0), _mm(40.0), _mm(40.0), 0, 0]],
        )
        u_dual = _make_ic("U1", [("1", "+3V3", 10.0, 5.0), ("2", "+3V3", 10.0, 15.0)])
        c_a = _make_cap("C1", "+3V3", (8.0, 5.0), (8.0, 3.5))
        c_b = _make_cap("C2", "+3V3", (8.0, 15.0), (8.0, 13.5))
        pcb_4l = _build_pcb(
            [u_dual, c_a, c_b],
            [
                _make_track("t1", "+3V3", (6.0, 5.0), (8.0, 5.0)),
                _make_track("t2", "+3V3", (8.0, 5.0), (10.0, 5.0)),
                _make_track("t3", "+3V3", (6.0, 15.0), (8.0, 15.0)),
                _make_track("t4", "+3V3", (8.0, 15.0), (10.0, 15.0)),
            ],
            [
                _make_via("vp1", "+3V3", (6.0, 5.0)),
                _make_via("vp2", "+3V3", (6.0, 15.0)),
                _make_via("vg1", "GND", (8.0, 2.5)),
                _make_via("vg2", "GND", (8.0, 12.5)),
            ],
            pours=[pour_3v3],
        )
        res_4l = audit_decoupling(pcb_4l)
        self.assertEqual(res_4l.issues, [])
        self.assertTrue(any("power_plane:" in s for s in res_4l.power_sources_by_net.get("+3V3", [])))

    def test_gnd_via_distance_same_net_filtering_and_through_hole(self) -> None:
        """GND via check enforces same-net matching (AGND vs DGND), detects missing vias, and exempts TH caps."""
        j1 = _make_connector("J1", "AVDD", (0.0, 0.0))
        c_agnd = _make_cap("C1", "AVDD", (8.0, 0.0), (8.0, -1.5), gnd_net="AGND")
        u_ana = _make_ic("U1", [("1", "AVDD", 10.0, 0.0)], gnd_net="AGND")
        # DGND via is only 0.5mm away, but AGND via is 5.0mm away -> must measure AGND via!
        pcb = _build_pcb(
            [j1, c_agnd, u_ana],
            [_make_track("t1", "AVDD", (0.0, 0.0), (8.0, 0.0)), _make_track("t2", "AVDD", (8.0, 0.0), (10.0, 0.0))],
            [_make_via("v_dgnd", "DGND", (8.0, -2.0)), _make_via("v_agnd", "AGND", (8.0, -6.5))],
        )
        issues = check_decoupling(pcb, max_gnd_via_dist_mm=3.0)
        gnd_issues = [i for i in issues if i.issue_type == "GND_VIA_TOO_FAR"]
        self.assertEqual(len(gnd_issues), 1)
        self.assertEqual(gnd_issues[0].gnd_net, "AGND")
        self.assertEqual(gnd_issues[0].nearest_gnd_via_id, "v_agnd")
        self.assertAlmostEqual(gnd_issues[0].gnd_via_distance_mm or 0.0, 5.0, places=1)
        # Relax threshold to 6.0mm -> passes
        self.assertEqual(check_decoupling(pcb, max_gnd_via_dist_mm=6.0), [])

        # Missing AGND via completely (only DGND via present) -> MISSING_GND_VIA
        pcb_no_agnd_via = _build_pcb(
            [j1, c_agnd, u_ana],
            [_make_track("t1", "AVDD", (0.0, 0.0), (8.0, 0.0)), _make_track("t2", "AVDD", (8.0, 0.0), (10.0, 0.0))],
            [_make_via("v_dgnd", "DGND", (8.0, -2.0))],
        )
        miss_via = [i for i in check_decoupling(pcb_no_agnd_via) if i.issue_type == "MISSING_GND_VIA"]
        self.assertEqual(len(miss_via), 1)
        self.assertEqual(miss_via[0].gnd_net, "AGND")

        # Through-hole cap with zero GND vias -> exempt (0.0mm)
        c_th = _make_cap("C2", "AVDD", (8.0, 0.0), (8.0, -2.5), gnd_net="AGND", is_th=True)
        pcb_th = _build_pcb(
            [j1, c_th, u_ana],
            [_make_track("t1", "AVDD", (0.0, 0.0), (8.0, 0.0)), _make_track("t2", "AVDD", (8.0, 0.0), (10.0, 0.0))],
            [],
        )
        res_th = audit_decoupling(pcb_th)
        self.assertEqual(res_th.issues, [])
        self.assertEqual(res_th.cap_gnd_via_distances_mm["C2"], 0.0)

    def test_power_source_fallback_and_hints(self) -> None:
        """Tier-3 fallback (power via / open trunk entry) and explicit `power_source_hints` work cleanly."""
        u1 = _make_ic("U1", [("1", "+3V3", 6.0, 0.0)])
        c1 = _make_cap("C1", "+3V3", (8.5, 0.0), (8.5, -1.5))
        v_gnd = _make_via("vg", "GND", (8.5, -2.5))

        # Tier-3b: power via as root (Power Via -> U1.1 -> C1)
        pcb_via_root = _build_pcb(
            [u1, c1],
            [_make_track("t1", "+3V3", (0.0, 0.0), (6.0, 0.0)), _make_track("t2", "+3V3", (6.0, 0.0), (8.5, 0.0))],
            [_make_via("vp_root", "+3V3", (0.0, 0.0)), v_gnd],
        )
        res_via = audit_decoupling(pcb_via_root)
        self.assertEqual([i.issue_type for i in res_via.issues], ["REVERSED_ORDER"])
        self.assertTrue(any("power_via:" in s for s in res_via.power_sources_by_net.get("+3V3", [])))

        # Tier-3c: open trunk vertex as root (no connector, no power via)
        pcb_open_root = _build_pcb(
            [u1, c1],
            [
                _make_track("t1", "+3V3", (0.0, 0.0), (6.0, 0.0), width_mil=20.0),
                _make_track("t2", "+3V3", (6.0, 0.0), (8.5, 0.0), width_mil=10.0),
            ],
            [v_gnd],
        )
        res_open = audit_decoupling(pcb_open_root)
        self.assertEqual([i.issue_type for i in res_open.issues], ["REVERSED_ORDER"])

        # Explicit power_source_hints overrides direction: if TP1 at x=12 feeds C1(8.5) -> U1(6.0), order is GOOD!
        tp1 = _make_connector("TP1", "+3V3", (12.0, 0.0))
        pcb_hint = _build_pcb(
            [tp1, u1, c1],
            [
                _make_track("t1", "+3V3", (12.0, 0.0), (8.5, 0.0)),
                _make_track("t2", "+3V3", (8.5, 0.0), (6.0, 0.0)),
            ],
            [v_gnd],
        )
        res_hint = audit_decoupling(pcb_hint, power_source_hints={"+3V3": ["TP1"]})
        self.assertEqual(res_hint.issues, [])

    def test_abnormal_boundaries_empty_unrouted_missing_cap_and_usb_exclusion(self) -> None:
        """Empty board, unrouted net, disconnected pin, missing cap, and USB connector exclusion never crash."""
        # 1. Empty board
        empty_pcb = PcbModel(pcb_path=Path("empty.epcb2"), title="Empty")
        res_empty = audit_decoupling(empty_pcb)
        self.assertEqual(res_empty.issues, [])
        self.assertEqual(res_empty.checked_ic_pins, 0)

        # 2. Unrouted board (0 tracks/vias/pours) -> UNROUTED + MISSING_GND_VIA, no crash
        u1 = _make_ic("U1", [("1", "+3V3", 5.0, 0.0)])
        c1 = _make_cap("C1", "+3V3", (7.0, 0.0), (7.0, -1.5))
        unrouted = _build_pcb([u1, c1], [], [])
        unrouted_types = {i.issue_type for i in check_decoupling(unrouted)}
        self.assertIn("UNROUTED", unrouted_types)
        self.assertIn("MISSING_GND_VIA", unrouted_types)

        # 3. Missing cap on power net -> MISSING_CAP
        missing_cap_pcb = _build_pcb([u1], [], [])
        miss = check_decoupling(missing_cap_pcb)
        self.assertEqual([i.issue_type for i in miss], ["MISSING_CAP"])

        # 4. USB receptacle (`USB1`, 6 pads) is NOT misclassified as an IC
        usb1 = ComponentItem(
            comp_id="comp_USB1",
            designator="USB1",
            footprint_uuid="fp_usb",
            layer_id=1,
            x=0.0,
            y=0.0,
            angle=0.0,
            pads=[_make_pad("comp_USB1", "USB1", str(k), "VBUS" if k <= 2 else "GND", float(k), 0.0) for k in range(1, 7)],
        )
        res_usb = audit_decoupling(_build_pcb([usb1], [], []))
        self.assertEqual(res_usb.checked_ic_pins, 0)
        self.assertEqual(res_usb.issues, [])


class TestDecouplingRealBoards(unittest.TestCase):
    def test_real_stm32f405_board_m3_topology(self) -> None:
        """Real board 1 (STM32F405): buck inductor source, reversed U5/U3, daisy chains & C12 far GND via."""
        pcb = load_eprj3_project(ROOT / "samples" / "stm32f405_board").pcbs[0]
        res = audit_decoupling(pcb, max_dist_mm=5.0, max_gnd_via_dist_mm=3.0)

        # Power sources accurately identified
        self.assertTrue(any("L1.2" in s for s in res.power_sources_by_net.get("+3V3", [])))
        self.assertTrue(any("U1.2" in s for s in res.power_sources_by_net.get("+5V", [])))

        # USB1/USB2 connectors excluded from IC checks
        self.assertEqual([i for i in res.issues if i.ic_designator.startswith("USB")], [])

        # Good pin U4.48 (L1 -> via -> C12 -> U4.48) must NOT be flagged as REVERSED_ORDER
        rev_pins = {(i.ic_designator, i.ic_pad_num) for i in res.issues if i.issue_type == "REVERSED_ORDER"}
        self.assertNotIn(("U4", "48"), rev_pins)
        # Real reversed pins must be caught
        self.assertIn(("U5", "8"), rev_pins)
        self.assertIn(("U3", "1"), rev_pins)

        # Real daisy chains caught (e.g., C15->C16 at U5, C2->C1 at U3)
        chains = [tuple(i.daisy_chain_caps) for i in res.issues if i.issue_type == "DAISY_CHAIN"]
        self.assertIn(("C15", "C16"), chains)
        self.assertIn(("C2", "C1"), chains)

        # C12 has GND via 8.77mm away (>3.0mm), while C10/C21 have close GND vias (<2.0mm)
        gnd_far_caps = {i.nearest_cap for i in res.issues if i.issue_type == "GND_VIA_TOO_FAR"}
        self.assertIn("C12", gnd_far_caps)
        self.assertNotIn("C10", gnd_far_caps)
        self.assertNotIn("C21", gnd_far_caps)
        self.assertGreater(res.cap_gnd_via_distances_mm["C12"] or 0.0, 8.0)

    def test_real_current_0_20ma_board_m3_topology(self) -> None:
        """Real board 2 (0-20mA mixed-signal): LDO U2.5 source, U6.4/U7.4 good order, VBUS 4-cap chain."""
        pcb = load_eprj3_project(ROOT / "samples" / "current_0_20ma_board").pcbs[0]
        res = audit_decoupling(pcb, max_dist_mm=5.0, max_gnd_via_dist_mm=3.0)

        self.assertTrue(any("U2.5" in s for s in res.power_sources_by_net.get("+3V3", [])))
        self.assertTrue(any("USB1" in s for s in res.power_sources_by_net.get("VBUS", [])))

        # LDO output U2.5 is NOT checked as a load IC pin
        self.assertEqual([i for i in res.issues if i.ic_designator == "U2" and i.power_net == "+3V3"], [])

        # Good pins U6.4 (C16 -> U6.4) and U7.4 (C20 -> U7.4) are NOT reversed
        rev_pins = {(i.ic_designator, i.ic_pad_num) for i in res.issues if i.issue_type == "REVERSED_ORDER"}
        self.assertNotIn(("U6", "4"), rev_pins)
        self.assertNotIn(("U7", "4"), rev_pins)
        # Real reversed pins caught
        self.assertIn(("U3", "5"), rev_pins)
        self.assertIn(("U5", "3"), rev_pins)
        self.assertIn(("U8", "5"), rev_pins)

        # Real 4-cap VBUS daisy-chain caught; distant LDO output bank C7->C8 excluded
        chains = [tuple(i.daisy_chain_caps) for i in res.issues if i.issue_type == "DAISY_CHAIN"]
        self.assertIn(("C2", "C1", "C5", "C6"), chains)
        self.assertIn(("C9", "C10"), chains)
        self.assertNotIn(("C7", "C8"), chains)

    def test_real_usb_hub_board_m3_topology_and_cli_audit(self) -> None:
        """Real board 3 (USB Hub): 3-cap +5V chain, U8.16 reversed, VBUS1/2 missing cap, and CLI audit JSON."""
        board_dir = ROOT / "samples" / "usb_hub_board"
        pcb = load_eprj3_project(board_dir).pcbs[0]
        res = audit_decoupling(pcb, max_dist_mm=5.0, max_gnd_via_dist_mm=3.0)

        self.assertTrue(any("U2.5" in s for s in res.power_sources_by_net.get("+3V3", [])))
        self.assertTrue(any("U6.1" in s for s in res.power_sources_by_net.get("VBUS1", [])))
        self.assertTrue(any("U7.1" in s for s in res.power_sources_by_net.get("VBUS2", [])))

        chains = [tuple(i.daisy_chain_caps) for i in res.issues if i.issue_type == "DAISY_CHAIN"]
        self.assertIn(("C21", "C22", "C20"), chains)
        self.assertIn(("C24", "C23"), chains)

        rev_pins = {(i.ic_designator, i.ic_pad_num) for i in res.issues if i.issue_type == "REVERSED_ORDER"}
        self.assertIn(("U8", "16"), rev_pins)
        self.assertNotIn(("U9", "13"), rev_pins)  # U9.13 is TOO_FAR, not falsely blamed on U3's C7

        missing_nets = {(i.ic_designator, i.power_net) for i in res.issues if i.issue_type == "MISSING_CAP"}
        self.assertIn(("U4", "VBUS1"), missing_nets)
        self.assertIn(("U5", "VBUS2"), missing_nets)

        # CLI `audit` subcommand smoke test with --max-gnd-via-mm
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["audit", str(board_dir), "--max-decouple-mm", "5.0", "--max-gnd-via-mm", "3.0"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        m3 = payload["boards"][0]["M3_decoupling_audit"]
        self.assertEqual(m3["issue_count"], len(res.issues))
        self.assertIn("REVERSED_ORDER", m3["counts_by_type"])
        self.assertIn("DAISY_CHAIN", m3["counts_by_type"])
        self.assertIn("GND_VIA_TOO_FAR", m3["counts_by_type"])
        self.assertIn("power_sources", m3)


if __name__ == "__main__":
    unittest.main()
