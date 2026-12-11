"""Per-chip constraint sheets (约束单) for LayoutPolish Agent.

A constraint sheet is a structured extraction of the datasheet requirements
of ONE chip, in the exact form the audit checkers need: decoupling
requirements, power sequencing, pin functions (NC / BOOT / reset polarity /
on-chip self-generated power pins that must never be fed externally), thermal
limits, and recommended layout.  It is NOT a general datasheet knowledge
base: only fields an audit module consumes are stored.

Lineage (say it plainly, do not claim otherwise):
- agent-eda-flow's "datasheet knowledge base" is really constraints: a
  curated 44-device pinout JSON + a deterministic PinMux validator + an SOP
  telling the LLM to read datasheets via a fixed five-station method.  Its
  constraints serve GENERATION (pre-design); these sheets serve AUDIT
  (post-design: datasheet requirement vs the real board).  Two things are
  borrowed from them and credited: (1) the five-station taxonomy below as
  the constraint classification; (2) the live-hydration idea (fetch by LCSC
  number from the EDA client's SYS_LIB, cache it).

Five stations (constraint classification, borrowed from the competitor's
sch-00 SOP, adapted for audit):
  pin_functions         Station 1: Pin Configuration & Functions, incl.
                        on-chip self-generated power pins (must never be
                        fed externally), bootstrap / latch / forbidden pins.
  abs_max               Station 2: Absolute Maximum Ratings.
  recommended_op        Station 3: Recommended Operating Conditions +
                        Electrical Characteristics table.
  typical_application   Station 4: Typical Application + Application Note
                        as the only legal baseline (cap/inductor values,
                        compensation tables).
  layout                Station 5: Layout Guidelines (placement, feedback
                        routing, thermal vias, copper area).

Traceability is mandatory: every constraint cites its datasheet source +
section.  A constraint without a source section fails validation loudly
(see the role_overrides.py precedent) -- never silently drop a citation.

Severity discipline (the multilayer A/B/C discipline):
- Deterministic MUST contradictions -> ERROR (exposed pad not GND, tab
  grounded, catch diode missing, bootstrap cap missing, pin-net mismatch).
- Numeric guidance without a hard minimum -> WARN (AMS1117 output cap
  below 22uF; ME6210 caps below the 10uF test-condition value, worded
  honestly as test-condition, never as a stated minimum).
- Qualitative "as close as possible" layout rules -> measurements only,
  never violations (input-cap-to-VIN distance, FB clearance vs inductor,
  switching-loop bbox area, thermal vias under the exposed pad, tab copper
  area).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

__all__ = [
    "BUNDLED_SHEETS_DIR",
    "ConstraintSheetError",
    "ConstraintSheet",
    "ConstraintSheetStore",
    "STATIONS",
    "CHECK_TYPES",
    "normalize_model",
    "parse_capacitance_uF",
    "parse_inductance_uH",
    "parse_nominal_voltage_v",
]

BUNDLED_SHEETS_DIR = Path(__file__).resolve().parent / "data" / "constraint_sheets"

STATIONS = (
    "pin_functions",
    "abs_max",
    "recommended_op",
    "typical_application",
    "layout",
)

CHECK_TYPES = (
    "reference_only",
    "exposed_pad_gnd",
    "tab_not_grounded",
    "pin_net_match",
    "catch_diode_present",
    "bootstrap_cap_present",
    "cap_value_min",
    "inductor_value_range",
    "input_cap_close",
    "fb_clearance",
    "loop_area",
    "thermal_vias",
    "tab_copper_area",
)

PIN_ROLES = (
    "power_input",
    "power_output",
    "power_ground",
    "switch_node",
    "feedback",
    "enable",
    "bootstrap",
    "compensation",
    "frequency",
    "thermal_pad",
    "thermal_tab",
    "nc",
    "other",
)

# Value-unit parsing: "10uF" -> 10.0, "100nF" -> 0.1, "22µF" -> 22.0,
# "10UF/50V" -> 10.0 (voltage rating ignored), "22uH" -> 22.0.
_CAP_RE = re.compile(
    r"([0-9]*\.?[0-9]+)\s*(p|n|u|µ|μ|m)?\s*F\b", re.IGNORECASE
)
_IND_RE = re.compile(
    r"([0-9]*\.?[0-9]+)\s*(p|n|u|µ|μ|m)?\s*H\b", re.IGNORECASE
)
_VOLT_RE = re.compile(r"([0-9]*\.?[0-9]+)\s*V\b", re.IGNORECASE)


class ConstraintSheetError(ValueError):
    """Raised when a constraint sheet fails validation (fail loudly)."""


def normalize_model(model: str | None) -> str:
    """Normalize a model string for matching: upper, no spaces/underscores."""
    if not model:
        return ""
    return re.sub(r"[\s_]+", "", model.strip().upper())


def parse_capacitance_uF(text: str | None) -> float | None:
    """Parse a capacitance string to microfarads; None when unparseable.

    Bare numbers without a unit are NOT guessed (a bare "10" could be
    10uF, 10nF or 10pF) -- return None so the caller reports "cannot judge"
    instead of inventing a value.
    """
    if not text:
        return None
    m = _CAP_RE.search(text.strip())
    if not m:
        return None
    value = float(m.group(1))
    prefix = (m.group(2) or "u").lower()
    factor = {"p": 1e-6, "n": 1e-3, "u": 1.0, "µ": 1.0, "μ": 1.0, "m": 1e3}[prefix]
    return value * factor


def parse_inductance_uH(text: str | None) -> float | None:
    """Parse an inductance string to microhenries; None when unparseable."""
    if not text:
        return None
    m = _IND_RE.search(text.strip())
    if not m:
        return None
    value = float(m.group(1))
    prefix = (m.group(2) or "u").lower()
    factor = {"p": 1e-6, "n": 1e-3, "u": 1.0, "µ": 1.0, "μ": 1.0, "m": 1e3}[prefix]
    return value * factor


def parse_nominal_voltage_v(text: str | None) -> float | None:
    """Parse a voltage string ("3.3V", "5V") to volts; None when absent."""
    if not text:
        return None
    m = _VOLT_RE.search(text.strip())
    if not m:
        return None
    return float(m.group(1))


@dataclass(frozen=True)
class ConstraintSheet:
    """One chip's constraint sheet, validated at construction."""

    mpn: str
    match_names: tuple[str, ...]
    model_pattern: str | None
    lcsc: str | None
    manufacturer: str
    category: str  # "buck" | "ldo" | ...
    datasheet: dict[str, str]
    pin_maps: tuple[dict, ...]
    thermal_pad: dict | None
    constraints: tuple[dict, ...]
    notes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        self._validate()

    @classmethod
    def from_dict(cls, raw: dict) -> "ConstraintSheet":
        """Construct from a parsed JSON dict (same validation as from_file).

        Used by the onsite pipeline's extract stage: a sheet written by an
        agent from a datasheet passes through exactly this gate, so a sheet
        without citations or with a bad check type is rejected here, loudly,
        before it can ever reach M3/M5.
        """
        if not isinstance(raw, dict):
            raise ConstraintSheetError("sheet is not a JSON object")
        if raw.get("schema_version") != 1:
            raise ConstraintSheetError(
                f"unsupported schema_version {raw.get('schema_version')!r} (want 1)"
            )
        try:
            return cls(
                mpn=raw["mpn"],
                match_names=tuple(raw.get("match_names") or ()),
                model_pattern=raw.get("model_pattern"),
                lcsc=raw.get("lcsc"),
                manufacturer=raw.get("manufacturer", ""),
                category=raw.get("category", ""),
                datasheet=dict(raw.get("datasheet") or {}),
                pin_maps=tuple(raw.get("pin_maps") or ()),
                thermal_pad=raw.get("thermal_pad"),
                constraints=tuple(raw.get("constraints") or ()),
                notes=tuple(raw.get("notes") or ()),
            )
        except KeyError as exc:
            raise ConstraintSheetError(f"missing required field {exc}") from exc

    # -- validation (fail loudly; every constraint must cite a source) ----
    def _validate(self) -> None:
        if not self.mpn or not isinstance(self.mpn, str):
            raise ConstraintSheetError("sheet has no mpn")
        if not self.match_names and not self.model_pattern:
            raise ConstraintSheetError(f"{self.mpn}: needs match_names or model_pattern")
        if self.model_pattern is not None:
            try:
                re.compile(self.model_pattern)
            except re.error as exc:
                raise ConstraintSheetError(
                    f"{self.mpn}: model_pattern does not compile: {exc}"
                ) from exc
        for key in ("title", "revision", "url"):
            if not self.datasheet.get(key):
                raise ConstraintSheetError(f"{self.mpn}: datasheet.{key} missing")
        if not self.pin_maps:
            raise ConstraintSheetError(f"{self.mpn}: no pin_maps")
        for pin_map in self.pin_maps:
            if not pin_map.get("package") or not pin_map.get("pins"):
                raise ConstraintSheetError(f"{self.mpn}: pin_map without package/pins")
            nums = [p.get("num") for p in pin_map["pins"]]
            if len(nums) != len(set(nums)):
                raise ConstraintSheetError(
                    f"{self.mpn}: duplicate pin numbers in {pin_map['package']}"
                )
            for pin in pin_map["pins"]:
                if pin.get("role") not in PIN_ROLES:
                    raise ConstraintSheetError(
                        f"{self.mpn}: pin {pin.get('num')} has unknown role "
                        f"{pin.get('role')!r}"
                    )
        ids: set[str] = set()
        for c in self.constraints:
            cid = c.get("id")
            if not cid:
                raise ConstraintSheetError(f"{self.mpn}: constraint without id")
            if cid in ids:
                raise ConstraintSheetError(f"{self.mpn}: duplicate constraint id {cid}")
            ids.add(cid)
            if c.get("station") not in STATIONS:
                raise ConstraintSheetError(
                    f"{self.mpn} {cid}: unknown station {c.get('station')!r}"
                )
            kind = c.get("kind")
            if kind not in CHECK_TYPES:
                raise ConstraintSheetError(f"{self.mpn} {cid}: unknown kind {kind!r}")
            if not c.get("requirement"):
                raise ConstraintSheetError(f"{self.mpn} {cid}: empty requirement")
            source = c.get("source") or {}
            if not source.get("section"):
                raise ConstraintSheetError(
                    f"{self.mpn} {cid}: missing source section (traceability)"
                )
            check = c.get("check")
            if kind == "reference_only":
                if check is not None:
                    raise ConstraintSheetError(
                        f"{self.mpn} {cid}: reference_only must have check null"
                    )
            else:
                if not isinstance(check, dict) or check.get("type") != kind:
                    raise ConstraintSheetError(
                        f"{self.mpn} {cid}: check.type must equal kind {kind!r}"
                    )
                if kind == "cap_value_min":
                    if check.get("net_role") not in ("input", "output"):
                        raise ConstraintSheetError(
                            f"{self.mpn} {cid}: cap_value_min needs net_role input/output"
                        )
                    if not isinstance(check.get("min_uF"), (int, float)):
                        raise ConstraintSheetError(
                            f"{self.mpn} {cid}: cap_value_min needs numeric min_uF"
                        )
                    if check.get("basis") not in ("requirement", "test_condition"):
                        raise ConstraintSheetError(
                            f"{self.mpn} {cid}: cap_value_min needs basis "
                            "requirement|test_condition"
                        )
                if kind == "inductor_value_range" and not isinstance(
                    check.get("vout_table"), list
                ):
                    raise ConstraintSheetError(
                        f"{self.mpn} {cid}: inductor_value_range needs vout_table"
                    )

    # -- accessors --------------------------------------------------------
    def datasheet_ref(self, constraint: dict) -> str:
        """One-line citation: 'MP1584EN Rev. 1.0, PIN FUNCTIONS — VIN, p.4'."""
        source = constraint.get("source") or {}
        ref = f"{self.mpn} {self.datasheet.get('revision', '')}, {source.get('section', '')}"
        if source.get("pages"):
            ref += f", p.{source['pages']}"
        return ref.strip().rstrip(", ")

    def constraint(self, constraint_id: str) -> dict | None:
        for c in self.constraints:
            if c.get("id") == constraint_id:
                return c
        return None

    def checks_of_kind(self, kind: str) -> list[dict]:
        return [c for c in self.constraints if c.get("kind") == kind]

    def pin_map_for(self, package: str | None) -> dict | None:
        """Return the pin map for a package, or the only map when one exists."""
        if len(self.pin_maps) == 1:
            return self.pin_maps[0]
        if package:
            for pm in self.pin_maps:
                if normalize_model(pm.get("package")) == normalize_model(package):
                    return pm
        return None

    def matches(self, model: str | None) -> bool:
        """True when a model string identifies this chip."""
        norm = normalize_model(model)
        if not norm:
            return False
        if norm in {normalize_model(n) for n in self.match_names}:
            return True
        if self.model_pattern:
            return re.fullmatch(self.model_pattern, norm) is not None
        return False


@dataclass
class ConstraintSheetStore:
    """All bundled (or user-supplied) constraint sheets, by chip."""

    sheets: list[ConstraintSheet] = field(default_factory=list)

    @classmethod
    def load_bundled(cls) -> ConstraintSheetStore:
        """Load every sheet shipped with LayoutPolish (JSON in data/)."""
        return cls.load_dir(BUNDLED_SHEETS_DIR)

    @classmethod
    def load_dir(cls, directory: str | Path) -> ConstraintSheetStore:
        directory = Path(directory)
        if not directory.is_dir():
            raise ConstraintSheetError(f"constraint sheet directory not found: {directory}")
        sheets: list[ConstraintSheet] = []
        for path in sorted(directory.glob("*.json")):
            sheets.append(_load_sheet_file(path))
        return cls(sheets=sheets)

    def get(self, model: str | None) -> ConstraintSheet | None:
        """Return the sheet matching a model string, or None (no constraint)."""
        for sheet in self.sheets:
            if sheet.matches(model):
                return sheet
        return None

    def mpns(self) -> list[str]:
        return [s.mpn for s in self.sheets]

    def validate_all(self) -> list[str]:
        """Re-validate every sheet; returns a list of problems (empty = OK)."""
        problems: list[str] = []
        for sheet in self.sheets:
            try:
                sheet._validate()  # noqa: SLF001 -- re-validation entry point
            except ConstraintSheetError as exc:
                problems.append(str(exc))
        return problems


def _load_sheet_file(path: Path) -> ConstraintSheet:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConstraintSheetError(f"{path}: cannot read sheet: {exc}") from exc
    try:
        return ConstraintSheet.from_dict(raw)
    except ConstraintSheetError as exc:
        raise ConstraintSheetError(f"{path}: {exc}") from exc
