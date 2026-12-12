"""Lightweight three-way tapeout signoff checker (`.esch2` / `.epcb2` / BOM / CPL).

Intentionally excludes Gerber/Excellon raster or vector parsing.
Tri-state semantics:
  - PASS (0): all three checks verified and consistent.
  - FAIL (1): deterministic mismatch or placement violation found.
  - UNMEASURED (2): no FAIL, but required external input (e.g. CPL file or `.esch2`) is absent.
"""

from __future__ import annotations

import csv
import json
import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from layout_polish.optimizers.geometry2d import (
    classify_board_polygons,
    decode_outline_polygons,
    pad_world_aabb,
    point_in_polygon,
)
from layout_polish.parser.eprj3_loader import ComponentItem, PcbModel
from layout_polish.parser.esch2_loader import SchematicModel

STATUS_PASS = "PASS"
STATUS_FAIL = "FAIL"
STATUS_UNMEASURED = "UNMEASURED"
EXIT_CODES: dict[str, int] = {
    STATUS_PASS: 0,
    STATUS_FAIL: 1,
    STATUS_UNMEASURED: 2,
}
MIL_TO_MM = 0.0254

_BOM_SKIP_DIRS = {".layout_polish_backups", "__pycache__", ".git"}
_DES_SPLIT_RE = re.compile(r"[\s,;]+")
_UNIT_NUM_RE = re.compile(r"^\s*([+-]?\d+(?:\.\d+)?)\s*(mm|mil)?\s*$", re.I)


@dataclass
class TapeoutCheckReport:
    project: str
    pcb_title: str
    status: str
    exit_code: int
    first_failure: str | None
    checks: dict[str, dict[str, Any]]
    bom_count: int

    def to_dict(self) -> dict[str, Any]:
        passed = [k for k, v in self.checks.items() if v.get("status") == STATUS_PASS]
        failed = [k for k, v in self.checks.items() if v.get("status") == STATUS_FAIL]
        unmeasured = [k for k, v in self.checks.items() if v.get("status") == STATUS_UNMEASURED]
        return {
            "ok": self.status == STATUS_PASS,
            "status": self.status,
            "exit_code": self.exit_code,
            "project": self.project,
            "pcb_title": self.pcb_title,
            "first_failure": self.first_failure,
            "bom_count": self.bom_count,
            "summary": {
                "passed": passed,
                "failed": failed,
                "unmeasured": unmeasured,
            },
            "checks": self.checks,
        }


def export_bom_from_pcb(pcb: PcbModel) -> list[dict[str, Any]]:
    """Derive canonical BOM component entries directly from `.epcb2` `PcbModel`."""
    rows: list[dict[str, Any]] = []
    for comp in sorted(
        pcb.components.values(),
        key=lambda c: ((c.designator or "").strip(), c.comp_id),
    ):
        attrs = comp.attrs or {}
        rows.append(
            {
                "designator": (comp.designator or "").strip(),
                "value": str(attrs.get("Value") or attrs.get("Name") or ""),
                "footprint": str(attrs.get("Footprint") or comp.footprint_uuid or ""),
                "layer_id": comp.layer_id,
                "x_mil": round(comp.x, 3),
                "y_mil": round(comp.y, 3),
                "angle_deg": round(comp.angle % 360.0, 2),
                "pad_count": len(comp.pads),
            }
        )
    return rows


def _read_text_auto(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gbk", "utf-16"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _load_tabular_rows(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    text = _read_text_auto(path)
    if path.suffix.lower() == ".json":
        data = json.loads(text)
        items = data.get("rows") if isinstance(data, dict) else data
        if not isinstance(items, list):
            raise ValueError(f"JSON 文件格式应为列表或含 rows 字段：{path}")
        dict_rows = [{str(k): str(v) for k, v in r.items()} for r in items if isinstance(r, dict)]
        headers = list(dict_rows[0].keys()) if dict_rows else []
        return headers, dict_rows

    delim = "\t" if path.suffix.lower() == ".tsv" else ","
    reader = csv.DictReader(text.splitlines(), delimiter=delim)
    headers = [h.strip() for h in (reader.fieldnames or []) if h is not None]
    rows: list[dict[str, str]] = []
    for row in reader:
        cleaned = {str(k).strip(): str(v).strip() for k, v in row.items() if k is not None and v is not None}
        if any(v for v in cleaned.values()):
            rows.append(cleaned)
    return headers, rows


def _pick_col(headers: list[str], candidates: tuple[str, ...]) -> str | None:
    norm = {re.sub(r"[\s_()（）-]+", "", h.lower()): h for h in headers}
    for cand in candidates:
        key = re.sub(r"[\s_()（）-]+", "", cand.lower())
        if key in norm:
            return norm[key]
    for cand in candidates:
        key = re.sub(r"[\s_()（）-]+", "", cand.lower())
        for hk, orig in norm.items():
            if key in hk:
                return orig
    return None


def _discover_sidecar_file(project_dir: Path | None, patterns: tuple[str, ...]) -> Path | None:
    if project_dir is None or not project_dir.is_dir():
        return None
    hits: list[Path] = []
    for p in sorted(project_dir.rglob("*")):
        if not p.is_file():
            continue
        if any(part in _BOM_SKIP_DIRS for part in p.parts):
            continue
        lname = p.name.lower()
        if any(re.search(pat, lname) for pat in patterns):
            hits.append(p)
    return hits[0] if hits else None


def _pcb_designator_inventory(pcb: PcbModel) -> tuple[set[str], list[str], int]:
    counts: Counter[str] = Counter()
    empty_count = 0
    for comp in pcb.components.values():
        des = (comp.designator or "").strip()
        if not des:
            empty_count += 1
        else:
            counts[des] += 1
    dups = sorted(k for k, v in counts.items() if v > 1)
    return set(counts.keys()), dups, empty_count


def _check_sch_pcb_designators(pcb: PcbModel, schematic: SchematicModel | None) -> dict[str, Any]:
    pcb_des, pcb_dups, empty_count = _pcb_designator_inventory(pcb)
    if pcb_dups or empty_count:
        reason = (
            f"PCB 存在异常位号：重复位号 {pcb_dups[:5]}，空位号 {empty_count} 个"
        )
        return {
            "status": STATUS_FAIL,
            "pcb_count": len(pcb_des),
            "duplicate_pcb_designators": pcb_dups,
            "empty_pcb_designators": empty_count,
            "reason": reason,
        }
    if schematic is None:
        return {
            "status": STATUS_UNMEASURED,
            "pcb_count": len(pcb_des),
            "sch_count": None,
            "reason": "未加载 .esch2 原理图，无法核对原理图与 PCB 位号集合",
        }

    sch_des = {d.strip() for d in schematic.components if d and d.strip()}
    only_sch = sorted(sch_des - pcb_des)
    only_pcb = sorted(pcb_des - sch_des)
    if only_sch or only_pcb:
        parts: list[str] = []
        if only_sch:
            parts.append(f"仅原理图存在 {len(only_sch)} 个（如 {', '.join(only_sch[:5])}）")
        if only_pcb:
            parts.append(f"仅 PCB 存在 {len(only_pcb)} 个（如 {', '.join(only_pcb[:5])}）")
        return {
            "status": STATUS_FAIL,
            "pcb_count": len(pcb_des),
            "sch_count": len(sch_des),
            "only_in_sch": only_sch,
            "only_in_pcb": only_pcb,
            "reason": "原理图与 PCB 器件位号集合不一致：" + "；".join(parts),
        }

    return {
        "status": STATUS_PASS,
        "pcb_count": len(pcb_des),
        "sch_count": len(sch_des),
        "matched_count": len(pcb_des),
        "only_in_sch": [],
        "only_in_pcb": [],
    }


def _check_bom_consistency(
    pcb: PcbModel,
    *,
    project_dir: Path | None,
    bom_path: str | Path | None,
) -> tuple[dict[str, Any], int]:
    exported = export_bom_from_pcb(pcb)
    pcb_des, pcb_dups, empty_count = _pcb_designator_inventory(pcb)

    if bom_path is not None:
        bpath = Path(bom_path)
        if not bpath.is_file():
            return (
                {
                    "status": STATUS_FAIL,
                    "source": "external_file",
                    "bom_file": str(bpath),
                    "reason": f"指定的 BOM 文件不存在：{bpath}",
                },
                len(exported),
            )
    else:
        bpath = _discover_sidecar_file(project_dir, (r"bom.*\.(csv|tsv|json)$",))

    if bpath is None:
        exported_des = [r["designator"] for r in exported if r["designator"]]
        if pcb_dups or empty_count or len(exported_des) != len(pcb.components) or set(exported_des) != pcb_des:
            return (
                {
                    "status": STATUS_FAIL,
                    "source": "epcb2_exported",
                    "pcb_count": len(pcb_des),
                    "exported_count": len(exported_des),
                    "reason": "从 .epcb2 导出的 BOM 位号与 PCB 器件表不一致或存在重复/空位号",
                },
                len(exported),
            )
        return (
            {
                "status": STATUS_PASS,
                "source": "epcb2_exported",
                "pcb_count": len(pcb_des),
                "exported_count": len(exported),
                "matched_count": len(pcb_des),
            },
            len(exported),
        )

    try:
        headers, rows = _load_tabular_rows(bpath)
    except Exception as exc:
        return (
            {
                "status": STATUS_FAIL,
                "source": "external_file",
                "bom_file": str(bpath),
                "reason": f"BOM 文件解析失败：{exc}",
            },
            len(exported),
        )

    des_col = _pick_col(headers, ("Designator", "Ref", "Reference", "位号"))
    if des_col is None:
        return (
            {
                "status": STATUS_FAIL,
                "source": "external_file",
                "bom_file": str(bpath),
                "reason": f"BOM 文件缺少位号列（Designator/Ref/位号）：{headers}",
            },
            len(exported),
        )
    qty_col = _pick_col(headers, ("Quantity", "Qty", "数量"))

    bom_counts: Counter[str] = Counter()
    qty_mismatches: list[dict[str, Any]] = []
    for idx, row in enumerate(rows, start=1):
        raw_des = row.get(des_col, "")
        tokens = [t.strip() for t in _DES_SPLIT_RE.split(raw_des) if t.strip()]
        for tok in tokens:
            bom_counts[tok] += 1
        if qty_col and row.get(qty_col):
            try:
                declared_qty = int(float(row[qty_col]))
            except ValueError:
                qty_mismatches.append({"row": idx, "designators": tokens, "declared": row[qty_col], "actual": len(tokens)})
            else:
                if declared_qty != len(tokens):
                    qty_mismatches.append({"row": idx, "designators": tokens, "declared": declared_qty, "actual": len(tokens)})

    bom_des = set(bom_counts.keys())
    bom_dups = sorted(k for k, v in bom_counts.items() if v > 1)
    missing_in_bom = sorted(pcb_des - bom_des)
    extra_in_bom = sorted(bom_des - pcb_des)

    if missing_in_bom or extra_in_bom or bom_dups or qty_mismatches or len(bom_des) != len(pcb_des):
        reasons: list[str] = []
        if missing_in_bom:
            reasons.append(f"BOM 缺失位号 {len(missing_in_bom)} 个（如 {', '.join(missing_in_bom[:5])}）")
        if extra_in_bom:
            reasons.append(f"BOM 多余位号 {len(extra_in_bom)} 个（如 {', '.join(extra_in_bom[:5])}）")
        if bom_dups:
            reasons.append(f"BOM 重复位号：{', '.join(bom_dups[:5])}")
        if qty_mismatches:
            reasons.append(f"BOM 数量与位号数不符 {len(qty_mismatches)} 行")
        return (
            {
                "status": STATUS_FAIL,
                "source": "external_file",
                "bom_file": str(bpath),
                "pcb_count": len(pcb_des),
                "bom_count": len(bom_des),
                "missing_in_bom": missing_in_bom,
                "extra_in_bom": extra_in_bom,
                "duplicate_in_bom": bom_dups,
                "quantity_mismatches": qty_mismatches[:10],
                "reason": "BOM 与 PCB 不一致：" + "；".join(reasons),
            },
            len(exported),
        )

    return (
        {
            "status": STATUS_PASS,
            "source": "external_file",
            "bom_file": str(bpath),
            "pcb_count": len(pcb_des),
            "bom_count": len(bom_des),
            "matched_count": len(pcb_des),
        },
        len(exported),
    )


def _parse_coord_mil(raw: str, col_header: str) -> float:
    m = _UNIT_NUM_RE.match(raw)
    if not m:
        raise ValueError(f"无法解析坐标值 {raw!r}")
    val = float(m.group(1))
    unit = (m.group(2) or "").lower()
    if not unit and "mil" in col_header.lower():
        unit = "mil"
    if unit == "mil":
        return val
    return val / MIL_TO_MM


def _point_to_box_distance(px: float, py: float, box: tuple[float, float, float, float]) -> float:
    dx = max(box[0] - px, 0.0, px - box[2])
    dy = max(box[1] - py, 0.0, py - box[3])
    return math.hypot(dx, dy)


def _comp_pad_bbox(comp: ComponentItem) -> tuple[float, float, float, float]:
    if not comp.pads:
        return (comp.x, comp.y, comp.x, comp.y)
    boxes = [pad_world_aabb(p) for p in comp.pads]
    return (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )


def _angle_diff_deg(a: float, b: float) -> float:
    d = abs((a - b) % 360.0)
    return min(d, 360.0 - d)


def _parse_layer_id(raw: str) -> int | None:
    s = raw.strip().lower()
    if not s:
        return None
    if s in {"top", "t", "1", "l1", "top_layer", "toplayer", "顶层"}:
        return 1
    if s in {"bottom", "bot", "b", "2", "l2", "bottom_layer", "bottomlayer", "底层"}:
        return 2
    return None


def _check_cpl_placement(
    pcb: PcbModel,
    *,
    project_dir: Path | None,
    cpl_path: str | Path | None,
    cpl_pos_tol_mm: float,
    rot_tol_deg: float,
) -> dict[str, Any]:
    if cpl_path is not None:
        cpath = Path(cpl_path)
        if not cpath.is_file():
            return {
                "status": STATUS_FAIL,
                "cpl_file": str(cpath),
                "reason": f"指定的 CPL 文件不存在：{cpath}",
            }
    else:
        cpath = _discover_sidecar_file(
            project_dir,
            (
                r"(cpl|pick[_-]?and[_-]?place|pickplace|pnp|smt[_-]?pos).*\.(csv|tsv|json)$",
                r"(贴片|坐标).*\.(csv|tsv|json)$",
            ),
        )

    if cpath is None:
        return {
            "status": STATUS_UNMEASURED,
            "cpl_file": None,
            "reason": "未发现 CPL 贴片坐标文件（判为 UNMEASURED，不判 FAIL）",
        }

    try:
        headers, rows = _load_tabular_rows(cpath)
    except Exception as exc:
        return {"status": STATUS_FAIL, "cpl_file": str(cpath), "reason": f"CPL 文件解析失败：{exc}"}

    des_col = _pick_col(headers, ("Designator", "Ref", "Reference", "位号"))
    x_col = _pick_col(headers, ("Mid X", "Center-X", "PosX", "X", "中心点X"))
    y_col = _pick_col(headers, ("Mid Y", "Center-Y", "PosY", "Y", "中心点Y"))
    rot_col = _pick_col(headers, ("Rotation", "Rot", "Angle", "旋转", "角度"))
    layer_col = _pick_col(headers, ("Layer", "Side", "层"))
    missing_cols = [
        name
        for name, col in (("Designator", des_col), ("Mid X", x_col), ("Mid Y", y_col), ("Rotation", rot_col))
        if col is None
    ]
    if missing_cols:
        return {
            "status": STATUS_FAIL,
            "cpl_file": str(cpath),
            "reason": f"CPL 文件缺少必要列：{', '.join(missing_cols)}",
        }
    assert des_col and x_col and y_col and rot_col
    if not rows:
        # Header-only CPL is missing data, not evidence of placement:
        # UNMEASURED, never a vacuous PASS (DEF-BOM-01).
        return {
            "status": STATUS_UNMEASURED,
            "cpl_file": str(cpath),
            "checked_count": 0,
            "reason": "CPL 文件无数据行（仅表头），无法核对贴片坐标，判为 UNMEASURED",
        }

    comp_by_des = {
        (c.designator or "").strip(): c
        for c in pcb.components.values()
        if (c.designator or "").strip()
    }
    outer_polys, cutout_polys = classify_board_polygons(decode_outline_polygons(pcb.board_outline))
    tol_mil = cpl_pos_tol_mm / MIL_TO_MM

    violations: list[dict[str, Any]] = []
    seen_des: set[str] = set()
    for idx, row in enumerate(rows, start=1):
        des = row.get(des_col, "").strip()
        if not des:
            violations.append({"row": idx, "designator": "", "code": "EMPTY_DESIGNATOR", "detail": "CPL 位号为空"})
            continue
        if des in seen_des:
            violations.append({"row": idx, "designator": des, "code": "DUPLICATE_DESIGNATOR", "detail": f"CPL 重复位号 {des}"})
            continue
        seen_des.add(des)

        comp = comp_by_des.get(des)
        if comp is None:
            violations.append({"row": idx, "designator": des, "code": "UNKNOWN_DESIGNATOR", "detail": f"CPL 位号 {des} 在 PCB 中不存在"})
            continue

        try:
            x_mil = _parse_coord_mil(row.get(x_col, ""), x_col)
            y_mil = _parse_coord_mil(row.get(y_col, ""), y_col)
            rot_deg = float(row.get(rot_col, ""))
        except ValueError as exc:
            violations.append({"row": idx, "designator": des, "code": "INVALID_NUMBER", "detail": f"{des} 数值异常：{exc}"})
            continue

        if outer_polys:
            in_outer = any(point_in_polygon(x_mil, y_mil, p) for p in outer_polys)
            in_cutout = any(point_in_polygon(x_mil, y_mil, p) for p in cutout_polys)
            if not in_outer or in_cutout:
                violations.append(
                    {
                        "row": idx,
                        "designator": des,
                        "code": "OUT_OF_BOARD",
                        "detail": f"{des} 坐标 ({x_mil * MIL_TO_MM:.2f}, {y_mil * MIL_TO_MM:.2f})mm 超出板框范围",
                    }
                )
                continue

        pad_box = _comp_pad_bbox(comp)
        dist_mil = _point_to_box_distance(x_mil, y_mil, pad_box)
        if dist_mil > tol_mil:
            violations.append(
                {
                    "row": idx,
                    "designator": des,
                    "code": "PAD_MISMATCH",
                    "detail": f"{des} 坐标距焊盘包络 {dist_mil * MIL_TO_MM:.2f}mm（超过容差 {cpl_pos_tol_mm}mm）",
                }
            )

        rot_diff = _angle_diff_deg(rot_deg, comp.angle)
        if rot_diff > rot_tol_deg:
            violations.append(
                {
                    "row": idx,
                    "designator": des,
                    "code": "ROTATION_MISMATCH",
                    "detail": f"{des} 旋转角 {rot_deg:.1f}° 与 PCB {comp.angle:.1f}° 偏差 {rot_diff:.1f}°（>{rot_tol_deg}°）",
                }
            )

        if layer_col and row.get(layer_col):
            cpl_layer = _parse_layer_id(row[layer_col])
            if cpl_layer is not None and cpl_layer != comp.layer_id:
                violations.append(
                    {
                        "row": idx,
                        "designator": des,
                        "code": "LAYER_MISMATCH",
                        "detail": f"{des} 贴片层 {row[layer_col]} 与 PCB layerId={comp.layer_id} 不一致",
                    }
                )

    if violations:
        return {
            "status": STATUS_FAIL,
            "cpl_file": str(cpath),
            "checked_count": len(rows),
            "violation_count": len(violations),
            "violations": violations[:15],
            "reason": violations[0]["detail"],
        }

    return {
        "status": STATUS_PASS,
        "cpl_file": str(cpath),
        "checked_count": len(rows),
        "violation_count": 0,
    }


def audit_tapeout(
    pcb: PcbModel,
    schematic: SchematicModel | None,
    *,
    project_name: str,
    project_dir: Path | None = None,
    bom_path: str | Path | None = None,
    cpl_path: str | Path | None = None,
    cpl_pos_tol_mm: float = 1.5,
    rot_tol_deg: float = 5.0,
) -> TapeoutCheckReport:
    """Run three-way tapeout signoff (`.esch2`/`.epcb2` designators, BOM, optional CPL)."""
    c1 = _check_sch_pcb_designators(pcb, schematic)
    c2, bom_count = _check_bom_consistency(pcb, project_dir=project_dir, bom_path=bom_path)
    c3 = _check_cpl_placement(
        pcb,
        project_dir=project_dir,
        cpl_path=cpl_path,
        cpl_pos_tol_mm=cpl_pos_tol_mm,
        rot_tol_deg=rot_tol_deg,
    )
    checks = {
        "sch_pcb_designators": c1,
        "bom_consistency": c2,
        "cpl_placement": c3,
    }
    failed_keys = [k for k, v in checks.items() if v["status"] == STATUS_FAIL]
    unmeasured_keys = [k for k, v in checks.items() if v["status"] == STATUS_UNMEASURED]

    if failed_keys:
        overall = STATUS_FAIL
        first_failure = str(checks[failed_keys[0]].get("reason") or f"{failed_keys[0]} 校验失败")
    elif unmeasured_keys:
        overall = STATUS_UNMEASURED
        first_failure = None
    else:
        overall = STATUS_PASS
        first_failure = None

    return TapeoutCheckReport(
        project=project_name,
        pcb_title=pcb.title,
        status=overall,
        exit_code=EXIT_CODES[overall],
        first_failure=first_failure,
        checks=checks,
        bom_count=bom_count,
    )
