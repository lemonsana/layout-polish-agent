"""M1: PCB silkscreen collision auditor & layout optimizer (v0.1 conflict audit)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from layout_polish.parser.eprj3_loader import PcbModel, SilkscreenItem


def _boxes_overlap(a: tuple[float, float, float, float], b: tuple[float, float, float, float], margin: float = 0.0) -> bool:
    return not (
        a[2] + margin <= b[0]
        or b[2] + margin <= a[0]
        or a[3] + margin <= b[1]
        or b[3] + margin <= a[1]
    )


@dataclass
class SilkscreenAuditReport:
    total_visible: int
    pad_overlaps: list[dict[str, Any]]
    via_overlaps: list[dict[str, Any]]
    silk_overlaps: list[dict[str, Any]]
    non_standard_angles: list[dict[str, Any]]
    undersized_text: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_visible_designators": self.total_visible,
            "pad_overlap_count": len(self.pad_overlaps),
            "via_overlap_count": len(self.via_overlaps),
            "silk_overlap_count": len(self.silk_overlaps),
            "non_standard_angle_count": len(self.non_standard_angles),
            "undersized_text_count": len(self.undersized_text),
            "samples": {
                "pad_overlaps": self.pad_overlaps[:8],
                "via_overlaps": self.via_overlaps[:8],
                "silk_overlaps": self.silk_overlaps[:8],
            },
        }


def audit_silkscreen(
    pcb: PcbModel,
    min_font_size_mil: float = 31.5,  # ~0.8mm JLC recommended readable height
    min_stroke_mil: float = 5.5,      # ~0.14mm JLC recommended silkscreen stroke
) -> SilkscreenAuditReport:
    """Audit visible PCB designator silkscreen items for pad/via/silk collisions and JLC DFM limits."""
    items: list[SilkscreenItem] = [
        c.silkscreen
        for c in pcb.components.values()
        if c.silkscreen is not None and c.silkscreen.visible and c.silkscreen.designator
    ]

    # Precompute pad obstacle boxes per copper side (1=Top -> silk layer 3; 2=Bottom -> silk layer 4; TH -> both)
    pad_boxes: list[tuple[int, bool, str, tuple[float, float, float, float]]] = []
    for comp in pcb.components.values():
        for pad in comp.pads:
            hw = pad.width * 0.5
            hh = pad.height * 0.5
            box = (pad.x - hw, pad.y - hh, pad.x + hw, pad.y + hh)
            pad_boxes.append((pad.layer_id, pad.is_through_hole, f"{comp.designator}.{pad.pad_num}", box))

    via_boxes = [
        (v.via_id, (v.x - v.diameter * 0.5, v.y - v.diameter * 0.5, v.x + v.diameter * 0.5, v.y + v.diameter * 0.5))
        for v in pcb.vias
    ]

    item_boxes = [(it, it.approx_bbox()) for it in items]

    pad_overlaps: list[dict[str, Any]] = []
    via_overlaps: list[dict[str, Any]] = []
    silk_overlaps: list[dict[str, Any]] = []
    non_standard_angles: list[dict[str, Any]] = []
    undersized_text: list[dict[str, Any]] = []

    for it, box in item_boxes:
        side_copper = 1 if it.layer_id == 3 else (2 if it.layer_id == 4 else 1)

        # Pad overlap check
        for p_layer, is_th, pad_label, pbox in pad_boxes:
            if is_th or p_layer == side_copper:
                if _boxes_overlap(box, pbox, margin=2.0):
                    pad_overlaps.append({"designator": it.designator, "pad": pad_label, "layerId": it.layer_id})
                    break

        # Via overlap check
        for vid, vbox in via_boxes:
            if _boxes_overlap(box, vbox, margin=1.0):
                via_overlaps.append({"designator": it.designator, "via": vid, "layerId": it.layer_id})
                break

        # Orientation consistency (prefer 0° or 90° only; flag 180°/270°/arbitrary)
        norm_ang = round(it.angle) % 360
        if norm_ang not in (0, 90):
            non_standard_angles.append({"designator": it.designator, "angle": norm_ang})

        # JLC minimum readable silkscreen check
        if it.font_size < min_font_size_mil or it.stroke_width < min_stroke_mil:
            undersized_text.append(
                {"designator": it.designator, "fontSize_mil": it.font_size, "strokeWidth_mil": it.stroke_width}
            )

    # Silkscreen-to-silkscreen overlap on same silkscreen layer
    for i in range(len(item_boxes)):
        it_a, box_a = item_boxes[i]
        for j in range(i + 1, len(item_boxes)):
            it_b, box_b = item_boxes[j]
            if it_a.layer_id != it_b.layer_id:
                continue
            if _boxes_overlap(box_a, box_b, margin=2.0):
                silk_overlaps.append({"a": it_a.designator, "b": it_b.designator, "layerId": it_a.layer_id})

    return SilkscreenAuditReport(
        total_visible=len(items),
        pad_overlaps=pad_overlaps,
        via_overlaps=via_overlaps,
        silk_overlaps=silk_overlaps,
        non_standard_angles=non_standard_angles,
        undersized_text=undersized_text,
    )
