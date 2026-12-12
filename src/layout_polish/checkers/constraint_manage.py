"""Constraint-sheet management: edit / delete / enable-disable / import /
export / show, plus version listing.

This is the CLI-facing management layer for the constraint-sheet store
(schema v2, see ``constraint_sheet.py``).  It works on plain JSON dicts
and always re-validates through ``ConstraintSheet.from_dict`` -- an edit
that breaks the schema is refused and the file on disk is left untouched.
Every successful mutation bumps the sheet's ``sheet_version`` so two
versions of the same device can never be silently mixed (loading a store
with two different datasheet revisions for one device fails loudly; see
``find_version_conflict``).

Design notes:
- Management never touches the bundled store in place: ``edit`` /
  ``delete`` / ``enable`` / ``disable`` take a store *directory* (a
  user copy, or a generated-sheets output dir) and rewrite the sheet
  file there.  Editing the bundled sheets shipped in the repo is a
  deliberate human act (edit the JSON in the repo and commit it).
- ``import`` copies a sheet file into a store directory after validation
  + version-conflict check against the sheets already there.
- ``export`` writes one sheet out of a store as a standalone JSON file.
- All paths are explicit CLI arguments; nothing here writes anywhere
  the caller did not name.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from layout_polish.checkers.constraint_sheet import (
    SCHEMA_VERSION,
    ConstraintSheet,
    ConstraintSheetError,
    ConstraintSheetStore,
    find_version_conflict,
    normalize_model,
)

__all__ = [
    "delete_constraint",
    "edit_constraint",
    "export_sheet",
    "find_sheet_path",
    "import_sheet",
    "list_sheets",
    "load_sheet_dict",
    "parse_updates",
    "save_sheet_dict",
    "set_constraint_enabled",
    "sheet_filename",
    "show_sheet",
]

# Fields a human may edit on one constraint (``check.<field>`` addresses
# a field inside the constraint's ``check`` dict, e.g. ``check.min_uF``).
EDITABLE_FIELDS = frozenset(
    {
        "requirement",
        "provenance",
        "constraint_type",
        "verification_capability",
        "confidence",
        "fix_permission",
        "enabled",
        "user_confirmed",
        "original_evidence",
        "related_components",
        "related_nets",
        "check.min_uF",
        "check.basis",
        "check.net_role",
        "check.typical_value_uF",
        "check.typical_input_cap_uF",
    }
)


def find_sheet_path(store_dir: str | Path, mpn: str) -> Path:
    """Locate the sheet file for an MPN inside a store directory.

    The file name usually matches :func:`sheet_filename`, but the scan
    reads each file's MPN instead of trusting the name, so a renamed
    file still resolves.  Raises ``ConstraintSheetError`` when no sheet
    in the directory has that MPN.
    """
    store_dir = Path(store_dir)
    if not store_dir.is_dir():
        raise ConstraintSheetError(f"constraint sheet directory not found: {store_dir}")
    for path in sorted(store_dir.glob("*.json")):
        try:
            raw = load_sheet_dict(path)
        except ConstraintSheetError:
            continue
        if normalize_model(str(raw.get("mpn", ""))) == normalize_model(mpn):
            return path
    raise ConstraintSheetError(f"no sheet for {mpn!r} in {store_dir}")


def sheet_filename(mpn: str) -> str:
    """File name for a sheet: normalized MPN, lower-case (same rule as
    the onsite pipeline's ``extract.sheet_filename``)."""
    name = normalize_model(mpn).lower()
    name = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in name)
    return f"{name}.json"


def load_sheet_dict(path: str | Path) -> dict:
    """Read + parse one sheet JSON file (loud on unreadable/invalid)."""
    path = Path(path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConstraintSheetError(f"{path}: cannot read sheet: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConstraintSheetError(f"{path}: sheet is not a JSON object")
    return raw


def save_sheet_dict(raw: dict, path: str | Path) -> Path:
    """Validate a sheet dict and write it (sorted keys, LF, UTF-8).

    The written file is always the normalized v2 form
    (``ConstraintSheet.to_dict``): a v1 input is migrated on write, so
    a managed store never silently keeps a v1 sheet.  Returns the
    written path.  Raises ``ConstraintSheetError`` and writes nothing
    when validation fails.
    """
    sheet = ConstraintSheet.from_dict(raw)  # strict v2 gate, incl. v1 migration
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(sheet.to_dict(), ensure_ascii=False, indent=2, sort_keys=True)
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return path


def _bump(raw: dict) -> dict:
    out = dict(raw)
    out["sheet_version"] = int(raw.get("sheet_version", 1)) + 1
    return out


def _find_constraint(raw: dict, constraint_id: str) -> dict:
    for c in raw.get("constraints") or ():
        if isinstance(c, dict) and c.get("id") == constraint_id:
            return c
    raise ConstraintSheetError(
        f"{raw.get('mpn', '?')}: no constraint {constraint_id!r} in this sheet"
    )


def _parse_value(text: str) -> Any:
    """Parse one ``--set FIELD=VALUE`` value: JSON when it parses
    (numbers, booleans, lists), else the raw string."""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def edit_constraint(
    raw: dict, constraint_id: str, updates: dict[str, Any]
) -> dict:
    """Apply ``updates`` (field -> value) to one constraint and return the
    new sheet dict (input untouched).  The sheet version is bumped and
    the result is validated -- an invalid edit raises and nothing is
    written (the caller writes only on success).

    ``updates`` keys are field names (``check.min_uF`` for check fields);
    anything outside :data:`EDITABLE_FIELDS` is refused.  Setting
    ``user_confirmed`` to true is how a human records confirmation of a
    constraint (e.g. after resolving a conflict).
    """
    out = json.loads(json.dumps(raw))  # deep copy, no aliasing
    constraint = _find_constraint(out, constraint_id)
    for field_name, value in updates.items():
        if field_name not in EDITABLE_FIELDS:
            raise ConstraintSheetError(
                f"{constraint_id}: field {field_name!r} is not editable "
                f"(editable: {sorted(EDITABLE_FIELDS)})"
            )
        if "." in field_name:
            head, tail = field_name.split(".", 1)
            check = constraint.get(head)
            if not isinstance(check, dict):
                raise ConstraintSheetError(
                    f"{constraint_id}: has no {head} dict to edit"
                )
            check[tail] = value
        else:
            constraint[field_name] = value
    out = _bump(out)
    ConstraintSheet.from_dict(out)  # validate before the caller writes
    return out


def parse_updates(pairs: list[str]) -> dict[str, Any]:
    """Parse ``--set FIELD=VALUE`` pairs (``FIELD=VALUE`` each)."""
    updates: dict[str, Any] = {}
    for pair in pairs:
        if "=" not in pair:
            raise ConstraintSheetError(
                f"--set expects FIELD=VALUE, got {pair!r}"
            )
        field_name, value = pair.split("=", 1)
        updates[field_name.strip()] = _parse_value(value.strip())
    return updates


def delete_constraint(raw: dict, constraint_id: str) -> dict:
    """Remove one constraint and return the new sheet dict (input
    untouched).  The sheet version is bumped and the result validated;
    deleting the last constraint of a station is allowed but reported
    by the caller (the store gate does not require station coverage --
    that gate belongs to the onsite extraction pipeline)."""
    out = json.loads(json.dumps(raw))
    constraints = [c for c in out.get("constraints") or () if c.get("id") != constraint_id]
    if len(constraints) == len(out.get("constraints") or ()):
        raise ConstraintSheetError(
            f"{out.get('mpn', '?')}: no constraint {constraint_id!r} in this sheet"
        )
    out["constraints"] = constraints
    out = _bump(out)
    ConstraintSheet.from_dict(out)
    return out


def set_constraint_enabled(raw: dict, constraint_id: str, enabled: bool) -> dict:
    """Enable/disable one constraint (a disabled constraint is validated
    but never checked).  Returns the new sheet dict; version bumped."""
    return edit_constraint(raw, constraint_id, {"enabled": enabled})


def list_sheets(store: ConstraintSheetStore) -> list[dict[str, Any]]:
    """One row per sheet: identity, revision, version, constraint counts."""
    rows: list[dict[str, Any]] = []
    for sheet in store.sheets:
        rows.append(
            {
                "mpn": sheet.mpn,
                "datasheet_revision": sheet.datasheet.get("revision", ""),
                "datasheet_title": sheet.datasheet.get("title", ""),
                "sheet_version": sheet.sheet_version,
                "constraints_total": len(sheet.constraints),
                "constraints_enabled": len(sheet.enabled_constraints()),
                "constraints_disabled": len(sheet.constraints)
                - len(sheet.enabled_constraints()),
            }
        )
    return rows


def show_sheet(store: ConstraintSheetStore, mpn: str) -> dict:
    """The full v2 JSON of one sheet, by MPN."""
    sheet = store.get_by_mpn(mpn)
    if sheet is None:
        raise ConstraintSheetError(f"no sheet for {mpn!r} in this store")
    return sheet.to_dict()


def import_sheet(sheet_path: str | Path, out_dir: str | Path) -> dict:
    """Validate a sheet file and copy it into a store directory.

    The sheet is migrated to v2 when it is v1.  A version conflict with
    a sheet already in ``out_dir`` (same device, different datasheet
    revision) refuses loudly and writes nothing.  Returns
    ``{"mpn": ..., "path": ...}``.
    """
    raw = load_sheet_dict(sheet_path)
    sheet = ConstraintSheet.from_dict(raw)  # validates (+ migrates v1)
    out_dir = Path(out_dir)
    existing: list[ConstraintSheet] = []
    if out_dir.is_dir():
        try:
            existing = ConstraintSheetStore.load_dir(out_dir).sheets
        except ConstraintSheetError as exc:
            raise ConstraintSheetError(f"{out_dir}: {exc}") from exc
    conflict = find_version_conflict(existing, sheet)
    if conflict is not None:
        raise ConstraintSheetError(
            "cannot import: version conflict in "
            f"{out_dir}: {conflict.mpn} {conflict.datasheet.get('revision', '')} "
            f"(sheet v{conflict.sheet_version}) is already there, but the "
            f"imported sheet is {sheet.mpn} "
            f"{sheet.datasheet.get('revision', '')} "
            f"(sheet v{sheet.sheet_version}). Two versions of the same "
            "device must never be silently mixed -- remove one first."
        )
    written = save_sheet_dict(sheet.to_dict(), out_dir / sheet_filename(sheet.mpn))
    return {"mpn": sheet.mpn, "path": str(written)}


def export_sheet(store: ConstraintSheetStore, mpn: str, out_path: str | Path) -> dict:
    """Write one sheet out of a store as a standalone JSON file.
    Returns ``{"mpn": ..., "path": ...}``."""
    raw = show_sheet(store, mpn)
    written = save_sheet_dict(raw, out_path)
    return {"mpn": raw["mpn"], "path": str(written)}
