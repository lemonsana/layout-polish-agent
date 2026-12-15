"""M5 multi-ground inventory: net classification + bridge device typing.

Different ground names are never automatically an error: AGND/DGND may
need single-point joining, isolation, or chassis bonding depending on
system intent, which geometry cannot decide.  This module only builds
the evidence inventory (which grounds, which bridges, what kind) so the
judgement layer can stay REVIEW/UNKNOWN where intent is missing.
"""

from __future__ import annotations

import re
from typing import Any

from layout_polish.checkers.recognition import is_dnp
from layout_polish.parser.eprj3_loader import ComponentItem, PcbModel

# Unified ground classification (superset of the old GND_CLASS_PATTERNS:
# CHASSIS_GND / EARTH_GND / SGND / GND_1 / AGND2 now classify consistently).
GROUND_CLASS_PATTERNS: dict[str, re.Pattern[str]] = {
    "AGND": re.compile(r"^(AGND|GNDA|VSSA|A_GND|ANALOG_GND)\d*$", re.I),
    "DGND": re.compile(r"^(DGND|GNDD|VSSD|D_GND|DIGITAL_GND)\d*$", re.I),
    "PGND": re.compile(r"^(PGND|GNDP|P_GND|POWER_GND)\d*$", re.I),
    "PE": re.compile(
        r"^(PE|FG|CHASSIS(_GND)?|SHIELD(_GND)?|EARTH(_GND)?|EGND|CHASSIS_GND)$", re.I),
    "ISO": re.compile(r"^(ISO_?GND|GND_?ISO|ISOGND|GND_(PRI|SEC)|PRI_GND|SEC_GND)\d*$", re.I),
    "GND": re.compile(r"^(GND|VSS|SGND|0V)(_\d+|\d+)?$", re.I),
}

_ZERO_OHM_RE = re.compile(r"^(0\s*(Ω|ohm|r)?|0R0*)$", re.I)
_BEAD_RE = re.compile(r"(磁珠|ferrite|bead|BLM|MPZ|GZ2012|FB\d)", re.I)
_NET_TIE_RE = re.compile(r"(net[\s_-]?tie|星点|单点接地)", re.I)
_Y_CAP_RE = re.compile(r"(Y\s*电容|Y-cap|safety\s*cap|安规)", re.I)


def classify_ground_net(net: str) -> str | None:
    """Ground class for a net name, or None when not a recognised ground."""
    base = str(net or "").rsplit("/", 1)[-1].strip()
    for cls, pat in GROUND_CLASS_PATTERNS.items():
        if pat.match(base):
            return cls
    return None


def _blob(comp: ComponentItem) -> str:
    parts = [comp.designator]
    for v in (comp.attrs or {}).values():
        if isinstance(v, dict):
            parts.append(str(v.get("value") or ""))
        elif v is not None:
            parts.append(str(v))
    return " ".join(parts)


def classify_bridge_device(comp: ComponentItem) -> str:
    """Bridge kind: zero_ohm | ferrite_bead | net_tie | y_capacitor |
    dual_ground_device | unknown.  Evidence only; intent stays human."""
    blob = _blob(comp)
    des = comp.designator or ""
    value = ""
    for key in ("Value", "value", "Comment"):
        raw = (comp.attrs or {}).get(key)
        if isinstance(raw, dict):
            raw = raw.get("value")
        if raw:
            value = str(raw).strip()
            break
    if _NET_TIE_RE.search(blob):
        return "net_tie"
    if _BEAD_RE.search(blob) or re.match(r"^(FB|L)\d", des, re.I) and "磁" in blob:
        return "ferrite_bead"
    if _Y_CAP_RE.search(blob):
        return "y_capacitor"
    if re.match(r"^R\d", des, re.I) and _ZERO_OHM_RE.match(value or ""):
        return "zero_ohm"
    if re.match(r"^C\d", des, re.I):
        return "capacitor"
    if len(comp.pads) > 2:
        return "dual_ground_device"
    return "unknown"


def ground_system_inventory(
    pcb: PcbModel,
    ground_nets: dict[str, list[str]],
    bridge_objs_by_pair: dict[tuple[str, str], list[ComponentItem]],
) -> dict[str, Any]:
    """Evidence inventory: grounds, pour layers, bridges with kinds.

    DNP bridges are listed separately and never count as connections.
    Chassis (PE) multi-point bonding is recorded as design-intent-unknown,
    not as a ground-loop violation.
    """
    pour_layers: dict[str, list[int]] = {}
    all_gnd = {n for names in ground_nets.values() for n in names}
    for pour in pcb.pours:
        if pour.net_name in all_gnd:
            pour_layers.setdefault(pour.net_name, [])
            if pour.layer_id not in pour_layers[pour.net_name]:
                pour_layers[pour.net_name].append(pour.layer_id)
    bridges = []
    for (a, b), comps in sorted(bridge_objs_by_pair.items()):
        for comp in comps:
            bridges.append({
                "designator": comp.designator, "nets": [a, b],
                "kind": classify_bridge_device(comp),
                "dnp": bool(is_dnp(comp, None)),
                "chassis_bond": "PE" in {classify_ground_net(a), classify_ground_net(b)},
            })
    active = [b for b in bridges if not b["dnp"]]
    return {
        "ground_classes": {cls: sorted(names) for cls, names in sorted(ground_nets.items())},
        "pour_layers_by_net": {k: sorted(v) for k, v in sorted(pour_layers.items())},
        "bridges": bridges,
        "active_bridge_count": len(active),
        "dnp_bridge_count": len(bridges) - len(active),
        "connection_style": (
            "none" if not active else
            "single_point" if len(active) == 1 else "multi_point"
        ),
        "intent": "UNKNOWN",  # joining/isolation/bonding intent is human-owned
    }
