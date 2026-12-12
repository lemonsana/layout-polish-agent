"""SMT Extended-to-Basic passive cost-saving advisor (read-only).

Matches Extended-library 0402/0603/0805 resistors/MLCCs against the
bundled Basic-Part snapshot catalog (``smt_catalog``) after strict
physical imperial-package verification, and estimates the feeder-fee
saving per replaceable unique group.  Pure/deterministic, zero egress:
no network, no disk writes.  Savings are *suggestions* from a dated
static snapshot -- library class, footprint and pinout must be human
verified before ordering (see catalog provenance in the output).
Conditional matches (precision/voltage/near-value) never count toward
the estimated saving.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from layout_polish.board_select import select_board
from layout_polish.checkers.smt_catalog import (
    CATALOG_PROVENANCE,
    CATALOG_SNAPSHOT_DATE,
    SMT_EXTENDED_FEE_CNY,
    VERIFIED_BASIC_PARTS,
    BasicPassivePart,
)
from layout_polish.checkers.smt_parse import (
    _classify_library,
    _collect_log_meta,
    _detect_passive_category,
    _extract_lcsc_code,
    _extract_voltage_and_tol,
    _fmt_ohms,
    _fmt_pf,
    _is_ignored_non_smt,
    _parse_capacitor_pf,
    _parse_resistor_ohms,
    _verify_imperial_package,
    merge_component_attrs,
)
from layout_polish.parser.eprj3_loader import PcbModel
from layout_polish.parser.esch2_loader import SchematicModel


def _find_basic_match(
    category: str,
    package: str,
    value_num: float,
    voltage_v: float | None,
    tolerance_pct: float | None,
    is_thin_film: bool,
) -> tuple[BasicPassivePart | None, str, str | None]:
    """Return `(matched_part, match_kind, warning_or_none)`."""
    pool = [p for p in VERIFIED_BASIC_PARTS if p.category == category and p.package == package]
    if not pool:
        return None, "NONE", None

    def _rel_diff(a: float, b: float) -> float:
        if a == 0.0 and b == 0.0:
            return 0.0
        denom = max(abs(a), abs(b), 1e-12)
        return abs(a - b) / denom

    exact = [p for p in pool if _rel_diff(p.value_num, value_num) <= 1e-4]
    if exact:
        # Prefer higher voltage rating when multiple exist
        cand = sorted(exact, key=lambda p: (-(p.voltage_v or 0.0), p.tolerance_pct))[0]
        warnings: list[str] = []
        if category == "C" and voltage_v is not None and cand.voltage_v is not None and voltage_v > cand.voltage_v:
            return cand, "VOLTAGE_DOWNGRADE", f"原电容额定电压 {voltage_v:g}V 高于基础库件 {cand.voltage_v:g}V"
        if category == "R" and ((tolerance_pct is not None and tolerance_pct < cand.tolerance_pct) or is_thin_film):
            tol_txt = f"±{tolerance_pct:g}%" if tolerance_pct is not None else "薄膜"
            return (
                cand,
                "PRECISION_REVIEW",
                f"原电阻为 {tol_txt} 精密/薄膜电阻，基础库平替为 ±{cand.tolerance_pct:g}% 厚膜电阻，请确认非精密分压/采样后替换",
            )
        return cand, "EXACT", ("; ".join(warnings) if warnings else None)

    # Check near value within 3% (e.g. 22.1kΩ -> 22kΩ) for optional review only
    nearest = min(pool, key=lambda p: _rel_diff(p.value_num, value_num))
    diff_pct = _rel_diff(nearest.value_num, value_num) * 100.0
    if diff_pct <= 3.0:
        return (
            nearest,
            "NEAR_VALUE",
            f"阻/容值接近但不完全相等（相差 {diff_pct:.2f}%），请确认电路容差允许后再替换为 {nearest.value_label}",
        )
    return None, "NONE", None


@dataclass
class SmtReplacementGroup:
    group_key: str
    category: str
    package: str
    value_label: str
    current_lcsc: str
    current_mpn: str
    current_spec: str
    recommended_basic: BasicPassivePart
    match_kind: str  # "EXACT" | "PRECISION_REVIEW" | "VOLTAGE_DOWNGRADE" | "NEAR_VALUE"
    designators: list[str]
    quantity: int
    savings_cny: int
    warning: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_key": self.group_key,
            "category": self.category,
            "package": self.package,
            "value_label": self.value_label,
            "current_lcsc": self.current_lcsc,
            "current_mpn": self.current_mpn,
            "current_spec": self.current_spec,
            "recommended_basic": self.recommended_basic.to_dict(),
            "match_kind": self.match_kind,
            "designators": list(self.designators),
            "quantity": self.quantity,
            "savings_cny": self.savings_cny,
            "warning": self.warning,
        }


@dataclass
class SmtCostAuditResult:
    pcb_title: str
    total_components: int
    skipped_zero_pad_count: int
    ignored_marks: list[dict[str, str]] = field(default_factory=list)
    package_mismatch_skips: list[dict[str, str]] = field(default_factory=list)
    basic_passive_groups: int = 0
    extended_passive_groups: int = 0
    replaceable_group_count: int = 0
    replaceable_component_count: int = 0
    fee_per_group_cny: int = SMT_EXTENDED_FEE_CNY
    estimated_savings_cny: int = 0
    replaceable_groups: list[SmtReplacementGroup] = field(default_factory=list)
    conditional_groups: list[SmtReplacementGroup] = field(default_factory=list)
    unmatched_extended_passives: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pcb_title": self.pcb_title,
            "total_components": self.total_components,
            "skipped_zero_pad_count": self.skipped_zero_pad_count,
            "ignored_marks": list(self.ignored_marks),
            "package_mismatch_skips": list(self.package_mismatch_skips),
            "basic_passive_groups": self.basic_passive_groups,
            "extended_passive_groups": self.extended_passive_groups,
            "replaceable_group_count": self.replaceable_group_count,
            "replaceable_component_count": self.replaceable_component_count,
            "fee_per_group_cny": self.fee_per_group_cny,
            "catalog_snapshot_date": CATALOG_SNAPSHOT_DATE,
            "catalog_provenance": CATALOG_PROVENANCE,
            "savings_basis": (
                "estimate only: replaceable groups x assumed extended-part "
                "feeder fee from the dated snapshot; conditional groups "
                "excluded; human-verify library class/footprint/pinout"
            ),
            "estimated_savings_cny": self.estimated_savings_cny,
            "estimated_savings_rmb": self.estimated_savings_cny,
            "replaceable_groups": [g.to_dict() for g in self.replaceable_groups],
            "conditional_groups": [g.to_dict() for g in self.conditional_groups],
            "unmatched_extended_passives": list(self.unmatched_extended_passives),
        }


def audit_smt_cost(
    pcb: PcbModel,
    schematic: SchematicModel | None = None,
    *,
    sch_files: list[Path] | None = None,
) -> SmtCostAuditResult:
    """Analyze a `PcbModel` (+ optional `SchematicModel`) for JLCPCB Basic Part passive savings."""
    pcb_dev_attrs, fp_titles = _collect_log_meta(pcb.pcb_path)
    sch_dev_attrs: dict[str, dict[str, Any]] = {}
    for sf in sch_files or []:
        d_map, _ = _collect_log_meta(sf)
        sch_dev_attrs.update(d_map)

    ignored_marks: list[dict[str, str]] = []
    pkg_skips: list[dict[str, str]] = []
    zero_pad_cnt = 0
    basic_keys: set[str] = set()
    ext_keys: set[str] = set()

    exact_buckets: dict[str, dict[str, Any]] = {}
    cond_buckets: dict[str, dict[str, Any]] = {}
    unmatched_buckets: dict[str, dict[str, Any]] = {}

    for comp in sorted(pcb.components.values(), key=lambda c: c.designator or c.comp_id):
        des = comp.designator or comp.comp_id
        sc = schematic.components.get(comp.designator) if schematic else None
        merged_attrs = merge_component_attrs(
            comp,
            pcb_dev_attrs=pcb_dev_attrs,
            sch_dev_attrs=sch_dev_attrs,
            schematic_comp=sc,
        )

        fp_title = fp_titles.get(comp.footprint_uuid, "")
        ignore_reason = _is_ignored_non_smt(comp, merged_attrs, fp_title)
        if ignore_reason is not None:
            if len(comp.pads) == 0:
                zero_pad_cnt += 1
            ignored_marks.append({"designator": des, "reason": ignore_reason})
            continue

        cat = _detect_passive_category(comp, merged_attrs, fp_title)
        if cat is None:
            continue

        lcsc_code = _extract_lcsc_code(merged_attrs)
        lib_cls = _classify_library(merged_attrs, lcsc_code)
        raw_val = str(
            merged_attrs.get("Value")
            or (sc.value if sc else "")
            or merged_attrs.get("LCSC Part Name")
            or merged_attrs.get("Name")
            or ""
        )
        raw_desc = " ".join(
            str(merged_attrs.get(k) or "")
            for k in ("LCSC Part Name", "Description", "Type", "Tolerance", "Voltage Rating")
        )
        val_num = _parse_resistor_ohms(raw_val) if cat == "R" else _parse_capacitor_pf(raw_val)
        if val_num is None:
            val_num = _parse_resistor_ohms(raw_desc) if cat == "R" else _parse_capacitor_pf(raw_desc)
        val_label = (_fmt_ohms(val_num) if cat == "R" else _fmt_pf(val_num)) if val_num is not None else (raw_val or "-")

        sup_fp = str(merged_attrs.get("Supplier Footprint") or (sc.footprint_name if sc else "") or "")
        group_id = lcsc_code or f"{cat}:{fp_title or sup_fp}:{val_label}"

        if lib_cls == "BASIC":
            basic_keys.add(group_id)
            continue
        if lib_cls != "EXTENDED":
            continue

        ext_keys.add(group_id)
        pkg, skip_reason = _verify_imperial_package(comp, fp_title, sup_fp)
        if pkg is None:
            pkg_skips.append({"designator": des, "lcsc_part": lcsc_code, "footprint": fp_title or sup_fp, "reason": skip_reason or "封装不匹配"})
            continue
        if val_num is None:
            unmatched_buckets.setdefault(
                group_id,
                {"lcsc_part": lcsc_code, "package": pkg, "category": cat, "value": raw_val, "designators": [], "reason": "未解析出阻容数值"},
            )["designators"].append(des)
            continue

        volt, tol, is_thin_film = _extract_voltage_and_tol(merged_attrs, raw_desc)
        match_part, match_kind, warn_msg = _find_basic_match(cat, pkg, val_num, volt, tol, is_thin_film)
        mpn = str(merged_attrs.get("Manufacturer Part") or (sc.part_number if sc else "") or "")
        spec = str(merged_attrs.get("LCSC Part Name") or raw_val or val_label)

        if match_part is None:
            unmatched_buckets.setdefault(
                group_id,
                {"lcsc_part": lcsc_code, "package": pkg, "category": cat, "value": val_label, "designators": [], "reason": "基础库暂无同规格收录"},
            )["designators"].append(des)
            continue

        target_map = exact_buckets if match_kind == "EXACT" else cond_buckets
        bucket = target_map.get(group_id)
        if bucket is None:
            bucket = {
                "group_key": group_id,
                "category": cat,
                "package": pkg,
                "value_label": val_label,
                "current_lcsc": lcsc_code or "-",
                "current_mpn": mpn,
                "current_spec": spec,
                "recommended_basic": match_part,
                "match_kind": match_kind,
                "designators": [],
                "warning": warn_msg,
            }
            target_map[group_id] = bucket
        bucket["designators"].append(des)

    replaceable_groups = [
        SmtReplacementGroup(
            **{k: v for k, v in b.items()},
            quantity=len(b["designators"]),
            savings_cny=SMT_EXTENDED_FEE_CNY,
        )
        for b in exact_buckets.values()
    ]
    conditional_groups = [
        SmtReplacementGroup(
            **{k: v for k, v in b.items()},
            quantity=len(b["designators"]),
            savings_cny=0,
        )
        for b in cond_buckets.values()
    ]
    rep_comp_cnt = sum(g.quantity for g in replaceable_groups)
    savings = len(replaceable_groups) * SMT_EXTENDED_FEE_CNY

    return SmtCostAuditResult(
        pcb_title=pcb.title,
        total_components=len(pcb.components),
        skipped_zero_pad_count=zero_pad_cnt,
        ignored_marks=ignored_marks,
        package_mismatch_skips=pkg_skips,
        basic_passive_groups=len(basic_keys),
        extended_passive_groups=len(ext_keys),
        replaceable_group_count=len(replaceable_groups),
        replaceable_component_count=rep_comp_cnt,
        fee_per_group_cny=SMT_EXTENDED_FEE_CNY,
        estimated_savings_cny=savings,
        replaceable_groups=replaceable_groups,
        conditional_groups=conditional_groups,
        unmatched_extended_passives=list(unmatched_buckets.values()),
    )


def analyze_project_smt_cost(
    target: str | Path,
    *,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
) -> dict[str, Any]:
    """Run the SMT Extended-to-Basic analysis on ``.eprj3`` or ``.epcb2``.

    Multi-board projects pair the board with its own schematic sheet;
    an unpaired board is analysed from PCB attributes only and labelled
    via ``schematic_pairing`` (never the merged schematic).
    """
    sel = select_board(target, pcb_index=pcb_index, pcb_title=pcb_title)
    res = audit_smt_cost(sel.pcb, sel.schematic, sch_files=sel.sch_files)
    d = res.to_dict()
    return {
        "ok": True,
        "project": sel.project_name,
        "pcb_count": sel.pcb_count,
        "selected_pcb_index": sel.selected_pcb_index,
        "schematic_pairing": sel.schematic_pairing,
        **d,
        "boards": [d],
    }
