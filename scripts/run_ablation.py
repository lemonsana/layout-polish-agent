"""Run the G0 vs G2 ablation experiment from the command line."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from layout_polish.agent.ablation import (
    DEFAULT_ABLATION_LOG,
    DEFAULT_ABLATION_MD,
    run_ablation_suite,
)
from layout_polish.agent.eval_tasks import FIXED_SAMPLE_BOARDS
from layout_polish.agent.llm_client import (
    load_local_env,
    redact_secrets,
    resolve_endpoint,
    resolve_llm_endpoint,
)


def main(argv: list[str] | None = None) -> int:
    load_local_env()
    parser = argparse.ArgumentParser(description="运行 LayoutPolish G0（裸大模型）vs G2（引擎+护栏）定量消融实验")
    parser.add_argument("--vendor", default="llm", help="模型模式或预设名称（如 DeepSeek 或 llm，默认 llm）")
    parser.add_argument(
        "--boards",
        action="append",
        default=None,
        help="目标样本板卡名称（逗号分隔，默认 3 块固定实板）",
    )
    parser.add_argument("--timeout", type=int, default=60, help="单次请求超时时间（秒，默认 60）")
    parser.add_argument("--allow-cloud-egress", action="store_true",
                        help="显式授权把公开样本派生 payload 发送到非本地模型 endpoint（默认未确认则零请求拒绝）")
    parser.add_argument("--md-out", default=str(DEFAULT_ABLATION_MD), help="Markdown 消融报告输出路径")
    parser.add_argument("--log-out", default=str(DEFAULT_ABLATION_LOG), help="脱敏 JSON 日志输出路径")
    args = parser.parse_args(argv)

    if args.vendor.lower() == "llm":
        endpoint = resolve_llm_endpoint()
    else:
        endpoint = resolve_endpoint(args.vendor)
    if endpoint is None:
        print(json.dumps({"ok": False, "error": f"未知模型配置：{args.vendor}"}, ensure_ascii=False))
        return 2

    boards = (
        [b.strip() for raw in args.boards for b in raw.split(",") if b.strip()]
        if args.boards
        else list(FIXED_SAMPLE_BOARDS)
    )
    res = run_ablation_suite(
        endpoint,
        boards=boards,
        md_out=Path(args.md_out) if args.md_out else None,
        log_out=Path(args.log_out) if args.log_out else None,
        timeout=args.timeout,
        allow_cloud_egress=bool(args.allow_cloud_egress),
    )
    if not res.get("ok"):
        print(redact_secrets(json.dumps(
            {"ok": False, "error": res.get("error"),
             "egress_manifest": res.get("egress_manifest")},
            ensure_ascii=False, indent=2)))
        return 3
    summary = {
        "ok": True,
        "vendor": endpoint.vendor,
        "model": endpoint.model,
        "md_out": res["md_out"],
        "log_out": res["log_out"],
        "aggregate": res["log"]["aggregate"],
    }
    print(redact_secrets(json.dumps(summary, ensure_ascii=False, indent=2)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
