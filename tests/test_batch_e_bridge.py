"""Batch E P1-17/P1-18/P2-9: version gate, structured CLI errors, dead channels."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from layout_polish.bridge import lceda_cli  # noqa: E402
from layout_polish.bridge.lceda_cli import (  # noqa: E402
    LcedaCli,
    assess_cli_version,
    compatibility_matrix,
    parse_cli_version,
)


def _cli() -> LcedaCli:
    return LcedaCli(executable="lceda-pro-fake", timeout=7)


def _proc(stdout: str = "", stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


class TestVersionGate(unittest.TestCase):
    def test_five_version_classes(self) -> None:
        cases = {
            (4, 1, 69): ("below_minimum", False),
            (4, 1, 70): ("unverified", True),
            (4, 1, 128): ("verified", True),
            (4, 2, 0): ("unverified_newer", True),
            None: ("unparseable", True),
        }
        for version, (status, allowed) in cases.items():
            with self.subTest(version=version):
                got = assess_cli_version(version)
                self.assertEqual(got["status"], status)
                self.assertEqual(got["write_allowed"], allowed)

    def test_parse_doctor_shapes(self) -> None:
        self.assertEqual(parse_cli_version({"version": "V4.1.128"}), (4, 1, 128))
        self.assertEqual(parse_cli_version({"eda": {"appVersion": "4.1.123"}}), (4, 1, 123))
        self.assertEqual(parse_cli_version("lceda-pro 4.1.70"), (4, 1, 70))
        self.assertIsNone(parse_cli_version({"version": "unknown"}))
        self.assertIsNone(parse_cli_version(None))

    def test_matrix_matches_manifest_axis(self) -> None:
        matrix = compatibility_matrix()
        manifest = json.loads(
            (ROOT / "extensions/layout-polish-eext/extension.json").read_text(encoding="utf-8"))
        self.assertEqual(matrix["extension_api_range"], manifest["engines"]["eda"])
        self.assertEqual(matrix["eda_cli_verified_live"], ["4.1.123", "4.1.128"])


class TestStructuredCliErrors(unittest.TestCase):
    def _run_with(self, side_effect=None, return_value=None):
        with mock.patch.object(lceda_cli.subprocess, "run",
                               side_effect=side_effect, return_value=return_value):
            return _cli().validate_format("board.epcb2")

    def test_timeout(self) -> None:
        res = self._run_with(side_effect=subprocess.TimeoutExpired(cmd="x", timeout=7))
        self.assertFalse(res.ok)
        self.assertEqual(res.error_code, "CLI_TIMEOUT")
        self.assertTrue(res.retryable)
        self.assertEqual(res.timeout_s, 7)

    def test_empty_output(self) -> None:
        res = self._run_with(return_value=_proc())
        self.assertEqual(res.error_code, "CLI_EMPTY_OUTPUT")

    def test_no_json_and_bad_json(self) -> None:
        self.assertEqual(self._run_with(return_value=_proc("hello\n")).error_code,
                         "CLI_NO_JSON_OUTPUT")
        self.assertEqual(self._run_with(return_value=_proc("{not json}\n")).error_code,
                         "CLI_JSON_DECODE")

    def test_warning_plus_json_ok(self) -> None:
        payload = json.dumps({"ok": True, "value": {"summary": {"error": 0}}})
        res = self._run_with(return_value=_proc(f"warning: something\n{payload}\n"))
        self.assertTrue(res.ok)
        self.assertEqual(res.returncode, 0)

    def test_nonzero_exit_never_ok(self) -> None:
        payload = json.dumps({"ok": True, "value": 1})
        res = self._run_with(return_value=_proc(payload + "\n", "boom token=sekritvalue", 3))
        self.assertFalse(res.ok)
        self.assertEqual(res.error_code, "CLI_NONZERO_EXIT")
        self.assertEqual(res.returncode, 3)
        self.assertNotIn("sekritvalue", json.dumps(res.error))

    def test_reported_error_gets_code(self) -> None:
        payload = json.dumps({"ok": False, "error": "nope"})
        res = self._run_with(return_value=_proc(payload + "\n"))
        self.assertFalse(res.ok)
        self.assertEqual(res.error_code, "CLI_REPORTED_ERROR")


class TestDeadChannels(unittest.TestCase):
    def test_invoke_code_file_gated_like_open_close(self) -> None:
        # Stage 2c restored invoke_code_file for the native DRC gate, but
        # only behind the same experimental gate as open/close: no
        # production path reaches it by default.
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(lceda_cli.EXPERIMENTAL_CLI_ENV, None)
            self.assertEqual(
                _cli().invoke_code_file("s1", "probe.js").error_code,
                "EXPERIMENTAL_CLI_DISABLED")

    def test_open_close_disabled_by_default(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(lceda_cli.EXPERIMENTAL_CLI_ENV, None)
            self.assertEqual(_cli().open_project("x.eprj3").error_code,
                             "EXPERIMENTAL_CLI_DISABLED")
            self.assertEqual(_cli().close_session("s1").error_code,
                             "EXPERIMENTAL_CLI_DISABLED")

    def test_open_enabled_explicitly(self) -> None:
        payload = json.dumps({"ok": True, "value": {"sessionId": "s1"}})
        with mock.patch.dict(os.environ, {lceda_cli.EXPERIMENTAL_CLI_ENV: "1"}), \
                mock.patch.object(lceda_cli.subprocess, "run",
                                  return_value=_proc(payload + "\n")):
            self.assertTrue(_cli().open_project("x.eprj3").ok)


if __name__ == "__main__":
    unittest.main()
