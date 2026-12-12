#!/usr/bin/env python3
"""Doc-claim gate: counts and over-claims in README/ACCEPTANCE/architecture
must match code facts and evidence level. PROGRESS is historical; only its
current-state header is checked."""
import pathlib, re, sys
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from layout_polish.mcp_server import TOOL_DEFINITIONS
from layout_polish.agent.llm_client import PRESET_COUNT
from layout_polish.bridge.lceda_cli import MIN_CLI_VERSION, VERIFIED_CLI_VERSIONS

def read(p): return (ROOT / p).read_text(encoding="utf-8")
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
print(f"check_docs OK: MCP={len(TOOL_DEFINITIONS)} presets={PRESET_COUNT}")
