"""Unpack JLCEDA Pro `.epro2` zip archives into spec-compliant `.eprj3` folders.

Follows the official `.eprj3` folder structure (`easyeda/easyeda-eprj3-format`) and
the `TYAxisDirection` Y-axis flip table documented by `lceda-pro doc format`.
"""

from __future__ import annotations

import hashlib
import json
import re
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from layout_polish.path_policy import (
    ArchiveLimits,
    PathPolicyError,
    child_path,
    inspect_archive,
    safe_filename,
)
from layout_polish.parser.degradation import DegradationReport

SCH_FAMILY_DOCS = {"SCH", "SCH_PAGE", "SIM_SCH", "SIMULATION", "SYMBOL"}

# ---- P1-13 sanitization policy (single source for every entry point) ----
# Tiers: "local" (default import/audit: identity stripped, device models /
# BOM / net names retained because audit conclusions depend on them) and
# "sharing" (stricter: free text, silkscreen strings and device identity
# also stripped).  Unknown ATTR keys fail closed (value cleared): a field
# that cannot be proven clean does not leave.
SANITIZE_TIERS = ("local", "sharing")
_GENERIC_PROJECT = "Project"
_IDENTITY_ATTR_KEYS = {
    "title", "project", "projectname", "@project name", "@board name",
    "@page name", "@schematic name", "company", "copyright", "author",
    "designer", "drawnby", "drawed", "checkedby", "reviewed", "approvedby",
    "remark", "remarks", "comment", "comments", "address", "phone",
    "email", "website", "url", "path", "filepath", "filename", "owner",
    "creator", "modifier", "version", "@create date", "@update date",
    "@create time", "@update time", "create date", "update date",
}
_RETAIN_ATTR_KEYS_LOCAL = {
    "pin name", "pin number", "pin type", "designator", "device", "symbol",
    "net", "footprint", "name", "global net name", "unique id",
    "reuse block", "group id", "channel id", "no_connect", "part number",
    "manufacturer part", "lcsc part name", "lcsc part number", "value",
    "description", "tolerance", "multi-part group", "page size",
    "@page count", "@page no", "@assembly variant", "border",
    "title block position", "title block", "size", "width", "height",
    "region start", "x region count", "y region count", "blade width",
    "color", "none", "",
}
_SHARING_CLEAR_ATTR_KEYS = {
    "device", "name", "part number", "manufacturer part",
    "lcsc part name", "lcsc part number", "description", "value",
}
_SECRET_KEY_RE = re.compile(
    r"(api[_-]?key|secret|token|password|passwd|credential|authorization|cookie)",
    re.IGNORECASE)
_PATH_VALUE_RE = re.compile(
    r"(^[A-Za-z]:[\\/]|^/(home|Users|root|tmp|var|etc)/|\\\\[^\\]+\\)")
_EMAIL_VALUE_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_URL_VALUE_RE = re.compile(r"https?://", re.IGNORECASE)
_UUID32_RE = re.compile(r"\b[0-9a-fA-F]{32}\b")
_FILENAME_ID_RE = re.compile(r"^\S+-\d{6,}[A-Za-z]?-")


class _Sanitizer:
    """Counts/categories only in the manifest; originals never echoed."""

    def __init__(self, tier: str):
        self.tier = tier
        self.counts: dict[str, int] = {}
        self.sensitive_values: set[str] = set()

    def bump(self, category: str, n: int = 1) -> None:
        self.counts[category] = self.counts.get(category, 0) + n

    def collect(self, value: Any) -> None:
        if isinstance(value, str) and len(value.strip()) >= 5:
            self.sensitive_values.add(value.strip())
        elif isinstance(value, dict):
            for v in value.values():
                self.collect(v)
        elif isinstance(value, list):
            for v in value:
                self.collect(v)

    def scrub_text(self, text: str) -> tuple[str, bool]:
        out = text
        for secret in sorted(self.sensitive_values, key=len, reverse=True):
            if secret and secret in out:
                out = out.replace(secret, "")
        out = _EMAIL_VALUE_RE.sub("", out)
        out = _URL_VALUE_RE.sub("", out)
        if _PATH_VALUE_RE.search(out):
            out = ""
        return out.strip(" -|"), out != text

    @staticmethod
    def remap_uuids(value: Any) -> tuple[Any, int]:
        n = 0
        if isinstance(value, str):
            def _sub(m: re.Match) -> str:
                nonlocal n
                n += 1
                return hashlib.sha256(m.group(0).lower().encode()).hexdigest()[:32]
            return _UUID32_RE.sub(_sub, value), n
        if isinstance(value, dict):
            out = {}
            for k, v in value.items():
                nv, c = _Sanitizer.remap_uuids(v)
                nk, c2 = _Sanitizer.remap_uuids(str(k))
                out[nk] = nv
                n += c + c2
            return out, n
        if isinstance(value, list):
            out = []
            for v in value:
                nv, c = _Sanitizer.remap_uuids(v)
                out.append(nv)
                n += c
            return out, n
        return value, 0

    def manifest(self, *, retain_original: bool) -> dict[str, Any]:
        return {
            "sanitized": not retain_original,
            "tier": None if retain_original else self.tier,
            "retain_original": retain_original,
            "removed_or_replaced": dict(sorted(self.counts.items())),
            "total": sum(self.counts.values()),
            "policy": ("explicit retain-original (recorded)" if retain_original
                       else f"fail-closed {self.tier} tier; unknown ATTR cleared; "
                            "UUIDs consistently remapped"),
        }


def _neg(val: Any) -> Any:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return -val if val != 0 else 0
    return val


def _flip_sch_atom(record_type: str, data: dict[str, Any]) -> dict[str, Any]:
    """Apply official `addUpAndFlipY` transform to schematic-family primitives."""
    if data.get("yAxisDirection") == "up":
        return data
    d = dict(data)
    flipped = False

    if record_type in ("ATTR", "TEXT", "PIN", "COMPONENT"):
        if "y" in d and d["y"] is not None:
            d["y"] = _neg(d["y"])
            flipped = True
    elif record_type == "CANVAS":
        if "originY" in d and d["originY"] is not None:
            d["originY"] = _neg(d["originY"])
            flipped = True
    elif record_type == "LINE":
        for k in ("startY", "endY"):
            if k in d and d[k] is not None:
                d[k] = _neg(d[k])
                flipped = True
    elif record_type == "ARC":
        for k in ("startY", "referY", "endY"):
            if k in d and d[k] is not None:
                d[k] = _neg(d[k])
                flipped = True
    elif record_type in ("OBJ", "TABLE"):
        if "startY" in d and d["startY"] is not None:
            d["startY"] = _neg(d["startY"])
            flipped = True
    elif record_type in ("CIRCLE", "ELLIPSE"):
        if "centerY" in d and d["centerY"] is not None:
            d["centerY"] = _neg(d["centerY"])
            flipped = True
        if isinstance(d.get("text"), dict) and d["text"].get("y") is not None:
            t = dict(d["text"])
            t["y"] = _neg(t["y"])
            d["text"] = t
            flipped = True
    elif record_type in ("RECT", "MASK_REGION"):
        for k in ("dotY1", "dotY2"):
            if k in d and d[k] is not None:
                d[k] = _neg(d[k])
                flipped = True
        if record_type == "RECT" and isinstance(d.get("text"), dict) and d["text"].get("y") is not None:
            t = dict(d["text"])
            t["y"] = _neg(t["y"])
            d["text"] = t
            flipped = True
    elif record_type == "POLY":
        if isinstance(d.get("points"), list):
            pts = []
            for p in d["points"]:
                if isinstance(p, dict) and p.get("y") is not None:
                    p2 = dict(p)
                    p2["y"] = _neg(p2["y"])
                    pts.append(p2)
                else:
                    pts.append(p)
            d["points"] = pts
            flipped = True
    elif record_type == "BEZIER":
        if isinstance(d.get("controls"), list):
            ctrl = list(d["controls"])
            for idx in range(1, len(ctrl), 2):
                ctrl[idx] = _neg(ctrl[idx])
            d["controls"] = ctrl
            flipped = True
    elif record_type == "BUSENTRY":
        if "pointY" in d and d["pointY"] is not None:
            d["pointY"] = _neg(d["pointY"])
            flipped = True
    elif record_type == "BUS":
        if isinstance(d.get("busEntry"), list):
            entries = []
            for e in d["busEntry"]:
                if isinstance(e, dict) and e.get("pointY") is not None:
                    e2 = dict(e)
                    e2["pointY"] = _neg(e2["pointY"])
                    entries.append(e2)
                else:
                    entries.append(e)
            d["busEntry"] = entries
            flipped = True

    if flipped:
        d["yAxisDirection"] = "up"
    return d


@dataclass
class DocBlock:
    doc_type: str
    uuid: str
    head_inner: dict[str, Any]
    lines: list[str]
    meta: dict[str, Any]


def _safe_filename(name: str, fallback: str) -> str:
    return safe_filename(name, fallback)


def _transform_block_lines(
    block: DocBlock,
    flip_y: bool,
    sanitize: bool,
    project_title: str,
    sanitizer: _Sanitizer | None = None,
    generic_title: str | None = None,
) -> list[str]:
    out: list[str] = []
    for raw_line in block.lines:
        if "||" not in raw_line:
            continue
        outer_s, inner_s = raw_line.split("||", 1)
        outer = json.loads(outer_s)
        rec_type = outer.get("type", "")
        has_pipe = inner_s.endswith("|")
        inner_clean = inner_s[:-1] if has_pipe else inner_s
        if not inner_clean or inner_clean == '""':
            out.append(raw_line.rstrip("\r\n"))
            continue

        inner = json.loads(inner_clean)
        modified = False
        san = sanitizer if sanitize else None

        if san is not None and isinstance(inner, dict):
            if rec_type == "DOCHEAD":
                if inner.get("user"):
                    san.collect(inner["user"])
                    inner["user"] = {}
                    san.bump("dochead_user")
                    modified = True
                for key in ("client", "owner", "creator", "modifier",
                            "owner_uuid", "creator_uuid", "modifier_uuid"):
                    if inner.get(key):
                        san.collect(inner[key])
                        inner[key] = ""
                        san.bump("dochead_identity")
                        modified = True
                for key in ("version", "updateTime"):
                    if inner.get(key):
                        inner[key] = "" if key == "version" else 0
                        san.bump("dochead_version_time")
                        modified = True
            elif rec_type == "META":
                if generic_title is not None and inner.get("title") != generic_title:
                    san.collect(inner.get("title"))
                    inner["title"] = generic_title
                    san.bump("meta_title")
                    modified = True
                for key in ("description", "tags", "images", "attributes"):
                    if san.tier == "sharing" and inner.get(key):
                        inner[key] = [] if isinstance(inner[key], list) else (
                            {} if isinstance(inner[key], dict) else "")
                        san.bump(f"meta_{key}")
                        modified = True
                for key in ("remark", "remarks", "comment", "company",
                            "copyright", "author", "designer", "path"):
                    if inner.get(key):
                        san.collect(inner[key])
                        inner[key] = ""
                        san.bump("meta_identity")
                        modified = True
            elif rec_type == "ATTR":
                val = inner.get("value")
                key = str(inner.get("key", ""))
                low = key.strip().lower()
                if isinstance(val, str) and val:
                    if _SECRET_KEY_RE.search(key):
                        san.collect(val)
                        inner["value"] = ""
                        san.bump("attr_secret")
                        modified = True
                    elif low in _IDENTITY_ATTR_KEYS or _FILENAME_ID_RE.search(val):
                        if not (san.tier == "local" and low in (
                                "@board name", "@page name", "@schematic name")):
                            san.collect(val)
                        inner["value"] = (_GENERIC_PROJECT if low in (
                            "title", "project", "projectname", "@project name")
                            else "")
                        san.bump("attr_identity")
                        modified = True
                    elif san.tier == "sharing" and low in _SHARING_CLEAR_ATTR_KEYS:
                        inner["value"] = ""
                        san.bump("attr_sharing_device")
                        modified = True
                    elif san.tier == "sharing" and low not in _RETAIN_ATTR_KEYS_LOCAL:
                        # Sharing tier fails closed: unproven field does
                        # not leave.  Local tier retains unknown ATTR
                        # (audit conclusions depend on fields we have not
                        # catalogued) unless secret/path/contact-like.
                        san.collect(val)
                        inner["value"] = ""
                        san.bump("attr_unknown")
                        modified = True
                    elif (_PATH_VALUE_RE.search(val) or _EMAIL_VALUE_RE.search(val)
                          or _URL_VALUE_RE.search(val)):
                        san.collect(val)
                        inner["value"] = ""
                        san.bump("attr_path_or_contact")
                        modified = True
                    else:
                        scrubbed, changed = san.scrub_text(val)
                        if changed:
                            inner["value"] = scrubbed
                            san.bump("attr_sensitive_value")
                            modified = True
            elif rec_type in ("TEXT", "STRING"):
                field = "value" if rec_type == "TEXT" else "text"
                val = inner.get(field)
                if isinstance(val, str) and val:
                    if san.tier == "sharing":
                        inner[field] = ""
                        san.bump(f"{rec_type.lower()}_sharing")
                        modified = True
                    else:
                        scrubbed, changed = san.scrub_text(val)
                        if changed:
                            inner[field] = scrubbed
                            san.bump(f"{rec_type.lower()}_sensitive_value")
                            modified = True
            # Consistent UUID remap across outer+inner (references intact).
            new_inner, n_inner = _Sanitizer.remap_uuids(inner)
            new_outer, n_outer = _Sanitizer.remap_uuids(outer)
            if n_inner or n_outer:
                inner, outer = new_inner, new_outer
                outer_s = json.dumps(outer, ensure_ascii=False, separators=(",", ":"))
                san.bump("uuid_remapped", n_inner + n_outer)
                modified = True

        if flip_y and isinstance(inner, dict) and rec_type != "DOCHEAD":
            new_inner = _flip_sch_atom(rec_type, inner)
            if new_inner is not inner:
                inner = new_inner
                modified = True

        if modified:
            inner_out = json.dumps(inner, ensure_ascii=False, separators=(",", ":"))
            out.append(f"{outer_s}||{inner_out}|")
        else:
            out.append(raw_line.rstrip("\r\n"))
    return out


def unpack_epro2_to_eprj3(
    epro2_path: str | Path,
    output_dir: str | Path,
    project_name: str | None = None,
    sanitize: bool = True,
    sanitize_tier: str = "local",
) -> Path:
    """Unpack a `.epro2` archive into a standalone `.eprj3` directory.

    Sanitized by default (P1-13, one policy for every entry point);
    ``sanitize=False`` is the explicit retain-original choice.
    """
    manifest_path, _manifest = unpack_epro2_with_manifest(
        epro2_path, output_dir, project_name=project_name,
        sanitize=sanitize, sanitize_tier=sanitize_tier)
    return manifest_path


def unpack_epro2_with_manifest(
    epro2_path: str | Path,
    output_dir: str | Path,
    project_name: str | None = None,
    sanitize: bool = True,
    sanitize_tier: str = "local",
    archive_limits: ArchiveLimits | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Unpack + sanitization manifest (counts/categories, no originals)."""
    if sanitize_tier not in SANITIZE_TIERS:
        raise ValueError(f"未知脱敏层级：{sanitize_tier}（可选：{', '.join(SANITIZE_TIERS)}）")
    src = Path(epro2_path)
    out_root = Path(output_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    proj_name = (_GENERIC_PROJECT if sanitize else
                 _safe_filename(project_name or out_root.name or src.stem, "Project"))
    sanitizer = _Sanitizer(sanitize_tier) if sanitize else None
    if sanitizer is not None:
        sanitizer.collect(project_name or "")
        sanitizer.collect(src.stem)

    with zipfile.ZipFile(src, "r") as zf:
        members = inspect_archive(zf, archive_limits)
        epru_names = [m.name for m in members if m.name.endswith(".epru")]
        if not epru_names:
            raise ValueError(f"{src} 中未找到 .epru 工程日志文档")
        try:
            raw = zf.read(epru_names[0]).decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ValueError(
                f".epru 工程日志不是有效 UTF-8: {epru_names[0]}（字节偏移 {exc.start}）"
            ) from exc

    blocks: list[DocBlock] = []
    cur_lines: list[str] = []
    cur_head: dict[str, Any] = {}
    cur_meta: dict[str, Any] = {}
    malformed_lines = 0

    for line in raw.splitlines():
        if not line.strip():
            continue
        if "||" not in line:
            malformed_lines += 1
            continue
        outer_s, inner_s = line.split("||", 1)
        try:
            outer = json.loads(outer_s)
            inner_clean = inner_s[:-1] if inner_s.endswith("|") else inner_s
            inner = json.loads(inner_clean) if inner_clean and inner_clean != '""' else {}
        except (ValueError, TypeError) as exc:
            raise ValueError(f".epru 工程日志包含无效 JSON 记录: {line[:120]!r}") from exc
        if not isinstance(outer, dict):
            raise ValueError(f".epru 工程日志记录头不是 JSON 对象: {line[:120]!r}")
        rec_type = outer.get("type")

        if rec_type == "DOCHEAD":
            if cur_lines and not cur_head:
                malformed_lines += len(cur_lines)
                cur_lines = []
            if cur_lines:
                blocks.append(
                    DocBlock(
                        doc_type=str(cur_head.get("docType", "")),
                        uuid=str(cur_head.get("uuid", "")),
                        head_inner=cur_head,
                        lines=cur_lines,
                        meta=cur_meta,
                    )
                )
            cur_lines = [line]
            cur_head = inner if isinstance(inner, dict) else {}
            cur_meta = {}
        else:
            if not cur_head:
                malformed_lines += 1
                continue
            cur_lines.append(line)
            if rec_type == "META" and isinstance(inner, dict):
                cur_meta = inner

    if cur_lines:
        blocks.append(
            DocBlock(
                doc_type=str(cur_head.get("docType", "")),
                uuid=str(cur_head.get("uuid", "")),
                head_inner=cur_head,
                lines=cur_lines,
                meta=cur_meta,
            )
        )

    lib_blocks = [b for b in blocks if b.doc_type in ("BLOB", "FONT", "SYMBOL", "FOOTPRINT", "DEVICE")]
    board_blocks = [b for b in blocks if b.doc_type == "BOARD"]
    sch_blocks = [b for b in blocks if b.doc_type == "SCH"]
    sch_page_blocks = [b for b in blocks if b.doc_type == "SCH_PAGE"]
    pcb_blocks = [b for b in blocks if b.doc_type == "PCB"]
    panel_blocks = [b for b in blocks if b.doc_type == "PANEL"]
    config_blocks = [b for b in blocks if b.doc_type == "CONFIG"]

    generic_titles: dict[int, str] = {}
    if sanitizer is not None:
        counters: dict[str, int] = {}
        prefixes = {"BOARD": "Board", "SCH": "Schematic", "SCH_PAGE": "P",
                    "PCB": "PCB", "PANEL": "Panel"}
        for b in blocks:
            if b.doc_type in prefixes:
                # Local tier retains structural board/schematic titles
                # (audit conclusions are keyed by them; they are not
                # personal identity).  Sharing tier genericizes them.
                if sanitize_tier == "sharing":
                    sanitizer.collect(b.meta.get("title"))
                    counters[b.doc_type] = counters.get(b.doc_type, 0) + 1
                    generic_titles[id(b)] = f"{prefixes[b.doc_type]}{counters[b.doc_type]}"
            for line in b.lines:
                if "||" not in line:
                    continue
                o_s, i_s = line.split("||", 1)
                try:
                    rec = json.loads(o_s).get("type")
                    inner0 = json.loads(i_s[:-1] if i_s.endswith("|") else i_s)
                except (ValueError, TypeError):
                    continue
                if not isinstance(inner0, dict):
                    continue
                if rec == "DOCHEAD":
                    sanitizer.collect(inner0.get("user"))
                elif rec == "ATTR":
                    k0 = str(inner0.get("key", "")).strip().lower()
                    if k0 in _IDENTITY_ATTR_KEYS or _SECRET_KEY_RE.search(str(inner0.get("key", ""))):
                        if not (sanitize_tier == "local" and k0 in (
                                "@board name", "@page name", "@schematic name")):
                            sanitizer.collect(inner0.get("value"))
                elif rec == "META":
                    for k0 in ("remark", "remarks", "comment", "company",
                               "copyright", "author", "designer", "path"):
                        sanitizer.collect(inner0.get(k0))

    def _title(b: DocBlock, fallback: str) -> str:
        if sanitizer is not None and sanitize_tier == "sharing":
            return generic_titles.get(id(b), fallback)
        title = _safe_filename(b.meta.get("title", fallback), fallback)
        if sanitizer is not None:
            title, _changed = sanitizer.scrub_text(title)
            title = _safe_filename(title, fallback)
        return title

    def _uuid(value: Any) -> Any:
        if sanitizer is None:
            return value
        remapped, n = _Sanitizer.remap_uuids(value)
        if n:
            sanitizer.bump("uuid_remapped", n)
        return remapped

    # Pre-render shared library blocks (with Y-flip only for SYMBOL in schematic files)
    lib_lines_for_sch: list[str] = []
    lib_lines_for_pcb: list[str] = []
    for b in lib_blocks:
        if b.doc_type in ("SYMBOL", "FOOTPRINT", "DEVICE", "BLOB", "FONT"):
            lib_lines_for_sch.extend(
                _transform_block_lines(b, flip_y=(b.doc_type in SCH_FAMILY_DOCS), sanitize=sanitize, project_title=proj_name, sanitizer=sanitizer)
            )
            lib_lines_for_pcb.extend(
                _transform_block_lines(b, flip_y=False, sanitize=sanitize, project_title=proj_name, sanitizer=sanitizer)
            )

    profile_boards: dict[str, Any] = {}
    for b in board_blocks:
        profile_boards[_uuid(b.uuid)] = {
            "uuid": _uuid(b.uuid),
            "title": _title(b, "Board1"),
            "zIndex": b.meta.get("zIndex", 1),
        }

    sch_dir_map: dict[str, Path] = {}
    profile_schematics: dict[str, Any] = {}
    for b in sch_blocks:
        sch_title = _title(b, "Schematic1")
        sdir = child_path(out_root, f"sch/{sch_title}")
        sdir.mkdir(parents=True, exist_ok=True)
        sch_dir_map[b.uuid] = sdir
        ecfg_lines = _transform_block_lines(b, flip_y=True, sanitize=sanitize, project_title=proj_name, sanitizer=sanitizer, generic_title=generic_titles.get(id(b)))
        child_path(out_root, f"sch/{sch_title}/{sch_title}.ecfg").write_text(
            "\n".join(ecfg_lines) + "\n", encoding="utf-8", newline="\n")
        profile_schematics[_uuid(b.uuid)] = {
            "uuid": _uuid(b.uuid),
            "name": sch_title,
            "board": _uuid(b.meta.get("board", "")),
            "source": _uuid(b.meta.get("source", "")),
            "version": "" if sanitizer else str(b.head_inner.get("version", "")),
            "updateTime": 0 if sanitizer else int(b.head_inner.get("updateTime", 0) or 0),
        }

    profile_sheets: dict[str, Any] = {}
    for idx, b in enumerate(sch_page_blocks, start=1):
        sch_uuid = b.meta.get("schematic", "")
        sdir = sch_dir_map.get(sch_uuid) or child_path(out_root, "sch/Schematic1")
        sdir.mkdir(parents=True, exist_ok=True)
        page_title = _title(b, f"P{idx}")
        page_lines = list(lib_lines_for_sch) + _transform_block_lines(
            b, flip_y=True, sanitize=sanitize, project_title=proj_name, sanitizer=sanitizer,
            generic_title=generic_titles.get(id(b))
        )
        rel_sch = sdir.relative_to(out_root.resolve())
        child_path(out_root, f"{rel_sch.as_posix()}/{page_title}.esch2").write_text(
            "\n".join(page_lines) + "\n", encoding="utf-8", newline="\n")
        profile_sheets[_uuid(b.uuid)] = {
            "uuid": _uuid(b.uuid),
            "title": page_title,
            "schematic_uuid": _uuid(sch_uuid),
            "zIndex": b.meta.get("zIndex", idx),
            "source": _uuid(b.meta.get("source", "")),
            "version": "" if sanitizer else str(b.head_inner.get("version", "")),
            "updateTime": 0 if sanitizer else int(b.head_inner.get("updateTime", 0) or 0),
        }

    profile_pcbs: dict[str, Any] = {}
    if pcb_blocks:
        pcb_dir = child_path(out_root, "pcb")
        pcb_dir.mkdir(parents=True, exist_ok=True)
        for idx, b in enumerate(pcb_blocks, start=1):
            pcb_title = _title(b, f"PCB{idx}")
            pcb_lines = list(lib_lines_for_pcb) + _transform_block_lines(
                b, flip_y=False, sanitize=sanitize, project_title=proj_name, sanitizer=sanitizer,
            generic_title=generic_titles.get(id(b))
            )
            child_path(out_root, f"pcb/{pcb_title}.epcb2").write_text(
                "\n".join(pcb_lines) + "\n", encoding="utf-8", newline="\n")
            profile_pcbs[_uuid(b.uuid)] = {
                "uuid": _uuid(b.uuid),
                "title": pcb_title,
                "board": _uuid(b.meta.get("board", "")),
                "parent_uuid": _uuid(b.meta.get("parent", "")),
                "source": _uuid(b.meta.get("source", "")),
                "version": "" if sanitizer else str(b.head_inner.get("version", "")),
                "updateTime": 0 if sanitizer else int(b.head_inner.get("updateTime", 0) or 0),
            }

    profile_panels: dict[str, Any] = {}
    if panel_blocks:
        panel_dir = child_path(out_root, "panel")
        panel_dir.mkdir(parents=True, exist_ok=True)
        for idx, b in enumerate(panel_blocks, start=1):
            panel_title = _title(b, f"Panel{idx}")
            panel_lines = _transform_block_lines(b, flip_y=False, sanitize=sanitize, project_title=proj_name, sanitizer=sanitizer, generic_title=generic_titles.get(id(b)))
            child_path(out_root, f"panel/{panel_title}.epan2").write_text(
                "\n".join(panel_lines) + "\n", encoding="utf-8", newline="\n")
            profile_panels[_uuid(b.uuid)] = {
                "uuid": _uuid(b.uuid),
                "title": panel_title,
                "zIndex": b.meta.get("zIndex"),
            }

    default_sheet = ""
    if config_blocks:
        default_sheet = str(_uuid(str(config_blocks[0].meta.get("defaultSheet", ""))))

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    manifest = {
        "name": proj_name,
        "owner_uuid": "",
        "creator_uuid": "",
        "created_at": now_str,
        "updated_at": now_str,
        "modifier_uuid": "",
        "content": "",
        "archive": False,
        "cbb_project": 0,
        "thumb": "",
        "ticket": 1,
        "g_ticket": 1,
        "boards": [],
        "block_symbol_attrs_groups": {},
        "default_sheet": default_sheet,
        "branch_uuid": "",
        "pcb_count": len(profile_pcbs),
        "format": "folder",
        "profile": {
            "boards": profile_boards,
            "schematics": profile_schematics,
            "sheets": profile_sheets,
            "pcbs": profile_pcbs,
            "panels": profile_panels,
            "blockSymbols": {},
            "owner": {"uuid": ""},
            "simSchematics": {},
            "simulations": {},
        },
        "config": {
            "defaultSheet": default_sheet,
            "settings": {},
        },
    }

    manifest_path = child_path(out_root, f"{proj_name}.eprj3")
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    san_manifest = (sanitizer.manifest(retain_original=False) if sanitizer
                    else _Sanitizer("local").manifest(retain_original=True))
    unpack_report = DegradationReport()
    if malformed_lines:
        unpack_report.add(
            "UNPARSED_LINES",
            f"{malformed_lines} 行无法归属文档或缺少 '||' 结构，已跳过",
            severity="warning",
            source=str(src),
            count=malformed_lines,
        )
    san_manifest["degradation"] = unpack_report.to_dict()
    return manifest_path, san_manifest
