"""Bridge intent routing: slash commands, rule-based keywords, and optional LLM parsing.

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
from layout_polish.agent.semantic import extract_json_object

# flag -> (python kwarg, type, constant value for boolean flags)
OptionSpec = dict[str, tuple[str, str, Any]]

COMMAND_SPECS: dict[str, dict[str, Any]] = {
    "audit": {
        "title": "一键体检",
        "slash": "一键体检",
        "tag": "全面",
        "description": "只读扫描 M1-M5（丝印冲突、直角/锐角、去耦拓扑、.esch2/AI 隐式差分对与电源地回流跨分割）",
        "needs_project": True,
        "writes": False,
        "options": {
            "--max-decouple-mm": ("max_decouple_mm", "float", None),
            "--max-gnd-via-mm": ("max_gnd_via_mm", "float", None),
            "--max-skew-mm": ("max_skew_mm", "float", None),
            "--board-margin-mil": ("board_margin_mil", "float", None),
            "--vendor": ("vendor", "str", None),
            "--modules": ("modules", "list_str", None),
        },
    },
    "findings": {
        "title": "问题清单",
        "slash": "问题清单",
        "tag": "选择",
        "description": "列出全部 M1-M5 检查结果，每条带稳定 finding_id（只读，供选择性修复挑选）",
        "needs_project": True,
        "writes": False,
        "options": {
            "--max-decouple-mm": ("max_decouple_mm", "float", None),
            "--max-gnd-via-mm": ("max_gnd_via_mm", "float", None),
            "--max-skew-mm": ("max_skew_mm", "float", None),
            "--board-margin-mil": ("board_margin_mil", "float", None),
            "--modules": ("modules", "list_str", None),
        },
    },
    "selective-fix": {
        "title": "选择性修复",
        "slash": "选择性修复",
        "tag": "修复",
        "description": "只修复用户选中的 finding_id，未选中对象绝不修改；执行前重读预检，逐项验证并报告",
        "needs_project": True,
        "writes": True,
        "options": {
            "--finding-ids": ("finding_ids", "list_str", None),
            "--all-fixable": ("select_all_fixable", "flag", True),
            "--skip": ("skip_ids", "list_str", None),
            "--request-id": ("request_id", "str", None),
            "--cancel-after": ("cancel_after", "int", None),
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
        "description": "全局无碰撞自动排版位号丝印，贴近器件并统一朝向，消除压焊盘/互叠/出板框并安全写回",
        "needs_project": True,
        "writes": True,
        "options": {
            "--pad-margin-mil": ("pad_margin_mil", "float", None),
            "--silk-margin-mil": ("silk_margin_mil", "float", None),
            "--board-margin-mil": ("board_margin_mil", "float", None),
            "--font-size-mil": ("target_font_size_mil", "float", None),
            "--stroke-width-mil": ("target_stroke_mil", "float", None),
            "--preferred-angle-deg": ("preferred_angle_deg", "float", None),
            "--repack-all": ("repack_all", "flag", True),
            "--no-font-shrink": ("allow_adaptive_font_shrink", "flag", False),
            "--seed": ("seed", "int", None),
        },
    },
    "pin-labels": {
        "title": "排针标脚",
        "slash": "排针标脚",
        "tag": "标脚",
        "description": "结合 .esch2 原理图与 AI 语义自动生成排针/接口功能丝印（GND/3V3/SCL/SDA/SWD）并安全写回",
        "needs_project": True,
        "writes": True,
        "options": {
            "--vendor": ("vendor", "str", None),
            "--designators": ("designators", "list_str", None),
            "--font-size-mil": ("font_size_mil", "float", None),
            "--min-font-size-mil": ("min_font_size_mil", "float", None),
            "--stroke-width-mil": ("stroke_width_mil", "float", None),
            "--pad-margin-mil": ("pad_margin_mil", "float", None),
            "--silk-margin-mil": ("silk_margin_mil", "float", None),
            "--board-margin-mil": ("board_margin_mil", "float", None),
            "--no-skip-existing": ("skip_existing", "flag", False),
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
    "gnd-vias": {
        "title": "补地过孔",
        "slash": "补地过孔",
        "tag": "过孔",
        "description": "针对 M3/M5 远地过孔电容与电源模块，在多层碰撞预检安全区自动补打就近 GND 过孔与扇出短线并写回",
        "needs_project": True,
        "writes": True,
        "options": {
            "--max-gnd-via-mm": ("max_gnd_via_mm", "float", None),
            "--max-offset-mm": ("max_offset_mm", "float", None),
            "--via-diameter-mil": ("via_diameter_mil", "float", None),
            "--hole-diameter-mil": ("hole_diameter_mil", "float", None),
            "--min-clearance-mil": ("min_clearance_mil", "float", None),
            "--board-margin-mil": ("board_margin_mil", "float", None),
        },
    },
    "report": {
        "title": "红线报告",
        "slash": "红线报告",
        "tag": "报告",
        "description": "生成零依赖 SVG/HTML 交互式红线诊断与整改前后对比报告",
        "needs_project": True,
        "writes": False,
        "options": {
            "--out": ("out", "str", None),
            "--compare-after": ("compare_after", "str", None),
            "--pcb-index": ("pcb_index", "int", None),
            "--pcb-title": ("pcb_title", "str", None),
            "--all-boards": ("all_boards", "flag", True),
            "--max-decouple-mm": ("max_decouple_mm", "float", None),
            "--max-gnd-via-mm": ("max_gnd_via_mm", "float", None),
            "--max-skew-mm": ("max_skew_mm", "float", None),
            "--board-margin-mil": ("board_margin_mil", "float", None),
            "--vendor": ("vendor", "str", None),
            "--open-browser": ("open_browser", "flag", True),
        },
    },
    "advise": {
        "title": "改板建议",
        "slash": "改板建议",
        "tag": "建议",
        "description": "结合真实 M2-M5 体检数据与大模型生成逐引脚/逐网络中文改板建议",
        "needs_project": True,
        "writes": False,
        "options": {
            "--focus": ("focus", "str", None),
            "--vendor": ("vendor", "str", None),
            "--max-decouple-mm": ("max_decouple_mm", "float", None),
            "--max-gnd-via-mm": ("max_gnd_via_mm", "float", None),
            "--max-skew-mm": ("max_skew_mm", "float", None),
            "--board-margin-mil": ("board_margin_mil", "float", None),
            "--context-packet": ("context_packet", "flag", True),
            "--max-chars": ("max_chars", "int", None),
        },
    },
    "eval-models": {
        "title": "模型横评",
        "slash": "模型横评",
        "tag": "评测",
        "description": "查看或复跑 T6 12 家 OpenAI 兼容大模型横向兼容评测矩阵",
        "needs_project": False,
        "writes": False,
        "options": {
            "--vendors": ("vendors", "list_str", None),
            "--tasks": ("tasks", "list_str", None),
            "--refresh": ("refresh", "flag", True),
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
    "问题清单": "findings",
    "选择性修复": "selective-fix",
    "只修选中": "selective-fix",
    "丝印重排": "silkscreen",
    "丝印美化": "silkscreen",
    "丝印": "silkscreen",
    "排针标脚": "pin-labels",
    "接口标脚": "pin-labels",
    "标脚": "pin-labels",
    "pinlabels": "pin-labels",
    "pin_labels": "pin-labels",
    "45°倒角": "chamfer",
    "45度倒角": "chamfer",
    "倒角": "chamfer",
    "直角倒角": "chamfer",
    "补地过孔": "gnd-vias",
    "补打地过孔": "gnd-vias",
    "补过孔": "gnd-vias",
    "地过孔": "gnd-vias",
    "打地孔": "gnd-vias",
    "gnd_vias": "gnd-vias",
    "gndvias": "gnd-vias",
    "红线报告": "report",
    "对比报告": "report",
    "生成报告": "report",
    "报告": "report",
    "改板建议": "advise",
    "整改建议": "advise",
    "整改方案": "advise",
    "建议": "advise",
    "模型横评": "eval-models",
    "大模型横评": "eval-models",
    "横评": "eval-models",
    "eval_models": "eval-models",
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
    """JSON-friendly command list for UI autocomplete."""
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


def _coerce(flag: str, kind: str, raw: Any) -> Any:
    if kind == "str":
        val = str(raw).strip()
        if not val:
            raise ValueError(f"参数 {flag} 不能为空")
        return val
    if kind == "list_str":
        if isinstance(raw, list):
            items = [str(x).strip() for x in raw if str(x).strip()]
        else:
            items = [x.strip() for x in str(raw).split(",") if x.strip()]
        if not items:
            raise ValueError(f"参数 {flag} 至少需要一项取值")
        return items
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
                out[key] = _coerce(flag, kind, raw)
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
    name = COMMAND_ALIASES.get(raw_name, COMMAND_ALIASES.get(raw_name.lower(), raw_name.lower()))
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
    return Intent(
        command=name,
        options=apply_flags(name, flags, errors),
        project_hint=project_hint,
        source="slash",
        errors=errors,
    )


_FIX_VERBS = r"(修|改|优化|处理|美化|重排|排版|整理|调整|摆|自动)"
_RULES: list[tuple[str, str]] = [
    ("help", r"(帮助|help|怎么用|能做什么|有哪些功能|命令列表)"),
    ("projects", r"(工程列表|有哪些工程|列出.*工程|切换工程)"),
    ("doctor", r"(doctor|连接状态|连上|客户端状态|运行模式|诊断.*(客户端|连接|EDA))"),
    ("validate", r"(校验|validate|格式检查|文件完整)"),
    ("eval-models", r"(横评|多模型|大模型.*(评测|对比)|eval[-_ ]?models|12\s*家.*模型)"),
    ("report", r"(红线.*报告|对比.*报告|可视化.*报告|生成.*报告|导出.*报告|svg.*报告|html.*报告|\breport\b)"),
    ("advise", r"(整改.*(方案|建议)|改板.*(方案|建议)|如何(改|修|调|优化).*(去耦|电容|差分|等长|地平面|多地|回流|电源|跨分割|混排)|\badvise\b)"),
    ("pin-labels", r"(标脚|pin[-_\s]?labels?|排针.*(丝印|功能|标注)|接口.*(丝印|功能|标注)|功能丝印)"),
    ("gnd-vias", r"(gnd[-_\s]?vias?|(补打?|加|打|放|添|生成).*(地过孔|GND\s*过孔|地孔|过孔)|(地过孔|GND\s*过孔).*(补|打|修|改|优化|自动))"),
    ("chamfer", r"(倒角|chamfer|45\s*[°度]|(直角|锐角).*" + _FIX_VERBS + "|" + _FIX_VERBS + r".*(直角|锐角))"),
    ("silkscreen", r"((丝印|位号|板框|出框).*" + _FIX_VERBS + "|" + _FIX_VERBS + r".*(丝印|位号|板框|出框)|silkscreen)"),
    ("audit", r"(体检|检查|审查|audit|扫描|问题|DRC|去耦|差分|地平面|多地|电源模块|回流|跨分割|混排|丝印|板框|出框|直角|锐角|线长)"),
]


def _infer_advise_focus(text: str) -> str:
    upper = text.upper()
    if "M5" in upper or re.search(r"(地平面|多地|回流|跨分割|混排|电源模块|DCDC|LDO)", text, re.I):
        return "M5"
    if "M4" in upper or re.search(r"(差分|等长|skew)", text, re.I):
        return "M4"
    if "M2" in upper or re.search(r"(直角|锐角|酸角|倒角)", text, re.I):
        return "M2"
    return "M3"


def route_by_rules(text: str) -> Intent:
    """Deterministic keyword router used offline / without an API key."""
    mention = re.search(r"@([^\s@]+)", text)
    hint = mention.group(1) if mention else None
    for command, pattern in _RULES:
        if re.search(pattern, text, flags=re.IGNORECASE):
            options: dict[str, Any] = {}
            if command == "advise":
                options["focus"] = _infer_advise_focus(text)
            elif command == "eval-models" and re.search(r"(复跑|重跑|运行|实测|刷新|测试)", text, re.I):
                options["refresh"] = True
            return Intent(command=command, options=options, project_hint=hint, source="rules")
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
        "布尔参数取值 true；数值参数只填数字（单位已包含在参数名中）；--focus 可取 M2/M3/M4/M5。",
        "若用户只是闲聊或提问电子设计知识，command 填 none，并在 reply 中简洁回答（不得编造任何板子的检测数据）。",
    ]
    return "\n".join(lines)


def _extract_json(content: str) -> dict[str, Any]:
    parsed = extract_json_object(content)
    if parsed is not None:
        return parsed
    match = re.search(r"\{.*\}", content, flags=re.DOTALL)
    if not match:
        raise ValueError("LLM 未返回 JSON")
    return json.loads(match.group(0))


def route_with_llm(text: str, endpoint: ModelEndpoint, timeout: int = 30) -> Intent:
    """Ask an OpenAI-compatible model to map free text onto a deterministic command."""
    res = call_chat_completion(endpoint, _llm_system_prompt(), text, temperature=0.0, timeout=timeout)
    data = _extract_json(str(res.get("content", "")))
    raw_cmd = str(data.get("command") or "none").strip().lower().lstrip("/")
    command = COMMAND_ALIASES.get(raw_cmd, raw_cmd)
    reply = data.get("reply") if isinstance(data.get("reply"), str) else None
    base = route_by_rules(text)  # reuse @mention extraction
    if command not in COMMAND_SPECS:
        return Intent(command=None, project_hint=base.project_hint, source="llm", reply=reply)
    errors: list[str] = []
    raw_opts = data.get("options") if isinstance(data.get("options"), dict) else {}
    options = apply_flags(command, raw_opts, errors)
    return Intent(command=command, options=options, project_hint=base.project_hint, source="llm", reply=reply, errors=errors)


# ---------------------------------------------------------------------------
# Multi-step Agent workflow planning (backward-compatible extension)
# ---------------------------------------------------------------------------

WORKFLOW_PRESETS: dict[str, list[str]] = {
    "full_polish": ["audit", "silkscreen", "pin-labels", "chamfer", "report"],
    "polish_silkscreen": ["audit", "silkscreen", "pin-labels", "report"],
    "audit_report": ["audit", "report"],
    "audit_advise": ["audit", "advise"],
    "polish_validate": ["audit", "silkscreen", "pin-labels", "chamfer", "validate"],
}

_ONE_CLICK_POLISH_RE = re.compile(
    r"(一键美化|一键优化|全流程.*?(美化|优化|处理|出板)|全面(美化|优化)|一条龙|"
    r"full[-_\s]?polish|polish[-_\s]?all|auto[-_\s]?polish)",
    re.I,
)
_NO_REPORT_RE = re.compile(r"(不要|不用|不生成|跳过|免)\s*(对比)?\s*报告", re.I)
_COMPARE_HINT_RE = re.compile(r"(对比|前后|compare|diff)", re.I)
_ARROW_SPLIT_RE = re.compile(r"\s*(?:->|→|=>)\s*")

_PIPELINE_STAGE_PATTERNS: list[tuple[str, re.Pattern[str], bool]] = [
    ("pin-labels", re.compile(r"(排针[^\n，。,；;]{0,8}(?:丝印|标脚|功能|标注)|接口[^\n，。,；;]{0,8}(?:丝印|标脚|功能|标注)|功能丝印|标脚|pin[-_\s]?labels?)", re.I), True),
    ("advise", re.compile(r"(整改(?:方案|建议)|改板(?:方案|建议)|\badvise\b)", re.I), True),
    ("validate", re.compile(r"(格式校验|格式检查|校验格式|校验|\bvalidate\b)", re.I), True),
    ("report", re.compile(r"(对比[^\n，。,；;]{0,4}报告|红线[^\n，。,；;]{0,4}报告|可视化[^\n，。,；;]{0,4}报告|(?:生成|出|导出)[^\n，。,；;]{0,6}报告|svg[^\n，。,；;]{0,6}报告|html[^\n，。,；;]{0,6}报告|\breport\b)", re.I), True),
    ("chamfer", re.compile(r"(45\s*[°度]\s*倒角|倒角|\bchamfer\b|(?:修|改|优化|处理)[^\n，。,；;]{0,6}(?:直角|锐角)|(?:直角|锐角)[^\n，。,；;]{0,6}(?:修|改|优化|处理))", re.I), False),
    ("silkscreen", re.compile(r"(丝印(?:重排|美化|排版|优化|整理)|位号(?:重排|美化|排版|优化)|(?:重排|美化|排版|整理|优化|处理)[^\n，。,；;]{0,6}(?:丝印|位号|板框)|\bsilkscreen\b)", re.I), False),
    ("audit", re.compile(r"(一键体检|全面体检|体检|审查|扫描|\baudit\b|检查)", re.I), False),
    ("doctor", re.compile(r"(连接诊断|客户端状态|\bdoctor\b)", re.I), False),
]


@dataclass
class WorkflowStep:
    command: str
    options: dict[str, Any] = field(default_factory=dict)
    dry_run: bool | None = None
    label: str = ""
    compare_with_initial: bool = False

    def __post_init__(self) -> None:
        if not self.label and self.command in COMMAND_SPECS:
            self.label = str(COMMAND_SPECS[self.command]["title"])

    def to_dict(self) -> dict[str, Any]:
        return {
            "command": self.command,
            "label": self.label,
            "options": dict(self.options),
            "dry_run": self.dry_run,
            "compare_with_initial": self.compare_with_initial,
        }


@dataclass
class WorkflowPlan:
    steps: list[WorkflowStep] = field(default_factory=list)
    project_hint: str | None = None
    source: str = "rules"  # "slash" | "rules" | "llm" | "preset"
    preset: str | None = None
    summary: str = ""
    reply: str | None = None
    errors: list[str] = field(default_factory=list)

    @property
    def is_multi_step(self) -> bool:
        return len(self.steps) > 1

    @property
    def writes(self) -> bool:
        return any(bool(COMMAND_SPECS.get(s.command, {}).get("writes")) for s in self.steps)

    @property
    def commands(self) -> list[str]:
        return [s.command for s in self.steps]

    def to_dict(self) -> dict[str, Any]:
        return {
            "steps": [s.to_dict() for s in self.steps],
            "commands": self.commands,
            "is_multi_step": self.is_multi_step,
            "writes": self.writes,
            "project_hint": self.project_hint,
            "source": self.source,
            "preset": self.preset,
            "summary": self.summary,
            "reply": self.reply,
            "errors": list(self.errors),
        }


def _normalize_command_name(raw: str) -> str:
    cleaned = raw.strip().lstrip("/")
    return COMMAND_ALIASES.get(cleaned, COMMAND_ALIASES.get(cleaned.lower(), cleaned.lower()))


def _build_steps(
    commands: list[str],
    *,
    text: str = "",
    step_options: dict[str, dict[str, Any]] | None = None,
    force_compare: bool = False,
) -> list[WorkflowStep]:
    opts_map = step_options or {}
    has_write = False
    steps: list[WorkflowStep] = []
    for cmd in commands:
        if cmd not in COMMAND_SPECS:
            continue
        opts = dict(opts_map.get(cmd, {}))
        if cmd == "advise" and "focus" not in opts and text:
            opts["focus"] = _infer_advise_focus(text)
        cmp_init = False
        if cmd == "report" and (force_compare or has_write or bool(_COMPARE_HINT_RE.search(text))):
            cmp_init = True
        if COMMAND_SPECS[cmd].get("writes"):
            has_write = True
        steps.append(WorkflowStep(command=cmd, options=opts, compare_with_initial=cmp_init))
    return steps


def _plan_summary(steps: list[WorkflowStep]) -> str:
    return " -> ".join(s.command for s in steps)


def _extract_project_hint(text: str) -> str | None:
    mention = re.search(r"@([^\s@]+)", text)
    return mention.group(1) if mention else None


def _parse_slash_pipeline(text: str) -> WorkflowPlan | None:
    stripped = text.strip()
    if not stripped.startswith("/"):
        return None
    if _ARROW_SPLIT_RE.search(stripped):
        return None  # handled by arrow parser
    try:
        tokens = [t.strip("\"'") for t in shlex.split(stripped, posix=False)]
    except ValueError:
        tokens = stripped.split()
    if not tokens:
        return None
    head = tokens[0][1:].strip().lower()
    if head not in ("pipeline", "workflow", "一键美化", "全流程", "polish"):
        return None

    hint: str | None = None
    explicit_cmds: list[str] = []
    preset: str | None = None
    errors: list[str] = []
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok.startswith("@"):
            hint = tok[1:]
        elif tok in ("--steps", "--pipeline") and i + 1 < len(tokens):
            for part in tokens[i + 1].split(","):
                cmd = _normalize_command_name(part)
                if cmd in COMMAND_SPECS:
                    explicit_cmds.append(cmd)
                elif part.strip():
                    errors.append(f"未知工作流步骤：{part.strip()}")
            i += 1
        elif tok == "--preset" and i + 1 < len(tokens):
            pname = tokens[i + 1].strip().lower()
            if pname in WORKFLOW_PRESETS:
                preset = pname
                explicit_cmds = list(WORKFLOW_PRESETS[pname])
            else:
                errors.append(f"未知预设工作流：{pname}")
            i += 1
        elif tok.startswith("--"):
            errors.append(f"/{head} 不支持参数 {tok}")
        else:
            cand = _normalize_command_name(tok)
            if cand in COMMAND_SPECS:
                explicit_cmds.append(cand)
            elif tok.lower() in WORKFLOW_PRESETS:
                preset = tok.lower()
                explicit_cmds = list(WORKFLOW_PRESETS[preset])
            elif hint is None:
                hint = tok
        i += 1

    if not explicit_cmds and not errors:
        preset = "full_polish"
        explicit_cmds = list(WORKFLOW_PRESETS["full_polish"])
    steps = _build_steps(explicit_cmds, text=stripped, force_compare=(preset == "full_polish"))
    return WorkflowPlan(
        steps=steps,
        project_hint=hint,
        source="slash",
        preset=preset,
        summary=_plan_summary(steps),
        errors=errors,
    )


def plan_workflow_by_rules(text: str) -> WorkflowPlan:
    """Plan a single- or multi-step deterministic workflow from slash or natural-language input."""
    stripped = text.strip()
    hint = _extract_project_hint(stripped)

    # 1. Explicit arrow sequence: `audit -> silkscreen -> pin-labels -> chamfer -> report`
    if _ARROW_SPLIT_RE.search(stripped):
        segments = [seg.strip() for seg in _ARROW_SPLIT_RE.split(stripped) if seg.strip()]
        if len(segments) >= 2:
            steps: list[WorkflowStep] = []
            errors: list[str] = []
            has_write = False
            for seg in segments:
                seg_clean = re.sub(r"@[^\s@]+", "", seg).strip()
                if seg_clean.startswith("/"):
                    it = parse_slash_command(seg_clean)
                    errors.extend(it.errors)
                    cmd, opts = it.command, it.options
                else:
                    direct = _normalize_command_name(seg_clean)
                    if direct in COMMAND_SPECS:
                        cmd, opts = direct, {}
                    else:
                        it = route_by_rules(seg_clean)
                        cmd, opts = it.command, it.options
                if cmd is None:
                    errors.append(f"未识别步骤：{seg}")
                    continue
                if steps and steps[-1].command == cmd:
                    continue
                cmp_init = cmd == "report" and (has_write or bool(_COMPARE_HINT_RE.search(seg_clean)))
                if COMMAND_SPECS[cmd].get("writes"):
                    has_write = True
                steps.append(WorkflowStep(command=cmd, options=opts, compare_with_initial=cmp_init))
            if steps:
                return WorkflowPlan(
                    steps=steps,
                    project_hint=hint,
                    source="slash" if stripped.startswith("/") else "rules",
                    summary=_plan_summary(steps),
                    errors=errors,
                )

    # 2. Slash pipeline or standard single slash command
    if stripped.startswith("/"):
        slash_plan = _parse_slash_pipeline(stripped)
        if slash_plan is not None:
            return slash_plan
        it = parse_slash_command(stripped)
        steps = [WorkflowStep(command=it.command, options=it.options)] if it.command else []
        return WorkflowPlan(
            steps=steps,
            project_hint=it.project_hint,
            source="slash",
            summary=_plan_summary(steps),
            errors=list(it.errors),
        )

    # 3. One-click full-polish macro (`一键美化并出对比报告`, `全流程优化`, etc.)
    if _ONE_CLICK_POLISH_RE.search(stripped):
        cmds = ["audit", "silkscreen", "pin-labels", "chamfer"]
        if re.search(r"(校验|validate)", stripped, re.I):
            cmds.append("validate")
        if re.search(r"(整改建议|改板建议|建议|advise)", stripped, re.I):
            cmds.append("advise")
        if not _NO_REPORT_RE.search(stripped):
            cmds.append("report")
        steps = _build_steps(cmds, text=stripped, force_compare=True)
        return WorkflowPlan(
            steps=steps,
            project_hint=hint,
            source="preset",
            preset="full_polish",
            summary=_plan_summary(steps),
        )

    # 4. Multi-stage natural language extraction (preserves clause order, avoids cross-stage false hits)
    masked = re.sub(r"@[^\s@]+", " ", stripped)
    matched: list[tuple[int, str]] = []
    for cmd, pattern, should_mask in _PIPELINE_STAGE_PATTERNS:
        m = pattern.search(masked)
        if m is not None:
            matched.append((m.start(), cmd))
            if should_mask:
                masked = masked[: m.start()] + (" " * (m.end() - m.start())) + masked[m.end() :]

    if len(matched) >= 2:
        matched.sort(key=lambda pair: pair[0])
        ordered_cmds: list[str] = []
        for _pos, cmd in matched:
            if cmd not in ordered_cmds:
                ordered_cmds.append(cmd)
        steps = _build_steps(ordered_cmds, text=stripped)
        return WorkflowPlan(
            steps=steps,
            project_hint=hint,
            source="rules",
            summary=_plan_summary(steps),
        )

    # 5. Fallback to backward-compatible single-command router
    single = route_by_rules(stripped)
    if single.command is not None:
        step = WorkflowStep(
            command=single.command,
            options=dict(single.options),
            compare_with_initial=(single.command == "report" and bool(_COMPARE_HINT_RE.search(stripped))),
        )
        return WorkflowPlan(
            steps=[step],
            project_hint=single.project_hint,
            source="rules",
            summary=_plan_summary([step]),
        )
    return WorkflowPlan(steps=[], project_hint=single.project_hint, source="rules")


def _llm_workflow_system_prompt() -> str:
    lines = [
        "你是嘉立创 EDA PCB 助手 LayoutPolish 的多步工作流规划器。将用户意图规划为 1 个或多个确定性引擎步骤，只输出 JSON。",
        "可用命令：",
    ]
    for name, spec in COMMAND_SPECS.items():
        flags = ", ".join(spec["options"].keys()) or "无"
        lines.append(f"- {name}: {spec['description']}（可选参数: {flags}）")
    lines += [
        '输出格式：{"steps": [{"command": "<命令名>", "options": {"--参数": 值}, "compare_with_initial": false}], "reply": "一句简短中文回复"}',
        "如果是一键美化并出对比报告，推荐规划 audit -> silkscreen -> pin-labels -> chamfer -> report（report 的 compare_with_initial 设为 true）。",
        "若只是闲聊或电子设计提问，steps 返回空列表 [] 并在 reply 中简洁回答，不得编造任何板子数据。",
    ]
    return "\n".join(lines)


def plan_workflow_with_llm(text: str, endpoint: ModelEndpoint, timeout: int = 30) -> WorkflowPlan:
    """Use an OpenAI-compatible model to plan a validated single- or multi-step workflow."""
    res = call_chat_completion(endpoint, _llm_workflow_system_prompt(), text, temperature=0.0, timeout=timeout)
    data = _extract_json(str(res.get("content", "")))
    reply = data.get("reply") if isinstance(data.get("reply"), str) else None
    hint = _extract_project_hint(text)
    errors: list[str] = []

    raw_steps = data.get("steps")
    if not isinstance(raw_steps, list):
        raw_cmd = data.get("command")
        raw_steps = [{"command": raw_cmd, "options": data.get("options") or {}}] if raw_cmd else []

    steps: list[WorkflowStep] = []
    has_write = False
    for item in raw_steps:
        if isinstance(item, str):
            item = {"command": item, "options": {}}
        if not isinstance(item, dict):
            continue
        cmd = _normalize_command_name(str(item.get("command") or ""))
        if cmd not in COMMAND_SPECS:
            if cmd and cmd != "none":
                errors.append(f"LLM 返回未知步骤：{cmd}")
            continue
        raw_opts = item.get("options") if isinstance(item.get("options"), dict) else {}
        opts = apply_flags(cmd, raw_opts, errors)
        cmp_init = bool(item.get("compare_with_initial", False))
        if cmd == "report" and has_write and "compare_after" not in opts:
            cmp_init = True
        if COMMAND_SPECS[cmd].get("writes"):
            has_write = True
        steps.append(WorkflowStep(command=cmd, options=opts, compare_with_initial=cmp_init))

    return WorkflowPlan(
        steps=steps,
        project_hint=hint,
        source="llm",
        summary=_plan_summary(steps),
        reply=reply,
        errors=errors,
    )


def plan_workflow(
    text: str,
    *,
    endpoint: ModelEndpoint | None = None,
    timeout: int = 30,
) -> WorkflowPlan:
    """Unified workflow planner: slash commands stay deterministic, free text optionally uses LLM."""
    if text.strip().startswith("/") or endpoint is None:
        return plan_workflow_by_rules(text)
    try:
        plan = plan_workflow_with_llm(text, endpoint, timeout=timeout)
        if plan.steps or plan.reply:
            return plan
    except Exception as exc:
        fallback = plan_workflow_by_rules(text)
        fallback.errors.append(f"大模型规划失败，已回退规则引擎：{exc}")
        return fallback
    return plan_workflow_by_rules(text)
