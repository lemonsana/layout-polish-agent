"""Phase 4 resilience tests: missing lceda-pro JSON errors, rollback, random report tokens, and rules defaults."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish import services  # noqa: E402
from layout_polish.cli import main as cli_main  # noqa: E402
from layout_polish.mcp_server import McpServer  # noqa: E402
from layout_polish.parser.epcb2_writer import Epcb2ValidationError, Epcb2Writer  # noqa: E402
from layout_polish.server.app import BridgeBackend, create_server  # noqa: E402
from layout_polish.server.lifecycle import TOKEN_HEADER  # noqa: E402

SAMPLES_DIR = ROOT / "samples"


def _http_req(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, bytes]:
    hdrs = dict(headers or {})
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(base_url + path, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as err:
        return err.code, err.read()


class TestMissingLcedaGracefulErrors(unittest.TestCase):
    def test_doctor_validate_and_mcp_return_structured_json_without_traceback(self) -> None:
        err = FileNotFoundError("未找到 lceda-pro 可执行文件")
        with mock.patch("layout_polish.bridge.lceda_cli.LcedaCli.discover_executable", side_effect=err):
            buf_doc = io.StringIO()
            with redirect_stdout(buf_doc):
                rc_doc = cli_main(["doctor"])
            self.assertEqual(rc_doc, 1)
            doc_json = json.loads(buf_doc.getvalue())
            self.assertFalse(doc_json["ok"])
            self.assertEqual(doc_json["code"], "LCEDA_NOT_FOUND")
            self.assertIn("lceda-pro", doc_json["error"])
            self.assertTrue(doc_json["hint"])

            buf_val = io.StringIO()
            with redirect_stdout(buf_val):
                rc_val = cli_main(["validate", str(SAMPLES_DIR / "stm32f405_board")])
            self.assertEqual(rc_val, 1)
            val_json = json.loads(buf_val.getvalue())
            self.assertFalse(val_json["ok"])
            self.assertFalse(val_json["all_ok"])
            self.assertEqual(val_json["code"], "LCEDA_NOT_FOUND")
            self.assertTrue(val_json["hint"])

            server = McpServer()
            resp = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 91,
                    "method": "tools/call",
                    "params": {"name": "validate_project", "arguments": {"project": str(SAMPLES_DIR / "stm32f405_board")}},
                }
            )
            assert resp is not None
            mcp_val = json.loads(resp["result"]["content"][0]["text"])
            self.assertFalse(mcp_val["ok"])
            self.assertFalse(mcp_val["all_ok"])
            self.assertEqual(mcp_val["code"], "LCEDA_NOT_FOUND")
            self.assertTrue(mcp_val["hint"])

    def test_epcb2_writer_and_studio_apply_rollback_and_return_422_without_lceda(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            board_copy = td_path / "stm32_copy"
            shutil.copytree(SAMPLES_DIR / "stm32f405_board", board_copy)
            pcb_file = board_copy / "pcb" / "PCB1.epcb2"
            orig_sha = hashlib.sha256(pcb_file.read_bytes()).hexdigest()

            err = FileNotFoundError("未找到 lceda-pro 可执行文件")
            with mock.patch("layout_polish.bridge.lceda_cli.LcedaCli.discover_executable", side_effect=err):
                # 1. Direct Epcb2Writer.commit(validate=True) must roll back to snapshot
                writer = Epcb2Writer(pcb_file)
                attr_key = next(
                    k
                    for k, idx in writer._latest_idx.items()
                    if k[0] == "ATTR"
                    and isinstance((writer._entries[idx].inner or {}).get("x"), (int, float))
                )
                rec = dict(writer.get_record("ATTR", attr_key[1]) or {})
                rec["x"] = float(rec.get("x") or 0.0) + 1.0
                writer.update_record("ATTR", attr_key[1], rec)
                with self.assertRaises(Epcb2ValidationError) as ctx:
                    writer.commit(backup_dir=td_path / "bak", validate=True, check_open_sessions=False)
                self.assertTrue(ctx.exception.rolled_back)
                self.assertEqual(ctx.exception.code, "LCEDA_NOT_FOUND")
                self.assertIn("嘉立创 EDA", ctx.exception.hint)
                self.assertEqual(hashlib.sha256(pcb_file.read_bytes()).hexdigest(), orig_sha)

                # 2. Studio /api/studio/apply must NOT return HTTP 500; returns 422 JSON + rollback
                backend = BridgeBackend(report_dir=td_path / "reports", studio_workspace_dir=td_path / "studio_ws")
                token = "phase4-studio-token"
                httpd = create_server("127.0.0.1", 0, backend=backend, session_token=token, state_dir=td_path / "state")
                base_url = f"http://127.0.0.1:{httpd.server_address[1]}"
                thread = threading.Thread(target=httpd.serve_forever, daemon=True)
                thread.start()
                try:
                    # P0-1: Studio apply requires a preview execution
                    # token; obtain one via /api/studio/preview first
                    # (dry-run, no validate, unaffected by missing CLI).
                    status_p, raw_p = _http_req(
                        base_url,
                        "/api/studio/preview",
                        method="POST",
                        payload={
                            "project": str(board_copy),
                            "command": "silkscreen",
                            "options": {},
                            "model": "rules",
                            "pcb_index": 0,
                        },
                        headers={TOKEN_HEADER: token},
                    )
                    self.assertEqual(status_p, 200)
                    preview_body = json.loads(raw_p.decode("utf-8"))
                    self.assertTrue(preview_body["ok"])
                    self.assertEqual(
                        hashlib.sha256(pcb_file.read_bytes()).hexdigest(), orig_sha)

                    status, raw = _http_req(
                        base_url,
                        "/api/studio/apply",
                        method="POST",
                        payload={
                            "project": str(board_copy),
                            "command": "silkscreen",
                            "options": {},
                            "model": "rules",
                            "pcb_index": 0,
                            "execution_token": preview_body["execution_token"],
                        },
                        headers={TOKEN_HEADER: token},
                    )
                finally:
                    httpd.shutdown()
                    httpd.server_close()
                    thread.join(timeout=5)

                self.assertEqual(status, 422)
                body = json.loads(raw.decode("utf-8"))
                self.assertFalse(body["ok"])
                self.assertTrue(body["rolled_back"])
                self.assertEqual(body["code"], "LCEDA_NOT_FOUND")
                self.assertIn("未改盘", body["error"])
                self.assertIn("嘉立创 EDA", body["hint"])
                self.assertEqual(hashlib.sha256(pcb_file.read_bytes()).hexdigest(), orig_sha)


class TestReportTokenSecurityAndRulesDefaults(unittest.TestCase):
    def test_random_report_tokens_unique_and_reject_forged_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            r1 = td_path / "report_a.html"
            r2 = td_path / "report_b.html"
            r1.write_text("<html><body>A</body></html>", encoding="utf-8")
            r2.write_text("<html><body>B</body></html>", encoding="utf-8")

            backend = BridgeBackend(report_dir=td_path / "reports")
            t1 = backend._register_report(r1)
            t2 = backend._register_report(r2)
            self.assertNotEqual(t1, t2)
            self.assertNotEqual(t1, r1.name)
            self.assertNotEqual(t2, r2.name)
            self.assertGreaterEqual(len(Path(t1).stem), 16)
            self.assertEqual(backend.resolve_report_file(t1), r1.resolve())
            self.assertEqual(backend.resolve_report_file(t2), r2.resolve())
            self.assertIsNone(backend.resolve_report_file("forged_token_12345.html"))
            self.assertIsNone(backend.resolve_report_file("../pyproject.toml"))

            token = "phase4-report-token"
            httpd = create_server("127.0.0.1", 0, backend=backend, session_token=token, state_dir=td_path / "state")
            base_url = f"http://127.0.0.1:{httpd.server_address[1]}"
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                ok_code, ok_body = _http_req(base_url, f"/reports/{t1}", headers={TOKEN_HEADER: token})
                bad_code, _ = _http_req(base_url, "/reports/forged_token_12345.html", headers={TOKEN_HEADER: token})
                trav_code, _ = _http_req(base_url, "/reports/../pyproject.toml", headers={TOKEN_HEADER: token})
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=5)

            self.assertEqual(ok_code, 200)
            self.assertIn(b"<body>A</body>", ok_body)
            self.assertEqual(bad_code, 404)
            self.assertEqual(trav_code, 404)

    def test_pin_labels_rules_dry_run_three_boards_offline(self) -> None:
        with mock.patch.dict(os.environ, {"LLM_API_KEY": "", "GEMINI_API_KEY": "", "DEEPSEEK_API_KEY": ""}, clear=False):
            for name, expected_placed in (
                ("stm32f405_board", 40),
                ("current_0_20ma_board", 14),
                ("usb_hub_board", 8),
            ):
                res = services.run_pin_labels(SAMPLES_DIR / name, dry_run=True)
                self.assertEqual(res["vendor"], "rules")
                self.assertEqual(res["boards"][0]["summary"]["placed_count"], expected_placed)


if __name__ == "__main__":
    unittest.main()
