"""Stage 1 of the onsite constraint-sheet pipeline: identify the chips on a board.

Reads a parsed ``.eprj3`` project (PCB files + per-file schematic sheets) and
lists, per board, every chip: designator, model (MPN), package, and whether a
constraint sheet already covers it.

Rules (from the constraint-sheet work, CONSTRAINT-SHEET.md §13):

* Chip identification must use the **schematic / BOM**, not the PCB: real PCB
  components often carry no Value/model attributes. A component with no
  schematic model is reported as ``unknown`` -- never guessed.
* Designators repeat across boards in a multi-board project (main-board U1 is
  a 28-pin AT7456E while the merged schematic's U1 is ME6210A33M3G), so each
  PCB is paired with **its own** schematic sheet by designator-set equality.
  The merged schematic is never used here.
* Two boards with identical designator sets and identical models are twins;
  the pairing is recorded as ambiguous-but-harmless. If the candidate sheets
  disagree on a model, the board is left unpaired (models unknown).
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field

from layout_polish.checkers.constraint_sheet import ConstraintSheetStore
from layout_polish.parser.eprj3_loader import Eprj3Project, PcbModel
from layout_polish.parser.esch2_loader import SchComponent, SchematicModel

# v1: only integrated circuits (designator prefix U) need a constraint sheet.
# Passives (R/C/L), diodes (D), transistors (Q) and connectors (CN/J/P)
# are listed but not sheeted. Q/D parts with a datasheet-relevant audit
# (e.g. a MOSFET's Rds(on)) are future work, not v1 scope.
CHIP_DESIGNATOR_PREFIXES = ("U",)

# A U-designated part whose schematic model is really a connector: the
# Lin Hai project labels pin headers U4/U5/U6 with models like
# "HX PZ1.27-2x8P TP". The pin-array notation (2x8P, 1x4P) is the
# signature. Conservative by design: it only fires on the model string,
# never on the footprint, so a through-hole DIP chip is not misclassified.
# Failure mode (documented): a real IC whose model contains e.g. "2x8P"
# would be listed as a connector; the part is still listed, just not sheeted.
CONNECTOR_MODEL_RE = re.compile(r"(?i)(\d+x\d+P|\bCONN\b|HEADER|插座|插针)")


def _sch_model(comp: SchComponent) -> str | None:
    """Best model string for a schematic component, or None when unknown.

    Mirrors the loader's resolution order (part_number -> device_title ->
    symbol_title -> value) but treats the loader's designator fallback as
    "no model" instead of returning the designator itself.
    """
    for candidate in (comp.part_number, comp.device_title, comp.symbol_title, comp.value):
        if candidate and candidate.strip() and candidate.strip() != comp.designator:
            return candidate.strip()
    return None


def _designator_prefix(designator: str) -> str:
    return "".join(ch for ch in designator if not ch.isdigit()) or designator


@dataclass
class ChipRecord:
    """One component on one board, with its identification outcome."""

    designator: str
    model: str | None  # MPN from the schematic, None when unknown
    package: str | None  # schematic footprint name, None when unknown
    is_chip: bool  # designator prefix U: needs a constraint sheet
    pcb_pad_count: int | None
    sch_pin_count: int | None
    pin_count_match: bool | None  # None when either count is unknown
    sheet_mpn: str | None  # MPN of the sheet covering this chip, if any
    has_sheet: bool
    note: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class BoardChips:
    """The chip inventory of one PCB, with its schematic pairing."""

    board_title: str
    pcb_file: str
    paired_schematic: str | None  # title of the paired sheet, None if unpaired
    pairing: str  # how the pairing was decided (or why it failed)
    chips: list[ChipRecord] = field(default_factory=list)
    non_chips: list[ChipRecord] = field(default_factory=list)

    @property
    def missing_sheets(self) -> list[str]:
        return [c.designator for c in self.chips if c.is_chip and not c.has_sheet]

    @property
    def unknown_models(self) -> list[str]:
        return [c.designator for c in self.chips if c.is_chip and c.model is None]

    def to_dict(self) -> dict:
        return {
            "board_title": self.board_title,
            "pcb_file": self.pcb_file,
            "paired_schematic": self.paired_schematic,
            "pairing": self.pairing,
            "chips": [c.to_dict() for c in self.chips],
            "non_chips": [c.to_dict() for c in self.non_chips],
            "missing_sheets": self.missing_sheets,
            "unknown_models": self.unknown_models,
        }


@dataclass
class BoardInventory:
    """The per-board chip inventory of a whole project."""

    project_name: str
    boards: list[BoardChips] = field(default_factory=list)

    @property
    def chips_total(self) -> int:
        return sum(len(b.chips) for b in self.boards)

    @property
    def with_sheet(self) -> int:
        return sum(1 for b in self.boards for c in b.chips if c.has_sheet)

    @property
    def missing_sheet(self) -> int:
        return sum(1 for b in self.boards for c in b.chips if not c.has_sheet)

    @property
    def unknown_model(self) -> int:
        return sum(1 for b in self.boards for c in b.chips if c.model is None)

    def to_dict(self) -> dict:
        return {
            "project_name": self.project_name,
            "boards": [b.to_dict() for b in self.boards],
            "summary": {
                "boards": len(self.boards),
                "chips_total": self.chips_total,
                "with_sheet": self.with_sheet,
                "missing_sheet": self.missing_sheet,
                "unknown_model": self.unknown_model,
            },
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)


def pair_schematic(
    pcb: PcbModel, schematics: list[SchematicModel]
) -> tuple[SchematicModel | None, str]:
    """Pair one PCB with its schematic sheet by designator-set equality.

    Returns (sheet, pairing description). Twins (identical designator sets
    AND identical models) pair with the first sheet and say so; sheets that
    disagree on a model leave the board unpaired.
    """
    # NOTE: PcbModel.components is keyed by comp_id ("u2"), NOT by designator
    # ("U2"); SchematicModel.components is keyed by designator. Always
    # compare designator sets derived from the component values.
    pcb_designators = {c.designator for c in pcb.components.values()}
    candidates = []
    for sch in schematics:
        if {c.designator for c in sch.components.values()} == pcb_designators:
            candidates.append(sch)
    if not candidates:
        return None, "no schematic sheet with matching designators"
    if len(candidates) == 1:
        return candidates[0], "designator-set equality"
    # Same designator set, different sheets: break the tie by pin counts.
    # The right sheet's pin counts match the PCB's pad counts; a wrong
    # sheet's do not. Score = number of designators whose counts agree.
    # (Real-world note: a TYPE-C connector can legitimately mismatch --
    # Lin Hai USB1 is 16 pads vs 14 symbol pins -- so the tiebreak is a
    # score, not an all-or-nothing gate.)
    pcb_pads = {c.designator: len(c.pads) for c in pcb.components.values()}

    def _score(sch: SchematicModel) -> int:
        return sum(
            1
            for d in pcb_designators
            if len(sch.components[d].pins) == pcb_pads[d]
        )

    best = max(_score(s) for s in candidates)
    leaders = [s for s in candidates if _score(s) == best]
    if len(leaders) == 1 and best > 0:
        return leaders[0], "designator-set equality + pin-count tiebreak"
    if len(leaders) > 1:
        first_models = {d: _sch_model(c) for d, c in leaders[0].components.items()}
        if all(
            {d: _sch_model(c) for d, c in other.components.items()} == first_models
            for other in leaders[1:]
        ):
            return (
                leaders[0],
                f"designator-set equality (twin: {len(leaders)} identical sheets)",
            )
    return (
        None,
        f"ambiguous: {len(candidates)} sheets share the designator set "
        "but disagree on models",
    )


def identify_pcb(
    pcb: PcbModel,
    schematic: SchematicModel | None = None,
    *,
    store: ConstraintSheetStore | None = None,
) -> BoardChips:
    """Identify the chips of one PCB, optionally with its paired schematic."""
    board = BoardChips(
        board_title=pcb.title,
        pcb_file=str(pcb.pcb_path) if getattr(pcb, "pcb_path", None) else "",
        paired_schematic=getattr(schematic, "title", None) if schematic else None,
        pairing="single PCB, no schematic" if schematic is None else "paired",
    )
    sch_components = getattr(schematic, "components", {}) if schematic else {}
    sch_by_designator = {c.designator: c for c in sch_components.values()}
    for pcb_comp in sorted(pcb.components.values(), key=lambda c: c.designator):
        designator = pcb_comp.designator
        sch_comp = sch_by_designator.get(designator)
        model = _sch_model(sch_comp) if sch_comp is not None else None
        package = sch_comp.footprint_name if sch_comp is not None else None
        pcb_pads = len(pcb_comp.pads) if getattr(pcb_comp, "pads", None) is not None else None
        sch_pins = len(sch_comp.pins) if sch_comp is not None and getattr(sch_comp, "pins", None) is not None else None
        pin_match = (pcb_pads == sch_pins) if (pcb_pads is not None and sch_pins is not None) else None
        sheet = store.get(model) if store is not None else None
        note = ""
        is_chip = _designator_prefix(designator).upper() in CHIP_DESIGNATOR_PREFIXES
        if is_chip and model and CONNECTOR_MODEL_RE.search(model):
            is_chip = False
            note = "U designator, but the model looks like a connector; not sheeted"
        if model is None:
            note = "no model in schematic; unknown, never guessed"
        elif pin_match is False:
            note = (
                f"pin-count mismatch: PCB {pcb_pads} pads vs schematic "
                f"{sch_pins} pins; model uncertain"
            )
        record = ChipRecord(
            designator=designator,
            model=model,
            package=package,
            is_chip=is_chip,
            pcb_pad_count=pcb_pads,
            sch_pin_count=sch_pins,
            pin_count_match=pin_match,
            sheet_mpn=sheet.mpn if sheet else None,
            has_sheet=sheet is not None,
            note=note,
        )
        (board.chips if record.is_chip else board.non_chips).append(record)
    return board


def identify_project(
    project: Eprj3Project,
    *,
    store: ConstraintSheetStore | None = None,
) -> BoardInventory:
    """Identify the chips of every PCB in a project, per board.

    Each PCB is paired with its own schematic sheet by designator-set
    equality (see _pair_schematic). The merged schematic is never used.
    """
    inventory = BoardInventory(project_name=project.name)
    schematics = list(getattr(project, "schematics", []) or [])
    for pcb in project.pcbs:
        schematic, pairing = pair_schematic(pcb, schematics)
        board = identify_pcb(pcb, schematic, store=store)
        board.pairing = pairing
        board.paired_schematic = getattr(schematic, "title", None) if schematic else None
        inventory.boards.append(board)
    return inventory
