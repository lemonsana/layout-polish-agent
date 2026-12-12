"""Persistent append-only modification audit log (P1-7).

One JSONL file per project fingerprint under the per-user data directory.
Events form a SHA-256 hash chain (``prev_hash`` -> ``event_hash``) so later
tampering or truncation is detectable. The log records authorization,
execution, verification, rollback and reconcile facts -- never execution
tokens, secrets, cloud payloads or full project content.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterable

from layout_polish.execution_token import canonical_hash

AUDIT_LOG_VERSION = 1
RETENTION_DAYS = 180
_ENV_DIR = "LAYOUT_POLISH_AUDIT_DIR"
_SENSITIVE_KEYS = {
    "execution_token", "token", "bridge_token", "api_key", "apikey",
    "secret", "password", "authorization", "cookie", "session_token",
}
_CONTENT_KEYS = {"canvas_ops", "project_content", "cloud_payload", "payload"}
_MAX_STRING = 2000
_MAX_LIST = 200
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


class AuditLogError(RuntimeError):
    """Audit persistence failed; callers must fail closed / downgrade."""


def default_audit_dir() -> Path:
    override = os.environ.get(_ENV_DIR)
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / "LayoutPolish" / "audit"
    return Path.home() / ".layout_polish" / "audit"


def _sanitize(value: Any, key: str = "") -> Any:
    lk = key.lower()
    if lk in _SENSITIVE_KEYS or lk.endswith("_token") and lk != "token_hash":
        return "<redacted>"
    if lk in _CONTENT_KEYS:
        return {"content_hash": canonical_hash(value), "omitted": True}
    if isinstance(value, dict):
        return {str(k): _sanitize(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        items = [_sanitize(v) for v in list(value)[:_MAX_LIST]]
        if len(value) > _MAX_LIST:
            items.append({"truncated_items": len(value) - _MAX_LIST})
        return items
    if isinstance(value, str) and len(value) > _MAX_STRING:
        return {
            "truncated": value[:_MAX_STRING],
            "sha256": hashlib.sha256(value.encode("utf-8")).hexdigest(),
            "length": len(value),
        }
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return repr(value)


def _lock_for(path: Path) -> threading.Lock:
    key = str(path)
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.Lock())


class _FileLock:
    """Cross-process exclusive lock via O_EXCL lock file (bounded wait)."""

    def __init__(self, path: Path, timeout: float = 10.0) -> None:
        self.path = path
        self.timeout = timeout
        self.fd: int | None = None

    def __enter__(self) -> "_FileLock":
        deadline = time.time() + self.timeout
        while True:
            try:
                self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(self.fd, f"{os.getpid()} {time.time()}\n".encode())
                return self
            except FileExistsError:
                # A crashed holder must not wedge the audit log forever:
                # locks older than the wait budget are stale by definition
                # here because appends are sub-second.
                try:
                    if time.time() - self.path.stat().st_mtime > 30:
                        self.path.unlink()
                        continue
                except OSError:
                    pass
                if time.time() >= deadline:
                    raise AuditLogError(f"审计日志锁等待超时：{self.path}")
                time.sleep(0.02)
            except OSError as exc:
                raise AuditLogError(f"审计日志不可写：{exc}") from exc

    def __exit__(self, *exc: Any) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        try:
            self.path.unlink()
        except OSError:
            pass


class AuditLog:
    """Append-only JSONL audit log, one file per project fingerprint."""

    def __init__(self, base_dir: str | Path | None = None,
                 *, retention_days: int = RETENTION_DAYS) -> None:
        self.base_dir = Path(base_dir).expanduser() if base_dir is not None else default_audit_dir()
        self.retention_days = int(retention_days)

    # -- paths -----------------------------------------------------------
    def path_for(self, project_fingerprint: str) -> Path:
        fp = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(project_fingerprint or "unknown"))[:128]
        return self.base_dir / f"{fp}.jsonl"

    # -- writing ---------------------------------------------------------
    def append(self, event: dict[str, Any]) -> dict[str, Any]:
        """Append one event; returns the stored record (with hash chain).

        Raises AuditLogError on any persistence failure -- callers decide
        fail-closed (before write) vs downgrade (after write)."""
        record = _sanitize(dict(event))
        record.setdefault("event_id", uuid.uuid4().hex)
        record.setdefault("at", time.time())
        record["audit_version"] = AUDIT_LOG_VERSION
        fp = str(record.get("project_fingerprint") or "unknown")
        path = self.path_for(fp)
        try:
            self.base_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise AuditLogError(f"审计日志目录不可写：{self.base_dir}（{exc}）") from exc
        with _lock_for(path):
            with _FileLock(path.with_suffix(".jsonl.lock")):
                prev_hash = self._last_hash(path)
                record["prev_hash"] = prev_hash
                record["event_hash"] = canonical_hash(
                    {k: v for k, v in record.items() if k != "event_hash"})
                line = json.dumps(record, ensure_ascii=False, sort_keys=True,
                                  separators=(",", ":")) + "\n"
                try:
                    with path.open("a", encoding="utf-8", newline="\n") as fh:
                        fh.write(line)
                        fh.flush()
                        os.fsync(fh.fileno())
                except OSError as exc:
                    raise AuditLogError(f"审计日志写入失败：{path}（{exc}）") from exc
        return record

    @staticmethod
    def _last_hash(path: Path) -> str:
        try:
            with path.open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                if size == 0:
                    return ""
                fh.seek(max(0, size - 65536))
                tail = fh.read().decode("utf-8", errors="replace")
            for line in reversed(tail.strip().splitlines()):
                try:
                    return str(json.loads(line).get("event_hash") or "")
                except ValueError:
                    continue
        except OSError:
            return ""
        return ""

    # -- reading ---------------------------------------------------------
    def read_events(self, project_fingerprint: str) -> list[dict[str, Any]]:
        path = self.path_for(project_fingerprint)
        events: list[dict[str, Any]] = []
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return events
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except ValueError:
                events.append({"corrupt_line": True})
                continue
            if isinstance(item, dict):
                events.append(item)
        return events

    def verify_chain(self, project_fingerprint: str) -> dict[str, Any]:
        """Recompute the hash chain; report the first broken link."""
        events = self.read_events(project_fingerprint)
        prev = ""
        for idx, event in enumerate(events):
            if event.get("corrupt_line"):
                return {"ok": False, "events": len(events), "broken_at": idx,
                        "reason": "corrupt_line"}
            if str(event.get("prev_hash") or "") != prev:
                return {"ok": False, "events": len(events), "broken_at": idx,
                        "reason": "prev_hash_mismatch"}
            expect = canonical_hash(
                {k: v for k, v in event.items() if k != "event_hash"})
            if expect != event.get("event_hash"):
                return {"ok": False, "events": len(events), "broken_at": idx,
                        "reason": "event_hash_mismatch"}
            prev = str(event.get("event_hash") or "")
        return {"ok": True, "events": len(events), "broken_at": None, "reason": ""}

    # -- retention -------------------------------------------------------
    @staticmethod
    def _has_unreconciled(events: Iterable[dict[str, Any]]) -> bool:
        pending: set[str] = set()
        for event in events:
            key = str(event.get("request_id") or event.get("batch_id") or "")
            if not key:
                continue
            if event.get("status") == "STATE_UNKNOWN" or event.get("reconcile_required"):
                pending.add(key)
            if event.get("event_type") in ("reconcile", "reconciled") and event.get("ok", True):
                pending.discard(key)
        return bool(pending)

    def prune(self, *, now: float | None = None) -> list[str]:
        """Delete whole log files past retention with no unreconciled
        records. Files containing STATE_UNKNOWN / reconcile_required
        events without a later reconcile are never auto-deleted."""
        cutoff = (now if now is not None else time.time()) - self.retention_days * 86400
        removed: list[str] = []
        try:
            files = list(self.base_dir.glob("*.jsonl"))
        except OSError:
            return removed
        for path in files:
            try:
                if path.stat().st_mtime >= cutoff:
                    continue
                events = []
                for line in path.read_text(encoding="utf-8").splitlines():
                    try:
                        item = json.loads(line)
                    except ValueError:
                        item = {"corrupt_line": True}
                    if isinstance(item, dict):
                        events.append(item)
                newest = max((float(e.get("at") or 0) for e in events), default=0.0)
                if newest >= cutoff or self._has_unreconciled(events):
                    continue
                path.unlink()
                removed.append(str(path))
            except OSError:
                continue
        return removed


def token_hash(token: str | None) -> str | None:
    """Hash of an execution token for audit records (never the token)."""
    if not token:
        return None
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


def file_sha256(path: str | Path) -> str | None:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None
