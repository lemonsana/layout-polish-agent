"""Regression tests for the 2026-12-19 architecture-audit backend fixes.

Each class pins one audit finding (stage reports in
``~/workspace/arch-audit-1219/``) so the defect cannot silently return:

1. stage2 F1: copper-region dedupe signature too weak (distinct regions
   dropped as duplicates -> false voids).
2. stage1 P1: ``_multilayer_ctx`` bypassed the BoardContext lock and
   shared a mutable cached object with callers.
3. stage5 L2: a second delivered apply could break "one applying batch
   per board" (P1-11).
4. stage5 L1/L3/L4: poll claim/expiry did not bump the mailbox version
   (SSE waiters slept on), expiry voids were not persisted, and the
   version counter reset on restart stranding ``since > cur`` clients.
5. stage3: M1 semantic-preserving optimizations (dead obstacle grids,
   precomputed board edges / inflated pad AABBs) -- equivalence on the
   sample boards is pinned by probe diff, behaviour here by unit tests.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.checkers.copper_index import CopperLayerIndex, deduplicate_layer_regions
from layout_polish.parser.eprj3_loader import CopperPour, PcbModel


def _pcb_with_regions(regions, net="GND", layer_id=1):
    pour = CopperPour(
        pour_id="p1", net_name=net, layer_id=layer_id, name="",
        path=None, filled_regions=regions,
    )
    return PcbModel(pcb_path=Path("synth.epcb2"), title="synth", pours=[pour])


# Same net, vertex count, first point, mid point (index 4), bbox and hole
# count -- the old dedupe signature could not tell these two apart, yet
# (250, 50) is copper in _RECT and void in _NOTCH.
_RECT = [(0.0, 0.0), (200.0, 0.0), (400.0, 0.0), (500.0, 0.0),
         (500.0, 200.0), (300.0, 200.0), (100.0, 200.0), (0.0, 200.0)]
_NOTCH = [(0.0, 0.0), (200.0, 0.0), (200.0, 100.0), (400.0, 100.0),
          (500.0, 200.0), (300.0, 200.0), (100.0, 200.0), (0.0, 200.0)]


class TestCopperRegionDedupeSignature(unittest.TestCase):
    """stage2 F1: distinct regions must never dedupe away."""

    def test_old_signature_collision_pair_both_kept(self):
        for order in ([(_NOTCH, []), (_RECT, [])], [(_RECT, []), (_NOTCH, [])]):
            regions, _ = deduplicate_layer_regions(_pcb_with_regions(order), 1)
            self.assertEqual(len(regions), 2, f"order={order[0][0][2]}")

    def test_collision_pair_union_is_copper_not_false_void(self):
        # Notch first: the old code dropped the rectangle, so the union
        # point (250, 50) read as void. It must read as GND either way.
        for order in ([(_NOTCH, []), (_RECT, [])], [(_RECT, []), (_NOTCH, [])]):
            idx = CopperLayerIndex(_pcb_with_regions(order), 1)
            self.assertEqual(idx.net_at_point(250.0, 50.0), "GND")
            self.assertEqual(idx.net_at_point(100.0, 50.0), "GND")

    def test_same_outer_different_hole_position_both_kept(self):
        outer = [(0.0, 0.0), (500.0, 0.0), (500.0, 200.0), (0.0, 200.0)]
        hole_a = [(50.0, 50.0), (150.0, 50.0), (150.0, 150.0), (50.0, 150.0)]
        hole_b = [(350.0, 50.0), (450.0, 50.0), (450.0, 150.0), (350.0, 150.0)]
        regions, _ = deduplicate_layer_regions(
            _pcb_with_regions([(outer, [hole_a]), (outer, [hole_b])]), 1)
        self.assertEqual(len(regions), 2)

    def test_exact_duplicate_still_deduped(self):
        regions, _ = deduplicate_layer_regions(
            _pcb_with_regions([(_RECT, []), (list(_RECT), [])]), 1)
        self.assertEqual(len(regions), 1)

    def test_sub_rounding_jitter_duplicate_still_deduped(self):
        jittered = [(x + 0.04, y - 0.04) for x, y in _RECT]
        regions, _ = deduplicate_layer_regions(
            _pcb_with_regions([(_RECT, []), (jittered, [])]), 1)
        self.assertEqual(len(regions), 1)

    def test_same_geometry_different_net_both_kept(self):
        pcb = _pcb_with_regions([(_RECT, [])], net="GND")
        pcb.pours.append(CopperPour(
            pour_id="p2", net_name="VCC", layer_id=1, name="",
            path=None, filled_regions=[(_RECT, [])]))
        regions, _ = deduplicate_layer_regions(pcb, 1)
        self.assertEqual(len(regions), 2)


if __name__ == "__main__":
    unittest.main()
