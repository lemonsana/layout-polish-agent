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

# Compatibility matrix (P1-17): one fact source for doctor output, the
# write-path version gate and the documentation.  The extension manifest
# ``engines.eda`` range is the extension API version, a different axis
# from the EDA product / CLI version -- do not conflate them.
MIN_CLI_VERSION = (4, 1, 70)
VERIFIED_CLI_VERSIONS = ((4, 1, 123), (4, 1, 128))
EXTENSION_API_RANGE = "^3.2.0"
EXPERIMENTAL_CLI_ENV = "LAYOUT_POLISH_ENABLE_EXPERIMENTAL_CLI"
_VERSION_RE = re.compile(r"(?<!\d)v?(\d+)\.(\d+)\.(\d+)(?!\d)", re.IGNORECASE)
_SECRET_SUMMARY_RES = (
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]{6,}", re.I), r"\1[REDACTED]"),
    (re.compile(r"((?:api[_-]?key|token|secret)\s*[=:]\s*)[^\s,;]+", re.I), r"\1[REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9\-_]{10,}"), "[REDACTED]"),
)


def _fmt_version(version: tuple[int, int, int] | None) -> str | None:
    return ".".join(str(x) for x in version) if version else None


def parse_cli_version(value: Any) -> tuple[int, int, int] | None:
    """Extract an EDA/CLI product version from doctor output of any shape."""
    if isinstance(value, dict):
        for key in ("version", "edaVersion", "cliVersion", "appVersion", "productVersion"):
            parsed = parse_cli_version(value.get(key))
            if parsed:
                return parsed
        for item in value.values():
            parsed = parse_cli_version(item)
            if parsed:
                return parsed
        return None
    if isinstance(value, (list, tuple)):
        for item in value:
            parsed = parse_cli_version(item)
            if parsed:
                return parsed
        return None
    if isinstance(value, str):
        m = _VERSION_RE.search(value)
        if m:
            return (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    return None


def assess_cli_version(version: tuple[int, int, int] | None) -> dict[str, Any]:
    """Classify a CLI version against the compatibility matrix."""
    if version is None:
        status, write_allowed = "unparseable", True
        warning = "无法从 doctor 输出解析 lceda-pro 版本；兼容性未验证"
    elif version < MIN_CLI_VERSION:
        status, write_allowed = "below_minimum", False
        warning = f"lceda-pro {_fmt_version(version)} 低于最低支持版本 {_fmt_version(MIN_CLI_VERSION)}，拒绝写操作"
    elif version in VERIFIED_CLI_VERSIONS:
        status, write_allowed, warning = "verified", True, ""
    elif version > max(VERIFIED_CLI_VERSIONS):
        status, write_allowed = "unverified_newer", True
        warning = f"lceda-pro {_fmt_version(version)} 未经实机验证（已验证 {_fmt_version(max(VERIFIED_CLI_VERSIONS))}），写操作将记录此警告"
    else:
        status, write_allowed = "unverified", True
        warning = f"lceda-pro {_fmt_version(version)} 在声称范围内但未经实机验证"
    return {
        "version": _fmt_version(version),
        "status": status,
        "write_allowed": write_allowed,
        "warning": warning,
        "minimum_version": _fmt_version(MIN_CLI_VERSION),
        "verified_versions": [_fmt_version(v) for v in VERIFIED_CLI_VERSIONS],
        "extension_api_range": EXTENSION_API_RANGE,
    }


def compatibility_matrix() -> dict[str, Any]:
    return {
        "eda_cli_minimum_claimed": _fmt_version(MIN_CLI_VERSION),
        "eda_cli_verified_live": [_fmt_version(v) for v in VERIFIED_CLI_VERSIONS],
        "eda_cli_unverified": "all other versions, including newer than the latest verified",
        "extension_api_range": EXTENSION_API_RANGE,
        "note": "engines.eda is the extension API version, not the EDA product version",
    }


def _redact_summary(text: str, limit: int = 500) -> str:
    out = str(text or "")
    for pat, repl in _SECRET_SUMMARY_RES:
        out = pat.sub(repl, out)
    return out.strip()[:limit]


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
    command: tuple[str, ...] = ()
    returncode: int | None = None
    timeout_s: float | None = None
    retryable: bool = False

    @property
    def error_code(self) -> str:
        return str((self.error or {}).get("code") or "")

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "value": self.value,
            "error": self.error,
            "command": list(self.command),
            "returncode": self.returncode,
            "timeout_s": self.timeout_s,
            "retryable": self.retryable,
        }


class LcedaCli:
    """Subprocess client for `lceda-pro` (minimum claimed 4.1.70; see compatibility_matrix)."""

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
        """Run the CLI; every failure mode is a structured CliResult (P1-18).

        Timeout, spawn failure, empty output, missing/invalid JSON and a
        non-zero exit are distinct stable error codes.  A non-zero exit
        is never ok, even if stdout carries an ``ok: true`` payload.
        """
        effective_timeout = timeout or self.timeout
        command = tuple(args)

        def fail(code: str, message: str, *, stdout: str = "", stderr: str = "",
                 returncode: int | None = None, retryable: bool = False,
                 value: Any = None) -> CliResult:
            return CliResult(
                ok=False, value=value,
                error={"code": code, "message": _redact_summary(message),
                       "stderr_summary": _redact_summary(stderr),
                       "command": list(command), "returncode": returncode,
                       "timeout_s": effective_timeout, "retryable": retryable},
                raw_stdout=stdout, raw_stderr=stderr, command=command,
                returncode=returncode, timeout_s=effective_timeout,
                retryable=retryable,
            )

        try:
            proc = subprocess.run(
                [self.executable, *args],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=effective_timeout,
            )
        except subprocess.TimeoutExpired as exc:
            return fail(
                "CLI_TIMEOUT",
                f"lceda-pro {' '.join(args)} 超时（{effective_timeout}s），结果未验证",
                stdout=exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or ""),
                stderr=exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or ""),
                retryable=True,
            )
        except OSError as exc:
            return fail("CLI_SPAWN_FAILED", f"无法启动 lceda-pro：{exc}", retryable=False)
        stdout, stderr = proc.stdout or "", proc.stderr or ""
        combined = stdout + "\n" + stderr
        if not combined.strip():
            return fail("CLI_EMPTY_OUTPUT", "lceda-pro 无任何输出，结果未验证",
                        stdout=stdout, stderr=stderr, returncode=proc.returncode,
                        retryable=True)
        json_lines = [line.strip() for line in combined.splitlines() if line.strip().startswith("{")]
        if not json_lines:
            return fail("CLI_NO_JSON_OUTPUT", combined,
                        stdout=stdout, stderr=stderr, returncode=proc.returncode,
                        retryable=True)
        try:
            payload = json.loads(json_lines[-1])
        except json.JSONDecodeError as exc:
            return fail("CLI_JSON_DECODE", f"lceda-pro 输出 JSON 解析失败：{exc}",
                        stdout=stdout, stderr=stderr, returncode=proc.returncode,
                        retryable=True)
        if not isinstance(payload, dict):
            return fail("CLI_JSON_SHAPE", "lceda-pro 输出 JSON 不是对象，结果未验证",
                        stdout=stdout, stderr=stderr, returncode=proc.returncode)
        if proc.returncode != 0:
            return fail(
                "CLI_NONZERO_EXIT",
                f"lceda-pro 退出码 {proc.returncode}，即使输出含 ok 载荷也不计为成功",
                stdout=stdout, stderr=stderr, returncode=proc.returncode,
                retryable=True, value=payload.get("value"),
            )
        error = payload.get("error")
        if not payload.get("ok") and not (isinstance(error, dict) and error.get("code")):
            error = {"code": "CLI_REPORTED_ERROR",
                     "message": _redact_summary(str(error or "lceda-pro 报告失败")),
                     "stderr_summary": _redact_summary(stderr),
                     "command": list(command), "returncode": proc.returncode,
                     "timeout_s": effective_timeout, "retryable": False}
        return CliResult(
            ok=bool(payload.get("ok")), value=payload.get("value"), error=error,
            raw_stdout=stdout, raw_stderr=stderr, command=command,
            returncode=proc.returncode, timeout_s=effective_timeout,
        )

    def doctor(self) -> CliResult:
        return self._run(["doctor"])

    def compatibility(self) -> dict[str, Any]:
        """Doctor + version assessment against the compatibility matrix."""
        res = self.doctor()
        assessment = assess_cli_version(parse_cli_version(res.value) if res.ok else None)
        assessment["doctor_ok"] = res.ok
        assessment["doctor_error_code"] = res.error_code
        return assessment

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

    def _experimental_gate(self, command: str) -> CliResult | None:
        # P2-9: open/close have no production caller (live tests only).
        # They stay available for explicit live verification but are
        # disabled by default so no production path can reach them.
        if os.environ.get(EXPERIMENTAL_CLI_ENV, "").strip().lower() in ("1", "true", "yes"):
            return None
        return CliResult(
            ok=False,
            error={"code": "EXPERIMENTAL_CLI_DISABLED",
                   "message": f"{command} 是实验通道，默认禁用；实机验证时设置 {EXPERIMENTAL_CLI_ENV}=1",
                   "command": [command], "retryable": False},
            command=(command,),
        )

    def open_project(self, eprj3_file: str | Path, headless: bool = True) -> CliResult:
        gate = self._experimental_gate("open")
        if gate is not None:
            return gate
        p = str(Path(eprj3_file).resolve()).replace("\\", "/")
        args = ["open", "--path", p]
        if headless:
            args.extend(["--headless", "true"])
        return self._run(args)

    def close_session(self, session_id: str, destroy: bool = True) -> CliResult:
        gate = self._experimental_gate("session close")
        if gate is not None:
            return gate
        args = ["session", "close", "--session", session_id]
        if destroy:
            args.append("--destroy")
        return self._run(args)

    def invoke_code_file(
        self,
        session_id: str,
        code_file: str | Path,
        args_obj: dict[str, Any] | None = None,
        ext_uuid: str = "eda",
        timeout_ms: int = 60000,
    ) -> CliResult:
        # Restored for the native DRC gate (Stage 2c); same experimental
        # gate as open/close -- no production path reaches it by default.
        gate = self._experimental_gate("invoke")
        if gate is not None:
            return gate
        cmd = [
            "invoke", "--session", session_id, "--ext-uuid", ext_uuid,
            "--code-file", str(Path(code_file).resolve()),
            "--timeout", str(timeout_ms),
        ]
        if args_obj is not None:
            cmd.extend(["--args", json.dumps(args_obj, ensure_ascii=False)])
        return self._run(cmd, timeout=max(self.timeout, timeout_ms // 1000 + 10))

    def validate_format(self, file_path: str | Path, lenient: bool = True, max_problems: int = 20) -> CliResult:
        p = str(Path(file_path).resolve()).replace("\\", "/")
        args = ["format", "validate", "--file", p, "--max-problems", str(max_problems)]
        if lenient:
            args.extend(["--lenient", "true"])
        return self._run(args)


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
