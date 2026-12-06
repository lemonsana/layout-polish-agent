"""4-layer high-density PCB benchmark & power_plane modularization tests.

Constructs a realistic 4-layer high-density PCB (Top L1 / Inner1 L15 GND / Inner2 L16 Power / Bottom L2)
with >= 800 tracks, >= 300 vias, >= 70 components, inner-plane antipad holes & controlled split slots to verify:
  1. ``power_plane.py`` modular split compatibility and <= 400-line module compliance;
  2. M3 Tier-1 inner power plane recognition (``L16``) and decoupling fault accuracy;
  3. M5 multi-layer reference plane selection (``L1 -> L15``, ``L2 -> L16`` in dual-GND stackup)
     and exact 2D inner-plane slot crossing detection;
  4. End-to-end M1-M5 performance scaling benchmark on a dense 4-layer board.
"""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.checkers import (  # noqa: E402
    domain_mixing_audit,
    power_module_audit,
    power_plane,
    power_plane_models,
    split_plane_audit,
)
from layout_polish.checkers.copper_index import find_reference_layer, resolve_active_copper_layers  # noqa: E402
from layout_polish.checkers.decoupling import audit_decoupling  # noqa: E402
from layout_polish.checkers.diff_pair import audit_diff_pairs  # noqa: E402
from layout_polish.checkers.ground_plane import check_ground_system  # noqa: E402
from layout_polish.checkers.right_angle import check_right_angles  # noqa: E402
from layout_polish.optimizers.silkscreen import audit_silkscreen  # noqa: E402
from layout_polish.parser.eprj3_loader import (  # noqa: E402
    ComponentItem,
    CopperPour,
    PadWorld,
    PcbModel,
    SilkscreenItem,
    TrackSegment,
    ViaItem,
)

MM = 1.0 / 0.0254  # 1 mm in mil (~39.3701)


def _rect_ring(x1: float, y1: float, x2: float, y2: float) -> list[tuple[float, float]]:
    return [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]


def _make_comp(
    comp_id: str,
    designator: str,
    x: float,
    y: float,
    pads_spec: list[tuple[str, str, float, float, float, float]],
    *,
    layer_id: int = 1,
    attrs: dict[str, object] | None = None,
    with_silk: bool = True,
) -> ComponentItem:
    pads = [
        PadWorld(
            component_id=comp_id,
            designator=designator,
            pad_id=f"{comp_id}_p{pnum}",
            pad_num=pnum,
            net_name=net,
            layer_id=layer_id,
            x=px,
            y=py,
            width=w,
            height=h,
        )
        for pnum, net, px, py, w, h in pads_spec
    ]
    silk = (
        SilkscreenItem(
            attr_id=f"attr_{comp_id}",
            component_id=comp_id,
            designator=designator,
            layer_id=3 if layer_id == 1 else 4,
            x=x - 30.0,
            y=y + 70.0,
            angle=0.0,
            font_size=35.0,
            stroke_width=6.0,
            visible=True,
        )
        if with_silk
        else None
    )
    return ComponentItem(
        comp_id=comp_id,
        designator=designator,
        footprint_uuid="",
        layer_id=layer_id,
        x=x,
        y=y,
        angle=0.0,
        attrs=dict(attrs or {}),
        pads=pads,
        silkscreen=silk,
    )


def _build_four_layer_high_density_board(*, dual_gnd_planes: bool = False) -> PcbModel:
    """Build a 4000x3000 mil 4-layer high-density PCB benchmark model.

    Stackup:
      - L1  (TopLayer):    DCDC U1, load ICs U3..U10, high-density buses, USB/ETH diff pairs
      - L15 (Inner1):      Solid GND reference plane with antipad holes + controlled slot at x=[2450,2550]
      - L16 (Inner2):      Tier-1 split inner power planes (+3V3, +1V8) [or +GND in dual_gnd_planes mode]
      - L2  (BottomLayer): LDO U2, bottom bus routing, termination resistors, GND stitching vias
    """
    components: dict[str, ComponentItem] = {}
    tracks: list[TrackSegment] = []
    vias: list[ViaItem] = []
    nets: set[str] = {"GND", "+5V", "+3V3", "+1V8", "SW_BUCK", "USB_DP", "USB_DM", "ETH_TX_P", "ETH_TX_N", "CLK_50M"}

    # --- 1. Inner planes (L15 GND + L16 Power) ---
    l15_holes: list[list[tuple[float, float]]] = [
        # Controlled 100-mil (2.54mm) vertical slot in L15 GND at x=2450..2550, y=400..1400
        _rect_ring(2450.0, 400.0, 2550.0, 1400.0),
    ]
    # Add 24 realistic 36x36 mil antipad cutouts along power-via corridors
    for ix in range(6):
        for iy in range(4):
            ax = 1200.0 + ix * 180.0
            ay = 2100.0 + iy * 180.0
            l15_holes.append(_rect_ring(ax - 18.0, ay - 18.0, ax + 18.0, ay + 18.0))

    pours: list[CopperPour] = [
        CopperPour(
            pour_id="pour_l15_gnd",
            net_name="GND",
            layer_id=15,
            name="INNER1_GND",
            path=[["R", 20.0, 2980.0, 3960.0, 2960.0, 0, 0]],
            filled_regions=[(_rect_ring(20.0, 20.0, 3980.0, 2980.0), l15_holes)],
        ),
        CopperPour(
            pour_id="pour_l16_3v3",
            net_name="+3V3",
            layer_id=16,
            name="PWR_3V3",
            path=[["R", 20.0, 2980.0, 2860.0, 2960.0, 0, 0]],
            filled_regions=[(_rect_ring(20.0, 20.0, 2880.0, 2980.0), [])],
        ),
        CopperPour(
            pour_id="pour_l16_1v8",
            net_name="+1V8",
            layer_id=16,
            name="PWR_1V8",
            path=[["R", 2940.0, 2980.0, 1040.0, 2960.0, 0, 0]],
            filled_regions=[(_rect_ring(2940.0, 20.0, 3980.0, 2980.0), [])],
        ),
    ]
    if dual_gnd_planes:
        # Second GND plane on L16 (e.g., bottom half of Inner2) with a distinct slot at x=1600..1720
        l16_gnd_holes = [_rect_ring(1600.0, 200.0, 1720.0, 1000.0)]
        pours.append(
            CopperPour(
                pour_id="pour_l16_gnd",
                net_name="GND",
                layer_id=16,
                name="INNER2_GND",
                path=[["R", 20.0, 1300.0, 2860.0, 1280.0, 0, 0]],
                filled_regions=[(_rect_ring(20.0, 20.0, 2880.0, 1300.0), l16_gnd_holes)],
            )
        )

    # --- 2. Power modules: DCDC U1 on Top (L1) + LDO U2 on Bottom (L2) ---
    components["u1"] = _make_comp(
        "u1",
        "U1",
        500.0,
        2400.0,
        [
            ("1", "+5V", 460.0, 2430.0, 24.0, 24.0),
            ("2", "GND", 500.0, 2400.0, 36.0, 36.0),
            ("3", "SW_BUCK", 540.0, 2400.0, 24.0, 24.0),
            ("4", "+5V", 460.0, 2370.0, 24.0, 24.0),
            ("5", "+3V3", 540.0, 2370.0, 24.0, 24.0),
        ],
        layer_id=1,
        attrs={"Manufacturer Part": "SY8089AAAC"},
    )
    components["l1"] = _make_comp(
        "l1",
        "L1",
        700.0,
        2400.0,
        [("1", "SW_BUCK", 660.0, 2400.0, 40.0, 40.0), ("2", "+3V3", 740.0, 2400.0, 40.0, 40.0)],
        layer_id=1,
    )
    components["c1"] = _make_comp(
        "c1",
        "C1",
        360.0,
        2400.0,
        [("1", "+5V", 360.0, 2430.0, 24.0, 24.0), ("2", "GND", 360.0, 2370.0, 24.0, 24.0)],
        layer_id=1,
    )
    components["c2"] = _make_comp(
        "c2",
        "C2",
        860.0,
        2400.0,
        [("1", "+3V3", 860.0, 2430.0, 24.0, 24.0), ("2", "GND", 860.0, 2370.0, 24.0, 24.0)],
        layer_id=1,
    )
    tracks.append(TrackSegment("t_sw1", "SW_BUCK", 1, 540.0, 2400.0, 660.0, 2400.0, 16.0))
    tracks.append(TrackSegment("t_3v3_out", "+3V3", 1, 740.0, 2400.0, 860.0, 2430.0, 16.0))
    vias.extend(
        [
            ViaItem("v_u1_gnd1", "GND", 500.0, 2360.0, 20.0, 10.0),
            ViaItem("v_u1_gnd2", "GND", 520.0, 2420.0, 20.0, 10.0),
            ViaItem("v_c1_gnd", "GND", 360.0, 2335.0, 20.0, 10.0),
            ViaItem("v_c2_gnd", "GND", 860.0, 2335.0, 20.0, 10.0),
            ViaItem("v_3v3_feed", "+3V3", 860.0, 2465.0, 22.0, 10.0),
        ]
    )

    # Bottom-layer LDO U2 (L2) at (500, 600)
    components["u2"] = _make_comp(
        "u2",
        "U2",
        500.0,
        600.0,
        [
            ("1", "+5V", 460.0, 625.0, 24.0, 24.0),
            ("2", "GND", 500.0, 600.0, 24.0, 24.0),
            ("3", "+5V", 460.0, 575.0, 24.0, 24.0),
            ("4", "+1V8", 540.0, 625.0, 24.0, 24.0),
            ("5", "+1V8", 540.0, 575.0, 24.0, 24.0),
        ],
        layer_id=2,
        attrs={"Manufacturer Part": "TLV75733PDBVR"},
    )
    components["c3"] = _make_comp(
        "c3",
        "C3",
        380.0,
        600.0,
        [("1", "+5V", 380.0, 625.0, 24.0, 24.0), ("2", "GND", 380.0, 575.0, 24.0, 24.0)],
        layer_id=2,
    )
    components["c4"] = _make_comp(
        "c4",
        "C4",
        620.0,
        600.0,
        [("1", "+1V8", 620.0, 625.0, 24.0, 24.0), ("2", "GND", 620.0, 575.0, 24.0, 24.0)],
        layer_id=2,
    )
    vias.extend(
        [
            ViaItem("v_u2_gnd", "GND", 500.0, 565.0, 20.0, 10.0),
            ViaItem("v_c3_gnd", "GND", 380.0, 540.0, 20.0, 10.0),
            ViaItem("v_c4_gnd", "GND", 620.0, 540.0, 20.0, 10.0),
        ]
    )

    # --- 3. Load ICs fed from L16 Tier-1 power planes (U3..U7 healthy, U8..U10 injected faults) ---
    # Healthy load ICs U3..U7 on +3V3 (x in 1100..2100) and U7 on +1V8 (x=3300)
    healthy_specs = [
        ("u3", "U3", 1200.0, 2400.0, "+3V3", 1),
        ("u4", "U4", 1600.0, 2400.0, "+3V3", 1),
        ("u5", "U5", 2000.0, 2400.0, "+3V3", 1),
        ("u6", "U6", 1200.0, 1800.0, "+3V3", 2),
        ("u7", "U7", 3300.0, 2400.0, "+1V8", 1),
    ]
    for idx, (cid, des, cx, cy, pnet, lid) in enumerate(healthy_specs):
        ic_pads = [
            ("1", pnet, cx - 40.0, cy + 40.0, 20.0, 20.0),
            ("2", pnet, cx - 40.0, cy - 40.0, 20.0, 20.0),
            ("3", "GND", cx + 40.0, cy + 40.0, 20.0, 20.0),
            ("4", "GND", cx + 40.0, cy - 40.0, 20.0, 20.0),
            ("5", f"SIG_{idx}_A", cx, cy + 40.0, 18.0, 18.0),
            ("6", f"SIG_{idx}_B", cx, cy - 40.0, 18.0, 18.0),
        ]
        nets.update((f"SIG_{idx}_A", f"SIG_{idx}_B"))
        components[cid] = _make_comp(cid, des, cx, cy, ic_pads, layer_id=lid)

        # Two independent Tier-1 plane vias -> C_a -> pin 1 and C_b -> pin 2
        for k, py in enumerate((cy + 40.0, cy - 40.0)):
            cdes = f"C{10 + idx * 2 + k}"
            cap_x = cx - 110.0
            via_x = cx - 170.0
            gnd_y = py + (45.0 if k == 0 else -45.0)
            components[cdes.lower()] = _make_comp(
                cdes.lower(),
                cdes,
                cap_x,
                py,
                [("1", pnet, cap_x, py, 20.0, 20.0), ("2", "GND", cap_x, gnd_y, 20.0, 20.0)],
                layer_id=lid,
            )
            vias.append(ViaItem(f"vp_{cid}_{k}", pnet, via_x, py, 20.0, 10.0))
            vias.append(ViaItem(f"vg_{cid}_{k}", "GND", cap_x, gnd_y + (28.0 if k == 0 else -28.0), 20.0, 10.0))
            tracks.append(TrackSegment(f"tp_{cid}_{k}_a", pnet, lid, via_x, py, cap_x, py, 12.0))
            tracks.append(TrackSegment(f"tp_{cid}_{k}_b", pnet, lid, cap_x, py, cx - 40.0, py, 12.0))

    # Injected M3 fault A: U8 (+3V3) with GND_VIA_TOO_FAR on C93 (kept isolated from via fence)
    u8_x, u8_y = 2200.0, 2650.0
    components["u8"] = _make_comp(
        "u8",
        "U8",
        u8_x,
        u8_y,
        [
            ("1", "+3V3", u8_x - 30.0, u8_y, 20.0, 20.0),
            ("2", "GND", u8_x + 30.0, u8_y, 20.0, 20.0),
            ("3", "SIG_U8_A", u8_x, u8_y + 30.0, 18.0, 18.0),
            ("4", "SIG_U8_B", u8_x, u8_y - 30.0, 18.0, 18.0),
        ],
        layer_id=1,
    )
    components["c93"] = _make_comp(
        "c93",
        "C93",
        u8_x - 100.0,
        u8_y,
        [("1", "+3V3", u8_x - 100.0, u8_y, 20.0, 20.0), ("2", "GND", u8_x - 100.0, u8_y + 40.0, 20.0, 20.0)],
        layer_id=1,
    )
    vias.append(ViaItem("vp_u8", "+3V3", u8_x - 160.0, u8_y, 20.0, 10.0))
    tracks.append(TrackSegment("tp_u8_a", "+3V3", 1, u8_x - 160.0, u8_y, u8_x - 100.0, u8_y, 12.0))
    tracks.append(TrackSegment("tp_u8_b", "+3V3", 1, u8_x - 100.0, u8_y, u8_x - 30.0, u8_y, 12.0))

    # Injected M3 fault B: U9 (+3V3) REVERSED_ORDER (L16 via -> U9.1 -> C90)
    u9_x, u9_y = 1600.0, 1800.0
    components["u9"] = _make_comp(
        "u9",
        "U9",
        u9_x,
        u9_y,
        [
            ("1", "+3V3", u9_x, u9_y, 20.0, 20.0),
            ("2", "GND", u9_x + 40.0, u9_y, 20.0, 20.0),
            ("3", "SIG_U9_A", u9_x, u9_y + 40.0, 18.0, 18.0),
            ("4", "SIG_U9_B", u9_x, u9_y - 40.0, 18.0, 18.0),
        ],
        layer_id=1,
    )
    components["c90"] = _make_comp(
        "c90",
        "C90",
        u9_x + 90.0,
        u9_y,
        [("1", "+3V3", u9_x + 90.0, u9_y, 20.0, 20.0), ("2", "GND", u9_x + 90.0, u9_y - 45.0, 20.0, 20.0)],
        layer_id=1,
    )
    vias.append(ViaItem("vp_u9", "+3V3", u9_x - 100.0, u9_y, 20.0, 10.0))
    vias.append(ViaItem("vg_c90", "GND", u9_x + 90.0, u9_y - 75.0, 20.0, 10.0))
    tracks.append(TrackSegment("tp_u9_a", "+3V3", 1, u9_x - 100.0, u9_y, u9_x, u9_y, 12.0))
    tracks.append(TrackSegment("tp_u9_b", "+3V3", 1, u9_x, u9_y, u9_x + 90.0, u9_y, 12.0))

    # Injected M3 fault C: U10 (+1V8) DAISY_CHAIN (L16 via -> C91 -> C92 -> U10.1)
    u10_x, u10_y = 3500.0, 1800.0
    components["u10"] = _make_comp(
        "u10",
        "U10",
        u10_x,
        u10_y,
        [
            ("1", "+1V8", u10_x, u10_y, 20.0, 20.0),
            ("2", "GND", u10_x + 40.0, u10_y, 20.0, 20.0),
            ("3", "SIG_U10_A", u10_x, u10_y + 40.0, 18.0, 18.0),
            ("4", "SIG_U10_B", u10_x, u10_y - 40.0, 18.0, 18.0),
        ],
        layer_id=1,
    )
    components["c91"] = _make_comp(
        "c91",
        "C91",
        u10_x - 160.0,
        u10_y,
        [("1", "+1V8", u10_x - 160.0, u10_y, 20.0, 20.0), ("2", "GND", u10_x - 160.0, u10_y - 45.0, 20.0, 20.0)],
        layer_id=1,
    )
    components["c92"] = _make_comp(
        "c92",
        "C92",
        u10_x - 80.0,
        u10_y,
        [("1", "+1V8", u10_x - 80.0, u10_y, 20.0, 20.0), ("2", "GND", u10_x - 80.0, u10_y - 45.0, 20.0, 20.0)],
        layer_id=1,
    )
    vias.append(ViaItem("vp_u10", "+1V8", u10_x - 240.0, u10_y, 20.0, 10.0))
    vias.append(ViaItem("vg_c91", "GND", u10_x - 160.0, u10_y - 75.0, 20.0, 10.0))
    vias.append(ViaItem("vg_c92", "GND", u10_x - 80.0, u10_y - 75.0, 20.0, 10.0))
    tracks.append(TrackSegment("tp_u10_1", "+1V8", 1, u10_x - 240.0, u10_y, u10_x - 160.0, u10_y, 12.0))
    tracks.append(TrackSegment("tp_u10_2", "+1V8", 1, u10_x - 160.0, u10_y, u10_x - 80.0, u10_y, 12.0))
    tracks.append(TrackSegment("tp_u10_3", "+1V8", 1, u10_x - 80.0, u10_y, u10_x, u10_y, 12.0))

    # --- 4. High-speed differential pairs + controlled L15 slot crossing ---
    # USB_DP crosses the L15 GND vertical slot (x=2450..2550, y=400..1400) at y=900!
    tracks.append(TrackSegment("t_usbdp_1", "USB_DP", 1, 2200.0, 900.0, 2800.0, 900.0, 8.0))
    # USB_DM stays over solid L15 GND at y=1550 (above the slot)
    tracks.append(TrackSegment("t_usbdm_1", "USB_DM", 1, 2200.0, 1550.0, 2800.0, 1550.0, 8.0))
    # ETH_TX_P / ETH_TX_N matched pair over solid L15 GND
    tracks.append(TrackSegment("t_ethp_1", "ETH_TX_P", 1, 1000.0, 1550.0, 1600.0, 1550.0, 7.0))
    tracks.append(TrackSegment("t_ethn_1", "ETH_TX_N", 1, 1000.0, 1570.0, 1600.0, 1570.0, 7.0))
    if dual_gnd_planes:
        # Bottom-layer clock trace crossing the L16 GND slot (x=1600..1720, y=200..1000) at y=500
        tracks.append(TrackSegment("t_clk_l2", "CLK_50M", 2, 1400.0, 500.0, 1900.0, 500.0, 8.0))

    # --- 5. High-density bus routing (>= 800 segments), termination resistors (>= 50 comps), via farm (>= 300 vias) ---
    for i in range(64):
        net = f"BUS_D{i}"
        nets.add(net)
        layer = 1 if (i % 2 == 0) else 2
        row = i // 16
        col = i % 16
        base_x = 1000.0 + col * 115.0
        base_y = 200.0 + row * 280.0
        # 13-segment multi-hop bus trace per net (64 * 13 = 832 segments!)
        pts = [
            (base_x, base_y),
            (base_x + 40.0, base_y),
            (base_x + 60.0, base_y + 20.0),
            (base_x + 60.0, base_y + 80.0),
            (base_x + 80.0, base_y + 100.0),
            (base_x + 100.0, base_y + 100.0),
            (base_x + 100.0, base_y + 140.0),  # deliberate 90-degree corner for M2
            (base_x + 80.0, base_y + 160.0),
            (base_x + 40.0, base_y + 160.0),
            (base_x + 20.0, base_y + 180.0),
            (base_x + 20.0, base_y + 210.0),
            (base_x + 45.0, base_y + 235.0),
            (base_x + 75.0, base_y + 235.0),
            (base_x + 95.0, base_y + 215.0),
        ]
        # Avoid crossing the controlled L15 slot (x=2450..2550, y=400..1400) or L16 slot so slot detections stay clean
        if 2350.0 <= base_x <= 2650.0:
            pts = [(px + 420.0, py) for px, py in pts]
        if dual_gnd_planes and 1500.0 <= base_x <= 1820.0 and layer == 2:
            pts = [(px, py + 1150.0) for px, py in pts]
        for s_idx in range(len(pts) - 1):
            p1, p2 = pts[s_idx], pts[s_idx + 1]
            tracks.append(TrackSegment(f"tb_{i}_{s_idx}", net, layer, p1[0], p1[1], p2[0], p2[1], 6.0))
        vias.append(ViaItem(f"vsig_{i}_a", net, pts[0][0], pts[0][1], 18.0, 8.0))
        vias.append(ViaItem(f"vsig_{i}_b", net, pts[-1][0], pts[-1][1], 18.0, 8.0))

    # 56 termination resistors across Top and Bottom
    for r_idx in range(56):
        rx = 1000.0 + (r_idx % 14) * 180.0
        ry = 1480.0 + (r_idx // 14) * 80.0
        rlid = 1 if r_idx % 2 == 0 else 2
        rdes = f"R{r_idx + 1}"
        components[rdes.lower()] = _make_comp(
            rdes.lower(),
            rdes,
            rx,
            ry,
            [("1", f"BUS_D{r_idx}", rx - 20.0, ry, 18.0, 18.0), ("2", f"BUS_D{(r_idx + 1) % 64}", rx + 20.0, ry, 18.0, 18.0)],
            layer_id=rlid,
        )

    # GND stitching via grid (~200 vias, staying >= 350 mil away from C93 at (2100, 2690)!)
    v_cnt = 0
    for gx in range(150, 3900, 220):
        for gy in range(150, 2900, 240):
            # Keep clear of C93 fault zone (2100, 2690) so GND_VIA_TOO_FAR remains ~5+ mm
            if abs(gx - 2100.0) < 300.0 and abs(gy - 2690.0) < 300.0:
                continue
            vias.append(ViaItem(f"vg_stitch_{v_cnt}", "GND", float(gx), float(gy), 20.0, 10.0))
            v_cnt += 1

    return PcbModel(
        pcb_path=Path("four_layer_hd_benchmark.epcb2"),
        title="FourLayerHighDensityBench",
        components=components,
        tracks=tracks,
        vias=vias,
        pours=pours,
        nets=sorted(nets),
        board_outline=[["R", 0.0, 3000.0, 4000.0, 3000.0, 0, 0]],
        layers={
            1: {"name": "TopLayer", "use": True},
            15: {"name": "Inner1", "use": True},
            16: {"name": "Inner2", "use": True},
            2: {"name": "BottomLayer", "use": True},
        },
        active_copper_layers=[1, 15, 16, 2],
    )


class TestPowerPlaneRefactorAndFourLayerBenchmark(unittest.TestCase):
    def test_power_plane_refactor_compatibility_and_module_size(self) -> None:
        # Backward-compatible facade exports must reference exact submodule definitions
        self.assertIs(power_plane.GroundIssue, power_plane_models.GroundIssue)
        self.assertIs(power_plane.PowerModuleReport, power_plane_models.PowerModuleReport)
        self.assertIs(power_plane.SplitPlaneCrossing, power_plane_models.SplitPlaneCrossing)
        self.assertIs(power_plane.DomainMixingIssue, power_plane_models.DomainMixingIssue)
        self.assertIs(power_plane.audit_power_modules, power_module_audit.audit_power_modules)
        self.assertIs(power_plane.audit_split_plane_crossings, split_plane_audit.audit_split_plane_crossings)
        self.assertIs(power_plane.audit_analog_power_mixing, domain_mixing_audit.audit_analog_power_mixing)

        checkers_dir = SRC / "layout_polish" / "checkers"
        for fname in (
            "power_plane.py",
            "power_plane_models.py",
            "power_module_audit.py",
            "split_plane_audit.py",
            "domain_mixing_audit.py",
        ):
            line_count = len((checkers_dir / fname).read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(line_count, 400, f"{fname} exceeded 400-line guideline ({line_count} lines)")

    def test_four_layer_m3_tier1_power_plane_and_fault_accuracy(self) -> None:
        pcb = _build_four_layer_high_density_board(dual_gnd_planes=False)
        res = audit_decoupling(pcb, max_dist_mm=5.0, max_gnd_via_dist_mm=3.0)

        # Tier-1 inner L16 power planes recognized for both +3V3 and +1V8
        src_3v3 = res.power_sources_by_net.get("+3V3", [])
        src_1v8 = res.power_sources_by_net.get("+1V8", [])
        self.assertTrue(any("power_plane:PWR_3V3(L16)" in s for s in src_3v3), src_3v3)
        self.assertTrue(any("power_plane:PWR_1V8(L16)" in s for s in src_1v8), src_1v8)

        # Healthy load ICs U3..U7 on Tier-1 power planes must produce zero decoupling issues
        issues_by_ic: dict[str, set[str]] = {}
        for iss in res.issues:
            issues_by_ic.setdefault(iss.ic_designator, set()).add(iss.issue_type)
        for clean_ic in ("U3", "U4", "U5", "U6", "U7"):
            self.assertNotIn(clean_ic, issues_by_ic, f"Unexpected issue on healthy 4-layer IC {clean_ic}: {issues_by_ic.get(clean_ic)}")

        # Deliberately injected faults caught accurately
        self.assertIn("GND_VIA_TOO_FAR", issues_by_ic.get("U8", set()))
        self.assertIn("REVERSED_ORDER", issues_by_ic.get("U9", set()))
        self.assertIn("DAISY_CHAIN", issues_by_ic.get("U10", set()))

    def test_four_layer_m5_multilayer_reference_plane_and_inner_slot(self) -> None:
        # Stackup A: L1 Top / L15 GND (with controlled slot) / L16 Power / L2 Bottom
        pcb_a = _build_four_layer_high_density_board(dual_gnd_planes=False)
        self.assertEqual(resolve_active_copper_layers(pcb_a), [1, 15, 16, 2])
        self.assertEqual(find_reference_layer(1, [1, 15, 16, 2], {15}), 15)
        self.assertEqual(find_reference_layer(2, [1, 15, 16, 2], {15}), 15)

        diffs = audit_diff_pairs(pcb_a)
        diff_nets = {n for p in diffs.pairs for n in (p.pos_net, p.neg_net)}
        gnd_a = check_ground_system(pcb_a, diff_pair_nets=diff_nets)

        self.assertEqual(gnd_a.active_copper_layers, [1, 15, 16, 2])
        by_des_a = {m.designator: m for m in gnd_a.power_modules}
        self.assertIn("U1", by_des_a)
        u1 = by_des_a["U1"]
        self.assertEqual(u1.ref_layer_id, 15)
        self.assertGreaterEqual(u1.ic_gnd_coverage_pct, 95.0)
        self.assertGreaterEqual(u1.inductor_gnd_coverage_pct or 0.0, 95.0)
        self.assertTrue(u1.return_path_continuous)
        self.assertEqual(u1.status, "OK")

        # USB_DP crossing L15 vertical slot at x=2450..2550 (gap ~2.54mm) is detected accurately
        usb_crossings = [c for c in gnd_a.split_crossings if c.net_name == "USB_DP"]
        self.assertEqual(len(usb_crossings), 1)
        self.assertEqual(usb_crossings[0].layer_id, 1)
        self.assertEqual(usb_crossings[0].ref_layer_id, 15)
        self.assertEqual(usb_crossings[0].signal_class, "HIGH_SPEED")
        self.assertAlmostEqual(usb_crossings[0].x_mil, 2500.0, delta=12.0)
        self.assertAlmostEqual(usb_crossings[0].gap_mm, 2.54, delta=0.25)

        # USB_DM routed over solid L15 GND has zero false-positive crossings
        self.assertFalse(any(c.net_name == "USB_DM" for c in gnd_a.split_crossings))

        # Stackup B: Dual GND inner planes (L15 + L16) -> Top L1 references L15, Bottom L2 references L16
        pcb_b = _build_four_layer_high_density_board(dual_gnd_planes=True)
        self.assertEqual(find_reference_layer(1, [1, 15, 16, 2], {15, 16}), 15)
        self.assertEqual(find_reference_layer(2, [1, 15, 16, 2], {15, 16}), 16)
        gnd_b = check_ground_system(pcb_b, diff_pair_nets=diff_nets)
        by_des_b = {m.designator: m for m in gnd_b.power_modules}
        self.assertEqual(by_des_b["U1"].ref_layer_id, 15)
        self.assertIn("U2", by_des_b)
        self.assertEqual(by_des_b["U2"].ref_layer_id, 16)

        clk_crossings = [c for c in gnd_b.split_crossings if c.net_name == "CLK_50M"]
        self.assertEqual(len(clk_crossings), 1)
        self.assertEqual(clk_crossings[0].layer_id, 2)
        self.assertEqual(clk_crossings[0].ref_layer_id, 16)
        self.assertAlmostEqual(clk_crossings[0].x_mil, 1660.0, delta=15.0)

    def test_four_layer_high_density_performance_benchmark(self) -> None:
        pcb = _build_four_layer_high_density_board(dual_gnd_planes=False)
        self.assertGreaterEqual(len(pcb.tracks), 800)
        self.assertGreaterEqual(len(pcb.vias), 300)
        self.assertGreaterEqual(len(pcb.components), 70)
        self.assertEqual(len(pcb.active_copper_layers), 4)

        timings: dict[str, float] = {}

        t0 = time.perf_counter()
        silk = audit_silkscreen(pcb)
        timings["M1_silkscreen"] = time.perf_counter() - t0

        t0 = time.perf_counter()
        angles = check_right_angles(pcb)
        timings["M2_angles"] = time.perf_counter() - t0

        t0 = time.perf_counter()
        dec = audit_decoupling(pcb)
        timings["M3_decoupling"] = time.perf_counter() - t0

        t0 = time.perf_counter()
        diff = audit_diff_pairs(pcb)
        timings["M4_diff_pairs"] = time.perf_counter() - t0

        diff_nets = {n for p in diff.pairs for n in (p.pos_net, p.neg_net)}
        t0 = time.perf_counter()
        gnd = check_ground_system(pcb, diff_pair_nets=diff_nets)
        timings["M5_ground_plane"] = time.perf_counter() - t0

        total_sec = sum(timings.values())

        # Sanity-check deterministic outputs on the dense board
        self.assertGreater(silk.total_visible, 60)
        self.assertGreaterEqual(len(angles), 64)
        self.assertGreaterEqual(dec.checked_ic_pins, 10)
        self.assertGreaterEqual(len(diff.pairs), 2)
        self.assertGreaterEqual(len(gnd.power_modules), 2)

        # Performance budget: complete M1-M5 audit on 800+ tracks / 300+ vias 4-layer board within 10s
        for stage, secs in timings.items():
            self.assertLess(secs, 5.0, f"{stage} took {secs:.3f}s (timings={timings})")
        self.assertLess(total_sec, 10.0, f"Total M1-M5 benchmark took {total_sec:.3f}s (timings={timings})")


if __name__ == "__main__":
    unittest.main()
