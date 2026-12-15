"""Native desktop (pywebview / Edge WebView2) and browser launcher for LayoutPolish Studio."""

from __future__ import annotations

import argparse
import base64
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import webbrowser
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from layout_polish import __version__
from layout_polish.server import lifecycle
from layout_polish.studio.diag import diag
from layout_polish.studio.workspace import default_samples_dirs, find_studio_dist_dir

# Lifecycle entry points, re-exported at module level so tests can
# monkeypatch either ``layout_polish.studio.launcher.<name>`` or
# ``layout_polish.server.lifecycle.<name>``; _resolve_lifecycle_fn()
# prefers whichever copy was patched.
bridge_status = lifecycle.bridge_status
read_bridge_token = lifecycle.read_bridge_token
start_bridge_background = lifecycle.start_bridge_background
_ORIG_LIFECYCLE_FNS = {
    "bridge_status": lifecycle.bridge_status,
    "read_bridge_token": lifecycle.read_bridge_token,
    "start_bridge_background": lifecycle.start_bridge_background,
}


def _resolve_lifecycle_fn(name: str) -> Any:
    """Return the lifecycle function to call, honouring a monkeypatch
    applied either to this module or to ``lifecycle`` itself."""
    orig = _ORIG_LIFECYCLE_FNS[name]
    current_global = globals().get(name)
    if current_global is not None and current_global is not orig:
        return current_global
    current_module = getattr(lifecycle, name, None)
    if current_module is not None and current_module is not orig:
        return current_module
    return orig


class StudioJsApi:
    """Native desktop bridge exposed to `window.pywebview.api` inside the `.exe` / WebView2 shell."""

    def __init__(self, webview_mod: Any = None) -> None:
        self._webview = webview_mod
        self._window: Any = None

    def bind_window(self, window: Any) -> None:
        self._window = window

    def _folder_dialog_type(self) -> Any:
        if self._webview is not None:
            fd = getattr(self._webview, "FileDialog", None)
            if fd is not None and hasattr(fd, "FOLDER"):
                return fd.FOLDER
            return getattr(self._webview, "FOLDER_DIALOG", 20)
        return 20

    def _open_dialog_type(self) -> Any:
        if self._webview is not None:
            fd = getattr(self._webview, "FileDialog", None)
            if fd is not None and hasattr(fd, "OPEN"):
                return fd.OPEN
            return getattr(self._webview, "OPEN_DIALOG", 10)
        return 10

    def pick_project_folder(self) -> dict[str, Any]:
        """Prompt the user to pick a local `.eprj3` project folder via native OS dialog."""
        if self._window is None:
            return {"ok": False, "error": "桌面窗口未就绪"}
        res = self._window.create_file_dialog(self._folder_dialog_type())
        if not res:
            return {"ok": False, "cancelled": True}
        selected = str(res[0] if isinstance(res, (list, tuple)) else res)
        return {"ok": True, "path": selected}

    def pick_epro2_file(self) -> dict[str, Any]:
        """Prompt the user to pick a `.epro2` archive and return base64 payload."""
        if self._window is None:
            return {"ok": False, "error": "桌面窗口未就绪"}
        res = self._window.create_file_dialog(
            self._open_dialog_type(),
            allow_multiple=False,
            file_types=("JLCEDA Pro Archive (*.epro2;*.zip)", "All files (*.*)"),
        )
        if not res:
            return {"ok": False, "cancelled": True}
        file_path = Path(str(res[0] if isinstance(res, (list, tuple)) else res))
        if not file_path.is_file():
            return {"ok": False, "error": f"文件不存在：{file_path}"}
        raw = file_path.read_bytes()
        return {
            "ok": True,
            "filename": file_path.name,
            "content_base64": base64.b64encode(raw).decode("ascii"),
        }


def _is_tcp_port_open(host: str, port: int) -> bool:
    """Return True if a service is already listening on `(host, port)`."""
    if port <= 0:
        return False
    probe_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
    try:
        with socket.create_connection((probe_host, port), timeout=0.2):
            return True
    except OSError:
        return False


def _find_edge_or_chrome() -> str | None:
    if os.name == "nt":
        program_files = [
            os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
            os.environ.get("ProgramFiles", r"C:\Program Files"),
            os.environ.get("LocalAppData", ""),
        ]
        rel_paths = [
            r"Microsoft\Edge\Application\msedge.exe",
            r"Google\Chrome\Application\chrome.exe",
        ]
        for base in program_files:
            if not base:
                continue
            for rel in rel_paths:
                p = Path(base) / rel
                if p.is_file():
                    return str(p)
    for exe in ("msedge", "google-chrome", "chromium"):
        hit = shutil.which(exe)
        if hit:
            return hit
    return None


def _browser_app_profile_dir() -> Path | None:
    """Return a dedicated Edge/Chrome app profile dir so closing the app window stops the server."""
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        profile = base / "LayoutPolish" / "studio_app_profile"
    else:
        profile = Path.home() / ".layout_polish" / "studio_app_profile"
    try:
        profile.mkdir(parents=True, exist_ok=True)
        return profile
    except OSError:
        return None


def _webview_storage_path() -> Path | None:
    """Explicit WebView2 user-data folder for the pywebview window.

    pywebview runs in private mode by default, in which case its winforms
    backend puts the WebView2 user-data folder in
    ``tempfile.TemporaryDirectory()`` (winforms.py) — so a frozen exe
    launched in a context where no temp dir is usable (D-STUDIO-EXE-01:
    scheduled-task launch) dies in ``webview.start()`` with
    "No usable temporary directory found" before any window appears.
    Pointing it at a proven-writable folder removes the temp-dir
    dependency from the primary window path entirely. Cookies / local
    storage then persist there, like any desktop app profile.

    Candidates are probed for writability first: the per-user profile
    folder, then the exe directory (proven writable in every context
    the frozen exe has run in so far). Returns None when neither works —
    the caller then lets pywebview fall back to its legacy tempfile
    behaviour instead of failing outright.
    """
    from layout_polish.studio.diag import exe_dir, probe_writable_dir

    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        candidates = [base / "LayoutPolish" / "webview2-data"]
    else:
        candidates = [Path.home() / ".layout_polish" / "webview2-data"]
    frozen_dir = exe_dir()
    if frozen_dir is not None:
        candidates.append(frozen_dir / "webview2-data")
    for cand in candidates:
        if probe_writable_dir(cand):
            return cand
    return None


def _ensure_usable_temp_dir() -> None:
    """Make sure ``tempfile`` has a usable directory in this process.

    Belt-and-braces next to the explicit ``storage_path`` above: other
    code paths (report export, ``.epro2`` import, the bridge log) also
    call ``tempfile``, and a frozen exe inherits whatever TEMP/TMP the
    launching context gave it. If the inherited temp dir is unusable,
    fall back to a probed-writable directory (per-user Temp, then the
    exe directory) instead of letting a later ``tempfile`` call raise.
    Never raises itself.
    """
    from layout_polish.studio.diag import exe_dir, probe_writable_dir

    try:
        tempfile.gettempdir()
        return
    except OSError:
        pass
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        candidates = [base / "Temp"]
    else:
        candidates = [Path.home() / ".layout_polish" / "tmp"]
    frozen_dir = exe_dir()
    if frozen_dir is not None:
        candidates.append(frozen_dir / ".layout_polish_tmp")
    for cand in candidates:
        if probe_writable_dir(cand):
            os.environ["TEMP"] = str(cand)
            os.environ["TMP"] = str(cand)
            tempfile.tempdir = str(cand)
            diag(f"launch: 系统临时目录不可用，已改用 {cand}")
            return
    diag("launch: 系统临时目录不可用，且备用目录也无法使用")


def _open_standalone_browser_window(
    url: str,
    *,
    width: int = 1440,
    height: int = 900,
) -> subprocess.Popen[Any] | None:
    exe = _find_edge_or_chrome()
    if exe:
        cmd = [
            exe,
            f"--app={url}",
            f"--window-size={width},{height}",
            "--no-first-run",
            "--no-default-browser-check",
        ]
        profile = _browser_app_profile_dir()
        if profile is not None:
            cmd.append(f"--user-data-dir={profile}")
        # Never log the full URL: in dev mode it carries the session token.
        diag(f"fallback: 启动独立浏览器 {exe} --app={url.split('?')[0].split('#')[0]}")
        try:
            proc = subprocess.Popen(cmd)
        except OSError:
            diag(f"fallback: 启动 {exe} 失败：\n" + traceback.format_exc())
            proc = None
        if proc is not None:
            diag(f"fallback: 浏览器进程已启动 pid={proc.pid}")
            # A window that dies instantly is the failure mode seen in
            # D-STUDIO-EXE-01 (fallback printed, no window anywhere):
            # record it instead of parking silently in the wait loop.
            time.sleep(3)
            rc = proc.poll()
            if rc is None:
                diag("fallback: 浏览器进程 3s 后仍在运行")
            else:
                diag(f"fallback: 浏览器进程 3s 内已退出（exit={rc}），窗口未出现")
            return proc
    diag("fallback: 未找到 Edge/Chrome，改用系统默认浏览器打开")
    webbrowser.open(url)
    return None


def _wait_for_browser_session(
    proc: subprocess.Popen[Any] | None,
    server_thread: threading.Thread,
) -> None:
    """Keep local bridge alive while Edge/Chrome --app window or server thread is active."""
    try:
        if proc is not None:
            started_at = time.monotonic()
            adopted_by_existing_browser = False
            while server_thread.is_alive():
                if not adopted_by_existing_browser:
                    rc = proc.poll()
                    if rc is not None:
                        if (time.monotonic() - started_at) < 2.0:
                            adopted_by_existing_browser = True
                        else:
                            break
                time.sleep(0.5)
            return
        while server_thread.is_alive():
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass


def _build_studio_url(
    host: str,
    port: int,
    token: str,
    *,
    project: str | None = None,
    dev_url: str | None = None,
) -> str:
    backend_url = f"http://{host}:{port}"
    if dev_url:
        params: dict[str, str] = {"backend": backend_url}
        if project:
            params["project"] = project
        sep = "&" if "?" in dev_url else "?"
        # Keep the session token out of the query string (and therefore out
        # of server logs and Referer headers).  The dev client reads it from
        # the URL fragment, which is never sent to a server.
        fragment = urlencode({"token": token})
        base = dev_url.split("#", 1)[0]
        return f"{base}{sep}{urlencode(params)}#{fragment}"
    if project:
        return f"{backend_url}/studio?{urlencode({'project': project})}"
    return f"{backend_url}/studio"


def _adopt_existing_bridge(host: str, port: int) -> dict[str, Any] | None:
    """Probe ``host:port`` for a healthy same-version LayoutPolish bridge.

    Returns ``{"host", "port", "token", "version", "url"}`` when a bridge
    is running there with ``version == layout_polish.__version__`` and
    ``live_canvas_supported`` and its session token can be read from the
    restricted per-user state file; otherwise ``None`` (nothing listening,
    a stale version, no Live Canvas support, or no readable token — the
    caller decides the next step instead of silently starting a second
    bridge). Unit-testable without a real server by monkeypatching
    ``bridge_status`` / ``read_bridge_token``.
    """
    if port <= 0:
        return None
    status = _resolve_lifecycle_fn("bridge_status")(host, port) or {}
    if not status.get("running"):
        return None
    if not lifecycle.bridge_is_current(status):
        return None
    token = _resolve_lifecycle_fn("read_bridge_token")(port)
    if not token:
        return None
    return {
        "host": host,
        "port": int(port),
        "token": str(token),
        "version": status.get("version"),
        "url": f"http://{host}:{int(port)}",
    }


def _bridge_watch_thread(host: str, port: int) -> threading.Thread:
    """Daemon thread that stays alive while the adopted bridge responds,
    so the browser-session wait can end when the bridge stops."""

    def _watch() -> None:
        while True:
            try:
                status = _resolve_lifecycle_fn("bridge_status")(host, port) or {}
            except Exception:
                return
            if not status.get("running"):
                return
            time.sleep(0.5)

    thread = threading.Thread(target=_watch, name="layout-polish-bridge-watch", daemon=True)
    thread.start()
    return thread


def _watch_start_block(
    main_thread_id: int,
    done: threading.Event,
    *,
    delays: tuple[float, ...] = (20.0, 60.0),
) -> None:
    """Diagnostic watchdog for a blocked ``webview.start()``.

    ``webview.start()`` is *supposed* to block until the window closes, so
    silence alone proves nothing; but if it never returns *and* no window
    ever appeared (D-STUDIO-EXE-01), the main-thread stack is the only
    evidence of where it is stuck. Dump it to the diag log after each
    delay until ``done`` is set (i.e. ``start()`` returned or raised).
    Note: a main thread parked in ``thread.Join`` inside winforms
    ``create_window`` means the GUI thread is running its message loop,
    i.e. the window is open — that is the normal case, not a hang.
    """
    for delay in delays:
        if done.wait(timeout=delay):
            return
        try:
            frame = sys._current_frames().get(main_thread_id)
            stack = (
                "".join(traceback.format_stack(frame))
                if frame is not None
                else "<main thread frame unavailable>"
            )
        except Exception as exc:  # pragma: no cover - defensive
            stack = f"<stack dump failed: {exc}>"
        diag(
            f"pywebview start() 未返回（已等待 {delay:.0f}s；主线程若停在 "
            f"thread.Join，说明窗口已打开属正常）：\n{stack}"
        )


def _open_studio_window(
    url: str,
    *,
    use_browser: bool = False,
    auto_open: bool = True,
    width: int = 1440,
    height: int = 900,
    wait_thread: threading.Thread | None = None,
) -> str:
    """Open Studio in pywebview (blocking) or a standalone browser app
    window, waiting on ``wait_thread`` in browser mode. Returns the mode
    (``"pywebview"`` or ``"browser"``). The caller owns the server /
    bridge lifecycle; this helper never shuts anything down."""
    # Never log the full URL: in dev mode it carries the session token.
    diag(
        "open_studio_window: "
        f"use_browser={use_browser} auto_open={auto_open} "
        f"url={url.split('?')[0].split('#')[0]}"
    )
    mode = "browser"
    launched_pywebview = False
    if not use_browser:
        try:
            import webview as webview_mod  # type: ignore[import-not-found]
        except Exception as exc:
            webview_mod = None
            diag("open_studio_window: pywebview 导入失败：\n" + traceback.format_exc())
            if sys.stderr is not None:
                print(
                    f"[LayoutPolish Studio] pywebview 加载失败（{exc}），自动切换独立无框桌面浏览器窗口。",
                    file=sys.stderr,
                )

        if webview_mod is not None:
            diag("open_studio_window: pywebview 已导入，创建窗口…")
            start_done = threading.Event()
            watchdog = threading.Thread(
                target=_watch_start_block,
                args=(threading.main_thread().ident, start_done),
                daemon=True,
                name="layout-polish-webview-watchdog",
            )
            try:
                js_api = StudioJsApi(webview_mod)
                window = webview_mod.create_window(
                    "LayoutPolish Studio",
                    url,
                    width=width,
                    height=height,
                    min_size=(1060, 680),
                    background_color="#0C1017",
                    js_api=js_api,
                )
                js_api.bind_window(window)
                diag("open_studio_window: create_window 完成，调用 webview.start()…")
                start_kw: dict[str, Any] = {}
                storage_path = _webview_storage_path()
                if storage_path is not None:
                    # Explicit user-data folder: without it pywebview's
                    # private mode falls back to tempfile.TemporaryDirectory()
                    # and a frozen exe with a broken TEMP dies here
                    # (D-STUDIO-EXE-01). See _webview_storage_path().
                    start_kw["storage_path"] = str(storage_path)
                    diag(f"open_studio_window: WebView2 数据目录 {storage_path}")
                else:
                    diag("open_studio_window: 无可用 WebView2 数据目录，沿用 pywebview 默认（临时目录）")
                if os.name == "nt":
                    start_kw["gui"] = "edgechromium"
                watchdog.start()
                try:
                    webview_mod.start(**start_kw)
                finally:
                    start_done.set()
                diag("open_studio_window: webview.start() 已返回")
                mode = "pywebview"
                launched_pywebview = True
            except Exception as exc:
                start_done.set()
                diag("open_studio_window: pywebview 初始化失败：\n" + traceback.format_exc())
                if sys.stderr is not None:
                    print(
                        f"[LayoutPolish Studio] 原生 WebView2 初始化受限（{exc}），自动降级到独立无框 Edge/Chrome 窗口。",
                        file=sys.stderr,
                    )

    if not launched_pywebview:
        mode = "browser"
        if use_browser and sys.stderr is not None:
            print(f"[LayoutPolish Studio] 服务运行中：{url}", file=sys.stderr)
        diag("open_studio_window: 降级到独立浏览器窗口模式")
        proc = _open_standalone_browser_window(url, width=width, height=height) if auto_open else None
        if wait_thread is not None:
            _wait_for_browser_session(proc, wait_thread)
    return mode


def launch_studio(
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    project: str | None = None,
    lceda_bin: str | None = None,
    use_browser: bool = False,
    dev_url: str | None = None,
    width: int = 1440,
    height: int = 900,
    auto_open: bool = True,
) -> dict[str, Any]:
    """Start local bridge server and open LayoutPolish Studio in pywebview or browser app mode.

    Studio Phase 2: when a healthy same-version bridge is already
    listening on the requested port, adopt it (no second bridge, and
    the adopted bridge is NOT shut down on exit). A running stale
    bridge is restarted via ``lifecycle.start_bridge_background``;
    only when nothing is listening is a fresh bridge created here.
    """
    from layout_polish.server.app import BridgeBackend, _ensure_std_streams, create_server

    _ensure_std_streams()
    _ensure_usable_temp_dir()
    diag(
        f"launch_studio: 启动 host={host} port={port} "
        f"frozen={getattr(sys, 'frozen', False)} exe={sys.executable}"
    )
    dist_dir = find_studio_dist_dir()
    diag(f"launch_studio: 前端目录={dist_dir}")
    if dist_dir is None and not dev_url:
        raise FileNotFoundError(
            "未找到 Studio 前端构建产物（src/layout_polish/studio/web_dist/index.html）。"
            "请先在 studio/ 目录执行 npm run build。"
        )

    # --- Phase 2 adoption: reuse a healthy same-version bridge -------
    if port != 0:
        diag(f"launch_studio: 检查现有桥接 host={host} port={port}")
        adopted = _adopt_existing_bridge(host, port)
        diag(f"launch_studio: 现有桥接检查完成 adopted={adopted is not None}")
        if adopted is not None:
            diag(f"launch_studio: 已接管现有桥接 v{adopted['version']}（端口 {adopted['port']}）")
            url = _build_studio_url(
                host, adopted["port"], adopted["token"], project=project, dev_url=dev_url
            )
            mode = _open_studio_window(
                url,
                use_browser=use_browser,
                auto_open=auto_open,
                width=width,
                height=height,
                wait_thread=_bridge_watch_thread(host, adopted["port"]),
            )
            return {"ok": True, "mode": mode, "url": url, "port": adopted["port"], "adopted": True}

        # A bridge is running but stale / without Live Canvas support:
        # let lifecycle handle the old-version restart; never start a
        # second bridge on a random port next to it.
        running_status = _resolve_lifecycle_fn("bridge_status")(host, port) or {}
        diag(
            "launch_studio: 桥接状态 "
            f"running={bool(running_status.get('running'))} "
            f"version={running_status.get('version')} "
            f"api_rev={running_status.get('bridge_api_revision')} "
            f"capabilities={running_status.get('capabilities')}"
        )
        if running_status.get("running"):
            restarted = _resolve_lifecycle_fn("start_bridge_background")(
                host, port, lceda_bin=lceda_bin
            ) or {}
            if not restarted.get("ok") or not restarted.get("running"):
                raise RuntimeError(
                    "已有旧版桥接占用端口 "
                    f"{port}（v{running_status.get('version') or 'unknown'}）且无法自动重启："
                    f"{restarted.get('error') or '未知错误'}"
                )
            token = _resolve_lifecycle_fn("read_bridge_token")(port)
            if not token:
                raise RuntimeError(
                    f"重启后的桥接未返回会话令牌（端口 {port}），无法打开 Studio"
                )
            url = _build_studio_url(
                host, int(port), str(token), project=project, dev_url=dev_url
            )
            mode = _open_studio_window(
                url,
                use_browser=use_browser,
                auto_open=auto_open,
                width=width,
                height=height,
                wait_thread=_bridge_watch_thread(host, int(port)),
            )
            # The restarted bridge is a detached background process, not
            # owned by this launch: adopt it, do not shut it down.
            return {"ok": True, "mode": mode, "url": url, "port": int(port), "adopted": True}

    diag("launch_studio: 初始化本地后端")
    backend = BridgeBackend(
        lceda_bin=lceda_bin,
        samples_dirs=default_samples_dirs(),
    )
    diag("launch_studio: 本地后端初始化完成")
    bind_port = 0 if (port != 0 and _is_tcp_port_open(host, port)) else port
    diag(f"launch_studio: 创建本地服务 bind_port={bind_port}")
    try:
        httpd = create_server(
            host=host,
            port=bind_port,
            backend=backend,
            write_state=True,
        )
    except OSError:
        if bind_port == 0:
            raise
        httpd = create_server(
            host=host,
            port=0,
            backend=backend,
            write_state=True,
        )

    actual_port = int(httpd.server_address[1])
    diag(f"launch_studio: 本地服务已绑定 port={actual_port}")
    token = httpd.session_token
    url = _build_studio_url(host, actual_port, token, project=project, dev_url=dev_url)

    server_thread = threading.Thread(
        target=httpd.serve_forever,
        name="layout-polish-studio-httpd",
        daemon=True,
    )
    server_thread.start()
    diag("launch_studio: 本地服务线程已启动，准备打开窗口")

    try:
        mode = _open_studio_window(
            url,
            use_browser=use_browser,
            auto_open=auto_open,
            width=width,
            height=height,
            wait_thread=server_thread,
        )
    finally:
        try:
            httpd.shutdown()
        except Exception:
            pass
        try:
            httpd.server_close()
        except Exception:
            pass

    return {"ok": True, "mode": mode, "url": url, "port": actual_port, "adopted": False}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="layout-polish-studio",
        description="启动 LayoutPolish Studio 独立桌面工作台",
    )
    parser.add_argument("--host", default="127.0.0.1", help="本地服务监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8765, help="本地服务监听端口（默认 8765）")
    parser.add_argument("--project", default=None, help="可选：启动时自动加载的 .eprj3 工程路径")
    parser.add_argument("--lceda-bin", default=None, help="可选：手动指定 lceda-pro.exe 路径")
    parser.add_argument("--browser", action="store_true", help="强制使用独立浏览器 App 模式而非 pywebview")
    parser.add_argument("--dev-url", default=None, help="可选：Vite 前端开发服务器地址（例如 http://127.0.0.1:5173）")
    parser.add_argument("--width", type=int, default=1440, help="窗口默认宽度（默认 1440）")
    parser.add_argument("--height", type=int, default=900, help="窗口默认高度（默认 900）")
    args = parser.parse_args(argv)
    launch_studio(
        host=args.host,
        port=args.port,
        project=args.project,
        lceda_bin=args.lceda_bin,
        use_browser=args.browser,
        dev_url=args.dev_url,
        width=args.width,
        height=args.height,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
