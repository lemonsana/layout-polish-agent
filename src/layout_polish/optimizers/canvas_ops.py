"""Deterministic Live Canvas operation builders for JLCEDA Pro V4.1.123+.

Maps `.epcb2` optimizer outputs (M1 silkscreen, M1 pin labels, M2 chamfer) to structured
`canvas_ops` payloads consumable by `eda.pcb_PrimitiveAttribute.modify`,
`eda.pcb_PrimitiveString.create`, `eda.pcb_PrimitiveLine.modify` / `create`, and
`eda.pcb_PrimitivePour.rebuildAllCopperRegions` inside an atomic command group.

All coordinates are in JLCEDA Pro data-origin space (mil, no Y flip), matching both
`.epcb2` records and `eda.pcb_Primitive*` / `eda.pcb_Document.navigateToCoordinates`.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

LIVE_CANVAS_OPS_SCHEMA = "live-canvas-ops-v1"

# Verified via `lceda-pro doc api --class-name IPCB_PrimitiveAttributeModifyOptions`
# and `lceda-pro doc format --type-name EAlign` (JLCEDA Pro V4.1.123).
ALIGN_MODE_TO_EDA_ENUM: dict[str, int] = {
    "LEFT_TOP": 1,
    "LEFT_MIDDLE": 2,
    "LEFT_BOTTOM": 3,
    "CENTER_TOP": 4,
    "CENTER_MIDDLE": 5,
    "CENTER": 5,
    "CENTER_BOTTOM": 6,
    "RIGHT_TOP": 7,
    "RIGHT_MIDDLE": 8,
    "RIGHT_BOTTOM": 9,
}

EDA_ENUM_TO_ALIGN_MODE: dict[int, str] = {
    1: "LEFT_TOP",
    2: "LEFT_MIDDLE",
    3: "LEFT_BOTTOM",
    4: "CENTER_TOP",
    5: "CENTER_MIDDLE",
    6: "CENTER_BOTTOM",
    7: "RIGHT_TOP",
    8: "RIGHT_MIDDLE",
    9: "RIGHT_BOTTOM",
}


def origin_to_eda_align_mode(origin: str | int | None, default: int = 3) -> int:
    """Convert `.epcb2` `EAlign` string (or int enum) to `EPCB_PrimitiveStringAlignMode` (1..9)."""
    if isinstance(origin, int) and 1 <= origin <= 9:
        return origin
    key = str(origin or "").strip().upper()
    return ALIGN_MODE_TO_EDA_ENUM.get(key, default)


def canvas_ops_payload_hash(ops: dict[str, Any]) -> str:
    """Idempotency fingerprint of a ``canvas_ops`` payload (CONTRACT_R2 §1).

    Canonical JSON (``sort_keys=True``, compact separators, ``ensure_ascii=False``)
    over all keys except ``batch_id`` and ``payload_hash`` themselves, then
    sha256 hex. The Bridge recomputes this after stamping ``pcb_uuid`` /
    ``batch_id``, so builders stamp a preliminary value here.
    """
    clean = {k: v for k, v in ops.items() if k not in ("batch_id", "payload_hash", "execution_token")}
    canonical = json.dumps(clean, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _new_batch_id() -> str:
    """Fresh idempotency key for one `canvas_ops` batch (LC-08).

    The key travels with the payload: a retry of the *same* payload reuses
    the same batch id, so the Live Canvas apply side can return the first
    result instead of re-creating strings/lines. A re-run of the command
    builds a new payload and therefore a new batch id.
    """
    return uuid.uuid4().hex


def build_silkscreen_canvas_ops(actions: list[Any]) -> dict[str, Any]:
    """Build deterministic `canvas_ops` for M1 silkscreen designator re-layout."""
    modify_attributes: list[dict[str, Any]] = []
    for act in actions:
        origin = str(getattr(act, "origin", "LEFT_BOTTOM") or "LEFT_BOTTOM")
        mirror = bool(getattr(act, "mirror", False))
        parent_id = str(getattr(act, "component_id", "") or "")
        modify_attributes.append(
            {
                "primitiveId": str(act.attr_id),
                "parentPrimitiveId": parent_id,
                "designator": str(act.designator),
                "oldX": round(float(act.old_x), 4),
                "oldY": round(float(act.old_y), 4),
                # R4-01: reconcile's isOld branch must compare ALL fields
                # the op sets, symmetric with isNew. The old values are
                # recorded here so a rollback can actually be proven;
                # without them a field-only op (e.g. fontSize 45->60 with
                # unchanged coordinates) whose value drifts externally
                # would be misjudged as ROLLBACK_VERIFIED. M1 never
                # changes layer/mirror, so old == new for those two.
                "oldRotation": round(float(act.old_angle), 4),
                "oldFontSize": round(float(act.old_font_size), 4),
                "oldLineWidth": round(float(act.old_stroke_width), 4),
                "oldLayer": int(act.layer_id),
                "oldMirror": mirror,
                "x": round(float(act.new_x), 4),
                "y": round(float(act.new_y), 4),
                "rotation": round(float(act.new_angle), 4),
                "fontSize": round(float(act.new_font_size), 4),
                "lineWidth": round(float(act.new_stroke_width), 4),
                "alignMode": origin_to_eda_align_mode(origin),
                "origin": origin,
                "layer": int(act.layer_id),
                "mirror": mirror,
            }
        )
    ops: dict[str, Any] = {
        "schema_version": LIVE_CANVAS_OPS_SCHEMA,
        "command": "silkscreen",
        "command_group_name": "LayoutPolish M1 丝印无碰撞重排",
        "coordinate_space": "data_origin_mil",
        # LC-07/LC-08: pcb_uuid is stamped by the Bridge from the live
        # snapshot when the ops are served ("" here = unknown, apply side
        # only enforces the check when a non-empty uuid is present).
        "pcb_uuid": "",
        "batch_id": _new_batch_id(),
        "modify_attributes": modify_attributes,
        "create_strings": [],
        "modify_lines": [],
        "create_lines": [],
        "create_vias": [],
        "rebuild_pours": False,
        "affected_pour_layers": [],
        "total_ops": len(modify_attributes),
    }
    ops["payload_hash"] = canvas_ops_payload_hash(ops)
    return ops


def build_pin_labels_canvas_ops(placed: list[Any]) -> dict[str, Any]:
    """Build deterministic `canvas_ops` for M1 header/interface functional pin silkscreen labels."""
    create_strings: list[dict[str, Any]] = []
    for item in placed:
        layer_id = int(item.layer_id)
        create_strings.append(
            {
                "designator": str(item.designator),
                "pinNumber": str(item.pin_number),
                "net": str(item.net_name or ""),
                "layer": layer_id,
                "x": round(float(item.x), 4),
                "y": round(float(item.y), 4),
                "text": str(item.label),
                "fontFamily": "default",
                "fontSize": round(float(item.font_size), 4),
                "lineWidth": round(float(item.stroke_width), 4),
                "rotation": round(float(item.angle), 4),
                "alignMode": 3,  # EPCB_PrimitiveStringAlignMode.LEFT_BOTTOM
                "origin": "LEFT_BOTTOM",
                "reverse": False,
                "expansion": 0,
                "mirror": bool(layer_id == 4),
                "primitiveLock": False,
            }
        )
    ops = {
        "schema_version": LIVE_CANVAS_OPS_SCHEMA,
        "command": "pin-labels",
        "command_group_name": "LayoutPolish M1 排针功能标脚",
        "coordinate_space": "data_origin_mil",
        "pcb_uuid": "",
        "batch_id": _new_batch_id(),
        "modify_attributes": [],
        "create_strings": create_strings,
        "modify_lines": [],
        "create_lines": [],
        "create_vias": [],
        "rebuild_pours": False,
        "affected_pour_layers": [],
        "total_ops": len(create_strings),
    }
    ops["payload_hash"] = canvas_ops_payload_hash(ops)
    return ops


def build_chamfer_canvas_ops(
    modify_lines: list[dict[str, Any]],
    create_lines: list[dict[str, Any]],
    affected_pours: list[Any],
) -> dict[str, Any]:
    """Build deterministic `canvas_ops` for M2 safe 45-degree chamfering."""
    has_changes = bool(modify_lines or create_lines)
    pour_layers = sorted({int(p.layer_id) for p in affected_pours if getattr(p, "layer_id", None) is not None})
    rebuild_pours = bool(has_changes and len(affected_pours) > 0)
    ops = {
        "schema_version": LIVE_CANVAS_OPS_SCHEMA,
        "command": "chamfer",
        "command_group_name": "LayoutPolish M2 安全 45° 倒角",
        "coordinate_space": "data_origin_mil",
        "pcb_uuid": "",
        "batch_id": _new_batch_id(),
        "modify_attributes": [],
        "create_strings": [],
        "modify_lines": list(modify_lines),
        "create_lines": list(create_lines),
        "create_vias": [],
        "rebuild_pours": rebuild_pours,
        "affected_pour_layers": pour_layers,
        "total_ops": len(modify_lines) + len(create_lines),
    }
    ops["payload_hash"] = canvas_ops_payload_hash(ops)
    return ops


def build_gnd_vias_canvas_ops(
    placed: list[Any],
    pour_layers: list[int],
) -> dict[str, Any]:
    """Build deterministic `canvas_ops` for M3/M5 safe capacitor GND via placement."""
    create_vias: list[dict[str, Any]] = []
    create_lines: list[dict[str, Any]] = []
    for item in placed:
        create_vias.append(
            {
                "viaId": str(item.via_id),
                "designator": str(item.designator),
                "padNum": str(item.pad_num),
                "net": str(item.net_name),
                "x": round(float(item.via_x), 4),
                "y": round(float(item.via_y), 4),
                "viaDiameter": round(float(item.via_diameter_mil), 4),
                "holeDiameter": round(float(item.hole_diameter_mil), 4),
            }
        )
        if item.fanout_line_id:
            create_lines.append(
                {
                    "lineId": str(item.fanout_line_id),
                    "net": str(item.net_name),
                    "layer": int(item.layer_id),
                    "startX": round(float(item.pad_x), 4),
                    "startY": round(float(item.pad_y), 4),
                    "endX": round(float(item.via_x), 4),
                    "endY": round(float(item.via_y), 4),
                    "lineWidth": round(float(item.fanout_width_mil), 4),
                }
            )
    ops = {
        "schema_version": LIVE_CANVAS_OPS_SCHEMA,
        "command": "gnd-vias",
        "command_group_name": "LayoutPolish M3/M5 电容就近补打地过孔",
        "coordinate_space": "data_origin_mil",
        # NOTE (LC-01): `create_vias` below is intentionally kept in the
        # payload: the Studio preview renders it and disk writeback uses it.
        # The Live Canvas apply side explicitly REJECTS any payload carrying
        # create_vias (pcb_PrimitiveVia.create is unverified in lceda-pro
        # doc api; see server/static/app.js and dist/index.js) instead of
        # silently dropping the vias and reporting ok:true.
        "pcb_uuid": "",
        "batch_id": _new_batch_id(),
        "modify_attributes": [],
        "create_strings": [],
        "modify_lines": [],
        "create_lines": create_lines,
        "create_vias": create_vias,
        "rebuild_pours": bool(create_vias and pour_layers),
        "affected_pour_layers": sorted(set(int(lid) for lid in pour_layers)),
        "total_ops": len(create_vias) + len(create_lines),
    }
    ops["payload_hash"] = canvas_ops_payload_hash(ops)
    return ops
