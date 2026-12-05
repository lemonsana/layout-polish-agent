"""Shared high-level orchestration helpers for LayoutPolish CLI Agent and Skill workflows.

Every function returns a JSON-serialisable ``dict`` built from real `.eprj3` data
and real engine output (no fabricated metrics).
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from layout_polish.agent.llm_client import RECOMMENDED_VENDOR, resolve_endpoint
from layout_polish.agent.recommender import build_board_recommendations
from layout_polish.bridge.lceda_cli import LcedaCli
from layout_polish.checkers.decoupling import audit_decoupling
from layout_polish.checkers.diff_pair import audit_diff_pairs
from layout_polish.checkers.ground_plane import check_ground_system
from layout_polish.checkers.right_angle import check_right_angles
from layout_polish.optimizers.chamfer import chamfer_pcb
from layout_polish.optimizers.pin_labels import generate_pin_labels
from layout_polish.optimizers.silkscreen import audit_silkscreen, optimize_silkscreen
from layout_polish.parser.eprj3_loader import PcbModel, load_eprj3_project, load_pcb_file
from layout_polish.parser.esch2_loader import SchematicModel
from layout_polish.report.html_report import BoardAuditSnapshot, generate_html_report

REPO_ROOT = Path(__file__).resolve().parents[2]


def resolve_pcbs(target: str | Path) -> tuple[str, list[PcbModel]]:
    """Accept an `.eprj3` directory / `.eprj3` file / single `.epcb2` and return `(name, pcbs)`."""
    name, pcbs, _sch = resolve_project_models(target)
    return name, pcbs


def resolve_project_models(target: str | Path) -> tuple[str, list[PcbModel], SchematicModel | None]:
    """Accept `.eprj3` directory / `.eprj3` file / `.epcb2` and return `(name, pcbs, schematic)`."""
    path = Path(target)
    if path.is_file() and path.suffix.lower() == ".epcb2":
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
) -> dict[str, Any]:
    """Run the read-only 4+1 audit (M1 silkscreen scan + M2..M5 checkers) on every PCB."""
    proj = load_eprj3_project(project)
    endpoint = None if vendor.lower() == "rules" else resolve_endpoint(vendor)
    if vendor.lower() != "rules" and endpoint is None:
        raise ValueError(f"未知模型厂商：{vendor}")
    report: dict[str, Any] = {
        "project": proj.name,
        "manifest": str(proj.manifest_path),
        "pcb_count": len(proj.pcbs),
        "schematic_count": len(proj.schematics),
        "schematic_stats": proj.schematic.stats() if proj.schematic is not None else None,
        "boards": [],
    }
    for pcb in proj.pcbs:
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


def run_pin_labels(
    target: str | Path,
    *,
    vendor: str = RECOMMENDED_VENDOR,
    designators: list[str] | None = None,
    lceda_bin: str | None = None,
    **opts: Any,
) -> dict[str, Any]:
    """M1 `.esch2` + AI semantic header/interface pin silkscreen labeling & safe writeback."""
    name, pcbs, schematic = resolve_project_models(target)
    endpoint = None if vendor.lower() == "rules" else resolve_endpoint(vendor)
    if vendor.lower() != "rules" and endpoint is None:
        raise ValueError(f"未知模型厂商：{vendor}")
    dry_run = bool(opts.pop("dry_run", False))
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
    return {
        "project": name,
        "vendor": vendor,
        "has_schematic": schematic is not None,
        "dry_run": dry_run,
        "board_count": len(reports),
        "boards": reports,
    }


def run_silkscreen(target: str | Path, *, lceda_bin: str | None = None, **opts: Any) -> dict[str, Any]:
    """M1 collision-free silkscreen re-layout (`dry_run=True` previews without touching disk)."""
    name, pcbs = resolve_pcbs(target)
    dry_run = bool(opts.pop("dry_run", False))
    reports = [optimize_silkscreen(pcb, dry_run=dry_run, lceda_bin=lceda_bin, **opts).to_dict() for pcb in pcbs]
    return {"project": name, "dry_run": dry_run, "board_count": len(reports), "boards": reports}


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
) -> dict[str, Any]:
    """Generate a standalone SVG/HTML redline diagnostic & optional before/after comparison report."""
    endpoint = None if vendor.lower() == "rules" else resolve_endpoint(vendor)
    if vendor.lower() != "rules" and endpoint is None:
        raise ValueError(f"未知模型厂商：{vendor}")

    proj_name, before_pcbs, before_sch = resolve_project_models(target)
    if not before_pcbs:
        raise FileNotFoundError(f"工程 {target} 中未找到 PCB 文件")

    before_snap = _audit_single_snapshot(
        before_pcbs[0],
        before_sch,
        max_decouple_mm=max_decouple_mm,
        max_gnd_via_mm=max_gnd_via_mm,
        max_skew_mm=max_skew_mm,
        board_margin_mil=board_margin_mil,
        endpoint=endpoint,
        timeout=timeout,
    )

    after_snap: BoardAuditSnapshot | None = None
    if compare_after is not None:
        _aname, after_pcbs, after_sch = resolve_project_models(compare_after)
        if not after_pcbs:
            raise FileNotFoundError(f"对比目标 {compare_after} 中未找到 PCB 文件")
        after_snap = _audit_single_snapshot(
            after_pcbs[0],
            after_sch if after_sch is not None else before_sch,
            max_decouple_mm=max_decouple_mm,
            max_gnd_via_mm=max_gnd_via_mm,
            max_skew_mm=max_skew_mm,
            board_margin_mil=board_margin_mil,
            endpoint=endpoint,
            timeout=timeout,
        )

    res = generate_html_report(
        project_name=proj_name,
        before=before_snap,
        out_path=out,
        after=after_snap,
    )
    return res.to_dict()


def run_chamfer(target: str | Path, *, lceda_bin: str | None = None, **opts: Any) -> dict[str, Any]:
    """M2 safe 45° chamfer repair (`dry_run=True` previews without touching disk)."""
    name, pcbs = resolve_pcbs(target)
    dry_run = bool(opts.pop("dry_run", False))
    reports = [chamfer_pcb(pcb, dry_run=dry_run, lceda_bin=lceda_bin, **opts).to_dict() for pcb in pcbs]
    return {"project": name, "dry_run": dry_run, "board_count": len(reports), "boards": reports}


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
) -> dict[str, Any]:
    """Generate a standalone SVG/HTML redline diagnostic & optional before/after comparison report."""
    endpoint = None if vendor.lower() == "rules" else resolve_endpoint(vendor)
    if vendor.lower() != "rules" and endpoint is None:
        raise ValueError(f"未知模型厂商：{vendor}")

    proj_name, before_pcbs, before_sch = resolve_project_models(target)
    if not before_pcbs:
        raise FileNotFoundError(f"工程 {target} 中未找到 PCB 文件")

    before_snap = _audit_single_snapshot(
        before_pcbs[0],
        before_sch,
        max_decouple_mm=max_decouple_mm,
        max_gnd_via_mm=max_gnd_via_mm,
        max_skew_mm=max_skew_mm,
        board_margin_mil=board_margin_mil,
        endpoint=endpoint,
        timeout=timeout,
    )

    after_snap: BoardAuditSnapshot | None = None
    if compare_after is not None:
        _aname, after_pcbs, after_sch = resolve_project_models(compare_after)
        if not after_pcbs:
            raise FileNotFoundError(f"对比目标 {compare_after} 中未找到 PCB 文件")
        after_snap = _audit_single_snapshot(
            after_pcbs[0],
            after_sch if after_sch is not None else before_sch,
            max_decouple_mm=max_decouple_mm,
            max_gnd_via_mm=max_gnd_via_mm,
            max_skew_mm=max_skew_mm,
            board_margin_mil=board_margin_mil,
            endpoint=endpoint,
            timeout=timeout,
        )

    res = generate_html_report(
        project_name=proj_name,
        before=before_snap,
        out_path=out,
        after=after_snap,
    )
    return res.to_dict()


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
