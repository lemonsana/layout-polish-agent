"""Best-effort file logging for LayoutPolish Studio.

The packaged `.exe` is a windowed (GUI-subsystem) binary with no console,
so a window-open failure used to be completely silent (see D-STUDIO-EXE-01:
the frozen exe started, never showed a window, and left no trace anywhere).
This module is the one surface such failures can reach: a small append-only
log under the per-user `%LOCALAPPDATA%\\LayoutPolish` directory (or
`~/.layout_polish` off Windows). Only the standard library is used, so
importing it cannot itself hang or fail in any interesting way.

The path can be overridden with the `LAYOUTPOLISH_STUDIO_DIAG_LOG`
environment variable (used by tests to point at a temporary file).
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path


def probe_writable_dir(path: Path) -> bool:
    """Return True if ``path`` can be created and written to.

    The probe mirrors what ``tempfile`` needs: make the directory, write
    and delete one small file. Used to pick a working directory before
    trusting it (D-STUDIO-EXE-01: the frozen exe's inherited TEMP and
    profile paths can be unusable in some launch contexts).
    """
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".layout_polish_write_probe"
        probe.write_bytes(b"ok")
        probe.unlink()
        return True
    except OSError:
        return False


def exe_dir() -> Path | None:
    """Directory holding the frozen `.exe`, or None when running from source."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return None


def studio_diag_log_path() -> Path:
    """Return the diagnostic log path (honouring the test override)."""
    override = os.environ.get("LAYOUTPOLISH_STUDIO_DIAG_LOG")
    if override:
        return Path(override)
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / "LayoutPolish" / "studio_diag.log"
    return Path.home() / ".layout_polish" / "studio_diag.log"


def _diag_log_candidates() -> list[Path]:
    """Log paths to try in order: per-user profile, then exe directory.

    The exe-directory fallback matters because the whole point of this
    log is to capture failures in launch contexts where the user profile
    itself is unreachable (D-STUDIO-EXE-01: scheduled-task launch) —
    a log that can only live under the profile is silent exactly when
    it is needed most. The exe directory is proven writable in every
    context the frozen exe has run in so far.
    """
    paths = [studio_diag_log_path()]
    frozen_dir = exe_dir()
    if frozen_dir is not None:
        exe_log = frozen_dir / "studio_diag.log"
        if exe_log != paths[0]:
            paths.append(exe_log)
    return paths


def diag(msg: str) -> None:
    """Append one timestamped line to the diagnostic log.

    Best-effort by design: never raises, never blocks the caller for long.
    Multi-line messages are written as-is (the first line carries the stamp).
    """
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    for path in _diag_log_candidates():
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(f"[{stamp}] {msg}\n")
            return
        except OSError:
            continue
