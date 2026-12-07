"""Multi-vendor OpenAI-compatible LLM benchmark runner, sanitizer & Markdown reporter (T6)."""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from layout_polish.agent.eval_tasks import FIXED_SAMPLE_BOARDS, EvalTaskCase, build_fixed_eval_suite
from layout_polish.agent.llm_client import (
    DEFAULT_VENDOR_PRESETS,
    ENV_LLM_API_KEY,
    ModelEndpoint,
    call_chat_completion,
    describe_endpoint_status,
    load_local_env,
    redact_secrets,
    resolve_endpoint,
    resolve_llm_endpoint,
    resolve_preset_endpoint_from_env,
)
from layout_polish.agent.semantic import extract_json_object
from layout_polish.parser.eprj3_loader import load_eprj3_project

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_MD_OUT = REPO_ROOT / "docs" / "benchmarks" / "multi_model_eval.md"
DEFAULT_LOG_OUT = REPO_ROOT / "docs" / "benchmarks" / "multi_model_eval_log.json"

ChatFn = Callable[[ModelEndpoint, str, str, float, int], dict[str, Any]]


def get_git_revision(repo_root: Path | None = None) -> dict[str, Any]:
    """Capture current Git commit and cleanliness without failing outside Git."""
    cwd = str(repo_root or REPO_ROOT)
    info: dict[str, Any] = {"commit_short": "unknown", "commit_full": "unknown", "branch": "unknown", "dirty": False}
    try:
        r1 = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=cwd, capture_output=True, text=True, timeout=5)
        if r1.returncode == 0:
            info["commit_short"] = r1.stdout.strip()
        r2 = subprocess.run(["git", "rev-parse", "HEAD"], cwd=cwd, capture_output=True, text=True, timeout=5)
        if r2.returncode == 0:
            info["commit_full"] = r2.stdout.strip()
        r3 = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd, capture_output=True, text=True, timeout=5)
        if r3.returncode == 0:
            info["branch"] = r3.stdout.strip()
        r4 = subprocess.run(["git", "status", "--porcelain"], cwd=cwd, capture_output=True, text=True, timeout=5)
        if r4.returncode == 0:
            info["dirty"] = bool(r4.stdout.strip())
    except Exception:
        pass
    return info


def collect_dataset_metadata(samples_dir: Path | None = None) -> list[dict[str, Any]]:
    """Collect deterministic fingerprints for the fixed 3 real `.eprj3` test boards."""
    sdir = samples_dir or (REPO_ROOT / "samples")
    rows: list[dict[str, Any]] = []
    for name in FIXED_SAMPLE_BOARDS:
        proj = load_eprj3_project(sdir / name)
        pcb = proj.pcbs[0]
        rows.append(
            {
                "board": name,
                "components": len(pcb.components),
                "tracks": len(pcb.tracks),
                "vias": len(pcb.vias),
                "pours": len(pcb.pours),
                "nets": len(pcb.nets),
                "has_schematic": proj.schematic is not None,
            }
        )
    return rows


def resolve_target_endpoints(
    vendors: Sequence[str] | None = None,
    *,
    all_presets: bool = False,
) -> list[ModelEndpoint]:
    """Resolve active OpenAI-compatible endpoint, explicit presets, or all presets from `.env`."""
    if all_presets:
        resolved_all: list[ModelEndpoint] = []
        seen_all: set[str] = set()
        for preset in DEFAULT_VENDOR_PRESETS:
            ep = resolve_preset_endpoint_from_env(preset.vendor) or preset
            key = f"{ep.vendor}:{ep.base_url}:{ep.model}"
            if key not in seen_all:
                seen_all.add(key)
                resolved_all.append(ep)
        return resolved_all

    if not vendors:
        return [resolve_llm_endpoint()]

    resolved: list[ModelEndpoint] = []
    seen: set[str] = set()
    for raw in vendors:
        name = raw.strip()
        if not name:
            continue
        if name.lower() == "llm":
            ep = resolve_llm_endpoint()
        else:
            ep = resolve_preset_endpoint_from_env(name)
            if ep is not None and not ep.api_key and not ep.is_local:
                # Fall back to standard resolve_endpoint when unified LLM_API_KEY is configured
                ep_std = resolve_endpoint(name)
                if ep_std is not None and ep_std.api_key:
                    ep = ep_std
            elif ep is None:
                ep = resolve_endpoint(name)
        if ep is None:
            known = ", ".join(["llm", *(p.vendor for p in DEFAULT_VENDOR_PRESETS)])
            raise ValueError(f"未知模型配置：{name}（支持：{known}）")
        key = f"{ep.vendor}:{ep.base_url}:{ep.model}"
        if key not in seen:
            seen.add(key)
            resolved.append(ep)
    return resolved


def _sanitize_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return redact_secrets(obj)
    if isinstance(obj, list):
        return [_sanitize_obj(x) for x in obj]
    if isinstance(obj, dict):
        sanitized: dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if any(sec in kl for sec in ("api_key", "authorization", "secret", "token")) and "env" not in kl and "tokens" not in kl:
                sanitized[str(k)] = "[REDACTED]"
            else:
                sanitized[str(k)] = _sanitize_obj(v)
        return sanitized
    return obj


def _evaluate_single_vendor(
    ep: ModelEndpoint,
    cases: list[EvalTaskCase],
    *,
    timeout: int,
    probe_local: bool,
    force_ready: bool,
    chat_fn: ChatFn,
) -> dict[str, Any]:
    status_info = describe_endpoint_status(ep, probe_local=probe_local and not force_ready)
    is_ready = force_ready or bool(status_info["ready"])

    if not is_ready:
        skip_status = "SKIPPED_LOCAL_UNAVAILABLE" if status_info["is_local"] else "SKIPPED_UNCONFIGURED"
        return {
            "vendor": ep.vendor,
            "model": ep.model,
            "base_url": redact_secrets(ep.base_url),
            "api_key_env": ENV_LLM_API_KEY,
            "is_local": ep.is_local,
            "status": skip_status,
            "pending_env": status_info["pending_env"],
            "reason": redact_secrets(status_info["reason"]),
            "tasks_passed": 0,
            "tasks_total": len(cases),
            "schema_pass_rate": 0.0,
            "avg_key_hit_rate": 0.0,
            "anti_hallucination_rate": 0.0,
            "avg_latency_ms": 0,
            "total_latency_ms": 0,
            "task_results": [],
        }

    task_results: list[dict[str, Any]] = []
    for case in cases:
        t0 = time.perf_counter()
        raw_content = ""
        usage: Any = None
        err_msg = ""
        parsed: dict[str, Any] | None = None
        try:
            res = chat_fn(ep, case.system_prompt, case.user_prompt, 0.05, timeout)
            latency_ms = round((time.perf_counter() - t0) * 1000)
            raw_content = str(res.get("content") or "")
            usage = res.get("usage")
            parsed = extract_json_object(raw_content)
            outcome = case.validate(parsed, raw_content)
        except Exception as exc:
            latency_ms = round((time.perf_counter() - t0) * 1000)
            err_msg = redact_secrets(str(exc))
            outcome = case.validate(None, "")
            outcome.summary = f"请求异常：{err_msg[:120]}"

        task_results.append(
            {
                "task_id": case.task_id,
                "category": case.category,
                "board": case.board_name,
                "title": case.title,
                "expected_summary": case.expected_summary,
                "latency_ms": latency_ms,
                "error": err_msg or None,
                "usage": _sanitize_obj(usage) if usage is not None else None,
                "validation": outcome.to_dict(),
                "raw_excerpt": redact_secrets(raw_content.strip()[:500]),
                "parsed_json": _sanitize_obj(parsed) if parsed is not None else None,
            }
        )

    total = len(task_results)
    passed_cnt = sum(1 for r in task_results if r["validation"]["passed"])
    schema_cnt = sum(1 for r in task_results if r["validation"]["schema_valid"])
    anti_cnt = sum(1 for r in task_results if r["validation"]["anti_hallucination_ok"])
    avg_hit = sum(float(r["validation"]["key_hit_rate"]) for r in task_results) / total if total else 0.0
    total_ms = sum(int(r["latency_ms"]) for r in task_results)
    avg_ms = round(total_ms / total) if total else 0

    if passed_cnt == total and total > 0:
        overall = "PASS"
    elif passed_cnt > 0:
        overall = "PARTIAL"
    else:
        overall = "FAIL"

    return {
        "vendor": ep.vendor,
        "model": ep.model,
        "base_url": redact_secrets(ep.base_url),
        "api_key_env": ENV_LLM_API_KEY,
        "is_local": ep.is_local,
        "status": overall,
        "pending_env": "",
        "reason": "live evaluated",
        "tasks_passed": passed_cnt,
        "tasks_total": total,
        "schema_pass_rate": round(schema_cnt / total, 4) if total else 0.0,
        "avg_key_hit_rate": round(avg_hit, 4),
        "anti_hallucination_rate": round(anti_cnt / total, 4) if total else 0.0,
        "avg_latency_ms": avg_ms,
        "total_latency_ms": total_ms,
        "task_results": task_results,
    }


def render_markdown_report(log: dict[str, Any]) -> str:
    """Render a clean Markdown horizontal comparison matrix from sanitized ``log``."""
    git_info = log.get("git") or {}
    commit_txt = f"`{git_info.get('commit_short', 'unknown')}`"
    if git_info.get("dirty"):
        commit_txt += " (working tree modified)"
    summary = log.get("summary") or {}
    lines: list[str] = [
        "# 多厂商大模型横向兼容评测报告（T6 · Multi-Model Evaluation Matrix）",
        "",
        "> **零密钥脱敏保证**：本报告与同目录脱敏 JSON 日志均经过 `redact_secrets()` 全量清洗，仅记录模型名称、脱敏输出摘要、确定性校验指标与待配环境变量名，绝不包含任何 API Key、Token 或认证请求头。",
        "",
        "## 1. 评测基线与固定测试集",
        "",
        f"- **评测时间（UTC）**：`{log.get('generated_at_utc', '')}`",
        f"- **Git 基线版本**：{commit_txt}（分支 `{git_info.get('branch', 'main')}`）",
        f"- **评测模式**：`{log.get('mode', 'live')}`",
        f"- **复现命令**：`{log.get('reproduce_command', 'python scripts/eval_models.py')}`",
        f"- **实测统计**：覆盖 **{summary.get('total_vendors', 0)}** 家 OpenAI 兼容厂商预设；"
        f"本机实测 **{summary.get('tested_vendors', 0)}** 家（全过 PASS **{summary.get('passed_vendors', 0)}** 家、"
        f"部分通过 PARTIAL **{summary.get('partial_vendors', 0)}** 家；其余 **{summary.get('skipped_vendors', 0)}** 家未配 Key 或本地服务未启动，已标出待配环境变量）。",
        "",
        "### 固定 3 套 `.eprj3` 真实工程测试集",
        "",
        "| 工程名 | 器件数 | 走线数 | 过孔数 | 铺铜数 | 网络数 | 原理图 `.esch2` |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for ds in log.get("dataset") or []:
        lines.append(
            f"| `{ds['board']}` | {ds['components']} | {ds['tracks']} | {ds['vias']} | {ds['pours']} | {ds['nets']} | {'✅' if ds['has_schematic'] else '❌'} |"
        )

    lines.extend(
        [
            "",
            "## 2. 多厂商横向兼容对比矩阵（同一版本 · 同一 Prompt · 同一测试集）",
            "",
            "| 厂商 | 模型 | 环境变量 / 状态说明 | 评测状态 | 通过用例 | Schema 合法率 | 关键字段命中率 | 防幻觉通过率 | 平均耗时 |",
            "| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
        ]
    )

    status_badge = {
        "PASS": "✅ PASS",
        "PARTIAL": "🟡 PARTIAL",
        "FAIL": "❌ FAIL",
        "SKIPPED_UNCONFIGURED": "⚪ 待配 Key",
        "SKIPPED_LOCAL_UNAVAILABLE": "⚪ 待启本地服务",
    }
    for vr in log.get("vendors") or []:
        badge = status_badge.get(vr["status"], vr["status"])
        if vr["status"].startswith("SKIPPED"):
            env_col = f"待配 `{vr['pending_env'] or vr['api_key_env']}`"
            pass_col = f"— / {vr['tasks_total']}"
            schema_col = hit_col = anti_col = lat_col = "—"
        else:
            env_col = "本地服务已连通" if vr.get("is_local") else f"`{vr['api_key_env']}` 已就绪"
            pass_col = f"**{vr['tasks_passed']} / {vr['tasks_total']}**"
            schema_col = f"{vr['schema_pass_rate']:.0%}"
            hit_col = f"{vr['avg_key_hit_rate']:.1%}"
            anti_col = f"{vr['anti_hallucination_rate']:.0%}"
            lat_col = f"{vr['avg_latency_ms']} ms"
        lines.append(
            f"| **{vr['vendor']}** | `{vr['model']}` | {env_col} | {badge} | {pass_col} | {schema_col} | {hit_col} | {anti_col} | {lat_col} |"
        )

    tested = [vr for vr in (log.get("vendors") or []) if not vr["status"].startswith("SKIPPED")]
    if tested:
        lines.extend(["", "## 3. 已实测厂商逐任务明细", ""])
        for vr in tested:
            lines.extend(
                [
                    f"### {vr['vendor']}（`{vr['model']}` · `{vr['status']}` · 总耗时 {vr['total_latency_ms']} ms）",
                    "",
                    "| 用例 ID | 工程 | 预期核心指标 | 实测校验摘要 | Schema | 命中率 | 防幻觉 | 耗时 | 结果 |",
                    "| :--- | :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: |",
                ]
            )
            for tr in vr.get("task_results") or []:
                val = tr["validation"]
                res_txt = "✅" if val["passed"] else "❌"
                lines.append(
                    f"| `{tr['task_id']}` | `{tr['board']}` | {tr['expected_summary']} | {val['summary']} | "
                    f"{'✅' if val['schema_valid'] else '❌'} | {val['key_hit_rate']:.0%} | "
                    f"{'✅' if val['anti_hallucination_ok'] else '❌'} | {tr['latency_ms']} ms | {res_txt} |"
                )
            lines.append("")

    skipped = [vr for vr in (log.get("vendors") or []) if vr["status"].startswith("SKIPPED")]
    if skipped:
        lines.extend(["## 4. 待配环境变量清单（复测即可补全 ≥8~10 家矩阵）", ""])
        for vr in skipped:
            lines.append(f"- **{vr['vendor']}**（默认模型 `{vr['model']}`，`{vr['base_url']}`）：{vr['pending_env'] or vr['api_key_env']}")
        lines.append("")

    lines.extend(
        [
            "## 5. 一键补跑命令清单（OpenRouter / SiliconFlow / 免费本地 Ollama）",
            "",
            "未配置的海外与国内多厂商可通过 **OpenRouter 单 Key** 或 **SiliconFlow 国内聚合 Key** 一键刷齐 ≥8~10 个模型，所有命令均自动脱敏输出：",
            "",
            "```powershell",
            "# 1) 全量多厂商预设重跑（读取 .env 中已配厂商 Key + 自动探测本地 Ollama/vLLM）",
            '$env:PYTHONPATH = "src"; python scripts/eval_models.py --all-presets --timeout 45',
            "",
            "# 2) OpenRouter 单 Key 跨厂商横向评测（Claude / GPT-4o / Gemini / Llama / Qwen）",
            '$env:LLM_BASE_URL = "https://openrouter.ai/api/v1"; $env:LLM_API_KEY = "<YOUR_OPENROUTER_KEY>"',
            'foreach ($m in @("anthropic/claude-3.5-sonnet","openai/gpt-4o-mini","google/gemini-2.5-flash","meta-llama/llama-3.3-70b-instruct","qwen/qwen-2.5-72b-instruct")) {',
            '  $env:LLM_MODEL = $m; python scripts/eval_models.py --timeout 60',
            "}",
            "",
            "# 3) SiliconFlow 硅基流动国内直连（免费/高性价比 Qwen / DeepSeek / GLM）",
            '$env:LLM_BASE_URL = "https://api.siliconflow.cn/v1"; $env:LLM_API_KEY = "<YOUR_SILICONFLOW_KEY>"; $env:LLM_MODEL = "Qwen/Qwen2.5-72B-Instruct"',
            "python scripts/eval_models.py --timeout 60",
            "",
            "# 4) 本地零密钥 Ollama（示例拉取 qwen2.5:14b 后直接评测）",
            "ollama pull qwen2.5:14b",
            '$env:LLM_BASE_URL = "http://127.0.0.1:11434/v1"; $env:LLM_MODEL = "qwen2.5:14b"; python scripts/eval_models.py --timeout 60',
            "```",
            "",
        ]
    )

    return "\n".join(lines).rstrip() + "\n"


def run_multi_model_eval(
    *,
    vendors: Sequence[str] | None = None,
    all_presets: bool = False,
    task_filter: set[str] | None = None,
    samples_dir: Path | None = None,
    timeout: int = 45,
    md_out: Path | None = DEFAULT_MD_OUT,
    log_out: Path | None = DEFAULT_LOG_OUT,
    probe_local: bool = True,
    mock_all: bool = False,
    chat_fn: ChatFn | None = None,
    reproduce_command: str = "python scripts/eval_models.py",
) -> dict[str, Any]:
    """Run the T6 multi-vendor evaluation suite and optionally persist Markdown + JSON logs."""
    load_local_env()
    endpoints = resolve_target_endpoints(vendors, all_presets=all_presets)
    sdir = samples_dir or (REPO_ROOT / "samples")
    cases = build_fixed_eval_suite(sdir, task_filter=task_filter)
    dataset_meta = collect_dataset_metadata(sdir)
    git_info = get_git_revision(REPO_ROOT)

    effective_chat: ChatFn = chat_fn or (lambda ep, sp, up, temp, to: call_chat_completion(ep, sp, up, temperature=temp, timeout=to))
    vendor_reports = [
        _evaluate_single_vendor(
            ep,
            cases,
            timeout=timeout,
            probe_local=probe_local,
            force_ready=mock_all,
            chat_fn=effective_chat,
        )
        for ep in endpoints
    ]

    tested_cnt = sum(1 for v in vendor_reports if not v["status"].startswith("SKIPPED"))
    passed_cnt = sum(1 for v in vendor_reports if v["status"] == "PASS")
    partial_cnt = sum(1 for v in vendor_reports if v["status"] == "PARTIAL")
    skipped_cnt = sum(1 for v in vendor_reports if v["status"].startswith("SKIPPED"))

    log_payload: dict[str, Any] = {
        "schema_version": "t6-eval-v1",
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "mode": "mock" if mock_all else "live",
        "git": git_info,
        "reproduce_command": reproduce_command,
        "dataset": dataset_meta,
        "task_definitions": [
            {
                "task_id": c.task_id,
                "category": c.category,
                "board": c.board_name,
                "title": c.title,
                "expected_summary": c.expected_summary,
            }
            for c in cases
        ],
        "summary": {
            "total_vendors": len(vendor_reports),
            "tested_vendors": tested_cnt,
            "passed_vendors": passed_cnt,
            "partial_vendors": partial_cnt,
            "skipped_vendors": skipped_cnt,
            "tasks_per_vendor": len(cases),
        },
        "vendors": vendor_reports,
    }
    sanitized_log: dict[str, Any] = _sanitize_obj(log_payload)
    md_text = redact_secrets(render_markdown_report(sanitized_log))

    if log_out is not None:
        log_path = Path(log_out)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(json.dumps(sanitized_log, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    if md_out is not None:
        md_path = Path(md_out)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(md_text, encoding="utf-8", newline="\n")

    return {
        "ok": True,
        "md_out": str(md_out) if md_out is not None else None,
        "log_out": str(log_out) if log_out is not None else None,
        "markdown": md_text,
        "log": sanitized_log,
    }


def add_eval_arguments(parser: Any) -> None:
    """Register shared CLI arguments for `scripts/eval_models.py` and `layout-polish eval-models`."""
    parser.add_argument(
        "--vendors",
        action="append",
        default=None,
        help="可选：限定测评预设名称（默认使用当前 .env 中的 LLM_BASE_URL / LLM_MODEL / LLM_API_KEY）",
    )
    parser.add_argument(
        "--tasks",
        action="append",
        default=None,
        help="可选：限定任务 ID 或分类（如 M1_PIN_LABELS,M4_DIFF_PAIR,M5_DOMAINS,M3_M5_REMEDIATION）",
    )
    parser.add_argument("--samples-dir", default=None, help="固定 .eprj3 测试集目录（默认 samples/）")
    parser.add_argument("--timeout", type=int, default=45, help="单次模型请求超时时间（秒，默认 45）")
    parser.add_argument("--md-out", default=str(DEFAULT_MD_OUT), help="Markdown 横评报告输出路径")
    parser.add_argument("--log-out", default=str(DEFAULT_LOG_OUT), help="零密钥脱敏 JSON 日志输出路径")
    parser.add_argument("--no-local-probe", action="store_true", help="跳过本地 Ollama 服务预探测")
    parser.add_argument("--all-presets", action="store_true", help="遍历全部预设厂商，按 .env 对应厂商 Key 或本地探测实测并记录未配置项")
    parser.add_argument("--require-live", action="store_true", help="若没有任何实测通过的厂商则返回非零退出码")


def run_eval_from_args(args: Any, *, reproduce_command: str) -> tuple[int, dict[str, Any]]:
    """Execute evaluation from parsed argparse namespace and return `(exit_code, json_summary)`."""
    vendors: list[str] | None = None
    if args.vendors:
        vendors = [v.strip() for raw in args.vendors for v in raw.split(",") if v.strip()]
    task_filter: set[str] | None = None
    if args.tasks:
        task_filter = {t.strip() for raw in args.tasks for t in raw.split(",") if t.strip()}

    samples_dir = Path(args.samples_dir) if args.samples_dir else None
    res = run_multi_model_eval(
        vendors=vendors,
        all_presets=bool(getattr(args, "all_presets", False)),
        task_filter=task_filter,
        samples_dir=samples_dir,
        timeout=args.timeout,
        md_out=Path(args.md_out) if args.md_out else None,
        log_out=Path(args.log_out) if args.log_out else None,
        probe_local=not args.no_local_probe,
        reproduce_command=reproduce_command,
    )
    log = res["log"]
    compact_vendors = [
        {
            "vendor": v["vendor"],
            "model": v["model"],
            "status": v["status"],
            "tasks_passed": v["tasks_passed"],
            "tasks_total": v["tasks_total"],
            "schema_pass_rate": v["schema_pass_rate"],
            "avg_key_hit_rate": v["avg_key_hit_rate"],
            "anti_hallucination_rate": v["anti_hallucination_rate"],
            "avg_latency_ms": v["avg_latency_ms"],
            "pending_env": v["pending_env"],
        }
        for v in log["vendors"]
    ]
    payload = {
        "ok": True,
        "git": log["git"],
        "md_out": res["md_out"],
        "log_out": res["log_out"],
        "summary": log["summary"],
        "vendors": compact_vendors,
    }
    rc = 0
    if args.require_live and int(log["summary"].get("passed_vendors") or 0) == 0:
        rc = 1
    return rc, payload

