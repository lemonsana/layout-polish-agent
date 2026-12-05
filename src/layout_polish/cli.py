"""CLI entry point for LayoutPolish Agent."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from layout_polish import services
from layout_polish.agent.llm_client import (
    DEFAULT_VENDOR_PRESETS,
    RECOMMENDED_VENDOR,
    load_local_env,
    resolve_endpoint,
    test_endpoint,
)
from layout_polish.agent.recommender import generate_focused_advice
from layout_polish.parser.epro2_unpacker import unpack_epro2_to_eprj3


def _emit(payload: dict[str, Any], out: str | None = None) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if out:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_text(text + "\n", encoding="utf-8", newline="\n")
    print(text)


def cmd_doctor(args: argparse.Namespace) -> int:
    out = services.run_doctor(lceda_bin=args.lceda_bin)
    ok = bool(out.pop("ok"))
    _emit(out)
    return 0 if ok else 1


def cmd_unpack(args: argparse.Namespace) -> int:
    manifest = unpack_epro2_to_eprj3(
        epro2_path=args.epro2,
        output_dir=args.output,
        project_name=args.name,
        sanitize=not args.no_sanitize,
    )
    _emit({"ok": True, "manifest": str(manifest)})
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    out = services.run_validate(args.project, lceda_bin=args.lceda_bin)
    _emit(out)
    return 0 if out["all_ok"] else 1


def cmd_audit(args: argparse.Namespace) -> int:
    try:
        report = services.build_audit_report(
            args.project,
            max_decouple_mm=args.max_decouple_mm,
            max_gnd_via_mm=args.max_gnd_via_mm,
            max_skew_mm=args.max_skew_mm,
            board_margin_mil=args.board_margin_mil,
            vendor=args.vendor,
            timeout=args.timeout,
        )
    except ValueError as exc:
        known = ", ".join(p.vendor for p in DEFAULT_VENDOR_PRESETS)
        _emit({"ok": False, "error": f"{exc}（可选：rules, {known}）"})
        return 1
    _emit(report, args.out)
    return 0


def cmd_chamfer(args: argparse.Namespace) -> int:
    payload = services.run_chamfer(
        args.project,
        lceda_bin=args.lceda_bin,
        chamfer_mil=args.chamfer_mil,
        min_chamfer_mil=args.min_chamfer_mil,
        min_clearance_mil=args.min_clearance_mil,
        include_acute=not args.right_angle_only,
        dry_run=args.dry_run,
        validate=not args.no_validate,
        backup_dir=args.backup_dir,
    )
    _emit(payload, args.out)
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    try:
        payload = services.run_report(
            args.project,
            out=args.out,
            compare_after=args.compare_after,
            max_decouple_mm=args.max_decouple_mm,
            max_gnd_via_mm=args.max_gnd_via_mm,
            max_skew_mm=args.max_skew_mm,
            board_margin_mil=args.board_margin_mil,
            vendor=args.vendor,
            timeout=args.timeout,
        )
    except ValueError as exc:
        known = ", ".join(p.vendor for p in DEFAULT_VENDOR_PRESETS)
        _emit({"ok": False, "error": f"{exc}（可选：rules, {known}）"})
        return 1
    _emit(payload)
    return 0


def cmd_silkscreen(args: argparse.Namespace) -> int:
    payload = services.run_silkscreen(
        args.project,
        lceda_bin=args.lceda_bin,
        pad_margin_mil=args.pad_margin_mil,
        via_margin_mil=args.via_margin_mil,
        silk_margin_mil=args.silk_margin_mil,
        board_margin_mil=args.board_margin_mil,
        min_font_size_mil=args.min_font_size_mil,
        min_stroke_mil=args.min_stroke_mil,
        target_font_size_mil=args.font_size_mil,
        target_stroke_mil=args.stroke_width_mil,
        allow_adaptive_font_shrink=not args.no_font_shrink,
        seed=args.seed,
        repack_all=args.repack_all,
        dry_run=args.dry_run,
        validate=not args.no_validate,
        backup_dir=args.backup_dir,
    )
    _emit(payload, args.out)
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    try:
        payload = services.run_report(
            args.project,
            out=args.out,
            compare_after=args.compare_after,
            max_decouple_mm=args.max_decouple_mm,
            max_gnd_via_mm=args.max_gnd_via_mm,
            max_skew_mm=args.max_skew_mm,
            board_margin_mil=args.board_margin_mil,
            vendor=args.vendor,
            timeout=args.timeout,
        )
    except ValueError as exc:
        known = ", ".join(p.vendor for p in DEFAULT_VENDOR_PRESETS)
        _emit({"ok": False, "error": f"{exc}（可选：rules, {known}）"})
        return 1
    _emit(payload)
    return 0


def cmd_pin_labels(args: argparse.Namespace) -> int:
    designators: list[str] | None = None
    if args.designators:
        designators = [item.strip() for raw in args.designators for item in raw.split(",") if item.strip()]
    try:
        payload = services.run_pin_labels(
            args.project,
            vendor=args.vendor,
            designators=designators,
            lceda_bin=args.lceda_bin,
            font_size_mil=args.font_size_mil,
            min_font_size_mil=args.min_font_size_mil,
            stroke_width_mil=args.stroke_width_mil,
            pad_margin_mil=args.pad_margin_mil,
            via_margin_mil=args.via_margin_mil,
            silk_margin_mil=args.silk_margin_mil,
            board_margin_mil=args.board_margin_mil,
            skip_existing=not args.no_skip_existing,
            timeout=args.timeout,
            dry_run=args.dry_run,
            validate=not args.no_validate,
            backup_dir=args.backup_dir,
        )
    except ValueError as exc:
        known = ", ".join(p.vendor for p in DEFAULT_VENDOR_PRESETS)
        _emit({"ok": False, "error": f"{exc}（可选：rules, {known}）"})
        return 1
    _emit(payload, args.out)
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    try:
        payload = services.run_report(
            args.project,
            out=args.out,
            compare_after=args.compare_after,
            max_decouple_mm=args.max_decouple_mm,
            max_gnd_via_mm=args.max_gnd_via_mm,
            max_skew_mm=args.max_skew_mm,
            board_margin_mil=args.board_margin_mil,
            vendor=args.vendor,
            timeout=args.timeout,
        )
    except ValueError as exc:
        known = ", ".join(p.vendor for p in DEFAULT_VENDOR_PRESETS)
        _emit({"ok": False, "error": f"{exc}（可选：rules, {known}）"})
        return 1
    _emit(payload)
    return 0


def cmd_test_model(args: argparse.Namespace) -> int:
    ep = resolve_endpoint(args.vendor)
    if ep is None:
        known = ", ".join(p.vendor for p in DEFAULT_VENDOR_PRESETS)
        _emit({"ok": False, "error": f"未知模型厂商：{args.vendor}（可选：{known}）"})
        return 1
    try:
        res = test_endpoint(ep, timeout=args.timeout)
        _emit(res)
        return 0
    except Exception as exc:
        _emit({"ok": False, "vendor": ep.vendor, "model": ep.model, "base_url": ep.base_url, "error": str(exc)})
        return 1


def cmd_advise(args: argparse.Namespace) -> int:
    report = services.build_audit_report(
        args.project,
        max_decouple_mm=args.max_decouple_mm,
        max_gnd_via_mm=args.max_gnd_via_mm,
        max_skew_mm=args.max_skew_mm,
        board_margin_mil=args.board_margin_mil,
    )
    boards = report.get("boards") or []
    if not boards:
        _emit({"ok": False, "error": "工程中未找到 PCB 文件"})
        return 1
    endpoint = None if args.vendor.lower() == "rules" else resolve_endpoint(args.vendor)
    if args.vendor.lower() != "rules" and endpoint is None:
        known = ", ".join(p.vendor for p in DEFAULT_VENDOR_PRESETS)
        _emit({"ok": False, "error": f"未知模型厂商：{args.vendor}（可选：rules, {known}）"})
        return 1
    advice = generate_focused_advice(boards[0], args.focus, endpoint=endpoint, timeout=args.timeout)
    payload = {
        "ok": True,
        "project": report["project"],
        "pcb_title": boards[0]["pcb_title"],
        **advice,
    }
    _emit(payload, args.out)
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    try:
        payload = services.run_report(
            args.project,
            out=args.out,
            compare_after=args.compare_after,
            max_decouple_mm=args.max_decouple_mm,
            max_gnd_via_mm=args.max_gnd_via_mm,
            max_skew_mm=args.max_skew_mm,
            board_margin_mil=args.board_margin_mil,
            vendor=args.vendor,
            timeout=args.timeout,
        )
    except ValueError as exc:
        known = ", ".join(p.vendor for p in DEFAULT_VENDOR_PRESETS)
        _emit({"ok": False, "error": f"{exc}（可选：rules, {known}）"})
        return 1
    _emit(payload)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="layout-polish", description="LayoutPolish Agent — JLCEDA Pro PCB 体检与丝印美化助手")
    p.add_argument("--lceda-bin", default=None, help="可选：手动指定 lceda-pro.exe 路径")
    sub = p.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", help="检测本机嘉立创 EDA CLI 桥接连接状态")
    p_doc.set_defaults(func=cmd_doctor)

    p_unp = sub.add_parser("unpack", help="将 .epro2 工程归档解包为标准 .eprj3 目录")
    p_unp.add_argument("epro2", help=".epro2 文件路径")
    p_unp.add_argument("-o", "--output", required=True, help="输出 .eprj3 工程根目录")
    p_unp.add_argument("--name", default=None, help="工程名称（默认取输出目录名）")
    p_unp.add_argument("--no-sanitize", action="store_true", help="保留原始个人信息字段（默认自动脱敏）")
    p_unp.set_defaults(func=cmd_unpack)

    p_val = sub.add_parser("validate", help="调用 lceda-pro format validate 校验 .eprj3 工程完整性")
    p_val.add_argument("project", help=".eprj3 目录或 .eprj3 文件路径")
    p_val.set_defaults(func=cmd_validate)

    p_aud = sub.add_parser("audit", help="对 .eprj3 工程执行 4+1 PCB 中后期体检与丝印冲突扫描（含 .esch2 原理图语义）")
    p_aud.add_argument("project", help=".eprj3 目录或 .eprj3 文件路径")
    p_aud.add_argument("--max-decouple-mm", type=float, default=5.0, help="去耦电容最大推荐距离（mm，默认 5.0）")
    p_aud.add_argument("--max-gnd-via-mm", type=float, default=3.0, help="电容 GND 焊盘到最近同网络地过孔最大推荐距离（mm，默认 3.0）")
    p_aud.add_argument("--max-skew-mm", type=float, default=2.0, help="差分对最大允许线长差（mm，默认 2.0）")
    p_aud.add_argument("--board-margin-mil", type=float, default=8.0, help="丝印距板框最小安全内缩间距（mil，默认 8.0）")
    p_aud.add_argument("--vendor", default="rules", help=f"M4/M5 语义推理模式（默认 rules 离线原理图规则；可传 {RECOMMENDED_VENDOR} 等厂商）")
    p_aud.add_argument("--timeout", type=int, default=35, help="大模型语义推理超时时间（秒，默认 35）")
    p_aud.add_argument("--out", default=None, help="将 JSON 诊断报告保存到文件")
    p_aud.set_defaults(func=cmd_audit)

    p_ch = sub.add_parser("chamfer", help="对 .eprj3/.epcb2 执行 M2 安全 45° 自动倒角修复并安全写回")
    p_ch.add_argument("project", help=".eprj3 目录、.eprj3 文件或单个 .epcb2 文件路径")
    p_ch.add_argument("--chamfer-mil", type=float, default=None, help="目标倒角切边长度（mil，默认按线宽自适应）")
    p_ch.add_argument("--min-chamfer-mil", type=float, default=4.0, help="最小可接受倒角切边（mil，默认 4.0）")
    p_ch.add_argument("--min-clearance-mil", type=float, default=6.0, help="异网安全间距门槛（mil，默认 6.0）")
    p_ch.add_argument("--right-angle-only", action="store_true", help="仅修复直角拐点（82°..95°），跳过锐角")
    p_ch.add_argument("--dry-run", action="store_true", help="仅预演分析并输出前后对比，不修改磁盘文件")
    p_ch.add_argument("--no-validate", action="store_true", help="跳过写回后 lceda-pro format validate 门禁")
    p_ch.add_argument("--backup-dir", default=None, help="自定义快照备份目录")
    p_ch.add_argument("--out", default=None, help="将 JSON 修复报告保存到文件")
    p_ch.set_defaults(func=cmd_chamfer)

    p_sk = sub.add_parser("silkscreen", help="对 .eprj3/.epcb2 执行 M1 丝印全局无碰撞自动排版并安全写回")
    p_sk.add_argument("project", help=".eprj3 目录、.eprj3 文件或单个 .epcb2 文件路径")
    p_sk.add_argument("--pad-margin-mil", type=float, default=2.0, help="丝印距焊盘最小安全间距（mil，默认 2.0）")
    p_sk.add_argument("--via-margin-mil", type=float, default=1.0, help="丝印距过孔最小安全间距（mil，默认 1.0）")
    p_sk.add_argument("--silk-margin-mil", type=float, default=2.0, help="丝印互距最小安全间距（mil，默认 2.0）")
    p_sk.add_argument("--board-margin-mil", type=float, default=8.0, help="丝印距板框最小内缩间距（mil，默认 8.0）")
    p_sk.add_argument("--min-font-size-mil", type=float, default=31.5, help="嘉立创最小可读字高（mil，默认 31.5）")
    p_sk.add_argument("--min-stroke-mil", type=float, default=5.5, help="嘉立创最小可读线宽（mil，默认 5.5）")
    p_sk.add_argument("--font-size-mil", type=float, default=None, help="可选：全局统一目标字高（mil）")
    p_sk.add_argument("--stroke-width-mil", type=float, default=None, help="可选：全局统一目标线宽（mil）")
    p_sk.add_argument("--no-font-shrink", action="store_true", help="禁用极端拥挤区域的自适应微缩字号兜底")
    p_sk.add_argument("--repack-all", action="store_true", help="全局重排全部可动位号（默认优先保持已无冲突位号不动）")
    p_sk.add_argument("--seed", type=int, default=42, help="模拟退火确定性随机种子（默认 42）")
    p_sk.add_argument("--dry-run", action="store_true", help="仅预演求解并输出前后对比，不修改磁盘文件")
    p_sk.add_argument("--no-validate", action="store_true", help="跳过写回后 lceda-pro format validate 门禁")
    p_sk.add_argument("--backup-dir", default=None, help="自定义快照备份目录")
    p_sk.add_argument("--out", default=None, help="将 JSON 重排报告保存到文件")
    p_sk.set_defaults(func=cmd_silkscreen)

    p_pl = sub.add_parser("pin-labels", help="读取 .esch2 原理图并结合 AI 语义自动生成排针/接口功能丝印（STRING）并安全写回")
    p_pl.add_argument("project", help=".eprj3 目录、.eprj3 文件或单个 .epcb2 文件路径")
    p_pl.add_argument("--vendor", default=RECOMMENDED_VENDOR, help=f"语义标脚模型厂商（默认 {RECOMMENDED_VENDOR}，未配置 Key 时自动回退离线规则；传 rules 强制离线）")
    p_pl.add_argument("--designators", action="append", default=None, help="可选：限定排针/接口位号（支持逗号分隔或重复传参，如 --designators H1,H2）")
    p_pl.add_argument("--font-size-mil", type=float, default=35.0, help="目标标脚字高（mil，默认 35.0）")
    p_pl.add_argument("--min-font-size-mil", type=float, default=31.5, help="嘉立创最小可读字高（mil，默认 31.5）")
    p_pl.add_argument("--stroke-width-mil", type=float, default=6.0, help="标脚丝印线宽（mil，默认 6.0）")
    p_pl.add_argument("--pad-margin-mil", type=float, default=2.0, help="丝印距焊盘最小安全间距（mil，默认 2.0）")
    p_pl.add_argument("--via-margin-mil", type=float, default=1.0, help="丝印距过孔最小安全间距（mil，默认 1.0）")
    p_pl.add_argument("--silk-margin-mil", type=float, default=2.0, help="丝印互距最小安全间距（mil，默认 2.0）")
    p_pl.add_argument("--board-margin-mil", type=float, default=8.0, help="丝印距板框最小内缩间距（mil，默认 8.0）")
    p_pl.add_argument("--no-skip-existing", action="store_true", help="即使焊盘旁已有相同文字丝印也继续补标")
    p_pl.add_argument("--timeout", type=int, default=35, help="大模型调用超时时间（秒，默认 35）")
    p_pl.add_argument("--dry-run", action="store_true", help="仅预演语义推理与无碰撞选位，不修改磁盘文件")
    p_pl.add_argument("--no-validate", action="store_true", help="跳过写回后 lceda-pro format validate 门禁")
    p_pl.add_argument("--backup-dir", default=None, help="自定义快照备份目录")
    p_pl.add_argument("--out", default=None, help="将 JSON 标脚报告保存到文件")
    p_pl.set_defaults(func=cmd_pin_labels)

    p_tm = sub.add_parser("test-model", help="验证案例大模型（默认 Google-Gemini）或指定厂商的 API 连通性")
    p_tm.add_argument("--vendor", default=RECOMMENDED_VENDOR, help=f"模型厂商名称（默认 {RECOMMENDED_VENDOR}）")
    p_tm.add_argument("--timeout", type=int, default=20, help="请求超时时间（秒，默认 20）")
    p_tm.set_defaults(func=cmd_test_model)

    p_adv = sub.add_parser("advise", help="基于真实体检数据生成针对性中文改板方案（默认调用 Google-Gemini，可选 rules 离线模式）")
    p_adv.add_argument("project", help=".eprj3 目录或 .eprj3 文件路径")
    p_adv.add_argument("--focus", default="M3", choices=["M2", "M3", "M4", "M5"], help="聚焦模块（默认 M3）")
    p_adv.add_argument("--vendor", default=RECOMMENDED_VENDOR, help=f"推理模型厂商（默认 {RECOMMENDED_VENDOR}，传 rules 走纯离线规则）")
    p_adv.add_argument("--max-decouple-mm", type=float, default=5.0, help="去耦电容最大推荐距离（mm，默认 5.0）")
    p_adv.add_argument("--max-gnd-via-mm", type=float, default=3.0, help="电容 GND 焊盘到最近同网络地过孔最大推荐距离（mm，默认 3.0）")
    p_adv.add_argument("--max-skew-mm", type=float, default=2.0, help="差分对最大允许线长差（mm，默认 2.0）")
    p_adv.add_argument("--board-margin-mil", type=float, default=8.0, help="丝印距板框最小安全内缩间距（mil，默认 8.0）")
    p_adv.add_argument("--timeout", type=int, default=35, help="大模型调用超时时间（秒，默认 35）")
    p_adv.add_argument("--out", default=None, help="将整改建议 JSON 保存到文件")
    p_adv.set_defaults(func=cmd_advise)

    p_rep = sub.add_parser("report", help="生成独立可打开的可视化 SVG/HTML 红线诊断与整改前后对比报告")
    p_rep.add_argument("project", help=".eprj3 目录、.eprj3 文件或单个 .epcb2 文件路径")
    p_rep.add_argument("--out", default="layout_polish_report.html", help="输出 HTML 报告路径（默认 layout_polish_report.html）")
    p_rep.add_argument("--compare-after", default=None, help="可选：整改后的 .eprj3/.epcb2 路径，生成双栏前后可视化对比报告")
    p_rep.add_argument("--max-decouple-mm", type=float, default=5.0, help="去耦电容最大推荐距离（mm，默认 5.0）")
    p_rep.add_argument("--max-gnd-via-mm", type=float, default=3.0, help="电容 GND 焊盘到最近同网络地过孔最大推荐距离（mm，默认 3.0）")
    p_rep.add_argument("--max-skew-mm", type=float, default=2.0, help="差分对最大允许线长差（mm，默认 2.0）")
    p_rep.add_argument("--board-margin-mil", type=float, default=8.0, help="丝印距板框最小安全内缩间距（mil，默认 8.0）")
    p_rep.add_argument("--vendor", default="rules", help=f"M4/M5 语义推理模式（默认 rules 离线原理图规则；可传 {RECOMMENDED_VENDOR} 等厂商）")
    p_rep.add_argument("--timeout", type=int, default=35, help="大模型语义推理超时时间（秒，默认 35）")
    p_rep.set_defaults(func=cmd_report)

    return p


def main(argv: list[str] | None = None) -> int:
    load_local_env()
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
