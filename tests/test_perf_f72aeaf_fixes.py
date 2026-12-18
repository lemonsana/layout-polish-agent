"""Regression tests for the three f72aeaf follow-up fixes (2026-12-19).

1. M2: through-hole pad hub ignore must work on inner layers without a
   BoardContext (fallback grid previously only inserted TH pads on 1/2).
2. write_lease: STATE_UNKNOWN detection must read current file contents
   (no size/mtime stat cache).
3. LPGB: non-finite / non-numeric geometry raises a clear ValueError
   (HTTP handler converts it to a JSON 400).
"""
from __future__ import annotations

import json
import math
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock


class TestM2ThroughHoleHubInnerLayer(unittest.TestCase):
    def test_inner_layer_th_pad_hub_ignored_without_context(self) -> None:
        from layout_polish.checkers.right_angle import check_right_angles
        from layout_polish.parser.eprj3_loader import (
            ComponentItem,
            PadWorld,
            PcbModel,
            TrackSegment,
        )

        # 90-degree corner on inner layer 15, vertex inside a TH pad.
        tracks = [
            TrackSegment("t1", "4V5", 15, 0.0, 500.0, 500.0, 500.0, 10.0),
            TrackSegment("t2", "4V5", 15, 500.0, 500.0, 500.0, 1000.0, 10.0),
            # Control: same corner on layer 15 with no pad -> still flagged.
            TrackSegment("t3", "SIG", 15, 0.0, 2000.0, 500.0, 2000.0, 10.0),
            TrackSegment("t4", "SIG", 15, 500.0, 2000.0, 500.0, 2500.0, 10.0),
        ]
        pad = PadWorld(
            component_id="c1", designator="U5", pad_id="p1", pad_num="1",
            net_name="4V5", layer_id=1, x=500.0, y=500.0,
            width=80.0, height=80.0, is_through_hole=True,
        )
        comp = ComponentItem("c1", "U5", "fp", 1, 500.0, 500.0, 0.0, pads=[pad])
        pcb = PcbModel(Path("x"), "fixture", components={"c1": comp},
                       tracks=tracks, nets=["4V5", "SIG"])
        issues = check_right_angles(pcb)
        self.assertEqual([i.net_name for i in issues], ["SIG"])


class TestWriteLeaseUnknownClaimNoCache(unittest.TestCase):
    def test_same_size_same_mtime_rewrite_detected(self) -> None:
        from layout_polish import write_lease

        with tempfile.TemporaryDirectory() as td:
            claims = Path(td) / "claims"
            claims.mkdir()
            claim = claims / "c1.json"
            # Pad both payloads to identical byte length.
            def payload(state: str) -> str:
                body = {"lease_key": "k1", "state": state, "pad": ""}
                raw = json.dumps(body)
                body["pad"] = "x" * (200 - len(raw))
                return json.dumps(body)

            claim.write_text(payload("RELEASED_OK"), encoding="utf-8")
            st = claim.stat()
            with mock.patch.dict(os.environ, {"LAYOUT_POLISH_LEASE_DIR": td}):
                self.assertFalse(write_lease.has_unknown_claim_for_key("k1"))
                claim.write_text(payload("STATE_UNKNOWN"), encoding="utf-8")
                self.assertEqual(claim.stat().st_size, st.st_size)
                os.utime(claim, ns=(st.st_atime_ns, st.st_mtime_ns))
                self.assertTrue(write_lease.has_unknown_claim_for_key("k1"))


class TestLpgbDirtyCoordinates(unittest.TestCase):
    def test_non_finite_and_non_numeric_raise_value_error(self) -> None:
        from layout_polish.studio.geometry_bin import encode_geometry_bundle_bin

        for bad in (math.nan, math.inf, -math.inf, "abc", None):
            bundle = {"geometry": {"tracks": [
                {"net": "N", "x1": bad, "y1": 0, "x2": 1, "y2": 1,
                 "w": 10, "layer_id": 1, "id": "t1"},
            ]}}
            with self.assertRaises(ValueError, msg=f"bad={bad!r}"):
                encode_geometry_bundle_bin(bundle)
        # NaN hiding in metadata JSON is also rejected, not packed.
        with self.assertRaises(ValueError):
            encode_geometry_bundle_bin({"geometry": {}, "note": math.nan})
        # Clean geometry still encodes.
        ok = encode_geometry_bundle_bin({"geometry": {"tracks": [
            {"net": "N", "x1": 0, "y1": 0, "x2": 1, "y2": 1,
             "w": 10, "layer_id": 1, "id": "t1"},
        ]}})
        self.assertTrue(ok.startswith(b"LPGB"))


if __name__ == "__main__":
    unittest.main()
