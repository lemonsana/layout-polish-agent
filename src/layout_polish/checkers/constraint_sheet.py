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

Schema v2 (see CONSTRAINT-SYSTEM-GAPS.md for the v1 -> v2 migration):
every constraint also carries
- ``provenance`` A/B/C: A = datasheet-verbatim, B = derived from several
  datasheet conditions, C = AI engineering experience.  A and B are never
  mixed, and C is NEVER presented as a datasheet requirement (a C
  constraint may not carry ``original_evidence`` and may not be
  MANDATORY);
- ``original_evidence``: the verbatim datasheet quote grounding an A
  constraint (required for A, forbidden for C);
- ``constraint_type`` MANDATORY / RECOMMENDED / ADVISORY;
- ``verification_capability``: ``pcb_2d`` (checkable from 2D board data),
  ``needs_simulation`` (temperature rise, ripple, EMI -- simulation),
  ``needs_measurement`` (bench measurement), ``not_verifiable`` (board
  files carry no such data, e.g. net voltages / load currents);
- ``confidence`` high / medium / low;
- ``user_confirmed``: a human has confirmed this constraint;
- ``fix_permission`` DETECT_ONLY / SUGGEST_FIX / AUTO_FIX_ALLOWED
  (default DETECT_ONLY; DS findings stay advice-only regardless -- no
  fixer exists for power/ground/return/high-speed changes);
- ``enabled``: a disabled constraint is validated but never checked;
- ``related_components`` / ``related_nets``: board-level relations, when
  known (empty when unknown -- never guessed).
Page numbers are enforced where available: ``source.pages`` is required
unless the sheet honestly records ``"no_page": true`` with a section
saying the document was searched and the item is absent.

v1 sheets still load: ``from_dict`` migrates them with honest defaults
(provenance A -- v1 requirements are verbatim datasheet excerpts;
constraint_type derived from kind/basis; everything else defaulted).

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
- Unverifiable from 2D PCB data -> NEEDS_SIMULATION / NEEDS_MEASUREMENT,
  never a violation and never CANNOT_JUDGE: a requirement whose
  ``verification_capability`` says so is reported with that verdict
  instead of being checked against the board.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

__all__ = [
    "BUNDLED_SHEETS_DIR",
    "SCHEMA_VERSION",
    "PROVENANCE",
    "CONSTRAINT_TYPES",
    "VERIFICATION_CAPABILITIES",
    "CONFIDENCE_LEVELS",
    "FIX_PERMISSIONS",
    "ConstraintSheetError",
    "ConstraintSheet",
    "ConstraintSheetStore",
    "STATIONS",
    "CHECK_TYPES",
    "find_version_conflict",
    "assess_constraint_coverage",
    "migrate_v1_dict",
    "normalize_model",
    "parse_capacitance_uF",
    "parse_inductance_uH",
    "parse_nominal_voltage_v",
]

BUNDLED_SHEETS_DIR = Path(__file__).resolve().parent / "data" / "constraint_sheets"

SCHEMA_VERSION = 2
SCHEMA_VERSIONS_SUPPORTED = (1, 2)

PROVENANCE = ("A", "B", "C")
CONSTRAINT_TYPES = ("MANDATORY", "RECOMMENDED", "ADVISORY")
VERIFICATION_CAPABILITIES = (
    "pcb_2d",
    "needs_simulation",
    "needs_measurement",
    "not_verifiable",
)
CONFIDENCE_LEVELS = ("high", "medium", "low")
FIX_PERMISSIONS = ("DETECT_ONLY", "SUGGEST_FIX", "AUTO_FIX_ALLOWED")


class ConstraintSheetError(ValueError):
    """Raised when a constraint sheet fails validation (fail loudly)."""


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
# Resistance: "5.1kΩ" / "10k" / "0R" / "30mΩ" / "1MΩ" and the embedded
# EIA form "4k7" (=4.7kΩ) / "5R1" (=5.1Ω). Prefixes are case-sensitive
# (m = milli, M = mega); a bare number with neither prefix nor unit is
# NOT guessed, same rule as the capacitance parser above.
_RES_PREFIX_FACTOR = {"m": 1e-3, "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9}
_RES_EMBEDDED_RE = re.compile(r"^([0-9]+)([kKMmGRr])([0-9]+)\s*(?:Ω|(?i:ohm))?$")
_RES_RE = re.compile(
    r"^([0-9]*\.?[0-9]+)\s*([kKMmG])?\s*(Ω|(?i:ohm)|R)?$"
)
_RES_SEARCH_RE = re.compile(
    r"([0-9]*\.?[0-9]+)\s*([kKMmG])?\s*(?:Ω|(?i:ohm))\b"
)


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


def parse_resistance_ohm(text: str | None) -> float | None:
    """Parse a resistance string to ohms; None when unparseable.

    Accepts "5.1kΩ", "10k", "0R", "30mΩ", "1MΩ", embedded "4k7"/"5R1",
    and a nominal value embedded in a longer BOM string ("10kΩ 1%").
    Bare numbers without a prefix or unit are NOT guessed (a bare "10"
    could be 10Ω or 10kΩ) -- return None so the caller reports
    "cannot judge" instead of inventing a value.
    """
    if not text:
        return None
    s = text.strip()
    m = _RES_EMBEDDED_RE.match(s)
    if m:
        whole, marker, frac = m.group(1), m.group(2), m.group(3)
        factor = 1.0 if marker in ("R", "r") else _RES_PREFIX_FACTOR[marker]
        return float(f"{whole}.{frac}") * factor
    m = _RES_RE.match(s)
    if m and (m.group(2) or m.group(3)):
        factor = _RES_PREFIX_FACTOR[m.group(2)] if m.group(2) else 1.0
        return float(m.group(1)) * factor
    m = _RES_SEARCH_RE.search(s)
    if m:
        factor = _RES_PREFIX_FACTOR[m.group(2)] if m.group(2) else 1.0
        return float(m.group(1)) * factor
    return None


def parse_nominal_voltage_v(text: str | None) -> float | None:
    """Parse a voltage string ("3.3V", "5V") to volts; None when absent."""
    if not text:
        return None
    m = _VOLT_RE.search(text.strip())
    if not m:
        return None
    return float(m.group(1))


def _default_constraint_type(kind: str, check: dict | None) -> str:
    """Honest v1 -> v2 ``constraint_type`` derivation.

    Deterministic MUST contradictions are MANDATORY; numeric guidance
    that is a stated requirement (``cap_value_min`` with
    ``basis=requirement``) is MANDATORY; test-condition values and
    typical-application tables are RECOMMENDED (a reminder, never a
    violation of a stated minimum); measurements and reference data are
    ADVISORY (they never produce a violation).
    """
    if kind == "reference_only":
        return "ADVISORY"
    if kind in (
        "exposed_pad_gnd",
        "tab_not_grounded",
        "catch_diode_present",
        "bootstrap_cap_present",
        "pin_net_match",
    ):
        return "MANDATORY"
    if kind == "cap_value_min" and (check or {}).get("basis") == "requirement":
        return "MANDATORY"
    if kind in ("cap_value_min", "inductor_value_range"):
        return "RECOMMENDED"
    return "ADVISORY"


def _normalize_constraint_v2(c: dict, *, is_v1: bool, mpn: str) -> dict:
    """Return a v2-shaped copy of one constraint dict.

    v1 dicts get honest defaults (see module docstring); v2 dicts must
    already carry the provenance fields -- a missing one is an error,
    raised by :meth:`ConstraintSheet._validate`, not silently defaulted.
    Management metadata (``enabled`` / ``user_confirmed`` /
    ``fix_permission`` / ``related_*``) defaults in both versions.
    """
    out = dict(c)
    out.setdefault("enabled", True)
    out.setdefault("user_confirmed", False)
    out.setdefault("fix_permission", "DETECT_ONLY")
    out.setdefault("related_components", [])
    out.setdefault("related_nets", [])
    if is_v1:
        # v1 requirements are verbatim datasheet excerpts, so provenance
        # A is the honest default -- except a searched-and-absent record
        # (no page number, section says the document was searched):
        # that statement is derived from a search, not a quote, so it is
        # B and carries no original_evidence.
        raw_source = dict(c.get("source") or {})
        searched_absent = not raw_source.get("pages") and "searched" in str(
            raw_source.get("section", "")
        ).lower()
        out.setdefault("provenance", "B" if searched_absent else "A")
        out.setdefault(
            "constraint_type",
            _default_constraint_type(c.get("kind", ""), c.get("check")),
        )
        out.setdefault("verification_capability", "pcb_2d")
        out.setdefault("confidence", "medium" if searched_absent else "high")
        if out.get("provenance") == "A":
            out.setdefault("original_evidence", c.get("requirement"))
        else:
            out.setdefault("original_evidence", None)
    # Pages: an empty/missing pages value is honest only when the sheet
    # records "no page" (searched-and-absent).  v1 sheets with an empty
    # pages string and a "searched" section are normalized to that form;
    # anything else fails in _validate, loudly.
    source = dict(out.get("source") or {})
    if not source.get("pages"):
        if "searched" in str(source.get("section", "")).lower():
            source["no_page"] = True
        out["source"] = source
    return out


def migrate_v1_dict(raw: dict) -> dict:
    """Migrate a v1 sheet dict to v2 (pure function, input untouched).

    Raises :class:`ConstraintSheetError` on a non-dict or a
    non-v1 ``schema_version``.  The result passes
    :meth:`ConstraintSheet.from_dict` unchanged; per-constraint honest
    overrides (provenance B for searched-and-absent records,
    ``needs_simulation`` for thermal requirements, ...) are the caller's
    job -- this function only fills the defaults that are true for every
    v1 sheet (see :func:`_normalize_constraint_v2`).
    """
    if not isinstance(raw, dict):
        raise ConstraintSheetError("sheet is not a JSON object")
    if raw.get("schema_version") != 1:
        raise ConstraintSheetError(
            f"migrate_v1_dict expects schema_version 1, got "
            f"{raw.get('schema_version')!r}"
        )
    out = dict(raw)
    out["schema_version"] = SCHEMA_VERSION
    out["sheet_version"] = raw.get("sheet_version", 1)
    out["constraints"] = [
        _normalize_constraint_v2(c, is_v1=True, mpn=str(raw.get("mpn", "")))
        for c in raw.get("constraints") or ()
    ]
    return out


@dataclass(frozen=True)
class ConstraintSheet:
    """One chip's constraint sheet, validated at construction.

    ``schema_version`` is always 2 in memory: v1 dicts are migrated by
    :meth:`from_dict` (see :func:`migrate_v1_dict`). ``sheet_version`` is
    the sheet's own revision counter (1 = first version); it is bumped by
    every management edit, and two sheets claiming the same device with
    different datasheet revisions are a loud version conflict, never a
    silent mix (see :class:`ConstraintSheetStore`).
    """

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
    sheet_version: int = 1

    def __post_init__(self) -> None:
        self._validate()

    @classmethod
    def from_dict(cls, raw: dict) -> "ConstraintSheet":
        """Construct from a parsed JSON dict (same validation as from_file).

        Used by the onsite pipeline's extract stage: a sheet written by an
        agent from a datasheet passes through exactly this gate, so a sheet
        without citations or with a bad check type is rejected here, loudly,
        before it can ever reach M3/M5.

        Accepts ``schema_version`` 1 (migrated via :func:`migrate_v1_dict`)
        and 2.  v2 sheets must declare the provenance fields explicitly;
        v1 sheets get the honest defaults documented in
        :func:`_normalize_constraint_v2`.
        """
        if not isinstance(raw, dict):
            raise ConstraintSheetError("sheet is not a JSON object")
        version = raw.get("schema_version")
        if version not in SCHEMA_VERSIONS_SUPPORTED:
            raise ConstraintSheetError(
                f"unsupported schema_version {version!r} "
                f"(want {SCHEMA_VERSIONS_SUPPORTED})"
            )
        if version == 1:
            raw = migrate_v1_dict(raw)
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
                constraints=tuple(
                    _normalize_constraint_v2(c, is_v1=False, mpn=str(raw.get("mpn", "")))
                    for c in raw.get("constraints") or ()
                ),
                notes=tuple(raw.get("notes") or ()),
                sheet_version=int(raw.get("sheet_version", 1)),
            )
        except ConstraintSheetError:
            raise
        except KeyError as exc:
            raise ConstraintSheetError(f"missing required field {exc}") from exc
        except (TypeError, ValueError) as exc:
            raise ConstraintSheetError(f"invalid sheet field: {exc}") from exc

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
        if not isinstance(self.sheet_version, int) or self.sheet_version < 1:
            raise ConstraintSheetError(f"{self.mpn}: sheet_version must be an int >= 1")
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
            # Page numbers are enforced where available: a constraint
            # without pages must honestly record "no_page" (the document
            # was searched and the item is absent -- the section must say
            # so); a page number without a source is never invented.
            if not source.get("pages"):
                if not source.get("no_page") or "searched" not in str(
                    source.get("section", "")
                ).lower():
                    raise ConstraintSheetError(
                        f"{self.mpn} {cid}: missing source.pages (page number "
                        "required unless the sheet honestly records "
                        '"no_page": true with a searched-and-absent section)'
                    )
            # -- schema v2 provenance / type / capability / evidence ------
            provenance = c.get("provenance")
            if provenance not in PROVENANCE:
                raise ConstraintSheetError(
                    f"{self.mpn} {cid}: provenance must be one of {PROVENANCE}, "
                    f"got {provenance!r}"
                )
            ctype = c.get("constraint_type")
            if ctype not in CONSTRAINT_TYPES:
                raise ConstraintSheetError(
                    f"{self.mpn} {cid}: constraint_type must be one of "
                    f"{CONSTRAINT_TYPES}, got {ctype!r}"
                )
            if kind == "reference_only" and ctype != "ADVISORY":
                raise ConstraintSheetError(
                    f"{self.mpn} {cid}: reference_only constraints are "
                    f"ADVISORY, got {ctype}"
                )
            if c.get("verification_capability") not in VERIFICATION_CAPABILITIES:
                raise ConstraintSheetError(
                    f"{self.mpn} {cid}: unknown verification_capability "
                    f"{c.get('verification_capability')!r}"
                )
            if c.get("confidence") not in CONFIDENCE_LEVELS:
                raise ConstraintSheetError(
                    f"{self.mpn} {cid}: confidence must be one of "
                    f"{CONFIDENCE_LEVELS}, got {c.get('confidence')!r}"
                )
            if c.get("fix_permission") not in FIX_PERMISSIONS:
                raise ConstraintSheetError(
                    f"{self.mpn} {cid}: fix_permission must be one of "
                    f"{FIX_PERMISSIONS}, got {c.get('fix_permission')!r}"
                )
            if not isinstance(c.get("enabled"), bool):
                raise ConstraintSheetError(f"{self.mpn} {cid}: enabled must be bool")
            if not isinstance(c.get("user_confirmed"), bool):
                raise ConstraintSheetError(
                    f"{self.mpn} {cid}: user_confirmed must be bool"
                )
            for rel_key in ("related_components", "related_nets"):
                rel = c.get(rel_key)
                if not isinstance(rel, list) or not all(
                    isinstance(v, str) for v in rel
                ):
                    raise ConstraintSheetError(
                        f"{self.mpn} {cid}: {rel_key} must be a list of strings"
                    )
            # Provenance A is a verbatim datasheet quote: the quote must
            # be present as original_evidence.  Provenance C is AI
            # engineering experience: it must NEVER carry a datasheet
            # quote (that would present experience as a datasheet
            # requirement) and must never be MANDATORY.
            evidence = c.get("original_evidence")
            if provenance == "A" and not evidence:
                raise ConstraintSheetError(
                    f"{self.mpn} {cid}: provenance A requires "
                    "original_evidence (the verbatim datasheet quote)"
                )
            if provenance == "C":
                if evidence:
                    raise ConstraintSheetError(
                        f"{self.mpn} {cid}: provenance C must never carry "
                        "original_evidence (experience is not a datasheet quote)"
                    )
                if ctype == "MANDATORY":
                    raise ConstraintSheetError(
                        f"{self.mpn} {cid}: provenance C must never be "
                        "MANDATORY (experience is not a datasheet requirement)"
                    )
            conflicting = c.get("conflicting_values")
            if conflicting is not None:
                if not isinstance(conflicting, list) or not conflicting:
                    raise ConstraintSheetError(
                        f"{self.mpn} {cid}: conflicting_values must be a "
                        "non-empty list when present"
                    )
                for entry in conflicting:
                    if not isinstance(entry, dict) or not all(
                        entry.get(k) for k in ("revision", "value", "source")
                    ):
                        raise ConstraintSheetError(
                            f"{self.mpn} {cid}: each conflicting_values entry "
                            "needs revision + value + source"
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

    def checks_of_kind(self, kind: str, *, enabled_only: bool = True) -> list[dict]:
        """Constraints of one check kind.

        Disabled constraints (``enabled: false``, set by the management
        CLI) are validated but never checked -- they are skipped here by
        default.  Pass ``enabled_only=False`` to see them (management
        listing, conflict detection).
        """
        return [
            c
            for c in self.constraints
            if c.get("kind") == kind and (not enabled_only or c.get("enabled", True))
        ]

    def enabled_constraints(self) -> list[dict]:
        """All constraints the checkers may run (disabled ones excluded)."""
        return [c for c in self.constraints if c.get("enabled", True)]

    def to_dict(self) -> dict:
        """Round-trip the sheet to its v2 JSON form (sorted keys on write).

        Constraints are already v2-normalized in memory (``from_dict``
        migrates v1), so this is a faithful dump, not a lossy summary.
        """
        return {
            "schema_version": SCHEMA_VERSION,
            "sheet_version": self.sheet_version,
            "mpn": self.mpn,
            "match_names": list(self.match_names),
            "model_pattern": self.model_pattern,
            "lcsc": self.lcsc,
            "manufacturer": self.manufacturer,
            "category": self.category,
            "datasheet": dict(self.datasheet),
            "pin_maps": [dict(p) for p in self.pin_maps],
            "thermal_pad": dict(self.thermal_pad) if self.thermal_pad else None,
            "constraints": [dict(c) for c in self.constraints],
            "notes": list(self.notes),
        }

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
        """True when a model string identifies this chip.

        Exact ``match_names`` first, then ``model_pattern`` (``re.fullmatch``
        on the normalized model).  The pattern is where a sheet declares
        which trailing suffixes are ignorable for THIS device -- suffix
        knowledge is device-specific, so it lives in the sheet, not in a
        generic matcher allowlist (one vendor's ordering code must never
        be applied to another vendor's part).

        Suffix rules (what counts as ignorable vs a different part):
        - Ignorable: a trailing token that changes only the ordering /
          packaging variant of the same die -- lead-free / RoHS ordering
          codes (MP1584EN ``-LF``, ``-Z``), a distributor suffix
          (``-JSM``, seen on real BOMs), or a package code that keeps the
          same die and pinout (AMS1117-3.3 ``S`` = SOT-223, same
          1-GND/2-VOUT/3-VIN as the sheet's pin map).  Such a suffix must
          be attested (datasheet ordering information or a real BOM), and
          the sheet records it in ``model_pattern`` + ``notes``.
        - Different part (must NOT match): any change to the base number
          (``MP1584ENX`` -- a bare trailing letter is not a documented
          suffix), any change to the electrical value (``AMS1117-5.0`` --
          a different output voltage), or any undocumented trailing
          code.  When in doubt, do not match: a missed match leaves the
          DS checks silent (visible, vacuous), while a false match would
          present verdicts for the wrong part.
        """
        norm = normalize_model(model)
        if not norm:
            return False
        if norm in {normalize_model(n) for n in self.match_names}:
            return True
        if self.model_pattern:
            return re.fullmatch(self.model_pattern, norm) is not None
        return False


def _device_identities(sheet: ConstraintSheet) -> set[str]:
    """Normalized model names that identify this sheet's device."""
    names = {normalize_model(sheet.mpn)}
    names.update(normalize_model(n) for n in sheet.match_names)
    return {n for n in names if n}


def _identities_overlap(a: ConstraintSheet, b: ConstraintSheet) -> bool:
    """True when two sheets claim the same device.

    Overlap is checked on normalized MPN / match_names, plus cross
    model_pattern matching (a pattern that matches the other's names or
    MPN claims the same device).
    """
    if _device_identities(a) & _device_identities(b):
        return True
    for sheet, other in ((a, b), (b, a)):
        if not sheet.model_pattern:
            continue
        try:
            pattern = re.compile(sheet.model_pattern)
        except re.error:
            continue
        for name in _device_identities(other):
            if pattern.fullmatch(name) is not None:
                return True
    return False


def find_version_conflict(
    sheets: list[ConstraintSheet], candidate: ConstraintSheet
) -> ConstraintSheet | None:
    """Return the sheet in ``sheets`` that version-conflicts with ``candidate``.

    A conflict is: same device (see :func:`_identities_overlap`) with a
    different datasheet revision.  Two versions of the same device must
    never be silently mixed -- the caller refuses loudly.  Same device,
    same revision is not a conflict (a harmless duplicate; first wins).
    """
    for sheet in sheets:
        if sheet is candidate:
            continue
        if not _identities_overlap(sheet, candidate):
            continue
        if normalize_model(sheet.datasheet.get("revision", "")) != normalize_model(
            candidate.datasheet.get("revision", "")
        ):
            return sheet
    return None


@dataclass
class ConstraintSheetStore:
    """All bundled (or user-supplied) constraint sheets, by chip.

    Construction refuses a version conflict loudly: two sheets claiming
    the same device with different datasheet revisions are never loaded
    together (see :func:`find_version_conflict`).
    """

    sheets: list[ConstraintSheet] = field(default_factory=list)
    # Optional runtime UserConstraint + resolution_log context (P1-8);
    # default None preserves byte-identical behaviour.
    resolution_ctx: Any = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        for idx, sheet in enumerate(self.sheets):
            other = find_version_conflict(self.sheets[:idx], sheet)
            if other is not None:
                raise ConstraintSheetError(
                    "constraint sheet version conflict: two sheets claim "
                    f"the same device with different datasheet revisions: "
                    f"{other.mpn} {other.datasheet.get('revision', '')} "
                    f"(sheet v{other.sheet_version}) vs {sheet.mpn} "
                    f"{sheet.datasheet.get('revision', '')} "
                    f"(sheet v{sheet.sheet_version}). Refusing to load "
                    "both -- pick one revision and remove the other."
                )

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
        try:
            return cls(sheets=sheets)
        except ConstraintSheetError as exc:
            raise ConstraintSheetError(f"{directory}: {exc}") from exc

    def get(self, model: str | None) -> ConstraintSheet | None:
        """Return the sheet matching a model string, or None (no constraint)."""
        for sheet in self.sheets:
            if sheet.matches(model):
                return sheet
        return None

    def with_resolution_context(self, resolution_ctx: Any) -> ConstraintSheetStore:
        """Return a shallow clone bound to a runtime constraint-resolution context."""
        clone = ConstraintSheetStore.__new__(ConstraintSheetStore)
        clone.sheets = list(self.sheets)
        clone.resolution_ctx = resolution_ctx
        return clone

    def get_for(self, model: str | None, designator: str = "") -> ConstraintSheet | None:
        """Return the effective sheet for ``(model, designator)``, applying any active resolutions."""
        sheet = self.get(model)
        if sheet is None or self.resolution_ctx is None:
            return sheet
        resolved, _applied = self.resolution_ctx.resolve_sheet(sheet, designator)
        return resolved

    def get_by_mpn(self, mpn: str) -> ConstraintSheet | None:
        """Return the sheet whose MPN matches (normalized), or None."""
        norm = normalize_model(mpn)
        for sheet in self.sheets:
            if normalize_model(sheet.mpn) == norm:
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


def assess_constraint_coverage(store, chips) -> dict:
    """Per-chip datasheet-constraint coverage: covered vs explicit gaps.

    ``chips`` is an iterable of ``(designator, model_or_None)`` for the
    board's IC-designator components.  A chip is covered only when a sheet
    matches its model AND that sheet has enabled constraints backed by
    provenance A/B evidence.  Everything else is a named gap, never a
    silent skip: sheets not loaded, model unknown, no sheet for the model
    (device mismatch / not yet generated), sheet with no enabled
    constraints, or C-only (experience) evidence.  Covered entries carry
    the datasheet revision + sheet version so staleness is visible; the
    schema has no expiry date, and same-device/different-revision sheets
    are refused loudly at store construction (find_version_conflict).
    """
    chips = [(str(d), (str(m).strip() if m else None)) for d, m in chips]
    covered: list[dict] = []
    gaps: list[dict] = []
    for des, model in chips:
        if store is None:
            gaps.append({"designator": des, "model": model,
                         "reason": "sheets_not_loaded",
                         "detail": "未加载数据手册约束单（默认关闭；--constraint-sheets bundled|PATH 开启），该芯片未做 DS 检查"})
            continue
        if not model:
            gaps.append({"designator": des, "model": None,
                         "reason": "model_unknown",
                         "detail": "原理图/BOM 未给出型号，不猜型号，该芯片未做 DS 检查"})
            continue
        sheet = store.get_for(model, des)
        if sheet is None:
            gaps.append({"designator": des, "model": model,
                         "reason": "no_sheet_for_model",
                         "detail": f"已加载约束单库无 {model} 的单子（器件不匹配或尚未生成），该芯片未做 DS 检查"})
            continue
        enabled = sheet.enabled_constraints()
        prov = {k: sum(1 for c in enabled if c.get("provenance") == k)
                for k in PROVENANCE}
        entry = {"designator": des, "model": model, "mpn": sheet.mpn,
                 "datasheet_revision": str(sheet.datasheet.get("revision", "")),
                 "sheet_version": sheet.sheet_version,
                 "enabled_constraints": len(enabled), "provenance": prov}
        if not enabled:
            gaps.append({**entry, "reason": "sheet_no_enabled_constraints",
                         "detail": f"{sheet.mpn} 约束单存在但无启用约束，该芯片实际未做 DS 检查"})
        elif prov["A"] + prov["B"] == 0:
            gaps.append({**entry, "reason": "evidence_insufficient_c_only",
                         "detail": f"{sheet.mpn} 启用约束全部为 C 级经验出处，无数据手册证据支撑，不作 DS 判定依据"})
        else:
            covered.append(entry)
    return {
        "enabled": store is not None,
        "store_mpns": store.mpns() if store is not None else [],
        "chip_count": len(chips),
        "covered_count": len(covered),
        "gap_count": len(gaps),
        "covered": covered,
        "gaps": gaps,
    }
