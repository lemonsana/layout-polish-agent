"""Physical stack order and same-ground copper evidence for multilayer M5."""

from __future__ import annotations

import copy
import math
from dataclasses import asdict, dataclass
from typing import Any

from layout_polish.checkers.copper_index import CopperLayerIndex
from layout_polish.checkers.cross_layer import via_span
from layout_polish.checkers.layer_roles import LayerRoleTable
from layout_polish.parser.eprj3_loader import PadWorld, PcbModel, ViaItem


@dataclass(frozen=True)
class ReferenceChoice:
    layer_id: int | None
    candidates: list[int]
    reason: str
    dielectric_mil: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def choose_reference(table: LayerRoleTable, source: int, filled: set[int]) -> ReferenceChoice:
    order = table.declared_copper_layers or []
    if source not in order or len(set(order)) != len(order):
        return ReferenceChoice(None, [], "叠层缺失、重复或未包含走线层")
    pos = order.index(source)
    adjacent = [order[i] for i in (pos - 1, pos + 1) if 0 <= i < len(order)]
    eligible = [
        lid
        for lid in adjacent
        if lid in filled
        and table.role_of(lid)
        in {
            "GROUND_PLANE",
            "GROUND_PLANE_CUT",
            "MIXED_GND_ROUTING",
            "MIXED_POWER_GND",
            "MIXED_SIGNAL_POUR",
        }
    ]
    if not eligible:
        roles = "、".join(f"L{lid}={table.role_of(lid)}" for lid in adjacent)
        return ReferenceChoice(None, [], f"相邻层缺少可用的目标地实铺铜（{roles}）")
    thickness = {e["layer_id"]: e.get("dielectric_mil") for e in table.reference_map.get(source, [])}
    if len(eligible) == 1:
        lid = eligible[0]
        return ReferenceChoice(lid, eligible, "唯一相邻地铜候选", thickness.get(lid))
    distances = [thickness.get(lid) for lid in eligible]
    if any(d is None or not math.isfinite(d) or d <= 0 for d in distances) or distances[0] == distances[1]:
        return ReferenceChoice(None, eligible, "两侧均有地铜，介质等厚或厚度未知，无法唯一选择")
    lid = min(eligible, key=thickness.__getitem__)
    return ReferenceChoice(lid, eligible, "两侧地铜按较薄介质选取几何参考", thickness[lid])


class GroundPlanes:
    """Never mix pour outlines or another ground domain into a module's coverage."""

    def __init__(self, pcb: PcbModel, table: LayerRoleTable, grounds: set[str]) -> None:
        self.table = table
        self.pcb = copy.copy(pcb)
        self.pcb.pours = [p for p in pcb.pours if p.net_name in grounds and p.filled_regions]
        self._indices: dict[str, dict[int, CopperLayerIndex]] = {}

    def indices(self, net: str = "") -> dict[int, CopperLayerIndex]:
        if net not in self._indices:
            layers = {p.layer_id for p in self.pcb.pours if not net or p.net_name == net}
            indices = {lid: CopperLayerIndex(self.pcb, lid, {net} if net else None) for lid in layers}
            self._indices[net] = {lid: idx for lid, idx in indices.items() if idx.regions}
        return self._indices[net]

    def return_vias(
        self,
        pads: list[PadWorld],
        ground: str,
        source: int,
        reference: int,
    ) -> tuple[list[ViaItem], dict[str, Any]]:
        index = self.indices(ground)[reference]
        usable = []
        rejected = {"unknown_span": 0, "wrong_span": 0, "no_fill_contact": 0}
        for via in self.pcb.vias:
            if via.net_name != ground:
                continue
            span = via_span(via, self.table.declared_copper_layers or [])
            if span.span_layers is None or span.span_basis == "unused_inner_layers":
                rejected["unknown_span"] += 1
            elif not {source, reference}.issubset(span.span_layers):
                rejected["wrong_span"] += 1
            elif index.net_at_point(via.x, via.y) != ground:
                rejected["no_fill_contact"] += 1
            else:
                usable.append(via)
        evidence: dict[str, Any] = {"eligible_count": len(usable), "rejected": rejected}
        if usable and pads:
            nearest = min(usable, key=lambda v: min(math.hypot(v.x - p.x, v.y - p.y) for p in pads))
            evidence["nearest_id"] = nearest.via_id
            evidence["span_basis"] = via_span(nearest, self.table.declared_copper_layers or []).span_basis
        return usable, evidence
