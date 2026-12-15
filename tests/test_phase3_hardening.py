"""Phase 3 hardening tests: parser fuzz, geometry properties, concurrency and
fault injection through the approval queue."""

from __future__ import annotations

import math
import os
import random
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest import mock

from layout_polish import approvals
from layout_polish.mcp_server import McpServer
from layout_polish.optimizers.geometry2d import (
    aabb_distance,
    aabb_intersects_aabb,
    aabb_overlap_area,
    box_inside_polygon,
    point_in_polygon,
    polygon_area,
)
from layout_polish.parser.degradation import DegradationReport
from layout_polish.parser.eprj3_loader import parse_log_documents
from layout_polish.write_lease import (
    LeaseBusy,
    LeaseExpiredUnknown,
    acquire_lease,
    claim_request,
)


class ParserFuzzTests(unittest.TestCase):
    def test_random_malformed_log_stream_never_crashes_and_reports_loss(self) -> None:
        rng = random.Random(20261215)
        pieces = [
            '{"type":"DOCHEAD","ticket":1}||{"docType":"PCB","uuid":"p1"}|',
            '{"type":"LINE","ticket":2,"id":"l1"}||{"layerId":11,"startX":0,"startY":0,"endX":10,"endY":0,"width":1}|',
            '{"type":"LINE","ticket":3,"id":"l2"}||""|',
            "no separator",
            '{"bad json||{}',
            "[1,2]||{}|",
            '{"type":"LINE","ticket":"oops"}||[]|',
            '{"type":"LINE","ticket":1}||{broken|',
            "",
            "{}||{bad|",
            "{\"type\":\"ATTR\",\"ticket\":9,\"id\":\"a\"}||{\"text\":\"乱码\\u0000\\n\"}|",
            "{}",
        ]
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "fuzz.epcb2"
            lines = [rng.choice(pieces) for _ in range(120)]
            lines.append('{"type":"LINE","ticket":4,"id":"good"}||{"layerId":11}|')
            path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
            report = DegradationReport()
            result = parse_log_documents(path, report=report)
            self.assertIsInstance(result, list)
            self.assertTrue(report.degraded)

    def test_invalid_utf8_is_rejected_explicitly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "bad.epcb2"
            path.write_bytes(b'{"type":"DOCHEAD"}||{\xff}\n')
            with self.assertRaises(ValueError):
                parse_log_documents(path)


def _rotate(points: list[tuple[float, float]], degrees: float) -> list[tuple[float, float]]:
    angle = math.radians(degrees)
    c, s = math.cos(angle), math.sin(angle)
    return [(x * c - y * s, x * s + y * c) for x, y in points]


class GeometryPropertyTests(unittest.TestCase):
    def test_overlap_area_is_symmetric_and_clear_boxes_do_not_overlap(self) -> None:
        rng = random.Random(42)
        for _ in range(100):
            a = (rng.uniform(-100, 100), rng.uniform(-100, 100),
                 rng.uniform(-50, 150), rng.uniform(-50, 150))
            b = (rng.uniform(-100, 100), rng.uniform(-100, 100),
                 rng.uniform(-50, 150), rng.uniform(-50, 150))
            margin = rng.uniform(0.0, 20.0)
            self.assertAlmostEqual(
                aabb_overlap_area(a, b, margin),
                aabb_overlap_area(b, a, margin),
            )
        for i in range(30):
            a = (0.0, 0.0, 10.0, 10.0)
            b = (20.0 + i * 11.0, 0.0, 30.0 + i * 11.0, 10.0)
            self.assertEqual(aabb_overlap_area(a, b), 0.0)
            self.assertFalse(aabb_intersects_aabb(a, b))
            self.assertGreater(aabb_distance(a, b), 0.0)

    def test_polygon_area_survives_rotation_translation_and_reversal(self) -> None:
        rng = random.Random(7)
        for _ in range(50):
            n = rng.randint(3, 12)
            points = [
                (rng.uniform(-20, 20), rng.uniform(-20, 20))
                for _ in range(n)
            ]
            original = polygon_area(points)
            rotated = _rotate(points, rng.uniform(0.0, 360.0))
            dx, dy = rng.uniform(-100, 100), rng.uniform(-100, 100)
            translated = [(x + dx, y + dy) for x, y in rotated]
            self.assertAlmostEqual(original, polygon_area(translated), places=6)
            self.assertAlmostEqual(original, polygon_area(list(reversed(points))), places=6)

    def test_board_containment_is_preserved_by_rigid_transform(self) -> None:
        rng = random.Random(99)
        outline = [(0.0, 0.0), (1000.0, 0.0), (1000.0, 800.0), (0.0, 800.0)]
        for _ in range(80):
            x1 = rng.uniform(10, 900)
            y1 = rng.uniform(10, 700)
            x2 = rng.uniform(x1 + 1, 980)
            y2 = rng.uniform(y1 + 1, 780)
            box = (x1, y1, x2, y2)
            self.assertTrue(box_inside_polygon(box, outline, margin=5.0))
            self.assertTrue(point_in_polygon((x1 + x2) / 2, (y1 + y2) / 2, outline))
            angle = rng.uniform(0.0, 360.0)
            rotated_outline = _rotate(outline, angle)
            corners = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
            for corner in _rotate(corners, angle):
                self.assertTrue(point_in_polygon(corner[0], corner[1], rotated_outline))
        self.assertFalse(point_in_polygon(-1.0, -1.0, outline))
        self.assertFalse(box_inside_polygon((-20.0, 10.0, 50.0, 50.0), outline))


class _TempEnvironment:
    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.lease_dir = self.root / "leases"
        self.approval_dir = self.root / "approvals"

    def __enter__(self):
        self._env = mock.patch.dict(
            os.environ,
            {
                "LAYOUT_POLISH_LEASE_DIR": str(self.lease_dir),
                "LAYOUT_POLISH_APPROVAL_DIR": str(self.approval_dir),
            },
        )
        self._env.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self._env.stop()
        self._tmp.cleanup()


class ConcurrencyStressTests(unittest.TestCase):
    def test_lease_has_single_winner_under_thread_race(self) -> None:
        with _TempEnvironment():
            barrier = Barrier(24)

            def worker(index: int):
                barrier.wait(timeout=10)
                try:
                    lease = acquire_lease(
                        "stress/lease",
                        holder=f"worker-{index}",
                        ttl_seconds=60.0,
                    )
                    return lease
                except LeaseBusy as exc:
                    return exc

            with ThreadPoolExecutor(max_workers=24) as pool:
                results = list(pool.map(worker, range(24)))
            winners = [item for item in results if not isinstance(item, Exception)]
            self.assertEqual(len(winners), 1)
            self.assertEqual(sum(isinstance(item, LeaseBusy) for item in results), 23)
            winners[0].release()
            again = acquire_lease("stress/lease", holder="next", ttl_seconds=60.0)
            again.release()

    def test_claim_has_single_winner_and_completes_once(self) -> None:
        with _TempEnvironment():
            barrier = Barrier(16)

            def worker(_: int):
                barrier.wait(timeout=10)
                return claim_request("stress/claim", params_hash="h1")

            with ThreadPoolExecutor(max_workers=16) as pool:
                results = list(pool.map(worker, range(16)))
            winners = [claim for claim, _existing in results if claim is not None]
            self.assertEqual(len(winners), 1)
            existing = [existing for claim, existing in results if claim is None]
            self.assertEqual(len(existing), 15)
            self.assertTrue(all(item.get("state") == "IN_PROGRESS" for item in existing))
            winners[0].finish({"ok": True})
            next_claim, next_existing = claim_request("stress/claim", params_hash="h1")
            self.assertIsNone(next_claim)
            self.assertEqual(next_existing["state"], "COMPLETED")

    def test_approval_claim_is_single_winner(self) -> None:
        with _TempEnvironment():
            preview = {
                "ok": True,
                "execution_token": "tok",
                "ops_hash": "h",
                "baseline_fingerprint": "fp",
            }
            op = approvals.create_operation(
                "optimize_silkscreen",
                {"project": "board.eprj3", "dry_run": True},
                preview,
            )
            approvals.approve_operation(op["operation_id"], approver="tester")
            barrier = Barrier(12)

            def worker(_: int):
                barrier.wait(timeout=10)
                try:
                    return approvals.claim_operation(op["operation_id"])
                except approvals.ApprovalError as exc:
                    return exc

            with ThreadPoolExecutor(max_workers=12) as pool:
                results = list(pool.map(worker, range(12)))
            winners = [item for item in results if not isinstance(item, Exception)]
            self.assertEqual(len(winners), 1)
            self.assertEqual(
                sum(isinstance(item, approvals.ApprovalError) for item in results), 11
            )

    def test_corrupt_lease_is_not_silently_overwritten(self) -> None:
        with _TempEnvironment() as env:
            from layout_polish.write_lease import _key_file

            path = _key_file("write", "corrupt")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{", encoding="utf-8")
            with self.assertRaises(LeaseExpiredUnknown):
                acquire_lease("corrupt", holder="x", ttl_seconds=60.0)
            self.assertEqual(path.read_text(encoding="utf-8"), "{")


class FaultInjectionTests(unittest.TestCase):
    def test_executor_exception_marks_operation_failed_and_blocks_retry(self) -> None:
        with _TempEnvironment():
            server = McpServer()
            preview = {
                "ok": True,
                "execution_token": "tok",
                "ops_hash": "h",
                "baseline_fingerprint": "fp",
            }
            from layout_polish import services

            with mock.patch.object(services, "run_silkscreen", return_value=preview):
                queued = server.dispatch_tool(
                    "optimize_silkscreen", {"project": "board.eprj3"}
                )
            op_id = queued["operation_id"]
            approvals.approve_operation(op_id, approver="tester")
            with mock.patch.object(
                services, "run_silkscreen", side_effect=RuntimeError("boom")
            ):
                failed = server.dispatch_tool(
                    "execute_approved_operation", {"operation_id": op_id}
                )
            self.assertFalse(failed["ok"])
            self.assertEqual(failed["error_code"], "APPROVAL_EXECUTION_FAILED")
            self.assertEqual(approvals.get_operation(op_id)["status"], "failed")
            retry = server.dispatch_tool(
                "execute_approved_operation", {"operation_id": op_id}
            )
            self.assertFalse(retry["ok"])
            self.assertEqual(retry["error_code"], "APPROVAL_STATE_CONFLICT")


if __name__ == "__main__":
    unittest.main()
