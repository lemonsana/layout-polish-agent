"""Automated PCB layout optimizers (M1 Silkscreen & M2 Safe 45-degree Chamfer)."""

from layout_polish.optimizers.chamfer import (
    ChamferAction,
    ChamferReport,
    ChamferSkipped,
    chamfer_pcb,
    segment_to_pad_distance,
    segment_to_segment_distance,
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
    "SilkscreenAction",
    "SilkscreenAuditReport",
    "SilkscreenOptimizeReport",
    "SilkscreenSkipped",
    "audit_silkscreen",
    "chamfer_pcb",
    "optimize_silkscreen",
    "segment_to_pad_distance",
    "segment_to_segment_distance",
]
