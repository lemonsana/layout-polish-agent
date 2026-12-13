"""Self-contained interactive HTML5 + SVG redline & before/after comparison report generator.

Zero external CDN or third-party package dependencies (pure Python standard library).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from layout_polish.common import escape_html as _esc
from layout_polish.parser.eprj3_loader import PcbModel
from layout_polish.report.svg_renderer import render_board_svg

if TYPE_CHECKING:
    from layout_polish.checkers.decoupling import DecouplingAuditSummary
    from layout_polish.checkers.diff_pair import DiffPairAuditResult
    from layout_polish.checkers.ground_plane import GroundAuditSummary
    from layout_polish.checkers.right_angle import CornerIssue
    from layout_polish.optimizers.silkscreen import SilkscreenAuditReport


@dataclass
class BoardAuditSnapshot:
    pcb: PcbModel
    silk: SilkscreenAuditReport
    angles: list[CornerIssue]
    decouple: DecouplingAuditSummary
    diff_audit: DiffPairAuditResult
    ground: GroundAuditSummary

    def metrics(self) -> dict[str, Any]:
        return {
            "silk_conflicts": self.silk.total_conflicts,
            "silk_issues": self.silk.total_issues,
            "silk_strings": len(self.pcb.silkscreen_texts),
            "angles_total": len(self.angles),
            "angles_chamferable": sum(1 for a in self.angles if not a.is_branch),
            "decouple_issues": len(self.decouple.issues),
            "diff_pairs": len(self.diff_audit.pairs),
            "diff_warns": sum(1 for p in self.diff_audit.pairs if p.status == "WARN"),
            "m5_power_modules": len(self.ground.power_modules),
            "m5_split_crossings": len(self.ground.split_crossings),
            "m5_domain_mixing": len(self.ground.domain_mixing),
            "m5_issues": len(self.ground.issues),
            "m5_errors": sum(1 for i in self.ground.issues if i.severity == "ERROR"),
        }


@dataclass
class ReportGenerationResult:
    out_path: Path
    project: str
    board_title: str
    compare_mode: bool
    html_bytes: int
    before_metrics: dict[str, Any]
    after_metrics: dict[str, Any] | None = None
    delta_metrics: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": True,
            "project": self.project,
            "board_title": self.board_title,
            "out": str(self.out_path),
            "compare_mode": self.compare_mode,
            "html_bytes": self.html_bytes,
            "before_metrics": self.before_metrics,
            "after_metrics": self.after_metrics,
            "delta_metrics": self.delta_metrics,
        }


def compute_before_after_diff(before_pcb: PcbModel, after_pcb: PcbModel) -> dict[str, Any]:
    """Identify moved silkscreen designators, added STRING pin labels, and added chamfer tracks."""
    before_silk = {
        c.designator: c.silkscreen
        for c in before_pcb.components.values()
        if c.designator and c.silkscreen is not None
    }
    moved_silk: list[dict[str, Any]] = []
    for comp in after_pcb.components.values():
        if not comp.designator or comp.silkscreen is None:
            continue
        old = before_silk.get(comp.designator)
        if old is None:
            continue
        cur = comp.silkscreen
        if (
            abs(old.x - cur.x) > 0.5
            or abs(old.y - cur.y) > 0.5
            or abs((old.angle % 360.0) - (cur.angle % 360.0)) > 0.5
        ):
            moved_silk.append(
                {
                    "designator": comp.designator,
                    "old_bbox": list(old.approx_bbox()),
                    "new_bbox": list(cur.approx_bbox()),
                }
            )

    before_str_ids = {s.string_id for s in before_pcb.silkscreen_texts}
    added_strings = [
        {"string_id": s.string_id, "text": s.text, "bbox": list(s.approx_bbox())}
        for s in after_pcb.silkscreen_texts
        if s.string_id not in before_str_ids
    ]

    before_line_ids = {t.line_id for t in before_pcb.tracks}
    added_tracks = [
        {
            "line_id": t.line_id,
            "net": t.net_name,
            "x1": t.x1,
            "y1": t.y1,
            "x2": t.x2,
            "y2": t.y2,
            "width": t.width,
        }
        for t in after_pcb.tracks
        if t.line_id not in before_line_ids
    ]
    return {
        "moved_silkscreen": moved_silk,
        "added_strings": added_strings,
        "added_tracks": added_tracks,
    }


def _collect_checklist_rows(snap: BoardAuditSnapshot) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for kind, items in (
        ("丝印压焊盘", snap.silk.pad_overlaps),
        ("丝印互叠", snap.silk.silk_overlaps),
        ("丝印出板框", snap.silk.out_of_board),
        ("非标准倒字", snap.silk.non_standard_angles),
    ):
        for it in items[:25]:
            des = str(it.get("designator") or it.get("a") or "")
            rows.append(
                {
                    "module": "M1",
                    "severity": "WARN" if kind == "非标准倒字" else "ERROR",
                    "target": des,
                    "detail": f"{kind}（图层 L{it.get('layerId', '?')}）",
                    "action": "运行 layout-polish silkscreen 自动无碰撞重排",
                }
            )

    for ang in snap.angles[:30]:
        rows.append(
            {
                "module": "M2",
                "severity": "ERROR" if ang.severity == "ACUTE" else "WARN",
                "target": f"{ang.net_name} (L{ang.layer_id})",
                "detail": f"{ang.severity} {ang.angle_deg:.1f}° @ ({ang.x:.1f}, {ang.y:.1f}) mil"
                + (" [分支]" if ang.is_branch else ""),
                "action": "运行 chamfer 自动切 45° 斜角" if not ang.is_branch else "建议手动改为 90° T 型引出",
            }
        )

    for iss in snap.decouple.issues[:30]:
        rows.append(
            {
                "module": "M3",
                "severity": iss.severity,
                "target": f"{iss.ic_designator}.{iss.ic_pad_num} ({iss.power_net})",
                "detail": iss.detail or f"{iss.issue_type} (电容 {iss.nearest_cap or '-'})",
                "action": "将去耦电容移至电源与 IC 之间并就近打 GND 过孔",
            }
        )

    for dp in snap.diff_audit.pairs:
        if dp.status != "OK":
            rows.append(
                {
                    "module": "M4",
                    "severity": "WARN",
                    "target": f"{dp.pos_net} / {dp.neg_net} ({dp.protocol})",
                    "detail": f"{dp.status}：长度 {dp.pos_length_mm:.2f} / {dp.neg_length_mm:.2f} mm，差 {dp.skew_mm:.2f} mm",
                    "action": "在较短线上做蛇形绕线以控制线长差 ≤ 2mm",
                }
            )

    for gi in snap.ground.issues[:40]:
        loc = f" @ ({gi.x_mil:.0f}, {gi.y_mil:.0f}) mil" if gi.x_mil is not None and gi.y_mil is not None else ""
        rows.append(
            {
                "module": "M5",
                "severity": gi.severity,
                "target": gi.designator or gi.net_name or gi.category,
                "detail": f"[{gi.code}]{loc} {gi.detail}",
                "action": gi.recommendation,
            }
        )
    return rows


def _kpi_card(
    title: str,
    before_val: Any,
    after_val: Any | None,
    sub: str,
    *,
    accent: str,
) -> str:
    if after_val is not None and before_val != after_val:
        val_html = f'<span class="kpi-old">{_esc(before_val)}</span> → <span class="kpi-new">{_esc(after_val)}</span>'
    else:
        val_html = _esc(before_val)
    return (
        f'<div class="kpi-card" style="border-top: 3px solid {accent};">'
        f'<div class="kpi-title">{_esc(title)}</div>'
        f'<div class="kpi-val">{val_html}</div>'
        f'<div class="kpi-sub">{_esc(sub)}</div>'
        f"</div>"
    )


def _build_kpi_cards_html(before, b_metrics, a_metrics, active_snap) -> str:
    # KPI cards
    cards_html = "".join(
        [
            _kpi_card(
                "M1 丝印冲突",
                b_metrics["silk_conflicts"],
                a_metrics["silk_conflicts"] if a_metrics else None,
                f"可见位号 {before.silk.total_visible} · STRING {active_snap.pcb.silkscreen_texts and len(active_snap.pcb.silkscreen_texts) or 0}",
                accent="#38bdf8",
            ),
            _kpi_card(
                "M2 直角/锐角",
                b_metrics["angles_total"],
                a_metrics["angles_total"] if a_metrics else None,
                f"可自动倒角 {b_metrics['angles_chamferable']} 处",
                accent="#fb7185",
            ),
            _kpi_card(
                "M3 去耦拓扑",
                b_metrics["decouple_issues"],
                a_metrics["decouple_issues"] if a_metrics else None,
                f"已检引脚 {before.decouple.checked_ic_pins} · 电容 {before.decouple.checked_caps}",
                accent="#f59e0b",
            ),
            _kpi_card(
                "M4 差分对超差",
                b_metrics["diff_warns"],
                a_metrics["diff_warns"] if a_metrics else None,
                f"识别差分对 {b_metrics['diff_pairs']} 组",
                accent="#22d3ee",
            ),
            _kpi_card(
                "M5 地平面与电源",
                b_metrics["m5_issues"],
                a_metrics["m5_issues"] if a_metrics else None,
                f"电源模块 {b_metrics['m5_power_modules']} · 跨缝 {b_metrics['m5_split_crossings']} · 混排 {b_metrics['m5_domain_mixing']}",
                accent="#f97316",
            ),
        ]
    )
    return cards_html


def _build_power_module_rows(gnd_s) -> list[str]:
    # Power module rows
    pm_rows_html = []
    for pm in gnd_s.power_modules:
        st_cls = f"badge-{pm.status.lower()}"
        ind_txt = f"{pm.inductor} ({pm.inductor_gnd_coverage_pct:.1f}%)" if pm.inductor and pm.inductor_gnd_coverage_pct is not None else (pm.inductor or "-")
        via_txt = f"{pm.ic_gnd_via_mm:.2f}mm" if pm.ic_gnd_via_mm is not None else "无"
        if pm.ic_gnd_coverage_pct is None or any(i.code == "RETURN_VIA_UNVERIFIED" for i in pm.issues):
            via_txt = "待核查"
        intr_txt = ", ".join(pm.ref_layer_intruding_nets) or "无"
        pm_rows_html.append(
            f"<tr>"
            f"<td><b>{_esc(pm.designator)}</b><br><span class='muted'>{_esc(pm.model)}</span></td>"
            f"<td>{_esc(pm.module_type)} / {_esc(pm.topology)}</td>"
            f"<td>L{pm.layer_id} → 参考 {_esc(pm.reference_label)}</td>"
            f"<td><b>{pm.coverage_label}</b></td>"
            f"<td>{_esc(ind_txt)}</td>"
            f"<td>{_esc(via_txt)} (3mm内 {pm.ic_gnd_vias_nearby} 颗)</td>"
            f"<td>{_esc(pm.return_label)}</td>"
            f"<td>{_esc(intr_txt)}</td>"
            f"<td><span class='badge {st_cls}'>{_esc(pm.status)}</span></td>"
            f"</tr>"
        )
    if not pm_rows_html:
        pm_rows_html.append("<tr><td colspan='9' class='muted'>未识别到 DCDC / LDO 电源模块</td></tr>")
    return pm_rows_html


def _build_split_crossing_rows(gnd_s) -> list[str]:
    # Split crossing rows
    split_rows_html = []
    for sc in gnd_s.split_crossings[:25]:
        split_rows_html.append(
            f"<tr>"
            f"<td><span class='badge badge-{sc.severity.lower()}'>{_esc(sc.severity)}</span></td>"
            f"<td><b>{_esc(sc.net_name)}</b></td>"
            f"<td>{_esc(sc.signal_class)}</td>"
            f"<td>{_esc(sc.kind)}</td>"
            f"<td>L{sc.layer_id} / 参考 L{sc.ref_layer_id}</td>"
            f"<td>{sc.gap_mm:.2f} mm</td>"
            f"<td>({sc.x_mil:.1f}, {sc.y_mil:.1f}) mil</td>"
            f"<td>{_esc(sc.from_ground)} → {_esc(sc.to_ground)}</td>"
            f"</tr>"
        )
    if not split_rows_html:
        split_rows_html.append("<tr><td colspan='8' class='muted'>未检测到跨分割走线违例</td></tr>")
    return split_rows_html


def _build_domain_mixing_rows(gnd_s) -> list[str]:
    # Domain mixing rows
    mix_rows_html = []
    for dm in gnd_s.domain_mixing[:20]:
        mix_rows_html.append(
            f"<tr>"
            f"<td><span class='badge badge-{dm.severity.lower()}'>{_esc(dm.severity)}</span></td>"
            f"<td><b>{_esc(dm.analog_item)}</b> ({_esc(dm.analog_kind)})</td>"
            f"<td>{_esc(dm.power_item)} ({_esc(dm.power_module)})</td>"
            f"<td>{dm.distance_mm:.2f} mm</td>"
            f"<td>({dm.x_mil:.1f}, {dm.y_mil:.1f}) mil</td>"
            f"<td>{_esc(dm.recommendation)}</td>"
            f"</tr>"
        )
    if not mix_rows_html:
        mix_rows_html.append("<tr><td colspan='6' class='muted'>未检测到模拟/功率空间混排风险</td></tr>")
    return mix_rows_html


def _build_checklist_rows_html(active_snap) -> list[str]:
    # Checklist rows
    chk_rows_html = []
    for row in _collect_checklist_rows(active_snap):
        chk_rows_html.append(
            f"<tr data-mod='{_esc(row['module'])}'>"
            f"<td><span class='mod-pill mod-{_esc(row['module'])}'>{_esc(row['module'])}</span></td>"
            f"<td><span class='badge badge-{_esc(row['severity'].lower())}'>{_esc(row['severity'])}</span></td>"
            f"<td><b>{_esc(row['target'])}</b></td>"
            f"<td>{_esc(row['detail'])}</td>"
            f"<td>{_esc(row['action'])}</td>"
            f"</tr>"
        )
    if not chk_rows_html:
        chk_rows_html.append("<tr><td colspan='5' class='muted'>当前工程 M1–M5 体检无待整改告警！</td></tr>")
    return chk_rows_html


def _render_report_document(
    project_name: str,
    before: BoardAuditSnapshot,
    after: BoardAuditSnapshot | None,
    b_metrics: dict[str, object],
    a_metrics: dict[str, object] | None,
    before_svg: str,
    after_svg: str,
) -> str:
    """Assemble the self-contained HTML document (header, KPI cards, tables, SVG panes, JS)."""
    active_snap = after if after is not None else before
    gnd_s = active_snap.ground

    cards_html = _build_kpi_cards_html(before, b_metrics, a_metrics, active_snap)

    pm_rows_html = _build_power_module_rows(gnd_s)

    split_rows_html = _build_split_crossing_rows(gnd_s)

    mix_rows_html = _build_domain_mixing_rows(gnd_s)

    chk_rows_html = _build_checklist_rows_html(active_snap)

    compare_badge = (
        '<span class="top-badge badge-compare">前后对比模式 · Before vs After</span>'
        if after is not None
        else '<span class="top-badge">单板红线诊断视图</span>'
    )
    compare_switcher = (
        '<div class="view-switch">'
        '<button class="btn active" onclick="setCompareView(\'split\', this)">并排对比</button>'
        '<button class="btn" onclick="setCompareView(\'before\', this)">仅整改前</button>'
        '<button class="btn" onclick="setCompareView(\'after\', this)">仅整改后</button>'
        "</div>"
        if after is not None
        else ""
    )
    svg_grid_html = (
        f'<div id="svg-grid" class="svg-grid compare">'
        f'<div id="pane-before" class="svg-pane"><div class="pane-title">整改前 (Before)</div>{before_svg}</div>'
        f'<div id="pane-after" class="svg-pane"><div class="pane-title">整改后 (After · 含优化高亮)</div>{after_svg}</div>'
        f"</div>"
        if after is not None
        else f'<div id="svg-grid" class="svg-grid single"><div id="pane-before" class="svg-pane">{before_svg}</div></div>'
    )

    layers_meta = [
        ("overlay-M5", "M5 红线/电源", True),
        ("overlay-M1", "M1 丝印冲突", True),
        ("overlay-M2", "M2 直角/锐角", True),
        ("overlay-M3", "M3 去耦拓扑", True),
        ("overlay-M4", "M4 差分对", True),
        ("overlay-diff", "优化对比高亮", True),
        ("pours-L2", "L2 铺铜", True),
        ("pours-L1", "L1 铺铜", True),
        ("pours-inner", "内层铺铜", True),
        ("tracks-L1", "L1 走线", True),
        ("tracks-L2", "L2 走线", True),
        ("pads", "焊盘", True),
        ("vias", "过孔", True),
        ("silkscreen", "丝印文字", True),
        ("board-outline", "板框/禁布区", True),
    ]
    layer_toggles_html = "".join(
        f'<label class="layer-chk"><input type="checkbox" checked onchange="toggleLayer(\'{lid}\', this.checked)">{_esc(lbl)}</label>'
        for lid, lbl, _ in layers_meta
    )

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    topo_cn = {"UNIFIED_GND": "统一地平面 (Unified GND)", "MULTI_GND": "显式多地系统 (Multi-GND)", "NO_GND": "无地网"}.get(
        gnd_s.ground_topology, gnd_s.ground_topology
    )
    layers_str = ", ".join(f"L{lid}" for lid in gnd_s.active_copper_layers) or "未知"

    doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>LayoutPolish 诊断报告 — {_esc(project_name)} / {_esc(before.pcb.title)}</title>
<style>
  :root {{
    --bg: #070b12; --panel: #0f172a; --card: #111827; --border: #1e293b;
    --text: #e2e8f0; --muted: #94a3b8; --err: #ff2e4c; --warn: #f59e0b; --ok: #10b981;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: var(--bg); color: var(--text); line-height: 1.5; }}
  .wrap {{ max-width: 1520px; margin: 0 auto; padding: 20px 24px 48px; }}
  header {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px; border-bottom: 1px solid var(--border); padding-bottom: 14px; margin-bottom: 18px; }}
  h1 {{ margin: 0; font-size: 20px; font-weight: 700; }}
  .meta {{ color: var(--muted); font-size: 13px; margin-top: 4px; }}
  .top-badge {{ padding: 4px 10px; border-radius: 999px; font-size: 12px; background: #1e293b; color: #cbd5e1; border: 1px solid #334155; }}
  .badge-compare {{ background: rgba(16,185,129,0.16); color: #34d399; border-color: rgba(16,185,129,0.4); }}
  .kpi-row {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 12px; margin-bottom: 18px; }}
  .kpi-card {{ background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; }}
  .kpi-title {{ font-size: 12px; color: var(--muted); font-weight: 600; }}
  .kpi-val {{ font-size: 26px; font-weight: 800; margin: 6px 0 4px; }}
  .kpi-old {{ color: #fb7185; font-size: 20px; text-decoration: line-through; }}
  .kpi-new {{ color: #34d399; }}
  .kpi-sub {{ font-size: 12px; color: var(--muted); }}
  .section {{ background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 16px; margin-bottom: 18px; }}
  .sec-head {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 12px; }}
  .sec-title {{ font-size: 15px; font-weight: 700; margin: 0; }}
  .toolbar {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 10px; padding: 10px; background: #090e1a; border-radius: 8px; border: 1px solid var(--border); }}
  .layer-chk {{ display: inline-flex; align-items: center; gap: 4px; font-size: 12px; color: #cbd5e1; cursor: pointer; padding: 2px 6px; border-radius: 4px; background: #111827; border: 1px solid #1e293b; }}
  .btn {{ background: #1e293b; color: #e2e8f0; border: 1px solid #334155; border-radius: 6px; padding: 5px 10px; font-size: 12px; cursor: pointer; }}
  .btn:hover {{ background: #334155; }}
  .btn.active {{ background: #2563eb; border-color: #3b82f6; color: #fff; }}
  .svg-grid {{ display: grid; gap: 12px; }}
  .svg-grid.compare {{ grid-template-columns: 1fr 1fr; }}
  .svg-grid.single {{ grid-template-columns: 1fr; }}
  .svg-pane {{ background: #05080f; border: 1px solid var(--border); border-radius: 8px; overflow: hidden; position: relative; min-height: 440px; }}
  .pane-title {{ position: absolute; top: 8px; left: 10px; z-index: 2; background: rgba(15,23,42,0.85); padding: 3px 8px; border-radius: 5px; font-size: 12px; border: 1px solid #334155; }}
  .pcb-svg {{ width: 100%; height: 520px; display: block; cursor: grab; user-select: none; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); vertical-align: top; }}
  th {{ color: var(--muted); font-weight: 600; background: #0b1220; }}
  .muted {{ color: var(--muted); font-size: 12px; }}
  .badge {{ display: inline-block; padding: 2px 7px; border-radius: 5px; font-size: 11px; font-weight: 700; }}
  .badge-error {{ background: rgba(255,46,76,0.18); color: #ff6b81; border: 1px solid rgba(255,46,76,0.38); }}
  .badge-warn {{ background: rgba(245,158,11,0.18); color: #fbbf24; border: 1px solid rgba(245,158,11,0.38); }}
  .badge-ok {{ background: rgba(16,185,129,0.18); color: #34d399; border: 1px solid rgba(16,185,129,0.38); }}
  .mod-pill {{ display: inline-block; padding: 2px 7px; border-radius: 5px; font-size: 11px; font-weight: 700; background: #1e293b; color: #93c5fd; }}
  @media (max-width: 960px) {{ .svg-grid.compare {{ grid-template-columns: 1fr; }} }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>LayoutPolish Agent — PCB 红线诊断与工程对比报告</h1>
      <div class="meta">工程：<b>{_esc(project_name)}</b> · 板卡：<b>{_esc(before.pcb.title)}</b> · 铜层栈：{_esc(layers_str)} · 地系统：{_esc(topo_cn)} · 生成时间：{now_str}</div>
    </div>
    {compare_badge}
  </header>

  <div class="kpi-row">{cards_html}</div>

  <div class="section">
    <div class="sec-head">
      <h2 class="sec-title">PCB 真实板图与 M1–M5 红线视图</h2>
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
        {compare_switcher}
        <button class="btn" onclick="zoomAll(0.8)">放大 +</button>
        <button class="btn" onclick="zoomAll(1.25)">缩小 -</button>
        <button class="btn" onclick="resetViews()">重置视图</button>
      </div>
    </div>
    <div class="toolbar">{layer_toggles_html}</div>
    {svg_grid_html}
  </div>

  <div class="section">
    <div class="sec-head"><h2 class="sec-title">M5 · DCDC / LDO 电源模块地回流平面体检</h2></div>
    <table>
      <thead><tr><th>器件/型号</th><th>类型/拓扑</th><th>层位</th><th>芯片下方GND</th><th>功率电感GND</th><th>芯片GND过孔</th><th>输入→芯片→输出回流</th><th>参考层穿入线</th><th>状态</th></tr></thead>
      <tbody>{''.join(pm_rows_html)}</tbody>
    </table>
  </div>

  <div class="section">
    <div class="sec-head"><h2 class="sec-title">M5 · 跨地/跨参考平面分割走线（2D 交点精检）</h2></div>
    <table>
      <thead><tr><th>级别</th><th>网络</th><th>信号类别</th><th>跨缝类型</th><th>走线/参考层</th><th>缝隙宽度</th><th>跨缝坐标</th><th>地域变化</th></tr></thead>
      <tbody>{''.join(split_rows_html)}</tbody>
    </table>
  </div>

  <div class="section">
    <div class="sec-head"><h2 class="sec-title">M5 · 模拟与开关电源空间混排检测（含统一地建议）</h2></div>
    <table>
      <thead><tr><th>级别</th><th>敏感模拟对象</th><th>开关电源噪声源</th><th>实测间距</th><th>位置坐标</th><th>工程整改建议</th></tr></thead>
      <tbody>{''.join(mix_rows_html)}</tbody>
    </table>
  </div>

  <div class="section">
    <div class="sec-head">
      <h2 class="sec-title">M1–M5 逐项体检与整改清单</h2>
      <div class="view-switch">
        <button class="btn active" onclick="filterMod('ALL', this)">全部</button>
        <button class="btn" onclick="filterMod('M1', this)">M1</button>
        <button class="btn" onclick="filterMod('M2', this)">M2</button>
        <button class="btn" onclick="filterMod('M3', this)">M3</button>
        <button class="btn" onclick="filterMod('M4', this)">M4</button>
        <button class="btn" onclick="filterMod('M5', this)">M5</button>
      </div>
    </div>
    <table id="chk-table">
      <thead><tr><th>模块</th><th>级别</th><th>对象</th><th>检出详情</th><th>推荐整改动作</th></tr></thead>
      <tbody>{''.join(chk_rows_html)}</tbody>
    </table>
  </div>
</div>

<script>
const initBoxes = {{}};
document.querySelectorAll('.pcb-svg').forEach(svg => {{
  const vb = (svg.getAttribute('viewBox') || '0 0 1000 1000').split(/\\s+/).map(Number);
  initBoxes[svg.id] = vb;
  let dragging = false, sx = 0, sy = 0, startVb = null;
  svg.addEventListener('wheel', e => {{
    e.preventDefault();
    const cur = svg.getAttribute('viewBox').split(/\\s+/).map(Number);
    const factor = e.deltaY < 0 ? 0.85 : 1.18;
    const rect = svg.getBoundingClientRect();
    const rx = (e.clientX - rect.left) / Math.max(1, rect.width);
    const ry = (e.clientY - rect.top) / Math.max(1, rect.height);
    const nw = cur[2] * factor, nh = cur[3] * factor;
    const nx = cur[0] + (cur[2] - nw) * rx;
    const ny = cur[1] + (cur[3] - nh) * ry;
    svg.setAttribute('viewBox', `${{nx.toFixed(1)}} ${{ny.toFixed(1)}} ${{nw.toFixed(1)}} ${{nh.toFixed(1)}}`);
  }}, {{ passive: false }});
  svg.addEventListener('mousedown', e => {{
    dragging = true; sx = e.clientX; sy = e.clientY;
    startVb = svg.getAttribute('viewBox').split(/\\s+/).map(Number);
    svg.style.cursor = 'grabbing';
  }});
  window.addEventListener('mousemove', e => {{
    if (!dragging || !startVb) return;
    const rect = svg.getBoundingClientRect();
    const dx = (e.clientX - sx) * (startVb[2] / Math.max(1, rect.width));
    const dy = (e.clientY - sy) * (startVb[3] / Math.max(1, rect.height));
    svg.setAttribute('viewBox', `${{(startVb[0] - dx).toFixed(1)}} ${{(startVb[1] - dy).toFixed(1)}} ${{startVb[2].toFixed(1)}} ${{startVb[3].toFixed(1)}}`);
  }});
  window.addEventListener('mouseup', () => {{ dragging = false; svg.style.cursor = 'grab'; }});
}});
function zoomAll(factor) {{
  document.querySelectorAll('.pcb-svg').forEach(svg => {{
    const cur = svg.getAttribute('viewBox').split(/\\s+/).map(Number);
    const nw = cur[2] * factor, nh = cur[3] * factor;
    const nx = cur[0] + (cur[2] - nw) * 0.5, ny = cur[1] + (cur[3] - nh) * 0.5;
    svg.setAttribute('viewBox', `${{nx.toFixed(1)}} ${{ny.toFixed(1)}} ${{nw.toFixed(1)}} ${{nh.toFixed(1)}}`);
  }});
}}
function resetViews() {{
  document.querySelectorAll('.pcb-svg').forEach(svg => {{
    const vb = initBoxes[svg.id];
    if (vb) svg.setAttribute('viewBox', vb.join(' '));
  }});
}}
function toggleLayer(layerName, show) {{
  document.querySelectorAll(`[data-layer="${{layerName}}"]`).forEach(el => {{
    el.style.display = show ? '' : 'none';
  }});
}}
function setCompareView(mode, btn) {{
  const grid = document.getElementById('svg-grid');
  const pb = document.getElementById('pane-before');
  const pa = document.getElementById('pane-after');
  if (!grid || !pb || !pa) return;
  btn.parentElement.querySelectorAll('.btn').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  if (mode === 'split') {{ grid.className = 'svg-grid compare'; pb.style.display = ''; pa.style.display = ''; }}
  else if (mode === 'before') {{ grid.className = 'svg-grid single'; pb.style.display = ''; pa.style.display = 'none'; }}
  else {{ grid.className = 'svg-grid single'; pb.style.display = 'none'; pa.style.display = ''; }}
}}
function filterMod(mod, btn) {{
  btn.parentElement.querySelectorAll('.btn').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  document.querySelectorAll('#chk-table tbody tr[data-mod]').forEach(tr => {{
    tr.style.display = (mod === 'ALL' || tr.dataset.mod === mod) ? '' : 'none';
  }});
}}
</script>
</body>
</html>
"""
    return doc


def generate_html_report(
    *,
    project_name: str,
    before: BoardAuditSnapshot,
    out_path: str | Path,
    after: BoardAuditSnapshot | None = None,
) -> ReportGenerationResult:
    """Generate a self-contained SVG/HTML redline diagnostic and optional before/after report."""
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    b_metrics = before.metrics()
    a_metrics = after.metrics() if after is not None else None
    delta = (
        {k: (a_metrics[k] - b_metrics[k]) for k in b_metrics if isinstance(b_metrics[k], (int, float))}
        if a_metrics is not None
        else None
    )

    diff_hl = compute_before_after_diff(before.pcb, after.pcb) if after is not None else None

    before_svg = render_board_svg(
        before.pcb,
        silk_audit=before.silk,
        angles=before.angles,
        decouple_audit=before.decouple,
        diff_audit=before.diff_audit,
        ground_audit=before.ground,
        svg_id="pcb-svg-before",
    )
    after_svg = (
        render_board_svg(
            after.pcb,
            silk_audit=after.silk,
            angles=after.angles,
            decouple_audit=after.decouple,
            diff_audit=after.diff_audit,
            ground_audit=after.ground,
            diff_highlights=diff_hl,
            svg_id="pcb-svg-after",
        )
        if after is not None
        else ""
    )

    doc = _render_report_document(
        project_name,
        before,
        after,
        b_metrics,
        a_metrics,
        before_svg,
        after_svg,
    )
    out.write_text(doc, encoding="utf-8", newline="\n")
    return ReportGenerationResult(
        out_path=out,
        project=project_name,
        board_title=before.pcb.title,
        compare_mode=after is not None,
        html_bytes=len(doc.encode("utf-8")),
        before_metrics=b_metrics,
        after_metrics=a_metrics,
        delta_metrics=delta,
    )
