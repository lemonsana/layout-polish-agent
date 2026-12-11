"""Render one logged canvas op as a diff-view entry.

Companion to :mod:`layout_polish.diff_view`: this module knows the
``canvas_ops`` v1 payload shape (``modify_attributes``,
``create_strings``, ``modify_lines``, ``create_lines``, ``create_vias``)
and nothing else. Every value in a rendered entry comes from the op's
own fields — before values from its ``old*`` fields, after values from
its new fields. A ``create_*`` op has no before (it did not exist).
An op kind this module does not know is reported via
``unrendered_keys`` by :func:`iter_ops`, never silently dropped.

Stdlib only. Pure functions over plain dicts.
"""

from __future__ import annotations

from typing import Any

# canvas_ops list keys this view renders. Any other list-valued key in a
# payload is reported under ``unrendered_keys`` instead of being silently
# ignored — the view must never pretend a logged op does not exist.
KNOWN_OP_LISTS = (
    "modify_attributes",
    "create_strings",
    "modify_lines",
    "create_lines",
    "create_vias",
)


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _fmt(value: float) -> str:
    return f"{value:.2f}"


def _fmt_xy(x: float, y: float) -> str:
    return f"({_fmt(x)}, {_fmt(y)})"


def _changed(old: float, new: float, tol: float = 0.001) -> bool:
    return abs(old - new) > tol


def _render_modify_attributes(op: dict[str, Any], command: str) -> dict[str, Any]:
    des = str(op.get("designator") or "")
    old = {
        "x": _num(op.get("oldX")),
        "y": _num(op.get("oldY")),
        "angle": _num(op.get("oldRotation")),
        "font_size": _num(op.get("oldFontSize")),
        "line_width": _num(op.get("oldLineWidth")),
    }
    new = {
        "x": _num(op.get("x")),
        "y": _num(op.get("y")),
        "angle": _num(op.get("rotation")),
        "font_size": _num(op.get("fontSize")),
        "line_width": _num(op.get("lineWidth")),
    }
    parts = [f"{des} 丝印" if des else "丝印"]
    moved = (
        _changed(old["x"], new["x"])
        or _changed(old["y"], new["y"])
        or _changed(old["angle"], new["angle"])
    )
    if _changed(old["x"], new["x"]) or _changed(old["y"], new["y"]):
        parts.append(f"{_fmt_xy(old['x'], old['y'])} → {_fmt_xy(new['x'], new['y'])}")
    if _changed(old["angle"], new["angle"]):
        parts.append(f"角度 {old['angle']:.1f}°→{new['angle']:.1f}°")
    if _changed(old["font_size"], new["font_size"]):
        parts.append(f"字号 {old['font_size']:.1f}→{new['font_size']:.1f}mil")
    if _changed(old["line_width"], new["line_width"]):
        parts.append(f"线宽 {old['line_width']:.1f}→{new['line_width']:.1f}mil")
    detail = "，".join(parts) if len(parts) > 1 else f"{parts[0]} 无变化（前后值相同）"
    return {
        # Kind follows the op's own fields: a pose change is a move;
        # a font/line-width-only change is a modification.
        "kind": "moved" if moved else "modified",
        "op": "modify_attributes",
        "object": des,
        "target_id": str(op.get("primitiveId") or ""),
        "command": command,
        "before": old,
        "after": new,
        "detail": detail,
    }


def _render_create_string(op: dict[str, Any], command: str) -> dict[str, Any]:
    des = str(op.get("designator") or "")
    pin = str(op.get("pinNumber") or "")
    text = str(op.get("text") or "")
    x, y = _num(op.get("x")), _num(op.get("y"))
    who = f"{des}-{pin}" if des and pin else (des or text)
    return {
        "kind": "added",
        "op": "create_strings",
        "object": who,
        "target_id": "",
        "command": command,
        "before": None,
        "after": {
            "text": text,
            "x": x,
            "y": y,
            "angle": _num(op.get("rotation")),
            "font_size": _num(op.get("fontSize")),
            "net": str(op.get("net") or ""),
        },
        "detail": f"新增标脚 “{text}”（{who}）@ {_fmt_xy(x, y)}",
    }


def _render_modify_line(op: dict[str, Any], command: str) -> dict[str, Any]:
    lid = str(op.get("primitiveId") or "")
    old = (
        _num(op.get("oldStartX")),
        _num(op.get("oldStartY")),
        _num(op.get("oldEndX")),
        _num(op.get("oldEndY")),
    )
    new = (
        _num(op.get("startX")),
        _num(op.get("startY")),
        _num(op.get("endX")),
        _num(op.get("endY")),
    )
    net = str(op.get("net") or "")
    return {
        "kind": "modified",
        "op": "modify_lines",
        "object": lid,
        "target_id": lid,
        "command": command,
        "before": {"x1": old[0], "y1": old[1], "x2": old[2], "y2": old[3]},
        "after": {"x1": new[0], "y1": new[1], "x2": new[2], "y2": new[3], "net": net},
        "detail": (
            f"走线 {lid or net} {_fmt_xy(old[0], old[1])}→{_fmt_xy(old[2], old[3])}"
            f" 改为 {_fmt_xy(new[0], new[1])}→{_fmt_xy(new[2], new[3])}"
        ),
    }


def _render_create_line(op: dict[str, Any], command: str) -> dict[str, Any]:
    net = str(op.get("net") or "")
    x1, y1 = _num(op.get("startX")), _num(op.get("startY"))
    x2, y2 = _num(op.get("endX")), _num(op.get("endY"))
    return {
        "kind": "added",
        "op": "create_lines",
        "object": str(op.get("lineId") or net),
        "target_id": str(op.get("lineId") or ""),
        "command": command,
        "before": None,
        "after": {
            "x1": x1, "y1": y1, "x2": x2, "y2": y2,
            "net": net, "layer": int(_num(op.get("layer"), 0)),
        },
        "detail": f"新增走线 {net or '—'} {_fmt_xy(x1, y1)}→{_fmt_xy(x2, y2)}",
    }


def _render_create_via(op: dict[str, Any], command: str) -> dict[str, Any]:
    des = str(op.get("designator") or "")
    pad = str(op.get("padNum") or "")
    net = str(op.get("net") or "")
    x, y = _num(op.get("x")), _num(op.get("y"))
    who = f"{des}-{pad}" if des and pad else (des or str(op.get("viaId") or ""))
    return {
        "kind": "added",
        "op": "create_vias",
        "object": who,
        "target_id": str(op.get("viaId") or ""),
        "command": command,
        "before": None,
        "after": {
            "x": x, "y": y, "net": net,
            "via_diameter": _num(op.get("viaDiameter")),
            "hole_diameter": _num(op.get("holeDiameter")),
        },
        "detail": (
            f"新增地过孔 {net or 'GND'} @ {_fmt_xy(x, y)}，"
            f"外径 {_num(op.get('viaDiameter')):.1f}mil / 孔径 {_num(op.get('holeDiameter')):.1f}mil"
            f"（{who}）"
        ),
    }


_RENDERERS = {
    "modify_attributes": _render_modify_attributes,
    "create_strings": _render_create_string,
    "modify_lines": _render_modify_line,
    "create_lines": _render_create_line,
    "create_vias": _render_create_via,
}


def iter_ops(
    canvas_ops: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], list[str], list[Any]]:
    """Render one ``canvas_ops`` payload into view entries.

    Returns ``(entries, unrendered_keys, unrenderable)``: rendered op
    dicts (finding/status not yet attached), list-valued payload keys
    this module does not know how to render, and op items that are not
    dicts at all. The last two are reported, never silently dropped.
    """
    entries: list[dict[str, Any]] = []
    unrenderable: list[Any] = []
    unrendered_keys: list[str] = []
    ops = canvas_ops if isinstance(canvas_ops, dict) else {}
    for key, value in ops.items():
        if key not in KNOWN_OP_LISTS:
            if isinstance(value, list) and value:
                unrendered_keys.append(key)
            continue
        for item in value if isinstance(value, list) else []:
            if not isinstance(item, dict):
                unrenderable.append(item)
                continue
            entries.append(_RENDERERS[key](item, str(ops.get("command") or "")))
    return entries, sorted(unrendered_keys), unrenderable
