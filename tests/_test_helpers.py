"""Shared offline/live/slow test-layer helpers for LayoutPolish Agent."""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest import mock

from layout_polish.bridge.lceda_cli import EXPERIMENTAL_CLI_ENV, LcedaCli

_LIVE_CACHED: bool | None = None


def has_live_lceda() -> bool:
    """Return True only when a working `lceda-pro` CLI bridge is available and not disabled."""
    global _LIVE_CACHED
    if os.environ.get("LAYOUT_POLISH_OFFLINE_ONLY", "").strip().lower() in ("1", "true", "yes"):
        return False
    if _LIVE_CACHED is not None:
        return _LIVE_CACHED
    try:
        cli = LcedaCli(timeout=10)
        _LIVE_CACHED = bool(cli.doctor().ok)
    except Exception:
        _LIVE_CACHED = False
    return _LIVE_CACHED


def is_fast_mode() -> bool:
    """Return True when `LAYOUT_POLISH_FAST=1` requests skipping slow HTTP/server tests."""
    return os.environ.get("LAYOUT_POLISH_FAST", "").strip().lower() in ("1", "true", "yes")


def requires_lceda(obj):  # type: ignore[no-untyped-def]
    """Mark a test method/class as requiring a live `lceda-pro` desktop CLI."""
    return unittest.skipUnless(
        has_live_lceda(),
        "需要本机安装并运行嘉立创 EDA lceda-pro CLI（离线层自动跳过）",
    )(obj)


def slow_test(obj):  # type: ignore[no-untyped-def]
    """Mark a slow HTTP/Studio server test so fast offline runs can skip it cleanly."""
    return unittest.skipIf(
        is_fast_mode(),
        "慢速 HTTP/Studio 服务测试（设置 LAYOUT_POLISH_FAST=1 时跳过）",
    )(obj)


def verify_headless_open(case: unittest.TestCase, cli: LcedaCli, manifest: Path) -> None:
    """Opt in only for the temporary copy's open/close live check."""
    with mock.patch.dict(os.environ, {EXPERIMENTAL_CLI_ENV: "1"}):
        opened = cli.open_project(manifest, headless=True)
        session_id = opened.value.get("sessionId") if isinstance(opened.value, dict) else None
        try:
            case.assertTrue(opened.ok, f"Headless open failed: {opened.error}")
            case.assertTrue(session_id, "Headless open returned no session id")
        finally:
            if session_id:
                closed = cli.close_session(session_id, destroy=True)
                case.assertTrue(closed.ok, f"Session close failed: {closed.error}")
