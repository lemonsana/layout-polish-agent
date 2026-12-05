"""CLI entry point for LayoutPolish Agent."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from layout_polish import services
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
    report = services.build_audit_report(
        args.project,
        max_decouple_mm=args.max_decouple_mm,
        max_gnd_via_mm=args.max_gnd_via_mm,
        max_skew_mm=args.max_skew_mm,
        board_margin_mil=args.board_margin_mil,
    )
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


def cmd_serve(args: argparse.Namespace) -> int:
    from layout_polish.server.app import serve

    serve(
        host=args.host,
        port=args.port,
        lceda_bin=args.lceda_bin,
        allow_origins=args.allow_origin,
        open_browser=args.open,
    )
    return 0


def cmd_build_extension(args: argparse.Namespace) -> int:
    from layout_polish.server.extension_pack import build_extension

    out = build_extension(output_dir=args.output, default_port=args.port)
    _emit({"ok": True, "eext": str(out)})
    return 0


def cmd_install_autostart(args: argparse.Namespace) -> int:
    from layout_polish.server.autostart import install_autostart

    res = install_autostart(
        host=args.host,
        port=args.port,
        start_now=not args.no_start,
        lceda_bin=args.lceda_bin,
    )
    _emit(res)
    return 0


def cmd_uninstall_autostart(args: argparse.Namespace) -> int:
    from layout_polish.server.autostart import uninstall_autostart

    _emit(uninstall_autostart())
    return 0


def cmd_autostart_status(args: argparse.Namespace) -> int:
    from layout_polish.server.autostart import autostart_status

    _emit(autostart_status(host=args.host, port=args.port))
    return 0


def cmd_launch(args: argparse.Namespace) -> int:
    if args.dock:
        from layout_polish.server.desktop_dock import dock_with_eda

        res = dock_with_eda(
            args.project,
            host=args.host,
            port=args.port,
            width=args.width,
            follow=not args.once,
            lceda_bin=args.lceda_bin,
        )
        _emit(res)
        return 0 if res.get("ok") else 1

    from layout_polish.server.autostart import launch_with_eda

    res = launch_with_eda(args.project, host=args.host, port=args.port, lceda_bin=args.lceda_bin)
    _emit(res)
    return 0 if res.get("ok") else 1


def cmd_dock(args: argparse.Namespace) -> int:
    from layout_polish.server.desktop_dock import dock_with_eda

    res = dock_with_eda(
        args.project,
        host=args.host,
        port=args.port,
        width=args.width,
        follow=not args.once,
        lceda_bin=args.lceda_bin,
    )
    _emit(res)
    return 0 if res.get("ok") else 1


def cmd_install_dock_shortcut(args: argparse.Namespace) -> int:
    from layout_polish.server.desktop_dock import install_dock_shortcut

    res = install_dock_shortcut(
        target_dir=Path(args.dir) if args.dir else None,
        host=args.host,
        port=args.port,
        width=args.width,
    )
    _emit(res)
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

    p_aud = sub.add_parser("audit", help="对 .eprj3 工程执行 4+1 PCB 中后期体检与丝印冲突扫描")
    p_aud.add_argument("project", help=".eprj3 目录或 .eprj3 文件路径")
    p_aud.add_argument("--max-decouple-mm", type=float, default=5.0, help="去耦电容最大推荐距离（mm，默认 5.0）")
    p_aud.add_argument("--max-gnd-via-mm", type=float, default=3.0, help="电容 GND 焊盘到最近同网络地过孔最大推荐距离（mm，默认 3.0）")
    p_aud.add_argument("--max-skew-mm", type=float, default=2.0, help="差分对最大允许线长差（mm，默认 2.0）")
    p_aud.add_argument("--board-margin-mil", type=float, default=8.0, help="丝印距板框最小安全内缩间距（mil，默认 8.0）")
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

    p_srv = sub.add_parser("serve", help="启动侧边栏本地桥接服务（供嘉立创 EDA 扩展侧边栏 / 浏览器调用）")
    p_srv.add_argument("--host", default="127.0.0.1", help="监听地址（默认仅本机 127.0.0.1）")
    p_srv.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    p_srv.add_argument(
        "--allow-origin",
        action="append",
        default=[],
        help="额外允许跨源调用的 Origin（可重复；传 * 放开全部，仅建议调试时使用）",
    )
    p_srv.add_argument("--open", action="store_true", help="启动后在默认浏览器中打开侧边栏预览")
    p_srv.set_defaults(func=cmd_serve)

    p_ext = sub.add_parser("build-extension", help="打包嘉立创 EDA 专业版侧边栏扩展 .eext")
    p_ext.add_argument("-o", "--output", default="dist", help="输出目录（默认 dist/）")
    p_ext.add_argument("--port", type=int, default=8765, help="侧边栏默认连接的本地服务端口（默认 8765）")
    p_ext.set_defaults(func=cmd_build_extension)

    p_ia = sub.add_parser("install-autostart", help="注册 Windows 登录静默自启（免每次手敲终端，打开 EDA 即连）")
    p_ia.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    p_ia.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    p_ia.add_argument("--no-start", action="store_true", help="仅写入自启项，不立即启动后台服务")
    p_ia.set_defaults(func=cmd_install_autostart)

    p_ua = sub.add_parser("uninstall-autostart", help="移除 Windows 登录静默自启项")
    p_ua.set_defaults(func=cmd_uninstall_autostart)

    p_st = sub.add_parser("autostart-status", help="查看自启项状态与后台桥接服务存活状态")
    p_st.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    p_st.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    p_st.set_defaults(func=cmd_autostart_status)

    p_ln = sub.add_parser("launch", help="一键静默拉起侧边栏后台服务并打开/激活嘉立创 EDA（可选指定 .eprj3 工程）")
    p_ln.add_argument("project", nargs="?", default=None, help="可选：要打开的 .eprj3 工程目录或文件路径")
    p_ln.add_argument("--host", default="127.0.0.1", help="桥接服务地址（默认 127.0.0.1）")
    p_ln.add_argument("--port", type=int, default=8765, help="桥接服务端口（默认 8765）")
    p_ln.add_argument("--dock", action="store_true", help="同时以 Windows 左右无缝并排分栏模式打开侧边栏")
    p_ln.add_argument("--width", type=int, default=410, help="并排侧边栏宽度（像素，默认 410）")
    p_ln.add_argument("--once", action="store_true", help="仅并排对齐一次后退出监听（不随最小化自动还原 EDA）")
    p_ln.set_defaults(func=cmd_launch)

    p_dk = sub.add_parser("dock", help="Windows 桌面无缝并排分栏模式（左：嘉立创 EDA，右：LayoutPolish 侧边栏，不遮挡画布）")
    p_dk.add_argument("project", nargs="?", default=None, help="可选：要打开的 .eprj3 工程目录或文件路径")
    p_dk.add_argument("--host", default="127.0.0.1", help="桥接服务地址（默认 127.0.0.1）")
    p_dk.add_argument("--port", type=int, default=8765, help="桥接服务端口（默认 8765）")
    p_dk.add_argument("--width", type=int, default=410, help="侧边栏宽度（像素，默认 410）")
    p_dk.add_argument("--once", action="store_true", help="仅并排对齐一次后直接返回（不保持最小化联动）")
    p_dk.set_defaults(func=cmd_dock)

    p_ds = sub.add_parser("install-dock-shortcut", help="生成双击无黑框启动脚本（默认放到桌面，一键并排打开 EDA 与侧边栏）")
    p_ds.add_argument("--dir", default=None, help="自定义保存目录（默认用户桌面 Desktop）")
    p_ds.add_argument("--host", default="127.0.0.1", help="桥接服务地址（默认 127.0.0.1）")
    p_ds.add_argument("--port", type=int, default=8765, help="桥接服务端口（默认 8765）")
    p_ds.add_argument("--width", type=int, default=410, help="侧边栏宽度（像素，默认 410）")
    p_ds.set_defaults(func=cmd_install_dock_shortcut)

    return p


def main(argv: list[str] | None = None) -> int:
    from layout_polish.agent.llm_client import load_local_env

    load_local_env()
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
