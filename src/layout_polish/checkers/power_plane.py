"""M5 sub-engine compatibility facade: power-module, split-plane & domain-mixing auditors.

Refactored into cohesive submodules to comply with the <=400-line module guideline:
  - ``power_plane_models``: ``GroundIssue``, ``PowerModuleReport``, ``SplitPlaneCrossing``, ``DomainMixingIssue``
  - ``power_module_audit``: ``audit_power_modules``
  - ``split_plane_audit``: ``audit_split_plane_crossings``
  - ``domain_mixing_audit``: ``audit_analog_power_mixing``

All legacy import paths from ``layout_polish.checkers.power_plane`` remain 100% compatible.
"""

from __future__ import annotations

from layout_polish.checkers.domain_mixing_audit import audit_analog_power_mixing
from layout_polish.checkers.power_module_audit import (
    _closest_pad_pair,
    _corridor_has_split,
    _nearest_gnd_via,
    _segment_intersects_bbox,
    audit_power_modules,
)
from layout_polish.checkers.power_plane_models import (
    BBox,
    DomainMixingIssue,
    GroundIssue,
    PowerModuleReport,
    SplitPlaneCrossing,
    _comp_pads_bbox,
)
from layout_polish.checkers.split_plane_audit import (
    _classify_signal,
    audit_split_plane_crossings,
)

__all__ = [
    "BBox",
    "GroundIssue",
    "PowerModuleReport",
    "SplitPlaneCrossing",
    "DomainMixingIssue",
    "audit_power_modules",
    "audit_split_plane_crossings",
    "audit_analog_power_mixing",
    "_comp_pads_bbox",
    "_segment_intersects_bbox",
    "_nearest_gnd_via",
    "_closest_pad_pair",
    "_corridor_has_split",
    "_classify_signal",
]
