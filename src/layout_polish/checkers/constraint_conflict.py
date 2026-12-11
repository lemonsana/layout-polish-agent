"""Conflict handling for constraint sheets: detect, show both sides, and
record human resolutions.

Three kinds of conflict are detected (a fourth -- two sheet versions of
one device -- is refused loudly at load time, see
``find_version_conflict`` in ``constraint_sheet.py``, and can never
reach this module):

1. ``device_vs_device`` -- one constraint records ``conflicting_values``
   (another datasheet revision says something different, e.g. the
   AMS1117 22uF vs 10uF output-capacitor discrepancy).  Both sides'
   evidence and revisions are shown; the canonical side is the sheet's
   own value, the other side is the recorded variant.
2. ``mandatory_override`` -- a user constraint tries to override a
   MANDATORY datasheet constraint.  The datasheet side wins unless a
   human explicitly confirms the override with a recorded reason.
3. ``device_override`` -- a user constraint overrides a RECOMMENDED or
   ADVISORY datasheet constraint.  Both sides are shown; the user side
   may win with a recorded confirmation.
4. ``generic_vs_user`` -- a user constraint overrides a generic rule
   default (e.g. M3's 5.0 mm decoupling distance).  Both sides are
   shown; the generic default wins unless confirmed.

Rules that are never bent silently:
- A user constraint must NOT auto-override a safety or manufacturing
  limit: MANDATORY datasheet constraints and hard safety rules win
  unless a human confirms with a recorded reason (``--confirm`` +
  ``--reason`` on ``resolve``).
- Every resolution is appended to a JSON resolution log (one entry per
  decision, with conflict id, decision, reason, decider and timestamp).
  The log is the processing record; ``conflicts`` re-derives the live
  conflicts and marks the ones the log already resolved.

User constraints live in a plain JSON file (``--user-constraints``):
a list of ``{id, target_mpn | target_designator | "generic",
parameter, kind, value, reason, confirmed, confirmed_by,
confirmed_at}``.  ``kind`` is ``device_override`` or
``generic_override``; ``parameter`` names what is overridden (a
constraint id for device overrides, a generic-rule key for generic
overrides).  The file is authored by the user (or by the ``user-add``
CLI subcommand); this module never invents a user constraint.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from layout_polish.checkers.constraint_sheet import (
    ConstraintSheet,
    ConstraintSheetError,
    ConstraintSheetStore,
)

__all__ = [
    "GENERIC_RULES",
    "Conflict",
    "UserConstraint",
    "apply_resolutions",
    "detect_conflicts",
    "load_resolution_log",
    "load_user_constraints",
    "resolve_conflict",
    "save_user_constraints",
]

# Generic rules with hard defaults.  A user constraint that changes one
# of these is a conflict (generic_vs_user), shown with both sides.
GENERIC_RULES: dict[str, dict[str, Any]] = {
    "m3_max_decouple_mm": {
        "default": 5.0,
        "description": "M3 去耦电容到芯片电源引脚的最大推荐距离（默认 5.0 mm）",
        "source": "M3 generic rule (audit_decoupling default)",
    },
    "m3_max_gnd_via_mm": {
        "default": 3.0,
        "description": "M3 电容 GND 焊盘到最近同网络地过孔的最大推荐距离（默认 3.0 mm）",
        "source": "M3 generic rule (audit_decoupling default)",
    },
    "m4_max_skew_mm": {
        "default": 2.0,
        "description": "M4 差分对最大允许线长差（默认 2.0 mm）",
        "source": "M4 generic rule (audit_diff_pairs default)",
    },
}


@dataclass
class UserConstraint:
    """One human-stated override, read from the user's JSON file."""

    id: str
    target_mpn: str | None = None
    target_designator: str | None = None
    kind: str = "device_override"  # device_override | generic_override
    parameter: str = ""  # constraint id (device) or generic-rule key
    value: Any = None
    reason: str = ""
    confirmed: bool = False
    confirmed_by: str = ""
    confirmed_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "target_mpn": self.target_mpn,
            "target_designator": self.target_designator,
            "kind": self.kind,
            "parameter": self.parameter,
            "value": self.value,
            "reason": self.reason,
            "confirmed": self.confirmed,
            "confirmed_by": self.confirmed_by,
            "confirmed_at": self.confirmed_at,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "UserConstraint":
        if not isinstance(raw, dict) or not raw.get("id"):
            raise ConstraintSheetError("user constraint needs an id")
        if raw.get("kind", "device_override") not in (
            "device_override",
            "generic_override",
        ):
            raise ConstraintSheetError(
                f"user constraint {raw.get('id')}: unknown kind "
                f"{raw.get('kind')!r}"
            )
        return cls(
            id=str(raw["id"]),
            target_mpn=raw.get("target_mpn"),
            target_designator=raw.get("target_designator"),
            kind=raw.get("kind", "device_override"),
            parameter=str(raw.get("parameter", "")),
            value=raw.get("value"),
            reason=str(raw.get("reason", "")),
            confirmed=bool(raw.get("confirmed", False)),
            confirmed_by=str(raw.get("confirmed_by", "")),
            confirmed_at=str(raw.get("confirmed_at", "")),
        )


@dataclass
class Conflict:
    """One detected conflict, with both sides' evidence."""

    conflict_id: str
    kind: str  # device_vs_device | mandatory_override | device_override | generic_vs_user
    title: str
    sides: list[dict[str, Any]]  # [{side, label, evidence, conditions}]
    requires_confirmation: bool
    winner: str | None = None  # datasheet | user | generic | variant | None
    resolution: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "conflict_id": self.conflict_id,
            "kind": self.kind,
            "title": self.title,
            "sides": self.sides,
            "requires_confirmation": self.requires_confirmation,
            "winner": self.winner,
        }
        if self.resolution is not None:
            out["resolution"] = self.resolution
        return out


def _conflict_id(kind: str, *parts: str) -> str:
    digest = hashlib.sha256(
        "|".join([kind, *[str(p) for p in parts]]).encode("utf-8")
    ).hexdigest()[:12]
    return f"{kind}-{digest}"


def load_user_constraints(path: str | Path) -> list[UserConstraint]:
    """Read a user-constraints JSON file (a list).  Missing file = no
    user constraints (not an error -- the file is optional)."""
    path = Path(path)
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConstraintSheetError(f"{path}: cannot read user constraints: {exc}") from exc
    if not isinstance(raw, list):
        raise ConstraintSheetError(f"{path}: user constraints must be a JSON list")
    return [UserConstraint.from_dict(item) for item in raw]


def save_user_constraints(path: str | Path, constraints: list[UserConstraint]) -> Path:
    """Write user constraints back (sorted keys, LF, UTF-8)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            [c.to_dict() for c in constraints],
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return path


def _sheet_for(uc: UserConstraint, store: ConstraintSheetStore) -> ConstraintSheet | None:
    if uc.target_mpn:
        return store.get(uc.target_mpn)
    return None


def detect_conflicts(
    store: ConstraintSheetStore,
    user_constraints: list[UserConstraint] | None = None,
) -> list[Conflict]:
    """Detect every conflict in a store, given the user's constraints.

    Deterministic and side-effect free: the same store + user file
    always yields the same conflict ids, so the resolution log can
    match them across runs.
    """
    conflicts: list[Conflict] = []
    user_constraints = list(user_constraints or [])

    # 1. device_vs_device: recorded variant disagreements inside a sheet.
    for sheet in store.sheets:
        for c in sheet.constraints:
            conflicting = c.get("conflicting_values") or []
            for entry in conflicting:
                conflicts.append(
                    Conflict(
                        conflict_id=_conflict_id(
                            "device_vs_device", sheet.mpn, c.get("id", ""), entry.get("revision", "")
                        ),
                        kind="device_vs_device",
                        title=(
                            f"{sheet.mpn} {c.get('id', '')}：两个数据手册版本"
                            "对同一要求说法不同"
                        ),
                        sides=[
                            {
                                "side": "datasheet",
                                "label": f"{sheet.mpn} {sheet.datasheet.get('revision', '')}（本单采用）",
                                "evidence": c.get("original_evidence") or c.get("requirement", ""),
                                "conditions": f"约束类型 {c.get('constraint_type', '')}；来源 {sheet.datasheet_ref(c)}",
                            },
                            {
                                "side": "variant",
                                "label": str(entry.get("revision", "")),
                                "evidence": str(entry.get("value", "")),
                                "conditions": f"来源 {entry.get('source', '')}",
                            },
                        ],
                        requires_confirmation=True,
                    )
                )

    # 2/3. user overrides of device constraints.
    for uc in user_constraints:
        if uc.kind != "device_override":
            continue
        sheet = _sheet_for(uc, store)
        if sheet is None:
            continue  # no sheet for this chip: nothing to conflict with
        constraint = sheet.constraint(uc.parameter)
        if constraint is None:
            continue  # unknown constraint id: not a conflict, just unmatched
        ctype = constraint.get("constraint_type", "ADVISORY")
        mandatory = ctype == "MANDATORY"
        conflicts.append(
            Conflict(
                conflict_id=_conflict_id(
                    "mandatory_override" if mandatory else "device_override",
                    sheet.mpn,
                    uc.parameter,
                    uc.id,
                ),
                kind="mandatory_override" if mandatory else "device_override",
                title=(
                    f"用户约束 {uc.id} 要覆盖 {sheet.mpn} 的"
                    f"{'强制（MANDATORY）' if mandatory else '建议'}约束 {uc.parameter}"
                ),
                sides=[
                    {
                        "side": "datasheet",
                        "label": f"{sheet.mpn} {sheet.datasheet.get('revision', '')}（{ctype}）",
                        "evidence": constraint.get("original_evidence")
                        or constraint.get("requirement", ""),
                        "conditions": (
                            f"provenance {constraint.get('provenance', '')}；"
                            f"来源 {sheet.datasheet_ref(constraint)}"
                        ),
                    },
                    {
                        "side": "user",
                        "label": f"用户约束 {uc.id}",
                        "evidence": f"改为 {uc.value!r}",
                        "conditions": uc.reason or "（未给理由）",
                    },
                ],
                requires_confirmation=True,
            )
        )

    # 4. user overrides of generic rules.
    for uc in user_constraints:
        if uc.kind != "generic_override":
            continue
        rule = GENERIC_RULES.get(uc.parameter)
        if rule is None:
            continue
        if uc.value == rule["default"]:
            continue  # agrees with the default: no conflict
        conflicts.append(
            Conflict(
                conflict_id=_conflict_id(
                    "generic_vs_user", uc.parameter, uc.id
                ),
                kind="generic_vs_user",
                title=f"用户约束 {uc.id} 要改通用规则 {uc.parameter} 的默认值",
                sides=[
                    {
                        "side": "generic",
                        "label": "通用规则默认值",
                        "evidence": f"{uc.parameter} = {rule['default']}",
                        "conditions": f"{rule['description']}；{rule['source']}",
                    },
                    {
                        "side": "user",
                        "label": f"用户约束 {uc.id}",
                        "evidence": f"改为 {uc.value!r}",
                        "conditions": uc.reason or "（未给理由）",
                    },
                ],
                requires_confirmation=True,
            )
        )
    return conflicts


def load_resolution_log(path: str | Path) -> list[dict[str, Any]]:
    """Read a conflict-resolution log (a JSON list).  Missing file =
    no resolutions yet."""
    path = Path(path)
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConstraintSheetError(f"{path}: cannot read resolution log: {exc}") from exc
    if not isinstance(raw, list):
        raise ConstraintSheetError(f"{path}: resolution log must be a JSON list")
    return raw


def apply_resolutions(
    conflicts: list[Conflict], log_entries: list[dict[str, Any]]
) -> list[Conflict]:
    """Mark the conflicts a resolution log already decided (by id)."""
    by_id = {e.get("conflict_id"): e for e in log_entries if isinstance(e, dict)}
    for conflict in conflicts:
        entry = by_id.get(conflict.conflict_id)
        if entry is not None:
            conflict.resolution = entry
            conflict.winner = str(entry.get("decision", ""))
    return conflicts


def resolve_conflict(
    log_path: str | Path,
    conflict_id: str,
    decision: str,
    reason: str,
    decided_by: str = "",
    *,
    confirm: bool = False,
    conflict_kind: str = "",
) -> dict[str, Any]:
    """Append one resolution to the log and return the entry.

    ``decision`` is the winning side: ``datasheet`` | ``user`` |
    ``generic`` | ``variant``.  A user-side win always requires
    ``confirm=True`` AND a non-empty ``reason`` -- and for a
    ``mandatory_override`` conflict (a MANDATORY datasheet constraint,
    i.e. a safety / manufacturing limit) the confirmation is the only
    thing that lets the user side win at all: without it the datasheet
    side stands.  The caller passes the conflict kind so the refusal
    can name it.
    """
    if not reason.strip():
        raise ConstraintSheetError("resolve requires a non-empty --reason (recorded)")
    if decision not in ("datasheet", "user", "generic", "variant"):
        raise ConstraintSheetError(
            f"unknown decision {decision!r} (want datasheet|user|generic|variant)"
        )
    if decision == "user" and not confirm:
        if conflict_kind == "mandatory_override":
            raise ConstraintSheetError(
                "refusing to override a MANDATORY datasheet constraint "
                f"({conflict_id}) without explicit human confirmation: a "
                "safety / manufacturing limit must not be auto-overridden. "
                "Re-run with --confirm and a recorded --reason."
            )
        raise ConstraintSheetError(
            "overriding with the user side requires --confirm: a user "
            "constraint must not silently override a datasheet or generic "
            "rule. Re-run with --confirm and a recorded --reason."
        )
    entry: dict[str, Any] = {
        "conflict_id": conflict_id,
        "decision": decision,
        "reason": reason,
        "decided_by": decided_by,
        "decided_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    log_path = Path(log_path)
    entries = load_resolution_log(log_path)
    entries.append(entry)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(
        json.dumps(entries, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return entry
