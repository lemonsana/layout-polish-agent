"""Tests for selective fix (finding_id selection, precheck, per-item verification).

Covers the 12 items from the task brief plus identity stability, unknown /
unfixable handling, CLI, Bridge and MCP entry points.

All write tests run exclusively inside `tempfile.TemporaryDirectory()` copies
of the sample boards, so `samples/` is never modified. Offline only: no
`lceda-pro`, no Windows, no live EDA.
Run with standard library only:
    PYTHONPATH=src python -m unittest discover -s tests -v
"""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish import services
from layout_polish.cli import main as cli_main
from layout_polish.mcp_server import McpServer
from layout_polish.parser.epcb2_writer import Epcb2Writer
from layout_polish.parser.eprj3_loader import (
    PcbModel,
    TrackSegment,
    load_eprj3_project,
    load_pcb_file,
)
from layout_polish.selective import (
    CONFLICT,
    TARGET_CHANGED,
    TARGET_MISSING,
    Finding,
    FindingCollection,
    Selection,
    collect_findings,
    precheck_selection,
)
from layout_polish.server.app import BridgeBackend

SAMPLES = ROOT / "samples"


def _hash_tree(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and ".layout_polish_backups" not in path.parts:
            out[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


class SelectiveFixTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.td = Path(self._td.name)
        self.addCleanup(self._td.cleanup)

    def copy_board(self, name: str) -> Path:
        dest = self.td / name
        shutil.copytree(SAMPLES / name, dest)
        return dest

    def load_collection(self, project: Path) -> tuple[Any, PcbModel, FindingCollection]:
        proj = load_eprj3_project(project)
        self.assertEqual(len(proj.pcbs), 1)
        pcb = proj.pcbs[0]
        return proj, pcb, collect_findings(pcb, proj.schematic)

    def findings_map(self, project: Path) -> dict[str, Finding]:
        _proj, _pcb, fc = self.load_collection(project)
        return fc.by_id()

    def statuses(self, board_result: dict[str, Any]) -> dict[str, str]:
        return {r["finding_id"]: r["status"] for r in board_result.get("results") or []}

    def pose_of(self, project: Path, designator: str) -> tuple[float, float, float] | None:
        proj = load_eprj3_project(project)
        for comp in proj.pcbs[0].components.values():
            silk = comp.silkscreen
            if silk is not None and silk.designator == designator:
                return (silk.x, silk.y, silk.angle)
        return None


class TestFindingIdentity(SelectiveFixTestBase):
    def test_findings_have_stable_ids(self) -> None:
        """finding_id is deterministic across runs; fixable items carry a command."""
        board = self.copy_board("usb_hub_board")
        first = services.list_findings(board)["boards"][0]
        second = services.list_findings(board)["boards"][0]
        self.assertEqual(
            [f["finding_id"] for f in first["findings"]],
            [f["finding_id"] for f in second["findings"]],
        )
        self.assertEqual(len({f["finding_id"] for f in first["findings"]}), len(first["findings"]))
        for f in first["findings"]:
            self.assertRegex(f["finding_id"], r"^[^|]+\|(M[1-5]|RECOGNITION|DS):")  # board domain + module
            if f["fixable"]:
                self.assertIn(f["fix_command"], ("silkscreen", "chamfer", "gnd-vias"))
            else:
                self.assertIsNone(f["fix_command"])
                self.assertTrue(f["unfixable_reason"])

    def test_unknown_finding_id_raises_and_writes_nothing(self) -> None:
        board = self.copy_board("usb_hub_board")
        before = _hash_tree(board)
        with self.assertRaises(ValueError):
            services.run_selective_fix(board, validate=False, allow_unvalidated_write=True, finding_ids=["M9:NOPE"])
        self.assertEqual(_hash_tree(board), before)


class TestSelectiveExecution(SelectiveFixTestBase):
    def test_01_select_single_m2_fix(self) -> None:
        """Task item 1: only one item selected -> only that corner is chamfered."""
        board = self.copy_board("usb_hub_board")
        by_id = self.findings_map(board)
        m2 = [f for f in by_id.values() if f.module == "M2" and f.fixable]
        self.assertEqual(len(m2), 1)
        target = m2[0].finding_id
        res = services.run_selective_fix(board, validate=False, allow_unvalidated_write=True, finding_ids=[target], request_id="t01")
        b = res["boards"][0]
        self.assertTrue(b["ok"], b)
        self.assertFalse(b["authorization_violation"])
        self.assertEqual(self.statuses(b)[target], "APPLIED_UNVERIFIED_FORMAT")
        after = self.findings_map(board)
        branch = [f for f in by_id.values() if f.module == "M2" and not f.fixable]
        for f in branch:
            self.assertIn(f.finding_id, after, f"unselected branch corner {f.finding_id} changed")

    def test_02_select_multiple_independent(self) -> None:
        """Task item 2: several independent items (M2 + M1) all verified."""
        board = self.copy_board("usb_hub_board")
        by_id = self.findings_map(board)
        m1 = [f for f in by_id.values() if f.module == "M1" and f.fixable]
        m2 = [f for f in by_id.values() if f.module == "M2" and f.fixable]
        des1, des2 = m1[0].before_state["designator"], None
        pick = [m1[0]]
        for f in m1[1:]:
            if f.before_state["designator"] != des1:
                des2 = f.before_state["designator"]
                pick.append(f)
                break
        self.assertIsNotNone(des2)
        pick.append(m2[0])
        poses_before = {d: self.pose_of(board, d) for d in (des1, des2)}
        unselected = [f for f in m1 if f.before_state["designator"] not in (des1, des2)][:2]
        unselected_poses = {f.before_state["designator"]: self.pose_of(board, f.before_state["designator"]) for f in unselected}
        res = services.run_selective_fix(board, validate=False, allow_unvalidated_write=True, finding_ids=[f.finding_id for f in pick], request_id="t02")
        b = res["boards"][0]
        self.assertTrue(b["ok"], b)
        self.assertFalse(b["authorization_violation"])
        st = self.statuses(b)
        for f in pick:
            self.assertEqual(st[f.finding_id], "APPLIED_UNVERIFIED_FORMAT", f)
        for des, pose in poses_before.items():
            self.assertNotEqual(self.pose_of(board, des), pose, f"selected {des} did not move")
        for des, pose in unselected_poses.items():
            self.assertEqual(self.pose_of(board, des), pose, f"unselected {des} moved")

    def test_03_select_dependent_shared_via(self) -> None:
        """Task item 3: M3+M5 findings sharing one GND pad -> one via fixes both."""
        board = self.copy_board("stm32f405_board")
        by_id = self.findings_map(board)
        legacy_pair = ["M3:U3:1:GND_VIA_TOO_FAR:C1", "M5:FAR_CAP_GND_VIA:C1:1564.95:1132.82"]
        legacy_map = {f.legacy_finding_id: f.finding_id for f in by_id.values()}
        for fid in legacy_pair:
            self.assertIn(fid, legacy_map)
        pair = [legacy_map[fid] for fid in legacy_pair]
        _proj, pcb_before, _fc = self.load_collection(board)
        vias_before = len(pcb_before.vias)
        res = services.run_selective_fix(board, validate=False, allow_unvalidated_write=True, finding_ids=pair, request_id="t03")
        b = res["boards"][0]
        self.assertTrue(b["ok"], b)
        st = self.statuses(b)
        for fid in pair:
            self.assertEqual(st[fid], "APPLIED_UNVERIFIED_FORMAT", b)
        groups = [g for g in b["dependency_groups"] if g["kind"] == "SHARED_GND_VIA_TARGET"]
        self.assertTrue(any(set(pair) <= set(g["finding_ids"]) for g in groups), b["dependency_groups"])
        _proj, pcb_after, _fc = self.load_collection(board)
        self.assertEqual(len(pcb_after.vias), vias_before + 1, "shared target must place exactly one via")

    def test_04_conflicting_corners_blocked_unit(self) -> None:
        """Task item 4: two corners sharing a track too short for both chamfers."""
        tracks = [
            TrackSegment("L1", "NET_X", 1, 0.0, 0.0, 100.0, 0.0, 10.0),
            TrackSegment("L2", "NET_X", 1, 100.0, 0.0, 100.0, 10.0, 10.0),
            TrackSegment("L3", "NET_X", 1, 100.0, 10.0, 200.0, 10.0, 10.0),
        ]
        pcb = PcbModel(pcb_path=Path("/tmp/synthetic.epcb2"), title="synthetic", tracks=tracks)
        f1 = Finding("M2:L1:L2", "M2", "RIGHT_ANGLE", ("L1", "L2"), "走线直角", "", "WARN", True,
                     fix_command="chamfer",
                     before_state={"line_a": (0.0, 0.0, 100.0, 0.0), "line_b": (100.0, 0.0, 100.0, 10.0)})
        f2 = Finding("M2:L2:L3", "M2", "RIGHT_ANGLE", ("L2", "L3"), "走线直角", "", "WARN", True,
                     fix_command="chamfer",
                     before_state={"line_a": (100.0, 0.0, 100.0, 10.0), "line_b": (100.0, 10.0, 200.0, 10.0)})
        base = FindingCollection([f1, f2], pcb_title="synthetic", pcb_path="/tmp/synthetic.epcb2", fingerprint="")
        fresh = FindingCollection([f1, f2], pcb_title="synthetic", pcb_path="/tmp/synthetic.epcb2", fingerprint="")
        result = precheck_selection(base, pcb, fresh, Selection(selected={"M2:L1:L2", "M2:L2:L3"}))
        by_id = {item.finding_id: item for item in result.items}
        # Shared 10 mil track needs >= 2*4+3 = 11 mil for two chamfers.
        self.assertEqual(by_id["M2:L1:L2"].code, CONFLICT)
        self.assertEqual(by_id["M2:L2:L3"].code, CONFLICT)
        self.assertFalse(by_id["M2:L1:L2"].ok)

    def test_05_target_modified_after_selection(self) -> None:
        """Task item 5: target changed after listing -> blocked, nothing written."""
        board = self.copy_board("usb_hub_board")
        _proj, pcb, base = self.load_collection(board)
        m2 = [f for f in base.findings if f.module == "M2" and f.fixable][0]
        # Unit level: extend the far end of the target line along its own
        # direction (corner and 90-degree angle unchanged, so the finding
        # still exists with the same id but a different before_state).
        line_a = m2.before_state["line_a"]
        line_b = m2.before_state["line_b"]
        ends_a = {(line_a[0], line_a[1]), (line_a[2], line_a[3])}
        ends_b = {(line_b[0], line_b[1]), (line_b[2], line_b[3])}
        corner = next(iter(ends_a & ends_b))
        far = next(iter(ends_a - {corner}))
        step = (0.0 if far[0] == corner[0] else (30.0 if far[0] > corner[0] else -30.0),
                0.0 if far[1] == corner[1] else (30.0 if far[1] > corner[1] else -30.0))
        mutated = load_pcb_file(pcb.pcb_path)
        for track in mutated.tracks:
            if track.line_id == m2.target_ids[0]:
                if (track.x1, track.y1) == far:
                    track.x1 += step[0]
                    track.y1 += step[1]
                elif (track.x2, track.y2) == far:
                    track.x2 += step[0]
                    track.y2 += step[1]
                else:
                    self.fail("far endpoint not found on target track")
        fresh = collect_findings(mutated, _proj.schematic)
        base_nofp = FindingCollection(list(base.findings), base.pcb_title, base.pcb_path, "")
        fresh_nofp = FindingCollection(list(fresh.findings), fresh.pcb_title, fresh.pcb_path, "")
        pre = precheck_selection(base_nofp, mutated, fresh_nofp, Selection(selected={m2.finding_id}))
        self.assertEqual(pre.items[0].code, TARGET_CHANGED)
        self.assertFalse(pre.items[0].ok)
        # Service level: move the same line on disk, then run against the old baseline.
        pcb_path = next(board.rglob("PCB1.epcb2"))
        writer = Epcb2Writer(pcb_path)
        rec = writer.get_record("LINE", m2.target_ids[0])
        self.assertIsNotNone(rec)
        track = next(t for t in pcb.tracks if t.line_id == m2.target_ids[0])
        if (track.x1, track.y1) == far:
            update = {"startX": float(rec["startX"]) + step[0], "startY": float(rec["startY"]) + step[1]}
        else:
            update = {"endX": float(rec["endX"]) + step[0], "endY": float(rec["endY"]) + step[1]}
        writer.update_record("LINE", m2.target_ids[0], update)
        writer.commit(validate=False)
        hash_after_edit = _hash_tree(board)
        res = services.run_selective_fix(board, validate=False, allow_unvalidated_write=True, finding_ids=[m2.finding_id], baseline=base, request_id="t05")
        b = res["boards"][0]
        self.assertFalse(b["ok"])
        self.assertEqual(self.statuses(b)[m2.finding_id], "BLOCKED")
        self.assertTrue(b["precheck"]["pcb_changed"])
        self.assertEqual(_hash_tree(board), hash_after_edit, "blocked run must not write anything")

    def test_06_target_deleted_after_selection(self) -> None:
        """Task item 6: target deleted after listing -> blocked, nothing written."""
        board = self.copy_board("usb_hub_board")
        _proj, pcb, base = self.load_collection(board)
        m2 = [f for f in base.findings if f.module == "M2" and f.fixable][0]
        line_a, _line_b = m2.target_ids
        # Unit level: delete the target in memory, fingerprints cleared.
        mutated = load_pcb_file(pcb.pcb_path)
        mutated.tracks = [t for t in mutated.tracks if t.line_id != line_a]
        fresh = collect_findings(mutated, _proj.schematic)
        base_nofp = FindingCollection(list(base.findings), base.pcb_title, base.pcb_path, "")
        fresh_nofp = FindingCollection(list(fresh.findings), fresh.pcb_title, fresh.pcb_path, "")
        pre = precheck_selection(base_nofp, mutated, fresh_nofp, Selection(selected={m2.finding_id}))
        self.assertEqual(pre.items[0].code, TARGET_MISSING)
        # Service level: delete the LINE record on disk, then run against the old baseline.
        pcb_path = next(board.rglob("PCB1.epcb2"))
        writer = Epcb2Writer(pcb_path)
        writer.delete_record("LINE", line_a)
        writer.commit(validate=False)
        hash_after_edit = _hash_tree(board)
        res = services.run_selective_fix(board, validate=False, allow_unvalidated_write=True, finding_ids=[m2.finding_id], baseline=base, request_id="t06")
        b = res["boards"][0]
        self.assertEqual(self.statuses(b)[m2.finding_id], "BLOCKED")
        self.assertTrue(b["precheck"]["pcb_changed"])
        self.assertEqual(_hash_tree(board), hash_after_edit, "blocked run must not write anything")

    def test_07_single_item_failure(self) -> None:
        """Task item 7: one batch raises -> that item FAILED, disk untouched."""
        board = self.copy_board("usb_hub_board")
        by_id = self.findings_map(board)
        via = [f for f in by_id.values() if f.fix_command == "gnd-vias"][0]
        before = _hash_tree(board)
        with patch("layout_polish.service_selective.place_gnd_vias", side_effect=RuntimeError("injected failure")):
            res = services.run_selective_fix(board, validate=False, allow_unvalidated_write=True, finding_ids=[via.finding_id], request_id="t07")
        b = res["boards"][0]
        self.assertFalse(b["ok"])
        self.assertEqual(self.statuses(b)[via.finding_id], "FAILED")
        self.assertEqual(_hash_tree(board), before)

    def test_08_partial_success_partial_failure(self) -> None:
        """Task item 8 (P1-9): one batch fails -> whole transaction rolls
        back by default; report stays per-item (ROLLED_BACK/FAILED)."""
        board = self.copy_board("usb_hub_board")
        by_id = self.findings_map(board)
        m2 = [f for f in by_id.values() if f.module == "M2" and f.fixable][0]
        m1 = [f for f in by_id.values() if f.module == "M1" and f.fixable][0]
        via = [f for f in by_id.values() if f.fix_command == "gnd-vias"][0]
        with patch("layout_polish.service_selective.place_gnd_vias", side_effect=RuntimeError("injected failure")):
            res = services.run_selective_fix(
                board, validate=False, allow_unvalidated_write=True, finding_ids=[m2.finding_id, m1.finding_id, via.finding_id], request_id="t08"
            )
        b = res["boards"][0]
        self.assertFalse(b["ok"])
        st = self.statuses(b)
        self.assertEqual(st[m2.finding_id], "ROLLED_BACK")
        self.assertEqual(st[m1.finding_id], "ROLLED_BACK")
        self.assertEqual(st[via.finding_id], "FAILED")
        self.assertEqual(res["transaction"]["state"], "ROLLED_BACK")
        self.assertFalse(b["authorization_violation"])

    def test_09_user_cancels_midway(self) -> None:
        """Task item 9: cancel after 1 batch -> rest are SKIPPED, first batch stands."""
        board = self.copy_board("usb_hub_board")
        by_id = self.findings_map(board)
        m2 = [f for f in by_id.values() if f.module == "M2" and f.fixable][0]
        m1 = [f for f in by_id.values() if f.module == "M1" and f.fixable][0]
        via = [f for f in by_id.values() if f.fix_command == "gnd-vias"][0]
        res = services.run_selective_fix(
            board, validate=False, allow_unvalidated_write=True, finding_ids=[m2.finding_id, m1.finding_id, via.finding_id],
            cancel_after=1, request_id="t09",
        )
        b = res["boards"][0]
        self.assertTrue(b.get("cancelled"))
        st = self.statuses(b)
        self.assertEqual(st[m2.finding_id], "APPLIED_UNVERIFIED_FORMAT")  # chamfer runs first
        self.assertEqual(st[via.finding_id], "SKIPPED")
        self.assertEqual(st[m1.finding_id], "SKIPPED")
        self.assertIn("取消", b["results"][0]["detail"] + "".join(r["detail"] for r in b["results"]))

    def test_10_duplicate_submission_is_idempotent(self) -> None:
        """Task item 10: same request_id twice -> second call replays, no second write."""
        board = self.copy_board("usb_hub_board")
        by_id = self.findings_map(board)
        m1 = [f for f in by_id.values() if f.module == "M1" and f.fixable][0]
        first = services.run_selective_fix(board, validate=False, allow_unvalidated_write=True, finding_ids=[m1.finding_id], request_id="t10-dup")
        hash_after_first = _hash_tree(board)
        second = services.run_selective_fix(board, validate=False, allow_unvalidated_write=True, finding_ids=[m1.finding_id], request_id="t10-dup")
        self.assertTrue(second["boards"][0]["replayed"])
        self.assertEqual(_hash_tree(board), hash_after_first)
        self.assertEqual(
            self.statuses(first["boards"][0]), self.statuses(second["boards"][0])
        )

    def test_11_user_skips_item(self) -> None:
        """Task item 11: skipped item is untouched and reported SKIPPED."""
        board = self.copy_board("usb_hub_board")
        by_id = self.findings_map(board)
        m1 = [f for f in by_id.values() if f.module == "M1" and f.fixable]
        keep, skip = m1[0], m1[1]
        pose_before = self.pose_of(board, skip.before_state["designator"])
        res = services.run_selective_fix(
            board, validate=False, allow_unvalidated_write=True, finding_ids=[keep.finding_id], skip_ids=[skip.finding_id], request_id="t11"
        )
        b = res["boards"][0]
        st = self.statuses(b)
        self.assertEqual(st[keep.finding_id], "APPLIED_UNVERIFIED_FORMAT")
        self.assertEqual(st[skip.finding_id], "SKIPPED")
        self.assertEqual(self.pose_of(board, skip.before_state["designator"]), pose_before)
        self.assertIn(skip.finding_id, self.findings_map(board))

    def test_12_select_all_fixable_excludes_unfixable(self) -> None:
        """Task item 12: --all-fixable fixes only fixable items; M4 stays untouched."""
        board = self.copy_board("usb_hub_board")
        by_id = self.findings_map(board)
        fixable = {f.finding_id for f in by_id.values() if f.fixable}
        unfixable = {f.finding_id for f in by_id.values() if not f.fixable}
        self.assertTrue(any("|M4:" in f for f in unfixable))
        res = services.run_selective_fix(board, validate=False, allow_unvalidated_write=True, select_all_fixable=True, request_id="t12")
        b = res["boards"][0]
        st = self.statuses(b)
        self.assertEqual(set(b["selected"]), fixable)
        for fid in unfixable:
            self.assertNotIn(fid, st, f"unfixable {fid} entered the execution queue")
        after = self.findings_map(board)
        shared = {s["finding_id"] for s in b.get("shared_resolutions") or []}
        for fid in unfixable:
            self.assertTrue(
                fid in after or fid in shared,
                f"unfixable {fid} disappeared without a shared-action explanation",
            )
        self.assertFalse(b["authorization_violation"])

    def test_unfixable_selected_is_blocked(self) -> None:
        board = self.copy_board("usb_hub_board")
        by_id = self.findings_map(board)
        m4 = [f for f in by_id.values() if f.module == "M4"][0]
        before = _hash_tree(board)
        res = services.run_selective_fix(board, validate=False, allow_unvalidated_write=True, finding_ids=[m4.finding_id], request_id="t13")
        b = res["boards"][0]
        self.assertEqual(self.statuses(b)[m4.finding_id], "BLOCKED")
        self.assertEqual(_hash_tree(board), before)


class TestSelectiveEntryPoints(SelectiveFixTestBase):
    def test_cli_findings_and_selective_fix_dry_run(self) -> None:
        board = self.copy_board("usb_hub_board")
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["findings", str(board)])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertGreater(payload["boards"][0]["total"], 0)
        m2 = [f for f in payload["boards"][0]["findings"] if f["module"] == "M2" and f["fixable"]][0]
        before = _hash_tree(board)
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["selective-fix", str(board), "--finding-ids", m2["finding_id"], "--dry-run"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        st = {r["finding_id"]: r["status"] for r in payload["boards"][0]["results"]}
        self.assertEqual(st[m2["finding_id"]], "APPLIED_UNVERIFIED")
        self.assertEqual(_hash_tree(board), before, "dry-run must not touch disk")

    def test_bridge_execute_findings_and_selective_fix(self) -> None:
        board = self.copy_board("usb_hub_board")
        env_file = self.td / ".env"
        env_file.write_text("", encoding="utf-8")
        backend = BridgeBackend(samples_dirs=[], env_path=env_file, report_dir=self.td / "reports")
        out = backend.execute("findings", str(board), {}, dry_run=True)
        self.assertGreater(out["boards"][0]["total"], 0)
        m2 = [f for f in out["boards"][0]["findings"] if f["module"] == "M2" and f["fixable"]][0]
        out = backend.execute("selective-fix", str(board), {"finding_ids": [m2["finding_id"]]}, dry_run=True)
        st = {r["finding_id"]: r["status"] for r in out["boards"][0]["results"]}
        self.assertEqual(st[m2["finding_id"]], "APPLIED_UNVERIFIED")

    def test_mcp_list_findings_and_selective_fix(self) -> None:
        board = self.copy_board("usb_hub_board")
        server = McpServer()
        out = server.dispatch_tool("list_findings", {"project": str(board)})
        self.assertGreater(out["boards"][0]["total"], 0)
        m2 = [f for f in out["boards"][0]["findings"] if f["module"] == "M2" and f["fixable"]][0]
        out = server.dispatch_tool(
            "run_selective_fix", {"project": str(board), "finding_ids": [m2["finding_id"]], "dry_run": True}
        )
        st = {r["finding_id"]: r["status"] for r in out["boards"][0]["results"]}
        self.assertEqual(st[m2["finding_id"]], "APPLIED_UNVERIFIED")


if __name__ == "__main__":
    unittest.main()
