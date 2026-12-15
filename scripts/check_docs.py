#!/usr/bin/env python3
"""Doc-claim gate: counts and over-claims in README/ACCEPTANCE/architecture
must match code facts and evidence level. PROGRESS is historical; only its
current-state header is checked.

Counts (MCP tools, model presets, Python modules, static test functions) are
generated into the README ``DOC-COUNTS`` block. Run with ``--update`` after an
intentional count change; CI always runs the read-only check."""
import ast
import pathlib
import re
import sys
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from layout_polish.mcp_server import TOOL_DEFINITIONS
from layout_polish.agent.llm_client import PRESET_COUNT
from layout_polish.bridge.lceda_cli import MIN_CLI_VERSION, VERIFIED_CLI_VERSIONS

DOC_COUNTS_BEGIN = "<!-- DOC-COUNTS:BEGIN -->"
DOC_COUNTS_END = "<!-- DOC-COUNTS:END -->"


def read(p):
    return (ROOT / p).read_text(encoding="utf-8")


def _python_module_count() -> int:
    root = ROOT / "src" / "layout_polish"
    return sum(1 for path in root.rglob("*.py") if "__pycache__" not in path.parts)


def _test_function_count() -> int:
    count = 0
    for path in sorted((ROOT / "tests").glob("test_*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue
        count += sum(
            1
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name.startswith("test_")
        )
    return count


def _doc_counts_block() -> str:
    lines = [
        DOC_COUNTS_BEGIN,
        "| 指标 | 数值 | 计算来源 |",
        "| :--- | ---: | :--- |",
        f"| MCP 工具 | {len(TOOL_DEFINITIONS)} | `mcp_server.TOOL_DEFINITIONS` |",
        f"| 模型预设 | {PRESET_COUNT} | `agent.llm_client.PRESET_COUNT` |",
        f"| Python 源码模块 | {_python_module_count()} | `src/layout_polish/**/*.py` |",
        f"| 测试函数（静态） | {_test_function_count()} | `tests/test_*.py` 中 `test_*` 函数 |",
        DOC_COUNTS_END,
    ]
    return "\n".join(lines)


def _replace_block(readme_text: str, block: str) -> str:
    pattern = re.compile(
        re.escape(DOC_COUNTS_BEGIN) + r".*?" + re.escape(DOC_COUNTS_END),
        re.DOTALL,
    )
    if pattern.search(readme_text):
        return pattern.sub(lambda _m: block, readme_text, count=1)
    return readme_text.rstrip() + "\n\n## 自动校验的计数\n\n" + block + "\n"


if "--update" in sys.argv:
    current = read("README.md")
    (ROOT / "README.md").write_text(
        _replace_block(current, _doc_counts_block()),
        encoding="utf-8",
        newline="\n",
    )

errors = []
readme, acc, arch, prog = read("README.md"), read("ACCEPTANCE.md"), read("docs/architecture.md"), read("docs/PROGRESS.md")
claims = read("docs/CLAIMS.md")

for name, text in [("README", readme), ("ACCEPTANCE", acc), ("architecture", arch)]:
    if "12 家" in text or "12家" in text:
        errors.append(f"{name}: stale preset count 12 (code has {PRESET_COUNT})")
    if f"{PRESET_COUNT} 家" not in text:
        errors.append(f"{name}: missing preset count {PRESET_COUNT} 家")
for name, text in [("README", readme), ("ACCEPTANCE", acc)]:
    if "全部经真机" in text: errors.append(f"{name}: over-claim 全部经真机")
    for pat in [r"检出率 100%", r"识别率 100%", r"100% 准确", r"准确率 ≥95%（(?!目标)"]:
        if re.search(pat, text): errors.append(f"{name}: unscoped percentage claim /{pat}/")
if f"{len(TOOL_DEFINITIONS)} 工具" not in readme and f"{len(TOOL_DEFINITIONS)} 个 MCP" not in readme:
    errors.append("README: MCP tool count mismatch")
if "16 工具" in readme: errors.append("README: stale 16 工具")
if "20 个 MCP" in readme or "20 工具" in readme:
    errors.append("README: stale 20 MCP tool count")
if "951 tests" in readme:
    errors.append("README: stale 951 tests count")
expected_block = _doc_counts_block()
if DOC_COUNTS_BEGIN not in readme:
    errors.append("README: missing DOC-COUNTS block (run check_docs.py --update)")
elif expected_block not in readme:
    errors.append("README: DOC-COUNTS block out of date (run check_docs.py --update)")
for v in VERIFIED_CLI_VERSIONS:
    if "V" + ".".join(map(str, v)) not in readme:
        errors.append(f"README: verified CLI version {v} missing")
if "声称最低 V" + ".".join(map(str, MIN_CLI_VERSION)) not in readme:
    errors.append("README: claimed-minimum wording missing")
if "离线首跑" not in readme or "无人工" not in readme:
    errors.append("README: 6/8-layer evidence tier wording missing")
if "逐层比对" in readme: errors.append("README: 标准叠层逐层比对 over-claim")
if "当前状态（2026-12-11" not in prog or "已被核实更正" not in prog:
    errors.append("PROGRESS: current-state header / historical correction missing")
for token in ["未实现", "未录制", "离线首跑", "evidence/manifest.json"]:
    if token not in claims: errors.append(f"CLAIMS: missing {token}")
# Verification-level registry: module-level L0-L4 evidence ceiling.
# It must exist, be linked from CLAIMS + README, define every level, keep
# the no-accuracy / no-EM-claim boundary wording, and carry a real table.
reg_path = ROOT / "docs/VERIFICATION-LEVELS.md"
if not reg_path.exists():
    errors.append("missing file docs/VERIFICATION-LEVELS.md")
else:
    reg = reg_path.read_text(encoding="utf-8")
    if "VERIFICATION-LEVELS.md" not in claims:
        errors.append("CLAIMS: missing link VERIFICATION-LEVELS.md")
    if "docs/VERIFICATION-LEVELS.md" not in readme:
        errors.append("README: missing link docs/VERIFICATION-LEVELS.md")
    for lvl in ["L0", "L1", "L2", "L3", "L4"]:
        if f"**{lvl}**" not in reg:
            errors.append(f"VERIFICATION-LEVELS: level {lvl} definition missing")
    for token in ["证据上限", "无人工真值", "不作电磁兼容"]:
        if token not in reg:
            errors.append(f"VERIFICATION-LEVELS: missing boundary wording {token}")
    level_rows = [ln for ln in reg.splitlines()
                  if ln.startswith("|") and re.search(r"\bL[0-4]\b", ln)]
    if len(level_rows) < 30:
        errors.append(f"VERIFICATION-LEVELS: only {len(level_rows)} level rows (<30)")
    for pat in [r"检出率 100%", r"100% 准确", r"已通过电磁", r"电气安全已验证"]:
        if re.search(pat, reg):
            errors.append(f"VERIFICATION-LEVELS: over-claim /{pat}/")
for link in ["docs/CLAIMS.md", "evidence/README.md", "docs/PRIVACY.md", "docs/UPGRADE.md"]:
    if link not in readme: errors.append(f"README: missing link {link}")
    if not (ROOT / link).exists(): errors.append(f"missing file {link}")
if errors:
    print("check_docs FAILED:"); [print(" -", e) for e in errors]; sys.exit(1)
print(
    f"check_docs OK: MCP={len(TOOL_DEFINITIONS)} presets={PRESET_COUNT} "
    f"modules={_python_module_count()} tests={_test_function_count()}"
)
