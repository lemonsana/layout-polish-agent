"""Human role annotations for multilayer layer roles (limitations chunk 1).

Implements DESIGN-DISPATCH-BY-LAYER.md §12 (config-file separation, JSON,
stdlib only) for the §11.6 role model: the human may explicitly annotate a
layer's role, and the machine MUST accept that annotation as ground truth
for that layer. The machine's own inference still runs, and any
disagreement is reported as a structured finding (see
`layer_roles.RoleDisagreement`), never silently overwritten.

File format (JSON, stdlib `json` only)::

    {
      "version": 1,
      "overrides": {
        "15": {
          "role": "POWER_PLANE",
          "asserted_by": "designer name / handle",
          "asserted_at": "2026-12-10",
          "note": "why this layer is a power layer (optional)"
        },
        "16": "GROUND_PLANE"
      }
    }

- Top level is an object with an ``"overrides"`` mapping. ``"version"`` is
  optional (defaults to 1); any other version is rejected.
- Keys are layer ids as strings. A value is either a role string or an
  object with a ``"role"`` field plus optional ``"asserted_by"`` /
  ``"asserted_at"`` / ``"note"`` metadata. ``"role"`` is always required;
  the who/when metadata is strongly recommended (it is what makes a
  disagreement finding attributable) but not required, so a hand-written
  one-line annotation still loads.
- Validation (fail loudly, never silently ignore):
  - the file must exist (a missing file named explicitly is an error, not
    an empty annotation set -- only *passing no file at all* means "no
    annotations");
  - malformed JSON, a wrong top-level shape, an unknown role, or a
    non-string metadata field is rejected with the file path and the
    offending layer/value in the message;
  - a layer id must be a copper layer id (1, 2, or 15..46);
  - when the board's declared stackup is known, the layer must be one of
    its declared copper layers: annotating a layer that does not exist, or
    a role for a layer outside the declared layer count (e.g. L15 on a
    2-layer board), is rejected. When the stackup is unknown the id-range
    check is the only validation possible; that fact is recorded on the
    returned file object (``stackup_validated is False``) and surfaced in
    the role table's notes, so an unvalidated annotation is visible.

The 50% `POWER_PLANE` vs `SPLIT_POWER` threshold
(`layer_roles.POWER_SINGLE_NET_SHARE`) is a MACHINE-CHECK DEFAULT ONLY:
it decides what the machine infers, never what the human annotation says.
A human annotation that contradicts the machine's threshold-based role is
reported as a disagreement; the threshold value itself is unchanged.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from layout_polish.parser.stackup import Stackup

# Role vocabulary for the §11.6 role model. Canonical home is this module
# (the annotation file validates against it); `layer_roles` re-exports it.
LAYER_ROLES = (
    "SIGNAL", "GROUND_PLANE", "GROUND_PLANE_CUT", "POWER_PLANE", "SPLIT_POWER",
    "MIXED_SIGNAL_POUR", "MIXED_GND_ROUTING", "MIXED_POWER_GND",
    "UNUSED_DECLARED", "UNKNOWN",
)

CURRENT_VERSION = 1


class RoleOverrideError(ValueError):
    """A role-override file is missing, malformed, or invalid."""


@dataclass
class RoleOverride:
    """One human annotation: a layer's ground-truth role + who asserted it."""

    layer_id: int
    role: str
    asserted_by: str | None = None
    asserted_at: str | None = None
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "role": self.role,
            "asserted_by": self.asserted_by,
            "asserted_at": self.asserted_at,
            "note": self.note,
        }


@dataclass
class RoleOverrideFile:
    """A loaded (and validated) role-override file."""

    overrides: dict[int, RoleOverride] = field(default_factory=dict)
    source_path: str | None = None
    # False when no declared stackup was available at load time, so layer
    # existence could only be checked against the copper-id range.
    stackup_validated: bool = True

    def __len__(self) -> int:
        return len(self.overrides)

    def get(self, layer_id: int) -> RoleOverride | None:
        return self.overrides.get(layer_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_path": self.source_path,
            "stackup_validated": self.stackup_validated,
            "overrides": {str(lid): o.to_dict() for lid, o in sorted(self.overrides.items())},
        }


def _is_copper_layer(layer_id: int) -> bool:
    return layer_id in (1, 2) or 15 <= layer_id <= 46


def validate_override_layers(
    overrides: dict[int, RoleOverride],
    stackup: Stackup | None,
    *,
    source_desc: str,
) -> bool:
    """Check every annotated layer against the declared stackup.

    Returns True when the stackup was available and every layer was checked
    against it, False when the stackup was unknown (id-range check only).
    Raises `RoleOverrideError` on the first invalid layer.
    """
    if stackup is not None and stackup.completeness != "unknown":
        declared = stackup.copper_layers
        for lid in sorted(overrides):
            if lid not in declared:
                raise RoleOverrideError(
                    f"role override for layer {lid} ({source_desc}): layer is not "
                    f"in the declared stackup copper layers {declared}; annotating "
                    "a layer that does not exist, or a layer outside the declared "
                    "layer count, is rejected, not ignored"
                )
        return True
    for lid in sorted(overrides):
        if not _is_copper_layer(lid):
            raise RoleOverrideError(
                f"role override for layer {lid} ({source_desc}): {lid} is not a "
                "copper layer id (expected 1, 2, or 15..46)"
            )
    return False


def _parse_override(layer_id: int, value: Any, *, source_desc: str) -> RoleOverride:
    """Parse one ``layer -> role`` entry (string or object form)."""
    if isinstance(value, str):
        role, asserted_by, asserted_at, note = value, None, None, ""
    elif isinstance(value, dict):
        role = value.get("role")
        asserted_by = value.get("asserted_by")
        asserted_at = value.get("asserted_at")
        note = value.get("note", "")
        for field_name, field_value in (
            ("asserted_by", asserted_by),
            ("asserted_at", asserted_at),
            ("note", note),
        ):
            if field_value is not None and not isinstance(field_value, str):
                raise RoleOverrideError(
                    f"role override for layer {layer_id} ({source_desc}): "
                    f'"{field_name}" must be a string, got {field_value!r}'
                )
    else:
        raise RoleOverrideError(
            f"role override for layer {layer_id} ({source_desc}): value must be "
            f"a role string or an object with a \"role\" field, got {value!r}"
        )
    if not isinstance(role, str) or role not in LAYER_ROLES:
        raise RoleOverrideError(
            f"role override for layer {layer_id} ({source_desc}): unknown role "
            f"{role!r}; expected one of {list(LAYER_ROLES)}"
        )
    return RoleOverride(
        layer_id=layer_id, role=role,
        asserted_by=asserted_by, asserted_at=asserted_at, note=note or "",
    )


def load_role_overrides(
    path: str | Path | None,
    stackup: Stackup | None = None,
) -> RoleOverrideFile:
    """Load and validate a role-override JSON file.

    ``path is None`` means "no annotation file": returns an empty file
    object and changes nothing downstream. Any other problem -- missing
    file, malformed JSON, wrong shape, unknown role, invalid layer -- raises
    `RoleOverrideError` with the file path and the offending value.
    """
    if path is None:
        return RoleOverrideFile(overrides={}, source_path=None, stackup_validated=True)
    path = Path(path)
    source_desc = f"file {path}"
    try:
        raw_text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise RoleOverrideError(
            f"role override file not found: {path}; an explicitly named "
            "annotation file must exist (pass no file at all for 'no annotations')"
        ) from None
    except OSError as exc:
        raise RoleOverrideError(f"cannot read role override file {path}: {exc}") from exc
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise RoleOverrideError(
            f"role override file {path} is not valid JSON: {exc}"
        ) from exc
    if not isinstance(data, dict):
        raise RoleOverrideError(
            f"role override file {path}: top level must be a JSON object with an "
            f'"overrides" mapping, got {type(data).__name__}'
        )
    version = data.get("version", CURRENT_VERSION)
    if version != CURRENT_VERSION:
        raise RoleOverrideError(
            f"role override file {path}: unsupported version {version!r}; "
            f"expected {CURRENT_VERSION}"
        )
    raw_overrides = data.get("overrides")
    if not isinstance(raw_overrides, dict):
        raise RoleOverrideError(
            f"role override file {path}: missing or invalid \"overrides\" mapping; "
            'expected {"version": 1, "overrides": {"15": {"role": "...", ...}}}'
        )
    overrides: dict[int, RoleOverride] = {}
    for key, value in raw_overrides.items():
        try:
            layer_id = int(key)
        except (TypeError, ValueError):
            raise RoleOverrideError(
                f"role override file {path}: layer key {key!r} is not an integer layer id"
            ) from None
        if str(layer_id) != str(key).strip():
            raise RoleOverrideError(
                f"role override file {path}: layer key {key!r} is not a plain integer layer id"
            )
        overrides[layer_id] = _parse_override(layer_id, value, source_desc=source_desc)
    stackup_validated = validate_override_layers(overrides, stackup, source_desc=source_desc)
    return RoleOverrideFile(
        overrides=overrides, source_path=str(path), stackup_validated=stackup_validated,
    )
