"""State-directory writability fallback (Huorong vs frozen exe regression).

Simulates the primary state root being denied and asserts: resolution
falls back, lease/token flows still work with full semantics in the
fallback, and a doubly-unwritable setup fails closed with a clear error
instead of a bare PermissionError.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from layout_polish import state_dir
from layout_polish.execution_token import issue_token, verify_token
from layout_polish.write_lease import (
    LeaseBusy, LeaseStateError, acquire_lease, claim_request,
)


class StateDirFallbackTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.fallback = Path(self._tmp.name) / "fallback"
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("LAYOUT_POLISH_")}
        self._env = mock.patch.dict(os.environ, env, clear=True)
        self._env.start()
        self.addCleanup(self._env.stop)
        self._fb = mock.patch.object(
            state_dir, "fallback_state_root", return_value=self.fallback)
        self._fb.start()
        self.addCleanup(self._fb.stop)
        state_dir.reset_state_dir_cache()
        self.addCleanup(state_dir.reset_state_dir_cache)

    def _deny_primary(self) -> None:
        primary = Path(self._tmp.name) / "primary"
        patcher = mock.patch.object(
            state_dir, "primary_state_root", return_value=primary)
        patcher.start()
        self.addCleanup(patcher.stop)
        real_probe = state_dir._probe
        def probe(root: Path) -> str:
            if root == primary:
                return f"{root}: [Errno 13] Permission denied"
            return real_probe(root)
        p2 = mock.patch.object(state_dir, "_probe", side_effect=probe)
        p2.start()
        self.addCleanup(p2.stop)

    def test_unwritable_primary_falls_back_and_lease_token_work(self) -> None:
        self._deny_primary()
        self.assertEqual(state_dir.state_root(), self.fallback)
        status = state_dir.state_dir_status()
        self.assertTrue(status["degraded"])
        self.assertIn("Permission denied", status["primary_error"])

        lease = acquire_lease("proj-a", holder="test")
        try:
            with self.assertRaises(LeaseBusy):
                acquire_lease("proj-a", holder="other")
        finally:
            lease.release()
        claim, existing = claim_request("req-1", params_hash="h")
        self.assertIsNotNone(claim)
        self.assertIsNone(existing)
        claim.finish({"ok": True})
        claim2, existing2 = claim_request("req-1", params_hash="h")
        self.assertIsNone(claim2)
        self.assertEqual(existing2["state"], "COMPLETED")

        token = issue_token({"command": "selective_fix", "finding_ids": ["f1"]})
        ok, code = verify_token(
            token, {"command": "selective_fix", "finding_ids": ["f1"]})
        self.assertTrue(ok, code)

    def test_writable_primary_not_degraded(self) -> None:
        primary = Path(self._tmp.name) / "primary"
        with mock.patch.object(state_dir, "primary_state_root",
                               return_value=primary):
            self.assertEqual(state_dir.state_root(), primary)
            self.assertFalse(state_dir.state_dir_status()["degraded"])

    def test_env_override_never_silently_moves(self) -> None:
        pinned = Path(self._tmp.name) / "pinned"
        with mock.patch.dict(os.environ,
                             {"LAYOUT_POLISH_STATE_ROOT": str(pinned)}):
            self.assertEqual(state_dir.state_root(), pinned)
            self.assertFalse(state_dir.state_dir_status()["degraded"])

    def test_doubly_unwritable_lease_fails_closed_clearly(self) -> None:
        self._deny_primary()
        # Fallback also denied at write time (late HIPS block).
        with mock.patch("layout_polish.write_lease._write_new_atomic",
                        side_effect=PermissionError(13, "Permission denied")):
            with self.assertRaises(LeaseStateError) as ctx:
                acquire_lease("proj-b", holder="test")
        self.assertIn("已拒绝执行", str(ctx.exception))
        self.assertNotIsInstance(ctx.exception, PermissionError)


if __name__ == "__main__":
    unittest.main()
