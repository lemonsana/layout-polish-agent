"""Tests for `.epcb2` safe writeback snapshots (`Epcb2Writer`) and M2 safe 45° auto-chamfer.

All write tests run exclusively inside `tempfile.TemporaryDirectory()` so `samples/` is never modified.
Run with standard library only:
    PYTHONPATH=src python -m unittest discover -s tests -v
"""

from __future__ import annotations

import io
import json
import math
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.bridge.lceda_cli import CliResult, LcedaCli
from layout_polish.checkers.right_angle import check_right_angles
from layout_polish.cli import main as cli_main
from layout_polish.optimizers.chamfer import (
    chamfer_pcb,
    segment_to_pad_distance,
    segment_to_segment_distance,
)
from layout_polish.parser.epcb2_writer import (
    Epcb2ValidationError,
    Epcb2Writer,
    restore_snapshot,
)
from layout_polish.parser.eprj3_loader import (
    CopperKeepout,
    CopperPour,
    PadWorld,
    PcbModel,
    TrackArc,
    TrackSegment,
    load_pcb_file,
)


def _get_live_cli() -> LcedaCli | None:
    import os
    if os.environ.get("LAYOUT_POLISH_OFFLINE_ONLY", "").strip().lower() in ("1", "true", "yes"):
        return None
    try:
        cli = LcedaCli()
        doc = cli.doctor()
        return cli if doc.ok else None
    except Exception:
        return None


LIVE_CLI = _get_live_cli()


def _line_payload(
    net: str,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    *,
    layer_id: int = 1,
    width: float = 10.0,
    locked: bool = False,
) -> dict[str, Any]:
    return {
        "partitionId": "",
        "groupId": 0,
        "netName": net,
        "layerId": layer_id,
        "startX": x1,
        "startY": y1,
        "endX": x2,
        "endY": y2,
        "width": width,
        "locked": locked,
        "zIndex": -1,
    }


def _via_payload(net: str, x: float, y: float, diameter: float = 24.0, hole: float = 12.0) -> dict[str, Any]:
    return {
        "partitionId": "",
        "groupId": 0,
        "netName": net,
        "layerId": 12,
        "centerX": x,
        "centerY": y,
        "viaDiameter": diameter,
        "holeDiameter": hole,
        "locked": False,
    }


class _FailingCliStub:
    """Offline CLI stub simulating a `lceda-pro format validate` failure."""

    def validate_format(self, file_path: str | Path, lenient: bool = True, max_problems: int = 20) -> CliResult:
        if str(file_path).endswith(".bak"):
            return CliResult(ok=True, value={"ok": True, "summary": {"error": 0, "warning": 0}, "problems": []})
        return CliResult(
            ok=True,
            value={
                "ok": False,
                "summary": {"error": 1, "warning": 0},
                "problems": [
                    {
                        "severity": "error",
                        "code": "REF_DANGLING",
                        "docType": "PCB",
                        "type": "TEARDROP",
                        "id": "stub_td",
                        "field": "refs/0",
                        "value": "missing_id",
                        "message": "Simulated dangling reference",
                    }
                ],
            },
        )


class TestEpcb2Writer(unittest.TestCase):
    def test_update_add_delete_cascade_snapshot_lf_and_restore(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dst = Path(td) / "stm32f405_board"
            shutil.copytree(ROOT / "samples" / "stm32f405_board", dst)
            pcb_path = dst / "pcb" / "PCB1.epcb2"
            original_bytes = pcb_path.read_bytes()

            writer = Epcb2Writer(pcb_path)
            orig_max_ticket = writer.max_ticket

            # Pick an existing LINE referenced by at least one TEARDROP, plus another LINE to update
            teardrops = writer.list_records("TEARDROP")
            lines = writer.list_records("LINE")
            line_id_set = {lid for _, lid, _ in lines}
            ref_line_id = None
            for _, _td_id, td_data in teardrops:
                for r in td_data.get("refs") or []:
                    if r in line_id_set:
                        ref_line_id = r
                        break
                if ref_line_id:
                    break
            self.assertIsNotNone(ref_line_id)
            assert ref_line_id is not None

            update_line_id = next(lid for _, lid, _ in lines if lid != ref_line_id)
            ref_tds_before = writer.find_referencing_teardrops(ref_line_id)
            self.assertGreater(len(ref_tds_before), 0)

            # Update, add, and cascade-delete
            t_upd = writer.update_record("LINE", update_line_id, {"width": 12.5})
            new_id, t_add = writer.add_record("LINE", _line_payload("GND", 3200.0, 3200.0, 3250.0, 3200.0))
            deleted = writer.delete_record("LINE", ref_line_id, cascade_teardrops=True)

            self.assertGreater(t_upd, orig_max_ticket)
            self.assertGreater(t_add, t_upd)
            self.assertEqual(len(new_id), 16)
            self.assertIn(("LINE", ref_line_id), deleted)
            for td_id in ref_tds_before:
                self.assertIn(("TEARDROP", td_id), deleted)

            res = writer.commit(validate=False)
            self.assertTrue(res.changed)
            self.assertIsNotNone(res.snapshot_path)
            assert res.snapshot_path is not None
            self.assertEqual(Path(res.snapshot_path).read_bytes(), original_bytes)
            self.assertNotIn(b"\r\n", pcb_path.read_bytes())
            self.assertGreater(res.final_ticket, t_add)

            # Second commit without further changes is a no-op
            res2 = writer.commit(validate=False)
            self.assertFalse(res2.changed)

            # Reload via loader and verify mutations persisted cleanly
            reloaded = load_pcb_file(pcb_path)
            tracks_by_id = {t.line_id: t for t in reloaded.tracks}
            self.assertEqual(tracks_by_id[update_line_id].width, 12.5)
            self.assertIn(new_id, tracks_by_id)
            self.assertNotIn(ref_line_id, tracks_by_id)

            # Verify explicit rollback restores exact bytes
            restore_snapshot(res.snapshot_path, pcb_path)
            self.assertEqual(pcb_path.read_bytes(), original_bytes)

    def test_validation_failure_triggers_automatic_rollback_offline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dst = Path(td) / "stm32f405_board"
            shutil.copytree(ROOT / "samples" / "stm32f405_board", dst)
            pcb_path = dst / "pcb" / "PCB1.epcb2"
            original_bytes = pcb_path.read_bytes()

            writer = Epcb2Writer(pcb_path)
            writer.add_record("LINE", _line_payload("GND", 3200.0, 3200.0, 3250.0, 3200.0))

            with self.assertRaises(Epcb2ValidationError) as ctx:
                writer.commit(validate=True, cli=_FailingCliStub())  # type: ignore[arg-type]

            self.assertTrue(ctx.exception.rolled_back)
            self.assertIsNotNone(ctx.exception.snapshot_path)
            self.assertEqual(len(ctx.exception.problems), 1)
            self.assertEqual(pcb_path.read_bytes(), original_bytes)

    def test_error_boundaries(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(FileNotFoundError):
                Epcb2Writer(Path(td) / "missing.epcb2")

            bad_file = Path(td) / "no_pcb.epcb2"
            bad_file.write_text('{"type":"DOCHEAD","ticket":1}||{"docType":"FOOTPRINT","uuid":"abc"}|\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                Epcb2Writer(bad_file)

    @unittest.skipIf(LIVE_CLI is None, "lceda-pro CLI not connected in this environment")
    def test_live_lceda_format_validate_and_rollback(self) -> None:
        assert LIVE_CLI is not None
        with tempfile.TemporaryDirectory() as td:
            # Clean board valid commit
            dst1 = Path(td) / "stm32f405_board"
            shutil.copytree(ROOT / "samples" / "stm32f405_board", dst1)
            pcb1 = dst1 / "pcb" / "PCB1.epcb2"
            w1 = Epcb2Writer(pcb1)
            w1.add_record("LINE", _line_payload("GND", 3300.0, 3300.0, 3360.0, 3300.0))
            res1 = w1.commit(validate=True, cli=LIVE_CLI)
            self.assertTrue(res1.format_ok)
            self.assertEqual(res1.preexisting_error_count, 0)

            # Broken TEARDROP ref must fail real lceda-pro validate and auto-rollback
            before_bad = pcb1.read_bytes()
            w_bad = Epcb2Writer(pcb1)
            w_bad.add_record(
                "TEARDROP",
                {
                    "partitionId": "",
                    "groupId": 0,
                    "netName": "GND",
                    "layerId": 1,
                    "path": [0, 0, "L", 10, 0, 10, 10, 0, 0],
                    "refs": ["deadbeefdeadbeef"],
                    "locked": False,
                },
            )
            with self.assertRaises(Epcb2ValidationError) as ctx:
                w_bad.commit(validate=True, cli=LIVE_CLI)
            self.assertTrue(ctx.exception.rolled_back)
            self.assertEqual(pcb1.read_bytes(), before_bad)

            # Legacy board with 1 pre-existing dangling teardrop passes without new errors
            dst2 = Path(td) / "current_0_20ma_board"
            shutil.copytree(ROOT / "samples" / "current_0_20ma_board", dst2)
            pcb2 = dst2 / "pcb" / "PCB1.epcb2"
            w2 = Epcb2Writer(pcb2)
            w2.add_record("LINE", _line_payload("GND", 3300.0, 3300.0, 3360.0, 3300.0))
            res2 = w2.commit(validate=True, allow_preexisting_errors=True, cli=LIVE_CLI)
            self.assertTrue(res2.format_ok)
            self.assertEqual(res2.preexisting_error_count, 1)


class TestM2SafeChamfer(unittest.TestCase):
    def test_geometry_distance_primitives(self) -> None:
        # Intersecting segments -> 0
        self.assertAlmostEqual(segment_to_segment_distance(0, 0, 10, 10, 0, 10, 10, 0), 0.0, places=6)
        # Parallel segments 5 mil apart
        self.assertAlmostEqual(segment_to_segment_distance(0, 0, 20, 0, 0, 5, 20, 5), 5.0, places=6)
        # Rotated 90° rectangular pad (width=20, height=40 -> becomes 40 wide, 20 tall in world space)
        pad = PadWorld(
            component_id="c1",
            designator="R1",
            pad_id="p1",
            pad_num="1",
            net_name="N1",
            layer_id=1,
            x=100.0,
            y=100.0,
            width=20.0,
            height=40.0,
            angle=90.0,
        )
        # World X half-extent is 20 (x in [80, 120]), world Y half-extent is 10 (y in [90, 110])
        self.assertAlmostEqual(segment_to_pad_distance(126.0, 95.0, 126.0, 105.0, pad), 6.0, places=5)
        self.assertAlmostEqual(segment_to_pad_distance(90.0, 118.0, 110.0, 118.0, pad), 8.0, places=5)
        self.assertAlmostEqual(segment_to_pad_distance(95.0, 100.0, 130.0, 100.0, pad), 0.0, places=5)

    def test_injected_safe_chained_acute_and_unsafe_corners_matrix(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dst = Path(td) / "stm32f405_board"
            shutil.copytree(ROOT / "samples" / "stm32f405_board", dst)
            pcb_path = dst / "pcb" / "PCB1.epcb2"

            # Inject synthetic test cases into clear open canvas region (3500..4500 mil)
            setup = Epcb2Writer(pcb_path)
            # Expand temp-copy board outline so injected test area (3500..4500) lies inside the board
            for _, pid, pdata in setup.list_records("POLY"):
                if pdata.get("polyType") == "BOARD_OUTLINE" or pdata.get("layerId") == 11:
                    setup.update_record("POLY", pid, {"path": ["R", 0, 4200, 4800, 4200, 0, 118.1102]})
                    break
            for net in (
                "NET_SAFE90",
                "NET_UTURN",
                "NET_ACUTE60",
                "NET_CROWDED_TRK",
                "NET_BLOCKER",
                "NET_CROWDED_VIA",
                "NET_VIA_BLK",
                "NET_LOCKED",
                "NET_SHORT",
            ):
                setup.upsert_record("NET", json.dumps(["NET", net], separators=(",", ":")), {"netName": net})

            # 1. Safe isolated 90° bend
            setup.add_record("LINE", _line_payload("NET_SAFE90", 3500, 3500, 3560, 3500, width=10))
            setup.add_record("LINE", _line_payload("NET_SAFE90", 3560, 3500, 3560, 3560, width=10))

            # 2. Chained U-turn (two 90° corners sharing middle 40 mil leg)
            setup.add_record("LINE", _line_payload("NET_UTURN", 3700, 3500, 3760, 3500, width=10))
            setup.add_record("LINE", _line_payload("NET_UTURN", 3760, 3500, 3760, 3540, width=10))
            setup.add_record("LINE", _line_payload("NET_UTURN", 3760, 3540, 3700, 3540, width=10))

            # 3. Safe degree-2 60° acute bend
            setup.add_record("LINE", _line_payload("NET_ACUTE60", 3900, 3500, 3960, 3500, width=10))
            setup.add_record(
                "LINE",
                _line_payload(
                    "NET_ACUTE60",
                    3960,
                    3500,
                    3960 - 60 * math.cos(math.radians(60)),
                    3500 + 60 * math.sin(math.radians(60)),
                    width=10,
                ),
            )

            # 4. Dangerous corner blocked by other-net track passing right inside the corner
            setup.add_record("LINE", _line_payload("NET_CROWDED_TRK", 3500, 3800, 3560, 3800, width=10))
            setup.add_record("LINE", _line_payload("NET_CROWDED_TRK", 3560, 3800, 3560, 3860, width=10))
            setup.add_record("LINE", _line_payload("NET_BLOCKER", 3545, 3800, 3560, 3815, width=10))

            # 5. Dangerous corner blocked by other-net via inside corner
            setup.add_record("LINE", _line_payload("NET_CROWDED_VIA", 3700, 3800, 3760, 3800, width=10))
            setup.add_record("LINE", _line_payload("NET_CROWDED_VIA", 3760, 3800, 3760, 3860, width=10))
            setup.add_record("VIA", _via_payload("NET_VIA_BLK", 3746, 3814, diameter=24.0))

            # 6. Locked 90° bend
            setup.add_record("LINE", _line_payload("NET_LOCKED", 3900, 3800, 3960, 3800, width=10, locked=True))
            setup.add_record("LINE", _line_payload("NET_LOCKED", 3960, 3800, 3960, 3860, width=10, locked=False))

            # 7. Short stub leg (5 mil < min_chamfer 4 + min_remaining 3)
            setup.add_record("LINE", _line_payload("NET_SHORT", 4100, 3800, 4105, 3800, width=10))
            setup.add_record("LINE", _line_payload("NET_SHORT", 4105, 3800, 4105, 3860, width=10))

            # 8. Adaptive setback shrink: preferred 20 mil would hit via at (4340, 3820),
            #    while shrinking to ~8 mil leaves >= 6 mil clearance!
            setup.upsert_record("NET", '["NET","NET_SHRINK"]', {"netName": "NET_SHRINK"})
            setup.upsert_record("NET", '["NET","NET_SHRINK_VIA"]', {"netName": "NET_SHRINK_VIA"})
            setup.add_record("LINE", _line_payload("NET_SHRINK", 4300, 3800, 4360, 3800, width=10))
            setup.add_record("LINE", _line_payload("NET_SHRINK", 4360, 3800, 4360, 3860, width=10))
            setup.add_record("VIA", _via_payload("NET_SHRINK_VIA", 4334, 3826, diameter=24.0))

            setup.commit(validate=False)
            pre_bytes = pcb_path.read_bytes()

            # Dry-run must NOT modify file on disk
            dry = chamfer_pcb(pcb_path, chamfer_mil=20.0, min_clearance_mil=6.0, dry_run=True)
            self.assertEqual(pcb_path.read_bytes(), pre_bytes)
            self.assertIsNone(dry.writeback)
            self.assertEqual(len(dry.applied), 5)
            self.assertEqual(dry.after_total_corners, dry.before_total_corners - 5)

            # Real writeback (with live lceda-pro validate when available)
            rep = chamfer_pcb(
                pcb_path,
                chamfer_mil=20.0,
                min_clearance_mil=6.0,
                dry_run=False,
                validate=(LIVE_CLI is not None),
                cli=LIVE_CLI,
            )
            self.assertEqual(len(rep.applied), 5)
            applied_by_net = {a.net_name: a for a in rep.applied}
            applied_nets = [a.net_name for a in rep.applied]
            self.assertEqual(applied_nets.count("NET_SAFE90"), 1)
            self.assertEqual(applied_nets.count("NET_UTURN"), 2)
            self.assertEqual(applied_nets.count("NET_ACUTE60"), 1)
            self.assertEqual(applied_nets.count("NET_SHRINK"), 1)
            # Adaptive shrink picked a setback strictly smaller than preferred 20 mil while keeping >= 6 mil clearance
            self.assertLess(applied_by_net["NET_SHRINK"].chamfer_setback_mil, 20.0)
            self.assertIsNotNone(applied_by_net["NET_SHRINK"].min_clearance_mil)
            assert applied_by_net["NET_SHRINK"].min_clearance_mil is not None
            self.assertGreaterEqual(applied_by_net["NET_SHRINK"].min_clearance_mil, 6.0)
            self.assertIsNotNone(rep.writeback)
            assert rep.writeback is not None
            self.assertTrue(rep.writeback.changed)
            if LIVE_CLI is not None:
                self.assertTrue(rep.writeback.format_ok)
            self.assertNotIn(b"\r\n", pcb_path.read_bytes())

            # Verify exact skip reasons for all 4 unsafe synthetic corners
            skipped_by_net = {s.net_name: s.reason_code for s in rep.skipped}
            self.assertEqual(skipped_by_net.get("NET_CROWDED_TRK"), "CLEARANCE_CONFLICT")
            self.assertEqual(skipped_by_net.get("NET_CROWDED_VIA"), "CLEARANCE_CONFLICT")
            self.assertEqual(skipped_by_net.get("NET_LOCKED"), "LOCKED_TRACK")
            self.assertEqual(skipped_by_net.get("NET_SHORT"), "SEGMENT_TOO_SHORT")

            # Ground-truth reload check: 0 remaining corners on all chamfered nets
            reloaded = load_pcb_file(pcb_path)
            rem_issues = check_right_angles(reloaded)
            rem_nets = {a.net_name for a in rem_issues}
            self.assertNotIn("NET_SAFE90", rem_nets)
            self.assertNotIn("NET_UTURN", rem_nets)
            self.assertNotIn("NET_ACUTE60", rem_nets)
            self.assertNotIn("NET_SHRINK", rem_nets)
            self.assertEqual(rep.after_total_corners, len(rem_issues))
            self.assertEqual(rep.after_total_corners, rep.before_total_corners - 5)

    def test_other_net_pad_conflict_skips_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dst = Path(td) / "stm32f405_board"
            shutil.copytree(ROOT / "samples" / "stm32f405_board", dst)
            pcb_path = dst / "pcb" / "PCB1.epcb2"
            pcb = load_pcb_file(pcb_path)
            # Pick a real Top-layer SMD pad and build an adjacent other-net 90° corner grazing it
            target_pad = next(
                p for c in pcb.components.values() for p in c.pads if p.layer_id == 1 and not p.is_through_hole and p.net_name
            )
            vx = target_pad.x + target_pad.width * 0.5 + 8.0
            vy = target_pad.y - target_pad.height * 0.5 - 8.0
            setup = Epcb2Writer(pcb_path)
            setup.upsert_record("NET", '["NET","NET_NEAR_PAD"]', {"netName": "NET_NEAR_PAD"})
            setup.add_record("LINE", _line_payload("NET_NEAR_PAD", vx - 40.0, vy, vx, vy, width=10.0))
            setup.add_record("LINE", _line_payload("NET_NEAR_PAD", vx, vy, vx, vy + 40.0, width=10.0))
            setup.commit(validate=False)

            rep = chamfer_pcb(pcb_path, chamfer_mil=15.0, min_clearance_mil=6.0, dry_run=True)
            near_skips = [s for s in rep.skipped if s.net_name == "NET_NEAR_PAD"]
            self.assertEqual(len(near_skips), 1)
            self.assertEqual(near_skips[0].reason_code, "CLEARANCE_CONFLICT")
            self.assertIn("PAD(", near_skips[0].detail)

    def test_real_stm32f405_board_filters_pad_via_hubs_and_skips_branches(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dst = Path(td) / "stm32f405_board"
            shutil.copytree(ROOT / "samples" / "stm32f405_board", dst)
            pcb_path = dst / "pcb" / "PCB1.epcb2"
            orig_bytes = pcb_path.read_bytes()
            pcb = load_pcb_file(pcb_path)

            # Default checker excludes pad/via hub false positives; raw mode still sees them
            filtered = check_right_angles(pcb)
            raw_all = check_right_angles(pcb, ignore_pad_via_hubs=False)
            self.assertEqual(len(filtered), 5)  # Batch B P1-5 vertex dedupe
            self.assertTrue(all(a.is_branch for a in filtered))
            self.assertEqual(sum(1 for a in filtered if a.severity == "RIGHT_ANGLE"), 0)
            self.assertGreater(len(raw_all), len(filtered))

            rep = chamfer_pcb(pcb_path, validate=False)
            self.assertEqual(len(rep.applied), 0)
            self.assertIsNone(rep.writeback)
            self.assertEqual(pcb_path.read_bytes(), orig_bytes)
            self.assertEqual(len(rep.skipped), 5)  # Batch B P1-5 vertex dedupe
            self.assertEqual({s.reason_code for s in rep.skipped}, {"MULTI_BRANCH_JUNCTION"})

    def test_real_usb_hub_board_chamfer_via_cli(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dst = Path(td) / "usb_hub_board"
            shutil.copytree(ROOT / "samples" / "usb_hub_board", dst)
            out_json = Path(td) / "chamfer_report.json"

            argv = ["chamfer", str(dst), "--out", str(out_json)]
            if LIVE_CLI is None:
                argv.append("--no-validate")
            pcb_bytes_before = (dst / "pcb" / "PCB1.epcb2").read_bytes()

            # P0-1: real write-back without a preview execution token is
            # refused (exit 1, zero writes).
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli_main(argv)
            self.assertEqual(code, 1)
            refused = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(refused["error_code"], "AUTHORIZATION_TOKEN_MISSING")
            self.assertEqual((dst / "pcb" / "PCB1.epcb2").read_bytes(), pcb_bytes_before)

            # Preview issues the token; executing with it proceeds.
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli_main([*argv, "--dry-run"])
            self.assertEqual(code, 0)
            preview = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual((dst / "pcb" / "PCB1.epcb2").read_bytes(), pcb_bytes_before)

            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli_main([*argv, "--execution-token", preview["execution_token"]])
            self.assertEqual(code, 0)

            payload = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(payload["project"], "usb_hub_board")
            self.assertEqual(payload["board_count"], 1)
            board = payload["boards"][0]
            self.assertEqual(board["before"]["right_angle_count"], 1)
            self.assertEqual(board["after"]["right_angle_count"], 0)
            self.assertEqual(board["before"]["total"], 4)  # Batch B P1-5 dedupe
            self.assertEqual(board["after"]["total"], 3)  # Batch B P1-5 dedupe
            self.assertEqual(board["summary"]["applied_count"], 1)
            self.assertEqual(board["applied"][0]["net"], "VIN")
            self.assertGreaterEqual(board["applied"][0]["min_clearance_mil"], 6.0)
            self.assertTrue(board["rebuild_pour_required"])
            self.assertGreaterEqual(len(board["affected_pours"]), 1)
            self.assertTrue(any(p["net"] == "GND" and p["layerId"] == 2 for p in board["affected_pours"]))
            self.assertTrue(any("重建铺铜" in n for n in board["notices"]))
            self.assertIsNotNone(board["writeback"]["snapshot_path"])
            self.assertTrue(Path(board["writeback"]["snapshot_path"]).is_file())
            if LIVE_CLI is not None:
                self.assertTrue(board["writeback"]["format_ok"])
                open_res = LIVE_CLI.open_project(dst / "usb_hub_board.eprj3", headless=True)
                session_id = (open_res.value or {}).get("sessionId") if isinstance(open_res.value, dict) else None
                try:
                    self.assertTrue(open_res.ok, f"lceda-pro open failed: {open_res}")
                    self.assertIsNotNone(session_id)
                finally:
                    if session_id:
                        LIVE_CLI.close_session(session_id, destroy=True)

    def test_poured_copper_board_edge_cutout_keepout_and_arc_avoidance(self) -> None:
        """Verify M2 spatial-indexed POURED, board-edge/cutout, REGION keepout, copper ARC & affected pours."""
        # Construct clean synthetic PCB with board [0..1600, 0..1000] and an internal cutout [650..760, 200..450]
        pcb = PcbModel(
            pcb_path=Path("m2_p1_matrix.epcb2"),
            title="M2P1Matrix",
            nets=["N_POUR_BLK", "N_POUR_OK", "N_EDGE", "N_CUT", "N_KEEPOUT", "N_ARC_BLK", "N_ARC_NET", "N_ARC_CORNER", "GND"],
            board_outline=[["R", 0.0, 1000.0, 1600.0, 1000.0, 0.0, 0.0]],
            board_cutouts=[["R", 650.0, 450.0, 110.0, 250.0, 0.0, 0.0]],
            keepout_regions=[
                CopperKeepout(
                    region_id="kr_1",
                    layer_id=12,
                    prohibit_types=["COPPER"],
                    path=[["R", 900.0, 400.0, 120.0, 120.0, 0.0, 0.0]],  # x in [900..1020], y in [280..400]
                    name="KO_ANT",
                )
            ],
            pours=[
                # Layer 1 GND pour with real POURED solid copper:
                # Region 1 tightly wraps N_POUR_BLK corner at (200, 200) -> hole leaves only ~2 mil clearance!
                # Region 2 gives N_POUR_OK corner at (400, 200) room for a smaller adaptive chamfer (8 mil)!
                CopperPour(
                    pour_id="pour_gnd_l1",
                    net_name="GND",
                    layer_id=1,
                    name="POUR_GND_TOP",
                    path=[["R", 50.0, 500.0, 500.0, 450.0, 0.0, 0.0]],
                    filled_regions=[
                        # Solid copper block sitting directly inside corner (200, 200) at x in [120..192], y in [208..280]
                        ([(120.0, 208.0), (192.0, 208.0), (192.0, 280.0), (120.0, 280.0)], []),
                        # Solid copper island inside corner (400, 200) at x in [320..384], y in [216..280]
                        # (20 mil chamfer gets ~3.5 mil < 6 mil, while shrinking to <=14 mil stays >= 6 mil away!)
                        ([(320.0, 216.0), (384.0, 216.0), (384.0, 280.0), (320.0, 280.0)], []),
                    ],
                )
            ],
            tracks=[
                # 1. Blocked by other-net POURED solid copper
                TrackSegment("t_pb1", "N_POUR_BLK", 1, 140.0, 200.0, 200.0, 200.0, 10.0),
                TrackSegment("t_pb2", "N_POUR_BLK", 1, 200.0, 200.0, 200.0, 260.0, 10.0),
                # 2. Adaptive shrink around other-net POURED + triggers affected_pours notice
                TrackSegment("t_po1", "N_POUR_OK", 1, 340.0, 200.0, 400.0, 200.0, 10.0),
                TrackSegment("t_po2", "N_POUR_OK", 1, 400.0, 200.0, 400.0, 260.0, 10.0),
                # 3. Board edge inset conflict (corner at x=12, y=800; edge x=0, half_w=5 + board_margin=10 = 15 > 12!)
                TrackSegment("t_ed1", "N_EDGE", 1, 12.0, 740.0, 12.0, 800.0, 10.0),
                TrackSegment("t_ed2", "N_EDGE", 1, 12.0, 800.0, 72.0, 800.0, 10.0),
                # 4. Internal board cutout conflict: corner wraps around cutout [650..760, 200..450] at (642, 192)
                #    so even 4 mil chamfer gets ~8.5 mil < 15 mil (half_w=5 + board_margin=10) from cutout corner!
                TrackSegment("t_cu1", "N_CUT", 1, 642.0, 192.0, 710.0, 192.0, 10.0),
                TrackSegment("t_cu2", "N_CUT", 1, 642.0, 192.0, 642.0, 260.0, 10.0),
                # 5. REGION copper keepout conflict: keepout [900..1020, 280..400], corner at (896, 276)
                TrackSegment("t_ko1", "N_KEEPOUT", 1, 896.0, 276.0, 960.0, 276.0, 10.0),
                TrackSegment("t_ko2", "N_KEEPOUT", 1, 896.0, 276.0, 896.0, 340.0, 10.0),
                # 6. Other-net copper ARC passing right through corner (1200, 200)
                TrackSegment("t_ab1", "N_ARC_BLK", 1, 1140.0, 200.0, 1200.0, 200.0, 10.0),
                TrackSegment("t_ab2", "N_ARC_BLK", 1, 1200.0, 200.0, 1200.0, 260.0, 10.0),
                # 7. Straight LINE meeting a same-net copper ARC at sharp ~82.5° corner -> ARC_SEGMENT guard!
                TrackSegment("t_ac1", "N_ARC_CORNER", 1, 1340.0, 500.0, 1400.0, 500.0, 10.0),
            ],
            arcs=[
                # Other-net copper ARC passing right inside corner (1200, 200)
                TrackArc("arc_blk_1", "N_ARC_NET", 1, 1185.0, 200.0, 1200.0, 215.0, -90.0, 10.0),
                # Same-net copper ARC meeting t_ac1 at (1400, 500) curving upward-left (acute corner < 82°)
                TrackArc("arc_corner_1", "N_ARC_CORNER", 1, 1400.0, 500.0, 1400.0, 620.0, -180.0, 10.0),
            ],
        )
        # Discretize arcs into tracks too (matching load_pcb_file behavior)
        for arc in pcb.arcs:
            pcb.tracks.extend(arc.to_segments())

        rep = chamfer_pcb(pcb, chamfer_mil=20.0, min_clearance_mil=6.0, board_margin_mil=10.0, dry_run=True)
        applied_by_net = {a.net_name: a for a in rep.applied}
        skipped_by_net = {s.net_name: s for s in rep.skipped}

        # N_POUR_OK succeeded via adaptive shrink and recorded POUR_GND_TOP in affected_pours
        self.assertIn("N_POUR_OK", applied_by_net)
        self.assertLess(applied_by_net["N_POUR_OK"].chamfer_setback_mil, 20.0)
        self.assertGreaterEqual(applied_by_net["N_POUR_OK"].min_clearance_mil or 0.0, 6.0)
        self.assertTrue(rep.rebuild_pour_required)
        self.assertEqual([p.pour_id for p in rep.affected_pours], ["pour_gnd_l1"])
        self.assertTrue(any("重建铺铜" in n for n in rep.notices))

        # All 5 unsafe obstacle categories rejected with exact structured reason codes
        self.assertEqual(skipped_by_net["N_POUR_BLK"].reason_code, "POUR_CLEARANCE_CONFLICT")
        self.assertIn("POURED(", skipped_by_net["N_POUR_BLK"].detail)
        self.assertEqual(skipped_by_net["N_EDGE"].reason_code, "BOARD_EDGE_CONFLICT")
        self.assertEqual(skipped_by_net["N_CUT"].reason_code, "BOARD_EDGE_CONFLICT")
        self.assertIn("挖槽", skipped_by_net["N_CUT"].detail)
        self.assertEqual(skipped_by_net["N_KEEPOUT"].reason_code, "KEEPOUT_CONFLICT")
        self.assertIn("REGION(", skipped_by_net["N_KEEPOUT"].detail)
        self.assertEqual(skipped_by_net["N_ARC_BLK"].reason_code, "CLEARANCE_CONFLICT")
        self.assertIn("ARC(", skipped_by_net["N_ARC_BLK"].detail)
        self.assertEqual(skipped_by_net["N_ARC_CORNER"].reason_code, "ARC_SEGMENT")


if __name__ == "__main__":
    unittest.main()
