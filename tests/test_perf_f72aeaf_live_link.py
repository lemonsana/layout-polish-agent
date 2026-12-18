"""Tests for f72aeaf LiveLinkStore.wait_for_change (SSE / long-poll wakeup).

Contract under test (``server/live_link.py``): ``wait_for_change(after, t)``
blocks until the mailbox version advances past ``after`` or the timeout
elapses, returning the current version either way. Mutations that bump the
version (register_push / remove_push / ...) must wake waiters promptly;
a timeout must return the unchanged version after roughly ``t`` seconds.
"""

from __future__ import annotations

import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.server.live_link import LiveLinkStore  # noqa: E402


class WaitForChangeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = LiveLinkStore(Path(self._tmp.name))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_timeout_returns_unchanged_version(self) -> None:
        start = time.monotonic()
        version = self.store.wait_for_change(self.store.version(), timeout_s=0.2)
        elapsed = time.monotonic() - start
        self.assertEqual(version, 0)
        self.assertGreaterEqual(elapsed, 0.15)
        self.assertLess(elapsed, 2.0)

    def test_already_advanced_version_returns_immediately(self) -> None:
        self.store.register_push(snapshot_id="snap-1", pcb_uuid="uuid-1")
        start = time.monotonic()
        version = self.store.wait_for_change(0, timeout_s=5.0)
        self.assertLess(time.monotonic() - start, 1.0)
        self.assertEqual(version, self.store.version())
        self.assertGreater(version, 0)

    def test_register_push_wakes_waiter_promptly(self) -> None:
        result: dict[str, float | int] = {}

        def waiter() -> None:
            t0 = time.monotonic()
            result["version"] = self.store.wait_for_change(0, timeout_s=10.0)
            result["elapsed"] = time.monotonic() - t0

        thread = threading.Thread(target=waiter, daemon=True)
        thread.start()
        time.sleep(0.05)
        self.store.register_push(snapshot_id="snap-1", pcb_uuid="uuid-1")
        thread.join(timeout=5.0)
        self.assertFalse(thread.is_alive(), "waiter was not woken by register_push")
        self.assertEqual(result["version"], self.store.version())
        # Woken by the push (~50 ms), not by the 10 s timeout.
        self.assertLess(float(result["elapsed"]), 2.0)

    def test_remove_push_wakes_waiter(self) -> None:
        self.store.register_push(snapshot_id="snap-1", pcb_uuid="uuid-1")
        before = self.store.version()
        result: dict[str, int] = {}
        thread = threading.Thread(
            target=lambda: result.__setitem__(
                "version", self.store.wait_for_change(before, timeout_s=10.0)),
            daemon=True,
        )
        thread.start()
        time.sleep(0.05)
        self.assertTrue(self.store.remove_push("snap-1"))
        thread.join(timeout=5.0)
        self.assertFalse(thread.is_alive(), "waiter was not woken by remove_push")
        self.assertGreater(result["version"], before)

    def test_noop_remove_does_not_wake(self) -> None:
        # Removing a nonexistent push must not bump the version: a waiter
        # should run to its (short) timeout with the version unchanged.
        version = self.store.wait_for_change(0, timeout_s=0.05)
        self.assertFalse(self.store.remove_push("missing"))
        self.assertEqual(self.store.version(), version)

    def test_minimum_timeout_floor(self) -> None:
        # timeout_s below the 0.05 s floor is clamped, still returns version.
        start = time.monotonic()
        self.assertEqual(self.store.wait_for_change(0, timeout_s=0.0), 0)
        self.assertLess(time.monotonic() - start, 2.0)




class SplitCrossingOrderTests(unittest.TestCase):
    def test_sort_key_is_total_order_under_shuffle(self) -> None:
        # Equal-rank crossings (same kind/severity/class/gap/net) used to
        # keep spatial-index iteration order, so findings lists swapped
        # adjacent entries across versions. The key must totally order.
        import random
        from layout_polish.checkers.power_plane_models import SplitPlaneCrossing
        from layout_polish.checkers.split_plane_audit import crossing_sort_key

        def mk(x, y, line):
            return SplitPlaneCrossing(
                kind="REF_PLANE_SLOT_CROSSING", severity="WARN",
                net_name="PA11", signal_class="GENERAL", layer_id=1,
                ref_layer_id=15, x_mil=x, y_mil=y, entry_x_mil=x,
                entry_y_mil=y, exit_x_mil=x, exit_y_mil=y, gap_mm=1.22,
                from_ground="GND", to_ground="GND", line_id=line,
                detail="")
        items = [mk(100.0, 200.0, "e2"), mk(100.0, 150.0, "e1"),
                 mk(90.0, 300.0, "e3"), mk(100.0, 200.0, "e0")]
        expected = [c.line_id for c in sorted(items, key=crossing_sort_key)]
        rng = random.Random(3)
        for _ in range(20):
            shuffled = items[:]
            rng.shuffle(shuffled)
            self.assertEqual(
                [c.line_id for c in sorted(shuffled, key=crossing_sort_key)],
                expected)
        self.assertEqual(expected, ["e3", "e1", "e0", "e2"])



class HttpBoundaryTests(unittest.TestCase):
    """f72aeaf handlers called a non-existent _send_json (the method is
    _json), so the LPGB error path and the long-poll reply dropped the
    connection; a non-integer pcb_index did the same. Pin 400/200 JSON
    answers instead of socket drops."""

    def setUp(self) -> None:
        from layout_polish.server.app import BridgeBackend, create_server
        from layout_polish.server.lifecycle import TOKEN_HEADER
        self._td = tempfile.TemporaryDirectory()
        td = Path(self._td.name)
        backend = BridgeBackend(samples_dirs=[ROOT / "samples"],
                                env_path=td / ".env", report_dir=td / "rep",
                                live_snapshot_dir=td / "snap")
        self.httpd = create_server("127.0.0.1", 0, backend=backend,
                                   state_dir=td / "state")
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.auth = {TOKEN_HEADER: self.httpd.session_token}
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self._td.cleanup()

    def _get(self, path, headers=None):
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from tests.test_live_canvas import _http_request
        return _http_request(self.base, path, headers=headers)

    def test_bad_pcb_index_is_400_not_socket_drop(self) -> None:
        for path in ("/api/studio/geometry?project=usb_hub_board&pcb_index=abc",
                     "/api/studio/geometry.bin?project=usb_hub_board&pcb_index=1.5"):
            code, _, raw = self._get(path, headers=self.auth)
            self.assertEqual(code, 400, raw[:200])

    def test_geometry_bin_error_path_is_400_json(self) -> None:
        code, _, raw = self._get(
            "/api/studio/geometry.bin?project=no_such_board_xyz",
            headers=self.auth)
        self.assertEqual(code, 400, raw[:200])

    def test_long_poll_wait_reply_is_200_json(self) -> None:
        code, _, raw = self._get(
            "/api/live/link/result?request_id=unknown&wait_ms=300",
            headers=self.auth)
        self.assertEqual(code, 200, raw[:200])

    def test_token_required_on_bin_and_sse(self) -> None:
        for path in ("/api/studio/geometry.bin?project=usb_hub_board",
                     "/api/live/link/events"):
            code, _, _ = self._get(path)
            self.assertEqual(code, 401, path)


if __name__ == "__main__":
    unittest.main()
