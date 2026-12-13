"""Shared dataclasses and geometry helpers for M5 power/ground plane checkers."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from layout_polish.optimizers.geometry2d import pad_world_aabb
from layout_polish.parser.eprj3_loader import ComponentItem

BBox = tuple[float, float, float, float]


@dataclass
class GroundIssue:
    code: str
    severity: str  # "ERROR" | "WARN"
    category: str  # "POWER_PLANE" | "SPLIT_CROSSING" | "MULTI_GROUND" | "DOMAIN_MIXING" | "DATASHEET"
    title: str
    detail: str
    recommendation: str
    x_mil: float | None = None
    y_mil: float | None = None
    layer_id: int | None = None
    net_name: str = ""
    designator: str = ""
    # Datasheet-constraint provenance (DS_* findings only; "" otherwise).
    constraint_id: str = ""
    datasheet_ref: str = ""
    # Schema v2 (DS_* only; "" otherwise -- see constraint_sheet.py).
    constraint_type: str = ""
    fix_permission: str = ""
    # Alert semantics (P0-7; Batch B generalizes): "D" = insufficient
    # information / intent unknown, never a deterministic violation.
    alert_class: str = ""
    requires_human_review: bool = False
    # "finding" = canonical detail; "summary_only" = audit-text mirror of a
    # structured split/domain item and must not become another Finding.
    finding_source: str = "finding"
    # Structured return-loop attribution (P1-6): titles are display-only.
    half: str = ""  # "input" | "output" | "both" | ""
    related_caps: list[str] = field(default_factory=list)
    related_designators: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "code": self.code,
            "severity": self.severity,
            "category": self.category,
            "title": self.title,
            "detail": self.detail,
            "recommendation": self.recommendation,
        }
        if self.x_mil is not None and self.y_mil is not None:
            out["x_mil"] = round(self.x_mil, 2)
            out["y_mil"] = round(self.y_mil, 2)
        if self.layer_id is not None:
            out["layerId"] = self.layer_id
        if self.net_name:
            out["net"] = self.net_name
        if self.designator:
            out["designator"] = self.designator
        if self.constraint_id:
            out["constraint_id"] = self.constraint_id
        if self.datasheet_ref:
            out["datasheet_ref"] = self.datasheet_ref
        if self.constraint_type:
            out["constraint_type"] = self.constraint_type
        if self.fix_permission:
            out["fix_permission"] = self.fix_permission
        if self.alert_class:
            out["alert_class"] = self.alert_class
        if self.requires_human_review:
            out["requires_human_review"] = True
        out["finding_source"] = self.finding_source
        if self.half:
            out["half"] = self.half
        if self.related_caps:
            out["related_caps"] = list(self.related_caps)
        if self.related_designators:
            out["related_designators"] = list(self.related_designators)
        return out


@dataclass
class PowerModuleReport:
    designator: str
    model: str
    module_type: str
    topology: str
    layer_id: int
    ref_layer_id: int | None
    bbox_mil: list[float]
    inductor: str | None
    catch_diode: str | None
    sw_net: str
    vin_net: str
    vout_net: str
    gnd_net: str
    input_caps: list[str]
    output_caps: list[str]
    ic_gnd_coverage_pct: float | None
    inductor_gnd_coverage_pct: float | None
    thermal_pad_gnd_coverage_pct: float | None
    ic_gnd_via_mm: float | None
    ic_gnd_vias_nearby: int
    cap_gnd_via_max_mm: float | None
    input_to_ic_gnd_mm: float | None
    ic_to_output_gnd_mm: float | None
    return_path_continuous: bool | None
    ref_layer_intruding_nets: list[str]
    status: str  # "OK" | "WARN" | "ERROR"
    issues: list[GroundIssue] = field(default_factory=list)
    # Datasheet-constraint sheet applied to this module (None = no sheet).
    constraint_sheet_mpn: str | None = None
    datasheet_measurements: list[dict[str, Any]] = field(default_factory=list)
    # M5 return-risk assessment (Phase 4 item 1): the A/B/C verdict dict,
    # or None when the board is not a known multilayer board (2-layer
    # boards keep byte-identical output). Stored as a plain dict so this
    # models module does not import the assessment module.
    return_risk: dict[str, Any] | None = None
    reference_evidence: dict[str, Any] = field(default_factory=dict)
    via_evidence: dict[str, Any] = field(default_factory=dict)

    @property
    def coverage_label(self) -> str:
        return "未测量" if self.ic_gnd_coverage_pct is None else f"{self.ic_gnd_coverage_pct:.1f}%"

    @property
    def return_label(self) -> str:
        if self.return_path_continuous is None or (self.return_risk or {}).get("verdict") == "C":
            return "未判定"
        return "走廊连续" if self.return_path_continuous else "走廊分割或地网不一致"

    @property
    def reference_label(self) -> str:
        ref = f"L{self.ref_layer_id}" if self.ref_layer_id is not None else "未判定"
        reason = self.reference_evidence.get("reason")
        return f"{ref}（{reason}）" if reason else ref

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "designator": self.designator,
            "model": self.model,
            "module_type": self.module_type,
            "topology": self.topology,
            "layerId": self.layer_id,
            "ref_layerId": self.ref_layer_id,
            "bbox_mil": [round(v, 2) for v in self.bbox_mil],
            "inductor": self.inductor,
            "catch_diode": self.catch_diode,
            "sw_net": self.sw_net,
            "vin_net": self.vin_net,
            "vout_net": self.vout_net,
            "gnd_net": self.gnd_net,
            "input_caps": list(self.input_caps),
            "output_caps": list(self.output_caps),
            "ic_gnd_coverage_pct": round(self.ic_gnd_coverage_pct, 1) if self.ic_gnd_coverage_pct is not None else None,
            "inductor_gnd_coverage_pct": (
                round(self.inductor_gnd_coverage_pct, 1)
                if self.inductor_gnd_coverage_pct is not None
                else None
            ),
            "thermal_pad_gnd_coverage_pct": (
                round(self.thermal_pad_gnd_coverage_pct, 1)
                if self.thermal_pad_gnd_coverage_pct is not None
                else None
            ),
            "ic_gnd_via_mm": round(self.ic_gnd_via_mm, 2) if self.ic_gnd_via_mm is not None else None,
            "ic_gnd_vias_nearby": self.ic_gnd_vias_nearby,
            "cap_gnd_via_max_mm": round(self.cap_gnd_via_max_mm, 2) if self.cap_gnd_via_max_mm is not None else None,
            "input_to_ic_gnd_mm": round(self.input_to_ic_gnd_mm, 2) if self.input_to_ic_gnd_mm is not None else None,
            "ic_to_output_gnd_mm": round(self.ic_to_output_gnd_mm, 2) if self.ic_to_output_gnd_mm is not None else None,
            "return_path_continuous": self.return_path_continuous,
            "ref_layer_intruding_nets": list(self.ref_layer_intruding_nets),
            "status": self.status,
            "issues": [i.to_dict() for i in self.issues],
        }
        # Only present when a constraint sheet was applied, so boards without
        # a matching sheet serialize byte-identically to before.
        if self.constraint_sheet_mpn is not None:
            out["constraint_sheet_mpn"] = self.constraint_sheet_mpn
        if self.datasheet_measurements:
            out["datasheet_measurements"] = list(self.datasheet_measurements)
        # Only present on known multilayer boards (return-risk assessment
        # attached); 2-layer boards serialize byte-identically to before.
        if self.return_risk is not None:
            out["return_risk"] = dict(self.return_risk)
        if self.reference_evidence:
            out["reference_evidence"] = self.reference_evidence
            out["via_evidence"] = self.via_evidence
        return out


@dataclass
class SplitPlaneCrossing:
    kind: str  # "CROSS_GROUND_DOMAIN" | "REF_PLANE_SLOT_CROSSING" | "SW_NODE_SPLIT_CROSSING"
    severity: str  # "ERROR" | "WARN"
    net_name: str
    signal_class: str  # "HIGH_SPEED" | "SWITCHING" | "ANALOG" | "CLOCK" | "GENERAL"
    layer_id: int
    ref_layer_id: int
    x_mil: float
    y_mil: float
    entry_x_mil: float
    entry_y_mil: float
    exit_x_mil: float
    exit_y_mil: float
    gap_mm: float
    from_ground: str
    to_ground: str
    line_id: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "severity": self.severity,
            "net": self.net_name,
            "signal_class": self.signal_class,
            "layerId": self.layer_id,
            "ref_layerId": self.ref_layer_id,
            "x_mil": round(self.x_mil, 2),
            "y_mil": round(self.y_mil, 2),
            "entry_x_mil": round(self.entry_x_mil, 2),
            "entry_y_mil": round(self.entry_y_mil, 2),
            "exit_x_mil": round(self.exit_x_mil, 2),
            "exit_y_mil": round(self.exit_y_mil, 2),
            "gap_mm": round(self.gap_mm, 2),
            "from_ground": self.from_ground,
            "to_ground": self.to_ground,
            "line_id": self.line_id,
            "detail": self.detail,
        }


@dataclass
class DomainMixingIssue:
    kind: str  # "UNIFIED_GND_ANALOG_POWER_MIX" | "DOMAIN_ZONE_OVERLAP"
    severity: str
    analog_item: str
    analog_kind: str  # "COMPONENT" | "TRACK" | "ZONE"
    power_item: str
    power_module: str
    distance_mm: float
    x_mil: float
    y_mil: float
    power_x_mil: float
    power_y_mil: float
    detail: str
    recommendation: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "severity": self.severity,
            "analog_item": self.analog_item,
            "analog_kind": self.analog_kind,
            "power_item": self.power_item,
            "power_module": self.power_module,
            "distance_mm": round(self.distance_mm, 2),
            "x_mil": round(self.x_mil, 2),
            "y_mil": round(self.y_mil, 2),
            "power_x_mil": round(self.power_x_mil, 2),
            "power_y_mil": round(self.power_y_mil, 2),
            "detail": self.detail,
            "recommendation": self.recommendation,
        }


def _comp_pads_bbox(comp: ComponentItem) -> BBox:
    if not comp.pads:
        return (comp.x - 20.0, comp.y - 20.0, comp.x + 20.0, comp.y + 20.0)
    boxes = [pad_world_aabb(p) for p in comp.pads]
    return (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )
