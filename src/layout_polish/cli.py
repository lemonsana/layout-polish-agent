"""CLI entry point for LayoutPolish Agent."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from layout_polish.bridge.lceda_cli import LcedaCli
from layout_polish.checkers.decoupling import audit_decoupling
from layout_polish.checkers.diff_pair import check_diff_pairs
from layout_polish.checkers.ground_plane import check_ground_system
from layout_polish.checkers.right_angle import check_right_angles
from layout_polish.optimizers.chamfer import chamfer_pcb
from layout_polish.optimizers.silkscreen import audit_silkscreen
from layout_polish.parser.eprj3_loader import load_eprj3_project, load_pcb_file
from layout_polish.parser.epro2_unpacker import unpack_epro2_to_eprj3


def cmd_doctor(args: argparse.Namespace) -> int:
    cli = LcedaCli(executable=args.lceda_bin)
    doc_res = cli.doctor()
    mode_res = cli.mode_query()
    sess_res = cli.session_list()
    out = {
        "executable": cli.executable,
        "doctor": doc_res.value if doc_res.ok else doc_res.error,
        "mode": mode_res.value if mode_res.ok else mode_res.error,
        "sessions": sess_res.value if sess_res.ok else sess_res.error,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if doc_res.ok else 1


def cmd_unpack(args: argparse.Namespace) -> int:
    manifest = unpack_epro2_to_eprj3(
        epro2_path=args.epro2,
        output_dir=args.output,
        project_name=args.name,
        sanitize=not args.no_sanitize,
    )
    print(json.dumps({"ok": True, "manifest": str(manifest)}, ensure_ascii=False, indent=2))
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    proj = load_eprj3_project(args.project)
    cli = LcedaCli(executable=args.lceda_bin)
    results: list[dict[str, Any]] = []
    all_ok = True
    for pf in proj.pcb_files:
        r = cli.validate_format(pf, lenient=True)
        val_ok = bool(r.ok and isinstance(r.value, dict) and r.value.get("ok"))
        all_ok = all_ok and val_ok
        results.append(
            {
                "file": str(pf),
                "cli_ok": r.ok,
                "format_ok": val_ok,
                "summary": (r.value or {}).get("summary") if isinstance(r.value, dict) else r.error,
            }
        )
    print(json.dumps({"project": proj.name, "all_ok": all_ok, "files": results}, ensure_ascii=False, indent=2))
    return 0 if all_ok else 1


def cmd_audit(args: argparse.Namespace) -> int:
    proj = load_eprj3_project(args.project)
    report: dict[str, Any] = {
        "project": proj.name,
        "manifest": str(proj.manifest_path),
        "pcb_count": len(proj.pcbs),
        "boards": [],
    }
    for pcb in proj.pcbs:
        silk = audit_silkscreen(pcb)
        angles = check_right_angles(pcb)
        decouple = audit_decoupling(
            pcb,
            max_dist_mm=args.max_decouple_mm,
            max_gnd_via_dist_mm=args.max_gnd_via_mm,
        )
        diffs = check_diff_pairs(pcb, warn_skew_mm=args.max_skew_mm)
        gnd = check_ground_system(pcb)

        board_summary = {
            "pcb_title": pcb.title,
            "stats": {
                "components": len(pcb.components),
                "tracks": len(pcb.tracks),
                "vias": len(pcb.vias),
                "pours": len(pcb.pours),
                "nets": len(pcb.nets),
            },
            "M1_silkscreen_audit": silk.to_dict(),
            "M2_right_acute_angles": {
                "total": len(angles),
                "acute_count": sum(1 for a in angles if a.severity == "ACUTE"),
                "right_angle_count": sum(1 for a in angles if a.severity == "RIGHT_ANGLE"),
                "samples": [a.to_dict() for a in angles[:10]],
            },
            "M3_decoupling_audit": decouple.to_dict(),
            "M4_diff_pairs": [d.to_dict() for d in diffs],
            "M5_ground_system": gnd.to_dict(),
        }
        report["boards"].append(board_summary)

    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


def cmd_chamfer(args: argparse.Namespace) -> int:
    target = Path(args.project)
    if target.is_file() and target.suffix.lower() == ".epcb2":
        proj_name = target.stem
        pcbs = [load_pcb_file(target)]
    else:
        proj = load_eprj3_project(target)
        proj_name = proj.name
        pcbs = proj.pcbs

    reports: list[dict[str, Any]] = []
    for pcb in pcbs:
        rep = chamfer_pcb(
            pcb,
            chamfer_mil=args.chamfer_mil,
            min_chamfer_mil=args.min_chamfer_mil,
            min_clearance_mil=args.min_clearance_mil,
            include_acute=not args.right_angle_only,
            dry_run=args.dry_run,
            validate=not args.no_validate,
            backup_dir=args.backup_dir,
            lceda_bin=args.lceda_bin,
        )
        reports.append(rep.to_dict())

    payload = {
        "project": proj_name,
        "dry_run": bool(args.dry_run),
        "board_count": len(reports),
        "boards": reports,
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text + "\n", encoding="utf-8", newline="\n")
    print(text)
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

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
