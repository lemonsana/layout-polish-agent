"""Native desktop (pywebview / Edge WebView2) and browser launcher for LayoutPolish Studio."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from layout_polish.studio.workspace import find_studio_dist_dir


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


def _open_standalone_browser_window(url: str) -> bool:
    exe = _find_edge_or_chrome()
    if exe:
        try:
            subprocess.Popen([exe, f"--app={url}"])
            return True
        except OSError:
            pass
    return bool(webbrowser.open(url))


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
    dist_dir = find_studio_dist_dir()
    if dist_dir is None and not dev_url:
        raise FileNotFoundError(
            "未找到 Studio 前端构建产物（src/layout_polish/studio/web_dist/index.html）。"
            "请先在 studio/ 目录执行 npm run build。"
        )

    from layout_polish.server.app import create_server

    httpd = create_server(
        host=host,
        port=port,
        lceda_bin=lceda_bin,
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
    try:
        webview_mod = None
        if not use_browser:
            try:
                import webview as webview_mod  # type: ignore[import-not-found]
            except ImportError:
                webview_mod = None

        if webview_mod is not None:
            mode = "pywebview"
            webview_mod.create_window(
                "LayoutPolish Studio — JLCEDA PCB 智能体检与丝印工作台",
                url,
                width=width,
                height=height,
                min_size=(1100, 700),
                background_color="#0B0F17",
            )
            start_kw: dict[str, Any] = {}
            if os.name == "nt":
                start_kw["gui"] = "edgechromium"
            webview_mod.start(**start_kw)
        else:
            if not use_browser:
                print(
                    "[LayoutPolish Studio] 未检测到可选依赖 pywebview，已切换为独立浏览器窗口模式。\n"
                    '如需原生桌面窗口，可执行：pip install -e ".[studio]"',
                    file=sys.stderr,
                )
            print(f"[LayoutPolish Studio] 服务运行中：{url}", file=sys.stderr)
            if auto_open:
                _open_standalone_browser_window(url)
            try:
                while server_thread.is_alive():
                    time.sleep(0.5)
            except KeyboardInterrupt:
                pass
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
    parser.add_argument("--dev-url", default=None, help="可选：Vite 开发服务器地址（例如 http://127.0.0.1:5173）")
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
