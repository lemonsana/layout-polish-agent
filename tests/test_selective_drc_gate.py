"""Selective-fix native DRC gate (P0): fail-closed, whole-batch rollback.

All DRC/CLI interaction is injected fakes (``drc_cli=``); no real EDA is
required. Real-EDA verification of this path is pending-live. Writes run
only inside temporary copies of sample boards; ``samples/`` is untouched.
"""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish import services
from layout_polish.audit_log import AuditLog
from layout_polish.bridge.lceda_cli import CliResult
from layout_polish.cli import main as cli_main
from layout_polish.parser.eprj3_loader import load_eprj3_project
from layout_polish.selective import collect_findings

SAMPLES = ROOT / "samples"


def _hash_tree(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file() and ".layout_polish_backups" not in p.parts
    }


def _violation(obj1: str = "l1", x: float = 10.0) -> dict[str, Any]:
    return {
        "ruleName": "Clearance", "errorType": "TrackToPad", "layerIds": [1],
        "position": {"x": x, "y": 20.0}, "obj1": obj1, "obj1Type": "LINE",
        "obj2": "p1", "obj2Type": "PAD", "globalIndex": "err0",
    }


def _payload(violations: list[dict[str, Any]], *, state: str | None = None,
             failed_items: int = 0) -> dict[str, Any]:
    return {"ok": True, "boards": [{
        "pcbName": "PCB1",
        "state": state or ("failed" if violations else "passed"),
        "totalCount": len(violations), "failedItems": failed_items,
        "violations": violations,
    }]}


class _FakeDrcCli:
    """Scripted doctor/open/invoke/close; entries may be exceptions."""

    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.closed: list[str] = []
        self.invoke_calls = 0
        self._counter = 0

    def doctor(self) -> CliResult:
        return CliResult(ok=True, value={"connected": True, "bridgeVersion": "mock"})

    def open_project(self, eprj3_file: Any, headless: bool = True) -> CliResult:
        self._counter += 1
        return CliResult(ok=True, value={"sessionId": f"mock-{self._counter}"})

    def invoke_code_file(self, session_id: str, code_file: Any,
                         args_obj: Any = None, ext_uuid: str = "eda",
                         timeout_ms: int = 60000) -> CliResult:
        self.invoke_calls += 1
        item = self._responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return CliResult(ok=True, value=item)

    def close_session(self, session_id: str, destroy: bool = True) -> CliResult:
        self.closed.append(session_id)
        return CliResult(ok=True, value={"closed": session_id})


class _OfflineCli:
    def doctor(self) -> CliResult:
        return CliResult(ok=True, value={"connected": False, "message": "not connected"})


class SelectiveDrcGateBase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.td = Path(self._td.name)
        self.addCleanup(self._td.cleanup)
        self.proj = self.td / "usb_hub_board"
        shutil.copytree(SAMPLES / "usb_hub_board", self.proj)
        proj = load_eprj3_project(self.proj)
        self.fc = collect_findings(proj.pcbs[0], proj.schematic)
        m2 = [f for f in self.fc.findings if f.module == "M2" and f.fixable]
        self.assertEqual(len(m2), 1)
        self.target_id = m2[0].finding_id
        self.before_hashes = _hash_tree(self.proj)

    def run_fix(self, fake: Any, **kw: Any) -> dict[str, Any]:
        kw.setdefault("request_id", self.id().rsplit(".", 1)[-1])
        return services.run_selective_fix(
            self.proj, finding_ids=[self.target_id], validate=False,
            allow_unvalidated_write=True, verify_drc=True, drc_cli=fake, **kw)

    def statuses(self, res: dict[str, Any]) -> dict[str, str]:
        return {r["finding_id"]: r["status"]
                for b in res.get("boards") or [] for r in b.get("results") or []}

    def unselected_silk_poses(self) -> dict[str, Any]:
        proj = load_eprj3_project(self.proj)
        return {
            c.silkscreen.designator: (c.silkscreen.x, c.silkscreen.y, c.silkscreen.angle)
            for c in proj.pcbs[0].components.values() if c.silkscreen is not None
        }


class TestSelectiveDrcGate(SelectiveDrcGateBase):
    def test_no_new_violations_passes_and_upgrades_only_drc_scope(self) -> None:
        poses_before = self.unselected_silk_poses()
        fake = _FakeDrcCli([_payload([]), _payload([])])
        res = self.run_fix(fake)
        gate = res["drc_gate"]
        self.assertTrue(res["ok"], res)
        self.assertEqual(gate["status"], "PASS")
        self.assertIs(gate["passed"], True)
        self.assertEqual((gate["before_count"], gate["after_count"], gate["new_count"]), (0, 0, 0))
        self.assertFalse(gate["rolled_back"])
        self.assertNotEqual(_hash_tree(self.proj), self.before_hashes)
        # DRC pass is not electrical verification.
        self.assertNotIn("drc", res["not_verified"])
        self.assertIn("connectivity", res["not_verified"])
        self.assertIn("electrical_function", res["not_verified"])
        item = res["boards"][0]["results"][0]
        self.assertEqual(item["verification_scope"]["levels"]["drc"], "verified")
        self.assertEqual(item["verification_scope"]["levels"]["electrical_function"],
                         "not_verified")
        # Unselected objects unchanged.
        self.assertEqual(self.unselected_silk_poses(), poses_before)
        self.assertEqual(fake.closed, ["mock-1", "mock-2"])

    def test_preexisting_violations_not_increased_passes(self) -> None:
        v1, v2 = _violation("l1", 10.0), _violation("l2", 30.0)
        # Same violations after (transient globalIndex differs), one resolved.
        fake = _FakeDrcCli([_payload([v1, v2]),
                            _payload([{**v1, "globalIndex": "err7"}])])
        res = self.run_fix(fake)
        gate = res["drc_gate"]
        self.assertTrue(res["ok"], res)
        self.assertIs(gate["passed"], True)
        self.assertEqual((gate["before_count"], gate["after_count"]), (2, 1))
        self.assertEqual(gate["new_count"], 0)
        self.assertEqual(gate["resolved_count"], 1)
        self.assertEqual(len(gate["before_violations"]), 2)
        self.assertEqual(gate["new_violations"], [])

    def test_new_violation_rolls_back_whole_batch_hash_equal(self) -> None:
        fake = _FakeDrcCli([_payload([]), _payload([_violation()])])
        res = self.run_fix(fake)
        gate = res["drc_gate"]
        self.assertFalse(res["ok"])
        self.assertEqual(res["error_code"], "DRC_GATE_FAILED")
        self.assertEqual(gate["status"], "NEW_VIOLATIONS")
        self.assertIs(gate["passed"], False)
        self.assertEqual(gate["new_count"], 1)
        self.assertTrue(gate["rolled_back"])
        self.assertTrue(all(e["restored"] for e in gate["hash_evidence"]))
        self.assertEqual(_hash_tree(self.proj), self.before_hashes)
        self.assertEqual(self.statuses(res)[self.target_id], "ROLLED_BACK")
        self.assertEqual(res["transaction"]["state"], "ROLLED_BACK")
        self.assertEqual(res["canonical_state"], "ROLLED_BACK")
        self.assertIn("drc", res["not_verified"])

    def test_new_violation_rolls_back_even_with_keep_partial_success(self) -> None:
        fake = _FakeDrcCli([_payload([]), _payload([_violation()])])
        res = self.run_fix(fake, keep_partial_success=True)
        self.assertFalse(res["ok"])
        self.assertTrue(res["drc_gate"]["rolled_back"])
        self.assertEqual(_hash_tree(self.proj), self.before_hashes)

    def test_cli_unavailable_baseline_refuses_with_zero_writes(self) -> None:
        res = self.run_fix(_OfflineCli())
        self.assertFalse(res["ok"])
        self.assertEqual(res["error_code"], "DRC_UNAVAILABLE")
        self.assertEqual(res["boards"], [])
        self.assertIs(res["drc_gate"]["passed"], False)
        self.assertEqual(res["drc_gate"]["status"], "OFFLINE_SKIPPED")
        self.assertEqual(_hash_tree(self.proj), self.before_hashes)

    def test_incomplete_baseline_refuses_with_zero_writes(self) -> None:
        fake = _FakeDrcCli([_payload([], state="incomplete", failed_items=2)])
        res = self.run_fix(fake)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error_code"], "DRC_BASELINE_INCOMPLETE")
        self.assertIs(res["drc_gate"]["passed"], False)
        self.assertEqual(_hash_tree(self.proj), self.before_hashes)
        self.assertEqual(fake.invoke_calls, 1)  # no post-write capture

    def test_post_write_timeout_rolls_back(self) -> None:
        fake = _FakeDrcCli([
            _payload([]),
            subprocess.TimeoutExpired(cmd="lceda-pro invoke", timeout=90),
        ])
        res = self.run_fix(fake)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error_code"], "DRC_GATE_FAILED")
        self.assertEqual(res["drc_gate"]["status"], "DRC_TIMEOUT")
        self.assertIs(res["drc_gate"]["passed"], False)
        self.assertTrue(res["drc_gate"]["rolled_back"])
        self.assertEqual(_hash_tree(self.proj), self.before_hashes)
        self.assertEqual(fake.closed, ["mock-1", "mock-2"])

    def test_post_write_incomplete_rolls_back(self) -> None:
        fake = _FakeDrcCli([_payload([]),
                            _payload([], state="incomplete", failed_items=1)])
        res = self.run_fix(fake)
        self.assertFalse(res["ok"])
        self.assertEqual(res["drc_gate"]["status"], "INCOMPLETE")
        self.assertTrue(res["drc_gate"]["rolled_back"])
        self.assertEqual(_hash_tree(self.proj), self.before_hashes)

    def test_rollback_failure_is_state_unknown_never_success(self) -> None:
        fake = _FakeDrcCli([_payload([]), _payload([_violation()])])
        with mock.patch(
            "layout_polish.service_selective._transaction_rollback",
            return_value={"rolled_back_boards": [],
                          "unknown_boards": [{"pcb_title": "PCB1"}]},
        ):
            res = self.run_fix(fake)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error_code"], "DRC_ROLLBACK_FAILED")
        self.assertFalse(res["drc_gate"]["rolled_back"])
        self.assertFalse(all(e["restored"] for e in res["drc_gate"]["hash_evidence"]))
        self.assertEqual(res["transaction"]["state"], "ROLLBACK_FAILED_STATE_UNKNOWN")
        self.assertEqual(res["canonical_state"], "STATE_UNKNOWN")
        self.assertTrue(res["reconcile_required"])
        self.assertEqual(self.statuses(res)[self.target_id], "STATE_UNKNOWN")
        self.assertNotEqual(_hash_tree(self.proj), self.before_hashes)

    def test_dry_run_preview_never_writes_or_captures(self) -> None:
        fake = _FakeDrcCli([])
        res = services.run_selective_fix(
            self.proj, finding_ids=[self.target_id], dry_run=True,
            verify_drc=True, drc_cli=fake, request_id="dry-preview")
        self.assertEqual(res["drc_gate"]["status"], "DRY_RUN_SKIPPED")
        self.assertIsNone(res["drc_gate"]["passed"])
        self.assertEqual(fake.invoke_calls, 0)
        self.assertEqual(_hash_tree(self.proj), self.before_hashes)

    def test_live_with_verify_drc_refused_not_silently_skipped(self) -> None:
        res = services.run_selective_fix(
            self.proj, finding_ids=[self.target_id], live=True,
            verify_drc=True, drc_cli=_FakeDrcCli([]), request_id="live-drc")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error_code"], "DRC_LIVE_UNSUPPORTED")
        self.assertIs(res["drc_gate"]["passed"], False)
        self.assertEqual(_hash_tree(self.proj), self.before_hashes)

    def test_without_verify_drc_unchanged_legacy_behavior(self) -> None:
        res = services.run_selective_fix(
            self.proj, finding_ids=[self.target_id], validate=False,
            allow_unvalidated_write=True, request_id="no-drc")
        self.assertTrue(res["ok"], res)
        self.assertNotIn("drc_gate", res)
        self.assertIn("drc", res["not_verified"])

    def test_execution_token_binds_verify_drc_declaration(self) -> None:
        preview = services.run_selective_fix(
            self.proj, finding_ids=[self.target_id], dry_run=True,
            validate=False, allow_unvalidated_write=True, verify_drc=True,
            request_id="tok-preview")
        self.assertTrue(preview["execution_token"])
        fake = _FakeDrcCli([_payload([]), _payload([])])
        res = self.run_fix(
            fake, execution_token=preview["execution_token"],
            require_execution_token=True)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["drc_gate"]["status"], "PASS")

    def test_token_issued_without_verify_drc_cannot_execute_with_it(self) -> None:
        preview = services.run_selective_fix(
            self.proj, finding_ids=[self.target_id], dry_run=True,
            validate=False, allow_unvalidated_write=True,
            request_id="tok-preview-plain")
        fake = _FakeDrcCli([_payload([]), _payload([])])
        res = self.run_fix(
            fake, execution_token=preview["execution_token"],
            require_execution_token=True)
        self.assertFalse(res["ok"])
        self.assertEqual(fake.invoke_calls, 0)
        self.assertEqual(_hash_tree(self.proj), self.before_hashes)

    def test_audit_log_records_drc_gate_outcome(self) -> None:
        audit_dir = self.td / "audit"
        fake = _FakeDrcCli([_payload([]), _payload([_violation()])])
        res = self.run_fix(fake, audit_log=AuditLog(audit_dir),
                           audit_entrypoint="test")
        self.assertFalse(res["ok"])
        events = []
        for path in audit_dir.rglob("*.jsonl"):
            events += [json.loads(line) for line in
                       path.read_text(encoding="utf-8").splitlines() if line.strip()]
        finished = [e for e in events if e.get("event_type") == "execution_finished"]
        self.assertEqual(len(finished), 1)
        self.assertEqual(finished[0]["status"], "ROLLED_BACK")
        self.assertEqual(finished[0]["drc_gate"]["status"], "NEW_VIOLATIONS")
        self.assertIs(finished[0]["drc_gate"]["passed"], False)
        self.assertTrue(finished[0]["drc_gate"]["rolled_back"])


class TestSelectiveDrcCli(unittest.TestCase):
    def test_cli_passes_verify_drc_and_exits_1_on_gate_failure(self) -> None:
        with mock.patch(
            "layout_polish.services.run_selective_fix",
            return_value={"ok": False, "error_code": "DRC_GATE_FAILED",
                          "boards": [{"ok": False}],
                          "drc_gate": {"passed": False, "rolled_back": True}},
        ) as run:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["selective-fix", "proj", "--finding-ids", "X",
                               "--verify-drc", "--no-validate"])
        self.assertEqual(rc, 1)
        self.assertIs(run.call_args.kwargs["verify_drc"], True)

    def test_cli_exits_0_when_gate_passes(self) -> None:
        with mock.patch(
            "layout_polish.services.run_selective_fix",
            return_value={"ok": True, "boards": [{"ok": True}],
                          "drc_gate": {"passed": True, "rolled_back": False}},
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["selective-fix", "proj", "--finding-ids", "X",
                               "--verify-drc", "--no-validate"])
        self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
