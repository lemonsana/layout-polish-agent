"""Tests for `layout_polish.mcp_config` and `layout-polish mcp-config` CLI subcommand."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.cli import main as cli_main  # noqa: E402
from layout_polish.mcp_config import (  # noqa: E402
    SUPPORTED_CLIENTS,
    build_mcp_config,
    build_mcp_config_with_hints,
    render_codex_toml,
)


class TestMcpConfigGeneration(unittest.TestCase):
    def test_all_clients_emit_pasteable_mcp_servers_with_utf8_env(self) -> None:
        for client in SUPPORTED_CLIENTS:
            cfg = build_mcp_config(client=client)
            self.assertEqual(list(cfg.keys()), ["mcpServers"])
            self.assertIn("layout-polish", cfg["mcpServers"])
            entry = cfg["mcpServers"]["layout-polish"]
            self.assertEqual(entry["command"], sys.executable)
            self.assertEqual(entry["args"], ["-m", "layout_polish.cli", "mcp"])
            self.assertEqual(entry["env"]["PYTHONUTF8"], "1")
            self.assertEqual(Path(entry["env"]["PYTHONPATH"]).resolve(), SRC.resolve())

    def test_optional_overrides_framing_lceda_and_no_pythonpath(self) -> None:
        cfg = build_mcp_config(
            client="claude",
            python_bin="python3",
            server_name="jlc-pcb",
            include_pythonpath=False,
            lceda_bin=r"C:\EDA\lceda-pro.exe",
            framing="ndjson",
        )
        entry = cfg["mcpServers"]["jlc-pcb"]
        self.assertEqual(entry["command"], "python3")
        self.assertEqual(
            entry["args"],
            ["-m", "layout_polish.cli", "--lceda-bin", r"C:\EDA\lceda-pro.exe", "mcp", "--framing", "ndjson"],
        )
        # --lceda-bin must precede the `mcp` subcommand on layout_polish.cli
        self.assertLess(entry["args"].index("--lceda-bin"), entry["args"].index("mcp"))
        self.assertEqual(entry["env"], {"PYTHONUTF8": "1"})

        with self.assertRaises(ValueError):
            build_mcp_config(client="unknown-host")

    def test_hints_and_codex_toml_rendering(self) -> None:
        bundle = build_mcp_config_with_hints(client="codex")
        self.assertEqual(bundle["client"], "codex")
        self.assertIn("mcpServers", bundle)
        self.assertIn("SKILL.md", bundle["skill_paths"]["root_skill"])
        self.assertIn("skills", bundle["skill_paths"]["portable_skill"])
        self.assertIn("codex_toml", bundle)
        toml_text = bundle["codex_toml"]
        self.assertIn("[mcp_servers.layout-polish]", toml_text)
        self.assertIn('PYTHONUTF8 = "1"', toml_text)

        custom = build_mcp_config_with_hints(client="cursor", skill_path="custom/SKILL.md")
        self.assertEqual(Path(custom["skill_paths"]["selected"]), Path("custom/SKILL.md"))
        self.assertNotIn("codex_toml", custom)

        # Direct render_codex_toml helper smoke test
        cfg = build_mcp_config(client="codex", python_bin="python")
        rendered = render_codex_toml(cfg)
        self.assertIn('command = "python"', rendered)

    def test_cli_mcp_config_out_and_skill_path_and_live_boot(self) -> None:
        # 1. Pure output without --skill-path
        buf1 = io.StringIO()
        with redirect_stdout(buf1):
            rc1 = cli_main(["mcp-config", "--client", "cursor"])
        self.assertEqual(rc1, 0)
        data1 = json.loads(buf1.getvalue())
        self.assertEqual(list(data1.keys()), ["mcpServers"])
        self.assertEqual(data1["mcpServers"]["layout-polish"]["env"]["PYTHONUTF8"], "1")

        # 2. --skill-path with --out keeps --out pure while stdout carries hints
        with tempfile.TemporaryDirectory() as td:
            out_file = Path(td) / "codex_mcp.json"
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli_main(["mcp-config", "--client", "codex", "--skill-path", "--out", str(out_file)])
            self.assertEqual(rc2, 0)
            written = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertEqual(list(written.keys()), ["mcpServers"])
            stdout_bundle = json.loads(buf2.getvalue())
            self.assertEqual(stdout_bundle["client"], "codex")
            self.assertIn("skill_hint", stdout_bundle)
            self.assertIn("codex_toml", stdout_bundle)

        # 3. Generated config actually boots the stdio MCP server cleanly
        entry = data1["mcpServers"]["layout-polish"]
        sub_env = dict(os.environ)
        sub_env.update(entry["env"])
        stdin_bytes = (
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}})
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"})
            + "\n"
        ).encode("utf-8")
        proc = subprocess.run(
            [entry["command"], *entry["args"]],
            input=stdin_bytes,
            capture_output=True,
            env=sub_env,
            timeout=20,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        lines = [json.loads(line) for line in proc.stdout.decode("utf-8").splitlines() if line.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "layout-polish-mcp")
        self.assertEqual(lines[1]["result"], {})


if __name__ == "__main__":
    unittest.main()
