"""Stage 4 of the onsite constraint-sheet pipeline: validate + wire.

``run_onsite`` runs identify + fetch and scaffolds extraction work orders.
It deliberately does NOT write sheets itself: extraction is agent work per
SOP.md (the agent reads the datasheet; a parser cannot judge
test-condition vs minimum). ``apply_sheet`` is the wire step for a sheet an
agent has written: it validates the sheet through the store's gate plus the
station-coverage gate and only then writes it to the output directory,
where the existing ``--constraint-sheets`` mechanism picks it up.
"""

from __future__ import annotations

import json
from pathlib import Path

from layout_polish.checkers.constraint_sheet import (
    ConstraintSheetError,
    ConstraintSheetStore,
)
from layout_polish.onsite.extract import (
    scaffold_work_order,
    validate_extracted_sheet,
    write_sheet,
)
from layout_polish.onsite.fetch import FetchResult, fetch_datasheet
from layout_polish.onsite.identify import BoardInventory, identify_project
from layout_polish.parser.eprj3_loader import Eprj3Project


def apply_sheet(sheet_path: str | Path, out_dir: str | Path) -> dict:
    """Validate a sheet an agent wrote and wire it into ``out_dir``.

    Returns ``{"mpn": ..., "path": ...}``. Raises ``ConstraintSheetError``
    and writes nothing when validation fails.
    """
    sheet_path = Path(sheet_path)
    try:
        raw = json.loads(sheet_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConstraintSheetError(f"{sheet_path}: cannot read sheet: {exc}") from exc
    sheet = validate_extracted_sheet(raw)
    written = write_sheet(raw, out_dir)
    return {"mpn": sheet.mpn, "path": str(written)}


def wire_store(out_dir: str | Path) -> ConstraintSheetStore:
    """Load the generated sheets in ``out_dir`` as a store for M3/M5."""
    return ConstraintSheetStore.load_dir(out_dir)


def run_onsite(
    project: Eprj3Project,
    *,
    store: ConstraintSheetStore | None = None,
    work_dir: str | Path,
    out_dir: str | Path,
    do_fetch: bool = True,
) -> dict:
    """Run identify + fetch for a project; scaffold extraction work orders.

    Returns a JSON-serializable plan: the inventory plus, per missing-sheet
    model, its fetch outcome and (when a datasheet was downloaded) the path
    of the extraction work order the agent must complete per SOP.md. No
    sheet is written by this function -- extraction is the agent's job.
    """
    store = store if store is not None else ConstraintSheetStore.load_bundled()
    inventory = identify_project(project, store=store)
    work_dir = Path(work_dir)
    out_dir = Path(out_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    # Group missing-sheet chips by model (one sheet per chip, not per board).
    by_model: dict[str, dict] = {}
    for board in inventory.boards:
        for chip in board.chips:
            if chip.is_chip and chip.model and not chip.has_sheet:
                entry = by_model.setdefault(
                    chip.model, {"model": chip.model, "boards": [], "designators": []}
                )
                entry["boards"].append(board.board_title)
                entry["designators"].append(
                    f"{board.board_title}:{chip.designator}"
                )
    plan: dict = {
        "inventory": inventory.to_dict(),
        "out_dir": str(out_dir),
        "models": [],
    }
    for model in sorted(by_model):
        entry = by_model[model]
        item: dict = {
            "model": model,
            "boards": sorted(set(entry["boards"])),
            "designators": sorted(entry["designators"]),
            "fetch": None,
            "work_order": None,
            "status": "pending",
        }
        if do_fetch:
            fetch: FetchResult = fetch_datasheet(
                model, work_dir=work_dir / model.lower().replace(" ", "_")
            )
            item["fetch"] = fetch.to_dict()
            if fetch.status == "downloaded":
                order = scaffold_work_order(
                    model,
                    datasheet_title="",
                    datasheet_revision="",
                    datasheet_url=fetch.pdf_url or "",
                    pdf_path=fetch.pdf_path,
                    text_path=fetch.text_path,
                    board=", ".join(sorted(set(entry["boards"]))),
                    designators=sorted(entry["designators"]),
                )
                order.note = (
                    "Datasheet downloaded. Complete this extraction per "
                    "SOP.md (five stations, honesty rules), fill in the "
                    "datasheet title/revision from the PDF, then validate "
                    "and wire the sheet with `constraint-sheets write`."
                )
                order_path = work_dir / f"{model.lower().replace(' ', '_')}.work-order.json"
                order_path.write_text(order.to_json() + "\n", encoding="utf-8")
                item["work_order"] = str(order_path)
                item["status"] = "awaiting-extraction"
            else:
                item["status"] = "no-datasheet"
                item["note"] = fetch.note
        plan["models"].append(item)
    return plan
