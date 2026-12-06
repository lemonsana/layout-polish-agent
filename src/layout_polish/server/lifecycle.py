"""On-demand lightweight lifecycle helpers for the LayoutPolish local HTTP bridge.

Explicitly avoids Windows Startup scripts, background boot persistence, or forced window docking.
The bridge runs only when requested by the user via CLI (`bridge start` / `serve`) or
on-demand custom URI protocol (`layoutpolish://start`).
"""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from layout_polish import __version__

PROTOCOL_SCHEME = "layoutpolish"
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
    fd, tmp_name = tempfile.mkstemp(prefix=f".bridge_{int(port)}_", suffix=".tmp", dir=str(sdir))
    tmp_path = Path(tmp_name)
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
                return {
                    "ok": True,
                    "running": True,
                    "url": url,
                    "version": data.get("version"),
                    "pid": data.get("pid"),
                    "live_canvas_supported": bool(data.get("live_canvas_supported", False)),
                }
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        pass
    return {"ok": True, "running": False, "url": url, "version": None, "pid": None}


def _resolve_python_executable() -> Path:
    exe = Path(sys.executable)
    if os.name == "nt" and exe.name.lower() == "python.exe":
        pythonw = exe.with_name("pythonw.exe")
        if pythonw.is_file():
            return pythonw
    return exe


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
    """Start the local bridge in a detached process on demand (auto-upgrades stale versions)."""
    current = bridge_status(host, port, timeout=1.0)
    restarted_from: str | None = None
    if current["running"]:
        cur_ver = str(current.get("version") or "")
        if cur_ver == __version__ and current.get("live_canvas_supported", False):
            if open_browser:
                import webbrowser

                webbrowser.open(current["url"] + "/")
            return {**current, "already_running": True}
        # Running bridge is an older version (e.g. v0.8.0 before Live Canvas) -> gracefully restart
        restarted_from = cur_ver or "unknown"
        stop_res = stop_bridge(host, port, timeout=4.0, state_dir=state_dir)
        if not stop_res.get("ok") or stop_res.get("running"):
            return {
                "ok": False,
                "running": True,
                "already_running": True,
                "url": current["url"],
                "version": cur_ver,
                "error": f"检测到旧版桥接 (v{restarted_from}) 正在占用端口 {port} 且无法自动停止：{stop_res.get('error', '')}",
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
    if os.name == "nt":
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
        popen_kwargs["creationflags"] = flags
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **popen_kwargs)
    deadline = time.monotonic() + max(1.0, float(timeout))
    while time.monotonic() < deadline:
        if proc.poll() is not None:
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
                "spawned_pid": proc.pid,
                "state_file": str(bridge_state_file(port, state_dir=state_dir)),
            }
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
