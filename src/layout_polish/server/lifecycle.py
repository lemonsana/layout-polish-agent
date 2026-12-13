"""On-demand lightweight lifecycle helpers for the LayoutPolish local HTTP bridge.

Explicitly avoids Windows Startup scripts, background boot persistence, or forced window docking.
The bridge runs only when requested by the user via CLI (`bridge start` / `serve`) or
on-demand custom URI protocol (`layoutpolish://start`).
"""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import uuid
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from layout_polish import __version__

PROTOCOL_SCHEME = "layoutpolish"
BRIDGE_API_REVISION = 2
BRIDGE_CAPABILITIES = (
    "live_canvas",
    "studio",
    "studio_examples",
    "live_sync",
    "studio_diff",
)
REQUIRED_BRIDGE_CAPABILITIES = ("studio_examples", "live_sync")
TOKEN_HEADER = "X-LayoutPolish-Token"
TOKEN_ENV_VAR = "LAYOUT_POLISH_TOKEN"
STATE_DIR_ENV_VAR = "LAYOUT_POLISH_STATE_DIR"
_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]{1,31}$")
_ALLOWED_URI_ACTIONS = frozenset({"start", "stop", "restart", "status", "open"})

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SRC_DIR = _REPO_ROOT / "src"


def bridge_state_dir(state_dir: Path | None = None) -> Path:
    """Return the per-user restricted directory storing active bridge session state files."""
    if state_dir is not None:
        return Path(state_dir)
    env_dir = os.environ.get(STATE_DIR_ENV_VAR, "").strip()
    if env_dir:
        return Path(env_dir)
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "LayoutPolish" / "bridge"
    return Path.home() / ".layout_polish" / "bridge"


def bridge_state_file(port: int, *, state_dir: Path | None = None) -> Path:
    return bridge_state_dir(state_dir) / f"bridge_{int(port)}.json"


def write_bridge_state(
    host: str,
    port: int,
    token: str,
    *,
    pid: int | None = None,
    state_dir: Path | None = None,
) -> Path:
    """Atomically persist bridge runtime metadata & random session token with restricted permissions."""
    sdir = bridge_state_dir(state_dir)
    sdir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(sdir, 0o700)
        except OSError:
            pass
    target = bridge_state_file(port, state_dir=sdir)
    payload = {
        "host": host,
        "port": int(port),
        "pid": int(pid if pid is not None else os.getpid()),
        "token": token,
        "started_at": datetime.now(timezone.utc).isoformat(),
    }
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    # Do not use tempfile.mkstemp here: on Windows it retries PermissionError
    # up to TMP_MAX times when the directory looks writable. Security
    # software can deny an unsigned frozen exe creating files under
    # %LOCALAPPDATA%, which turned that retry into a CPU-spinning startup
    # hang before the Studio window appeared. A UUID name needs only a
    # bounded FileExists retry; PermissionError must fail fast.
    fd: int | None = None
    tmp_path: Path | None = None
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    for _ in range(5):
        candidate = sdir / f".bridge_{int(port)}_{os.getpid()}_{uuid.uuid4().hex}.tmp"
        try:
            fd = os.open(candidate, flags, 0o600)
        except FileExistsError:
            continue
        tmp_path = candidate
        break
    if fd is None or tmp_path is None:
        raise FileExistsError(f"无法创建桥接状态临时文件：{sdir}")
    try:
        if os.name != "nt":
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
            f.flush()
        os.replace(tmp_path, target)
        if os.name != "nt":
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def read_bridge_state(port: int, *, state_dir: Path | None = None) -> dict[str, Any] | None:
    path = bridge_state_file(port, state_dir=state_dir)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def read_bridge_token(port: int, *, state_dir: Path | None = None) -> str | None:
    """Read the session token for ``port`` from the restricted state file or environment variable."""
    state = read_bridge_state(port, state_dir=state_dir)
    if state:
        tok = str(state.get("token") or "").strip()
        if tok:
            return tok
    env_tok = os.environ.get(TOKEN_ENV_VAR, "").strip()
    return env_tok or None


def remove_bridge_state(
    port: int,
    *,
    expected_token: str | None = None,
    state_dir: Path | None = None,
) -> bool:
    path = bridge_state_file(port, state_dir=state_dir)
    if not path.is_file():
        return False
    if expected_token is not None:
        state = read_bridge_state(port, state_dir=state_dir)
        stored = str((state or {}).get("token") or "")
        if stored and not secrets.compare_digest(stored, expected_token):
            return False
    try:
        path.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def _base_url(host: str, port: int) -> str:
    clean = "127.0.0.1" if host in ("0.0.0.0", "") else host
    return f"http://{clean}:{int(port)}"


def bridge_status(host: str = "127.0.0.1", port: int = 8765, timeout: float = 1.5) -> dict[str, Any]:
    """Probe ``GET /api/health`` on ``host:port`` without raising on connection refused."""
    url = _base_url(host, port)
    req = urllib.request.Request(
        f"{url}/api/health",
        headers={"Accept": "application/json", "Host": f"127.0.0.1:{int(port)}"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return {"ok": True, "running": False, "url": url, "version": None, "pid": None}
            data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, dict) and data.get("ok") and data.get("name") == "LayoutPolish Agent":
                caps = data.get("capabilities")
                return {
                    "ok": True,
                    "running": True,
                    "url": url,
                    "version": data.get("version"),
                    "pid": data.get("pid"),
                    "live_canvas_supported": bool(data.get("live_canvas_supported", False)),
                    "bridge_api_revision": int(data.get("bridge_api_revision") or 0),
                    "capabilities": list(caps) if isinstance(caps, list) else [],
                }
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        pass
    return {"ok": True, "running": False, "url": url, "version": None, "pid": None}


def bridge_is_current(status: dict[str, Any]) -> bool:
    """Return True when a running bridge matches version and API capabilities."""
    if not status.get("running"):
        return False
    if str(status.get("version") or "") != __version__:
        return False
    if not status.get("live_canvas_supported", False):
        return False
    rev = status.get("bridge_api_revision")
    if rev is not None and int(rev) < BRIDGE_API_REVISION:
        return False
    if "capabilities" in status:
        caps = set(status.get("capabilities") or ())
        if not all(cap in caps for cap in REQUIRED_BRIDGE_CAPABILITIES):
            return False
    return True


def _resolve_python_executable() -> Path:
    exe = Path(sys.executable)
    if os.name == "nt" and exe.name.lower() == "python.exe":
        pythonw = exe.with_name("pythonw.exe")
        if pythonw.is_file():
            return pythonw
    return exe


def _is_windows() -> bool:
    """Indirection over ``os.name == "nt"`` so the Windows-only spawn
    branch in :func:`start_bridge_background` is unit-testable without
    patching ``os.name`` (which would break ``pathlib.Path`` itself)."""
    return os.name == "nt"


def _build_wmi_bridge_command(
    *,
    exe: Path,
    host: str,
    port: int,
    lceda_bin: str | None,
    open_browser: bool,
    repo_root: Path,
    pythonpath: str,
    state_dir: Path,
    log_path: Path,
) -> tuple[str, str]:
    """Build the (inner cmd, PowerShell script) pair for a WMI bridge spawn (D-S2-01).

    The inner command is the exact shape verified on Windows 2026-12-10
    (VERIFY-WINDOWS.md §2.1): ``cmd /c cd /d <repo> && set PYTHONPATH=… &&
    <pythonw> -m layout_polish.cli serve … > <log> 2>&1``. It is passed to
    ``Win32_Process.Create`` as one single-quoted PowerShell string, so no
    script file is ever written — script files with Chinese paths
    (``个人学习``) were mis-decoded by PowerShell 5.1 / cmd when written
    UTF-8 without BOM, which silently produced no process. The PowerShell
    script itself is passed via ``-EncodedCommand`` (UTF-16LE base64), so
    Chinese paths survive the SSH command line intact.

    Deliberately NOT passed here: ``LAYOUT_POLISH_TOKEN``. A session token
    in a WMI command line would be visible in the process list; the
    spawned bridge generates its own token and writes it to the
    restricted state file, exactly as the verified manual restart did.
    Callers that need a fixed token must use the plain ``Popen`` path.
    Returns ``(inner_cmd, ps_script)``; ``ps_script`` prints
    ``RETURNVALUE=<n>`` / ``PROCESSID=<n>`` lines for the caller to parse.
    """
    parts = [f'cmd /c cd /d "{repo_root}"', f"set PYTHONPATH={pythonpath}"]
    if state_dir:
        parts.append(f"set {STATE_DIR_ENV_VAR}={state_dir}")
    serve = [f'"{exe}"', "-m", "layout_polish.cli"]
    if lceda_bin:
        serve.extend(["--lceda-bin", str(lceda_bin)])
    serve.extend(["serve", "--host", host, "--port", str(int(port))])
    if open_browser:
        serve.append("--open")
    parts.append(" ".join(serve))
    inner = " && ".join(parts) + f' > "{log_path}" 2>&1'
    ps_script = (
        "$ErrorActionPreference = 'Stop'\n"
        "$rc = Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
        f"-Arguments @{{ CommandLine = '{inner}' }}\n"
        "Write-Output \"RETURNVALUE=$($rc.ReturnValue)\"\n"
        "Write-Output \"PROCESSID=$($rc.ProcessId)\"\n"
        "exit [int]$rc.ReturnValue\n"
    )
    return inner, ps_script


def _spawn_bridge_via_wmi(
    *,
    exe: Path,
    host: str,
    port: int,
    lceda_bin: str | None,
    open_browser: bool,
    repo_root: Path,
    pythonpath: str,
    state_dir: Path,
    log_path: Path,
) -> dict[str, Any]:
    """Spawn the bridge through WMI ``Win32_Process.Create`` (Windows only).

    The process is created by the WMI provider host, outside the Win32-
    OpenSSH session's job object, so it survives the SSH session closing
    — plain ``DETACHED_PROCESS`` / ``start /b`` children are killed with
    the session (D-S2-01, verified 2026-12-10: pid 32976 stayed healthy
    across sessions). Returns ``{"ok": True, "pid": <int>}`` or
    ``{"ok": False, "error": <str>}``; callers fall back to the plain
    ``Popen`` spawn when this fails.
    """
    powershell = shutil.which("powershell") or shutil.which("powershell.exe")
    if not powershell:
        return {"ok": False, "error": "WMI 启动失败：未找到 powershell"}
    _inner, ps_script = _build_wmi_bridge_command(
        exe=exe,
        host=host,
        port=port,
        lceda_bin=lceda_bin,
        open_browser=open_browser,
        repo_root=repo_root,
        pythonpath=pythonpath,
        state_dir=state_dir,
        log_path=log_path,
    )
    encoded = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
    try:
        proc = subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except FileNotFoundError:
        return {"ok": False, "error": "WMI 启动失败：未找到 powershell"}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "error": f"WMI 启动失败：{exc}"}
    out = proc.stdout or ""
    ret_m = re.search(r"RETURNVALUE=(\d+)", out)
    pid_m = re.search(r"PROCESSID=(\d+)", out)
    if ret_m is None or int(ret_m.group(1)) != 0 or pid_m is None:
        detail = (proc.stderr or "").strip() or out.strip()
        return {
            "ok": False,
            "error": (
                "WMI 启动失败（Win32_Process.Create 返回 "
                f"{ret_m.group(1) if ret_m else '未知'}）"
                + (f"：{detail[-300:]}" if detail else "")
            ),
        }
    return {"ok": True, "pid": int(pid_m.group(1))}


def start_bridge_background(
    host: str = "127.0.0.1",
    port: int = 8765,
    *,
    lceda_bin: str | None = None,
    open_browser: bool = False,
    timeout: float = 8.0,
    session_token: str | None = None,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Start the local bridge in a detached process on demand (auto-upgrades stale versions).

    On Windows the spawn goes through WMI ``Win32_Process.Create`` (D-S2-01):
    a bridge started from an SSH session must survive that session closing,
    and plain detached children are killed with the session's job object.
    If WMI is unavailable or fails (or a fixed ``session_token`` was
    requested, which must not travel on a WMI command line), it falls back
    to the plain detached ``Popen`` spawn and reports the reason in
    ``wmi_fallback_reason``.
    """
    current = bridge_status(host, port, timeout=1.0)
    restarted_from: str | None = None
    if current["running"]:
        cur_ver = str(current.get("version") or "")
        if bridge_is_current(current):
            if open_browser:
                import webbrowser

                webbrowser.open(current["url"] + "/")
            return {**current, "already_running": True}
        # Running bridge is an older version or lacks current API capabilities -> gracefully restart
        restarted_from = cur_ver or "unknown"
        stop_res = stop_bridge(host, port, timeout=4.0, state_dir=state_dir)
        if not stop_res.get("ok") or stop_res.get("running"):
            return {
                "ok": False,
                "running": True,
                "already_running": True,
                "url": current["url"],
                "version": cur_ver,
                "error": (
                    f"检测到旧版桥接 (v{restarted_from}, api_rev={current.get('bridge_api_revision', 0)}) "
                    f"正在占用端口 {port} 且无法自动停止：{stop_res.get('error', '')}"
                ),
            }

    exe = _resolve_python_executable()
    cmd = [str(exe), "-m", "layout_polish.cli"]
    if lceda_bin:
        cmd.extend(["--lceda-bin", str(lceda_bin)])
    cmd.extend(["serve", "--host", host, "--port", str(int(port))])
    if open_browser:
        cmd.append("--open")

    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "")
    src_str = str(_SRC_DIR)
    if src_str not in existing_pp.split(os.pathsep):
        env["PYTHONPATH"] = f"{src_str}{os.pathsep}{existing_pp}" if existing_pp else src_str
    if session_token:
        env[TOKEN_ENV_VAR] = session_token
    if state_dir is not None:
        env[STATE_DIR_ENV_VAR] = str(state_dir)

    popen_kwargs: dict[str, Any] = {
        "cwd": str(_REPO_ROOT),
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    # D-S2-01: on Windows a bridge spawned from an SSH session dies with
    # the session (sshd's job object kills DETACHED_PROCESS children too).
    # Spawn through WMI Win32_Process.Create instead: the WMI provider
    # host creates the process outside that job object, so it survives
    # the session closing (verified 2026-12-10). The token is NOT passed
    # on the WMI command line (it would be visible in the process list);
    # the spawned bridge generates its own token into the restricted
    # state file. When a fixed token was requested, or WMI is
    # unavailable/fails, fall back to the plain detached spawn below.
    spawn_method = "popen"
    wmi_error: str | None = None
    wmi_pid: int | None = None
    proc: subprocess.Popen[Any] | None = None
    if _is_windows() and session_token is None:
        log_path = bridge_state_dir(state_dir) / f"bridge_{int(port)}.log"
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        wmi_res = _spawn_bridge_via_wmi(
            exe=exe,
            host=host,
            port=port,
            lceda_bin=lceda_bin,
            open_browser=open_browser,
            repo_root=_REPO_ROOT,
            pythonpath=env.get("PYTHONPATH", str(_SRC_DIR)),
            state_dir=bridge_state_dir(state_dir),
            log_path=log_path,
        )
        if wmi_res.get("ok"):
            spawn_method = "wmi"
            wmi_pid = int(wmi_res["pid"])
        else:
            wmi_error = str(wmi_res.get("error") or "未知错误")
    if proc is None and spawn_method == "popen":
        if os.name == "nt":
            flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
            popen_kwargs["creationflags"] = flags
        else:
            popen_kwargs["start_new_session"] = True
        proc = subprocess.Popen(cmd, **popen_kwargs)

    deadline = time.monotonic() + max(1.0, float(timeout))
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            return {
                "ok": False,
                "running": False,
                "already_running": False,
                "url": _base_url(host, port),
                "error": f"桥接进程提前退出（exit code {proc.returncode}）",
            }
        st = bridge_status(host, port, timeout=0.6)
        if st["running"]:
            out = {
                **st,
                "already_running": False,
                "spawned_pid": proc.pid if proc is not None else wmi_pid,
                "spawn_method": spawn_method,
                "state_file": str(bridge_state_file(port, state_dir=state_dir)),
            }
            if wmi_error is not None:
                out["wmi_fallback_reason"] = wmi_error
            if restarted_from is not None:
                out["restarted_from_version"] = restarted_from
            return out
        time.sleep(0.2)

    return {
        "ok": False,
        "running": False,
        "already_running": False,
        "url": _base_url(host, port),
        "error": f"等待本地桥接启动超时（>{timeout:.1f}s）",
    }


def stop_bridge(
    host: str = "127.0.0.1",
    port: int = 8765,
    timeout: float = 4.0,
    *,
    token: str | None = None,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Gracefully stop a running LayoutPolish bridge via authenticated ``POST /api/shutdown``."""
    st = bridge_status(host, port, timeout=1.0)
    url = st["url"]
    if not st["running"]:
        remove_bridge_state(port, state_dir=state_dir)
        return {"ok": True, "stopped": False, "running": False, "url": url, "message": "本地桥接未在运行"}

    auth_token = (token or "").strip() or read_bridge_token(port, state_dir=state_dir)
    headers = {
        "Content-Type": "application/json",
        "Host": f"127.0.0.1:{int(port)}",
        "Origin": url,
    }
    if auth_token:
        headers[TOKEN_HEADER] = auth_token

    req = urllib.request.Request(
        f"{url}/api/shutdown",
        data=b"{}",
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            resp.read()
    except urllib.error.HTTPError as err:
        if err.code in (401, 403):
            return {
                "ok": False,
                "stopped": False,
                "running": True,
                "url": url,
                "error": f"停止桥接鉴权失败（HTTP {err.code}）：缺少或无效的会话令牌（{TOKEN_HEADER}）",
            }
    except (urllib.error.URLError, TimeoutError, OSError):
        pass

    deadline = time.monotonic() + max(0.5, float(timeout))
    while time.monotonic() < deadline:
        if not bridge_status(host, port, timeout=0.5)["running"]:
            remove_bridge_state(port, expected_token=auth_token, state_dir=state_dir)
            return {"ok": True, "stopped": True, "running": False, "url": url}
        time.sleep(0.15)
    return {"ok": False, "stopped": False, "running": True, "url": url, "error": "停止请求已发送但端口仍占用"}


def parse_bridge_uri(uri: str, *, default_port: int = 8765) -> tuple[str, int]:
    """Strictly parse a ``layoutpolish://<action>[?port=<int>]`` on-demand URI."""
    raw = str(uri or "").strip()
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme.lower() != PROTOCOL_SCHEME:
        raise ValueError(f"不支持的协议：{parsed.scheme or raw!r}（仅允许 {PROTOCOL_SCHEME}://）")

    action = (parsed.netloc or parsed.path.lstrip("/").split("/", 1)[0]).strip().lower()
    if action not in _ALLOWED_URI_ACTIONS:
        allowed = ", ".join(sorted(_ALLOWED_URI_ACTIONS))
        raise ValueError(f"不支持的桥接动作：{action!r}（仅允许：{allowed}）")

    port = int(default_port)
    qs = urllib.parse.parse_qs(parsed.query)
    if "port" in qs and qs["port"]:
        try:
            port = int(qs["port"][0])
        except ValueError as exc:
            raise ValueError(f"非法端口参数：{qs['port'][0]!r}") from exc
    if not (1024 <= port <= 65535):
        raise ValueError(f"端口超出允许范围（1024-65535）：{port}")
    return action, port


def handle_bridge_uri(
    uri: str,
    *,
    default_port: int = 8765,
    lceda_bin: str | None = None,
) -> dict[str, Any]:
    """Dispatch a validated ``layoutpolish://`` URI to the on-demand local bridge."""
    try:
        action, port = parse_bridge_uri(uri, default_port=default_port)
    except ValueError as exc:
        return {"ok": False, "error": str(exc), "uri": uri}

    if action == "status":
        return {"action": action, **bridge_status("127.0.0.1", port)}
    if action == "stop":
        return {"action": action, **stop_bridge("127.0.0.1", port)}
    if action == "restart":
        stop_bridge("127.0.0.1", port)
        return {
            "action": action,
            **start_bridge_background(
                host="127.0.0.1",
                port=port,
                lceda_bin=lceda_bin,
                open_browser=False,
            ),
        }
    return {
        "action": action,
        **start_bridge_background(
            host="127.0.0.1",
            port=port,
            lceda_bin=lceda_bin,
            open_browser=(action == "open"),
        ),
    }


def build_protocol_command(python_exe: Path | None = None) -> str:
    """Build the shell command invoked by Windows when opening ``layoutpolish://``."""
    exe = Path(python_exe) if python_exe is not None else _resolve_python_executable()
    return f'"{exe}" -m layout_polish.cli bridge handle-uri "%1"'


def _validate_scheme(scheme: str) -> str:
    clean = str(scheme or "").strip().lower()
    if not _SCHEME_RE.match(clean):
        raise ValueError(f"非法协议名：{scheme!r}")
    return clean


def protocol_status(scheme: str = PROTOCOL_SCHEME) -> dict[str, Any]:
    """Check whether the per-user ``layoutpolish://`` URI handler is registered."""
    clean = _validate_scheme(scheme)
    if os.name != "nt":
        return {"ok": True, "registered": False, "scheme": clean, "command": None, "platform": os.name}
    import winreg

    key_path = rf"Software\Classes\{clean}\shell\open\command"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_READ) as key:
            cmd, _ = winreg.QueryValueEx(key, "")
            return {"ok": True, "registered": bool(cmd), "scheme": clean, "command": str(cmd)}
    except FileNotFoundError:
        return {"ok": True, "registered": False, "scheme": clean, "command": None}


def register_protocol(scheme: str = PROTOCOL_SCHEME, *, python_exe: Path | None = None) -> dict[str, Any]:
    """Register per-user ``HKCU\\Software\\Classes\\layoutpolish`` for one-click on-demand start."""
    clean = _validate_scheme(scheme)
    if os.name != "nt":
        return {
            "ok": False,
            "registered": False,
            "scheme": clean,
            "error": "一键唤醒协议注册当前仅支持 Windows（HKCU\\Software\\Classes）",
        }
    import winreg

    command = build_protocol_command(python_exe=python_exe)
    base_path = rf"Software\Classes\{clean}"
    cmd_path = rf"{base_path}\shell\open\command"
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, base_path, 0, winreg.KEY_WRITE) as key:
        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, "URL:LayoutPolish On-Demand Bridge Protocol")
        winreg.SetValueEx(key, "URL Protocol", 0, winreg.REG_SZ, "")
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, cmd_path, 0, winreg.KEY_WRITE) as key:
        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, command)
    return {"ok": True, "registered": True, "scheme": clean, "command": command}


def unregister_protocol(scheme: str = PROTOCOL_SCHEME) -> dict[str, Any]:
    """Remove per-user ``HKCU\\Software\\Classes\\layoutpolish`` URI handler."""
    clean = _validate_scheme(scheme)
    if os.name != "nt":
        return {"ok": True, "removed": False, "registered": False, "scheme": clean}
    import winreg

    def _delete_tree(root: int, subkey: str) -> bool:
        try:
            with winreg.OpenKey(root, subkey, 0, winreg.KEY_READ | winreg.KEY_WRITE) as key:
                while True:
                    try:
                        child = winreg.EnumKey(key, 0)
                    except OSError:
                        break
                    _delete_tree(root, rf"{subkey}\{child}")
            winreg.DeleteKey(root, subkey)
            return True
        except FileNotFoundError:
            return False

    removed = _delete_tree(winreg.HKEY_CURRENT_USER, rf"Software\Classes\{clean}")
    return {"ok": True, "removed": removed, "registered": False, "scheme": clean}
