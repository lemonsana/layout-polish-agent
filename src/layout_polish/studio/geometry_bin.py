"""Compact binary geometry encoder (`LPGB` v1) for LayoutPolish Studio WebGL2 viewport.

Zero third-party dependencies (Python stdlib `array`, `json`, `struct`).
Packs heavy numeric vertex arrays (`pours`, `pour_spokes`, `tracks`, `arcs`,
`footprint_outlines`, `outlines`, `cutouts`, `keepouts`) into a single aligned
little-endian `float32` payload while keeping all metadata, overlays, pads, vias,
and silkscreen records in a compact UTF-8 JSON header.

Wire format:
  - Bytes 0..4   : ASCII magic b"LPGB"
  - Bytes 4..8   : uint32 LE version (1)
  - Bytes 8..12  : uint32 LE json_byte_length
  - Bytes 12..N  : UTF-8 compact JSON header (zero-padded to 4-byte boundary)
  - Bytes N..EOF : little-endian IEEE 754 float32 buffer (`Float32Array` zero-copy in JS)
"""

from __future__ import annotations

import array
import json
import math
import struct
import sys
from typing import Any

MAGIC = b"LPGB"
VERSION = 1

def _finite_float(value: Any, what: str = "coordinate") -> float:
    """Coerce to float, rejecting non-numeric / non-finite geometry values.

    Raises a clear ValueError; the HTTP handler already converts encoder
    exceptions into a JSON 400 response, so dirty geometry never produces
    a bare 500 or silently packs NaN/Inf into the float32 stream.
    """
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"LPGB geometry {what} is not numeric: {value!r}") from exc
    if not math.isfinite(out):
        raise ValueError(f"LPGB geometry {what} is not finite: {value!r}")
    if abs(out) > 3.4028234663852886e38:  # float32 max; beyond packs as inf
        raise ValueError(
            f"LPGB geometry {what} overflows float32: {value!r}")
    return out


def _pack_poly_list(
    buf: array.array,
    polys: list[list[list[float]]],
) -> list[list[int]]:
    """Append polygons into `buf` and return `[[float_offset, point_count], ...]`."""
    desc: list[list[int]] = []
    for poly in polys:
        offset = len(buf)
        count = len(poly)
        if count > 0:
            flat: list[float] = []
            for pt in poly:
                flat.append(_finite_float(pt[0]))
                flat.append(_finite_float(pt[1]))
            buf.extend(flat)
        desc.append([offset, count])
    return desc


def _extract_geom_binary(geom: dict[str, Any], buf: array.array) -> dict[str, Any]:
    """Return a shallow-copied geometry dict whose heavy point arrays reference `buf`."""
    out = dict(geom)
    bin_refs: dict[str, Any] = {}

    if "outlines" in geom:
        bin_refs["outlines"] = _pack_poly_list(buf, geom.get("outlines") or [])
        out["outlines"] = []
    if "cutouts" in geom:
        bin_refs["cutouts"] = _pack_poly_list(buf, geom.get("cutouts") or [])
        out["cutouts"] = []

    raw_keepouts = geom.get("keepouts") or []
    if raw_keepouts:
        ko_meta: list[dict[str, Any]] = []
        for kr in raw_keepouts:
            ko_meta.append({
                "layer_id": kr.get("layer_id", 0),
                "prohibit_types": kr.get("prohibit_types") or [],
                "polygons": _pack_poly_list(buf, kr.get("polygons") or []),
            })
        bin_refs["keepouts"] = ko_meta
        out["keepouts"] = []

    raw_pours = geom.get("pours") or []
    if raw_pours:
        pours_meta: list[dict[str, Any]] = []
        for pr in raw_pours:
            outer_pts = pr.get("outer") or []
            outer_off = len(buf)
            outer_cnt = len(outer_pts)
            if outer_cnt > 0:
                flat = []
                for pt in outer_pts:
                    flat.append(_finite_float(pt[0]))
                    flat.append(_finite_float(pt[1]))
                buf.extend(flat)
            holes_desc = _pack_poly_list(buf, pr.get("holes") or [])
            pours_meta.append({
                "layer_id": pr.get("layer_id", 1),
                "net": pr.get("net") or "",
                "outer": [outer_off, outer_cnt],
                "holes": holes_desc,
            })
        bin_refs["pours"] = pours_meta
        out["pours"] = []

    raw_spokes = geom.get("pour_spokes") or []
    if raw_spokes:
        spokes_meta: list[list[Any]] = []
        for sp in raw_spokes:
            pts = sp.get("points") or []
            off = len(buf)
            cnt = len(pts)
            if cnt > 0:
                flat = []
                for pt in pts:
                    flat.append(_finite_float(pt[0]))
                    flat.append(_finite_float(pt[1]))
                buf.extend(flat)
            spokes_meta.append([sp.get("layer_id", 1), sp.get("net") or "", _finite_float(sp.get("w", 1.0)), off, cnt])
        bin_refs["pour_spokes"] = spokes_meta
        out["pour_spokes"] = []

    raw_tracks = geom.get("tracks") or []
    if raw_tracks:
        tr_off = len(buf)
        net_to_idx: dict[str, int] = {}
        net_table: list[str] = []
        ids: list[str] = []
        flat = []
        for t in raw_tracks:
            net = t.get("net") or ""
            ni = net_to_idx.get(net)
            if ni is None:
                ni = len(net_table)
                net_to_idx[net] = ni
                net_table.append(net)
            flags = (
                (1 if t.get("locked") else 0)
                | (2 if t.get("is_modified") else 0)
                | (4 if t.get("is_new") else 0)
            )
            flat.extend((
                _finite_float(t.get("x1", 0.0)),
                _finite_float(t.get("y1", 0.0)),
                _finite_float(t.get("x2", 0.0)),
                _finite_float(t.get("y2", 0.0)),
                _finite_float(t.get("w", 0.0)),
                _finite_float(t.get("layer_id", 1)),
                float(ni),
                float(flags),
            ))
            ids.append(t.get("id") or "")
        buf.extend(flat)
        bin_refs["tracks"] = {
            "offset": tr_off,
            "count": len(raw_tracks),
            "stride": 8,
            "nets": net_table,
            "ids": ids,
        }
        out["tracks"] = []

    raw_arcs = geom.get("arcs") or []
    if raw_arcs:
        arcs_meta: list[dict[str, Any]] = []
        for a in raw_arcs:
            pts = a.get("points") or []
            off = len(buf)
            cnt = len(pts)
            if cnt > 0:
                flat = []
                for pt in pts:
                    flat.append(_finite_float(pt[0]))
                    flat.append(_finite_float(pt[1]))
                buf.extend(flat)
            arcs_meta.append({
                "id": a.get("id") or "",
                "net": a.get("net") or "",
                "layer_id": a.get("layer_id", 1),
                "x1": a.get("x1", 0.0),
                "y1": a.get("y1", 0.0),
                "x2": a.get("x2", 0.0),
                "y2": a.get("y2", 0.0),
                "angle": a.get("angle", 0.0),
                "w": a.get("w", 0.0),
                "length": a.get("length", 0.0),
                "pts": [off, cnt],
            })
        bin_refs["arcs"] = arcs_meta
        out["arcs"] = []

    raw_fp = geom.get("footprint_outlines") or []
    if raw_fp:
        fp_meta: list[list[Any]] = []
        for g in raw_fp:
            pts = g.get("points") or []
            off = len(buf)
            cnt = len(pts)
            if cnt > 0:
                flat = []
                for pt in pts:
                    flat.append(_finite_float(pt[0]))
                    flat.append(_finite_float(pt[1]))
                buf.extend(flat)
            fp_meta.append([
                g.get("designator") or "",
                g.get("layer_id", 3),
                1 if g.get("closed") else 0,
                _finite_float(g.get("w", 0.0)),
                off,
                cnt,
            ])
        bin_refs["footprint_outlines"] = fp_meta
        out["footprint_outlines"] = []

    out["_bin"] = bin_refs
    return out


def encode_geometry_bundle_bin(bundle: dict[str, Any]) -> bytes:
    """Encode a `/api/studio/geometry` bundle dict into an `LPGB` v1 byte payload."""
    buf = array.array("f")
    header_obj = dict(bundle)
    if isinstance(bundle.get("geometry"), dict):
        header_obj["geometry"] = _extract_geom_binary(bundle["geometry"], buf)
    if isinstance(bundle.get("compare_geometry"), dict):
        header_obj["compare_geometry"] = _extract_geom_binary(bundle["compare_geometry"], buf)

    if sys.byteorder != "little":
        buf.byteswap()
    meta_bytes = json.dumps(header_obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    pad = (-len(meta_bytes)) & 3
    prefix = struct.pack("<4sII", MAGIC, VERSION, len(meta_bytes))
    if pad:
        return prefix + meta_bytes + (b"\x00" * pad) + buf.tobytes()
    return prefix + meta_bytes + buf.tobytes()
