"""Phase 4 closure: ECO Diff scope + selective-repair traceability.

Synthetic + sample-copy based only; ``samples/`` is never modified.
Pins: pre-repair snapshot + hash, op-record completeness, post-repair
independent re-read, unselected-object invariance, failure rollback /
STATE_UNKNOWN on rollback failure, and diff-view linkage to snapshot
hashes. Cross-version semantic diff is L0 (explicitly not done); the
view must keep declaring provenance-only coverage.
"""

from __future__ import annotations

import hashlib
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish import services  # noqa: E402
from layout_polish.diff_view import (  # noqa: E402
    build_selective_diff_view,
    build_selective_diff_view_from_board,
)
from layout_polish.parser.eprj3_loader import load_eprj3_project  # noqa: E402
from layout_polish.selective import collect_findings  # noqa: E402

SAMPLES = ROOT / "samples"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _model_dump(board: Path, skip_silk_designator: str = "") -> dict:
    """Field-level dump of parsed objects for invariance comparison."""
    proj = load_eprj3_project(board)
    pcb = proj.pcbs[0]
    comps = {}
    for comp in pcb.components.values():
        silk = comp.silkscreen
        pose = None
        if silk is not None and silk.designator != skip_silk_designator:
            pose = (round(silk.x, 3), round(silk.y, 3), round(silk.angle, 3),
                    round(silk.font_size, 3))
        comps[comp.designator] = (round(comp.x, 3), round(comp.y, 3),
                                  round(comp.angle, 3), comp.layer_id, pose,
                                  len(comp.pads))
    tracks = sorted((t.line_id, t.net_name, t.layer_id, round(t.x1, 3), round(t.y1, 3),
                     round(t.x2, 3), round(t.y2, 3), round(t.width, 3))
                    for t in pcb.tracks)
    vias = sorted((v.via_id, round(v.x, 3), round(v.y, 3)) for v in pcb.vias)
    return {"components": comps, "tracks": tracks, "vias": vias}


class EcoClosureBase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.td = Path(self._td.name)
        self.addCleanup(self._td.cleanup)
        self.board = self.td / "usb_hub_board"
        shutil.copytree(SAMPLES / "usb_hub_board", self.board)
        proj = load_eprj3_project(self.board)
        self.pcb_path = Path(proj.pcbs[0].pcb_path)
        self.fc = collect_findings(proj.pcbs[0], proj.schematic)
        self.m1 = [f for f in self.fc.findings if f.module == "M1" and f.fixable][0]

    def _apply_one(self, request_id: str) -> dict:
        return services.run_selective_fix(
            self.board, validate=False, allow_unvalidated_write=True,
            finding_ids=[self.m1.finding_id], request_id=request_id)


class TestSnapshotAndTraceability(EcoClosureBase):
    def test_snapshot_exists_with_hash_and_diff_links_to_it(self) -> None:
        before_hash = _sha(self.pcb_path)
        res = self._apply_one("eco-snap")
        board = res["boards"][0]
        self.assertTrue(board["ok"], board)
        # Transaction manifest: pre-repair snapshot + hash of original.
        manifest = res["transaction"]["manifest"]
        self.assertEqual(len(manifest), 1)
        self.assertEqual(manifest[0]["sha256_before"], before_hash)
        backup = Path(manifest[0]["backup_path"])
        self.assertTrue(backup.is_file())
        self.assertEqual(_sha(backup), before_hash)
        self.assertEqual(board["fingerprint"], before_hash)
        for snap in board["snapshot_paths"]:
            self.assertTrue(Path(snap).is_file(), snap)
        # Diff view (disk path) renders the logged op and links back to
        # the same fingerprint/snapshot/writeback hashes.
        findings = [f.to_dict() for f in self.fc.findings
                    if f.finding_id == self.m1.finding_id]
        view = build_selective_diff_view_from_board(board, findings)
        self.assertEqual(view["source"], "provenance")
        self.assertFalse(view["coverage"]["inferred"])
        self.assertEqual(view["provenance"]["board_fingerprint_sha256"], before_hash)
        self.assertEqual(view["provenance"]["snapshot_paths"], board["snapshot_paths"])
        wb = view["provenance"]["writebacks"][0]
        self.assertEqual(wb["file_sha256_before"], before_hash)
        self.assertEqual(wb["file_sha256_after"], _sha(self.pcb_path))
        self.assertNotEqual(wb["file_sha256_after"], before_hash)

    def test_op_record_completeness_and_independent_reread(self) -> None:
        res = self._apply_one("eco-op")
        board = res["boards"][0]
        actions = board["applied_actions"]
        self.assertEqual(len(actions), 1)
        action = actions[0]["action"]
        # Object, attribute identity, before/after all recorded.
        self.assertEqual(actions[0]["finding_id"], self.m1.finding_id)
        self.assertTrue(action["designator"])
        self.assertTrue(action["attr_id"])
        for side in ("from", "to"):
            for key in ("x_mil", "y_mil", "angle_deg", "fontSize_mil", "strokeWidth_mil"):
                self.assertIn(key, action[side])
        self.assertEqual(action["from"]["x_mil"], round(self.m1.before_state["x"], 3))
        # Diff entry carries the same before/after verbatim.
        findings = [self.m1.to_dict()]
        view = build_selective_diff_view_from_board(board, findings)
        entries = [e for g in view["groups"] for e in g["entries"]]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["before"], action["from"])
        self.assertEqual(entries[0]["after"], action["to"])
        self.assertEqual(entries[0]["target_id"], action["attr_id"])
        self.assertEqual(entries[0]["finding_id"], self.m1.finding_id)
        # Independent re-read from disk: pose matches recorded after,
        # and the selected finding is gone on re-audit.
        proj = load_eprj3_project(self.board)
        silk = next(c.silkscreen for c in proj.pcbs[0].components.values()
                    if c.silkscreen and c.silkscreen.designator == action["designator"])
        self.assertAlmostEqual(silk.x, action["to"]["x_mil"], places=2)
        self.assertAlmostEqual(silk.y, action["to"]["y_mil"], places=2)
        after_ids = {f.finding_id for f in
                     collect_findings(proj.pcbs[0], proj.schematic).findings}
        self.assertNotIn(self.m1.finding_id, after_ids)

    def test_unselected_objects_field_identical(self) -> None:
        des = self.m1.before_state["designator"]
        before = _model_dump(self.board, skip_silk_designator=des)
        res = self._apply_one("eco-invariance")
        self.assertTrue(res["boards"][0]["ok"])
        self.assertFalse(res["boards"][0]["authorization_violation"])
        after = _model_dump(self.board, skip_silk_designator=des)
        self.assertEqual(before, after)


class TestFailureRecovery(EcoClosureBase):
    def test_mid_apply_failure_rolls_back_byte_identical(self) -> None:
        by_id = {f.finding_id: f for f in self.fc.findings}
        via = [f for f in by_id.values() if f.fix_command == "gnd-vias"][0]
        before_hash = _sha(self.pcb_path)
        with patch("layout_polish.service_selective.place_gnd_vias",
                   side_effect=RuntimeError("injected mid-apply failure")):
            res = services.run_selective_fix(
                self.board, validate=False, allow_unvalidated_write=True,
                finding_ids=[self.m1.finding_id, via.finding_id],
                request_id="eco-rollback")
        self.assertEqual(res["transaction"]["state"], "ROLLED_BACK")
        self.assertEqual(_sha(self.pcb_path), before_hash)
        statuses = {r["finding_id"]: r["status"]
                    for r in res["boards"][0]["results"]}
        self.assertEqual(statuses[self.m1.finding_id], "ROLLED_BACK")
        self.assertEqual(statuses[via.finding_id], "FAILED")

    def test_rollback_failure_is_state_unknown_never_success(self) -> None:
        # Unit-level: backup vanished after a write -> rollback cannot
        # restore -> STATE_UNKNOWN + reconcile, ok=False.
        target = self.td / "board.epcb2"
        target.write_bytes(b"changed")
        txn = {"transaction_id": "t", "manifest": [{
            "pcb_title": "PCB1", "path": str(target),
            "sha256_before": hashlib.sha256(b"original").hexdigest(),
            "backup_path": str(self.td / "missing.bak"),
        }]}
        result = {"ok": True, "boards": [{
            "results": [{"finding_id": "f1", "status": "APPLIED_VERIFIED"},
                        {"finding_id": "f2", "status": "FAILED"}],
        }]}
        out = services._selective_transaction_finish(
            result, txn, keep_partial_success=False)
        self.assertEqual(out["transaction"]["state"],
                         "ROLLBACK_FAILED_STATE_UNKNOWN")
        self.assertEqual(out["error_code"], "STATE_UNKNOWN")
        self.assertTrue(out["reconcile_required"])
        self.assertFalse(out["ok"])
        self.assertEqual(len(out["transaction"]["unknown"]), 1)


class TestDiffScopeHonesty(unittest.TestCase):
    def test_unknown_applied_action_reported_not_dropped(self) -> None:
        view = build_selective_diff_view(
            [], [], [], applied_actions=[{"finding_id": "x", "command": "bogus",
                                         "action": {}}])
        self.assertEqual(len(view["unrenderable"]), 1)
        self.assertEqual(view["summary"]["total_ops"], 0)

    def test_docs_do_not_conflate_semantic_diff(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        claims = (ROOT / "docs" / "CLAIMS.md").read_text(encoding="utf-8")
        registry = (ROOT / "docs" / "VERIFICATION-LEVELS.md").read_text(encoding="utf-8")
        self.assertIn("不做跨版本对象匹配", readme)
        self.assertNotIn("尚未接进 Studio 的选择性修复流程", readme)
        self.assertIn("跨版本语义 diff", registry)
        self.assertIn("L0（明确不做）", registry)
        self.assertIn("只渲染本次修复 op-log", claims)


if __name__ == "__main__":
    unittest.main()
