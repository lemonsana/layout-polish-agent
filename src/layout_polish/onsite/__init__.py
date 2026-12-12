"""Onsite constraint-sheet pipeline: identify -> fetch -> extract -> validate -> wire.

Given a NEW board, identify its chips and write a validated constraint sheet
for each chip that lacks one. See ``SOP.md`` in this package for the
extraction procedure, and ``~/workspace/multilayer-cases/CONSTRAINT-SHEET-ONSITE.md``
for the pipeline design, demo, and honest limits.
"""

from layout_polish.onsite.extract import (
    ExtractionWorkOrder,
    load_sop,
    scaffold_work_order,
    sheet_filename,
    validate_extracted_sheet,
    write_sheet,
)
from layout_polish.onsite.fetch import FetchResult, fetch_datasheet
from layout_polish.onsite.identify import (
    BoardChips,
    BoardInventory,
    ChipRecord,
    identify_pcb,
    identify_project,
    pair_schematic,
)
from layout_polish.onsite.pipeline import apply_sheet, run_onsite, wire_store

__all__ = [
    "BoardChips",
    "BoardInventory",
    "ChipRecord",
    "ExtractionWorkOrder",
    "FetchResult",
    "apply_sheet",
    "fetch_datasheet",
    "identify_pcb",
    "identify_project",
    "load_sop",
    "run_onsite",
    "scaffold_work_order",
    "sheet_filename",
    "validate_extracted_sheet",
    "wire_store",
    "write_sheet",
]
