"""M3 user decoupling constraints + capacitor combination evidence.

Parameter-source discipline: values here come from the user (highest
priority) or from board/schematic attributes.  When the user supplies no
constraint, this module only *reports* the combination (count, values,
total) -- it never invents a vendor requirement or judges pass/fail.
Unknown capacitance values stay unknown (never guessed from bare numbers).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from layout_polish.checkers.constraint_sheet import parse_capacitance_uF
from layout_polish.checkers.copper_index import CopperLayerIndex
from layout_polish.parser.eprj3_loader import ComponentItem, PadWorld, PcbModel


@dataclass(frozen=True)
class DecouplingConstraint:
    """One user-supplied decoupling requirement for an IC / power domain."""

    power_net: str
    ic_designator: str = ""  # "" = whole power domain
    min_cap_count: int | None = None
    min_total_uF: float | None = None
    max_distance_mm: float | None = None
    required_values_uF: tuple[float, ...] = ()  # each must be present (±20%)
    note: str = ""

    def validate(self) -> list[str]:
        errors: list[str] = []
        if not str(self.power_net or "").strip():
            errors.append("power_net is required")
        if self.min_cap_count is not None and self.min_cap_count < 0:
            errors.append("min_cap_count must be >= 0")
        if self.min_total_uF is not None and self.min_total_uF < 0:
            errors.append("min_total_uF must be >= 0")
        if self.max_distance_mm is not None and self.max_distance_mm <= 0:
            errors.append("max_distance_mm must be > 0")
        if any(v <= 0 for v in self.required_values_uF):
            errors.append("required_values_uF must be > 0")
        return errors


def cap_value_uF(comp: ComponentItem, schematic_values: dict[str, str] | None = None) -> float | None:
    """Capacitance from schematic value first, then PCB attrs; None = unknown."""
    if schematic_values:
        v = parse_capacitance_uF(schematic_values.get(comp.designator))
        if v is not None:
            return v
    for key in ("Value", "value", "Capacitance", "capacitance", "Comment"):
        raw = (comp.attrs or {}).get(key)
        if isinstance(raw, dict):
            raw = raw.get("value")
        v = parse_capacitance_uF(str(raw) if raw is not None else None)
        if v is not None:
            return v
    return None


def combination_summary(
    caps: list[tuple[ComponentItem, PadWorld, PadWorld]],
    schematic_values: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Parallel-combination evidence for one power net (report, not verdict)."""
    values: list[float] = []
    unknown = 0
    entries = []
    for comp, _pwr, _gnd in caps:
        v = cap_value_uF(comp, schematic_values)
        entries.append({"designator": comp.designator, "value_uF": v})
        if v is None:
            unknown += 1
        else:
            values.append(v)
    return {
        "cap_count": len(caps),
        "known_value_count": len(values),
        "unknown_value_count": unknown,
        "values_uF": sorted(values),
        "total_known_uF": round(sum(values), 6) if values else None,
        "distinct_values_uF": sorted(set(values)),
        "caps": entries,
        # Identification evidence grade: designator+net only, or +value.
        "identification_basis": "designator+net+value" if values else "designator+net",
    }


def evaluate_user_constraints(
    constraints: list[DecouplingConstraint] | None,
    combinations: dict[str, dict[str, Any]],
    nearest_distance_mm: dict[str, float | None] | None = None,
) -> list[dict[str, Any]]:
    """Judge user constraints; missing evidence -> UNKNOWN, never FAIL.

    Returns one record per constraint with verdict PASS/REVIEW/UNKNOWN.
    A violated *user* constraint is REVIEW (human confirms intent), not a
    deterministic FAIL, because identification remains heuristic.
    """
    out: list[dict[str, Any]] = []
    for c in constraints or []:
        errors = c.validate()
        combo = combinations.get(c.power_net)
        rec: dict[str, Any] = {
            "power_net": c.power_net, "ic_designator": c.ic_designator,
            "parameter_source": "user", "note": c.note,
        }
        if errors:
            rec.update(verdict="UNKNOWN", reason="invalid user constraint: " + "; ".join(errors))
            out.append(rec)
            continue
        if combo is None:
            rec.update(verdict="UNKNOWN", reason="power net not found among audited nets")
            out.append(rec)
            continue
        problems: list[str] = []
        unknown_reasons: list[str] = []
        if c.min_cap_count is not None and combo["cap_count"] < c.min_cap_count:
            problems.append(f"cap_count {combo['cap_count']} < {c.min_cap_count}")
        if c.min_total_uF is not None:
            total = combo["total_known_uF"]
            if total is None:
                unknown_reasons.append("no parseable capacitance values")
            elif total < c.min_total_uF and combo["unknown_value_count"] == 0:
                problems.append(f"total {total}uF < {c.min_total_uF}uF")
            elif total < c.min_total_uF:
                unknown_reasons.append("known total below minimum but some values unknown")
        for req in c.required_values_uF:
            if not any(abs(v - req) <= 0.2 * req for v in combo["values_uF"]):
                if combo["unknown_value_count"]:
                    unknown_reasons.append(f"required {req}uF not seen; some values unknown")
                else:
                    problems.append(f"required value {req}uF missing")
        if c.max_distance_mm is not None:
            dist = (nearest_distance_mm or {}).get(c.power_net)
            if dist is None:
                unknown_reasons.append("nearest-cap distance unavailable")
            elif dist > c.max_distance_mm:
                problems.append(f"nearest cap {dist:.2f}mm > {c.max_distance_mm}mm")
        if problems:
            rec.update(verdict="REVIEW", problems=problems)
        elif unknown_reasons:
            rec.update(verdict="UNKNOWN", reason="; ".join(unknown_reasons))
        else:
            rec.update(verdict="PASS")
        rec["combination"] = combo
        out.append(rec)
    return out


def gnd_pad_directly_on_pour(pcb: PcbModel, gnd_pad: PadWorld) -> bool:
    """True when the GND pad centre sits on same-net filled pour copper.

    Such a pad already connects to the reference plane; reporting
    MISSING_GND_VIA (an auto-fixable rule) would be a false positive that
    could add an unnecessary via.
    """
    if not gnd_pad.net_name:
        return False
    index = CopperLayerIndex(pcb, gnd_pad.layer_id, allowed_nets={gnd_pad.net_name})
    return index.net_at_point(gnd_pad.x, gnd_pad.y) == gnd_pad.net_name
