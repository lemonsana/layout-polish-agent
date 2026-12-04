"""M5: Multi-ground (AGND/DGND/PGND) & DCDC return-plane auditor (v0.1 baseline)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from layout_polish.parser.eprj3_loader import PcbModel

GND_CLASS_PATTERNS = {
    "AGND": re.compile(r"^(AGND|GNDA|VSSA|A_GND|ANALOG_GND)$", re.I),
    "DGND": re.compile(r"^(DGND|GNDD|VSSD|D_GND|DIGITAL_GND)$", re.I),
    "PGND": re.compile(r"^(PGND|GNDP|P_GND|POWER_GND)$", re.I),
    "PE": re.compile(r"^(PE|FG|CHASSIS|SHIELD|EARTH|EGND)$", re.I),
    "GND": re.compile(r"^(GND|VSS|0V)$", re.I),
}


@dataclass
class GroundAuditSummary:
    ground_nets: dict[str, list[str]]
    ground_pours_by_layer: dict[int, list[str]]
    bridge_components: list[str]
    warnings: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ground_nets": self.ground_nets,
            "ground_pours_by_layer": self.ground_pours_by_layer,
            "bridge_components": self.bridge_components,
            "warnings": self.warnings,
        }


def check_ground_system(pcb: PcbModel) -> GroundAuditSummary:
    """Identify ground domains (AGND/DGND/PGND/GND), pours, and missing single-point bridges."""
    ground_nets: dict[str, list[str]] = {}
    all_gnd_names: set[str] = set()

    for net in pcb.nets:
        for domain, pat in GND_CLASS_PATTERNS.items():
            if pat.match(net):
                ground_nets.setdefault(domain, []).append(net)
                all_gnd_names.add(net)
                break

    ground_pours_by_layer: dict[int, list[str]] = {}
    for pour in pcb.pours:
        if pour.net_name in all_gnd_names:
            ground_pours_by_layer.setdefault(pour.layer_id, []).append(pour.net_name)

    # Check single-point bridge components connecting two distinct ground domains
    bridge_components: list[str] = []
    connected_pairs: set[tuple[str, str]] = set()
    for comp in pcb.components.values():
        gnd_touched = {p.net_name for p in comp.pads if p.net_name in all_gnd_names}
        if len(gnd_touched) >= 2:
            bridge_components.append(f"{comp.designator}({' <-> '.join(sorted(gnd_touched))})")
            glist = sorted(gnd_touched)
            for i in range(len(glist)):
                for j in range(i + 1, len(glist)):
                    connected_pairs.add((glist[i], glist[j]))

    warnings: list[str] = []
    if len(all_gnd_names) > 1 and not connected_pairs:
        warnings.append(
            f"检测到多个独立地网络 {sorted(all_gnd_names)}，但未发现 0Ω 电阻/磁珠单点汇接器件，可能存在地浮空断路风险。"
        )
    if not ground_pours_by_layer:
        warnings.append("未检测到任何地网络铺铜（POUR），建议在参考层铺设完整 GND 回流平面。")

    return GroundAuditSummary(
        ground_nets=ground_nets,
        ground_pours_by_layer=ground_pours_by_layer,
        bridge_components=bridge_components,
        warnings=warnings,
    )
