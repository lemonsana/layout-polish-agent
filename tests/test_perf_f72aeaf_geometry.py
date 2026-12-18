"""Tests for f72aeaf perf additions: LPGB v1 geometry stream, PolygonSlabIndex,
and BoardContext shared indices.

Ground truth:
- LPGB wire format is defined by ``studio/geometry_bin.py`` docstring and
  consumed by ``studio/src/viewport/geometryDecode.ts`` (magic ``LPGB``,
  uint32 LE version 1, uint32 LE JSON header length, header zero-padded to a
  4-byte boundary, then little-endian float32 payload). The decoder below is
  an independent re-implementation of that contract, mirroring the TS checks.
- PolygonSlabIndex claims exact parity with ``point_in_polygon`` (margin=0);
  verified against it on seeded random polygons/points plus boundary points.
- BoardContext claims one shared CopperLayerIndex per (layer, allowed_nets)
  inside a ``board_context()`` scope, identity-bound to the PcbModel.
"""

from __future__ import annotations

import array
import json
import math
import random
import struct
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.board_context import (  # noqa: E402
    BoardContext,
    board_context,
    get_board_context,
    get_copper_index,
)
from layout_polish.optimizers.geometry2d import PolygonSlabIndex, point_in_polygon  # noqa: E402
from layout_polish.parser.eprj3_loader import PcbModel  # noqa: E402
from layout_polish.studio.geometry_bin import MAGIC, VERSION, encode_geometry_bundle_bin  # noqa: E402


def decode_lpgb(payload: bytes) -> tuple[dict, array.array]:
    """Independent LPGB v1 decoder mirroring geometryDecode.ts validation."""
    if len(payload) < 12:
        raise ValueError("LPGB 缓冲区过短")
    magic, version, json_len = struct.unpack_from("<4sII", payload, 0)
    if magic != b"LPGB":
        raise ValueError(f"无效的 LPGB 魔数: {magic!r}")
    if version != 1:
        raise ValueError(f"不支持的 LPGB 版本: {version}")
    header_end = 12 + json_len
    if header_end > len(payload):
        raise ValueError("LPGB 元数据越界")
    header = json.loads(payload[12:header_end].decode("utf-8"))
    floats = array.array("f")
    floats.frombytes(payload[header_end + ((-json_len) & 3):])
    if sys.byteorder != "little":
        floats.byteswap()
    return header, floats


def sample_bundle() -> dict:
    return {
        "board": "PCB1",
        "geometry": {
            "outlines": [[[0.0, 0.0], [1000.0, 0.0], [1000.0, 800.0], [0.0, 800.0]]],
            "cutouts": [],
            "keepouts": [{"layer_id": 1, "prohibit_types": ["track"],
                          "polygons": [[[10.0, 10.0], [20.0, 10.0], [20.0, 20.0]]]}],
            "pours": [{"layer_id": 2, "net": "GND",
                       "outer": [[0.0, 0.0], [500.0, 0.0], [500.0, 400.0]],
                       "holes": [[[50.0, 50.0], [60.0, 50.0], [60.0, 60.0]]]}],
            "pour_spokes": [{"layer_id": 2, "net": "GND", "w": 10.0,
                             "points": [[1.0, 2.0], [3.0, 4.0]]}],
            "tracks": [
                {"id": "t1", "net": "GND", "x1": 0.0, "y1": 0.0, "x2": 100.0,
                 "y2": 0.0, "w": 10.0, "layer_id": 1, "locked": True},
                {"id": "t2", "net": "PA11", "x1": -1234.5, "y1": 9876.25,
                 "x2": 0.001, "y2": -0.001, "w": 6.0, "layer_id": 2,
                 "is_modified": True, "is_new": True},
            ],
            "arcs": [{"id": "a1", "net": "PA11", "layer_id": 1, "x1": 0.0,
                      "y1": 0.0, "x2": 10.0, "y2": 10.0, "angle": 90.0,
                      "w": 6.0, "length": 15.7, "points": [[0.0, 0.0], [5.0, 5.0]]}],
            "footprint_outlines": [{"designator": "U1", "layer_id": 3,
                                    "closed": True, "w": 5.0,
                                    "points": [[0.0, 0.0], [40.0, 0.0]]}],
            "pads": [{"designator": "U1", "x": 1.0, "y": 2.0}],
        },
    }


class LpgbRoundTripTests(unittest.TestCase):
    def test_header_and_float_payload_round_trip(self) -> None:
        payload = encode_geometry_bundle_bin(sample_bundle())
        header, floats = decode_lpgb(payload)
        self.assertEqual(header["board"], "PCB1")
        geom = header["geometry"]
        # Heavy arrays are emptied in the header and referenced via _bin.
        self.assertEqual(geom["tracks"], [])
        self.assertEqual(geom["pours"], [])
        self.assertEqual(geom["pads"], [{"designator": "U1", "x": 1.0, "y": 2.0}])
        bin_refs = geom["_bin"]
        # Outline points recover exactly (values are float32-representable).
        off, cnt = bin_refs["outlines"][0]
        pts = [(floats[off + 2 * i], floats[off + 2 * i + 1]) for i in range(cnt)]
        self.assertEqual(pts, [(0.0, 0.0), (1000.0, 0.0), (1000.0, 800.0), (0.0, 800.0)])
        # Tracks: stride 8, net table, flags (locked=1, modified|new=2|4).
        tracks = bin_refs["tracks"]
        self.assertEqual(tracks["count"], 2)
        self.assertEqual(tracks["stride"], 8)
        self.assertEqual(tracks["nets"], ["GND", "PA11"])
        self.assertEqual(tracks["ids"], ["t1", "t2"])
        o = tracks["offset"]
        self.assertEqual(tuple(floats[o:o + 8]), (0.0, 0.0, 100.0, 0.0, 10.0, 1.0, 0.0, 1.0))
        row2 = tuple(floats[o + 8:o + 16])
        self.assertAlmostEqual(row2[0], -1234.5, places=3)
        self.assertAlmostEqual(row2[1], 9876.25, places=3)
        self.assertEqual(row2[6], 1.0)  # PA11 net index
        self.assertEqual(row2[7], 6.0)  # is_modified | is_new
        # Pour outer + hole descriptors point into the float payload.
        pour = bin_refs["pours"][0]
        self.assertEqual((pour["layer_id"], pour["net"]), (2, "GND"))
        self.assertEqual(pour["outer"][1], 3)
        self.assertEqual(pour["holes"][0][1], 3)

    def test_empty_bundle_and_empty_geometry(self) -> None:
        for bundle in ({}, {"geometry": {}}, {"geometry": {"tracks": [], "pours": []}}):
            payload = encode_geometry_bundle_bin(bundle)
            header, floats = decode_lpgb(payload)
            self.assertEqual(len(floats), 0)
            self.assertEqual(header.get("geometry", {}).get("tracks", []), [])

    def test_compare_geometry_also_encoded(self) -> None:
        bundle = sample_bundle()
        bundle["compare_geometry"] = {"outlines": [[[0.0, 0.0], [1.0, 0.0], [1.0, 1.0]]]}
        header, floats = decode_lpgb(encode_geometry_bundle_bin(bundle))
        off, cnt = header["compare_geometry"]["_bin"]["outlines"][0]
        self.assertEqual(cnt, 3)
        self.assertEqual(floats[off + 2], 1.0)

    def test_encoding_is_deterministic(self) -> None:
        bundle = sample_bundle()
        self.assertEqual(encode_geometry_bundle_bin(bundle),
                         encode_geometry_bundle_bin(bundle))

    def test_input_bundle_not_mutated(self) -> None:
        bundle = sample_bundle()
        encode_geometry_bundle_bin(bundle)
        self.assertEqual(len(bundle["geometry"]["tracks"]), 2)
        self.assertNotIn("_bin", bundle["geometry"])

    def test_magic_and_version_constants(self) -> None:
        self.assertEqual(MAGIC, b"LPGB")
        self.assertEqual(VERSION, 1)
        payload = encode_geometry_bundle_bin({})
        self.assertEqual(payload[:4], b"LPGB")
        self.assertEqual(struct.unpack_from("<I", payload, 4)[0], 1)

    def test_decoder_rejects_bad_magic_version_and_truncation(self) -> None:
        good = encode_geometry_bundle_bin(sample_bundle())
        with self.assertRaises(ValueError):
            decode_lpgb(b"XXXX" + good[4:])
        with self.assertRaises(ValueError):
            decode_lpgb(good[:4] + struct.pack("<I", 2) + good[8:])
        with self.assertRaises(ValueError):
            decode_lpgb(good[:8])
        with self.assertRaises(ValueError):
            decode_lpgb(good[:12])  # header length beyond payload

    def test_non_numeric_coordinate_raises(self) -> None:
        bundle = {"geometry": {"outlines": [[["x", 0.0]]]}}
        with self.assertRaises((TypeError, ValueError)):
            encode_geometry_bundle_bin(bundle)


    def test_float32_overflow_coordinate_raises(self) -> None:
        # Finite float64 beyond float32 max used to pack silently as inf.
        for bad in (1e300, 3.5e38, -3.5e38):
            bundle = {"geometry": {"outlines": [[[bad, 0.0], [0.0, 0.0],
                                                  [1.0, 1.0]]]}}
            with self.assertRaises(ValueError):
                encode_geometry_bundle_bin(bundle)
        ok = {"geometry": {"outlines": [[[3.4e38, 0.0], [0.0, 0.0],
                                          [1.0, 1.0]]]}}
        self.assertTrue(encode_geometry_bundle_bin(ok).startswith(MAGIC))


class PolygonSlabIndexTests(unittest.TestCase):
    def assert_parity(self, polygon, points) -> None:
        index = PolygonSlabIndex(polygon)
        for px, py in points:
            self.assertEqual(
                index.contains(px, py), point_in_polygon(px, py, polygon),
                f"parity mismatch at ({px}, {py}) for {len(polygon)}-gon",
            )

    def test_random_star_polygons_parity(self) -> None:
        rng = random.Random(20261219)
        for trial in range(12):
            n = rng.choice([5, 9, 23, 24, 40, 120, 400])
            cx, cy = rng.uniform(-500, 500), rng.uniform(-500, 500)
            polygon = []
            for i in range(n):
                ang = 2 * math.pi * i / n
                r = rng.uniform(50, 500)
                polygon.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
            points = [(rng.uniform(cx - 550, cx + 550),
                       rng.uniform(cy - 550, cy + 550)) for _ in range(300)]
            self.assert_parity(polygon, points)

    def test_boundary_and_vertex_points_parity(self) -> None:
        # Concave polygon with axis-aligned and diagonal edges.
        polygon = [(0.0, 0.0), (100.0, 0.0), (100.0, 50.0), (50.0, 50.0),
                   (50.0, 100.0), (0.0, 100.0)]
        points = list(polygon)  # exact vertices
        points += [(50.0, 0.0), (100.0, 25.0), (75.0, 50.0), (50.0, 75.0),
                   (0.0, 50.0), (25.0, 100.0), (50.0, 50.0), (75.0, 75.0),
                   (25.0, 25.0), (-1.0, 50.0), (101.0, 50.0), (50.0, -1.0)]
        self.assert_parity(polygon, points)

    def test_axis_aligned_rect_parity(self) -> None:
        polygon = [(10.0, 20.0), (110.0, 20.0), (110.0, 70.0), (10.0, 70.0)]
        points = [(10.0, 20.0), (110.0, 70.0), (110.0, 45.0), (60.0, 70.0),
                  (60.0, 45.0), (9.999, 45.0), (60.0, 19.999)]
        self.assert_parity(polygon, points)

    def test_bowtie_and_duplicate_corner_not_aa_rect(self) -> None:
        # Corner membership alone matches bow-tie / duplicate-corner
        # rings; their even-odd interior is not the bbox rectangle, so
        # the AA-rect fast path must not claim them.
        grid = [(x * 1.37 - 2, y * 1.53 - 2)
                for x in range(12) for y in range(12)]
        self.assert_parity(
            [(0.0, 0.0), (10.0, 10.0), (10.0, 0.0), (0.0, 10.0)], grid)
        self.assert_parity(
            [(0.0, 0.0), (0.0, 0.0), (10.0, 10.0), (10.0, 0.0)], grid)
        # A genuine AA rect in either winding keeps parity too.
        self.assert_parity(
            [(0.0, 0.0), (0.0, 10.0), (10.0, 10.0), (10.0, 0.0)], grid)

    def test_degenerate_polygons(self) -> None:
        for polygon in ([], [(0.0, 0.0)], [(0.0, 0.0), (10.0, 10.0)]):
            index = PolygonSlabIndex(polygon)
            self.assertFalse(index.contains(0.0, 0.0))
            self.assertFalse(point_in_polygon(0.0, 0.0, polygon))

    def test_large_polygon_slab_path_parity(self) -> None:
        # >=24 vertices with tall span exercises the multi-slab bucket path.
        rng = random.Random(7)
        polygon = []
        for i in range(2000):
            ang = 2 * math.pi * i / 2000
            r = 1000.0 + 300.0 * math.sin(7 * ang)
            polygon.append((r * math.cos(ang), r * math.sin(ang)))
        points = [(rng.uniform(-1400, 1400), rng.uniform(-1400, 1400))
                  for _ in range(500)]
        self.assert_parity(polygon, points)


class BoardContextTests(unittest.TestCase):
    def make_pcb(self) -> PcbModel:
        return PcbModel(pcb_path=Path("synthetic.epcb2"), title="PCB1")

    def test_same_index_instance_reused_within_scope(self) -> None:
        pcb = self.make_pcb()
        with board_context(pcb) as ctx:
            self.assertIs(get_board_context(pcb), ctx)
            first = get_copper_index(pcb, 1)
            second = get_copper_index(pcb, 1)
            self.assertIs(first, second)
            # Net-filtered index is a distinct cache entry, also shared.
            gnd_a = get_copper_index(pcb, 1, allowed_nets={"GND"})
            gnd_b = get_copper_index(pcb, 1, allowed_nets=frozenset({"GND"}))
            self.assertIs(gnd_a, gnd_b)
            self.assertIsNot(first, gnd_a)
            # Different layer -> different instance.
            self.assertIsNot(first, get_copper_index(pcb, 2))

    def test_context_identity_bound_and_scoped(self) -> None:
        pcb, other = self.make_pcb(), self.make_pcb()
        self.assertIsNone(get_board_context(pcb))
        with board_context(pcb):
            self.assertIsNone(get_board_context(other))
            # Nested scope for the same board reuses the active context.
            with board_context(pcb) as inner:
                self.assertIs(inner, get_board_context(pcb))
        self.assertIsNone(get_board_context(pcb))

    def test_outside_scope_builds_fresh_index(self) -> None:
        pcb = self.make_pcb()
        self.assertIsNot(get_copper_index(pcb, 1), get_copper_index(pcb, 1))

    def test_grids_cached_per_context(self) -> None:
        ctx = BoardContext(self.make_pcb())
        self.assertIs(ctx.get_via_grid(), ctx.get_via_grid())
        self.assertIs(ctx.get_pad_grid(1), ctx.get_pad_grid(1))
        self.assertIs(ctx.get_th_pad_grid(), ctx.get_th_pad_grid())


    def test_concurrent_getters_share_one_instance(self) -> None:
        import threading
        ctx = BoardContext(self.make_pcb())
        barrier = threading.Barrier(8)
        got: list = []
        def worker() -> None:
            barrier.wait()
            got.append(ctx.get_copper_index(1))
            got.append(ctx.get_via_grid())
        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertEqual(len(got), 16)
        self.assertEqual(len({id(g) for g in got[0::2]}), 1)
        self.assertEqual(len({id(g) for g in got[1::2]}), 1)



class StudioVerdictWiringTests(unittest.TestCase):
    def test_overlays_and_findings_carry_verdict(self) -> None:
        # Backend half of the Studio four-state verdict display wiring:
        # every overlay and finding must carry FAIL/REVIEW/UNKNOWN
        # consistent with its alert_class, and the collection must
        # expose verdict_counts. (GUI rendering is pending-live.)
        import tempfile
        from layout_polish.checkers.rule_registry import verdict_for_alert
        from layout_polish.server.app import BridgeBackend

        board = ROOT / "samples" / "usb_hub_board"
        with tempfile.TemporaryDirectory() as tmp:
            backend = BridgeBackend(
                report_dir=Path(tmp) / "rep",
                studio_workspace_dir=Path(tmp) / "ws")
            try:
                geom = backend.studio_geometry(str(board))
            finally:
                backend.cleanup()
        overlays = geom["geometry"]["overlays"]
        self.assertTrue(overlays)
        for ov in overlays:
            self.assertEqual(ov["verdict"],
                             verdict_for_alert(ov["alert_class"]))
        findings = geom["findings"]
        self.assertIn("verdict_counts", findings)
        counts = findings["verdict_counts"]
        self.assertEqual(counts["confirmed"], counts["FAIL"])
        self.assertEqual(
            counts["FAIL"] + counts["REVIEW"] + counts["UNKNOWN"],
            findings["total"])
        for f in findings["findings"]:
            self.assertEqual(f["verdict"],
                             verdict_for_alert(f["alert_class"]))


if __name__ == "__main__":
    unittest.main()
