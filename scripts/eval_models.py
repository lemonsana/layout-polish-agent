"""Standalone multi-vendor LLM benchmark runner for LayoutPolish Agent (T6).

Usage:
    python scripts/eval_models.py
    python scripts/eval_models.py --vendors Google-Gemini,DeepSeek
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from layout_polish.agent.eval_matrix import add_eval_arguments, run_eval_from_args  # noqa: E402
from layout_polish.agent.llm_client import DEFAULT_VENDOR_PRESETS, load_local_env  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    load_local_env()
    parser = argparse.ArgumentParser(
        prog="eval_models.py",
        description="LayoutPolish Agent 多厂商大模型横向兼容评测脚本（同一版本 + 固定 3 套真实 .eprj3 工程）",
    )
    add_eval_arguments(parser)
    args = parser.parse_args(argv)
    try:
        rc, payload = run_eval_from_args(args, reproduce_command="python scripts/eval_models.py")
    except ValueError as exc:
        known = ", ".join(p.vendor for p in DEFAULT_VENDOR_PRESETS)
        print(json.dumps({"ok": False, "error": f"{exc}（可选：{known}）"}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return rc


if __name__ == "__main__":
    sys.exit(main())
