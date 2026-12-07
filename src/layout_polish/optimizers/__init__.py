"""Automated PCB layout optimizers (M1 Silkscreen & M2 Safe 45-degree Chamfer)."""

from layout_polish.optimizers.chamfer import (
    ChamferAction,
    ChamferReport,
    ChamferSkipped,
    chamfer_pcb,
    segment_to_pad_distance,
    segment_to_segment_distance,
)
from layout_polish.optimizers.gnd_vias import (
    GndViaReport,
    PlacedGndVia,
    SkippedGndVia,
    place_gnd_vias,
)
from layout_polish.optimizers.pin_labels import (
    PinLabelReport,
    PlacedPinLabel,
    SkippedPinLabel,
    generate_pin_labels,
)
from layout_polish.optimizers.silkscreen import (
    SilkscreenAction,
    SilkscreenAuditReport,
    SilkscreenOptimizeReport,
    SilkscreenSkipped,
    audit_silkscreen,
    optimize_silkscreen,
)

__all__ = [
    "ChamferAction",
    "ChamferReport",
    "ChamferSkipped",
    "GndViaReport",
    "PinLabelReport",
    "PlacedGndVia",
    "PlacedPinLabel",
    "SilkscreenAction",
    "SilkscreenAuditReport",
    "SilkscreenOptimizeReport",
    "SilkscreenSkipped",
    "SkippedGndVia",
    "SkippedPinLabel",
    "audit_silkscreen",
    "chamfer_pcb",
    "generate_pin_labels",
    "optimize_silkscreen",
    "place_gnd_vias",
    "segment_to_pad_distance",
    "segment_to_segment_distance",
]
