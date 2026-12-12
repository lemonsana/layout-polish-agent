"""SHA-256 byte-for-byte rollback, native PCB_Drc gate, and CI exit code tests.

Live DRC test skips whole when lceda-pro is unavailable (pending-live);
all other tests use mock CLIs and need no EDA installation.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from layout_polish import services
from layout_polish.bridge.drc_gate import (
    DrcSnapshot,
    capture_drc_snapshot,
    compare_drc_snapshots,
)
from layout_polish.bridge.lceda_cli import CliResult, LcedaCli
from layout_polish.cli import main as cli_main
from layout_polish.parser.epcb2_writer import Epcb2ValidationError, Epcb2Writer

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = ROOT / "samples"


def _discover_live_cli() -> LcedaCli | None:
    # Whole-test skip when no live bridge (pending-live on this VM);
    # never conditional assertions inside the test.
    from tests._test_helpers import has_live_lceda

    if not has_live_lceda():
        return None
    try:
        cli = LcedaCli(timeout=90)
        doc = cli.doctor()
        if doc.ok and isinstance(doc.value, dict) and doc.value.get("connected", True):
            return cli
    except Exception:
        return None
    return None


LIVE_CLI = _discover_live_cli()


def _hash_project_tree(project_dir: Path) -> dict[str, str]:
    """Compute SHA-256 hex digest for every file in ``project_dir`` (excluding backup snapshots)."""
    hashes: dict[str, str] = {}
    for file_path in sorted(project_dir.rglob("*")):
        if not file_path.is_file():
            continue
        rel = file_path.relative_to(project_dir)
        if ".layout_polish_backups" in rel.parts:
            continue
        hashes[rel.as_posix()] = hashlib.sha256(file_path.read_bytes()).hexdigest()
    return hashes


def _copy_sample_to_tmp(sample_name: str, tmp_dir: Path) -> Path:
    dst = tmp_dir / sample_name
    shutil.copytree(
        SAMPLES / sample_name,
        dst,
        ignore=shutil.ignore_patterns(".layout_polish_backups", "__pycache__"),
    )
    return dst


def _create_clean_synthetic_eprj3(tmp_dir: Path) -> Path:
    """Create a tiny clean `.eprj3` project yielding 0 M1..M5 ERROR/WARN items."""
    proj_dir = tmp_dir / "clean_ci_board"
    (proj_dir / "pcb").mkdir(parents=True, exist_ok=True)
    manifest = {
        "name": "clean_ci_board",
        "schematics": {},
        "pcbs": {"pcb_1": "PCB1"},
    }
    (proj_dir / "clean_ci_board.eprj3").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    lines = [
        '{"type":"DOCHEAD","ticket":10}||{"docType":"PCB","client":"0000000000000000","uuid":"pcb_1","updateTime":1700000000000,"version":"1700000000000","editVersion":"4.1.123","user":{}}|',
        '{"type":"NET","ticket":11,"id":"[\\"NET\\",\\"GND\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":null,"isPositiveNet":false,"equalLengthGroupName":null}|',
        '{"type":"POLY","ticket":12,"id":"e1"}||{"groupId":0,"netName":"","layerId":11,"width":10,"path":[0,0,"L",1000,0,1000,800,0,800,0,0],"locked":false,"zIndex":1,"polyType":"NORMAL"}|',
        '{"type":"POUR","ticket":13,"id":"e2"}||{"groupId":0,"netName":"GND","layerId":1,"name":"GND_TOP","path":[0,0,"L",1000,0,1000,800,0,800,0,0]}|',
        '{"type":"POUR","ticket":14,"id":"e3"}||{"groupId":0,"netName":"GND","layerId":2,"name":"GND_BOT","path":[0,0,"L",1000,0,1000,800,0,800,0,0]}|',
    ]
    (proj_dir / "pcb" / "PCB1.epcb2").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return proj_dir


class _FakeFailingValidateCli:
    def session_list(self) -> CliResult:
        return CliResult(ok=True, value=[])

    def validate_format(self, file_path: str | Path, lenient: bool = True, max_problems: int = 20) -> CliResult:
        p = str(file_path)
        if ".snapshot" in p or ".bak" in p or ".orig" in p:
            return CliResult(ok=True, value={"ok": True, "summary": {"error": 0, "warning": 0}, "problems": []})
        return CliResult(
            ok=True,
            value={
                "ok": False,
                "summary": {"error": 1, "warning": 0},
                "problems": [{"code": "SYNTHETIC_FAIL", "message": "injected format error"}],
            },
        )


class _FakeCrashingCli:
    def session_list(self) -> CliResult:
        return CliResult(ok=True, value=[])

    def validate_format(self, file_path: str | Path, lenient: bool = True, max_problems: int = 20) -> CliResult:
        p = str(file_path)
        if ".snapshot" in p or ".bak" in p or ".orig" in p:
            return CliResult(ok=True, value={"ok": True, "summary": {"error": 0, "warning": 0}, "problems": []})
        raise RuntimeError("simulated validation crash")


class _FakeDrcCli:
    """Mock LcedaCli capturing pre- and post-writeback DRC responses across two calls."""

    def __init__(self, responses: list[dict[str, object]]) -> None:
        self._responses = list(responses)
        self.closed_sessions: list[str] = []
        self._counter = 0

    def doctor(self) -> CliResult:
        return CliResult(ok=True, value={"connected": True, "bridgeVersion": "mock"})

    def open_project(self, eprj3_file: str | Path, headless: bool = True) -> CliResult:
        self._counter += 1
        return CliResult(ok=True, value={"sessionId": f"mock-sess-{self._counter}", "headless": headless})

    def invoke_code_file(
        self,
        session_id: str,
        code_file: str | Path,
        args_obj: dict[str, object] | None = None,
        ext_uuid: str = "eda",
        timeout_ms: int = 60000,
    ) -> CliResult:
        payload = self._responses.pop(0)
        return CliResult(ok=True, value=payload)

    def close_session(self, session_id: str, destroy: bool = True) -> CliResult:
        self.closed_sessions.append(session_id)
        return CliResult(ok=True, value={"closed": session_id})


class TestDrcGateAndRollback(unittest.TestCase):
    def test_format_validate_failure_restores_exact_sha256_tree(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = _copy_sample_to_tmp("stm32f405_board", Path(td))
            before_hashes = _hash_project_tree(proj)
            pcb_path = next((proj / "pcb").glob("*.epcb2"))

            writer = Epcb2Writer(pcb_path)
            lines = writer.list_records("LINE")
            self.assertGreater(len(lines), 0)
            _, rec_id, rec_inner = lines[0]
            writer.update_record("LINE", rec_id, {"startX": float(rec_inner["startX"]) + 5.0})

            with self.assertRaises(Epcb2ValidationError) as ctx:
                writer.commit(validate=True, cli=_FakeFailingValidateCli(), check_open_sessions=False)
            self.assertTrue(ctx.exception.rolled_back)

            after_hashes = _hash_project_tree(proj)
            self.assertEqual(before_hashes, after_hashes)

    def test_commit_runtime_exception_restores_exact_sha256_tree(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = _copy_sample_to_tmp("stm32f405_board", Path(td))
            before_hashes = _hash_project_tree(proj)
            pcb_path = next((proj / "pcb").glob("*.epcb2"))

            writer = Epcb2Writer(pcb_path)
            lines = writer.list_records("LINE")
            self.assertGreater(len(lines), 0)
            _, rec_id, rec_inner = lines[0]
            writer.update_record("LINE", rec_id, {"startX": float(rec_inner["startX"]) + 10.0})

            with self.assertRaises(Epcb2ValidationError) as ctx:
                writer.commit(validate=True, cli=_FakeCrashingCli(), check_open_sessions=False)
            self.assertTrue(ctx.exception.rolled_back)

            after_hashes = _hash_project_tree(proj)
            self.assertEqual(before_hashes, after_hashes)

    def test_missing_record_or_oob_mutation_keeps_disk_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = _copy_sample_to_tmp("stm32f405_board", Path(td))
            before_hashes = _hash_project_tree(proj)
            pcb_path = next((proj / "pcb").glob("*.epcb2"))

            writer = Epcb2Writer(pcb_path)
            with self.assertRaises(KeyError):
                writer.update_record("LINE", "nonexistent_record_id_999", {"startX": 1.0})
            with self.assertRaises(KeyError):
                writer.update_record("ATTR", "nonexistent_attr_id_999", {"x": 2.0})
            with self.assertRaises(ValueError):
                writer.update_record("LINE", writer.list_records("LINE")[0][1], patch=None, inner=None)

            after_hashes = _hash_project_tree(proj)
            self.assertEqual(before_hashes, after_hashes)

    def test_drc_gate_new_violation_triggers_exact_sha256_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = _copy_sample_to_tmp("stm32f405_board", Path(td))
            before_hashes = _hash_project_tree(proj)

            fake_cli = _FakeDrcCli(
                responses=[
                    {
                        "ok": True,
                        "boards": [
                            {
                                "pcbName": "PCB1",
                                "state": "passed",
                                "totalCount": 0,
                                "failedItems": 0,
                                "violations": [],
                            }
                        ],
                    },
                    {
                        "ok": True,
                        "boards": [
                            {
                                "pcbName": "PCB1",
                                "state": "failed",
                                "totalCount": 1,
                                "failedItems": 0,
                                "violations": [
                                    {
                                        "ruleName": "Clearance",
                                        "errorType": "SilkToPadClearance",
                                        "layerIds": [3],
                                        "position": {"x": 120.5, "y": 340.2},
                                        "obj1": "text1",
                                        "obj1Type": "STRING",
                                        "obj2": "pad1",
                                        "obj2Type": "PAD",
                                        "explanation": "Silkscreen too close to pad",
                                        "globalIndex": "err0",
                                    }
                                ],
                            }
                        ],
                    },
                ]
            )
            res = services.run_silkscreen(
                proj,
                validate=False,
                verify_drc=True,
                drc_cli=fake_cli,
            )
            gate = res["drc_gate"]
            self.assertTrue(gate["available"])
            self.assertFalse(gate["passed"])
            self.assertEqual(gate["status"], "NEW_VIOLATIONS")
            self.assertEqual(gate["new_count"], 1)
            self.assertTrue(gate["rolled_back"])
            self.assertTrue(res["boards"][0]["writeback"]["rolled_back"])
            self.assertTrue(
                res["boards"][0]["writeback"]["rollback_sha256_verified"])
            # Scope honesty: DRC gate never claims electrical verification.
            self.assertEqual(gate["verification_scope"]["drc"], "not_verified")
            self.assertEqual(
                gate["verification_scope"]["electrical_function"], "not_verified")
            self.assertIn("electrical_function", res["not_verified"])
            self.assertEqual(fake_cli.closed_sessions, ["mock-sess-1", "mock-sess-2"])

            after_hashes = _hash_project_tree(proj)
            self.assertEqual(before_hashes, after_hashes)

    def test_drc_gate_incomplete_result_does_not_trust_ok_true(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = _copy_sample_to_tmp("stm32f405_board", Path(td))
            before_hashes = _hash_project_tree(proj)

            fake_cli = _FakeDrcCli(
                responses=[
                    {
                        "ok": True,
                        "boards": [
                            {
                                "pcbName": "PCB1",
                                "state": "passed",
                                "totalCount": 0,
                                "failedItems": 0,
                                "violations": [],
                            }
                        ],
                    },
                    {
                        "ok": True,
                        "boards": [
                            {
                                "pcbName": "PCB1",
                                "state": "incomplete",
                                "totalCount": 0,
                                "failedItems": 2,
                                "violations": [],
                            }
                        ],
                    },
                ]
            )
            res = services.run_silkscreen(
                proj,
                validate=False,
                verify_drc=True,
                drc_cli=fake_cli,
            )
            gate = res["drc_gate"]
            self.assertFalse(gate["passed"])
            self.assertEqual(gate["status"], "INCOMPLETE")
            self.assertTrue(gate["rolled_back"])
            self.assertEqual(before_hashes, _hash_project_tree(proj))

            # CLI must exit 1 whenever --verify-drc blocks & rolls back
            with mock.patch(
                "layout_polish.services.run_silkscreen",
                return_value={"project": "p", "drc_gate": {"passed": False, "rolled_back": True}},
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli_main(["silkscreen", str(proj), "--verify-drc", "--no-validate"])
                self.assertEqual(rc, 1)

    def test_drc_gate_offline_degrades_gracefully(self) -> None:
        class _OfflineCli:
            def doctor(self) -> CliResult:
                return CliResult(ok=True, value={"connected": False, "message": "not connected"})

        snap = capture_drc_snapshot(SAMPLES / "stm32f405_board", cli=_OfflineCli())
        self.assertFalse(snap.available)
        self.assertEqual(snap.status, "OFFLINE_SKIPPED")

        with tempfile.TemporaryDirectory() as td:
            proj = _copy_sample_to_tmp("stm32f405_board", Path(td))
            res = services.run_silkscreen(
                proj,
                validate=False,
                verify_drc=True,
                drc_cli=_OfflineCli(),
            )
            gate = res["drc_gate"]
            self.assertFalse(gate["available"])
            self.assertEqual(gate["status"], "OFFLINE_SKIPPED")
            self.assertIsNone(gate["passed"])

    def test_drc_gate_multiset_diff_preexisting_and_resolved(self) -> None:
        v1 = {
            "ruleName": "Clearance",
            "errorType": "TrackToPad",
            "layerIds": [1],
            "position": {"x": 10.0, "y": 20.0},
            "obj1": "l1",
            "obj1Type": "LINE",
            "obj2": "p1",
            "obj2Type": "PAD",
            "globalIndex": "err0",
        }
        v2 = {
            "ruleName": "Clearance",
            "errorType": "TrackToPad",
            "layerIds": [1],
            "position": {"x": 30.0, "y": 40.0},
            "obj1": "l2",
            "obj1Type": "LINE",
            "obj2": "p2",
            "obj2Type": "PAD",
            "globalIndex": "err1",
        }
        v3 = {
            "ruleName": "Width",
            "errorType": "MinWidth",
            "layerIds": [1],
            "position": {"x": 50.0, "y": 60.0},
            "obj1": "l3",
            "obj1Type": "LINE",
            "globalIndex": "err9",
        }
        cli_pass = _FakeDrcCli(
            responses=[
                {"ok": True, "boards": [{"pcbName": "PCB1", "state": "failed", "totalCount": 2, "failedItems": 0, "violations": [v1, v2]}]},
                {"ok": True, "boards": [{"pcbName": "PCB1", "state": "failed", "totalCount": 1, "failedItems": 0, "violations": [{**v1, "globalIndex": "err5"}]}]},
            ]
        )
        b_snap = capture_drc_snapshot(SAMPLES / "stm32f405_board", cli=cli_pass)
        a_snap = capture_drc_snapshot(SAMPLES / "stm32f405_board", cli=cli_pass)
        gate_pass = compare_drc_snapshots(b_snap, a_snap)
        self.assertTrue(gate_pass.passed)
        self.assertEqual(len(gate_pass.new_violations), 0)
        self.assertEqual(len(gate_pass.resolved_violations), 1)

        cli_fail = _FakeDrcCli(
            responses=[
                {"ok": True, "boards": [{"pcbName": "PCB1", "state": "failed", "totalCount": 1, "failedItems": 0, "violations": [v1, v3]}]},
            ]
        )
        a_snap_bad = capture_drc_snapshot(SAMPLES / "stm32f405_board", cli=cli_fail)
        gate_fail = compare_drc_snapshots(b_snap, a_snap_bad)
        self.assertFalse(gate_fail.passed)
        self.assertEqual(len(gate_fail.new_violations), 1)
        self.assertEqual(gate_fail.new_violations[0].obj1, "l3")

    def test_audit_ci_exit_codes_0_1_2_3(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            clean_proj = _create_clean_synthetic_eprj3(tmp_path)

            # 0 = clean project passes --fail-on error and --fail-on warn
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc0_err = cli_main(["audit", str(clean_proj), "--fail-on", "error"])
            self.assertEqual(rc0_err, 0)
            rep0 = json.loads(buf.getvalue())
            self.assertEqual(rep0["ci_gate"]["exit_code"], 0)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc0_warn = cli_main(["audit", str(clean_proj), "--fail-on", "warn"])
            self.assertEqual(rc0_warn, 0)

            # 1 = blocking issues on stm32f405_board when --fail-on error|warn; default none still 0
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_default = cli_main(["audit", str(SAMPLES / "stm32f405_board")])
            self.assertEqual(rc_default, 0)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc1_err = cli_main(["audit", str(SAMPLES / "stm32f405_board"), "--fail-on", "error"])
            self.assertEqual(rc1_err, 1)
            self.assertGreater(json.loads(buf.getvalue())["ci_gate"]["error_count"], 0)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc1_warn = cli_main(["audit", str(SAMPLES / "stm32f405_board"), "--fail-on", "warn"])
            self.assertEqual(rc1_warn, 1)

            # 2 = environment / argument error (unknown vendor or missing path)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc2_vendor = cli_main(["audit", str(clean_proj), "--vendor", "nonexistent_vendor_xyz"])
            self.assertEqual(rc2_vendor, 2)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc2_missing = cli_main(["audit", str(tmp_path / "does_not_exist")])
            self.assertEqual(rc2_missing, 2)

            # 3 = parse failure (corrupt .eprj3 manifest)
            corrupt_dir = tmp_path / "corrupt_board"
            corrupt_dir.mkdir(parents=True, exist_ok=True)
            (corrupt_dir / "corrupt.eprj3").write_text("{not valid json!!!", encoding="utf-8")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc3 = cli_main(["audit", str(corrupt_dir), "--fail-on", "error"])
            self.assertEqual(rc3, 3)

    @unittest.skipIf(LIVE_CLI is None, "lceda-pro bridge is offline")
    def test_live_drc_gate_chamfer_passes_without_leaked_sessions(self) -> None:
        assert LIVE_CLI is not None
        with tempfile.TemporaryDirectory() as td:
            proj = _copy_sample_to_tmp("usb_hub_board", Path(td))
            res = services.run_chamfer(
                proj,
                verify_drc=True,
            )
            gate = res["drc_gate"]
            self.assertTrue(gate["available"], gate)
            self.assertTrue(gate["passed"], gate)
            self.assertEqual(gate["new_count"], 0, gate)
            self.assertFalse(gate["rolled_back"])
            self.assertTrue(res["boards"][0]["writeback"]["changed"])

            sess_res = LIVE_CLI.session_list()
            after_leaked = [
                s
                for s in ((sess_res.value or []) if sess_res.ok else [])
                if isinstance(s, dict)
                and str(s.get("status", "")).lower() == "alive"
                and ("layout_polish_drc_" in str(s.get("path", "")) or str(td) in str(s.get("path", "")))
            ]
            self.assertEqual(after_leaked, [])


if __name__ == "__main__":
    unittest.main()
