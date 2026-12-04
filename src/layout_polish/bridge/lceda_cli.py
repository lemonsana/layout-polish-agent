"""Wrapper around the JLCEDA Pro desktop CLI (`lceda-pro` / `easyeda-pro`)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any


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
        for name in ("lceda-pro", "easyeda-pro"):
            found = shutil.which(name)
            if found:
                return found
        # Common Windows install locations
        candidates = [
            r"C:\软件\lceda-pro\lceda-pro.exe",
            r"C:\Program Files\lceda-pro\lceda-pro.exe",
            r"C:\Program Files (x86)\lceda-pro\lceda-pro.exe",
        ]
        for c in candidates:
            if os.path.isfile(c):
                return c
        raise FileNotFoundError(
            "未找到 lceda-pro 可执行文件。请安装嘉立创 EDA 专业版 V4.1.70+ 并将其加入 PATH，或通过 --lceda-bin 指定路径。"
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
