"""Unpack JLCEDA Pro `.epro2` zip archives into spec-compliant `.eprj3` folders.

Follows the official `.eprj3` folder structure (`easyeda/easyeda-eprj3-format`) and
the `TYAxisDirection` Y-axis flip table documented by `lceda-pro doc format`.
"""

from __future__ import annotations

import json
import re
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

SCH_FAMILY_DOCS = {"SCH", "SCH_PAGE", "SIM_SCH", "SIMULATION", "SYMBOL"}


def _neg(val: Any) -> Any:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return -val if val != 0 else 0
    return val


def _flip_sch_atom(record_type: str, data: dict[str, Any]) -> dict[str, Any]:
    """Apply official `addUpAndFlipY` transform to schematic-family primitives."""
    if data.get("yAxisDirection") == "up":
        return data
    d = dict(data)
    flipped = False

    if record_type in ("ATTR", "TEXT", "PIN", "COMPONENT"):
        if "y" in d and d["y"] is not None:
            d["y"] = _neg(d["y"])
            flipped = True
    elif record_type == "CANVAS":
        if "originY" in d and d["originY"] is not None:
            d["originY"] = _neg(d["originY"])
            flipped = True
    elif record_type == "LINE":
        for k in ("startY", "endY"):
            if k in d and d[k] is not None:
                d[k] = _neg(d[k])
                flipped = True
    elif record_type == "ARC":
        for k in ("startY", "referY", "endY"):
            if k in d and d[k] is not None:
                d[k] = _neg(d[k])
                flipped = True
    elif record_type in ("OBJ", "TABLE"):
        if "startY" in d and d["startY"] is not None:
            d["startY"] = _neg(d["startY"])
            flipped = True
    elif record_type in ("CIRCLE", "ELLIPSE"):
        if "centerY" in d and d["centerY"] is not None:
            d["centerY"] = _neg(d["centerY"])
            flipped = True
        if isinstance(d.get("text"), dict) and d["text"].get("y") is not None:
            t = dict(d["text"])
            t["y"] = _neg(t["y"])
            d["text"] = t
            flipped = True
    elif record_type in ("RECT", "MASK_REGION"):
        for k in ("dotY1", "dotY2"):
            if k in d and d[k] is not None:
                d[k] = _neg(d[k])
                flipped = True
        if record_type == "RECT" and isinstance(d.get("text"), dict) and d["text"].get("y") is not None:
            t = dict(d["text"])
            t["y"] = _neg(t["y"])
            d["text"] = t
            flipped = True
    elif record_type == "POLY":
        if isinstance(d.get("points"), list):
            pts = []
            for p in d["points"]:
                if isinstance(p, dict) and p.get("y") is not None:
                    p2 = dict(p)
                    p2["y"] = _neg(p2["y"])
                    pts.append(p2)
                else:
                    pts.append(p)
            d["points"] = pts
            flipped = True
    elif record_type == "BEZIER":
        if isinstance(d.get("controls"), list):
            ctrl = list(d["controls"])
            for idx in range(1, len(ctrl), 2):
                ctrl[idx] = _neg(ctrl[idx])
            d["controls"] = ctrl
            flipped = True
    elif record_type == "BUSENTRY":
        if "pointY" in d and d["pointY"] is not None:
            d["pointY"] = _neg(d["pointY"])
            flipped = True
    elif record_type == "BUS":
        if isinstance(d.get("busEntry"), list):
            entries = []
            for e in d["busEntry"]:
                if isinstance(e, dict) and e.get("pointY") is not None:
                    e2 = dict(e)
                    e2["pointY"] = _neg(e2["pointY"])
                    entries.append(e2)
                else:
                    entries.append(e)
            d["busEntry"] = entries
            flipped = True

    if flipped:
        d["yAxisDirection"] = "up"
    return d


@dataclass
class DocBlock:
    doc_type: str
    uuid: str
    head_inner: dict[str, Any]
    lines: list[str]
    meta: dict[str, Any]


def _safe_filename(name: str, fallback: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*]+', "_", (name or "").strip())
    return cleaned or fallback


def _transform_block_lines(
    block: DocBlock,
    flip_y: bool,
    sanitize: bool,
    project_title: str,
) -> list[str]:
    out: list[str] = []
    for raw_line in block.lines:
        if "||" not in raw_line:
            continue
        outer_s, inner_s = raw_line.split("||", 1)
        outer = json.loads(outer_s)
        rec_type = outer.get("type", "")
        has_pipe = inner_s.endswith("|")
        inner_clean = inner_s[:-1] if has_pipe else inner_s
        if not inner_clean or inner_clean == '""':
            out.append(raw_line.rstrip("\r\n"))
            continue

        inner = json.loads(inner_clean)
        modified = False

        if rec_type == "DOCHEAD" and sanitize and isinstance(inner, dict):
            if "user" in inner:
                inner["user"] = {}
                modified = True

        if sanitize and rec_type == "ATTR" and isinstance(inner, dict):
            val = inner.get("value")
            key = str(inner.get("key", ""))
            if isinstance(val, str) and (
                key in ("Title", "Project", "ProjectName")
                or re.search(r"^\S+-\d{6,}[A-Za-z]?-", val)
            ):
                inner["value"] = project_title
                modified = True
            elif isinstance(val, str) and key in ("Author", "Designer", "DrawnBy"):
                inner["value"] = ""
                modified = True

        if flip_y and isinstance(inner, dict) and rec_type != "DOCHEAD":
            new_inner = _flip_sch_atom(rec_type, inner)
            if new_inner is not inner:
                inner = new_inner
                modified = True

        if modified:
            inner_out = json.dumps(inner, ensure_ascii=False, separators=(",", ":"))
            out.append(f"{outer_s}||{inner_out}|")
        else:
            out.append(raw_line.rstrip("\r\n"))
    return out


def unpack_epro2_to_eprj3(
    epro2_path: str | Path,
    output_dir: str | Path,
    project_name: str | None = None,
    sanitize: bool = True,
) -> Path:
    """Unpack a `.epro2` archive into a standalone `.eprj3` directory.

    Returns the path to the generated `<project_name>.eprj3` manifest file.
    """
    src = Path(epro2_path)
    out_root = Path(output_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    proj_name = _safe_filename(project_name or out_root.name or src.stem, "Project")

    with zipfile.ZipFile(src, "r") as zf:
        epru_names = [n for n in zf.namelist() if n.endswith(".epru")]
        if not epru_names:
            raise ValueError(f"{src} 中未找到 .epru 工程日志文档")
        raw = zf.read(epru_names[0]).decode("utf-8", errors="replace")

    blocks: list[DocBlock] = []
    cur_lines: list[str] = []
    cur_head: dict[str, Any] = {}
    cur_meta: dict[str, Any] = {}

    for line in raw.splitlines():
        if not line.strip():
            continue
        if "||" not in line:
            continue
        outer_s, inner_s = line.split("||", 1)
        outer = json.loads(outer_s)
        rec_type = outer.get("type")
        inner_clean = inner_s[:-1] if inner_s.endswith("|") else inner_s
        inner = json.loads(inner_clean) if inner_clean and inner_clean != '""' else {}

        if rec_type == "DOCHEAD":
            if cur_lines:
                blocks.append(
                    DocBlock(
                        doc_type=str(cur_head.get("docType", "")),
                        uuid=str(cur_head.get("uuid", "")),
                        head_inner=cur_head,
                        lines=cur_lines,
                        meta=cur_meta,
                    )
                )
            cur_lines = [line]
            cur_head = inner if isinstance(inner, dict) else {}
            cur_meta = {}
        else:
            cur_lines.append(line)
            if rec_type == "META" and isinstance(inner, dict):
                cur_meta = inner

    if cur_lines:
        blocks.append(
            DocBlock(
                doc_type=str(cur_head.get("docType", "")),
                uuid=str(cur_head.get("uuid", "")),
                head_inner=cur_head,
                lines=cur_lines,
                meta=cur_meta,
            )
        )

    lib_blocks = [b for b in blocks if b.doc_type in ("BLOB", "FONT", "SYMBOL", "FOOTPRINT", "DEVICE")]
    board_blocks = [b for b in blocks if b.doc_type == "BOARD"]
    sch_blocks = [b for b in blocks if b.doc_type == "SCH"]
    sch_page_blocks = [b for b in blocks if b.doc_type == "SCH_PAGE"]
    pcb_blocks = [b for b in blocks if b.doc_type == "PCB"]
    panel_blocks = [b for b in blocks if b.doc_type == "PANEL"]
    config_blocks = [b for b in blocks if b.doc_type == "CONFIG"]

    # Pre-render shared library blocks (with Y-flip only for SYMBOL in schematic files)
    lib_lines_for_sch: list[str] = []
    lib_lines_for_pcb: list[str] = []
    for b in lib_blocks:
        if b.doc_type in ("SYMBOL", "FOOTPRINT", "DEVICE", "BLOB", "FONT"):
            lib_lines_for_sch.extend(
                _transform_block_lines(b, flip_y=(b.doc_type in SCH_FAMILY_DOCS), sanitize=sanitize, project_title=proj_name)
            )
            lib_lines_for_pcb.extend(
                _transform_block_lines(b, flip_y=False, sanitize=sanitize, project_title=proj_name)
            )

    profile_boards: dict[str, Any] = {}
    for b in board_blocks:
        profile_boards[b.uuid] = {
            "uuid": b.uuid,
            "title": b.meta.get("title", "Board1"),
            "zIndex": b.meta.get("zIndex", 1),
        }

    sch_dir_map: dict[str, Path] = {}
    profile_schematics: dict[str, Any] = {}
    for b in sch_blocks:
        sch_title = _safe_filename(b.meta.get("title", "Schematic1"), "Schematic1")
        sdir = out_root / "sch" / sch_title
        sdir.mkdir(parents=True, exist_ok=True)
        sch_dir_map[b.uuid] = sdir
        ecfg_lines = _transform_block_lines(b, flip_y=True, sanitize=sanitize, project_title=proj_name)
        (sdir / f"{sch_title}.ecfg").write_text("\n".join(ecfg_lines) + "\n", encoding="utf-8", newline="\n")
        profile_schematics[b.uuid] = {
            "uuid": b.uuid,
            "name": sch_title,
            "board": b.meta.get("board", ""),
            "source": b.meta.get("source", ""),
            "version": str(b.head_inner.get("version", "")),
            "updateTime": int(b.head_inner.get("updateTime", 0) or 0),
        }

    profile_sheets: dict[str, Any] = {}
    for idx, b in enumerate(sch_page_blocks, start=1):
        sch_uuid = b.meta.get("schematic", "")
        sdir = sch_dir_map.get(sch_uuid) or (out_root / "sch" / "Schematic1")
        sdir.mkdir(parents=True, exist_ok=True)
        page_title = _safe_filename(b.meta.get("title", f"P{idx}"), f"P{idx}")
        page_lines = list(lib_lines_for_sch) + _transform_block_lines(
            b, flip_y=True, sanitize=sanitize, project_title=proj_name
        )
        (sdir / f"{page_title}.esch2").write_text("\n".join(page_lines) + "\n", encoding="utf-8", newline="\n")
        profile_sheets[b.uuid] = {
            "uuid": b.uuid,
            "title": page_title,
            "schematic_uuid": sch_uuid,
            "zIndex": b.meta.get("zIndex", idx),
            "source": b.meta.get("source", ""),
            "version": str(b.head_inner.get("version", "")),
            "updateTime": int(b.head_inner.get("updateTime", 0) or 0),
        }

    profile_pcbs: dict[str, Any] = {}
    if pcb_blocks:
        pcb_dir = out_root / "pcb"
        pcb_dir.mkdir(parents=True, exist_ok=True)
        for idx, b in enumerate(pcb_blocks, start=1):
            pcb_title = _safe_filename(b.meta.get("title", f"PCB{idx}"), f"PCB{idx}")
            pcb_lines = list(lib_lines_for_pcb) + _transform_block_lines(
                b, flip_y=False, sanitize=sanitize, project_title=proj_name
            )
            (pcb_dir / f"{pcb_title}.epcb2").write_text("\n".join(pcb_lines) + "\n", encoding="utf-8", newline="\n")
            profile_pcbs[b.uuid] = {
                "uuid": b.uuid,
                "title": pcb_title,
                "board": b.meta.get("board", ""),
                "parent_uuid": b.meta.get("parent", ""),
                "source": b.meta.get("source", ""),
                "version": str(b.head_inner.get("version", "")),
                "updateTime": int(b.head_inner.get("updateTime", 0) or 0),
            }

    profile_panels: dict[str, Any] = {}
    if panel_blocks:
        panel_dir = out_root / "panel"
        panel_dir.mkdir(parents=True, exist_ok=True)
        for idx, b in enumerate(panel_blocks, start=1):
            panel_title = _safe_filename(b.meta.get("title", f"Panel{idx}"), f"Panel{idx}")
            panel_lines = _transform_block_lines(b, flip_y=False, sanitize=sanitize, project_title=proj_name)
            (panel_dir / f"{panel_title}.epan2").write_text("\n".join(panel_lines) + "\n", encoding="utf-8", newline="\n")
            profile_panels[b.uuid] = {
                "uuid": b.uuid,
                "title": panel_title,
                "zIndex": b.meta.get("zIndex"),
            }

    default_sheet = ""
    if config_blocks:
        default_sheet = str(config_blocks[0].meta.get("defaultSheet", ""))

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    manifest = {
        "name": proj_name,
        "owner_uuid": "",
        "creator_uuid": "",
        "created_at": now_str,
        "updated_at": now_str,
        "modifier_uuid": "",
        "content": "",
        "archive": False,
        "cbb_project": 0,
        "thumb": "",
        "ticket": 1,
        "g_ticket": 1,
        "boards": [],
        "block_symbol_attrs_groups": {},
        "default_sheet": default_sheet,
        "branch_uuid": "",
        "pcb_count": len(profile_pcbs),
        "format": "folder",
        "profile": {
            "boards": profile_boards,
            "schematics": profile_schematics,
            "sheets": profile_sheets,
            "pcbs": profile_pcbs,
            "panels": profile_panels,
            "blockSymbols": {},
            "owner": {"uuid": ""},
            "simSchematics": {},
            "simulations": {},
        },
        "config": {
            "defaultSheet": default_sheet,
            "settings": {},
        },
    }

    manifest_path = out_root / f"{proj_name}.eprj3"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    return manifest_path
