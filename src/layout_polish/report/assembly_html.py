"""Interactive offline assembly-drawing HTML (checklist + print CSS).

Self-contained zero-CDN page: top/bottom SVG views, BOM soldering
checklist grouped by value/package, bi-directional highlighting, and
``@media print`` layout for browser PDF saving.  Visualization only --
not a manufacturing sign-off; verify polarity/values against the
schematic/BOM before soldering.
"""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

from layout_polish.parser.eprj3_loader import PcbModel
from layout_polish.parser.esch2_loader import SchematicModel
from layout_polish.report.assembly_data import build_assembly_data
from layout_polish.report.assembly_svg import render_assembly_svg


def _esc(val: Any) -> str:
    return html.escape(str(val), quote=True)


def generate_assembly_html(
    pcb: PcbModel,
    schematic: SchematicModel | None = None,
    *,
    sch_files: list[Path] | None = None,
    default_side: str = "top",
    project_name: str = "",
) -> str:
    """Generate a self-contained zero-CDN interactive assembly drawing & printable PDF HTML file."""
    info_by_id, groups = build_assembly_data(pcb, schematic, sch_files=sch_files)
    top_svg = render_assembly_svg(pcb, info_by_id, side="top", mirror=False, svg_id="svg-top")
    bot_svg = render_assembly_svg(pcb, info_by_id, side="bottom", mirror=True, svg_id="svg-bottom")

    top_cnt = sum(1 for c in info_by_id.values() if c.side == "top" and c.group_key)
    bot_cnt = sum(1 for c in info_by_id.values() if c.side == "bottom" and c.group_key)
    init_side = "bottom" if default_side == "bottom" and top_cnt == 0 else (
        default_side if default_side in ("top", "bottom", "both") else "top"
    )
    title_label = f"{project_name} · {pcb.title}" if project_name and project_name != pcb.title else pcb.title

    rows_html: list[str] = []
    for g in groups:
        gkey = _esc(g.group_key)
        side_badge = (
            '<span class="pill pill-bot">BOT (镜像)</span>'
            if g.side == "bottom"
            else '<span class="pill pill-top">TOP</span>'
        )
        des_chips = " ".join(
            f'<button type="button" class="des-chip" data-focus-des="{_esc(d)}" data-group="{gkey}">{_esc(d)}</button>'
            for d in g.designators
        )
        rows_html.append(
            f'<tr class="bom-row" data-group="{gkey}" data-side="{g.side}" '
            f'data-search="{_esc((g.value_label + " " + g.package + " " + g.lcsc_part + " " + " ".join(g.designators)).lower())}">'
            f'<td class="col-chk"><input type="checkbox" class="solder-chk" data-group="{gkey}" aria-label="标记已焊"/>'
            f'<span class="print-box">☐</span></td>'
            f'<td>{side_badge}</td>'
            f'<td class="col-val"><strong>{_esc(g.value_label)}</strong>'
            f'{f"<div class=sub>{_esc(g.mpn)}</div>" if g.mpn else ""}</td>'
            f'<td class="mono">{_esc(g.package)}</td>'
            f'<td class="mono">{_esc(g.lcsc_part)}</td>'
            f'<td class="col-qty">{g.quantity}</td>'
            f'<td class="col-des">{des_chips}</td>'
            f'</tr>'
        )

    rows_joined = "\n".join(rows_html) if rows_html else (
        '<tr><td colspan="7" style="text-align:center;color:#64748b;padding:20px;">未检出可装配 BOM 器件</td></tr>'
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>焊接装配位号图 - {_esc(title_label)}</title>
<style>
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    background: #f1f5f9;
    color: #0f172a;
  }}
  header.topbar {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 10px 18px;
    background: #ffffff;
    border-bottom: 1px solid #cbd5e1;
    position: sticky;
    top: 0;
    z-index: 20;
  }}
  .brand h1 {{ margin: 0; font-size: 16px; font-weight: 700; }}
  .brand .meta {{ font-size: 12px; color: #475569; margin-top: 2px; }}
  .controls {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }}
  .seg {{ display: inline-flex; background: #e2e8f0; border-radius: 8px; padding: 3px; gap: 2px; }}
  .seg button {{
    border: 0; background: transparent; padding: 5px 12px; border-radius: 6px;
    font-size: 12px; font-weight: 600; color: #334155; cursor: pointer;
  }}
  .seg button.active {{ background: #0f172a; color: #ffffff; }}
  .btn {{
    border: 1px solid #cbd5e1; background: #ffffff; color: #0f172a;
    padding: 6px 12px; border-radius: 7px; font-size: 12px; font-weight: 600; cursor: pointer;
  }}
  .btn:hover {{ background: #f8fafc; }}
  .btn-primary {{ background: #2563eb; border-color: #2563eb; color: #ffffff; }}
  .btn-primary:hover {{ background: #1d4ed8; }}
  main.workspace {{
    display: grid;
    grid-template-columns: minmax(0, 1.35fr) minmax(380px, 0.95fr);
    gap: 14px;
    padding: 14px;
    height: calc(100vh - 60px);
  }}
  .stage-card, .bom-card {{
    background: #ffffff;
    border: 1px solid #cbd5e1;
    border-radius: 10px;
    display: flex;
    flex-direction: column;
    overflow: hidden;
  }}
  .stage-bar {{
    display: flex; align-items: center; justify-content: space-between;
    padding: 8px 12px; border-bottom: 1px solid #e2e8f0; background: #f8fafc; font-size: 12px;
  }}
  .stage-viewport {{
    position: relative;
    flex: 1;
    overflow: hidden;
    background: #ffffff;
    cursor: grab;
    user-select: none;
  }}
  .stage-viewport:active {{ cursor: grabbing; }}
  .svg-grid {{
    width: 100%; height: 100%;
    transform-origin: 0 0;
    display: flex; gap: 16px; align-items: center; justify-content: center;
    padding: 10px;
  }}
  .svg-pane {{ flex: 1; height: 100%; min-width: 0; display: flex; flex-direction: column; }}
  .svg-pane.hidden {{ display: none; }}
  .inspector-chip {{
    position: absolute; left: 12px; bottom: 12px; z-index: 10;
    background: rgba(15, 23, 42, 0.92); color: #f8fafc;
    padding: 7px 12px; border-radius: 8px; font-size: 12px; display: none;
    box-shadow: 0 4px 12px rgba(0,0,0,0.18);
  }}
  .bom-toolbar {{
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 8px; padding: 10px 12px; border-bottom: 1px solid #e2e8f0; background: #f8fafc;
  }}
  .bom-toolbar input {{
    flex: 1; min-width: 150px; padding: 6px 10px; border: 1px solid #cbd5e1; border-radius: 6px; font-size: 12px;
  }}
  .bom-scroll {{ flex: 1; overflow: auto; }}
  table.bom {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
  table.bom thead th {{
    position: sticky; top: 0; background: #f1f5f9; text-align: left;
    padding: 7px 8px; border-bottom: 1px solid #cbd5e1; font-weight: 700; z-index: 5;
  }}
  table.bom td {{ padding: 6px 8px; border-bottom: 1px solid #e2e8f0; vertical-align: top; }}
  tr.bom-row {{ cursor: pointer; transition: background 0.12s; }}
  tr.bom-row:hover {{ background: #f8fafc; }}
  tr.bom-row.is-active {{ background: #fef9c3 !important; outline: 2px solid #eab308; outline-offset: -2px; }}
  tr.bom-row.is-done {{ opacity: 0.48; background: #f0fdf4; }}
  tr.bom-row.is-done .col-val strong {{ text-decoration: line-through; }}
  .mono {{ font-family: ui-monospace, Consolas, monospace; }}
  .sub {{ font-size: 11px; color: #64748b; margin-top: 1px; }}
  .pill {{ display: inline-block; padding: 2px 6px; border-radius: 4px; font-size: 10px; font-weight: 700; }}
  .pill-top {{ background: #fee2e2; color: #b91c1c; }}
  .pill-bot {{ background: #dbeafe; color: #1d4ed8; }}
  .des-chip {{
    display: inline-block; margin: 1px 2px 1px 0; padding: 1px 5px;
    border: 1px solid #cbd5e1; border-radius: 4px; background: #ffffff;
    font-family: ui-monospace, Consolas, monospace; font-size: 11px; cursor: pointer;
  }}
  .des-chip:hover {{ border-color: #2563eb; color: #1d4ed8; }}
  /* Interactive SVG highlighting */
  .asm-comp {{ cursor: pointer; transition: opacity 0.15s; }}
  .asm-comp.is-dimmed {{ opacity: 0.20 !important; }}
  .asm-comp.is-done .asm-body {{ fill: #bbf7d0 !important; stroke: #16a34a !important; }}
  .asm-comp.is-active .asm-body {{
    fill: #fef08a !important; fill-opacity: 0.85 !important;
    stroke: #ea580c !important; stroke-width: 7.5 !important;
  }}
  .asm-comp.is-active .asm-pad {{ fill: #f59e0b !important; stroke: #b45309 !important; }}
  .asm-comp.is-active .asm-des {{ fill: #b91c1c !important; }}
  .print-box {{ display: none; font-size: 14px; }}
  @media (max-width: 1024px) {{
    main.workspace {{ grid-template-columns: 1fr; height: auto; }}
    .stage-card {{ min-height: 440px; }}
  }}
  @media print {{
    @page {{ size: A4 landscape; margin: 10mm; }}
    body {{ background: #ffffff !important; color: #000000 !important; -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
    header.topbar .controls {{ display: none !important; }}
    header.topbar {{ position: static; border-bottom: 2px solid #000000; padding: 4px 0 8px; margin-bottom: 8px; }}
    main.workspace {{ display: block; height: auto; padding: 0; }}
    .stage-card {{ border: 1px solid #475569; margin-bottom: 12px; page-break-inside: avoid; }}
    .stage-bar, .bom-toolbar, .inspector-chip, .solder-chk {{ display: none !important; }}
    .print-box {{ display: inline !important; }}
    .stage-viewport {{ height: auto !important; overflow: visible !important; }}
    .svg-grid {{ transform: none !important; padding: 4px; flex-wrap: nowrap; }}
    .svg-pane {{ height: 420px; }}
    .bom-card {{ border: none; overflow: visible; }}
    .bom-scroll {{ overflow: visible; }}
    table.bom th {{ position: static; background: #e2e8f0 !important; }}
    .des-chip {{ border: none; padding: 0 3px 0 0; }}
  }}
</style>
</head>
<body>
<header class="topbar">
  <div class="brand">
    <h1>焊接装配位号图 · {_esc(title_label)}</h1>
    <div class="meta">共 {len(groups)} 组 BOM（顶面 {top_cnt} pcs · 底面 {bot_cnt} pcs）· 红点标记 1 脚极性 · 底面已自动水平镜像且位号正向可读</div>
  </div>
  <div class="controls">
    <div class="seg" id="side-switch">
      <button type="button" data-side="top" class="{'active' if init_side == 'top' else ''}">顶面 TOP</button>
      <button type="button" data-side="bottom" class="{'active' if init_side == 'bottom' else ''}">底面镜像 BOTTOM</button>
      <button type="button" data-side="both" class="{'active' if init_side == 'both' else ''}">双面并排 BOTH</button>
    </div>
    <button type="button" class="btn" id="btn-reset-view">复位缩放</button>
    <button type="button" class="btn" id="btn-clear-filter">清除高亮</button>
    <button type="button" class="btn btn-primary" onclick="window.print()">打印 / 另存高清 PDF</button>
  </div>
</header>

<main class="workspace">
  <section class="stage-card">
    <div class="stage-bar">
      <span>滚轮缩放 · 拖拽平移 · 点击图中器件或右侧 BOM 行双向高亮</span>
      <span id="zoom-readout" class="mono">100%</span>
    </div>
    <div class="stage-viewport" id="stage-viewport">
      <div class="svg-grid" id="svg-grid">
        <div class="svg-pane {'hidden' if init_side == 'bottom' else ''}" id="pane-top">{top_svg}</div>
        <div class="svg-pane {'hidden' if init_side == 'top' else ''}" id="pane-bottom">{bot_svg}</div>
      </div>
      <div class="inspector-chip" id="inspector-chip"></div>
    </div>
  </section>

  <section class="bom-card">
    <div class="bom-toolbar">
      <input type="search" id="bom-search" placeholder="搜索位号 (R12) / 阻容值 (100nF) / 封装 (0603)..."/>
      <span id="progress-badge" class="mono" style="font-size:12px;color:#0f172a;font-weight:700;">已焊 0 / {len(groups)} 组</span>
    </div>
    <div class="bom-scroll">
      <table class="bom">
        <thead>
          <tr>
            <th>已焊</th><th>面别</th><th>规格/值</th><th>封装</th><th>立创编号</th><th>数量</th><th>位号（点击定位高亮）</th>
          </tr>
        </thead>
        <tbody id="bom-tbody">
          {rows_joined}
        </tbody>
      </table>
    </div>
  </section>
</main>

<script>
(function() {{
  var activeGroup = "";
  var currentSide = {json.dumps(init_side)};
  var storageKey = "lp_asm_done_" + {json.dumps(pcb.title)};
  var doneMap = {{}};
  try {{ doneMap = JSON.parse(localStorage.getItem(storageKey) || "{{}}") || {{}}; }} catch (e) {{}}

  var paneTop = document.getElementById("pane-top");
  var paneBot = document.getElementById("pane-bottom");
  var grid = document.getElementById("svg-grid");
  var viewport = document.getElementById("stage-viewport");
  var chip = document.getElementById("inspector-chip");
  var zoomReadout = document.getElementById("zoom-readout");
  var searchInput = document.getElementById("bom-search");
  var progressBadge = document.getElementById("progress-badge");

  var scale = 1, tx = 0, ty = 0, dragging = false, sx = 0, sy = 0;
  function applyTransform() {{
    grid.style.transform = "translate(" + tx + "px, " + ty + "px) scale(" + scale + ")";
    zoomReadout.textContent = Math.round(scale * 100) + "%";
  }}
  viewport.addEventListener("wheel", function(ev) {{
    ev.preventDefault();
    var rect = viewport.getBoundingClientRect();
    var mx = ev.clientX - rect.left, my = ev.clientY - rect.top;
    var factor = ev.deltaY < 0 ? 1.15 : 0.87;
    var next = Math.max(0.4, Math.min(12, scale * factor));
    tx = mx - (mx - tx) * (next / scale);
    ty = my - (my - ty) * (next / scale);
    scale = next;
    applyTransform();
  }}, {{ passive: false }});
  viewport.addEventListener("mousedown", function(ev) {{
    if (ev.target.closest && ev.target.closest(".asm-comp")) return;
    dragging = true; sx = ev.clientX - tx; sy = ev.clientY - ty;
  }});
  window.addEventListener("mousemove", function(ev) {{
    if (!dragging) return;
    tx = ev.clientX - sx; ty = ev.clientY - sy; applyTransform();
  }});
  window.addEventListener("mouseup", function() {{ dragging = false; }});
  document.getElementById("btn-reset-view").addEventListener("click", function() {{
    scale = 1; tx = 0; ty = 0; applyTransform();
  }});

  function setSide(side) {{
    currentSide = side;
    paneTop.classList.toggle("hidden", side === "bottom");
    paneBot.classList.toggle("hidden", side === "top");
    document.querySelectorAll("#side-switch button").forEach(function(b) {{
      b.classList.toggle("active", b.getAttribute("data-side") === side);
    }});
    filterRows();
  }}
  document.querySelectorAll("#side-switch button").forEach(function(b) {{
    b.addEventListener("click", function() {{ setSide(b.getAttribute("data-side")); }});
  }});

  function syncDoneUI() {{
    var total = 0, done = 0;
    document.querySelectorAll("tr.bom-row").forEach(function(tr) {{
      total += 1;
      var gk = tr.getAttribute("data-group");
      var isDone = Boolean(doneMap[gk]);
      if (isDone) done += 1;
      tr.classList.toggle("is-done", isDone);
      var chk = tr.querySelector(".solder-chk");
      if (chk) chk.checked = isDone;
    }});
    document.querySelectorAll(".asm-comp").forEach(function(el) {{
      var gk = el.getAttribute("data-group");
      el.classList.toggle("is-done", Boolean(gk && doneMap[gk]));
    }});
    progressBadge.textContent = "已焊 " + done + " / " + total + " 组";
  }}

  function setActiveGroup(groupKey, scrollToRow) {{
    activeGroup = activeGroup === groupKey && !scrollToRow ? "" : groupKey;
    document.querySelectorAll("tr.bom-row").forEach(function(tr) {{
      var hit = Boolean(activeGroup && tr.getAttribute("data-group") === activeGroup);
      tr.classList.toggle("is-active", hit);
      if (hit && scrollToRow) tr.scrollIntoView({{ block: "nearest", behavior: "smooth" }});
    }});
    document.querySelectorAll(".asm-comp").forEach(function(el) {{
      var gk = el.getAttribute("data-group") || "";
      var hit = Boolean(activeGroup && gk === activeGroup);
      el.classList.toggle("is-active", hit);
      el.classList.toggle("is-dimmed", Boolean(activeGroup && gk !== activeGroup));
    }});
    if (!activeGroup) chip.style.display = "none";
  }}

  function filterRows() {{
    var q = (searchInput.value || "").trim().toLowerCase();
    document.querySelectorAll("tr.bom-row").forEach(function(tr) {{
      var side = tr.getAttribute("data-side");
      var hay = tr.getAttribute("data-search") || "";
      var sideOk = currentSide === "both" || side === currentSide;
      var qOk = !q || hay.indexOf(q) >= 0;
      tr.style.display = sideOk && qOk ? "" : "none";
    }});
  }}
  searchInput.addEventListener("input", filterRows);
  document.getElementById("btn-clear-filter").addEventListener("click", function() {{
    activeGroup = ""; setActiveGroup("", false); searchInput.value = ""; filterRows();
  }});

  document.querySelectorAll("tr.bom-row").forEach(function(tr) {{
    var gk = tr.getAttribute("data-group");
    var rowSide = tr.getAttribute("data-side");
    tr.addEventListener("click", function(ev) {{
      if (ev.target && ev.target.classList.contains("solder-chk")) return;
      if (currentSide !== "both" && rowSide && rowSide !== currentSide) setSide(rowSide);
      setActiveGroup(gk, false);
    }});
    var chk = tr.querySelector(".solder-chk");
    if (chk) {{
      chk.addEventListener("change", function() {{
        doneMap[gk] = chk.checked;
        try {{ localStorage.setItem(storageKey, JSON.stringify(doneMap)); }} catch (e) {{}}
        syncDoneUI();
      }});
    }}
  }});

  document.querySelectorAll(".asm-comp").forEach(function(el) {{
    el.addEventListener("click", function(ev) {{
      ev.stopPropagation();
      var gk = el.getAttribute("data-group") || "";
      var des = el.getAttribute("data-designator") || "";
      var val = el.getAttribute("data-value") || "";
      var pkg = el.getAttribute("data-package") || "";
      var lcsc = el.getAttribute("data-lcsc") || "-";
      chip.textContent = des + " · " + val + " · " + pkg + " · " + lcsc;
      chip.style.display = "block";
      if (gk) setActiveGroup(gk, true);
    }});
  }});

  syncDoneUI();
  filterRows();
}})();
</script>
</body>
</html>
"""


