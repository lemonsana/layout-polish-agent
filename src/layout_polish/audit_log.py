"""Persistent append-only modification audit log (P1-7).

One JSONL file per project fingerprint under the per-user data directory.
Events form an HMAC-authenticated hash chain (``prev_hash`` -> ``event_hash``)
and every shard has a tail anchor recording the event count and last hash,
so later tampering, truncation or read errors are detected. The log records
authorization, execution, verification, rollback and reconcile facts -- never
execution tokens, secrets, cloud payloads or full project content.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterable

from layout_polish.execution_token import canonical_hash

AUDIT_LOG_VERSION = 2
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
    if lk in _SENSITIVE_KEYS or (lk.endswith("_token") and lk != "token_hash"):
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
        self.owner = f"{os.getpid()}:{time.time_ns()}:{uuid.uuid4().hex}"

    def __enter__(self) -> "_FileLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.time() + self.timeout
        while True:
            try:
                self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(self.fd, f"{self.owner}\n".encode())
                os.fsync(self.fd)
                return self
            except FileExistsError:
                # A crashed holder must not wedge the audit log forever, but
                # a live holder must never lose its lock to a waiter.
                try:
                    if time.time() - self.path.stat().st_mtime > 30:
                        stale = self.path.with_name(
                            f".{self.path.name}.{os.getpid()}.{uuid.uuid4().hex}.stale")
                        os.replace(self.path, stale)
                        try:
                            stale.unlink(missing_ok=True)
                        except OSError:
                            pass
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
            try:
                os.close(self.fd)
            finally:
                self.fd = None
        try:
            raw = self.path.read_text(encoding="utf-8")
        except OSError:
            return
        if raw.strip() == self.owner:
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
        self._key_cache: bytes | None = None

    # -- key / anchors ---------------------------------------------------
    def _key_path(self) -> Path:
        return self.base_dir / ".audit_hmac.key"

    def _hmac_key(self, *, create: bool) -> bytes:
        if self._key_cache is not None:
            return self._key_cache
        path = self._key_path()
        if create:
            try:
                self.base_dir.mkdir(parents=True, exist_ok=True)
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            except OSError as exc:
                raise AuditLogError(f"审计日志目录不可写：{self.base_dir}（{exc}）") from exc
            else:
                key = secrets.token_bytes(32)
                try:
                    with os.fdopen(fd, "wb") as fh:
                        fh.write(key)
                        fh.flush()
                        os.fsync(fh.fileno())
                except OSError as exc:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise AuditLogError(f"审计密钥不可写：{path}（{exc}）") from exc
                self._key_cache = key
                return key
        try:
            key = path.read_bytes()
        except OSError as exc:
            if create:
                raise AuditLogError(f"审计密钥不可读：{path}（{exc}）") from exc
            raise AuditLogError("audit_key_missing") from exc
        if len(key) < 32:
            raise AuditLogError("审计密钥损坏")
        self._key_cache = key
        return key

    def _anchor_dir(self) -> Path:
        return self.base_dir / ".anchors"

    def _anchor_path(self, project_fingerprint: str) -> Path:
        digest = hashlib.sha256(str(project_fingerprint).encode("utf-8")).hexdigest()
        return self._anchor_dir() / f"{digest}.json"

    def _read_anchor(self, project_fingerprint: str) -> tuple[dict[str, Any] | None, str]:
        path = self._anchor_path(project_fingerprint)
        if not path.exists():
            return None, ""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None, "anchor_corrupt"
        if not isinstance(data, dict):
            return None, "anchor_corrupt"
        return data, ""

    def _write_anchor(self, project_fingerprint: str, *, count: int,
                      last_hash: str) -> None:
        directory = self._anchor_dir()
        directory.mkdir(parents=True, exist_ok=True)
        path = self._anchor_path(project_fingerprint)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
        try:
            with tmp.open("w", encoding="utf-8", newline="\n") as fh:
                json.dump({"event_count": int(count), "last_hash": str(last_hash),
                           "updated_at": time.time()}, fh, ensure_ascii=False)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except OSError as exc:
            raise AuditLogError(f"审计锚点不可写：{path}（{exc}）") from exc
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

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
        stream = str(record.get("project_stream") or "").strip()
        path = self.path_for(fp)
        try:
            self.base_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise AuditLogError(f"审计日志目录不可写：{self.base_dir}（{exc}）") from exc
        self._hmac_key(create=True)
        if stream:
            safe_stream = re.sub(r"[^A-Za-z0-9_.-]+", "_", stream)[:128]
            stream_lock_path = self.base_dir / f".stream_{safe_stream}.lock"
            with _lock_for(stream_lock_path):
                with _FileLock(stream_lock_path):
                    prev_seq, prev_stream_hash = self._last_stream_state(stream)
                    record["stream_seq"] = prev_seq + 1
                    record["prev_stream_event_hash"] = prev_stream_hash
                    return self._append_to_shard(path, fp, record)
        return self._append_to_shard(path, fp, record)

    def _append_to_shard(self, path: Path, fp: str,
                         record: dict[str, Any]) -> dict[str, Any]:
        with _lock_for(path):
            with _FileLock(path.with_suffix(".jsonl.lock")):
                _exists, events, error = self._read_checked(path)
                if error:
                    raise AuditLogError(f"审计日志损坏/不可读，拒绝追加：{path}（{error}）")
                prev_hash = str(events[-1].get("event_hash") or "") if events else ""
                record["prev_hash"] = prev_hash
                body = {k: v for k, v in record.items() if k != "event_hash"}
                record["event_hash"] = self._sign(body)
                line = json.dumps(record, ensure_ascii=False, sort_keys=True,
                                  separators=(",", ":")) + "\n"
                try:
                    with path.open("a", encoding="utf-8", newline="\n") as fh:
                        fh.write(line)
                        fh.flush()
                        os.fsync(fh.fileno())
                except OSError as exc:
                    raise AuditLogError(f"审计日志写入失败：{path}（{exc}）") from exc
                self._write_anchor(fp, count=len(events) + 1,
                                   last_hash=record["event_hash"])
        return record

    def _sign(self, body: dict[str, Any]) -> str:
        raw = canonical_hash(body).encode("utf-8")
        return hmac.new(self._hmac_key(create=True), raw, hashlib.sha256).hexdigest()

    def _iter_log_files(self) -> list[Path]:
        try:
            return sorted(self.base_dir.glob("*.jsonl"))
        except OSError:
            return []

    @staticmethod
    def _read_path(path: Path) -> list[dict[str, Any]]:
        _exists, events, _error = AuditLog._read_checked(path)
        return events

    @staticmethod
    def _read_checked(path: Path) -> tuple[bool, list[dict[str, Any]], str]:
        events: list[dict[str, Any]] = []
        try:
            exists = path.exists()
        except OSError:
            return False, events, "stat_error"
        if not exists:
            return False, events, ""
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return True, events, "read_error"
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except ValueError:
                return True, events, "corrupt_line"
            if not isinstance(item, dict):
                return True, events, "corrupt_line"
            events.append(item)
        return True, events, ""

    def _last_stream_state(self, project_stream: str) -> tuple[int, str]:
        best_key: tuple[int, float] = (0, -1.0)
        best_hash = ""
        for p in self._iter_log_files():
            _exists, events, error = self._read_checked(p)
            if error:
                raise AuditLogError(f"审计日志不可读，拒绝追加：{p}（{error}）")
            for ev in events:
                if ev.get("project_stream") != project_stream:
                    continue
                seq = int(ev.get("stream_seq") or 0)
                at = float(ev.get("at") or 0.0)
                if (seq, at) > best_key:
                    best_key = (seq, at)
                    best_hash = str(ev.get("event_hash") or "")
        return best_key[0], best_hash

    # -- reading ---------------------------------------------------------
    def read_events(self, project_fingerprint: str) -> list[dict[str, Any]]:
        return self._read_path(self.path_for(project_fingerprint))

    def verify_chain(self, project_fingerprint: str) -> dict[str, Any]:
        """Recompute the authenticated chain + tail anchor for one shard."""
        path = self.path_for(project_fingerprint)
        exists, events, error = self._read_checked(path)
        if error:
            return {"ok": False, "events": len(events), "broken_at": 0,
                    "reason": error}
        anchor, anchor_error = self._read_anchor(project_fingerprint)
        if anchor_error:
            return {"ok": False, "events": len(events), "broken_at": None,
                    "reason": anchor_error}
        if not exists:
            if anchor and int(anchor.get("event_count") or 0) > 0:
                return {"ok": False, "events": 0, "broken_at": None,
                        "reason": "missing_log_file"}
            return {"ok": True, "events": 0, "broken_at": None, "reason": ""}
        if events and anchor is None:
            return {"ok": False, "events": len(events), "broken_at": None,
                    "reason": "anchor_missing"}
        verdict = self._verify_events(events)
        if not verdict["ok"]:
            return verdict
        if anchor is not None:
            last_hash = str(events[-1].get("event_hash") or "") if events else ""
            if (int(anchor.get("event_count") or 0) != len(events)
                    or str(anchor.get("last_hash") or "") != last_hash):
                return {"ok": False, "events": len(events), "broken_at": None,
                        "reason": "tail_anchor_mismatch"}
        return {"ok": True, "events": len(events), "broken_at": None, "reason": ""}

    def _verify_digest(self, event: dict[str, Any]) -> tuple[bool, str]:
        expect = str(event.get("event_hash") or "")
        body = {k: v for k, v in event.items() if k != "event_hash"}
        version = int(event.get("audit_version") or 1)
        if version >= AUDIT_LOG_VERSION:
            try:
                sig = self._sign(body)
            except AuditLogError as exc:
                return False, str(exc)
            return hmac.compare_digest(sig, expect), "event_hash_mismatch"
        if canonical_hash(body) != expect:
            return False, "event_hash_mismatch"
        return True, ""

    def _verify_events(self, events: list[dict[str, Any]]) -> dict[str, Any]:
        prev = ""
        for idx, event in enumerate(events):
            if event.get("corrupt_line"):
                return {"ok": False, "events": len(events), "broken_at": idx,
                        "reason": "corrupt_line"}
            if str(event.get("prev_hash") or "") != prev:
                return {"ok": False, "events": len(events), "broken_at": idx,
                        "reason": "prev_hash_mismatch"}
            ok, reason = self._verify_digest(event)
            if not ok:
                return {"ok": False, "events": len(events), "broken_at": idx,
                        "reason": reason}
            prev = str(event.get("event_hash") or "")
        return {"ok": True, "events": len(events), "broken_at": None, "reason": ""}

    def list_logs(self) -> list[dict[str, Any]]:
        """List every audit shard in ``base_dir`` with verification summary."""
        out: list[dict[str, Any]] = []
        for path in self._iter_log_files():
            fp = path.stem
            events = self._read_path(path)
            streams = sorted({str(e.get("project_stream")) for e in events if e.get("project_stream")})
            latest_at = max((float(e.get("at") or 0.0) for e in events), default=0.0)
            verdict = self.verify_chain(fp)
            out.append({
                "project_fingerprint": fp,
                "path": str(path),
                "events": len(events),
                "project_streams": streams,
                "latest_at": latest_at,
                "chain_ok": verdict["ok"],
                "broken_at": verdict["broken_at"],
                "reason": verdict["reason"],
            })
        return out

    def read_project_history(self, project_stream: str) -> list[dict[str, Any]]:
        """Return all events for ``project_stream`` across shards in chain order."""
        items: list[dict[str, Any]] = []
        for path in self._iter_log_files():
            for ev in self._read_path(path):
                if ev.get("project_stream") == project_stream:
                    items.append(ev)
        items.sort(key=lambda e: (int(e.get("stream_seq") or 0), float(e.get("at") or 0.0)))
        return items

    def verify_project_chain(self, project_stream: str) -> dict[str, Any]:
        """Verify both per-shard chains and cross-shard stream continuity."""
        shards: list[str] = []
        events: list[dict[str, Any]] = []
        for path in self._iter_log_files():
            shard_events = self._read_path(path)
            matched = [e for e in shard_events if e.get("project_stream") == project_stream]
            if not matched:
                continue
            fp = path.stem
            shards.append(fp)
            shard_verdict = self.verify_chain(fp)
            if not shard_verdict["ok"]:
                return {
                    "ok": False,
                    "project_stream": project_stream,
                    "events": len(matched),
                    "shards": len(shards),
                    "broken_shard": fp,
                    "broken_at": shard_verdict["broken_at"],
                    "reason": f"shard_{shard_verdict['reason']}",
                }
            events.extend(matched)
        events.sort(key=lambda e: (int(e.get("stream_seq") or 0), float(e.get("at") or 0.0)))
        prev_stream_hash = ""
        for idx, event in enumerate(events):
            expected_seq = idx + 1
            if int(event.get("stream_seq") or 0) != expected_seq:
                return {
                    "ok": False,
                    "project_stream": project_stream,
                    "events": len(events),
                    "shards": len(shards),
                    "broken_at": idx,
                    "reason": "stream_seq_gap",
                }
            if str(event.get("prev_stream_event_hash") or "") != prev_stream_hash:
                return {
                    "ok": False,
                    "project_stream": project_stream,
                    "events": len(events),
                    "shards": len(shards),
                    "broken_at": idx,
                    "reason": "stream_prev_hash_mismatch",
                }
            ok, reason = self._verify_digest(event)
            if not ok:
                return {
                    "ok": False,
                    "project_stream": project_stream,
                    "events": len(events),
                    "shards": len(shards),
                    "broken_at": idx,
                    "reason": reason,
                }
            prev_stream_hash = str(event.get("event_hash") or "")
        return {
            "ok": True,
            "project_stream": project_stream,
            "events": len(events),
            "shards": len(shards),
            "broken_at": None,
            "reason": "",
        }

    def verify_all(self) -> dict[str, Any]:
        """Verify every shard and every cross-shard project stream."""
        shards = self.list_logs()
        streams = sorted({s for item in shards for s in item["project_streams"]})
        stream_results = [self.verify_project_chain(s) for s in streams]
        all_ok = all(item["chain_ok"] for item in shards) and all(r["ok"] for r in stream_results)
        return {
            "ok": all_ok,
            "audit_dir": str(self.base_dir),
            "shard_count": len(shards),
            "stream_count": len(stream_results),
            "shards": shards,
            "streams": stream_results,
        }

    # -- project viewer --------------------------------------------------
    @staticmethod
    def _norm_path(value: Any) -> str:
        return os.path.normcase(os.path.abspath(str(value or "")))

    @classmethod
    def _event_board_paths(cls, event: dict[str, Any]) -> set[str]:
        paths: set[str] = set()
        for key in ("boards_before", "boards"):
            rows = event.get(key)
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, dict) and row.get("pcb_path"):
                        paths.add(cls._norm_path(row["pcb_path"]))
        if event.get("pcb_path"):
            paths.add(cls._norm_path(event["pcb_path"]))
        return paths

    @staticmethod
    def event_summary(event: dict[str, Any]) -> str:
        """One-line human summary for viewers; facts only, no inference."""
        etype = str(event.get("event_type") or "event")
        bits: list[str] = []
        if event.get("command"):
            bits.append(str(event["command"]))
        if event.get("status"):
            bits.append(str(event["status"]))
        if event.get("entrypoint"):
            bits.append(f"via {event['entrypoint']}")
        findings = event.get("finding_ids")
        if isinstance(findings, list) and findings:
            bits.append(f"{len(findings)} findings")
        if event.get("dry_run"):
            bits.append("dry-run")
        if event.get("error"):
            bits.append(str(event["error"])[:120])
        return f"{etype}" + (f" · {' · '.join(bits)}" if bits else "")

    def list_events_for_project(
        self,
        project_fingerprint: str,
        *,
        pcb_paths: Iterable[str | Path] = (),
        pcb_uuids: Iterable[str] = (),
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Read-only merged view of one project's audit events.

        The fingerprint hashes board file *contents*, so it changes after
        every writeback and one project's history fragments across several
        JSONL files. A file belongs to the project when it is the current
        fingerprint's file, or any event in it references one of the
        project's board paths / live PCB uuids. All events of a belonging
        file are included (started/finished pairs stay together); chains
        are verified per file on the raw records, while returned events
        are re-sanitized so a hand-edited log cannot leak secret keys.
        """
        want_paths = {self._norm_path(p) for p in pcb_paths if str(p)}
        want_uuids = {str(u) for u in pcb_uuids if str(u)}
        own_file = self.path_for(project_fingerprint).name
        merged: list[dict[str, Any]] = []
        chains: list[dict[str, Any]] = []
        try:
            files = sorted(self.base_dir.glob("*.jsonl"))
        except OSError:
            files = []
        for path in files:
            if path.name in ("no-project.jsonl", "unknown.jsonl") \
                    and path.name != own_file:
                continue  # shared buckets: not attributable to one project
            events: list[dict[str, Any]] = []
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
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
            belongs = path.name == own_file or any(
                (want_paths & self._event_board_paths(e))
                or str(e.get("pcb_uuid") or "") in want_uuids
                for e in events if not e.get("corrupt_line"))
            if not belongs:
                continue
            verdict = self._verify_events(events)
            chains.append({"file": path.name, **verdict})
            for event in events:
                clean = _sanitize(dict(event))
                clean["summary"] = self.event_summary(clean)
                clean["log_file"] = path.name
                merged.append(clean)
        merged.sort(key=lambda e: float(e.get("at") or 0), reverse=True)
        total = len(merged)
        limit = max(1, min(int(limit or 100), 500))
        offset = max(0, int(offset or 0))
        return {
            "project_fingerprint": project_fingerprint,
            "total": total,
            "offset": offset,
            "limit": limit,
            "events": merged[offset:offset + limit],
            "chains": chains,
            "chain_ok": all(c["ok"] for c in chains),
        }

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


def project_stream_key(paths: Iterable[str | Path]) -> str:
    """Stable, privacy-safe stream identifier for a project across edits.

    Derived from canonicalized target paths (never storing raw paths), so
    consecutive repairs on the same board chain continuously across
    per-fingerprint shards.
    """
    norm = sorted(os.path.normcase(os.path.realpath(str(Path(p)))) for p in paths)
    if not norm:
        return "proj_unknown"
    digest = hashlib.sha256("\n".join(norm).encode("utf-8")).hexdigest()[:32]
    return f"proj_{digest}"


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
