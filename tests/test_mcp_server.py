"""Tests for zero-dependency stdio MCP Server, multi-step workflow orchestration, and multi-board reports."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish import __version__, services  # noqa: E402
from layout_polish.agent.intent import (  # noqa: E402
    parse_slash_command,
    plan_workflow,
    plan_workflow_by_rules,
    plan_workflow_with_llm,
    route_by_rules,
)
from layout_polish.agent.llm_client import ModelEndpoint  # noqa: E402
from layout_polish.bridge.lceda_cli import CliResult  # noqa: E402
from layout_polish.mcp_server import (  # noqa: E402
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    McpServer,
    read_stdio_message,
    write_stdio_message,
)
from layout_polish.optimizers.silkscreen import optimize_silkscreen  # noqa: E402
from layout_polish.parser.eprj3_loader import load_eprj3_project  # noqa: E402

SAMPLES_DIR = ROOT / "samples"

REQUIRED_MCP_TOOLS = {
    "audit_pcb",
    "optimize_silkscreen",
    "generate_pin_labels",
    "chamfer_tracks",
    "generate_report",
    "advise_pcb",
    "validate_project",
    "discover_projects",
}


def _pack_content_length(payload: dict) -> bytes:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return f"Content-Length: {len(raw)}\r\nContent-Type: application/vscode-jsonrpc; charset=utf-8\r\n\r\n".encode("ascii") + raw


def _read_all_responses(buf: io.BytesIO) -> list[tuple[dict, str]]:
    buf.seek(0)
    out: list[tuple[dict, str]] = []
    while True:
        item = read_stdio_message(buf)
        if item is None:
            break
        out.append(item)
    return out


class TestMcpProtocolAndFraming(unittest.TestCase):
    def test_handshake_ping_tools_list_ndjson(self) -> None:
        requests = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "unittest-client", "version": "1.0"},
                },
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
        ]
        in_buf = io.BytesIO(
            b"".join(json.dumps(req, ensure_ascii=False).encode("utf-8") + b"\n" for req in requests)
        )
        out_buf = io.BytesIO()
        server = McpServer()
        rc = server.serve(in_buf, out_buf)
        self.assertEqual(rc, 0)
        self.assertTrue(server.initialized)
        self.assertEqual(server.client_info.get("name"), "unittest-client")

        responses = _read_all_responses(out_buf)
        # Notification emits zero responses -> exactly 3 responses for ids 1, 2, 3
        self.assertEqual(len(responses), 3)
        self.assertTrue(all(framing == "ndjson" for _, framing in responses))

        r_init, r_ping, r_list = [r for r, _ in responses]
        self.assertEqual(r_init["id"], 1)
        self.assertEqual(r_init["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(r_init["result"]["serverInfo"]["name"], "layout-polish-mcp")
        self.assertEqual(r_init["result"]["serverInfo"]["version"], __version__)
        self.assertIn("tools", r_init["result"]["capabilities"])

        self.assertEqual(r_ping["id"], 2)
        self.assertEqual(r_ping["result"], {})

        self.assertEqual(r_list["id"], 3)
        tools = r_list["result"]["tools"]
        tool_by_name = {t["name"]: t for t in tools}
        self.assertTrue(REQUIRED_MCP_TOOLS.issubset(tool_by_name.keys()))
        self.assertIn("run_workflow_pipeline", tool_by_name)
        for write_tool in ("optimize_silkscreen", "generate_pin_labels", "chamfer_tracks", "run_workflow_pipeline"):
            props = tool_by_name[write_tool]["inputSchema"]["properties"]
            self.assertIn("dry_run", props)
            self.assertIs(props["dry_run"]["default"], True)

    def test_content_length_framing_roundtrip_with_utf8(self) -> None:
        in_stream = io.BytesIO(
            _pack_content_length(
                {
                    "jsonrpc": "2.0",
                    "id": "init-中文",
                    "method": "initialize",
                    "params": {"protocolVersion": "2024-11-05"},
                }
            )
            + _pack_content_length({"jsonrpc": "2.0", "method": "notifications/initialized"})
            + _pack_content_length({"jsonrpc": "2.0", "id": "ping-1", "method": "ping"})
        )
        out_stream = io.BytesIO()
        server = McpServer()
        self.assertEqual(server.serve(in_stream, out_stream), 0)
        self.assertTrue(server.initialized)

        raw_out = out_stream.getvalue()
        self.assertIn(b"Content-Length:", raw_out)
        responses = _read_all_responses(out_stream)
        self.assertEqual(len(responses), 2)
        self.assertTrue(all(framing == "content-length" for _, framing in responses))
        self.assertEqual(responses[0][0]["id"], "init-中文")
        self.assertEqual(responses[0][0]["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(responses[1][0]["id"], "ping-1")
        self.assertEqual(responses[1][0]["result"], {})

    def test_protocol_and_argument_error_handling(self) -> None:
        server = McpServer()

        # Malformed NDJSON line recovers cleanly and serves subsequent ping
        in_stream = io.BytesIO(
            b"{not valid json\n"
            b'{"jsonrpc":"2.0","id":10,"method":"ping"}\n'
        )
        out_stream = io.BytesIO()
        self.assertEqual(server.serve(in_stream, out_stream), 0)
        resps = [r for r, _ in _read_all_responses(out_stream)]
        self.assertEqual(len(resps), 2)
        self.assertEqual(resps[0]["error"]["code"], PARSE_ERROR)
        self.assertEqual(resps[1]["id"], 10)
        self.assertEqual(resps[1]["result"], {})

        # Non-object & missing jsonrpc -> INVALID_REQUEST
        self.assertEqual(server.handle_message(["not-an-object"])["error"]["code"], INVALID_REQUEST)  # type: ignore[index]
        self.assertEqual(server.handle_message({"id": 1, "method": "ping"})["error"]["code"], INVALID_REQUEST)  # type: ignore[index]

        # Unknown method -> METHOD_NOT_FOUND
        r_unknown = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "unknown/method"})
        assert r_unknown is not None
        self.assertEqual(r_unknown["error"]["code"], METHOD_NOT_FOUND)

        # tools/call malformed params or unknown tool -> INVALID_PARAMS
        for bad_params in (
            "not-a-dict",
            {},
            {"name": "nonexistent_tool", "arguments": {}},
            {"name": "audit_pcb", "arguments": "not-a-dict"},
        ):
            r_bad = server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": bad_params})
            assert r_bad is not None
            self.assertEqual(r_bad["error"]["code"], INVALID_PARAMS)

        # Known tool with invalid arguments -> isError=True with clean JSON payload
        bad_calls = [
            ("audit_pcb", {}),  # missing required project
            ("audit_pcb", {"project": str(SAMPLES_DIR / "stm32f405_board"), "max_skew_mm": "abc"}),
            ("audit_pcb", {"project": str(SAMPLES_DIR / "stm32f405_board"), "unknown_flag": 1}),
            ("optimize_silkscreen", {"project": str(SAMPLES_DIR / "stm32f405_board"), "dry_run": "yes"}),
            ("advise_pcb", {"project": str(SAMPLES_DIR / "stm32f405_board"), "focus": "M9"}),
            ("audit_pcb", {"project": str(SAMPLES_DIR / "does_not_exist_999")}),
        ]
        for tool_name, arguments in bad_calls:
            resp = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 99,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": arguments},
                }
            )
            assert resp is not None
            self.assertIn("result", resp, f"Expected tool error result for {tool_name}({arguments})")
            self.assertTrue(resp["result"]["isError"], f"Expected isError=True for {tool_name}({arguments})")
            err_body = json.loads(resp["result"]["content"][0]["text"])
            self.assertFalse(err_body["ok"])
            self.assertTrue(err_body["error"])

    def test_cli_mcp_subcommand_subprocess_stdio(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC)
        stdin_data = (
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}})
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"})
            + "\n"
        ).encode("utf-8")
        proc = subprocess.run(
            [sys.executable, "-m", "layout_polish.cli", "mcp"],
            input=stdin_data,
            capture_output=True,
            env=env,
            timeout=20,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        lines = [ln for ln in proc.stdout.decode("utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(json.loads(lines[0])["result"]["serverInfo"]["name"], "layout-polish-mcp")
        self.assertEqual(json.loads(lines[1])["result"], {})


class TestMcpToolsOnRealBoards(unittest.TestCase):
    def _call_tool(self, server: McpServer, name: str, arguments: dict) -> dict:
        resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )
        assert resp is not None and "result" in resp
        self.assertFalse(resp["result"]["isError"], resp["result"]["content"][0]["text"])
        return json.loads(resp["result"]["content"][0]["text"])

    def test_read_only_tools_discover_audit_advise_validate_and_report(self) -> None:
        server = McpServer()

        # 1. discover_projects
        disc = self._call_tool(
            server,
            "discover_projects",
            {"include_sessions": False, "samples_dirs": [str(SAMPLES_DIR)]},
        )
        names = {p["name"] for p in disc["projects"]}
        self.assertTrue({"stm32f405_board", "usb_hub_board", "current_0_20ma_board"}.issubset(names))

        # 2. audit_pcb on real stm32f405_board
        audit = self._call_tool(
            server,
            "audit_pcb",
            {"project": str(SAMPLES_DIR / "stm32f405_board"), "vendor": "rules"},
        )
        self.assertEqual(audit["pcb_count"], 1)
        self.assertIsNotNone(audit["schematic_stats"])
        b0 = audit["boards"][0]
        self.assertGreater(b0["M1_silkscreen_audit"]["out_of_board_count"], 0)
        self.assertGreaterEqual(b0["M4_diff_pair_audit"]["implicit_pair_count"], 1)
        self.assertGreaterEqual(b0["M5_ground_system"]["power_module_count"], 1)

        # 3. advise_pcb
        adv = self._call_tool(
            server,
            "advise_pcb",
            {"project": str(SAMPLES_DIR / "stm32f405_board"), "focus": "M3", "vendor": "rules"},
        )
        self.assertTrue(adv["ok"])
        self.assertEqual(adv["focus"], "M3")
        self.assertEqual(adv["source"], "rules")
        self.assertGreater(len(adv["steps"]), 0)

        # 4. generate_report
        with tempfile.TemporaryDirectory() as td:
            out_html = Path(td) / "stm32_mcp.html"
            rep = self._call_tool(
                server,
                "generate_report",
                {"project": str(SAMPLES_DIR / "stm32f405_board"), "out": str(out_html)},
            )
            self.assertTrue(rep["ok"])
            self.assertTrue(out_html.is_file())
            self.assertIn("<svg", out_html.read_text(encoding="utf-8"))

        # 5. validate_project (mocked CLI gate for offline CI determinism)
        fake_val = CliResult(ok=True, value={"ok": True, "summary": {"errors": 0}})
        with (
            mock.patch("layout_polish.services.LcedaCli.discover_executable", return_value="lceda-pro"),
            mock.patch("layout_polish.services.LcedaCli.validate_format", return_value=fake_val),
        ):
            val = self._call_tool(server, "validate_project", {"project": str(SAMPLES_DIR / "stm32f405_board")})
        self.assertTrue(val["all_ok"])
        self.assertEqual(len(val["files"]), 1)

    def test_writeback_tools_default_to_safe_dry_run(self) -> None:
        server = McpServer()
        with tempfile.TemporaryDirectory() as td:
            board_copy = Path(td) / "usb_hub_board"
            shutil.copytree(SAMPLES_DIR / "usb_hub_board", board_copy)
            pcb_file = board_copy / "pcb" / "PCB1.epcb2"
            sha_before = hashlib.sha256(pcb_file.read_bytes()).hexdigest()

            # Omit dry_run on all 3 write tools -> MUST default to dry_run=True & leave file untouched
            res_silk = self._call_tool(server, "optimize_silkscreen", {"project": str(board_copy)})
            self.assertTrue(res_silk["dry_run"])
            self.assertEqual(res_silk["boards"][0]["after"]["total_conflict_count"], 0)
            self.assertEqual(hashlib.sha256(pcb_file.read_bytes()).hexdigest(), sha_before)

            res_pin = self._call_tool(server, "generate_pin_labels", {"project": str(board_copy), "vendor": "rules"})
            self.assertTrue(res_pin["dry_run"])
            self.assertEqual(res_pin["boards"][0]["summary"]["placed_count"], 8)
            self.assertEqual(hashlib.sha256(pcb_file.read_bytes()).hexdigest(), sha_before)

            res_ch = self._call_tool(server, "chamfer_tracks", {"project": str(board_copy)})
            self.assertTrue(res_ch["dry_run"])
            self.assertGreater(res_ch["boards"][0]["summary"]["applied_count"], 0)
            self.assertEqual(hashlib.sha256(pcb_file.read_bytes()).hexdigest(), sha_before)


class TestMultiStepWorkflowAndMultiBoardReport(unittest.TestCase):
    def test_intent_multi_step_planning_and_backward_compatibility(self) -> None:
        # 1. One-click full polish + comparison report
        p1 = plan_workflow_by_rules("一键美化并出对比报告")
        self.assertTrue(p1.is_multi_step)
        self.assertTrue(p1.writes)
        self.assertEqual(p1.commands, ["audit", "silkscreen", "pin-labels", "chamfer", "report"])
        self.assertTrue(p1.steps[-1].compare_with_initial)

        # 2. With @project mention
        p2 = plan_workflow_by_rules("对 @stm32f405_board 一键美化并生成前后对比报告")
        self.assertEqual(p2.project_hint, "stm32f405_board")
        self.assertEqual(p2.commands, ["audit", "silkscreen", "pin-labels", "chamfer", "report"])

        # 3. Natural language sequential pipeline
        p3 = plan_workflow_by_rules("先体检，再丝印重排和排针标脚，然后做45度倒角，最后生成前后对比报告")
        self.assertEqual(p3.commands, ["audit", "silkscreen", "pin-labels", "chamfer", "report"])

        p4 = plan_workflow_by_rules("先体检再丝印重排然后生成对比报告")
        self.assertEqual(p4.commands, ["audit", "silkscreen", "report"])
        self.assertTrue(p4.steps[-1].compare_with_initial)

        # 4. Explicit arrow syntax & slash workflow command
        p5 = plan_workflow_by_rules("audit -> silkscreen -> pin-labels -> chamfer -> report")
        self.assertEqual(p5.commands, ["audit", "silkscreen", "pin-labels", "chamfer", "report"])

        p6 = plan_workflow_by_rules("/workflow @usb_hub_board --steps audit,chamfer,validate")
        self.assertEqual(p6.project_hint, "usb_hub_board")
        self.assertEqual(p6.commands, ["audit", "chamfer", "validate"])

        # 5. Single-step requests MUST NOT falsely trigger multi-step
        self.assertEqual(plan_workflow_by_rules("帮我给排针加上功能丝印标脚").commands, ["pin-labels"])
        self.assertEqual(plan_workflow_by_rules("把直角走线做 45 度倒角修复").commands, ["chamfer"])
        self.assertEqual(plan_workflow_by_rules("给我 @stm32f405_board 的 M5 地平面整改建议").commands, ["advise"])
        self.assertEqual(route_by_rules("自动重排所有丝印位号").command, "silkscreen")
        self.assertEqual(parse_slash_command("/report @stm32f405_board --pcb-index 0").options["pcb_index"], 0)

        # 6. Mocked LLM multi-step planning with <think> block and unknown-step guardrail
        ep = ModelEndpoint("Mock", "mock-1", "http://127.0.0.1:1/v1", "MOCK_KEY")
        fake_llm = {
            "vendor": "Mock",
            "model": "mock-1",
            "content": (
                "<think>plan pipeline</think>\n"
                + json.dumps(
                    {
                        "steps": [
                            {"command": "audit", "options": {}},
                            {"command": "silkscreen", "options": {}},
                            {"command": "fake_hallucinated_cmd", "options": {}},
                            {"command": "report", "options": {}, "compare_with_initial": True},
                        ],
                        "reply": "已规划 3 步流水线",
                    },
                    ensure_ascii=False,
                )
            ),
        }
        with mock.patch("layout_polish.agent.intent.call_chat_completion", return_value=fake_llm):
            p_llm = plan_workflow("先体检再重排丝印并输出对比报告", endpoint=ep)
        self.assertEqual(p_llm.source, "llm")
        self.assertEqual(p_llm.commands, ["audit", "silkscreen", "report"])
        self.assertTrue(p_llm.errors)  # flagged hallucinated command

    def test_run_workflow_pipeline_dry_run_and_live_compare_report(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            board_copy = td_path / "usb_hub_board"
            shutil.copytree(SAMPLES_DIR / "usb_hub_board", board_copy)
            pcb_file = board_copy / "pcb" / "PCB1.epcb2"
            sha_orig = hashlib.sha256(pcb_file.read_bytes()).hexdigest()

            # A. Dry-run pipeline via MCP tool -> all 5 steps succeed, zero disk writes
            server = McpServer()
            dry_report = td_path / "dry_report.html"
            resp = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {
                        "name": "run_workflow_pipeline",
                        "arguments": {
                            "project": str(board_copy),
                            "instruction": "一键美化并出对比报告",
                            "report_out": str(dry_report),
                        },
                    },
                }
            )
            assert resp is not None and not resp["result"]["isError"]
            dry_res = json.loads(resp["result"]["content"][0]["text"])
            self.assertTrue(dry_res["ok"])
            self.assertTrue(dry_res["dry_run"])
            self.assertEqual(dry_res["planned_steps"], ["audit", "silkscreen", "pin-labels", "chamfer", "report"])
            self.assertEqual(dry_res["completed_steps"], 5)
            self.assertEqual(hashlib.sha256(pcb_file.read_bytes()).hexdigest(), sha_orig)
            self.assertTrue(dry_report.is_file())

            # B. Real writeback pipeline -> automatically snapshots before state and generates compare_mode=True report
            live_report = td_path / "live_compare.html"
            live_res = services.run_workflow_pipeline(
                board_copy,
                instruction="一键美化并出对比报告",
                dry_run=False,
                validate=False,
                report_out=live_report,
                vendor="rules",
            )
            self.assertTrue(live_res["ok"])
            self.assertEqual(live_res["completed_steps"], 5)
            self.assertNotEqual(hashlib.sha256(pcb_file.read_bytes()).hexdigest(), sha_orig)

            rep_step = live_res["steps"][-1]["result"]
            self.assertTrue(rep_step["compare_mode"])
            self.assertLess(rep_step["delta_metrics"]["silk_conflicts"], 0)
            self.assertLess(rep_step["delta_metrics"]["angles_total"], 0)
            self.assertEqual(rep_step["after_metrics"]["silk_conflicts"], 0)
            self.assertTrue(live_report.is_file())
            html_txt = live_report.read_text(encoding="utf-8")
            self.assertIn('id="pcb-svg-before"', html_txt)
            self.assertIn('id="pcb-svg-after"', html_txt)

    def test_multi_pcb_project_run_report_selection_and_summary(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            multi_dir = td_path / "dual_board_project"
            shutil.copytree(SAMPLES_DIR / "stm32f405_board", multi_dir)
            # Add a second real PCB board inside the same .eprj3 project
            pcb2_path = multi_dir / "pcb" / "PCB2_UsbHub.epcb2"
            shutil.copy2(SAMPLES_DIR / "usb_hub_board" / "pcb" / "PCB1.epcb2", pcb2_path)

            proj = load_eprj3_project(multi_dir)
            self.assertEqual(len(proj.pcbs), 2)

            # 1. Default multi-board report -> generates summary index + 2 standalone board reports
            out_all = td_path / "multi_summary.html"
            res_all = services.run_report(multi_dir, out=out_all)
            self.assertTrue(res_all["ok"])
            self.assertTrue(res_all["multi_board"])
            self.assertEqual(res_all["pcb_count"], 2)
            self.assertEqual(len(res_all["boards"]), 2)
            self.assertTrue(out_all.is_file())
            index_html = out_all.read_text(encoding="utf-8")
            for b_rep in res_all["boards"]:
                bp = Path(b_rep["out"])
                self.assertTrue(bp.is_file())
                self.assertIn(bp.name, index_html)
                self.assertIn("<svg", bp.read_text(encoding="utf-8"))

            # 2. Target specific board by pcb_index=1
            out_idx = td_path / "board_idx1.html"
            res_idx = services.run_report(multi_dir, out=out_idx, pcb_index=1)
            self.assertFalse(res_idx["multi_board"])
            self.assertEqual(res_idx["selected_pcb_index"], 1)
            self.assertEqual(res_idx["pcb_count"], 2)
            self.assertTrue(out_idx.is_file())

            # 3. Target specific board by pcb_title / filename stem
            out_title = td_path / "board_title.html"
            res_title = services.run_report(multi_dir, out=out_title, pcb_title="PCB2_UsbHub")
            self.assertFalse(res_title["multi_board"])
            self.assertEqual(res_title["selected_pcb_index"], 1)

            # 4. Invalid selector raises ValueError cleanly
            with self.assertRaises(ValueError):
                services.run_report(multi_dir, out=td_path / "bad.html", pcb_index=5)
            with self.assertRaises(ValueError):
                services.run_report(multi_dir, out=td_path / "bad2.html", pcb_title="NonExistentBoard")

            # 5. Multi-PCB before/after comparison (optimize only board 2 on an after copy)
            multi_after = td_path / "dual_board_after"
            shutil.copytree(multi_dir, multi_after)
            after_proj = load_eprj3_project(multi_after)
            optimize_silkscreen(after_proj.pcbs[1], dry_run=False, validate=False)

            out_cmp = td_path / "multi_compare.html"
            res_cmp = services.run_report(multi_dir, out=out_cmp, compare_after=multi_after)
            self.assertTrue(res_cmp["multi_board"])
            self.assertTrue(res_cmp["compare_mode"])
            self.assertEqual(res_cmp["boards"][0]["delta_metrics"]["silk_conflicts"], 0)
            self.assertLess(res_cmp["boards"][1]["delta_metrics"]["silk_conflicts"], 0)
            self.assertLess(res_cmp["delta_metrics"]["silk_conflicts"], 0)


if __name__ == "__main__":
    unittest.main()
