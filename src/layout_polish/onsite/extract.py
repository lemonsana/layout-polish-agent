"""Stage 3 of the onsite constraint-sheet pipeline: extract a sheet from a datasheet.

This stage is **LLM-guided, not a blind PDF-table parser** (see SOP.md in
this package). The code here does three things and deliberately does NOT do
a fourth:

* scaffolds an extraction work order (MPN, datasheet identity, board
  context, the five-station checklist) that an agent follows per SOP.md;
* validates an extracted sheet dict through the store's gate
  (``ConstraintSheet.from_dict``) **plus** a station-coverage check: every
  one of the five stations must have >= 1 constraint or be named in the
  sheet's ``notes`` as searched-and-absent;
* writes a validated sheet to a directory (never into the bundled store --
  bundling a generated sheet is a human review decision, not pipeline
  output).

It does NOT parse the datasheet itself. A parser cannot tell a
test-condition value from a minimum, cannot tell abs max from recommended
operating conditions, and cannot tell that a datasheet has no layout
section. The agent reads the datasheet; the code enforces traceability.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

from layout_polish.checkers.constraint_sheet import (
    STATIONS,
    ConstraintSheet,
    ConstraintSheetError,
    normalize_model,
)

SOP_FILENAME = "SOP.md"


def load_sop() -> str:
    """The extraction SOP text (SOP.md next to this module)."""
    return (Path(__file__).with_name(SOP_FILENAME)).read_text(encoding="utf-8")


@dataclass
class ExtractionWorkOrder:
    """One chip's extraction job: what the agent must read and produce."""

    mpn: str
    datasheet_title: str
    datasheet_revision: str
    datasheet_url: str
    pdf_path: str | None = None
    text_path: str | None = None
    board: str = ""
    designators: list[str] = field(default_factory=list)
    package: str | None = None
    stations: list[str] = field(default_factory=lambda: list(STATIONS))
    sop_path: str = SOP_FILENAME
    status: str = "pending"  # pending | done | blocked
    note: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)


def scaffold_work_order(
    mpn: str,
    *,
    datasheet_title: str,
    datasheet_revision: str,
    datasheet_url: str,
    pdf_path: str | None = None,
    text_path: str | None = None,
    board: str = "",
    designators: list[str] | None = None,
    package: str | None = None,
) -> ExtractionWorkOrder:
    """Build the work order for one chip's extraction (SOP.md §0)."""
    return ExtractionWorkOrder(
        mpn=mpn,
        datasheet_title=datasheet_title,
        datasheet_revision=datasheet_revision,
        datasheet_url=datasheet_url,
        pdf_path=pdf_path,
        text_path=text_path,
        board=board,
        designators=list(designators or []),
        package=package,
    )


def validate_extracted_sheet(sheet_dict: dict) -> ConstraintSheet:
    """Validate an extracted sheet dict and return the built sheet.

    Two gates, both loud:
    1. the store's gate (schema + per-constraint source citation +
       check-type rules) via ``ConstraintSheet.from_dict``;
    2. station coverage: every one of the five stations must have >= 1
       constraint, or be named in the sheet's ``notes`` as searched and
       absent (the ME6210 layout precedent -- "searched, none exists" is
       an honest answer; a silent gap is not).
    """
    sheet = ConstraintSheet.from_dict(sheet_dict)
    covered = {c.get("station") for c in sheet.constraints}
    notes_text = " ".join(sheet.notes).lower()
    missing = [s for s in STATIONS if s not in covered and s not in notes_text]
    if missing:
        raise ConstraintSheetError(
            f"{sheet.mpn}: stations without a constraint or a "
            f"searched-and-absent note: {', '.join(missing)}"
        )
    return sheet


def sheet_filename(mpn: str) -> str:
    """File name for a generated sheet: normalized MPN, lower-case."""
    name = normalize_model(mpn).lower()
    name = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in name)
    return f"{name}.json"


def write_sheet(sheet_dict: dict, out_dir: str | Path) -> Path:
    """Validate an extracted sheet and write it to ``out_dir``.

    Returns the written path. Raises ``ConstraintSheetError`` and writes
    nothing when validation fails.
    """
    sheet = validate_extracted_sheet(sheet_dict)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / sheet_filename(sheet.mpn)
    payload = dict(sheet_dict)
    payload.setdefault("schema_version", 2)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return path
