"""On-demand lightweight HTTP bridge between the JLCEDA Pro popup UI and Python engines.

Stdlib only (``http.server``). Binds to 127.0.0.1 by default, validates the ``Host``
header (anti DNS-rebinding), and only answers cross-origin calls from local / JLCEDA
origins, so arbitrary web pages cannot drive write-back operations.
"""

from __future__ import annotations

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
import webbrowser
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from layout_polish import __version__, services
from layout_polish.agent.eval_matrix import (
    DEFAULT_LOG_OUT,
    DEFAULT_MD_OUT,
    run_multi_model_eval,
)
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
from layout_polish.parser.epcb2_writer import ACTIVE_SESSION_WARNING, REBUILD_POUR_WARNING
from layout_polish.parser.eprj3_loader import load_eprj3_project, load_pcb_file
from layout_polish.server.lifecycle import (
    TOKEN_ENV_VAR,
    TOKEN_HEADER,
    remove_bridge_state,
    write_bridge_state,
)
from layout_polish.checkers.smt_cost import analyze_project_smt_cost
from layout_polish.report.assembly_drawing import generate_assembly_drawing
from layout_polish.server.live_snapshot import (
    DEFAULT_MAX_UPLOAD_BYTES,
    LIVE_PROJECT_PREFIX,
    LiveSnapshot,
    LiveSnapshotManager,
)
from layout_polish.server.live_sync import LiveSyncManager
from layout_polish.studio.geometry import apply_canvas_ops_to_geometry, serialize_pcb_geometry
from layout_polish.studio.workspace import StudioWorkspaceManager, find_studio_dist_dir

STATIC_DIR = (Path(__file__).resolve().parent / "static").resolve()
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}
EDA_ORIGIN_SUFFIXES = ("lceda.cn", "easyeda.com", "jlceda.cn", "jlc.com")
LOCAL_ORIGIN_SCHEMES = ("app", "eda", "lceda")
CLIENT_HEADER = "X-LayoutPolish-Client"
ALLOWED_HANDSHAKE_CLIENTS = frozenset(
    {"jlceda-eext", "layout-polish-ui", "layout-polish-cli", "layout-polish-studio"}
)
RULES_MODEL_ID = "rules"
_LOG_TOKEN_RE = re.compile(r"([?&]token=)[^&\s]+", re.IGNORECASE)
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
        self.live_snapshots = LiveSnapshotManager(
            base_dir=live_snapshot_dir,
            max_upload_bytes=max_live_upload_bytes,
        )
        self.live_sync = LiveSyncManager()
        self.studio_workspace = StudioWorkspaceManager(workspace_dir=studio_workspace_dir)
        load_local_env(self.env_path)

    def cleanup(self) -> None:
        """Release temporary live-canvas snapshot directories on shutdown."""
        self.live_snapshots.cleanup_all()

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
        }

    # ---- live canvas snapshots -----------------------------------------
    def upload_live_snapshot(self, payload: dict[str, Any]) -> dict[str, Any]:
        snap = self.live_snapshots.ingest_payload(payload)
        pub = snap.to_public_dict()
        raw_sid = str(payload.get("session_id") or payload.get("document_uuid") or snap.active_pcb_uuid or "").strip()
        if raw_sid and (payload.get("session_id") or payload.get("client_version") or payload.get("capabilities")):
            self.live_sync.record_pushed_snapshot(
                session_id=raw_sid,
                project_id=str(pub["project_ref"]),
                title=snap.active_pcb_title or snap.project_name,
                document_uuid=snap.active_pcb_uuid,
                meta={
                    "client_version": payload.get("client_version"),
                    "capabilities": payload.get("capabilities"),
                },
            )
        return {"ok": True, **pub}

    def list_live_snapshots(self) -> dict[str, Any]:
        return {"ok": True, "snapshots": self.live_snapshots.list_snapshots()}

    def cleanup_live_snapshots(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        opts = payload or {}
        sid = str(opts.get("snapshot_id") or "").strip()
        if sid:
            removed = self.live_snapshots.delete_snapshot(sid)
            return {"ok": True, "removed": 1 if removed else 0, "snapshot_id": sid}
        count = self.live_snapshots.cleanup_all()
        return {"ok": True, "removed": count}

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
        }

    def test_model(self, vendor: str = RECOMMENDED_VENDOR) -> dict[str, Any]:
        """Verify live connectivity using currently saved `.env` / environment config."""
        load_local_env(self.env_path)
        ep = _find_endpoint((vendor or RECOMMENDED_VENDOR).strip())
        if ep is None:
            raise ValueError(f"未找到模型配置：{vendor}")
        return test_endpoint(ep)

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
        token = resolved.name
        existing = self._report_registry.get(token)
        if existing is not None and existing != resolved:
            token = f"{resolved.stem}_{abs(hash(str(resolved))) % 10000:04d}{resolved.suffix}"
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

        res = run_multi_model_eval(
            vendors=vendors,
            task_filter=task_filter,
            samples_dir=samples_dir,
            timeout=int(opts.get("timeout", 45)),
            md_out=self.eval_md_path if save_files else None,
            log_out=self.eval_log_path if save_files else None,
            probe_local=probe_local,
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
            if isinstance(candidate, str) and candidate.startswith(LIVE_PROJECT_PREFIX):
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
        bin_ = self.lceda_bin
        opts = dict(kwargs)
        extra_notices = notices if notices is not None else []
        live_snap = self._resolve_live_snapshot(project)
        target_project: str | Path | None = live_snap.manifest_path if live_snap is not None else project
        if live_snap is not None:
            opts.setdefault("pcb_index", live_snap.active_pcb_index)
            opts.setdefault("pcb_title", live_snap.active_pcb_title)
            for w in live_snap.warnings:
                if w and w not in extra_notices:
                    extra_notices.append(w)

        if command == "audit":
            explicit_v = opts.pop("vendor", None)
            vendor, v_notes = self._effective_vendor(model_id, explicit_v)
            extra_notices.extend(v_notes)
            return services.build_audit_report(target_project, vendor=vendor, **opts)  # type: ignore[arg-type]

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
                return self.run_eval_models(opts)
            return self.get_eval_models()

        if command == "advise":
            explicit_v = opts.pop("vendor", None)
            vendor, v_notes = self._effective_vendor(model_id, explicit_v)
            extra_notices.extend(v_notes)
            focus = str(opts.pop("focus", None) or "M3").upper()
            audit_report = services.build_audit_report(target_project, **opts)  # type: ignore[arg-type]
            boards = audit_report.get("boards") or []
            if not boards:
                raise ValueError("工程中未找到 PCB 文件")
            ep = None if vendor == RULES_MODEL_ID else resolve_endpoint(vendor)
            advice = generate_focused_advice(boards[0], focus, endpoint=ep)
            extra_notices.extend(advice.get("notices") or [])
            return advice

        if command == "report":
            explicit_v = opts.pop("vendor", None)
            vendor, v_notes = self._effective_vendor(model_id, explicit_v)
            extra_notices.extend(v_notes)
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

        if command == "pin-labels":
            explicit_v = opts.pop("vendor", None)
            vendor, v_notes = self._effective_vendor(model_id, explicit_v)
            extra_notices.extend(v_notes)
            if effective_disk_dry:
                return services.run_pin_labels(target_project, vendor=vendor, lceda_bin=bin_, dry_run=True, **opts)  # type: ignore[arg-type]
            with self._write_lock:
                return services.run_pin_labels(target_project, vendor=vendor, lceda_bin=bin_, dry_run=False, **opts)  # type: ignore[arg-type]

        runner = services.run_silkscreen if command == "silkscreen" else services.run_chamfer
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

    def _respond(
        self,
        intent: Intent,
        project: str | None,
        dry_run: bool,
        notices: list[str],
        *,
        model_id: str | None = None,
    ) -> dict[str, Any]:
        command = intent.command
        assert command is not None
        resolved = self.resolve_project(project, intent.project_hint)
        live_snap = self._resolve_live_snapshot(resolved) if isinstance(resolved, str) and resolved.startswith(LIVE_PROJECT_PREFIX) else None
        is_live = live_snap is not None
        writes = bool(COMMAND_SPECS[command]["writes"])
        effective_dry_run = bool((dry_run or is_live) and writes)
        exec_notices = list(notices)
        t0 = time.perf_counter()
        result = self.execute(
            command,
            resolved,
            intent.options,
            dry_run=effective_dry_run,
            model_id=model_id,
            notices=exec_notices,
        )
        if writes and not is_live:
            self._annotate_writeback_warnings(
                command,
                resolved,
                result,
                is_dry_run=effective_dry_run,
                exec_notices=exec_notices,
            )
        has_canvas_ops = False
        if is_live and writes and isinstance(result, dict):
            for b in result.get("boards") or []:
                ops = b.get("canvas_ops") if isinstance(b, dict) else None
                if isinstance(ops, dict) and int(ops.get("total_ops", 0) or 0) > 0:
                    has_canvas_ops = True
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
        if live_snap is not None:
            resp["live_snapshot_id"] = live_snap.snapshot_id
            resp["live_snapshot"] = live_snap.to_public_dict()
        return resp

    def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Direct command execution (quick-action buttons and "confirm write-back")."""
        command = str(payload.get("command", "")).lower()
        if command not in COMMAND_SPECS:
            raise ValueError(f"未知命令：{command}")
        errors: list[str] = []
        raw = payload.get("options") or {}
        kwargs = apply_flags(command, raw, errors) if any(str(k).startswith("--") for k in raw) else dict(raw)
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
        vendor, notices = self._effective_vendor(model_id)
        endpoint = _find_endpoint(vendor) if vendor != RULES_MODEL_ID else None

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
        dry_run = not bool(payload.get("yolo", False))
        notices: list[str] = []

        if message.startswith("/"):
            intent = parse_slash_command(message)
        elif model_id != RULES_MODEL_ID:
            endpoint = _find_endpoint(model_id)
            try:
                if endpoint is None:
                    raise RuntimeError(f"未知模型 {model_id}")
                if endpoint.is_local:
                    ok, msg = probe_local_service(endpoint, timeout=0.6)
                    if not ok:
                        raise RuntimeError(f"本地 OpenAI 兼容服务不可达：{msg}")
                intent = route_with_llm(message, endpoint)
            except Exception as exc:  # network / key / JSON errors -> offline fallback
                notices.append(f"大模型调用失败，已回退规则引擎：{redact_secrets(str(exc))}")
                intent = route_by_rules(message)
        else:
            intent = route_by_rules(message)

        if intent.command is None:
            reply = intent.reply or (
                "；".join(intent.errors) if intent.errors else "我没太理解你的需求。\n" + help_text()
            )
            return {"ok": True, "reply": reply, "command": None, "intent": intent.to_dict(), "notices": notices}
        return self._respond(intent, payload.get("project"), dry_run, notices, model_id=model_id)

    # ---- Studio Phase 1 endpoints --------------------------------------
    def _studio_board_audit_dict(self, snap: Any) -> dict[str, Any]:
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
        board_summary["recommendations"] = services.build_board_recommendations(board_summary)
        return board_summary

    def studio_geometry(
        self,
        project: str | None,
        *,
        pcb_index: int | None = None,
        compare_snapshot: str | None = None,
        vendor: str = RULES_MODEL_ID,
    ) -> dict[str, Any]:
        resolved = self.resolve_project(project, None)
        if not resolved:
            raise ValueError("请先选择或导入工程")
        live_snap = self._resolve_live_snapshot(resolved)
        target_path: str | Path = live_snap.manifest_path if live_snap is not None else resolved
        eff_pcb_idx = live_snap.active_pcb_index if (live_snap is not None and pcb_index is None) else pcb_index

        proj = load_eprj3_project(target_path)
        if not proj.pcbs:
            raise FileNotFoundError(f"工程 {resolved} 中未找到 PCB 文件")

        eff_vendor, v_notices = self._effective_vendor(vendor, None)
        endpoint = None if eff_vendor == RULES_MODEL_ID else resolve_endpoint(eff_vendor)

        sel_idx = 0 if eff_pcb_idx is None else int(eff_pcb_idx)
        if sel_idx < 0 or sel_idx >= len(proj.pcbs):
            raise ValueError(f"pcb_index 超出范围：{sel_idx}（有效范围 0..{len(proj.pcbs) - 1}）")
        pcb = proj.pcbs[sel_idx]

        snap = services._audit_single_snapshot(pcb, proj.schematic, endpoint=endpoint)
        geom = serialize_pcb_geometry(
            pcb,
            silk_audit=snap.silk,
            angles=snap.angles,
            decouple_audit=snap.decouple,
            diff_audit=snap.diff_audit,
            ground_audit=snap.ground,
        )
        audit_dict = self._studio_board_audit_dict(snap)

        compare_geom: dict[str, Any] | None = None
        if compare_snapshot and live_snap is None:
            snap_file = self.studio_workspace.resolve_snapshot(resolved, compare_snapshot)
            cmp_pcb = load_pcb_file(snap_file)
            cmp_snap = services._audit_single_snapshot(cmp_pcb, proj.schematic, endpoint=endpoint)
            compare_geom = serialize_pcb_geometry(
                cmp_pcb,
                silk_audit=cmp_snap.silk,
                angles=cmp_snap.angles,
                decouple_audit=cmp_snap.decouple,
                diff_audit=cmp_snap.diff_audit,
                ground_audit=cmp_snap.ground,
            )

        snapshots = [] if live_snap is not None else self.studio_workspace.list_snapshots(resolved)
        return {
            "ok": True,
            "project": resolved,
            "project_name": proj.name,
            "pcb_count": len(proj.pcbs),
            "pcb_index": sel_idx,
            "pcb_titles": [p.title for p in proj.pcbs],
            "geometry": geom,
            "audit": audit_dict,
            "schematic_stats": proj.schematic.stats() if proj.schematic is not None else None,
            "snapshots": snapshots,
            "compare_geometry": compare_geom,
            "notices": v_notices,
        }

    def studio_snapshots(self, project: str | None) -> dict[str, Any]:
        resolved = self.resolve_project(project, None)
        if not resolved:
            raise ValueError("请先选择工程")
        live_snap = self._resolve_live_snapshot(resolved)
        if live_snap is not None:
            return {"ok": True, "project": resolved, "snapshots": []}
        return {
            "ok": True,
            "project": resolved,
            "snapshots": self.studio_workspace.list_snapshots(resolved),
        }

    def studio_import_epro2(self, payload: dict[str, Any]) -> dict[str, Any]:
        filename = str(payload.get("filename") or "board.epro2")
        content_b64 = str(payload.get("content_base64") or "")
        project_name = payload.get("project_name")
        sanitize = bool(payload.get("sanitize", False))
        imported = self.studio_workspace.import_epro2_base64(
            filename,
            content_b64,
            project_name=str(project_name) if project_name else None,
            sanitize=sanitize,
        )
        proj_entry = imported["project"]
        proj_dir = str(proj_entry["path"])
        if proj_dir not in self.recent_paths:
            self.recent_paths.insert(0, proj_dir)
        return {"ok": True, **imported}

    def studio_preview(self, payload: dict[str, Any]) -> dict[str, Any]:
        command = str(payload.get("command") or "").strip().lower()
        if command not in ("silkscreen", "pin-labels", "chamfer"):
            raise ValueError(f"Studio 预演仅支持 silkscreen / pin-labels / chamfer，收到：{command}")
        resolved = self.resolve_project(payload.get("project"), None)
        if not resolved:
            raise ValueError("请先选择或导入工程")

        pcb_index_raw = payload.get("pcb_index")
        pcb_index = int(pcb_index_raw) if pcb_index_raw is not None else None
        raw_opts = dict(payload.get("options") or {})
        if pcb_index is not None:
            raw_opts.setdefault("pcb_index", pcb_index)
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
        boards = res.get("boards") or []
        if not boards:
            raise ValueError("未获取到板卡优化结果")
        board_res = boards[0]
        canvas_ops = board_res.get("canvas_ops") or {}

        geom_bundle = self.studio_geometry(resolved, pcb_index=pcb_index)
        before_geom = geom_bundle["geometry"]
        after_geom, diff_meta = apply_canvas_ops_to_geometry(before_geom, canvas_ops)

        return {
            "ok": True,
            "command": command,
            "project": resolved,
            "pcb_index": geom_bundle["pcb_index"],
            "result": res,
            "summary": board_res.get("summary") or {},
            "canvas_ops": canvas_ops,
            "before_geometry": before_geom,
            "after_geometry": after_geom,
            "diff_meta": diff_meta,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000),
            "notices": notices,
        }

    def studio_apply(self, payload: dict[str, Any]) -> dict[str, Any]:
        command = str(payload.get("command") or "").strip().lower()
        if command not in ("silkscreen", "pin-labels", "chamfer"):
            raise ValueError(f"Studio 写回仅支持 silkscreen / pin-labels / chamfer，收到：{command}")
        resolved = self.resolve_project(payload.get("project"), None)
        if not resolved:
            raise ValueError("请先选择或导入工程")
        live_snap = self._resolve_live_snapshot(resolved)
        if live_snap is not None:
            raise ValueError("当前为画布快照，无法写回本地磁盘；请切换到本地或导入的 .eprj3 工程")

        pcb_index_raw = payload.get("pcb_index")
        pcb_index = int(pcb_index_raw) if pcb_index_raw is not None else None
        raw_opts = dict(payload.get("options") or {})
        if pcb_index is not None:
            raw_opts.setdefault("pcb_index", pcb_index)
        model_id = str(payload.get("model") or RULES_MODEL_ID)
        notices: list[str] = []

        t0 = time.perf_counter()
        res = self.execute(
            command,
            resolved,
            raw_opts,
            dry_run=False,
            model_id=model_id,
            notices=notices,
        )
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

        return {
            "ok": True,
            "command": command,
            "project": resolved,
            "pcb_index": geom_bundle["pcb_index"],
            "result": res,
            "summary": board_res.get("summary") or {},
            "geometry": geom_bundle["geometry"],
            "audit": geom_bundle["audit"],
            "snapshots": geom_bundle["snapshots"],
            "warnings": res.get("writeback_warnings") or [],
            "notices": notices,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000),
        }

    # ---- Studio T7 & Phase 2 Live Sync ---------------------------------
    def _resolve_studio_target(self, project: str | None, pcb_index: int | None = None) -> tuple[str, Path, int | None]:
        resolved = self.resolve_project(project, None)
        if not resolved:
            raise ValueError("请先选择或导入工程")
        live_snap = self._resolve_live_snapshot(resolved)
        target_path: Path = Path(live_snap.manifest_path) if live_snap is not None else Path(resolved)
        eff_idx = live_snap.active_pcb_index if (live_snap is not None and pcb_index is None) else pcb_index
        return resolved, target_path, eff_idx

    def studio_smt_cost(self, payload: dict[str, Any]) -> dict[str, Any]:
        pcb_raw = payload.get("pcb_index")
        pcb_idx = int(pcb_raw) if pcb_raw not in (None, "") else None
        resolved, target_path, eff_idx = self._resolve_studio_target(
            str(payload.get("project") or "").strip() or None,
            pcb_idx,
        )
        res = analyze_project_smt_cost(target_path, pcb_index=eff_idx)
        return {**res, "project": resolved, "pcb_index": res.get("selected_pcb_index", eff_idx or 0)}

    def studio_assembly_export(self, payload: dict[str, Any]) -> dict[str, Any]:
        pcb_raw = payload.get("pcb_index")
        pcb_idx = int(pcb_raw) if pcb_raw not in (None, "") else None
        resolved, target_path, eff_idx = self._resolve_studio_target(
            str(payload.get("project") or "").strip() or None,
            pcb_idx,
        )
        side = str(payload.get("side") or "both").strip().lower()
        fmt = str(payload.get("format") or "html").strip().lower()
        if fmt not in ("html", "svg"):
            fmt = "html"
        self.report_dir.mkdir(parents=True, exist_ok=True)
        stamp = int(time.time() * 1000)
        safe_stem = "".join(ch if ch.isalnum() or ch in ("_", "-") else "_" for ch in Path(target_path).stem)[:48] or "board"
        out_path = self.report_dir / f"{safe_stem}_{side}_{stamp}_assembly.{fmt}"
        res = generate_assembly_drawing(
            target_path,
            out=out_path,
            side=side,
            format=fmt,
            pcb_index=eff_idx,
        )
        token = self._register_report(Path(res["output_path"]))
        return {
            **res,
            "project": resolved,
            "report_id": token,
            "report_url": f"/reports/{token}",
            "download_url": f"/reports/{token}?download=1",
        }

    def live_sync_status(self, session_id: str | None = None) -> dict[str, Any]:
        return self.live_sync.get_status(session_id=session_id)

    def live_sync_register(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.live_sync.register_session(payload)

    def live_sync_push(self, payload: dict[str, Any]) -> dict[str, Any]:
        snap_payload = payload.get("snapshot") if isinstance(payload.get("snapshot"), dict) else payload
        snap_res = self.upload_live_snapshot(snap_payload)
        sess = self.live_sync.record_pushed_snapshot(
            session_id=str(payload.get("session_id") or snap_res.get("active_pcb_uuid") or snap_res.get("project_ref") or ""),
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
            "width": float(payload["width"]) if payload.get("width") is not None else 260.0,
            "height": float(payload["height"]) if payload.get("height") is not None else 260.0,
            "designator": str(payload.get("designator") or ""),
            "label": str(payload.get("label") or ""),
        }
        session_id = str(payload.get("session_id") or "").strip() or None
        cmd = self.live_sync.enqueue_command(kind="navigate", payload=cmd_payload, session_id=session_id)
        wait_ms = int(payload.get("wait_ms") or 0)
        latest = self.live_sync.get_command(cmd.command_id, wait_ms=wait_ms) or cmd
        return {"ok": True, "command": latest.to_dict()}

    def live_sync_apply(self, payload: dict[str, Any]) -> dict[str, Any]:
        session_id = str(payload.get("session_id") or "").strip() or None
        canvas_ops = payload.get("canvas_ops")
        command_name = str(payload.get("command") or "").strip().lower()
        before_project = str(payload.get("project") or "").strip() or None
        preview_bundle: dict[str, Any] | None = None

        if not isinstance(canvas_ops, dict):
            if command_name not in ("silkscreen", "pin-labels", "chamfer"):
                raise ValueError("需传入 canvas_ops 或支持的 command（silkscreen / pin-labels / chamfer）")
            if not before_project:
                # Try resolving project_id from connected active session
                st = self.live_sync.get_status(session_id=session_id)
                active = st.get("active_session") or {}
                before_project = active.get("project_id") or None
            preview_bundle = self.studio_preview(
                {
                    "project": before_project,
                    "command": command_name,
                    "options": payload.get("options") or {},
                    "pcb_index": payload.get("pcb_index"),
                    "model": payload.get("model") or RULES_MODEL_ID,
                }
            )
            canvas_ops = preview_bundle.get("canvas_ops") or {}

        cmd_payload = {
            "command": command_name or "canvas_ops",
            "group_name": str(payload.get("group_name") or f"LayoutPolish {command_name or 'apply'}"),
            "auto_rebuild_pours": bool(payload.get("auto_rebuild_pours", command_name == "chamfer")),
            "capture_after": bool(payload.get("capture_after", True)),
            "before_project": before_project,
            "canvas_ops": canvas_ops,
        }
        cmd = self.live_sync.enqueue_command(kind="apply_canvas_ops", payload=cmd_payload, session_id=session_id)
        wait_ms = int(payload.get("wait_ms") or 0)
        latest = self.live_sync.get_command(cmd.command_id, wait_ms=wait_ms) or cmd
        out: dict[str, Any] = {
            "ok": True,
            "command": latest.to_dict(),
            "before_project": before_project,
            "total_ops": int(canvas_ops.get("total_ops", 0) or 0),
        }
        if preview_bundle is not None:
            out["diff_meta"] = preview_bundle.get("diff_meta")
            out["summary"] = preview_bundle.get("summary")
        return out

    def live_sync_request_capture(self, payload: dict[str, Any]) -> dict[str, Any]:
        session_id = str(payload.get("session_id") or "").strip() or None
        cmd = self.live_sync.enqueue_command(kind="capture_snapshot", payload={}, session_id=session_id)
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
                session_id=session_id or str(snap_res.get("active_pcb_uuid") or snap_res.get("project_ref") or ""),
                project_id=str(snap_res["project_ref"]),
                title=str(snap_res.get("active_pcb_title") or snap_res.get("project_name") or "LivePCB"),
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


def _find_endpoint(model_id: str) -> ModelEndpoint | None:
    return resolve_endpoint(model_id)


def origin_allowed(origin: str | None, extra: list[str]) -> bool:
    if origin is None:
        return True
    clean = origin.strip()
    if not clean:
        return True
    if clean.lower() == "null":
        return False
    if "*" in extra or clean in extra:
        return True
    parsed = urlparse(clean)
    scheme = parsed.scheme.lower()
    if scheme in LOCAL_ORIGIN_SCHEMES:
        return True
    if scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    return host in LOCAL_HOSTS or any(host == s or host.endswith("." + s) for s in EDA_ORIGIN_SUFFIXES)


def make_handler(
    backend: BridgeBackend,
    allow_origins: list[str],
    bound_host: str,
    *,
    session_token: str | None = None,
    allow_handshake: bool = True,
) -> type[BaseHTTPRequestHandler]:
    expected_token = (session_token or "").strip() or secrets.token_urlsafe(32)

    class Handler(BaseHTTPRequestHandler):
        server_version = f"LayoutPolish/{__version__}"

        def log_message(self, fmt: str, *args: Any) -> None:  # quieter console & redact query tokens
            if not self.path.startswith("/static/") and sys.stderr is not None:
                safe_args = tuple(
                    _LOG_TOKEN_RE.sub(r"\1***", a) if isinstance(a, str) else a
                    for a in args
                )
                super().log_message(fmt, *safe_args)

        # ---- helpers ----
        def _host_ok(self) -> bool:
            raw = (self.headers.get("Host") or "").strip().lower()
            if raw.startswith("["):
                end = raw.find("]")
                host = raw[: end + 1] if end != -1 else raw
            else:
                host = raw.rsplit(":", 1)[0]
            return host in LOCAL_HOSTS or host == bound_host.lower()

        def _cors(self) -> None:
            origin = self.headers.get("Origin")
            if origin and origin_allowed(origin, allow_origins):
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
            if not origin_allowed(origin, allow_origins):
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
            if not provided or not secrets.compare_digest(provided, expected_token):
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
            inject = f"<script>window.__LP_SESSION_TOKEN__ = {json.dumps(expected_token)};</script>\n    "
            anchor = '<script src="/static/renderers.js"></script>'
            if anchor in html:
                html = html.replace(anchor, inject + anchor, 1)
            body = html.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "SAMEORIGIN")
            self.end_headers()
            self.wfile.write(body)

        def _handle_handshake(self) -> None:
            if not allow_handshake:
                self._json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "桥接已禁用自动握手，请通过本地状态文件传递令牌"})
                return
            client_id = (self.headers.get(CLIENT_HEADER) or "").strip().lower()
            if client_id not in ALLOWED_HANDSHAKE_CLIENTS:
                self._json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "error": f"握手拒绝：缺少有效的 {CLIENT_HEADER} 客户端标识"},
                )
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
                    "token": expected_token,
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
                inject = f"<script>window.__LP_SESSION_TOKEN__ = {json.dumps(expected_token)};</script>\n    "
                if "</head>" in html:
                    html = html.replace("</head>", inject + "</head>", 1)
                elif "<head>" in html:
                    html = html.replace("<head>", "<head>\n    " + inject, 1)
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
            target = backend.resolve_report_file(token)
            if target is None or not target.is_file():
                self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "report not found"})
                return
            body = target.read_bytes()
            qs = parse_qs(urlparse(self.path).query)
            force_dl = (qs.get("download") or ["0"])[0].lower() in ("1", "true", "yes")
            ctype = "image/svg+xml; charset=utf-8" if target.suffix.lower() == ".svg" else "text/html; charset=utf-8"
            self.send_response(HTTPStatus.OK)
            self._cors()
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if force_dl:
                safe_name = target.name.replace('"', "")
                self.send_header("Content-Disposition", f'attachment; filename="{safe_name}"')
            self.end_headers()
            self.wfile.write(body)

        # ---- verbs ----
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
                self._dispatch(backend.health)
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
                "/api/commands": backend.commands,
                "/api/models": backend.models,
                "/api/projects": backend.projects,
                "/api/eval-models": backend.get_eval_models,
                "/api/live/snapshots": backend.list_live_snapshots,
            }
            if path in auth_routes:
                if not self._token_ok():
                    return
                self._dispatch(auth_routes[path])
            elif path == "/api/studio/geometry":
                if not self._token_ok():
                    return
                qs = parse_qs(urlparse(self.path).query)
                proj_arg = (qs.get("project") or [""])[0] or None
                pcb_idx_raw = (qs.get("pcb_index") or [None])[0]
                pcb_idx = int(pcb_idx_raw) if pcb_idx_raw not in (None, "") else None
                cmp_snap = (qs.get("compare_snapshot") or [""])[0] or None
                vendor_arg = (qs.get("vendor") or [RULES_MODEL_ID])[0] or RULES_MODEL_ID
                self._dispatch(
                    lambda: backend.studio_geometry(
                        proj_arg,
                        pcb_index=pcb_idx,
                        compare_snapshot=cmp_snap,
                        vendor=vendor_arg,
                    )
                )
            elif path == "/api/studio/snapshots":
                if not self._token_ok():
                    return
                qs = parse_qs(urlparse(self.path).query)
                proj_arg = (qs.get("project") or [""])[0] or None
                self._dispatch(lambda: backend.studio_snapshots(proj_arg))
            elif path == "/api/studio/smt-cost":
                if not self._token_ok():
                    return
                qs = parse_qs(urlparse(self.path).query)
                proj_arg = (qs.get("project") or [""])[0] or None
                pcb_raw = (qs.get("pcb_index") or [None])[0]
                self._dispatch(lambda: backend.studio_smt_cost({"project": proj_arg, "pcb_index": pcb_raw}))
            elif path == "/api/live/sync/status":
                if not self._token_ok():
                    return
                qs = parse_qs(urlparse(self.path).query)
                sid = (qs.get("session_id") or [""])[0] or None
                self._dispatch(lambda: backend.live_sync_status(sid))
            elif path == "/api/live/sync/poll":
                if not self._token_ok():
                    return
                qs = parse_qs(urlparse(self.path).query)
                sid = (qs.get("session_id") or [""])[0] or None
                wait_raw = (qs.get("wait_ms") or ["0"])[0]
                self._dispatch(lambda: backend.live_sync_poll(sid, wait_ms=int(wait_raw or 0)))
            elif path == "/api/live/sync/command":
                if not self._token_ok():
                    return
                qs = parse_qs(urlparse(self.path).query)
                cid = (qs.get("command_id") or [""])[0] or None
                wait_raw = (qs.get("wait_ms") or ["0"])[0]
                self._dispatch(lambda: backend.live_sync_get_command(cid, wait_ms=int(wait_raw or 0)))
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
                backend.live_snapshots.max_upload_bytes
                if path in ("/api/live/snapshot", "/api/live/sync/push", "/api/live/sync/result", "/api/studio/import-epro2")
                else DEFAULT_MAX_POST_BYTES
            )
            try:
                raw = self._read_body(max_bytes=max_body_bytes)
                payload = json.loads(raw.decode("utf-8") or "{}") if raw else {}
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

            routes = {
                "/api/chat": lambda: backend.chat(payload),
                "/api/run": lambda: backend.run(payload),
                "/api/advise": lambda: backend.advise(payload),
                "/api/eval-models": lambda: backend.run_eval_models(payload),
                "/api/reports/open": lambda: backend.open_report_in_browser(payload),
                "/api/projects/add": lambda: backend.add_project(str(payload.get("path", ""))),
                "/api/live/snapshot": lambda: backend.upload_live_snapshot(payload),
                "/api/live/cleanup": lambda: backend.cleanup_live_snapshots(payload),
                "/api/studio/import-epro2": lambda: backend.studio_import_epro2(payload),
                "/api/studio/preview": lambda: backend.studio_preview(payload),
                "/api/studio/apply": lambda: backend.studio_apply(payload),
                "/api/studio/smt-cost": lambda: backend.studio_smt_cost(payload),
                "/api/studio/assembly-export": lambda: backend.studio_assembly_export(payload),
                "/api/live/sync/register": lambda: backend.live_sync_register(payload),
                "/api/live/sync/push": lambda: backend.live_sync_push(payload),
                "/api/live/sync/poll": lambda: backend.live_sync_poll(
                    str(payload.get("session_id") or "") or None,
                    wait_ms=int(payload.get("wait_ms") or 0),
                    session_meta=payload,
                ),
                "/api/live/sync/navigate": lambda: backend.live_sync_navigate(payload),
                "/api/live/sync/apply": lambda: backend.live_sync_apply(payload),
                "/api/live/sync/request-capture": lambda: backend.live_sync_request_capture(payload),
                "/api/live/sync/result": lambda: backend.live_sync_result(payload),
                "/api/models/key": lambda: backend.set_model_key(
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
                "/api/models/test": lambda: backend.test_model(str(payload.get("vendor", RECOMMENDED_VENDOR))),
            }
            if path in routes:
                self._dispatch(routes[path])
            else:
                self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

        def _dispatch(self, fn: Any) -> None:
            try:
                self._json(HTTPStatus.OK, fn())
            except (FileNotFoundError, ValueError) as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": redact_secrets(str(exc))})
            except Exception as exc:
                if sys.stderr is not None:
                    traceback.print_exc()
                self._json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"ok": False, "error": redact_secrets(f"{type(exc).__name__}: {exc}")},
                )

    return Handler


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
    token = (
        (session_token or "").strip()
        or os.environ.get(TOKEN_ENV_VAR, "").strip()
        or secrets.token_urlsafe(32)
    )
    httpd = BridgeHTTPServer(
        (host, port),
        make_handler(
            backend,
            list(allow_origins or []),
            host,
            session_token=token,
            allow_handshake=allow_handshake,
        ),
    )
    httpd.daemon_threads = True
    httpd.session_token = token
    httpd._state_dir = state_dir
    httpd._backend = backend
    if write_state:
        actual_port = int(httpd.server_address[1])
        httpd.state_file = write_bridge_state(host, actual_port, token, state_dir=state_dir)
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
