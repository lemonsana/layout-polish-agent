"""Persistent Live Canvas state: per-PCB freeze records + batch registry.

Stdlib only. Persists to ``live_state.json`` under
``LiveSnapshotManager.base_dir`` (next to the live snapshots); see
CONTRACT_R2 §4/§7. The file is never deleted by ``cleanup_all()`` or by
shutdown cleanup (R2-13).

- ``frozen``: one record per ``pcb_uuid`` in ``STATE_UNKNOWN`` that has not
  been reconciled. A frozen board refuses new Live Canvas commands until a
  newer snapshot is reconciled by an explicit user confirmation.
- ``batches``: idempotency registry (cap 512, FIFO) mapping ``batch_id`` to
  ``{pcb_uuid, project_id, payload_hash, state, result, snapshot_id, at}``.
  Batches referenced by a frozen record are never evicted (R2-01/R2-12).
- ``reconciliations``: append-only audit trail of successful reconciles.

Writes are atomic (tmp file + ``os.replace``) under a ``threading.Lock``.
A corrupt on-disk file is backed up to ``live_state.json.corrupt-<ts>``
and rebuilt empty instead of crashing the Bridge.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

LIVE_STATE_FILENAME = "live_state.json"
LIVE_STATE_VERSION = 1
MAX_BATCHES = 512
TERMINAL_STATES = ("APPLIED_VERIFIED", "ROLLBACK_VERIFIED")
RECONCILABLE_STATES = ("APPLIED_VERIFIED", "ROLLBACK_VERIFIED")
KNOWN_APPLY_STATES = (
    "APPLIED_VERIFIED",
    "APPLIED_UNVERIFIED",
    "ROLLBACK_VERIFIED",
    "STATE_UNKNOWN",
    "CANCELLED",
)


def _empty_state() -> dict[str, Any]:
    return {
        "version": LIVE_STATE_VERSION,
        "frozen": {},
        "batches": {},
        "order": [],
        "reconciliations": [],
    }


def reconcile_evidence_hash(evidence: dict[str, Any]) -> str:
    """Hash of the evidence package excluding the confirmation receipt."""
    core = {k: v for k, v in evidence.items() if k != "confirmation_receipt"}
    return hashlib.sha256(json.dumps(
        core, ensure_ascii=False, sort_keys=True, default=str,
    ).encode("utf-8")).hexdigest()


def build_reconcile_evidence(
    *, pcb_uuid: str, batch_id: str, ops_hash: str,
    canvas_inventory_hash: str, snapshot_id: str,
    before_fingerprint: str, after_fingerprint: str,
    confirmed_by: str, ttl_seconds: float = 600.0,
) -> dict[str, Any]:
    """Evidence package + user confirmation receipt bound to its hash."""
    evidence: dict[str, Any] = {
        "pcb_uuid": pcb_uuid, "batch_id": batch_id, "ops_hash": ops_hash,
        "canvas_inventory_hash": canvas_inventory_hash,
        "snapshot_id": snapshot_id,
        "before_fingerprint": before_fingerprint,
        "after_fingerprint": after_fingerprint,
    }
    evidence["confirmation_receipt"] = {
        "confirmed_by": confirmed_by, "batch_id": batch_id,
        "evidence_hash": reconcile_evidence_hash(evidence),
        "expires_at": time.time() + ttl_seconds,
    }
    return evidence


class LiveStateStore:
    """Thread-safe persistent store for Live Canvas freeze/batch state."""

    def __init__(
        self,
        base_dir: Path | None = None,
        *,
        snapshot_getter: Callable[[str], Any] | None = None,
    ) -> None:
        self.base_dir = (
            Path(base_dir).resolve()
            if base_dir is not None
            else (Path(tempfile.gettempdir()) / "layout_polish_live_snapshots").resolve()
        )
        self._path = self.base_dir / LIVE_STATE_FILENAME
        # Optional snapshot resolver (LiveSnapshotManager.get) used by
        # reconcile() to verify the evidence snapshot exists and is newer
        # than the freeze. When absent, that check is skipped.
        self._snapshot_getter = snapshot_getter
        self._lock = threading.Lock()
        self._state = self._load()

    # ---- persistence ---------------------------------------------------
    def _load(self) -> dict[str, Any]:
        try:
            raw = self._path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except FileNotFoundError:
            return _empty_state()
        except (OSError, ValueError):
            self._backup_corrupt()
            return _empty_state()
        if (
            not isinstance(data, dict)
            or data.get("version") != LIVE_STATE_VERSION
            or not isinstance(data.get("frozen"), dict)
            or not isinstance(data.get("batches"), dict)
            or not isinstance(data.get("order"), list)
            or not isinstance(data.get("reconciliations"), list)
        ):
            self._backup_corrupt()
            return _empty_state()
        return data

    def _backup_corrupt(self) -> None:
        try:
            stamp = int(time.time())
            target = self._path.with_name(f"{LIVE_STATE_FILENAME}.corrupt-{stamp}")
            n = 0
            while target.exists():
                n += 1
                target = self._path.with_name(f"{LIVE_STATE_FILENAME}.corrupt-{stamp}-{n}")
            os.replace(self._path, target)
        except OSError:
            pass

    def _save_locked(self) -> None:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.base_dir / f"{LIVE_STATE_FILENAME}.tmp-{os.getpid()}"
        tmp.write_text(
            json.dumps(self._state, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
            newline="\n",
        )
        os.replace(tmp, self._path)

    def flush(self) -> None:
        """Persist the current in-memory state to disk."""
        with self._lock:
            self._save_locked()

    # ---- frozen records --------------------------------------------------
    def get_frozen(self, pcb_uuid: str) -> dict[str, Any] | None:
        with self._lock:
            rec = self._state["frozen"].get((pcb_uuid or "").strip())
        return copy.deepcopy(rec) if rec is not None else None

    def list_frozen(self) -> list[dict[str, Any]]:
        with self._lock:
            items = [
                {"pcb_uuid": uuid, **copy.deepcopy(rec)}
                for uuid, rec in self._state["frozen"].items()
            ]
        return items

    def freeze(
        self,
        pcb_uuid: str,
        batch_id: str,
        reason: str,
        project_id: str | None = None,
        project_name: str | None = None,
    ) -> dict[str, Any]:
        """Record a board as STATE_UNKNOWN. Idempotent: an existing freeze
        keeps the earliest record (first UNKNOWN wins)."""
        uuid = (pcb_uuid or "").strip()
        if not uuid:
            raise ValueError("冻结需要 pcb_uuid")
        with self._lock:
            existing = self._state["frozen"].get(uuid)
            if existing is not None:
                return copy.deepcopy(existing)
            rec: dict[str, Any] = {
                "state": "STATE_UNKNOWN",
                "batch_id": str(batch_id or ""),
                "reason": str(reason or "STATE_UNKNOWN"),
                "at": time.time(),
                "project_id": project_id,
                "project_name": project_name,
            }
            self._state["frozen"][uuid] = rec
            self._save_locked()
            return copy.deepcopy(rec)

    def reconcile(
        self,
        pcb_uuid: str,
        snapshot_id: str,
        confirmed_by: str,
        note: str = "",
        state: str = "APPLIED_VERIFIED",
        evidence: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Clear a freeze after explicit user confirmation against a newer
        snapshot. Rejects (keeping the freeze) when: no freeze exists, no
        ``confirmed_by``, the comparison state is not a verified terminal
        state, the snapshot is missing, or the snapshot predates the freeze."""
        uuid = (pcb_uuid or "").strip()
        snap_id = (snapshot_id or "").strip()
        confirmer = (confirmed_by or "").strip()
        with self._lock:
            frozen = self._state["frozen"].get(uuid)
            if frozen is None:
                return {
                    "ok": False,
                    "code": "RECONCILE_REJECTED",
                    "error": f"该板未处于冻结状态（pcb_uuid={uuid}），无需对账",
                    "pcb_uuid": uuid,
                }
            if not confirmer:
                return {
                    "ok": False,
                    "code": "RECONCILE_REJECTED",
                    "error": "对账需要确认人（confirmed_by）",
                    "pcb_uuid": uuid,
                }
            if state not in RECONCILABLE_STATES:
                return {
                    "ok": False,
                    "code": "RECONCILE_REJECTED",
                    "error": f"对账结果必须是已验证终端态（APPLIED_VERIFIED / ROLLBACK_VERIFIED），收到：{state}",
                    "pcb_uuid": uuid,
                }
            # P1-10: caller-stated terminal state is not evidence. The
            # package must bind frozen batch + ops hash + snapshot board
            # identity + canvas re-read hash + fingerprints + a user
            # confirmation receipt bound to the evidence hash.
            ev = evidence if isinstance(evidence, dict) else {}
            missing: list[str] = []
            frozen_batch = str(frozen.get("batch_id") or "")
            batch_entry = self._state["batches"].get(frozen_batch) if frozen_batch else None
            if str(ev.get("pcb_uuid") or "") != uuid:
                missing.append("pcb_uuid")
            if frozen_batch and str(ev.get("batch_id") or "") != frozen_batch:
                missing.append("batch_id")
            ops_hash = str(ev.get("ops_hash") or "")
            if not ops_hash:
                missing.append("ops_hash")
            elif batch_entry is not None and ops_hash != str(batch_entry.get("payload_hash") or ""):
                missing.append("ops_hash_mismatch")
            inv = str(ev.get("canvas_inventory_hash") or "")
            if len(inv) < 32:
                missing.append("canvas_inventory_hash")
            if str(ev.get("snapshot_id") or "") != snap_id:
                missing.append("snapshot_id")
            if not str(ev.get("before_fingerprint") or ""):
                missing.append("before_fingerprint")
            if not str(ev.get("after_fingerprint") or ""):
                missing.append("after_fingerprint")
            receipt = ev.get("confirmation_receipt")
            if not isinstance(receipt, dict):
                missing.append("confirmation_receipt")
            else:
                if str(receipt.get("confirmed_by") or "") != confirmer:
                    missing.append("confirmation_receipt.confirmed_by")
                if frozen_batch and str(receipt.get("batch_id") or "") != frozen_batch:
                    missing.append("confirmation_receipt.batch_id")
                if str(receipt.get("evidence_hash") or "") != reconcile_evidence_hash(ev):
                    missing.append("confirmation_receipt.evidence_hash")
                if float(receipt.get("expires_at") or 0) < time.time():
                    missing.append("confirmation_receipt.expired")
            if missing:
                return {
                    "ok": False, "code": "RECONCILE_EVIDENCE_INCOMPLETE",
                    "error": "对账证据不完整或与冻结记录不符，冻结保留；缺失/不符："
                             + ", ".join(missing),
                    "pcb_uuid": uuid, "missing": missing,
                }
            if self._snapshot_getter is not None:
                snap = self._snapshot_getter(snap_id)
                if snap is None:
                    return {
                        "ok": False,
                        "code": "RECONCILE_REJECTED",
                        "error": f"对账快照不存在（snapshot_id={snap_id}），请重新抓取快照",
                        "pcb_uuid": uuid,
                    }
                if float(getattr(snap, "created_at", 0.0) or 0.0) < float(frozen["at"]):
                    return {
                        "ok": False,
                        "code": "RECONCILE_REJECTED",
                        "error": "对账快照早于冻结时间，请重新抓取快照后再对账",
                        "pcb_uuid": uuid,
                    }
                snap_uuid = str(getattr(snap, "active_pcb_uuid", "") or "")
                if snap_uuid and snap_uuid != uuid:
                    return {
                        "ok": False, "code": "RECONCILE_EVIDENCE_INCOMPLETE",
                        "error": "对账快照属于另一块板（pcb_uuid 不符），冻结保留",
                        "pcb_uuid": uuid, "missing": ["snapshot_board_identity"],
                    }
                snap_hash = str(getattr(snap, "content_hash", "") or "")
                if snap_hash and str(ev.get("after_fingerprint") or "") != snap_hash:
                    return {
                        "ok": False, "code": "RECONCILE_EVIDENCE_INCOMPLETE",
                        "error": "after_fingerprint 与对账快照内容哈希不符，冻结保留",
                        "pcb_uuid": uuid, "missing": ["after_fingerprint_mismatch"],
                    }
            batch_id = str(frozen.get("batch_id") or "")
            self._state["frozen"].pop(uuid, None)
            record = {
                "pcb_uuid": uuid,
                "batch_id": batch_id,
                "snapshot_id": snap_id,
                "state": state,
                "confirmed_by": confirmer,
                "note": str(note or ""),
                "evidence_hash": reconcile_evidence_hash(ev),
                "at": time.time(),
            }
            self._state["reconciliations"].append(record)
            self._save_locked()
            return {
                "ok": True,
                "pcb_uuid": uuid,
                "batch_id": batch_id,
                "snapshot_id": snap_id,
                "state": state,
                "reconciliation": copy.deepcopy(record),
            }

    # ---- batch registry --------------------------------------------------
    def _evict_locked(self) -> None:
        frozen_batches = {
            str(rec.get("batch_id") or "")
            for rec in self._state["frozen"].values()
            if rec.get("batch_id")
        }
        while len(self._state["order"]) > MAX_BATCHES:
            victim = next(
                (bid for bid in self._state["order"] if bid not in frozen_batches),
                None,
            )
            if victim is None:
                break
            self._state["order"].remove(victim)
            self._state["batches"].pop(victim, None)

    def register_batch(
        self,
        batch_id: str,
        pcb_uuid: str,
        payload_hash: str,
        project_id: str | None = None,
        snapshot_id: str | None = None,
    ) -> dict[str, Any]:
        """Register a batch idempotency key before apply (R2-12). Re-registering
        keeps any already-recorded result/state."""
        bid = (batch_id or "").strip()
        if not bid:
            raise ValueError("register_batch 需要 batch_id")
        with self._lock:
            entry = self._state["batches"].get(bid)
            if entry is None:
                entry = {
                    "pcb_uuid": (pcb_uuid or "").strip(),
                    "project_id": project_id,
                    "payload_hash": str(payload_hash or ""),
                    "state": None,
                    "result": None,
                    "snapshot_id": snapshot_id,
                    "at": time.time(),
                }
                self._state["batches"][bid] = entry
                self._state["order"].append(bid)
            else:
                entry["pcb_uuid"] = (pcb_uuid or "").strip() or entry.get("pcb_uuid", "")
                entry["payload_hash"] = str(payload_hash or "") or entry.get("payload_hash", "")
                if project_id is not None:
                    entry["project_id"] = project_id
                if snapshot_id is not None:
                    entry["snapshot_id"] = snapshot_id
            self._evict_locked()
            self._save_locked()
            return copy.deepcopy(entry)

    def record_batch(
        self,
        batch_id: str,
        pcb_uuid: str,
        payload_hash: str,
        state: str,
        result: dict[str, Any] | None,
        project_id: str | None = None,
        snapshot_id: str | None = None,
    ) -> dict[str, Any]:
        """Record an apply outcome (deep copy of ``result``). FIFO cap 512,
        never evicting a batch referenced by a frozen record."""
        bid = (batch_id or "").strip()
        if not bid:
            raise ValueError("record_batch 需要 batch_id")
        with self._lock:
            entry = self._state["batches"].get(bid)
            if entry is None:
                entry = {
                    "pcb_uuid": (pcb_uuid or "").strip(),
                    "project_id": project_id,
                    "payload_hash": str(payload_hash or ""),
                    "state": state,
                    "result": copy.deepcopy(result) if result is not None else None,
                    "snapshot_id": snapshot_id,
                    "at": time.time(),
                }
                self._state["batches"][bid] = entry
                self._state["order"].append(bid)
            else:
                entry["pcb_uuid"] = (pcb_uuid or "").strip() or entry.get("pcb_uuid", "")
                entry["payload_hash"] = str(payload_hash or "") or entry.get("payload_hash", "")
                entry["state"] = state
                entry["result"] = copy.deepcopy(result) if result is not None else None
                if project_id is not None:
                    entry["project_id"] = project_id
                if snapshot_id is not None:
                    entry["snapshot_id"] = snapshot_id
            self._evict_locked()
            self._save_locked()
            return copy.deepcopy(entry)

    def get_batch(self, batch_id: str) -> dict[str, Any] | None:
        with self._lock:
            entry = self._state["batches"].get((batch_id or "").strip())
        return copy.deepcopy(entry) if entry is not None else None
