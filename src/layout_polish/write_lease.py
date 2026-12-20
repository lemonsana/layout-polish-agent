"""Cross-process write lease + execution idempotency claim (P1-11).

The bridge write lock was process-local and the selective request-id
registry was in-memory and written after execution, so two processes
(CLI + Studio, MCP + CLI) could interleave writes on the same project
and a duplicated request could execute twice. Leases/claims are files
created atomically with complete JSON content in the user data directory;
an expired lease is never auto-taken-over (the holder may have crashed
mid-write, which is a STATE_UNKNOWN reconciliation case, not a free board).
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

from layout_polish.audit_log import default_audit_dir

_LOCK_STALE_SECONDS = 60.0
_LOCK_TIMEOUT_SECONDS = 10.0


def lease_dir() -> Path:
    override = os.environ.get("LAYOUT_POLISH_LEASE_DIR")
    if override:
        return Path(override).expanduser()
    return default_audit_dir().parent / "leases"


def _key_file(kind: str, key: str) -> Path:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return lease_dir() / kind / f"{digest}.json"


def _lock_for_path(path: Path) -> Path:
    digest = hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()
    return lease_dir() / "locks" / f"{digest}.lock"


class LeaseStateError(Exception):
    """State directory unwritable even after fallback; fail closed."""


class LeaseBusy(Exception):
    def __init__(self, holder: dict[str, Any]) -> None:
        super().__init__("write lease held by another process")
        self.holder = holder


class LeaseExpiredUnknown(Exception):
    def __init__(self, holder: dict[str, Any]) -> None:
        super().__init__("write lease expired; holder state unknown")
        self.holder = holder


class _FileMutex:
    """Exclusive local lock used to make lease read-modify-write atomic."""

    def __init__(self, path: Path, timeout: float = _LOCK_TIMEOUT_SECONDS) -> None:
        self.path = path
        self.timeout = timeout
        self.owner = f"{os.getpid()}:{time.time_ns()}:{uuid.uuid4().hex}"

    def __enter__(self) -> "_FileMutex":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.time() + self.timeout
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except (FileExistsError, PermissionError) as exc:
                # On Windows, a concurrent release can delete the lock file
                # between O_EXCL's existence check and creation, surfacing a
                # transient PermissionError (sharing/delete-pending) instead of
                # FileExistsError. Treat it as contention and retry; if the
                # path is genuinely inaccessible on POSIX, surface the error.
                if isinstance(exc, PermissionError) and os.name != "nt" and not self.path.exists():
                    raise
                try:
                    if time.time() - self.path.stat().st_mtime > _LOCK_STALE_SECONDS:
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
                    raise LeaseBusy({"holder": "lease-lock-timeout", "path": str(self.path)})
                time.sleep(0.01)
                continue
            try:
                os.write(fd, f"{self.owner} {os.getpid()} {time.time()}\n".encode())
                os.fsync(fd)
            finally:
                os.close(fd)
            return self

    def __exit__(self, *exc: Any) -> None:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except OSError:
            return
        if raw.split(" ", 1)[0] == self.owner:
            try:
                self.path.unlink()
            except OSError:
                pass


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_new_atomic(path: Path, record: dict[str, Any]) -> bool:
    """Publish complete JSON atomically; False when the target exists."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as fh:
            json.dump(record, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.link(tmp, path)
        except FileExistsError:
            return False
        return True
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


class WriteLease:
    def __init__(self, path: Path, holder_id: str) -> None:
        self.path = path
        self.holder_id = holder_id
        self.released = False

    def release(self) -> None:
        if self.released:
            return
        self.released = True
        try:
            with _FileMutex(_lock_for_path(self.path)):
                current = _read_json(self.path)
                if current is None:
                    return
                if current.get("holder_id") == self.holder_id:
                    try:
                        self.path.unlink()
                    except OSError:
                        pass
        except (OSError, LeaseBusy):
            pass


def _acquire_lease_once(key: str, *, holder: str, token_hash: str = "",
                  ttl_seconds: float = 900.0) -> WriteLease:
    """Atomically acquire the write lease for ``key`` (project identity)."""
    path = _key_file("write", key)
    now = time.time()
    holder_id = f"{holder}:{os.getpid()}:{time.time_ns()}"
    record = {
        "holder": holder, "holder_id": holder_id, "pid": os.getpid(),
        "acquired_at": now, "expires_at": now + ttl_seconds,
        "token_hash": token_hash,
    }
    with _FileMutex(_lock_for_path(path)):
        if path.exists():
            existing = _read_json(path)
            if existing is None:
                raise LeaseExpiredUnknown({"corrupt": True, "path": str(path)})
            if float(existing.get("expires_at") or 0) < time.time():
                raise LeaseExpiredUnknown(existing)
            raise LeaseBusy(existing)
        if not _write_new_atomic(path, record):
            existing = _read_json(path)
            if existing is None:
                raise LeaseExpiredUnknown({"corrupt": True, "path": str(path)})
            if float(existing.get("expires_at") or 0) < time.time():
                raise LeaseExpiredUnknown(existing)
            raise LeaseBusy(existing)
    return WriteLease(path, holder_id)


class RequestClaim:
    """Atomic pre-execution claim for one selective/bulk request_id."""

    def __init__(self, path: Path, *, params_hash: str = "", lease_key: str = "") -> None:
        self.path = path
        self.params_hash = params_hash
        self.lease_key = lease_key

    def _write_atomic(self, record: dict[str, Any]) -> None:
        tmp = self.path.with_name(
            f".{self.path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
        try:
            with tmp.open("w", encoding="utf-8", newline="\n") as fh:
                json.dump(record, fh, ensure_ascii=False, default=str)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    def finish(self, result: dict[str, Any]) -> None:
        record = {
            "state": "COMPLETED",
            "finished_at": time.time(),
            "params_hash": self.params_hash,
            "lease_key": self.lease_key,
            "result": result,
        }
        with _FileMutex(_lock_for_path(self.path)):
            self._write_atomic(record)

    def abandon(self, state: str = "RELEASED") -> None:
        with _FileMutex(_lock_for_path(self.path)):
            if state == "RELEASED":
                try:
                    self.path.unlink()
                except OSError:
                    pass
                return
            self._write_atomic({
                "state": state,
                "finished_at": time.time(),
                "params_hash": self.params_hash,
                "lease_key": self.lease_key,
            })


def _claim_request_once(
    key: str,
    *,
    params_hash: str = "",
    lease_key: str = "",
) -> tuple[RequestClaim | None, dict[str, Any] | None]:
    """Claim ``key`` before execution.

    Returns (claim, None) for the executor, (None, existing_record) for a
    duplicate: IN_PROGRESS / STATE_UNKNOWN while active or uncertain,
    COMPLETED with the stored result afterwards.
    """
    path = _key_file("claims", key)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Opportunistic retention: completed claims older than 180 days.
    try:
        cutoff = time.time() - 180 * 86400
        for old_file in path.parent.glob("*.json"):
            if old_file != path and old_file.stat().st_mtime < cutoff:
                old_file.unlink()
    except OSError:
        pass
    now = time.time()
    record = {
        "state": "IN_PROGRESS",
        "pid": os.getpid(),
        "claimed_at": now,
        "params_hash": params_hash,
        "lease_key": lease_key,
    }
    with _FileMutex(_lock_for_path(path)):
        if path.exists():
            existing = _read_json(path)
            if existing is None:
                return None, {"state": "STATE_UNKNOWN", "corrupt": True,
                              "params_hash": params_hash, "lease_key": lease_key}
            return None, existing
        if not _write_new_atomic(path, record):
            existing = _read_json(path)
            if existing is None:
                return None, {"state": "STATE_UNKNOWN", "corrupt": True,
                              "params_hash": params_hash, "lease_key": lease_key}
            return None, existing
    return RequestClaim(path, params_hash=params_hash, lease_key=lease_key), None


def inspect_lease(key: str) -> dict[str, Any]:
    """Inspect current write-lease state without mutating or taking over."""
    path = _key_file("write", key)
    if not path.is_file():
        return {"lease_state": "NONE", "holder": None, "path": str(path)}
    existing = _read_json(path)
    if existing is None:
        return {"lease_state": "EXPIRED_UNKNOWN",
                "holder": {"corrupt": True}, "path": str(path), "corrupt": True}
    expired = float(existing.get("expires_at") or 0) < time.time()
    return {
        "lease_state": "EXPIRED_UNKNOWN" if expired else "ACTIVE",
        "holder": existing,
        "path": str(path),
    }


def list_leases_for_key(key: str) -> list[dict[str, Any]]:
    """Return active/expired write-lease metadata for ``key`` if present."""
    info = inspect_lease(key)
    if info["lease_state"] == "NONE":
        return []
    return [{
        "key": key,
        "expired": info["lease_state"] == "EXPIRED_UNKNOWN",
        **info,
    }]


def has_unknown_claim_for_key(key: str) -> bool:
    """Return True if any non-released claim for ``key`` is in STATE_UNKNOWN.

    Always reads current file contents: this guards the STATE_UNKNOWN
    writeback freeze, so no (size, mtime_ns) stat cache may stand in for
    the on-disk state (a same-size rewrite with unchanged mtime_ns would
    otherwise be missed).
    """
    claims_dir = lease_dir() / "claims"
    if not claims_dir.is_dir():
        return False
    try:
        with os.scandir(claims_dir) as it:
            entries = list(it)
    except OSError:
        return False
    for entry in entries:
        if not entry.name.endswith(".json"):
            continue
        try:
            with open(entry.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        if data.get("lease_key") == key and data.get("state") == "STATE_UNKNOWN":
            return True
    return False


def clear_reconciled_lease_and_claims(
    key: str,
    *,
    clear_claims: bool = True,
    started_at: float | None = None,
) -> dict[str, Any]:
    """Clear an expired/unknown write lease and stale uncertain claims.

    Callers MUST invoke this only after disk re-read reconciliation and
    audit-log persistence have succeeded. A lease or claim created after
    ``started_at`` belongs to a newer transaction and is never removed.
    Completed claims are preserved.
    """
    cutoff = float(started_at) if started_at is not None else time.time()
    now = time.time()
    cleared_lease = False
    path = _key_file("write", key)
    with _FileMutex(_lock_for_path(path)):
        if path.is_file():
            existing = _read_json(path)
            if existing is None:
                try:
                    if path.stat().st_mtime <= cutoff:
                        path.unlink()
                        cleared_lease = True
                except OSError:
                    pass
            else:
                expires_at = float(existing.get("expires_at") or 0)
                acquired_at = float(existing.get("acquired_at") or 0)
                if expires_at <= now and acquired_at <= cutoff:
                    try:
                        path.unlink()
                        cleared_lease = True
                    except OSError:
                        pass
    cleared_claims = 0
    skipped_active: list[str] = []
    if clear_claims:
        claims_dir = lease_dir() / "claims"
        if claims_dir.is_dir():
            for item in claims_dir.glob("*.json"):
                with _FileMutex(_lock_for_path(item)):
                    data = _read_json(item)
                    if data is None:
                        continue
                    if data.get("lease_key") != key:
                        continue
                    if data.get("state") not in ("IN_PROGRESS", "STATE_UNKNOWN"):
                        continue
                    claimed_at = data.get("claimed_at")
                    try:
                        claimed_ts = float(claimed_at) if claimed_at is not None else item.stat().st_mtime
                    except (TypeError, ValueError, OSError):
                        continue
                    if claimed_ts > cutoff:
                        skipped_active.append(item.name)
                        continue
                    try:
                        item.unlink()
                        cleared_claims += 1
                    except OSError:
                        pass
    return {
        "cleared_lease": cleared_lease,
        "cleared_claims": cleared_claims,
        "skipped_active_claims": skipped_active,
    }


def _with_state_fallback(fn, *args, **kwargs):
    """Run a lease operation; on a late HIPS write block, switch the state
    root to the fallback directory and retry once.  Explicit env-pinned
    directories and a second failure fail closed with a clear message --
    never a bare PermissionError, never a skipped lease/claim."""
    try:
        return fn(*args, **kwargs)
    except (LeaseBusy, LeaseExpiredUnknown):
        raise
    except OSError as exc:
        if os.environ.get("LAYOUT_POLISH_LEASE_DIR") or \
                os.environ.get("LAYOUT_POLISH_AUDIT_DIR"):
            raise LeaseStateError(
                f"写租约状态目录不可写（已拒绝执行）：{exc}") from exc
        from layout_polish.state_dir import mark_state_root_unwritable
        mark_state_root_unwritable(exc)
        try:
            return fn(*args, **kwargs)
        except (LeaseBusy, LeaseExpiredUnknown):
            raise
        except OSError as retry_exc:
            raise LeaseStateError(
                "写租约状态目录不可写（主目录与降级目录均被拒，"
                f"已拒绝执行）：{retry_exc}") from retry_exc


def acquire_lease(key: str, *, holder: str, token_hash: str = "",
                  ttl_seconds: float = 900.0) -> WriteLease:
    return _with_state_fallback(_acquire_lease_once, key, holder=holder,
                                token_hash=token_hash, ttl_seconds=ttl_seconds)


def claim_request(key: str, *, params_hash: str = "",
                  lease_key: str = "") -> tuple[RequestClaim | None, dict[str, Any] | None]:
    return _with_state_fallback(_claim_request_once, key,
                                params_hash=params_hash, lease_key=lease_key)
