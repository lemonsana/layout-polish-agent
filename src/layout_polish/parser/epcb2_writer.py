"""Safe incremental `.epcb2` writer with snapshot backup, ticket bumping, and validation rollback.

Implements ADR-004: preserves non-PCB blocks & untouched lines verbatim (strict LF), bumps
`ticket` & `DOCHEAD` monotonically, snapshots before atomic write, gates through `lceda-pro
format validate` (zero new ERRORs), and rolls back automatically on failure.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import secrets
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from layout_polish.bridge.lceda_cli import (
    CliResult,
    LcedaCli,
    assess_cli_version,
    detect_open_eda_sessions,
    parse_cli_version,
)
from layout_polish.parser.eprj3_loader import invalidate_parse_cache

ACTIVE_SESSION_WARNING = (
    "检测到目标工程正在嘉立创 EDA 中打开：请勿在 EDA 窗口直接按 Ctrl+S"
    "（以免内存旧状态覆盖磁盘写回结果），请关闭当前工程后重新打开以加载最新磁盘修改。"
)
REBUILD_POUR_WARNING = (
    "本次写回修改了铜皮走线或过孔（如 M2 45° 倒角 / M3 补打地过孔）：在嘉立创 EDA 重新打开工程后，"
    "请执行「重建铺铜」（Shift+B）以更新铺铜避让与间距。"
)
_COPPER_TRACK_TYPES = frozenset({"LINE", "ARC", "VIA"})


class Epcb2ValidationError(RuntimeError):
    """Raised when post-write `lceda-pro format validate` fails (after automatic rollback)."""

    def __init__(
        self,
        message: str,
        *,
        pcb_path: Path,
        snapshot_path: Path | None = None,
        problems: list[dict[str, Any]] | None = None,
        rolled_back: bool = False,
        code: str = "VALIDATION_FAILED",
        hint: str = "",
    ) -> None:
        super().__init__(message)
        self.pcb_path = pcb_path
        self.snapshot_path = snapshot_path
        self.problems = problems or []
        self.rolled_back = rolled_back
        self.code = code
        self.hint = hint


@dataclass
class WriteBackResult:
    pcb_path: str
    snapshot_path: str | None
    changed: bool
    updated_count: int = 0
    added_count: int = 0
    deleted_count: int = 0
    final_ticket: int = 0
    validated: bool = False
    format_ok: bool | None = None
    validation_summary: dict[str, Any] | None = None
    preexisting_error_count: int = 0
    rolled_back: bool = False
    active_eda_sessions: list[dict[str, Any]] = field(default_factory=list)
    file_sha256_before: str = ""
    file_sha256_after: str = ""
    rebuild_pour_recommended: bool = False
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pcb_path": self.pcb_path,
            "snapshot_path": self.snapshot_path,
            "changed": self.changed,
            "updated_count": self.updated_count,
            "added_count": self.added_count,
            "deleted_count": self.deleted_count,
            "final_ticket": self.final_ticket,
            "validated": self.validated,
            "format_ok": self.format_ok,
            "validation_summary": self.validation_summary,
            "preexisting_error_count": self.preexisting_error_count,
            "rolled_back": self.rolled_back,
            "active_eda_sessions": list(self.active_eda_sessions),
            "rebuild_pour_recommended": self.rebuild_pour_recommended,
            "warnings": list(self.warnings),
            "file_sha256_before": self.file_sha256_before,
            "file_sha256_after": self.file_sha256_after,
        }


@dataclass
class _LogEntry:
    rec_type: str
    rec_id: str
    outer: dict[str, Any]
    inner: dict[str, Any] | None
    raw_line: str | None = None

    def serialize(self) -> str:
        if self.raw_line is not None:
            return self.raw_line
        outer_s = json.dumps(self.outer, ensure_ascii=False, separators=(",", ":"))
        if self.inner is None:
            return f"{outer_s}|||"
        inner_s = json.dumps(self.inner, ensure_ascii=False, separators=(",", ":"))
        return f"{outer_s}||{inner_s}|"


@dataclass
class _RawDocBlock:
    doc_type: str
    uuid: str
    lines: list[str] = field(default_factory=list)


def default_backup_dir(epcb2_path: str | Path) -> Path:
    """Resolve default snapshot backup directory for a `.epcb2` file."""
    p = Path(epcb2_path).resolve()
    if p.parent.name.lower() == "pcb" and list(p.parent.parent.glob("*.eprj3")):
        return p.parent.parent / ".layout_polish_backups"
    return p.parent / ".layout_polish_backups"


def _atomic_write_bytes(target_path: Path, data: bytes) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target_path.name}.", suffix=".tmp", dir=str(target_path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target_path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def restore_snapshot(snapshot_path: str | Path, target_path: str | Path) -> None:
    """Atomically restore an `.epcb2` file from a previously created snapshot backup."""
    snap = Path(snapshot_path)
    if not snap.is_file():
        raise FileNotFoundError(f"快照文件不存在: {snap}")
    target = Path(target_path)
    _atomic_write_bytes(target, snap.read_bytes())
    invalidate_parse_cache(target)


def _error_key(prob: dict[str, Any]) -> tuple[Any, ...]:
    return (prob.get("code"), prob.get("docType"), prob.get("type"), prob.get("id"), prob.get("field"), prob.get("value"))


def _error_signatures(problems: list[dict[str, Any]]) -> Counter[tuple[Any, ...]]:
    return Counter(_error_key(p) for p in problems if str(p.get("severity", "")).lower() == "error")


class Epcb2Writer:
    """Safe, ticket-consistent incremental updater for JLCEDA Pro `.epcb2` files."""

    def __init__(self, epcb2_path: str | Path) -> None:
        self.pcb_path = Path(epcb2_path)
        if not self.pcb_path.is_file():
            raise FileNotFoundError(f"未找到 .epcb2 文件: {self.pcb_path}")

        self._original_bytes = self.pcb_path.read_bytes()
        self._original_sha256 = hashlib.sha256(self._original_bytes).hexdigest()
        self._blocks: list[_RawDocBlock] = []
        self._pcb_block_idx = -1
        self._dochead_outer: dict[str, Any] = {}
        self._dochead_inner: dict[str, Any] = {}
        self._dochead_raw = ""
        self._entries: list[_LogEntry] = []
        self._latest_idx: dict[tuple[str, str], int] = {}
        self._all_ids: set[str] = set()
        self._max_ticket = 0
        self._updated_count = 0
        self._added_count = 0
        self._deleted_count = 0
        self._mutated_types: set[str] = set()
        try:
            original_text = self._original_bytes.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ValueError(
                f".epcb2 不是有效的 UTF-8 文件，拒绝解析/写回: {self.pcb_path}（字节偏移 {exc.start}）"
            ) from exc
        self._parse(original_text)

    def _parse(self, raw_text: str) -> None:
        blocks: list[_RawDocBlock] = []
        cur: _RawDocBlock | None = None
        for raw_line in raw_text.splitlines():
            stripped = raw_line.rstrip("\r\n")
            if not stripped.strip() or "||" not in stripped:
                continue
            outer_s, inner_s = stripped.split("||", 1)
            outer = json.loads(outer_s)
            inner_clean = inner_s[:-1] if inner_s.endswith("|") else inner_s
            inner = None if (not inner_clean or inner_clean == '""') else json.loads(inner_clean)
            if outer.get("type") == "DOCHEAD":
                cur = _RawDocBlock(
                    doc_type=str((inner or {}).get("docType", "")) if isinstance(inner, dict) else "",
                    uuid=str((inner or {}).get("uuid", "")) if isinstance(inner, dict) else "",
                    lines=[stripped],
                )
                blocks.append(cur)
            elif cur is not None:
                cur.lines.append(stripped)

        pcb_indices = [i for i, b in enumerate(blocks) if b.doc_type == "PCB"]
        if not pcb_indices:
            raise ValueError(f"{self.pcb_path} 中未找到 docType='PCB' 的文档头块")

        self._blocks = blocks
        self._pcb_block_idx = pcb_indices[-1]
        pcb_lines = blocks[self._pcb_block_idx].lines

        self._dochead_raw = pcb_lines[0]
        ho_s, hi_s = self._dochead_raw.split("||", 1)
        self._dochead_outer = json.loads(ho_s)
        hi_clean = hi_s[:-1] if hi_s.endswith("|") else hi_s
        self._dochead_inner = json.loads(hi_clean) if hi_clean else {}
        self._bump_max_ticket(self._dochead_outer.get("ticket"))
        self._bump_max_ticket(self._dochead_inner.get("ticket"))

        for line in pcb_lines[1:]:
            o_s, i_s = line.split("||", 1)
            outer = json.loads(o_s)
            rec_type, rec_id = str(outer.get("type", "")), str(outer.get("id", ""))
            ticket = int(outer.get("ticket", 0) or 0)
            self._bump_max_ticket(ticket)
            self._bump_max_ticket(outer.get("firstTicket"))
            i_clean = i_s[:-1] if i_s.endswith("|") else i_s
            inner = None if (not i_clean or i_clean == '""') else json.loads(i_clean)

            entry_idx = len(self._entries)
            self._entries.append(_LogEntry(rec_type, rec_id, outer, inner, raw_line=line))
            if rec_id:
                self._all_ids.add(rec_id)
            key = (rec_type, rec_id)
            prev_idx = self._latest_idx.get(key)
            if prev_idx is None or ticket >= int(self._entries[prev_idx].outer.get("ticket", 0) or 0):
                self._latest_idx[key] = entry_idx

    def _bump_max_ticket(self, value: Any) -> None:
        if isinstance(value, int) and not isinstance(value, bool) and value > self._max_ticket:
            self._max_ticket = value

    def _next_ticket(self) -> int:
        self._max_ticket += 1
        return self._max_ticket

    def _mutate_entry(self, entry: _LogEntry, new_inner: dict[str, Any] | None) -> int:
        ticket = self._next_ticket()
        first_ticket = entry.outer.get("firstTicket") or entry.outer.get("ticket")
        new_outer: dict[str, Any] = {"type": entry.rec_type, "ticket": ticket, "id": entry.rec_id}
        if isinstance(first_ticket, int) and first_ticket > 0:
            new_outer["firstTicket"] = first_ticket
        entry.outer, entry.inner, entry.raw_line = new_outer, new_inner, None
        return ticket

    @property
    def max_ticket(self) -> int:
        return self._max_ticket

    @property
    def has_changes(self) -> bool:
        return (self._updated_count + self._added_count + self._deleted_count) > 0

    def generate_element_id(self) -> str:
        """Generate a unique 16-char lowercase hexadecimal `TElementId` within the PCB block."""
        while True:
            candidate = secrets.token_hex(8)
            if candidate not in self._all_ids:
                self._all_ids.add(candidate)
                return candidate

    def has_record(self, rec_type: str, rec_id: str) -> bool:
        idx = self._latest_idx.get((rec_type, rec_id))
        return idx is not None and isinstance(self._entries[idx].inner, dict)

    def get_record(self, rec_type: str, rec_id: str) -> dict[str, Any] | None:
        idx = self._latest_idx.get((rec_type, rec_id))
        if idx is None or not isinstance(self._entries[idx].inner, dict):
            return None
        return copy.deepcopy(self._entries[idx].inner)

    def list_records(self, rec_type: str | None = None) -> list[tuple[str, str, dict[str, Any]]]:
        active = sorted(
            idx for key, idx in self._latest_idx.items()
            if (rec_type is None or key[0] == rec_type) and isinstance(self._entries[idx].inner, dict)
        )
        return [
            (self._entries[i].rec_type, self._entries[i].rec_id, copy.deepcopy(self._entries[i].inner))  # type: ignore[arg-type]
            for i in active
        ]

    def find_referencing_teardrops(self, target_id: str) -> list[str]:
        return [
            td_id for _, td_id, data in self.list_records("TEARDROP")
            if isinstance(data.get("refs"), list) and target_id in data["refs"]
        ]

    def update_record(
        self,
        rec_type: str,
        rec_id: str,
        patch: dict[str, Any] | None = None,
        *,
        inner: dict[str, Any] | None = None,
    ) -> int:
        """Update an active record in-place with an incremented ticket and preserved `firstTicket`."""
        if (patch is None) == (inner is None):
            raise ValueError("必须且只能提供 patch 或 inner 其中之一")
        idx = self._latest_idx.get((rec_type, rec_id))
        if idx is None or not isinstance(self._entries[idx].inner, dict):
            raise KeyError(f"活动图元不存在: ({rec_type}, {rec_id})")
        entry = self._entries[idx]
        if inner is not None:
            new_inner = copy.deepcopy(inner)
        else:
            assert isinstance(entry.inner, dict)
            new_inner = copy.deepcopy(entry.inner)
            new_inner.update(copy.deepcopy(patch))
        ticket = self._mutate_entry(entry, new_inner)
        self._updated_count += 1
        self._mutated_types.add(rec_type)
        return ticket

    def add_record(self, rec_type: str, inner: dict[str, Any], rec_id: str | None = None) -> tuple[str, int]:
        """Append a new record to the PCB block and return `(rec_id, ticket)`."""
        elem_id = rec_id or self.generate_element_id()
        if self.has_record(rec_type, elem_id):
            raise ValueError(f"图元已存在且处于活动状态: ({rec_type}, {elem_id})")
        ticket = self._next_ticket()
        outer: dict[str, Any] = {"type": rec_type, "ticket": ticket, "id": elem_id}
        self._latest_idx[(rec_type, elem_id)] = len(self._entries)
        self._entries.append(_LogEntry(rec_type, elem_id, outer, copy.deepcopy(inner), raw_line=None))
        self._all_ids.add(elem_id)
        self._added_count += 1
        self._mutated_types.add(rec_type)
        return elem_id, ticket

    def upsert_record(self, rec_type: str, rec_id: str, inner: dict[str, Any]) -> int:
        idx = self._latest_idx.get((rec_type, rec_id))
        if idx is not None:
            ticket = self._mutate_entry(self._entries[idx], copy.deepcopy(inner))
            self._updated_count += 1
            self._mutated_types.add(rec_type)
            return ticket
        _, ticket = self.add_record(rec_type, inner, rec_id=rec_id)
        return ticket

    def delete_record(self, rec_type: str, rec_id: str, *, cascade_teardrops: bool = False) -> list[tuple[str, str]]:
        """Write a deletion tombstone for `(rec_type, rec_id)` and optionally cascade teardrops."""
        idx = self._latest_idx.get((rec_type, rec_id))
        if idx is None or self._entries[idx].inner is None:
            raise KeyError(f"待删除的活动图元不存在: ({rec_type}, {rec_id})")
        deleted: list[tuple[str, str]] = []
        if cascade_teardrops and rec_type != "TEARDROP":
            for td_id in self.find_referencing_teardrops(rec_id):
                deleted.extend(self.delete_record("TEARDROP", td_id, cascade_teardrops=False))
        self._mutate_entry(self._entries[idx], None)
        self._deleted_count += 1
        self._mutated_types.add(rec_type)
        deleted.append((rec_type, rec_id))
        return deleted

    def create_snapshot(self, backup_dir: str | Path | None = None) -> Path:
        """Persist a byte-exact backup snapshot of the original `.epcb2` file."""
        bdir = Path(backup_dir) if backup_dir is not None else default_backup_dir(self.pcb_path)
        bdir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        snap_path = bdir / f"{self.pcb_path.stem}_{stamp}.epcb2.bak"
        suffix = 1
        while snap_path.exists():
            snap_path = bdir / f"{self.pcb_path.stem}_{stamp}_{suffix}.epcb2.bak"
            suffix += 1
        _atomic_write_bytes(snap_path, self._original_bytes)
        return snap_path

    def render_text(self, *, bump_dochead: bool = True) -> str:
        """Render the complete `.epcb2` text with strict LF line endings."""
        if bump_dochead and self.has_changes:
            head_ticket = self._next_ticket()
            now_ms = int(time.time() * 1000)
            head_outer = {**self._dochead_outer, "ticket": head_ticket}
            head_inner = {**self._dochead_inner, "updateTime": now_ms, "version": str(now_ms)}
            if "ticket" in head_inner:
                head_inner["ticket"] = head_ticket
            head_line = (
                f"{json.dumps(head_outer, ensure_ascii=False, separators=(',', ':'))}"
                f"||{json.dumps(head_inner, ensure_ascii=False, separators=(',', ':'))}|"
            )
            self._dochead_outer, self._dochead_inner, self._dochead_raw = head_outer, head_inner, head_line
        else:
            head_line = self._dochead_raw

        pcb_rendered = [head_line] + [e.serialize() for e in self._entries]
        all_lines: list[str] = []
        for idx, block in enumerate(self._blocks):
            all_lines.extend(pcb_rendered if idx == self._pcb_block_idx else block.lines)
        return "\n".join(all_lines) + "\n"

    def _validate_written(
        self, cli: LcedaCli, snapshot_path: Path, *, lenient: bool, allow_preexisting_errors: bool
    ) -> tuple[bool, dict[str, Any], list[dict[str, Any]], int]:
        res: CliResult = cli.validate_format(self.pcb_path, lenient=lenient, max_problems=200)
        if not res.ok or not isinstance(res.value, dict):
            msg = json.dumps(res.error, ensure_ascii=False) if res.error else res.raw_stderr[:300]
            return False, {"cli_error": msg}, [{"severity": "error", "code": "CLI_ERROR", "message": msg}], 0

        summary = res.value.get("summary") or {}
        problems = list(res.value.get("problems") or [])
        post_errors = int(summary.get("error", 0) or 0)
        if res.value.get("ok") and post_errors == 0:
            return True, summary, [], 0
        if not allow_preexisting_errors:
            return False, summary, [p for p in problems if str(p.get("severity", "")).lower() == "error"] or problems, 0

        base_res: CliResult = cli.validate_format(snapshot_path, lenient=lenient, max_problems=200)
        if not base_res.ok or not isinstance(base_res.value, dict):
            return False, summary, problems, 0
        base_errors = int((base_res.value.get("summary") or {}).get("error", 0) or 0)
        diff_sigs = _error_signatures(problems) - _error_signatures(list(base_res.value.get("problems") or []))
        if post_errors <= base_errors and not diff_sigs:
            return True, summary, [], post_errors
        new_probs = [p for p in problems if str(p.get("severity", "")).lower() == "error" and _error_key(p) in diff_sigs]
        return False, summary, new_probs or problems, base_errors

    def commit(
        self,
        *,
        backup_dir: str | Path | None = None,
        validate: bool = True,
        lenient: bool = True,
        allow_preexisting_errors: bool = True,
        cli: LcedaCli | None = None,
        lceda_bin: str | None = None,
        force: bool = False,
        check_open_sessions: bool = True,
        allow_active_session: bool = False,
        rebuild_pour_hint: bool | None = None,
    ) -> WriteBackResult:
        """Snapshot, write LF `.epcb2` atomically, validate with `lceda-pro`, and rollback on error."""
        if not self.has_changes and not force:
            return WriteBackResult(str(self.pcb_path), None, False, final_ticket=self._max_ticket)

        # P0-4 TOCTOU: the file must still be byte-identical to what this
        # writer parsed; an external save since then must never be
        # overwritten. Content hash only -- an mtime-only touch passes.
        current_sha = hashlib.sha256(self.pcb_path.read_bytes()).hexdigest()
        if current_sha != self._original_sha256:
            raise Epcb2ValidationError(
                f"未改盘：{self.pcb_path} 在计算期间已被外部修改"
                f"（sha256 {self._original_sha256[:12]}… -> {current_sha[:12]}…），拒绝覆盖外部版本。",
                pcb_path=self.pcb_path, rolled_back=False, code="FILE_CHANGED",
                hint="请重新加载工程、重新预演后再确认写回。",
            )
        # P0-4: active EDA session is a pre-write gate, not a post-write
        # warning (best-effort detection; [] when offline/no CLI).
        pre_sessions: list[dict[str, Any]] = []
        if check_open_sessions:
            pre_sessions = detect_open_eda_sessions(
                self.pcb_path, cli=cli, lceda_bin=lceda_bin)
            if pre_sessions and not allow_active_session:
                raise Epcb2ValidationError(
                    f"未改盘：目标工程正在嘉立创 EDA 中打开（{len(pre_sessions)} 个活动会话），"
                    "默认拒绝磁盘写回以免内存旧状态覆盖。",
                    pcb_path=self.pcb_path, rolled_back=False,
                    code="ACTIVE_EDA_SESSION",
                    hint="请关闭 EDA 中的该工程后重试，或显式 allow_active_session 覆盖（须进入授权令牌）。",
                )

        # P1-17 version gate (pre-write): a parsed CLI version below the
        # claimed minimum refuses the write before any byte changes.
        # Unparseable/unverified versions warn but do not block: doctor
        # output shape is not yet live-verified for every release.
        version_warning = ""
        if validate:
            gate_cli: Any = cli
            try:
                if gate_cli is None:
                    gate_cli = LcedaCli(executable=lceda_bin)
                doctor = getattr(gate_cli, "doctor", None)
                if callable(doctor):
                    doc_res = doctor()
                    assessment = assess_cli_version(
                        parse_cli_version(getattr(doc_res, "value", None))
                        if getattr(doc_res, "ok", False) else None)
                    if not assessment["write_allowed"]:
                        raise Epcb2ValidationError(
                            f"未改盘：{assessment['warning']}",
                            pcb_path=self.pcb_path, rolled_back=False,
                            code="LCEDA_VERSION_BELOW_MINIMUM",
                            hint="升级嘉立创 EDA 后重试；离线预览请使用 --dry-run。",
                        )
                    version_warning = str(assessment.get("warning") or "")
            except FileNotFoundError:
                pass  # existing post-write path reports LCEDA_NOT_FOUND + rollback
        snapshot_path = self.create_snapshot(backup_dir=backup_dir)
        payload_bytes = self.render_text(bump_dochead=True).encode("utf-8")
        written_sha = hashlib.sha256(payload_bytes).hexdigest()

        def _rollback() -> None:
            # P0-4: only roll back over the exact bytes this process wrote.
            # If an external writer changed the file after us, restoring the
            # snapshot would overwrite THEIR version -> STATE_UNKNOWN.
            now_sha = hashlib.sha256(self.pcb_path.read_bytes()).hexdigest()
            if now_sha != written_sha:
                raise Epcb2ValidationError(
                    f"状态未知：写回后文件又被外部修改（sha256 {now_sha[:12]}…），"
                    f"拒绝自动回滚覆盖外部版本；快照保留在 {snapshot_path}，请人工对账。",
                    pcb_path=self.pcb_path, snapshot_path=snapshot_path,
                    rolled_back=False, code="STATE_UNKNOWN",
                    hint="对比当前文件与快照后人工决定保留哪一版。",
                )
            restore_snapshot(snapshot_path, self.pcb_path)
            invalidate_parse_cache(self.pcb_path)

        try:
            _atomic_write_bytes(self.pcb_path, payload_bytes)
            invalidate_parse_cache(self.pcb_path)
            summary: dict[str, Any] | None = None
            preexisting = 0
            lceda_client: Any = cli
            if validate:
                try:
                    lceda_client = cli or LcedaCli(executable=lceda_bin)
                    ok, summary, new_probs, preexisting = self._validate_written(
                        lceda_client, snapshot_path, lenient=lenient, allow_preexisting_errors=allow_preexisting_errors
                    )
                except FileNotFoundError as exc:
                    _rollback()
                    raise Epcb2ValidationError(
                        f"未改盘（已回滚至快照 {snapshot_path}）：未找到 lceda-pro 可执行文件，无法完成官方格式校验 ({exc})。",
                        pcb_path=self.pcb_path,
                        snapshot_path=snapshot_path,
                        rolled_back=True,
                        code="LCEDA_NOT_FOUND",
                        hint=(
                            "请安装嘉立创 EDA 专业版 V4.1.70+ 并将其加入 PATH，或设置环境变量 LCEDA_PRO_BIN / "
                            "传入 --lceda-bin；若仅需离线预览，请使用 --dry-run。"
                        ),
                    ) from exc
                if not ok:
                    _rollback()
                    raise Epcb2ValidationError(
                        f".epcb2 写回格式校验未通过，已自动回滚至快照 {snapshot_path}（新增错误 {len(new_probs)} 条）",
                        pcb_path=self.pcb_path,
                        snapshot_path=snapshot_path,
                        problems=new_probs,
                        rolled_back=True,
                    )

            active_sessions = pre_sessions

            rebuild_pour = (
                bool(rebuild_pour_hint)
                if rebuild_pour_hint is not None
                else bool(_COPPER_TRACK_TYPES & self._mutated_types)
            )
            warnings: list[str] = []
            if version_warning:
                warnings.append(version_warning)
            if active_sessions:
                warnings.append(ACTIVE_SESSION_WARNING)
            if rebuild_pour:
                warnings.append(REBUILD_POUR_WARNING)

            self._original_bytes = payload_bytes
            self._original_sha256 = written_sha
            res = WriteBackResult(
                pcb_path=str(self.pcb_path),
                snapshot_path=str(snapshot_path),
                changed=True,
                updated_count=self._updated_count,
                added_count=self._added_count,
                deleted_count=self._deleted_count,
                final_ticket=self._max_ticket,
                validated=validate,
                format_ok=True if validate else None,
                validation_summary=summary,
                preexisting_error_count=preexisting,
                rolled_back=False,
                active_eda_sessions=active_sessions,
                rebuild_pour_recommended=rebuild_pour,
                warnings=warnings,
                file_sha256_before=current_sha,
                file_sha256_after=written_sha,
            )
            self._updated_count = self._added_count = self._deleted_count = 0
            self._mutated_types.clear()
            return res
        except Epcb2ValidationError:
            raise
        except Exception as exc:
            _rollback()
            raise Epcb2ValidationError(
                f".epcb2 写回或校验过程异常，已自动回滚至快照 {snapshot_path}: {exc}",
                pcb_path=self.pcb_path,
                snapshot_path=snapshot_path,
                rolled_back=True,
            ) from exc
