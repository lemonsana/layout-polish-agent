"""9-stage resumable workflow orchestrator with Stage-6 confirmation checkpoint.

Layer 3 orchestrator: delegates board parsing, deterministic checks, and
selective writebacks through ``WorkflowServiceAdapter`` without rewriting
underlying engines or importing ``services`` / ``server`` at module import time.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

from layout_polish.agent.context_packet import build_engineering_context_packet, chunk_context_packets
from layout_polish.agent.module_registry import (
    aggregate_board_module_statuses,
    infer_modules_from_focus,
    normalize_requested_modules,
    resolve_requested_modules,
)
from layout_polish.audit_log import AuditLog, AuditLogError, project_stream_key, token_hash
from layout_polish.execution_state import (
    ExecutionState,
    build_project_state_snapshot,
    consume_token_nonce,
    is_token_nonce_consumed,
)
from layout_polish.execution_token import canonical_hash, fingerprint_paths, issue_token, verify_token
from layout_polish.parser.eprj3_loader import invalidate_parse_cache
from layout_polish.selective import Finding, FindingCollection, validate_selection
from layout_polish.write_lease import lease_dir

STAGE_NAMES: dict[int, str] = {
    1: "STAGE_1_PARSE_AND_LOCK", 2: "STAGE_2_TASK_AND_MODULES", 3: "STAGE_3_MODULE_ANALYSIS",
    4: "STAGE_4_EVIDENCE_CORRELATION", 5: "STAGE_5_SYNTHESIS_AND_PACKET", 6: "STAGE_6_CONFIRMATION_GATE",
    7: "STAGE_7_SELECTIVE_FIX", 8: "STAGE_8_REREAD_VERIFY", 9: "STAGE_9_AUDIT_CLOSE",
}


@dataclass
class WorkflowServiceAdapter:
    """Dependency-injection adapter to stable parser/checker/selective services."""

    resolve_project_models: Callable[[str | Path], tuple[str, Any, list[Any], Any]]
    board_schematic: Callable[[Any, Any], Any]
    select_pcbs: Callable[..., list[tuple[int, Any]]]
    collect_findings: Callable[..., FindingCollection]
    aggregate_findings: Callable[..., Any]
    build_recommendations: Callable[[dict[str, Any]], list[dict[str, Any]]]
    run_selective_fix: Callable[..., dict[str, Any]]
    collect_cross_doc: Callable[..., list[Finding]] | None = None


def _default_adapter() -> WorkflowServiceAdapter:
    from layout_polish import services
    from layout_polish.agent.recommender import build_board_recommendations
    from layout_polish.checkers.aggregator import aggregate_findings
    from layout_polish.selective import collect_findings

    return WorkflowServiceAdapter(
        resolve_project_models=services._resolve_project_models, board_schematic=services._board_schematic,
        select_pcbs=services._select_pcbs_for_report, collect_findings=collect_findings,
        aggregate_findings=aggregate_findings, build_recommendations=build_board_recommendations,
        run_selective_fix=services.run_selective_fix, collect_cross_doc=services._collect_cross_doc_findings_for_modules,
    )


def default_workflow_dir() -> Path:
    override = os.environ.get("LAYOUT_POLISH_WORKFLOW_DIR")
    return Path(override).expanduser() if override else (lease_dir().parent / "workflows")


def _checkpoint_path(workflow_id: str, checkpoint_dir: str | Path | None) -> Path:
    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(workflow_id or "").strip())
    if not safe_id:
        raise ValueError("workflow_id 不能为空")
    base = Path(checkpoint_dir).expanduser() if checkpoint_dir is not None else default_workflow_dir()
    return base / f"{safe_id}.json"


def _write_checkpoint_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2, default=str)
            fh.flush(); os.fsync(fh.fileno())
        tmp.replace(path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _resolve_audit_log(audit_log: Any) -> AuditLog | None:
    if audit_log is False:
        return None
    return AuditLog() if (audit_log is None or audit_log is True) else (audit_log if isinstance(audit_log, AuditLog) else AuditLog(audit_log))


def _append_audit_safe(log: AuditLog | None, event: dict[str, Any]) -> tuple[bool, str | None, str | None]:
    if log is None:
        return False, None, None
    try:
        return True, str(log.append(event).get("event_id") or ""), None
    except AuditLogError as exc:
        return False, None, str(exc)


def _split_list(value: Iterable[str] | str | None) -> list[str]:
    if value is None:
        return []
    raw = [value] if isinstance(value, str) else value
    return [s.strip() for item in raw for s in str(item).split(",") if s.strip()]


def _stage1_parse_and_lock(adapter: WorkflowServiceAdapter, target: str | Path, *, pcb_index: int | None, pcb_title: str | None, audit_log: AuditLog | None, entrypoint: str) -> dict[str, Any]:
    name, proj, pcbs, sch = adapter.resolve_project_models(target)
    if pcbs and (pcb_index is not None or (pcb_title is not None and pcb_title.strip())):
        pcbs = [p for _i, p in adapter.select_pcbs(pcbs, pcb_index=pcb_index, pcb_title=pcb_title)]
    if not pcbs:
        raise FileNotFoundError(f"工程 {target} 中未找到 PCB 文件")
    pcb_paths = [str(Path(p.pcb_path).resolve()) for p in pcbs]
    baseline_fp = fingerprint_paths(pcb_paths)
    snap = build_project_state_snapshot(pcb_paths=[Path(p) for p in pcb_paths], board_title=pcbs[0].title, entrypoint=entrypoint, baseline_fingerprint=baseline_fp, audit_log=audit_log)
    return {"project": name, "proj": proj, "pcbs": pcbs, "schematic": sch, "pcb_paths": pcb_paths, "baseline_fingerprint": baseline_fp, "state_snapshot": snap}


def _stage2_select_modules(pcbs: list[Any], proj: Any, fallback_sch: Any, adapter: WorkflowServiceAdapter, *, modules: Iterable[str] | str | None, task_focus: str, has_constraint_sheets: bool, include_m6: bool, include_cross_doc: bool, aggregate: bool | None, multilayer_override: bool) -> tuple[list[str] | None, list[Any], bool]:
    explicit = normalize_requested_modules(modules) if modules is not None else infer_modules_from_focus(task_focus)
    eff_agg = bool(aggregate) if aggregate is not None else (explicit is None or "CORR" in explicit)
    resolutions = [
        resolve_requested_modules(
            explicit, has_pcb=True, has_schematic=((adapter.board_schematic(proj, pcb) if proj is not None else fallback_sch) is not None),
            layer_count=max(len(pcb.active_copper_layers), len(getattr(pcb, "declared_layer_roles", {}) or {})),
            has_constraint_sheets=has_constraint_sheets, include_m6=include_m6, include_cross_doc=include_cross_doc, aggregate=eff_agg, multilayer_override=multilayer_override,
        )
        for pcb in pcbs
    ]
    return explicit, resolutions, eff_agg


def _stage3_analyze_modules(pcbs: list[Any], proj: Any, fallback_sch: Any, adapter: WorkflowServiceAdapter, explicit_modules: list[str] | None, *, audit_kwargs: dict[str, Any], target_dir: Path) -> tuple[list[FindingCollection], list[dict[str, Any]]]:
    find_kw = {k: v for k, v in audit_kwargs.items() if k not in ("include_cross_doc", "bom_path", "cpl_path")}
    colls, ctxs = [], []
    for pcb in pcbs:
        bsch = adapter.board_schematic(proj, pcb) if proj is not None else fallback_sch
        ctx_out: dict[str, Any] = {}
        coll = adapter.collect_findings(pcb, bsch, **find_kw, modules=explicit_modules, _defer_cross_doc=True, _audit_context_out=ctx_out)
        if adapter.collect_cross_doc is not None:
            coll = adapter.collect_cross_doc(
                coll, pcb, bsch, explicit_modules=explicit_modules, project_name=proj.name if proj else pcb.title,
                project_dir=target_dir, include_cross_doc=bool(audit_kwargs.get("include_cross_doc")),
                bom_path=audit_kwargs.get("bom_path"), cpl_path=audit_kwargs.get("cpl_path"),
            )
        colls.append(coll); ctxs.append(ctx_out)
    return colls, ctxs


def _stage4_correlate(pcbs: list[Any], colls: list[FindingCollection], ctxs: list[dict[str, Any]], proj: Any, fallback_sch: Any, adapter: WorkflowServiceAdapter, enabled: bool) -> list[dict[str, Any] | None]:
    if not enabled:
        return [None] * len(pcbs)
    out: list[dict[str, Any] | None] = []
    for pcb, coll, ctx in zip(pcbs, colls, ctxs):
        bsch = adapter.board_schematic(proj, pcb) if proj is not None else fallback_sch
        agg = adapter.aggregate_findings(
            coll.findings, pcb=pcb, role_table=ctx.get("role_table"), topology=ctx.get("topology"),
            stitching_report=ctx.get("stitching_report"), diff_audit=ctx.get("diff_audit"),
            decouple_audit=ctx.get("decouple_audit"), ground_audit=ctx.get("ground_audit"),
            schematic=bsch, constraint_sheets=ctx.get("constraint_sheets"),
        )
        if coll.module_statuses and "CORR" in coll.module_statuses:
            coll.module_statuses["CORR"]["status"] = "EXECUTED"
        out.append(agg.to_dict())
    return out


def _stage5_synthesize_and_packet(pcbs: list[Any], colls: list[FindingCollection], aggs: list[dict[str, Any] | None], proj: Any, fallback_sch: Any, adapter: WorkflowServiceAdapter, constraint_sheets: Any, task_focus: str, max_chars: int, selected_finding_ids: Iterable[str] | None, skip_ids: Iterable[str] | None) -> dict[str, Any]:
    packets, batches = [], []
    for pcb, coll, agg in zip(pcbs, colls, aggs):
        bsch = adapter.board_schematic(proj, pcb) if proj is not None else fallback_sch
        kw = dict(board_summary={"pcb_title": pcb.title, "fingerprint": coll.fingerprint}, finding_collection=coll, cross_module=agg, schematic=bsch, constraint_sheets=constraint_sheets, task_focus=task_focus, max_chars=max_chars)
        pkt = build_engineering_context_packet(pcb, **kw)
        chunks = chunk_context_packets(pcb, **kw) if pkt.char_count > max_chars else [pkt]
        packets.append(pkt.to_dict()); batches.append([c.to_dict() for c in chunks])
    skip_set, sel_set = set(_split_list(skip_ids)), set(_split_list(selected_finding_ids))
    fixable = [f.finding_id for coll in colls for f in coll.findings if f.fixable and f.finding_id not in skip_set and (not sel_set or f.finding_id in sel_set)]
    return {"context_packets": packets, "context_batches": batches, "candidate_fixable_ids": fixable}


def _stage7_selective_fix(adapter: WorkflowServiceAdapter, cp: dict[str, Any], *, selected_ids: list[str] | None, select_all_fixable: bool, skip_list: list[str], baselines: list[FindingCollection], eff_allow_unval: bool, eff_validate: bool, lceda_bin: str | None, audit_log: AuditLog | None, entrypoint: str, token_h: str) -> dict[str, Any]:
    return adapter.run_selective_fix(
        cp["target"], finding_ids=None if select_all_fixable else selected_ids, select_all_fixable=select_all_fixable,
        skip_ids=skip_list or None, dry_run=False, baseline=baselines[0] if len(baselines) == 1 else baselines,
        modules=cp.get("selected_modules"), expected_fingerprint=cp["baseline_fingerprint"],
        pcb_index=cp.get("pcb_index"), pcb_title=cp.get("pcb_title"),
        allow_unvalidated_write=eff_allow_unval, validate=eff_validate, lceda_bin=lceda_bin,
        audit_log=audit_log, audit_entrypoint=entrypoint,
        audit_authorization={"mode": "staged_workflow_token", "workflow_id": cp["workflow_id"], "token_hash": token_h, "entrypoint": entrypoint},
    )


def _stage8_reread_verify(adapter: WorkflowServiceAdapter, cp: dict[str, Any], baselines: list[FindingCollection], stage7_res: dict[str, Any], selected_ids: set[str]) -> dict[str, Any]:
    pcb_paths = [Path(p) for p in cp["pcb_paths"]]
    for p in pcb_paths:
        invalidate_parse_cache(p)
    _n, proj, pcbs, sch = adapter.resolve_project_models(cp["target"])
    if pcbs and (cp.get("pcb_index") is not None or cp.get("pcb_title")):
        pcbs = [p for _i, p in adapter.select_pcbs(pcbs, pcb_index=cp.get("pcb_index"), pcb_title=cp.get("pcb_title"))]
    fresh_colls = [adapter.collect_findings(pcb, adapter.board_schematic(proj, pcb) if proj is not None else sch, modules=cp.get("selected_modules")) for pcb in pcbs]
    fresh_ids = {f.finding_id for coll in fresh_colls for f in coll.findings}
    base_ids = {f.finding_id for coll in baselines for f in coll.findings}
    shared_gone = {str(it.get("finding_id")) for b in (stage7_res.get("boards") or ()) if isinstance(b, dict) for it in (b.get("shared_resolutions") or ()) if isinstance(it, dict)}
    applied_ids = {str(r.get("finding_id")) for b in (stage7_res.get("boards") or ()) if isinstance(b, dict) for r in (b.get("results") or ()) if isinstance(r, dict) and str(r.get("status") or "").startswith("APPLIED")}
    unselected_vanished = sorted((base_ids - fresh_ids) - selected_ids - shared_gone)
    return {
        "verified_resolved_ids": sorted(applied_ids - fresh_ids), "remaining_selected_ids": sorted(applied_ids & fresh_ids),
        "unselected_intact": not unselected_vanished, "unselected_vanished": unselected_vanished,
        "post_fingerprint": fingerprint_paths(pcb_paths),
        "module_statuses": aggregate_board_module_statuses([c.module_statuses or {} for c in fresh_colls if c.module_statuses]),
    }


def _stage9_audit_close(log: AuditLog | None, cp_path: Path, cp: dict[str, Any], *, status: str, canonical_state: str, executed_stages: list[int], skipped_stages: list[int], extra_event: dict[str, Any] | None = None) -> dict[str, Any]:
    pcb_paths = [Path(p) for p in cp["pcb_paths"]]
    recorded, event_id, audit_err = _append_audit_safe(log, {
        "event_type": "workflow_staged_completed", "workflow_id": cp["workflow_id"],
        "project_fingerprint": cp["baseline_fingerprint"], "project_stream": project_stream_key(pcb_paths),
        "status": canonical_state, "ok": bool(canonical_state != ExecutionState.FAILED.value),
        "workflow_status": status, "canonical_state": canonical_state,
        "executed_stages": executed_stages, "skipped_stages": skipped_stages, **(extra_event or {}),
    })
    cp.update({"status": status, "canonical_state": canonical_state, "updated_at": time.time(),
               "completed_stages": sorted(set(cp.get("completed_stages") or ()) | set(executed_stages)),
               "audit": {"recorded": recorded, "event_id": event_id, "error": audit_err}})
    _write_checkpoint_atomic(cp_path, cp)
    return cp["audit"]


def run_staged_workflow(
    target: str | Path, *, modules: Iterable[str] | str | None = None, task_focus: str = "ALL",
    selected_finding_ids: Iterable[str] | None = None, skip_ids: Iterable[str] | None = None,
    read_only: bool = False, dry_run: bool = False, confirm: bool = False,
    execution_token: str | None = None, allow_unvalidated_write: bool = False, validate: bool = True,
    pcb_index: int | None = None, pcb_title: str | None = None, max_chars: int = 12000,
    constraint_sheets: Any = None, multilayer_config: Any = None, role_overrides: Any = None,
    include_m6: bool = False, include_cross_doc: bool = False, aggregate: bool | None = None,
    checkpoint_dir: str | Path | None = None, audit_log: Any = None, entrypoint: str = "workflow",
    lceda_bin: str | None = None, adapter: WorkflowServiceAdapter | None = None,
) -> dict[str, Any]:
    """Execute Stages 1-6 (pause at Stage 6 if fixable items exist and unconfirmed)."""
    eff_adapter, log = adapter or _default_adapter(), _resolve_audit_log(audit_log)
    s1 = _stage1_parse_and_lock(eff_adapter, target, pcb_index=pcb_index, pcb_title=pcb_title, audit_log=log, entrypoint=entrypoint)
    if s1["state_snapshot"].reconcile_required:
        return {"ok": False, "status": "STATE_UNKNOWN", "error_code": "STATE_UNKNOWN", "reconcile_required": True, "baseline_fingerprint": s1["baseline_fingerprint"], "state_snapshot": s1["state_snapshot"].to_dict()}
    eff_mods, _res, eff_agg = _stage2_select_modules(
        s1["pcbs"], s1["proj"], s1["schematic"], eff_adapter, modules=modules, task_focus=task_focus,
        has_constraint_sheets=(constraint_sheets is not None), include_m6=include_m6, include_cross_doc=include_cross_doc,
        aggregate=aggregate, multilayer_override=bool(multilayer_config is not None or role_overrides is not None),
    )
    audit_kw = {"constraint_sheets": constraint_sheets, "multilayer_config": multilayer_config, "role_overrides": role_overrides, "include_m6": include_m6, "include_cross_doc": include_cross_doc}
    colls, ctxs = _stage3_analyze_modules(s1["pcbs"], s1["proj"], s1["schematic"], eff_adapter, eff_mods, audit_kwargs=audit_kw, target_dir=Path(target) if Path(target).is_dir() else Path(target).parent)
    aggs = _stage4_correlate(s1["pcbs"], colls, ctxs, s1["proj"], s1["schematic"], eff_adapter, eff_agg)
    s5 = _stage5_synthesize_and_packet(s1["pcbs"], colls, aggs, s1["proj"], s1["schematic"], eff_adapter, constraint_sheets, task_focus, max_chars, selected_finding_ids, skip_ids)
    wf_id, cp_path = f"wf_{uuid.uuid4().hex[:12]}", None
    cp_path = _checkpoint_path(wf_id, checkpoint_dir)
    b_stats = [c.module_statuses for c in colls if c.module_statuses]
    merged_statuses = aggregate_board_module_statuses(b_stats) if b_stats else None
    token_binding = {"kind": "staged-workflow", "workflow_id": wf_id, "targets_hash": canonical_hash(s1["pcb_paths"]), "fingerprint": s1["baseline_fingerprint"], "candidate_finding_ids": sorted(s5["candidate_fixable_ids"]), "modules": list(eff_mods or ()), "allow_unvalidated_write": bool(allow_unvalidated_write)}
    cp_data: dict[str, Any] = {
        "workflow_id": wf_id, "status": "AWAITING_CONFIRMATION", "canonical_state": ExecutionState.PENDING.value,
        "target": str(Path(target).resolve()), "pcb_paths": s1["pcb_paths"], "pcb_index": pcb_index, "pcb_title": pcb_title,
        "baseline_fingerprint": s1["baseline_fingerprint"], "selected_modules": eff_mods, "task_focus": task_focus,
        "candidate_fixable_ids": s5["candidate_fixable_ids"], "token_binding": token_binding,
        "baselines": [c.to_dict() for c in colls], "module_statuses": merged_statuses, "cross_module": aggs,
        "context_packets": s5["context_packets"], "context_batches": s5["context_batches"],
        "completed_stages": [1, 2, 3, 4, 5, 6], "allow_unvalidated_write": bool(allow_unvalidated_write), "validate": bool(validate), "created_at": time.time(),
    }
    base_out = {"workflow_id": wf_id, "baseline_fingerprint": s1["baseline_fingerprint"], "module_statuses": merged_statuses, "findings": [c.to_dict() for c in colls], "cross_module": aggs, "context_packets": s5["context_packets"], "context_batches": s5["context_batches"], "checkpoint_path": str(cp_path)}
    if read_only or not s5["candidate_fixable_ids"]:
        term = "COMPLETED_READ_ONLY" if read_only else "COMPLETED_NO_FIXES"
        audit_res = _stage9_audit_close(log, cp_path, cp_data, status=term, canonical_state=ExecutionState.PENDING.value, executed_stages=[1, 2, 3, 4, 5, 6, 9], skipped_stages=[7, 8])
        return {"ok": True, "status": term, "canonical_state": ExecutionState.PENDING.value, "current_stage": 9, "completed_stages": [1, 2, 3, 4, 5, 6, 9], "executed_stages": [1, 2, 3, 4, 5, 6, 9], "candidate_fixable_ids": [], "audit": audit_res, **base_out}

    preview = eff_adapter.run_selective_fix(target, finding_ids=s5["candidate_fixable_ids"], skip_ids=_split_list(skip_ids), dry_run=True, baseline=colls[0] if len(colls) == 1 else colls, modules=eff_mods, pcb_index=pcb_index, pcb_title=pcb_title, allow_unvalidated_write=allow_unvalidated_write)
    if dry_run or not (confirm and execution_token):
        issued_tok = issue_token(token_binding)
        cp_data["preview"] = preview
        _write_checkpoint_atomic(cp_path, cp_data)
        return {"ok": True, "status": "AWAITING_CONFIRMATION", "canonical_state": ExecutionState.PENDING.value, "current_stage": 6, "completed_stages": [1, 2, 3, 4, 5, 6], "executed_stages": [1, 2, 3, 4, 5, 6], "execution_token": issued_tok, "candidate_fixable_ids": s5["candidate_fixable_ids"], "preview": preview, **base_out}

    _write_checkpoint_atomic(cp_path, cp_data)
    return resume_workflow(wf_id, selected_finding_ids=selected_finding_ids or s5["candidate_fixable_ids"], skip_ids=skip_ids, execution_token=execution_token, confirm=True, allow_unvalidated_write=allow_unvalidated_write, validate=validate, lceda_bin=lceda_bin, checkpoint_dir=checkpoint_dir, audit_log=log, entrypoint=entrypoint, adapter=eff_adapter)


def resume_workflow(
    workflow_id: str, *, selected_finding_ids: Iterable[str] | str | None = None,
    skip_ids: Iterable[str] | str | None = None, execution_token: str | None = None,
    confirm: bool = True, select_all_fixable: bool = False, allow_unvalidated_write: bool | None = None,
    validate: bool | None = None, lceda_bin: str | None = None,
    checkpoint_dir: str | Path | None = None, audit_log: Any = None,
    entrypoint: str = "workflow", adapter: WorkflowServiceAdapter | None = None,
) -> dict[str, Any]:
    """Resume from Stage 6 checkpoint into Stages 7-9 without repeating Stages 1-5."""
    eff_adapter, log, cp_path = adapter or _default_adapter(), _resolve_audit_log(audit_log), _checkpoint_path(workflow_id, checkpoint_dir)
    if not cp_path.is_file():
        raise FileNotFoundError(f"未找到工作流检查点：{workflow_id}")
    cp = json.loads(cp_path.read_text(encoding="utf-8"))
    if cp.get("status") == "ABORTED_FINGERPRINT_CHANGED":
        return {"ok": False, "workflow_id": workflow_id, "status": "ABORTED_FINGERPRINT_CHANGED", "error_code": "ABORTED_FINGERPRINT_CHANGED", "checkpoint_path": str(cp_path)}
    if cp.get("status") != "AWAITING_CONFIRMATION":
        return {"ok": False, "workflow_id": workflow_id, "status": cp.get("status"), "error_code": "WORKFLOW_INVALID_STATE", "error": f"当前检查点状态为 {cp.get('status')}，不可恢复执行"}

    pcb_paths = [Path(p) for p in cp["pcb_paths"]]
    for p in pcb_paths:
        invalidate_parse_cache(p)
    current_fp = fingerprint_paths(pcb_paths)
    if current_fp != cp["baseline_fingerprint"]:
        _stage9_audit_close(log, cp_path, cp, status="ABORTED_FINGERPRINT_CHANGED", canonical_state=ExecutionState.FAILED.value, executed_stages=[], skipped_stages=[1, 2, 3, 4, 5, 6, 7, 8], extra_event={"current_fingerprint": current_fp})
        return {"ok": False, "workflow_id": workflow_id, "status": "ABORTED_FINGERPRINT_CHANGED", "error_code": "ABORTED_FINGERPRINT_CHANGED", "error": "工程磁盘指纹已漂移（与 Stage 1 基线不一致），拒绝写盘，请重新分析。", "baseline_fingerprint": cp["baseline_fingerprint"], "current_fingerprint": current_fp, "skipped_stages": [1, 2, 3, 4, 5], "executed_stages": [], "checkpoint_path": str(cp_path)}
    if not confirm:
        return {"ok": False, "workflow_id": workflow_id, "status": "AWAITING_CONFIRMATION", "error_code": "CONFIRMATION_REQUIRED", "error": "恢复写回需要 confirm=True"}
    if not execution_token:
        return {"ok": False, "workflow_id": workflow_id, "status": "AWAITING_CONFIRMATION", "error_code": "AUTHORIZATION_TOKEN_MISSING", "error": "缺少 execution_token"}
    ok_tok, code_tok = verify_token(execution_token, cp["token_binding"])
    if not ok_tok:
        return {"ok": False, "workflow_id": workflow_id, "status": "AWAITING_CONFIRMATION", "error_code": code_tok, "error": f"执行令牌校验失败（{code_tok}）"}
    if is_token_nonce_consumed(execution_token):
        return {"ok": False, "workflow_id": workflow_id, "status": "AWAITING_CONFIRMATION", "error_code": "AUTHORIZATION_TOKEN_REPLAYED", "error": "执行令牌已使用（重放拒绝）"}

    baselines = [FindingCollection.from_dict(b) for b in cp["baselines"]]
    all_findings = [f for c in baselines for f in c.findings]
    sel_list, skip_list = _split_list(selected_finding_ids), _split_list(skip_ids)
    if not select_all_fixable and not sel_list:
        raise ValueError("恢复执行必须指定 selected_finding_ids 或 select_all_fixable=True")
    if select_all_fixable:
        chosen = set(cp["candidate_fixable_ids"]) - set(skip_list)
    else:
        sel_obj, unknown, unfixable = validate_selection(all_findings, sel_list, skip_list)
        if unknown:
            raise ValueError(f"未知的 finding_id：{', '.join(unknown)}")
        if unfixable:
            raise ValueError(f"包含不可修复项：{', '.join(unfixable)}")
        chosen, sel_list = set(sel_obj.selected), sorted(sel_obj.selected)

    ok_nonce, nonce_code = consume_token_nonce(execution_token, command="staged-workflow", entrypoint=entrypoint)
    if not ok_nonce:
        return {"ok": False, "workflow_id": workflow_id, "status": "AWAITING_CONFIRMATION", "error_code": nonce_code}

    eff_allow_unval = cp.get("allow_unvalidated_write", False) if allow_unvalidated_write is None else bool(allow_unvalidated_write)
    eff_validate = cp.get("validate", True) if validate is None else bool(validate)
    s7 = _stage7_selective_fix(eff_adapter, cp, selected_ids=sel_list, select_all_fixable=select_all_fixable, skip_list=skip_list, baselines=baselines, eff_allow_unval=eff_allow_unval, eff_validate=eff_validate, lceda_bin=lceda_bin, audit_log=log, entrypoint=entrypoint, token_h=token_hash(execution_token))
    boards_ok = all(bool(b.get("ok", True)) for b in (s7.get("boards") or ()) if isinstance(b, dict))
    if s7.get("error_code") or s7.get("ok") is False or not boards_ok:
        term = s7.get("canonical_state") or ExecutionState.FAILED.value
        audit_res = _stage9_audit_close(log, cp_path, cp, status=str(term), canonical_state=str(term), executed_stages=[7, 9], skipped_stages=[1, 2, 3, 4, 5, 8], extra_event={"error_code": s7.get("error_code")})
        return {"ok": False, "workflow_id": workflow_id, "status": str(term), "error_code": s7.get("error_code") or "STAGE_7_FAILED", "error": s7.get("error") or "Stage 7 选择性修复未全部成功", "skipped_stages": [1, 2, 3, 4, 5], "executed_stages": [7, 9], "stage7_selective_fix": s7, "audit": audit_res, "checkpoint_path": str(cp_path)}

    s8 = _stage8_reread_verify(eff_adapter, cp, baselines, s7, chosen)
    has_unverified = any(str(r.get("status") or "") in ("APPLIED_UNVERIFIED", "APPLIED_UNVERIFIED_FORMAT") for b in (s7.get("boards") or ()) if isinstance(b, dict) for r in (b.get("results") or ()) if isinstance(r, dict))
    ok_final = not s8["remaining_selected_ids"] and s8["unselected_intact"]
    final_status = "FAILED" if not ok_final else ("COMPLETED_UNVERIFIED" if has_unverified else "COMPLETED")
    canonical = ExecutionState.FAILED.value if not ok_final else (ExecutionState.APPLIED.value if has_unverified else ExecutionState.APPLIED_VERIFIED.value)
    audit_res = _stage9_audit_close(log, cp_path, cp, status=final_status, canonical_state=canonical, executed_stages=[7, 8, 9], skipped_stages=[1, 2, 3, 4, 5], extra_event={"post_fingerprint": s8["post_fingerprint"], "selected_finding_ids": sorted(chosen)})
    return {"ok": ok_final, "workflow_id": workflow_id, "status": final_status, "canonical_state": canonical, "resumed_from_stage": 7, "skipped_stages": [1, 2, 3, 4, 5], "executed_stages": [7, 8, 9], "completed_stages": [1, 2, 3, 4, 5, 6, 7, 8, 9], "baseline_fingerprint": cp["baseline_fingerprint"], "post_fingerprint": s8["post_fingerprint"], "stage7_selective_fix": s7, "stage8_verification": s8, "audit": audit_res, "checkpoint_path": str(cp_path)}
