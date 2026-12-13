"""Cross-process write lease + execution idempotency claim (P1-11).

The bridge write lock was process-local and the selective request-id
registry was in-memory and written after execution, so two processes
(CLI + Studio, MCP + CLI) could interleave writes on the same project
and a duplicated request could execute twice. Leases/claims are files
created with O_EXCL in the user data directory; an expired lease is
never auto-taken-over (the holder may have crashed mid-write, which is
a STATE_UNKNOWN reconciliation case, not a free board).
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

from layout_polish.audit_log import default_audit_dir


def lease_dir() -> Path:
    override = os.environ.get("LAYOUT_POLISH_LEASE_DIR")
    if override:
        return Path(override).expanduser()
    return default_audit_dir().parent / "leases"


def _key_file(kind: str, key: str) -> Path:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return lease_dir() / kind / f"{digest}.json"


class LeaseBusy(Exception):
    def __init__(self, holder: dict[str, Any]) -> None:
        super().__init__("write lease held by another process")
        self.holder = holder


class LeaseExpiredUnknown(Exception):
    def __init__(self, holder: dict[str, Any]) -> None:
        super().__init__("write lease expired; holder state unknown")
        self.holder = holder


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
            current = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if current.get("holder_id") == self.holder_id:
            try:
                self.path.unlink()
            except OSError:
                pass


def acquire_lease(key: str, *, holder: str, token_hash: str = "",
                  ttl_seconds: float = 900.0) -> WriteLease:
    """Atomically acquire the write lease for ``key`` (project identity)."""
    path = _key_file("write", key)
    path.parent.mkdir(parents=True, exist_ok=True)
    holder_id = f"{holder}:{os.getpid()}:{time.time_ns()}"
    record = {
        "holder": holder, "holder_id": holder_id, "pid": os.getpid(),
        "acquired_at": time.time(), "expires_at": time.time() + ttl_seconds,
        "token_hash": token_hash,
    }
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = {}
        if float(existing.get("expires_at") or 0) < time.time():
            raise LeaseExpiredUnknown(existing) from None
        raise LeaseBusy(existing) from None
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(record, fh, ensure_ascii=False)
        fh.flush()
        os.fsync(fh.fileno())
    return WriteLease(path, holder_id)


class RequestClaim:
    """Atomic pre-execution claim for one selective/bulk request_id."""

    def __init__(self, path: Path, *, params_hash: str = "", lease_key: str = "") -> None:
        self.path = path
        self.params_hash = params_hash
        self.lease_key = lease_key

    def _write_atomic(self, record: dict[str, Any]) -> None:
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        try:
            with tmp.open("w", encoding="utf-8", newline="\n") as fh:
                json.dump(record, fh, ensure_ascii=False, default=str)
                fh.flush()
                os.fsync(fh.fileno())
            tmp.replace(self.path)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def finish(self, result: dict[str, Any]) -> None:
        record = {
            "state": "COMPLETED",
            "finished_at": time.time(),
            "params_hash": self.params_hash,
            "lease_key": self.lease_key,
            "result": result,
        }
        self._write_atomic(record)

    def abandon(self, state: str = "RELEASED") -> None:
        if state == "RELEASED":
            try:
                self.path.unlink()
            except OSError:
                pass
            return
        record = {
            "state": state,
            "finished_at": time.time(),
            "params_hash": self.params_hash,
            "lease_key": self.lease_key,
        }
        self._write_atomic(record)


def claim_request(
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
    record = {
        "state": "IN_PROGRESS",
        "pid": os.getpid(),
        "claimed_at": time.time(),
        "params_hash": params_hash,
        "lease_key": lease_key,
    }
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = {"state": "IN_PROGRESS"}
        return None, existing
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(record, fh, ensure_ascii=False)
        fh.flush()
        os.fsync(fh.fileno())
    return RequestClaim(path, params_hash=params_hash, lease_key=lease_key), None


def inspect_lease(key: str) -> dict[str, Any]:
    """Inspect current write-lease state without mutating or taking over."""
    path = _key_file("write", key)
    if not path.is_file():
        return {"lease_state": "NONE", "holder": None, "path": str(path)}
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        existing = {}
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
    """Return True if any non-released claim for ``key`` is in STATE_UNKNOWN."""
    claims_dir = lease_dir() / "claims"
    if not claims_dir.is_dir():
        return False
    for item in claims_dir.glob("*.json"):
        try:
            data = json.loads(item.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if data.get("lease_key") == key and data.get("state") == "STATE_UNKNOWN":
            return True
    return False


def clear_reconciled_lease_and_claims(key: str, *, clear_claims: bool = True) -> dict[str, Any]:
    """Clear an expired write lease and stuck STATE_UNKNOWN/IN_PROGRESS claims.

    Callers MUST invoke this only after disk re-read reconciliation and
    audit-log persistence have succeeded. Completed claims are preserved.
    """
    cleared_lease = False
    path = _key_file("write", key)
    if path.is_file():
        try:
            path.unlink()
            cleared_lease = True
        except OSError:
            pass
    cleared_claims = 0
    if clear_claims:
        claims_dir = lease_dir() / "claims"
        if claims_dir.is_dir():
            for item in claims_dir.glob("*.json"):
                try:
                    data = json.loads(item.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if data.get("lease_key") == key and data.get("state") in ("IN_PROGRESS", "STATE_UNKNOWN"):
                    try:
                        item.unlink()
                        cleared_claims += 1
                    except OSError:
                        pass
    return {"cleared_lease": cleared_lease, "cleared_claims": cleared_claims}
