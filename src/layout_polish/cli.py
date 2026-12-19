"""CLI entry point for LayoutPolish Agent."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from layout_polish import approvals, services
from layout_polish.audit_log import AuditLog
from layout_polish.checkers.constraint_conflict import (
    UserConstraint,
    apply_resolutions,
    detect_conflicts,
    load_resolution_log,
    load_user_constraints,
    resolve_conflict,
    save_user_constraints,
)
from layout_polish.checkers.constraint_manage import (
    delete_constraint,
    edit_constraint,
    export_sheet,
    find_sheet_path,
    import_sheet,
    list_sheets,
    load_sheet_dict,
    parse_updates,
    save_sheet_dict,
    set_constraint_enabled,
    show_sheet,
)
from layout_polish.checkers.constraint_sheet import ConstraintSheetError, ConstraintSheetStore
from layout_polish.checkers.multilayer_config import MultilayerConfigError
from layout_polish.checkers.role_overrides import RoleOverrideError
from layout_polish.onsite.extract import scaffold_work_order
from layout_polish.onsite.fetch import fetch_datasheet
from layout_polish.onsite.identify import BoardInventory, identify_pcb, identify_project
from layout_polish.onsite.pipeline import apply_sheet, run_onsite
from layout_polish.parser.eprj3_loader import load_eprj3_project, load_pcb_file
from layout_polish.agent.eval_matrix import add_eval_arguments, run_eval_from_args
from layout_polish.agent.llm_client import (
    DEFAULT_VENDOR_PRESETS,
    RECOMMENDED_VENDOR,
    load_local_env,
    resolve_endpoint,
    test_endpoint,
)
from layout_polish.agent.recommender import generate_focused_advice
from layout_polish.eext_pack import DEFAULT_EXTENSION_SRC, build_eext
from layout_polish.mcp_config import add_mcp_config_arguments, run_mcp_config_command
from layout_polish.parser.epcb2_writer import Epcb2ValidationError
from layout_polish.parser.epro2_unpacker import unpack_epro2_with_manifest


def _audit_kwargs() -> dict[str, Any]:
    return {"audit_log": AuditLog(), "audit_entrypoint": "cli"}


def _add_verify_drc_arg(parser: Any, *, selective: bool = False) -> None:
    if selective:
        help_text = (
            "显式要求原生 DRC 门禁（fail-closed）：写回前后在隔离临时副本跑嘉立创"
            "原生 DRC（PCB_Drc.checkDetailed）并区分已有/新增违例；基线不可用或"
            "不完整则未改盘拒绝，新增违例/复验失败/超时则整批回滚并退出 1。"
            "dry-run 预演不写原板、门禁记 DRY_RUN_SKIPPED 且该声明绑定执行令牌。"
            "仅证明未新增 DRC 违例，不证明连通性/电气功能。")
    else:
        help_text = (
            "写回前后在隔离临时副本跑嘉立创原生 DRC（PCB_Drc.checkDetailed），"
            "新增违例则回滚并退出 1；仅证明未新增 DRC 违例，不证明电气功能。"
            "实机通道需 LAYOUT_POLISH_ENABLE_EXPERIMENTAL_CLI=1，未就绪时诚实降级 OFFLINE_SKIPPED")
    parser.add_argument("--verify-drc", action="store_true", help=help_text)


def _add_allow_cloud_egress_arg(parser: Any) -> None:
    parser.add_argument(
        "--allow-cloud-egress", action="store_true",
        help="显式授权把工程派生数据发送到非本地模型 endpoint（默认未确认则回退离线 rules 并报告 egress 清单）")


def _emit(payload: dict[str, Any], out: str | None = None) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if out:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_text(text + "\n", encoding="utf-8", newline="\n")
    print(text)


def cmd_doctor(args: argparse.Namespace) -> int:
    out = services.run_doctor(lceda_bin=args.lceda_bin)
    ok = bool(out.get("ok"))
    _emit(out)
    return 0 if ok else 1


def cmd_check_update(args: argparse.Namespace) -> int:
    from layout_polish.update_check import check_for_update

    out = check_for_update()
    _emit(out)
    return 0 if out["status"] in ("up_to_date", "update_available", "ahead_of_latest") else 1


def cmd_examples(args: argparse.Namespace) -> int:
    """Example boards: bundled three + 29 opt-in downloads (default off).

    ``list``/``status`` are offline.  ``fetch`` shows license,
    attribution and size first and requires explicit confirmation
    (interactive prompt, or ``--yes``); without it, zero requests are
    sent and the exit code is 2 (same convention as egress gates).
    """
    from layout_polish.examples_fetch import (
        ExampleFetchError,
        fetch_example,
        list_examples,
        load_manifest,
    )

    try:
        if args.examples_action in ("list", "status"):
            _emit(list_examples(cache_dir=args.cache_dir))
            return 0
        manifest = load_manifest()
        entry = next(
            (e for e in manifest["downloadable"] if e["slug"] == args.slug), None)
        if entry is None:
            _emit({"ok": False, "error": {"code": "unknown_example",
                                          "message": f"未知示例板：{args.slug}"}})
            return 1
        size_mb = entry["archive_bytes"] / (1024 * 1024)
        print(
            f"示例板 {entry['name']}（{entry['layers']} 层）\n"
            f"  许可：{entry['license']}（第三方板保留自身许可，不受仓库 MIT 覆盖）\n"
            f"  署名：{entry['attribution']}\n"
            f"  来源：{entry['source_url']} @ {entry['pinned_commit'][:12]}\n"
            f"  下载体积：{size_mb:.1f} MB（SHA-256 校验后解压到本机缓存，永不执行）",
            file=sys.stderr,
        )
        if not args.yes:
            if sys.stdin.isatty():
                try:
                    answer = input("确认下载？[y/N] ").strip().lower()
                except EOFError:
                    answer = ""
                if answer not in ("y", "yes"):
                    _emit({"ok": False, "confirmation_required": True,
                           "status": "cancelled", "slug": args.slug})
                    return 2
            else:
                _emit({"ok": False, "confirmation_required": True,
                       "status": "not_downloaded", "slug": args.slug,
                       "hint": "非交互环境需显式传 --yes 才下载（默认不下载）"})
                return 2
        result = fetch_example(
            args.slug, cache_dir=args.cache_dir, manifest=manifest,
            force=bool(args.force))
        _emit(result)
        return 0
    except ExampleFetchError as exc:
        _emit({"ok": False, "error": {"code": exc.code, "message": str(exc)}})
        return 1


def cmd_unpack(args: argparse.Namespace) -> int:
    manifest, san_manifest = unpack_epro2_with_manifest(
        epro2_path=args.epro2,
        output_dir=args.output,
        project_name=args.name,
        sanitize=not args.no_sanitize,
        sanitize_tier=getattr(args, "sanitize_tier", "local"),
    )
    _emit({"ok": True, "manifest": str(manifest), "sanitization": san_manifest})
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    out = services.run_validate(args.project, lceda_bin=args.lceda_bin)
    _emit(out)
    return 0 if out.get("all_ok") else 1


def cmd_tapeout_check(args: argparse.Namespace) -> int:
    payload = services.run_tapeout_check(
        args.project,
        bom_path=args.bom,
        cpl_path=args.cpl,
        pcb_index=args.pcb_index,
        pcb_title=args.pcb_title,
        cpl_pos_tol_mm=args.cpl_pos_tol_mm,
        rot_tol_deg=args.rot_tol_deg,
    )
    _emit(payload, args.out)
    return int(payload["exit_code"])


def cmd_schematic_check(args: argparse.Namespace) -> int:
    payload = services.run_schematic_check(
        args.project,
        pcb_index=args.pcb_index,
        pcb_title=args.pcb_title,
    )
    _emit(payload, args.out)
    return int(payload["exit_code"])


def cmd_bom_gate(args: argparse.Namespace) -> int:
    payload = services.run_bom_gate(
        args.project,
        bom_path=args.bom,
        cpl_path=args.cpl,
        pcb_index=args.pcb_index,
        pcb_title=args.pcb_title,
        require_bom=args.require_bom,
        strict=args.strict,
        cpl_pos_tol_mm=args.cpl_pos_tol_mm,
        rot_tol_deg=args.rot_tol_deg,
    )
    _emit(payload, args.out)
    return int(payload["exit_code"])


def _parse_modules_arg(raw: Any) -> list[str] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",") if part.strip()]
    else:
        items = [part.strip() for chunk in raw for part in str(chunk).split(",") if part.strip()]
    return items


def cmd_audit(args: argparse.Namespace) -> int:
    try:
        store = _resolve_constraint_sheets(args.constraint_sheets)
    except ValueError as exc:
        _emit({"ok": False, "error": str(exc)})
        return 1
    try:
        report = services.build_audit_report(
            args.project,
            max_decouple_mm=args.max_decouple_mm,
            max_gnd_via_mm=args.max_gnd_via_mm,
            max_skew_mm=args.max_skew_mm,
            board_margin_mil=args.board_margin_mil,
            vendor=args.vendor,
            timeout=args.timeout,
            constraint_sheets=store,
            multilayer_config=getattr(args, "multilayer_config", None),
            role_overrides=getattr(args, "role_overrides", None),
            user_constraints=getattr(args, "user_constraints", None),
            resolution_log=getattr(args, "resolution_log", None),
            allow_cloud_egress=bool(getattr(args, "allow_cloud_egress", False)),
            audit_log=AuditLog(),
            egress_entrypoint="cli",
            aggregate=bool(getattr(args, "aggregate", False)),
            modules=_parse_modules_arg(getattr(args, "modules", None)),
        )
    except (MultilayerConfigError, RoleOverrideError, ConstraintSheetError) as exc:
        _emit({"ok": False, "exit_code": 2, "error_type": "ENV_OR_ARG_ERROR",
               "error": str(exc)}, args.out)
        return 2
    except (FileNotFoundError, NotADirectoryError, PermissionError) as exc:
        _emit({"ok": False, "exit_code": 2, "error_type": "ENV_OR_ARG_ERROR",
               "error": str(exc)}, args.out)
        return 2
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError, KeyError, TypeError) as exc:
        msg = str(exc)
        if "未知模型厂商" in msg or "LLM_" in msg or "环境变量" in msg:
            known = ", ".join(p.vendor for p in DEFAULT_VENDOR_PRESETS)
            _emit({"ok": False, "exit_code": 2, "error_type": "ENV_OR_ARG_ERROR",
                   "error": f"{msg}（可选：rules, {known}）"}, args.out)
            return 2
        _emit({"ok": False, "exit_code": 3, "error_type": "PARSE_FAILURE",
               "error": f"工程解析失败：{msg}"}, args.out)
        return 3
    ci_gate = services.evaluate_audit_exit_status(
        report, fail_on=getattr(args, "fail_on", "none") or "none")
    report["ci_gate"] = ci_gate
    _emit(report, args.out)
    return int(ci_gate["exit_code"])


def cmd_findings(args: argparse.Namespace) -> int:
    """List M1-M5 findings with stable finding_ids (read-only selection source)."""
    try:
        store = _resolve_constraint_sheets(args.constraint_sheets)
        payload = services.list_findings(
            args.project,
            max_decouple_mm=args.max_decouple_mm,
            max_gnd_via_mm=args.max_gnd_via_mm,
            max_skew_mm=args.max_skew_mm,
            board_margin_mil=args.board_margin_mil,
            timeout=args.timeout,
            constraint_sheets=store,
            multilayer_config=getattr(args, "multilayer_config", None),
            role_overrides=getattr(args, "role_overrides", None),
            user_constraints=getattr(args, "user_constraints", None),
            resolution_log=getattr(args, "resolution_log", None),
            include_cross_doc=bool(getattr(args, "include_cross_doc", False)),
            include_m6=bool(getattr(args, "include_m6", False)),
            aggregate=True if getattr(args, "aggregate", False) else None,
            bom_path=getattr(args, "bom", None),
            cpl_path=getattr(args, "cpl", None),
            modules=_parse_modules_arg(getattr(args, "modules", None)),
        )
    except (ValueError, MultilayerConfigError, RoleOverrideError, ConstraintSheetError) as exc:
        _emit({"ok": False, "error": str(exc)}, getattr(args, "out", None))
        return 1
    _emit(payload, args.out)
    return 0


def _parse_human_decisions(raw: Any) -> dict[str, str] | None:
    if not raw:
        return None
    out: dict[str, str] = {}
    for item in raw:
        fid, sep, decision = str(item).rpartition("=")
        if not sep or not fid.strip():
            raise ValueError(f"--human-decision 须为 finding_id=approve|reject|modified，收到：{item}")
        out[fid.strip()] = decision.strip()
    return out


def cmd_permission_experience(args: argparse.Namespace) -> int:
    """Show / clear / pause / unfreeze auto-review experience buckets."""
    from layout_polish.permission_modes import ExperienceStore

    store = ExperienceStore(getattr(args, "experience_store", None))
    action = args.experience_action
    try:
        if action == "show":
            payload = {"ok": True, **store.summary()}
        elif action == "clear":
            payload = {"ok": True, **store.clear(getattr(args, "bucket", None))}
        elif action in ("pause", "unpause", "unfreeze"):
            if not getattr(args, "bucket", None):
                raise ValueError(f"{action} 需要 --bucket 动作:风险:对象类")
            payload = {"ok": True, **(
                store.set_paused(args.bucket, action == "pause")
                if action != "unfreeze" else store.unfreeze(args.bucket))}
        else:
            raise ValueError(f"未知 experience 操作：{action}")
    except ValueError as exc:
        _emit({"ok": False, "error": str(exc)}, getattr(args, "out", None))
        return 1
    _emit(payload, getattr(args, "out", None))
    return 0


def cmd_selective_fix(args: argparse.Namespace) -> int:
    """Fix ONLY the user-selected findings; never touch unselected objects."""
    finding_ids: list[str] | None = None
    if args.finding_ids:
        finding_ids = [item.strip() for raw in args.finding_ids for item in raw.split(",") if item.strip()]
    skip_ids: list[str] | None = None
    if args.skip:
        skip_ids = [item.strip() for raw in args.skip for item in raw.split(",") if item.strip()]
    try:
        store = _resolve_constraint_sheets(args.constraint_sheets)
    except ValueError as exc:
        _emit({"ok": False, "error": str(exc)})
        return 1
    try:
        payload = services.run_selective_fix(
            args.project,
            finding_ids=finding_ids,
            select_all_fixable=args.all_fixable,
            skip_ids=skip_ids,
            dry_run=args.dry_run,
            request_id=args.request_id,
            cancel_after=args.cancel_after,
            lceda_bin=args.lceda_bin,
            max_decouple_mm=args.max_decouple_mm,
            max_gnd_via_mm=args.max_gnd_via_mm,
            max_skew_mm=args.max_skew_mm,
            board_margin_mil=args.board_margin_mil,
            timeout=args.timeout,
            validate=not args.no_validate,
            allow_unvalidated_write=bool(args.allow_unvalidated_write or args.no_validate),
            keep_partial_success=bool(getattr(args, "keep_partial_success", False)),
            verify_drc=bool(getattr(args, "verify_drc", False)),
            repair_mode=getattr(args, "repair_mode", None),
            auto_level=getattr(args, "auto_level", None),
            manual_switches=getattr(args, "manual_switch", None),
            layout_gate_approved=bool(getattr(args, "layout_gate_approved", False)),
            layout_gate_approved_hashes=getattr(args, "layout_gate_approved_hash", None),
            permission_mode=getattr(args, "permission_mode", None) or "authorized",
            permission_session_id=getattr(args, "permission_session_id", None),
            experience_store=getattr(args, "experience_store", None),
            human_decisions=_parse_human_decisions(
                getattr(args, "human_decision", None)),
            include_m6=bool(getattr(args, "include_m6", False)),
            execution_token=args.execution_token,
            require_execution_token=not args.dry_run,
            expected_fingerprint=getattr(args, "expected_fingerprint", None),
            **_audit_kwargs(),
            constraint_sheets=store,
        )
    except ValueError as exc:
        _emit({"ok": False, "error": str(exc)})
        return 1
    except Epcb2ValidationError as exc:
        return _emit_validation_error(exc)
    _emit(payload, args.out)
    if payload.get("error_code"):
        return 1
    if isinstance(payload.get("drc_gate"), dict) and payload["drc_gate"].get("passed") is False:
        return 1
    boards = payload.get("boards") or []
    return 0 if all(bool(b.get("ok")) for b in boards) else 1


def cmd_constraint_sheets(args: argparse.Namespace) -> int:
    """Onsite constraint-sheet pipeline: list / plan / fetch / scaffold / write.

    Default-off by design: ``list`` and ``plan`` only read the board and
    (for ``plan``) download datasheets; nothing is written to the repo and
    no sheet is produced without an agent completing the extraction per
    SOP.md. Bad paths and invalid sheets fail loudly (exit 1).
    """
    action = args.cs_action
    try:
        if action == "list":
            store = _resolve_constraint_sheets(args.store) if args.store else None
            path = Path(args.project)
            if path.is_file() and path.name.lower().endswith((".epcb2", ".epcb2.bak")):
                board = identify_pcb(load_pcb_file(path), store=store)
                inventory = BoardInventory(
                    project_name=path.stem, boards=[board]
                )
            else:
                if path.suffix.lower() == ".epro2":
                    raise ValueError(
                        f"{args.project}: .epro2 must be unpacked first "
                        "(layout-polish unpack)"
                    )
                inventory = identify_project(
                    load_eprj3_project(path), store=store
                )
            _emit(inventory.to_dict(), args.out)
            return 0
        if action == "plan":
            store = _resolve_constraint_sheets(args.store) if args.store else None
            project = load_eprj3_project(args.project)
            plan = run_onsite(
                project,
                store=store,
                work_dir=args.work_dir,
                out_dir=args.out_dir,
                do_fetch=bool(getattr(args, "fetch", False)) and not args.no_fetch,
                allow_outbound=bool(getattr(args, "allow_outbound", False)),
                audit_log=AuditLog(),
                entrypoint="cli",
            )
            _emit(plan, args.out)
            return 2 if plan.get("egress_confirmation_required") else 0
        if action == "fetch":
            result = fetch_datasheet(
                args.mpn, lcsc=args.lcsc, work_dir=args.work_dir,
                allow_outbound=bool(getattr(args, "allow_outbound", False)),
                audit_log=AuditLog(), entrypoint="cli",
            )
            payload = result.to_dict()
            if result.status == "egress_unconfirmed":
                payload["egress_confirmation_required"] = True
            _emit(payload, args.out)
            if result.status == "egress_unconfirmed":
                return 2
            return 0 if result.status == "downloaded" else 1
        if action == "scaffold":
            order = scaffold_work_order(
                args.mpn,
                datasheet_title=args.datasheet_title,
                datasheet_revision=args.datasheet_revision,
                datasheet_url=args.datasheet_url,
                pdf_path=args.pdf,
                text_path=args.text,
                board=args.board or "",
                designators=list(args.designator or []),
                package=args.package,
            )
            _emit(order.to_dict(), args.out)
            return 0
        if action == "write":
            applied = apply_sheet(args.sheet, args.out_dir)
            _emit({"ok": True, **applied})
            return 0
        if action == "sheets":
            # List the sheets in a store (identity, revision, version,
            # constraint counts) -- read-only.
            store = _resolve_constraint_sheets(args.store)
            _emit({"ok": True, "store": args.store, "sheets": list_sheets(store)}, args.out)
            return 0
        if action == "show":
            store = _resolve_constraint_sheets(args.store)
            _emit({"ok": True, "sheet": show_sheet(store, args.mpn)}, args.out)
            return 0
        if action in ("edit", "delete", "enable", "disable"):
            # Mutations act on a store DIRECTORY (a user copy or a
            # generated-sheets dir), never on the bundled store in place.
            # The file is rewritten only after the edit validates.
            if args.store in (None, "bundled"):
                raise ValueError(
                    "edit/delete/enable/disable need a store directory "
                    "(--store PATH); the bundled store is read-only here. "
                    "Copy the sheets to a directory first, or edit the "
                    "bundled JSON in the repo and commit it."
                )
            store_dir = Path(args.store)
            path = find_sheet_path(store_dir, args.mpn)
            raw = load_sheet_dict(path)
            if action == "edit":
                updates = parse_updates(list(args.set or []))
                if args.confirm:
                    updates["user_confirmed"] = True
                new_raw = edit_constraint(raw, args.constraint_id, updates)
            elif action == "delete":
                new_raw = delete_constraint(raw, args.constraint_id)
            else:
                new_raw = set_constraint_enabled(
                    raw, args.constraint_id, action == "enable"
                )
            save_sheet_dict(new_raw, path)
            _emit({
                "ok": True,
                "action": action,
                "mpn": args.mpn,
                "constraint_id": args.constraint_id,
                "sheet_version": new_raw.get("sheet_version"),
                "path": str(path),
            }, args.out)
            return 0
        if action == "import":
            applied = import_sheet(args.sheet, args.out_dir)
            _emit({"ok": True, **applied})
            return 0
        if action == "export":
            store = _resolve_constraint_sheets(args.store)
            applied = export_sheet(store, args.mpn, args.out)
            _emit({"ok": True, **applied})
            return 0
        if action == "conflicts":
            store = _resolve_constraint_sheets(args.store)
            user = (
                load_user_constraints(args.user_constraints)
                if args.user_constraints
                else []
            )
            conflicts = detect_conflicts(store, user)
            if args.log:
                apply_resolutions(conflicts, load_resolution_log(args.log))
            _emit({
                "ok": True,
                "conflicts": [c.to_dict() for c in conflicts],
                "total": len(conflicts),
                "unresolved": sum(1 for c in conflicts if c.resolution is None),
            }, args.out)
            return 0
        if action == "resolve":
            kind = ""
            if args.store:
                store = _resolve_constraint_sheets(args.store)
                user = (
                    load_user_constraints(args.user_constraints)
                    if args.user_constraints
                    else []
                )
                for c in detect_conflicts(store, user):
                    if c.conflict_id == args.conflict_id:
                        kind = c.kind
                        break
            entry = resolve_conflict(
                args.log,
                args.conflict_id,
                args.decision,
                args.reason,
                args.by or "",
                confirm=args.confirm,
                conflict_kind=kind,
            )
            _emit({"ok": True, "resolution": entry})
            return 0
        if action == "user-add":
            constraints = load_user_constraints(args.file)
            if any(c.id == args.id for c in constraints):
                raise ValueError(f"user constraint {args.id!r} already exists in {args.file}")
            uc = UserConstraint(
                id=args.id,
                target_mpn=args.target_mpn,
                target_designator=args.target_designator,
                kind=args.kind,
                parameter=args.parameter,
                value=parse_updates([f"value={args.value}"])["value"]
                if args.value is not None
                else None,
                reason=args.reason or "",
                confirmed=args.confirm,
                confirmed_by=args.by or "",
                confirmed_at=(
                    datetime.now(timezone.utc).isoformat(timespec="seconds")
                    if args.confirm
                    else ""
                ),
            )
            constraints.append(uc)
            save_user_constraints(args.file, constraints)
            _emit({"ok": True, "user_constraint": uc.to_dict()})
            return 0
        if action == "user-list":
            constraints = load_user_constraints(args.file)
            _emit({
                "ok": True,
                "file": args.file,
                "user_constraints": [c.to_dict() for c in constraints],
                "total": len(constraints),
            }, args.out)
            return 0
    except (ValueError, OSError, ConstraintSheetError) as exc:
        _emit({"ok": False, "error": str(exc)})
        return 1
    return 1


def _emit_validation_error(exc: Epcb2ValidationError) -> int:
    _emit(
        {
            "ok": False,
            "rolled_back": bool(exc.rolled_back),
            "code": exc.code,
            "error": str(exc),
            "hint": exc.hint,
        }
    )
    return 1


def cmd_chamfer(args: argparse.Namespace) -> int:
    try:
        payload = services.run_chamfer(
            args.project,
            lceda_bin=args.lceda_bin,
            chamfer_mil=args.chamfer_mil,
            min_chamfer_mil=args.min_chamfer_mil,
            min_clearance_mil=args.min_clearance_mil,
            include_acute=not args.right_angle_only,
            dry_run=args.dry_run,
            validate=not args.no_validate,
            verify_drc=bool(getattr(args, "verify_drc", False)),
            backup_dir=args.backup_dir,
            execution_token=args.execution_token,
            require_execution_token=not args.dry_run,
            request_id=getattr(args, "request_id", None),
            expected_fingerprint=getattr(args, "expected_fingerprint", None),
            **_audit_kwargs(),
        )
    except Epcb2ValidationError as exc:
        return _emit_validation_error(exc)
    _emit(payload, args.out)
    if isinstance(payload.get("drc_gate"), dict) and payload["drc_gate"].get("passed") is False:
        return 1
    return 1 if payload.get("error_code") else 0


def cmd_gnd_vias(args: argparse.Namespace) -> int:
    try:
        payload = services.run_gnd_vias(
            args.project,
            lceda_bin=args.lceda_bin,
            max_gnd_via_mm=args.max_gnd_via_mm,
            max_offset_mm=args.max_offset_mm,
            via_diameter_mil=args.via_diameter_mil,
            hole_diameter_mil=args.hole_diameter_mil,
            min_clearance_mil=args.min_clearance_mil,
            board_margin_mil=args.board_margin_mil,
            include_power_modules=not args.caps_only,
            dry_run=args.dry_run,
            validate=not args.no_validate,
            verify_drc=bool(getattr(args, "verify_drc", False)),
            backup_dir=args.backup_dir,
            execution_token=args.execution_token,
            require_execution_token=not args.dry_run,
            request_id=getattr(args, "request_id", None),
            expected_fingerprint=getattr(args, "expected_fingerprint", None),
            **_audit_kwargs(),
        )
    except Epcb2ValidationError as exc:
        return _emit_validation_error(exc)
    _emit(payload, args.out)
    if isinstance(payload.get("drc_gate"), dict) and payload["drc_gate"].get("passed") is False:
        return 1
    return 1 if payload.get("error_code") else 0


def cmd_silkscreen(args: argparse.Namespace) -> int:
    pref_angle = None if args.preferred_angle == "auto" else float(args.preferred_angle)
    try:
        payload = services.run_silkscreen(
            args.project,
            lceda_bin=args.lceda_bin,
            pad_margin_mil=args.pad_margin_mil,
            silk_margin_mil=args.silk_margin_mil,
            board_margin_mil=args.board_margin_mil,
            min_font_size_mil=args.min_font_size_mil,
            min_stroke_mil=args.min_stroke_mil,
            target_font_size_mil=args.font_size_mil,
            target_stroke_mil=args.stroke_width_mil,
            allow_adaptive_font_shrink=not args.no_font_shrink,
            preferred_angle_deg=pref_angle,
            seed=args.seed,
            repack_all=args.repack_all,
            dry_run=args.dry_run,
            validate=not args.no_validate,
            verify_drc=bool(getattr(args, "verify_drc", False)),
            backup_dir=args.backup_dir,
            execution_token=args.execution_token,
            require_execution_token=not args.dry_run,
            request_id=getattr(args, "request_id", None),
            expected_fingerprint=getattr(args, "expected_fingerprint", None),
            **_audit_kwargs(),
        )
    except Epcb2ValidationError as exc:
        return _emit_validation_error(exc)
    _emit(payload, args.out)
    if isinstance(payload.get("drc_gate"), dict) and payload["drc_gate"].get("passed") is False:
        return 1
    return 1 if payload.get("error_code") else 0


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
            silk_margin_mil=args.silk_margin_mil,
            board_margin_mil=args.board_margin_mil,
            skip_existing=not args.no_skip_existing,
            timeout=args.timeout,
            allow_cloud_egress=bool(getattr(args, "allow_cloud_egress", False)),
            dry_run=args.dry_run,
            validate=not args.no_validate,
            verify_drc=bool(getattr(args, "verify_drc", False)),
            backup_dir=args.backup_dir,
            execution_token=args.execution_token,
            require_execution_token=not args.dry_run,
            request_id=getattr(args, "request_id", None),
            expected_fingerprint=getattr(args, "expected_fingerprint", None),
            **_audit_kwargs(),
        )
    except ValueError as exc:
        known = ", ".join(p.vendor for p in DEFAULT_VENDOR_PRESETS)
        _emit({"ok": False, "error": f"{exc}（可选：rules, {known}）"})
        return 1
    except Epcb2ValidationError as exc:
        return _emit_validation_error(exc)
    _emit(payload, args.out)
    if isinstance(payload.get("drc_gate"), dict) and payload["drc_gate"].get("passed") is False:
        return 1
    return 1 if payload.get("error_code") else 0


def cmd_test_model(args: argparse.Namespace) -> int:
    ep = resolve_endpoint(args.vendor)
    if ep is None:
        known = ", ".join(p.vendor for p in DEFAULT_VENDOR_PRESETS)
        _emit({"ok": False, "error": f"未知模型厂商：{args.vendor}（可选：{known}）"})
        return 1
    try:
        res = test_endpoint(
            ep, timeout=args.timeout,
            allow_cloud_egress=bool(getattr(args, "allow_cloud_egress", False)),
            audit_log=AuditLog(), entrypoint="cli")
        _emit(res)
        return 0
    except Exception as exc:
        payload = {"ok": False, "vendor": ep.vendor, "model": ep.model,
                   "base_url": ep.base_url, "error": str(exc)}
        manifest = getattr(exc, "manifest", None)
        if manifest:
            payload["egress_confirmation_required"] = True
            payload["egress_manifest"] = manifest
        _emit(payload)
        return 1


def cmd_advise(args: argparse.Namespace) -> int:
    try:
        payload = services.run_advise(
            args.project,
            focus=args.focus,
            vendor=args.vendor,
            max_decouple_mm=args.max_decouple_mm,
            max_gnd_via_mm=args.max_gnd_via_mm,
            max_skew_mm=args.max_skew_mm,
            board_margin_mil=args.board_margin_mil,
            timeout=args.timeout,
            allow_cloud_egress=bool(getattr(args, "allow_cloud_egress", False)),
            audit_log=AuditLog(),
            egress_entrypoint="cli",
            aggregate=bool(getattr(args, "aggregate", False)),
            context_packet=bool(getattr(args, "context_packet", False)),
            max_chars=int(getattr(args, "max_chars", 12000)),
        )
    except ValueError as exc:
        known = ", ".join(p.vendor for p in DEFAULT_VENDOR_PRESETS)
        _emit({"ok": False, "error": f"{exc}（可选：rules, {known}）"})
        return 1
    except FileNotFoundError as exc:
        _emit({"ok": False, "error": str(exc)})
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
            pcb_index=args.pcb_index,
            pcb_title=args.pcb_title,
            all_boards=True if args.all_boards else None,
            allow_cloud_egress=bool(getattr(args, "allow_cloud_egress", False)),
            audit_log=AuditLog(),
            egress_entrypoint="cli",
        )
    except ValueError as exc:
        known = ", ".join(p.vendor for p in DEFAULT_VENDOR_PRESETS)
        _emit({"ok": False, "error": f"{exc}（可选：rules, {known}）"})
        return 1
    _emit(payload)
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    from layout_polish.mcp_server import serve_stdio

    return serve_stdio(framing=args.framing, lceda_bin=args.lceda_bin)


def cmd_mcp_config(args: argparse.Namespace) -> int:
    try:
        payload = run_mcp_config_command(args)
    except ValueError as exc:
        _emit({"ok": False, "error": str(exc)})
        return 1
    _emit(payload)
    return 0


def cmd_smt_cost(args: argparse.Namespace) -> int:
    try:
        payload = services.run_smt_cost(
            args.project, pcb_index=args.pcb_index, pcb_title=args.pcb_title,
        )
    except (FileNotFoundError, ValueError) as exc:
        _emit({"ok": False, "error": str(exc)}, args.out)
        return 1
    _emit(payload, args.out)
    return 0


def cmd_assembly(args: argparse.Namespace) -> int:
    try:
        payload = services.run_assembly(
            args.project,
            out=args.out,
            side=args.side,
            format=args.format,
            pcb_index=args.pcb_index,
            pcb_title=args.pcb_title,
        )
    except (FileNotFoundError, ValueError) as exc:
        _emit({"ok": False, "error": str(exc)})
        return 1
    _emit(payload)
    return 0


def cmd_eval_models(args: argparse.Namespace) -> int:
    try:
        rc, payload = run_eval_from_args(args, reproduce_command="python -m layout_polish.cli eval-models")
    except ValueError as exc:
        known = ", ".join(p.vendor for p in DEFAULT_VENDOR_PRESETS)
        _emit({"ok": False, "error": f"{exc}（可选：{known}）"})
        return 1
    _emit(payload)
    return rc


def cmd_build_eext(args: argparse.Namespace) -> int:
    out_path = build_eext(
        output_dir=args.out_dir,
        extension_src=DEFAULT_EXTENSION_SRC,
        default_port=args.port,
        refresh_logo=not args.no_refresh_logo,
        sync_iframe=args.sync_iframe,
    )
    _emit(
        {
            "ok": True,
            "eext_path": str(out_path),
            "size_bytes": out_path.stat().st_size,
            "port": args.port,
            "logo_png": str(DEFAULT_EXTENSION_SRC / "images" / "logo.png"),
            "logo_svg": str(DEFAULT_EXTENSION_SRC / "images" / "logo.svg"),
        }
    )
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    if args.background:
        from layout_polish.server.lifecycle import start_bridge_background

        res = start_bridge_background(
            host=args.host,
            port=args.port,
            lceda_bin=args.lceda_bin,
            open_browser=args.open,
        )
        _emit(res)
        return 0 if res.get("ok") else 1

    from layout_polish.server.app import serve

    serve(
        host=args.host,
        port=args.port,
        lceda_bin=args.lceda_bin,
        allow_origins=args.allow_origin,
        open_browser=args.open,
    )
    return 0


def cmd_studio(args: argparse.Namespace) -> int:
    from layout_polish.studio.launcher import launch_studio

    launch_studio(
        host=args.host,
        port=args.port,
        project=args.project,
        lceda_bin=args.lceda_bin,
        use_browser=args.browser,
        dev_url=args.dev_url,
        width=args.width,
        height=args.height,
    )
    return 0


def cmd_bridge(args: argparse.Namespace) -> int:
    from layout_polish.server.lifecycle import (
        bridge_status,
        handle_bridge_uri,
        protocol_status,
        register_protocol,
        start_bridge_background,
        stop_bridge,
        unregister_protocol,
    )

    action = args.bridge_action
    if action == "status":
        res = bridge_status(host=args.host, port=args.port)
        _emit(res)
        return 0
    if action == "start":
        res = start_bridge_background(
            host=args.host,
            port=args.port,
            lceda_bin=args.lceda_bin,
            open_browser=args.open,
        )
        _emit(res)
        return 0 if res.get("ok") else 1
    if action == "stop":
        res = stop_bridge(host=args.host, port=args.port)
        _emit(res)
        return 0 if res.get("ok") else 1
    if action == "register-protocol":
        res = register_protocol()
        _emit(res)
        return 0 if res.get("ok") else 1
    if action == "unregister-protocol":
        res = unregister_protocol()
        _emit(res)
        return 0 if res.get("ok") else 1
    if action == "protocol-status":
        res = protocol_status()
        _emit(res)
        return 0
    if action == "handle-uri":
        res = handle_bridge_uri(args.uri or "", default_port=args.port, lceda_bin=args.lceda_bin)
        _emit(res)
        return 0 if res.get("ok") else 1
    return 1


def cmd_audit_log(args: argparse.Namespace) -> int:
    """Inspect or verify persistent hash-chained audit logs (read-only)."""
    try:
        payload = services.run_audit_log(
            args.audit_action,
            project=args.project,
            pcb_index=args.pcb_index,
            pcb_title=args.pcb_title,
            audit_dir=args.audit_dir,
            limit=args.limit,
        )
    except (FileNotFoundError, ValueError) as exc:
        _emit({"ok": False, "error": str(exc)})
        return 1
    _emit(payload, args.out)
    return 0 if payload.get("ok") else 1


def cmd_reconcile(args: argparse.Namespace) -> int:
    """Inspect unified project state or reconcile STATE_UNKNOWN / expired disk leases."""
    audit_log = AuditLog(args.audit_dir) if args.audit_dir else AuditLog()
    try:
        if args.status:
            payload = services.get_project_state_snapshot(
                args.project,
                pcb_index=args.pcb_index,
                pcb_title=args.pcb_title,
                entrypoint="cli",
                audit_log=audit_log,
            )
        else:
            payload = services.reconcile_project_state(
                args.project,
                confirmed_by=args.confirmed_by or "",
                expected_fingerprint=args.expected_fingerprint or "",
                restore_backup=args.restore_backup,
                note=args.note or "",
                pcb_index=args.pcb_index,
                pcb_title=args.pcb_title,
                entrypoint="cli",
                audit_log=audit_log,
                validate_format=bool(args.validate_format),
                lceda_bin=args.lceda_bin,
            )
    except (FileNotFoundError, ValueError) as exc:
        _emit({"ok": False, "error": str(exc)}, args.out)
        return 1
    _emit(payload, args.out)
    return 0 if payload.get("ok") else 1


def cmd_approvals(args: argparse.Namespace) -> int:
    """List, inspect, approve, or reject pending model write operations."""
    try:
        action = args.approval_action
        if action == "list":
            items = approvals.list_operations(status=args.status)
            payload = {"ok": True, "count": len(items), "operations": items}
        elif action in ("show", "approve", "reject"):
            op_id = args.operation_id
            if not op_id:
                raise ValueError(f"approvals {action} requires operation_id")
            if action == "show":
                payload = {"ok": True, "operation": approvals.get_operation(op_id)}
            elif action == "approve":
                payload = {
                    "ok": True,
                    "operation": approvals.approve_operation(
                        op_id, approver=args.approver, note=args.note,
                    ),
                }
            else:
                payload = {
                    "ok": True,
                    "operation": approvals.reject_operation(
                        op_id, approver=args.approver, note=args.note,
                    ),
                }
        else:
            raise ValueError(f"unknown approvals action: {action}")
    except (approvals.ApprovalError, ValueError) as exc:
        payload = {
            "ok": False,
            "error_code": getattr(exc, "code", "APPROVAL_INVALID"),
            "error": str(exc),
        }
    _emit(payload, getattr(args, "out", None))
    return 0 if payload.get("ok") else 1


def cmd_workflow(args: argparse.Namespace) -> int:
    """Execute 9-stage resumable workflow (pause at Stage 6 or resume Stages 7-9)."""
    finding_ids = _parse_modules_arg(getattr(args, "finding_ids", None))
    skip_ids = _parse_modules_arg(getattr(args, "skip", None))
    try:
        if getattr(args, "resume", None):
            unval_arg = getattr(args, "allow_unvalidated_write", None)
            no_val_arg = getattr(args, "no_validate", None)
            payload = services.resume_staged_workflow(
                args.resume,
                selected_finding_ids=finding_ids,
                skip_ids=skip_ids,
                execution_token=getattr(args, "execution_token", None),
                confirm=bool(getattr(args, "confirm", False)),
                select_all_fixable=bool(getattr(args, "all_fixable", False)),
                allow_unvalidated_write=unval_arg,
                validate=(False if no_val_arg else None),
                lceda_bin=getattr(args, "lceda_bin", None),
                checkpoint_dir=getattr(args, "checkpoint_dir", None),
                audit_log=AuditLog(),
                entrypoint="cli",
            )
        else:
            if not getattr(args, "project", None):
                _emit({"ok": False, "error": "非 --resume 模式必须指定工程路径 project"}, args.out)
                return 2
            store = _resolve_constraint_sheets(getattr(args, "constraint_sheets", None))
            payload = services.run_staged_workflow(
                args.project,
                modules=_parse_modules_arg(getattr(args, "modules", None)),
                task_focus=getattr(args, "task_focus", "ALL"),
                selected_finding_ids=finding_ids,
                skip_ids=skip_ids,
                read_only=bool(getattr(args, "read_only", False)),
                dry_run=bool(getattr(args, "dry_run", False)),
                confirm=bool(getattr(args, "confirm", False)),
                execution_token=getattr(args, "execution_token", None),
                allow_unvalidated_write=bool(getattr(args, "allow_unvalidated_write", False)),
                validate=not bool(getattr(args, "no_validate", False)),
                pcb_index=getattr(args, "pcb_index", None),
                pcb_title=getattr(args, "pcb_title", None),
                max_chars=int(getattr(args, "max_chars", 12000)),
                constraint_sheets=store,
                multilayer_config=getattr(args, "multilayer_config", None),
                role_overrides=getattr(args, "role_overrides", None),
                include_m6=bool(getattr(args, "include_m6", False)),
                include_cross_doc=bool(getattr(args, "include_cross_doc", False)),
                aggregate=(True if getattr(args, "aggregate", False) else None),
                checkpoint_dir=getattr(args, "checkpoint_dir", None),
                audit_log=AuditLog(),
                entrypoint="cli",
                lceda_bin=getattr(args, "lceda_bin", None),
            )
    except (FileNotFoundError, ValueError, MultilayerConfigError, RoleOverrideError, ConstraintSheetError) as exc:
        _emit({"ok": False, "error": str(exc)}, getattr(args, "out", None))
        return 1
    _emit(payload, getattr(args, "out", None))
    return 0 if payload.get("ok") else 1


def _resolve_constraint_sheets(value: str | None) -> ConstraintSheetStore | None:
    """Resolve ``--constraint-sheets``: None = off, ``bundled`` = shipped sheets, else a directory path.

    A bad path fails loudly (``ConstraintSheetError``, a ``ValueError``) with
    the path in the message — never silently ignored.
    """
    if value is None:
        return None
    if value == "bundled":
        return ConstraintSheetStore.load_bundled()
    return ConstraintSheetStore.load_dir(value)


def _add_constraint_sheets_arg(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--constraint-sheets",
        default=None,
        metavar="bundled|PATH",
        help="可选：数据手册约束单（bundled 用内置单子，或传单子目录路径；默认关闭，不出 DS 告警）",
    )


def _add_multilayer_and_resolution_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--multilayer-config",
        default=None,
        metavar="PATH",
        help="可选：多层板规则与缝合窗口配置 JSON 路径（缺省用内置默认值，无效文件大声报错）",
    )
    p.add_argument(
        "--role-overrides",
        default=None,
        metavar="PATH",
        help="可选：多层板铜层角色人工覆写 JSON 路径（按板卡叠层校验，保留机器推断分歧证据）",
    )
    p.add_argument(
        "--user-constraints",
        default=None,
        metavar="PATH",
        help="可选：用户约束 JSON 文件路径（由 constraint-sheets user-add 生成）",
    )
    p.add_argument(
        "--resolution-log",
        default=None,
        metavar="PATH",
        help="可选：冲突裁决记录 JSON 路径（由 constraint-sheets resolve 生成；覆盖 MANDATORY 必需）",
    )


def _add_execution_token_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--execution-token", default=None,
        help="预演（--dry-run）签发的执行令牌；真实写回必须携带，绑定工程指纹/参数/ops，"
             "不一致整批拒绝（AUTHORIZATION_STALE）")
    parser.add_argument(
        "--expected-fingerprint", default=None,
        help="可选：预期工程基线指纹；若磁盘在预演后发生变化则直接拒绝（PCB_CHANGED）")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="layout-polish", description="LayoutPolish Agent — JLCEDA Pro PCB 体检与丝印美化助手")
    p.add_argument("--lceda-bin", default=None, help="可选：手动指定 lceda-pro.exe 路径")
    sub = p.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", help="检测本机嘉立创 EDA CLI 桥接连接状态")
    p_doc.set_defaults(func=cmd_doctor)

    p_upd = sub.add_parser("check-update", help="检查 GitHub Release 新版（仅比对版本，手动升级，见 docs/UPGRADE.md）")
    p_upd.set_defaults(func=cmd_check_update)

    p_ex = sub.add_parser(
        "examples",
        help="示例板：自绘三块随软件打包；29 块第三方板可选下载（4L×10/6L×10/8L×9）（默认不下载，下载前展示许可/署名/体积并需确认）")
    p_ex_sub = p_ex.add_subparsers(dest="examples_action", required=True)
    for _action, _help in (("list", "列出打包示例与可下载示例（离线）"),
                           ("status", "查看可下载示例的本地下载状态（离线）")):
        _p = p_ex_sub.add_parser(_action, help=_help)
        _p.add_argument("--cache-dir", default=None,
                        help="下载缓存目录（默认 ~/.layout_polish/examples）")
    p_ex_fetch = p_ex_sub.add_parser(
        "fetch", help="下载一块第三方示例板（显式确认 + SHA-256 校验，永不执行下载内容）")
    p_ex_fetch.add_argument("slug", help="示例板 slug（见 examples list）")
    p_ex_fetch.add_argument("--yes", action="store_true",
                            help="已阅读许可/署名/体积并确认下载（非交互环境必需）")
    p_ex_fetch.add_argument("--force", action="store_true",
                            help="已下载也重新下载校验")
    p_ex_fetch.add_argument("--cache-dir", default=None,
                            help="下载缓存目录（默认 ~/.layout_polish/examples）")
    p_ex.set_defaults(func=cmd_examples)

    p_unp = sub.add_parser("unpack", help="将 .epro2 工程归档解包为标准 .eprj3 目录")
    p_unp.add_argument("epro2", help=".epro2 文件路径")
    p_unp.add_argument("-o", "--output", required=True, help="输出 .eprj3 工程根目录")
    p_unp.add_argument("--name", default=None, help="工程名称（默认取输出目录名）")
    p_unp.add_argument("--no-sanitize", action="store_true", help="显式保留原始字段（默认自动脱敏，保留会被记录在脱敏清单中）")
    p_unp.add_argument("--sanitize-tier", default="local", choices=["local", "sharing"], help="脱敏层级：local 保留器件型号/BOM 供体检，sharing 更严（自由文本/丝印/器件标识一并清除）")
    p_unp.set_defaults(func=cmd_unpack)

    p_val = sub.add_parser("validate", help="调用 lceda-pro format validate 校验 .eprj3 工程完整性")
    p_val.add_argument("project", help=".eprj3 目录或 .eprj3 文件路径")
    p_val.set_defaults(func=cmd_validate)

    p_to = sub.add_parser(
        "tapeout-check",
        help="轻量投板三方签核（.esch2/.epcb2/BOM/CPL 一致性，三态退出码 PASS=0/FAIL=1/UNMEASURED=2）",
    )
    p_to.add_argument("project", help=".eprj3 目录、.eprj3 文件或单个 .epcb2 文件路径")
    p_to.add_argument("--bom", default=None, help="可选：外部 BOM 文件路径（CSV/TSV/JSON，默认按 .epcb2 器件表核对）")
    p_to.add_argument("--cpl", default=None, help="可选：CPL 贴片坐标文件路径（CSV/TSV/JSON，缺失时判 UNMEASURED）")
    p_to.add_argument("--pcb-index", type=int, default=None, help="可选：多 PCB 工程中按 0 起始序号选择单块板卡")
    p_to.add_argument("--pcb-title", default=None, help="可选：多 PCB 工程中按板卡标题/文件名选择单块板卡")
    p_to.add_argument("--cpl-pos-tol-mm", type=float, default=1.5, help="CPL 坐标距器件焊盘包络允许最大偏差（mm，默认 1.5）")
    p_to.add_argument("--rot-tol-deg", type=float, default=5.0, help="CPL 旋转角度允许偏差（度，默认 5.0）")
    p_to.add_argument("--out", default=None, help="将三态签核 JSON 保存到文件")
    p_to.set_defaults(func=cmd_tapeout_check)

    p_sch = sub.add_parser(
        "schematic-check",
        help="原理图级检查（悬空脚/悬空网络/引脚号/网名一致性/值可解析；退出码 PASS/WARN=0、FAIL=1、UNMEASURED=2）",
    )
    p_sch.add_argument("project", help=".eprj3 目录、.eprj3 文件或单个 .epcb2 文件路径")
    p_sch.add_argument("--pcb-index", type=int, default=None, help="可选：多 PCB 工程中按 0 起始序号选择单块板卡")
    p_sch.add_argument("--pcb-title", default=None, help="可选：多 PCB 工程中按板卡标题/文件名选择单块板卡")
    p_sch.add_argument("--out", default=None, help="将原理图检查 JSON 保存到文件")
    p_sch.set_defaults(func=cmd_schematic_check)

    p_gate = sub.add_parser(
        "bom-gate",
        help="BOM 门禁（位号/数量/值/型号/DNP 硬门；缺外部 BOM 判 UNMEASURED 不靠自洽放行；退出码 PASS=0/FAIL=1/UNMEASURED=2）",
    )
    p_gate.add_argument("project", help=".eprj3 目录、.eprj3 文件或单个 .epcb2 文件路径")
    p_gate.add_argument("--bom", default=None, help="可选：外部 BOM 文件路径（CSV/TSV/JSON；缺失时判 UNMEASURED）")
    p_gate.add_argument("--cpl", default=None, help="可选：CPL 贴片坐标文件路径（CSV/TSV/JSON，缺失时判 UNMEASURED）")
    p_gate.add_argument("--pcb-index", type=int, default=None, help="可选：多 PCB 工程中按 0 起始序号选择单块板卡")
    p_gate.add_argument("--pcb-title", default=None, help="可选：多 PCB 工程中按板卡标题/文件名选择单块板卡")
    p_gate.add_argument("--require-bom", action="store_true", help="缺外部 BOM 时从 UNMEASURED 升级为 FAIL（CI 场景）")
    p_gate.add_argument("--strict", action="store_true", help="PCB 器件缺失于 CPL 从 WARN 升级为 FAIL（安装孔/测试点除外）")
    p_gate.add_argument("--cpl-pos-tol-mm", type=float, default=1.5, help="CPL 坐标距器件焊盘包络允许最大偏差（mm，默认 1.5）")
    p_gate.add_argument("--rot-tol-deg", type=float, default=5.0, help="CPL 旋转角度允许偏差（度，默认 5.0）")
    p_gate.add_argument("--out", default=None, help="将 BOM 门禁 JSON 保存到文件")
    p_gate.set_defaults(func=cmd_bom_gate)

    p_aud = sub.add_parser("audit", help="对 .eprj3 工程执行 4+1 PCB 中后期体检与丝印冲突扫描（含 .esch2 原理图语义）")
    p_aud.add_argument("project", help=".eprj3 目录或 .eprj3 文件路径")
    p_aud.add_argument("--max-decouple-mm", type=float, default=5.0, help="去耦电容最大推荐距离（mm，默认 5.0）")
    p_aud.add_argument("--max-gnd-via-mm", type=float, default=3.0, help="电容 GND 焊盘到最近同网络地过孔最大推荐距离（mm，默认 3.0）")
    p_aud.add_argument("--max-skew-mm", type=float, default=None, help="差分对最大允许线长差（mm，默认按协议阈值）")
    p_aud.add_argument("--board-margin-mil", type=float, default=8.0, help="丝印距板框最小安全内缩间距（mil，默认 8.0）")
    p_aud.add_argument("--vendor", default="rules", help="M4/M5 语义推理模式（默认 rules 离线原理图规则；传 llm 使用 .env 中的 OpenAI 兼容配置）")
    _add_allow_cloud_egress_arg(p_aud)
    p_aud.add_argument("--timeout", type=int, default=35, help="大模型语义推理超时时间（秒，默认 35）")
    p_aud.add_argument("--fail-on", choices=["none", "error", "warn"], default="none",
                       help="CI 门禁：error/warn 级发现存在时退出 1（默认 none 恒退出 0）；参数/环境错误退出 2，解析失败退出 3")
    _add_constraint_sheets_arg(p_aud)
    _add_multilayer_and_resolution_args(p_aud)
    p_aud.add_argument("--modules", action="append", default=None, help="可选：按需指定运行模块（如 M1,M2,M3,CORR；省略按默认全量）")
    p_aud.add_argument("--aggregate", action="store_true", help="可选：附加纯确定性跨模块去重、冲突与 7 类工程证据关联汇总（零 LLM 开销）")
    p_aud.add_argument("--out", default=None, help="将 JSON 诊断报告保存到文件")
    p_aud.set_defaults(func=cmd_audit)

    p_fin = sub.add_parser("findings", help="列出全部 M1-M5 检查结果，每条带稳定 finding_id（只读，供 selective-fix 选择）")
    p_fin.add_argument("project", help=".eprj3 目录或 .eprj3 文件路径")
    p_fin.add_argument("--max-decouple-mm", type=float, default=5.0, help="去耦电容最大推荐距离（mm，默认 5.0）")
    p_fin.add_argument("--max-gnd-via-mm", type=float, default=3.0, help="电容 GND 焊盘到最近同网络地过孔最大推荐距离（mm，默认 3.0）")
    p_fin.add_argument("--max-skew-mm", type=float, default=None, help="差分对最大允许线长差（mm，默认按协议阈值）")
    p_fin.add_argument("--board-margin-mil", type=float, default=8.0, help="丝印距板框最小安全内缩间距（mil，默认 8.0）")
    p_fin.add_argument("--timeout", type=int, default=35, help="大模型语义推理超时时间（秒，默认 35）")
    _add_constraint_sheets_arg(p_fin)
    _add_multilayer_and_resolution_args(p_fin)
    p_fin.add_argument("--modules", action="append", default=None, help="可选：按需指定运行模块（如 M1,M3；省略按默认行为）")
    p_fin.add_argument("--include-cross-doc", action="store_true", help="可选：将只读 SCH/BOM/M6 结果投影入统一 Finding 并输出跨模块冲突汇总")
    p_fin.add_argument("--include-m6", action="store_true", help="可选：将 4+ 层板 M6 叠层角色/缝合/回流评估映射入统一 Finding")
    p_fin.add_argument("--aggregate", action="store_true", help="可选：启用纯确定性跨模块去重、冲突与根因汇总（零 LLM 开销）")
    p_fin.add_argument("--bom", default=None, help="可选：配合 --include-cross-doc 传入外部 BOM 文件路径")
    p_fin.add_argument("--cpl", default=None, help="可选：配合 --include-cross-doc 传入外部 CPL 文件路径")
    p_fin.add_argument("--out", default=None, help="将 JSON 发现清单保存到文件")
    p_fin.set_defaults(func=cmd_findings)

    p_sf = sub.add_parser("selective-fix", help="只修复用户选中的 finding_id，未选中对象绝不修改；支持单选/多选/全选可修复项/跳过")
    p_sf.add_argument("project", help=".eprj3 目录、.eprj3 文件或单个 .epcb2 文件路径")
    p_sf.add_argument("--finding-ids", action="append", default=None, help="要修复的 finding_id（逗号分隔或重复传参；见 findings 命令输出）")
    p_sf.add_argument("--all-fixable", action="store_true", help="全选全部可修复项（不可修复项仍被排除，需用户主动选择才执行）")
    p_sf.add_argument("--skip", action="append", default=None, help="主动跳过的 finding_id（逗号分隔或重复传参）")
    p_sf.add_argument("--max-decouple-mm", type=float, default=5.0, help="去耦电容最大推荐距离（mm，默认 5.0）")
    p_sf.add_argument("--max-gnd-via-mm", type=float, default=3.0, help="电容 GND 焊盘到最近同网络地过孔最大推荐距离（mm，默认 3.0）")
    p_sf.add_argument("--max-skew-mm", type=float, default=None, help="差分对最大允许线长差（mm，默认按协议阈值）")
    p_sf.add_argument("--board-margin-mil", type=float, default=8.0, help="丝印距板框最小安全内缩间距（mil，默认 8.0）")
    p_sf.add_argument("--timeout", type=int, default=35, help="大模型语义推理超时时间（秒，默认 35）")
    p_sf.add_argument("--request-id", default=None, help="幂等请求 ID；重复提交同一 ID 直接返回首次结果，不重新执行")
    p_sf.add_argument("--cancel-after", type=int, default=None, help="执行 N 个批次后取消（剩余项记 SKIPPED）")
    p_sf.add_argument("--dry-run", action="store_true", help="仅预演并输出逐项预检/执行计划，不修改磁盘文件")
    p_sf.add_argument("--no-validate", action="store_true", help="跳过写回后 lceda-pro format validate 门禁（等价显式允许无校验写盘，结果降级未验证）")
    _add_execution_token_arg(p_sf)
    p_sf.add_argument("--allow-unvalidated-write", action="store_true", help="无 lceda-pro 时显式允许无校验写盘（默认拒绝；结果降级 APPLIED_UNVERIFIED_FORMAT）")
    p_sf.add_argument("--keep-partial-success", action="store_true", help="预先声明保留部分成功（默认整批回滚；该声明绑定进 execution token；不豁免 --verify-drc 门禁）")
    _add_verify_drc_arg(p_sf, selective=True)
    p_sf.add_argument("--repair-mode", choices=("manual", "auto"), default=None,
                      help="修复模式：manual=手动开关授权；auto=自动三档白名单（默认 auto/conservative）")
    p_sf.add_argument("--auto-level", choices=("conservative", "balanced", "aggressive"), default=None,
                      help="自动档位：conservative 保守（丝印/倒角/落平面地过孔/缝合孔）；"
                           "balanced 均衡（加铺铜/参考层，须 --verify-drc 前后对比）；"
                           "aggressive 激进（加布局移动，须过布局判断门）")
    p_sf.add_argument("--manual-switch", action="append", default=None,
                      choices=("agnd_dgnd_connection", "ground_net_merge",
                               "unconfirmed_pour", "reference_layer_change"),
                      help="手动开关（可重复）：AGND/DGND 连接/地网合并/未确认铺铜/参考层；写入审计日志")
    p_sf.add_argument("--layout-gate-approved", action="store_true",
                      help="旧式布局门布尔标志（单独使用不放行布局级动作，须改用评估哈希确认）")
    p_sf.add_argument("--layout-gate-approved-hash", action="append", default=None,
                      help="布局判断门评估哈希确认（可重复；哈希见 findings/selective-fix 输出的 "
                           "layout_gate_assessments，绑定影响面评估与板指纹，写入审计与执行令牌）")
    p_sf.add_argument("--include-m6", action="store_true",
                      help="收集 M6 多层发现（证据充分的换层缝合可选择修复）")
    p_sf.add_argument("--permission-mode",
                      choices=("read_only", "authorized", "auto_review", "full_access"),
                      default=None,
                      help="权限四模式：read_only 只读零写 / authorized 授权更改逐项审批（默认）/ "
                           "auto_review 自动审查（≥30 次人工决定且跨≥3 会话或≥2 板解锁，"
                           "经验桶低置信回退逐项）/ full_access 完全权限（硬清单仍需手动开关）")
    p_sf.add_argument("--permission-session-id", default=None,
                      help="权限经验的会话标识（自动审查解锁的跨会话计数；不传记为 unspecified）")
    p_sf.add_argument("--experience-store", default=None,
                      help="经验存储文件路径（默认 ~/.layout_polish/repair_experience.json）")
    p_sf.add_argument("--human-decision", action="append", default=None,
                      help="逐项人工决定 finding_id=approve|reject|modified（可重复；"
                           "拒绝冻结对应经验桶）")
    p_sf.add_argument("--backup-dir", default=None, help="自定义快照备份目录")
    _add_constraint_sheets_arg(p_sf)
    p_sf.add_argument("--out", default=None, help="将 JSON 修复报告保存到文件")
    p_sf.set_defaults(func=cmd_selective_fix)

    p_cs = sub.add_parser(
        "constraint-sheets",
        help="现场约束单流水线：识别板上芯片 → 拉取数据手册 → 脚手架提取单 → 校验并接线（默认关闭，不改 M1-M5）",
    )
    p_cs_sub = p_cs.add_subparsers(dest="cs_action", required=True)
    p_cs_list = p_cs_sub.add_parser("list", help="列出工程每块板的芯片（位号/型号/封装/已有单子情况），只读")
    p_cs_list.add_argument("project", help=".eprj3 目录或单个 .epcb2 文件路径（.epro2 需先 unpack）")
    p_cs_list.add_argument("--store", default=None, metavar="bundled|PATH", help="可选：用哪组单子判断已有覆盖（默认不查单子）")
    p_cs_list.add_argument("--out", default=None, help="将 JSON 库存保存到文件")
    p_cs_plan = p_cs_sub.add_parser("plan", help="本地识别缺失单子并列出出境清单（默认零外联；--fetch --allow-outbound 才拉取数据手册）")
    p_cs_plan.add_argument("project", help=".eprj3 目录路径")
    p_cs_plan.add_argument("--store", default=None, metavar="bundled|PATH", help="可选：已有单子来源（默认 bundled）")
    p_cs_plan.add_argument("--work-dir", required=True, help="数据手册与工作单的缓存目录（不在仓库内）")
    p_cs_plan.add_argument("--out-dir", required=True, help="生成的单子输出目录（供 --constraint-sheets 使用）")
    p_cs_plan.add_argument("--fetch", action="store_true", help="请求拉取数据手册（仍需 --allow-outbound 显式授权，否则只出清单零请求）")
    p_cs_plan.add_argument("--allow-outbound", action="store_true", help="显式授权向 LCSC/ST/TI 查询清单中的型号标识（不含工程名/位号/数量/BOM 组合）")
    p_cs_plan.add_argument("--no-fetch", action="store_true", help="只识别不拉取数据手册（默认行为，兼容保留）")
    p_cs_plan.add_argument("--out", default=None, help="将 JSON 计划保存到文件")
    p_cs_fetch = p_cs_sub.add_parser("fetch", help="拉取单个型号的数据手册 PDF（+ pdftotext 文本）")
    p_cs_fetch.add_argument("--mpn", required=True, help="型号，如 STM32F405RGT6")
    p_cs_fetch.add_argument("--lcsc", default=None, help="可选：LCSC 编号，如 C123456")
    p_cs_fetch.add_argument("--work-dir", required=True, help="缓存目录")
    p_cs_fetch.add_argument("--allow-outbound", action="store_true", help="显式授权向 LCSC/ST/TI 查询该型号标识（默认未授权只出清单零请求）")
    p_cs_fetch.add_argument("--out", default=None, help="将 JSON 结果保存到文件")
    p_cs_scaf = p_cs_sub.add_parser("scaffold", help="为单个芯片生成提取工作单（按 SOP.md 五站法）")
    p_cs_scaf.add_argument("--mpn", required=True, help="型号")
    p_cs_scaf.add_argument("--datasheet-title", required=True, help="数据手册标题")
    p_cs_scaf.add_argument("--datasheet-revision", required=True, help="数据手册版本，如 DS8626 Rev 12")
    p_cs_scaf.add_argument("--datasheet-url", required=True, help="数据手册 URL")
    p_cs_scaf.add_argument("--pdf", default=None, help="可选：已下载 PDF 路径")
    p_cs_scaf.add_argument("--text", default=None, help="可选：已提取文本路径")
    p_cs_scaf.add_argument("--board", default=None, help="可选：板卡标题")
    p_cs_scaf.add_argument("--designator", action="append", default=None, help="可选：位号，可重复传参")
    p_cs_scaf.add_argument("--package", default=None, help="可选：封装，如 LQFP-64")
    p_cs_scaf.add_argument("--out", default=None, help="将 JSON 工作单保存到文件")
    p_cs_write = p_cs_sub.add_parser("write", help="校验一张已写好的单子并接线到输出目录（校验失败则大声拒绝，不写文件）")
    p_cs_write.add_argument("--sheet", required=True, help="单子 JSON 文件路径")
    p_cs_write.add_argument("--out-dir", required=True, help="单子输出目录")
    p_cs_sheets = p_cs_sub.add_parser("sheets", help="列出单子库里的单子（型号/数据手册版本/单子版本/约束数），只读")
    p_cs_sheets.add_argument("--store", required=True, metavar="bundled|PATH", help="单子来源（bundled 或单子目录路径）")
    p_cs_sheets.add_argument("--out", default=None, help="将 JSON 保存到文件")
    p_cs_show = p_cs_sub.add_parser("show", help="打印一张单子的完整 v2 JSON，只读")
    p_cs_show.add_argument("--store", required=True, metavar="bundled|PATH", help="单子来源（bundled 或单子目录路径）")
    p_cs_show.add_argument("--mpn", required=True, help="型号，如 AMS1117-3.3")
    p_cs_show.add_argument("--out", default=None, help="将 JSON 保存到文件")
    p_cs_edit = p_cs_sub.add_parser("edit", help="改一张单子里的单条约束（改完校验通过才写盘，单子版本 +1；只作用于目录型单子库，不改 bundled）")
    p_cs_edit.add_argument("--store", required=True, metavar="PATH", help="单子目录路径")
    p_cs_edit.add_argument("--mpn", required=True, help="型号，如 AMS1117-3.3")
    p_cs_edit.add_argument("--constraint-id", required=True, help="约束 ID，如 AMS1117-APP-OUTCAP")
    p_cs_edit.add_argument("--set", action="append", default=None, metavar="FIELD=VALUE", help="要改的字段，可重复（如 --set check.min_uF=10 --set confidence=medium）")
    p_cs_edit.add_argument("--confirm", action="store_true", help="同时把该约束标记为人工已确认（user_confirmed=true）")
    p_cs_edit.add_argument("--out", default=None, help="将 JSON 结果保存到文件")
    p_cs_del = p_cs_sub.add_parser("delete", help="从一张单子里删除单条约束（校验通过才写盘，单子版本 +1）")
    p_cs_del.add_argument("--store", required=True, metavar="PATH", help="单子目录路径")
    p_cs_del.add_argument("--mpn", required=True, help="型号")
    p_cs_del.add_argument("--constraint-id", required=True, help="约束 ID")
    p_cs_del.add_argument("--out", default=None, help="将 JSON 结果保存到文件")
    p_cs_en = p_cs_sub.add_parser("enable", help="启用一条约束（被禁用的约束仍被校验，但审计时跳过）")
    p_cs_en.add_argument("--store", required=True, metavar="PATH", help="单子目录路径")
    p_cs_en.add_argument("--mpn", required=True, help="型号")
    p_cs_en.add_argument("--constraint-id", required=True, help="约束 ID")
    p_cs_en.add_argument("--out", default=None, help="将 JSON 结果保存到文件")
    p_cs_dis = p_cs_sub.add_parser("disable", help="禁用一条约束（审计时跳过，但仍被校验；重新启用用 enable）")
    p_cs_dis.add_argument("--store", required=True, metavar="PATH", help="单子目录路径")
    p_cs_dis.add_argument("--mpn", required=True, help="型号")
    p_cs_dis.add_argument("--constraint-id", required=True, help="约束 ID")
    p_cs_dis.add_argument("--out", default=None, help="将 JSON 结果保存到文件")
    p_cs_imp = p_cs_sub.add_parser("import", help="把一张单子校验后导入单子目录（同器件不同数据手册版本会大声拒绝，不写盘）")
    p_cs_imp.add_argument("--sheet", required=True, help="单子 JSON 文件路径")
    p_cs_imp.add_argument("--out-dir", required=True, help="单子输出目录")
    p_cs_exp = p_cs_sub.add_parser("export", help="把一张单子从单子库导出为独立 JSON 文件")
    p_cs_exp.add_argument("--store", required=True, metavar="bundled|PATH", help="单子来源（bundled 或单子目录路径）")
    p_cs_exp.add_argument("--mpn", required=True, help="型号")
    p_cs_exp.add_argument("--out", required=True, help="导出文件路径")
    p_cs_con = p_cs_sub.add_parser("conflicts", help="列出单子库里的冲突（版本内记录的变体分歧、用户约束与数据手册/通用规则的冲突），双面证据，只读")
    p_cs_con.add_argument("--store", required=True, metavar="bundled|PATH", help="单子来源（bundled 或单子目录路径）")
    p_cs_con.add_argument("--user-constraints", default=None, help="可选：用户约束 JSON 文件路径")
    p_cs_con.add_argument("--log", default=None, help="可选：冲突处理记录 JSON 路径（已处理的冲突会标出胜方）")
    p_cs_con.add_argument("--out", default=None, help="将 JSON 保存到文件")
    p_cs_res = p_cs_sub.add_parser("resolve", help="记录一次冲突处理决定（写入处理记录 JSON；覆盖 MANDATORY 约束必须 --confirm + --reason）")
    p_cs_res.add_argument("--log", required=True, help="冲突处理记录 JSON 路径")
    p_cs_res.add_argument("--conflict-id", required=True, help="冲突 ID（见 conflicts 输出）")
    p_cs_res.add_argument("--decision", required=True, choices=["datasheet", "user", "generic", "variant"], help="胜方")
    p_cs_res.add_argument("--reason", required=True, help="处理理由（记入记录，不可为空）")
    p_cs_res.add_argument("--by", default=None, help="可选：决定人")
    p_cs_res.add_argument("--confirm", action="store_true", help="人工确认（用户侧胜出时必需）")
    p_cs_res.add_argument("--store", default=None, metavar="bundled|PATH", help="可选：用于查冲突种类的单子来源")
    p_cs_res.add_argument("--user-constraints", default=None, help="可选：配合 --store 查冲突种类的用户约束文件")
    p_cs_ua = p_cs_sub.add_parser("user-add", help="向用户约束文件追加一条用户约束")
    p_cs_ua.add_argument("--file", required=True, help="用户约束 JSON 文件路径")
    p_cs_ua.add_argument("--id", required=True, help="用户约束 ID")
    p_cs_ua.add_argument("--target-mpn", default=None, help="针对的芯片型号（device_override）")
    p_cs_ua.add_argument("--target-designator", default=None, help="可选：针对的位号")
    p_cs_ua.add_argument("--kind", default="device_override", choices=["device_override", "generic_override"], help="约束种类（默认 device_override）")
    p_cs_ua.add_argument("--parameter", required=True, help="覆盖对象：约束 ID（device_override）或通用规则键（generic_override，如 m3_max_decouple_mm）")
    p_cs_ua.add_argument("--value", required=True, help="覆盖值（数字/布尔按 JSON 解析，其余按字符串）")
    p_cs_ua.add_argument("--reason", default=None, help="可选：理由")
    p_cs_ua.add_argument("--by", default=None, help="可选：提出人")
    p_cs_ua.add_argument("--confirm", action="store_true", help="人工确认该约束")
    p_cs_ul = p_cs_sub.add_parser("user-list", help="列出用户约束文件里的约束，只读")
    p_cs_ul.add_argument("--file", required=True, help="用户约束 JSON 文件路径")
    p_cs_ul.add_argument("--out", default=None, help="将 JSON 保存到文件")
    p_cs.set_defaults(func=cmd_constraint_sheets)

    p_ch = sub.add_parser("chamfer", help="对 .eprj3/.epcb2 执行 M2 安全 45° 自动倒角修复并安全写回")
    p_ch.add_argument("project", help=".eprj3 目录、.eprj3 文件或单个 .epcb2 文件路径")
    p_ch.add_argument("--chamfer-mil", type=float, default=None, help="目标倒角切边长度（mil，默认按线宽自适应）")
    p_ch.add_argument("--min-chamfer-mil", type=float, default=4.0, help="最小可接受倒角切边（mil，默认 4.0）")
    p_ch.add_argument("--min-clearance-mil", type=float, default=None, help="异网安全间距门槛（mil；缺省按 design rule/默认 6.0 解析并报告来源）")
    p_ch.add_argument("--right-angle-only", action="store_true", help="仅修复直角拐点（82°..95°），跳过锐角")
    p_ch.add_argument("--dry-run", action="store_true", help="仅预演分析并输出前后对比，不修改磁盘文件")
    p_ch.add_argument("--no-validate", action="store_true", help="跳过写回后 lceda-pro format validate 门禁")
    _add_verify_drc_arg(p_ch)
    _add_execution_token_arg(p_ch)
    p_ch.add_argument("--request-id", default=None, help="可选：跨进程幂等请求 ID（同 ID 异参拒绝 REQUEST_ID_CONFLICT）")
    p_ch.add_argument("--backup-dir", default=None, help="自定义快照备份目录")
    p_ch.add_argument("--out", default=None, help="将 JSON 修复报告保存到文件")
    p_ch.set_defaults(func=cmd_chamfer)

    p_gv = sub.add_parser("gnd-vias", help="对 .eprj3/.epcb2 执行 M3/M5 电容与电源模块就近安全补打地过孔并写回")
    p_gv.add_argument("project", help=".eprj3 目录、.eprj3 文件或单个 .epcb2 文件路径")
    p_gv.add_argument("--max-gnd-via-mm", type=float, default=3.0, help="目标地过孔最大允许距离阈值（mm，默认 3.0）")
    p_gv.add_argument("--max-offset-mm", type=float, default=1.6, help="新过孔距焊盘最大搜索半径（mm，默认 1.6）")
    p_gv.add_argument("--via-diameter-mil", type=float, default=None, help="过孔外径（mil，默认自适应板卡中位数）")
    p_gv.add_argument("--hole-diameter-mil", type=float, default=None, help="过孔孔径（mil，默认自适应板卡中位数）")
    p_gv.add_argument("--min-clearance-mil", type=float, default=6.0, help="过孔与扇出短线最小安全间距（mil，默认 6.0）")
    p_gv.add_argument("--board-margin-mil", type=float, default=15.0, help="过孔距板框/挖槽最小内缩间距（mil，默认 15.0）")
    p_gv.add_argument("--caps-only", action="store_true", help="仅处理 M3 去耦电容，跳过 M5 电源模块芯片地脚")
    p_gv.add_argument("--dry-run", action="store_true", help="仅预演计算并输出前后对比，不修改磁盘文件")
    p_gv.add_argument("--no-validate", action="store_true", help="跳过写回后 lceda-pro format validate 门禁")
    _add_verify_drc_arg(p_gv)
    _add_execution_token_arg(p_gv)
    p_gv.add_argument("--request-id", default=None, help="可选：跨进程幂等请求 ID（同 ID 异参拒绝 REQUEST_ID_CONFLICT）")
    p_gv.add_argument("--backup-dir", default=None, help="自定义快照备份目录")
    p_gv.add_argument("--out", default=None, help="将 JSON 补孔报告保存到文件")
    p_gv.set_defaults(func=cmd_gnd_vias)

    p_sk = sub.add_parser("silkscreen", help="对 .eprj3/.epcb2 执行 M1 丝印全局无碰撞自动排版并安全写回")
    p_sk.add_argument("project", help=".eprj3 目录、.eprj3 文件或单个 .epcb2 文件路径")
    p_sk.add_argument("--pad-margin-mil", type=float, default=2.0, help="丝印距焊盘最小安全间距（mil，默认 2.0）")
    p_sk.add_argument("--silk-margin-mil", type=float, default=2.0, help="丝印互距最小安全间距（mil，默认 2.0）")
    p_sk.add_argument("--board-margin-mil", type=float, default=8.0, help="丝印距板框最小内缩间距（mil，默认 8.0）")
    p_sk.add_argument("--min-font-size-mil", type=float, default=31.5, help="嘉立创最小可读字高（mil，默认 31.5）")
    p_sk.add_argument("--min-stroke-mil", type=float, default=5.5, help="嘉立创最小可读线宽（mil，默认 5.5）")
    p_sk.add_argument("--font-size-mil", type=float, default=None, help="可选：全局统一目标字高（mil）")
    p_sk.add_argument("--stroke-width-mil", type=float, default=None, help="可选：全局统一目标线宽（mil）")
    p_sk.add_argument("--no-font-shrink", action="store_true", help="禁用极端拥挤区域的自适应微缩字号兜底")
    p_sk.add_argument("--preferred-angle", choices=["auto", "0", "90"], default="auto", help="统一目标朝向（默认 auto 自动识别主导方向，通常为 0°；也可指定 0 或 90）")
    p_sk.add_argument("--repack-all", action="store_true", help="全局重排全部可动位号（默认优先保持已无冲突位号不动）")
    p_sk.add_argument("--seed", type=int, default=42, help="模拟退火确定性随机种子（默认 42）")
    p_sk.add_argument("--dry-run", action="store_true", help="仅预演求解并输出前后对比，不修改磁盘文件")
    p_sk.add_argument("--no-validate", action="store_true", help="跳过写回后 lceda-pro format validate 门禁")
    _add_verify_drc_arg(p_sk)
    _add_execution_token_arg(p_sk)
    p_sk.add_argument("--request-id", default=None, help="可选：跨进程幂等请求 ID（同 ID 异参拒绝 REQUEST_ID_CONFLICT）")
    p_sk.add_argument("--backup-dir", default=None, help="自定义快照备份目录")
    p_sk.add_argument("--out", default=None, help="将 JSON 重排报告保存到文件")
    p_sk.set_defaults(func=cmd_silkscreen)

    p_pl = sub.add_parser("pin-labels", help="读取 .esch2 原理图自动生成排针/接口功能丝印（STRING）并安全写回（默认 rules 离线，可选 --vendor llm）")
    p_pl.add_argument("project", help=".eprj3 目录、.eprj3 文件或单个 .epcb2 文件路径")
    p_pl.add_argument("--vendor", default="rules", help="语义标脚模式（默认 rules 离线规则；传 --vendor llm 启用大模型增强，超时 35s 失败自动回退 rules）")
    _add_allow_cloud_egress_arg(p_pl)
    p_pl.add_argument("--designators", action="append", default=None, help="可选：限定排针/接口位号（支持逗号分隔或重复传参，如 --designators H1,H2）")
    p_pl.add_argument("--font-size-mil", type=float, default=35.0, help="目标标脚字高（mil，默认 35.0）")
    p_pl.add_argument("--min-font-size-mil", type=float, default=31.5, help="嘉立创最小可读字高（mil，默认 31.5）")
    p_pl.add_argument("--stroke-width-mil", type=float, default=6.0, help="标脚丝印线宽（mil，默认 6.0）")
    p_pl.add_argument("--pad-margin-mil", type=float, default=2.0, help="丝印距焊盘最小安全间距（mil，默认 2.0）")
    p_pl.add_argument("--silk-margin-mil", type=float, default=2.0, help="丝印互距最小安全间距（mil，默认 2.0）")
    p_pl.add_argument("--board-margin-mil", type=float, default=8.0, help="丝印距板框最小内缩间距（mil，默认 8.0）")
    p_pl.add_argument("--no-skip-existing", action="store_true", help="即使焊盘旁已有相同文字丝印也继续补标")
    p_pl.add_argument("--timeout", type=int, default=35, help="大模型调用超时时间（秒，默认 35）")
    p_pl.add_argument("--dry-run", action="store_true", help="仅预演语义推理与无碰撞选位，不修改磁盘文件")
    p_pl.add_argument("--no-validate", action="store_true", help="跳过写回后 lceda-pro format validate 门禁")
    _add_verify_drc_arg(p_pl)
    _add_execution_token_arg(p_pl)
    p_pl.add_argument("--request-id", default=None, help="可选：跨进程幂等请求 ID（同 ID 异参拒绝 REQUEST_ID_CONFLICT）")
    p_pl.add_argument("--backup-dir", default=None, help="自定义快照备份目录")
    p_pl.add_argument("--out", default=None, help="将 JSON 标脚报告保存到文件")
    p_pl.set_defaults(func=cmd_pin_labels)

    p_tm = sub.add_parser("test-model", help="验证当前 OpenAI 兼容大模型配置（LLM_BASE_URL / LLM_API_KEY / LLM_MODEL）的 API 连通性")
    p_tm.add_argument("--vendor", default=RECOMMENDED_VENDOR, help="模型模式或预设名称（默认 llm，读取 .env 中的统一 OpenAI 兼容配置）")
    _add_allow_cloud_egress_arg(p_tm)
    p_tm.add_argument("--timeout", type=int, default=20, help="请求超时时间（秒，默认 20）")
    p_tm.set_defaults(func=cmd_test_model)

    p_adv = sub.add_parser("advise", help="基于真实体检数据生成针对性中文改板方案（默认 rules 离线，传 --vendor llm 启用大模型增强）")
    p_adv.add_argument("project", help=".eprj3 目录或 .eprj3 文件路径")
    p_adv.add_argument("--focus", default="M3", choices=["M2", "M3", "M4", "M5"], help="聚焦模块（默认 M3）")
    p_adv.add_argument("--vendor", default="rules", help="推理模式（默认 rules 纯离线规则；传 --vendor llm 读取 .env 统一配置，超时 35s 失败自动回退 rules）")
    _add_allow_cloud_egress_arg(p_adv)
    p_adv.add_argument("--max-decouple-mm", type=float, default=5.0, help="去耦电容最大推荐距离（mm，默认 5.0）")
    p_adv.add_argument("--max-gnd-via-mm", type=float, default=3.0, help="电容 GND 焊盘到最近同网络地过孔最大推荐距离（mm，默认 3.0）")
    p_adv.add_argument("--max-skew-mm", type=float, default=None, help="差分对最大允许线长差（mm，默认按协议阈值）")
    p_adv.add_argument("--board-margin-mil", type=float, default=8.0, help="丝印距板框最小安全内缩间距（mil，默认 8.0）")
    p_adv.add_argument("--timeout", type=int, default=35, help="大模型调用超时时间（秒，默认 35）")
    p_adv.add_argument("--context-packet", action="store_true", help="可选：打包任务作用域化 EngineeringContextPacket 并在超预算时分批切片")
    p_adv.add_argument("--max-chars", type=int, default=12000, help="上下文打包最大字符预算（默认 12000）")
    p_adv.add_argument("--aggregate", action="store_true", help="可选：启用确定性跨模块证据关联")
    p_adv.add_argument("--out", default=None, help="将整改建议 JSON 保存到文件")
    p_adv.set_defaults(func=cmd_advise)

    p_rep = sub.add_parser("report", help="生成独立可打开的可视化 SVG/HTML 红线诊断与整改前后对比报告")
    p_rep.add_argument("project", help=".eprj3 目录、.eprj3 文件或单个 .epcb2 文件路径")
    p_rep.add_argument("--out", default="layout_polish_report.html", help="输出 HTML 报告路径（默认 layout_polish_report.html）")
    p_rep.add_argument("--compare-after", default=None, help="可选：整改后的 .eprj3/.epcb2 路径，生成双栏前后可视化对比报告")
    p_rep.add_argument("--pcb-index", type=int, default=None, help="可选：多 PCB 工程中按 0 起始序号选择单块目标板")
    p_rep.add_argument("--pcb-title", default=None, help="可选：多 PCB 工程中按板卡名称/文件名选择单块目标板")
    p_rep.add_argument("--all-boards", action="store_true", help="多 PCB 工程中强制输出全部板卡分板报告与汇总页")
    p_rep.add_argument("--max-decouple-mm", type=float, default=5.0, help="去耦电容最大推荐距离（mm，默认 5.0）")
    p_rep.add_argument("--max-gnd-via-mm", type=float, default=3.0, help="电容 GND 焊盘到最近同网络地过孔最大推荐距离（mm，默认 3.0）")
    p_rep.add_argument("--max-skew-mm", type=float, default=None, help="差分对最大允许线长差（mm，默认按协议阈值）")
    p_rep.add_argument("--board-margin-mil", type=float, default=8.0, help="丝印距板框最小安全内缩间距（mil，默认 8.0）")
    p_rep.add_argument("--vendor", default="rules", help="M4/M5 语义推理模式（默认 rules 离线原理图规则；传 llm 使用 .env 中的 OpenAI 兼容配置）")
    _add_allow_cloud_egress_arg(p_rep)
    p_rep.add_argument("--timeout", type=int, default=35, help="大模型语义推理超时时间（秒，默认 35）")
    p_rep.set_defaults(func=cmd_report)

    p_ev = sub.add_parser("eval-models", help="运行多厂商大模型横向兼容评测矩阵并生成脱敏日志与 Markdown 对比表")
    add_eval_arguments(p_ev)
    p_ev.set_defaults(func=cmd_eval_models)

    p_be = sub.add_parser("build-eext", help="打包 v0.9 嘉立创 EDA 扩展（.eext，内联工作台 + 画布直连 + 同款矢量丝印图标）")
    p_be.add_argument("--out-dir", default="dist", help="输出 .eext 目录（默认 dist/）")
    p_be.add_argument("--port", type=int, default=8765, help="扩展工作台默认连接的本地桥接端口（默认 8765）")
    p_be.add_argument("--no-refresh-logo", action="store_true", help="保留现有 images/logo.png 不重新渲染")
    p_be.add_argument("--sync-iframe", action="store_true", help="同步刷新工作区 extensions/layout-polish-eext/iframe/index.html")
    p_be.set_defaults(func=cmd_build_eext)

    p_srv = sub.add_parser("serve", help="启动按需轻量本地 HTTP 桥接服务（供嘉立创 EDA 弹窗工作台 / 浏览器调用）")
    p_srv.add_argument("--host", default="127.0.0.1", help="监听地址（默认仅本机 127.0.0.1）")
    p_srv.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    p_srv.add_argument(
        "--allow-origin",
        action="append",
        default=[],
        help="额外允许跨源调用的精确 Origin，如 https://example.com（可重复；不支持 * 通配符）",
    )
    p_srv.add_argument("--open", action="store_true", help="启动后在默认浏览器打开工作台预览")
    p_srv.add_argument("--background", action="store_true", help="按需在后台轻量启动并立即返回 JSON 状态（不安装开机自启）")
    p_srv.set_defaults(func=cmd_serve)

    p_br = sub.add_parser(
        "bridge",
        help="按需启停、探测与一键唤醒协议管理（start / stop / status / register-protocol / unregister-protocol / protocol-status / handle-uri）",
    )
    p_br.add_argument(
        "bridge_action",
        choices=[
            "start",
            "stop",
            "status",
            "register-protocol",
            "unregister-protocol",
            "protocol-status",
            "handle-uri",
        ],
        help="操作：start / stop / status / register-protocol / unregister-protocol / protocol-status / handle-uri",
    )
    p_br.add_argument("uri", nargs="?", default=None, help="供 handle-uri 使用的 layoutpolish:// 协议地址")
    p_br.add_argument("--host", default="127.0.0.1", help="桥接监听地址（默认 127.0.0.1）")
    p_br.add_argument("--port", type=int, default=8765, help="桥接监听端口（默认 8765）")
    p_br.add_argument("--open", action="store_true", help="start 时顺带在浏览器打开工作台预览")
    p_br.set_defaults(func=cmd_bridge)

    p_st = sub.add_parser("studio", help="启动 LayoutPolish Studio 独立桌面工作台（pywebview / 独立浏览器窗口）")
    p_st.add_argument("--host", default="127.0.0.1", help="本地服务监听地址（默认 127.0.0.1）")
    p_st.add_argument("--port", type=int, default=8765, help="本地服务监听端口（默认 8765）")
    p_st.add_argument("--project", default=None, help="可选：启动时自动加载的 .eprj3 工程路径")
    p_st.add_argument("--browser", action="store_true", help="强制使用独立浏览器窗口模式而非 pywebview")
    p_st.add_argument("--dev-url", default=None, help="可选：Vite 前端开发服务器地址（如 http://127.0.0.1:5173）")
    p_st.add_argument("--width", type=int, default=1440, help="窗口默认宽度（默认 1440）")
    p_st.add_argument("--height", type=int, default=900, help="窗口默认高度（默认 900）")
    p_st.set_defaults(func=cmd_studio)

    p_mcp = sub.add_parser("mcp", help="启动零第三方依赖的标准 stdio JSON-RPC 2.0 MCP Server")
    p_mcp.add_argument(
        "--framing",
        choices=["auto", "ndjson", "content-length"],
        default="auto",
        help="stdio 传输帧格式（默认 auto：自动镜像客户端 Content-Length 或 NDJSON）",
    )
    p_mcp.set_defaults(func=cmd_mcp)

    p_mc = sub.add_parser("mcp-config", help="导出各主流 AI 宿主可直接粘贴的 mcpServers JSON 配置")
    add_mcp_config_arguments(p_mc)
    p_mc.set_defaults(func=cmd_mcp_config)

    p_smt = sub.add_parser("smt-cost", help="只读分析立创 SMT 扩展库阻容基础库平替（静态目录快照，严谨校验英制封装，节省为估算需人工核实）")
    p_smt.add_argument("project", help=".eprj3 目录、.eprj3 文件或单个 .epcb2 文件路径")
    p_smt.add_argument("--pcb-index", type=int, default=None, help="多 PCB 工程时指定 0-based 板卡索引")
    p_smt.add_argument("--pcb-title", default=None, help="多 PCB 工程时按板名或文件名选择")
    p_smt.add_argument("--out", default=None, help="可选：将 JSON 分析结果写入指定文件")
    p_smt.set_defaults(func=cmd_smt_cost)

    p_asm = sub.add_parser("assembly", help="导出离线交互式焊接装配位号图 SVG/HTML（底面自动镜像；可视化辅助，非生产签核）")
    p_asm.add_argument("project", help=".eprj3 目录、.eprj3 文件或单个 .epcb2 文件路径")
    p_asm.add_argument("--out", default=None, help="输出 .html 或 .svg 文件路径（默认写当前目录，不写工程目录）")
    p_asm.add_argument("--side", choices=["top", "bottom", "both"], default="both", help="导出面别：top / bottom / both（默认 both）")
    p_asm.add_argument("--format", choices=["html", "svg"], default=None, help="导出格式（默认按 --out 后缀或 html）")
    p_asm.add_argument("--pcb-index", type=int, default=None, help="多 PCB 工程时指定 0-based 板卡索引")
    p_asm.add_argument("--pcb-title", default=None, help="多 PCB 工程时按板名或文件名选择")
    p_asm.set_defaults(func=cmd_assembly)

    p_al = sub.add_parser("audit-log", help="只读查询与校验本地哈希链审计日志（list / show / verify）")
    p_al.add_argument("audit_action", choices=["list", "show", "verify"], help="操作：list / show / verify")
    p_al.add_argument("project", nargs="?", default=None, help="可选：限定单个 .eprj3/.epcb2 工程的连续审计链")
    p_al.add_argument("--pcb-index", type=int, default=None, help="多 PCB 工程时指定 0-based 板卡索引")
    p_al.add_argument("--pcb-title", default=None, help="多 PCB 工程时按板名或文件名选择")
    p_al.add_argument("--audit-dir", default=None, help="可选：自定义审计日志目录（默认用户数据目录）")
    p_al.add_argument("--limit", type=int, default=50, help="show 模式最多展示最近 N 条事件（默认 50）")
    p_al.add_argument("--out", default=None, help="可选：将 JSON 结果写入指定文件")
    p_al.set_defaults(func=cmd_audit_log)

    p_rec = sub.add_parser("reconcile", help="查询统一工程状态信封或执行磁盘 STATE_UNKNOWN / 过期写租约重读对账")
    p_rec.add_argument("project", help=".eprj3 目录、.eprj3 文件或单个 .epcb2 文件路径")
    p_rec.add_argument("--status", action="store_true", help="只读查询当前统一工程状态信封（ProjectStateSnapshot）")
    p_rec.add_argument("--confirmed-by", default=None, help="对账确认人（非 --status 时必需）")
    p_rec.add_argument("--expected-fingerprint", default=None, help="确认核对的当前磁盘指纹（非 --status 时必需）")
    p_rec.add_argument("--restore-backup", default=None, help="可选：对账时恢复的同工程 .epcb2.bak 备份文件名或路径")
    p_rec.add_argument("--note", default="", help="可选：对账备注")
    p_rec.add_argument("--pcb-index", type=int, default=None, help="多 PCB 工程时指定 0-based 板卡索引")
    p_rec.add_argument("--pcb-title", default=None, help="多 PCB 工程时按板名或文件名选择")
    p_rec.add_argument("--audit-dir", default=None, help="可选：自定义审计日志目录（默认用户数据目录）")
    p_rec.add_argument("--validate-format", action="store_true", help="可选：对账时同时执行 lceda-pro format validate")
    p_rec.add_argument("--out", default=None, help="可选：将 JSON 结果写入指定文件")
    p_rec.set_defaults(func=cmd_reconcile)

    p_ap = sub.add_parser("approvals", help="查看并人工审批 MCP/LLM 写操作队列（list / show / approve / reject）")
    p_ap.add_argument("approval_action", choices=["list", "show", "approve", "reject"], help="审批队列操作")
    p_ap.add_argument("operation_id", nargs="?", default=None, help="操作 ID（show / approve / reject 必需）")
    p_ap.add_argument("--status", default=None, help="list 过滤状态：pending / approved / rejected / running / consumed / failed")
    p_ap.add_argument("--approver", default="local-cli", help="审批人标识（默认 local-cli）")
    p_ap.add_argument("--note", default="", help="审批备注")
    p_ap.add_argument("--out", default=None, help="可选：将 JSON 结果写入指定文件")
    p_ap.set_defaults(func=cmd_approvals)

    p_pe = sub.add_parser("permission-experience",
                          help="自动审查经验桶：show 查看 / clear 清零 / pause 分桶暂停 / unpause / unfreeze 解冻")
    p_pe.add_argument("experience_action",
                      choices=["show", "clear", "pause", "unpause", "unfreeze"])
    p_pe.add_argument("--bucket", default=None,
                      help="经验桶 动作:风险:对象类（如 silkscreen_move:low:silkscreen；clear 不传清全部）")
    p_pe.add_argument("--experience-store", default=None,
                      help="经验存储文件路径（默认 ~/.layout_polish/repair_experience.json）")
    p_pe.add_argument("--out", default=None, help="可选：将 JSON 结果写入指定文件")
    p_pe.set_defaults(func=cmd_permission_experience)

    p_wf = sub.add_parser("workflow", help="执行 9 阶段可恢复工程工作流（Stage 6 用户确认断点暂停，--resume 校验指纹后从 Stage 7-9 恢复）")
    p_wf.add_argument("project", nargs="?", default=None, help=".eprj3 目录、.eprj3 文件或单个 .epcb2 文件路径（--resume 模式可省略）")
    p_wf.add_argument("--resume", default=None, help="从 Stage 6 暂停的 workflow_id 恢复执行 Stage 7-9")
    p_wf.add_argument("--modules", action="append", default=None, help="按需选择模块（如 M1,M2,M3,CORR）")
    p_wf.add_argument("--task-focus", default="ALL", help="任务焦点（如 ALL, M1, POWER, DIFF, SILKSCREEN_PRIORITY）")
    p_wf.add_argument("--finding-ids", action="append", default=None, help="选中的 finding_id（逗号分隔或重复传参）")
    p_wf.add_argument("--skip", action="append", default=None, help="主动跳过的 finding_id")
    p_wf.add_argument("--all-fixable", action="store_true", help="恢复时全选当前工作流候选可修复项")
    p_wf.add_argument("--read-only", action="store_true", help="只读分析流程（跳过 Stage 7-8 直接进入 Stage 9 审计收口）")
    p_wf.add_argument("--dry-run", action="store_true", help="仅预演并签发 execution_token，不落盘写入")
    p_wf.add_argument("--confirm", action="store_true", help="用户已确认执行写盘（--resume 时必需）")
    p_wf.add_argument("--execution-token", default=None, help="Stage 6 签发的 execution_token")
    p_wf.add_argument("--no-validate", action="store_true", default=None, help="禁用写后官方 lceda-pro format validate")
    p_wf.add_argument("--allow-unvalidated-write", action="store_true", default=None, help="无 lceda-pro 二进制时显式允许写回")
    p_wf.add_argument("--checkpoint-dir", default=None, help="可选：自定义检查点目录")
    p_wf.add_argument("--max-chars", type=int, default=12000, help="ContextPacket 最大字符预算（默认 12000）")
    p_wf.add_argument("--pcb-index", type=int, default=None, help="多 PCB 工程时指定 0-based 板卡索引")
    p_wf.add_argument("--pcb-title", default=None, help="多 PCB 工程时按板名或文件名选择")
    _add_constraint_sheets_arg(p_wf)
    _add_multilayer_and_resolution_args(p_wf)
    p_wf.add_argument("--include-m6", action="store_true", help="启用 M6 多层评估")
    p_wf.add_argument("--include-cross-doc", action="store_true", help="启用跨文档 SCH/BOM/M6 检查")
    p_wf.add_argument("--aggregate", action="store_true", help="强制启用 CORR 跨模块关联")
    p_wf.add_argument("--lceda-bin", default=None, help="可选：指定 lceda-pro CLI 路径")
    p_wf.add_argument("--out", default=None, help="将 JSON 工作流结果保存到文件")
    p_wf.set_defaults(func=cmd_workflow)

    return p


def main(argv: list[str] | None = None) -> int:
    load_local_env()
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
