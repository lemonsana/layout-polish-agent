"""Validation, tapeout, BOM/schematic gates, discovery, doctor, state and staged-workflow facades.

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
    _build_m6_multilayer_summary,
    _collect_cross_doc_findings_for_modules,
    _resolve_project_models,
)
from layout_polish.service_report import (
    _board_schematic,
    _select_pcbs_for_report,
)
from layout_polish.service_selective import (
    run_selective_fix,
)
from layout_polish.service_writes import (
    _board_schematic_status,
)

LCEDA_INSTALL_HINT = (
    "请安装嘉立创 EDA 专业版 V4.1.70+ 并将其加入 PATH，或设置环境变量 LCEDA_PRO_BIN / 传入 --lceda-bin；"
    "若仅做离线预览与体检，请使用 --dry-run 或 audit / report。"
)


def run_validate(project: str | Path, *, lceda_bin: str | None = None) -> dict[str, Any]:
    """Run official `lceda-pro format validate` on every `.epcb2` of the project."""
    proj = load_eprj3_project(project)
    try:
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
        return {"ok": all_ok, "project": proj.name, "all_ok": all_ok, "files": files}
    except FileNotFoundError as exc:
        return {
            "ok": False,
            "all_ok": False,
            "project": proj.name,
            "code": "LCEDA_NOT_FOUND",
            "error": f"未找到 lceda-pro 可执行文件：{exc}",
            "hint": LCEDA_INSTALL_HINT,
            "files": [],
        }


def run_tapeout_check(
    target: str | Path,
    *,
    bom_path: str | Path | None = None,
    cpl_path: str | Path | None = None,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
    cpl_pos_tol_mm: float = 1.5,
    rot_tol_deg: float = 5.0,
) -> dict[str, Any]:
    """Lightweight three-way tapeout signoff (`.esch2`/`.epcb2`/BOM/CPL) with tri-state output.

    Uses the board's own paired schematic sheet (``_board_schematic_status``),
    so multi-board projects do not cross-contaminate designators across boards.
    """
    target_path = Path(target)
    name, proj, pcbs, merged_sch = _resolve_project_models(target_path)
    if not pcbs:
        raise FileNotFoundError(f"工程 {target} 中未找到 PCB 文件")

    selected = _select_pcbs_for_report(pcbs, pcb_index=pcb_index, pcb_title=pcb_title, all_boards=False)
    _idx, pcb = selected[0]
    schematic, pairing = _board_schematic_status(proj, pcb) if proj is not None else (merged_sch, "none")

    report = audit_tapeout(
        pcb,
        schematic,
        project_name=name,
        project_dir=_project_dir_for_target(target_path),
        bom_path=bom_path,
        cpl_path=cpl_path,
        cpl_pos_tol_mm=cpl_pos_tol_mm,
        rot_tol_deg=rot_tol_deg,
    )
    out = report.to_dict()
    out["schematic_pairing"] = pairing
    if pairing == "unpaired-merged-fallback":
        out.setdefault("warnings", []).append(
            "多板工程该板未配对到独立原理图页，已降级使用合并原理图（可能存在跨板位号重叠风险）"
        )
    return out


def _project_dir_for_target(target_path: Path) -> Path:
    """Directory searched for BOM/CPL sidecar files for a project target."""
    if target_path.is_dir():
        return target_path
    if target_path.suffix.lower() == ".eprj3":
        return target_path.parent
    if target_path.parent.name.lower() == "pcb":
        return target_path.parent.parent
    return target_path.parent


def run_schematic_check(
    target: str | Path,
    *,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
) -> dict[str, Any]:
    """Schematic-level audit (S1/S2/S3/S4/S5/S7) for one board of a project.

    Uses the board's own paired schematic sheet (``_board_schematic_status``),
    not the merged project schematic, so multi-board projects audit each
    board against its own sheet.
    """
    target_path = Path(target)
    name, proj, pcbs, _merged = _resolve_project_models(target_path)
    if not pcbs:
        raise FileNotFoundError(f"工程 {target} 中未找到 PCB 文件")
    selected = _select_pcbs_for_report(pcbs, pcb_index=pcb_index, pcb_title=pcb_title, all_boards=False)
    _idx, pcb = selected[0]
    schematic, pairing = _board_schematic_status(proj, pcb) if proj is not None else (None, "none")
    out = audit_schematic(schematic, pcb, project_name=name).to_dict()
    out["schematic_pairing"] = pairing
    if pairing == "unpaired-merged-fallback":
        out.setdefault("warnings", []).append(
            "多板工程该板未配对到独立原理图页，已降级使用合并原理图（可能存在跨板位号重叠风险）"
        )
    return out


def run_bom_gate(
    target: str | Path,
    *,
    bom_path: str | Path | None = None,
    cpl_path: str | Path | None = None,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
    require_bom: bool = False,
    strict: bool = False,
    cpl_pos_tol_mm: float = 1.5,
    rot_tol_deg: float = 5.0,
) -> dict[str, Any]:
    """BOM gate (G1-G7) for one board; missing external BOM is UNMEASURED.

    Resolves the board's own paired schematic sheet (``_board_schematic_status``)
    and surfaces ``schematic_pairing`` in the output.
    """
    target_path = Path(target)
    name, proj, pcbs, _merged = _resolve_project_models(target_path)
    if not pcbs:
        raise FileNotFoundError(f"工程 {target} 中未找到 PCB 文件")
    selected = _select_pcbs_for_report(pcbs, pcb_index=pcb_index, pcb_title=pcb_title, all_boards=False)
    _idx, pcb = selected[0]
    schematic, pairing = _board_schematic_status(proj, pcb) if proj is not None else (None, "none")
    report = audit_bom_gate(
        pcb,
        schematic,
        project_name=name,
        project_dir=_project_dir_for_target(target_path),
        bom_path=bom_path,
        cpl_path=cpl_path,
        require_bom=require_bom,
        strict=strict,
        cpl_pos_tol_mm=cpl_pos_tol_mm,
        rot_tol_deg=rot_tol_deg,
    )
    out = report.to_dict()
    out["schematic_pairing"] = pairing
    if pairing == "unpaired-merged-fallback":
        out.setdefault("warnings", []).append(
            "多板工程该板未配对到独立原理图页，已降级使用合并原理图（可能存在跨板位号重叠风险）"
        )
    return out


def _doctor_config_info() -> dict[str, Any]:
    """Config source + endpoint origin for doctor (P2-5; no key values)."""
    from layout_polish.agent.llm_client import env_file_security, resolve_llm_endpoint
    from layout_polish.egress import endpoint_origin

    info = env_file_security()
    try:
        ep = resolve_llm_endpoint()
        info["endpoint_origin"] = endpoint_origin(ep.base_url)
        info["endpoint_is_local"] = ep.is_local
        info["model"] = ep.model
    except Exception:
        info["endpoint_origin"] = ""
    return info


def run_doctor(*, lceda_bin: str | None = None) -> dict[str, Any]:
    """Probe the local JLCEDA Pro CLI bridge (connection, run mode, sessions)."""
    try:
        cli = LcedaCli(executable=lceda_bin)
        doc_res = cli.doctor()
        mode_res = cli.mode_query()
        sess_res = cli.session_list()
        from layout_polish.bridge.lceda_cli import assess_cli_version, parse_cli_version

        return {
            "executable": cli.executable,
            "ok": doc_res.ok,
            "doctor": doc_res.value if doc_res.ok else doc_res.error,
            "mode": mode_res.value if mode_res.ok else mode_res.error,
            "sessions": sess_res.value if sess_res.ok else sess_res.error,
            "compatibility": assess_cli_version(
                parse_cli_version(doc_res.value) if doc_res.ok else None),
            "compatibility_matrix": compatibility_matrix(),
            "config": _doctor_config_info(),
        }
    except FileNotFoundError as exc:
        return {
            "ok": False,
            "executable": None,
            "code": "LCEDA_NOT_FOUND",
            "error": f"未找到 lceda-pro 可执行文件：{exc}",
            "hint": LCEDA_INSTALL_HINT,
            "doctor": None,
            "mode": None,
            "sessions": None,
            "compatibility": None,
            "compatibility_matrix": compatibility_matrix(),
            "config": _doctor_config_info(),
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


def run_smt_cost(
    target: str | Path,
    *,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
) -> dict[str, Any]:
    """Read-only SMT Extended-to-Basic savings advisor (static catalog
    snapshot, zero egress; savings are estimates for human verification)."""
    return analyze_project_smt_cost(target, pcb_index=pcb_index, pcb_title=pcb_title)


def run_assembly(
    target: str | Path,
    *,
    out: str | Path | None = None,
    side: str = "both",
    format: str | None = None,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
) -> dict[str, Any]:
    """Export an offline interactive SVG/HTML assembly drawing.

    Writes exactly one file at ``out`` (or cwd when omitted); never
    modifies the project.  Visualization only, not manufacturing sign-off.
    """
    return generate_assembly_drawing(
        target, out=out, side=side, format=format,
        pcb_index=pcb_index, pcb_title=pcb_title,
    )


def _resolve_audit_log_arg(audit_log: Any) -> AuditLog | None:
    if audit_log is None or audit_log is True:
        return AuditLog()
    if audit_log is False:
        return None
    return audit_log if isinstance(audit_log, AuditLog) else AuditLog(audit_log)


def get_project_state_snapshot(
    target: str | Path | None = None,
    *,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
    entrypoint: str = "service",
    audit_log: Any = None,
    baseline_fingerprint: str | None = None,
    raw_state: str | None = None,
    ok: bool | None = None,
    freeze_reason: str = "",
    live_snapshot: Any = None,
    live_state_store: Any = None,
    live_link_store: Any = None,
) -> dict[str, Any]:
    """Return unified ProjectStateSnapshot for a disk project or Live Canvas snapshot."""
    log = _resolve_audit_log_arg(audit_log)
    if live_snapshot is not None or live_state_store is not None:
        snap = build_project_state_snapshot(
            entrypoint=entrypoint,
            baseline_fingerprint=baseline_fingerprint,
            raw_state=raw_state,
            ok=ok,
            freeze_reason=freeze_reason,
            live_snapshot=live_snapshot,
            live_state_store=live_state_store,
            live_link_store=live_link_store,
        )
        return {
            "ok": True,
            "project": snap.project_id,
            "canonical_state": snap.canonical_state,
            "reconcile_required": snap.reconcile_required,
            "lease_state": snap.lease_state,
            "current_fingerprint": snap.current_fingerprint,
            "state_snapshot": snap.to_dict(),
        }
    if target is None:
        raise ValueError("需要指定 target 工程路径或 live_snapshot")
    name, _proj, pcbs, _sch = _resolve_project_models(target)
    if pcbs and (pcb_index is not None or (pcb_title is not None and pcb_title.strip())):
        pcbs = [p for _idx, p in _select_pcbs_for_report(pcbs, pcb_index=pcb_index, pcb_title=pcb_title)]
    snap = build_project_state_snapshot(
        pcb_paths=[Path(p.pcb_path) for p in pcbs],
        board_title=pcbs[0].title if pcbs else "",
        entrypoint=entrypoint,
        baseline_fingerprint=baseline_fingerprint,
        raw_state=raw_state,
        ok=ok,
        freeze_reason=freeze_reason,
        audit_log=log,
    )
    return {
        "ok": True,
        "project": name,
        "canonical_state": snap.canonical_state,
        "reconcile_required": snap.reconcile_required,
        "lease_state": snap.lease_state,
        "current_fingerprint": snap.current_fingerprint,
        "state_snapshot": snap.to_dict(),
    }


def reconcile_project_state(
    target: str | Path,
    *,
    confirmed_by: str,
    expected_fingerprint: str,
    restore_backup: str | Path | None = None,
    note: str = "",
    pcb_index: int | None = None,
    pcb_title: str | None = None,
    entrypoint: str = "service",
    audit_log: Any = None,
    validate_format: bool = False,
    lceda_bin: str | None = None,
) -> dict[str, Any]:
    """Re-read disk PCB, validate structure, record reconcile event, and clear expired leases."""
    name, _proj, pcbs, _sch = _resolve_project_models(target)
    if pcbs and (pcb_index is not None or (pcb_title is not None and pcb_title.strip())):
        pcbs = [p for _idx, p in _select_pcbs_for_report(pcbs, pcb_index=pcb_index, pcb_title=pcb_title)]
    log = _resolve_audit_log_arg(audit_log)
    res = reconcile_disk_state(
        [Path(p.pcb_path) for p in pcbs],
        confirmed_by=confirmed_by,
        expected_fingerprint=expected_fingerprint,
        restore_backup=restore_backup,
        note=note,
        entrypoint=entrypoint,
        audit_log=log,
        validate_format=validate_format,
        lceda_bin=lceda_bin,
        board_title=pcbs[0].title if pcbs else "",
    )
    return {"project": name, **res}


def _build_workflow_adapter():
    from layout_polish.agent.workflow_engine import WorkflowServiceAdapter

    return WorkflowServiceAdapter(
        resolve_project_models=_resolve_project_models,
        board_schematic=_board_schematic,
        select_pcbs=_select_pcbs_for_report,
        collect_findings=collect_findings,
        aggregate_findings=aggregate_findings,
        build_recommendations=build_board_recommendations,
        run_selective_fix=run_selective_fix,
        collect_cross_doc=_collect_cross_doc_findings_for_modules,
    )


def run_staged_workflow(target: str | Path, **kwargs: Any) -> dict[str, Any]:
    """Execute the 9-stage resumable workflow through WorkflowServiceAdapter."""
    from layout_polish.agent.workflow_engine import run_staged_workflow as _engine_run

    kwargs.setdefault("adapter", _build_workflow_adapter())
    return _engine_run(target, **kwargs)


def build_board_cross_module_bundle(
    pcb: Any,
    snap: Any,
    board_sch: Any,
    finding_col: FindingCollection,
    ctx_out: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    """Assemble Studio findings, 7-class cross-module correlation, and M6 summary."""
    role_tbl = ctx_out.get("role_table")
    mcfg = ctx_out.get("multilayer_config")
    dispatch = ctx_out.get("dispatch")
    topo = ctx_out.get("topology")
    stitch = ctx_out.get("stitching_report")
    if topo is None and role_tbl is not None and pcb.vias and snap.diff_audit.pairs:
        topo = build_cross_layer_topology(pcb, role_table=role_tbl, config=mcfg)
        stitch = assess_layer_change_stitching(pcb, topo, role_table=role_tbl, config=mcfg)
    m6_summary: dict[str, Any] | None = None
    if role_tbl is not None and dispatch is not None:
        declared = role_tbl.declared_layer_count or 0
        if dispatch.route == "multilayer" or declared >= 4:
            rrs = [m.return_risk for m in snap.ground.power_modules if m.return_risk]
            m6_summary = _build_m6_multilayer_summary(
                pcb, mcfg=mcfg, role_table=role_tbl, dispatch=dispatch,
                return_risks=rrs, topo=topo, stitch=stitch,
            )
    agg = aggregate_findings(
        finding_col.findings,
        pcb=pcb,
        role_table=role_tbl,
        topology=topo,
        stitching_report=stitch,
        diff_audit=snap.diff_audit,
        decouple_audit=snap.decouple,
        ground_audit=snap.ground,
        schematic=board_sch,
        constraint_sheets=ctx_out.get("constraint_sheets"),
    )
    agg_dict = agg.to_dict()
    findings_dict = finding_col.to_dict()
    for fd in findings_dict["findings"]:
        rel = agg.related_by_finding.get(fd["finding_id"])
        if rel:
            fd["related_finding_ids"] = list(rel)
    return findings_dict, agg_dict, m6_summary


def resume_staged_workflow(workflow_id: str, **kwargs: Any) -> dict[str, Any]:
    """Resume a Stage-6 paused workflow from Stages 7-9 after fingerprint verification."""
    from layout_polish.agent.workflow_engine import resume_workflow as _engine_resume

    kwargs.setdefault("adapter", _build_workflow_adapter())
    return _engine_resume(workflow_id, **kwargs)
