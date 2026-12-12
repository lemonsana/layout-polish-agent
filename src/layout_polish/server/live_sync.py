"""Thread-safe in-memory session registry & READ-ONLY command queue for
Studio <-> `.eext` Live Sync.

Security model (Stage 3 hardening; the branch original queued
``apply_canvas_ops`` with no token/confirmation and must never return):

- This queue carries ONLY read-only commands: ``navigate`` (canvas
  viewport jump) and ``capture_snapshot`` (re-push current canvas).
  ``apply_canvas_ops`` -- and any other write kind -- is refused here
  with an explicit error, even if a caller asks for it directly.
- Canvas writes go exclusively through the existing Live Canvas
  mailbox (``POST /api/live/link/apply``): preview-registered batch +
  payload hash + execution token + freeze check + audit log, then the
  plugin-side human confirmation dialog.  ``POST /api/live/sync/apply``
  is a thin delegate to that mailbox path; it never enqueues a write
  on this queue.  There is no bypass channel.
- Sessions are in-memory with TTLs; nothing here persists or writes
  to disk.  All endpoints sit behind the bridge session token.
"""

from __future__ import annotations

import copy
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any

DEFAULT_SESSION_TTL_S = 45.0
DEFAULT_COMMAND_TTL_S = 180.0
MAX_POLL_WAIT_MS = 25_000
MAX_RETAINED_COMMANDS = 200
MAX_RETAINED_SESSIONS = 64

ALLOWED_COMMAND_KINDS = frozenset({"navigate", "capture_snapshot"})
# Write kinds are named explicitly so refusal errors are unambiguous.
WRITE_COMMAND_KINDS = frozenset({"apply_canvas_ops", "apply", "write", "modify"})


@dataclass
class LiveSyncSession:
    session_id: str
    document_uuid: str = ""
    project_id: str = ""
    title: str = ""
    pcb_title: str = ""
    client_version: str = ""
    capabilities: dict[str, Any] = field(default_factory=dict)
    connected_at: float = field(default_factory=time.time)
    last_seen_at: float = field(default_factory=time.time)
    last_push_at: float | None = None
    snapshot_count: int = 0
    last_result: dict[str, Any] | None = None

    def to_dict(self, *, now: float | None = None, ttl_s: float = DEFAULT_SESSION_TTL_S) -> dict[str, Any]:
        ts = now if now is not None else time.time()
        age_s = max(0.0, ts - self.last_seen_at)
        connected = age_s <= ttl_s
        return {
            "session_id": self.session_id,
            "document_uuid": self.document_uuid,
            "project_id": self.project_id,
            "title": self.title or self.pcb_title or self.session_id,
            "pcb_title": self.pcb_title or self.title,
            "client_version": self.client_version,
            "capabilities": copy.deepcopy(self.capabilities),
            "connected": connected,
            "age_seconds": round(age_s, 2),
            "connected_at": self.connected_at,
            "last_seen_at": self.last_seen_at,
            "last_push_at": self.last_push_at,
            "snapshot_count": self.snapshot_count,
            "last_result": copy.deepcopy(self.last_result),
        }


@dataclass
class LiveSyncCommand:
    command_id: str
    session_id: str
    kind: str  # "navigate" | "capture_snapshot" (read-only only)
    payload: dict[str, Any]
    created_at: float = field(default_factory=time.time)
    status: str = "pending"  # "pending" | "dispatched" | "succeeded" | "failed" | "expired"
    dispatched_at: float | None = None
    completed_at: float | None = None
    result: dict[str, Any] | None = None
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "command_id": self.command_id,
            "session_id": self.session_id,
            "kind": self.kind,
            "payload": copy.deepcopy(self.payload),
            "created_at": self.created_at,
            "status": self.status,
            "dispatched_at": self.dispatched_at,
            "completed_at": self.completed_at,
            "result": copy.deepcopy(self.result),
            "error": self.error,
        }


class LiveSyncManager:
    """Thread-safe coordinator between browser Studio and JLCEDA `.eext` extension."""

    def __init__(
        self,
        *,
        session_ttl_s: float = DEFAULT_SESSION_TTL_S,
        command_ttl_s: float = DEFAULT_COMMAND_TTL_S,
    ) -> None:
        self.session_ttl_s = max(5.0, float(session_ttl_s))
        self.command_ttl_s = max(10.0, float(command_ttl_s))
        self._cond = threading.Condition(threading.RLock())
        self._sessions: dict[str, LiveSyncSession] = {}
        self._queues: dict[str, deque[str]] = {}
        self._commands: dict[str, LiveSyncCommand] = {}
        self._command_order: deque[str] = deque()

    def _upsert_session_locked(
        self,
        session_id: str,
        *,
        now: float,
        meta: dict[str, Any] | None = None,
    ) -> LiveSyncSession:
        sid = session_id.strip()
        if not sid:
            raise ValueError("session_id 不能为空")
        sess = self._sessions.get(sid)
        if sess is None:
            sess = LiveSyncSession(session_id=sid, connected_at=now, last_seen_at=now)
            self._sessions[sid] = sess
            self._queues.setdefault(sid, deque())
        else:
            sess.last_seen_at = now

        if meta:
            if meta.get("document_uuid"):
                sess.document_uuid = str(meta["document_uuid"])
            if meta.get("project_id"):
                sess.project_id = str(meta["project_id"])
            if meta.get("title"):
                sess.title = str(meta["title"])
            if meta.get("pcb_title"):
                sess.pcb_title = str(meta["pcb_title"])
            if meta.get("client_version"):
                sess.client_version = str(meta["client_version"])
            caps = meta.get("capabilities")
            if isinstance(caps, dict):
                sess.capabilities.update(caps)

        # Bound session count by pruning oldest stale sessions
        if len(self._sessions) > MAX_RETAINED_SESSIONS:
            stale_ids = sorted(
                (k for k in self._sessions if k != sid),
                key=lambda k: self._sessions[k].last_seen_at,
            )
            while len(self._sessions) > MAX_RETAINED_SESSIONS and stale_ids:
                victim = stale_ids.pop(0)
                self._sessions.pop(victim, None)
                self._queues.pop(victim, None)
        return sess

    def _prune_expired_locked(self, now: float) -> None:
        for cid, cmd in list(self._commands.items()):
            if cmd.status in ("pending", "dispatched") and (now - cmd.created_at) > self.command_ttl_s:
                cmd.status = "expired"
                cmd.completed_at = now
                cmd.error = cmd.error or "远程指令超时未完成"
        while len(self._command_order) > MAX_RETAINED_COMMANDS:
            old_cid = self._command_order.popleft()
            old_cmd = self._commands.get(old_cid)
            if old_cmd is not None and old_cmd.status in ("succeeded", "failed", "expired"):
                self._commands.pop(old_cid, None)

    def register_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Register or heartbeat a JLCEDA `.eext` live session."""
        raw_sid = str(payload.get("session_id") or payload.get("document_uuid") or payload.get("title") or "").strip()
        if not raw_sid:
            raw_sid = f"eext-{uuid.uuid4().hex[:12]}"
        now = time.time()
        with self._cond:
            sess = self._upsert_session_locked(raw_sid, now=now, meta=payload)
            return {
                "ok": True,
                "session": sess.to_dict(now=now, ttl_s=self.session_ttl_s),
            }

    def record_pushed_snapshot(
        self,
        *,
        session_id: str | None,
        project_id: str,
        title: str,
        document_uuid: str = "",
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Link a newly ingested LiveSnapshot back to an `.eext` session."""
        sid = (session_id or document_uuid or project_id).strip()
        now = time.time()
        combined_meta = dict(meta or {})
        combined_meta["project_id"] = project_id
        combined_meta["title"] = title
        combined_meta["pcb_title"] = title
        if document_uuid:
            combined_meta["document_uuid"] = document_uuid
        with self._cond:
            sess = self._upsert_session_locked(sid, now=now, meta=combined_meta)
            sess.last_push_at = now
            sess.snapshot_count += 1
            return sess.to_dict(now=now, ttl_s=self.session_ttl_s)

    def resolve_session_id(self, requested_session_id: str | None = None) -> str:
        """Resolve explicit `session_id` or return the most recently active connected session."""
        with self._cond:
            now = time.time()
            if requested_session_id and requested_session_id.strip():
                sid = requested_session_id.strip()
                if sid not in self._sessions:
                    raise ValueError(f"未找到在线画布会话：{sid}")
                return sid
            if not self._sessions:
                raise ValueError("当前没有已连接的嘉立创在线画布扩展（请先在 JLCEDA 中启用或推送画布）")
            active = [s for s in self._sessions.values() if (now - s.last_seen_at) <= self.session_ttl_s]
            pool = active if active else list(self._sessions.values())
            best = max(pool, key=lambda s: s.last_seen_at)
            if (now - best.last_seen_at) > self.session_ttl_s:
                raise ValueError(f"在线画布会话 {best.title or best.session_id} 已离线，请重新在 JLCEDA 触发一次推送或刷新连接")
            return best.session_id

    def get_status(self, *, session_id: str | None = None) -> dict[str, Any]:
        """Return all registered `.eext` sessions + active session summary + pending command counts."""
        now = time.time()
        with self._cond:
            self._prune_expired_locked(now)
            sessions = [
                s.to_dict(now=now, ttl_s=self.session_ttl_s)
                for s in sorted(self._sessions.values(), key=lambda item: item.last_seen_at, reverse=True)
            ]
            active_session = None
            if session_id and session_id.strip() in self._sessions:
                active_session = self._sessions[session_id.strip()].to_dict(now=now, ttl_s=self.session_ttl_s)
            elif sessions:
                connected_first = [s for s in sessions if s["connected"]]
                active_session = connected_first[0] if connected_first else sessions[0]

            recent_commands = [
                self._commands[cid].to_dict()
                for cid in list(self._command_order)[-15:]
                if cid in self._commands
            ]
            pending_count = sum(1 for c in self._commands.values() if c.status in ("pending", "dispatched"))
            return {
                "ok": True,
                "write_policy": "read-only queue; canvas writes only via mailbox + execution token",
                "allowed_command_kinds": sorted(ALLOWED_COMMAND_KINDS),
                "connected": bool(active_session and active_session.get("connected")),
                "active_session": active_session,
                "sessions": sessions,
                "pending_commands": pending_count,
                "recent_commands": list(reversed(recent_commands)),
            }

    def enqueue_command(
        self,
        *,
        kind: str,
        payload: dict[str, Any],
        session_id: str | None = None,
    ) -> LiveSyncCommand:
        """Enqueue a READ-ONLY remote command for the target session.

        Write commands are refused unconditionally: canvas writes must
        go through the mailbox + execution-token path
        (``POST /api/live/link/apply``), never this queue.
        """
        if kind in WRITE_COMMAND_KINDS:
            raise ValueError(
                f"WRITE_COMMAND_REFUSED: Live Sync 队列只承载只读指令，{kind} 写指令被拒绝；"
                "画布写回必须走 mailbox + 执行令牌（POST /api/live/link/apply）"
            )
        if kind not in ALLOWED_COMMAND_KINDS:
            raise ValueError(f"不支持的远程指令类型：{kind}（仅 navigate / capture_snapshot）")
        now = time.time()
        with self._cond:
            self._prune_expired_locked(now)
            sid = self.resolve_session_id(session_id)
            cid = f"cmd_{uuid.uuid4().hex[:14]}"
            cmd = LiveSyncCommand(
                command_id=cid,
                session_id=sid,
                kind=kind,
                payload=copy.deepcopy(payload),
                created_at=now,
            )
            self._commands[cid] = cmd
            self._command_order.append(cid)
            self._queues.setdefault(sid, deque()).append(cid)
            self._cond.notify_all()
            return copy.deepcopy(cmd)

    def poll_commands(
        self,
        session_id: str,
        *,
        wait_ms: int = 0,
        max_items: int = 8,
        session_meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Poll pending remote commands for `session_id` (optionally long-polling up to `MAX_POLL_WAIT_MS`)."""
        wait_clamped_ms = max(0, min(MAX_POLL_WAIT_MS, int(wait_ms)))
        limit = max(1, min(32, int(max_items)))
        deadline = time.monotonic() + (wait_clamped_ms / 1000.0)

        with self._cond:
            now = time.time()
            self._prune_expired_locked(now)
            sess = self._upsert_session_locked(session_id, now=now, meta=session_meta)
            q = self._queues.setdefault(sess.session_id, deque())

            def _pop_ready() -> list[dict[str, Any]]:
                items: list[dict[str, Any]] = []
                while q and len(items) < limit:
                    cid = q.popleft()
                    cmd = self._commands.get(cid)
                    if cmd is None or cmd.status != "pending":
                        continue
                    cmd.status = "dispatched"
                    cmd.dispatched_at = time.time()
                    items.append(cmd.to_dict())
                return items

            ready = _pop_ready()
            while not ready:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=remaining)
                now = time.time()
                self._prune_expired_locked(now)
                sess.last_seen_at = now
                ready = _pop_ready()

            return {
                "ok": True,
                "session_id": sess.session_id,
                "commands": ready,
                "server_time": time.time(),
            }

    def submit_result(
        self,
        *,
        command_id: str,
        ok: bool,
        result: dict[str, Any] | None = None,
        error: str = "",
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Record `.eext` completion status & optional re-captured snapshot for `command_id`."""
        now = time.time()
        with self._cond:
            cmd = self._commands.get(command_id)
            if cmd is None:
                raise ValueError(f"未找到指令：{command_id}")
            if session_id and cmd.session_id != session_id:
                raise ValueError("session_id 与指令所属会话不匹配")
            cmd.status = "succeeded" if ok else "failed"
            cmd.completed_at = now
            cmd.result = copy.deepcopy(result) if result is not None else {}
            cmd.error = str(error or "")

            sess = self._sessions.get(cmd.session_id)
            if sess is not None:
                sess.last_seen_at = now
                sess.last_result = {
                    "command_id": cmd.command_id,
                    "kind": cmd.kind,
                    "ok": bool(ok),
                    "completed_at": now,
                    "error": cmd.error,
                    **(cmd.result or {}),
                }
            self._cond.notify_all()
            return {"ok": True, "command": cmd.to_dict()}

    def get_command(self, command_id: str, *, wait_ms: int = 0) -> LiveSyncCommand | None:
        """Fetch a command's state, optionally waiting up to `wait_ms` for completion."""
        wait_clamped_ms = max(0, min(MAX_POLL_WAIT_MS, int(wait_ms)))
        deadline = time.monotonic() + (wait_clamped_ms / 1000.0)
        with self._cond:
            while True:
                self._prune_expired_locked(time.time())
                cmd = self._commands.get(command_id)
                if cmd is None:
                    return None
                if cmd.status in ("succeeded", "failed", "expired"):
                    return copy.deepcopy(cmd)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return copy.deepcopy(cmd)
                self._cond.wait(timeout=remaining)
