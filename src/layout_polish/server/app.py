"""Local HTTP bridge between the JLCEDA Pro sidebar extension and the Python engines.

Stdlib only (``http.server``). Binds to 127.0.0.1 by default, validates the ``Host``
header (anti DNS-rebinding) and only answers cross-origin calls from local / JLCEDA
origins, so arbitrary web pages cannot drive write-back operations.
"""

from __future__ import annotations

import json
import mimetypes
import os
import sys
import tempfile
import threading
import time
import traceback
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from layout_polish import __version__, services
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
    DEFAULT_VENDOR_PRESETS,
    RECOMMENDED_VENDOR,
    ModelEndpoint,
    get_preset_endpoint,
    is_endpoint_configured,
    load_local_env,
    resolve_endpoint,
    save_env_key,
    test_endpoint,
)
from layout_polish.agent.recommender import generate_focused_advice
from layout_polish.agent.summarize import help_text, summarize

STATIC_DIR = (Path(__file__).resolve().parent / "static").resolve()
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}
EDA_ORIGIN_SUFFIXES = ("lceda.cn", "easyeda.com", "jlceda.cn", "jlc.com")
LOCAL_ORIGIN_SCHEMES = ("file", "app", "eda", "chrome-extension", "moz-extension")
RULES_MODEL_ID = "rules"


class SidebarBackend:
    """Transport-independent request logic (unit-testable without sockets)."""

    def __init__(
        self,
        lceda_bin: str | None = None,
        samples_dirs: list[Path] | None = None,
        env_path: Path | None = None,
    ) -> None:
        self.lceda_bin = lceda_bin
        self.samples_dirs = samples_dirs
        self.env_path = env_path
        self.recent_paths: list[str] = []
        self._write_lock = threading.Lock()
        load_local_env(self.env_path)

    # ---- metadata -------------------------------------------------------
    def health(self) -> dict[str, Any]:
        return {"ok": True, "name": "LayoutPolish Agent", "version": __version__}

    def commands(self) -> dict[str, Any]:
        return {"ok": True, "commands": public_command_specs()}

    def models(self) -> dict[str, Any]:
        load_local_env(self.env_path)
        items: list[dict[str, Any]] = [
            {"id": RULES_MODEL_ID, "label": "规则引擎", "model": "offline", "configured": True}
        ]
        for preset in DEFAULT_VENDOR_PRESETS:
            ep = resolve_endpoint(preset.vendor) or preset
            items.append(
                {
                    "id": ep.vendor,
                    "label": ep.vendor,
                    "model": ep.model,
                    "default_model": preset.model,
                    "base_url": ep.base_url,
                    "default_base_url": preset.base_url,
                    "configured": is_endpoint_configured(ep),
                    "recommended": ep.vendor == RECOMMENDED_VENDOR,
                    "env": ep.api_key_env,
                    "model_env": ep.model_env,
                    "base_url_env": ep.base_url_env,
                }
            )
        return {"ok": True, "recommended_vendor": RECOMMENDED_VENDOR, "models": items}

    def set_model_key(
        self,
        vendor: str,
        api_key: str | None = None,
        *,
        base_url: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        """Save API key (and optional Base URL / Model overrides) into local gitignored `.env`."""
        preset = get_preset_endpoint(vendor.strip())
        if preset is None:
            raise ValueError(f"未找到模型厂商：{vendor}")
        if api_key is not None:
            save_env_key(preset.api_key_env, api_key, env_path=self.env_path)
        if base_url is not None:
            clean_url = base_url.strip()
            save_env_key(preset.base_url_env, "" if clean_url == preset.base_url else clean_url, env_path=self.env_path)
        if model is not None:
            clean_model = model.strip()
            save_env_key(preset.model_env, "" if clean_model == preset.model else clean_model, env_path=self.env_path)
        resolved = resolve_endpoint(preset.vendor) or preset
        return {
            "ok": True,
            "vendor": resolved.vendor,
            "env": resolved.api_key_env,
            "model": resolved.model,
            "base_url": resolved.base_url,
            "configured": is_endpoint_configured(resolved),
        }

    def test_model(self, vendor: str) -> dict[str, Any]:
        """Verify live connectivity to ``vendor`` using currently saved `.env` / environment config."""
        load_local_env(self.env_path)
        ep = _find_endpoint(vendor.strip())
        if ep is None:
            raise ValueError(f"未找到模型厂商：{vendor}")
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
        manifest = p if p.suffix.lower() == ".eprj3" else next(iter(sorted(p.glob("*.eprj3"))), None) if p.is_dir() else None
        if manifest is None or not manifest.is_file():
            raise FileNotFoundError(f"未找到 .eprj3 工程：{path}")
        key = str(manifest.parent)
        if key not in self.recent_paths:
            self.recent_paths.insert(0, key)
        return {"ok": True, "project": services._project_entry(manifest, "recent")}

    # ---- execution ------------------------------------------------------
    def resolve_project(self, project: str | None, hint: str | None) -> str | None:
        for candidate in (hint, project):
            if not candidate:
                continue
            p = Path(candidate)
            if p.exists():
                return candidate
            target_name = p.stem.lower() if p.suffix.lower() == ".eprj3" else p.name.lower()
            for include_sessions in (False, True):
                for item in self.projects(include_sessions=include_sessions)["projects"]:
                    if item["name"].lower() in (candidate.lower(), target_name):
                        return item["path"]
        return project or None

    def execute(self, command: str, project: str | None, kwargs: dict[str, Any], dry_run: bool) -> dict[str, Any]:
        if command not in COMMAND_SPECS:
            raise ValueError(f"未知命令：{command}")
        spec = COMMAND_SPECS[command]
        if spec["needs_project"] and not project:
            raise ValueError("请先选择工程（点击输入框下方的文件夹图标，或输入 @ 选择）")
        bin_ = self.lceda_bin
        if command == "audit":
            return services.build_audit_report(project, **kwargs)  # type: ignore[arg-type]
        if command == "validate":
            return services.run_validate(project, lceda_bin=bin_)  # type: ignore[arg-type]
        if command == "doctor":
            return services.run_doctor(lceda_bin=bin_)
        if command == "projects":
            return self.projects()
        if command == "help":
            return {"text": help_text()}
        runner = services.run_silkscreen if command == "silkscreen" else services.run_chamfer
        if dry_run:
            return runner(project, lceda_bin=bin_, dry_run=True, **kwargs)  # type: ignore[arg-type]
        with self._write_lock:
            return runner(project, lceda_bin=bin_, dry_run=False, **kwargs)  # type: ignore[arg-type]

    def _respond(self, intent: Intent, project: str | None, dry_run: bool, notices: list[str]) -> dict[str, Any]:
        command = intent.command
        assert command is not None
        resolved = self.resolve_project(project, intent.project_hint)
        writes = bool(COMMAND_SPECS[command]["writes"])
        t0 = time.perf_counter()
        result = self.execute(command, resolved, intent.options, dry_run=dry_run and writes)
        reply = help_text() if command == "help" else summarize(command, result)
        return {
            "ok": True,
            "reply": reply,
            "command": command,
            "intent": intent.to_dict(),
            "project": resolved,
            "options": intent.options,
            "result": result,
            "dry_run": bool(dry_run and writes),
            "pending_write": bool(dry_run and writes),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000),
            "notices": notices + intent.errors,
        }

    def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Direct command execution (quick-action buttons and "confirm write-back")."""
        command = str(payload.get("command", "")).lower()
        if command not in COMMAND_SPECS:
            raise ValueError(f"未知命令：{command}")
        errors: list[str] = []
        raw = payload.get("options") or {}
        kwargs = apply_flags(command, raw, errors) if any(str(k).startswith("--") for k in raw) else dict(raw)
        intent = Intent(command=command, options=kwargs, source="button", errors=errors)
        return self._respond(intent, payload.get("project"), bool(payload.get("dry_run", True)), [])

    def advise(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Generate targeted remediation advice for M3/M4/M5 using real audit data (+ optional LLM)."""
        resolved = self.resolve_project(payload.get("project"), None)
        if not resolved:
            raise ValueError("请先选择工程后再生成整改方案")
        focus = str(payload.get("focus") or "M3").upper()
        model_id = str(payload.get("model") or RULES_MODEL_ID)
        endpoint = _find_endpoint(model_id) if model_id != RULES_MODEL_ID else None

        t0 = time.perf_counter()
        audit_report = services.build_audit_report(resolved)
        boards = audit_report.get("boards") or []
        if not boards:
            raise ValueError("工程中未找到 PCB 文件")
        advice = generate_focused_advice(boards[0], focus, endpoint=endpoint)
        reply = advice.get("llm_advice") or f"已基于真实体检数据生成「{advice['title']}」（共 {len(advice['steps'])} 条操作建议）。"
        return {
            "ok": True,
            "reply": reply,
            "command": "advise",
            "intent": {"command": "advise", "source": "llm" if advice["source"] != "rules" else "rules"},
            "project": resolved,
            "result": advice,
            "dry_run": True,
            "pending_write": False,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000),
            "notices": advice.get("notices") or [],
        }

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
                intent = route_with_llm(message, endpoint)
            except Exception as exc:  # network / key / JSON errors -> offline fallback
                notices.append(f"大模型调用失败，已回退规则引擎：{exc}")
                intent = route_by_rules(message)
        else:
            intent = route_by_rules(message)

        if intent.command is None:
            reply = intent.reply or (
                "；".join(intent.errors) if intent.errors else "我没太理解你的需求。" + "\n" + help_text()
            )
            return {"ok": True, "reply": reply, "command": None, "intent": intent.to_dict(), "notices": notices}
        return self._respond(intent, payload.get("project"), dry_run, notices)


def _find_endpoint(model_id: str) -> ModelEndpoint | None:
    return resolve_endpoint(model_id)


def origin_allowed(origin: str | None, extra: list[str]) -> bool:
    if not origin or "*" in extra or origin in extra:
        return True
    if origin in ("null", "file://"):
        return True
    parsed = urlparse(origin)
    if parsed.scheme.lower() in LOCAL_ORIGIN_SCHEMES:
        return True
    host = (parsed.hostname or "").lower()
    return host in LOCAL_HOSTS or any(host == s or host.endswith("." + s) for s in EDA_ORIGIN_SUFFIXES)


def make_handler(backend: SidebarBackend, allow_origins: list[str], bound_host: str) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = f"LayoutPolish/{__version__}"

        def log_message(self, fmt: str, *args: Any) -> None:  # quieter console
            if not self.path.startswith("/static/") and sys.stderr is not None:
                super().log_message(fmt, *args)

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
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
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
                self._json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "非法 Host 头"})
                return False
            origin = self.headers.get("Origin")
            if not origin_allowed(origin, allow_origins):
                self.log_message("rejected origin %s (use --allow-origin to permit)", origin)
                self._json(HTTPStatus.FORBIDDEN, {"ok": False, "error": f"Origin 未授权：{origin}"})
                return False
            return True

        def _static(self, rel: str) -> None:
            target = (STATIC_DIR / rel).resolve()
            if STATIC_DIR not in target.parents or not target.is_file():
                self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
                return
            body = target.read_bytes()
            ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", f"{ctype}; charset=utf-8" if ctype.startswith("text") or "javascript" in ctype else ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        # ---- verbs ----
        def do_OPTIONS(self) -> None:  # noqa: N802 (http.server naming)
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
            routes = {
                "/api/health": backend.health,
                "/api/commands": backend.commands,
                "/api/models": backend.models,
                "/api/projects": backend.projects,
            }
            if path in routes:
                self._dispatch(routes[path])
            elif path in ("/", "/index.html"):
                self._static("index.html")
            elif path.startswith("/static/"):
                self._static(path[len("/static/"):])
            else:
                self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

        def _read_body(self) -> bytes:
            te = (self.headers.get("Transfer-Encoding") or "").lower()
            if "chunked" in te:
                chunks: list[bytes] = []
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
                    chunks.append(self.rfile.read(size))
                    self.rfile.readline()  # consume trailing CRLF
                return b"".join(chunks)
            length = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(length) if length > 0 else b""

        def do_POST(self) -> None:  # noqa: N802
            if not self._guard():
                return
            path = urlparse(self.path).path
            try:
                raw = self._read_body()
                payload = json.loads(raw.decode("utf-8") or "{}") if raw else {}
            except (ValueError, UnicodeDecodeError):
                self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "请求体不是合法 JSON"})
                return
            routes = {
                "/api/chat": lambda: backend.chat(payload),
                "/api/run": lambda: backend.run(payload),
                "/api/advise": lambda: backend.advise(payload),
                "/api/projects/add": lambda: backend.add_project(str(payload.get("path", ""))),
                "/api/models/key": lambda: backend.set_model_key(
                    str(payload.get("vendor", "")),
                    None if "api_key" not in payload or payload.get("api_key") is None else str(payload.get("api_key", "")),
                    base_url=None if "base_url" not in payload or payload.get("base_url") is None else str(payload.get("base_url", "")),
                    model=None if "model" not in payload or payload.get("model") is None else str(payload.get("model", "")),
                ),
                "/api/models/test": lambda: backend.test_model(str(payload.get("vendor", ""))),
            }
            if path in routes:
                self._dispatch(routes[path])
            else:
                self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

        def _dispatch(self, fn: Any) -> None:
            try:
                self._json(HTTPStatus.OK, fn())
            except (FileNotFoundError, ValueError) as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            except Exception as exc:  # surface engine errors to the sidebar instead of a dead socket
                if sys.stderr is not None:
                    traceback.print_exc()
                self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    return Handler


def create_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    *,
    lceda_bin: str | None = None,
    allow_origins: list[str] | None = None,
    backend: SidebarBackend | None = None,
) -> ThreadingHTTPServer:
    backend = backend or SidebarBackend(lceda_bin=lceda_bin)
    httpd = ThreadingHTTPServer((host, port), make_handler(backend, list(allow_origins or []), host))
    httpd.daemon_threads = True
    return httpd


def _ensure_std_streams() -> None:
    """Under Windows ``pythonw.exe``, ``sys.stdout`` and ``sys.stderr`` are ``None``."""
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
) -> None:
    _ensure_std_streams()
    httpd = create_server(host, port, lceda_bin=lceda_bin, allow_origins=allow_origins)
    url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '') else host}:{httpd.server_address[1]}/"
    print(f"LayoutPolish 侧边栏服务已启动：{url}")
    print("在嘉立创 EDA 顶部菜单「LayoutPolish → 打开 / 收起侧边栏」即可使用；按 Ctrl+C 停止。")
    if open_browser:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        httpd.server_close()
