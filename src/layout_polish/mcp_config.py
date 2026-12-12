"""Export ready-to-paste MCP server configuration JSON for mainstream AI hosts."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

SUPPORTED_CLIENTS = ("claude", "codex", "cursor", "generic")
DEFAULT_SERVER_NAME = "layout-polish"

_CLIENT_METADATA: dict[str, dict[str, Any]] = {
    "claude": {
        "label": "Claude Code / Claude Desktop",
        "config_paths": [
            ".mcp.json（Claude Code 项目级）",
            r"%APPDATA%\Claude\claude_desktop_config.json（Claude Desktop Windows）",
            "~/Library/Application Support/Claude/claude_desktop_config.json（Claude Desktop macOS）",
        ],
        "skill_targets": [
            ".claude/skills/layout-polish/SKILL.md",
            "~/.claude/skills/layout-polish/SKILL.md",
        ],
    },
    "codex": {
        "label": "OpenAI Codex CLI / IDE",
        "config_paths": [
            "~/.codex/config.toml（Codex CLI 使用 [mcp_servers.layout-polish]）",
            "mcpServers JSON（支持 JSON 配置的 Codex / IDE 扩展宿主）",
        ],
        "skill_targets": [
            ".agents/skills/layout-polish/SKILL.md",
            "~/.codex/skills/layout-polish/SKILL.md",
        ],
    },
    "cursor": {
        "label": "Cursor IDE",
        "config_paths": [
            ".cursor/mcp.json（Cursor 项目级）",
            "~/.cursor/mcp.json（Cursor 全局）",
        ],
        "skill_targets": [
            ".cursor/skills/layout-polish/SKILL.md",
            "~/.cursor/skills/layout-polish/SKILL.md",
        ],
    },
    "generic": {
        "label": "Antigravity / DeepSeek Harness / OpenCode / 通用 MCP 宿主",
        "config_paths": [
            "宿主对应的 mcp_config.json / mcp.json（合并 mcpServers 对象即可）",
        ],
        "skill_targets": [
            "SKILL.md（仓库根目录）",
            "skills/layout-polish/SKILL.md（通用 Agent Skill 目录）",
        ],
    },
}


def resolve_repo_root() -> Path:
    """Return the repository root containing `src/layout_polish`."""
    return Path(__file__).resolve().parents[2]


def resolve_src_dir(repo_root: Path | None = None) -> Path | None:
    """Return `<repo>/src` when running from a source checkout, else ``None``."""
    root = repo_root if repo_root is not None else resolve_repo_root()
    src_dir = root / "src"
    if (src_dir / "layout_polish").is_dir():
        return src_dir
    return None


def resolve_skill_paths(
    custom_skill_path: str | None = None,
    *,
    repo_root: Path | None = None,
) -> dict[str, str]:
    """Resolve user-facing `SKILL.md` paths for MCP host mounting hints."""
    root = repo_root if repo_root is not None else resolve_repo_root()
    root_skill = root / "SKILL.md"
    portable_skill = root / "skills" / "layout-polish" / "SKILL.md"

    selected = ""
    if custom_skill_path and custom_skill_path != "AUTO":
        selected = str(Path(custom_skill_path))
    elif portable_skill.is_file():
        selected = str(portable_skill)
    else:
        selected = str(root_skill)

    return {
        "root_skill": str(root_skill),
        "portable_skill": str(portable_skill),
        "selected": selected,
    }


def _toml_quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def render_codex_toml(config: dict[str, Any], server_name: str = DEFAULT_SERVER_NAME) -> str:
    """Render a `[mcp_servers.<name>]` TOML snippet for Codex CLI `~/.codex/config.toml`."""
    entry = (config.get("mcpServers") or {}).get(server_name) or {}
    cmd = str(entry.get("command") or sys.executable)
    args = [str(a) for a in (entry.get("args") or [])]
    env = {str(k): str(v) for k, v in (entry.get("env") or {}).items()}

    lines = [
        f"[mcp_servers.{server_name}]",
        f"command = {_toml_quote(cmd)}",
        "args = [" + ", ".join(_toml_quote(a) for a in args) + "]",
    ]
    if env:
        lines.append("")
        lines.append(f"[mcp_servers.{server_name}.env]")
        for k, v in env.items():
            lines.append(f"{k} = {_toml_quote(v)}")
    return "\n".join(lines) + "\n"


def build_mcp_config(
    *,
    client: str = "generic",
    python_bin: str | None = None,
    server_name: str = DEFAULT_SERVER_NAME,
    include_pythonpath: bool = True,
    lceda_bin: str | None = None,
    framing: str = "auto",
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Build a directly pasteable ``{\"mcpServers\": ...}`` JSON dictionary.

    Always injects ``\"PYTHONUTF8\": \"1\"`` in ``env`` to prevent Windows GBK encoding
    issues with Chinese net/block names and JSON-RPC output.
    """
    norm_client = (client or "generic").strip().lower()
    if norm_client not in SUPPORTED_CLIENTS:
        allowed = ", ".join(SUPPORTED_CLIENTS)
        raise ValueError(f"不支持的宿主类型：{client!r}（可选：{allowed}）")

    norm_name = (server_name or DEFAULT_SERVER_NAME).strip()
    if not norm_name:
        raise ValueError("server_name 不能为空")

    args: list[str] = ["-m", "layout_polish.cli"]
    if lceda_bin and lceda_bin.strip():
        args.extend(["--lceda-bin", lceda_bin.strip()])
    args.append("mcp")
    if framing and framing != "auto":
        args.extend(["--framing", framing])

    env: dict[str, str] = {"PYTHONUTF8": "1"}
    if include_pythonpath:
        src_dir = resolve_src_dir(repo_root=repo_root)
        if src_dir is not None:
            env["PYTHONPATH"] = str(src_dir)

    return {
        "mcpServers": {
            norm_name: {
                "command": (python_bin or "").strip() or sys.executable,
                "args": args,
                "env": env,
            }
        }
    }


def build_mcp_config_with_hints(
    *,
    client: str = "generic",
    python_bin: str | None = None,
    server_name: str = DEFAULT_SERVER_NAME,
    include_pythonpath: bool = True,
    lceda_bin: str | None = None,
    framing: str = "auto",
    skill_path: str | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Build ``mcpServers`` JSON enriched with host config paths and Skill mounting hints."""
    norm_client = (client or "generic").strip().lower()
    config = build_mcp_config(
        client=norm_client,
        python_bin=python_bin,
        server_name=server_name,
        include_pythonpath=include_pythonpath,
        lceda_bin=lceda_bin,
        framing=framing,
        repo_root=repo_root,
    )
    meta = _CLIENT_METADATA[norm_client]
    skills = resolve_skill_paths(skill_path, repo_root=repo_root)
    payload: dict[str, Any] = {
        **config,
        "client": norm_client,
        "client_label": meta["label"],
        "config_paths": list(meta["config_paths"]),
        "skill_paths": skills,
        "skill_install_targets": list(meta["skill_targets"]),
        "skill_hint": (
            f"将 {skills['selected']} 挂载或复制到宿主 Skill 目录（例如 {meta['skill_targets'][0]}），"
            "配合本 MCP Server 即可在宿主订阅套餐下零额外 API Key 完成 M1-M5 体检、dry_run 预演与安全写回。"
        ),
    }
    if norm_client == "codex":
        payload["codex_toml"] = render_codex_toml(config, server_name=server_name)
    return payload


def add_mcp_config_arguments(parser: argparse.ArgumentParser) -> None:
    """Register CLI arguments for ``layout-polish mcp-config``."""
    parser.add_argument(
        "--client",
        choices=list(SUPPORTED_CLIENTS),
        default="generic",
        help="目标 AI 宿主类型（claude / codex / cursor / generic，默认 generic）",
    )
    parser.add_argument(
        "--python",
        dest="python_bin",
        default=None,
        help="可选：覆盖 MCP 启动命令中的 Python 可执行文件路径（默认当前 sys.executable）",
    )
    parser.add_argument(
        "--name",
        dest="server_name",
        default=DEFAULT_SERVER_NAME,
        help="可选：mcpServers 中的服务名（默认 layout-polish）",
    )
    parser.add_argument(
        "--framing",
        choices=["auto", "ndjson", "content-length"],
        default="auto",
        help="可选：写入启动参数的 stdio 帧格式（默认 auto）",
    )
    parser.add_argument(
        "--no-pythonpath",
        action="store_true",
        help="不自动注入仓库 src 目录到 env.PYTHONPATH（适合已 pip install -e . 的环境）",
    )
    parser.add_argument(
        "--skill-path",
        nargs="?",
        const="AUTO",
        default=None,
        help="输出配套 Agent Skill 路径与宿主挂载提示（可选传入自定义 SKILL.md 路径）",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="可选：将纯净 mcpServers JSON 写入目标配置文件路径",
    )


def run_mcp_config_command(args: argparse.Namespace) -> dict[str, Any]:
    """Execute ``layout-polish mcp-config`` and optionally write clean JSON to ``--out``."""
    lceda_bin = getattr(args, "lceda_bin", None)
    clean_config = build_mcp_config(
        client=args.client,
        python_bin=args.python_bin,
        server_name=args.server_name,
        include_pythonpath=not args.no_pythonpath,
        lceda_bin=lceda_bin,
        framing=args.framing,
    )
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(clean_config, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
    if args.skill_path is not None:
        return build_mcp_config_with_hints(
            client=args.client,
            python_bin=args.python_bin,
            server_name=args.server_name,
            include_pythonpath=not args.no_pythonpath,
            lceda_bin=lceda_bin,
            framing=args.framing,
            skill_path=args.skill_path,
        )
    return clean_config
