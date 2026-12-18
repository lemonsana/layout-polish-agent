"""Native parser for JLCEDA Pro `.eprj3` directory projects (V3 log documents).

Resolves eventual-consistency `ticket` logs into clean in-memory PCB and Schematic
models with world-space pad coordinates (in mil).
"""

from __future__ import annotations

import functools
import hashlib
import json
import math
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from layout_polish.parser.stackup import Stackup, build_stackup
from layout_polish.parser.degradation import DegradationReport

if TYPE_CHECKING:
    from layout_polish.parser.esch2_loader import SchematicModel

# ---------------------------------------------------------------------------
# Raw log-document cache (Task 3: shared read-only sample loading)
# ---------------------------------------------------------------------------
# `parse_log_documents` is pure text parsing and its result is consumed
# read-only by every caller (load_pcb_file / load_schematic_file / live
# snapshot verification). Re-parsing the same unchanged `.epcb2`/`.esch2`
# file on every MCP tool call / eval case is a large redundant cost in the
# offline test suite, so parsed documents are memoised in memory. The key
# includes file size + mtime_ns + SHA-256 content digest, and write/restore
# paths also call `invalidate_parse_cache` explicitly so stale cache hits
# cannot occur even on same-size/same-mtime edits.
# Cached structures are SHARED and must never be mutated by callers.
_PARSE_CACHE_MAX_ENTRIES = 64
_PARSE_CACHE_LOCK = threading.Lock()
_PARSE_CACHE: dict[tuple[str, int, int, str], list[tuple[str, str, list[tuple[str, str, dict[str, Any]]]]]] = {}
_PARSE_LOSS_CACHE: dict[tuple[str, int, int, str], DegradationReport] = {}
_POURED_DECODE_CACHE: dict[tuple[str, int, int, str, str], tuple[Any, Any]] = {}


def _cardinal_cos_sin(angle: float) -> tuple[float, float]:
    a = angle % 360.0
    if a <= 1e-9 or a >= 360.0 - 1e-9:
        return (1.0, 0.0)
    if abs(a - 90.0) <= 1e-9:
        return (0.0, 1.0)
    if abs(a - 180.0) <= 1e-9:
        return (-1.0, 0.0)
    if abs(a - 270.0) <= 1e-9:
        return (0.0, -1.0)
    rad = math.radians(angle)
    ca, sa = math.cos(rad), math.sin(rad)
    if abs(ca) < 1e-12:
        ca = 0.0
    if abs(sa) < 1e-12:
        sa = 0.0
    return (ca, sa)


def _parse_cache_key(file_path: str | Path) -> tuple[str, int, int, str]:
    path = Path(file_path)
    stat = path.stat()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return (str(path.resolve()), stat.st_size, stat.st_mtime_ns, digest)


def invalidate_parse_cache(file_path: str | Path | None = None) -> int:
    """Drop cached raw log documents for ``file_path`` (or all entries when None)."""
    with _PARSE_CACHE_LOCK:
        if file_path is None:
            removed = len(_PARSE_CACHE)
            _PARSE_CACHE.clear()
            _PARSE_LOSS_CACHE.clear()
            _POURED_DECODE_CACHE.clear()
            return removed
        try:
            target = str(Path(file_path).resolve())
        except OSError:
            target = str(file_path)
        stale_keys = [k for k in _PARSE_CACHE if k[0] == target]
        for k in stale_keys:
            _PARSE_CACHE.pop(k, None)
            _PARSE_LOSS_CACHE.pop(k, None)
        stale_pour_keys = [k for k in _POURED_DECODE_CACHE if k[0] == target]
        for k in stale_pour_keys:
            _POURED_DECODE_CACHE.pop(k, None)
        return len(stale_keys)


def clear_parse_cache() -> None:
    """Drop all cached raw log documents (e.g. after an in-place file rewrite)."""
    invalidate_parse_cache(None)


@dataclass
class PadWorld:
    component_id: str
    designator: str
    pad_id: str
    pad_num: str
    net_name: str
    layer_id: int
    x: float
    y: float
    width: float
    height: float
    is_through_hole: bool = False
    angle: float = 0.0
    hole_width: float = 0.0
    hole_height: float = 0.0
    solder_mask_expansion: float = 0.0
    plated: bool = True
    # Source pad shape ("rect" / "roundrect" / "circle" / "oval" / ...).
    # Rendering only; checkers use width/height/hole geometry.
    shape: str = "rect"


_WIDE_UPPER_CHARS = frozenset("WM")
_WIDE_OTHER_CHARS = frozenset("wm@%#")
_NARROW_GLYPH_CHARS = frozenset("Iil1")
_NARROW_PUNCT_CHARS = frozenset("!|.,:;'`")
_MED_NARROW_CHARS = frozenset("Jfjrt()[]/\\-+ ")


def _char_width_ratio(ch: str) -> float:
    """Return proportional glyph advance ratio relative to `font_size` for silkscreen text."""
    code = ord(ch)
    if code > 127:
        return 1.05
    if ch in _WIDE_UPPER_CHARS:
        return 0.85
    if ch in _WIDE_OTHER_CHARS:
        return 0.76
    if ch in _NARROW_GLYPH_CHARS:
        return 0.38
    if ch in _NARROW_PUNCT_CHARS:
        return 0.30
    if ch in _MED_NARROW_CHARS:
        return 0.48
    if "A" <= ch <= "Z" or "0" <= ch <= "9":
        return 0.61
    if "a" <= ch <= "z":
        return 0.55
    return 0.60


@functools.lru_cache(maxsize=4096)
def estimate_text_size(text: str, font_size: float) -> tuple[float, float]:
    """Estimate rendered `(width, height)` in mil for EasyEDA PCB silkscreen text using proportional widths."""
    if not text:
        return (font_size * 0.7, font_size * 1.05)
    width_units = sum(_char_width_ratio(ch) for ch in text)
    return (max(font_size * width_units, font_size * 0.36), font_size * 1.05)


def _local_text_extents(
    text_w: float,
    text_h: float,
    origin: str = "LEFT_BOTTOM",
    mirror: bool = False,
) -> tuple[float, float, float, float]:
    """Return unrotated local `(lx1, ly1, lx2, ly2)` of text relative to anchor `(0, 0)`."""
    org = (origin or "LEFT_BOTTOM").upper()
    if org.startswith("CENTER_"):
        lx1, lx2 = -text_w * 0.5, text_w * 0.5
    elif org.startswith("RIGHT_"):
        lx1, lx2 = -text_w, 0.0
    else:
        lx1, lx2 = 0.0, text_w

    if org.endswith("_MIDDLE"):
        ly1, ly2 = -text_h * 0.5, text_h * 0.5
    elif org.endswith("_TOP"):
        ly1, ly2 = -text_h, 0.0
    else:
        ly1, ly2 = 0.0, text_h

    if mirror:
        lx1, lx2 = -lx2, -lx1
    return (lx1, ly1, lx2, ly2)


@functools.lru_cache(maxsize=4096)
def _silkscreen_local_offsets(
    text: str,
    angle: float,
    font_size: float,
    origin: str = "LEFT_BOTTOM",
    mirror: bool = False,
    stroke_width: float = 0.0,
) -> tuple[float, float, float, float]:
    """Cached relative ink bbox `(dx1, dy1, dx2, dy2)` from EasyEDA anchor `(0, 0)`."""
    text_w, text_h = estimate_text_size(text, font_size)
    lx1, ly1, lx2, ly2 = _local_text_extents(text_w, text_h, origin=origin, mirror=mirror)
    pad = max(0.0, float(stroke_width)) * 0.5
    lx1 -= pad
    ly1 -= pad
    lx2 += pad
    ly2 += pad
    ca, sa = _cardinal_cos_sin(angle)
    x1 = lx1 * ca - ly1 * sa
    y1 = lx1 * sa + ly1 * ca
    x2 = lx2 * ca - ly1 * sa
    y2 = lx2 * sa + ly1 * ca
    x3 = lx2 * ca - ly2 * sa
    y3 = lx2 * sa + ly2 * ca
    x4 = lx1 * ca - ly2 * sa
    y4 = lx1 * sa + ly2 * ca
    return (min(x1, x2, x3, x4), min(y1, y2, y3, y4), max(x1, x2, x3, x4), max(y1, y2, y3, y4))


def silkscreen_bbox_for_pose(
    text: str,
    x: float,
    y: float,
    angle: float,
    font_size: float,
    origin: str = "LEFT_BOTTOM",
    mirror: bool = False,
    stroke_width: float = 0.0,
) -> tuple[float, float, float, float]:
    """Return axis-aligned world ink bounding box `(x1, y1, x2, y2)` in mil for silkscreen text.

    Expands glyph centerline extents by `stroke_width * 0.5` on all 4 sides so actual rendered
    silkscreen ink overhang is accurately accounted for near pads, vias, and board edges.
    """
    dx1, dy1, dx2, dy2 = _silkscreen_local_offsets(
        text, angle, font_size, origin, mirror, stroke_width
    )
    return (x + dx1, y + dy1, x + dx2, y + dy2)


@functools.lru_cache(maxsize=4096)
def _anchor_center_offset(
    text: str,
    angle: float,
    font_size: float,
    origin: str = "LEFT_BOTTOM",
    mirror: bool = False,
) -> tuple[float, float]:
    text_w, text_h = estimate_text_size(text, font_size)
    lx1, ly1, lx2, ly2 = _local_text_extents(text_w, text_h, origin=origin, mirror=mirror)
    lcx, lcy = (lx1 + lx2) * 0.5, (ly1 + ly2) * 0.5
    ca, sa = _cardinal_cos_sin(angle)
    return (lcx * ca - lcy * sa, lcx * sa + lcy * ca)


def anchor_for_bbox_center(
    cx: float,
    cy: float,
    text: str,
    angle: float,
    font_size: float,
    origin: str = "LEFT_BOTTOM",
    mirror: bool = False,
) -> tuple[float, float]:
    """Invert `silkscreen_bbox_for_pose`: return EasyEDA anchor `(x, y)` centering text at `(cx, cy)`."""
    ox, oy = _anchor_center_offset(text, angle, font_size, origin, mirror)
    return (cx - ox, cy - oy)


@dataclass
class SilkscreenItem:
    attr_id: str
    component_id: str
    designator: str
    layer_id: int
    x: float
    y: float
    angle: float
    font_size: float
    stroke_width: float
    visible: bool
    origin: str = "LEFT_BOTTOM"
    locked: bool = False
    mirror: bool = False

    def approx_bbox(self) -> tuple[float, float, float, float]:
        """Return approximate axis-aligned ink bounding box (x1, y1, x2, y2) in mil."""
        return silkscreen_bbox_for_pose(
            self.designator,
            self.x,
            self.y,
            self.angle,
            self.font_size,
            origin=self.origin,
            mirror=self.mirror,
            stroke_width=self.stroke_width,
        )


@dataclass
class SilkscreenText:
    """Standalone PCB `STRING` primitive on a silkscreen layer (3=TopSilk, 4=BotSilk)."""

    string_id: str
    text: str
    layer_id: int
    x: float
    y: float
    angle: float
    font_size: float
    stroke_width: float
    origin: str = "LEFT_BOTTOM"
    mirror: bool = False
    locked: bool = False

    def approx_bbox(self) -> tuple[float, float, float, float]:
        return silkscreen_bbox_for_pose(
            self.text,
            self.x,
            self.y,
            self.angle,
            self.font_size,
            origin=self.origin,
            mirror=self.mirror,
            stroke_width=self.stroke_width,
        )


@dataclass
class TrackSegment:
    line_id: str
    net_name: str
    layer_id: int
    x1: float
    y1: float
    x2: float
    y2: float
    width: float
    locked: bool = False
    is_arc: bool = False
    source_arc_id: str = ""
    true_length: float | None = None

    @property
    def length(self) -> float:
        if self.true_length is not None:
            return self.true_length
        return math.hypot(self.x2 - self.x1, self.y2 - self.y1)


@dataclass
class TrackArc:
    """Copper routing `ARC` primitive (Layer 1/2/15..46) with exact arc length & discretized polyline."""

    arc_id: str
    net_name: str
    layer_id: int
    start_x: float
    start_y: float
    end_x: float
    end_y: float
    angle: float
    width: float
    arc_type: str = "DOT"
    locked: bool = False
    arc_length: float = 0.0
    points: list[tuple[float, float]] = field(default_factory=list)

    def __post_init__(self) -> None:
        from layout_polish.optimizers.geometry2d import arc_length_two_point, sample_two_point_arc

        if self.arc_length <= 0.0:
            self.arc_length = arc_length_two_point(
                self.start_x, self.start_y, self.end_x, self.end_y, self.angle
            )
        if not self.points:
            self.points = [(self.start_x, self.start_y)] + sample_two_point_arc(
                self.start_x, self.start_y, self.end_x, self.end_y, self.angle, segments=24
            )

    @property
    def length(self) -> float:
        return self.arc_length

    def to_segments(self) -> list[TrackSegment]:
        """Discretize this circular arc into connected `TrackSegment` chords preserving exact total arc length."""
        if len(self.points) < 2:
            return []
        chords = [
            math.hypot(self.points[k + 1][0] - self.points[k][0], self.points[k + 1][1] - self.points[k][1])
            for k in range(len(self.points) - 1)
        ]
        total_chord = sum(chords)
        n_segs = len(chords)
        out: list[TrackSegment] = []
        for k, chord_len in enumerate(chords):
            p1 = self.points[k]
            p2 = self.points[k + 1]
            if total_chord > 1e-9:
                share = self.arc_length * (chord_len / total_chord)
            else:
                share = self.arc_length / max(1, n_segs)
            out.append(
                TrackSegment(
                    line_id=f"{self.arc_id}#arc{k}",
                    net_name=self.net_name,
                    layer_id=self.layer_id,
                    x1=p1[0],
                    y1=p1[1],
                    x2=p2[0],
                    y2=p2[1],
                    width=self.width,
                    locked=self.locked,
                    is_arc=True,
                    source_arc_id=self.arc_id,
                    true_length=share,
                )
            )
        return out


@dataclass
class FootprintGraphic:
    """World-space silkscreen/assembly/body outline primitive belonging to a placed component."""

    kind: str  # "LINE" | "ARC" | "POLY"
    layer_id: int
    points: list[tuple[float, float]] = field(default_factory=list)
    width: float = 0.0
    closed: bool = False


@dataclass
class ViaItem:
    via_id: str
    net_name: str
    x: float
    y: float
    diameter: float
    hole_diameter: float
    # Phase 3 (multilayer): raw via-type fields retained from the VIA record.
    # Read-only: parsed and kept, never used to guess a span. `via_type` is
    # the file's own word ("NORMAL"/"SUTURE"; the EDA API enum is VIA:0 /
    # BLIND:1 / SUTURE:2). `unused_inner_layers` lists inner layers the via
    # does not use; in every real board checked so far it is empty (see
    # checkers/cross_layer.py). New fields are trailing with defaults so
    # existing positional construction (tests, optimizers) is unaffected,
    # and they are never written back (LC-01: via creation is EDA-rejected).
    via_type: str = ""
    unused_inner_layers: list[int] = field(default_factory=list)
    # Declared span (KiCad `(layers ...)`; limitations item 8): the model
    # copper ids the file states this via spans, in physical order. Empty
    # means "not declared" (every EDA-loaded via): `via_span` then falls
    # back to the viaType/unusedInnerLayers logic, unchanged.
    declared_layers: list[int] = field(default_factory=list)


@dataclass
class CopperKeepout:
    region_id: str
    layer_id: int
    prohibit_types: list[str]
    path: Any
    name: str = ""


@dataclass
class CopperPour:
    pour_id: str
    net_name: str
    layer_id: int
    name: str
    path: Any
    filled_regions: list[tuple[list[tuple[float, float]], list[list[tuple[float, float]]]]] = field(default_factory=list)
    thermal_spokes: list[tuple[list[tuple[float, float]], float]] = field(default_factory=list)


@dataclass
class ComponentItem:
    comp_id: str
    designator: str
    footprint_uuid: str
    layer_id: int
    x: float
    y: float
    angle: float
    attrs: dict[str, Any] = field(default_factory=dict)
    pads: list[PadWorld] = field(default_factory=list)
    silkscreen: SilkscreenItem | None = None
    outline_graphics: list[FootprintGraphic] = field(default_factory=list)
    outline_bbox: tuple[float, float, float, float] | None = None
    locked: bool = False


@dataclass
class PcbModel:
    pcb_path: Path
    title: str
    components: dict[str, ComponentItem] = field(default_factory=dict)
    tracks: list[TrackSegment] = field(default_factory=list)
    arcs: list[TrackArc] = field(default_factory=list)
    vias: list[ViaItem] = field(default_factory=list)
    pours: list[CopperPour] = field(default_factory=list)
    nets: list[str] = field(default_factory=list)
    board_outline: list[Any] = field(default_factory=list)
    board_cutouts: list[Any] = field(default_factory=list)
    layers: dict[int, dict[str, Any]] = field(default_factory=dict)
    silkscreen_texts: list[SilkscreenText] = field(default_factory=list)
    keepout_regions: list[CopperKeepout] = field(default_factory=list)
    active_copper_layers: list[int] = field(default_factory=list)
    # Declared physical stackup (LAYER_PHYS + PREFERENCE); Stack() means the
    # file carried no usable stackup records (completeness "unknown").
    stackup: Stackup = field(default_factory=Stackup)
    # Design-rule summaries parsed from RULE records (P2-3).  The
    # safeSpacing matrix axis semantics are not documented in-file, so
    # values are recorded but NOT consumed as a clearance threshold
    # unless a caller explicitly sets ``chamfer_clearance_mil``.
    design_rules: dict[str, Any] = field(default_factory=dict)
    # Structured parse-loss report (P2-4, KiCad adapter); {} = no loss
    # information / native format.
    parse_loss: dict[str, Any] = field(default_factory=dict)
    # Board outline usability: "closed" | "open" | "missing".
    board_outline_status: str = "missing"
    board_outline_open_chains: list[list[tuple[float, float]]] = field(default_factory=list)
    # Unified parser degradation report (lossy/skipped/unresolved details).
    degradation: DegradationReport = field(default_factory=DegradationReport)


@dataclass
class Eprj3Project:
    root_dir: Path
    manifest_path: Path
    name: str
    manifest: dict[str, Any]
    pcb_files: list[Path] = field(default_factory=list)
    sch_files: list[Path] = field(default_factory=list)
    pcbs: list[PcbModel] = field(default_factory=list)
    schematics: list[SchematicModel] = field(default_factory=list)
    schematic: SchematicModel | None = None
    degradation: DegradationReport = field(default_factory=DegradationReport)


def parse_log_documents(
    file_path: str | Path,
    report: DegradationReport | None = None,
    *,
    _cache_key: tuple[str, int, int, str] | None = None,
) -> list[tuple[str, str, list[tuple[str, str, dict[str, Any]]]]]:
    """Parse multi-DOCHEAD V3 log text file resolving final state per (type, id).

    Results are memoised per (resolved path, size, mtime_ns, sha256); the returned
    structure is shared read-only across callers and must not be mutated.
    """
    file_path = Path(file_path)
    cache_key = _cache_key if _cache_key is not None else _parse_cache_key(file_path)
    with _PARSE_CACHE_LOCK:
        cached = _PARSE_CACHE.get(cache_key)
    if cached is not None:
        if report is not None:
            report.extend(_PARSE_LOSS_CACHE.get(cache_key))
        return cached
    try:
        raw = file_path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(
            f"工程日志不是有效的 UTF-8 文件，拒绝解析: {file_path}（字节偏移 {exc.start}）"
        ) from exc
    docs_raw: list[tuple[str, str, list[tuple[str, str, int, Any]]]] = []
    cur_type = ""
    cur_uuid = ""
    cur_recs: list[tuple[str, str, int, Any]] = []
    loss = DegradationReport()
    source = str(file_path)

    for line in raw.splitlines():
        if not line.strip():
            continue
        if "||" not in line:
            loss.add(
                "NON_STANDARD_LOG_LINE",
                "日志行缺少 `||` 结构，已跳过",
                severity="warning",
                source=source,
            )
            continue
        outer_s, inner_s = line.split("||", 1)
        try:
            outer = json.loads(outer_s)
        except (json.JSONDecodeError, ValueError, TypeError):
            loss.add(
                "MALFORMED_LOG_RECORD",
                "日志行外层 JSON 无法解析，已跳过",
                severity="warning",
                source=source,
            )
            continue
        if not isinstance(outer, dict):
            loss.add(
                "MALFORMED_LOG_RECORD",
                "日志行外层结构不是对象，已跳过",
                severity="warning",
                source=source,
            )
            continue
        rec_type = str(outer.get("type", ""))
        rec_id = str(outer.get("id", ""))
        try:
            ticket = int(outer.get("ticket", 0) or 0)
        except (TypeError, ValueError):
            ticket = 0
            loss.add(
                "MALFORMED_LOG_RECORD",
                "日志行 ticket 不是整数，按 0 处理",
                severity="warning",
                source=source,
            )
        inner_clean = inner_s[:-1] if inner_s.endswith("|") else inner_s
        try:
            inner = None if (not inner_clean or inner_clean == '""') else json.loads(inner_clean)
        except (json.JSONDecodeError, ValueError, TypeError):
            loss.add(
                "MALFORMED_LOG_RECORD",
                "日志行内层 JSON 无法解析，已跳过",
                severity="warning",
                source=source,
            )
            continue
        if inner is not None and not isinstance(inner, dict):
            loss.add(
                "NON_OBJECT_LOG_RECORD",
                "日志行内层不是对象，已跳过",
                severity="warning",
                source=source,
            )
            continue

        if rec_type == "DOCHEAD":
            if cur_type:
                docs_raw.append((cur_type, cur_uuid, cur_recs))
            cur_type = str((inner or {}).get("docType", ""))
            cur_uuid = str((inner or {}).get("uuid", ""))
            cur_recs = []
        elif not cur_type:
            loss.add(
                "RECORD_BEFORE_DOCHEAD",
                "记录出现在首个 DOCHEAD 之前，无法归属到文档，已跳过",
                severity="warning",
                source=source,
            )
        else:
            cur_recs.append((rec_type, rec_id, ticket, inner))

    if cur_type:
        docs_raw.append((cur_type, cur_uuid, cur_recs))

    resolved_docs: list[tuple[str, str, list[tuple[str, str, dict[str, Any]]]]] = []
    for dtype, duuid, recs in docs_raw:
        latest: dict[tuple[str, str], tuple[int, Any]] = {}
        order: list[tuple[str, str]] = []
        for rec_type, rec_id, ticket, inner in recs:
            key = (rec_type, rec_id)
            if key not in latest:
                order.append(key)
            prev = latest.get(key)
            if prev is None or ticket >= prev[0]:
                latest[key] = (ticket, inner)
        active = [
            (k[0], k[1], latest[k][1])
            for k in order
            if latest[k][1] is not None and isinstance(latest[k][1], dict)
        ]
        resolved_docs.append((dtype, duuid, active))
    with _PARSE_CACHE_LOCK:
        if len(_PARSE_CACHE) >= _PARSE_CACHE_MAX_ENTRIES:
            evicted = next(iter(_PARSE_CACHE))
            _PARSE_CACHE.pop(evicted, None)
            _PARSE_LOSS_CACHE.pop(evicted, None)
        _PARSE_CACHE[cache_key] = resolved_docs
        _PARSE_LOSS_CACHE[cache_key] = loss
    if report is not None:
        report.extend(loss)
    return resolved_docs


def _rotate_local_to_world(cx: float, cy: float, angle_deg: float, lx: float, ly: float, bottom_layer: bool) -> tuple[float, float]:
    # Bottom-layer footprints are mirrored around local X axis in EasyEDA Pro
    if bottom_layer:
        lx = -lx
    rad = math.radians(angle_deg)
    ca, sa = math.cos(rad), math.sin(rad)
    wx = cx + lx * ca - ly * sa
    wy = cy + lx * sa + ly * ca
    return wx, wy


_FOOTPRINT_OUTLINE_LAYERS = frozenset((3, 4, 5, 6, 9, 10, 48))
_BOTTOM_LAYER_MIRROR_MAP = {1: 2, 2: 1, 3: 4, 4: 3, 5: 6, 6: 5, 9: 10, 10: 9}


def _safe_solder_expansion(raw: Any) -> float:
    if raw is None:
        return 0.0
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 0.0
    # Negative values (e.g. -3937) mean tented/closed mask; cap huge malformed values defensively
    if val <= 0.0:
        return 0.0
    return min(val, 20.0)


def _partition_pcb_documents(
    docs: list[tuple[str, str, list[tuple[str, str, dict[str, Any]]]]]
) -> tuple[
    dict[str, dict[str, dict[str, Any]]],
    dict[str, list[tuple[str, dict[str, Any]]]],
    dict[str, str],
    list[tuple[str, str, dict[str, Any]]],
]:
    """Split parsed log documents into footprints, device footprints and PCB records."""
    footprints: dict[str, dict[str, dict[str, Any]]] = {}
    footprint_graphics: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    device_footprints: dict[str, str] = {}
    pcb_records: list[tuple[str, str, dict[str, Any]]] = []

    for dtype, duuid, records in docs:
        if dtype == "FOOTPRINT":
            fp_pads: dict[str, dict[str, Any]] = {}
            fp_gfx: list[tuple[str, dict[str, Any]]] = []
            for rec_type, rec_id, data in records:
                if rec_type == "PAD":
                    fp_pads[rec_id] = data
                elif rec_type in ("LINE", "ARC", "POLY"):
                    lid = int(data.get("layerId", 0) or 0)
                    if lid in _FOOTPRINT_OUTLINE_LAYERS:
                        fp_gfx.append((rec_type, data))
            footprints[duuid] = fp_pads
            footprint_graphics[duuid] = fp_gfx
        elif dtype == "DEVICE":
            for rec_type, _rec_id, data in records:
                if rec_type == "META":
                    fp_ref = str((data.get("attributes") or {}).get("Footprint") or "")
                    if fp_ref:
                        device_footprints[duuid] = fp_ref
        elif dtype == "PCB":
            pcb_records = records
    return footprints, footprint_graphics, device_footprints, pcb_records


@dataclass
class _PcbLoadState:
    """Mutable accumulation state while applying PCB records to a PcbModel."""

    title_fallback: str = ""
    comp_attrs: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)
    pad_nets: dict[tuple[str, str], str] = field(default_factory=dict)
    layer11_segments: list[list[tuple[float, float]]] = field(default_factory=list)
    board_record_outlines: list[Any] = field(default_factory=list)
    board_record_cutouts: list[Any] = field(default_factory=list)
    poured_by_id: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    layer_phys: dict[int, dict[str, Any]] = field(default_factory=dict)
    preference: dict[str, Any] | None = None
    unknown_record_counts: dict[str, int] = field(default_factory=dict)


def _on_pcb_meta(model: PcbModel, state: _PcbLoadState, rec_id: str, data: dict[str, Any]) -> None:
    """Apply one PCB META record to the model under construction."""
    model.title = str(data.get("title") or state.title_fallback)


def _layer_id_from_record_id(rec_id: str) -> int | None:
    """Parse the layer number from a record id string like `["LAYER",15]`."""
    try:
        parsed = json.loads(rec_id)
    except Exception:
        return None
    if isinstance(parsed, list) and len(parsed) >= 2:
        candidate = parsed[1]
        if isinstance(candidate, int) and not isinstance(candidate, bool):
            return candidate
        if isinstance(candidate, float) and candidate.is_integer():
            return int(candidate)
    return None


def _on_pcb_layer(model: PcbModel, state: _PcbLoadState, rec_id: str, data: dict[str, Any]) -> None:
    """Apply one PCB LAYER record to the model under construction.

    E13: new-format EDA files carry no `layerId` field in the record data --
    the layer number lives only in the record id string (`["LAYER",15]`).
    Old-format records keep using `data.layerId`; the record id is only a
    fallback, so old-format behaviour is unchanged.
    """
    lid = data.get("layerId")
    if isinstance(lid, bool) or not isinstance(lid, (int, float)):
        lid = None
    elif isinstance(lid, float):
        lid = int(lid) if lid.is_integer() else None
    if lid is None:
        lid = _layer_id_from_record_id(rec_id)
    if isinstance(lid, int):
        model.layers[lid] = data


def _on_pcb_layer_phys(model: PcbModel, state: _PcbLoadState, rec_id: str, data: dict[str, Any]) -> None:
    """Collect one PCB LAYER_PHYS record (stackup); resolved in load_pcb_file."""
    phys_id = _layer_id_from_record_id(rec_id)
    if phys_id is not None:
        state.layer_phys[phys_id] = data


def _on_pcb_preference(model: PcbModel, state: _PcbLoadState, rec_id: str, data: dict[str, Any]) -> None:
    """Collect the PCB PREFERENCE record (stackup template code); resolved in load_pcb_file."""
    state.preference = data


def _on_pcb_net(model: PcbModel, state: _PcbLoadState, rec_id: str, data: dict[str, Any]) -> None:
    """Apply one PCB NET record to the model under construction."""
    try:
        parsed_id = json.loads(rec_id)
        if isinstance(parsed_id, list) and len(parsed_id) >= 2 and parsed_id[1]:
            model.nets.append(str(parsed_id[1]))
    except Exception:
        if rec_id:
            model.nets.append(rec_id)


def _on_pcb_component(model: PcbModel, state: _PcbLoadState, rec_id: str, data: dict[str, Any]) -> None:
    """Apply one PCB COMPONENT record to the model under construction."""
    model.components[rec_id] = ComponentItem(
        comp_id=rec_id,
        designator="",
        footprint_uuid="",
        layer_id=int(data.get("layerId", 1)),
        x=float(data.get("x", 0.0) or 0.0),
        y=float(data.get("y", 0.0) or 0.0),
        angle=float(data.get("angle", 0.0) or 0.0),
        attrs=dict(data.get("attrs") or {}),
        locked=bool(data.get("locked", False)),
    )


def _on_pcb_attr(model: PcbModel, state: _PcbLoadState, rec_id: str, data: dict[str, Any]) -> None:
    """Apply one PCB ATTR record to the model under construction."""
    parent_id = str(data.get("parentId", ""))
    key = str(data.get("key", ""))
    if parent_id and key:
        state.comp_attrs.setdefault(parent_id, {})[key] = {"_id": rec_id, **data}


def _on_pcb_pad_net(model: PcbModel, state: _PcbLoadState, rec_id: str, data: dict[str, Any]) -> None:
    """Apply one PCB PAD_NET record to the model under construction."""
    try:
        parsed_id = json.loads(rec_id)
        # ["PAD_NET", compId, padNum, padElemId]
        if isinstance(parsed_id, list) and len(parsed_id) >= 4:
            state.pad_nets[(str(parsed_id[1]), str(parsed_id[3]))] = str(data.get("padNet", ""))
    except Exception:
        pass


def _on_pcb_line(model: PcbModel, state: _PcbLoadState, rec_id: str, data: dict[str, Any]) -> None:
    """Apply one PCB LINE record to the model under construction."""
    layer_id = int(data.get("layerId", 0) or 0)
    net_name = str(data.get("netName", "") or "")
    # Copper routing layers are typically 1 (Top), 2 (Bottom), 15..46 (Inner)
    if net_name or layer_id in (1, 2) or (15 <= layer_id <= 46):
        model.tracks.append(
            TrackSegment(
                line_id=rec_id,
                net_name=net_name,
                layer_id=layer_id,
                x1=float(data.get("startX", 0.0) or 0.0),
                y1=float(data.get("startY", 0.0) or 0.0),
                x2=float(data.get("endX", 0.0) or 0.0),
                y2=float(data.get("endY", 0.0) or 0.0),
                width=float(data.get("width", 0.0) or 0.0),
                locked=bool(data.get("locked", False)),
            )
        )
    elif layer_id == 11:
        # BoardOutLine drawn with discrete LINE primitives
        state.layer11_segments.append(
            [
                (float(data.get("startX", 0.0) or 0.0), float(data.get("startY", 0.0) or 0.0)),
                (float(data.get("endX", 0.0) or 0.0), float(data.get("endY", 0.0) or 0.0)),
            ]
        )


def _on_pcb_arc(model: PcbModel, state: _PcbLoadState, rec_id: str, data: dict[str, Any]) -> None:
    """Apply one PCB ARC record to the model under construction."""
    layer_id = int(data.get("layerId", 0) or 0)
    net_name = str(data.get("netName", "") or "")
    sx = float(data.get("startX", 0.0) or 0.0)
    sy = float(data.get("startY", 0.0) or 0.0)
    ex = float(data.get("endX", 0.0) or 0.0)
    ey = float(data.get("endY", 0.0) or 0.0)
    ang = float(data.get("angle", 0.0) or 0.0)
    if layer_id == 11:
        from layout_polish.optimizers.geometry2d import sample_two_point_arc

        pts = [(sx, sy)] + sample_two_point_arc(sx, sy, ex, ey, ang)
        state.layer11_segments.append(pts)
    elif net_name or layer_id in (1, 2) or (15 <= layer_id <= 46):
        arc = TrackArc(
            arc_id=rec_id,
            net_name=net_name,
            layer_id=layer_id,
            start_x=sx,
            start_y=sy,
            end_x=ex,
            end_y=ey,
            angle=ang,
            width=float(data.get("width", 0.0) or 0.0),
            arc_type=str(data.get("arcType", "DOT") or "DOT"),
            locked=bool(data.get("locked", False)),
        )
        model.arcs.append(arc)
        model.tracks.extend(arc.to_segments())


def _on_pcb_via(model: PcbModel, state: _PcbLoadState, rec_id: str, data: dict[str, Any]) -> None:
    """Apply one PCB VIA record to the model under construction.

    Phase 3: `viaType` / `unusedInnerLayers` are retained verbatim (read-only).
    They are the only type clues the file carries; no span is inferred here.
    """
    raw_unused = data.get("unusedInnerLayers") or []
    unused: list[int] = []
    if isinstance(raw_unused, (list, tuple)):
        for value in raw_unused:
            try:
                unused.append(int(value))  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
    model.vias.append(
        ViaItem(
            via_id=rec_id,
            net_name=str(data.get("netName", "") or ""),
            x=float(data.get("centerX", 0.0) or 0.0),
            y=float(data.get("centerY", 0.0) or 0.0),
            diameter=float(data.get("viaDiameter", 24.0) or 24.0),
            hole_diameter=float(data.get("holeDiameter", 12.0) or 12.0),
            via_type=str(data.get("viaType") or "").strip(),
            unused_inner_layers=unused,
        )
    )


def _on_pcb_pour(model: PcbModel, state: _PcbLoadState, rec_id: str, data: dict[str, Any]) -> None:
    """Apply one PCB POUR record to the model under construction."""
    model.pours.append(
        CopperPour(
            pour_id=rec_id,
            net_name=str(data.get("netName", "") or ""),
            layer_id=int(data.get("layerId", 0) or 0),
            name=str(data.get("name", "") or ""),
            path=data.get("path"),
        )
    )


def _on_pcb_poured(model: PcbModel, state: _PcbLoadState, rec_id: str, data: dict[str, Any]) -> None:
    """Apply one PCB POURED record to the model under construction."""
    try:
        parsed_id = json.loads(rec_id)
        if isinstance(parsed_id, list) and len(parsed_id) >= 2:
            state.poured_by_id[str(parsed_id[1])] = list(data.get("pourFill") or [])
    except Exception:
        pass


def _on_pcb_region(model: PcbModel, state: _PcbLoadState, rec_id: str, data: dict[str, Any]) -> None:
    """Apply one PCB REGION record to the model under construction."""
    prohibits = [str(x) for x in (data.get("prohibitType") or []) if x]
    if data.get("regionType") == "PROHIBIT" or "COPPER" in prohibits:
        model.keepout_regions.append(
            CopperKeepout(
                region_id=rec_id,
                layer_id=int(data.get("layerId", 0) or 0),
                prohibit_types=prohibits,
                path=data.get("path"),
                name=str(data.get("name", "") or ""),
            )
        )


def _on_pcb_board(model: PcbModel, state: _PcbLoadState, rec_id: str, data: dict[str, Any]) -> None:
    """Apply one PCB BOARD record to the model under construction."""
    bpath = data.get("path")
    if isinstance(bpath, list) and bpath:
        if isinstance(bpath[0], list):
            state.board_record_outlines.append(bpath[0])
            state.board_record_cutouts.extend(sub for sub in bpath[1:] if isinstance(sub, list) and sub)
        else:
            state.board_record_outlines.append(bpath)


def _on_pcb_poly(model: PcbModel, state: _PcbLoadState, rec_id: str, data: dict[str, Any]) -> None:
    """Apply one PCB POLY record to the model under construction."""
    ppath = data.get("path")
    if isinstance(ppath, list) and ppath:
        if ppath[0] in ("R", "CIRCLE"):
            model.board_outline.append(ppath)
        else:
            from layout_polish.optimizers.geometry2d import _extract_polygon_vertices

            verts = _extract_polygon_vertices(ppath)
            if len(verts) >= 3 and math.hypot(verts[0][0] - verts[-1][0], verts[0][1] - verts[-1][1]) <= 2.0:
                model.board_outline.append(ppath)
            elif len(verts) >= 2:
                state.layer11_segments.append(verts)
                if data.get("polyType") == "BOARD_OUTLINE" and len(verts) >= 3:
                    model.board_outline.append(ppath)


def _on_pcb_string(model: PcbModel, state: _PcbLoadState, rec_id: str, data: dict[str, Any]) -> None:
    """Apply one PCB STRING record to the model under construction."""
    layer_id = int(data.get("layerId", 0) or 0)
    text_val = str(data.get("text", "") or "")
    if layer_id in (3, 4) and text_val and data.get("x") is not None and data.get("y") is not None:
        model.silkscreen_texts.append(
            SilkscreenText(
                string_id=rec_id,
                text=text_val,
                layer_id=layer_id,
                x=float(data["x"]),
                y=float(data["y"]),
                angle=float(data.get("angle", 0.0) or 0.0),
                font_size=float(data.get("fontSize", 45.0) or 45.0),
                stroke_width=float(data.get("strokeWidth", 6.0) or 6.0),
                origin=str(data.get("origin", "LEFT_BOTTOM") or "LEFT_BOTTOM"),
                mirror=bool(data.get("mirror", False)),
                locked=bool(data.get("locked", False)),
            )
        )


def _on_pcb_rule(model: PcbModel, state: _PcbLoadState, rec_id: str, data: dict[str, Any]) -> None:
    """Record a RULE summary; never guess safeSpacing axis semantics."""
    import json as _json

    try:
        key = _json.loads(rec_id) if rec_id.startswith("[") else rec_id
    except Exception:
        key = rec_id
    category = key[1] if isinstance(key, list) and len(key) > 1 else ""
    name = key[2] if isinstance(key, list) and len(key) > 2 else str(key)
    ctx = data.get("ruleContext") or {}
    entry: dict[str, Any] = {
        "category": str(category), "name": str(name),
        "rule_state": data.get("ruleState"), "unit": ctx.get("unit"),
    }
    if category == "SAFE":
        values: set[float] = set()
        for layer in ctx.get("safeSpacing") or []:
            for row in (layer.get("content") or []):
                for v in row or []:
                    try:
                        values.add(float(v))
                    except (TypeError, ValueError):
                        pass
        entry["safe_spacing_values_mil"] = sorted(values)
        entry["axis_semantics"] = "unverified_not_consumed"
    rules = model.design_rules.setdefault("rules", [])
    rules.append(entry)


def _apply_pcb_record(
    model: PcbModel, state: _PcbLoadState, rec_type: str, rec_id: str, data: dict[str, Any]
) -> None:
    """Dispatch one PCB log record to its per-type handler."""
    if rec_type == "META":
        _on_pcb_meta(model, state, rec_id, data)
    elif rec_type == "LAYER":
        _on_pcb_layer(model, state, rec_id, data)
    elif rec_type == "LAYER_PHYS":
        _on_pcb_layer_phys(model, state, rec_id, data)
    elif rec_type == "PREFERENCE":
        _on_pcb_preference(model, state, rec_id, data)
    elif rec_type == "NET":
        _on_pcb_net(model, state, rec_id, data)
    elif rec_type == "COMPONENT":
        _on_pcb_component(model, state, rec_id, data)
    elif rec_type == "ATTR":
        _on_pcb_attr(model, state, rec_id, data)
    elif rec_type == "PAD_NET":
        _on_pcb_pad_net(model, state, rec_id, data)
    elif rec_type == "LINE":
        _on_pcb_line(model, state, rec_id, data)
    elif rec_type == "ARC":
        _on_pcb_arc(model, state, rec_id, data)
    elif rec_type == "VIA":
        _on_pcb_via(model, state, rec_id, data)
    elif rec_type == "POUR":
        _on_pcb_pour(model, state, rec_id, data)
    elif rec_type == "POURED":
        _on_pcb_poured(model, state, rec_id, data)
    elif rec_type == "REGION":
        _on_pcb_region(model, state, rec_id, data)
    elif rec_type == "BOARD":
        _on_pcb_board(model, state, rec_id, data)
    elif rec_type == "POLY" and (data.get("polyType") == "BOARD_OUTLINE" or int(data.get("layerId", 0) or 0) == 11):
        _on_pcb_poly(model, state, rec_id, data)
    elif rec_type == "STRING":
        _on_pcb_string(model, state, rec_id, data)
    elif rec_type == "RULE":
        _on_pcb_rule(model, state, rec_id, data)
    else:
        state.unknown_record_counts[rec_type or "<empty>"] = (
            state.unknown_record_counts.get(rec_type or "<empty>", 0) + 1
        )


def _finalize_board_outlines(model: PcbModel, state: _PcbLoadState) -> None:
    """Merge explicit BOARD/POLY outlines with stitched layer-11 LINE/ARC loops."""
    # Finalize board outlines: prefer explicit BOARD / POLY outlines, plus stitched layer-11 LINE/ARC loops
    if state.board_record_outlines:
        model.board_outline.extend(state.board_record_outlines)
    if state.board_record_cutouts:
        model.board_cutouts.extend(state.board_record_cutouts)
    open_chains: list[list[tuple[float, float]]] = []
    if state.layer11_segments:
        from layout_polish.optimizers.geometry2d import stitch_segments_to_polygons

        for loop in stitch_segments_to_polygons(
            state.layer11_segments, open_out=open_chains
        ):
            model.board_outline.append(loop)
    model.board_outline_open_chains = open_chains
    if open_chains:
        model.board_outline_status = "open"
        model.degradation.add(
            "BOARD_OUTLINE_OPEN",
            f"板框线存在 {len(open_chains)} 段无法闭合的开放链，依赖板边/板框的写入已降级",
            severity="error",
            source=str(model.pcb_path),
        )
    elif model.board_outline:
        model.board_outline_status = "closed"
    else:
        model.board_outline_status = "missing"
        model.degradation.add(
            "BOARD_OUTLINE_MISSING",
            "未解析到闭合板框，依赖板边的检查/写入按缺失降级",
            severity="warning",
            source=str(model.pcb_path),
        )


def _hydrate_component_attrs(
    comp: ComponentItem, attrs: dict[str, dict[str, Any]], device_footprints: dict[str, str]
) -> None:
    """Fill designator, silkscreen item, footprint and extra attributes for one component."""
    des_attr = attrs.get("Designator")
    fp_attr = attrs.get("Footprint")
    if des_attr:
        comp.designator = str(des_attr.get("value", "") or "")
        if des_attr.get("x") is not None and des_attr.get("y") is not None:
            comp.silkscreen = SilkscreenItem(
                attr_id=str(des_attr["_id"]),
                component_id=comp.comp_id,
                designator=comp.designator,
                layer_id=int(des_attr.get("layerId", 3) or 3),
                x=float(des_attr["x"]),
                y=float(des_attr["y"]),
                angle=float(des_attr.get("angle", 0.0) or 0.0),
                font_size=float(des_attr.get("fontSize", 45.0) or 45.0),
                stroke_width=float(des_attr.get("strokeWidth", 6.0) or 6.0),
                visible=bool(des_attr.get("valueVisible", True)),
                origin=str(des_attr.get("origin", "LEFT_BOTTOM") or "LEFT_BOTTOM"),
                locked=bool(des_attr.get("locked", False)),
                mirror=bool(des_attr.get("mirror", False)),
            )
    if fp_attr:
        comp.footprint_uuid = str(fp_attr.get("value", "") or "")
    for k, v in attrs.items():
        if k not in ("Designator", "Footprint"):
            comp.attrs[k] = v.get("value")
    if not comp.footprint_uuid:
        dev_uuid = str(comp.attrs.get("Device") or "")
        if dev_uuid and dev_uuid in device_footprints:
            comp.footprint_uuid = device_footprints[dev_uuid]


def _hydrate_component_pads(
    comp: ComponentItem,
    footprints: dict[str, dict[str, dict[str, Any]]],
    pad_nets: dict[tuple[str, str], str],
    is_bottom: bool,
) -> None:
    """Resolve footprint pads to world-space PadWorld entries for one component."""
    fp_pads = footprints.get(comp.footprint_uuid, {})
    for pad_elem_id, pdata in fp_pads.items():
        lx = float(pdata.get("centerX", 0.0) or 0.0)
        ly = float(pdata.get("centerY", 0.0) or 0.0)
        wx, wy = _rotate_local_to_world(comp.x, comp.y, comp.angle, lx, ly, is_bottom)
        dp = pdata.get("defaultPad") or {}
        pw = float(dp.get("width", 20.0) or 20.0)
        ph = float(dp.get("height", pw) or pw)
        local_pad_layer = int(pdata.get("layerId", comp.layer_id) or comp.layer_id)
        pad_layer = _BOTTOM_LAYER_MIRROR_MAP.get(local_pad_layer, local_pad_layer) if is_bottom else local_pad_layer
        pad_local_angle = float(pdata.get("padAngle", 0.0) or 0.0)
        world_pad_angle = (comp.angle - pad_local_angle) % 360.0 if is_bottom else (comp.angle + pad_local_angle) % 360.0
        hole_data = pdata.get("hole")
        hole_w = float(hole_data.get("width", 0.0) or 0.0) if isinstance(hole_data, dict) else 0.0
        hole_h = float(hole_data.get("height", 0.0) or 0.0) if isinstance(hole_data, dict) else 0.0
        has_real_hole = hole_w > 1e-6 or hole_h > 1e-6
        is_th = has_real_hole or pad_layer == 12
        top_se = _safe_solder_expansion(pdata.get("topSolderExpansion"))
        bot_se = _safe_solder_expansion(pdata.get("bottomSolderExpansion"))
        if is_th:
            solder_exp = max(top_se, bot_se)
        elif local_pad_layer == 2:
            solder_exp = bot_se
        else:
            solder_exp = top_se
        plated = bool(pdata.get("plated", True))
        comp.pads.append(
            PadWorld(
                component_id=comp.comp_id,
                designator=comp.designator,
                pad_id=pad_elem_id,
                pad_num=str(pdata.get("num", "")),
                net_name=pad_nets.get((comp.comp_id, pad_elem_id), ""),
                layer_id=pad_layer,
                x=wx,
                y=wy,
                width=pw,
                height=ph,
                is_through_hole=is_th,
                angle=world_pad_angle,
                hole_width=hole_w,
                hole_height=hole_h,
                solder_mask_expansion=solder_exp,
                plated=plated,
            )
        )


def _hydrate_component_graphics(
    comp: ComponentItem,
    footprint_graphics: dict[str, list[tuple[str, dict[str, Any]]]],
    is_bottom: bool,
) -> None:
    """Resolve footprint outline graphics to world-space polylines for one component."""
    fp_gfx = footprint_graphics.get(comp.footprint_uuid)
    if fp_gfx:
        from layout_polish.optimizers.geometry2d import extract_path_polylines, sample_two_point_arc

        gfx_xs: list[float] = []
        gfx_ys: list[float] = []
        for gtype, gdata in fp_gfx:
            local_lid = int(gdata.get("layerId", 0) or 0)
            world_lid = _BOTTOM_LAYER_MIRROR_MAP.get(local_lid, local_lid) if is_bottom else local_lid
            gwidth = float(gdata.get("width", 0.0) or 0.0)
            half_gw = min(max(0.0, gwidth) * 0.5, 10.0)
            local_polylines: list[tuple[list[tuple[float, float]], bool]] = []
            if gtype == "LINE":
                sx = float(gdata.get("startX", 0.0) or 0.0)
                sy = float(gdata.get("startY", 0.0) or 0.0)
                ex = float(gdata.get("endX", 0.0) or 0.0)
                ey = float(gdata.get("endY", 0.0) or 0.0)
                local_polylines.append(([(sx, sy), (ex, ey)], False))
            elif gtype == "ARC":
                sx = float(gdata.get("startX", 0.0) or 0.0)
                sy = float(gdata.get("startY", 0.0) or 0.0)
                ex = float(gdata.get("endX", 0.0) or 0.0)
                ey = float(gdata.get("endY", 0.0) or 0.0)
                ang = float(gdata.get("angle", 0.0) or 0.0)
                pts_l = [(sx, sy)] + sample_two_point_arc(sx, sy, ex, ey, ang, segments=16)
                local_polylines.append((pts_l, False))
            elif gtype == "POLY":
                local_polylines.extend(extract_path_polylines(gdata.get("path"), circle_segments=24))

            for lpts, is_closed in local_polylines:
                if len(lpts) < 2:
                    continue
                wpts = [
                    _rotate_local_to_world(comp.x, comp.y, comp.angle, px, py, is_bottom)
                    for px, py in lpts
                ]
                comp.outline_graphics.append(
                    FootprintGraphic(
                        kind=gtype,
                        layer_id=world_lid,
                        points=wpts,
                        width=gwidth,
                        closed=is_closed,
                    )
                )
                for wx, wy in wpts:
                    gfx_xs.extend((wx - half_gw, wx + half_gw))
                    gfx_ys.extend((wy - half_gw, wy + half_gw))
        if gfx_xs and gfx_ys:
            comp.outline_bbox = (min(gfx_xs), min(gfx_ys), max(gfx_xs), max(gfx_ys))


def _hydrate_components(
    model: PcbModel,
    footprints: dict[str, dict[str, dict[str, Any]]],
    footprint_graphics: dict[str, list[tuple[str, dict[str, Any]]]],
    device_footprints: dict[str, str],
    state: _PcbLoadState,
) -> None:
    """Hydrate every component with designator, footprint, world pads and outline graphics."""
    for comp_id, comp in model.components.items():
        attrs = state.comp_attrs.get(comp_id, {})
        _hydrate_component_attrs(comp, attrs, device_footprints)
        is_bottom = comp.layer_id == 2
        _hydrate_component_pads(comp, footprints, state.pad_nets, is_bottom)
        _hydrate_component_graphics(comp, footprint_graphics, is_bottom)


def _decode_poured_fills(
    model: PcbModel,
    poured_by_id: dict[str, list[dict[str, Any]]],
    cache_key: tuple[str, int, int, str] | None = None,
) -> None:
    """Decode POURED fill regions and thermal spokes into the model pours."""
    if poured_by_id:
        from layout_polish.optimizers.geometry2d import decode_poured_fill_regions, decode_poured_thermal_spokes

        for pour in model.pours:
            raw_fills = poured_by_id.get(pour.pour_id)
            if not raw_fills:
                continue
            if cache_key is not None:
                pk = (*cache_key, pour.pour_id)
                with _PARSE_CACHE_LOCK:
                    hit = _POURED_DECODE_CACHE.get(pk)
                if hit is not None:
                    pour.filled_regions = list(hit[0])
                    pour.thermal_spokes = list(hit[1])
                    continue
                filled = decode_poured_fill_regions(raw_fills, scale=10.0)
                spokes = decode_poured_thermal_spokes(raw_fills, scale=10.0)
                with _PARSE_CACHE_LOCK:
                    if len(_POURED_DECODE_CACHE) >= _PARSE_CACHE_MAX_ENTRIES * 16:
                        _POURED_DECODE_CACHE.clear()
                    _POURED_DECODE_CACHE[pk] = (filled, spokes)
                pour.filled_regions = list(filled)
                pour.thermal_spokes = list(spokes)
            else:
                pour.filled_regions = decode_poured_fill_regions(raw_fills, scale=10.0)
                pour.thermal_spokes = decode_poured_thermal_spokes(raw_fills, scale=10.0)


def _resolve_active_copper_layers(model: PcbModel) -> None:
    """Derive the ordered active copper layer stack (Top, inner, Bottom)."""
    copper_set: set[int] = set()
    for lid, ldata in model.layers.items():
        if (lid in (1, 2) or 15 <= lid <= 46) and bool(ldata.get("use")):
            copper_set.add(lid)
    for tr in model.tracks:
        if tr.layer_id in (1, 2) or 15 <= tr.layer_id <= 46:
            copper_set.add(tr.layer_id)
    for arc in model.arcs:
        if arc.layer_id in (1, 2) or 15 <= arc.layer_id <= 46:
            copper_set.add(arc.layer_id)
    for pr in model.pours:
        if pr.layer_id in (1, 2) or 15 <= pr.layer_id <= 46:
            copper_set.add(pr.layer_id)
    if not copper_set and (model.components or model.vias):
        copper_set.update((1, 2))
    inner_layers = sorted(lid for lid in copper_set if 15 <= lid <= 46)
    ordered_copper: list[int] = []
    if 1 in copper_set:
        ordered_copper.append(1)
    ordered_copper.extend(inner_layers)
    if 2 in copper_set:
        ordered_copper.append(2)
    model.active_copper_layers = ordered_copper


def load_pcb_file(epcb2_path: Path) -> PcbModel:
    parse_loss = DegradationReport()
    cache_key = _parse_cache_key(epcb2_path)
    docs = parse_log_documents(epcb2_path, report=parse_loss, _cache_key=cache_key)
    footprints, footprint_graphics, device_footprints, pcb_records = _partition_pcb_documents(docs)
    model = PcbModel(pcb_path=epcb2_path, title=epcb2_path.stem)
    model.degradation.extend(parse_loss)
    state = _PcbLoadState(title_fallback=epcb2_path.stem)
    for rec_type, rec_id, data in pcb_records:
        _apply_pcb_record(model, state, rec_type, rec_id, data)
    _finalize_board_outlines(model, state)
    for rec_type, count in sorted(state.unknown_record_counts.items()):
        model.degradation.add(
            "UNHANDLED_RECORD",
            f"未处理图元记录类型 {rec_type}（{count} 条）",
            severity="warning",
            source=str(epcb2_path),
            count=count,
        )
    _hydrate_components(model, footprints, footprint_graphics, device_footprints, state)
    _decode_poured_fills(model, state.poured_by_id, cache_key=cache_key)
    _resolve_active_copper_layers(model)
    model.stackup = build_stackup(state.layer_phys, state.preference, model.layers)
    return model




def load_eprj3_project(project_path: str | Path) -> Eprj3Project:
    """Load an `.eprj3` directory (or path to `<name>.eprj3` manifest)."""
    p = Path(project_path)
    if p.is_file() and p.suffix == ".eprj3":
        manifest_path = p
        root_dir = p.parent
    elif p.is_dir():
        manifests = list(p.glob("*.eprj3"))
        if not manifests:
            raise FileNotFoundError(f"目录 {p} 中未找到 .eprj3 工程索引文件")
        manifest_path = manifests[0]
        root_dir = p
    else:
        raise FileNotFoundError(f"无效的 .eprj3 工程路径: {p}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    pcb_files = sorted(root_dir.glob("pcb/*.epcb2"))
    sch_files = sorted(root_dir.glob("sch/**/*.esch2"))
    pcbs = [load_pcb_file(pf) for pf in pcb_files]
    from layout_polish.parser.esch2_loader import load_schematic_file, merge_schematics

    proj_name = str(manifest.get("name") or manifest_path.stem)
    schematics = [load_schematic_file(sf) for sf in sch_files]
    merged_sch = merge_schematics(schematics, project_name=proj_name)
    project_report = DegradationReport()
    for pcb in pcbs:
        project_report.extend(pcb.degradation)
    for sch in schematics:
        project_report.extend(getattr(sch, "degradation", None))
    return Eprj3Project(
        root_dir=root_dir,
        manifest_path=manifest_path,
        name=proj_name,
        manifest=manifest,
        pcb_files=pcb_files,
        sch_files=sch_files,
        pcbs=pcbs,
        schematics=schematics,
        schematic=merged_sch,
        degradation=project_report,
    )
