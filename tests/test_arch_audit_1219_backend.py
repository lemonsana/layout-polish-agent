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


class TestMultilayerCtxLocking(unittest.TestCase):
    """stage1 P1: one build under concurrency; callers cannot pollute
    the cached (config, role_table, dispatch) triple."""

    def _patched_slow_identify(self, counter):
        """Patch identify once (main thread); worker threads must not
        each mock.patch the same global -- save/restore would race."""
        import time
        from types import SimpleNamespace
        from unittest import mock

        import layout_polish.checkers.layer_roles as layer_roles

        def slow_identify(pcb_, config=None, role_overrides=None):
            counter.append(1)
            time.sleep(0.05)
            return SimpleNamespace(declared_layer_count=2, notes=["pristine"])

        return mock.patch.object(layer_roles, "identify_layer_roles", slow_identify)

    def test_concurrent_resolve_builds_exactly_once(self):
        import contextvars
        import threading

        from layout_polish.board_context import board_context
        from layout_polish.checkers.multilayer_config import resolve_multilayer_context

        pcb = PcbModel(pcb_path=Path("synth.epcb2"), title="synth")
        counter: list[int] = []
        results: list = []
        with board_context(pcb), self._patched_slow_identify(counter):
            # One Context copy per thread (a Context cannot be entered
            # concurrently); all copies share the same BoardContext.
            contexts = [contextvars.copy_context() for _ in range(8)]
            threads = [
                threading.Thread(
                    target=lambda c=ctx: results.append(
                        c.run(resolve_multilayer_context, pcb)))
                for ctx in contexts
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)
        self.assertEqual(len(counter), 1, "builder must run exactly once")
        self.assertEqual(len(results), 8)
        routes = {(cfg.source, table.notes[0], disp.route, tuple(disp.notes))
                  for cfg, table, disp in results}
        self.assertEqual(len(routes), 1, "every caller sees the same dispatch")
        # Deep-copied handout: no two callers share the dispatch object.
        self.assertEqual(len({id(disp) for _, _, disp in results}), 8)

    def test_caller_mutation_does_not_pollute_cache(self):
        from layout_polish.board_context import board_context
        from layout_polish.checkers.multilayer_config import resolve_multilayer_context

        pcb = PcbModel(pcb_path=Path("synth.epcb2"), title="synth")
        counter: list[int] = []
        with board_context(pcb), self._patched_slow_identify(counter):
            cfg, table, disp = resolve_multilayer_context(pcb)
            disp.notes.append("POLLUTED")
            disp.route = "POLLUTED"
            table.notes.append("POLLUTED")
            cfg.pour_significant_frac = 0.99
            cfg2, table2, disp2 = resolve_multilayer_context(pcb)
        self.assertEqual(len(counter), 1, "second resolve must hit the cache")
        self.assertNotIn("POLLUTED", disp2.notes)
        self.assertEqual(disp2.route, "legacy-2-layer")
        self.assertEqual(table2.notes, ["pristine"])
        self.assertNotEqual(cfg2.pour_significant_frac, 0.99)


class TestLiveLinkOneApplyingPerBoard(unittest.TestCase):
    """stage5 L2: a second apply must never be delivered while one is
    already delivered (applying) for the same board."""

    def _store(self):
        import tempfile

        from layout_polish.server.live_link import LiveLinkStore

        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        return LiveLinkStore(Path(td.name) / "link")

    def _submit_apply(self, store, rid, uuid="pcb-1"):
        return store.submit_request(
            request_id=rid, kind="apply", pcb_uuid=uuid,
            snapshot_id="s1", canvas_ops={"batch_id": rid})

    def test_second_submit_while_first_delivered_rejected(self):
        store = self._store()
        self._submit_apply(store, "r1")
        claimed = store.poll_requests("pcb-1")
        self.assertEqual([c["request_id"] for c in claimed], ["r1"])
        # The stage5 probe A2 sequence: r1 delivered, submit r2, poll.
        with self.assertRaises(ValueError):
            self._submit_apply(store, "r2")
        self.assertIsNone(store.get_request("r2"))
        self.assertEqual(store.poll_requests("pcb-1"), [])
        delivered = [r for r in (store.get_request("r1"), store.get_request("r2"))
                     if r and r["status"] == "delivered"]
        self.assertEqual(len(delivered), 1)

    def test_queued_second_apply_queues_but_never_double_delivered(self):
        store = self._store()
        self._submit_apply(store, "r1")
        self._submit_apply(store, "r2")  # r1 merely queued: queueing is fine
        self.assertEqual([c["request_id"] for c in store.poll_requests("pcb-1")], ["r1"])
        # r1 now delivered; further polls must not claim r2.
        self.assertEqual(store.poll_requests("pcb-1"), [])
        self.assertEqual(store.get_request("r2")["status"], "queued")
        # After r1's result lands, r2 may be claimed.
        store.record_result("r1", {"ok": True})
        self.assertEqual([c["request_id"] for c in store.poll_requests("pcb-1")], ["r2"])

    def test_locate_and_other_board_unaffected_while_applying(self):
        store = self._store()
        self._submit_apply(store, "r1")
        store.poll_requests("pcb-1")
        store.submit_request(request_id="loc1", kind="locate",
                             pcb_uuid="pcb-1", x=1.0, y=2.0)
        self._submit_apply(store, "r-other", uuid="pcb-2")
        self.assertEqual([c["request_id"] for c in store.poll_requests("pcb-1")], ["loc1"])
        self.assertEqual([c["request_id"] for c in store.poll_requests("pcb-2")], ["r-other"])

    def test_resubmit_same_request_id_idempotent_not_rejected(self):
        store = self._store()
        self._submit_apply(store, "r1")
        store.poll_requests("pcb-1")
        again = self._submit_apply(store, "r1")
        self.assertEqual(again["status"], "delivered")


class TestLiveLinkVersionAndExpiry(unittest.TestCase):
    """stage5 L1/L3/L4: claim/expiry bump + persist; version survives
    restart; stale ``since > cur`` resyncs immediately."""

    def _store(self, td):
        from layout_polish.server.live_link import LiveLinkStore

        return LiveLinkStore(Path(td) / "link")

    def test_claim_bumps_version_and_wakes_waiter(self):
        import tempfile
        import threading
        import time

        with tempfile.TemporaryDirectory() as td:
            store = self._store(td)
            store.submit_request(request_id="r1", kind="locate",
                                 pcb_uuid="pcb-1", x=1.0, y=2.0)
            ver_before = store.version()
            woke: list[int] = []
            waiter = threading.Thread(
                target=lambda: woke.append(
                    store.wait_for_change(ver_before, timeout_s=5.0)))
            waiter.start()
            time.sleep(0.1)  # let the waiter block
            claimed = store.poll_requests("pcb-1")
            self.assertEqual([c["request_id"] for c in claimed], ["r1"])
            waiter.join(timeout=5)
            self.assertFalse(waiter.is_alive(), "claim must wake SSE waiters")
            self.assertGreater(store.version(), ver_before)
            self.assertEqual(woke, [store.version()])

    def test_expiry_void_bumps_and_persists_across_restart(self):
        import tempfile
        import time

        with tempfile.TemporaryDirectory() as td:
            store = self._store(td)
            store.submit_request(request_id="r1", kind="locate",
                                 pcb_uuid="pcb-1", x=1.0, y=2.0)
            ver_before = store.version()
            with store._lock:  # force expiry without waiting out the TTL
                store._state["requests"]["r1"]["expires_at"] = time.time() - 1.0
            self.assertEqual(store.poll_requests("pcb-1"), [])
            self.assertGreater(store.version(), ver_before,
                               "expiry void must bump the version")
            self.assertEqual(store.get_request("r1")["status"], "void")
            # L4: the void is on disk -- a fresh store must not
            # resurrect the request as queued.
            reloaded = self._store(td)
            self.assertEqual(reloaded.get_request("r1")["status"], "void")
            self.assertEqual(reloaded.count_non_done("pcb-1"), 0)

    def test_version_persists_across_restart_monotonic(self):
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            store = self._store(td)
            store.register_push("snap-1", "pcb-1")
            store.submit_request(request_id="r1", kind="locate",
                                 pcb_uuid="pcb-1", x=1.0, y=2.0)
            ver = store.version()
            self.assertGreater(ver, 0)
            reloaded = self._store(td)
            self.assertEqual(reloaded.version(), ver,
                             "restart must resume the persisted version")
            reloaded.register_push("snap-2", "pcb-1")
            self.assertEqual(reloaded.version(), ver + 1)

    def test_wait_with_since_ahead_of_current_returns_immediately(self):
        import tempfile
        import time

        with tempfile.TemporaryDirectory() as td:
            store = self._store(td)
            store.register_push("snap-1", "pcb-1")
            cur = store.version()
            t0 = time.monotonic()
            got = store.wait_for_change(cur + 99, timeout_s=15.0)
            elapsed = time.monotonic() - t0
            self.assertEqual(got, cur)
            self.assertLess(elapsed, 1.0,
                            "stale since>cur must resync, not heartbeat")


class TestM1SemanticPreservingOptimizations(unittest.TestCase):
    """stage3 low-risk items: dead obstacle grids removed, board edges
    precomputed, axis-aligned pad half extents precomputed, prune
    centres cached. Each must be exactly equivalent; sample-board
    optimize equivalence is pinned by the before/after probe diff."""

    def _pcb_with_pads(self, pads):
        from layout_polish.parser.eprj3_loader import ComponentItem

        comp = ComponentItem(
            comp_id="c1", designator="U1", footprint_uuid="", layer_id=1,
            x=500.0, y=500.0, angle=0.0, pads=pads)
        return PcbModel(
            pcb_path=Path("synth.epcb2"), title="synth",
            components={"c1": comp},
            board_outline=[[(0.0, 0.0), (1000.0, 0.0), (1000.0, 1000.0), (0.0, 1000.0)]])

    def test_dead_spatial_hash_grids_removed(self):
        from layout_polish.optimizers.silkscreen_grid import SilkscreenObstacleMap

        obs = SilkscreenObstacleMap(self._pcb_with_pads([]))
        for attr in ("_pad_grids", "_static_silk_grids", "_body_grids",
                     "_pad_list", "_body_list"):
            self.assertFalse(hasattr(obs, attr), attr)

    def test_axis_aligned_pad_fast_path_matches_sat_reference(self):
        import random

        from layout_polish.optimizers.geometry2d import aabb_intersects_oriented_pad
        from layout_polish.optimizers.silkscreen_grid import SilkscreenObstacleMap
        from layout_polish.parser.eprj3_loader import PadWorld

        rng = random.Random(1219)
        angles = [0.0, 90.0, 180.0, 270.0, 360.0, -90.0, 45.0, 30.0]
        pads = [
            PadWorld(component_id="c1", designator="U1", pad_id=f"p{i}",
                     pad_num=str(i), net_name="GND", layer_id=1,
                     x=150.0 + 110.0 * i, y=500.0, width=60.0, height=30.0,
                     angle=ang)
            for i, ang in enumerate(angles)
        ]
        obs = SilkscreenObstacleMap(self._pcb_with_pads(pads))
        for _ in range(3000):
            cx, cy = rng.uniform(0, 1000), rng.uniform(350, 650)
            w, h = rng.uniform(5, 120), rng.uniform(5, 60)
            box = (cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2)
            expected = any(
                aabb_intersects_oriented_pad(box, pad, margin=2.0) for pad in pads)
            got = obs.find_pad_overlap(box, 3) is not None
            self.assertEqual(got, expected, f"box={box}")

    def test_axis_aligned_pad_exact_touch_is_not_overlap(self):
        from layout_polish.optimizers.silkscreen_grid import SilkscreenObstacleMap
        from layout_polish.parser.eprj3_loader import PadWorld

        pad = PadWorld(component_id="c1", designator="U1", pad_id="p0",
                       pad_num="1", net_name="GND", layer_id=1,
                       x=500.0, y=500.0, width=60.0, height=30.0, angle=90.0)
        obs = SilkscreenObstacleMap(self._pcb_with_pads([pad]))
        # 90-degree pad: x half extent = height/2 = 15; +2 margin -> 517.
        self.assertIsNone(obs.find_pad_overlap((517.0, 490.0, 560.0, 510.0), 3))
        self.assertIsNotNone(obs.find_pad_overlap((516.9, 490.0, 560.0, 510.0), 3))

    def test_box_inside_polygon_precomputed_edges_identical(self):
        import random

        from layout_polish.optimizers.geometry2d import box_inside_polygon, polygon_edges

        rng = random.Random(42)
        poly = [(0.0, 0.0), (800.0, 0.0), (800.0, 300.0), (400.0, 300.0),
                (400.0, 700.0), (800.0, 700.0), (800.0, 1000.0), (0.0, 1000.0)]
        edges = polygon_edges(poly)
        for _ in range(3000):
            cx, cy = rng.uniform(-50, 850), rng.uniform(-50, 1050)
            w, h = rng.uniform(5, 200), rng.uniform(5, 120)
            box = (cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2)
            for margin in (0.0, 8.0):
                self.assertEqual(
                    box_inside_polygon(box, poly, margin=margin, edges=edges),
                    box_inside_polygon(box, poly, margin=margin),
                    f"box={box} margin={margin}")

    def test_prune_diverse_keeps_original_and_respects_separation(self):
        from layout_polish.optimizers.silkscreen_candidates import (
            SilkCandidate, _prune_diverse)

        cands = [
            SilkCandidate(x=float(i * 10), y=0.0, angle=0.0, font_size=40.0,
                          stroke_width=6.0,
                          box=(i * 10 - 20.0, -10.0, i * 10 + 20.0, 10.0),
                          unary_cost=float(i), is_original=(i == 50))
            for i in range(100)
        ]
        kept = _prune_diverse(cands, 60, 30.0, 20.0, 0.0)
        self.assertLessEqual(len(kept), 60)
        self.assertTrue(any(c.is_original for c in kept))
        self.assertEqual([c.unary_cost for c in kept],
                         sorted(c.unary_cost for c in kept))


if __name__ == "__main__":
    unittest.main()
