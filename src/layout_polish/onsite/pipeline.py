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
from layout_polish.egress import authorize_egress
from layout_polish.execution_token import fingerprint_paths
from layout_polish.onsite.fetch import (
    FetchResult,
    fetch_datasheet,
    onsite_egress_manifest,
    outbound_destinations,
)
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
    do_fetch: bool = False,
    allow_outbound: bool = False,
    egress_confirmation_ids=None,
    audit_log=None,
    entrypoint: str = "onsite",
    http_get=None,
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
    # P1-14: plan is local-only by default.  The egress manifest lists
    # the exact identifiers + domains a fetch WOULD query; fetching
    # requires confirmation / explicit authorization, and queries carry
    # identifiers only (never project/designators/quantities/BOM combo).
    models_sorted = sorted(by_model)
    destinations: list[str] = []
    for model in models_sorted:
        for dest in outbound_destinations(model):
            if dest not in destinations:
                destinations.append(dest)
    fingerprint = fingerprint_paths(
        [pcb.pcb_path for pcb in getattr(project, "pcbs", [])]) \
        if getattr(project, "pcbs", None) else "no-project"
    manifest = onsite_egress_manifest(
        models_sorted, destinations=destinations,
        project_fingerprint=fingerprint) if models_sorted else None
    fetch_authorized = False
    if do_fetch and manifest is not None and http_get is None:
        decision = authorize_egress(
            manifest, explicit=bool(allow_outbound),
            confirmation_ids=egress_confirmation_ids,
            entrypoint=entrypoint, audit_log=audit_log)
        fetch_authorized = bool(decision["allowed"])
    elif do_fetch:
        fetch_authorized = True  # injected transport = no real egress
    plan: dict = {
        "inventory": inventory.to_dict(),
        "out_dir": str(out_dir),
        "models": [],
        "egress_manifest": manifest,
        "egress_confirmation_required": bool(
            do_fetch and manifest is not None and not fetch_authorized),
        "fetch_requested": bool(do_fetch),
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
        if do_fetch and not fetch_authorized:
            item["status"] = "pending-egress-confirmation"
            item["note"] = ("Outbound query not confirmed: zero requests sent. "
                            "Confirm the egress manifest or pass explicit "
                            "authorization, then re-run with fetch enabled.")
        elif do_fetch:
            fetch: FetchResult = fetch_datasheet(
                model, work_dir=work_dir / model.lower().replace(" ", "_"),
                http_get=http_get, allow_outbound=True,
                audit_log=audit_log, entrypoint=entrypoint,
                project_fingerprint=fingerprint,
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
