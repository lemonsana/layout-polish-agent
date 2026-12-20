"""On-demand lightweight HTTP bridge between the JLCEDA Pro popup UI and Python engines.

Stdlib only (``http.server``). Binds to 127.0.0.1 by default, validates the ``Host``
header (anti DNS-rebinding), and only answers cross-origin calls from local / JLCEDA
origins, so arbitrary web pages cannot drive write-back operations.
"""

from __future__ import annotations

import hashlib
import json
import math
import mimetypes
import os
import re
import secrets
import sys
import tempfile
import threading
import time
import traceback
import uuid
import webbrowser
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from layout_polish import __version__, services
from layout_polish.board_context import board_context
from layout_polish.agent.chat_scope import parse_chat_scope, resolve_silk_targets, silk_scope_preview
from layout_polish.agent.focus_diagnosis import diagnose, parse_focus_query
from layout_polish.audit_log import AuditLog, AuditLogError, token_hash as _audit_token_hash
from layout_polish.agent.eval_matrix import (
    DEFAULT_LOG_OUT,
    DEFAULT_MD_OUT,
    resolve_target_endpoints,
    run_multi_model_eval,
)
from layout_polish.agent.eval_tasks import FIXED_SAMPLE_BOARDS
from layout_polish.egress import (
    ConsentStore,
    EgressConfirmationRequired,
    authorize_egress,
    authorized_endpoint,
    fingerprint_text,
    manifest_for_endpoint,
    record_egress_decision,
)
from layout_polish.execution_state import (
    ExecutionState,
    build_project_state_snapshot,
    is_token_nonce_consumed,
    normalize_execution_state,
)
from layout_polish.execution_token import fingerprint_paths
from layout_polish.agent.intent import (
    COMMAND_SPECS,
    Intent,
    apply_flags,
    parse_slash_command,
    public_command_specs,
    route_by_rules,
    route_with_llm,
)
from layout_polish.agent.llm_client import (
    DEFAULT_LLM_BASE_URL,
    DEFAULT_LLM_MODEL,
    DEFAULT_VENDOR_PRESETS,
    ENV_LLM_API_KEY,
    ENV_LLM_BASE_URL,
    ENV_LLM_MODEL,
    RECOMMENDED_VENDOR,
    ModelEndpoint,
    describe_endpoint_status,
    get_preset_endpoint,
    is_endpoint_configured,
    load_local_env,
    probe_local_service,
    redact_secrets,
    resolve_endpoint,
    resolve_llm_endpoint,
    save_llm_config,
    test_endpoint,
)
from layout_polish.agent.recommender import generate_focused_advice
from layout_polish.agent.summarize import help_text, summarize
from layout_polish.bridge.lceda_cli import detect_open_eda_sessions
from layout_polish.diff_view import (
    build_diff_view_from_payload,
    build_ops_diff_view,
    build_selective_diff_view_from_board,
)
from layout_polish.selective import collect_findings
from layout_polish.parser.epcb2_writer import (
    ACTIVE_SESSION_WARNING,
    REBUILD_POUR_WARNING,
    Epcb2ValidationError,
)
from layout_polish.parser.eprj3_loader import load_eprj3_project, load_pcb_file
from layout_polish.optimizers.canvas_ops import canvas_ops_payload_hash
from layout_polish.server.lifecycle import (
    BRIDGE_API_REVISION,
    BRIDGE_CAPABILITIES,
    TOKEN_ENV_VAR,
    TOKEN_HEADER,
    remove_bridge_state,
    write_bridge_state,
)
from layout_polish.server.live_snapshot import (
    DEFAULT_MAX_UPLOAD_BYTES,
    LIVE_PROJECT_PREFIX,
    LiveSnapshot,
    LiveSnapshotManager,
    is_valid_snapshot_id,
)
from layout_polish.server.live_link import MAX_NON_DONE_PER_PCB, LiveLinkStore
from layout_polish.server.live_sync import LiveSyncManager
from layout_polish.server.live_state import LiveStateStore, build_reconcile_evidence
from layout_polish.verification import verification_scope as _verification_scope
from layout_polish.studio.geometry import apply_canvas_ops_to_geometry, serialize_pcb_geometry
from layout_polish.studio.geometry_bin import encode_geometry_bundle_bin
from layout_polish.studio.workspace import StudioWorkspaceManager, find_studio_dist_dir

STATIC_DIR = (Path(__file__).resolve().parent / "static").resolve()
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}
# Exact trusted origins only: never trust arbitrary subdomains of an EDA vendor
# or arbitrary custom schemes.  Third-party origins must be passed explicitly
# through --allow-origin.
TRUSTED_EDA_ORIGINS = frozenset(
    {
        "https://pro.lceda.cn",
        "https://lceda.cn",
        "https://www.lceda.cn",
        "https://easyeda.com",
        "https://www.easyeda.com",
        "https://pro.easyeda.com",
        "app://lceda",
        "eda://pro",
    }
)
CLIENT_HEADER = "X-LayoutPolish-Client"
ALLOWED_HANDSHAKE_CLIENTS = frozenset(
    {"jlceda-eext", "layout-polish-ui", "layout-polish-cli", "layout-polish-studio"}
)
RULES_MODEL_ID = "rules"
EXAMPLE_PROJECT_PREFIX = "example:"
_LOG_TOKEN_RE = re.compile(r"([?&]token=)[^&\s]+", re.IGNORECASE)
_LINK_REQUEST_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_MAX_DRAIN_BYTES = 65536
DEFAULT_MAX_POST_BYTES = 10 * 1024 * 1024  # 10 MiB for normal JSON commands


class PayloadTooLargeError(ValueError):
    """Raised when an HTTP POST body exceeds the configured byte limit."""


class BridgeBackend:
    """Transport-independent request logic (unit-testable without sockets)."""

    def __init__(
        self,
        lceda_bin: str | None = None,
        samples_dirs: list[Path] | None = None,
        env_path: Path | None = None,
        report_dir: Path | None = None,
        eval_log_path: Path | None = None,
        eval_md_path: Path | None = None,
        live_snapshot_dir: Path | None = None,
        max_live_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES,
        studio_workspace_dir: Path | None = None,
        audit_dir: Path | None = None,
        examples_cache_dir: Path | None = None,
    ) -> None:
        self.lceda_bin = lceda_bin
        self.samples_dirs = samples_dirs
        self.env_path = env_path
        self.report_dir = (
            Path(report_dir)
            if report_dir is not None
            else (Path(tempfile.gettempdir()) / "layout_polish_reports")
        )
        self.eval_log_path = Path(eval_log_path) if eval_log_path is not None else DEFAULT_LOG_OUT
        self.eval_md_path = Path(eval_md_path) if eval_md_path is not None else DEFAULT_MD_OUT
        self.recent_paths: list[str] = []
        self._write_lock = threading.Lock()
        self._report_registry: dict[str, Path] = {}
        self._used_token_nonces: set[str] = set()
        self.live_snapshots = LiveSnapshotManager(
            base_dir=live_snapshot_dir,
            max_upload_bytes=max_live_upload_bytes,
        )
        # R2-01/R2-12: persistent per-PCB freeze records + batch registry,
        # stored as live_state.json next to the snapshots (CONTRACT_R2 §4).
        self.live_state_store = LiveStateStore(
            base_dir=self.live_snapshots.base_dir,
            snapshot_getter=self.live_snapshots.get,
        )
        # Studio Phase 2: Live Canvas link mailbox (live_link.json next
        # to live_state.json). The snapshot getter lets push validate
        # that the snapshot exists and matches the board.
        self.live_link = LiveLinkStore(
            base_dir=self.live_snapshots.base_dir,
            snapshot_getter=self.live_snapshots.get,
        )
        # Live Sync session registry + READ-ONLY command queue
        # (navigate/capture only; writes delegate to the mailbox).
        self.live_sync = LiveSyncManager()
        self.studio_workspace = StudioWorkspaceManager(workspace_dir=studio_workspace_dir)
        self.examples_cache_dir = (
            Path(examples_cache_dir) if examples_cache_dir is not None else None)
        # P1-7: persistent audit log. Explicit audit_dir wins; tests that
        # isolate live snapshots get an isolated audit dir beside them;
        # production defaults to the per-user data directory.
        if audit_dir is not None:
            self.audit_log = AuditLog(audit_dir)
        elif live_snapshot_dir is not None:
            self.audit_log = AuditLog(Path(live_snapshot_dir) / "audit")
        else:
            self.audit_log = AuditLog()
        # Consent store lives beside the audit log so isolated
        # backends (tests, alternate workspaces) never share grants
        # with the user's real store.
        self.consent_store = ConsentStore(
            self.audit_log.base_dir.parent / "egress_consents.json")
        load_local_env(self.env_path)
        # One-time migration on bridge startup: snapshots pushed before
        # the dedupe fix share (project, pcb, content) and collapse to
        # the newest, so the user's 6 identical Lin Hai snapshots become
        # 1 automatically. Never fatal to startup.
        self._startup_snapshot_collapse = self._collapse_duplicate_live_snapshots()

    def _collapse_duplicate_live_snapshots(self) -> dict[str, Any]:
        """Collapse pre-dedupe duplicate snapshots to the newest of
        each (project, pcb, content) group. Pinned snapshots (a
        pending op's before-baseline) are never deleted; their queued
        requests are never voided either."""
        collapsed: list[str] = []
        try:
            pinned = set(self.live_snapshots.pinned_snapshot_ids())
            for group in self.live_snapshots.find_duplicate_groups():
                for sid in group[:-1]:
                    if sid in pinned:
                        continue
                    if self.live_snapshots.delete_snapshot(sid):
                        self.live_link.remove_push(sid)
                        self.live_link.void_requests_for_snapshot(sid)
                        collapsed.append(sid)
        except Exception as exc:  # noqa: BLE001 -- migration must not break startup
            print(f"[LayoutPolish] 快照去重合并失败（已跳过）：{exc}", file=sys.stderr)
        return {"collapsed": collapsed}

    def cleanup(self) -> None:
        """Shutdown cleanup (R2-13): only persist pins + live state.
        Snapshot directories are deliberately kept for forensics and
        reconciliation; explicit removal stays on ``/api/live/cleanup``."""
        self.live_snapshots.persist_pins()
        self.live_state_store.flush()
        self.live_link.flush()

    # ---- P1-7 audit log (live events) ----------------------------------
    def _audit_live(self, event_type: str, pcb_uuid: str, **fields: Any) -> str | None:
        """Append a live-canvas audit event; returns error text or None."""
        import hashlib as _hl
        try:
            self.audit_log.append({
                "event_type": event_type,
                "entrypoint": "bridge",
                "project_fingerprint": _hl.sha256(
                    f"live:{pcb_uuid}".encode()).hexdigest(),
                "pcb_uuid": pcb_uuid,
                **fields,
            })
            return None
        except AuditLogError as exc:
            return str(exc)

    # ---- metadata -------------------------------------------------------
    def health(self) -> dict[str, Any]:
        return {
            "ok": True,
            "name": "LayoutPolish Agent",
            "version": __version__,
            "pid": os.getpid(),
            "auth_required": True,
            "token_header": TOKEN_HEADER,
            "live_canvas_supported": True,
            "studio_supported": True,
            "studio_ui_ready": find_studio_dist_dir() is not None,
            "bridge_api_revision": BRIDGE_API_REVISION,
            "capabilities": list(BRIDGE_CAPABILITIES),
        }

    # ---- live canvas snapshots -----------------------------------------
    def upload_live_snapshot(self, payload: dict[str, Any]) -> dict[str, Any]:
        snap = self.live_snapshots.ingest_payload(payload)
        # ``already_exists`` is a per-call flag (a re-push of identical
        # content returned the stored snapshot): read it for this
        # response, then clear it so later listings do not carry a
        # stale True.
        resp = {"ok": True, **snap.to_public_dict()}
        snap.already_exists = False
        raw_sid = str(payload.get("session_id") or snap.active_pcb_uuid or "").strip()
        if raw_sid and (payload.get("session_id") or payload.get("client_version")
                        or payload.get("capabilities")):
            self.live_sync.record_pushed_snapshot(
                session_id=raw_sid,
                project_id=str(resp["project_ref"]),
                title=snap.active_pcb_title or snap.project_name,
                document_uuid=snap.active_pcb_uuid,
                meta={
                    "client_version": payload.get("client_version"),
                    "capabilities": payload.get("capabilities"),
                },
            )
        return resp

    def list_live_snapshots(self) -> dict[str, Any]:
        return {"ok": True, "snapshots": self.live_snapshots.list_snapshots()}

    def delete_live_snapshot(self, snapshot_id: str) -> dict[str, Any]:
        """Delete one Studio-side snapshot record (``DELETE
        /api/live/snapshots/<snapshot_id>``).

        Only the bridge-side snapshot is removed: the registry entry,
        the snapshot directory on disk, its mailbox push record, and
        any still-queued requests for it (voided, so they can never
        execute later). The board in EDA and every project file are
        untouched; deleting a snapshot whose board is open in EDA is
        fine.
        """
        sid = (snapshot_id or "").strip()
        if sid.startswith(LIVE_PROJECT_PREFIX):
            sid = sid[len(LIVE_PROJECT_PREFIX):]
        if not is_valid_snapshot_id(sid):
            raise ValueError(f"snapshot_id 格式非法：{snapshot_id!r}")
        removed = self.live_snapshots.delete_snapshot(sid)
        voided = 0
        if removed:
            self.live_link.remove_push(sid)
            voided = self.live_link.void_requests_for_snapshot(sid)
        return {
            "ok": True,
            "removed": 1 if removed else 0,
            "snapshot_id": sid,
            "voided_requests": voided,
        }

    def cleanup_live_snapshots(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        opts = payload or {}
        sid = str(opts.get("snapshot_id") or "").strip()
        if sid:
            return self.delete_live_snapshot(sid)
        before = [s["snapshot_id"] for s in self.live_snapshots.list_snapshots()]
        count = self.live_snapshots.cleanup_all()
        after = {s["snapshot_id"] for s in self.live_snapshots.list_snapshots()}
        voided = 0
        for gone in before:
            if gone not in after:
                self.live_link.remove_push(gone)
                voided += self.live_link.void_requests_for_snapshot(gone)
        return {"ok": True, "removed": count, "voided_requests": voided}

    # ---- live canvas state (CONTRACT_R2 §4/§7) ------------------------
    def live_state(self, pcb_uuid: str) -> dict[str, Any]:
        """Freeze lookup for one board (``GET /api/live/state``)."""
        uuid = (pcb_uuid or "").strip()
        return {"ok": True, "pcb_uuid": uuid, "frozen": self.live_state_store.get_frozen(uuid)}

    def live_freeze(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Record a board as STATE_UNKNOWN (``POST /api/live/freeze``).
        Idempotent: an existing freeze keeps the earliest record."""
        pcb_uuid = str(payload.get("pcb_uuid") or "").strip()
        if not pcb_uuid:
            raise ValueError("冻结需要 pcb_uuid")
        rec = self.live_state_store.freeze(
            pcb_uuid,
            str(payload.get("batch_id") or ""),
            str(payload.get("reason") or "STATE_UNKNOWN"),
            project_id=payload.get("project_id"),
            project_name=payload.get("project_name"),
        )
        err = self._audit_live(
            "freeze", pcb_uuid, batch_id=str(payload.get("batch_id") or ""),
            status="STATE_UNKNOWN", reconcile_required=True,
            reason=str(payload.get("reason") or "STATE_UNKNOWN"))
        return {"ok": err is None, "pcb_uuid": pcb_uuid, "frozen": rec,
                **({"audit_error": err} if err else {})}

    def live_reconcile(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Clear a freeze after explicit user confirmation (``POST
        /api/live/reconcile``). On success the frozen batch's snapshot pin
        is released (R2-21); on rejection the freeze is kept."""
        pcb_uuid = str(payload.get("pcb_uuid") or "").strip()
        snapshot_id = str(payload.get("snapshot_id") or "").strip()
        confirmed_by = str(payload.get("confirmed_by") or "").strip()
        note = str(payload.get("note") or "")
        state = str(payload.get("state") or "APPLIED_VERIFIED").strip()
        res = self.live_state_store.reconcile(
            pcb_uuid, snapshot_id, confirmed_by, note=note, state=state,
            evidence=payload.get("evidence") if isinstance(payload.get("evidence"), dict) else None,
        )
        if res.get("ok"):
            batch_id = str(res.get("batch_id") or "")
            entry = self.live_state_store.get_batch(batch_id) if batch_id else None
            sid = (entry or {}).get("snapshot_id")
            if sid:
                self.live_snapshots.unpin_snapshot(str(sid))
        err = self._audit_live(
            "reconcile", pcb_uuid, batch_id=str(res.get("batch_id") or ""),
            snapshot_id=snapshot_id, status=state, ok=bool(res.get("ok")),
            human_authorization={"mode": "user_confirmed", "confirmed_by": confirmed_by},
            error_code=res.get("code"))
        if err:
            res = {**res, "audit_error": err}
            if res.get("ok"):
                res["ok"] = False
        return res

    def live_batch_record(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Apply report from the JS side (``POST /api/live/apply-report``).
        Records the outcome (deep copy); terminal states release the
        batch's snapshot pin, STATE_UNKNOWN additionally writes a freeze
        record (R2-01/R2-21)."""
        batch_id = str(payload.get("batch_id") or "").strip()
        pcb_uuid = str(payload.get("pcb_uuid") or "").strip()
        state = str(payload.get("state") or "").strip()
        if not batch_id or not pcb_uuid or not state:
            raise ValueError("apply-report 需要 batch_id / pcb_uuid / state")
        result = payload.get("result")
        result_dict = result if isinstance(result, dict) else {}
        if not isinstance(result_dict.get("verification_scope"), dict):
            result_dict["verification_scope"] = _verification_scope(
                state, live=True,
                pours_verified=result_dict.get("poursVerified"))
            result_dict["not_verified"] = result_dict["verification_scope"]["not_verified"]
        entry = self.live_state_store.record_batch(
            batch_id,
            pcb_uuid,
            str(payload.get("payload_hash") or ""),
            state,
            result_dict,
            project_id=payload.get("project_id"),
            snapshot_id=str(payload.get("snapshot_id") or "") or None,
        )
        if state in ("APPLIED_VERIFIED", "ROLLBACK_VERIFIED"):
            sid = entry.get("snapshot_id")
            if sid:
                self.live_snapshots.unpin_snapshot(str(sid))
        elif state == "STATE_UNKNOWN":
            reason = (
                str(result_dict.get("error") or result_dict.get("reason") or "")
                or "apply 报告为 STATE_UNKNOWN"
            )[:200]
            self.live_state_store.freeze(
                pcb_uuid,
                batch_id,
                reason,
                project_id=payload.get("project_id"),
            )
        err = self._audit_live(
            "execution_finished", pcb_uuid, batch_id=batch_id,
            ops_hash=str(payload.get("payload_hash") or ""),
            snapshot_id=str(payload.get("snapshot_id") or "") or None,
            status=state, reconcile_required=state == "STATE_UNKNOWN",
            verification_scope=result_dict.get("verification_scope"),
            not_verified=result_dict.get("not_verified"))
        return {"ok": err is None, "batch_id": batch_id, "state": state,
                "batch": entry, **({"audit_error": err} if err else {})}

    def live_batch_get(self, batch_id: str) -> dict[str, Any]:
        """Batch registry lookup (``GET /api/live/batch``)."""
        bid = (batch_id or "").strip()
        return {"ok": True, "batch_id": bid, "batch": self.live_state_store.get_batch(bid)}

    # ---- live canvas link mailbox (Studio Phase 2) ---------------------
    def live_link_push(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Register a snapshot push (``POST /api/live/link/push``).
        The snapshot must exist and its active PCB must match."""
        sid = str(payload.get("snapshot_id") or "").strip()
        if not sid:
            raise ValueError("live link push 需要 snapshot_id")
        pcb_uuid = str(payload.get("pcb_uuid") or "").strip()
        if not pcb_uuid:
            raise ValueError("live link push 需要 pcb_uuid")
        snap = self.live_snapshots.get(sid)
        if snap is None:
            raise ValueError(f"live link 快照不存在（snapshot_id={sid}），请重新抓取快照")
        if snap.active_pcb_uuid != pcb_uuid:
            raise ValueError(
                "live link 快照 PCB 不匹配"
                f"（snapshot active_pcb_uuid={snap.active_pcb_uuid}，push pcb_uuid={pcb_uuid}）"
            )
        rec = self.live_link.register_push(
            snapshot_id=sid,
            pcb_uuid=pcb_uuid,
            project_name=str(payload.get("project_name") or snap.project_name),
            pcb_title=str(payload.get("pcb_title") or snap.active_pcb_title),
        )
        return {"ok": True, "push": rec, "already_exists": bool(rec.get("already_exists"))}

    def live_link_pushes(self) -> dict[str, Any]:
        """List snapshot pushes, newest first (``GET /api/live/link/pushes``)."""
        return {"ok": True, "pushes": self.live_link.list_pushes()}

    @staticmethod
    def _live_link_has_create_vias(canvas_ops: dict[str, Any]) -> bool:
        """LC-01 server-side guard: a via-creation must never reach the canvas."""
        vias = canvas_ops.get("create_vias")
        if isinstance(vias, list) and vias:
            return True
        if isinstance(vias, dict) and vias:
            return True
        ops = canvas_ops.get("ops")
        if isinstance(ops, list):
            for op in ops:
                if isinstance(op, dict) and str(op.get("type") or "") == "create_vias":
                    return True
        return False

    def _validate_live_apply_batch(
        self,
        raw_ops: dict[str, Any],
        *,
        pcb_uuid: str,
        snapshot_id: str,
        fallback_token: str = "",
    ) -> dict[str, Any]:
        """Enforce LC-01/LC-07/LC-08 and P0-6 registry + execution_token gates for one batch."""
        from layout_polish.execution_token import verify_token as _verify

        batch_id = str(raw_ops.get("batch_id") or "").strip()
        if not _LINK_REQUEST_ID_RE.match(batch_id):
            raise ValueError(f"canvas_ops.batch_id 格式非法（须为 32 位小写十六进制）：{batch_id}")
        if str(raw_ops.get("pcb_uuid") or "").strip() != pcb_uuid:
            raise ValueError("canvas_ops.pcb_uuid 与请求 pcb_uuid 不一致")
        if self._live_link_has_create_vias(raw_ops):
            raise ValueError("不支持实时创建过孔（create_vias）：请改用离线写回或手动布线")
        submitted_hash = canvas_ops_payload_hash(raw_ops)
        batch_entry = self.live_state_store.get_batch(batch_id)
        if batch_entry is None:
            raise ValueError("AUTHORIZATION_STALE: canvas_ops.batch_id 未在服务端登记（非预演签发），拒绝入队")
        if str(batch_entry.get("pcb_uuid") or "") != pcb_uuid:
            raise ValueError("AUTHORIZATION_STALE: 登记批次的 pcb_uuid 与请求不一致，拒绝入队")
        if str(batch_entry.get("payload_hash") or "") != submitted_hash:
            raise ValueError("AUTHORIZATION_STALE: canvas_ops 与登记批次 payload_hash 不一致，拒绝入队")
        if batch_entry.get("state") in ("APPLIED_VERIFIED", "APPLIED_UNVERIFIED", "ROLLBACK_VERIFIED"):
            raise ValueError("AUTHORIZATION_TOKEN_REPLAYED: 该批次已执行，拒绝重放")
        token = str(raw_ops.get("execution_token") or fallback_token or "")
        ok_tok, code_tok = _verify(
            token,
            {
                "kind": "live-link-apply",
                "pcb_uuid": pcb_uuid,
                "batch_id": batch_id,
                "ops_hash": submitted_hash,
                "snapshot_id": snapshot_id,
            },
        )
        if not ok_tok:
            raise ValueError(f"{code_tok}: mailbox apply 缺少或持有无效的执行令牌，拒绝入队")
        return {
            "batch_id": batch_id,
            "payload_hash": submitted_hash,
            "execution_token": token,
        }

    def live_link_submit_apply(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Queue an apply/locate/reconcile request (``POST /api/live/link/apply``).
        Idempotent on ``request_id``: re-submit returns the stored
        request unchanged."""
        request_id = str(payload.get("request_id") or "").strip()
        if not request_id:
            raise ValueError("live link 请求需要 request_id")
        if not _LINK_REQUEST_ID_RE.match(request_id):
            raise ValueError(f"request_id 格式非法（须为 32 位小写十六进制）：{request_id}")
        existing = self.live_link.get_request(request_id)
        if existing is not None:
            return {"ok": True, "request": existing}
        pcb_uuid = str(payload.get("pcb_uuid") or "").strip()
        if not pcb_uuid:
            raise ValueError("live link 请求需要 pcb_uuid")
        kind = str(payload.get("kind") or "apply").strip()
        if kind not in ("apply", "locate", "reconcile"):
            raise ValueError(f"live link kind 非法（仅允许 apply / locate / reconcile）：{kind}")
        frozen = self.live_state_store.get_frozen(pcb_uuid)
        if frozen is not None and kind != "reconcile":
            raise ValueError(
                "该板处于 STATE_UNKNOWN 冻结状态，请先对账"
                f"（batch {frozen.get('batch_id') or '?'}，"
                f"{frozen.get('reason') or 'STATE_UNKNOWN'}）"
            )
        if self.live_link.count_non_done(pcb_uuid) >= MAX_NON_DONE_PER_PCB:
            raise ValueError(
                f"该板未完成请求已达上限（{MAX_NON_DONE_PER_PCB}），请等待画布回执后再提交"
            )
        snapshot_id = str(payload.get("snapshot_id") or "").strip()
        canvas_ops: dict[str, Any] | None = None
        canvas_ops_batches: list[dict[str, Any]] | None = None
        validated_batches: list[dict[str, Any]] = []
        x: float | None = None
        y: float | None = None
        confirmed_by = str(payload.get("confirmed_by") or "").strip()
        if kind == "apply":
            raw_batches = payload.get("canvas_ops_batches")
            fallback_token = str(payload.get("execution_token") or "")
            if isinstance(raw_batches, list) and raw_batches:
                normalized_batches: list[dict[str, Any]] = []
                for idx, item in enumerate(raw_batches):
                    if not isinstance(item, dict):
                        raise ValueError(f"canvas_ops_batches[{idx}] 必须是 JSON 对象")
                    bops = item.get("canvas_ops") if isinstance(item.get("canvas_ops"), dict) else item
                    if not isinstance(bops, dict):
                        raise ValueError(f"canvas_ops_batches[{idx}] 缺少 canvas_ops")
                    vmeta = self._validate_live_apply_batch(
                        bops,
                        pcb_uuid=pcb_uuid,
                        snapshot_id=snapshot_id,
                        fallback_token=fallback_token,
                    )
                    validated_batches.append(vmeta)
                    if isinstance(item.get("canvas_ops"), dict):
                        normalized_batches.append({**item, "canvas_ops": dict(bops)})
                    else:
                        normalized_batches.append({"canvas_ops": dict(bops), "batch_id": vmeta["batch_id"]})
                canvas_ops_batches = normalized_batches
                raw_ops = payload.get("canvas_ops")
                if isinstance(raw_ops, dict) and str(raw_ops.get("batch_id") or "").strip():
                    if self.live_state_store.get_batch(str(raw_ops.get("batch_id") or "").strip()) is not None:
                        self._validate_live_apply_batch(
                            raw_ops,
                            pcb_uuid=pcb_uuid,
                            snapshot_id=snapshot_id,
                            fallback_token=fallback_token,
                        )
                    canvas_ops = raw_ops
                else:
                    first_ops = dict(normalized_batches[0]["canvas_ops"])
                    first_ops["total_ops"] = sum(
                        int((b["canvas_ops"] or {}).get("total_ops") or 0) for b in normalized_batches
                    )
                    canvas_ops = first_ops
            else:
                raw_ops = payload.get("canvas_ops")
                if not isinstance(raw_ops, dict):
                    raise ValueError("apply 请求需要 canvas_ops（JSON 对象）")
                vmeta = self._validate_live_apply_batch(
                    raw_ops,
                    pcb_uuid=pcb_uuid,
                    snapshot_id=snapshot_id,
                    fallback_token=fallback_token,
                )
                validated_batches.append(vmeta)
                canvas_ops = raw_ops
        elif kind == "reconcile":
            if not confirmed_by:
                confirmed_by = "user"
            raw_ops = payload.get("canvas_ops")
            if isinstance(raw_ops, dict):
                op_uuid = str(raw_ops.get("pcb_uuid") or "").strip()
                if op_uuid and op_uuid != pcb_uuid:
                    raise ValueError("reconcile canvas_ops.pcb_uuid 与请求 pcb_uuid 不一致")
                canvas_ops = raw_ops
            raw_batches = payload.get("canvas_ops_batches")
            if isinstance(raw_batches, list) and raw_batches:
                norm_rec: list[dict[str, Any]] = []
                for idx, item in enumerate(raw_batches):
                    if not isinstance(item, dict):
                        raise ValueError(f"canvas_ops_batches[{idx}] 必须是 JSON 对象")
                    bops = item.get("canvas_ops") if isinstance(item.get("canvas_ops"), dict) else item
                    op_uuid = str((bops or {}).get("pcb_uuid") or "").strip()
                    if op_uuid and op_uuid != pcb_uuid:
                        raise ValueError("reconcile batch pcb_uuid 与请求不一致")
                    norm_rec.append({"canvas_ops": dict(bops or {})})
                canvas_ops_batches = norm_rec
        else:  # locate
            for axis in ("x", "y"):
                val = payload.get(axis)
                if isinstance(val, bool) or not isinstance(val, (int, float)) or val != val:
                    raise ValueError(f"locate 请求需要数值坐标 {axis}")
            x = float(payload["x"])
            y = float(payload["y"])
        rec = self.live_link.submit_request(
            request_id=request_id,
            kind=kind,
            pcb_uuid=pcb_uuid,
            snapshot_id=snapshot_id,
            canvas_ops=canvas_ops,
            canvas_ops_batches=canvas_ops_batches,
            x=x,
            y=y,
            command=str(payload.get("command") or ""),
            note=str(payload.get("note") or ""),
            confirmed_by=confirmed_by,
        )
        if kind == "apply":
            err = self._audit_live(
                "execution_started", pcb_uuid, request_id=request_id,
                batch_id=str((canvas_ops or {}).get("batch_id") or ""),
                batch_ids=[v["batch_id"] for v in validated_batches],
                ops_hash=canvas_ops_payload_hash(canvas_ops or {}),
                snapshot_id=snapshot_id,
                execution_token_hash=_audit_token_hash(
                    str(payload.get("execution_token")
                        or (canvas_ops or {}).get("execution_token") or "")),
                human_authorization={"mode": "execution_token", "entrypoint": "mailbox"},
                status="STARTED")
            if err:
                self.live_link.void_request(request_id, "audit_log_unavailable")
                return {"ok": False, "error_code": "AUDIT_LOG_UNAVAILABLE",
                        "error": f"审计日志不可写，请求已作废不得执行：{err}",
                        "request": rec}
        return {"ok": True, "request": rec}

    def live_link_poll_requests(self, pcb_uuid: str) -> dict[str, Any]:
        """Claim queued/stale requests for one board (``GET /api/live/link/requests``)."""
        uuid = (pcb_uuid or "").strip()
        if not uuid:
            raise ValueError("live link poll 需要 pcb_uuid")
        # P1-10: re-check freeze at claim time; a frozen board's queued
        # apply requests must not be claimed until reconciled, while
        # explicit reconcile requests ARE delivered to recover the board.
        frozen = self.live_state_store.get_frozen(uuid)
        if frozen is not None:
            reconcile_reqs = self.live_link.poll_reconcile_requests(uuid)
            return {
                "ok": True,
                "pcb_uuid": uuid,
                "requests": reconcile_reqs,
                "frozen": frozen,
                "error_code": "BOARD_FROZEN",
            }
        return {"ok": True, "pcb_uuid": uuid, "requests": self.live_link.poll_requests(uuid)}

    def _settle_live_link_reconcile(
        self,
        req: dict[str, Any],
        result: dict[str, Any],
    ) -> dict[str, Any] | None:
        pcb_uuid = str(req.get("pcb_uuid") or "").strip()
        frozen = self.live_state_store.get_frozen(pcb_uuid)
        state = str(result.get("state") or "")
        after_sid = str(result.get("after_snapshot_id") or result.get("snapshot_id") or "").strip()
        inv_hash = str(result.get("canvas_inventory_hash") or "").strip()
        if frozen is None or state not in ("APPLIED_VERIFIED", "ROLLBACK_VERIFIED") or not after_sid:
            return None
        after_snap = self.live_snapshots.get(after_sid)
        frozen_batch = str(frozen.get("batch_id") or result.get("batch_id") or "").strip()
        batch_entry = self.live_state_store.get_batch(frozen_batch) if frozen_batch else None
        before_sid = str((batch_entry or {}).get("snapshot_id") or req.get("snapshot_id") or "").strip()
        before_snap = self.live_snapshots.get(before_sid) if before_sid else None
        ops_hash = str(
            (batch_entry or {}).get("payload_hash")
            or (req.get("canvas_ops") or {}).get("payload_hash")
            or hashlib.sha256(f"reconcile:{pcb_uuid}:{frozen_batch}".encode("utf-8")).hexdigest()
        )
        before_fp = str(
            (before_snap.content_hash if before_snap else "")
            or result.get("before_fingerprint")
            or before_sid
            or "unknown"
        )
        after_fp = str(
            (after_snap.content_hash if after_snap else "")
            or result.get("after_fingerprint")
            or ""
        )
        confirmed_by = str(result.get("confirmed_by") or req.get("confirmed_by") or "user").strip()
        evidence = build_reconcile_evidence(
            pcb_uuid=pcb_uuid,
            batch_id=frozen_batch or "reconcile",
            ops_hash=ops_hash,
            canvas_inventory_hash=inv_hash,
            snapshot_id=after_sid,
            before_fingerprint=before_fp,
            after_fingerprint=after_fp,
            confirmed_by=confirmed_by,
        )
        rec_res = self.live_reconcile({
            "pcb_uuid": pcb_uuid,
            "snapshot_id": after_sid,
            "confirmed_by": confirmed_by,
            "state": state,
            "note": str(result.get("reason") or result.get("error") or "studio_live_link_reconcile"),
            "evidence": evidence,
        })
        result["reconciled"] = bool(rec_res.get("ok"))
        result["reconcile_response"] = rec_res
        return rec_res

    def live_link_record_result(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Record a request result (``POST /api/live/link/result``).
        Idempotent: a second call returns the stored result. A result
        carrying ``batch_id`` is also recorded in the server-side batch
        registry; ``STATE_UNKNOWN`` additionally freezes the board."""
        request_id = str(payload.get("request_id") or "").strip()
        if not request_id:
            raise ValueError("live link 结果需要 request_id")
        req = self.live_link.get_request(request_id)
        if req is None:
            raise ValueError(f"live link 请求不存在（request_id={request_id}）")
        if req.get("status") == "void":
            raise ValueError(
                f"live link 请求已被作废（request_id={request_id}，其快照已被删除），结果不再接受"
            )
        raw_result = payload.get("result")
        if isinstance(raw_result, dict):
            result: dict[str, Any] = dict(raw_result)
        else:
            result = {k: v for k, v in payload.items() if k != "request_id"}
        if not isinstance(result.get("ok"), bool) or not isinstance(result.get("state"), str) or not result["state"]:
            raise ValueError("live link 结果需要 ok（bool）与 state（str）")
        state = str(result["state"])
        if not isinstance(result.get("verification_scope"), dict):
            result["verification_scope"] = _verification_scope(
                state, live=True, pours_verified=result.get("poursVerified"))
            result["not_verified"] = result["verification_scope"]["not_verified"]
        # Handle reconcile settlement & side effects BEFORE storing idempotent result
        if req.get("status") != "done":
            pcb_uuid = str(req.get("pcb_uuid") or "")
            if req.get("kind") == "reconcile":
                self._settle_live_link_reconcile(req, result)
            else:
                batch_results = result.get("batch_results")
                frozen_batch_id = ""
                if isinstance(batch_results, list) and batch_results:
                    for br in batch_results:
                        if not isinstance(br, dict):
                            continue
                        bid = str(br.get("batch_id") or "").strip()
                        bstate = str(br.get("state") or "").strip()
                        if not bid or not bstate or bstate == "SKIPPED":
                            continue
                        self.live_state_store.record_batch(
                            bid,
                            pcb_uuid,
                            payload_hash="",
                            state=bstate,
                            result=br,
                            snapshot_id=str(req.get("snapshot_id") or "") or None,
                        )
                        if bstate == "STATE_UNKNOWN" and not frozen_batch_id:
                            frozen_batch_id = bid
                batch_id = str(result.get("batch_id") or "").strip()
                if batch_id:
                    self.live_state_store.record_batch(
                        batch_id,
                        pcb_uuid,
                        payload_hash="",
                        state=state,
                        result=result,
                        snapshot_id=str(req.get("snapshot_id") or "") or None,
                    )
                if state == "STATE_UNKNOWN":
                    reason = (
                        str(result.get("error") or result.get("reason") or "")
                        or "live link 回执为 STATE_UNKNOWN"
                    )[:200]
                    self.live_state_store.freeze(pcb_uuid, frozen_batch_id or batch_id, reason)
        stored = self.live_link.record_result(request_id, result)
        err = None
        if req.get("status") != "done":
            err = self._audit_live(
                "execution_finished", str(req.get("pcb_uuid") or ""),
                request_id=request_id,
                batch_id=str(result.get("batch_id") or ""),
                snapshot_id=str(req.get("snapshot_id") or "") or None,
                status=state, reconcile_required=state == "STATE_UNKNOWN",
                verification_scope=result.get("verification_scope"),
                not_verified=result.get("not_verified"))
        return {"ok": err is None, "request_id": request_id, "status": "done",
                "result": stored, **({"audit_error": err} if err else {})}

    def live_link_get_result(self, request_id: str) -> dict[str, Any]:
        """Result lookup (``GET /api/live/link/result``)."""
        rid = (request_id or "").strip()
        if not rid:
            raise ValueError("live link 结果查询需要 request_id")
        req = self.live_link.get_request(rid)
        return {
            "ok": True,
            "request_id": rid,
            "status": (req or {}).get("status"),
            "result": self.live_link.get_result(rid),
        }

    def _resolve_live_snapshot(self, ref: str | None) -> LiveSnapshot | None:
        if not ref or not isinstance(ref, str) or not ref.startswith(LIVE_PROJECT_PREFIX):
            return None
        snap = self.live_snapshots.get(ref)
        if snap is None:
            raise ValueError(f"当前画布快照已过期或不存在（{ref}），请重新触发以刷新实时画布快照")
        return snap

    def commands(self) -> dict[str, Any]:
        return {"ok": True, "commands": public_command_specs()}

    def models(self) -> dict[str, Any]:
        load_local_env(self.env_path)
        active = resolve_llm_endpoint()
        status = describe_endpoint_status(active, probe_local=False)
        items: list[dict[str, Any]] = [
            {
                "id": RULES_MODEL_ID,
                "label": "规则引擎",
                "model": "offline",
                "configured": True,
                "ready": True,
                "is_local": True,
            },
            {
                "id": RECOMMENDED_VENDOR,
                "label": f"OpenAI 兼容 ({active.vendor})",
                "vendor": active.vendor,
                "model": active.model,
                "default_model": DEFAULT_LLM_MODEL,
                "base_url": active.base_url,
                "default_base_url": DEFAULT_LLM_BASE_URL,
                "configured": bool(status["configured"]),
                "ready": bool(status["ready"]),
                "is_local": bool(status["is_local"]),
                "pending_env": status["pending_env"],
                "reason": status["reason"],
                "recommended": True,
                "env": ENV_LLM_API_KEY,
                "model_env": ENV_LLM_MODEL,
                "base_url_env": ENV_LLM_BASE_URL,
            },
        ]
        presets = [
            {
                "id": p.vendor,
                "label": p.vendor,
                "model": p.model,
                "base_url": p.base_url,
                "is_local": p.is_local,
            }
            for p in DEFAULT_VENDOR_PRESETS
        ]
        return {
            "ok": True,
            # P1-12: recommendation is information only.  The default is
            # always offline rules and clients must never auto-switch to
            # a configured cloud model (a saved key is not consent).
            "default_model_id": RULES_MODEL_ID,
            "never_auto_switch": True,
            "recommended_vendor": RECOMMENDED_VENDOR,
            "models": items,
            "presets": presets,
        }

    def set_model_key(
        self,
        vendor: str = RECOMMENDED_VENDOR,
        api_key: str | None = None,
        *,
        base_url: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        """Save unified ``LLM_API_KEY`` / ``LLM_BASE_URL`` / ``LLM_MODEL`` into local gitignored `.env`."""
        preset = get_preset_endpoint(vendor.strip()) if vendor and vendor.strip() else None
        eff_base_url = base_url
        eff_model = model
        if preset is not None:
            if eff_base_url is None:
                eff_base_url = preset.base_url
            if eff_model is None:
                eff_model = preset.model
        resolved = save_llm_config(
            base_url=eff_base_url,
            api_key=api_key,
            model=eff_model,
            env_path=self.env_path,
        )
        return {
            "ok": True,
            "vendor": resolved.vendor,
            "env": ENV_LLM_API_KEY,
            "model": resolved.model,
            "base_url": resolved.base_url,
            "configured": is_endpoint_configured(resolved),
            "auto_switch": False,
            "default_model_id": RULES_MODEL_ID,
        }

    def test_model(self, vendor: str = RECOMMENDED_VENDOR,
                   egress_confirmation_ids: Any = None) -> dict[str, Any]:
        """Verify live connectivity using currently saved `.env` / environment config.

        A non-local probe is itself egress (API-key header): unconfirmed
        it returns a structured manifest and sends zero requests.
        """
        load_local_env(self.env_path)
        ep = _find_endpoint((vendor or RECOMMENDED_VENDOR).strip())
        if ep is None:
            raise ValueError(f"未找到模型配置：{vendor}")
        try:
            return test_endpoint(
                ep, egress_confirmation_ids=self._egress_ids(egress_confirmation_ids),
                audit_log=self.audit_log, entrypoint="bridge",
                consent_store=self.consent_store)
        except EgressConfirmationRequired as exc:
            return self._egress_required_result([exc.manifest], "test-model")

    def projects(self, include_sessions: bool = True) -> dict[str, Any]:
        items = services.discover_projects(
            samples_dirs=self.samples_dirs,
            extra_paths=self.recent_paths,
            lceda_bin=self.lceda_bin,
            include_sessions=include_sessions,
        )
        return {"ok": True, "projects": items}

    def add_project(self, path: str) -> dict[str, Any]:
        p = Path(path.strip().strip('"'))
        manifest = (
            p
            if p.suffix.lower() == ".eprj3"
            else next(iter(sorted(p.glob("*.eprj3"))), None)
            if p.is_dir()
            else None
        )
        if manifest is None or not manifest.is_file():
            raise FileNotFoundError(f"未找到 .eprj3 工程：{path}")
        key = str(manifest.parent)
        if key not in self.recent_paths:
            self.recent_paths.insert(0, key)
        return {"ok": True, "project": services._project_entry(manifest, "recent")}

    # ---- reports & eval-models -----------------------------------------
    def _register_report(self, path: Path) -> str:
        resolved = path.resolve()
        for existing_token, existing_path in self._report_registry.items():
            if existing_path == resolved:
                return existing_token
        suffix = resolved.suffix or ".html"
        token = f"{secrets.token_urlsafe(16)}{suffix}"
        while token in self._report_registry:
            token = f"{secrets.token_urlsafe(16)}{suffix}"
        self._report_registry[token] = resolved
        return token

    def resolve_report_file(self, token_or_path: str) -> Path | None:
        raw = token_or_path.strip()
        if not raw:
            return None
        if "/" not in raw and "\\" not in raw:
            reg = self._report_registry.get(raw)
            if reg is not None and reg.is_file():
                return reg
            rdir = self.report_dir.resolve()
            cand = (rdir / raw).resolve()
            if rdir in cand.parents and cand.is_file():
                return cand
            return None
        cand_path = Path(raw).resolve()
        if cand_path in self._report_registry.values() and cand_path.is_file():
            return cand_path
        rdir = self.report_dir.resolve()
        if rdir in cand_path.parents and cand_path.is_file():
            return cand_path
        return None

    def open_report_in_browser(self, payload: dict[str, Any]) -> dict[str, Any]:
        key = str(payload.get("report_id") or payload.get("path") or "").strip()
        target = self.resolve_report_file(key)
        if target is None:
            raise FileNotFoundError(f"未找到已生成的报告文件：{key}")
        opened = webbrowser.open(target.as_uri())
        return {"ok": True, "opened": bool(opened), "path": str(target)}

    def _live_readiness(self, *, probe_local: bool = False) -> list[dict[str, Any]]:
        load_local_env(self.env_path)
        ep = resolve_llm_endpoint()
        st = describe_endpoint_status(ep, probe_local=probe_local)
        return [
            {
                "vendor": st["vendor"],
                "model": st["model"],
                "base_url": st["base_url"],
                "configured": bool(st["configured"]),
                "ready": bool(st["ready"]),
                "is_local": bool(st["is_local"]),
                "pending_env": st["pending_env"],
                "reason": st["reason"],
            }
        ]

    def get_eval_models(self) -> dict[str, Any]:
        cached_log: dict[str, Any] | None = None
        if self.eval_log_path.is_file():
            try:
                loaded = json.loads(self.eval_log_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cached_log = loaded
            except (OSError, ValueError):
                cached_log = None
        readiness = self._live_readiness(probe_local=False)
        if cached_log is None:
            vendors_stub = [
                {
                    "vendor": r["vendor"],
                    "model": r["model"],
                    "status": "SKIPPED_LOCAL_UNAVAILABLE" if r["is_local"] else "SKIPPED_UNCONFIGURED",
                    "pending_env": r["pending_env"],
                    "tasks_passed": 0,
                    "tasks_total": 8,
                    "schema_pass_rate": 0.0,
                    "avg_key_hit_rate": 0.0,
                    "anti_hallucination_rate": 0.0,
                    "avg_latency_ms": 0,
                }
                for r in readiness
            ]
            cached_log = {
                "schema_version": "t6-eval-v1",
                "mode": "cached-empty",
                "summary": {
                    "total_vendors": len(vendors_stub),
                    "tested_vendors": 0,
                    "passed_vendors": 0,
                    "partial_vendors": 0,
                    "skipped_vendors": len(vendors_stub),
                    "tasks_per_vendor": 8,
                },
                "vendors": vendors_stub,
            }
        return {
            "ok": True,
            "cached": True,
            "log": cached_log,
            "live_readiness": readiness,
        }

    def run_eval_models(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        opts = payload or {}
        load_local_env(self.env_path)
        raw_vendors = opts.get("vendors")
        vendors: list[str] | None = None
        if isinstance(raw_vendors, list) and raw_vendors:
            vendors = [str(v).strip() for v in raw_vendors if str(v).strip()]
        elif isinstance(raw_vendors, str) and raw_vendors.strip():
            vendors = [v.strip() for v in raw_vendors.split(",") if v.strip()]

        raw_tasks = opts.get("tasks")
        task_filter: set[str] | None = None
        if isinstance(raw_tasks, list) and raw_tasks:
            task_filter = {str(t).strip() for t in raw_tasks if str(t).strip()}
        elif isinstance(raw_tasks, str) and raw_tasks.strip():
            task_filter = {t.strip() for t in raw_tasks.split(",") if t.strip()}

        save_files = bool(opts.get("save", False))
        probe_local = bool(opts.get("probe_local", True))
        samples_dir = self.samples_dirs[0] if self.samples_dirs else None
        confirm_ids = self._egress_ids(opts.get("egress_confirmation_ids"))
        # Preflight every configured non-local endpoint before running
        # anything, so a confirmation retry never re-runs local vendors
        # or sends to one cloud vendor while another awaits consent.
        unconfirmed: list[dict[str, Any]] = []
        for ep in resolve_target_endpoints(vendors):
            if ep.is_local or not is_endpoint_configured(ep):
                continue
            manifest = manifest_for_endpoint(
                ep, purpose="model_eval",
                project_fingerprint=fingerprint_text(
                    "eval-samples:" + ",".join(FIXED_SAMPLE_BOARDS)),
                counts={"boards": len(FIXED_SAMPLE_BOARDS)})
            if self._manifest_unconfirmed(manifest, confirm_ids):
                unconfirmed.append(manifest)
        if unconfirmed:
            return self._egress_required_result(unconfirmed, "eval-models")

        res = run_multi_model_eval(
            vendors=vendors,
            task_filter=task_filter,
            samples_dir=samples_dir,
            timeout=int(opts.get("timeout", 45)),
            md_out=self.eval_md_path if save_files else None,
            log_out=self.eval_log_path if save_files else None,
            probe_local=probe_local,
            egress_confirmation_ids=confirm_ids,
            audit_log=self.audit_log,
            egress_entrypoint="bridge",
            consent_store=self.consent_store,
        )
        return {
            "ok": True,
            "cached": False,
            "log": res["log"],
            "live_readiness": self._live_readiness(probe_local=False),
        }

    # ---- execution ------------------------------------------------------
    def resolve_project(self, project: str | None, hint: str | None) -> str | None:
        for candidate in (hint, project):
            if not candidate:
                continue
            if isinstance(candidate, str) and candidate.startswith(
                (LIVE_PROJECT_PREFIX, EXAMPLE_PROJECT_PREFIX)
            ):
                return candidate
            p = Path(candidate)
            if p.exists():
                return candidate
            target_name = p.stem.lower() if p.suffix.lower() == ".eprj3" else p.name.lower()
            for include_sessions in (False, True):
                for item in self.projects(include_sessions=include_sessions)["projects"]:
                    if item["name"].lower() in (candidate.lower(), target_name):
                        return item["path"]
        return project or None

    def _effective_vendor(self, model_id: str | None, explicit_vendor: str | None = None) -> tuple[str, list[str]]:
        if explicit_vendor and explicit_vendor.strip():
            v = explicit_vendor.strip()
            if v.lower() == RULES_MODEL_ID:
                return RULES_MODEL_ID, []
            ep = resolve_endpoint(v)
            if ep is None:
                raise ValueError(f"未知模型厂商：{v}")
            return ep.vendor, []
        if not model_id or model_id == RULES_MODEL_ID:
            return RULES_MODEL_ID, []
        ep = resolve_endpoint(model_id)
        if ep is None:
            return RULES_MODEL_ID, [f"未找到模型预设「{model_id}」，已回退离线规则引擎。"]
        if ep.is_local:
            ok, msg = probe_local_service(ep, timeout=0.6)
            if not ok:
                return RULES_MODEL_ID, [f"本地 OpenAI 兼容服务未启动（{msg}），已使用离线规则引擎。"]
            return ep.vendor, []
        if not is_endpoint_configured(ep):
            return RULES_MODEL_ID, [f"未配置 {ENV_LLM_API_KEY}，已使用离线确定性规则引擎。"]
        return ep.vendor, []

    # ---- P1-12 egress confirmation ------------------------------------
    @staticmethod
    def _egress_ids(value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            return [v.strip() for v in value.split(",") if v.strip()]
        if isinstance(value, (list, tuple, set)):
            return [str(v).strip() for v in value if str(v).strip()]
        return [str(value).strip()] if str(value).strip() else []

    def _manifest_unconfirmed(self, manifest: dict[str, Any],
                              confirm_ids: list[str]) -> bool:
        if manifest.get("is_local"):
            return False
        if str(manifest.get("manifest_id") or "") in set(confirm_ids):
            return False
        return not self.consent_store.is_granted(manifest)

    def _egress_required_result(self, manifests: list[dict[str, Any]],
                                command: str) -> dict[str, Any]:
        for manifest in manifests:
            record_egress_decision(
                manifest, decision="confirmation_required",
                entrypoint="bridge", audit_log=self.audit_log)
        return {
            "ok": True,
            "egress_confirmation_required": True,
            "egress_manifest": manifests[0] if manifests else None,
            "egress_manifests": manifests,
            "command": command,
            "reply": ("云端数据出境未确认：尚未发送任何数据。请查看 egress 清单"
                      "（目标 endpoint、用途、字段类别）后确认，或改用离线 rules。"),
            "notices": ["egress_confirmation_required：零请求已发送，等待用户确认清单。"],
        }

    def _project_pcbs(self, target: Any) -> list[Any] | None:
        try:
            _name, _proj, pcbs, _sch = services._resolve_project_models(target)
        except Exception:
            return None
        return pcbs

    def _preflight_project_egress(
        self, command: str, target: Any, model_id: str | None,
        explicit_vendor: Any, confirm_ids: list[str],
    ) -> tuple[str, list[str], list[Any] | None, dict[str, Any] | None]:
        """(vendor, notices, pcbs, unconfirmed_manifest_or_None).

        Runs BEFORE execution so an unconfirmed cloud request never
        executes as rules first (a pin-labels apply must not write
        rules labels while the user is still deciding)."""
        purpose = {"audit": "audit_semantics", "report": "audit_semantics",
                   "advise": "advise", "pin-labels": "pin_labels"}.get(command)
        vendor, notes = self._effective_vendor(
            model_id, str(explicit_vendor) if explicit_vendor else None)
        if purpose is None or vendor == RULES_MODEL_ID:
            return vendor, notes, None, None
        endpoint = resolve_endpoint(vendor)
        if endpoint is None or endpoint.is_local or not is_endpoint_configured(endpoint):
            return vendor, notes, None, None
        pcbs = self._project_pcbs(target)
        if pcbs is None:
            return vendor, notes, None, None  # execute() surfaces load error
        manifest = manifest_for_endpoint(
            endpoint, purpose=purpose,
            project_fingerprint=(fingerprint_paths([b.pcb_path for b in pcbs])
                                 if pcbs else "no-project"),
            counts={"boards": len(pcbs),
                    "components": sum(len(getattr(b, "components", {}) or {}) for b in pcbs),
                    "nets": sum(len(getattr(b, "nets", []) or []) for b in pcbs)})
        if self._manifest_unconfirmed(manifest, confirm_ids):
            return vendor, notes, pcbs, manifest
        return vendor, notes, pcbs, None

    def execute(
        self,
        command: str,
        project: str | None,
        kwargs: dict[str, Any],
        dry_run: bool,
        *,
        model_id: str | None = None,
        notices: list[str] | None = None,
    ) -> dict[str, Any]:
        if command not in COMMAND_SPECS:
            raise ValueError(f"未知命令：{command}")
        spec = COMMAND_SPECS[command]
        if spec["needs_project"] and not project:
            raise ValueError("请先选择工程（点击输入框下方的文件夹图标，或输入 @ 选择）")
        if isinstance(project, str) and project.startswith(EXAMPLE_PROJECT_PREFIX):
            raise ValueError(
                "当前是已启用的第三方 KiCad 示例板，只支持在 Studio 画布上只读查看与体检；"
                "不能预览/应用改板、生成工程报告或写回。请选择自己的 .eprj3 工程后再操作。"
            )
        bin_ = self.lceda_bin
        opts = dict(kwargs)
        # Security (P0-1): the legacy yolo fast-path is removed; every write
        # must come from a preview-confirmed execution token.
        opts.pop("yolo_authorized", None)
        if command in ("silkscreen", "pin-labels", "chamfer", "gnd-vias", "selective-fix"):
            opts.setdefault("audit_log", self.audit_log)
            opts.setdefault("audit_entrypoint", "bridge")
            opts.setdefault("audit_authorization", {
                "mode": "execution_token",
                "entrypoint": "bridge",
            })
        extra_notices = notices if notices is not None else []
        live_snap = self._resolve_live_snapshot(project)
        target_project: str | Path | None = live_snap.manifest_path if live_snap is not None else project
        if live_snap is not None:
            opts.setdefault("pcb_index", live_snap.active_pcb_index)
            opts.setdefault("pcb_title", live_snap.active_pcb_title)
            for w in live_snap.warnings:
                if w and w not in extra_notices:
                    extra_notices.append(w)
        # P1-12: confirmation ids are transport-level, never service opts
        # (they must not leak into optimizer/token binding).  An explicit
        # allow flag is NOT accepted from interactive payloads.
        confirm_ids = self._egress_ids(
            opts.pop("egress_confirmation_ids", None)
            or opts.pop("egress_confirmation_id", None))
        opts.pop("allow_cloud_egress", None)
        _pre_vendor: str | None = None
        _pre_pcbs: list[Any] | None = None
        if command in ("audit", "report", "advise", "pin-labels"):
            _pre_vendor, _v_notes, _pre_pcbs, _manifest = self._preflight_project_egress(
                command, target_project, model_id, opts.get("vendor"), confirm_ids)
            extra_notices.extend(_v_notes)
            if _manifest is not None:
                return self._egress_required_result([_manifest], command)

        if command == "audit":
            opts.pop("vendor", None)
            opts.setdefault("egress_confirmation_ids", confirm_ids)
            opts.setdefault("audit_log", self.audit_log)
            opts.setdefault("egress_entrypoint", "bridge")
            opts.setdefault("consent_store", self.consent_store)
            return services.build_audit_report(target_project, vendor=_pre_vendor or RULES_MODEL_ID, **opts)  # type: ignore[arg-type]

        if command == "validate":
            return services.run_validate(target_project, lceda_bin=bin_)  # type: ignore[arg-type]

        if command == "doctor":
            return services.run_doctor(lceda_bin=bin_)

        if command == "projects":
            return self.projects()

        if command == "help":
            return {"text": help_text()}

        if command == "eval-models":
            refresh = bool(opts.pop("refresh", False))
            if refresh or opts.get("vendors") or opts.get("tasks"):
                opts.setdefault("egress_confirmation_ids", confirm_ids)
                return self.run_eval_models(opts)
            return self.get_eval_models()

        if command == "advise":
            opts.pop("vendor", None)
            vendor = _pre_vendor or RULES_MODEL_ID
            focus = str(opts.pop("focus", None) or "M3").upper()
            ctx_pkt = opts.pop("context_packet", False)
            max_ch = int(opts.pop("max_chars", None) or 12000)
            if ctx_pkt:
                return services.run_advise(  # type: ignore[arg-type]
                    target_project, focus=focus, vendor=vendor,
                    context_packet=ctx_pkt, max_chars=max_ch,
                    egress_confirmation_ids=confirm_ids,
                    audit_log=self.audit_log, egress_entrypoint="bridge",
                    consent_store=self.consent_store, **opts,
                )
            audit_report = services.build_audit_report(target_project, **opts)  # type: ignore[arg-type]
            boards = audit_report.get("boards") or []
            if not boards:
                raise ValueError("工程中未找到 PCB 文件")
            ep = None if vendor == RULES_MODEL_ID else resolve_endpoint(vendor)
            egress_info: dict[str, Any] = {"status": "offline_rules", "manifest": None}
            if ep is not None:
                pcbs = _pre_pcbs if _pre_pcbs is not None else (self._project_pcbs(target_project) or [])
                ep, egress_info = services._egress_gate(
                    ep, purpose="advise", pcbs=pcbs,
                    egress_confirmation_ids=confirm_ids,
                    audit_log=self.audit_log, entrypoint="bridge",
                consent_store=self.consent_store)
                if egress_info.get("notice"):
                    extra_notices.append(str(egress_info["notice"]))
            advice = generate_focused_advice(boards[0], focus, endpoint=ep)
            advice["egress"] = egress_info
            extra_notices.extend(advice.get("notices") or [])
            return advice

        if command == "report":
            opts.pop("vendor", None)
            vendor = _pre_vendor or RULES_MODEL_ID
            opts.setdefault("egress_confirmation_ids", confirm_ids)
            opts.setdefault("audit_log", self.audit_log)
            opts.setdefault("egress_entrypoint", "bridge")
            opts.setdefault("consent_store", self.consent_store)
            out_opt = opts.pop("out", None)
            compare_opt = opts.pop("compare_after", None)
            open_browser = bool(opts.pop("open_browser", False))
            if out_opt:
                out_path = Path(str(out_opt))
            else:
                self.report_dir.mkdir(parents=True, exist_ok=True)
                raw_stem = live_snap.project_name if live_snap is not None else (Path(str(project)).stem or "board")
                stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw_stem).strip("_") or "board"
                stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
                out_path = self.report_dir / f"{stem}_{stamp}.html"
            compare_resolved: str | Path | None = None
            if compare_opt:
                cmp_str = str(compare_opt)
                after_live = self._resolve_live_snapshot(cmp_str)
                if after_live is not None:
                    compare_resolved = after_live.manifest_path
                else:
                    compare_resolved = self.resolve_project(None, cmp_str) or cmp_str
            res = services.run_report(
                target_project,  # type: ignore[arg-type]
                out=out_path,
                compare_after=compare_resolved,
                vendor=vendor,
                **opts,
            )
            token = self._register_report(out_path)
            res["report_id"] = token
            res["report_url"] = f"/reports/{token}"
            if open_browser:
                res["browser_opened"] = bool(webbrowser.open(out_path.resolve().as_uri()))
            return res

        # Live Canvas mode NEVER mutates temporary snapshot files on disk; edits apply in JLCEDA Pro via `canvas_ops`.
        effective_disk_dry = True if live_snap is not None else dry_run
        if (not effective_disk_dry and live_snap is None
                and command in ("silkscreen", "pin-labels", "chamfer", "gnd-vias", "selective-fix")):
            opts["require_execution_token"] = True

        if command == "findings":
            return services.list_findings(target_project, **opts)  # type: ignore[arg-type]

        if command == "selective-fix":
            # Single unified service for CLI / Studio / Bridge. Live mode only
            # generates filtered canvas_ops batches (never touches disk);
            # the JS side applies each batch through the existing Live
            # Canvas transaction and confirms via apply-report/reconcile.
            opts.setdefault("egress_confirmation_ids", confirm_ids)
            opts.setdefault("egress_entrypoint", "bridge")
            opts.setdefault("consent_store", self.consent_store)
            if live_snap is not None:
                return services.run_selective_fix(  # type: ignore[arg-type]
                    target_project, lceda_bin=bin_, dry_run=True, live=True, **opts
                )
            if effective_disk_dry:
                return services.run_selective_fix(target_project, lceda_bin=bin_, dry_run=True, **opts)  # type: ignore[arg-type]
            with self._write_lock:
                return services.run_selective_fix(target_project, lceda_bin=bin_, dry_run=False, **opts)  # type: ignore[arg-type]

        if command == "pin-labels":
            opts.pop("vendor", None)
            vendor = _pre_vendor or RULES_MODEL_ID
            opts.setdefault("egress_confirmation_ids", confirm_ids)
            opts.setdefault("egress_entrypoint", "bridge")
            opts.setdefault("consent_store", self.consent_store)
            if effective_disk_dry:
                return services.run_pin_labels(target_project, vendor=vendor, lceda_bin=bin_, dry_run=True, **opts)  # type: ignore[arg-type]
            with self._write_lock:
                return services.run_pin_labels(target_project, vendor=vendor, lceda_bin=bin_, dry_run=False, **opts)  # type: ignore[arg-type]

        if command == "silkscreen":
            runner = services.run_silkscreen
        elif command == "gnd-vias":
            runner = services.run_gnd_vias
        else:
            runner = services.run_chamfer
        if effective_disk_dry:
            return runner(target_project, lceda_bin=bin_, dry_run=True, **opts)  # type: ignore[arg-type]
        with self._write_lock:
            return runner(target_project, lceda_bin=bin_, dry_run=False, **opts)  # type: ignore[arg-type]

    def _annotate_writeback_warnings(
        self,
        command: str,
        resolved: str | None,
        result: dict[str, Any],
        *,
        is_dry_run: bool,
        exec_notices: list[str],
    ) -> None:
        """Attach active EDA session & M2 pour-rebuild reminders for write-capable commands."""
        if not isinstance(result, dict):
            return
        collected_warnings: list[str] = []
        active_sessions: list[dict[str, Any]] = []

        if is_dry_run:
            if resolved:
                active_sessions = detect_open_eda_sessions(resolved, lceda_bin=self.lceda_bin)
                if active_sessions:
                    collected_warnings.append(ACTIVE_SESSION_WARNING)
        else:
            for board in result.get("boards") or []:
                if not isinstance(board, dict):
                    continue
                wb = board.get("writeback")
                if not isinstance(wb, dict):
                    continue
                sess_list = wb.get("active_eda_sessions")
                if isinstance(sess_list, list) and sess_list:
                    active_sessions.extend(sess_list)
                wb_warnings = list(wb.get("warnings") or [])
                if command == "chamfer" and wb.get("changed"):
                    wb["rebuild_pour_recommended"] = True
                    if REBUILD_POUR_WARNING not in wb_warnings:
                        wb_warnings.append(REBUILD_POUR_WARNING)
                        wb["warnings"] = wb_warnings
                collected_warnings.extend(str(w) for w in wb_warnings if w)

        deduped_warnings: list[str] = []
        for w in collected_warnings:
            if w and w not in deduped_warnings:
                deduped_warnings.append(w)
            if w and w not in exec_notices:
                exec_notices.append(w)

        if active_sessions:
            result["active_eda_sessions"] = active_sessions
        if deduped_warnings:
            result["writeback_warnings"] = deduped_warnings

    def _stamp_live_canvas_ops(self, live_snap: Any, result: dict[str, Any]) -> bool:
        """Stamp every live ``canvas_ops`` payload in ``result`` with the
        snapshot's PCB identity and a fresh idempotency batch id (LC-07/
        LC-08), recompute ``payload_hash`` over the stamped payload and
        register each batch server-side. Returns True when at least one
        payload carries ``total_ops > 0`` (a pending live apply). Used by
        both ``_respond`` and ``studio_preview`` (D-S2-03: the preview
        path previously bypassed ``_respond`` and returned an empty
        ``canvas_ops.pcb_uuid``, which ``live_link_submit_apply`` then
        refused as inconsistent)."""
        if not isinstance(result, dict):
            return False
        pending = False
        batch_id = uuid.uuid4().hex
        for b in result.get("boards") or []:
            if not isinstance(b, dict):
                continue
            # Selective fix: stamp each per-batch payload (one fresh
            # batch_id per batch, so batches stay independently
            # replayable / reconcilable).
            for batch in b.get("canvas_ops_batches") or []:
                bops = batch.get("canvas_ops") if isinstance(batch, dict) else None
                if not isinstance(bops, dict):
                    continue
                if int(bops.get("total_ops", 0) or 0) > 0:
                    pending = True
                if not bops.get("pcb_uuid"):
                    bops["pcb_uuid"] = live_snap.active_pcb_uuid
                if not bops.get("batch_id"):
                    bops["batch_id"] = uuid.uuid4().hex
                bops["payload_hash"] = canvas_ops_payload_hash(bops)
                self.live_state_store.register_batch(
                    str(bops["batch_id"]),
                    live_snap.active_pcb_uuid,
                    str(bops["payload_hash"]),
                    project_id=live_snap.project_name,
                    snapshot_id=live_snap.snapshot_id,
                )
                from layout_polish.execution_token import issue_token as _issue
                bops["execution_token"] = _issue({
                    "kind": "live-link-apply", "pcb_uuid": live_snap.active_pcb_uuid,
                    "batch_id": str(bops["batch_id"]),
                    "ops_hash": str(bops["payload_hash"]),
                    "snapshot_id": live_snap.snapshot_id,
                })
            ops = b.get("canvas_ops")
            if not isinstance(ops, dict):
                continue
            if int(ops.get("total_ops", 0) or 0) > 0:
                pending = True
            if not ops.get("pcb_uuid"):
                ops["pcb_uuid"] = live_snap.active_pcb_uuid
            if not ops.get("batch_id"):
                ops["batch_id"] = batch_id
            # R2-01/R2-12: payload_hash covers the stamped pcb_uuid,
            # so recompute it after stamping and register the batch
            # server-side (with payload_hash + snapshot_id).
            ops["payload_hash"] = canvas_ops_payload_hash(ops)
            self.live_state_store.register_batch(
                str(ops["batch_id"]),
                live_snap.active_pcb_uuid,
                str(ops["payload_hash"]),
                project_id=live_snap.project_name,
                snapshot_id=live_snap.snapshot_id,
            )
            from layout_polish.execution_token import issue_token as _issue
            ops["execution_token"] = _issue({
                "kind": "live-link-apply", "pcb_uuid": live_snap.active_pcb_uuid,
                "batch_id": str(ops["batch_id"]),
                "ops_hash": str(ops["payload_hash"]),
                "snapshot_id": live_snap.snapshot_id,
            })
        return pending

    def _respond(
        self,
        intent: Intent,
        project: str | None,
        dry_run: bool,
        notices: list[str],
        *,
        model_id: str | None = None,
        include_studio_preview: bool = False,
        pcb_index: int | None = None,
        review_others: bool = False,
    ) -> dict[str, Any]:
        command = intent.command
        assert command is not None
        resolved = self.resolve_project(project, intent.project_hint)
        live_snap = self._resolve_live_snapshot(resolved) if isinstance(resolved, str) and resolved.startswith(LIVE_PROJECT_PREFIX) else None
        is_live = live_snap is not None
        # R2-01/R2-12: frozen board gate — never execute a command for a
        # board in STATE_UNKNOWN until it is reconciled. run()/chat() both
        # funnel through _respond, so this covers every live entry point.
        if live_snap is not None:
            frozen = self.live_state_store.get_frozen(live_snap.active_pcb_uuid)
            if frozen is not None:
                return {
                    "ok": False,
                    "code": "LIVE_PCB_FROZEN",
                    "error": (
                        "该板处于未知态，请先对账"
                        f"（batch {frozen.get('batch_id') or '?'}，"
                        f"{frozen.get('reason') or 'STATE_UNKNOWN'}）"
                    ),
                    "live_apply_state": "STATE_UNKNOWN",
                    "pcb_uuid": live_snap.active_pcb_uuid,
                    "command": command,
                    "project": resolved,
                    "live_mode": True,
                    "pending_live_apply": False,
                }
        writes = bool(COMMAND_SPECS[command]["writes"])
        effective_dry_run = bool((dry_run or is_live) and writes)
        exec_notices = list(notices)
        exec_opts = dict(intent.options)
        if pcb_index is not None and command in ("audit", "silkscreen", "pin-labels", "chamfer", "gnd-vias"):
            exec_opts.setdefault("pcb_index", pcb_index)
        t0 = time.perf_counter()
        result = self.execute(
            command,
            resolved,
            exec_opts,
            dry_run=effective_dry_run,
            model_id=model_id,
            notices=exec_notices,
        )
        if isinstance(result, dict) and result.get("egress_confirmation_required"):
            return {
                "ok": True,
                "reply": result.get("reply") or "云端数据出境未确认，尚未发送任何数据。",
                "command": command,
                "intent": intent.to_dict(),
                "project": resolved,
                "options": intent.options,
                "result": result,
                "dry_run": effective_dry_run,
                "pending_write": False,
                "live_mode": is_live,
                "pending_live_apply": False,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000),
                "notices": exec_notices + intent.errors + list(result.get("notices") or []),
                "egress_confirmation_required": True,
                "egress_manifest": result.get("egress_manifest"),
                "egress_manifests": result.get("egress_manifests") or [],
            }
        if writes and not is_live:
            self._annotate_writeback_warnings(
                command,
                resolved,
                result,
                is_dry_run=effective_dry_run,
                exec_notices=exec_notices,
            )
        write_scope = None
        if command == "silkscreen" and effective_dry_run and "only_designators" in exec_opts:
            write_scope = silk_scope_preview(result, exec_opts["only_designators"])
        has_canvas_ops = False
        if writes and isinstance(result, dict):
            for b in result.get("boards") or []:
                ops = b.get("canvas_ops") if isinstance(b, dict) else None
                if isinstance(ops, dict) and int(ops.get("total_ops", 0) or 0) > 0:
                    has_canvas_ops = True
                    break
                # Selective fix returns one canvas_ops payload per batch.
                for batch in b.get("canvas_ops_batches") or []:
                    bops = batch.get("canvas_ops") if isinstance(batch, dict) else None
                    if isinstance(bops, dict) and int(bops.get("total_ops", 0) or 0) > 0:
                        has_canvas_ops = True
                        break
                if has_canvas_ops:
                    break
        reply = help_text() if command == "help" else summarize(command, result)
        resp: dict[str, Any] = {
            "ok": True,
            "reply": reply,
            "command": command,
            "intent": intent.to_dict(),
            "project": resolved,
            "options": intent.options,
            "result": result,
            "dry_run": effective_dry_run,
            "pending_write": bool(effective_dry_run and not is_live),
            "live_mode": is_live,
            "pending_live_apply": bool(is_live and has_canvas_ops),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000),
            "notices": exec_notices + intent.errors,
        }
        review_board = None
        if write_scope is not None:
            resp["write_scope"] = write_scope
            resp["pending_write"] = bool(has_canvas_ops and not is_live)
            resp["reply"] += f" 允许调整 {len(write_scope['allowed'])} 个位号的丝印，不改走线、过孔或铺铜。"
        if (
            include_studio_preview
            and writes
            and effective_dry_run
            and not is_live
            and resolved
            and isinstance(result, dict)
        ):
            boards = result.get("boards") or []
            if boards and isinstance(boards[0], dict):
                board_res = boards[0]
                canvas_ops = board_res.get("canvas_ops") or {}
                geom_bundle = self.studio_geometry(resolved, pcb_index=pcb_index)
                review_board = geom_bundle["audit"]
                before_geom = geom_bundle["geometry"]
                after_geom, diff_meta = apply_canvas_ops_to_geometry(before_geom, canvas_ops)
                resp["studio_preview"] = {
                    "ok": True,
                    "command": command,
                    "project": resolved,
                    "pcb_index": geom_bundle["pcb_index"],
                    "options": dict(intent.options),
                    "execution_token": result.get("execution_token"),
                    "write_scope": write_scope,
                    "result": result,
                    "summary": board_res.get("summary") or {},
                    "canvas_ops": canvas_ops,
                    "before_geometry": before_geom,
                    "after_geometry": after_geom,
                    "diff_meta": diff_meta,
                    # Provenance diff view (same builder as /api/studio/preview).
                    "diff_view": build_ops_diff_view(canvas_ops, command=command, mode="preview"),
                    "has_changes": bool(has_canvas_ops),
                    "elapsed_ms": resp["elapsed_ms"],
                    "notices": list(resp["notices"]),
                }
        if write_scope is not None and review_others:
            if review_board is None:
                target = live_snap.manifest_path if live_snap else resolved
                review_board = services.build_audit_report(target, vendor="rules", pcb_index=pcb_index)["boards"][0]
            notes = [r for r in review_board["recommendations"] if r["module"] in ("M2", "M3", "M4", "M5")]
            resp["review_notes"] = [{"module": r["module"], "priority": r["priority"],
                                     "title": r["title"], "reason": r["reason"]} for r in notes]
            resp["reply"] += "\n原板其他问题（仅建议）：" + ("" if notes else "未发现其他整改项。")
            for note in notes[:3]:
                resp["reply"] += f"\n{note['priority']} · {note['module']} {note['title']}"
            if len(notes) > 3:
                resp["reply"] += f"\n另有 {len(notes) - 3} 项，详见诊断报告。"
        if live_snap is not None:
            resp["live_snapshot_id"] = live_snap.snapshot_id
            resp["live_snapshot"] = live_snap.to_public_dict()
            # LC-07/LC-08: stamp every live canvas_ops payload with the
            # snapshot's PCB identity and a fresh idempotency batch id, so
            # the apply side can refuse cross-board applies and safely
            # replay a lost response instead of re-creating strings/lines.
            pending = self._stamp_live_canvas_ops(live_snap, result)
            # LC-12: pin the before-snapshot while its op is still pending
            # so FIFO eviction cannot drop the compare baseline. The pin is
            # released when the snapshot is deleted / cleaned up.
            if pending:
                self.live_snapshots.pin_snapshot(live_snap.snapshot_id)
        return resp

    def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Direct command execution (quick-action buttons and "confirm write-back")."""
        command = str(payload.get("command", "")).lower()
        if command not in COMMAND_SPECS:
            raise ValueError(f"未知命令：{command}")
        errors: list[str] = []
        raw = payload.get("options") or {}
        kwargs = apply_flags(command, raw, errors) if any(str(k).startswith("--") for k in raw) else dict(raw)
        if payload.get("egress_confirmation_ids"):
            kwargs.setdefault("egress_confirmation_ids", payload["egress_confirmation_ids"])
        intent = Intent(command=command, options=kwargs, source="button", errors=errors)
        model_id = str(payload.get("model") or RULES_MODEL_ID)
        return self._respond(
            intent,
            payload.get("project"),
            bool(payload.get("dry_run", True)),
            [],
            model_id=model_id,
        )

    def advise(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Generate targeted remediation advice for M2/M3/M4/M5 using real audit data (+ optional LLM)."""
        resolved = self.resolve_project(payload.get("project"), None)
        if not resolved:
            raise ValueError("请先选择工程后再生成整改方案")
        live_snap = self._resolve_live_snapshot(resolved)
        focus = str(payload.get("focus") or "M3").upper()
        model_id = str(payload.get("model") or RULES_MODEL_ID)
        confirm_ids = self._egress_ids(payload.get("egress_confirmation_ids"))
        target = live_snap.manifest_path if live_snap is not None else resolved
        vendor, notices, pcbs, manifest = self._preflight_project_egress(
            "advise", target, model_id, None, confirm_ids)
        if manifest is not None:
            result = self._egress_required_result([manifest], "advise")
            return {**result, "project": resolved, "result": result,
                    "dry_run": True, "pending_write": False,
                    "live_mode": live_snap is not None,
                    "intent": {"command": "advise", "source": "rules"}}
        endpoint = _find_endpoint(vendor) if vendor != RULES_MODEL_ID else None
        egress_info: dict[str, Any] = {"status": "offline_rules", "manifest": None}
        if endpoint is not None:
            endpoint, egress_info = services._egress_gate(
                endpoint, purpose="advise",
                pcbs=pcbs if pcbs is not None else (self._project_pcbs(target) or []),
                egress_confirmation_ids=confirm_ids,
                audit_log=self.audit_log, entrypoint="bridge",
                consent_store=self.consent_store)
            if egress_info.get("notice"):
                notices.append(str(egress_info["notice"]))

        t0 = time.perf_counter()
        if live_snap is not None:
            for w in live_snap.warnings:
                if w and w not in notices:
                    notices.append(w)
            audit_report = services.build_audit_report(
                live_snap.manifest_path,
                pcb_index=live_snap.active_pcb_index,
                pcb_title=live_snap.active_pcb_title,
            )
        else:
            audit_report = services.build_audit_report(resolved)
        boards = audit_report.get("boards") or []
        if not boards:
            raise ValueError("工程中未找到 PCB 文件")
        advice = generate_focused_advice(boards[0], focus, endpoint=endpoint)
        advice["egress"] = egress_info
        notices.extend(advice.get("notices") or [])
        reply = advice.get("llm_advice") or f"已基于真实体检数据生成「{advice['title']}」（共 {len(advice['steps'])} 条操作建议）。"
        resp: dict[str, Any] = {
            "ok": True,
            "reply": reply,
            "command": "advise",
            "intent": {"command": "advise", "source": "llm" if advice["source"] != "rules" else "rules"},
            "project": resolved,
            "result": advice,
            "dry_run": True,
            "pending_write": False,
            "live_mode": live_snap is not None,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000),
            "notices": notices,
        }
        if live_snap is not None:
            resp["live_snapshot_id"] = live_snap.snapshot_id
        return resp

    def chat(self, payload: dict[str, Any]) -> dict[str, Any]:
        message = str(payload.get("message", "")).strip()
        if not message:
            raise ValueError("消息为空")
        model_id = str(payload.get("model") or RULES_MODEL_ID)
        # Yolo is removed: chat is always a preview; writes require the
        # preview-confirmed execution token path.
        dry_run = True
        notices: list[str] = []
        confirm_ids = self._egress_ids(payload.get("egress_confirmation_ids"))

        query = parse_focus_query(message)
        if query is not None:
            project = self.resolve_project(payload.get("project"), None)
            reply = {"ok": True, "command": None, "project": project, "pending_write": False,
                     "pending_live_apply": False, "intent": Intent(None).to_dict(), "notices": []}
            if not project:
                return {**reply, "reply": "请先选择一块 PCB。"}
            live = self._resolve_live_snapshot(project)
            index = payload.get("pcb_index")
            if index is None and live is not None:
                index = live.active_pcb_index
            try:
                data = diagnose(live.manifest_path if live else project, int(index) if index is not None else None,
                                query, payload.get("diagnosis_context"))
            except ValueError as exc:
                return {**reply, "reply": str(exc)}
            return {**reply, "reply": data["summary"], "diagnosis": data}

        scope = parse_chat_scope(message)
        if scope is not None:
            project = self.resolve_project(payload.get("project"), None)
            options: dict[str, Any] = {}
            reason = scope.reason
            index = payload.get("pcb_index")
            live = self._resolve_live_snapshot(project) if project else None
            if index is None and live is not None:
                index = live.active_pcb_index
            if scope.command == "silkscreen":
                pcbs = self._project_pcbs(live.manifest_path if live else project) if project else None
                if not pcbs or (index is None and len(pcbs) != 1):
                    reason = "请先选择一块 PCB，再限定丝印范围。"
                else:
                    index = int(index or 0)
                    if not 0 <= index < len(pcbs):
                        raise ValueError("所选 PCB 序号超出工程范围。")
                    try:
                        options["only_designators"] = resolve_silk_targets(pcbs[index], scope.targets)
                    except ValueError as exc:
                        reason = str(exc)
            if reason:
                return {"ok": True, "reply": reason, "command": None, "pending_write": False,
                        "pending_live_apply": False, "intent": Intent(None).to_dict(), "notices": []}
            return self._respond(Intent(scope.command, options=options), project, True, notices,
                                 model_id=RULES_MODEL_ID, pcb_index=int(index) if index is not None else None,
                                 review_others=scope.review,
                                 include_studio_preview=bool(payload.get("include_studio_preview")))
        if message.startswith("/"):
            intent = parse_slash_command(message)
        elif model_id != RULES_MODEL_ID:
            endpoint = _find_endpoint(model_id)
            if endpoint is not None and not endpoint.is_local and is_endpoint_configured(endpoint):
                # Chat routing sends the typed message verbatim: its own
                # manifest/purpose, confirmed before any request.  The
                # command's project-data manifest is confirmed separately
                # in execute() preflight (two-step, ids accumulate).
                resolved_proj = self.resolve_project(payload.get("project"), None)
                live_snap = self._resolve_live_snapshot(resolved_proj) if resolved_proj else None
                target = live_snap.manifest_path if live_snap is not None else resolved_proj
                pcbs = self._project_pcbs(target) if target else []
                manifest = manifest_for_endpoint(
                    endpoint, purpose="chat_routing",
                    project_fingerprint=(fingerprint_paths([b.pcb_path for b in pcbs])
                                         if pcbs else "no-project"),
                    counts={"messages": 1, "characters": len(message)})
                decision = authorize_egress(
                    manifest, confirmation_ids=confirm_ids,
                    entrypoint="bridge", audit_log=self.audit_log,
                    consent_store=self.consent_store)
                if not decision["allowed"]:
                    result = self._egress_required_result([manifest], "chat")
                    return {**result, "command": None, "project": resolved_proj,
                            "result": result,
                            "intent": {"command": None, "source": "rules"}}
                endpoint = authorized_endpoint(endpoint, decision)
            try:
                if endpoint is None:
                    raise RuntimeError(f"未知模型 {model_id}")
                if endpoint.is_local:
                    ok, msg = probe_local_service(endpoint, timeout=0.6)
                    if not ok:
                        raise RuntimeError(f"本地 OpenAI 兼容服务不可达：{msg}")
                elif not is_endpoint_configured(endpoint):
                    raise RuntimeError(f"未配置 {ENV_LLM_API_KEY}")
                intent = route_with_llm(message, endpoint)
            except Exception as exc:  # network / key / JSON errors -> offline fallback
                notices.append(f"大模型调用失败，已回退规则引擎：{redact_secrets(str(exc))}")
                intent = route_by_rules(message)
        else:
            intent = route_by_rules(message)
        if confirm_ids:
            intent.options.setdefault("egress_confirmation_ids", confirm_ids)

        if intent.command is None:
            reply = intent.reply or (
                "；".join(intent.errors) if intent.errors else "我没太理解你的需求。\n" + help_text()
            )
            return {"ok": True, "reply": reply, "command": None, "intent": intent.to_dict(), "notices": notices}
        pcb_idx_raw = payload.get("pcb_index")
        pcb_idx = int(pcb_idx_raw) if pcb_idx_raw is not None else None
        return self._respond(
            intent,
            payload.get("project"),
            dry_run,
            notices,
            model_id=model_id,
            include_studio_preview=bool(payload.get("include_studio_preview", False)),
            pcb_index=pcb_idx,
        )

    # ---- Studio Phase 1 endpoints --------------------------------------
    def _studio_board_audit_dict(self, snap: Any, *, m6_summary: dict[str, Any] | None = None) -> dict[str, Any]:
        pcb = snap.pcb
        board_summary = {
            "pcb_title": pcb.title,
            "stats": {
                "components": len(pcb.components),
                "tracks": len(pcb.tracks),
                "vias": len(pcb.vias),
                "pours": len(pcb.pours),
                "nets": len(pcb.nets),
            },
            "M1_silkscreen_audit": snap.silk.to_dict(),
            "M2_right_acute_angles": {
                "total": len(snap.angles),
                "acute_count": sum(1 for a in snap.angles if a.severity == "ACUTE"),
                "right_angle_count": sum(1 for a in snap.angles if a.severity == "RIGHT_ANGLE"),
                "chamferable_count": sum(1 for a in snap.angles if not a.is_branch),
                "branch_acute_count": sum(1 for a in snap.angles if a.is_branch),
                "samples": [a.to_dict() for a in snap.angles[:10]],
            },
            "M3_decoupling_audit": snap.decouple.to_dict(),
            "M4_diff_pairs": [d.to_dict() for d in snap.diff_audit.pairs],
            "M4_diff_pair_audit": snap.diff_audit.to_dict(),
            "M5_ground_system": snap.ground.to_dict(),
        }
        if m6_summary is not None:
            board_summary["M6_multilayer"] = m6_summary
        board_summary["recommendations"] = services.build_board_recommendations(board_summary)
        return board_summary

    def _build_studio_cross_module(
        self,
        pcb: Any,
        snap: Any,
        board_sch: Any,
        finding_col: Any,
        ctx_out: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
        return services.build_board_cross_module_bundle(
            pcb, snap, board_sch, finding_col, ctx_out,
        )

    def _studio_example_geometry(self, slug: str) -> dict[str, Any]:
        """Load a downloaded KiCad example onto the Studio canvas (read-only)."""
        from layout_polish.examples_fetch import example_activation
        from layout_polish.parser.kicad_pcb import parse_kicad_pcb_file

        activation = example_activation(slug, cache_dir=self.examples_cache_dir)
        pcb, parse_report = parse_kicad_pcb_file(activation["design_file"])
        snap = services._audit_single_snapshot(pcb, None, endpoint=None)
        ctx_out: dict[str, Any] = {}
        finding_col = collect_findings(
            pcb,
            None,
            endpoint=None,
            include_m6=True,
            silk_audit=snap.silk,
            angles=snap.angles,
            decouple_audit=snap.decouple,
            diff_audit=snap.diff_audit,
            ground_audit=snap.ground,
            _audit_context_out=ctx_out,
        )
        findings_dict, agg_dict, m6_summary = self._build_studio_cross_module(
            pcb, snap, None, finding_col, ctx_out,
        )
        geom = serialize_pcb_geometry(
            pcb,
            silk_audit=snap.silk,
            angles=snap.angles,
            decouple_audit=snap.decouple,
            diff_audit=snap.diff_audit,
            ground_audit=snap.ground,
            findings=finding_col,
        )
        return {
            "ok": True,
            "project": activation["project_ref"],
            "project_name": activation["name"],
            "pcb_count": 1,
            "pcb_index": 0,
            "pcb_titles": [pcb.title],
            "geometry": geom,
            "audit": self._studio_board_audit_dict(snap, m6_summary=m6_summary),
            "findings": findings_dict,
            "cross_module": agg_dict,
            "schematic_stats": None,
            "snapshots": [],
            "compare_geometry": None,
            "notices": [
                "已启用第三方 KiCad 示例板：当前为只读查看与离线体检，"
                "不会修改示例文件，也不能写回嘉立创工程。"
            ],
            "egress": {"status": "offline_rules", "manifest": None},
            "egress_confirmation_required": False,
            "egress_manifest": None,
            "example": activation,
            "parse_report": parse_report.to_dict(),
            "read_only": True,
        }

    def studio_geometry(
        self,
        project: str | None,
        *,
        pcb_index: int | None = None,
        compare_snapshot: str | None = None,
        vendor: str = RULES_MODEL_ID,
        egress_confirmation_ids: Any = None,
    ) -> dict[str, Any]:
        resolved = self.resolve_project(project, None)
        if not resolved:
            raise ValueError("请先选择或导入工程")
        if resolved.startswith(EXAMPLE_PROJECT_PREFIX):
            return self._studio_example_geometry(
                resolved[len(EXAMPLE_PROJECT_PREFIX):].strip())
        live_snap = self._resolve_live_snapshot(resolved)
        target_path: str | Path = live_snap.manifest_path if live_snap is not None else resolved
        eff_pcb_idx = live_snap.active_pcb_index if (live_snap is not None and pcb_index is None) else pcb_index

        proj = load_eprj3_project(target_path)
        if not proj.pcbs:
            raise FileNotFoundError(f"工程 {resolved} 中未找到 PCB 文件")

        eff_vendor, v_notices = self._effective_vendor(vendor, None)
        endpoint = None if eff_vendor == RULES_MODEL_ID else resolve_endpoint(eff_vendor)
        egress_info: dict[str, Any] = {"status": "offline_rules", "manifest": None}
        if endpoint is not None:
            # Geometry must still load offline: unconfirmed cloud falls
            # back to rules geometry and carries the manifest for the
            # UI to confirm + reload (never blocks the canvas).
            endpoint, egress_info = services._egress_gate(
                endpoint, purpose="audit_semantics", pcbs=proj.pcbs,
                egress_confirmation_ids=self._egress_ids(egress_confirmation_ids),
                audit_log=self.audit_log, entrypoint="bridge",
                consent_store=self.consent_store)
            if egress_info.get("notice"):
                v_notices.append(str(egress_info["notice"]))

        sel_idx = 0 if eff_pcb_idx is None else int(eff_pcb_idx)
        if sel_idx < 0 or sel_idx >= len(proj.pcbs):
            raise ValueError(f"pcb_index 超出范围：{sel_idx}（有效范围 0..{len(proj.pcbs) - 1}）")
        pcb = proj.pcbs[sel_idx]

        # Per-board schematic (same pairing as the audit report): the merged
        # schematic misresolves chips on multi-board projects (Lin Hai
        # main-board connector U4 as an ME6210 LDO). Falls back to merged
        # when the board does not pair; single-board projects unchanged.
        board_sch = services._board_schematic(proj, pcb)
        with board_context(pcb):
            snap = services._audit_single_snapshot(pcb, board_sch, endpoint=endpoint)
            ctx_out: dict[str, Any] = {}
            finding_col = collect_findings(
                pcb,
                board_sch,
                endpoint=endpoint,
                include_m6=True,
                silk_audit=snap.silk,
                angles=snap.angles,
                decouple_audit=snap.decouple,
                diff_audit=snap.diff_audit,
                ground_audit=snap.ground,
                _audit_context_out=ctx_out,
            )
            findings_dict, agg_dict, m6_summary = self._build_studio_cross_module(
                pcb, snap, board_sch, finding_col, ctx_out,
            )
            geom = serialize_pcb_geometry(
                pcb,
                silk_audit=snap.silk,
                angles=snap.angles,
                decouple_audit=snap.decouple,
                diff_audit=snap.diff_audit,
                ground_audit=snap.ground,
                findings=finding_col,
            )
        audit_dict = self._studio_board_audit_dict(snap, m6_summary=m6_summary)

        compare_geom: dict[str, Any] | None = None
        if compare_snapshot and live_snap is None:
            snap_file = self.studio_workspace.resolve_snapshot(resolved, compare_snapshot)
            cmp_pcb = load_pcb_file(snap_file)
            # The snapshot PCB pairs by its own designator set, same as a
            # project PCB; it is never assumed to be proj.pcbs[sel_idx].
            cmp_snap = services._audit_single_snapshot(cmp_pcb, services._board_schematic(proj, cmp_pcb), endpoint=endpoint)
            compare_geom = serialize_pcb_geometry(
                cmp_pcb,
                silk_audit=cmp_snap.silk,
                angles=cmp_snap.angles,
                decouple_audit=cmp_snap.decouple,
                diff_audit=cmp_snap.diff_audit,
                ground_audit=cmp_snap.ground,
            )

        snapshots = [] if live_snap is not None else self.studio_workspace.list_snapshots(resolved)
        state_snap = build_project_state_snapshot(
            pcb_paths=[] if live_snap is not None else [Path(pcb.pcb_path)],
            board_title=pcb.title,
            entrypoint="studio",
            audit_log=self.audit_log,
            live_snapshot=live_snap,
            live_state_store=self.live_state_store if live_snap is not None else None,
            live_link_store=self.live_link if live_snap is not None else None,
        )
        return {
            "ok": True,
            "project": resolved,
            "project_name": proj.name,
            "pcb_count": len(proj.pcbs),
            "pcb_index": sel_idx,
            "pcb_titles": [p.title for p in proj.pcbs],
            "geometry": geom,
            "audit": audit_dict,
            "findings": findings_dict,
            "cross_module": agg_dict,
            "schematic_stats": proj.schematic.stats() if proj.schematic is not None else None,
            "snapshots": snapshots,
            "state_snapshot": state_snap.to_dict(),
            "compare_geometry": compare_geom,
            "notices": v_notices,
            "egress": egress_info,
            "egress_confirmation_required": egress_info.get("status") == "confirmation_required_fallback_rules",
            "egress_manifest": egress_info.get("manifest"),
        }

    def studio_snapshots(self, project: str | None) -> dict[str, Any]:
        resolved = self.resolve_project(project, None)
        if not resolved:
            raise ValueError("请先选择工程")
        if resolved.startswith(EXAMPLE_PROJECT_PREFIX):
            return {"ok": True, "project": resolved, "snapshots": []}
        live_snap = self._resolve_live_snapshot(resolved)
        if live_snap is not None:
            return {"ok": True, "project": resolved, "snapshots": []}
        return {
            "ok": True,
            "project": resolved,
            "snapshots": self.studio_workspace.list_snapshots(resolved),
        }

    def studio_restore_snapshot(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /api/studio/snapshots/restore — safely restore a validated ``.epcb2.bak``."""
        resolved = self.resolve_project(payload.get("project"), None)
        if not resolved:
            raise ValueError("请先选择工程")
        if resolved.startswith(EXAMPLE_PROJECT_PREFIX):
            raise ValueError("第三方 KiCad 示例板为只读启用，没有可恢复的工程快照。")
        if self._resolve_live_snapshot(resolved) is not None:
            raise ValueError("当前为实时画布快照，不支持本地磁盘恢复；请在嘉立创工作台核对或使用对账")
        snapshot_id = str(payload.get("snapshot_id") or payload.get("snapshot") or "").strip()
        if not snapshot_id:
            raise ValueError("恢复快照需要 snapshot_id")
        res = self.studio_workspace.restore_snapshot(
            resolved,
            snapshot_id,
            lceda_bin=self.lceda_bin,
            audit_log=self.audit_log,
            allow_active_session=bool(payload.get("allow_active_session", False)),
            entrypoint="studio",
            request_id=str(payload.get("request_id") or "").strip() or None,
            expected_fingerprint=str(payload.get("expected_fingerprint") or "").strip() or None,
        )
        pcb_index = self._payload_pcb_index(payload)
        if not res.get("ok"):
            snap_env = self.state_snapshot({"project": resolved, "pcb_index": pcb_index}).get("state_snapshot")
            return {**res, "project": resolved, "state_snapshot": res.get("state_snapshot") or snap_env}
        geom_bundle = self.studio_geometry(resolved, pcb_index=pcb_index)
        return {
            **res,
            "project": resolved,
            "pcb_index": geom_bundle["pcb_index"],
            "geometry": geom_bundle["geometry"],
            "audit": geom_bundle["audit"],
            "findings": geom_bundle.get("findings"),
            "snapshots": geom_bundle["snapshots"],
            "state_snapshot": res.get("state_snapshot") or geom_bundle.get("state_snapshot"),
        }

    def studio_import_epro2(self, payload: dict[str, Any]) -> dict[str, Any]:
        filename = str(payload.get("filename") or "board.epro2")
        content_b64 = str(payload.get("content_base64") or "")
        project_name = payload.get("project_name")
        # P1-13: Studio import sanitizes by default, same policy as
        # CLI/MCP; retain-original requires explicit sanitize=false.
        sanitize = bool(payload.get("sanitize", True))
        imported = self.studio_workspace.import_epro2_base64(
            filename,
            content_b64,
            project_name=str(project_name) if project_name else None,
            sanitize=sanitize,
            sanitize_tier=str(payload.get("sanitize_tier") or "local"),
        )
        proj_entry = imported["project"]
        proj_dir = str(proj_entry["path"])
        if proj_dir not in self.recent_paths:
            self.recent_paths.insert(0, proj_dir)
        return {"ok": True, **imported}

    @staticmethod
    def _normalize_studio_opts(
        command: str,
        payload: dict[str, Any],
        pcb_index: int | None,
    ) -> dict[str, Any]:
        raw_opts = dict(payload.get("options") or {})
        if pcb_index is not None:
            raw_opts.setdefault("pcb_index", pcb_index)
        if payload.get("egress_confirmation_ids"):
            raw_opts.setdefault("egress_confirmation_ids", payload["egress_confirmation_ids"])
        for common_key in ("expected_fingerprint", "request_id"):
            if common_key in payload and payload[common_key] is not None and common_key not in raw_opts:
                raw_opts[common_key] = payload[common_key]
        if command == "selective-fix":
            for key in (
                "finding_ids",
                "select_all_fixable",
                "skip_ids",
                "allow_unvalidated_write",
                "keep_partial_success",
                "verify_drc",
                "repair_mode",
                "auto_level",
                "manual_switches",
                "layout_gate_approved",
                "layout_gate_approved_hashes",
                "permission_mode",
                "permission_session_id",
                "human_decisions",
                "include_m6",
                "request_id",
            ):
                if key in payload and payload[key] is not None and key not in raw_opts:
                    raw_opts[key] = payload[key]
        return raw_opts

    @staticmethod
    def _collect_selective_batches(board_res: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        live_batches = board_res.get("canvas_ops_batches") or []
        batches: list[dict[str, Any]] = [
            dict(b) for b in live_batches
            if isinstance(b, dict) and isinstance(b.get("canvas_ops"), dict)
        ]
        if not batches:
            for b in board_res.get("batches") or []:
                if isinstance(b, dict) and isinstance(b.get("preview_canvas_ops"), dict):
                    batches.append({
                        "command": b.get("command") or "",
                        "finding_ids": list(b.get("finding_ids") or []),
                        "canvas_ops": b["preview_canvas_ops"],
                    })
        if len(batches) == 1:
            return batches, batches[0]["canvas_ops"]
        merged: dict[str, Any] = {
            "command": "selective-fix",
            "modify_attributes": [],
            "create_strings": [],
            "modify_lines": [],
            "create_lines": [],
            "create_vias": [],
            "total_ops": 0,
        }
        for batch in batches:
            ops = batch.get("canvas_ops") or {}
            for key in ("modify_attributes", "create_strings", "modify_lines", "create_lines", "create_vias"):
                if isinstance(ops.get(key), list):
                    merged[key].extend(ops[key])
            merged["total_ops"] += int(ops.get("total_ops") or 0)
            if not merged.get("pcb_uuid") and ops.get("pcb_uuid"):
                merged["pcb_uuid"] = ops["pcb_uuid"]
        return batches, merged

    @staticmethod
    def _apply_selective_preview_geometry(
        before_geom: dict[str, Any],
        batches: list[dict[str, Any]],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        if not batches:
            return apply_canvas_ops_to_geometry(before_geom, {})
        if len(batches) == 1:
            return apply_canvas_ops_to_geometry(before_geom, batches[0].get("canvas_ops") or {})
        cur_geom = before_geom
        moved_designators: list[Any] = []
        added_strings: list[Any] = []
        modified_tracks: list[Any] = []
        added_tracks: list[Any] = []
        added_vias: list[Any] = []
        for batch in batches:
            cur_geom, step_diff = apply_canvas_ops_to_geometry(cur_geom, batch.get("canvas_ops") or {})
            moved_designators.extend(step_diff.get("moved_designators") or [])
            added_strings.extend(step_diff.get("added_strings") or [])
            modified_tracks.extend(step_diff.get("modified_tracks") or [])
            added_tracks.extend(step_diff.get("added_tracks") or [])
            added_vias.extend(step_diff.get("added_vias") or [])
        diff_meta = {
            "moved_designators": moved_designators,
            "added_strings": added_strings,
            "modified_tracks": modified_tracks,
            "added_tracks": added_tracks,
            "added_vias": added_vias,
            "summary": {
                "moved_count": len(moved_designators),
                "added_strings_count": len(added_strings),
                "modified_tracks_count": len(modified_tracks),
                "added_tracks_count": len(added_tracks),
                "added_vias_count": len(added_vias),
            },
        }
        return cur_geom, diff_meta

    def studio_preview(self, payload: dict[str, Any]) -> dict[str, Any]:
        command = str(payload.get("command") or "").strip().lower()
        if command not in ("silkscreen", "pin-labels", "chamfer", "gnd-vias", "selective-fix"):
            raise ValueError(
                f"Studio 预演仅支持 silkscreen / pin-labels / chamfer / gnd-vias / selective-fix，收到：{command}"
            )
        resolved = self.resolve_project(payload.get("project"), None)
        if not resolved:
            raise ValueError("请先选择或导入工程")

        pcb_index_raw = payload.get("pcb_index")
        pcb_index = int(pcb_index_raw) if pcb_index_raw is not None else None
        raw_opts = self._normalize_studio_opts(command, payload, pcb_index)
        model_id = str(payload.get("model") or RULES_MODEL_ID)
        notices: list[str] = []

        t0 = time.perf_counter()
        res = self.execute(
            command,
            resolved,
            raw_opts,
            dry_run=True,
            model_id=model_id,
            notices=notices,
        )
        if isinstance(res, dict) and res.get("egress_confirmation_required"):
            return {**res, "project": resolved, "result": res, "notices": notices}
        if isinstance(res, dict) and res.get("ok") is False:
            return {**res, "command": command, "project": resolved, "result": res, "notices": notices}
        boards = res.get("boards") or []
        if not boards:
            raise ValueError("未获取到板卡优化结果")
        board_res = boards[0]

        # D-S2-03: a live preview runs through execute() directly and
        # used to bypass _respond's stamping, so canvas_ops.pcb_uuid came
        # back empty and live_link_submit_apply refused it as
        # inconsistent. Stamp from the registered snapshot, exactly like
        # _respond does (pcb_uuid + batch_id + payload_hash, batch
        # registered server-side, snapshot pinned while the op is pending).
        live_snap = self._resolve_live_snapshot(resolved)
        if live_snap is not None:
            if self._stamp_live_canvas_ops(live_snap, res):
                self.live_snapshots.pin_snapshot(live_snap.snapshot_id)

        geom_bundle = self.studio_geometry(resolved, pcb_index=pcb_index)
        before_geom = geom_bundle["geometry"]
        findings_list = (geom_bundle.get("findings") or {}).get("findings") or []

        if command == "selective-fix":
            batches, canvas_ops = self._collect_selective_batches(board_res)
            after_geom, diff_meta = self._apply_selective_preview_geometry(before_geom, batches)
            diff_view = build_selective_diff_view_from_board(
                board_res, findings_list, source_label="selective-preview",
            )
            summary: dict[str, Any] = {
                "selected_count": len(board_res.get("selected") or []),
                "skipped_count": len(board_res.get("skipped") or []),
                "batches_count": len(board_res.get("batches") or []),
                "total_ops": int(canvas_ops.get("total_ops") or 0),
                "results": list(board_res.get("results") or []),
            }
        else:
            batches = []
            canvas_ops = board_res.get("canvas_ops") or {}
            after_geom, diff_meta = apply_canvas_ops_to_geometry(before_geom, canvas_ops)
            diff_view = build_ops_diff_view(canvas_ops, command=command, mode="preview")
            summary = board_res.get("summary") or {}

        resp: dict[str, Any] = {
            "ok": True,
            "command": command,
            "project": resolved,
            "pcb_index": geom_bundle["pcb_index"],
            "result": res,
            "summary": summary,
            "canvas_ops": canvas_ops,
            "before_geometry": before_geom,
            "after_geometry": after_geom,
            "diff_meta": diff_meta,
            # Provenance diff view: renders exactly the ops this preview
            # generated (before -> after, grouped by op type or finding).
            # No second board state is read and nothing is inferred.
            "diff_view": diff_view,
            "execution_token": res.get("execution_token"),
            "ops_hash": res.get("ops_hash"),
            "baseline_fingerprint": res.get("baseline_fingerprint") or (geom_bundle.get("state_snapshot") or {}).get("current_fingerprint"),
            "state_snapshot": res.get("state_snapshot") or geom_bundle.get("state_snapshot"),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000),
            "notices": notices,
        }
        if command == "selective-fix":
            resp["board"] = board_res
            resp["findings"] = geom_bundle.get("findings")
            resp["canvas_ops_batches"] = batches
        if live_snap is not None:
            resp["live_snapshot_id"] = live_snap.snapshot_id
            resp["live_snapshot"] = live_snap.to_public_dict()
        return resp

    def studio_apply(self, payload: dict[str, Any]) -> dict[str, Any]:
        command = str(payload.get("command") or "").strip().lower()
        if command not in ("silkscreen", "pin-labels", "chamfer", "gnd-vias", "selective-fix"):
            raise ValueError(
                f"Studio 写回仅支持 silkscreen / pin-labels / chamfer / gnd-vias / selective-fix，收到：{command}"
            )
        resolved = self.resolve_project(payload.get("project"), None)
        if not resolved:
            raise ValueError("请先选择或导入工程")
        live_snap = self._resolve_live_snapshot(resolved)
        if live_snap is not None:
            raise ValueError("当前为画布快照，无法写回本地磁盘；请切换到本地或导入的 .eprj3 工程")

        pcb_index_raw = payload.get("pcb_index")
        pcb_index = int(pcb_index_raw) if pcb_index_raw is not None else None
        raw_opts = self._normalize_studio_opts(command, payload, pcb_index)
        model_id = str(payload.get("model") or RULES_MODEL_ID)
        notices: list[str] = []
        token = payload.get("execution_token") or raw_opts.get("execution_token")
        if not token:
            return {"ok": False, "error_code": "AUTHORIZATION_TOKEN_MISSING",
                    "error": "未改盘：Studio 写回必须携带预演签发的 execution_token，请先预演确认。",
                    "command": command, "project": resolved}
        from layout_polish.execution_token import ops_hash as _ops_hash
        from layout_polish.execution_token import token_nonce as _nonce
        from layout_polish.execution_token import token_binding as _token_binding
        from layout_polish.execution_token import verify_token as _verify_token
        if _nonce(str(token)) in self._used_token_nonces or is_token_nonce_consumed(str(token)):
            snap_env = self.state_snapshot({"project": resolved, "pcb_index": pcb_index}).get("state_snapshot")
            return {"ok": False, "error_code": "AUTHORIZATION_TOKEN_REPLAYED",
                    "error": "未改盘：执行令牌已使用过（重放拒绝），请重新预演。",
                    "command": command, "project": resolved, "state_snapshot": snap_env}
        expected_fp = str(raw_opts.get("expected_fingerprint") or payload.get("expected_fingerprint") or "").strip()
        if expected_fp:
            snap_check = self.state_snapshot({"project": resolved, "pcb_index": pcb_index})
            cur_fp = str(snap_check.get("current_fingerprint") or "")
            if cur_fp and expected_fp != cur_fp:
                return {"ok": False, "error_code": "PCB_CHANGED",
                        "error": "未改盘：工程 PCB 指纹已变化，与预期基线不一致，请重新预演确认。",
                        "expected_fingerprint": expected_fp, "current_fingerprint": cur_fp,
                        "command": command, "project": resolved,
                        "state_snapshot": snap_check.get("state_snapshot")}
        # Recompute the preview on current state and compare ops hash with
        # the approved token before any write (P0-1).
        preview_opts = {k: v for k, v in raw_opts.items() if k not in ("expected_fingerprint", "request_id")}
        preview_res = self.execute(command, resolved, preview_opts,
                                   dry_run=True, model_id=model_id, notices=[])
        if isinstance(preview_res, dict) and preview_res.get("egress_confirmation_required"):
            return {**preview_res, "project": resolved, "result": preview_res}
        if command == "silkscreen" and "only_designators" in raw_opts:
            silk_scope_preview(preview_res, raw_opts["only_designators"])
        preview_token = preview_res.get("execution_token") if isinstance(preview_res, dict) else None
        rebuilt_binding = _token_binding(preview_token)
        if rebuilt_binding is None:
            return {"ok": False, "error_code": "AUTHORIZATION_STALE",
                    "error": "未改盘：无法重建当前预演的授权绑定，请重新预演确认。",
                    "command": command, "project": resolved}
        ok_tok, code_tok = _verify_token(
            str(token), {**rebuilt_binding, "ops_hash": _ops_hash(preview_res)})
        if not ok_tok:
            return {"ok": False, "error_code": code_tok,
                    "error": f"未改盘：批准的预演与当前重算不一致（{code_tok}），请重新预演。",
                    "command": command, "project": resolved}
        before_findings: list[dict[str, Any]] = []
        if command == "selective-fix":
            pre_bundle = self.studio_geometry(resolved, pcb_index=pcb_index)
            before_findings = list((pre_bundle.get("findings") or {}).get("findings") or [])
        raw_opts["execution_token"] = str(token)
        raw_opts["require_execution_token"] = True

        t0 = time.perf_counter()
        res = self.execute(
            command,
            resolved,
            raw_opts,
            dry_run=False,
            model_id=model_id,
            notices=notices,
        )
        boards_check = res.get("boards") or []
        if res.get("ok") is False:
            out_err: dict[str, Any] = {**res, "command": command, "project": resolved}
            if command == "selective-fix" and boards_check and isinstance(boards_check[0], dict):
                out_err["board"] = boards_check[0]
                out_err["diff_view"] = build_selective_diff_view_from_board(
                    boards_check[0], before_findings, source_label="selective-apply",
                )
            return out_err
        blocked_board = next(
            (
                b for b in boards_check
                if isinstance(b, dict)
                and b.get("error_code")
                and b.get("status") in ("BLOCKED", "FAILED")
            ),
            None,
        )
        if blocked_board is not None:
            return {
                "ok": False,
                "error_code": blocked_board["error_code"],
                "error": blocked_board.get("error") or f"未改盘：{blocked_board['error_code']}",
                "command": command,
                "project": resolved,
                "result": res,
            }
        self._used_token_nonces.add(_nonce(str(token)))
        self._annotate_writeback_warnings(
            command,
            resolved,
            res,
            is_dry_run=False,
            exec_notices=notices,
        )
        boards = res.get("boards") or []
        board_res = boards[0] if boards else {}
        geom_bundle = self.studio_geometry(resolved, pcb_index=pcb_index)
        if command == "selective-fix":
            diff_view = build_selective_diff_view_from_board(
                board_res, before_findings, source_label="selective-apply",
            )
            summary: dict[str, Any] = {
                "selected_count": len(board_res.get("selected") or []),
                "skipped_count": len(board_res.get("skipped") or []),
                "batches_count": len(board_res.get("batches") or []),
                "results": list(board_res.get("results") or []),
                "transaction": res.get("transaction"),
            }
        else:
            # Provenance diff view for what this apply actually wrote back.
            # Disk apply returns the same canvas_ops shape as preview; an
            # empty payload renders an empty view with its coverage intact.
            apply_ops = board_res.get("canvas_ops") or {}
            diff_view = build_ops_diff_view(apply_ops, command=command, mode="applied")
            summary = board_res.get("summary") or {}

        out: dict[str, Any] = {
            "ok": True,
            "command": command,
            "project": resolved,
            "pcb_index": geom_bundle["pcb_index"],
            "result": res,
            "summary": summary,
            "diff_view": diff_view,
            "geometry": geom_bundle["geometry"],
            "audit": geom_bundle["audit"],
            "findings": geom_bundle.get("findings"),
            "snapshots": geom_bundle["snapshots"],
            "state_snapshot": res.get("state_snapshot") or geom_bundle.get("state_snapshot"),
            "canonical_state": res.get("canonical_state") or (geom_bundle.get("state_snapshot") or {}).get("canonical_state"),
            "warnings": res.get("writeback_warnings") or [],
            "notices": notices,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000),
        }
        if command == "selective-fix":
            out["board"] = board_res
        return out

    def studio_diff(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Provenance diff view for records the caller already holds.

        POST /api/studio/diff — renders a diff view from a ``canvas_ops``
        payload or selective-fix records (findings / results / op
        batches). Pure rendering: no board is read, no audit runs,
        nothing is inferred. Empty or ambiguous payloads raise
        ValueError (HTTP 400); see ``diff_view.build_diff_view_from_payload``.
        """
        return {"ok": True, "diff_view": build_diff_view_from_payload(payload)}

    # ---- Studio T7 tools (SMT advisor + assembly drawing) --------------
    def _resolve_studio_target(
        self, project: str | None, pcb_index: int | None = None
    ) -> tuple[str, Path, int | None]:
        """Resolve a Studio project ref (disk path or ``live:<id>``) to a
        filesystem target plus effective PCB index (live snapshots pin
        their active board unless the caller overrides)."""
        resolved = self.resolve_project(project, None)
        if not resolved:
            raise ValueError("请先选择或导入工程")
        if resolved.startswith(EXAMPLE_PROJECT_PREFIX):
            raise ValueError(
                "当前是已启用的第三方 KiCad 示例板，只支持只读查看与体检；"
                "该操作需要自己的 .eprj3 工程。"
            )
        live_snap = self._resolve_live_snapshot(resolved)
        target_path = Path(live_snap.manifest_path) if live_snap is not None else Path(resolved)
        eff_idx = live_snap.active_pcb_index if (live_snap is not None and pcb_index is None) else pcb_index
        return resolved, target_path, eff_idx

    @staticmethod
    def _payload_pcb_index(payload: dict[str, Any]) -> int | None:
        raw = payload.get("pcb_index")
        if raw in (None, ""):
            return None
        try:
            return int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"pcb_index 非法：{raw}") from exc

    def studio_smt_cost(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST/GET /api/studio/smt-cost — read-only SMT savings advisor
        (static catalog snapshot; see checkers/smt_catalog provenance)."""
        resolved, target_path, eff_idx = self._resolve_studio_target(
            str(payload.get("project") or "").strip() or None,
            self._payload_pcb_index(payload),
        )
        res = services.run_smt_cost(target_path, pcb_index=eff_idx)
        return {**res, "project": resolved,
                "pcb_index": res.get("selected_pcb_index", eff_idx or 0)}

    def studio_assembly_export(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /api/studio/assembly-export — write the assembly drawing
        into the report directory and register it for /reports/<token>
        preview/download.  Never writes into the project directory."""
        resolved, target_path, eff_idx = self._resolve_studio_target(
            str(payload.get("project") or "").strip() or None,
            self._payload_pcb_index(payload),
        )
        side = str(payload.get("side") or "both").strip().lower()
        if side not in ("top", "bottom", "both"):
            raise ValueError(f"side 非法：{side}（支持 top / bottom / both）")
        fmt = str(payload.get("format") or "html").strip().lower()
        if fmt not in ("html", "svg"):
            raise ValueError(f"format 非法：{fmt}（支持 html / svg）")
        self.report_dir.mkdir(parents=True, exist_ok=True)
        stamp = int(time.time() * 1000)
        safe_stem = "".join(
            ch if ch.isalnum() or ch in ("_", "-") else "_"
            for ch in Path(target_path).stem
        )[:48] or "board"
        out_path = self.report_dir / f"{safe_stem}_{side}_{stamp}_assembly.{fmt}"
        res = services.run_assembly(
            target_path, out=out_path, side=side, format=fmt, pcb_index=eff_idx,
        )
        token = self._register_report(Path(res["output_path"]))
        return {
            **res,
            "project": resolved,
            "report_id": token,
            "report_url": f"/reports/{token}",
            "download_url": f"/reports/{token}?download=1",
        }

    # ---- Live Sync (read-only queue; writes via mailbox+token) ----------
    def live_sync_status(self, session_id: str | None = None) -> dict[str, Any]:
        return self.live_sync.get_status(session_id=session_id)

    def live_sync_register(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.live_sync.register_session(payload)

    def live_sync_push(self, payload: dict[str, Any]) -> dict[str, Any]:
        snap_payload = payload.get("snapshot") if isinstance(payload.get("snapshot"), dict) else payload
        snap_res = self.upload_live_snapshot(snap_payload)
        sess = self.live_sync.record_pushed_snapshot(
            session_id=str(payload.get("session_id") or snap_res.get("active_pcb_uuid")
                           or snap_res.get("project_ref") or ""),
            project_id=str(snap_res["project_ref"]),
            title=str(snap_res.get("active_pcb_title") or snap_res.get("project_name") or "LivePCB"),
            document_uuid=str(snap_res.get("active_pcb_uuid") or ""),
            meta={
                "client_version": payload.get("client_version") or snap_payload.get("client_version"),
                "capabilities": payload.get("capabilities") or snap_payload.get("capabilities"),
            },
        )
        return {
            "ok": True,
            "project_id": snap_res["project_ref"],
            "project_ref": snap_res["project_ref"],
            "snapshot": snap_res,
            "session": sess,
        }

    def live_sync_poll(
        self,
        session_id: str | None,
        *,
        wait_ms: int = 0,
        session_meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        sid = (session_id or "").strip()
        if not sid:
            raise ValueError("session_id 不能为空")
        return self.live_sync.poll_commands(sid, wait_ms=wait_ms, session_meta=session_meta)

    def live_sync_navigate(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            x = float(payload["x"])
            y = float(payload["y"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("navigate 需要合法的数值坐标 x, y") from exc
        if not (math.isfinite(x) and math.isfinite(y)):
            raise ValueError("navigate 坐标必须为有限数值")
        cmd_payload = {
            "x": round(x, 3),
            "y": round(y, 3),
            "designator": str(payload.get("designator") or ""),
            "label": str(payload.get("label") or ""),
        }
        session_id = str(payload.get("session_id") or "").strip() or None
        cmd = self.live_sync.enqueue_command(
            kind="navigate", payload=cmd_payload, session_id=session_id)
        wait_ms = int(payload.get("wait_ms") or 0)
        latest = self.live_sync.get_command(cmd.command_id, wait_ms=wait_ms) or cmd
        return {"ok": True, "command": latest.to_dict()}

    def live_sync_apply(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Canvas write via Live Sync: delegates to the mailbox.

        The sync queue never carries writes.  The caller must supply a
        preview-stamped ``canvas_ops`` (registered batch + payload hash),
        its ``execution_token`` and a ``request_id``; all mailbox gates
        (batch registry, token, freeze, audit, plugin confirmation)
        apply exactly as for POST /api/live/link/apply.  A bare
        command name (branch behaviour: preview-then-apply with no
        token) is refused.
        """
        canvas_ops = payload.get("canvas_ops")
        if not isinstance(canvas_ops, dict):
            raise ValueError(
                "WRITE_COMMAND_REFUSED: Live Sync 不接受裸 command 写回；"
                "请先预演并传入带 execution_token 的 canvas_ops，"
                "写回只走 mailbox + 执行令牌（POST /api/live/link/apply）"
            )
        request_id = str(payload.get("request_id") or "").strip()
        if not request_id:
            raise ValueError("live sync apply 需要 request_id（32 位小写十六进制）")
        pcb_uuid = str(payload.get("pcb_uuid") or canvas_ops.get("pcb_uuid") or "").strip()
        if not pcb_uuid:
            session_id = str(payload.get("session_id") or "").strip() or None
            st = self.live_sync.get_status(session_id=session_id)
            active = st.get("active_session") or {}
            pcb_uuid = str(active.get("document_uuid") or "").strip()
        if not pcb_uuid:
            raise ValueError("live sync apply 需要 pcb_uuid（或已连接会话的 document_uuid）")
        mailbox_payload = {
            "request_id": request_id,
            "kind": "apply",
            "pcb_uuid": pcb_uuid,
            "snapshot_id": str(payload.get("snapshot_id")
                               or canvas_ops.get("snapshot_id") or ""),
            "canvas_ops": canvas_ops,
            "execution_token": str(payload.get("execution_token")
                                   or canvas_ops.get("execution_token") or ""),
            "command": str(payload.get("command") or canvas_ops.get("command") or ""),
        }
        res = self.live_link_submit_apply(mailbox_payload)
        return {
            "ok": bool(res.get("ok")),
            "write_path": "mailbox+execution-token",
            "request": res.get("request"),
            **({"error": res["error"], "error_code": res.get("error_code")}
               if not res.get("ok") else {}),
        }

    def live_sync_request_capture(self, payload: dict[str, Any]) -> dict[str, Any]:
        session_id = str(payload.get("session_id") or "").strip() or None
        cmd = self.live_sync.enqueue_command(
            kind="capture_snapshot", payload={}, session_id=session_id)
        wait_ms = int(payload.get("wait_ms") or 0)
        latest = self.live_sync.get_command(cmd.command_id, wait_ms=wait_ms) or cmd
        return {"ok": True, "command": latest.to_dict()}

    def live_sync_result(self, payload: dict[str, Any]) -> dict[str, Any]:
        command_id = str(payload.get("command_id") or "").strip()
        if not command_id:
            raise ValueError("command_id 不能为空")
        ok_flag = bool(payload.get("ok", True))
        res_data = dict(payload.get("result") or {}) if isinstance(payload.get("result"), dict) else {}
        session_id = str(payload.get("session_id") or "").strip() or None
        snap_payload = payload.get("snapshot_payload")
        if isinstance(snap_payload, dict):
            snap_res = self.upload_live_snapshot(snap_payload)
            self.live_sync.record_pushed_snapshot(
                session_id=session_id or str(snap_res.get("active_pcb_uuid")
                                              or snap_res.get("project_ref") or ""),
                project_id=str(snap_res["project_ref"]),
                title=str(snap_res.get("active_pcb_title")
                          or snap_res.get("project_name") or "LivePCB"),
                document_uuid=str(snap_res.get("active_pcb_uuid") or ""),
            )
            res_data["after_project_ref"] = snap_res["project_ref"]
            res_data["after_snapshot"] = snap_res
        return self.live_sync.submit_result(
            command_id=command_id,
            ok=ok_flag,
            result=res_data,
            error=str(payload.get("error") or ""),
            session_id=session_id,
        )

    def live_sync_get_command(self, command_id: str | None, *, wait_ms: int = 0) -> dict[str, Any]:
        cid = (command_id or "").strip()
        if not cid:
            raise ValueError("command_id 不能为空")
        cmd = self.live_sync.get_command(cid, wait_ms=wait_ms)
        if cmd is None:
            raise ValueError(f"未找到指令：{cid}")
        return {"ok": True, "command": cmd.to_dict()}

    def studio_examples(self) -> dict[str, Any]:
        """GET /api/studio/examples — bundled three + 29 opt-in
        downloadable boards with local status. Offline, no download."""
        from layout_polish.examples_fetch import list_examples

        return list_examples(cache_dir=self.examples_cache_dir)

    def studio_examples_fetch(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /api/studio/examples/fetch — explicit opt-in download.

        Requires ``confirm: true`` (the UI shows license/attribution/
        size first); without it, zero requests are sent.  Hash mismatch
        / network failure surface as honest errors, never success.
        """
        from layout_polish.examples_fetch import (
            ExampleFetchError,
            fetch_example,
        )

        slug = str(payload.get("slug", ""))
        if payload.get("confirm") is not True:
            return {"ok": False, "confirmation_required": True,
                    "status": "not_downloaded", "slug": slug}
        try:
            return fetch_example(
                slug, cache_dir=self.examples_cache_dir,
                force=bool(payload.get("force")))
        except ExampleFetchError as exc:
            return {"ok": False, "error": str(exc), "code": exc.code,
                    "status": "failed", "slug": slug}

    def studio_examples_activate(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /api/studio/examples/activate — put a downloaded board on canvas."""
        slug = str(payload.get("slug") or "").strip()
        if not slug:
            raise ValueError("启用示例板需要 slug")
        return self._studio_example_geometry(slug)

    def studio_examples_storage(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /api/studio/examples/storage — choose examples folder.

        Downloaded boards are copied to the new folder by default; the
        old folder is retained.  Production persists the choice in the
        per-user LayoutPolish config.  An explicitly injected backend
        cache dir (tests) is updated in-memory only, so tests never
        rewrite the user's real storage preference.
        """
        from layout_polish.examples_fetch import (
            ExampleFetchError,
            list_examples,
            set_examples_cache_dir,
        )

        path = str(payload.get("path") or "").strip()
        migrate = payload.get("migrate_existing", True) is not False
        explicit_backend_dir = self.examples_cache_dir is not None
        try:
            result = set_examples_cache_dir(
                path,
                current_cache_dir=self.examples_cache_dir,
                migrate_existing=migrate,
                persist=not explicit_backend_dir,
            )
        except ExampleFetchError as exc:
            return {"ok": False, "error": str(exc), "code": exc.code}
        if explicit_backend_dir:
            self.examples_cache_dir = Path(result["cache_dir"])
        return {**result, "examples": list_examples(cache_dir=self.examples_cache_dir)}

    def studio_audit_log(self, payload: dict[str, Any]) -> dict[str, Any]:
        """GET /api/studio/audit-log — read-only audit-log viewer.

        Lists the open project's persistent audit events (authorization /
        execution / verification / rollback / reconcile) merged across
        the fingerprint files its history fragmented into, with per-file
        hash-chain verification. No mutation; events are re-sanitized on
        read so secret keys can never surface here.
        """
        raw_project = str(payload.get("project") or "").strip()
        if raw_project.startswith(EXAMPLE_PROJECT_PREFIX):
            return {
                "ok": True,
                "project": raw_project,
                "project_fingerprint": "example-read-only",
                "total": 0,
                "offset": 0,
                "limit": int(payload.get("limit") or 100),
                "events": [],
                "chains": [],
                "chain_ok": False,
                "note": "第三方 KiCad 示例板为只读启用，不产生写回审计记录。",
            }
        resolved, target_path, _idx = self._resolve_studio_target(raw_project or None)
        pcbs = self._project_pcbs(target_path) or []
        pcb_paths = [str(b.pcb_path) for b in pcbs]
        fingerprint = fingerprint_paths(pcb_paths) if pcb_paths else "no-project"
        live_snap = self._resolve_live_snapshot(resolved)
        pcb_uuids = []
        if live_snap is not None:
            uuid = str(getattr(live_snap, "active_pcb_uuid", "") or "")
            if uuid:
                pcb_uuids.append(uuid)
                import hashlib as _hl
                # Live events are keyed by sha256("live:<uuid>"); the
                # uuid match in list_events_for_project covers the file,
                # this just keeps the fingerprint label honest.
                fingerprint = _hl.sha256(f"live:{uuid}".encode()).hexdigest()
        try:
            limit = int(payload.get("limit") or 100)
            offset = int(payload.get("offset") or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("limit/offset 非法") from exc
        view = self.audit_log.list_events_for_project(
            fingerprint, pcb_paths=pcb_paths, pcb_uuids=pcb_uuids,
            limit=limit, offset=offset)
        return {"ok": True, "project": resolved, **view}

    def studio_permission_experience(self) -> dict[str, Any]:
        """GET /api/studio/permission-experience — auto-review unlock
        progress + experience buckets (read-only; store path withheld)."""
        from layout_polish.permission_modes import ExperienceStore

        summary = ExperienceStore().summary()
        return {"ok": True, "unlock": summary["unlock"],
                "buckets": summary["buckets"],
                "snapshot_hash": summary["snapshot_hash"]}

    def studio_evidence_qa(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /api/studio/evidence-qa — right-sidebar evidence Q&A.

        The finding is re-collected server-side from the current board
        (the client only names it), so the evidence packet cannot be
        client-fabricated.  ``repair_context`` is the caller's own
        selective preview/apply record for this finding (before/after),
        size-capped.  Cloud model use goes through the egress gate
        (purpose=evidence_qa); unconfirmed egress degrades to the
        structured evidence display with the manifest attached, and
        zero project data is sent.
        """
        from layout_polish.evidence_qa import answer_evidence_question

        resolved = self.resolve_project(payload.get("project"), None)
        if not resolved:
            raise ValueError("请先选择或导入工程")
        finding_id = str(payload.get("finding_id") or "").strip()
        if not finding_id:
            raise ValueError("证据问答需要 finding_id")
        question_kind = str(payload.get("question_kind") or "why_reported")
        pcb_index = self._payload_pcb_index(payload)
        bundle = self.studio_geometry(resolved, pcb_index=pcb_index)
        findings = (bundle.get("findings") or {}).get("findings") or []
        finding = next(
            (f for f in findings
             if f.get("finding_id") == finding_id
             or f.get("legacy_finding_id") == finding_id),
            None)
        if finding is None:
            raise ValueError(
                f"当前板上未找到 finding {finding_id}（板可能已变化，请刷新体检）")
        repair_context = payload.get("repair_context")
        if repair_context is not None:
            if not isinstance(repair_context, dict):
                raise ValueError("repair_context 必须是对象")
            if len(json.dumps(repair_context, ensure_ascii=False)) > 20000:
                raise ValueError("repair_context 过大（>20000 字符）")
        model_id = str(payload.get("model") or RULES_MODEL_ID)
        vendor, notices = self._effective_vendor(model_id, None)
        endpoint = None
        egress_info: dict[str, Any] = {"status": "offline_rules", "manifest": None}
        if vendor != RULES_MODEL_ID:
            endpoint = _find_endpoint(vendor)
            if endpoint is not None:
                live_snap = self._resolve_live_snapshot(resolved)
                target = (live_snap.manifest_path if live_snap is not None
                          else resolved)
                endpoint, egress_info = services._egress_gate(
                    endpoint, purpose="evidence_qa",
                    pcbs=self._project_pcbs(target) or [],
                    egress_confirmation_ids=self._egress_ids(
                        payload.get("egress_confirmation_ids")),
                    audit_log=self.audit_log, entrypoint="bridge",
                    consent_store=self.consent_store)
                if egress_info.get("notice"):
                    notices.append(str(egress_info["notice"]))
        if repair_context is not None:
            repair_context = {"source": "client_held_repair_record",
                              "record": repair_context}
        history = payload.get("history")
        if history is not None and not isinstance(history, list):
            raise ValueError("history 必须是数组")
        res = answer_evidence_question(
            finding, question_kind, endpoint=endpoint,
            repair_context=repair_context,
            user_question=str(payload.get("user_question") or "") or None,
            history=history)
        out = {**res, "project": resolved,
               "pcb_index": bundle.get("pcb_index"),
               "egress": egress_info, "notices": notices}
        if egress_info.get("status") == "confirmation_required_fallback_rules":
            out["egress_confirmation_required"] = True
            out["egress_manifest"] = egress_info.get("manifest")
            out["egress_manifests"] = [egress_info.get("manifest")]
        return out

    def state_snapshot(self, payload: dict[str, Any]) -> dict[str, Any]:
        """GET /api/state/snapshot — unified ProjectStateSnapshot for disk or Live projects."""
        raw_project = str(payload.get("project") or "").strip()
        pcb_uuid = str(payload.get("pcb_uuid") or "").strip()
        pcb_index = self._payload_pcb_index(payload)
        if raw_project.startswith(EXAMPLE_PROJECT_PREFIX):
            snap = build_project_state_snapshot(
                project_id=raw_project,
                board_title=raw_project[len(EXAMPLE_PROJECT_PREFIX):].strip(),
                entrypoint="bridge",
                raw_state=ExecutionState.PENDING.value,
                ok=True,
            )
            return {
                "ok": True,
                "project": raw_project,
                "canonical_state": snap.canonical_state,
                "reconcile_required": False,
                "lease_state": "NONE",
                "current_fingerprint": snap.current_fingerprint,
                "state_snapshot": snap.to_dict(),
            }
        live_snap = self._resolve_live_snapshot(raw_project) if raw_project else None
        if live_snap is not None or (pcb_uuid and not raw_project):
            snap = build_project_state_snapshot(
                pcb_uuid=pcb_uuid,
                entrypoint="bridge",
                live_snapshot=live_snap,
                live_state_store=self.live_state_store,
                live_link_store=self.live_link,
            )
            return {
                "ok": True,
                "project": raw_project or snap.project_id,
                "canonical_state": snap.canonical_state,
                "reconcile_required": snap.reconcile_required,
                "lease_state": snap.lease_state,
                "current_fingerprint": snap.current_fingerprint,
                "state_snapshot": snap.to_dict(),
            }
        resolved = self.resolve_project(raw_project or None, None)
        if not resolved:
            raise ValueError("查询工程状态需要 project 或 pcb_uuid")
        return services.get_project_state_snapshot(
            resolved,
            pcb_index=pcb_index,
            pcb_title=str(payload.get("pcb_title") or "").strip() or None,
            entrypoint="bridge",
            audit_log=self.audit_log,
        )

    def state_reconcile(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /api/state/reconcile — unified disk/Live STATE_UNKNOWN reconciliation."""
        raw_project = str(payload.get("project") or "").strip()
        pcb_uuid = str(payload.get("pcb_uuid") or "").strip()
        live_snap = self._resolve_live_snapshot(raw_project) if raw_project else None
        if live_snap is not None or (pcb_uuid and not raw_project):
            eff_payload = dict(payload)
            if live_snap is not None and not eff_payload.get("pcb_uuid"):
                eff_payload["pcb_uuid"] = live_snap.active_pcb_uuid
            rec = self.live_reconcile(eff_payload)
            snap = build_project_state_snapshot(
                pcb_uuid=str(eff_payload.get("pcb_uuid") or ""),
                entrypoint="bridge",
                raw_state=str(rec.get("state") or ("STATE_UNKNOWN" if not rec.get("ok") else "APPLIED_VERIFIED")),
                ok=bool(rec.get("ok")),
                live_snapshot=live_snap,
                live_state_store=self.live_state_store,
                live_link_store=self.live_link,
            )
            return {
                **rec,
                "canonical_state": snap.canonical_state,
                "state_snapshot": snap.to_dict(),
            }
        resolved = self.resolve_project(raw_project or None, None)
        if not resolved:
            raise ValueError("对账需要 project 或 pcb_uuid")
        return services.reconcile_project_state(
            resolved,
            confirmed_by=str(payload.get("confirmed_by") or ""),
            expected_fingerprint=str(payload.get("expected_fingerprint") or ""),
            restore_backup=payload.get("restore_backup"),
            note=str(payload.get("note") or ""),
            pcb_index=self._payload_pcb_index(payload),
            pcb_title=str(payload.get("pcb_title") or "").strip() or None,
            entrypoint="bridge",
            audit_log=self.audit_log,
            validate_format=bool(payload.get("validate_format", False)),
            lceda_bin=self.lceda_bin,
        )

    def workflow_staged(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /api/workflow/staged — execute Stages 1-6 (pauses at Stage 6 if fixable)."""
        raw_project = str(payload.get("project") or "").strip() or None
        resolved = self.resolve_project(raw_project, None)
        if not resolved:
            raise ValueError("需要指定工程 project")
        live_snap = (
            self._resolve_live_snapshot(resolved)
            if isinstance(resolved, str) and resolved.startswith(LIVE_PROJECT_PREFIX)
            else None
        )
        pcb_index = self._payload_pcb_index(payload)
        pcb_title = str(payload.get("pcb_title") or "").strip() or None
        if live_snap is not None:
            frozen = self.live_state_store.get_frozen(live_snap.active_pcb_uuid)
            if frozen is not None:
                return {
                    "ok": False,
                    "status": "STATE_UNKNOWN",
                    "error_code": "LIVE_PCB_FROZEN",
                    "error": f"该板处于未知态，请先对账（batch {frozen.get('batch_id') or '?'}）",
                    "pcb_uuid": live_snap.active_pcb_uuid,
                    "project": resolved,
                }
            target_project: Any = live_snap.manifest_path
            read_only = True
            if pcb_index is None:
                pcb_index = live_snap.active_pcb_index
            if pcb_title is None:
                pcb_title = live_snap.active_pcb_title
        else:
            target_project = resolved
            read_only = bool(payload.get("read_only", False))

        cs_arg = payload.get("constraint_sheets")
        if isinstance(cs_arg, str) and cs_arg.strip():
            from layout_polish.checkers.constraint_sheet import ConstraintSheetStore

            cs_val = cs_arg.strip()
            cs_arg = ConstraintSheetStore.load_bundled() if cs_val == "bundled" else ConstraintSheetStore.load_dir(cs_val)
        elif not cs_arg:
            cs_arg = None

        kwargs = {
            "modules": payload.get("modules"),
            "task_focus": str(payload.get("task_focus") or "ALL"),
            "selected_finding_ids": payload.get("selected_finding_ids"),
            "skip_ids": payload.get("skip_ids"),
            "read_only": read_only,
            "dry_run": bool(payload.get("dry_run", False)),
            "confirm": bool(payload.get("confirm", False)),
            "execution_token": payload.get("execution_token"),
            "allow_unvalidated_write": bool(payload.get("allow_unvalidated_write", False)),
            "validate": bool(payload.get("validate", True)),
            "pcb_index": pcb_index,
            "pcb_title": pcb_title,
            "max_chars": int(payload.get("max_chars") or 12000),
            "constraint_sheets": cs_arg,
            "multilayer_config": payload.get("multilayer_config"),
            "role_overrides": payload.get("role_overrides"),
            "include_m6": bool(payload.get("include_m6", False)),
            "include_cross_doc": bool(payload.get("include_cross_doc", False)),
            "aggregate": payload.get("aggregate"),
            "checkpoint_dir": payload.get("checkpoint_dir"),
            "audit_log": self.audit_log,
            "entrypoint": "bridge",
            "lceda_bin": self.lceda_bin,
        }
        if live_snap is None and not read_only and kwargs["confirm"] and kwargs["execution_token"]:
            with self._write_lock:
                res = services.run_staged_workflow(target_project, **kwargs)
        else:
            res = services.run_staged_workflow(target_project, **kwargs)
        return {"project": resolved, **res}

    def workflow_resume(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /api/workflow/resume — verify disk fingerprint and execute Stages 7-9."""
        wf_id = str(payload.get("workflow_id") or "").strip()
        if not wf_id:
            raise ValueError("缺少必填参数 workflow_id")
        with self._write_lock:
            return services.resume_staged_workflow(
                wf_id,
                selected_finding_ids=payload.get("selected_finding_ids"),
                skip_ids=payload.get("skip_ids"),
                execution_token=payload.get("execution_token"),
                confirm=bool(payload.get("confirm", False)),
                select_all_fixable=bool(payload.get("select_all_fixable", False)),
                allow_unvalidated_write=payload.get("allow_unvalidated_write"),
                validate=payload.get("validate"),
                lceda_bin=self.lceda_bin,
                checkpoint_dir=payload.get("checkpoint_dir"),
                audit_log=self.audit_log,
                entrypoint="bridge",
            )


def _find_endpoint(model_id: str) -> ModelEndpoint | None:
    return resolve_endpoint(model_id)


def _is_loopback_host(host: str) -> bool:
    return (host or "").strip().lower() in ("127.0.0.1", "localhost", "::1", "[::1]")


def _normalize_origin(origin: str) -> tuple[str, str | None, int | None] | None:
    """Return (canonical_origin, hostname, effective_port) or None when malformed."""
    raw = origin.strip()
    parsed = urlparse(raw)
    scheme = parsed.scheme.lower()
    if parsed.username is not None or parsed.password is not None:
        return None
    if scheme in ("http", "https"):
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            return None
        host = (parsed.hostname or "").lower()
        if not host:
            return None
        try:
            port = parsed.port
        except ValueError:
            return None
        default = 443 if scheme == "https" else 80
        effective = port if port is not None else default
        netloc = f"[{host}]" if ":" in host else host
        if port is not None and port != default:
            netloc += f":{port}"
        return f"{scheme}://{netloc}", host, effective
    if scheme in ("app", "eda", "lceda"):
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            return None
        host = (parsed.hostname or "").lower()
        if not host:
            return None
        return f"{scheme}://{host}", host, None
    return None


def _normalize_allow_origins(extra: list[str]) -> frozenset[str]:
    normalized: set[str] = set()
    for item in extra:
        clean = str(item or "").strip()
        if not clean:
            continue
        if clean == "*":
            raise ValueError("allow_origins 不接受通配符 '*'，请显式列出允许的 Origin")
        parsed = _normalize_origin(clean)
        if parsed is None:
            raise ValueError(f"非法 Origin：{clean!r}（需为 scheme://host[:port]）")
        normalized.add(parsed[0])
    return frozenset(normalized)


def origin_allowed(origin: str | None, extra: list[str], *, port: int | None = None) -> bool:
    """Origin policy: trusted exact origins, exact same-port loopback, or explicit extras.

    ``None``/empty means the request carried no Origin header (same-origin GET,
    CLI, or the native JLCEDA bridge).  The token handshake applies its own
    stricter Origin rule and refuses browser requests that lack one.
    """
    if origin is None:
        return True
    clean = origin.strip()
    if not clean:
        return True
    if clean.lower() == "null":
        return False
    parsed = _normalize_origin(clean)
    if parsed is None:
        return False
    canonical, host, effective_port = parsed
    for item in extra:
        item_clean = str(item or "").strip()
        if not item_clean or item_clean == "*":
            continue
        item_parsed = _normalize_origin(item_clean)
        if item_parsed is not None and item_parsed[0] == canonical:
            return True
    if canonical in TRUSTED_EDA_ORIGINS:
        return True
    if host in ("127.0.0.1", "localhost", "::1") and port is not None and effective_port == port:
        return True
    return False


class _BadQuery(Exception):
    """Query-string validation already answered with a 400."""


class _BridgeRequestHandler(BaseHTTPRequestHandler):
    server_version = f"LayoutPolish/{__version__}"
    # Bound per session by make_handler(); defaults keep the class importable on its own.
    _backend: BridgeBackend | None = None
    _allow_origins: list[str] = []
    _bound_host: str = ""
    _session_token: str = ""
    _allow_handshake: bool = True

    def log_message(self, fmt: str, *args: Any) -> None:  # quieter console & redact query tokens
        if not self.path.startswith("/static/") and sys.stderr is not None:
            safe_args = tuple(
                _LOG_TOKEN_RE.sub(r"\1***", a) if isinstance(a, str) else a
                for a in args
            )
            super().log_message(fmt, *safe_args)

    # ---- helpers ----
    def _server_port(self) -> int:
        try:
            return int(self.server.server_address[1])
        except Exception:
            return 0

    def _host_ok(self) -> bool:
        raw = (self.headers.get("Host") or "").strip().lower()
        if not raw:
            return False
        try:
            parsed = urlparse("//" + raw)
            host = (parsed.hostname or "").lower()
            port = parsed.port
        except ValueError:
            return False
        if parsed.username is not None or parsed.password is not None or not host:
            return False
        actual_port = self._server_port()
        effective_port = port if port is not None else 80
        if actual_port and effective_port != actual_port:
            return False
        return host in LOCAL_HOSTS or host == self._bound_host.lower()

    def _cors(self) -> None:
        origin = self.headers.get("Origin")
        if origin and origin_allowed(origin, self._allow_origins, port=self._server_port()):
            self.send_header("Access-Control-Allow-Origin", origin.strip())
            self.send_header("Vary", "Origin")
            self.send_header(
                "Access-Control-Allow-Headers",
                f"Content-Type, {TOKEN_HEADER}, {CLIENT_HEADER}",
            )
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Private-Network", "true")

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _guard(self) -> bool:
        if not self._host_ok():
            if self.command == "POST":
                self._drain_small_body()
            self._json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "非法 Host 头"})
            return False
        origin = self.headers.get("Origin")
        if not origin_allowed(origin, self._allow_origins, port=self._server_port()):
            if self.command == "POST":
                self._drain_small_body()
            self.log_message("rejected origin %s (use --allow-origin to permit)", origin)
            self._json(HTTPStatus.FORBIDDEN, {"ok": False, "error": f"Origin 未授权：{origin}"})
            return False
        return True

    def _token_ok(self, *, allow_query_token: bool = False) -> bool:
        provided = (self.headers.get(TOKEN_HEADER) or "").strip()
        if not provided and allow_query_token:
            qs = parse_qs(urlparse(self.path).query)
            vals = qs.get("token") or []
            provided = str(vals[0]).strip() if vals else ""
        if not provided or not secrets.compare_digest(provided, self._session_token):
            if self.command == "POST":
                self._drain_small_body()
            self._json(
                HTTPStatus.UNAUTHORIZED,
                {
                    "ok": False,
                    "error": f"未授权：缺少或无效的 {TOKEN_HEADER} 会话令牌",
                    "auth_required": True,
                },
            )
            return False
        return True

    def _serve_index(self) -> None:
        target = (STATIC_DIR / "index.html").resolve()
        if STATIC_DIR not in target.parents or not target.is_file():
            self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        html = target.read_text(encoding="utf-8")
        body = html.encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.end_headers()
        self.wfile.write(body)

    def _handle_handshake(self) -> None:
        if not self._allow_handshake or not _is_loopback_host(self._bound_host):
            self._json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "桥接已禁用自动握手，请通过本地状态文件传递令牌"})
            return
        client_id = (self.headers.get(CLIENT_HEADER) or "").strip().lower()
        if client_id not in ALLOWED_HANDSHAKE_CLIENTS:
            self._json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "error": f"握手拒绝：缺少有效的 {CLIENT_HEADER} 客户端标识"},
            )
            return
        origin = self.headers.get("Origin")
        if origin:
            if not origin_allowed(origin, self._allow_origins, port=self._server_port()):
                self._json(HTTPStatus.FORBIDDEN, {"ok": False, "error": f"握手拒绝：Origin 未授权：{origin}"})
                return
        elif client_id != "jlceda-eext":
            # Browser fetches always carry Origin for POST.  Only the native
            # JLCEDA extension bridge, which can issue a request without one,
            # is allowed to handshake without it.  (A malicious local program
            # can forge any header anyway and is outside the browser threat model.)
            self._json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "握手拒绝：缺少 Origin"})
            return
        fetch_mode = (self.headers.get("Sec-Fetch-Mode") or "").strip().lower()
        fetch_dest = (self.headers.get("Sec-Fetch-Dest") or "").strip().lower()
        if fetch_mode == "navigate" or fetch_dest in ("document", "iframe"):
            self._json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "握手拒绝：不允许通过页面导航触发"})
            return
        self._json(
            HTTPStatus.OK,
            {
                "ok": True,
                "token": self._session_token,
                "header": TOKEN_HEADER,
                "version": __version__,
                "pid": os.getpid(),
            },
        )

    def _static(self, rel: str) -> None:
        target = (STATIC_DIR / rel).resolve()
        if STATIC_DIR not in target.parents or not target.is_file():
            self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        body = target.read_bytes()
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        self.send_response(HTTPStatus.OK)
        self.send_header(
            "Content-Type",
            f"{ctype}; charset=utf-8" if ctype.startswith("text") or "javascript" in ctype else ctype,
        )
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _serve_studio(self, rel_path: str) -> None:
        studio_dir = find_studio_dist_dir()
        if studio_dir is None:
            self._json(
                HTTPStatus.NOT_FOUND,
                {"ok": False, "error": "Studio 前端尚未构建，请先在 studio/ 执行 npm run build"},
            )
            return
        rel = rel_path.lstrip("/")
        if not rel:
            rel = "index.html"
        target = (studio_dir / rel).resolve()
        if target != studio_dir and studio_dir not in target.parents:
            self._json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "forbidden"})
            return
        if not target.is_file():
            # SPA fallback for client routes without extension
            if "." not in Path(rel).name:
                target = (studio_dir / "index.html").resolve()
            else:
                self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
                return
        if target.name == "index.html":
            html = target.read_text(encoding="utf-8")
            body = html.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "SAMEORIGIN")
            self.end_headers()
            self.wfile.write(body)
            return
        body = target.read_bytes()
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        self.send_response(HTTPStatus.OK)
        self.send_header(
            "Content-Type",
            f"{ctype}; charset=utf-8" if ctype.startswith("text") or "javascript" in ctype else ctype,
        )
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _serve_report(self, token: str) -> None:
        target = self._backend.resolve_report_file(token)
        if target is None or not target.is_file():
            self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "report not found"})
            return
        body = target.read_bytes()
        qs = parse_qs(urlparse(self.path).query)
        force_dl = (qs.get("download") or ["0"])[0].lower() in ("1", "true", "yes")
        ctype = ("image/svg+xml; charset=utf-8" if target.suffix.lower() == ".svg"
                 else "text/html; charset=utf-8")
        self.send_response(HTTPStatus.OK)
        self._cors()
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if force_dl:
            safe_name = target.name.replace('"', "").replace("\\", "_")
            self.send_header("Content-Disposition", f'attachment; filename="{safe_name}"')
        self.end_headers()
        self.wfile.write(body)

    # ---- verbs ----
    def _qs_pcb_index(self, qs: dict) -> int | None:
        """Parse ?pcb_index= ; on a non-integer value send 400 and raise
        _BadQuery so the handler stops instead of dropping the socket."""
        raw = (qs.get("pcb_index") or [None])[0]
        if raw in (None, ""):
            return None
        try:
            return int(raw)
        except (TypeError, ValueError):
            self._json(HTTPStatus.BAD_REQUEST,
                            {"ok": False, "error": f"pcb_index 不是整数：{raw!r}"})
            raise _BadQuery from None

    def _handle_studio_geometry(self) -> None:
        if not self._token_ok():
            return
        qs = parse_qs(urlparse(self.path).query)
        proj_arg = (qs.get("project") or [""])[0] or None
        try:
            pcb_idx = self._qs_pcb_index(qs)
        except _BadQuery:
            return
        cmp_snap = (qs.get("compare_snapshot") or [""])[0] or None
        vendor_arg = (qs.get("vendor") or [RULES_MODEL_ID])[0] or RULES_MODEL_ID
        egress_ids = (qs.get("egress_confirmation_ids") or [""])[0]
        self._dispatch(
            lambda: self._backend.studio_geometry(
                proj_arg,
                pcb_index=pcb_idx,
                compare_snapshot=cmp_snap,
                vendor=vendor_arg,
                egress_confirmation_ids=egress_ids,
            )
        )

    def _handle_studio_geometry_bin(self) -> None:
        if not self._token_ok():
            return
        qs = parse_qs(urlparse(self.path).query)
        proj_arg = (qs.get("project") or [""])[0] or None
        try:
            pcb_idx = self._qs_pcb_index(qs)
        except _BadQuery:
            return
        cmp_snap = (qs.get("compare_snapshot") or [""])[0] or None
        vendor_arg = (qs.get("vendor") or [RULES_MODEL_ID])[0] or RULES_MODEL_ID
        egress_ids = (qs.get("egress_confirmation_ids") or [""])[0]
        try:
            bundle = self._backend.studio_geometry(
                proj_arg,
                pcb_index=pcb_idx,
                compare_snapshot=cmp_snap,
                vendor=vendor_arg,
                egress_confirmation_ids=egress_ids,
            )
            payload = encode_geometry_bundle_bin(bundle)
        except Exception as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": redact_secrets(str(exc))})
            return
        self.send_response(HTTPStatus.OK)
        self._cors()
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _handle_live_link_result(self, request_id: str, wait_ms: int = 0) -> None:
        if wait_ms > 0:
            deadline = time.monotonic() + min(wait_ms, 15000) / 1000.0
            ver = self._backend.live_link.version()
            while True:
                res = self._backend.live_link_get_result(request_id)
                if res.get("status") in ("done", "void") or res.get("result") is not None:
                    self._json(HTTPStatus.OK, res)
                    return
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    self._json(HTTPStatus.OK, res)
                    return
                ver = self._backend.live_link.wait_for_change(ver, timeout_s=rem)
        self._dispatch(lambda: self._backend.live_link_get_result(request_id))

    def _handle_live_link_events(self) -> None:
        if not self._token_ok():
            return
        qs = parse_qs(urlparse(self.path).query)
        try:
            last_ver = int((qs.get("since") or ["0"])[0] or 0)
        except ValueError:
            last_ver = 0
        self.send_response(HTTPStatus.OK)
        self._cors()
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            cur = self._backend.live_link.version()
            # Always sync to the current version first -- including
            # cur < last_ver (client synced to a previous process
            # incarnation after a restart): without this the client
            # heartbeats forever on its stale, larger `since` until
            # new bumps overtake it (stage5 L3).
            msg = f"data: {json.dumps({'version': cur, 'type': 'sync'})}\n\n".encode("utf-8")
            self.wfile.write(msg)
            self.wfile.flush()
            last_ver = cur
            # Wait up to 15s per SSE connection tick so servers shut down cleanly
            nxt = self._backend.live_link.wait_for_change(last_ver, timeout_s=15.0)
            if nxt > last_ver:
                msg = f"data: {json.dumps({'version': nxt, 'type': 'change'})}\n\n".encode("utf-8")
                self.wfile.write(msg)
            else:
                self.wfile.write(b": heartbeat\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _handle_studio_snapshots(self) -> None:
        if not self._token_ok():
            return
        qs = parse_qs(urlparse(self.path).query)
        proj_arg = (qs.get("project") or [""])[0] or None
        self._dispatch(lambda: self._backend.studio_snapshots(proj_arg))

    def do_OPTIONS(self) -> None:  # noqa: N802
        if not self._guard():
            return
        self.send_response(HTTPStatus.NO_CONTENT)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        if not self._guard():
            return
        path = urlparse(self.path).path
        if path == "/api/health":
            self._dispatch(self._backend.health)
            return
        if path in ("/", "/index.html"):
            self._serve_index()
            return
        if path.startswith("/static/"):
            self._static(path[len("/static/"):])
            return

        if path == "/studio":
            self._serve_studio("index.html")
            return
        if path.startswith("/studio/"):
            self._serve_studio(path[len("/studio/"):])
            return

        auth_routes = {
            "/api/commands": self._backend.commands,
            "/api/models": self._backend.models,
            "/api/projects": self._backend.projects,
            "/api/eval-models": self._backend.get_eval_models,
            "/api/live/snapshots": self._backend.list_live_snapshots,
            "/api/studio/examples": self._backend.studio_examples,
        }
        if path in auth_routes:
            if not self._token_ok():
                return
            self._dispatch(auth_routes[path])
        elif path == "/api/live/state":
            if not self._token_ok():
                return
            qs = parse_qs(urlparse(self.path).query)
            pcb_uuid = (qs.get("pcb_uuid") or [""])[0]
            self._dispatch(lambda: self._backend.live_state(pcb_uuid))
        elif path == "/api/live/batch":
            if not self._token_ok():
                return
            qs = parse_qs(urlparse(self.path).query)
            batch_id = (qs.get("batch_id") or [""])[0]
            self._dispatch(lambda: self._backend.live_batch_get(batch_id))
        elif path == "/api/live/link/pushes":
            if not self._token_ok():
                return
            self._dispatch(self._backend.live_link_pushes)
        elif path == "/api/live/link/requests":
            if not self._token_ok():
                return
            qs = parse_qs(urlparse(self.path).query)
            pcb_uuid = (qs.get("pcb_uuid") or [""])[0]
            self._dispatch(lambda: self._backend.live_link_poll_requests(pcb_uuid))
        elif path == "/api/live/link/events":
            self._handle_live_link_events()
        elif path == "/api/live/link/result":
            if not self._token_ok():
                return
            qs = parse_qs(urlparse(self.path).query)
            request_id = (qs.get("request_id") or [""])[0]
            wait_raw = (qs.get("wait_ms") or ["0"])[0]
            try:
                wait_ms = max(0, int(wait_raw or 0))
            except ValueError:
                wait_ms = 0
            self._handle_live_link_result(request_id, wait_ms=wait_ms)
        elif path == "/api/studio/geometry.bin":
            self._handle_studio_geometry_bin()
        elif path == "/api/studio/geometry":
            self._handle_studio_geometry()
        elif path == "/api/studio/snapshots":
            self._handle_studio_snapshots()
        elif path == "/api/live/sync/status":
            if not self._token_ok():
                return
            qs = parse_qs(urlparse(self.path).query)
            sid = (qs.get("session_id") or [""])[0] or None
            self._dispatch(lambda: self._backend.live_sync_status(sid))
        elif path == "/api/live/sync/poll":
            if not self._token_ok():
                return
            qs = parse_qs(urlparse(self.path).query)
            sid = (qs.get("session_id") or [""])[0] or None
            wait_raw = (qs.get("wait_ms") or ["0"])[0]
            self._dispatch(lambda: self._backend.live_sync_poll(
                sid, wait_ms=int(wait_raw or 0)))
        elif path == "/api/live/sync/command":
            if not self._token_ok():
                return
            qs = parse_qs(urlparse(self.path).query)
            cid = (qs.get("command_id") or [""])[0] or None
            wait_raw = (qs.get("wait_ms") or ["0"])[0]
            self._dispatch(lambda: self._backend.live_sync_get_command(
                cid, wait_ms=int(wait_raw or 0)))
        elif path == "/api/studio/smt-cost":
            if not self._token_ok():
                return
            qs = parse_qs(urlparse(self.path).query)
            proj_arg = (qs.get("project") or [""])[0] or None
            pcb_raw = (qs.get("pcb_index") or [None])[0]
            self._dispatch(lambda: self._backend.studio_smt_cost(
                {"project": proj_arg, "pcb_index": pcb_raw}))
        elif path == "/api/studio/audit-log":
            if not self._token_ok():
                return
            qs = parse_qs(urlparse(self.path).query)
            self._dispatch(lambda: self._backend.studio_audit_log({
                "project": (qs.get("project") or [""])[0] or None,
                "limit": (qs.get("limit") or [None])[0],
                "offset": (qs.get("offset") or [None])[0],
            }))
        elif path == "/api/studio/permission-experience":
            if not self._token_ok():
                return
            self._dispatch(self._backend.studio_permission_experience)
        elif path == "/api/state/snapshot":
            if not self._token_ok():
                return
            qs = parse_qs(urlparse(self.path).query)
            self._dispatch(lambda: self._backend.state_snapshot({
                "project": (qs.get("project") or [""])[0] or None,
                "pcb_index": (qs.get("pcb_index") or [None])[0],
                "pcb_title": (qs.get("pcb_title") or [""])[0] or None,
                "pcb_uuid": (qs.get("pcb_uuid") or [""])[0] or None,
            }))
        elif path.startswith("/reports/"):
            if not self._token_ok(allow_query_token=True):
                return
            self._serve_report(path[len("/reports/"):])
        else:
            self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

    def _read_body(self, max_bytes: int = DEFAULT_MAX_POST_BYTES) -> bytes:
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            chunks: list[bytes] = []
            total = 0
            while True:
                size_line = self.rfile.readline().strip()
                if not size_line:
                    break
                size = int(size_line.split(b";", 1)[0], 16)
                if size == 0:
                    while True:
                        trailer = self.rfile.readline()
                        if trailer in (b"\r\n", b"\n", b""):
                            break
                    break
                total += size
                if total > max_bytes:
                    raise PayloadTooLargeError(
                        f"上传请求体体积超出安全上限（>{max_bytes} 字节）"
                    )
                chunks.append(self.rfile.read(size))
                self.rfile.readline()
            return b"".join(chunks)
        length = int(self.headers.get("Content-Length") or 0)
        if length > max_bytes:
            raise PayloadTooLargeError(
                f"上传请求体体积超出安全上限（{length} > {max_bytes} 字节）"
            )
        return self.rfile.read(length) if length > 0 else b""

    def _drain_small_body(self, max_bytes: int = _MAX_DRAIN_BYTES) -> None:
        """Drain small POST payloads before returning 401/403 to avoid TCP RST on Windows."""
        try:
            te = (self.headers.get("Transfer-Encoding") or "").lower()
            if "chunked" in te:
                remaining = max_bytes
                while remaining > 0:
                    size_line = self.rfile.readline().strip()
                    if not size_line:
                        break
                    size = int(size_line.split(b";", 1)[0], 16)
                    if size == 0:
                        while True:
                            trailer = self.rfile.readline()
                            if trailer in (b"\r\n", b"\n", b""):
                                break
                        break
                    if size > remaining:
                        break
                    self.rfile.read(size)
                    self.rfile.readline()
                    remaining -= size
                return
            length = int(self.headers.get("Content-Length") or 0)
            if 0 < length <= max_bytes:
                self.rfile.read(length)
        except (OSError, ValueError):
            pass

    def _parse_json_body(self, max_body_bytes: int) -> dict[str, Any]:
        raw = self._read_body(max_bytes=max_body_bytes)
        return json.loads(raw.decode("utf-8") or "{}") if raw else {}

    def _post_routes(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "/api/chat": lambda: self._backend.chat(payload),
            "/api/run": lambda: self._backend.run(payload),
            "/api/advise": lambda: self._backend.advise(payload),
            "/api/eval-models": lambda: self._backend.run_eval_models(payload),
            "/api/reports/open": lambda: self._backend.open_report_in_browser(payload),
            "/api/projects/add": lambda: self._backend.add_project(str(payload.get("path", ""))),
            "/api/live/snapshot": lambda: self._backend.upload_live_snapshot(payload),
            "/api/live/cleanup": lambda: self._backend.cleanup_live_snapshots(payload),
            "/api/live/freeze": lambda: self._backend.live_freeze(payload),
            "/api/live/reconcile": lambda: self._backend.live_reconcile(payload),
            "/api/live/apply-report": lambda: self._backend.live_batch_record(payload),
            "/api/live/link/push": lambda: self._backend.live_link_push(payload),
            "/api/live/link/apply": lambda: self._backend.live_link_submit_apply(payload),
            "/api/live/link/result": lambda: self._backend.live_link_record_result(payload),
            "/api/studio/import-epro2": lambda: self._backend.studio_import_epro2(payload),
            "/api/studio/preview": lambda: self._backend.studio_preview(payload),
            "/api/studio/apply": lambda: self._backend.studio_apply(payload),
            "/api/studio/diff": lambda: self._backend.studio_diff(payload),
            "/api/studio/evidence-qa": lambda: self._backend.studio_evidence_qa(payload),
            "/api/studio/snapshots/restore": lambda: self._backend.studio_restore_snapshot(payload),
            "/api/state/reconcile": lambda: self._backend.state_reconcile(payload),
            "/api/workflow/staged": lambda: self._backend.workflow_staged(payload),
            "/api/workflow/resume": lambda: self._backend.workflow_resume(payload),
            "/api/studio/smt-cost": lambda: self._backend.studio_smt_cost(payload),
            "/api/studio/assembly-export": lambda: self._backend.studio_assembly_export(payload),
            "/api/live/sync/register": lambda: self._backend.live_sync_register(payload),
            "/api/live/sync/push": lambda: self._backend.live_sync_push(payload),
            "/api/live/sync/poll": lambda: self._backend.live_sync_poll(
                str(payload.get("session_id") or "") or None,
                wait_ms=int(payload.get("wait_ms") or 0),
                session_meta=payload,
            ),
            "/api/live/sync/navigate": lambda: self._backend.live_sync_navigate(payload),
            "/api/live/sync/apply": lambda: self._backend.live_sync_apply(payload),
            "/api/live/sync/request-capture": lambda: self._backend.live_sync_request_capture(payload),
            "/api/live/sync/result": lambda: self._backend.live_sync_result(payload),
            "/api/studio/examples/fetch": lambda: self._backend.studio_examples_fetch(payload),
            "/api/studio/examples/activate": lambda: self._backend.studio_examples_activate(payload),
            "/api/studio/examples/storage": lambda: self._backend.studio_examples_storage(payload),
            "/api/models/key": lambda: self._backend.set_model_key(
                str(payload.get("vendor", RECOMMENDED_VENDOR)),
                None
                if "api_key" not in payload or payload.get("api_key") is None
                else str(payload.get("api_key", "")),
                base_url=None
                if "base_url" not in payload or payload.get("base_url") is None
                else str(payload.get("base_url", "")),
                model=None
                if "model" not in payload or payload.get("model") is None
                else str(payload.get("model", "")),
            ),
            "/api/models/test": lambda: self._backend.test_model(
                str(payload.get("vendor", RECOMMENDED_VENDOR)),
                egress_confirmation_ids=payload.get("egress_confirmation_ids")),
        }

    def do_POST(self) -> None:  # noqa: N802
        if not self._guard():
            return
        path = urlparse(self.path).path
        if path == "/api/auth/handshake":
            self._drain_small_body()
            self._handle_handshake()
            return

        if not self._token_ok():
            return

        max_body_bytes = (
            self._backend.live_snapshots.max_upload_bytes
            if path in ("/api/live/snapshot", "/api/live/sync/push",
                        "/api/live/sync/result", "/api/studio/import-epro2")
            else DEFAULT_MAX_POST_BYTES
        )
        try:
            payload = self._parse_json_body(max_body_bytes)
        except PayloadTooLargeError as exc:
            self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": str(exc)})
            return
        except (ValueError, UnicodeDecodeError):
            self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "请求体不是合法 JSON"})
            return

        if path == "/api/shutdown":
            self._json(HTTPStatus.OK, {"ok": True, "stopping": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return

        routes = self._post_routes(payload)
        if path in routes:
            self._dispatch(routes[path])
        else:
            self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

    def do_DELETE(self) -> None:  # noqa: N802
        if not self._guard():
            return
        if not self._token_ok():
            return
        path = urlparse(self.path).path
        if path.startswith("/api/live/snapshots/"):
            sid = path[len("/api/live/snapshots/"):]
            if not sid or "/" in sid:
                self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "snapshot_id 非法"})
                return
            self._dispatch(lambda: self._backend.delete_live_snapshot(sid))
            return
        self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

    def _dispatch(self, fn: Any) -> None:
        try:
            self._json(HTTPStatus.OK, fn())
        except Epcb2ValidationError as exc:
            self._json(
                HTTPStatus.UNPROCESSABLE_ENTITY,
                {
                    "ok": False,
                    "rolled_back": bool(exc.rolled_back),
                    "code": exc.code,
                    "error": redact_secrets(str(exc)),
                    "hint": exc.hint,
                },
            )
        except (FileNotFoundError, ValueError) as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": redact_secrets(str(exc))})
        except Exception as exc:
            if sys.stderr is not None:
                traceback.print_exc()
            self._json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"ok": False, "error": redact_secrets(f"{type(exc).__name__}: {exc}")},
            )


def make_handler(
    backend: BridgeBackend,
    allow_origins: list[str],
    bound_host: str,
    *,
    session_token: str,
    allow_handshake: bool = True,
) -> type[BaseHTTPRequestHandler]:
    """Build a per-session request handler class bound to one backend and token."""
    normalized_origins = _normalize_allow_origins(list(allow_origins))
    return type(
        "_BoundBridgeHandler",
        (_BridgeRequestHandler,),
        {
            "_backend": backend,
            "_allow_origins": list(normalized_origins),
            "_bound_host": bound_host,
            "_session_token": session_token,
            "_allow_handshake": bool(allow_handshake and _is_loopback_host(bound_host)),
        },
    )




class BridgeHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer carrying its per-session auth token & auto-cleaned local state file."""

    session_token: str = ""
    state_file: Path | None = None
    _state_dir: Path | None = None
    _backend: BridgeBackend | None = None

    def server_close(self) -> None:
        try:
            if self._backend is not None:
                self._backend.cleanup()
        except Exception:
            pass
        try:
            if self.state_file is not None:
                remove_bridge_state(
                    int(self.server_address[1]),
                    expected_token=self.session_token,
                    state_dir=self._state_dir,
                )
                self.state_file = None
        finally:
            super().server_close()


def create_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    *,
    lceda_bin: str | None = None,
    allow_origins: list[str] | None = None,
    backend: BridgeBackend | None = None,
    session_token: str | None = None,
    state_dir: Path | None = None,
    write_state: bool = True,
    allow_handshake: bool = True,
) -> BridgeHTTPServer:
    backend = backend or BridgeBackend(lceda_bin=lceda_bin)
    normalized_origins = _normalize_allow_origins(list(allow_origins or []))
    token = (
        (session_token or "").strip()
        or os.environ.get(TOKEN_ENV_VAR, "").strip()
        or secrets.token_urlsafe(32)
    )
    httpd = BridgeHTTPServer(
        (host, port),
        make_handler(
            backend,
            list(normalized_origins),
            host,
            session_token=token,
            allow_handshake=bool(allow_handshake and _is_loopback_host(host)),
        ),
    )
    httpd.daemon_threads = True
    httpd.session_token = token
    httpd._state_dir = state_dir
    httpd._backend = backend
    if write_state:
        actual_port = int(httpd.server_address[1])
        try:
            httpd.state_file = write_bridge_state(host, actual_port, token, state_dir=state_dir)
        except OSError as exc:
            # The state file only helps other local clients discover the
            # token. Security software may deny a frozen exe writing under
            # %LOCALAPPDATA%; that must not prevent Studio itself opening.
            # The in-page handshake still supplies the token to Studio.
            httpd.state_file = None
            try:
                from layout_polish.studio.diag import diag

                diag(f"create_server: 桥接状态文件写入失败，继续启动：{exc}")
            except Exception:
                pass
    return httpd


def _ensure_std_streams() -> None:
    """Under Windows ``pythonw.exe`` / detached mode, ``sys.stdout`` and ``sys.stderr`` can be ``None``."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        log_path = Path(tempfile.gettempdir()) / "layout_polish_bridge.log"
        stream = log_path.open("a", encoding="utf-8", buffering=1)
    except OSError:
        stream = open(os.devnull, "w", encoding="utf-8")
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream


def serve(
    host: str = "127.0.0.1",
    port: int = 8765,
    *,
    lceda_bin: str | None = None,
    allow_origins: list[str] | None = None,
    open_browser: bool = False,
    session_token: str | None = None,
    state_dir: Path | None = None,
) -> None:
    _ensure_std_streams()
    httpd = create_server(
        host,
        port,
        lceda_bin=lceda_bin,
        allow_origins=allow_origins,
        session_token=session_token,
        state_dir=state_dir,
    )
    url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '') else host}:{httpd.server_address[1]}/"
    print(f"LayoutPolish 本地桥接服务已启动：{url}")
    if httpd.state_file is not None:
        print(f"会话鉴权已启用（{TOKEN_HEADER}），本地状态文件：{httpd.state_file}")
    print("在嘉立创 EDA 顶部菜单「LayoutPolish → 打开 LayoutPolish 工作台」即可使用；按 Ctrl+C 停止。")
    if open_browser:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        httpd.server_close()
