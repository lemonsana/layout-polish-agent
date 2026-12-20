"""Per-user state directory resolution with writability fallback.

All cross-process state (leases, execution-token operations/nonces/secrets,
audit log, approvals, egress consents, repair experience, bridge state)
lives under one root so every consumer agrees on the same directory:
``%LOCALAPPDATA%\\LayoutPolish`` on Windows, ``~/.layout_polish`` elsewhere.

Antivirus/HIPS products (observed: Huorong vs the frozen unsigned Studio
exe) can deny writes anywhere under that root, which used to surface as a
bare ``PermissionError`` and kill the whole preview/writeback chain.  The
resolver therefore probes writability (root plus the lease/audit subdirs
that historically failed) once per process; when the primary root is not
writable it falls back to ``<tempdir>/LayoutPolish-state`` and records the
degradation in :func:`state_dir_status`.  Atomic-write and validation
semantics are identical in the fallback -- only the location changes.
Explicit environment overrides are honoured verbatim with no fallback:
an operator who pinned a directory gets a clear failure, not a silent move.
"""
from __future__ import annotations

import os
import tempfile
import uuid
from pathlib import Path
from typing import Any

_ROOT_ENV = "LAYOUT_POLISH_STATE_ROOT"
_PROBE_SUBDIRS = ("", "leases/operations", "audit")
_cache: dict[str, Any] = {}


def primary_state_root() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA")
                    or (Path.home() / "AppData" / "Local"))
        return base / "LayoutPolish"
    return Path.home() / ".layout_polish"


def fallback_state_root() -> Path:
    return Path(tempfile.gettempdir()) / "LayoutPolish-state"


def _probe(root: Path) -> str:
    """Return '' when root (and key subdirs) accept a temp write, else error."""
    for sub in _PROBE_SUBDIRS:
        directory = root / sub if sub else root
        probe = directory / f".write-probe.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            fd = os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, b"probe")
            finally:
                os.close(fd)
            probe.unlink(missing_ok=True)
        except OSError as exc:
            return f"{directory}: {exc}"
    return ""


def state_root() -> Path:
    """Resolved state root for this process (probed once, then cached)."""
    override = os.environ.get(_ROOT_ENV)
    if override:
        return Path(override).expanduser()
    if "root" not in _cache:
        primary = primary_state_root()
        error = _probe(primary)
        if error:
            fallback = fallback_state_root()
            fallback_error = _probe(fallback)
            _cache.update(root=fallback, degraded=True,
                          primary=str(primary), primary_error=error,
                          fallback_error=fallback_error)
        else:
            _cache.update(root=primary, degraded=False,
                          primary=str(primary), primary_error="",
                          fallback_error="")
    return _cache["root"]


def state_dir_status() -> dict[str, Any]:
    """Degradation report: where state lives and why it moved, if it did."""
    root = state_root()
    return {
        "state_root": str(root),
        "degraded": bool(_cache.get("degraded")),
        "primary": _cache.get("primary", ""),
        "primary_error": _cache.get("primary_error", ""),
        "fallback_error": _cache.get("fallback_error", ""),
    }


def mark_state_root_unwritable(error: OSError) -> Path:
    """Switch this process to the fallback root after a late write failure.

    Covers blocks the probe could not see (e.g. HIPS rules keyed on the
    exact filename pattern).  Returns the new root; callers retry once and
    fail closed with a clear message if the fallback also refuses.
    """
    if os.environ.get(_ROOT_ENV):
        return state_root()
    fallback = fallback_state_root()
    _cache.update(root=fallback, degraded=True,
                  primary=str(primary_state_root()),
                  primary_error=str(error),
                  fallback_error=_probe(fallback))
    return fallback


def reset_state_dir_cache() -> None:
    """Test hook: forget the probed resolution."""
    _cache.clear()
