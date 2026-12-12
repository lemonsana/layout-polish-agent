# Onsite Constraint-Sheet Extraction SOP

**Scope.** This SOP turns a chip's datasheet into a LayoutPolish constraint
sheet (`schema_version: 2`, see `src/layout_polish/checkers/constraint_sheet.py`)
that M3/M5 can consume. It is the **extract** stage of the onsite pipeline
(`identify → fetch → extract → validate → wire`).

**The extractor is an agent, not a parser.** A blind PDF-table parser cannot
tell a test-condition value from a minimum, cannot tell an absolute maximum
from a recommended operating condition, and cannot tell that a datasheet has
no layout section. The agent reads the datasheet, applies the five stations
below, and writes the sheet. The store's validation gate then enforces the
traceability rules mechanically; a human still spot-checks the cited sections.

## 0. Inputs

- The MPN (exact part number as printed on the board / in the BOM).
- The datasheet PDF (downloaded by the fetch stage) and its extracted text
  (the fetch stage runs `pdftotext -layout` when available).
- The board context: designators, package, which pins are actually used
  (from the identify stage).

## 1. The five stations

Work the datasheet in this order. Every station ends in either ≥1 constraint
or an explicit note saying the station was searched and is absent.

### Station 1 — pin_functions (pin classification)

- Find the pinout table (usually "Pinouts and pin description" / "Pin and
  ball definitions"). Record the package the board actually uses.
- Classify every audit-relevant pin into one of the sheet's `PIN_ROLES`:
  `power_input`, `power_output`, `power_ground`, `switch_node`, `feedback`,
  `enable`, `bootstrap`, `compensation`, `frequency`, `thermal_pad`,
  `thermal_tab`, `nc`, `other`.
- **On-chip self-generated power pins are the trap.** Pins like an MCU's
  `VCAP_1/VCAP_2` (internal 1.2 V regulator output) or a PMIC's internal LDO
  output are `power_output`, **not** power inputs: they must never be fed
  from an external supply, and they usually require a specific external
  capacitor. Record the requirement; if no check kind fits it, use
  `reference_only` and say so in the notes — never force it into a wrong
  check kind.
- **A partial pin map is valid.** Only audit-relevant pins need to be in the
  map (power pins, reset, boot, oscillator, enable, feedback). Pins that the
  `pin_net_match` rule cannot judge correctly must be left OUT of the map
  and documented instead: e.g. a boot pin that is legitimately tied to GND,
  or a reset pin that is legitimately pulled up — the rule "every non-ground
  pin must not be on GND" would false-positive on them. Put their pin
  numbers and functions in a `reference_only` constraint instead.
- If a pin has no counterpart on the package the board uses (e.g. a larger
  package's `VREF+` pin does not exist on LQFP64 — it is internally tied to
  VDDA), say so in the notes. Never invent a pin number.

### Station 2 — abs_max (absolute maximum ratings)

- Read the "Absolute maximum ratings" table. Record supply-voltage limits,
  input-voltage limits (note five-volt-tolerant pins separately if the table
  does), and any inter-rail limits (e.g. |ΔVDDx| ≤ 50 mV between power pins).
- **These are stress ratings, not operating conditions.** A board that
  violates abs max is damaged, not merely out of spec — but board files
  carry no voltages, so these constraints are `reference_only` unless a
  future checker can read a supply voltage. Say so; do not pretend the
  checker verifies them.

### Station 3 — recommended_op (recommended operating conditions)

- Read the "General operating conditions" / "Recommended operating
  conditions" table. Record supply ranges, analog-supply constraints (e.g.
  "VDDA must be at the same potential as VDD"), backup-supply range, and
  any internal-regulator output voltage range (e.g. V12 on VCAP pins).
- Keep abs max and recommended values in **separate** constraints. Mixing
  them is the classic datasheet-reading error this SOP exists to prevent.

### Station 4 — typical_application (typical application + application notes)

- Read the typical application circuit / power-supply scheme figure and its
  notes. Record the passive values the figure demands: input/output
  capacitance, inductor value, feedback divider, bootstrap capacitor.
- **The test-condition trap.** A value that appears only in a test
  condition (e.g. "CIN = 10 µF" in the test setup of an LDO electrical
  table) is NOT a minimum requirement. If the datasheet states no numeric
  minimum, the constraint records the value with `basis: "test_condition"`
  (for `cap_value_min`) or as `reference_only`, and the notes say so.
  Never present a test-condition value as a minimum.
- If the figure's required value cannot be expressed by an existing check
  kind (e.g. a per-pin-pair decoupling rule for an MCU on a shared rail,
  where a sum-over-net check would pass trivially), record it as
  `reference_only` and name the missing check kind in the notes. Do not
  bend an existing check to cover it.

### Station 5 — layout (layout guidelines)

- Search the datasheet for a layout / PCB layout / routing guideline
  section. If it exists, record the auditable rules (keep the loop small,
  place the input cap close to the pin, keep the feedback trace short and
  away from the switch node, thermal vias under the exposed pad).
- **If it does not exist, say so.** Record a `reference_only` constraint
  stating "searched, no layout section in <revision>" and point at the
  application note that does cover layout (e.g. AN4488 for STM32F4). Never
  invent layout rules.

## 2. Honesty rules (non-negotiable)

1. **Never invent a value.** If the datasheet does not state it, the sheet
   says `CANNOT_JUDGE` / leaves it out and notes the gap.
2. **Never present a test-condition value as a minimum** (see station 4).
3. **Every constraint cites its source** — `source.section` (datasheet
   section name/number) and `source.pages` when known. A sheet without
   citations is rejected by the store; that is by design. When the
   datasheet genuinely has no page for the item (a searched-and-absent
   record), write `"no_page": true` in `source` and say "searched" in
   the section -- never invent a page number.
4. **Every constraint carries its schema v2 fields** (the store rejects
   a sheet that omits them):
   - `provenance`: `A` = datasheet-verbatim (the requirement is a
     verbatim quote -- then `original_evidence` MUST carry that quote);
     `B` = derived from several datasheet conditions (e.g. a pin map
     assembled from a 64-row table, or a searched-and-absent record);
     `C` = AI engineering experience -- never presented as a datasheet
     requirement (no `original_evidence`, never MANDATORY). A and B are
     never mixed on one constraint.
   - `constraint_type`: `MANDATORY` (a deterministic MUST -- a board
     that breaks it is wrong), `RECOMMENDED` (a test-condition value or
     a typical-application table -- a reminder, never a violation of a
     stated minimum), `ADVISORY` (measurements and reference data --
     never a violation). `reference_only` constraints are ADVISORY.
   - `verification_capability`: `pcb_2d` (the board data can judge it),
     `needs_simulation` (temperature rise, ripple, EMI -- only a
     simulation can settle it), `needs_measurement` (only a bench
     measurement can), `not_verifiable` (board files carry no such data,
     e.g. net voltages / load currents). A thermal requirement (junction
     temperature under load) is `needs_simulation`, not `pcb_2d`.
   - `confidence`: `high` (verbatim) / `medium` (derived) / `low`.
   - `fix_permission`: `DETECT_ONLY` unless the constraint is genuinely
     safe to suggest a fix for; DS findings stay advice-only regardless.
   - `enabled`: `true` unless the constraint is deliberately switched
     off; `user_confirmed`: `false` unless a human confirmed it.
   - `original_evidence`: the verbatim datasheet quote for provenance
     A (a contiguous substring of `requirement`); absent for B and C.
   - If two datasheet revisions disagree, record the other side in
     `conflicting_values` (`revision` + `value` + `source`), not in a
     free-text note alone.
5. **No value without a unit.** Bare numbers are not guessed.
6. **LCSC number is null when unverified.** Never guess an LCSC number;
   `lcsc: null` is a valid, honest value.
7. **Package is the board's package.** If the board uses LQFP-64, the pin
   map is LQFP-64, not the datasheet's first table column.
8. **Variant conflicts are recorded, not resolved silently.** If two
   revisions of the datasheet disagree (e.g. AMS1117 2020 REV 1.0 vs the
   AMS original), the sheet uses one, names the other in
   `conflicting_values` (revision + value + source), and says which one
   it used. A variant disagreement is a conflict the tooling surfaces
   (`constraint-sheets conflicts`); it is never merged away.
9. **Never mark a C constraint as a datasheet requirement.** Provenance
   C is engineering experience: no `original_evidence`, never MANDATORY,
   and the requirement text must say it is experience, not a quote.
10. **Model suffixes are declared per sheet, never guessed.** Real BOMs
    carry ordering/packaging suffixes the bare MPN does not
    (`MP1584EN-LF-Z-JSM`, `AMS1117-3.3S`). The sheet covers them with
    `model_pattern` (fullmatch on the normalized model): ignorable is a
    trailing token that changes only the ordering/packaging variant of
    the same die -- lead-free/RoHS ordering codes, a distributor suffix,
    or a package code with the same die and pinout -- and it must be
    attested (datasheet ordering information or a real BOM) and recorded
    in `notes`. A different part must never match: any change to the
    base number (`MP1584ENX`), any change to the electrical value
    (`AMS1117-5.0`), or any undocumented trailing code. When in doubt,
    do not match: a missed match leaves the DS checks silent (visible),
    a false match presents verdicts for the wrong part.

## 3. Check-kind mapping

| Sheet kind | When to use it | When NOT to use it |
| --- | --- | --- |
| `pin_net_match` | Power-pin net check (ground pins on GND, other power pins not on GND). Only pins the rule judges correctly go in the map. | Boot/reset/enable pins with legitimate GND ties — leave them out of the map. |
| `exposed_pad_gnd` / `tab_not_grounded` | Exposed pad / tab grounding rules, when the datasheet states them. | When the package has no exposed pad / tab. |
| `cap_value_min` | Input/output capacitance with a stated minimum, or a test-condition value recorded with `basis: "test_condition"`. | MCU per-pin decoupling on a shared rail (sum check would pass trivially) — use `reference_only`. |
| `inductor_value_range` | Buck inductor value table by output voltage. | Any other inductor. |
| `reference_only` | Everything the board files cannot verify: abs max, recommended voltages, typical-application values without a fitting check, layout guidance, pin numbers that must not enter the checked map. | Never as a way to smuggle in an unverified value. |

## 4. Review gate

1. `validate_extracted_sheet()` — store validation (schema + citations +
   check-type rules) plus station coverage (every station has ≥1 constraint
   or is named in `notes` as searched-and-absent). Fails loudly.
2. Human read-through: open the datasheet at each cited section and
   confirm the value. This step is not optional for the first sheet of a
   new chip family.
3. Run the board audit with the new sheet and read the DS findings. A
   finding the board cannot possibly have (e.g. a pin the board does not
   route) means the sheet is wrong, not the board.

## 5. What this SOP does not do

- It does not parse the datasheet PDF automatically. Text extraction
  (`pdftotext`) is a convenience for reading; the judgement is the agent's.
- It does not cover chips whose datasheet is not public. Those are
  recorded as fetch failures (`status: "not_found"`), never guessed.
- It does not replace the board-level audit. A sheet constrains one chip;
  M3/M5 still judge the board.
