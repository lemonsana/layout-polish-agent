"""Controlled temporary snapshot manager for JLCEDA Pro Live Canvas Mode.

Accepts either a base64-encoded `.epro2` archive (primary path from
`eda.sys_FileManager.getProjectFile`) or a fallback PCB document source payload
(`eda.sys_FileManager.getDocumentSource` + `getDocumentFootprintSources` + optional
component world pads), unpacks/assembles into an isolated temporary `.eprj3` directory
outside the repository, matches the active PCB document, and enforces upload/zip-bomb
limits plus automatic cleanup.
"""

from __future__ import annotations

import atexit
import base64
import binascii
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from layout_polish.parser.eprj3_loader import (
    _BOTTOM_LAYER_MIRROR_MAP,
    load_eprj3_project,
    parse_log_documents,
)
from layout_polish.parser.epro2_unpacker import unpack_epro2_to_eprj3
from layout_polish.path_policy import (
    ArchiveLimits,
    PathPolicyError,
    inspect_archive,
    safe_filename,
)

LIVE_PROJECT_PREFIX = "live:"

# Live-side multilayer provenance (E12; LIMITATIONS-REPORT.md item 9).
# The live side (extension iframe + bridge) has NO stackup source: the
# extension only reads per-primitive layer ids via getState_Layer, and the
# `pcb_Layer` API is unverified, so no live stackup, layer-role table or
# cross-layer topology exists. A live snapshot is re-materialised as
# `.eprj3`/`.epcb2` log files and re-loaded by the OFFLINE loader, so an
# offline stackup may be computable from the re-materialised stream -- but
# that is an offline conclusion about a file, not a live-verified one, and
# whether the real live `documentSource` even carries LAYER_PHYS records is
# unverified. Every live report surface therefore states all three fields
# as "unknown" explicitly, instead of inheriting the offline result or
# leaving the field absent (an absent field would let a future consumer
# silently substitute the offline conclusion). Never default to a stackup
# here, and never call the unverified `pcb_Layer` API to fill one in.
LIVE_MULTILAYER_UNKNOWN: dict[str, str] = {
    "stackup": "unknown",
    "layer_roles": "unknown",
    "cross_layer_topology": "unknown",
    "reason": (
        "E12: the live side (extension/bridge) has no stackup source and the "
        "pcb_Layer API is unverified; no live stackup, layer-role table or "
        "cross-layer topology is available, so offline conclusions must not "
        "be presented as live conclusions."
    ),
    "source": "live",
}
DEFAULT_MAX_UPLOAD_BYTES = 40 * 1024 * 1024   # 40 MiB JSON HTTP body limit
DEFAULT_MAX_DECODED_BYTES = 30 * 1024 * 1024  # 30 MiB decoded binary/text limit
DEFAULT_MAX_EPRU_BYTES = 128 * 1024 * 1024    # 128 MiB zip-bomb guard for .epru
DEFAULT_MAX_RETAINED = 16
_SNAPSHOT_ID_RE = re.compile(r"^live_[0-9]{8}_[0-9]{6}_[0-9a-f]{8}$")
# D-S2-02: persistent snapshot registry (``snapshots.json``) next to the
# snapshot dirs, written atomically (tmp + ``os.replace``) exactly like
# ``live_link.json`` / ``live_state.json``. Without it the registry was
# memory-only and every snapshot id died with a bridge restart, even
# though the snapshot directories (and the mailbox pushes pointing at
# them) survived on disk.
SNAPSHOT_REGISTRY_FILENAME = "snapshots.json"
SNAPSHOT_REGISTRY_VERSION = 1


def is_valid_snapshot_id(snapshot_id: str) -> bool:
    """True for a well-formed snapshot id, with or without the ``live:`` prefix."""
    clean = (snapshot_id or "").strip()
    if clean.startswith(LIVE_PROJECT_PREFIX):
        clean = clean[len(LIVE_PROJECT_PREFIX):]
    return bool(_SNAPSHOT_ID_RE.match(clean))


def _fingerprint_eprj3_dir(eprj3_dir: Path) -> str:
    """Content fingerprint of an unpacked ``.eprj3`` (board log files only).

    The manifest (``.eprj3``) is excluded: ``document_source``
    snapshots synthesise it with the capture time, so it differs on
    every push even for an unchanged board. The ``.epcb2``/``.esch2``
    log streams are the board content and are byte-stable across
    re-exports of an unchanged board, so identical boards
    fingerprint identically while any real edit changes the
    fingerprint. Returns "" when the directory cannot be read
    (fail-open: no dedupe, never a crash).
    """
    try:
        digest = hashlib.sha256()
        files = sorted(
            (
                p
                for p in Path(eprj3_dir).rglob("*")
                if p.is_file() and p.suffix.lower() in (".epcb2", ".esch2")
            ),
            key=lambda p: str(p.relative_to(eprj3_dir)),
        )
        if not files:
            return ""
        for p in files:
            rel = str(p.relative_to(eprj3_dir)).replace(os.sep, "/")
            digest.update(rel.encode("utf-8"))
            digest.update(b"\0")
            digest.update(p.read_bytes())
            digest.update(b"\0")
        return digest.hexdigest()
    except OSError:
        return ""


@dataclass
class LiveSnapshot:
    snapshot_id: str
    mode: str  # "epro2" | "document_source"
    project_name: str
    root_dir: Path
    eprj3_dir: Path
    manifest_path: Path
    active_pcb_path: Path
    active_pcb_title: str
    active_pcb_uuid: str
    active_pcb_index: int
    pcb_count: int
    has_schematic: bool
    canvas_origin: dict[str, float] = field(default_factory=lambda: {"offsetX": 0.0, "offsetY": 0.0})
    stats: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    # Content fingerprint of the unpacked board logs (see
    # ``_fingerprint_eprj3_dir``). Two snapshots of the same project +
    # PCB with equal fingerprints are the same board state, so a
    # re-push returns the existing snapshot instead of a duplicate.
    # "" means unknown (pre-upgrade record or unreadable files) and
    # never matches anything.
    content_hash: str = ""
    # Transient per-call flag: True only when this object was returned
    # because an identical snapshot already existed. Never persisted.
    already_exists: bool = False

    def to_public_dict(self) -> dict[str, Any]:        return {
            "snapshot_id": self.snapshot_id,
            "project_ref": f"{LIVE_PROJECT_PREFIX}{self.snapshot_id}",
            "mode": self.mode,
            "project_name": self.project_name,
            "active_pcb_title": self.active_pcb_title,
            "active_pcb_uuid": self.active_pcb_uuid,
            "active_pcb_index": self.active_pcb_index,
            "pcb_count": self.pcb_count,
            "has_schematic": self.has_schematic,
            "canvas_origin": dict(self.canvas_origin),
            "stats": dict(self.stats),
            "warnings": list(self.warnings),
            "created_at": round(self.created_at, 3),
            "content_hash": self.content_hash,
            "sanitization": {"sanitized": False, "retain_original": True,
                             "boundary": "local live-canvas working copy; not a sharing export"},
            "already_exists": bool(self.already_exists),
            # Item 9 (E12): live-side stackup/roles/topology are explicitly
            # "unknown" -- see LIVE_MULTILAYER_UNKNOWN above. A copy is
            # returned so callers cannot mutate the shared constant.
            "multilayer": dict(LIVE_MULTILAYER_UNKNOWN),
        }

    def to_record_dict(self) -> dict[str, Any]:
        """Serializable registry record (D-S2-02). Paths are stored as
        strings; everything else is already JSON-safe."""
        return {
            "snapshot_id": self.snapshot_id,
            "mode": self.mode,
            "project_name": self.project_name,
            "root_dir": str(self.root_dir),
            "eprj3_dir": str(self.eprj3_dir),
            "manifest_path": str(self.manifest_path),
            "active_pcb_path": str(self.active_pcb_path),
            "active_pcb_title": self.active_pcb_title,
            "active_pcb_uuid": self.active_pcb_uuid,
            "active_pcb_index": self.active_pcb_index,
            "pcb_count": self.pcb_count,
            "has_schematic": self.has_schematic,
            "canvas_origin": dict(self.canvas_origin),
            "stats": dict(self.stats),
            "warnings": list(self.warnings),
            "created_at": self.created_at,
            "content_hash": self.content_hash,
        }

    @classmethod
    def from_record_dict(cls, rec: dict[str, Any]) -> "LiveSnapshot | None":
        """Rebuild a snapshot from a registry record. Returns ``None``
        when the record is malformed or its files are gone (the caller
        drops such entries instead of crashing the bridge)."""
        try:
            snap_id = str(rec["snapshot_id"])
            if not _SNAPSHOT_ID_RE.match(snap_id):
                return None
            root_dir = Path(str(rec["root_dir"]))
            manifest_path = Path(str(rec["manifest_path"]))
            active_pcb_path = Path(str(rec["active_pcb_path"]))
            if not root_dir.is_dir() or not manifest_path.is_file() or not active_pcb_path.is_file():
                return None
            return cls(
                snapshot_id=snap_id,
                mode=str(rec.get("mode") or "epro2"),
                project_name=str(rec.get("project_name") or "LiveProject"),
                root_dir=root_dir,
                eprj3_dir=Path(str(rec["eprj3_dir"])),
                manifest_path=manifest_path,
                active_pcb_path=active_pcb_path,
                active_pcb_title=str(rec.get("active_pcb_title") or ""),
                active_pcb_uuid=str(rec.get("active_pcb_uuid") or ""),
                active_pcb_index=int(rec.get("active_pcb_index") or 0),
                pcb_count=int(rec.get("pcb_count") or 1),
                has_schematic=bool(rec.get("has_schematic", False)),
                canvas_origin=_normalize_canvas_origin(rec.get("canvas_origin")),
                stats={str(k): int(v) for k, v in (rec.get("stats") or {}).items()},
                warnings=[str(w) for w in (rec.get("warnings") or [])],
                created_at=float(rec.get("created_at") or 0.0),
                content_hash=str(rec.get("content_hash") or ""),
            )
        except (KeyError, TypeError, ValueError):
            return None


def _normalize_canvas_origin(raw: Any) -> dict[str, float]:
    if not isinstance(raw, dict):
        return {"offsetX": 0.0, "offsetY": 0.0}
    try:
        ox = float(raw.get("offsetX", 0.0) or 0.0)
        oy = float(raw.get("offsetY", 0.0) or 0.0)
        if not (math.isfinite(ox) and math.isfinite(oy)):
            return {"offsetX": 0.0, "offsetY": 0.0}
        return {"offsetX": round(ox, 4), "offsetY": round(oy, 4)}
    except (TypeError, ValueError):
        return {"offsetX": 0.0, "offsetY": 0.0}


def _world_to_local(
    cx: float,
    cy: float,
    angle_deg: float,
    wx: float,
    wy: float,
    bottom_layer: bool,
) -> tuple[float, float]:
    """Exact inverse of `eprj3_loader._rotate_local_to_world`."""
    dx = wx - cx
    dy = wy - cy
    rad = math.radians(angle_deg)
    ca, sa = math.cos(rad), math.sin(rad)
    lx = dx * ca + dy * sa
    ly = -dx * sa + dy * ca
    if bottom_layer:
        lx = -lx
    return (round(lx, 4), round(ly, 4))


def _read_pcb_dochead_uuid(epcb2_path: Path) -> str:
    try:
        with epcb2_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if "DOCHEAD" not in line or "||" not in line:
                    continue
                outer_s, inner_s = line.split("||", 1)
                outer = json.loads(outer_s)
                if outer.get("type") != "DOCHEAD":
                    continue
                inner_clean = inner_s.strip().rstrip("|")
                inner = json.loads(inner_clean) if inner_clean else {}
                if isinstance(inner, dict) and str(inner.get("docType", "")).upper() == "PCB":
                    return str(inner.get("uuid") or "")
    except (OSError, ValueError):
        pass
    return ""


def _match_active_pcb(
    pcbs: list[Any],
    manifest: dict[str, Any],
    *,
    pcb_uuid: str | None = None,
    pcb_name: str | None = None,
) -> tuple[int, str, list[str]]:
    """Return `(active_index, matched_uuid, warnings)` matching current EDA canvas PCB."""
    if not pcbs:
        raise ValueError("快照中未找到任何 PCB 文档（.epcb2）")
    warnings: list[str] = []
    want_uuid = (pcb_uuid or "").strip()
    want_name = (pcb_name or "").strip().lower()

    pcb_doc_uuids = [_read_pcb_dochead_uuid(p.pcb_path) for p in pcbs]
    profile_pcbs = (manifest.get("profile") or {}).get("pcbs") or {}
    uuid_to_title = {
        str(k): str((v or {}).get("title") or "")
        for k, v in profile_pcbs.items()
        if isinstance(v, dict)
    }

    # 1) Exact match by DOCHEAD UUID
    if want_uuid:
        for idx, duuid in enumerate(pcb_doc_uuids):
            if duuid and duuid == want_uuid:
                return idx, duuid, warnings
        # Fallback via manifest profile.pcbs UUID -> title
        mapped_title = uuid_to_title.get(want_uuid, "").strip().lower()
        if mapped_title:
            for idx, p in enumerate(pcbs):
                if mapped_title in {p.title.strip().lower(), p.pcb_path.stem.lower()}:
                    return idx, want_uuid, warnings

    # 2) Match by active PCB name / filename stem
    if want_name:
        for idx, p in enumerate(pcbs):
            candidates = {p.title.strip().lower(), p.pcb_path.stem.lower(), p.pcb_path.name.lower()}
            if want_name in candidates:
                return idx, pcb_doc_uuids[idx] or want_uuid, warnings

    if len(pcbs) > 1 and (want_uuid or want_name):
        # LC-07: never silently default to the first PCB in a multi-PCB
        # project when the caller asked for a specific board. The old
        # fallback applied one board's edits to another board's canvas.
        raise ValueError(
            f"未能按当前激活板卡（name={pcb_name!r}, uuid={pcb_uuid!r}）精确匹配多板工程，"
            "已拒绝默认选中第一块 PCB，请确认当前激活的 PCB 后重新抓取快照"
        )
    return 0, pcb_doc_uuids[0] or want_uuid, warnings


def _normalize_footprint_block(fp_uuid: str, doc_source: str) -> list[str]:
    """Ensure a footprint source block starts with a valid `DOCHEAD` (docType=FOOTPRINT, uuid=fp_uuid)."""
    raw_lines = [ln.rstrip("\r\n") for ln in doc_source.splitlines() if ln.strip() and "||" in ln]
    if not raw_lines:
        return []
    first_outer_s, first_inner_s = raw_lines[0].split("||", 1)
    try:
        first_outer = json.loads(first_outer_s)
        first_inner = json.loads(first_inner_s.rstrip("|") or "{}")
    except ValueError:
        first_outer = {}
        first_inner = {}

    if first_outer.get("type") == "DOCHEAD" and isinstance(first_inner, dict):
        first_inner["docType"] = "FOOTPRINT"
        if fp_uuid and not first_inner.get("uuid"):
            first_inner["uuid"] = fp_uuid
        elif fp_uuid and first_inner.get("uuid") != fp_uuid:
            # Keep requested footprintUuid so COMPONENT ATTR Footprint resolves cleanly
            first_inner["uuid"] = fp_uuid
        head_line = f'{{"type":"DOCHEAD"}}||{json.dumps(first_inner, ensure_ascii=False, separators=(",", ":"))}|'
        return [head_line, *raw_lines[1:]]

    head_inner = {"docType": "FOOTPRINT", "uuid": fp_uuid, "updateTime": 0, "version": "0"}
    head_line = f'{{"type":"DOCHEAD"}}||{json.dumps(head_inner, ensure_ascii=False, separators=(",", ":"))}|'
    return [head_line, *raw_lines]


def _synthesize_missing_footprints_from_pads(
    pcb_lines: list[str],
    existing_fp_uuids: set[str],
    component_pads: list[dict[str, Any]],
) -> tuple[list[str], list[str]]:
    """Synthesize minimal `FOOTPRINT` blocks & PCB links when `getDocumentFootprintSources()` is empty."""
    if not component_pads:
        return [], []

    # Quick parse of COMPONENT poses and existing Footprint ATTRs from pcb_lines
    comps: dict[str, dict[str, Any]] = {}
    comp_fp_attr: dict[str, str] = {}
    comp_des: dict[str, str] = {}
    max_ticket = 100
    for line in pcb_lines:
        if "||" not in line:
            continue
        outer_s, inner_s = line.split("||", 1)
        try:
            outer = json.loads(outer_s)
            ticket = int(outer.get("ticket", 0) or 0)
            if ticket > max_ticket:
                max_ticket = ticket
            rec_type = outer.get("type")
            rec_id = str(outer.get("id", ""))
            inner_clean = inner_s.rstrip("|")
            if not inner_clean or inner_clean == '""':
                continue
            inner = json.loads(inner_clean)
            if not isinstance(inner, dict):
                continue
            if rec_type == "COMPONENT" and rec_id:
                comps[rec_id] = inner
            elif rec_type == "ATTR":
                pid = str(inner.get("parentId", ""))
                key = str(inner.get("key", ""))
                if pid and key == "Footprint":
                    comp_fp_attr[pid] = str(inner.get("value", "") or "")
                elif pid and key == "Designator":
                    comp_des[pid] = str(inner.get("value", "") or "")
        except ValueError:
            continue

    des_to_comp_id = {v: k for k, v in comp_des.items() if v}
    fp_blocks_lines: list[str] = []
    pcb_append_lines: list[str] = []
    inv_bottom_layer = {v: k for k, v in _BOTTOM_LAYER_MIRROR_MAP.items()}

    for entry in component_pads:
        if not isinstance(entry, dict):
            continue
        cid = str(entry.get("compId") or "").strip()
        if cid not in comps:
            des = str(entry.get("designator") or "").strip()
            cid = des_to_comp_id.get(des, "")
        if not cid or cid not in comps:
            continue
        fp_uuid = comp_fp_attr.get(cid, "")
        if fp_uuid and fp_uuid in existing_fp_uuids:
            continue
        pads = entry.get("pads")
        if not isinstance(pads, list) or not pads:
            continue

        synth_fp_uuid = fp_uuid or f"live_fp_{cid}"
        existing_fp_uuids.add(synth_fp_uuid)
        cinfo = comps[cid]
        cx = float(cinfo.get("x", 0.0) or 0.0)
        cy = float(cinfo.get("y", 0.0) or 0.0)
        c_angle = float(cinfo.get("angle", 0.0) or 0.0)
        is_bottom = int(cinfo.get("layerId", 1) or 1) == 2

        head_inner = {"docType": "FOOTPRINT", "uuid": synth_fp_uuid, "updateTime": 0, "version": "0"}
        fp_blocks_lines.append(
            f'{{"type":"DOCHEAD"}}||{json.dumps(head_inner, ensure_ascii=False, separators=(",", ":"))}|'
        )

        if not fp_uuid:
            max_ticket += 1
            attr_outer = {"type": "ATTR", "ticket": max_ticket, "id": f"live_fp_attr_{cid}"}
            attr_inner = {"parentId": cid, "key": "Footprint", "value": synth_fp_uuid, "valueVisible": False}
            pcb_append_lines.append(
                f"{json.dumps(attr_outer, separators=(',', ':'))}||{json.dumps(attr_inner, ensure_ascii=False, separators=(',', ':'))}|"
            )

        for p_idx, pad in enumerate(pads, start=1):
            if not isinstance(pad, dict):
                continue
            wx = float(pad.get("x", cx) or 0.0)
            wy = float(pad.get("y", cy) or 0.0)
            lx, ly = _world_to_local(cx, cy, c_angle, wx, wy, is_bottom)
            w_layer = int(pad.get("layer", 1) or 1)
            local_layer = inv_bottom_layer.get(w_layer, w_layer) if is_bottom else w_layer
            w_rot = float(pad.get("rotation", 0.0) or 0.0)
            local_rot = (c_angle - w_rot) % 360.0 if is_bottom else (w_rot - c_angle) % 360.0
            pw = max(1.0, float(pad.get("width", 20.0) or 20.0))
            ph = max(1.0, float(pad.get("height", pw) or pw))
            hw = max(0.0, float(pad.get("holeWidth", 0.0) or 0.0))
            hh = max(0.0, float(pad.get("holeHeight", hw) or hw))
            pad_num = str(pad.get("padNum") or p_idx)
            pad_elem_id = str(pad.get("padId") or f"lp{p_idx}")
            net_name = str(pad.get("net") or "")

            pad_outer = {"type": "PAD", "ticket": p_idx, "id": pad_elem_id}
            pad_inner: dict[str, Any] = {
                "layerId": local_layer,
                "num": pad_num,
                "centerX": lx,
                "centerY": ly,
                "padAngle": round(local_rot, 4),
                "defaultPad": {"width": round(pw, 4), "height": round(ph, 4)},
                "plated": bool(pad.get("plated", True)),
            }
            if hw > 1e-6 or hh > 1e-6:
                pad_inner["hole"] = {"width": round(hw, 4), "height": round(hh, 4)}
            fp_blocks_lines.append(
                f"{json.dumps(pad_outer, separators=(',', ':'))}||{json.dumps(pad_inner, ensure_ascii=False, separators=(',', ':'))}|"
            )

            if net_name:
                max_ticket += 1
                pn_id = json.dumps(["PAD_NET", cid, pad_num, pad_elem_id], separators=(",", ":"))
                pn_outer = {"type": "PAD_NET", "ticket": max_ticket, "id": pn_id}
                pn_inner = {"padNet": net_name}
                pcb_append_lines.append(
                    f"{json.dumps(pn_outer, ensure_ascii=False, separators=(',', ':'))}||{json.dumps(pn_inner, ensure_ascii=False, separators=(',', ':'))}|"
                )

    return fp_blocks_lines, pcb_append_lines


class LiveSnapshotManager:
    """Thread-safe temporary snapshot store for Live Canvas Mode."""

    def __init__(
        self,
        base_dir: Path | None = None,
        *,
        max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES,
        max_decoded_bytes: int = DEFAULT_MAX_DECODED_BYTES,
        max_epru_bytes: int = DEFAULT_MAX_EPRU_BYTES,
        max_retained: int = DEFAULT_MAX_RETAINED,
    ) -> None:
        self.base_dir = (
            Path(base_dir).resolve()
            if base_dir is not None
            else (Path(tempfile.gettempdir()) / "layout_polish_live_snapshots").resolve()
        )
        self.max_upload_bytes = int(max_upload_bytes)
        self.max_decoded_bytes = int(max_decoded_bytes)
        self.max_epru_bytes = int(max_epru_bytes)
        self.max_retained = max(2, int(max_retained))
        self._lock = threading.Lock()
        self._snapshots: dict[str, LiveSnapshot] = {}
        self._order: list[str] = []
        # LC-12: snapshots referenced by a not-yet-applied Live Canvas op
        # are pinned so FIFO eviction cannot drop their before-baseline.
        self._pinned: set[str] = set()
        # R2-13: pins survive Bridge restarts via pins.json next to the
        # snapshot dirs; only pins whose snapshot dir still exists on disk
        # are restored.
        self._pins_path = self.base_dir / "pins.json"
        self._load_pins()
        # D-S2-02: the snapshot registry itself survives restarts via
        # snapshots.json (same atomic-write approach as live_link.json).
        self._registry_path = self.base_dir / SNAPSHOT_REGISTRY_FILENAME
        self._load_registry()
        atexit.register(self._flush_on_exit)

    def _load_pins(self) -> None:
        """Restore pins from ``pins.json`` (R2-13). Only pins whose snapshot
        directory still exists on disk are kept; anything else is dropped."""
        try:
            raw = self._pins_path.read_text(encoding="utf-8")
            data = json.loads(raw)
            pinned = data.get("pinned") if isinstance(data, dict) else None
            if not isinstance(pinned, list):
                return
        except (OSError, ValueError):
            return
        for sid in pinned:
            clean = str(sid or "").strip()
            if _SNAPSHOT_ID_RE.match(clean) and (self.base_dir / clean).is_dir():
                self._pinned.add(clean)

    def _save_pins_locked(self) -> None:
        """Atomically persist the pin set. Caller must hold ``self._lock``."""
        self.base_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.base_dir / f"pins.json.tmp-{os.getpid()}"
        tmp.write_text(
            json.dumps({"pinned": sorted(self._pinned)}, ensure_ascii=False),
            encoding="utf-8",
            newline="\n",
        )
        os.replace(tmp, self._pins_path)

    def persist_pins(self) -> None:
        """Flush the pin set to ``pins.json`` (called on shutdown)."""
        with self._lock:
            self._save_pins_locked()

    # ---- snapshot registry persistence (D-S2-02) ----------------------
    def _load_registry(self) -> None:
        """Restore the snapshot registry from ``snapshots.json``.

        Entries whose files are gone are dropped. A corrupt file is
        backed up (``snapshots.json.corrupt-<ts>``) and rebuilt empty,
        mirroring ``LiveLinkStore`` / ``LiveStateStore``. Snapshot
        directories on disk with no registry entry (e.g. created before
        this fix) are rebuilt best-effort from the manifest on disk, so
        a bridge upgrade does not orphan snapshots pushed earlier.
        """
        records: list[dict[str, Any]] = []
        try:
            raw = self._registry_path.read_text(encoding="utf-8")
            data = json.loads(raw)
            if (
                isinstance(data, dict)
                and data.get("version") == SNAPSHOT_REGISTRY_VERSION
                and isinstance(data.get("snapshots"), list)
            ):
                records = [r for r in data["snapshots"] if isinstance(r, dict)]
            else:
                raise ValueError("快照登记文件格式非法")
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            try:
                stamp = int(time.time())
                target = self._registry_path.with_name(
                    f"{SNAPSHOT_REGISTRY_FILENAME}.corrupt-{stamp}"
                )
                n = 0
                while target.exists():
                    n += 1
                    target = self._registry_path.with_name(
                        f"{SNAPSHOT_REGISTRY_FILENAME}.corrupt-{stamp}-{n}"
                    )
                os.replace(self._registry_path, target)
            except OSError:
                pass
        for rec in records:
            snap = LiveSnapshot.from_record_dict(rec)
            if snap is not None and snap.snapshot_id not in self._snapshots:
                self._snapshots[snap.snapshot_id] = snap
                self._order.append(snap.snapshot_id)
        self._order.sort(key=lambda sid: self._snapshots[sid].created_at)
        self._recover_orphan_dirs()
        self._backfill_content_hashes()

    def _backfill_content_hashes(self) -> int:
        """One-time migration: compute fingerprints for pre-upgrade
        records (created before content hashes existed) from the log
        files still on disk, so they dedupe and collapse exactly like
        new ones. Returns the backfilled count."""
        changed = 0
        with self._lock:
            for sid in list(self._order):
                snap = self._snapshots.get(sid)
                if snap is None or snap.content_hash:
                    continue
                fp = _fingerprint_eprj3_dir(snap.eprj3_dir)
                if fp:
                    snap.content_hash = fp
                    changed += 1
            if changed:
                self._save_registry_locked()
        return changed

    def find_duplicate_groups(self) -> list[list[str]]:
        """Groups of snapshots describing the same board state, oldest
        first within each group. Group key is (project_name,
        active_pcb_uuid, content_hash); records whose fingerprint
        could not be computed (empty hash) group together by
        (project, pcb, "") and collapse to the newest -- a deliberate
        one-time migration choice for pre-upgrade records."""
        grouped: dict[tuple[str, str, str], list[tuple[str, float]]] = {}
        with self._lock:
            for sid in self._order:
                snap = self._snapshots.get(sid)
                if snap is None:
                    continue
                key = (snap.project_name, snap.active_pcb_uuid, snap.content_hash)
                grouped.setdefault(key, []).append((sid, snap.created_at))
        return [
            [sid for sid, _ in sorted(members, key=lambda m: m[1])]
            for members in grouped.values()
            if len(members) > 1
        ]

    def _recover_orphan_dirs(self) -> None:
        """Rebuild registry entries for snapshot dirs on disk that have
        no ``snapshots.json`` record (pre-fix snapshots). Only single-PCB
        projects are rebuilt: with several PCBs the active board cannot
        be identified without the original match inputs. Mode is inferred
        from the manifest shape (``document_source`` manifests lack the
        ``boards``/``config`` keys the epro2 unpacker writes); the
        recovered entry carries an explicit warning saying so, and any
        directory that fails to load is left alone."""
        try:
            children = list(self.base_dir.iterdir())
        except OSError:
            return
        for child in children:
            if not child.is_dir() or not _SNAPSHOT_ID_RE.match(child.name):
                continue
            if child.name in self._snapshots:
                continue
            try:
                snap = self._rebuild_orphan(child)
            except Exception:
                snap = None
            if snap is not None:
                self._snapshots[snap.snapshot_id] = snap
                self._order.append(snap.snapshot_id)
        if self._snapshots:
            self._order.sort(key=lambda sid: self._snapshots[sid].created_at)

    def _rebuild_orphan(self, snap_root: Path) -> LiveSnapshot | None:
        eprj3_dir = snap_root / "project"
        manifests = sorted(eprj3_dir.glob("*.eprj3"))
        if not manifests:
            return None
        manifest_path = manifests[0]
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(manifest, dict):
            return None
        proj = load_eprj3_project(manifest_path)
        if len(proj.pcbs) != 1:
            return None
        active_pcb = proj.pcbs[0]
        matched_uuid = _read_pcb_dochead_uuid(active_pcb.pcb_path)
        mode = "epro2" if "boards" in manifest else "document_source"
        created_at = snap_root.stat().st_mtime
        warnings = [
            "快照登记系桥接重启后从磁盘恢复（登记文件缺失），原始上传警告已丢失；"
            "如为 document_source 降级快照，仍不含原理图网表。"
        ]
        return LiveSnapshot(
            snapshot_id=snap_root.name,
            mode=mode,
            project_name=proj.name,
            root_dir=snap_root.resolve(),
            eprj3_dir=eprj3_dir.resolve(),
            manifest_path=manifest_path.resolve(),
            active_pcb_path=active_pcb.pcb_path,
            active_pcb_title=active_pcb.title,
            active_pcb_uuid=matched_uuid,
            active_pcb_index=0,
            pcb_count=1,
            has_schematic=proj.schematic is not None,
            canvas_origin={"offsetX": 0.0, "offsetY": 0.0},
            stats={
                "components": len(active_pcb.components),
                "pads": sum(len(c.pads) for c in active_pcb.components.values()),
                "tracks": len(active_pcb.tracks),
                "vias": len(active_pcb.vias),
                "pours": len(active_pcb.pours),
                "nets": len(active_pcb.nets),
            },
            warnings=warnings,
            created_at=created_at,
        )

    def _save_registry_locked(self) -> None:
        """Atomically persist the registry. Caller must hold ``self._lock``."""
        self.base_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": SNAPSHOT_REGISTRY_VERSION,
            "snapshots": [
                self._snapshots[sid].to_record_dict()
                for sid in self._order
                if sid in self._snapshots
            ],
        }
        tmp = self.base_dir / f"{SNAPSHOT_REGISTRY_FILENAME}.tmp-{os.getpid()}"
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False),
            encoding="utf-8",
            newline="\n",
        )
        os.replace(tmp, self._registry_path)

    def persist_registry(self) -> None:
        """Flush the registry to ``snapshots.json`` (called on shutdown)."""
        with self._lock:
            self._save_registry_locked()

    def _flush_on_exit(self) -> None:
        """atexit hook (R2-13): only persist pins + state, never delete
        snapshot directories — they are kept for forensics/reconciliation."""
        try:
            self.persist_pins()
        except Exception:
            pass
        try:
            self.persist_registry()
        except Exception:
            pass

    def _new_snapshot_id(self) -> str:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        return f"live_{stamp}_{secrets.token_hex(4)}"

    def _safe_rmtree(self, target: Path) -> None:
        try:
            resolved = target.resolve()
            if self.base_dir in resolved.parents and resolved.exists():
                shutil.rmtree(resolved, ignore_errors=True)
        except OSError:
            pass

    def _register(self, snap: LiveSnapshot) -> LiveSnapshot:
        """Register a snapshot, or return the existing identical one.

        Dedupe (same project + active PCB + content fingerprint):
        a re-push of an unchanged board returns the stored snapshot
        with ``already_exists`` set and its timestamp refreshed, so
        the list shows a single row. Pinned snapshots are never
        deduped into: a pending op's before-baseline must not move.
        An empty fingerprint never matches (unknown content). The
        check and the insert share one lock, so two concurrent
        identical pushes still yield one snapshot.
        Returns the snapshot to report (the existing one on dedupe,
        otherwise the new one)."""
        evict_dirs: list[Path] = []
        with self._lock:
            if snap.content_hash:
                for sid in reversed(self._order):
                    old = self._snapshots.get(sid)
                    if old is None or sid in self._pinned:
                        continue
                    if (
                        old.project_name == snap.project_name
                        and old.active_pcb_uuid == snap.active_pcb_uuid
                        and old.content_hash == snap.content_hash
                    ):
                        old.already_exists = True
                        old.created_at = time.time()
                        self._order.sort(key=lambda s: self._snapshots[s].created_at)
                        self._save_registry_locked()
                        return old
            self._snapshots[snap.snapshot_id] = snap
            self._order.append(snap.snapshot_id)
            while len(self._order) > self.max_retained:
                # LC-12: skip pinned snapshots; if every retained snapshot
                # is pinned, retention is allowed to exceed max_retained
                # rather than evicting a pending op's before-baseline.
                victim = next((sid for sid in self._order if sid not in self._pinned), None)
                if victim is None:
                    break
                self._order.remove(victim)
                old_snap = self._snapshots.pop(victim, None)
                if old_snap is not None:
                    evict_dirs.append(old_snap.root_dir)
            # D-S2-02: persist the registry on every mutation so a
            # bridge restart restores the same snapshot ids.
            self._save_registry_locked()
        for d in evict_dirs:
            self._safe_rmtree(d)
        return snap

    def pin_snapshot(self, snapshot_id: str) -> bool:
        """Pin a snapshot so eviction skips it (LC-12). Returns False if unknown."""
        clean = snapshot_id.strip()
        if clean.startswith(LIVE_PROJECT_PREFIX):
            clean = clean[len(LIVE_PROJECT_PREFIX):]
        if not _SNAPSHOT_ID_RE.match(clean):
            return False
        with self._lock:
            if clean not in self._snapshots:
                return False
            self._pinned.add(clean)
            self._save_pins_locked()
            return True

    def unpin_snapshot(self, snapshot_id: str) -> bool:
        """Release a pin set by :meth:`pin_snapshot`. Returns False if it was not pinned."""
        clean = snapshot_id.strip()
        if clean.startswith(LIVE_PROJECT_PREFIX):
            clean = clean[len(LIVE_PROJECT_PREFIX):]
        with self._lock:
            if clean in self._pinned:
                self._pinned.discard(clean)
                self._save_pins_locked()
                return True
            return False

    def pinned_snapshot_ids(self) -> list[str]:
        with self._lock:
            known = [sid for sid in self._order if sid in self._pinned]
            # Pins restored from pins.json after a restart have no registry
            # entry yet (snapshots themselves are not re-registered); they
            # still count as pinned while their directory exists on disk.
            restored = [
                sid
                for sid in sorted(self._pinned)
                if sid not in self._order and (self.base_dir / sid).is_dir()
            ]
            return known + restored

    def get(self, snapshot_id: str) -> LiveSnapshot | None:
        clean = snapshot_id.strip()
        if clean.startswith(LIVE_PROJECT_PREFIX):
            clean = clean[len(LIVE_PROJECT_PREFIX):]
        if not _SNAPSHOT_ID_RE.match(clean):
            return None
        with self._lock:
            snap = self._snapshots.get(clean)
        if snap is not None and not snap.manifest_path.is_file():
            return None
        return snap

    def list_snapshots(self) -> list[dict[str, Any]]:
        with self._lock:
            items = [self._snapshots[sid].to_public_dict() for sid in reversed(self._order) if sid in self._snapshots]
        return items

    def delete_snapshot(self, snapshot_id: str) -> bool:
        clean = snapshot_id.strip()
        if clean.startswith(LIVE_PROJECT_PREFIX):
            clean = clean[len(LIVE_PROJECT_PREFIX):]
        if not _SNAPSHOT_ID_RE.match(clean):
            return False
        with self._lock:
            snap = self._snapshots.pop(clean, None)
            self._pinned.discard(clean)
            if clean in self._order:
                self._order.remove(clean)
            self._save_pins_locked()
            self._save_registry_locked()
        if snap is not None:
            self._safe_rmtree(snap.root_dir)
            return True
        return False

    def cleanup_all(self) -> int:
        """Explicit cleanup (``/api/live/cleanup``): delete every snapshot
        EXCEPT pinned ones (R2-13). Pinned snapshots keep both their
        directory and their registry entry. Returns the deleted count."""
        with self._lock:
            victims = [
                snap for sid, snap in self._snapshots.items() if sid not in self._pinned
            ]
            for snap in victims:
                self._snapshots.pop(snap.snapshot_id, None)
                if snap.snapshot_id in self._order:
                    self._order.remove(snap.snapshot_id)
            self._save_pins_locked()
            self._save_registry_locked()
        for snap in victims:
            self._safe_rmtree(snap.root_dir)
        return len(victims)

    def ingest_payload(self, payload: dict[str, Any]) -> LiveSnapshot:
        """Ingest a JSON payload from `POST /api/live/snapshot` (epro2 or document_source fallback)."""
        if not isinstance(payload, dict):
            raise ValueError("实时快照请求体必须为 JSON 对象")
        raw_mode = str(payload.get("mode") or "").strip().lower()
        has_epro2 = bool(payload.get("epro2_base64"))
        has_doc_src = bool(payload.get("document_source"))
        if raw_mode == "epro2" or (not raw_mode and has_epro2):
            return self.ingest_epro2(
                epro2_base64=str(payload.get("epro2_base64") or ""),
                project_name=str(payload.get("project_name") or "LiveProject"),
                pcb_name=str(payload.get("pcb_name") or ""),
                pcb_uuid=str(payload.get("pcb_uuid") or ""),
                canvas_origin=_normalize_canvas_origin(payload.get("canvas_origin")),
            )
        if raw_mode == "document_source" or (not raw_mode and has_doc_src):
            raw_fps = payload.get("footprint_sources")
            fp_list = raw_fps if isinstance(raw_fps, list) else []
            raw_pads = payload.get("component_pads")
            pad_list = raw_pads if isinstance(raw_pads, list) else []
            return self.ingest_document_source(
                document_source=str(payload.get("document_source") or ""),
                footprint_sources=fp_list,
                component_pads=pad_list,
                project_name=str(payload.get("project_name") or "LiveProject"),
                pcb_name=str(payload.get("pcb_name") or "PCB1"),
                pcb_uuid=str(payload.get("pcb_uuid") or ""),
                canvas_origin=_normalize_canvas_origin(payload.get("canvas_origin")),
                fallback_reason=str(payload.get("fallback_reason") or ""),
            )
        raise ValueError("快照缺少有效数据：需提供 `epro2_base64` 或 `document_source`")

    def ingest_epro2(
        self,
        *,
        epro2_base64: str,
        project_name: str = "LiveProject",
        pcb_name: str = "",
        pcb_uuid: str = "",
        canvas_origin: dict[str, float] | None = None,
    ) -> LiveSnapshot:
        cleaned_b64 = re.sub(r"\s+", "", epro2_base64 or "")
        if not cleaned_b64:
            raise ValueError("epro2_base64 不能为空")
        # Quick pre-decode upper-bound check (~4/3 expansion)
        est_bytes = (len(cleaned_b64) * 3) // 4
        if est_bytes > self.max_decoded_bytes:
            raise ValueError(
                f"上传的 .epro2 快照体积过大（约 {est_bytes / (1024 * 1024):.1f} MB > 上限 {self.max_decoded_bytes / (1024 * 1024):.1f} MB）"
            )
        try:
            raw_zip = base64.b64decode(cleaned_b64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError(f"epro2_base64 解码失败：{exc}") from exc
        if len(raw_zip) > self.max_decoded_bytes:
            raise ValueError("解码后的 .epro2 体积超过安全上限")

        snap_id = self._new_snapshot_id()
        snap_root = (self.base_dir / snap_id).resolve()
        epro2_tmp = snap_root / "upload.epro2"
        eprj3_dir = snap_root / "project"
        snap_root.mkdir(parents=True, exist_ok=True)
        try:
            epro2_tmp.write_bytes(raw_zip)
            # Validate zip integrity & guard against zip bombs before unpacking
            try:
                with zipfile.ZipFile(epro2_tmp, "r") as zf:
                    try:
                        members = inspect_archive(
                            zf,
                            ArchiveLimits(
                                max_single_bytes=self.max_epru_bytes,
                                max_total_bytes=max(
                                    self.max_epru_bytes, self.max_decoded_bytes
                                ),
                            ),
                        )
                    except PathPolicyError as exc:
                        raise ValueError(f"上传的 .epro2 归档校验失败：{exc}") from exc
                    epru_infos = [
                        info for info in zf.infolist()
                        if info.filename.endswith(".epru")
                    ]
                    if not epru_infos:
                        raise ValueError("上传的 .epro2 压缩包中未包含 .epru 工程日志文档")
                    if epru_infos[0].file_size > self.max_epru_bytes:
                        raise ValueError(
                            f".epru 解压体积超过安全上限（{epru_infos[0].file_size} > {self.max_epru_bytes} 字节）"
                        )
            except zipfile.BadZipFile as exc:
                raise ValueError(f"上传的 .epro2 不是合法 ZIP 归档：{exc}") from exc

            safe_proj = safe_filename(project_name, "LiveProject")
            # P1-13 boundary: a live snapshot is a local, temporary,
            # identity-bearing working copy (PCB uuid/title matching
            # against the open EDA canvas requires originals).  It is
            # explicitly retain-original, recorded in to_public_dict,
            # and must never be used as a sharing/cloud export path --
            # exports go through the sanitized unpack policy.
            manifest_path = unpack_epro2_to_eprj3(
                epro2_tmp,
                eprj3_dir,
                project_name=safe_proj,
                sanitize=False,
            )
            epro2_tmp.unlink(missing_ok=True)

            proj = load_eprj3_project(manifest_path)
            active_idx, matched_uuid, match_warnings = _match_active_pcb(
                proj.pcbs,
                proj.manifest,
                pcb_uuid=pcb_uuid,
                pcb_name=pcb_name,
            )
            active_pcb = proj.pcbs[active_idx]
            stats = {
                "components": len(active_pcb.components),
                "pads": sum(len(c.pads) for c in active_pcb.components.values()),
                "tracks": len(active_pcb.tracks),
                "vias": len(active_pcb.vias),
                "pours": len(active_pcb.pours),
                "nets": len(active_pcb.nets),
            }
            snap = LiveSnapshot(
                snapshot_id=snap_id,
                mode="epro2",
                project_name=proj.name,
                root_dir=snap_root,
                eprj3_dir=eprj3_dir,
                manifest_path=manifest_path,
                active_pcb_path=active_pcb.pcb_path,
                active_pcb_title=active_pcb.title,
                active_pcb_uuid=matched_uuid,
                active_pcb_index=active_idx,
                pcb_count=len(proj.pcbs),
                has_schematic=proj.schematic is not None,
                canvas_origin=_normalize_canvas_origin(canvas_origin),
                stats=stats,
                warnings=match_warnings,
                content_hash=_fingerprint_eprj3_dir(eprj3_dir),
            )
            registered = self._register(snap)
            if registered is not snap:
                # Identical content already stored: drop the fresh unpack.
                self._safe_rmtree(snap_root)
            return registered
        except Exception:
            self._safe_rmtree(snap_root)
            raise

    def ingest_document_source(
        self,
        *,
        document_source: str,
        footprint_sources: list[dict[str, Any]] | None = None,
        component_pads: list[dict[str, Any]] | None = None,
        project_name: str = "LiveProject",
        pcb_name: str = "PCB1",
        pcb_uuid: str = "",
        canvas_origin: dict[str, float] | None = None,
        fallback_reason: str = "",
    ) -> LiveSnapshot:
        raw_doc = (document_source or "").strip()
        if not raw_doc or "||" not in raw_doc:
            raise ValueError("document_source 不能为空且必须为嘉立创 EDA 日志流格式（含 DOCHEAD / ||）")
        if len(raw_doc.encode("utf-8")) > self.max_decoded_bytes:
            raise ValueError("document_source 体积超过安全上限")

        pcb_lines = [ln.rstrip("\r\n") for ln in raw_doc.splitlines() if ln.strip() and "||" in ln]
        fp_lines: list[str] = []
        existing_fp_uuids: set[str] = set()
        for item in footprint_sources or []:
            if not isinstance(item, dict):
                continue
            fp_uuid = str(item.get("footprintUuid") or "").strip()
            fp_src = str(item.get("documentSource") or "").strip()
            if not fp_src:
                continue
            norm = _normalize_footprint_block(fp_uuid, fp_src)
            if norm:
                fp_lines.extend(norm)
                if fp_uuid:
                    existing_fp_uuids.add(fp_uuid)

        # Also check if document_source itself already embeds FOOTPRINT DOCHEADs
        for ln in pcb_lines:
            if '"type":"DOCHEAD"' in ln and '"FOOTPRINT"' in ln:
                try:
                    inner = json.loads(ln.split("||", 1)[1].rstrip("|"))
                    if isinstance(inner, dict) and inner.get("uuid"):
                        existing_fp_uuids.add(str(inner["uuid"]))
                except ValueError:
                    pass

        synth_fp_lines, pcb_extra_lines = _synthesize_missing_footprints_from_pads(
            pcb_lines,
            existing_fp_uuids,
            component_pads or [],
        )
        all_lines = fp_lines + synth_fp_lines + pcb_lines + pcb_extra_lines

        snap_id = self._new_snapshot_id()
        snap_root = (self.base_dir / snap_id).resolve()
        eprj3_dir = snap_root / "project"
        pcb_dir = eprj3_dir / "pcb"
        pcb_dir.mkdir(parents=True, exist_ok=True)
        try:
            safe_proj = safe_filename(project_name, "LiveProject")
            safe_pcb = safe_filename(pcb_name, "PCB1")
            epcb2_path = pcb_dir / f"{safe_pcb}.epcb2"
            epcb2_path.write_text("\n".join(all_lines) + "\n", encoding="utf-8", newline="\n")

            # Verify log stream contains a PCB document
            docs = parse_log_documents(epcb2_path)
            pcb_doc_uuid = pcb_uuid or next((duuid for dtype, duuid, _r in docs if dtype == "PCB"), "")
            if not any(dtype == "PCB" for dtype, _u, _r in docs):
                raise ValueError("document_source 中未检测到 PCB DOCHEAD，请确认当前激活标签页为 PCB 画布")

            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            manifest = {
                "name": safe_proj,
                "created_at": now_str,
                "updated_at": now_str,
                "pcb_count": 1,
                "format": "folder",
                "profile": {
                    "pcbs": {
                        pcb_doc_uuid or "live_pcb_1": {
                            "uuid": pcb_doc_uuid or "live_pcb_1",
                            "title": safe_pcb,
                        }
                    }
                },
            }
            manifest_path = eprj3_dir / f"{safe_proj}.eprj3"
            manifest_path.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
                newline="\n",
            )

            proj = load_eprj3_project(manifest_path)
            active_pcb = proj.pcbs[0]
            pad_count = sum(len(c.pads) for c in active_pcb.components.values())
            warnings: list[str] = []
            reason_suffix = f"（原因：{fallback_reason}）" if fallback_reason else ""
            warnings.append(
                f"当前工程未能通过 getProjectFile 导出完整 .epro2{reason_suffix}，已自动降级为画布文档源码快照"
                "（M1 丝印重排、M2 倒角、M3/M5 体检均可用；暂不含 .esch2 原理图网表）。"
            )
            if active_pcb.components and pad_count == 0:
                warnings.append("降级文档源码中未包含封装焊盘定义，建议在工程管理开启「下载工程」权限以获得完整焊盘避让。")

            snap = LiveSnapshot(
                snapshot_id=snap_id,
                mode="document_source",
                project_name=proj.name,
                root_dir=snap_root,
                eprj3_dir=eprj3_dir,
                manifest_path=manifest_path,
                active_pcb_path=active_pcb.pcb_path,
                active_pcb_title=active_pcb.title,
                active_pcb_uuid=pcb_doc_uuid,
                active_pcb_index=0,
                pcb_count=1,
                has_schematic=False,
                canvas_origin=_normalize_canvas_origin(canvas_origin),
                stats={
                    "components": len(active_pcb.components),
                    "pads": pad_count,
                    "tracks": len(active_pcb.tracks),
                    "vias": len(active_pcb.vias),
                    "pours": len(active_pcb.pours),
                    "nets": len(active_pcb.nets),
                },
                warnings=warnings,
                content_hash=_fingerprint_eprj3_dir(eprj3_dir),
            )
            registered = self._register(snap)
            if registered is not snap:
                # Identical content already stored: drop the fresh unpack.
                self._safe_rmtree(snap_root)
            return registered
        except Exception:
            self._safe_rmtree(snap_root)
            raise
