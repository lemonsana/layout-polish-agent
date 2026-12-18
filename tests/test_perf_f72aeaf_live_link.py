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


if __name__ == "__main__":
    unittest.main()
