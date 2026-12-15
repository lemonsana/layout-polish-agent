"""Phase 1 regressions: token/audit/lease security, state truth, exit codes,
BOM gate, KiCad rectangle outline, strict UTF-8 parsing.

These tests pin the fixes for the first-phase review findings without
touching real projects: every case uses a temporary directory and sample
files copied or constructed on the fly.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from layout_polish import execution_token  # noqa: E402
from layout_polish.audit_log import AuditLog  # noqa: E402
from layout_polish.checkers.bom_gate import (  # noqa: E402
    STATUS_FAIL,
    STATUS_PASS,
    _gate_bom_consistency,
    _lcsc_warnings,
)
from layout_polish.execution_state import consume_token_nonce  # noqa: E402
from layout_polish.parser.epcb2_writer import Epcb2Writer  # noqa: E402
from layout_polish.parser.eprj3_loader import parse_log_documents  # noqa: E402
from layout_polish.parser.kicad_pcb import parse_kicad_pcb_text  # noqa: E402
from layout_polish.services import (  # noqa: E402
    _attach_state_snapshot,
    _audit_finish,
    _selective_transaction_finish,
    evaluate_audit_exit_status,
)
from layout_polish.write_lease import (  # noqa: E402
    LeaseBusy,
    LeaseExpiredUnknown,
    acquire_lease,
    claim_request,
    clear_reconciled_lease_and_claims,
    inspect_lease,
)


class _IsolatedEnv(unittest.TestCase):
    """Give each test its own lease/audit dir and token signing secret."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self._saved_env = {
            key: os.environ.get(key)
            for key in (
                "LAYOUT_POLISH_LEASE_DIR",
                "LAYOUT_POLISH_AUDIT_DIR",
                "LAYOUT_POLISH_TOKEN_SECRET",
            )
        }
        os.environ["LAYOUT_POLISH_LEASE_DIR"] = str(self.tmp / "leases")
        os.environ.pop("LAYOUT_POLISH_TOKEN_SECRET", None)

    def tearDown(self) -> None:
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class ExecutionTokenSecurityTests(_IsolatedEnv):
    def test_empty_binding_and_bad_ttl_rejected(self) -> None:
        with self.assertRaises(ValueError):
            execution_token.issue_token({})
        with self.assertRaises(ValueError):
            execution_token.issue_token({"kind": "fix"}, ttl_seconds=0)
        with self.assertRaises(ValueError):
            execution_token.issue_token({"kind": "fix"}, ttl_seconds=999999)

    def test_binding_and_ops_hash_are_strict(self) -> None:
        now = 1000.0
        token = execution_token.issue_token(
            {"kind": "selective_fix", "targets": ["f1"], "opts": {"dry_run": False}},
            now=now,
            ops_hash="ops-abc",
        )
        binding = execution_token.token_binding(token)
        self.assertEqual(binding, {"kind": "selective_fix", "targets": ["f1"],
                                   "opts": {"dry_run": False}})
        ok, err = execution_token.verify_token(
            token,
            {"kind": "selective_fix", "targets": ["f1"],
             "opts": {"dry_run": False}, "ops_hash": "ops-abc"},
            now=now + 1,
        )
        self.assertEqual((ok, err), (True, ""))
        ok, _ = execution_token.verify_token(
            token,
            {"kind": "selective_fix", "targets": ["f1"],
             "opts": {"dry_run": False}, "ops_hash": "other"},
            now=now + 1,
        )
        self.assertFalse(ok)
        ok, err = execution_token.verify_token(token, {}, now=now + 1)
        self.assertEqual((ok, err), (False, "AUTHORIZATION_STALE"))
        ok, _ = execution_token.verify_token(
            token,
            {"kind": "bulk_fix", "targets": ["f1"], "opts": {"dry_run": False}},
            now=now + 1,
        )
        self.assertFalse(ok)

    def test_tamper_rotation_expiry_and_future_issuance(self) -> None:
        token = execution_token.issue_token({"kind": "fix"}, now=1000.0, ttl_seconds=10)
        body, sig = token.rsplit(".", 1)
        tampered = ("A" if body[0] != "A" else "B") + body[1:] + "." + sig
        self.assertEqual(
            execution_token.verify_token(tampered, {"kind": "fix"}, now=1001.0)[0], False)
        self.assertEqual(
            execution_token.verify_token(token, {"kind": "fix"}, now=1015.0),
            (False, "AUTHORIZATION_TOKEN_EXPIRED"),
        )
        future = execution_token.issue_token({"kind": "fix"}, now=time.time() + 3600)
        self.assertEqual(
            execution_token.verify_token(future, {"kind": "fix"}),
            (False, "AUTHORIZATION_TOKEN_INVALID"),
        )
        os.environ["LAYOUT_POLISH_TOKEN_SECRET"] = "another-secret"
        self.assertEqual(
            execution_token.verify_token(token, {"kind": "fix"}, now=1001.0),
            (False, "AUTHORIZATION_TOKEN_INVALID"),
        )
        os.environ.pop("LAYOUT_POLISH_TOKEN_SECRET", None)

    def test_missing_pending_operation_is_stale(self) -> None:
        token = execution_token.issue_token({"kind": "fix"})
        nonce = execution_token.token_nonce(token)
        execution_token._operation_path(nonce).unlink()
        self.assertEqual(
            execution_token.verify_token(token, {"kind": "fix"}),
            (False, "AUTHORIZATION_STALE"),
        )

    def test_concurrent_nonce_consume_has_one_winner(self) -> None:
        token = execution_token.issue_token({"kind": "fix"})
        workers = 8
        barrier = threading.Barrier(workers)
        results: list[bool] = []
        lock = threading.Lock()

        def run() -> None:
            barrier.wait()
            ok, _err = consume_token_nonce(token, command="fix", entrypoint="test")
            with lock:
                results.append(ok)

        threads = [threading.Thread(target=run) for _ in range(workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results.count(True), 1)
        self.assertEqual(results.count(False), workers - 1)
        self.assertEqual(
            execution_token.verify_token(token, {"kind": "fix"}),
            (False, "AUTHORIZATION_TOKEN_REPLAYED"),
        )


class AuditLogIntegrityTests(_IsolatedEnv):
    def _log(self) -> AuditLog:
        return AuditLog(self.tmp / "audit")

    def test_chain_and_anchor_verify(self) -> None:
        log = self._log()
        log.append({"event_type": "a", "project_fingerprint": "fp1", "project_stream": "s1"})
        log.append({"event_type": "b", "project_fingerprint": "fp1", "project_stream": "s1"})
        self.assertTrue(log.verify_chain("fp1")["ok"])
        self.assertTrue(log.verify_project_chain("s1")["ok"])

    def test_truncation_and_missing_anchor_are_detected(self) -> None:
        log = self._log()
        log.append({"event_type": "a", "project_fingerprint": "fp1", "project_stream": "s1"})
        log.append({"event_type": "b", "project_fingerprint": "fp1", "project_stream": "s1"})
        path = log.path_for("fp1")
        lines = path.read_text(encoding="utf-8").splitlines()
        path.write_text(lines[0] + "\n", encoding="utf-8")
        verdict = log.verify_chain("fp1")
        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["reason"], "tail_anchor_mismatch")
        anchor = log._anchor_path("fp1")
        anchor.unlink()
        self.assertEqual(log.verify_chain("fp1")["reason"], "anchor_missing")

    def test_tampered_event_and_unreadable_log_fail_closed(self) -> None:
        log = self._log()
        log.append({"event_type": "a", "project_fingerprint": "fp1", "project_stream": "s1"})
        path = log.path_for("fp1")
        event = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
        event["event_type"] = "tampered"
        path.write_text(json.dumps(event) + "\n", encoding="utf-8")
        self.assertFalse(log.verify_chain("fp1")["ok"])

        log2 = AuditLog(self.tmp / "audit2")
        target = log2.path_for("fp2")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.mkdir()
        verdict = log2.verify_chain("fp2")
        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["reason"], "read_error")

    def test_unreadable_shard_refuses_append(self) -> None:
        log = self._log()
        target = log.path_for("fp3")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.mkdir()
        with self.assertRaises(Exception):
            log.append({"event_type": "a", "project_fingerprint": "fp3"})


class WriteLeaseTests(_IsolatedEnv):
    def test_busy_and_release(self) -> None:
        lease = acquire_lease("k1", holder="test")
        with self.assertRaises(LeaseBusy):
            acquire_lease("k1", holder="other")
        lease.release()
        second = acquire_lease("k1", holder="other")
        second.release()

    def test_expired_lease_is_not_auto_taken_over(self) -> None:
        lease = acquire_lease("k2", holder="test", ttl_seconds=0.001)
        time.sleep(0.02)
        with self.assertRaises(LeaseExpiredUnknown):
            acquire_lease("k2", holder="other")
        lease.release()
        acquired = acquire_lease("k2", holder="other")
        acquired.release()

    def test_corrupt_lease_is_state_unknown(self) -> None:
        from layout_polish.write_lease import _key_file
        path = _key_file("write", "k3")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{bad json", encoding="utf-8")
        self.assertEqual(inspect_lease("k3")["lease_state"], "EXPIRED_UNKNOWN")
        with self.assertRaises(LeaseExpiredUnknown):
            acquire_lease("k3", holder="test")

    def test_reconcile_clear_respects_started_at(self) -> None:
        lease = acquire_lease("k4", holder="test", ttl_seconds=0.001)
        time.sleep(0.02)
        started = time.time()
        cleared = clear_reconciled_lease_and_claims("k4", started_at=started - 10)
        self.assertFalse(cleared["cleared_lease"])
        self.assertFalse(lease.released)
        cleared = clear_reconciled_lease_and_claims("k4", started_at=started + 10)
        self.assertTrue(cleared["cleared_lease"])
        lease.release()

    def test_concurrent_claim_has_one_winner(self) -> None:
        workers = 8
        barrier = threading.Barrier(workers)
        claims: list[object] = []
        lock = threading.Lock()

        def run() -> None:
            barrier.wait()
            claim, _existing = claim_request("same-request")
            with lock:
                claims.append(claim)

        threads = [threading.Thread(target=run) for _ in range(workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(1 for c in claims if c is not None), 1)


class ResultStatusTests(_IsolatedEnv):
    def _ctx(self) -> dict:
        return {
            "request_id": "req1",
            "command": "selective_fix",
            "entrypoint": "test",
            "fingerprint": "fp1",
            "project_stream": "s1",
            "finding_ids": ["f1"],
            "token_hash": "th",
            "authorization": "execution_token",
            "binding": {},
            "boards_before": [{"pcb_title": "B", "sha256_before": "x"}],
            "log": AuditLog(self.tmp / "audit"),
        }

    def test_all_blocked_skipped_is_failed_no_changes(self) -> None:
        result = {
            "ok": True,
            "boards": [{"ok": True, "results": [
                {"finding_id": "f1", "status": "SKIPPED"},
                {"finding_id": "f2", "status": "BLOCKED"},
            ]}],
        }
        _selective_transaction_finish(result, None, keep_partial_success=False)
        self.assertEqual(result["transaction"]["state"], "FAILED_NO_CHANGES")
        self.assertFalse(result["ok"])

    def test_audit_finish_never_marks_no_write_as_verified(self) -> None:
        ctx = self._ctx()
        result = {
            "ok": True,
            "boards": [{"ok": True, "results": [{"finding_id": "f1", "status": "SKIPPED"}]}],
        }
        out = _audit_finish(ctx, result)
        self.assertIsNotNone(out["audit"]["event_hash"])
        self.assertFalse(out["ok"])
        stored = ctx["log"].read_project_history("s1")
        self.assertEqual(stored[-1]["status"], "FAILED")
        self.assertFalse(stored[-1]["ok"])

    def test_state_snapshot_rejects_blocked_without_disk_change(self) -> None:
        pcb_path = self.tmp / "board.epcb2"
        pcb_path.write_text("data", encoding="utf-8")
        pcbs = [SimpleNamespace(pcb_path=pcb_path, title="B")]
        captured: dict = {}

        class FakeSnap:
            def __init__(self, raw_state: str, ok: bool) -> None:
                self.canonical_state = raw_state
                self._ok = ok

            def to_dict(self) -> dict:
                return {"raw_state": self.canonical_state, "ok": self._ok}

        def fake_snapshot(**kwargs):
            captured.update(kwargs)
            return FakeSnap(kwargs["raw_state"], kwargs["ok"])

        result = {
            "ok": True,
            "boards": [{"results": [{"finding_id": "f1", "status": "BLOCKED"}]}],
        }
        with mock.patch("layout_polish.write_transaction.build_project_state_snapshot", fake_snapshot):
            out = _attach_state_snapshot(
                result, pcbs, entrypoint="test", audit_log=None, baseline_fp="",
            )
        self.assertEqual(out["canonical_state"], "FAILED")
        self.assertFalse(out["ok"])
        self.assertEqual(out["error_code"], "NO_WRITE")
        self.assertFalse(captured["ok"])


class ExitStatusAndBomTests(unittest.TestCase):
    def test_m3_unrouted_is_error(self) -> None:
        report = {"boards": [{
            "M3_decoupling_audit": {"counts_by_type": {"UNROUTED": 1}, "issue_count": 1},
        }]}
        out = evaluate_audit_exit_status(report, "error")
        self.assertEqual(out["by_module"]["M3"]["error"], 1)
        self.assertEqual(out["exit_code"], 1)

    def test_m4_nested_coupling_status_is_warn(self) -> None:
        report = {"boards": [{
            "M4_diff_pair_audit": {"pairs": [
                {"status": "OK", "coupling": {"coupling_status": "WARN"}},
            ]},
        }]}
        out = evaluate_audit_exit_status(report, "warn")
        self.assertEqual(out["by_module"]["M4"]["error"], 0)
        self.assertEqual(out["by_module"]["M4"]["warn"], 1)
        self.assertEqual(out["exit_code"], 1)

    def test_m4_coupling_unknown_counts_as_warn(self) -> None:
        report = {"boards": [{
            "M4_diff_pair_audit": {"pairs": [
                {"status": "OK", "coupling": {"coupling_status": "UNKNOWN"}},
            ]},
        }]}
        out = evaluate_audit_exit_status(report, "warn")
        self.assertEqual(out["by_module"]["M4"]["error"], 0)
        self.assertEqual(out["by_module"]["M4"]["warn"], 1)
        self.assertEqual(out["exit_code"], 1)

    def test_bom_fail_without_detail_is_kept(self) -> None:
        tape = {"status": STATUS_FAIL, "source": "external_file"}
        out = _gate_bom_consistency(tape, {"DNP1"})
        self.assertEqual(out["status"], STATUS_FAIL)

    def test_bom_dnp_exemption_passes_when_fully_explained(self) -> None:
        tape = {
            "status": STATUS_FAIL,
            "source": "external_file",
            "missing_in_bom": ["DNP1"],
            "extra_in_bom": [],
            "duplicate_in_bom": [],
            "quantity_mismatches": [],
        }
        out = _gate_bom_consistency(tape, {"DNP1"})
        self.assertEqual(out["status"], STATUS_PASS)
        self.assertEqual(out["dnp_exempted"], ["DNP1"])

    def test_lcsc_warnings_accept_missing_columns(self) -> None:
        self.assertEqual(_lcsc_warnings([], None), [])
        self.assertEqual(_lcsc_warnings([], {}), [])
        self.assertEqual(_lcsc_warnings([], {"mpn": "MPN"}), [])


class ParsingRegressionTests(unittest.TestCase):
    KICAD = """(kicad_pcb
  (version 20260206)
  (generator "pcbnew")
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
  (gr_rect (start {start}) (end {end}) (layer "Edge.Cuts") (width 0.1))
)
"""

    def test_reversed_gr_rect_stays_inside_board(self) -> None:
        from layout_polish.parser.kicad_pcb import MM_TO_MIL
        pcb, _report = parse_kicad_pcb_text(
            self.KICAD.format(start="40 40", end="0 0"), source_name="rev.kicad_pcb",
        )
        rect = pcb.board_outline[0][0]
        self.assertEqual(rect[0], "R")
        self.assertAlmostEqual(rect[1], 0.0)
        self.assertAlmostEqual(rect[2], 40.0 * MM_TO_MIL)
        self.assertAlmostEqual(rect[3], 40.0 * MM_TO_MIL)
        self.assertAlmostEqual(rect[4], 40.0 * MM_TO_MIL)

    def test_invalid_utf8_log_and_epcb2_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_log = Path(tmp) / "bad.esch2"
            bad_log.write_bytes(b'{"type":"X"}||{"id":"1"}\xff\n')
            with self.assertRaises(ValueError):
                parse_log_documents(bad_log)
            bad_pcb = Path(tmp) / "bad.epcb2"
            bad_pcb.write_bytes(b"{not valid utf8 \xff\n")
            with self.assertRaises(ValueError):
                Epcb2Writer(bad_pcb)


if __name__ == "__main__":
    unittest.main()
