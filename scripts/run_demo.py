"""One-command reproducible demo & verification runner for LayoutPolish Agent.

Runs `validate`, offline `audit --vendor rules`, `silkscreen --dry-run`, and
HTML/SVG `report` generation (into `out/demo/`) across the 3 real `.eprj3`
sample boards, prints a summary table, saves detailed JSON to
`out/demo/demo_summary.json`, and prints a single-line JSON verdict on the
final stdout line.

Usage:
    python scripts/run_demo.py
    python scripts/run_demo.py --out-dir out/demo
    python scripts/run_demo.py --skip-validate
    python scripts/run_demo.py --require-lceda
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from layout_polish import __version__, services  # noqa: E402


@dataclass(frozen=True)
class SampleBoardSpec:
    name: str
    rel_path: str
    expected_preexisting_format_errors: int = 0
    note: str = ""


SAMPLE_BOARDS: tuple[SampleBoardSpec, ...] = (
    SampleBoardSpec(
        name="stm32f405_board",
        rel_path="samples/stm32f405_board",
        expected_preexisting_format_errors=0,
    ),
    SampleBoardSpec(
        name="current_0_20ma_board",
        rel_path="samples/current_0_20ma_board",
        expected_preexisting_format_errors=1,
        note="原始云端样本自带 1 条存量悬空泪滴引用（REF_DANGLING），未改动原板",
    ),
    SampleBoardSpec(
        name="usb_hub_board",
        rel_path="samples/usb_hub_board",
        expected_preexisting_format_errors=0,
    ),
)


def _sha256_tree_epcb2(project_dir: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for p in sorted(project_dir.rglob("*.epcb2")):
        hashes[str(p.relative_to(project_dir))] = hashlib.sha256(p.read_bytes()).hexdigest()
    return hashes


def _run_validate_step(
    spec: SampleBoardSpec,
    board_dir: Path,
    *,
    lceda_bin: str | None,
    skip_validate: bool,
    require_lceda: bool,
) -> tuple[dict[str, Any], bool | None, str | None]:
    """Run `validate` step. Returns (payload, lceda_available_or_None, failure_reason_or_None)."""
    t0 = time.perf_counter()
    if skip_validate:
        return (
            {
                "status": "SKIPPED",
                "ok": True,
                "format_ok": None,
                "error_count": None,
                "expected_preexisting_errors": spec.expected_preexisting_format_errors,
                "elapsed_s": round(time.perf_counter() - t0, 3),
                "note": "用户指定 --skip-validate",
            },
            None,
            None,
        )

    try:
        raw = services.run_validate(board_dir, lceda_bin=lceda_bin)
    except FileNotFoundError as exc:
        elapsed_s = round(time.perf_counter() - t0, 3)
        if require_lceda:
            return (
                {
                    "status": "FAIL",
                    "ok": False,
                    "format_ok": False,
                    "error_count": None,
                    "expected_preexisting_errors": spec.expected_preexisting_format_errors,
                    "elapsed_s": elapsed_s,
                    "error": str(exc),
                },
                False,
                f"未找到 lceda-pro（--require-lceda 已启用）：{exc}",
            )
        return (
            {
                "status": "SKIPPED_NO_LCEDA",
                "ok": True,
                "format_ok": None,
                "error_count": None,
                "expected_preexisting_errors": spec.expected_preexisting_format_errors,
                "elapsed_s": elapsed_s,
                "note": "当前环境未安装 lceda-pro，离线跳过 format validate",
            },
            False,
            None,
        )

    except Exception as exc:
        elapsed_s = round(time.perf_counter() - t0, 3)
        return (
            {
                "status": "FAIL",
                "ok": False,
                "format_ok": False,
                "error_count": None,
                "expected_preexisting_errors": spec.expected_preexisting_format_errors,
                "elapsed_s": elapsed_s,
                "error": f"{type(exc).__name__}: {exc}",
            },
            True,
            f"validate 异常：{type(exc).__name__}: {exc}",
        )

    # Phase 4 made run_validate() return a structured LCEDA_NOT_FOUND dict
    # instead of raising; recognise it here so Linux/offline runs skip
    # validate exactly like the FileNotFoundError path above.
    if isinstance(raw, dict) and raw.get("code") == "LCEDA_NOT_FOUND":
        elapsed_s = round(time.perf_counter() - t0, 3)
        if require_lceda:
            return (
                {
                    "status": "FAIL",
                    "ok": False,
                    "format_ok": False,
                    "error_count": None,
                    "expected_preexisting_errors": spec.expected_preexisting_format_errors,
                    "elapsed_s": elapsed_s,
                    "error": str(raw.get("error") or "LCEDA_NOT_FOUND"),
                },
                False,
                f"未找到 lceda-pro（--require-lceda 已启用）：{raw.get('error') or 'LCEDA_NOT_FOUND'}",
            )
        return (
            {
                "status": "SKIPPED_NO_LCEDA",
                "ok": True,
                "format_ok": None,
                "error_count": None,
                "expected_preexisting_errors": spec.expected_preexisting_format_errors,
                "elapsed_s": elapsed_s,
                "note": "当前环境未安装 lceda-pro，离线跳过 format validate",
            },
            False,
            None,
        )
    elapsed_s = round(time.perf_counter() - t0, 3)
    files = raw.get("files") or []
    all_cli_ok = bool(files) and all(bool(f.get("cli_ok")) for f in files)
    format_ok = bool(raw.get("all_ok"))
    error_count = 0
    by_code: dict[str, int] = {}
    for f in files:
        summary = f.get("summary")
        if isinstance(summary, dict):
            error_count += int(summary.get("error") or 0)
            for code, cnt in (summary.get("byCode") or {}).items():
                by_code[str(code)] = by_code.get(str(code), 0) + int(cnt or 0)

    unexpected_errors = max(0, error_count - spec.expected_preexisting_format_errors)
    if not all_cli_ok:
        reason = f"lceda-pro format validate 执行失败：{files}"
        return (
            {
                "status": "FAIL",
                "ok": False,
                "format_ok": False,
                "error_count": error_count,
                "expected_preexisting_errors": spec.expected_preexisting_format_errors,
                "unexpected_errors": unexpected_errors,
                "by_code": by_code,
                "elapsed_s": elapsed_s,
            },
            True,
            reason,
        )

    if format_ok and error_count == 0:
        status = "PASS"
        step_ok = True
        reason = None
    elif unexpected_errors == 0 and error_count > 0:
        status = f"KNOWN_PREEXISTING({error_count})"
        step_ok = True
        reason = None
    else:
        status = "FAIL"
        step_ok = False
        reason = (
            f"format validate 发现 {error_count} 个 ERROR"
            f"（基线允许存量 {spec.expected_preexisting_format_errors}，新增/超出 {unexpected_errors}）"
        )

    return (
        {
            "status": status,
            "ok": step_ok,
            "format_ok": format_ok,
            "error_count": error_count,
            "expected_preexisting_errors": spec.expected_preexisting_format_errors,
            "unexpected_errors": unexpected_errors,
            "by_code": by_code,
            "elapsed_s": elapsed_s,
            **({"note": spec.note} if spec.note else {}),
        },
        True,
        reason,
    )


def _run_board_demo(
    spec: SampleBoardSpec,
    *,
    repo_root: Path,
    out_dir: Path,
    lceda_bin: str | None,
    skip_validate: bool,
    require_lceda: bool,
) -> tuple[dict[str, Any], list[dict[str, str]], bool | None]:
    board_dir = repo_root / spec.rel_path
    failures: list[dict[str, str]] = []
    if not board_dir.is_dir():
        msg = f"样本工程目录不存在：{board_dir}"
        failures.append({"board": spec.name, "module": "setup", "reason": msg})
        return {"board": spec.name, "path": spec.rel_path, "verified": False, "error": msg}, failures, None

    before_hashes = _sha256_tree_epcb2(board_dir)
    t_board = time.perf_counter()

    # 1) validate
    val_res, lceda_avail, val_err = _run_validate_step(
        spec,
        board_dir,
        lceda_bin=lceda_bin,
        skip_validate=skip_validate,
        require_lceda=require_lceda,
    )
    if val_err:
        failures.append({"board": spec.name, "module": "validate", "reason": val_err})

    # 2) audit (--vendor rules, offline)
    t_aud = time.perf_counter()
    audit_metrics: dict[str, Any] = {}
    audit_ok = False
    try:
        audit_payload = services.build_audit_report(board_dir, vendor="rules")
        boards = audit_payload.get("boards") or []
        if not boards:
            raise ValueError("audit 未返回任何 PCB 结果")
        bd = boards[0]
        m1 = bd["M1_silkscreen_audit"]
        m2 = bd["M2_right_acute_angles"]
        m3 = bd["M3_decoupling_audit"]
        m4 = bd["M4_diff_pair_audit"]
        m5 = bd["M5_ground_system"]
        audit_metrics = {
            "stats": bd["stats"],
            "M1": {
                "total_visible": m1["total_visible_designators"],
                "pad_overlap_count": m1["pad_overlap_count"],
                "silk_overlap_count": m1["silk_overlap_count"],
                "out_of_board_count": m1["out_of_board_count"],
                "total_conflict_count": m1["total_conflict_count"],
                "non_standard_angle_count": m1["non_standard_angle_count"],
                "total_issue_count": m1["total_issue_count"],
            },
            "M2": {
                "total": m2["total"],
                "acute_count": m2["acute_count"],
                "right_angle_count": m2["right_angle_count"],
                "chamferable_count": m2["chamferable_count"],
                "branch_acute_count": m2["branch_acute_count"],
            },
            "M3": {
                "issue_count": m3["issue_count"],
                "checked_ic_pins": m3["checked_ic_pins"],
                "checked_caps": m3["checked_caps"],
                "counts_by_type": m3["counts_by_type"],
            },
            "M4": {
                "pair_count": m4["pair_count"],
                "implicit_pair_count": m4["implicit_pair_count"],
                "warn_count": m4["warn_count"],
                "coupling_warn_count": m4["coupling_warn_count"],
                "excluded_analog_count": m4["excluded_analog_count"],
            },
            "M5": {
                "ground_topology": m5["ground_topology"],
                "power_module_count": m5["power_module_count"],
                "split_crossing_count": m5["split_crossing_count"],
                "domain_mixing_count": m5["domain_mixing_count"],
                "issue_count": m5["issue_count"],
                "error_count": m5["error_count"],
                "warnings_count": len(m5.get("warnings") or []),
            },
        }
        if bd["stats"].get("components", 0) <= 0:
            raise ValueError("audit 器件数为 0")
        audit_ok = True
    except Exception as exc:
        failures.append({"board": spec.name, "module": "audit", "reason": f"{type(exc).__name__}: {exc}"})
    audit_elapsed_s = round(time.perf_counter() - t_aud, 3)

    # 3) silkscreen --dry-run
    t_silk = time.perf_counter()
    silk_metrics: dict[str, Any] = {}
    silk_ok = False
    try:
        silk_payload = services.run_silkscreen(board_dir, dry_run=True)
        sboards = silk_payload.get("boards") or []
        if not sboards:
            raise ValueError("silkscreen --dry-run 未返回任何 PCB 结果")
        sb = sboards[0]
        summary = sb["summary"]
        silk_metrics = {
            "dry_run": bool(silk_payload.get("dry_run")),
            "before_conflicts": summary["before_conflicts"],
            "after_conflicts": summary["after_conflicts"],
            "before_issues": summary["before_issues"],
            "after_issues": summary["after_issues"],
            "conflict_reduction_pct": summary["conflict_reduction_pct"],
            "applied_count": summary["applied_count"],
            "unchanged_count": summary["unchanged_count"],
            "skipped_count": summary["skipped_count"],
            "after_unified_orientation_pct": summary["after_unified_orientation_pct"],
        }
        if not silk_metrics["dry_run"]:
            raise ValueError("silkscreen 未处于 dry_run 模式")
        if silk_metrics["after_conflicts"] != 0:
            raise ValueError(
                f"M1 丝印重排后残余冲突不为 0：{silk_metrics['before_conflicts']} -> {silk_metrics['after_conflicts']}"
            )
        if audit_ok and silk_metrics["before_conflicts"] != audit_metrics["M1"]["total_conflict_count"]:
            raise ValueError(
                f"M1 audit ({audit_metrics['M1']['total_conflict_count']}) 与 silkscreen before ({silk_metrics['before_conflicts']}) 口径不一致"
            )
        silk_ok = True
    except Exception as exc:
        failures.append({"board": spec.name, "module": "silkscreen", "reason": f"{type(exc).__name__}: {exc}"})
    silk_elapsed_s = round(time.perf_counter() - t_silk, 3)

    # 4) report -> out/demo/<board>_report.html
    t_rep = time.perf_counter()
    report_out = out_dir / f"{spec.name}_report.html"
    report_metrics: dict[str, Any] = {"out": str(report_out)}
    report_ok = False
    try:
        rep_payload = services.run_report(board_dir, out=report_out, vendor="rules")
        if not rep_payload.get("ok") or not report_out.is_file() or report_out.stat().st_size <= 0:
            raise ValueError(f"report 生成失败或文件为空：{report_out}")
        report_metrics = {
            "ok": True,
            "out": str(report_out),
            "html_bytes": int(rep_payload.get("html_bytes") or report_out.stat().st_size),
        }
        report_ok = True
    except Exception as exc:
        failures.append({"board": spec.name, "module": "report", "reason": f"{type(exc).__name__}: {exc}"})
    report_elapsed_s = round(time.perf_counter() - t_rep, 3)

    # 5) pin-labels --vendor rules --dry-run
    t_pl = time.perf_counter()
    pin_metrics: dict[str, Any] = {}
    pin_ok = False
    try:
        pl_payload = services.run_pin_labels(board_dir, vendor="rules", dry_run=True)
        pl_boards = pl_payload.get("boards") or []
        if not pl_boards:
            raise ValueError("pin-labels --dry-run 未返回任何 PCB 结果")
        pl_sum = pl_boards[0]["summary"]
        pin_metrics = {
            "ok": True,
            "vendor": pl_payload.get("vendor"),
            "dry_run": bool(pl_payload.get("dry_run")),
            "placed_count": int(pl_sum.get("placed_count", 0)),
            "total_target_pins": int(pl_sum.get("total_target_pins", 0)),
            "skipped_count": int(pl_sum.get("skipped_count", 0)),
        }
        if not pin_metrics["dry_run"]:
            raise ValueError("pin-labels 未处于 dry_run 模式")
        if pin_metrics["placed_count"] != pin_metrics["total_target_pins"]:
            raise ValueError(
                f"pin-labels 标脚未全部放置：{pin_metrics['placed_count']}/{pin_metrics['total_target_pins']}"
            )
        pin_ok = True
    except Exception as exc:
        pin_metrics = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        failures.append({"board": spec.name, "module": "pin-labels", "reason": f"{type(exc).__name__}: {exc}"})
    pin_elapsed_s = round(time.perf_counter() - t_pl, 3)

    # 6) tapeout-check (three-way signoff; UNMEASURED when no CPL is present, never FAIL)
    t_to = time.perf_counter()
    tapeout_metrics: dict[str, Any] = {}
    tapeout_ok = False
    try:
        to_payload = services.run_tapeout_check(board_dir)
        checks = to_payload.get("checks") or {}
        sch_st = (checks.get("sch_pcb_designators") or {}).get("status")
        bom_st = (checks.get("bom_consistency") or {}).get("status")
        cpl_st = (checks.get("cpl_placement") or {}).get("status")
        st = str(to_payload.get("status") or "")
        if sch_st != "PASS" or bom_st != "PASS" or st not in ("PASS", "UNMEASURED"):
            raise ValueError(
                f"tapeout-check 异常：{st}（first_failure={to_payload.get('first_failure')}）"
            )
        tapeout_metrics = {
            "ok": True,
            "status": st,
            "exit_code": to_payload.get("exit_code"),
            "sch_pcb_designators": sch_st,
            "bom_consistency": bom_st,
            "cpl_placement": cpl_st,
            "bom_count": to_payload.get("bom_count"),
        }
        tapeout_ok = True
    except Exception as exc:
        tapeout_metrics = {"ok": False, "status": "FAIL", "error": f"{type(exc).__name__}: {exc}"}
        failures.append({"board": spec.name, "module": "tapeout-check", "reason": f"{type(exc).__name__}: {exc}"})
    tapeout_elapsed_s = round(time.perf_counter() - t_to, 3)

    # Guardrail: samples/ baseline must remain bit-for-bit untouched
    after_hashes = _sha256_tree_epcb2(board_dir)
    if after_hashes != before_hashes:
        failures.append({"board": spec.name, "module": "baseline_integrity", "reason": "样本目录 .epcb2 在只读/预演过程中被修改"})

    total_elapsed_s = round(time.perf_counter() - t_board, 3)
    board_verified = bool(val_res.get("ok")) and audit_ok and silk_ok and report_ok and pin_ok and tapeout_ok and (after_hashes == before_hashes)

    record = {
        "board": spec.name,
        "path": spec.rel_path,
        "verified": board_verified,
        "validate": val_res,
        "audit": {"ok": audit_ok, "elapsed_s": audit_elapsed_s, **audit_metrics},
        "silkscreen": {"ok": silk_ok, "elapsed_s": silk_elapsed_s, **silk_metrics},
        "pin_labels": {"elapsed_s": pin_elapsed_s, **pin_metrics},
        "report": {"ok": report_ok, "elapsed_s": report_elapsed_s, **report_metrics},
        "tapeout": {"elapsed_s": tapeout_elapsed_s, **tapeout_metrics},
        "timings_s": {
            "validate": val_res["elapsed_s"],
            "audit": audit_elapsed_s,
            "silkscreen": silk_elapsed_s,
            "pin_labels": pin_elapsed_s,
            "report": report_elapsed_s,
            "tapeout": tapeout_elapsed_s,
            "total": total_elapsed_s,
        },
    }
    return record, failures, lceda_avail


def _format_tapeout_cell(tapeout: dict[str, Any]) -> str:
    st = str(tapeout.get("status") or "ERR")
    cpl_st = (tapeout.get("cpl_placement") or "")
    if st == "UNMEASURED" and cpl_st == "UNMEASURED":
        return "UNMEASURED(no-CPL)"
    return st


def format_summary_table(board_records: list[dict[str, Any]]) -> str:
    headers = [
        "样本板",
        "validate",
        "M1 冲突 (before→after)",
        "M1 标脚 (rules)",
        "M2 拐点 (总/可倒角)",
        "M3 去耦检出",
        "M4 差分 (对/超差)",
        "M5 地平面 (告警/跨缝)",
        "tapeout-check",
        "各步耗时 s (val/aud/silk/rep)",
    ]
    rows: list[list[str]] = []
    for rec in board_records:
        val = rec.get("validate") or {}
        aud = rec.get("audit") or {}
        silk = rec.get("silkscreen") or {}
        pin = rec.get("pin_labels") or {}
        timings = rec.get("timings_s") or {}

        m1_str = (
            f"{silk.get('before_conflicts', '?')}→{silk.get('after_conflicts', '?')}"
            if silk.get("ok")
            else "ERR"
        )
        pin_str = (
            f"{pin.get('placed_count', '?')}/{pin.get('total_target_pins', '?')}"
            if pin.get("ok")
            else "ERR"
        )
        m2 = aud.get("M2") or {}
        m3 = aud.get("M3") or {}
        m4 = aud.get("M4") or {}
        m5 = aud.get("M5") or {}

        m2_str = f"{m2.get('total', '?')}/{m2.get('chamferable_count', '?')}" if aud.get("ok") else "ERR"
        m3_str = str(m3.get("issue_count", "?")) if aud.get("ok") else "ERR"
        m4_str = (
            f"{m4.get('pair_count', '?')}对/{m4.get('warn_count', '?')}超差"
            if aud.get("ok")
            else "ERR"
        )
        m5_str = (
            f"{m5.get('issue_count', '?')}条/{m5.get('split_crossing_count', '?')}跨缝"
            if aud.get("ok")
            else "ERR"
        )
        to_str = _format_tapeout_cell(rec.get("tapeout") or {})
        t_str = (
            f"{timings.get('validate', 0):.2f}/"
            f"{timings.get('audit', 0):.2f}/"
            f"{timings.get('silkscreen', 0):.2f}/"
            f"{timings.get('report', 0):.2f}"
        )
        rows.append(
            [
                str(rec["board"]),
                str(val.get("status", "ERR")),
                m1_str,
                pin_str,
                m2_str,
                m3_str,
                m4_str,
                m5_str,
                to_str,
                t_str,
            ]
        )

    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join(["---"] * len(headers)) + " |",
    ]
    for r in rows:
        lines.append("| " + " | ".join(r) + " |")
    return "\n".join(lines)


def _run_contrast_suite(
    repo_root: Path,
    *,
    lceda_bin: str | None,
    skip_validate: bool,
    require_lceda: bool,
) -> tuple[dict[str, Any], list[dict[str, str]], bool]:
    """Run Faulty vs Fixed contrast assertions under `examples/faulty-vs-fixed/`."""
    contrast_root = repo_root / "examples" / "faulty-vs-fixed"
    specs = (
        ("faulty", SampleBoardSpec(name="faulty", rel_path="examples/faulty-vs-fixed/faulty", expected_preexisting_format_errors=0)),
        ("fixed", SampleBoardSpec(name="fixed", rel_path="examples/faulty-vs-fixed/fixed", expected_preexisting_format_errors=0)),
    )
    failures: list[dict[str, str]] = []
    entries: list[dict[str, Any]] = []

    for role, spec in specs:
        bdir = contrast_root / role
        if not bdir.is_dir():
            msg = f"对照工程目录不存在：{bdir}"
            failures.append({"board": f"faulty-vs-fixed/{role}", "module": "setup", "reason": msg})
            entries.append({"role": role, "path": spec.rel_path, "passed": False, "assertion_ok": False, "error": msg})
            continue

        before_hashes = _sha256_tree_epcb2(bdir)
        val_res, _avail, val_err = _run_validate_step(
            spec, bdir, lceda_bin=lceda_bin, skip_validate=skip_validate, require_lceda=require_lceda
        )
        if val_err:
            failures.append({"board": f"faulty-vs-fixed/{role}", "module": "validate", "reason": val_err})

        t0 = time.perf_counter()
        try:
            audit_payload = services.build_audit_report(bdir, vendor="rules")
            bd = (audit_payload.get("boards") or [None])[0]
            if bd is None:
                raise ValueError("audit 未返回任何 PCB 结果")
            m1 = bd["M1_silkscreen_audit"]
            m3 = bd["M3_decoupling_audit"]
            m4 = bd["M4_diff_pair_audit"]
            m5 = bd["M5_ground_system"]
            elapsed_s = round(time.perf_counter() - t0, 3)

            m1_conflicts = int(m1["total_conflict_count"])
            m1_pad_overlaps = int(m1["pad_overlap_count"])
            m3_issues = int(m3["issue_count"])
            m3_reversed = int((m3.get("counts_by_type") or {}).get("REVERSED_ORDER", 0))
            m4_implicit = int(m4["implicit_pair_count"])
            m4_warns = int(m4["warn_count"])
            m5_issues = int(m5["issue_count"])
            m5_actionable_count = sum(
                1 for issue in (m5.get("issues") or []) if issue.get("alert_class") != "D"
            )
            m5_splits = int(m5["split_crossing_count"])
            hs_crossings = [
                c
                for c in (m5.get("split_crossings") or [])
                if c.get("signal_class") == "HIGH_SPEED" and c.get("kind") == "REF_PLANE_SLOT_CROSSING"
            ]

            # D-class M5 findings are "cannot determine / needs human review" (for
            # example an unclassified copper keepout), not proven defects.  They
            # must stay visible in the report, but they must not turn the fixed
            # control board into a contrast failure.
            passed = (
                (m1_conflicts == 0)
                and (m3_issues == 0)
                and (m4_warns == 0)
                and (m5_actionable_count == 0)
                and (m5_splits == 0)
            )

            role_failures: list[dict[str, str]] = []
            if role == "faulty":
                if m1_pad_overlaps < 1:
                    role_failures.append({"board": "faulty-vs-fixed/faulty", "module": "M1", "reason": f"预期检出丝印压焊盘 >=1，实际 {m1_pad_overlaps}"})
                if m3_reversed < 1:
                    role_failures.append({"board": "faulty-vs-fixed/faulty", "module": "M3", "reason": f"预期检出 REVERSED_ORDER >=1，实际 {m3_reversed}"})
                if m4_implicit < 1 or m4_warns < 1:
                    role_failures.append({"board": "faulty-vs-fixed/faulty", "module": "M4", "reason": f"预期检出隐式差分对超差 (implicit={m4_implicit}, warn={m4_warns})"})
                if not hs_crossings:
                    role_failures.append({"board": "faulty-vs-fixed/faulty", "module": "M5", "reason": "预期检出高速线跨参考面分割缝 (HIGH_SPEED + REF_PLANE_SLOT_CROSSING)"})
                if passed:
                    role_failures.append({"board": "faulty-vs-fixed/faulty", "module": "verdict", "reason": "faulty 板预期 passed=false，实际 passed=true"})
            else:
                if not passed:
                    role_failures.append(
                        {
                            "board": "faulty-vs-fixed/fixed",
                            "module": "verdict",
                            "reason": f"fixed 板预期 passed=true，实际 passed=false (M1={m1_conflicts}, M3={m3_issues}, M4_warn={m4_warns}, M5={m5_issues}, M5_actionable={m5_actionable_count}/{m5_splits})",
                        }
                    )
                if m4_implicit < 1:
                    role_failures.append({"board": "faulty-vs-fixed/fixed", "module": "M4", "reason": "fixed 板仍应识别隐式差分对 PA12/PA11"})

            tapeout_info: dict[str, Any] = {"status": "N/A", "ok": True}
            if role == "fixed":
                to_payload = services.run_tapeout_check(bdir)
                checks = to_payload.get("checks") or {}
                sch_st = (checks.get("sch_pcb_designators") or {}).get("status")
                bom_st = (checks.get("bom_consistency") or {}).get("status")
                cpl_st = (checks.get("cpl_placement") or {}).get("status")
                st = str(to_payload.get("status") or "")
                to_ok = (sch_st == "PASS") and (bom_st == "PASS") and (st in ("PASS", "UNMEASURED"))
                if not to_ok:
                    role_failures.append(
                        {
                            "board": "faulty-vs-fixed/fixed",
                            "module": "tapeout-check",
                            "reason": f"fixed 板 tapeout-check 异常：{st} ({to_payload.get('first_failure')})",
                        }
                    )
                tapeout_info = {
                    "ok": to_ok,
                    "status": st,
                    "exit_code": to_payload.get("exit_code"),
                    "sch_pcb_designators": sch_st,
                    "bom_consistency": bom_st,
                    "cpl_placement": cpl_st,
                }

            failures.extend(role_failures)
            after_hashes = _sha256_tree_epcb2(bdir)
            if after_hashes != before_hashes:
                failures.append({"board": f"faulty-vs-fixed/{role}", "module": "baseline_integrity", "reason": "对照板 .epcb2 在只读审计期间被修改"})

            assertion_ok = bool(val_res.get("ok")) and (not role_failures) and (after_hashes == before_hashes)
            entries.append(
                {
                    "role": role,
                    "path": spec.rel_path,
                    "validate": val_res,
                    "passed": passed,
                    "assertion_ok": assertion_ok,
                    "elapsed_s": elapsed_s,
                    "M1_conflicts": m1_conflicts,
                    "M1_pad_overlaps": m1_pad_overlaps,
                    "M3_issues": m3_issues,
                    "M3_reversed_order": m3_reversed,
                    "M4_implicit_pairs": m4_implicit,
                    "M4_warn_count": m4_warns,
                    "M4_pairs": [
                        {"pos_net": p["pos_net"], "neg_net": p["neg_net"], "skew_mm": p["skew_mm"], "status": p["status"]}
                        for p in (m4.get("pairs") or [])
                    ],
                    "M5_issues": m5_issues,
                    "M5_actionable_issues": m5_actionable_count,
                    "M5_split_crossings": m5_splits,
                    "M5_high_speed_crossings": len(hs_crossings),
                    "tapeout": tapeout_info,
                }
            )
        except Exception as exc:
            failures.append({"board": f"faulty-vs-fixed/{role}", "module": "audit", "reason": f"{type(exc).__name__}: {exc}"})
            entries.append({"role": role, "path": spec.rel_path, "passed": False, "assertion_ok": False, "error": f"{type(exc).__name__}: {exc}"})

    contrast_verified = (len(failures) == 0) and (len(entries) == 2) and all(e.get("assertion_ok") for e in entries)
    return {"verified": contrast_verified, "boards": entries}, failures, contrast_verified


def format_contrast_table(contrast: dict[str, Any]) -> str:
    headers = [
        "对照板",
        "validate",
        "passed",
        "M1 冲突/压焊盘",
        "M3 去耦/反序",
        "M4 隐式差分超差",
        "M5 告警/高速跨缝",
        "tapeout-check",
        "断言",
        "耗时 s",
    ]
    rows: list[list[str]] = []
    for e in contrast.get("boards") or []:
        val_st = (e.get("validate") or {}).get("status", "ERR")
        to_dict = e.get("tapeout") or {}
        to_str = _format_tapeout_cell(to_dict) if to_dict.get("status") != "N/A" else "N/A"
        rows.append(
            [
                str(e.get("role")),
                str(val_st),
                str(bool(e.get("passed"))).lower(),
                f"{e.get('M1_conflicts', '?')}/{e.get('M1_pad_overlaps', '?')}",
                f"{e.get('M3_issues', '?')}/{e.get('M3_reversed_order', '?')}",
                f"{e.get('M4_warn_count', '?')}",
                f"{e.get('M5_issues', '?')}/{e.get('M5_high_speed_crossings', '?')}",
                to_str,
                "PASS" if e.get("assertion_ok") else "FAIL",
                f"{e.get('elapsed_s', 0):.2f}",
            ]
        )
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join(["---"] * len(headers)) + " |",
    ]
    for r in rows:
        lines.append("| " + " | ".join(r) + " |")
    return "\n".join(lines)


def run_demo(
    *,
    repo_root: Path = _REPO_ROOT,
    out_dir: Path | None = None,
    lceda_bin: str | None = None,
    skip_validate: bool = False,
    require_lceda: bool = False,
    boards: tuple[SampleBoardSpec, ...] = SAMPLE_BOARDS,
) -> dict[str, Any]:
    target_out = (out_dir or (repo_root / "out" / "demo")).resolve()
    target_out.mkdir(parents=True, exist_ok=True)

    t_all = time.perf_counter()
    records: list[dict[str, Any]] = []
    all_failures: list[dict[str, str]] = []
    lceda_flags: list[bool] = []

    for spec in boards:
        rec, fails, lceda_avail = _run_board_demo(
            spec,
            repo_root=repo_root,
            out_dir=target_out,
            lceda_bin=lceda_bin,
            skip_validate=skip_validate,
            require_lceda=require_lceda,
        )
        records.append(rec)
        all_failures.extend(fails)
        if lceda_avail is not None:
            lceda_flags.append(lceda_avail)

    contrast_payload, contrast_failures, contrast_verified = _run_contrast_suite(
        repo_root,
        lceda_bin=lceda_bin,
        skip_validate=skip_validate,
        require_lceda=require_lceda,
    )
    all_failures.extend(contrast_failures)

    total_elapsed_s = round(time.perf_counter() - t_all, 3)
    boards_verified = sum(1 for r in records if r.get("verified"))
    reports_generated = sum(1 for r in records if (r.get("report") or {}).get("ok"))
    fixed_entry = next((e for e in contrast_payload.get("boards") or [] if e.get("role") == "fixed"), {})
    tapeout_verified = all(
        (r.get("tapeout") or {}).get("ok") for r in records
    ) and bool((fixed_entry.get("tapeout") or {}).get("ok"))
    all_verified = (len(all_failures) == 0) and (boards_verified == len(records)) and contrast_verified and tapeout_verified
    lceda_available: bool | None = (any(lceda_flags) if lceda_flags else None)

    summary_json_path = target_out / "demo_summary.json"
    verdict = {
        "all_cases_verified": all_verified,
        "contrast_verified": contrast_verified,
        "tapeout_verified": tapeout_verified,
        "version": __version__,
        "boards_verified": boards_verified,
        "boards_total": len(records),
        "reports_generated": reports_generated,
        "lceda_available": lceda_available,
        "total_elapsed_s": total_elapsed_s,
        "summary_json": str(summary_json_path),
        "failures": all_failures,
    }
    full_payload = {
        "verdict": verdict,
        "boards": records,
        "contrast": contrast_payload,
    }
    summary_json_path.write_text(
        json.dumps(full_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return full_payload


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="run_demo.py",
        description="LayoutPolish Agent 一键可复现验证脚本（3 套真实样本板 validate / audit / silkscreen / report）",
    )
    p.add_argument("--out-dir", default="out/demo", help="报告与汇总 JSON 输出目录（默认 out/demo）")
    p.add_argument("--lceda-bin", default=None, help="可选：手动指定 lceda-pro 可执行文件路径")
    p.add_argument("--skip-validate", action="store_true", help="跳过 lceda-pro format validate（纯离线模式）")
    p.add_argument("--require-lceda", action="store_true", help="强制要求本机存在 lceda-pro，缺失时判失败")
    p.add_argument("--print-json", action="store_true", help="在终端同时打印完整汇总 JSON")
    return p


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(errors="replace")
        except Exception:
            pass

    args = build_arg_parser().parse_args(argv)
    out_dir = Path(args.out_dir)
    if not out_dir.is_absolute():
        out_dir = _REPO_ROOT / out_dir

    payload = run_demo(
        repo_root=_REPO_ROOT,
        out_dir=out_dir,
        lceda_bin=args.lceda_bin,
        skip_validate=args.skip_validate,
        require_lceda=args.require_lceda,
    )
    verdict = payload["verdict"]
    boards = payload["boards"]

    print(f"=== LayoutPolish Agent v{__version__} 一键复现总表 ===")
    print(format_summary_table(boards))
    print()
    print("=== 对照板验证表（examples/faulty-vs-fixed）===")
    print(format_contrast_table(payload["contrast"]))
    print()
    print(f"汇总 JSON: {verdict['summary_json']}")
    for rec in boards:
        rep = rec.get("report") or {}
        if rep.get("ok"):
            print(f"  - {rec['board']}: {rep['out']} ({rep.get('html_bytes', 0)} bytes)")

    if args.print_json:
        print()
        print(json.dumps(payload, ensure_ascii=False, indent=2))

    if verdict["failures"]:
        print()
        print("失败明细：")
        for f in verdict["failures"]:
            print(f"  [FAIL] {f['board']} :: {f['module']} — {f['reason']}")

    # 终端最后一行固定输出单行 JSON 总 verdict
    print(json.dumps(verdict, ensure_ascii=False))
    return 0 if verdict["all_cases_verified"] else 1


if __name__ == "__main__":
    sys.exit(main())
