"""Report and advice orchestration (audit snapshots, HTML/multi-board index, remediation advice).

Extracted from services.py; public callers keep importing layout_polish.services.
"""
from __future__ import annotations

import copy
import html
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from layout_polish.agent.context_packet import (
    EngineeringContextPacket,
    build_engineering_context_packet,
    chunk_context_packets,
    merge_batch_summaries,
)
from layout_polish.agent.intent import (
    COMMAND_SPECS,
    WORKFLOW_PRESETS,
    WorkflowPlan,
    WorkflowStep,
    plan_workflow_by_rules,
)
from layout_polish.agent.llm_client import RECOMMENDED_VENDOR, resolve_endpoint
from layout_polish.agent.module_registry import (
    EXECUTED,
    FAILED,
    MISSING_DEPENDENCY,
    SKIPPED_NOT_REQUESTED,
    TIMED_OUT,
    aggregate_board_module_statuses,
    make_status_entry,
    normalize_requested_modules,
    resolve_requested_modules,
)
from layout_polish.agent.recommender import build_board_recommendations, generate_focused_advice
from layout_polish.board_context import board_context
from layout_polish.bridge.drc_gate import capture_drc_snapshot, compare_drc_snapshots
from layout_polish.bridge.lceda_cli import LcedaCli, compatibility_matrix
from layout_polish.checkers.aggregator import (
    aggregate_findings,
    project_bom_findings,
    project_m6_findings,
    project_schematic_findings,
)
from layout_polish.checkers.bom_gate import audit_bom_gate
from layout_polish.checkers.constraint_checks import build_constraint_resolution_context
from layout_polish.checkers.constraint_sheet import ConstraintSheetStore
from layout_polish.checkers.cross_layer import build_cross_layer_topology
from layout_polish.checkers.decoupling import audit_decoupling
from layout_polish.checkers.diff_pair import DiffPairAuditResult, audit_diff_pairs
from layout_polish.checkers.ground_plane import check_ground_system
from layout_polish.checkers.multilayer_config import (
    MultilayerConfig,
    load_multilayer_config,
    resolve_multilayer_context,
)
from layout_polish.checkers.right_angle import check_right_angles
from layout_polish.checkers.role_overrides import RoleOverrideFile, load_role_overrides
from layout_polish.checkers.schematic import audit_schematic
from layout_polish.checkers.smt_cost import analyze_project_smt_cost
from layout_polish.service_contracts import AuditExitVerdict
from layout_polish.checkers.stitching import assess_layer_change_stitching
from layout_polish.checkers.tapeout import audit_tapeout
from layout_polish.finding_contract import alert_counts
from layout_polish.optimizers.chamfer import chamfer_pcb
from layout_polish.optimizers.gnd_vias import place_gnd_vias
from layout_polish.optimizers.pin_labels import generate_pin_labels
from layout_polish.optimizers.silkscreen import audit_silkscreen, optimize_silkscreen
from layout_polish.audit_log import AuditLog, AuditLogError, file_sha256, project_stream_key, token_hash
from layout_polish.egress import (
    authorize_egress,
    authorized_endpoint,
    manifest_for_endpoint,
)
from layout_polish.execution_state import (
    ExecutionState,
    build_project_state_snapshot,
    consume_token_nonce,
    is_token_nonce_consumed,
    normalize_execution_state,
    reconcile_disk_state,
)
from layout_polish.execution_token import canonical_hash, fingerprint_paths, issue_token, ops_hash, verify_token
from layout_polish.onsite.identify import pair_schematic
from layout_polish.parser.epcb2_writer import Epcb2ValidationError, restore_snapshot
from layout_polish.parser.eprj3_loader import (
    Eprj3Project,
    PcbModel,
    invalidate_parse_cache,
    load_eprj3_project,
    load_pcb_file,
)
from layout_polish.parser.esch2_loader import SchematicModel
from layout_polish.report.assembly_drawing import generate_assembly_drawing
from layout_polish.report.html_report import BoardAuditSnapshot, generate_html_report
from layout_polish.verification import attach_scope, verification_scope
from layout_polish.write_lease import (
    LeaseBusy, LeaseExpiredUnknown, acquire_lease, claim_request,
)
from layout_polish.selective import (
    Finding,
    FindingCollection,
    Selection,
    allowlist_for_command,
    board_domain,
    collect_findings,
    finalize_finding_ids,
    findings_for_designator,
    precheck_selection,
    select_all_fixable,
    validate_selection,
)

from layout_polish.service_audit import (
    _audit_boards_before,
    _audit_begin,
    _board_audit_summary,
    _audit_finish,
    _audit_preview,
)
from layout_polish.write_transaction import (
    _acquire_write_lease,
    _attach_state_snapshot,
    _check_expected_fingerprint,
    _lease_key,
    _lease_release,
    _open_outline_refusal,
    _selective_transaction_finish,
    _transaction_begin,
    _transaction_rollback,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


from layout_polish.services import (
    _egress_gate,
    _m5_diff_nets,
    _resolve_project_models,
    build_audit_report,
)

def _resolve_multilayer_config_arg(
    value: MultilayerConfig | str | Path | None,
) -> MultilayerConfig | None:
    """Normalise the ``multilayer_config`` argument of the service entries.

    ``None`` = defaults; a ``MultilayerConfig`` is used as-is; a path is
    loaded from JSON (``load_multilayer_config`` raises
    ``MultilayerConfigError`` on a missing/invalid file, so a bad config
    fails loudly instead of silently degrading the audit).
    """
    if value is None or isinstance(value, MultilayerConfig):
        return value
    if isinstance(value, (str, Path)):
        config, _status = load_multilayer_config(value)
        return config
    raise TypeError(f"multilayer_config must be a MultilayerConfig, a path or None, got {type(value).__name__}")


def _board_schematic(proj: Eprj3Project, pcb: PcbModel) -> SchematicModel | None:
    """The schematic sheet for one PCB: its paired sheet when the project
    pairs by designator set, else the merged project schematic.

    Multi-board projects repeat designators across boards, and the merged
    schematic keeps only the first sheet's component per designator, so
    model resolution (and the M3/M5 datasheet checks built on it) would use
    the wrong chip -- e.g. on Lin Hai the main board's connector U4 was
    read as an ME6210 LDO and the power board's buck U1 as an LDO. Pairing
    per board fixes that. Single-board and unpaired projects fall back to
    the merged schematic and are byte-identical.
    """
    if proj.schematic is None:
        return None
    sheet, _pairing = pair_schematic(pcb, list(proj.schematics or []))
    return sheet if sheet is not None else proj.schematic


def _schematic_model_maps(
    schematic: SchematicModel | None,
    constraint_sheets: ConstraintSheetStore | None,
) -> tuple[dict[str, str] | None, dict[str, str] | None]:
    """Build (component_models, schematic_values) from a schematic.

    Returns (None, None) only when no schematic is available.  Values/models
    are board evidence (M3 combinations use them); the datasheet check
    itself stays gated by constraint_sheets downstream.  Models come from the schematic
    (``display_model``: part_number -> device_title -> symbol_title ->
    value); PCB components carry no model attrs.  Values are the schematic
    ``value`` strings ("10uF", "22uH") feeding the cap/inductor value
    checks.
    """
    if schematic is None:
        return None, None
    comp_models = {
        des: sc.display_model for des, sc in schematic.components.items()
    }
    sch_values = {
        des: sc.value for des, sc in schematic.components.items() if sc.value
    }
    return comp_models, sch_values


def _audit_single_snapshot(
    pcb: PcbModel,
    schematic: SchematicModel | None,
    *,
    max_decouple_mm: float = 5.0,
    max_gnd_via_mm: float = 3.0,
    max_skew_mm: float | None = None,
    board_margin_mil: float = 8.0,
    endpoint: Any = None,
    timeout: int = 35,
    constraint_sheets: ConstraintSheetStore | None = None,
    multilayer_config: MultilayerConfig | str | Path | None = None,
) -> BoardAuditSnapshot:
    mcfg = _resolve_multilayer_config_arg(multilayer_config)
    with board_context(pcb):
        silk = audit_silkscreen(pcb, board_margin_mil=board_margin_mil)
        angles = check_right_angles(pcb)
        comp_models, sch_values = _schematic_model_maps(schematic, constraint_sheets)
        decouple = audit_decoupling(
            pcb,
            max_dist_mm=max_decouple_mm,
            max_gnd_via_dist_mm=max_gnd_via_mm,
            constraint_sheets=constraint_sheets,
            component_models=comp_models,
            schematic_values=sch_values,
            multilayer_config=mcfg,
        )
        diff_audit = audit_diff_pairs(
            pcb,
            schematic=schematic,
            warn_skew_mm=max_skew_mm,
            endpoint=endpoint,
            timeout=timeout,
            multilayer_config=mcfg,
        )
        diff_nets = _m5_diff_nets(pcb, schematic, diff_audit)
        gnd = check_ground_system(
            pcb,
            schematic,
            diff_pair_nets=diff_nets,
            endpoint=endpoint,
            timeout=timeout,
            constraint_sheets=constraint_sheets,
            multilayer_config=mcfg,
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
    max_skew_mm: float | None = None,
    board_margin_mil: float = 8.0,
    vendor: str = "rules",
    timeout: int = 35,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
    all_boards: bool | None = None,
    multilayer_config: MultilayerConfig | str | Path | None = None,
    allow_cloud_egress: bool = False,
    egress_confirmation_ids: Any = None,
    audit_log: Any = None,
    egress_entrypoint: str = "service",
    consent_store: Any = None,
) -> dict[str, Any]:
    """Generate standalone SVG/HTML diagnostic/comparison report(s) with multi-PCB support."""
    endpoint = None if vendor.lower() == "rules" else resolve_endpoint(vendor)
    if vendor.lower() != "rules" and endpoint is None:
        raise ValueError(f"未知模型厂商：{vendor}")

    proj_name, before_proj, before_pcbs, before_sch = _resolve_project_models(target)
    if not before_pcbs:
        raise FileNotFoundError(f"工程 {target} 中未找到 PCB 文件")

    selected = _select_pcbs_for_report(
        before_pcbs,
        pcb_index=pcb_index,
        pcb_title=pcb_title,
        all_boards=all_boards,
    )

    after_proj: Eprj3Project | None = None
    after_pcbs: list[PcbModel] | None = None
    after_sch: SchematicModel | None = None
    if compare_after is not None:
        after_name, after_proj, after_pcbs, after_sch = _resolve_project_models(compare_after)
        if not after_pcbs:
            raise FileNotFoundError(f"对比目标 {compare_after} 中未找到 PCB 文件")
        if before_sch is None and after_sch is not None:
            before_sch = after_sch
            proj_name = after_name

    endpoint, egress_info = _egress_gate(
        endpoint, purpose="audit_semantics", pcbs=before_pcbs,
        allow_cloud_egress=allow_cloud_egress,
        egress_confirmation_ids=egress_confirmation_ids,
        audit_log=audit_log, entrypoint=egress_entrypoint,
        consent_store=consent_store)
    out_path = Path(out)
    audit_kw = {
        "max_decouple_mm": max_decouple_mm,
        "max_gnd_via_mm": max_gnd_via_mm,
        "max_skew_mm": max_skew_mm,
        "board_margin_mil": board_margin_mil,
        "endpoint": endpoint,
        "timeout": timeout,
        "multilayer_config": multilayer_config,
    }

    if len(selected) == 1:
        b_idx, before_pcb = selected[0]
        # Per-board schematic (same pattern as build_audit_report_for_project):
        # the merged schematic misresolves repeated designators across boards
        # (Lin Hai main-board connector U4 read as an ME6210 LDO). Single-board
        # and unpaired projects fall back to the merged schematic and are
        # byte-identical. The compare-after board pairs against its own project.
        before_board_sch = _board_schematic(before_proj, before_pcb) if before_proj is not None else before_sch
        before_snap = _audit_single_snapshot(before_pcb, before_board_sch, **audit_kw)
        after_snap: BoardAuditSnapshot | None = None
        if after_pcbs is not None:
            after_pcb = _match_after_pcb(b_idx, before_pcb, after_pcbs)
            after_board_sch = (
                _board_schematic(after_proj, after_pcb)
                if after_proj is not None
                else (after_sch if after_sch is not None else before_sch)
            )
            after_snap = _audit_single_snapshot(after_pcb, after_board_sch, **audit_kw)
        res = generate_html_report(project_name=proj_name, before=before_snap, out_path=out_path, after=after_snap)
        payload = res.to_dict()
        payload["pcb_count"] = len(before_pcbs)
        payload["selected_pcb_index"] = b_idx
        payload["multi_board"] = False
        payload["boards"] = [{**res.to_dict(), "pcb_index": b_idx}]
        payload["egress"] = egress_info
        payload["notices"] = [egress_info["notice"]] if egress_info.get("notice") else []
        return payload

    # Multi-PCB project: emit one standalone report per board + an index HTML summary at `out`
    board_reports: list[dict[str, Any]] = []
    suffix = out_path.suffix or ".html"
    stem = out_path.stem or "layout_polish_report"
    for b_idx, before_pcb in selected:
        before_board_sch = _board_schematic(before_proj, before_pcb) if before_proj is not None else before_sch
        before_snap = _audit_single_snapshot(before_pcb, before_board_sch, **audit_kw)
        after_snap = None
        if after_pcbs is not None:
            after_pcb = _match_after_pcb(b_idx, before_pcb, after_pcbs)
            after_board_sch = (
                _board_schematic(after_proj, after_pcb)
                if after_proj is not None
                else (after_sch if after_sch is not None else before_sch)
            )
            after_snap = _audit_single_snapshot(after_pcb, after_board_sch, **audit_kw)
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
        "egress": egress_info,
        "notices": [egress_info["notice"]] if egress_info.get("notice") else [],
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
    max_skew_mm: float | None = None,
    board_margin_mil: float = 8.0,
    timeout: int = 35,
    allow_cloud_egress: bool = False,
    egress_confirmation_ids: Any = None,
    audit_log: Any = None,
    egress_entrypoint: str = "service",
    consent_store: Any = None,
    aggregate: bool = False,
    context_packet: bool | dict[str, Any] | EngineeringContextPacket | None = None,
    target_finding_ids: Any = None,
    target_designators: Any = None,
    target_nets: Any = None,
    max_chars: int = 12000,
    constraint_sheets: ConstraintSheetStore | None = None,
    modules: Any = None,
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
        constraint_sheets=constraint_sheets,
        aggregate=aggregate or bool(context_packet),
        modules=modules,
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

    _name, _proj, _pcbs, _sch = _resolve_project_models(target)
    endpoint, egress_info = _egress_gate(
        endpoint, purpose="advise", pcbs=_pcbs,
        allow_cloud_egress=allow_cloud_egress,
        egress_confirmation_ids=egress_confirmation_ids,
        audit_log=audit_log, entrypoint=egress_entrypoint,
        consent_store=consent_store)

    packet_extra: dict[str, Any] = {}
    if context_packet:
        target_pcb = _pcbs[chosen_idx] if chosen_idx < len(_pcbs) else _pcbs[0]
        target_sch = _board_schematic(_proj, target_pcb) if _proj is not None else _sch
        board_dict = boards[chosen_idx]
        if isinstance(context_packet, dict) and "packet_id" in context_packet:
            pkt_dict = dict(context_packet)
            batches_dicts = [pkt_dict]
        else:
            if isinstance(context_packet, EngineeringContextPacket):
                pkt = context_packet
                tr = pkt.traceability or {}
                fids_arg = target_finding_ids or tr.get("finding_ids")
                des_arg = target_designators or tr.get("anchor_designators")
                nets_arg = target_nets or tr.get("anchor_nets")
                batches = (
                    chunk_context_packets(
                        target_pcb, board_summary=board_dict, schematic=target_sch,
                        constraint_sheets=constraint_sheets, task_focus=focus_u,
                        target_finding_ids=fids_arg, target_designators=des_arg,
                        target_nets=nets_arg, max_chars=max_chars,
                    )
                    if pkt.char_count > max_chars else [pkt]
                )
            else:
                coll = collect_findings(
                    target_pcb, target_sch,
                    max_decouple_mm=max_decouple_mm, max_gnd_via_mm=max_gnd_via_mm,
                    max_skew_mm=max_skew_mm, board_margin_mil=board_margin_mil,
                    constraint_sheets=constraint_sheets, modules=modules, _defer_cross_doc=True,
                )
                pkt_kw = dict(
                    board_summary=board_dict, finding_collection=coll,
                    cross_module=board_dict.get("cross_module"),
                    schematic=target_sch, constraint_sheets=constraint_sheets,
                    task_focus=focus_u, target_finding_ids=target_finding_ids,
                    target_designators=target_designators, target_nets=target_nets,
                    max_chars=max_chars,
                )
                pkt = build_engineering_context_packet(target_pcb, **pkt_kw)
                batches = chunk_context_packets(target_pcb, **pkt_kw) if pkt.char_count > max_chars else [pkt]
            pkt_dict = pkt.to_dict()
            batches_dicts = [b.to_dict() for b in batches]
        packet_extra["context_packet"] = pkt_dict
        packet_extra["context_batches"] = batches_dicts
        packet_extra["context_batch_count"] = len(batches_dicts)
        packet_extra["traceability"] = pkt_dict.get("traceability") or {}

    if endpoint is not None and packet_extra.get("context_batches") and len(packet_extra["context_batches"]) > 1:
        batches_dicts = packet_extra["context_batches"]
        batch_advices = [
            generate_focused_advice({**boards[chosen_idx], "context_packet": b}, focus_u, endpoint=endpoint, timeout=timeout)
            for b in batches_dicts
        ]
        advice = dict(batch_advices[0])
        _cm = boards[chosen_idx].get("cross_module") or {}
        merged = merge_batch_summaries(
            batch_advices, batches_dicts,
            pcb=_pcbs[chosen_idx] if chosen_idx < len(_pcbs) else _pcbs[0],
            deterministic_relations=_cm.get("evidence_relations") or _cm.get("relations") or (),
        )
        if merged["merged_summary"]:
            advice["llm_advice"] = merged["merged_summary"]
        packet_extra["merged_batch_advice"] = merged
    else:
        advice = generate_focused_advice(boards[chosen_idx], focus_u, endpoint=endpoint, timeout=timeout)

    if egress_info.get("notice"):
        advice = {**advice, "notices": [egress_info["notice"], *(advice.get("notices") or [])]}
    return {
        "ok": True,
        "egress": egress_info,
        "project": report["project"],
        "pcb_index": chosen_idx,
        "pcb_title": boards[chosen_idx]["pcb_title"],
        "board_count": len(boards),
        **advice,
        **packet_extra,
    }
