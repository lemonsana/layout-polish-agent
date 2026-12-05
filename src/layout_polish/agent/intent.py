"""Sidebar intent routing: slash commands, rule-based keywords and optional LLM parsing.

Per ADR-001 the LLM (when configured) only maps free text to one of the deterministic
engine commands below; every number shown to the user still comes from the engines.
"""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass, field
from typing import Any

from layout_polish.agent.llm_client import ModelEndpoint, call_chat_completion

# flag -> (python kwarg, type, constant value for boolean flags)
OptionSpec = dict[str, tuple[str, str, Any]]

COMMAND_SPECS: dict[str, dict[str, Any]] = {
    "audit": {
        "title": "一键体检",
        "slash": "一键体检",
        "tag": "全面",
        "description": "只读扫描丝印冲突、直角/锐角、去耦电容拓扑、差分对线长差与多地系统",
        "needs_project": True,
        "writes": False,
        "options": {
            "--max-decouple-mm": ("max_decouple_mm", "float", None),
            "--max-gnd-via-mm": ("max_gnd_via_mm", "float", None),
            "--max-skew-mm": ("max_skew_mm", "float", None),
            "--board-margin-mil": ("board_margin_mil", "float", None),
        },
    },
    "silkscreen": {
        "title": "丝印重排",
        "slash": "丝印重排",
        "tag": "丝印",
        "description": "全局无碰撞自动排版位号丝印，统一 0°/90° 朝向并安全写回",
        "needs_project": True,
        "writes": True,
        "options": {
            "--pad-margin-mil": ("pad_margin_mil", "float", None),
            "--via-margin-mil": ("via_margin_mil", "float", None),
            "--silk-margin-mil": ("silk_margin_mil", "float", None),
            "--board-margin-mil": ("board_margin_mil", "float", None),
            "--font-size-mil": ("target_font_size_mil", "float", None),
            "--stroke-width-mil": ("target_stroke_mil", "float", None),
            "--repack-all": ("repack_all", "flag", True),
            "--no-font-shrink": ("allow_adaptive_font_shrink", "flag", False),
            "--seed": ("seed", "int", None),
        },
    },
    "chamfer": {
        "title": "45° 倒角",
        "slash": "45°倒角",
        "tag": "走线",
        "description": "在碰撞预检安全区域把直角/锐角拐点自动倒成 45° 斜角并写回",
        "needs_project": True,
        "writes": True,
        "options": {
            "--chamfer-mil": ("chamfer_mil", "float", None),
            "--min-chamfer-mil": ("min_chamfer_mil", "float", None),
            "--min-clearance-mil": ("min_clearance_mil", "float", None),
            "--right-angle-only": ("include_acute", "flag", False),
        },
    },
    "validate": {
        "title": "格式校验",
        "slash": "格式校验",
        "tag": "校验",
        "description": "调用嘉立创官方校验工具检查工程文件完整性",
        "needs_project": True,
        "writes": False,
        "options": {},
    },
    "doctor": {
        "title": "连接诊断",
        "slash": "连接诊断",
        "tag": "工具",
        "description": "检测嘉立创 EDA 客户端连接状态、运行模式与活动工程",
        "needs_project": False,
        "writes": False,
        "options": {},
    },
    "projects": {
        "title": "工程列表",
        "slash": "工程列表",
        "tag": "工程",
        "description": "列出 EDA 已打开的本地工程、最近使用工程与内置示例",
        "needs_project": False,
        "writes": False,
        "options": {},
    },
    "help": {
        "title": "使用帮助",
        "slash": "帮助",
        "tag": "帮助",
        "description": "查看可用功能与交互说明",
        "needs_project": False,
        "writes": False,
        "options": {},
    },
}

COMMAND_ALIASES: dict[str, str] = {
    "一键体检": "audit",
    "体检": "audit",
    "检查": "audit",
    "丝印重排": "silkscreen",
    "丝印美化": "silkscreen",
    "丝印": "silkscreen",
    "45°倒角": "chamfer",
    "45度倒角": "chamfer",
    "倒角": "chamfer",
    "直角倒角": "chamfer",
    "格式校验": "validate",
    "校验": "validate",
    "连接诊断": "doctor",
    "诊断": "doctor",
    "工程列表": "projects",
    "工程": "projects",
    "使用帮助": "help",
    "帮助": "help",
}


@dataclass
class Intent:
    command: str | None
    options: dict[str, Any] = field(default_factory=dict)
    project_hint: str | None = None
    source: str = "rules"  # "slash" | "rules" | "llm"
    reply: str | None = None
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "command": self.command,
            "options": self.options,
            "project_hint": self.project_hint,
            "source": self.source,
            "errors": self.errors,
        }


def public_command_specs() -> list[dict[str, Any]]:
    """JSON-friendly command list for the sidebar autocomplete."""
    return [
        {
            "name": name,
            "title": spec["title"],
            "slash": spec["slash"],
            "tag": spec["tag"],
            "description": spec["description"],
            "needs_project": spec["needs_project"],
            "writes": spec["writes"],
            "flags": list(spec["options"].keys()),
        }
        for name, spec in COMMAND_SPECS.items()
    ]


def _coerce(flag: str, kind: str, raw: str) -> Any:
    try:
        return int(raw) if kind == "int" else float(raw)
    except ValueError as exc:
        raise ValueError(f"参数 {flag} 需要数字，收到 `{raw}`") from exc


def apply_flags(command: str, flags: dict[str, Any], errors: list[str]) -> dict[str, Any]:
    """Map CLI-style flags (`--max-skew-mm: 1.5`) to engine kwargs, collecting errors."""
    specs: OptionSpec = COMMAND_SPECS[command]["options"]
    out: dict[str, Any] = {}
    for flag, raw in flags.items():
        flag = flag if flag.startswith("--") else f"--{flag}"
        if flag not in specs:
            errors.append(f"/{command} 不支持参数 {flag}")
            continue
        key, kind, const = specs[flag]
        if kind == "flag":
            if raw in (False, "false", "0", 0):
                continue
            out[key] = const
        else:
            try:
                out[key] = _coerce(flag, kind, str(raw))
            except ValueError as exc:
                errors.append(str(exc))
    return out


def parse_slash_command(text: str) -> Intent:
    """Parse `/audit @board --max-skew-mm 1.5` style input."""
    try:
        tokens = [t.strip("\"'") for t in shlex.split(text.strip(), posix=False)]
    except ValueError:
        tokens = text.strip().split()
    raw_name = tokens[0][1:].strip() if tokens else ""
    name = COMMAND_ALIASES.get(raw_name, raw_name.lower())
    if name not in COMMAND_SPECS:
        return Intent(command=None, source="slash", errors=[f"未识别功能「/{raw_name}」，输入 /帮助 查看可用功能"])

    errors: list[str] = []
    specs: OptionSpec = COMMAND_SPECS[name]["options"]
    flags: dict[str, Any] = {}
    project_hint: str | None = None
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok.startswith("--"):
            kind = specs.get(tok, (None, "flag", None))[1]
            if kind == "flag":
                flags[tok] = True
            elif i + 1 < len(tokens):
                flags[tok] = tokens[i + 1]
                i += 1
            else:
                errors.append(f"参数 {tok} 缺少取值")
        elif tok.startswith("@"):
            project_hint = tok[1:]
        elif project_hint is None:
            project_hint = tok
        i += 1
    return Intent(command=name, options=apply_flags(name, flags, errors), project_hint=project_hint, source="slash", errors=errors)


_FIX_VERBS = r"(修|改|优化|处理|美化|重排|排版|整理|调整|摆|自动)"
_RULES: list[tuple[str, str]] = [
    ("help", r"(帮助|help|怎么用|能做什么|有哪些功能|命令列表)"),
    ("projects", r"(工程列表|有哪些工程|列出.*工程|切换工程)"),
    ("doctor", r"(doctor|连接状态|连上|客户端状态|运行模式|诊断.*(客户端|连接|EDA))"),
    ("validate", r"(校验|validate|格式检查|文件完整)"),
    ("chamfer", r"(倒角|chamfer|45\s*[°度]|(直角|锐角).*" + _FIX_VERBS + "|" + _FIX_VERBS + r".*(直角|锐角))"),
    ("silkscreen", r"((丝印|位号|板框|出框).*" + _FIX_VERBS + "|" + _FIX_VERBS + r".*(丝印|位号|板框|出框)|silkscreen)"),
    ("audit", r"(体检|检查|审查|audit|扫描|问题|DRC|去耦|差分|地平面|多地|丝印|板框|出框|直角|锐角|线长)"),
]


def route_by_rules(text: str) -> Intent:
    """Deterministic keyword router used offline / without an API key."""
    mention = re.search(r"@([^\s@]+)", text)
    hint = mention.group(1) if mention else None
    for command, pattern in _RULES:
        if re.search(pattern, text, flags=re.IGNORECASE):
            return Intent(command=command, project_hint=hint, source="rules")
    return Intent(command=None, project_hint=hint, source="rules")


def _llm_system_prompt() -> str:
    lines = [
        "你是嘉立创 EDA PCB 助手 LayoutPolish 的指令路由器。把用户的话映射为下列命令之一，只输出 JSON，不要输出其它文字。",
        "可用命令：",
    ]
    for name, spec in COMMAND_SPECS.items():
        flags = ", ".join(spec["options"].keys()) or "无"
        lines.append(f"- {name}: {spec['description']}（可选参数: {flags}）")
    lines += [
        '输出格式：{"command": "<命令名或 none>", "options": {"--参数": 值}, "reply": "一句简短中文回复"}',
        "布尔参数取值 true；数值参数只填数字（单位已包含在参数名中）。",
        "若用户只是闲聊或提问电子设计知识，command 填 none，并在 reply 中简洁回答（不得编造任何板子的检测数据）。",
    ]
    return "\n".join(lines)


def _extract_json(content: str) -> dict[str, Any]:
    match = re.search(r"\{.*\}", content, flags=re.DOTALL)
    if not match:
        raise ValueError("LLM 未返回 JSON")
    return json.loads(match.group(0))


def route_with_llm(text: str, endpoint: ModelEndpoint, timeout: int = 30) -> Intent:
    """Ask an OpenAI-compatible model to map free text onto a deterministic command."""
    res = call_chat_completion(endpoint, _llm_system_prompt(), text, temperature=0.0, timeout=timeout)
    data = _extract_json(str(res.get("content", "")))
    command = str(data.get("command") or "none").lower().lstrip("/")
    reply = data.get("reply") if isinstance(data.get("reply"), str) else None
    base = route_by_rules(text)  # reuse @mention extraction
    if command not in COMMAND_SPECS:
        return Intent(command=None, project_hint=base.project_hint, source="llm", reply=reply)
    errors: list[str] = []
    raw_opts = data.get("options") if isinstance(data.get("options"), dict) else {}
    options = apply_flags(command, raw_opts, errors)
    return Intent(command=command, options=options, project_hint=base.project_hint, source="llm", reply=reply, errors=errors)
