"""Native desktop (pywebview / Edge WebView2) and browser launcher for LayoutPolish Studio."""

from __future__ import annotations

import argparse
import base64
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from layout_polish.studio.workspace import default_samples_dirs, find_studio_dist_dir


class StudioJsApi:
    """Native desktop bridge exposed to `window.pywebview.api` inside the `.exe` / WebView2 shell."""

    def __init__(self, webview_mod: Any = None) -> None:
        self._webview = webview_mod
        self._window: Any = None

    def bind_window(self, window: Any) -> None:
        self._window = window

    def window_minimize(self) -> dict[str, Any]:
        """Minimize the frameless desktop window."""
        if self._window is None:
            return {"ok": False}
        self._window.minimize()
        return {"ok": True}

    def window_toggle_maximize(self) -> dict[str, Any]:
        """Toggle the frameless desktop window between maximized and restored."""
        if self._window is None:
            return {"ok": False}
        if str(self._window.state) == "maximized":
            self._window.restore()
        else:
            self._window.maximize()
        return {"ok": True, "state": str(self._window.state)}

    def window_close(self) -> dict[str, Any]:
        """Close the frameless desktop window."""
        if self._window is None:
            return {"ok": False}
        self._window.destroy()
        return {"ok": True}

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
        try:
            return subprocess.Popen(cmd)
        except OSError:
            pass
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
        params: dict[str, str] = {"backend": backend_url, "token": token}
        if project:
            params["project"] = project
        sep = "&" if "?" in dev_url else "?"
        return f"{dev_url}{sep}{urlencode(params)}"
    if project:
        return f"{backend_url}/studio?{urlencode({'project': project})}"
    return f"{backend_url}/studio"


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
    """Start local bridge server and open LayoutPolish Studio in pywebview or browser app mode."""
    from layout_polish.server.app import BridgeBackend, _ensure_std_streams, create_server

    _ensure_std_streams()
    dist_dir = find_studio_dist_dir()
    if dist_dir is None and not dev_url:
        raise FileNotFoundError(
            "未找到 Studio 前端构建产物（src/layout_polish/studio/web_dist/index.html）。"
            "请先在 studio/ 目录执行 npm run build。"
        )

    backend = BridgeBackend(
        lceda_bin=lceda_bin,
        samples_dirs=default_samples_dirs(),
    )
    bind_port = 0 if (port != 0 and _is_tcp_port_open(host, port)) else port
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
    token = httpd.session_token
    url = _build_studio_url(host, actual_port, token, project=project, dev_url=dev_url)

    server_thread = threading.Thread(
        target=httpd.serve_forever,
        name="layout-polish-studio-httpd",
        daemon=True,
    )
    server_thread.start()

    mode = "browser"
    launched_pywebview = False
    if not use_browser:
        try:
            import webview as webview_mod  # type: ignore[import-not-found]
        except Exception as exc:
            webview_mod = None
            if sys.stderr is not None:
                print(
                    f"[LayoutPolish Studio] pywebview 加载失败（{exc}），自动切换独立无框桌面浏览器窗口。",
                    file=sys.stderr,
                )

        if webview_mod is not None:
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
                    frameless=True,
                    easy_drag=True,
                )
                js_api.bind_window(window)
                start_kw: dict[str, Any] = {}
                if os.name == "nt":
                    start_kw["gui"] = "edgechromium"
                webview_mod.start(**start_kw)
                mode = "pywebview"
                launched_pywebview = True
            except Exception as exc:
                if sys.stderr is not None:
                    print(
                        f"[LayoutPolish Studio] 原生 WebView2 初始化受限（{exc}），自动降级到独立无框 Edge/Chrome 窗口。",
                        file=sys.stderr,
                    )

    try:
        if not launched_pywebview:
            mode = "browser"
            if use_browser and sys.stderr is not None:
                print(f"[LayoutPolish Studio] 服务运行中：{url}", file=sys.stderr)
            proc = _open_standalone_browser_window(url, width=width, height=height) if auto_open else None
            _wait_for_browser_session(proc, server_thread)
    finally:
        try:
            httpd.shutdown()
        except Exception:
            pass
        try:
            httpd.server_close()
        except Exception:
            pass

    return {"ok": True, "mode": mode, "url": url, "port": actual_port}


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
