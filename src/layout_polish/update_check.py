"""Manual update check (P2-8): version comparison only, no auto-update.

The sideloaded `.eext` cannot self-update through the extension store
checkbox; this module only reports whether a newer release exists and
points at the manual upgrade path.  Network access happens only when
the user explicitly runs the check.
"""

from __future__ import annotations

import json
import urllib.request
from collections.abc import Callable
from typing import Any

from layout_polish import __version__

RELEASES_URL = "https://api.github.com/repos/lemonsana/layout-polish-agent/releases/latest"
UPGRADE_GUIDE = "docs/UPGRADE.md"


def parse_version(text: str) -> tuple[int, ...] | None:
    raw = (text or "").strip().lstrip("vV")
    parts = raw.split(".")
    try:
        return tuple(int(p) for p in parts if p != "")
    except ValueError:
        return None


def compare_versions(current: str, latest: str) -> str:
    cur, lat = parse_version(current), parse_version(latest)
    if cur is None or lat is None:
        return "unknown"
    width = max(len(cur), len(lat))
    cur += (0,) * (width - len(cur))
    lat += (0,) * (width - len(lat))
    if lat > cur:
        return "update_available"
    if lat == cur:
        return "up_to_date"
    return "ahead_of_latest"


def check_for_update(
    *,
    current_version: str = __version__,
    fetch: Callable[[str], dict[str, Any]] | None = None,
    url: str = RELEASES_URL,
) -> dict[str, Any]:
    """Return update status; offline/failed fetch is reported, not hidden."""
    def _default_fetch(u: str) -> dict[str, Any]:
        req = urllib.request.Request(
            u, headers={"Accept": "application/vnd.github+json",
                        "User-Agent": "LayoutPolish-Agent"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        payload = (fetch or _default_fetch)(url)
    except Exception as exc:
        return {
            "status": "offline_or_unreachable",
            "current_version": current_version,
            "latest_version": None,
            "error": str(exc)[:200],
            "upgrade_guide": UPGRADE_GUIDE,
            "auto_update": False,
        }
    latest = str(payload.get("tag_name") or payload.get("name") or "").strip()
    return {
        "status": compare_versions(current_version, latest),
        "current_version": current_version,
        "latest_version": latest.lstrip("vV") or None,
        "release_url": payload.get("html_url"),
        "upgrade_guide": UPGRADE_GUIDE,
        "auto_update": False,
        "note": "插件为手动重导入升级；自动更新勾选对侧载 .eext 无效",
    }
