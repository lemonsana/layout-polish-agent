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
    """Atomic pre-execution claim for one selective request_id."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def finish(self, result: dict[str, Any]) -> None:
        record = {
            "state": "COMPLETED", "finished_at": time.time(),
            "result": result,
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False, default=str),
                       encoding="utf-8")
        tmp.replace(self.path)

    def abandon(self, state: str = "RELEASED") -> None:
        if state == "RELEASED":
            try:
                self.path.unlink()
            except OSError:
                pass
            return
        record = {"state": state, "finished_at": time.time()}
        self.path.write_text(json.dumps(record, ensure_ascii=False),
                             encoding="utf-8")


def claim_request(key: str) -> tuple[RequestClaim | None, dict[str, Any] | None]:
    """Claim ``key`` before execution.

    Returns (claim, None) for the executor, (None, existing_record) for a
    duplicate: IN_PROGRESS while running, COMPLETED with the stored
    result afterwards. A duplicate never executes twice.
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
    record = {"state": "IN_PROGRESS", "pid": os.getpid(),
              "claimed_at": time.time()}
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
    return RequestClaim(path), None
