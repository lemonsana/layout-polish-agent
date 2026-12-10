"""PCB stackup parsing from JLCEDA Pro `.eprj3` log records (Phase 2).

Reads the `LAYER_PHYS` (material / thickness / `zIndex` physical order) and
`PREFERENCE.preferenceConfig` (stackup template code) records that the loader
otherwise discards, and builds the single `Stackup` data structure consumed
by the multilayer layer-role identification (`checkers/layer_roles.py`) and,
later, by the stackup-aware M5 work.

Rules (ARCH-REVIEW.md Q3 / DESIGN-DISPATCH-BY-LAYER.md §11.6.4):
- Physical order comes from `zIndex` only, never from layerId numeric size.
  (`zIndex` values differ between file generations -- small dense numbers on
  new-format files, sparse 1000/9000-style values on old-format samples --
  but ascending `zIndex` is the physical top-to-bottom order in both.)
- `LAYER_PHYS.permittivity` / `lossTangent` are 0/null on real boards; the
  dielectric constant is therefore always reported as unknown. Dk lives only
  in the material string (e.g. ``7628 RC49%``) and is never read from those
  fields (review defect E11).
- Missing or unparseable stackup info is marked `incomplete` / `unknown`,
  never guessed and never filled in from a template code.
- The template code is recorded verbatim only. Matching the measured stack
  against a published template library (M6a) is later work, not done here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# Copper layer ids in EasyEDA Pro: 1 = Top, 2 = Bottom, 15..46 = inner.
COPPER_LAYER_IDS = frozenset((1, 2)) | frozenset(range(15, 47))

# LAYER_PHYS record ids >= 361 are substrate / dielectric layers.
DIELECTRIC_PHYS_ID_MIN = 361

_KIND_BY_LAYER_TYPE = {
    "TOP": "copper",
    "BOTTOM": "copper",
    "SIGNAL": "copper",
    "SUBSTRATE": "dielectric",
    "TOP_SOLDER_MASK": "solder_mask",
    "BOT_SOLDER_MASK": "solder_mask",
    "TOP_SILK": "silkscreen",
    "BOT_SILK": "silkscreen",
    "TOP_PASTE_MASK": "paste",
    "BOT_PASTE_MASK": "paste",
}


def _as_float(value: Any) -> float | None:
    """Return `value` as a float, or None when it is missing / not numeric."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> int | None:
    """Return `value` as an int, or None when it is missing / not integral."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _clean_material(value: Any) -> str | None:
    """Return a stripped material string, or None when it is empty / missing."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


@dataclass
class StackupLayer:
    """One physical layer of the stackup, in `zIndex` (top-to-bottom) order."""

    phys_id: int
    kind: str  # "copper" | "dielectric" | "solder_mask" | "silkscreen" | "paste" | "other"
    layer_id: int | None  # copper layer id (1/2/15..46) when kind == "copper"
    material: str | None
    thickness_mil: float | None
    z_index: int | None
    permittivity_raw: float | None  # recorded verbatim; NEVER used as Dk (E11)
    loss_tangent_raw: float | None  # recorded verbatim; never used as Df
    layer_type: str | None  # LAYER.layerType (TOP/BOTTOM/SIGNAL/SUBSTRATE/...)
    layer_name: str | None  # LAYER.layerName (Top Layer / Inner1 / ...)
    use: bool | None  # LAYER.use flag

    def to_dict(self) -> dict[str, Any]:
        return {
            "phys_id": self.phys_id,
            "kind": self.kind,
            "layer_id": self.layer_id,
            "material": self.material,
            "thickness_mil": self.thickness_mil,
            "z_index": self.z_index,
            "permittivity_raw": self.permittivity_raw,
            "loss_tangent_raw": self.loss_tangent_raw,
            "layer_type": self.layer_type,
            "layer_name": self.layer_name,
            "use": self.use,
        }


@dataclass
class Stackup:
    """Declared physical stackup of one PCB, or its explicit absence.

    `completeness` is "complete" only when every copper layer and every
    dielectric layer between the outer copper layers has a usable `zIndex`
    and a positive thickness (dielectrics additionally need a material
    string); "incomplete" when `LAYER_PHYS` records exist but fail those
    checks; "unknown" when the file carries no `LAYER_PHYS` records at all.
    `dielectric_constant` is always None: no usable Dk value exists in the
    file (see module docstring, E11).
    """

    layers: list[StackupLayer] = field(default_factory=list)
    copper_layers: list[int] = field(default_factory=list)  # zIndex order
    unresolved_copper_layers: list[int] = field(default_factory=list)
    total_thickness_mil: float | None = None
    template_code: str | None = None
    template_status: str = "absent"  # "declared" | "absent"
    completeness: str = "unknown"  # "complete" | "incomplete" | "unknown"
    missing: list[str] = field(default_factory=list)
    dielectric_constant: float | None = None
    dielectric_constant_note: str = (
        "unknown: LAYER_PHYS.permittivity is 0/null on real boards; "
        "Dk exists only inside the material string and is not parsed as a number"
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "layers": [layer.to_dict() for layer in self.layers],
            "copper_layers": list(self.copper_layers),
            "unresolved_copper_layers": list(self.unresolved_copper_layers),
            "total_thickness_mil": self.total_thickness_mil,
            "template_code": self.template_code,
            "template_status": self.template_status,
            "completeness": self.completeness,
            "missing": list(self.missing),
            "dielectric_constant": self.dielectric_constant,
            "dielectric_constant_note": self.dielectric_constant_note,
        }


def _classify_phys_layer(
    phys_id: int, data: dict[str, Any], layer_record: dict[str, Any] | None
) -> StackupLayer:
    """Build one `StackupLayer` from a `LAYER_PHYS` record + its `LAYER` row."""
    layer_type = None
    layer_name = None
    use: bool | None = None
    if layer_record:
        raw_type = layer_record.get("layerType")
        layer_type = str(raw_type) if raw_type is not None else None
        raw_name = layer_record.get("layerName")
        layer_name = str(raw_name) if raw_name is not None else None
        raw_use = layer_record.get("use")
        use = bool(raw_use) if isinstance(raw_use, bool) else None

    kind = _KIND_BY_LAYER_TYPE.get(layer_type or "")
    if kind is None:
        if phys_id in COPPER_LAYER_IDS:
            kind = "copper"
        elif phys_id >= DIELECTRIC_PHYS_ID_MIN:
            kind = "dielectric"
        else:
            kind = "other"
    layer_id = phys_id if kind == "copper" else None
    return StackupLayer(
        phys_id=phys_id,
        kind=kind,
        layer_id=layer_id,
        material=_clean_material(data.get("material")),
        thickness_mil=_as_float(data.get("thickness")),
        z_index=_as_int(data.get("zIndex")),
        permittivity_raw=_as_float(data.get("permittivity")),
        loss_tangent_raw=_as_float(data.get("lossTangent")),
        layer_type=layer_type,
        layer_name=layer_name,
        use=use,
    )


def build_stackup(
    layer_phys: dict[int, dict[str, Any]],
    preference_data: dict[str, Any] | None,
    layers: dict[int, dict[str, Any]],
) -> Stackup:
    """Build a `Stackup` from raw `LAYER_PHYS` / `PREFERENCE` / `LAYER` data.

    `layer_phys` maps `LAYER_PHYS` record id (second element) to its data
    dict; `preference_data` is the `PREFERENCE` record data (or None);
    `layers` is the parsed `PcbModel.layers` table for cross-checking
    `layerType` / `layerName` / `use`.
    """
    template_code: str | None = None
    if preference_data:
        template_code = _clean_material(preference_data.get("preferenceConfig"))

    if not layer_phys:
        return Stackup(
            template_code=template_code,
            template_status="declared" if template_code else "absent",
            completeness="unknown",
            missing=["no LAYER_PHYS records in file"],
        )

    parsed = [
        _classify_phys_layer(phys_id, data, layers.get(phys_id))
        for phys_id, data in sorted(layer_phys.items())
    ]
    # Physical order is zIndex ascending; records without a usable zIndex go
    # last and are excluded from the ordered copper list (never guessed).
    parsed.sort(key=lambda layer: (layer.z_index is None, layer.z_index if layer.z_index is not None else 0))

    missing: list[str] = []
    seen_z: dict[int, int] = {}
    for layer in parsed:
        if layer.z_index is None:
            missing.append(f"LAYER_PHYS {layer.phys_id}: missing zIndex")
        elif layer.z_index in seen_z:
            missing.append(
                f"duplicate zIndex {layer.z_index} (LAYER_PHYS {seen_z[layer.z_index]} and {layer.phys_id})"
            )
        else:
            seen_z[layer.z_index] = layer.phys_id

    copper_layers: list[int] = []
    unresolved_copper: list[int] = []
    for layer in parsed:
        if layer.kind != "copper" or layer.layer_id is None:
            continue
        if layer.z_index is None:
            unresolved_copper.append(layer.layer_id)
            continue
        copper_layers.append(layer.layer_id)
        if layer.thickness_mil is None or layer.thickness_mil <= 0:
            missing.append(f"copper layer {layer.layer_id}: missing thickness")

    if not copper_layers and not unresolved_copper:
        missing.append("no copper layers in LAYER_PHYS records")

    # Dielectric completeness only matters between the outer copper layers.
    thickness_ok = True
    for layer in parsed:
        if layer.kind in ("copper", "dielectric"):
            if layer.thickness_mil is None or layer.thickness_mil <= 0:
                thickness_ok = False
    if copper_layers:
        positions = [i for i, layer in enumerate(parsed) if layer.layer_id in (copper_layers[0], copper_layers[-1])]
        first_cu, last_cu = min(positions), max(positions)
        for layer in parsed[first_cu : last_cu + 1]:
            if layer.kind != "dielectric":
                continue
            if layer.material is None:
                missing.append(f"dielectric LAYER_PHYS {layer.phys_id}: missing material")

    total_thickness: float | None = None
    if thickness_ok:
        total_thickness = sum(
            layer.thickness_mil or 0.0
            for layer in parsed
            if layer.kind in ("copper", "dielectric") and layer.thickness_mil
        )

    return Stackup(
        layers=parsed,
        copper_layers=copper_layers,
        unresolved_copper_layers=sorted(unresolved_copper),
        total_thickness_mil=total_thickness,
        template_code=template_code,
        template_status="declared" if template_code else "absent",
        completeness="complete" if not missing else "incomplete",
        missing=missing,
    )
