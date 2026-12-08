"""Shared small helpers used by more than one LayoutPolish module.

This module is the single home for tiny utilities that used to be copied
between modules (HTML escaping, power/GND net detection, 2D grid keys and
segment projection).  It only uses the Python standard library and keeps
``pyproject.toml`` ``dependencies`` empty.  Behaviour is identical to the
former per-module copies; callers keep their old private names as thin
aliases so imports and behaviour do not change.
"""

from __future__ import annotations

import html
import re

__all__ = [
    "POWER_OR_GND_RE",
    "escape_html",
    "is_power_or_gnd_net",
    "pt_key",
    "seg_param",
]

# Power / ground net names: "+3V3", "VCC", "VBUS", "AGND"/"DGND"/"PGND",
# "GND", "VSS", "3V3", "5V0", "12V", ... (case-insensitive, whole name).
POWER_OR_GND_RE = re.compile(
    r"^(?:\+?\d+(?:[._V]\d+)?V\d*|V(?:CC|DD|BUS|IN|OUT|BAT|SYS|REF|REG|ANA|DIG|IO)[A-Z0-9_]*|"
    r"[ADP]?GND\d*|GND_[A-Z0-9]+|PGND|AGND|DGND|SGND|VSS\d*|PE|EARTH|3V3|5V0?|12V|24V|1V8|2V5)$",
    re.I,
)


def escape_html(val: object) -> str:
    """Escape a value for safe inclusion in HTML/SVG text or attributes."""
    return html.escape(str(val), quote=True)


def is_power_or_gnd_net(net_name: str) -> bool:
    """Return True for empty names and for power/ground net names."""
    return not net_name or bool(POWER_OR_GND_RE.match(net_name.strip()))


def pt_key(x: float, y: float, grid: float = 0.5) -> tuple[int, int]:
    """Quantise a 2D point to a spatial-hash grid key."""
    return (round(x / grid), round(y / grid))


def seg_param(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    """Clamped projection parameter of point P onto segment AB (0..1)."""
    dx, dy = bx - ax, by - ay
    l2 = dx * dx + dy * dy
    if l2 <= 1e-12:
        return 0.0
    return max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
