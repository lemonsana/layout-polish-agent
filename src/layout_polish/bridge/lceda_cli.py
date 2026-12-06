"""Wrapper around the JLCEDA Pro desktop CLI (`lceda-pro` / `easyeda-pro`)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ENV_BIN_VARS = ("LCEDA_PRO_BIN", "EASYEDA_PRO_BIN")
_EXE_NAMES_WIN = ("lceda-pro.exe", "easyeda-pro.exe")
_EXE_NAMES_POSIX = ("lceda-pro", "easyeda-pro")
_REG_EXE_RE = re.compile(r'"([^"]+?\.exe)"|([^\s"]+?\.exe)', re.IGNORECASE)


def _exe_names_for_platform(platform: str | None = None) -> tuple[str, ...]:
    plat = (platform or sys.platform).lower()
    return _EXE_NAMES_WIN if plat.startswith("win") else _EXE_NAMES_POSIX


def _resolve_bin_candidate(raw: str, *, platform: str | None = None) -> str | None:
    cleaned = raw.strip().strip('"').strip("'")
    if not cleaned:
        return None
    expanded = os.path.expandvars(os.path.expanduser(cleaned))
    if os.path.isfile(expanded):
        return expanded
    if os.path.isdir(expanded):
        for name in _exe_names_for_platform(platform):
            cand = os.path.join(expanded, name)
            if os.path.isfile(cand):
                return cand
    return None


def _dirs_from_registry_entry(
    install_location: str | None,
    display_icon: str | None,
    uninstall_string: str | None,
) -> list[str]:
    dirs: list[str] = []
    if install_location:
        cleaned = install_location.strip().strip('"').strip("'")
        if cleaned:
            dirs.append(cleaned)
    for raw in (display_icon, uninstall_string):
        if not raw:
            continue
        m = _REG_EXE_RE.search(raw)
        if m:
            exe_path = m.group(1) or m.group(2)
            if exe_path:
                dirs.append(os.path.dirname(exe_path))
    return dirs


def _discover_from_windows_registry() -> str | None:
    """Probe Windows App Paths and Uninstall registry keys for JLCEDA Pro / EasyEDA Pro."""
    if sys.platform != "win32":
        return None
    try:
        import winreg
    except ImportError:
        return None

    hives = (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE)

    # 1) App Paths registration
    for hive in hives:
        for exe_name in _EXE_NAMES_WIN:
            subkey = rf"Software\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}"
            try:
                with winreg.OpenKey(hive, subkey, 0, winreg.KEY_READ) as key:
                    for val_name in ("", "Path"):
                        try:
                            val, _ = winreg.QueryValueEx(key, val_name)
                        except OSError:
                            continue
                        found = _resolve_bin_candidate(str(val or ""), platform="win32")
                        if found:
                            return found
            except OSError:
                continue

    # 2) Uninstall entries (covers custom user install directories without hardcoding)
    uninstall_roots = (
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
    )
    for hive, root_path in uninstall_roots:
        try:
            with winreg.OpenKey(hive, root_path, 0, winreg.KEY_READ) as root:
                idx = 0
                while True:
                    try:
                        sub_name = winreg.EnumKey(root, idx)
                    except OSError:
                        break
                    idx += 1
                    try:
                        with winreg.OpenKey(root, sub_name, 0, winreg.KEY_READ) as item:
                            try:
                                disp_val, _ = winreg.QueryValueEx(item, "DisplayName")
                            except OSError:
                                continue
                            disp = str(disp_val or "").lower()
                            if not ("lceda" in disp or "easyeda" in disp or ("嘉立创" in disp and "eda" in disp)):
                                continue
                            reg_vals: list[str | None] = []
                            for field_name in ("InstallLocation", "DisplayIcon", "UninstallString"):
                                try:
                                    v, _ = winreg.QueryValueEx(item, field_name)
                                    reg_vals.append(str(v or ""))
                                except OSError:
                                    reg_vals.append(None)
                            for folder in _dirs_from_registry_entry(*reg_vals):
                                found = _resolve_bin_candidate(folder, platform="win32")
                                if found:
                                    return found
                    except OSError:
                        continue
        except OSError:
            continue
    return None


def _standard_install_candidates(platform: str | None = None) -> list[str]:
    """Return standard per-OS installation candidates (no user-specific hardcoded paths)."""
    plat = (platform or sys.platform).lower()
    if plat.startswith("win"):
        pf = os.environ.get("ProgramFiles") or r"C:\Program Files"
        pf86 = os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)"
        local_app = os.environ.get("LOCALAPPDATA") or ""
        cands = [
            os.path.join(pf, "lceda-pro", "lceda-pro.exe"),
            os.path.join(pf, "easyeda-pro", "easyeda-pro.exe"),
            os.path.join(pf, "JLCEDA Pro", "lceda-pro.exe"),
            os.path.join(pf86, "lceda-pro", "lceda-pro.exe"),
            os.path.join(pf86, "easyeda-pro", "easyeda-pro.exe"),
        ]
        if local_app:
            cands.extend(
                [
                    os.path.join(local_app, "Programs", "lceda-pro", "lceda-pro.exe"),
                    os.path.join(local_app, "Programs", "easyeda-pro", "easyeda-pro.exe"),
                    os.path.join(local_app, "lceda-pro", "lceda-pro.exe"),
                ]
            )
        return cands
    if plat == "darwin":
        home = str(Path.home())
        return [
            "/Applications/LCEDA-Pro.app/Contents/MacOS/lceda-pro",
            "/Applications/EasyEDA-Pro.app/Contents/MacOS/easyeda-pro",
            os.path.join(home, "Applications", "LCEDA-Pro.app", "Contents", "MacOS", "lceda-pro"),
            os.path.join(home, "Applications", "EasyEDA-Pro.app", "Contents", "MacOS", "easyeda-pro"),
        ]
    home = str(Path.home())
    return [
        "/opt/lceda-pro/lceda-pro",
        "/opt/easyeda-pro/easyeda-pro",
        "/usr/local/bin/lceda-pro",
        "/usr/bin/lceda-pro",
        os.path.join(home, ".local", "bin", "lceda-pro"),
        os.path.join(home, ".local", "opt", "lceda-pro", "lceda-pro"),
    ]


def _norm_path_key(path: str | Path) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


def resolve_project_manifest(target_path: str | Path) -> Path | None:
    """Resolve the `.eprj3` manifest corresponding to a project dir, `.eprj3` file, or `.epcb2`/`.esch2` file."""
    p = Path(target_path)
    if p.suffix.lower() == ".eprj3":
        return p.resolve()
    search_dirs: list[Path] = []
    if p.is_dir():
        search_dirs.append(p)
    else:
        search_dirs.append(p.parent)
        if p.parent.parent != p.parent:
            search_dirs.append(p.parent.parent)
    for d in search_dirs:
        if d.is_dir():
            manifests = sorted(d.glob("*.eprj3"))
            if manifests:
                return manifests[0].resolve()
    return None


def match_active_sessions(sessions: Any, target_path: str | Path) -> list[dict[str, Any]]:
    """Return alive JLCEDA Pro sessions whose project path matches ``target_path``."""
    if not isinstance(sessions, list) or not sessions:
        return []
    target = Path(target_path)
    manifest = resolve_project_manifest(target)
    target_keys: set[str] = {_norm_path_key(target)}
    if manifest is not None:
        target_keys.add(_norm_path_key(manifest))
        target_keys.add(_norm_path_key(manifest.parent))
    elif target.suffix.lower() in (".epcb2", ".esch2"):
        target_keys.add(_norm_path_key(target.parent))
        if target.parent.name.lower() in ("pcb", "sch"):
            target_keys.add(_norm_path_key(target.parent.parent))

    matched: list[dict[str, Any]] = []
    for item in sessions:
        if not isinstance(item, dict):
            continue
        if str(item.get("status", "")).lower() != "alive":
            continue
        raw_path = item.get("path")
        if not raw_path or not isinstance(raw_path, str):
            continue
        sp = Path(raw_path)
        sess_keys = {_norm_path_key(sp)}
        if sp.suffix.lower() == ".eprj3":
            sess_keys.add(_norm_path_key(sp.parent))
        if target_keys & sess_keys:
            matched.append(
                {
                    "sessionId": item.get("sessionId"),
                    "path": raw_path,
                    "title": item.get("title"),
                    "headless": bool(item.get("headless", False)),
                    "origin": item.get("origin"),
                    "status": "alive",
                }
            )
    return matched


@dataclass
class CliResult:
    ok: bool
    value: Any = None
    error: dict[str, Any] | None = None
    raw_stdout: str = ""
    raw_stderr: str = ""


class LcedaCli:
    """Thin, reliable subprocess client for `lceda-pro` v4.1.70+."""

    def __init__(self, executable: str | None = None, timeout: int = 60) -> None:
        self.executable = executable or self.discover_executable()
        self.timeout = timeout

    @staticmethod
    def discover_executable() -> str:
        # 1) Explicit environment variable override (supports executable file or install directory)
        for env_var in ENV_BIN_VARS:
            raw_env = os.environ.get(env_var, "").strip()
            if not raw_env:
                continue
            resolved = _resolve_bin_candidate(raw_env)
            if resolved:
                return resolved
            raise FileNotFoundError(
                f"环境变量 {env_var} 指定的 lceda-pro 路径不存在或未包含可执行文件：{raw_env}"
            )

        # 2) PATH lookup
        for name in ("lceda-pro", "easyeda-pro"):
            found = shutil.which(name)
            if found:
                return found

        # 3) Windows Registry discovery (App Paths + Uninstall entries)
        reg_found = _discover_from_windows_registry()
        if reg_found:
            return reg_found

        # 4) Cross-platform standard installation directories
        for cand in _standard_install_candidates():
            if os.path.isfile(cand):
                return cand

        raise FileNotFoundError(
            "未找到 lceda-pro 可执行文件。请安装嘉立创 EDA 专业版 V4.1.70+ 并将其加入 PATH，"
            "或设置环境变量 LCEDA_PRO_BIN，或通过 --lceda-bin 指定路径。"
        )

    def _run(self, args: list[str], timeout: int | None = None) -> CliResult:
        proc = subprocess.run(
            [self.executable, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout or self.timeout,
        )
        combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
        json_lines = [line.strip() for line in combined.splitlines() if line.strip().startswith("{")]
        if not json_lines:
            return CliResult(
                ok=False,
                error={"code": "NO_JSON_OUTPUT", "message": combined.strip()[:500]},
                raw_stdout=proc.stdout or "",
                raw_stderr=proc.stderr or "",
            )
        payload = json.loads(json_lines[-1])
        return CliResult(
            ok=bool(payload.get("ok")),
            value=payload.get("value"),
            error=payload.get("error"),
            raw_stdout=proc.stdout or "",
            raw_stderr=proc.stderr or "",
        )

    def doctor(self) -> CliResult:
        return self._run(["doctor"])

    def mode_query(self) -> CliResult:
        return self._run(["mode", "query"])

    def session_list(self) -> CliResult:
        return self._run(["session", "list"])

    def find_active_sessions(self, target_path: str | Path) -> list[dict[str, Any]]:
        """Query `lceda-pro session list` and return alive sessions matching ``target_path``."""
        res = self.session_list()
        if not res.ok:
            return []
        return match_active_sessions(res.value, target_path)

    def open_project(self, eprj3_file: str | Path, headless: bool = True) -> CliResult:
        p = str(Path(eprj3_file).resolve()).replace("\\", "/")
        args = ["open", "--path", p]
        if headless:
            args.extend(["--headless", "true"])
        return self._run(args)

    def close_session(self, session_id: str, destroy: bool = True) -> CliResult:
        args = ["session", "close", "--session", session_id]
        if destroy:
            args.append("--destroy")
        return self._run(args)

    def validate_format(self, file_path: str | Path, lenient: bool = True, max_problems: int = 20) -> CliResult:
        p = str(Path(file_path).resolve()).replace("\\", "/")
        args = ["format", "validate", "--file", p, "--max-problems", str(max_problems)]
        if lenient:
            args.extend(["--lenient", "true"])
        return self._run(args)

    def invoke_code_file(
        self,
        session_id: str,
        code_file: str | Path,
        args_obj: dict[str, Any] | None = None,
        ext_uuid: str = "eda",
        timeout_ms: int = 60000,
    ) -> CliResult:
        cmd = [
            "invoke",
            "--session",
            session_id,
            "--ext-uuid",
            ext_uuid,
            "--code-file",
            str(Path(code_file).resolve()),
            "--timeout",
            str(timeout_ms),
        ]
        if args_obj is not None:
            cmd.extend(["--args", json.dumps(args_obj, ensure_ascii=False)])
        return self._run(cmd, timeout=max(self.timeout, timeout_ms // 1000 + 10))


def detect_open_eda_sessions(
    target_path: str | Path,
    *,
    cli: Any = None,
    lceda_bin: str | None = None,
    timeout: int = 5,
) -> list[dict[str, Any]]:
    """Best-effort check whether ``target_path`` is currently open in JLCEDA Pro.

    Safe in offline / no-EDA environments: returns ``[]`` instead of raising if `lceda-pro`
    is unavailable, disconnected, times out, or a test stub omits `session_list`.
    """
    try:
        if cli is not None:
            if hasattr(cli, "find_active_sessions") and callable(cli.find_active_sessions):
                return list(cli.find_active_sessions(target_path) or [])
            if hasattr(cli, "session_list") and callable(cli.session_list):
                res = cli.session_list()
                if getattr(res, "ok", False):
                    return match_active_sessions(getattr(res, "value", None), target_path)
            return []
        client = LcedaCli(executable=lceda_bin, timeout=timeout)
        return client.find_active_sessions(target_path)
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
