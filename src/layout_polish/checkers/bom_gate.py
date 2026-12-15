"""BOM gate: a hard pre-tapeout gate, not just a signoff report.

``tapeout-check`` reports inconsistencies; ``bom-gate`` decides whether
the board may proceed (exit code gates CI / release). It reuses
``audit_tapeout()`` for the three-way comparison (G1/G2 designator and
quantity consistency, CPL placement) and layers gate-specific checks
on top:

  - G1 BOM<->PCB designator sets        FAIL (tapeout, DNP-exempted)
  - G2 BOM row quantity vs designators  FAIL (tapeout, DNP-exempted)
  - G3 BOM value vs schematic value     FAIL (R/C/L only)
  - G4 BOM MPN vs schematic part_number FAIL
  - G5 DNP part present in CPL          FAIL
  - G6 PCB part missing from CPL        WARN v1, FAIL under --strict
  - G7 BOM footprint vs sch footprint   WARN

The defining difference from tapeout-check: when no external BOM file
exists, tapeout-check passes on self-consistency (``.epcb2``-exported
table vs itself), but the gate returns UNMEASURED (exit 2) -- self-
consistency proves the PCB agrees with itself, not that the board can
be ordered. ``--require-bom`` upgrades a missing external BOM to FAIL
for CI. Tri-state exit codes follow ADR-014 (PASS=0 / FAIL=1 /
UNMEASURED=2); WARN findings (G6/G7/LCSC) never block unless --strict
promotes G6.

LCSC numbers do not exist inside the project (measured: 0 LCSC attr
keys in all 3 sample schematics), so LCSC is only compared
informationally when the external BOM itself carries the column, and
never fails the gate (one part legitimately has several LCSC numbers).
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from layout_polish.checkers.constraint_sheet import normalize_model
from layout_polish.checkers.schematic import is_dnp_marker, parse_rcl_value, rcl_kind
from layout_polish.checkers.tapeout import (
    EXIT_CODES,
    STATUS_FAIL,
    STATUS_PASS,
    STATUS_UNMEASURED,
    _DES_SPLIT_RE,
    _discover_sidecar_file,
    _load_tabular_rows,
    _pick_col,
    audit_tapeout,
)
from layout_polish.finding_contract import alert_counts, semantic_fields
from layout_polish.parser.eprj3_loader import PcbModel
from layout_polish.parser.esch2_loader import SchematicModel

STATUS_WARN = "WARN"

_BOM_PATTERNS = (r"bom.*\.(csv|tsv|json)$",)
_CPL_PATTERNS = (
    r"(cpl|pick[_-]?and[_-]?place|pickplace|pnp|smt[_-]?pos).*\.(csv|tsv|json)$",
    r"(贴片|坐标).*\.(csv|tsv|json)$",
)
_DES_COLS = ("Designator", "Ref", "Reference", "位号")
_VALUE_COLS = ("Value", "值", "参数")
_MPN_COLS = ("MPN", "Manufacturer Part", "Part Number", "型号")
_FOOTPRINT_COLS = ("Footprint", "封装", "Package")
_LCSC_COLS = ("LCSC", "LCSC Part", "立创编号", "供应商编号")
_DNP_COLS = ("DNP", "Populate", "是否贴片", "贴片")


@dataclass
class BomGateReport:
    project: str
    pcb_title: str
    status: str
    exit_code: int
    first_failure: str | None
    checks: dict[str, dict[str, Any]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    @property
    def findings(self) -> list[dict[str, Any]]:
        """Unified Finding-contract view of non-PASS gate checks."""
        out: list[dict[str, Any]] = []
        for key, check in self.checks.items():
            status = check.get("status")
            if status == STATUS_PASS:
                continue
            rule = {
                STATUS_FAIL: "BOM_GATE_FAIL",
                STATUS_WARN: "BOM_GATE_WARN",
                STATUS_UNMEASURED: "BOM_GATE_UNMEASURED",
            }.get(str(status), "BOM_GATE_UNMEASURED")
            sem = semantic_fields(
                "BOM", rule,
                severity="ERROR" if status == STATUS_FAIL else "WARN",
                evidence={"check": key, "status": status,
                          "reason": check.get("reason", ""), "source": "rules",
                          "details": {k: v for k, v in check.items()
                                      if k not in {"status", "reason"}}},
                location={"pcb_title": self.pcb_title, "check": key},
            )
            out.append({
                "finding_id": f"BOM:{key}:{status}",
                "module": "BOM", "rule": rule, "target_ids": [key],
                "title": f"BOM 门禁 {key} {status}",
                "detail": str(check.get("reason") or f"{key} 状态为 {status}"),
                "severity": sem["severity"], "fixable": False,
                "alert_class": sem["alert_class"], "confidence": sem["confidence"],
                "evidence": sem["evidence"], "location": sem["location"],
                "limitations": sem["limitations"],
                "requires_human_review": sem["requires_human_review"],
            })
        return out

    def to_dict(self) -> dict[str, Any]:
        passed = [k for k, v in self.checks.items() if v.get("status") == STATUS_PASS]
        failed = [k for k, v in self.checks.items() if v.get("status") == STATUS_FAIL]
        unmeasured = [k for k, v in self.checks.items() if v.get("status") == STATUS_UNMEASURED]
        warned = [k for k, v in self.checks.items() if v.get("status") == STATUS_WARN]
        return {
            "ok": self.status == STATUS_PASS,
            "status": self.status,
            "exit_code": self.exit_code,
            "project": self.project,
            "pcb_title": self.pcb_title,
            "first_failure": self.first_failure,
            "summary": {
                "passed": passed,
                "failed": failed,
                "unmeasured": unmeasured,
                "warned": warned,
            },
            "warnings": self.warnings,
            "alert_counts": alert_counts(self.findings),
            "findings": self.findings,
            "checks": self.checks,
        }


@dataclass
class _BomRow:
    row_index: int
    designators: list[str]
    value: str = ""
    mpn: str = ""
    footprint: str = ""
    lcsc: str = ""
    dnp: bool = False


def _resolve_sidecar(
    explicit: str | Path | None, project_dir: Path | None, patterns: tuple[str, ...]
) -> Path | None:
    if explicit is not None:
        return Path(explicit)
    return _discover_sidecar_file(project_dir, patterns)


def _load_bom_rows(path: Path) -> tuple[list[_BomRow], dict[str, str | None]]:
    """Parse an external BOM into rows; returns (rows, column map)."""
    headers, raw_rows = _load_tabular_rows(path)
    cols = {
        "designator": _pick_col(headers, _DES_COLS),
        "value": _pick_col(headers, _VALUE_COLS),
        "mpn": _pick_col(headers, _MPN_COLS),
        "footprint": _pick_col(headers, _FOOTPRINT_COLS),
        "lcsc": _pick_col(headers, _LCSC_COLS),
        "dnp": _pick_col(headers, _DNP_COLS),
    }
    rows: list[_BomRow] = []
    des_col = cols["designator"]
    if des_col is None:
        return rows, cols
    for idx, raw in enumerate(raw_rows, start=1):
        tokens = [t.strip() for t in _DES_SPLIT_RE.split(raw.get(des_col, "")) if t.strip()]
        if not tokens:
            continue
        value = raw.get(cols["value"], "").strip() if cols["value"] else ""
        dnp_cell = raw.get(cols["dnp"], "").strip() if cols["dnp"] else ""
        rows.append(
            _BomRow(
                row_index=idx,
                designators=tokens,
                value=value,
                mpn=raw.get(cols["mpn"], "").strip() if cols["mpn"] else "",
                footprint=raw.get(cols["footprint"], "").strip() if cols["footprint"] else "",
                lcsc=raw.get(cols["lcsc"], "").strip() if cols["lcsc"] else "",
                dnp=is_dnp_marker(value) or is_dnp_marker(dnp_cell)
                or dnp_cell.lower() in {"no", "false", "0", "否", "不贴"},
            )
        )
    return rows, cols


def _load_cpl_designators(path: Path) -> set[str] | None:
    try:
        headers, raw_rows = _load_tabular_rows(path)
    except Exception:
        return None
    des_col = _pick_col(headers, _DES_COLS)
    if des_col is None:
        return None
    return {raw.get(des_col, "").strip() for raw in raw_rows if raw.get(des_col, "").strip()}


def _dnp_designators(
    rows: list[_BomRow], schematic: SchematicModel | None
) -> set[str]:
    """Designators marked DNP in the BOM or by schematic value marker."""
    dnp: set[str] = set()
    for row in rows:
        if row.dnp:
            dnp.update(row.designators)
    if schematic is not None:
        for des, comp in schematic.components.items():
            if is_dnp_marker(comp.value):
                dnp.add(des)
    return dnp


def _gate_bom_consistency(
    tape_bom: dict[str, Any], dnp_des: set[str]
) -> dict[str, Any]:
    """G1/G2 from tapeout's bom_consistency, with DNP rows exempted.

    DNP parts legitimately appear in the BOM without being on the PCB
    (or are omitted from the BOM while present in the layout), and
    their row quantities do not participate in ordering. Duplicated
    designators stay FAIL: that is a BOM data error either way.
    """
    if tape_bom.get("status") != STATUS_FAIL or tape_bom.get("source") != "external_file":
        return dict(tape_bom)
    missing = [d for d in tape_bom.get("missing_in_bom", []) if d not in dnp_des]
    extra = [d for d in tape_bom.get("extra_in_bom", []) if d not in dnp_des]
    dups = list(tape_bom.get("duplicate_in_bom", []))
    qty = [
        q for q in tape_bom.get("quantity_mismatches", [])
        if not set(q.get("designators", [])) <= dnp_des
    ]
    exempted = (
        sorted(set(tape_bom.get("missing_in_bom", [])) & dnp_des)
        + sorted(set(tape_bom.get("extra_in_bom", [])) & dnp_des)
    )
    if not missing and not extra and not dups and not qty and exempted:
        out = dict(tape_bom)
        out.update(
            status=STATUS_PASS,
            missing_in_bom=[],
            extra_in_bom=[],
            quantity_mismatches=[],
            dnp_exempted=sorted(set(exempted)),
        )
        out.pop("reason", None)
        return out
    if not missing and not extra and not dups and not qty:
        # FAIL with no attributed designator/quantity difference cannot be
        # explained away by DNP exemptions: keep the original failure.
        return dict(tape_bom)
    out = dict(tape_bom)
    out.update(
        missing_in_bom=missing,
        extra_in_bom=extra,
        quantity_mismatches=qty,
        dnp_exempted=sorted(set(exempted)),
    )
    return out


def _check_bom_values(
    rows: list[_BomRow],
    schematic: SchematicModel | None,
    dnp_des: set[str],
    cols: dict[str, str | None] | None = None,
) -> dict[str, Any]:
    """G3: BOM nominal value vs schematic value, R/C/L only."""
    if not rows:
        return {"status": STATUS_UNMEASURED, "reason": "外部 BOM 无数据行，无法核对值"}
    if cols is not None and cols.get("value") is None:
        return {"status": STATUS_UNMEASURED, "reason": "BOM 缺少值列（Value/值/参数），无法核对 R/C/L 参数"}
    if schematic is None:
        return {"status": STATUS_UNMEASURED, "reason": "未加载原理图，无法核对 BOM 值"}
    mismatches: list[dict[str, Any]] = []
    unmeasured: list[dict[str, Any]] = []
    compared = 0
    for row in rows:
        if row.dnp:
            continue
        for des in row.designators:
            if des in dnp_des:
                continue
            kind = rcl_kind(des)
            if kind is None:
                continue
            sch_comp = schematic.components.get(des)
            sch_value = (sch_comp.value or "").strip() if sch_comp else ""
            if not row.value and not sch_value:
                # Neither side claims a value (measured: sample inductors
                # carry it only in part_number, e.g. FXL0420-2R2-M).
                # Nothing to verify; not UNMEASURED, or a complete BOM
                # could never PASS.
                continue
            if not row.value or not sch_value:
                unmeasured.append({"designator": des, "bom_value": row.value, "sch_value": sch_value})
                continue
            bom_nominal = parse_rcl_value(kind, row.value)
            sch_nominal = parse_rcl_value(kind, sch_value)
            if bom_nominal is None or sch_nominal is None:
                unmeasured.append({"designator": des, "bom_value": row.value, "sch_value": sch_value})
                continue
            compared += 1
            if not math.isclose(bom_nominal, sch_nominal, rel_tol=1e-6, abs_tol=1e-12):
                mismatches.append(
                    {
                        "designator": des,
                        "bom_value": row.value,
                        "sch_value": sch_value,
                        "bom_nominal": bom_nominal,
                        "sch_nominal": sch_nominal,
                    }
                )
    if mismatches:
        return {
            "status": STATUS_FAIL,
            "compared": compared,
            "mismatches": mismatches[:15],
            "unmeasured_rows": unmeasured[:15],
            "reason": (
                f"BOM 值与原理图不符 {len(mismatches)} 处（如 {mismatches[0]['designator']} "
                f"BOM {mismatches[0]['bom_value']} vs 原理图 {mismatches[0]['sch_value']}）"
            ),
        }
    if unmeasured:
        return {
            "status": STATUS_UNMEASURED,
            "compared": compared,
            "unmeasured_rows": unmeasured[:15],
            "reason": f"{len(unmeasured)} 个 R/C/L 位号的值缺失或不可解析，无法核对",
        }
    return {"status": STATUS_PASS, "compared": compared, "mismatches": []}


def _check_bom_mpn(
    rows: list[_BomRow],
    cols: dict[str, str | None],
    schematic: SchematicModel | None,
    dnp_des: set[str],
) -> dict[str, Any]:
    """G4: BOM manufacturer part number vs schematic part_number."""
    if not rows:
        return {"status": STATUS_UNMEASURED, "reason": "外部 BOM 无数据行，无法核对型号"}
    if cols["mpn"] is None:
        return {"status": STATUS_UNMEASURED, "reason": "BOM 缺少型号列（MPN/Part Number/型号）"}
    if schematic is None:
        return {"status": STATUS_UNMEASURED, "reason": "未加载原理图，无法核对 BOM 型号"}
    mismatches: list[dict[str, Any]] = []
    unmeasured: list[dict[str, Any]] = []
    compared = 0
    for row in rows:
        if row.dnp:
            continue
        for des in row.designators:
            if des in dnp_des:
                continue
            sch_comp = schematic.components.get(des)
            sch_mpn = (sch_comp.part_number or "").strip() if sch_comp else ""
            if not row.mpn and not sch_mpn:
                continue
            if not row.mpn or not sch_mpn:
                unmeasured.append({"designator": des, "bom_mpn": row.mpn, "sch_mpn": sch_mpn})
                continue
            compared += 1
            if normalize_model(row.mpn) != normalize_model(sch_mpn):
                mismatches.append(
                    {"designator": des, "bom_mpn": row.mpn, "sch_mpn": sch_mpn}
                )
    if mismatches:
        return {
            "status": STATUS_FAIL,
            "compared": compared,
            "mismatches": mismatches[:15],
            "unmeasured_rows": unmeasured[:15],
            "reason": (
                f"BOM 型号与原理图不符 {len(mismatches)} 处（如 {mismatches[0]['designator']} "
                f"BOM {mismatches[0]['bom_mpn']} vs 原理图 {mismatches[0]['sch_mpn']}）"
            ),
        }
    if unmeasured:
        return {
            "status": STATUS_UNMEASURED,
            "compared": compared,
            "unmeasured_rows": unmeasured[:15],
            "reason": f"{len(unmeasured)} 个位号的型号缺失，无法核对",
        }
    return {"status": STATUS_PASS, "compared": compared, "mismatches": []}


def _check_dnp_in_cpl(
    dnp_des: set[str], cpl_des: set[str] | None
) -> dict[str, Any]:
    """G5: a DNP part in the CPL would be populated -- hard FAIL."""
    if cpl_des is None:
        return {"status": STATUS_UNMEASURED, "reason": "未发现 CPL 文件，无法核对 DNP 是否会被贴片"}
    hits = sorted(dnp_des & cpl_des)
    if hits:
        return {
            "status": STATUS_FAIL,
            "dnp_in_cpl": hits,
            "reason": f"DNP 器件出现在 CPL 中会被贴片：{', '.join(hits[:5])}",
        }
    return {"status": STATUS_PASS, "dnp_count": len(dnp_des), "dnp_in_cpl": []}


# Mounting holes / test points legitimately absent from CPL.
_CPL_EXEMPT_PREFIX_RE = re.compile(r"^(MH|TP|H)\d", re.IGNORECASE)


def _check_cpl_completeness(
    pcb: PcbModel,
    cpl_des: set[str] | None,
    *,
    strict: bool,
    dnp_des: set[str] | None = None,
) -> dict[str, Any]:
    """G6: PCB parts missing from CPL would not be populated.

    WARN in v1 (test points, mounting holes and hand-soldered parts
    are legitimately absent); --strict promotes unexplained absences
    to FAIL. Confirmed DNP parts (dnp_des) are intentionally unpopulated
    and exempted so G6 does not deadlock against G5 (dnp_in_cpl).
    Likely-intentional absences (MH/TP/H prefix, no pads) are listed
    separately and never fail even under --strict.
    """
    if cpl_des is None:
        return {"status": STATUS_UNMEASURED, "reason": "未发现 CPL 文件，无法核对贴片完整性"}
    dnp_set = dnp_des or set()
    missing: list[str] = []
    likely_intentional: list[str] = []
    dnp_exempted: list[str] = []
    for comp in pcb.components.values():
        des = (comp.designator or "").strip()
        if not des or des in cpl_des:
            continue
        if des in dnp_set:
            dnp_exempted.append(des)
            continue
        if _CPL_EXEMPT_PREFIX_RE.match(des) or not comp.pads:
            likely_intentional.append(des)
        else:
            missing.append(des)
    missing.sort()
    likely_intentional.sort()
    dnp_exempted.sort()
    if not missing and not likely_intentional:
        return {
            "status": STATUS_PASS,
            "missing_from_cpl": [],
            "likely_intentional": [],
            "dnp_exempted": dnp_exempted,
        }
    if strict and missing:
        return {
            "status": STATUS_FAIL,
            "missing_from_cpl": missing,
            "likely_intentional": likely_intentional,
            "dnp_exempted": dnp_exempted,
            "reason": f"{len(missing)} 个 PCB 器件缺失于 CPL 不会被贴片（如 {', '.join(missing[:5])}）",
        }
    return {
        "status": STATUS_WARN,
        "missing_from_cpl": missing,
        "likely_intentional": likely_intentional,
        "dnp_exempted": dnp_exempted,
        "reason": (
            f"{len(missing)} 个 PCB 器件缺失于 CPL（如 {', '.join(missing[:5])}）；"
            f"另有 {len(likely_intentional)} 个疑似故意不贴（安装孔/测试点/无焊盘）"
        ),
    }


def _normalize_footprint(name: str) -> str:
    return re.sub(r"[\s\-_]+", "", (name or "").strip().upper())


def _footprints_agree(bom_fp: str, sch_fp: str) -> bool:
    """Normalized footprint comparison; C0603 vs 0603 agree.

    Vendor spellings differ (0603 / C0603 / CAP-0603), so this is a
    WARN-level heuristic, never a FAIL.
    """
    a, b = _normalize_footprint(bom_fp), _normalize_footprint(sch_fp)
    if not a or not b:
        return True
    if a == b:
        return True
    # One side carries a package-family prefix the other lacks.
    return (a.endswith(b) and a[: -len(b)].isalpha()) or (
        b.endswith(a) and b[: -len(a)].isalpha()
    )


def _check_bom_footprint(
    rows: list[_BomRow],
    cols: dict[str, str | None],
    schematic: SchematicModel | None,
    dnp_des: set[str],
) -> dict[str, Any]:
    """G7: BOM footprint column vs schematic footprint name (WARN)."""
    if cols["footprint"] is None:
        return {"status": STATUS_UNMEASURED, "reason": "BOM 缺少封装列"}
    if schematic is None:
        return {"status": STATUS_UNMEASURED, "reason": "未加载原理图，无法核对封装"}
    mismatches: list[dict[str, Any]] = []
    compared = 0
    for row in rows:
        if row.dnp or not row.footprint:
            continue
        for des in row.designators:
            if des in dnp_des:
                continue
            sch_comp = schematic.components.get(des)
            sch_fp = (sch_comp.footprint_name or "").strip() if sch_comp else ""
            if not sch_fp:
                continue
            compared += 1
            if not _footprints_agree(row.footprint, sch_fp):
                mismatches.append(
                    {"designator": des, "bom_footprint": row.footprint, "sch_footprint": sch_fp}
                )
    if mismatches:
        return {
            "status": STATUS_WARN,
            "compared": compared,
            "mismatches": mismatches[:15],
            "reason": (
                f"BOM 封装与原理图封装名不符 {len(mismatches)} 处（如 {mismatches[0]['designator']} "
                f"BOM {mismatches[0]['bom_footprint']} vs 原理图 {mismatches[0]['sch_footprint']}；"
                "封装命名写法不一，仅警告）"
            ),
        }
    return {"status": STATUS_PASS, "compared": compared, "mismatches": []}


def _lcsc_warnings(rows: list[_BomRow], cols: dict[str, str | None] | None) -> list[str]:
    """Informational only: same MPN carrying several LCSC numbers."""
    cols = cols or {}
    if cols.get("lcsc") is None or cols.get("mpn") is None:
        return []
    by_mpn: dict[str, set[str]] = {}
    for row in rows:
        if row.mpn and row.lcsc:
            by_mpn.setdefault(normalize_model(row.mpn), set()).add(row.lcsc)
    return [
        f"型号 {mpn} 在 BOM 中对应多个 LCSC 编号 {sorted(nums)}（信息性提示，不阻断门禁）"
        for mpn, nums in sorted(by_mpn.items())
        if len(nums) > 1
    ]


def audit_bom_gate(
    pcb: PcbModel,
    schematic: SchematicModel | None,
    *,
    project_name: str,
    project_dir: Path | None = None,
    bom_path: str | Path | None = None,
    cpl_path: str | Path | None = None,
    require_bom: bool = False,
    strict: bool = False,
    cpl_pos_tol_mm: float = 1.5,
    rot_tol_deg: float = 5.0,
) -> BomGateReport:
    """Run the BOM gate (G1-G7) for one board. See module docstring."""
    tape = audit_tapeout(
        pcb,
        schematic,
        project_name=project_name,
        project_dir=project_dir,
        bom_path=bom_path,
        cpl_path=cpl_path,
        cpl_pos_tol_mm=cpl_pos_tol_mm,
        rot_tol_deg=rot_tol_deg,
    )
    checks: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []

    checks["sch_pcb_designators"] = dict(tape.checks["sch_pcb_designators"])
    checks["cpl_placement"] = dict(tape.checks["cpl_placement"])
    tape_bom = tape.checks["bom_consistency"]
    external_bom = tape_bom.get("source") == "external_file"

    bom_file = _resolve_sidecar(bom_path, project_dir, _BOM_PATTERNS)
    cpl_file = _resolve_sidecar(cpl_path, project_dir, _CPL_PATTERNS)
    cpl_des = _load_cpl_designators(cpl_file) if cpl_file and cpl_file.is_file() else None

    rows: list[_BomRow] = []
    cols: dict[str, str | None] = {}
    if external_bom and bom_file is not None and bom_file.is_file():
        try:
            rows, cols = _load_bom_rows(bom_file)
        except Exception:
            rows, cols = [], {}
    dnp_des = _dnp_designators(rows, schematic)

    if not external_bom:
        # No external BOM: tapeout passed/failed on self-consistency.
        # The gate must not PASS on that basis.
        reason = "未发现外部 BOM 文件：自洽核对证明不了能下单，门禁判 UNMEASURED"
        if require_bom:
            checks["bom_consistency"] = {
                "status": STATUS_FAIL,
                "source": tape_bom.get("source"),
                "reason": "未发现外部 BOM 文件（--require-bom 要求必须有外部 BOM）",
            }
        else:
            checks["bom_consistency"] = {
                "status": STATUS_UNMEASURED,
                "source": tape_bom.get("source"),
                "reason": reason,
            }
        for key in ("bom_values", "bom_mpn"):
            checks[key] = {"status": STATUS_UNMEASURED, "reason": reason}
    else:
        checks["bom_consistency"] = _gate_bom_consistency(tape_bom, dnp_des)
        if cols.get("designator") is None and rows == [] and tape_bom.get("status") == STATUS_FAIL:
            # BOM unparseable / no designator column: tapeout already FAILs.
            for key in ("bom_values", "bom_mpn"):
                checks[key] = {"status": STATUS_UNMEASURED, "reason": "BOM 无法解析，见 bom_consistency"}
        else:
            checks["bom_values"] = _check_bom_values(rows, schematic, dnp_des, cols=cols)
            checks["bom_mpn"] = _check_bom_mpn(rows, cols, schematic, dnp_des)
        warnings.extend(_lcsc_warnings(rows, cols))

    checks["dnp_in_cpl"] = _check_dnp_in_cpl(dnp_des, cpl_des)
    checks["cpl_completeness"] = _check_cpl_completeness(pcb, cpl_des, strict=strict, dnp_des=dnp_des)
    if external_bom and rows:
        checks["bom_footprint"] = _check_bom_footprint(rows, cols, schematic, dnp_des)
    else:
        checks["bom_footprint"] = {
            "status": STATUS_UNMEASURED,
            "reason": "无外部 BOM，无法核对封装列",
        }

    for key, check in checks.items():
        if check.get("status") == STATUS_WARN and check.get("reason"):
            warnings.append(f"{key}: {check['reason']}")

    failed = [k for k, v in checks.items() if v.get("status") == STATUS_FAIL]
    # Advisory WARN-level G7 does not drag the gate to UNMEASURED when
    # its input column is absent.
    unmeasured = [
        k for k, v in checks.items()
        if v.get("status") == STATUS_UNMEASURED and k != "bom_footprint"
    ]
    if failed:
        status = STATUS_FAIL
        first_failure = str(checks[failed[0]].get("reason") or f"{failed[0]} 校验失败")
    elif unmeasured:
        status = STATUS_UNMEASURED
        first_failure = None
    else:
        status = STATUS_PASS
        first_failure = None

    return BomGateReport(
        project=project_name,
        pcb_title=pcb.title,
        status=status,
        exit_code=EXIT_CODES[status],
        first_failure=first_failure,
        checks=checks,
        warnings=warnings,
    )
