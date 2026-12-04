"""M3: IC decoupling capacitor distance & topology auditor (v0.1 spatial check)."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any

from layout_polish.parser.eprj3_loader import ComponentItem, PadWorld, PcbModel

MIL_TO_MM = 0.0254
POWER_NET_RE = re.compile(r"^(\+?3V3|\+?5V|\+?1V8|\+?12V|VCC|VDD|VBUS|AVCC|AVDD|DVDD|VDDA|VREF)", re.I)
GND_NET_RE = re.compile(r"^(GND|AGND|DGND|PGND|VSS|VSSA|SGND)", re.I)


@dataclass
class DecouplingIssue:
    ic_designator: str
    ic_pad_num: str
    power_net: str
    nearest_cap: str | None
    distance_mm: float | None
    issue_type: str  # "MISSING_CAP" | "TOO_FAR" | "OK"

    def to_dict(self) -> dict[str, Any]:
        return {
            "ic": self.ic_designator,
            "pin": self.ic_pad_num,
            "net": self.power_net,
            "nearest_cap": self.nearest_cap,
            "distance_mm": round(self.distance_mm, 2) if self.distance_mm is not None else None,
            "issue": self.issue_type,
        }


def _is_ic(comp: ComponentItem) -> bool:
    return comp.designator.upper().startswith("U") and len(comp.pads) >= 4


def _is_decoupling_cap(comp: ComponentItem) -> tuple[bool, str | None, PadWorld | None]:
    if not comp.designator.upper().startswith("C") or len(comp.pads) != 2:
        return False, None, None
    p0, p1 = comp.pads[0], comp.pads[1]
    if POWER_NET_RE.match(p0.net_name) and GND_NET_RE.match(p1.net_name):
        return True, p0.net_name, p0
    if POWER_NET_RE.match(p1.net_name) and GND_NET_RE.match(p0.net_name):
        return True, p1.net_name, p1
    return False, None, None


def check_decoupling(pcb: PcbModel, max_dist_mm: float = 5.0) -> list[DecouplingIssue]:
    """Check spatial proximity between IC power pins and same-net decoupling capacitors.

    Note: Phase 2 will add BFS copper-graph traversal to detect reversed routing order
    (power -> IC pin -> cap) and daisy-chained decoupling capacitors.
    """
    caps_by_net: dict[str, list[tuple[str, PadWorld]]] = {}
    for comp in pcb.components.values():
        ok, net, pwr_pad = _is_decoupling_cap(comp)
        if ok and net and pwr_pad:
            caps_by_net.setdefault(net, []).append((comp.designator, pwr_pad))

    issues: list[DecouplingIssue] = []
    for comp in pcb.components.values():
        if not _is_ic(comp):
            continue
        for pad in comp.pads:
            if not POWER_NET_RE.match(pad.net_name):
                continue
            cands = caps_by_net.get(pad.net_name, [])
            if not cands:
                issues.append(
                    DecouplingIssue(
                        ic_designator=comp.designator,
                        ic_pad_num=pad.pad_num,
                        power_net=pad.net_name,
                        nearest_cap=None,
                        distance_mm=None,
                        issue_type="MISSING_CAP",
                    )
                )
                continue
            best_cap = None
            best_mm = float("inf")
            for cap_des, cap_pad in cands:
                d_mm = math.hypot(pad.x - cap_pad.x, pad.y - cap_pad.y) * MIL_TO_MM
                if d_mm < best_mm:
                    best_mm = d_mm
                    best_cap = cap_des
            if best_mm > max_dist_mm:
                issues.append(
                    DecouplingIssue(
                        ic_designator=comp.designator,
                        ic_pad_num=pad.pad_num,
                        power_net=pad.net_name,
                        nearest_cap=best_cap,
                        distance_mm=best_mm,
                        issue_type="TOO_FAR",
                    )
                )
    return issues
