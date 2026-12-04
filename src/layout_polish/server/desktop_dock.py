"""Windows side-by-side seamless companion sidebar (`layout-polish dock`).

Pairs JLCEDA Pro on the left with a frameless Edge/Chrome `--app` sidebar on the right
using standard Windows window-tiling APIs (`user32` + `dwmapi` DWM shadow compensation),
giving an Obsidian-style non-overlapping split layout without modifying JLCEDA internals.
"""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any

from layout_polish.bridge.lceda_cli import LcedaCli
from layout_polish.server.autostart import resolve_pythonw, start_background_server
from layout_polish.services import REPO_ROOT

Rect = tuple[int, int, int, int]  # (left, top, right, bottom)
SIDEBAR_TITLE_KEY = "LayoutPolish Agent"
EDA_TITLE_KEYS = ("嘉立创EDA", "EasyEDA")
EDA_PROCESS_NAMES = ("lceda-pro.exe", "easyeda-pro.exe")
BROWSER_PROCESS_NAMES = ("msedge.exe", "chrome.exe")
DOCK_SHORTCUT_NAME = "启动_LayoutPolish并排侧边栏.vbs"

# Win32 constants
SW_RESTORE = 9
SW_MAXIMIZE = 3
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
MONITOR_DEFAULTTONEAREST = 2
DWMWA_EXTENDED_FRAME_BOUNDS = 9
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def compute_split_rects(work_rect: Rect, sidebar_width: int = 410) -> tuple[Rect, Rect]:
    """Split a monitor work area into `(eda_left_rect, sidebar_right_rect)`."""
    left, top, right, bottom = work_rect
    total_w = max(640, right - left)
    width = max(320, min(int(sidebar_width), int(total_w * 0.45)))
    split_x = right - width
    return (left, top, split_x, bottom), (split_x, top, right, bottom)


def adjust_rect_for_dwm_frame(desired: Rect, window_rect: Rect, extended_rect: Rect) -> tuple[int, int, int, int]:
    """Compensate for Windows 10/11 invisible DWM shadow borders so adjacent windows sit flush.

    Returns `(x, y, width, height)` suitable for `SetWindowPos`.
    """
    dl = extended_rect[0] - window_rect[0]
    dt = extended_rect[1] - window_rect[1]
    dr = window_rect[2] - extended_rect[2]
    db = window_rect[3] - extended_rect[3]
    x = desired[0] - dl
    y = desired[1] - dt
    w = (desired[2] - desired[0]) + dl + dr
    h = (desired[3] - desired[1]) + dt + db
    return x, y, max(200, w), max(200, h)


def discover_app_browser() -> Path:
    """Locate Microsoft Edge (built into Windows 10/11) or Google Chrome for `--app` mode."""
    candidates = [
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    ]
    for c in candidates:
        if c.is_file():
            return c
    for name in ("msedge", "chrome"):
        found = shutil.which(name)
        if found:
            return Path(found)
    raise FileNotFoundError("未找到 Microsoft Edge 或 Google Chrome，无法启动无边框并排侧边栏。")


def _sidebar_profile_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    p = Path(base) / "LayoutPolish" / "edge-sidebar-profile"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _enable_dpi_awareness() -> None:
    if os.name != "nt":
        return
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _win32() -> tuple[Any, Any, Any]:
    """Return `(user32, kernel32, dwmapi)` with 64-bit safe ctypes signatures."""
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    dwmapi = ctypes.windll.dwmapi

    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsZoomed.argtypes = [wintypes.HWND]
    user32.IsZoomed.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    user32.MonitorFromWindow.restype = wintypes.HMONITOR
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD

    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

    dwmapi.DwmGetWindowAttribute.argtypes = [
        wintypes.HWND,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
    return user32, kernel32, dwmapi


def _window_process_name(hwnd: int) -> str:
    if os.name != "nt":
        return ""
    user32, kernel32, _ = _win32()
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return ""
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(512)
        size = wintypes.DWORD(512)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return buf.value.rsplit("\\", 1)[-1].lower()
    finally:
        kernel32.CloseHandle(handle)
    return ""


def _enum_visible_windows() -> list[tuple[int, str, str, int]]:
    """Return `(hwnd, title, proc_name, area)` for visible top-level windows."""
    if os.name != "nt":
        return []
    user32, _, _ = _win32()
    results: list[tuple[int, str, str, int]] = []
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        area = max(0, int(rect.right) - int(rect.left)) * max(0, int(rect.bottom) - int(rect.top))
        if area < 10_000:
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        title = ""
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value
        results.append((int(hwnd), title, _window_process_name(int(hwnd)), area))
        return True

    user32.EnumWindows(enum_proc(_cb), 0)
    return results


def find_eda_window() -> int | None:
    """Locate the main JLCEDA Pro window by process name first, then title fallback."""
    wins = _enum_visible_windows()
    by_proc = [w for w in wins if w[2] in EDA_PROCESS_NAMES]
    if by_proc:
        return max(by_proc, key=lambda w: w[3])[0]
    by_title = [w for w in wins if any(k in w[1] for k in EDA_TITLE_KEYS)]
    return max(by_title, key=lambda w: w[3])[0] if by_title else None


def find_sidebar_window(*, exclude_hwnd: int | None = None) -> int | None:
    """Locate the dedicated LayoutPolish Edge/Chrome `--app` window."""
    wins = _enum_visible_windows()
    hits = [
        w
        for w in wins
        if w[0] != exclude_hwnd and SIDEBAR_TITLE_KEY in w[1] and (not w[2] or w[2] in BROWSER_PROCESS_NAMES)
    ]
    return hits[0][0] if hits else None


def _get_monitor_work_rect(hwnd: int) -> Rect:
    class _MonitorInfo(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
        ]

    user32, _, _ = _win32()
    mon = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
    info = _MonitorInfo()
    info.cbSize = ctypes.sizeof(_MonitorInfo)
    if mon and user32.GetMonitorInfoW(mon, ctypes.byref(info)):
        r = info.rcWork
        return (int(r.left), int(r.top), int(r.right), int(r.bottom))
    w = int(user32.GetSystemMetrics(0))
    h = int(user32.GetSystemMetrics(1))
    return (0, 0, w, max(600, h - 48))


def _get_window_rect(hwnd: int) -> Rect:
    user32, _, _ = _win32()
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))


def _get_extended_frame_bounds(hwnd: int) -> Rect:
    _, _, dwmapi = _win32()
    rect = wintypes.RECT()
    try:
        hr = dwmapi.DwmGetWindowAttribute(
            hwnd,
            DWMWA_EXTENDED_FRAME_BOUNDS,
            ctypes.byref(rect),
            ctypes.sizeof(rect),
        )
        if hr == 0:
            return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    except Exception:
        pass
    return _get_window_rect(hwnd)


def snap_window(hwnd: int, desired: Rect, *, no_activate: bool = False) -> None:
    """Restore if maximized and snap window flush to `desired` compensating DWM borders."""
    user32, _, _ = _win32()
    if user32.IsZoomed(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
        time.sleep(0.05)
    win_r = _get_window_rect(hwnd)
    ext_r = _get_extended_frame_bounds(hwnd)
    x, y, w, h = adjust_rect_for_dwm_frame(desired, win_r, ext_r)
    flags = SWP_NOZORDER | (SWP_NOACTIVATE if no_activate else 0)
    user32.SetWindowPos(hwnd, 0, x, y, w, h, flags)


def _restore_eda_full(eda_hwnd: int, work_rect: Rect, was_maximized: bool) -> None:
    user32, _, _ = _win32()
    if not user32.IsWindow(eda_hwnd):
        return
    if was_maximized:
        user32.ShowWindow(eda_hwnd, SW_MAXIMIZE)
    else:
        snap_window(eda_hwnd, work_rect, no_activate=True)


def dock_with_eda(
    project: str | Path | None = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    width: int = 410,
    follow: bool = True,
    lceda_bin: str | None = None,
) -> dict[str, Any]:
    """Tile JLCEDA Pro (left) and LayoutPolish Edge app sidebar (right) seamlessly side-by-side."""
    if os.name != "nt":
        raise RuntimeError("桌面并排停靠模式仅支持 Windows。")
    _enable_dpi_awareness()

    server_info = start_background_server(host=host, port=port, lceda_bin=lceda_bin)
    url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '') else host}:{port}/?dock=1"

    # 1. Ensure JLCEDA Pro window is open (and optionally open the requested .eprj3 project)
    eda_hwnd = find_eda_window()
    if project is not None or eda_hwnd is None:
        cli = LcedaCli(executable=lceda_bin, timeout=30)
        if project is not None:
            p = Path(project).resolve()
            manifest = p if p.suffix.lower() == ".eprj3" else next(iter(sorted(p.glob("*.eprj3"))), p)
            cli.open_project(manifest, headless=False)
        elif eda_hwnd is None:
            subprocess.Popen([cli.executable], close_fds=True)
        deadline = time.monotonic() + 18.0
        while eda_hwnd is None and time.monotonic() < deadline:
            eda_hwnd = find_eda_window()
            time.sleep(0.25)

    if eda_hwnd is None:
        raise RuntimeError("未检测到已打开的嘉立创 EDA 专业版主窗口，请先打开客户端后重试。")

    user32, _, _ = _win32()
    was_maximized = bool(user32.IsZoomed(eda_hwnd))
    work_rect = _get_monitor_work_rect(eda_hwnd)
    eda_rect, side_rect = compute_split_rects(work_rect, sidebar_width=width)

    # 2. Reuse existing docked sidebar window or launch a dedicated Edge/Chrome --app window
    side_hwnd = find_sidebar_window(exclude_hwnd=eda_hwnd)
    if side_hwnd is None:
        browser = discover_app_browser()
        profile_dir = _sidebar_profile_dir()
        sw = side_rect[2] - side_rect[0]
        sh = side_rect[3] - side_rect[1]
        subprocess.Popen(
            [
                str(browser),
                f"--app={url}",
                f"--user-data-dir={profile_dir}",
                f"--window-size={sw},{sh}",
                f"--window-position={side_rect[0]},{side_rect[1]}",
            ],
            close_fds=True,
        )
        deadline = time.monotonic() + 12.0
        while side_hwnd is None and time.monotonic() < deadline:
            side_hwnd = find_sidebar_window(exclude_hwnd=eda_hwnd)
            time.sleep(0.2)

    if side_hwnd is None:
        raise RuntimeError("已启动侧边栏窗口但未能捕获窗口句柄，请重试。")

    # 3. Snap both windows pixel-flush side-by-side
    snap_window(eda_hwnd, eda_rect, no_activate=True)
    snap_window(side_hwnd, side_rect, no_activate=False)
    time.sleep(0.15)
    # Second pass after Edge finishes initializing its DWM frame
    snap_window(eda_hwnd, eda_rect, no_activate=True)
    snap_window(side_hwnd, side_rect, no_activate=False)

    summary = {
        "ok": True,
        "url": url,
        "server": server_info,
        "eda_hwnd": eda_hwnd,
        "sidebar_hwnd": side_hwnd,
        "eda_rect": list(eda_rect),
        "sidebar_rect": list(side_rect),
        "following": bool(follow),
    }

    if not follow:
        return summary

    # 4. Lightweight companion loop: restore EDA when sidebar minimizes/closes, re-split on restore
    docked = True
    try:
        while True:
            time.sleep(0.25)
            if not user32.IsWindow(eda_hwnd):
                break
            if not user32.IsWindow(side_hwnd):
                _restore_eda_full(eda_hwnd, work_rect, was_maximized)
                break
            minimized = bool(user32.IsIconic(side_hwnd))
            if minimized and docked:
                _restore_eda_full(eda_hwnd, work_rect, was_maximized)
                docked = False
            elif not minimized and not docked:
                work_rect = _get_monitor_work_rect(eda_hwnd)
                eda_rect, side_rect = compute_split_rects(work_rect, sidebar_width=width)
                snap_window(eda_hwnd, eda_rect, no_activate=True)
                snap_window(side_hwnd, side_rect, no_activate=False)
                docked = True
    except KeyboardInterrupt:
        _restore_eda_full(eda_hwnd, work_rect, was_maximized)
    return summary


def render_dock_vbs_launcher(
    *,
    python_bin: Path,
    src_dir: Path,
    workdir: Path,
    host: str = "127.0.0.1",
    port: int = 8765,
    width: int = 410,
) -> str:
    """Generate a double-clickable hidden VBScript that runs `layout-polish dock` with zero console."""
    esc = lambda s: s.replace('"', '""')  # noqa: E731
    cmd = (
        f'""{esc(str(python_bin))}"" -m layout_polish.cli dock '
        f'--host {esc(host)} --port {int(port)} --width {int(width)}'
    )
    return "\r\n".join(
        [
            "' Double-click to open JLCEDA Pro + LayoutPolish seamless right sidebar",
            "Option Explicit",
            "Dim sh, env",
            'Set sh = CreateObject("WScript.Shell")',
            'Set env = sh.Environment("Process")',
            f'env("PYTHONPATH") = "{esc(str(src_dir))}"',
            f'sh.CurrentDirectory = "{esc(str(workdir))}"',
            f'sh.Run "{cmd}", 0, False',
            "",
        ]
    )


def install_dock_shortcut(
    *,
    target_dir: Path | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
    width: int = 410,
) -> dict[str, Any]:
    """Create a double-clickable UTF-16 hidden launcher script (defaults to user's Desktop)."""
    out_dir = Path(target_dir) if target_dir is not None else (Path.home() / "Desktop")
    out_dir.mkdir(parents=True, exist_ok=True)
    script = out_dir / DOCK_SHORTCUT_NAME
    content = render_dock_vbs_launcher(
        python_bin=resolve_pythonw(),
        src_dir=(REPO_ROOT / "src").resolve(),
        workdir=REPO_ROOT.resolve(),
        host=host,
        port=port,
        width=width,
    )
    script.write_bytes(content.encode("utf-16"))
    return {"ok": True, "shortcut_path": str(script)}
