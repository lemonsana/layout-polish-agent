"""M4 protocol constraint profiles + topology metrics + orphan detection.

Profiles are engineering-experience archives, NOT protocol standards:
different versions/rates/PHYs differ, so every profile is labelled
``parameter_source="experience"`` and user profiles override per protocol
without flattening other protocols.  Impedance/delay targets stay None
(UNKNOWN) unless the user supplies stackup data -- geometric length
equality is never presented as electrical-delay equality.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any

MIL_TO_MM = 0.0254


@dataclass(frozen=True)
class DiffProtocolProfile:
    protocol: str
    max_skew_mm: float
    max_coupling_spacing_mm: float
    max_via_count_diff: int = 2
    max_layer_change_diff: int = 2
    max_stub_diff_mm: float = 2.0
    impedance_ohm: float | None = None  # None = UNKNOWN, never assumed
    reference_requirement: str = "adjacent continuous reference plane"
    parameter_source: str = "experience"
    basis: str = "工程经验档案，非协议强制标准；速率/PHY 不同须用户覆盖"

    def validate(self) -> list[str]:
        errors = []
        if not str(self.protocol or "").strip():
            errors.append("protocol is required")
        if self.max_skew_mm <= 0 or self.max_coupling_spacing_mm <= 0:
            errors.append("skew/coupling limits must be > 0")
        if self.max_via_count_diff < 0 or self.max_layer_change_diff < 0:
            errors.append("via/layer diff limits must be >= 0")
        return errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol": self.protocol, "max_skew_mm": self.max_skew_mm,
            "max_coupling_spacing_mm": self.max_coupling_spacing_mm,
            "max_via_count_diff": self.max_via_count_diff,
            "max_layer_change_diff": self.max_layer_change_diff,
            "max_stub_diff_mm": self.max_stub_diff_mm,
            "impedance_ohm": self.impedance_ohm,
            "reference_requirement": self.reference_requirement,
            "parameter_source": self.parameter_source, "basis": self.basis,
        }


_DEFAULTS = {
    "USB_HS": (0.5, 1.2), "USB3": (0.25, 1.0), "HDMI": (0.5, 1.2),
    "MIPI": (0.5, 1.2), "PCIE": (0.5, 1.2), "LVDS": (1.0, 1.2),
    "USB": (2.0, 1.5), "USB_FS": (2.0, 1.5), "ETH": (2.0, 1.5),
    "HIGH_SPEED": (2.0, 1.5), "CAN": (10.0, 2.5), "RS485": (10.0, 2.5),
}
DEFAULT_PROFILES: dict[str, DiffProtocolProfile] = {
    name: DiffProtocolProfile(name, skew, coup) for name, (skew, coup) in _DEFAULTS.items()
}


def resolve_profile(
    protocol: str,
    user_profiles: dict[str, DiffProtocolProfile] | None = None,
) -> DiffProtocolProfile:
    """User profile for this protocol wins; others keep their own archive."""
    proto = str(protocol or "").strip().upper()
    if user_profiles:
        for name, profile in user_profiles.items():
            if name.strip().upper() == proto and not profile.validate():
                return profile
    if proto in DEFAULT_PROFILES:
        return DEFAULT_PROFILES[proto]
    return DiffProtocolProfile(proto or "CUSTOM", 2.0, 1.5)


def net_topology_metrics(pcb: Any, net: str) -> dict[str, Any]:
    """Via count, layer distribution and serpentine evidence for one net."""
    vias = [v for v in pcb.vias if v.net_name == net]
    layer_len: dict[int, float] = {}
    segments = []
    for t in pcb.tracks:
        if t.net_name != net:
            continue
        length = math.hypot(t.x2 - t.x1, t.y2 - t.y1) * MIL_TO_MM
        layer_len[t.layer_id] = layer_len.get(t.layer_id, 0.0) + length
        segments.append(t)
    # Serpentine evidence: direction reversals among near-parallel segments.
    reversals = 0
    dirs = []
    for t in segments:
        dx, dy = t.x2 - t.x1, t.y2 - t.y1
        norm = math.hypot(dx, dy)
        if norm > 0:
            dirs.append((dx / norm, dy / norm))
    # Compare consecutive near-parallel runs, skipping perpendicular
    # connector segments between serpentine folds.
    last_by_axis: dict[str, tuple[float, float]] = {}
    for d in dirs:
        axis = "x" if abs(d[0]) > 0.9 else ("y" if abs(d[1]) > 0.9 else "")
        if not axis:
            continue
        prev = last_by_axis.get(axis)
        if prev is not None and prev[0] * d[0] + prev[1] * d[1] < -0.9:
            reversals += 1
        last_by_axis[axis] = d
    return {
        "via_count": len(vias),
        "layer_lengths_mm": {str(k): round(v, 3) for k, v in sorted(layer_len.items())},
        "layers_used": sorted(layer_len),
        "layer_change_evidence": max(0, len(layer_len) - 1),
        "serpentine_reversals": reversals,
        "serpentine_detected": reversals >= 2,
    }


def topology_asymmetry(
    pos: dict[str, Any], neg: dict[str, Any], profile: DiffProtocolProfile,
    pos_stub_mm: float = 0.0, neg_stub_mm: float = 0.0,
) -> dict[str, Any]:
    """Compare both sides; verdict REVIEW when beyond profile, else PASS."""
    via_diff = abs(pos["via_count"] - neg["via_count"])
    layer_diff = abs(pos["layer_change_evidence"] - neg["layer_change_evidence"])
    stub_diff = abs(pos_stub_mm - neg_stub_mm)
    problems = []
    if via_diff > profile.max_via_count_diff:
        problems.append(f"via_count_diff {via_diff} > {profile.max_via_count_diff}")
    if layer_diff > profile.max_layer_change_diff:
        problems.append(f"layer_change_diff {layer_diff} > {profile.max_layer_change_diff}")
    if stub_diff > profile.max_stub_diff_mm:
        problems.append(f"stub_diff {stub_diff:.2f}mm > {profile.max_stub_diff_mm}mm")
    return {
        "pos": pos, "neg": neg, "via_count_diff": via_diff,
        "layer_change_diff": layer_diff, "stub_diff_mm": round(stub_diff, 3),
        "problems": problems,
        "verdict": "REVIEW" if problems else "PASS",
        "profile": profile.to_dict(),
    }


_ORPHAN_RE = re.compile(
    r"^(?P<base>.+?)(?P<suffix>_P|_N|\+|-)$", re.I)
_STRONG_ORPHAN_RE = re.compile(
    r"(?:_DP|_DM|_DN|DP|DM|CAN_?H|CAN_?L|TX\+|TX-|RX\+|RX-|TD\+|TD-|RD\+|RD-|(?:TX|RX|TD|RD)_[PN])$", re.I)


def find_orphan_diff_nets(nets: list[str], paired: set[str]) -> list[dict[str, str]]:
    """Strongly-named single-sided nets with no partner (REVIEW evidence).

    Only protocol-specific suffixes qualify; a lone ``_P`` is too weak to
    even raise REVIEW.  Name evidence alone never confirms a pair.
    """
    out = []
    for net in nets or []:
        if net in paired or not _STRONG_ORPHAN_RE.search(net or ""):
            continue
        out.append({"net": net, "verdict": "UNKNOWN",
                    "reason": "疑似差分网无伙伴，仅名称证据，需人工确认"})
    return out


# Generic name-only pairs (no protocol-specific naming, no schematic or
# manual confirmation) must not be presented as confirmed differential.
GENERIC_PROTOCOLS = frozenset({"HIGH_SPEED"})


def identification_basis(protocol: str, source: str) -> tuple[str, str]:
    """Return (basis, confidence_level) for a recognised pair."""
    if source == "manual":
        return "user-specified", "high"
    if source not in ("rules",):
        return f"schematic/semantic:{source}", "medium"
    if str(protocol or "").upper() in GENERIC_PROTOCOLS:
        return "name-only-generic", "medium"
    return "name-protocol-specific", "high"
