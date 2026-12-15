"""Phase 3: service approval queue, MCP write routing, and typed contracts."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from layout_polish import approvals, services
from layout_polish.mcp_server import McpServer
from layout_polish.service_contracts import (
    AuditExitVerdict,
    AuditFinishOutcome,
    Refusal,
    SnapshotDecision,
    TransactionOutcome,
)


class ApprovalQueueTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._env = mock.patch.dict(
            os.environ,
            {"LAYOUT_POLISH_APPROVAL_DIR": str(Path(self._tmp.name) / "approvals")},
        )
        self._env.start()
        self.addCleanup(self._env.stop)

    def _create(self, **kw):
        preview = {
            "ok": True,
            "execution_token": "tok-preview",
            "ops_hash": "ops-1",
            "baseline_fingerprint": "fp-1",
        }
        return approvals.create_operation(
            "optimize_silkscreen",
            {"project": "board.eprj3", "dry_run": True},
            preview,
            now=kw.pop("now", 100.0),
            **kw,
        )

    def test_create_hides_token_and_lifecycle_claims_once(self) -> None:
        created = self._create()
        op_id = created["operation_id"]
        self.assertTrue(op_id.startswith("op_"))
        self.assertEqual(created["status"], "pending")
        self.assertNotIn("execution_token", created["preview"])

        listed = approvals.list_operations(status="pending", now=101.0)
        self.assertEqual([item["operation_id"] for item in listed], [op_id])

        approved = approvals.approve_operation(op_id, approver="tester", now=102.0)
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(approved["approved_by"], "tester")

        claimed = approvals.claim_operation(op_id, now=103.0)
        self.assertEqual(claimed["status"], "running")
        with self.assertRaises(approvals.ApprovalError) as ctx:
            approvals.claim_operation(op_id, now=104.0)
        self.assertEqual(ctx.exception.code, "APPROVAL_STATE_CONFLICT")

        token = approvals.execution_token_for(op_id, now=105.0)
        self.assertEqual(token, "tok-preview")

        done = approvals.complete_operation(op_id, ok=True, result={"ok": True}, now=500.0)
        self.assertEqual(done["status"], "consumed")
        self.assertTrue(done["result_ok"])

    def test_expiry_blocks_approval_but_not_running_completion(self) -> None:
        created = self._create(ttl_seconds=10.0, now=100.0)
        op_id = created["operation_id"]
        with self.assertRaises(approvals.ApprovalError) as ctx:
            approvals.approve_operation(op_id, now=200.0)
        self.assertEqual(ctx.exception.code, "APPROVAL_EXPIRED")

        approvals.approve_operation(op_id, now=101.0)
        approvals.claim_operation(op_id, now=102.0)
        done = approvals.complete_operation(op_id, ok=False, result={"error": "boom"}, now=1000.0)
        self.assertEqual(done["status"], "consumed")
        self.assertFalse(done["result_ok"])

    def test_reject_is_terminal(self) -> None:
        op_id = self._create()["operation_id"]
        rejected = approvals.reject_operation(op_id, approver="tester", note="no", now=101.0)
        self.assertEqual(rejected["status"], "rejected")
        with self.assertRaises(approvals.ApprovalError):
            approvals.approve_operation(op_id, now=102.0)

    def test_forbidden_arguments_and_preview_token_required(self) -> None:
        with self.assertRaises(approvals.ApprovalError) as ctx:
            approvals.create_operation(
                "optimize_silkscreen",
                {"project": "x", "yolo_authorized": True},
                {"execution_token": "tok"},
            )
        self.assertEqual(ctx.exception.code, "APPROVAL_FORBIDDEN_ARGUMENT")
        with self.assertRaises(approvals.ApprovalError) as ctx:
            approvals.create_operation("optimize_silkscreen", {"project": "x"}, {"ok": True})
        self.assertEqual(ctx.exception.code, "APPROVAL_NO_PREVIEW_TOKEN")


class McpApprovalRoutingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._env = mock.patch.dict(
            os.environ,
            {"LAYOUT_POLISH_APPROVAL_DIR": str(Path(self._tmp.name) / "approvals")},
        )
        self._env.start()
        self.addCleanup(self._env.stop)
        self.server = McpServer()

    def _preview_result(self):
        return {
            "ok": True,
            "execution_token": "tok-preview",
            "ops_hash": "ops-1",
            "baseline_fingerprint": "fp-1",
            "planned": 1,
        }

    def test_preview_queues_and_direct_write_is_rejected(self) -> None:
        with mock.patch.object(services, "run_silkscreen", return_value=self._preview_result()) as patched:
            preview = self.server.dispatch_tool("optimize_silkscreen", {"project": "board.eprj3"})
            self.assertEqual(preview["approval_status"], "pending")
            op_id = preview["operation_id"]
            self.assertIn("approval_hint", preview)
            self.assertEqual(patched.call_count, 1)

            direct = self.server.dispatch_tool(
                "optimize_silkscreen", {"project": "board.eprj3", "dry_run": False}
            )
            self.assertFalse(direct["ok"])
            self.assertEqual(direct["error_code"], "APPROVAL_REQUIRED")
            self.assertEqual(patched.call_count, 1)

        approvals.approve_operation(op_id, approver="tester")
        with mock.patch.object(services, "run_silkscreen", return_value={"ok": True}) as patched:
            executed = self.server.dispatch_tool("execute_approved_operation", {"operation_id": op_id})
            self.assertTrue(executed["ok"])
            self.assertEqual(executed["approval_status"], "approved")
            self.assertNotIn("execution_token", executed)
            self.assertEqual(patched.call_args.kwargs["dry_run"], False)
            self.assertEqual(patched.call_args.kwargs["execution_token"], "tok-preview")
            self.assertEqual(patched.call_args.args[0], "board.eprj3")

            again = self.server.dispatch_tool("execute_approved_operation", {"operation_id": op_id})
            self.assertFalse(again["ok"])
            self.assertEqual(again["error_code"], "APPROVAL_STATE_CONFLICT")
            self.assertEqual(patched.call_count, 1)

    def test_execute_requires_operation_id_only(self) -> None:
        with self.assertRaises(ValueError):
            self.server.dispatch_tool(
                "execute_approved_operation",
                {"operation_id": "op_0000000000000000", "project": "/arbitrary/path"},
            )

    def test_nested_yolo_and_workflow_real_write_rejected(self) -> None:
        nested = self.server.dispatch_tool(
            "run_workflow_pipeline",
            {"project": "x", "steps": [{"name": "optimize_silkscreen", "yolo_authorized": True}]},
        )
        self.assertEqual(nested["error_code"], "APPROVAL_FORBIDDEN_ARGUMENT")
        workflow = self.server.dispatch_tool(
            "run_workflow_pipeline", {"project": "x", "dry_run": False}
        )
        self.assertEqual(workflow["error_code"], "APPROVAL_REQUIRED")
        staged_step = self.server.dispatch_tool(
            "run_workflow_pipeline",
            {"project": "x", "steps": [{"name": "optimize_silkscreen", "dry_run": False}]},
        )
        self.assertEqual(staged_step["error_code"], "APPROVAL_REQUIRED")


class TypedContractTests(unittest.TestCase):
    def test_contract_serialization_and_application(self) -> None:
        refusal = Refusal("BOARD_OUTLINE_OPEN", "outline open", extras={"status": "FAILED"})
        data = refusal.to_dict()
        self.assertEqual(data["error_code"], "BOARD_OUTLINE_OPEN")
        self.assertEqual(data["status"], "FAILED")
        applied = refusal.apply_to({"ok": True})
        self.assertFalse(applied["ok"])
        self.assertEqual(applied["error_code"], "BOARD_OUTLINE_OPEN")

        txn = TransactionOutcome(
            mode="transactional", state="APPLIED_VERIFIED", applied=["b1"],
            rolled_back=[], failed=[], blocked_or_skipped=[], unknown=[],
            rolled_back_boards=[], manifest=[], transaction_id="t1",
        )
        self.assertEqual(txn.to_dict()["state"], "APPLIED_VERIFIED")
        finish = AuditFinishOutcome(status="APPLIED_VERIFIED", ok=True, reconcile_required=False)
        self.assertTrue(finish.ok)
        verdict = AuditExitVerdict("fail", True, 0, 0, 1, {"M1": {"warn": 1}})
        self.assertEqual(verdict.to_dict()["exit_code"], 0)
        self.assertEqual(SnapshotDecision("APPLIED_VERIFIED", True).raw_state, "APPLIED_VERIFIED")


if __name__ == "__main__":
    unittest.main()
