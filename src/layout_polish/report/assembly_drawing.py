"""Interactive soldering assembly drawing exporter (SVG/HTML).

Zero-dependency offline export: top view plus horizontally mirrored
bottom view with forward-readable designators, Pin-1 polarity markers,
and a grouped soldering checklist (HTML).  This is a *visualization*
aid for hand soldering, not a manufacturing sign-off -- polarity,
values and BOM must still be verified against the schematic/BOM.

The board is paired with its own schematic sheet (``board_select``);
an unpaired multi-board project falls back to PCB attributes only and
says so via ``schematic_pairing`` in the result.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from layout_polish.board_select import select_board
from layout_polish.report.assembly_data import build_assembly_data
from layout_polish.report.assembly_html import generate_assembly_html
from layout_polish.report.assembly_svg import render_assembly_svg

__all__ = [
    "build_assembly_data",
    "generate_assembly_drawing",
    "generate_assembly_html",
    "render_assembly_svg",
]


def generate_assembly_drawing(
    target: str | Path,
    *,
    out: str | Path | None = None,
    side: str = "both",
    format: str | None = None,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
) -> dict[str, Any]:
    """Export an interactive SVG/HTML assembly drawing for ``.eprj3``/``.epcb2``.

    ``out=None`` writes ``<board>_assembly.<fmt>`` into the current
    working directory (never silently into the project directory).
    """
    sel = select_board(target, pcb_index=pcb_index, pcb_title=pcb_title)
    pcb = sel.pcb
    info_by_id, groups = build_assembly_data(pcb, sel.schematic, sch_files=sel.sch_files)

    fmt = (format or "").strip().lower()
    if not fmt and out is not None and str(out).lower().endswith(".svg"):
        fmt = "svg"
    if fmt not in ("svg", "html"):
        fmt = "html"

    side_norm = (side or "both").strip().lower()
    if side_norm not in ("top", "bottom", "both"):
        raise ValueError(f"不支持的 side 参数：{side}（支持 top / bottom / both）")

    safe_stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", pcb.title or "board")
    if out is None:
        suffix = f"_{side_norm}" if fmt == "svg" and side_norm != "both" else ""
        out_path = Path.cwd() / f"{safe_stem}_assembly{suffix}.{fmt}"
    else:
        out_path = Path(out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if fmt == "svg":
        svg_side = "bottom" if side_norm == "bottom" else "top"
        content = render_assembly_svg(pcb, info_by_id, side=svg_side, mirror=(svg_side == "bottom"))
    else:
        content = generate_assembly_html(
            pcb,
            sel.schematic,
            sch_files=sel.sch_files,
            default_side=side_norm,
            project_name=sel.project_name,
        )

    out_path.write_text(content, encoding="utf-8", newline="\n")

    top_cnt = sum(1 for c in info_by_id.values() if c.side == "top" and c.group_key)
    bot_cnt = sum(1 for c in info_by_id.values() if c.side == "bottom" and c.group_key)
    return {
        "ok": True,
        "project": sel.project_name,
        "pcb_title": pcb.title,
        "pcb_count": sel.pcb_count,
        "selected_pcb_index": sel.selected_pcb_index,
        "schematic_pairing": sel.schematic_pairing,
        "format": fmt,
        "side": side_norm,
        "output_path": str(out_path.resolve()),
        "bytes": len(content.encode("utf-8")),
        "group_count": len(groups),
        "top_components": top_cnt,
        "bottom_components": bot_cnt,
        "groups": [g.to_dict() for g in groups],
        "scope": "visualization only, not a manufacturing sign-off; "
                 "verify polarity/values against schematic/BOM",
    }
