"""Shared high-level orchestration helpers for LayoutPolish CLI Agent and Skill workflows.

Every function returns a JSON-serialisable ``dict`` built from real `.eprj3` data
and real engine output (no fabricated metrics).
"""

from __future__ import annotations

import html
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from layout_polish.agent.intent import (
    COMMAND_SPECS,
    WORKFLOW_PRESETS,
    WorkflowPlan,
    WorkflowStep,
    plan_workflow_by_rules,
)
from layout_polish.agent.llm_client import RECOMMENDED_VENDOR, resolve_endpoint
from layout_polish.agent.recommender import build_board_recommendations, generate_focused_advice
from layout_polish.bridge.drc_gate import capture_drc_snapshot, compare_drc_snapshots
from layout_polish.bridge.lceda_cli import LcedaCli
from layout_polish.checkers.decoupling import audit_decoupling
from layout_polish.checkers.diff_pair import audit_diff_pairs
from layout_polish.checkers.ground_plane import check_ground_system
from layout_polish.checkers.right_angle import check_right_angles
from layout_polish.optimizers.chamfer import chamfer_pcb
from layout_polish.optimizers.pin_labels import generate_pin_labels
from layout_polish.optimizers.silkscreen import audit_silkscreen, optimize_silkscreen
from layout_polish.parser.epcb2_writer import restore_snapshot
from layout_polish.parser.eprj3_loader import PcbModel, load_eprj3_project, load_pcb_file
from layout_polish.parser.esch2_loader import SchematicModel
from layout_polish.report.html_report import BoardAuditSnapshot, generate_html_report

REPO_ROOT = Path(__file__).resolve().parents[2]


def resolve_pcbs(target: str | Path) -> tuple[str, list[PcbModel]]:
    """Accept an `.eprj3` directory / `.eprj3` file / single `.epcb2` and return `(name, pcbs)`."""
    name, pcbs, _sch = resolve_project_models(target)
    return name, pcbs


def resolve_project_models(target: str | Path) -> tuple[str, list[PcbModel], SchematicModel | None]:
    """Accept `.eprj3` directory / `.eprj3` file / `.epcb2` (or `.epcb2.bak`) and return `(name, pcbs, schematic)`."""
    path = Path(target)
    lower_name = path.name.lower()
    if path.is_file() and (lower_name.endswith(".epcb2") or lower_name.endswith(".epcb2.bak")):
        return path.stem, [load_pcb_file(path)], None
    proj = load_eprj3_project(path)
    return proj.name, proj.pcbs, proj.schematic


def build_audit_report(
    project: str | Path,
    *,
    max_decouple_mm: float = 5.0,
    max_gnd_via_mm: float = 3.0,
    max_skew_mm: float = 2.0,
    board_margin_mil: float = 8.0,
    vendor: str = "rules",
    timeout: int = 35,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
) -> dict[str, Any]:
    """Run the read-only 4+1 audit (M1 silkscreen scan + M2..M5 checkers) on target/all PCBs."""
    proj = load_eprj3_project(project)
    endpoint = None if vendor.lower() == "rules" else resolve_endpoint(vendor)
    if vendor.lower() != "rules" and endpoint is None:
        raise ValueError(f"未知模型厂商：{vendor}")
    target_pcbs = (
        [p for _idx, p in _select_pcbs_for_report(proj.pcbs, pcb_index=pcb_index, pcb_title=pcb_title)]
        if proj.pcbs and (pcb_index is not None or (pcb_title is not None and pcb_title.strip()))
        else list(proj.pcbs)
    )
    report: dict[str, Any] = {
        "project": proj.name,
        "manifest": str(proj.manifest_path),
        "pcb_count": len(proj.pcbs),
        "schematic_count": len(proj.schematics),
        "schematic_stats": proj.schematic.stats() if proj.schematic is not None else None,
        "boards": [],
    }
    for pcb in target_pcbs:
        silk = audit_silkscreen(pcb, board_margin_mil=board_margin_mil)
        angles = check_right_angles(pcb)
        decouple = audit_decoupling(pcb, max_dist_mm=max_decouple_mm, max_gnd_via_dist_mm=max_gnd_via_mm)
        diff_audit = audit_diff_pairs(
            pcb,
            schematic=proj.schematic,
            warn_skew_mm=max_skew_mm,
            endpoint=endpoint,
            timeout=timeout,
        )
        diff_nets = {n for p in diff_audit.pairs for n in (p.pos_net, p.neg_net)}
        gnd = check_ground_system(
            pcb,
            proj.schematic,
            diff_pair_nets=diff_nets,
            endpoint=endpoint,
            timeout=timeout,
        )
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
                "chamferable_count": sum(1 for a in angles if not a.is_branch),
                "branch_acute_count": sum(1 for a in angles if a.is_branch),
                "samples": [a.to_dict() for a in angles[:10]],
            },
            "M3_decoupling_audit": decouple.to_dict(),
            "M4_diff_pairs": [d.to_dict() for d in diff_audit.pairs],
            "M4_diff_pair_audit": diff_audit.to_dict(),
            "M5_ground_system": gnd.to_dict(),
        }
        board_summary["recommendations"] = build_board_recommendations(board_summary)
        report["boards"].append(board_summary)
    return report


def evaluate_audit_exit_status(report: dict[str, Any], fail_on: str = "none") -> dict[str, Any]:
    """Compute CI gate summary and standardized exit code (0=pass, 1=blocked)."""
    mode = (fail_on or "none").strip().lower()
    if mode not in ("none", "error", "warn"):
        raise ValueError(f"无效的 --fail-on 级别：{fail_on}（可选：none, error, warn）")

    totals = {
        "M1": {"error": 0, "warn": 0},
        "M2": {"error": 0, "warn": 0},
        "M3": {"error": 0, "warn": 0},
        "M4": {"error": 0, "warn": 0},
        "M5": {"error": 0, "warn": 0},
    }
    for board in report.get("boards", []) or []:
        if not isinstance(board, dict):
            continue
        m1 = board.get("M1_silkscreen_audit") or {}
        totals["M1"]["error"] += int(m1.get("pad_overlap_count", 0)) + int(m1.get("out_of_board_count", 0))
        totals["M1"]["warn"] += (
            int(m1.get("silk_overlap_count", 0))
            + int(m1.get("non_standard_angle_count", 0))
            + int(m1.get("undersized_text_count", 0))
        )

        m2 = board.get("M2_right_acute_angles") or {}
        totals["M2"]["error"] += int(m2.get("acute_count", 0))
        totals["M2"]["warn"] += int(m2.get("right_angle_count", 0))

        m3 = board.get("M3_decoupling_audit") or {}
        counts_by_type = m3.get("counts_by_type") or {}
        err_types = {"REVERSED_ORDER", "NO_CAP", "NO_CAP_FOUND", "MISSING_CAP"}
        for s in m3.get("samples") or []:
            if isinstance(s, dict) and str(s.get("severity", "")).upper() == "ERROR" and s.get("issue"):
                err_types.add(str(s["issue"]))
        m3_err = sum(int(v) for k, v in counts_by_type.items() if k in err_types)
        m3_total = int(m3.get("issue_count", 0))
        totals["M3"]["error"] += m3_err
        totals["M3"]["warn"] += max(0, m3_total - m3_err)

        m4 = board.get("M4_diff_pair_audit") or {}
        pairs = m4.get("pairs")
        if isinstance(pairs, list) and pairs:
            totals["M4"]["error"] += sum(
                1 for p in pairs if isinstance(p, dict) and str(p.get("status", "")).upper() == "ERROR"
            )
            totals["M4"]["warn"] += sum(
                1
                for p in pairs
                if isinstance(p, dict)
                and (str(p.get("status", "")).upper() == "WARN" or str(p.get("coupling_status", "")).upper() == "WARN")
            )
        else:
            totals["M4"]["warn"] += int(m4.get("warn_count", 0)) + int(m4.get("coupling_warn_count", 0))

        m5 = board.get("M5_ground_system") or {}
        m5_err = int(m5.get("error_count", 0))
        m5_issues = int(m5.get("issue_count", 0))
        m5_warn = max(0, m5_issues - m5_err)
        if m5_issues == 0 and m5_err == 0:
            m5_warn += len(m5.get("warnings") or [])
        totals["M5"]["error"] += m5_err
        totals["M5"]["warn"] += m5_warn

    total_errors = sum(v["error"] for v in totals.values())
    total_warns = sum(v["warn"] for v in totals.values())
    blocked = (mode == "error" and total_errors > 0) or (mode == "warn" and (total_errors + total_warns) > 0)
    return {
        "fail_on": mode,
        "passed": not blocked,
        "exit_code": 1 if blocked else 0,
        "error_count": total_errors,
        "warn_count": total_warns,
        "by_module": totals,
    }


def _apply_drc_gate(
    target: str | Path,
    pcbs: list[PcbModel],
    reports: list[dict[str, Any]],
    *,
    dry_run: bool,
    verify_drc: bool,
    before_snap: Any,
    lceda_bin: str | None = None,
    drc_cli: Any = None,
) -> dict[str, Any] | None:
    if not verify_drc:
        return None
    if dry_run:
        return {
            "available": False,
            "status": "DRY_RUN_SKIPPED",
            "passed": None,
            "rolled_back": False,
            "before_count": 0,
            "after_count": 0,
            "new_count": 0,
            "resolved_count": 0,
            "before_violations": [],
            "after_violations": [],
            "new_violations": [],
            "resolved_violations": [],
            "reason": "dry-run 模式未修改磁盘，已跳过写回前后原生 DRC 门禁。",
            "notices": [],
        }
    if before_snap is None or not before_snap.available:
        return compare_drc_snapshots(before_snap, None).to_dict()

    changed_boards = [
        b for b in reports if isinstance(b.get("writeback"), dict) and b["writeback"].get("changed")
    ]
    if not changed_boards:
        return compare_drc_snapshots(before_snap, before_snap).to_dict()

    pcb_names = [p.title for p in pcbs if p.title]
    need_rebuild = any(bool(b["writeback"].get("rebuild_pour_recommended")) for b in changed_boards)
    after_snap = capture_drc_snapshot(
        target,
        cli=drc_cli,
        lceda_bin=lceda_bin,
        pcb_names=pcb_names or None,
        rebuild_pours=need_rebuild,
    )
    gate = compare_drc_snapshots(before_snap, after_snap)
    if gate.passed is False:
        for b in changed_boards:
            wb = b["writeback"]
            snap_p = wb.get("snapshot_path")
            pcb_p = wb.get("pcb_path")
            if snap_p and pcb_p:
                restore_snapshot(Path(snap_p), Path(pcb_p))
                wb["rolled_back"] = True
        gate.rolled_back = True
    return gate.to_dict()


def run_pin_labels(
    target: str | Path,
    *,
    vendor: str = RECOMMENDED_VENDOR,
    designators: list[str] | None = None,
    lceda_bin: str | None = None,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
    **opts: Any,
) -> dict[str, Any]:
    """M1 `.esch2` + AI semantic header/interface pin silkscreen labeling & safe writeback."""
    name, pcbs, schematic = resolve_project_models(target)
    if pcbs and (pcb_index is not None or (pcb_title is not None and pcb_title.strip())):
        pcbs = [p for _idx, p in _select_pcbs_for_report(pcbs, pcb_index=pcb_index, pcb_title=pcb_title)]
    endpoint = None if vendor.lower() == "rules" else resolve_endpoint(vendor)
    if vendor.lower() != "rules" and endpoint is None:
        raise ValueError(f"未知模型厂商：{vendor}")
    dry_run = bool(opts.pop("dry_run", False))
    verify_drc = bool(opts.pop("verify_drc", False))
    drc_cli = opts.pop("drc_cli", None)
    before_snap = (
        capture_drc_snapshot(
            target,
            cli=drc_cli,
            lceda_bin=lceda_bin,
            pcb_names=[p.title for p in pcbs if p.title] or None,
            rebuild_pours=False,
        )
        if (verify_drc and not dry_run)
        else None
    )
    reports = [
        generate_pin_labels(
            pcb,
            schematic,
            designators=designators,
            endpoint=endpoint,
            dry_run=dry_run,
            lceda_bin=lceda_bin,
            **opts,
        ).to_dict()
        for pcb in pcbs
    ]
    payload: dict[str, Any] = {
        "project": name,
        "vendor": vendor,
        "has_schematic": schematic is not None,
        "dry_run": dry_run,
        "board_count": len(reports),
        "boards": reports,
    }
    drc_gate = _apply_drc_gate(
        target,
        pcbs,
        reports,
        dry_run=dry_run,
        verify_drc=verify_drc,
        before_snap=before_snap,
        lceda_bin=lceda_bin,
        drc_cli=drc_cli,
    )
    if drc_gate is not None:
        payload["drc_gate"] = drc_gate
    return payload


def run_silkscreen(
    target: str | Path,
    *,
    lceda_bin: str | None = None,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
    **opts: Any,
) -> dict[str, Any]:
    """M1 collision-free silkscreen re-layout (`dry_run=True` previews without touching disk)."""
    name, pcbs = resolve_pcbs(target)
    if pcbs and (pcb_index is not None or (pcb_title is not None and pcb_title.strip())):
        pcbs = [p for _idx, p in _select_pcbs_for_report(pcbs, pcb_index=pcb_index, pcb_title=pcb_title)]
    dry_run = bool(opts.pop("dry_run", False))
    verify_drc = bool(opts.pop("verify_drc", False))
    drc_cli = opts.pop("drc_cli", None)
    before_snap = (
        capture_drc_snapshot(
            target,
            cli=drc_cli,
            lceda_bin=lceda_bin,
            pcb_names=[p.title for p in pcbs if p.title] or None,
            rebuild_pours=False,
        )
        if (verify_drc and not dry_run)
        else None
    )
    reports = [optimize_silkscreen(pcb, dry_run=dry_run, lceda_bin=lceda_bin, **opts).to_dict() for pcb in pcbs]
    payload: dict[str, Any] = {"project": name, "dry_run": dry_run, "board_count": len(reports), "boards": reports}
    drc_gate = _apply_drc_gate(
        target,
        pcbs,
        reports,
        dry_run=dry_run,
        verify_drc=verify_drc,
        before_snap=before_snap,
        lceda_bin=lceda_bin,
        drc_cli=drc_cli,
    )
    if drc_gate is not None:
        payload["drc_gate"] = drc_gate
    return payload


def run_chamfer(
    target: str | Path,
    *,
    lceda_bin: str | None = None,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
    **opts: Any,
) -> dict[str, Any]:
    """M2 safe 45° chamfer repair (`dry_run=True` previews without touching disk)."""
    name, pcbs = resolve_pcbs(target)
    if pcbs and (pcb_index is not None or (pcb_title is not None and pcb_title.strip())):
        pcbs = [p for _idx, p in _select_pcbs_for_report(pcbs, pcb_index=pcb_index, pcb_title=pcb_title)]
    dry_run = bool(opts.pop("dry_run", False))
    verify_drc = bool(opts.pop("verify_drc", False))
    drc_cli = opts.pop("drc_cli", None)
    before_snap = (
        capture_drc_snapshot(
            target,
            cli=drc_cli,
            lceda_bin=lceda_bin,
            pcb_names=[p.title for p in pcbs if p.title] or None,
            rebuild_pours=False,
        )
        if (verify_drc and not dry_run)
        else None
    )
    reports = [chamfer_pcb(pcb, dry_run=dry_run, lceda_bin=lceda_bin, **opts).to_dict() for pcb in pcbs]
    payload: dict[str, Any] = {"project": name, "dry_run": dry_run, "board_count": len(reports), "boards": reports}
    drc_gate = _apply_drc_gate(
        target,
        pcbs,
        reports,
        dry_run=dry_run,
        verify_drc=verify_drc,
        before_snap=before_snap,
        lceda_bin=lceda_bin,
        drc_cli=drc_cli,
    )
    if drc_gate is not None:
        payload["drc_gate"] = drc_gate
    return payload


def _audit_single_snapshot(
    pcb: PcbModel,
    schematic: SchematicModel | None,
    *,
    max_decouple_mm: float = 5.0,
    max_gnd_via_mm: float = 3.0,
    max_skew_mm: float = 2.0,
    board_margin_mil: float = 8.0,
    endpoint: Any = None,
    timeout: int = 35,
) -> BoardAuditSnapshot:
    silk = audit_silkscreen(pcb, board_margin_mil=board_margin_mil)
    angles = check_right_angles(pcb)
    decouple = audit_decoupling(pcb, max_dist_mm=max_decouple_mm, max_gnd_via_dist_mm=max_gnd_via_mm)
    diff_audit = audit_diff_pairs(
        pcb,
        schematic=schematic,
        warn_skew_mm=max_skew_mm,
        endpoint=endpoint,
        timeout=timeout,
    )
    diff_nets = {n for p in diff_audit.pairs for n in (p.pos_net, p.neg_net)}
    gnd = check_ground_system(
        pcb,
        schematic,
        diff_pair_nets=diff_nets,
        endpoint=endpoint,
        timeout=timeout,
    )
    return BoardAuditSnapshot(
        pcb=pcb,
        silk=silk,
        angles=angles,
        decouple=decouple,
        diff_audit=diff_audit,
        ground=gnd,
    )


def _slugify_board_name(name: str, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", (name or "").strip()).strip("_")
    return cleaned or fallback


def _select_pcbs_for_report(
    pcbs: list[PcbModel],
    *,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
    all_boards: bool | None = None,
) -> list[tuple[int, PcbModel]]:
    """Select one target PCB (by index/title) or all PCBs for multi-board report output."""
    idx_match: int | None = None
    title_match: int | None = None

    if pcb_index is not None:
        if pcb_index < 0 or pcb_index >= len(pcbs):
            titles = [p.title for p in pcbs]
            raise ValueError(f"pcb_index 超出范围：{pcb_index}（有效范围 0..{len(pcbs) - 1}，可用板卡：{titles}）")
        idx_match = pcb_index

    if pcb_title is not None and pcb_title.strip():
        needle = pcb_title.strip().lower()
        for i, p in enumerate(pcbs):
            candidates = {p.title.strip().lower(), p.pcb_path.stem.lower(), p.pcb_path.name.lower()}
            if needle in candidates:
                title_match = i
                break
        if title_match is None:
            titles = [p.title for p in pcbs]
            raise ValueError(f"未找到匹配的 PCB 板卡：{pcb_title}（可用板卡：{titles}）")

    if idx_match is not None and title_match is not None and idx_match != title_match:
        raise ValueError(
            f"pcb_index={idx_match}({pcbs[idx_match].title}) 与 pcb_title={pcb_title!r}({pcbs[title_match].title}) 指向不同板卡"
        )

    chosen = idx_match if idx_match is not None else title_match
    if chosen is not None and all_boards is not True:
        return [(chosen, pcbs[chosen])]
    if all_boards is False:
        return [(0, pcbs[0])]
    return list(enumerate(pcbs))


def _match_after_pcb(before_idx: int, before_pcb: PcbModel, after_pcbs: list[PcbModel]) -> PcbModel:
    """Match a board from `compare_after` by filename (unique in project), title, index, or single fallback."""
    b_name = before_pcb.pcb_path.name.lower()
    for p in after_pcbs:
        if p.pcb_path.name.lower() == b_name:
            return p
    b_title = before_pcb.title.strip().lower()
    title_hits = [p for p in after_pcbs if p.title.strip().lower() == b_title]
    if len(title_hits) == 1:
        return title_hits[0]
    if 0 <= before_idx < len(after_pcbs):
        return after_pcbs[before_idx]
    if len(after_pcbs) == 1:
        return after_pcbs[0]
    raise ValueError(f"对比目标中无法匹配板卡 {before_pcb.title} (index={before_idx})")


def _aggregate_metrics(items: list[dict[str, Any]]) -> dict[str, Any]:
    totals: dict[str, Any] = {}
    for m in items:
        for k, v in m.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                totals[k] = totals.get(k, 0) + v
    return totals


def _write_multi_board_index_html(
    *,
    out_path: Path,
    project_name: str,
    board_reports: list[dict[str, Any]],
    compare_mode: bool,
    before_totals: dict[str, Any],
    after_totals: dict[str, Any] | None,
) -> int:
    """Generate a zero-CDN standalone HTML summary index linking each per-board HTML report."""
    esc = lambda v: html.escape(str(v), quote=True)
    rows: list[str] = []
    for br in board_reports:
        bm = br.get("before_metrics") or {}
        am = br.get("after_metrics") or {}
        rel_href = Path(str(br["out"])).name

        def _fmt(key: str) -> str:
            bv = bm.get(key, 0)
            if compare_mode and am:
                av = am.get(key, bv)
                return f"{bv} → <b>{av}</b>" if av != bv else str(bv)
            return str(bv)

        rows.append(
            "<tr>"
            f"<td>#{br['pcb_index']}</td>"
            f"<td><b>{esc(br['board_title'])}</b></td>"
            f"<td>{_fmt('silk_conflicts')}</td>"
            f"<td>{_fmt('angles_total')}</td>"
            f"<td>{_fmt('decouple_issues')}</td>"
            f"<td>{_fmt('diff_warns')}</td>"
            f"<td>{_fmt('m5_issues')}</td>"
            f'<td><a href="{esc(rel_href)}">查看分板报告</a></td>'
            "</tr>"
        )

    mode_badge = "多板前后对比汇总" if compare_mode else "多板红线诊断汇总"
    doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>LayoutPolish 多板汇总报告 — {esc(project_name)}</title>
<style>
  body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; background:#070b12; color:#e2e8f0; }}
  .wrap {{ max-width:1180px; margin:0 auto; padding:24px; }}
  h1 {{ margin:0 0 6px; font-size:20px; }}
  .meta {{ color:#94a3b8; font-size:13px; margin-bottom:18px; }}
  .card {{ background:#0f172a; border:1px solid #1e293b; border-radius:10px; padding:16px; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; }}
  th, td {{ text-align:left; padding:10px 12px; border-bottom:1px solid #1e293b; }}
  th {{ color:#94a3b8; background:#0b1220; }}
  a {{ color:#38bdf8; text-decoration:none; font-weight:600; }}
  a:hover {{ text-decoration:underline; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>LayoutPolish Agent — {esc(mode_badge)}</h1>
  <div class="meta">工程：<b>{esc(project_name)}</b> · 板卡数量：{len(board_reports)} · 丝印冲突汇总：{before_totals.get('silk_conflicts', 0)}{f" → {after_totals.get('silk_conflicts', 0)}" if after_totals else ""} · M5 告警汇总：{before_totals.get('m5_issues', 0)}</div>
  <div class="card">
    <table>
      <thead><tr><th>序号</th><th>板卡名称</th><th>M1 丝印冲突</th><th>M2 直角/锐角</th><th>M3 去耦</th><th>M4 差分超差</th><th>M5 地平面</th><th>详情</th></tr></thead>
      <tbody>{"".join(rows)}</tbody>
    </table>
  </div>
</div>
</body>
</html>
"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(doc, encoding="utf-8", newline="\n")
    return len(doc.encode("utf-8"))


def run_report(
    target: str | Path,
    *,
    out: str | Path,
    compare_after: str | Path | None = None,
    max_decouple_mm: float = 5.0,
    max_gnd_via_mm: float = 3.0,
    max_skew_mm: float = 2.0,
    board_margin_mil: float = 8.0,
    vendor: str = "rules",
    timeout: int = 35,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
    all_boards: bool | None = None,
) -> dict[str, Any]:
    """Generate standalone SVG/HTML diagnostic/comparison report(s) with multi-PCB support."""
    endpoint = None if vendor.lower() == "rules" else resolve_endpoint(vendor)
    if vendor.lower() != "rules" and endpoint is None:
        raise ValueError(f"未知模型厂商：{vendor}")

    proj_name, before_pcbs, before_sch = resolve_project_models(target)
    if not before_pcbs:
        raise FileNotFoundError(f"工程 {target} 中未找到 PCB 文件")

    selected = _select_pcbs_for_report(
        before_pcbs,
        pcb_index=pcb_index,
        pcb_title=pcb_title,
        all_boards=all_boards,
    )

    after_pcbs: list[PcbModel] | None = None
    after_sch: SchematicModel | None = None
    if compare_after is not None:
        after_name, after_pcbs, after_sch = resolve_project_models(compare_after)
        if not after_pcbs:
            raise FileNotFoundError(f"对比目标 {compare_after} 中未找到 PCB 文件")
        if before_sch is None and after_sch is not None:
            before_sch = after_sch
            proj_name = after_name

    out_path = Path(out)
    audit_kw = {
        "max_decouple_mm": max_decouple_mm,
        "max_gnd_via_mm": max_gnd_via_mm,
        "max_skew_mm": max_skew_mm,
        "board_margin_mil": board_margin_mil,
        "endpoint": endpoint,
        "timeout": timeout,
    }

    if len(selected) == 1:
        b_idx, before_pcb = selected[0]
        before_snap = _audit_single_snapshot(before_pcb, before_sch, **audit_kw)
        after_snap: BoardAuditSnapshot | None = None
        if after_pcbs is not None:
            after_pcb = _match_after_pcb(b_idx, before_pcb, after_pcbs)
            after_snap = _audit_single_snapshot(
                after_pcb,
                after_sch if after_sch is not None else before_sch,
                **audit_kw,
            )
        res = generate_html_report(project_name=proj_name, before=before_snap, out_path=out_path, after=after_snap)
        payload = res.to_dict()
        payload["pcb_count"] = len(before_pcbs)
        payload["selected_pcb_index"] = b_idx
        payload["multi_board"] = False
        payload["boards"] = [{**res.to_dict(), "pcb_index": b_idx}]
        return payload

    # Multi-PCB project: emit one standalone report per board + an index HTML summary at `out`
    board_reports: list[dict[str, Any]] = []
    suffix = out_path.suffix or ".html"
    stem = out_path.stem or "layout_polish_report"
    for b_idx, before_pcb in selected:
        before_snap = _audit_single_snapshot(before_pcb, before_sch, **audit_kw)
        after_snap = None
        if after_pcbs is not None:
            after_pcb = _match_after_pcb(b_idx, before_pcb, after_pcbs)
            after_snap = _audit_single_snapshot(
                after_pcb,
                after_sch if after_sch is not None else before_sch,
                **audit_kw,
            )
        slug = _slugify_board_name(before_pcb.title, f"pcb{b_idx + 1}")
        board_out = out_path.parent / f"{stem}_board{b_idx + 1}_{slug}{suffix}"
        res = generate_html_report(project_name=proj_name, before=before_snap, out_path=board_out, after=after_snap)
        item = res.to_dict()
        item["pcb_index"] = b_idx
        board_reports.append(item)

    before_totals = _aggregate_metrics([b["before_metrics"] for b in board_reports])
    after_totals = (
        _aggregate_metrics([b["after_metrics"] for b in board_reports if b.get("after_metrics")])
        if after_pcbs is not None
        else None
    )
    delta_totals = (
        {k: after_totals[k] - before_totals[k] for k in before_totals if k in after_totals}
        if after_totals is not None
        else None
    )
    index_bytes = _write_multi_board_index_html(
        out_path=out_path,
        project_name=proj_name,
        board_reports=board_reports,
        compare_mode=after_pcbs is not None,
        before_totals=before_totals,
        after_totals=after_totals,
    )
    return {
        "ok": True,
        "project": proj_name,
        "board_title": ", ".join(b["board_title"] for b in board_reports),
        "out": str(out_path),
        "compare_mode": after_pcbs is not None,
        "html_bytes": index_bytes,
        "multi_board": True,
        "pcb_count": len(before_pcbs),
        "board_count": len(board_reports),
        "before_metrics": before_totals,
        "after_metrics": after_totals,
        "delta_metrics": delta_totals,
        "boards": board_reports,
    }


def run_advise(
    target: str | Path,
    *,
    focus: str = "M3",
    vendor: str = "rules",
    pcb_index: int | None = None,
    pcb_title: str | None = None,
    max_decouple_mm: float = 5.0,
    max_gnd_via_mm: float = 3.0,
    max_skew_mm: float = 2.0,
    board_margin_mil: float = 8.0,
    timeout: int = 35,
) -> dict[str, Any]:
    """Generate zero-hallucination M2-M5 remediation advice for a target PCB board."""
    focus_u = focus.strip().upper()
    if focus_u not in {"M2", "M3", "M4", "M5"}:
        raise ValueError(f"不支持的聚焦模块：{focus}（可选：M2, M3, M4, M5）")
    endpoint = None if vendor.lower() == "rules" else resolve_endpoint(vendor)
    if vendor.lower() != "rules" and endpoint is None:
        raise ValueError(f"未知模型厂商：{vendor}")

    report = build_audit_report(
        target,
        max_decouple_mm=max_decouple_mm,
        max_gnd_via_mm=max_gnd_via_mm,
        max_skew_mm=max_skew_mm,
        board_margin_mil=board_margin_mil,
        timeout=timeout,
    )
    boards = report.get("boards") or []
    if not boards:
        raise FileNotFoundError(f"工程 {target} 中未找到 PCB 文件")

    chosen_idx = 0
    if pcb_index is not None:
        if pcb_index < 0 or pcb_index >= len(boards):
            raise ValueError(f"pcb_index 超出范围：{pcb_index}（有效范围 0..{len(boards) - 1}）")
        chosen_idx = pcb_index
    elif pcb_title is not None and pcb_title.strip():
        needle = pcb_title.strip().lower()
        found = next((i for i, b in enumerate(boards) if str(b.get("pcb_title", "")).strip().lower() == needle), None)
        if found is None:
            raise ValueError(f"未找到匹配的 PCB 板卡：{pcb_title}")
        chosen_idx = found

    advice = generate_focused_advice(boards[chosen_idx], focus_u, endpoint=endpoint, timeout=timeout)
    return {
        "ok": True,
        "project": report["project"],
        "pcb_index": chosen_idx,
        "pcb_title": boards[chosen_idx]["pcb_title"],
        "board_count": len(boards),
        **advice,
    }


def _normalize_workflow_steps(
    *,
    plan: WorkflowPlan | None,
    instruction: str | None,
    steps: list[str | dict[str, Any] | WorkflowStep] | None,
) -> tuple[list[WorkflowStep], WorkflowPlan | None]:
    if plan is not None:
        return list(plan.steps), plan
    if steps is not None:
        out: list[WorkflowStep] = []
        has_write = False
        for item in steps:
            if isinstance(item, WorkflowStep):
                step = item
            elif isinstance(item, str):
                cmd = item.strip().lower()
                if cmd not in COMMAND_SPECS:
                    raise ValueError(f"未知工作流步骤：{item}")
                step = WorkflowStep(command=cmd, compare_with_initial=(cmd == "report" and has_write))
            elif isinstance(item, dict):
                cmd = str(item.get("command") or "").strip().lower()
                if cmd not in COMMAND_SPECS:
                    raise ValueError(f"未知工作流步骤：{cmd}")
                step = WorkflowStep(
                    command=cmd,
                    options=dict(item.get("options") or {}),
                    dry_run=item.get("dry_run"),
                    label=str(item.get("label") or ""),
                    compare_with_initial=bool(item.get("compare_with_initial", cmd == "report" and has_write)),
                )
            else:
                raise ValueError(f"无效的工作流步骤定义：{item!r}")
            if COMMAND_SPECS.get(step.command, {}).get("writes"):
                has_write = True
            out.append(step)
        return out, None
    if instruction is not None and instruction.strip():
        planned = plan_workflow_by_rules(instruction)
        return list(planned.steps), planned
    default_steps = [
        WorkflowStep(command=cmd, compare_with_initial=(cmd == "report"))
        for cmd in WORKFLOW_PRESETS["full_polish"]
    ]
    return default_steps, None


def _snapshot_target_for_compare(target_path: Path, snap_root: Path) -> Path:
    """Copy `.eprj3` directory or single `.epcb2` file as a read-only pre-pipeline baseline."""
    if target_path.is_dir():
        dst = snap_root / target_path.name
        shutil.copytree(target_path, dst)
        return dst
    if target_path.suffix.lower() == ".eprj3" and target_path.is_file():
        dst_dir = snap_root / target_path.parent.name
        shutil.copytree(target_path.parent, dst_dir)
        return dst_dir / target_path.name
    dst_file = snap_root / target_path.name
    shutil.copy2(target_path, dst_file)
    return dst_file


def run_workflow_pipeline(
    target: str | Path,
    *,
    plan: WorkflowPlan | None = None,
    instruction: str | None = None,
    steps: list[str | dict[str, Any] | WorkflowStep] | None = None,
    dry_run: bool = True,
    vendor: str = "rules",
    report_out: str | Path | None = None,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
    all_boards: bool | None = None,
    lceda_bin: str | None = None,
    validate: bool = True,
    stop_on_error: bool = True,
    timeout: int = 35,
    backup_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Execute a multi-step LayoutPolish workflow sequentially with automatic before/after snapshot capture."""
    resolved_steps, planned_obj = _normalize_workflow_steps(plan=plan, instruction=instruction, steps=steps)
    if not resolved_steps:
        raise ValueError("未能规划出可执行的工作流步骤")

    target_path = Path(target)
    t_total = time.perf_counter()
    notices: list[str] = []
    if planned_obj is not None and planned_obj.errors:
        notices.extend(planned_obj.errors)

    has_real_write_before_report = False
    seen_real_write = False
    for step in resolved_steps:
        step_writes = bool(COMMAND_SPECS.get(step.command, {}).get("writes"))
        step_dry = dry_run if step.dry_run is None else bool(step.dry_run)
        if step_writes and not step_dry:
            seen_real_write = True
        if step.command == "report" and seen_real_write and "compare_after" not in step.options:
            has_real_write_before_report = True

    snap_ctx: tempfile.TemporaryDirectory[str] | None = None
    baseline_target: Path | None = None
    step_records: list[dict[str, Any]] = []
    all_ok = True

    try:
        if has_real_write_before_report and target_path.exists():
            snap_ctx = tempfile.TemporaryDirectory(prefix="layout_polish_pipeline_")
            baseline_target = _snapshot_target_for_compare(target_path, Path(snap_ctx.name))

        writes_executed = False
        for idx, step in enumerate(resolved_steps):
            cmd = step.command
            opts = dict(step.options)
            step_writes = bool(COMMAND_SPECS.get(cmd, {}).get("writes"))
            step_dry = (dry_run if step.dry_run is None else bool(step.dry_run)) if step_writes else False
            t0 = time.perf_counter()
            try:
                if cmd == "audit":
                    res = build_audit_report(
                        target_path,
                        vendor=str(opts.pop("vendor", vendor)),
                        timeout=int(opts.pop("timeout", timeout)),
                        **opts,
                    )
                elif cmd == "silkscreen":
                    res = run_silkscreen(
                        target_path,
                        dry_run=step_dry,
                        validate=bool(opts.pop("validate", validate)),
                        backup_dir=opts.pop("backup_dir", backup_dir),
                        lceda_bin=lceda_bin,
                        **opts,
                    )
                    if not step_dry:
                        writes_executed = True
                elif cmd == "pin-labels":
                    res = run_pin_labels(
                        target_path,
                        vendor=str(opts.pop("vendor", vendor)),
                        dry_run=step_dry,
                        validate=bool(opts.pop("validate", validate)),
                        backup_dir=opts.pop("backup_dir", backup_dir),
                        timeout=int(opts.pop("timeout", timeout)),
                        lceda_bin=lceda_bin,
                        **opts,
                    )
                    if not step_dry:
                        writes_executed = True
                elif cmd == "chamfer":
                    res = run_chamfer(
                        target_path,
                        dry_run=step_dry,
                        validate=bool(opts.pop("validate", validate)),
                        backup_dir=opts.pop("backup_dir", backup_dir),
                        lceda_bin=lceda_bin,
                        **opts,
                    )
                    if not step_dry:
                        writes_executed = True
                elif cmd == "report":
                    out_opt = opts.pop("out", None) or report_out
                    if out_opt is None:
                        stem = _slugify_board_name(target_path.stem, "board")
                        out_opt = Path(tempfile.gettempdir()) / "layout_polish_reports" / f"{stem}_pipeline_report.html"
                    compare_after_opt = opts.pop("compare_after", None)
                    report_src: Path = target_path
                    if compare_after_opt is None and baseline_target is not None and writes_executed:
                        report_src = baseline_target
                        compare_after_opt = target_path
                    elif compare_after_opt is None and step.compare_with_initial and not writes_executed:
                        notices.append("dry_run 模式未修改磁盘文件，report 步骤生成当前状态红线诊断报告")
                    res = run_report(
                        report_src,
                        out=out_opt,
                        compare_after=compare_after_opt,
                        vendor=str(opts.pop("vendor", vendor)),
                        timeout=int(opts.pop("timeout", timeout)),
                        pcb_index=opts.pop("pcb_index", pcb_index),
                        pcb_title=opts.pop("pcb_title", pcb_title),
                        all_boards=opts.pop("all_boards", all_boards),
                        **opts,
                    )
                elif cmd == "advise":
                    res = run_advise(
                        target_path,
                        focus=str(opts.pop("focus", "M3")),
                        vendor=str(opts.pop("vendor", vendor)),
                        pcb_index=opts.pop("pcb_index", pcb_index),
                        pcb_title=opts.pop("pcb_title", pcb_title),
                        timeout=int(opts.pop("timeout", timeout)),
                        **opts,
                    )
                elif cmd == "validate":
                    res = run_validate(target_path, lceda_bin=lceda_bin)
                elif cmd == "doctor":
                    res = run_doctor(lceda_bin=lceda_bin)
                elif cmd == "projects":
                    res = {"projects": discover_projects(lceda_bin=lceda_bin)}
                else:
                    raise ValueError(f"工作流不支持步骤：{cmd}")

                step_records.append(
                    {
                        "index": idx,
                        "command": cmd,
                        "label": step.label,
                        "ok": True,
                        "dry_run": step_dry,
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000),
                        "result": res,
                    }
                )
            except Exception as exc:
                all_ok = False
                step_records.append(
                    {
                        "index": idx,
                        "command": cmd,
                        "label": step.label,
                        "ok": False,
                        "dry_run": step_dry,
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000),
                        "error": str(exc),
                    }
                )
                if stop_on_error:
                    break
    finally:
        if snap_ctx is not None:
            snap_ctx.cleanup()

    return {
        "ok": all_ok,
        "project": str(target_path),
        "dry_run": dry_run,
        "planned_steps": [s.command for s in resolved_steps],
        "completed_steps": sum(1 for r in step_records if r["ok"]),
        "total_steps": len(resolved_steps),
        "elapsed_ms": round((time.perf_counter() - t_total) * 1000),
        "notices": notices,
        "plan": planned_obj.to_dict() if planned_obj is not None else None,
        "steps": step_records,
    }


def run_validate(project: str | Path, *, lceda_bin: str | None = None) -> dict[str, Any]:
    """Run official `lceda-pro format validate` on every `.epcb2` of the project."""
    proj = load_eprj3_project(project)
    cli = LcedaCli(executable=lceda_bin)
    files: list[dict[str, Any]] = []
    all_ok = True
    for pf in proj.pcb_files:
        r = cli.validate_format(pf, lenient=True)
        val_ok = bool(r.ok and isinstance(r.value, dict) and r.value.get("ok"))
        all_ok = all_ok and val_ok
        files.append(
            {
                "file": str(pf),
                "cli_ok": r.ok,
                "format_ok": val_ok,
                "summary": (r.value or {}).get("summary") if isinstance(r.value, dict) else r.error,
            }
        )
    return {"project": proj.name, "all_ok": all_ok, "files": files}


def run_doctor(*, lceda_bin: str | None = None) -> dict[str, Any]:
    """Probe the local JLCEDA Pro CLI bridge (connection, run mode, sessions)."""
    cli = LcedaCli(executable=lceda_bin)
    doc_res = cli.doctor()
    mode_res = cli.mode_query()
    sess_res = cli.session_list()
    return {
        "executable": cli.executable,
        "ok": doc_res.ok,
        "doctor": doc_res.value if doc_res.ok else doc_res.error,
        "mode": mode_res.value if mode_res.ok else mode_res.error,
        "sessions": sess_res.value if sess_res.ok else sess_res.error,
    }


def _project_entry(manifest: Path, source: str, title: str | None = None) -> dict[str, Any]:
    return {
        "name": manifest.stem,
        "path": str(manifest.parent),
        "manifest": str(manifest),
        "source": source,
        "title": title,
    }


def discover_projects(
    *,
    samples_dirs: list[Path] | None = None,
    extra_paths: list[str] | None = None,
    lceda_bin: str | None = None,
    include_sessions: bool = True,
) -> list[dict[str, Any]]:
    """List candidate `.eprj3` projects: open EDA sessions first, then recent paths and samples."""
    found: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(manifest: Path, source: str, title: str | None = None) -> None:
        key = str(manifest.resolve()).lower()
        if key in seen or not manifest.is_file():
            return
        seen.add(key)
        found.append(_project_entry(manifest, source, title))

    if include_sessions:
        try:
            sess = LcedaCli(executable=lceda_bin, timeout=15).session_list()
            sessions = sess.value if sess.ok and isinstance(sess.value, list) else []
            for s in sessions:
                p = s.get("path") if isinstance(s, dict) else None
                if p and s.get("status") == "alive" and str(p).lower().endswith(".eprj3"):
                    add(Path(p), "eda-session", s.get("title"))
        except (OSError, ValueError, subprocess.SubprocessError):
            pass  # EDA not installed / not running: sessions are optional

    for raw in extra_paths or []:
        p = Path(raw)
        manifests = [p] if p.suffix.lower() == ".eprj3" else sorted(p.glob("*.eprj3")) if p.is_dir() else []
        for m in manifests:
            add(m, "recent")

    for sdir in samples_dirs if samples_dirs is not None else [REPO_ROOT / "samples", Path.cwd() / "samples"]:
        if sdir.is_dir():
            for m in sorted(sdir.glob("*/*.eprj3")):
                if not m.parent.name.startswith("_"):
                    add(m, "samples")
    return found
