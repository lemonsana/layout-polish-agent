"""Live Canvas link mailbox (Studio Phase 2).

Stdlib only. Persists to ``live_link.json`` under the same base dir as
``LiveStateStore`` (next to the live snapshots). The Studio front-end
pushes a snapshot link here; the JLCEDA extension (live side) polls for
queued apply/locate requests and reports results back through the same
mailbox, so Studio and the canvas stay linked without a second bridge.

- ``pushes``: one record per ``snapshot_id`` (cap 20, oldest evicted).
- ``requests``: one record per ``request_id`` (cap 128; oldest ``done``
  evicted first, never evict a ``delivered`` request awaiting its result).

Writes are atomic (tmp file + ``os.replace``) under a ``threading.Lock``.
A corrupt on-disk file is backed up to ``live_link.json.corrupt-<ts>``
and rebuilt empty instead of crashing the Bridge. All accessors return
deep copies, mirroring :class:`LiveStateStore`.
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

LIVE_LINK_FILENAME = "live_link.json"
LIVE_LINK_VERSION = 1
MAX_PUSHES = 20
MAX_REQUESTS = 128
MAX_NON_DONE_PER_PCB = 32
CLAIM_TIMEOUT_S = 120.0
REQUEST_TTL_S = 600.0


def _empty_state() -> dict[str, Any]:
    return {
        "version": LIVE_LINK_VERSION,
        # Monotonic mailbox event version, persisted so a restart does
        # not reset it to 0 and strand clients polling with a larger
        # ``since`` (stage5 L3). Absent in pre-fix state files -> 0.
        "event_version": 0,
        "pushes": {},
        "push_order": [],
        "requests": {},
        "request_order": [],
    }


class LiveLinkStore:
    """Thread-safe persistent store for the Live Canvas link mailbox."""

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
        self._path = self.base_dir / LIVE_LINK_FILENAME
        # Optional snapshot resolver (LiveSnapshotManager.get). When
        # present, register_push() validates that the snapshot exists and
        # its active_pcb_uuid matches the push's pcb_uuid.
        self._snapshot_getter = snapshot_getter
        self._lock = threading.Lock()
        self._cv = threading.Condition(self._lock)
        self._state = self._load()
        try:
            self._version = max(0, int(self._state.get("event_version") or 0))
        except (TypeError, ValueError):
            self._version = 0

    def _bump_locked(self) -> None:
        """Advance the event version, persist it, wake all waiters.

        Persisting inside the bump (not just in the preceding save)
        keeps the on-disk ``event_version`` equal to the in-memory one,
        so a restart resumes monotonicity instead of resetting to 0
        (stage5 L3). The save happens while the lock is held and
        waiters need the same lock to return, so a woken waiter still
        only ever reads already-persisted state.
        """
        self._version += 1
        self._state["event_version"] = self._version
        self._save_locked()
        self._cv.notify_all()

    def version(self) -> int:
        with self._lock:
            return self._version

    def wait_for_change(self, after_version: int, timeout_s: float = 15.0) -> int:
        """Block until the mailbox version advances past `after_version` or timeout.

        ``after_version`` greater than the current version means the
        caller is synced to a previous incarnation of the store
        (restart with a pre-fix state file): return the current
        version immediately so the caller resyncs, instead of sleeping
        until enough new bumps overtake its stale version (stage5 L3).
        """
        deadline = time.monotonic() + max(0.05, float(timeout_s))
        with self._cv:
            if after_version > self._version:
                return self._version
            while self._version <= after_version:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    break
                self._cv.wait(timeout=remaining)
            return self._version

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
            or data.get("version") != LIVE_LINK_VERSION
            or not isinstance(data.get("pushes"), dict)
            or not isinstance(data.get("push_order"), list)
            or not isinstance(data.get("requests"), dict)
            or not isinstance(data.get("request_order"), list)
        ):
            self._backup_corrupt()
            return _empty_state()
        return data

    def _backup_corrupt(self) -> None:
        try:
            stamp = int(time.time())
            target = self._path.with_name(f"{LIVE_LINK_FILENAME}.corrupt-{stamp}")
            n = 0
            while target.exists():
                n += 1
                target = self._path.with_name(f"{LIVE_LINK_FILENAME}.corrupt-{stamp}-{n}")
            os.replace(self._path, target)
        except OSError:
            pass

    def _save_locked(self) -> None:
        self._state["event_version"] = self._version
        self.base_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.base_dir / f"{LIVE_LINK_FILENAME}.tmp-{os.getpid()}"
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

    # ---- pushes ----------------------------------------------------------
    def register_push(
        self,
        snapshot_id: str | dict[str, Any] | None = None,
        pcb_uuid: str | None = None,
        project_name: str | None = None,
        pcb_title: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Record (or refresh) a snapshot push. Re-push of the same
        ``snapshot_id`` dedupes: the record is refreshed in place and
        stays a single entry."""
        if isinstance(snapshot_id, dict):
            payload = dict(snapshot_id)
            snapshot_id = str(payload.get("snapshot_id") or "")
            pcb_uuid = pcb_uuid if pcb_uuid is not None else payload.get("pcb_uuid")
            project_name = project_name if project_name is not None else payload.get("project_name")
            pcb_title = pcb_title if pcb_title is not None else payload.get("pcb_title")
        sid = str(snapshot_id or "").strip()
        if not sid:
            raise ValueError("live link push 需要 snapshot_id")
        uuid = str(pcb_uuid or "").strip()
        if not uuid:
            raise ValueError("live link push 需要 pcb_uuid")
        if self._snapshot_getter is not None:
            snap = self._snapshot_getter(sid)
            if snap is None:
                raise ValueError(f"live link 快照不存在（snapshot_id={sid}），请重新抓取快照")
            active = str(getattr(snap, "active_pcb_uuid", "") or "")
            if active and active != uuid:
                raise ValueError(
                    f"live link 快照 PCB 不匹配（snapshot active_pcb_uuid={active}，push pcb_uuid={uuid}）"
                )
            if project_name is None:
                project_name = getattr(snap, "project_name", None)
            if pcb_title is None:
                pcb_title = getattr(snap, "active_pcb_title", None)
        with self._lock:
            already_exists = sid in self._state["pushes"]
            rec: dict[str, Any] = {
                "push_id": sid,
                "snapshot_id": sid,
                "project_ref": f"live:{sid}",
                "pcb_uuid": uuid,
                "project_name": str(project_name or ""),
                "pcb_title": str(pcb_title or ""),
                "pushed_at": time.time(),
                # True when this snapshot was already pushed before:
                # the push is refreshed in place, no new row appears.
                "already_exists": already_exists,
            }
            if sid not in self._state["pushes"]:
                self._state["push_order"].append(sid)
            self._state["pushes"][sid] = rec
            while len(self._state["push_order"]) > MAX_PUSHES:
                victim = self._state["push_order"].pop(0)
                self._state["pushes"].pop(victim, None)
            self._save_locked()
            self._bump_locked()
            return copy.deepcopy(rec)

    def list_pushes(self) -> list[dict[str, Any]]:
        """Pushes, newest first."""
        with self._lock:
            items = [
                copy.deepcopy(self._state["pushes"][sid])
                for sid in reversed(self._state["push_order"])
                if sid in self._state["pushes"]
            ]
        return items

    def remove_push(self, snapshot_id: str) -> bool:
        """Drop the push record for a snapshot (e.g. when the snapshot
        is deleted). Returns False when no such push existed."""
        sid = (snapshot_id or "").strip()
        if sid.startswith("live:"):
            sid = sid[len("live:"):]
        with self._lock:
            if sid not in self._state["pushes"]:
                return False
            self._state["pushes"].pop(sid, None)
            if sid in self._state["push_order"]:
                self._state["push_order"].remove(sid)
            self._save_locked()
            self._bump_locked()
            return True

    def void_requests_for_snapshot(self, snapshot_id: str) -> int:
        """Cancel every not-yet-done request for a snapshot (queued or
        already delivered to a poller but unanswered): they are marked
        ``void`` and the poller never claims them again, so a deleted
        snapshot can never execute later. Done requests are history
        and are left untouched. Returns the voided count."""
        sid = (snapshot_id or "").strip()
        if sid.startswith("live:"):
            sid = sid[len("live:"):]
        voided = 0
        with self._lock:
            for rec in self._state["requests"].values():
                if str(rec.get("snapshot_id") or "") == sid and rec.get("status") in (
                    "queued",
                    "delivered",
                ):
                    rec["status"] = "void"
                    voided += 1
            if voided:
                self._save_locked()
                self._bump_locked()
        return voided

    # ---- requests --------------------------------------------------------
    def _evict_locked(self) -> None:
        """Enforce the 128-request cap: evict the oldest ``done`` request
        first; never evict a ``delivered`` request awaiting its result.
        If nothing evictable exists (all queued/delivered), the cap is
        allowed to overflow rather than drop an in-flight request."""
        while len(self._state["request_order"]) > MAX_REQUESTS:
            victim = next(
                (
                    rid
                    for rid in self._state["request_order"]
                    if self._state["requests"].get(rid, {}).get("status") == "done"
                ),
                None,
            )
            if victim is None:
                victim = next(
                    (
                        rid
                        for rid in self._state["request_order"]
                        if self._state["requests"].get(rid, {}).get("status") == "void"
                    ),
                    None,
                )
            if victim is None:
                victim = next(
                    (
                        rid
                        for rid in self._state["request_order"]
                        if self._state["requests"].get(rid, {}).get("status") == "queued"
                    ),
                    None,
                )
            if victim is None:
                break
            self._state["request_order"].remove(victim)
            self._state["requests"].pop(victim, None)

    def submit_request(
        self,
        request_id: str | dict[str, Any] | None = None,
        kind: str | None = None,
        pcb_uuid: str | None = None,
        snapshot_id: str | None = None,
        canvas_ops: dict[str, Any] | None = None,
        canvas_ops_batches: list[dict[str, Any]] | None = None,
        x: float | None = None,
        y: float | None = None,
        command: str | None = None,
        note: str | None = None,
        confirmed_by: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Queue a request. Idempotent on ``request_id``: re-submitting an
        existing id returns the stored request unchanged (no duplicate,
        no status reset)."""
        if isinstance(request_id, dict):
            payload = dict(request_id)
            request_id = str(payload.get("request_id") or "")
            kind = kind if kind is not None else payload.get("kind")
            pcb_uuid = pcb_uuid if pcb_uuid is not None else payload.get("pcb_uuid")
            snapshot_id = snapshot_id if snapshot_id is not None else payload.get("snapshot_id")
            canvas_ops = canvas_ops if canvas_ops is not None else payload.get("canvas_ops")
            canvas_ops_batches = (
                canvas_ops_batches if canvas_ops_batches is not None else payload.get("canvas_ops_batches")
            )
            x = x if x is not None else payload.get("x")
            y = y if y is not None else payload.get("y")
            command = command if command is not None else payload.get("command")
            note = note if note is not None else payload.get("note")
            confirmed_by = confirmed_by if confirmed_by is not None else payload.get("confirmed_by")
        rid = str(request_id or "").strip()
        if not rid:
            raise ValueError("live link 请求需要 request_id")
        with self._lock:
            existing = self._state["requests"].get(rid)
            if existing is not None:
                return copy.deepcopy(existing)
            # P1-11 / stage5 L2: one applying batch per board, checked
            # atomically under the store lock at submit time. A second
            # apply submitted while one is already delivered (claimed
            # and presumably executing) is refused outright -- queueing
            # it let a later poll claim it while the first was still
            # delivered, so two batches executed concurrently. A merely
            # queued apply does not block submission (it queues behind,
            # and _poll_filtered claims at most one); a delivered apply
            # past CLAIM_TIMEOUT_S is presumed abandoned and also does
            # not block (the poll guard still prevents double-claim).
            if str(kind or "apply") == "apply":
                applying = self._applying_locked(
                    str(pcb_uuid or "").strip(), time.time())
                if applying is not None:
                    raise ValueError(
                        "该板已有正在执行的 apply 批次"
                        f"（request {applying.get('request_id')}），"
                        "请等待画布回执后再提交新的 apply"
                    )
            rec: dict[str, Any] = {
                "request_id": rid,
                "kind": str(kind or "apply"),
                "pcb_uuid": str(pcb_uuid or "").strip(),
                "snapshot_id": str(snapshot_id or "").strip(),
                "canvas_ops": copy.deepcopy(canvas_ops) if isinstance(canvas_ops, dict) else None,
                "canvas_ops_batches": (
                    copy.deepcopy(canvas_ops_batches)
                    if isinstance(canvas_ops_batches, list)
                    else None
                ),
                "x": x,
                "y": y,
                "command": str(command or ""),
                "note": str(note or ""),
                "confirmed_by": str(confirmed_by or "").strip(),
                "status": "queued",
                "queued_at": time.time(),
                "expires_at": time.time() + REQUEST_TTL_S,
                "delivered_at": None,
                "result": None,
            }
            self._state["requests"][rid] = rec
            self._state["request_order"].append(rid)
            self._evict_locked()
            self._save_locked()
            self._bump_locked()
            return copy.deepcopy(rec)

    def _applying_locked(self, uuid: str, now: float) -> dict[str, Any] | None:
        """The delivered, unexpired, not-claim-timed-out apply for a
        board (the batch actually executing), or None. Caller holds
        ``self._lock``."""
        for rec in self._state["requests"].values():
            if (rec.get("pcb_uuid") != uuid or rec.get("kind") != "apply"
                    or rec.get("status") != "delivered"):
                continue
            expires_at = rec.get("expires_at")
            if isinstance(expires_at, (int, float)) and now > float(expires_at):
                continue
            delivered_at = rec.get("delivered_at")
            if (isinstance(delivered_at, (int, float))
                    and now - float(delivered_at) > CLAIM_TIMEOUT_S):
                continue  # claimer presumed dead; reclaimable, not applying
            return rec
        return None

    def active_apply(self, pcb_uuid: str) -> dict[str, Any] | None:
        """The one applying batch for a board, if any (P1-11)."""
        uuid = (pcb_uuid or "").strip()
        with self._lock:
            for rec in self._state["requests"].values():
                if (rec.get("pcb_uuid") == uuid
                        and rec.get("kind") == "apply"
                        and rec.get("status") in ("queued", "delivered")):
                    return copy.deepcopy(rec)
            return None

    def void_request(self, request_id: str, reason: str = "") -> bool:
        """Void one not-yet-done request so a poller can never claim it."""
        rid = (request_id or "").strip()
        with self._lock:
            rec = self._state["requests"].get(rid)
            if rec is None or rec.get("status") == "done":
                return False
            rec["status"] = "void"
            rec["void_reason"] = str(reason or "voided")
            self._save_locked()
            self._bump_locked()
            return True

    def count_non_done(self, pcb_uuid: str) -> int:
        """Number of requests for ``pcb_uuid`` not yet ``done``.
        Voided requests (their snapshot was deleted) never count:
        they can no longer execute, so they must not block new
        submissions at the per-PCB cap."""
        uuid = (pcb_uuid or "").strip()
        with self._lock:
            return sum(
                1
                for rec in self._state["requests"].values()
                if rec.get("pcb_uuid") == uuid and rec.get("status") not in ("done", "void")
            )

    def _poll_filtered(self, pcb_uuid: str, *, only_kinds: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
        uuid = (pcb_uuid or "").strip()
        now = time.time()
        claimed: list[dict[str, Any]] = []
        voided_expired = 0
        apply_claimed = False  # P1-11: one applying batch per board
        with self._lock:
            # Stage5 L2 defence in depth: an apply already delivered
            # (fresh or claim-timed-out/reclaimable) blocks claiming any
            # *other* apply this poll, whatever the queue order. Submit
            # already refuses new applies while one is applying; this
            # covers pairs queued before that guard / restored from disk.
            delivered_apply_id: str | None = None
            for rec in self._state["requests"].values():
                if (rec.get("pcb_uuid") == uuid and rec.get("kind") == "apply"
                        and rec.get("status") == "delivered"):
                    expires_at = rec.get("expires_at")
                    if isinstance(expires_at, (int, float)) and now > float(expires_at):
                        continue
                    delivered_apply_id = str(rec.get("request_id") or "")
                    break
            for rid in list(self._state["request_order"]):
                rec = self._state["requests"].get(rid)
                if rec is None or rec.get("pcb_uuid") != uuid:
                    continue
                status = rec.get("status")
                expires_at = rec.get("expires_at")
                if status in ("queued", "delivered") and isinstance(expires_at, (int, float)) and now > float(expires_at):
                    rec["status"] = "void"
                    rec["void_reason"] = "expired"
                    voided_expired += 1
                    continue
                if only_kinds is not None and rec.get("kind") not in only_kinds:
                    continue
                if rec.get("kind") == "apply" and (
                        apply_claimed
                        or (delivered_apply_id is not None and rid != delivered_apply_id)):
                    continue  # queued behind the applying batch
                if status == "queued":
                    rec["status"] = "delivered"
                    rec["delivered_at"] = now
                    claimed.append(copy.deepcopy(rec))
                    if rec.get("kind") == "apply":
                        apply_claimed = True
                elif status == "delivered":
                    delivered_at = rec.get("delivered_at")
                    if isinstance(delivered_at, (int, float)) and now - float(delivered_at) > CLAIM_TIMEOUT_S:
                        rec["delivered_at"] = now
                        claimed.append(copy.deepcopy(rec))
                        if rec.get("kind") == "apply":
                            apply_claimed = True
            if claimed or voided_expired:
                # Stage5 L1/L4: a claim (queued->delivered) and an
                # expiry void are state changes like any other: persist
                # them (an unpersisted void resurrects as queued after
                # restart) and bump the version so SSE/long-poll
                # waiters wake now instead of at the next unrelated
                # bump or the 15s heartbeat.
                self._save_locked()
                self._bump_locked()
        return claimed

    def poll_requests(self, pcb_uuid: str) -> list[dict[str, Any]]:
        """Claim work for one board: queued requests plus delivered ones
        whose ``delivered_at`` is older than ``CLAIM_TIMEOUT_S`` (the
        previous claimer is presumed dead). Returned requests are marked
        ``delivered`` with ``delivered_at=now``."""
        return self._poll_filtered(pcb_uuid, only_kinds=None)

    def poll_reconcile_requests(self, pcb_uuid: str) -> list[dict[str, Any]]:
        """Claim only ``reconcile`` requests while a board is frozen."""
        return self._poll_filtered(pcb_uuid, only_kinds=("reconcile",))

    def record_result(self, request_id: str, result: dict[str, Any] | None) -> dict[str, Any] | None:
        """Record a request's result and mark it ``done``. Idempotent: a
        second call returns the stored result unchanged. Returns ``None``
        when the request does not exist or was voided (its snapshot was
        deleted: the result must not resurrect it)."""
        rid = (request_id or "").strip()
        with self._lock:
            rec = self._state["requests"].get(rid)
            if rec is None:
                return None
            if rec.get("status") == "void":
                return None
            if rec.get("status") == "done":
                return copy.deepcopy(rec.get("result"))
            rec["result"] = copy.deepcopy(result) if result is not None else None
            rec["status"] = "done"
            self._save_locked()
            self._bump_locked()
            return copy.deepcopy(rec.get("result"))

    def get_result(self, request_id: str) -> dict[str, Any] | None:
        """Stored result for a request, or ``None`` when unknown / not done."""
        rid = (request_id or "").strip()
        with self._lock:
            rec = self._state["requests"].get(rid)
        if rec is None:
            return None
        return copy.deepcopy(rec.get("result"))

    def get_request(self, request_id: str) -> dict[str, Any] | None:
        """Stored request record, or ``None`` when unknown."""
        rid = (request_id or "").strip()
        with self._lock:
            rec = self._state["requests"].get(rid)
        return copy.deepcopy(rec) if rec is not None else None
