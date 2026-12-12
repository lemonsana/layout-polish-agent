"""Verification-scope honesty (P1-8).

``APPLIED_VERIFIED`` historically meant only "the finding disappeared and
the target object matches the expected post-fix state" (disk) or "the
canvas objects re-read as expected" (live). It never proved connectivity,
DRC or electrical function. Every applied result now carries a structured
scope so no consumer has to guess what was actually checked.
"""
from __future__ import annotations

from typing import Any

LEVELS = (
    "local_finding", "geometry", "format", "connectivity", "drc",
    "electrical_function",
)
# Levels LayoutPolish never verifies by itself; only an external EDA
# DRC/connectivity result fed back explicitly could raise them.
NEVER_SELF_VERIFIED = ("connectivity", "drc", "electrical_function")


def verification_scope(
    status: str,
    *,
    format_validation: str | None = None,
    format_ok: bool | None = None,
    live: bool = False,
    pours_verified: bool | None = None,
    drc_verified: bool = False,
    connectivity_verified: bool = False,
) -> dict[str, Any]:
    """Structured scope for one applied item / board / live batch."""
    levels: dict[str, str] = {name: "not_verified" for name in LEVELS}
    if status == "APPLIED_VERIFIED":
        levels["local_finding"] = "verified"
        levels["geometry"] = "verified"
        if live and pours_verified is False:
            levels["geometry"] = "partial"
        if format_validation == "lceda-pro" or format_ok:
            levels["format"] = "verified"
        label = "APPLIED_VERIFIED_LOCAL"
    elif status == "APPLIED_UNVERIFIED_FORMAT":
        levels["local_finding"] = "verified"
        levels["geometry"] = "verified"
        label = "APPLIED_VERIFIED_LOCAL_FORMAT_UNVERIFIED"
    elif status == "ROLLBACK_VERIFIED":
        levels["local_finding"] = "verified"
        levels["geometry"] = "verified"
        label = "ROLLBACK_VERIFIED_LOCAL"
    elif status in ("APPLIED_UNVERIFIED", "STATE_UNKNOWN"):
        label = status
    else:
        label = status or "UNKNOWN"
    if drc_verified:
        levels["drc"] = "verified"
    if connectivity_verified:
        levels["connectivity"] = "verified"
    verified = [k for k, v in levels.items() if v == "verified"]
    not_verified = [k for k, v in levels.items() if v != "verified"]
    return {
        "label": label,
        "levels": levels,
        "verified": verified,
        "not_verified": not_verified,
        "note": "local verified 只证明原问题消失且目标状态符合预期；"
                "连通性/DRC/电气功能未经验证，不得作为投板签核",
    }


def aggregate_scope(boards: list[dict[str, Any]]) -> dict[str, Any]:
    """Worst-case aggregate across boards/results for a whole run."""
    scopes: list[dict[str, Any]] = []
    for board in boards:
        if not isinstance(board, dict):
            continue
        if isinstance(board.get("verification_scope"), dict):
            scopes.append(board["verification_scope"])
        for r in board.get("results") or []:
            if isinstance(r, dict) and isinstance(r.get("verification_scope"), dict):
                scopes.append(r["verification_scope"])
    if not scopes:
        return verification_scope("APPLIED_UNVERIFIED")
    levels: dict[str, str] = {}
    for name in LEVELS:
        values = [s["levels"].get(name, "not_verified") for s in scopes]
        levels[name] = (
            "verified" if all(v == "verified" for v in values)
            else "partial" if any(v in ("verified", "partial") for v in values)
            else "not_verified"
        )
    labels = {s.get("label") for s in scopes}
    label = (
        "APPLIED_VERIFIED_LOCAL" if labels <= {"APPLIED_VERIFIED_LOCAL"}
        else "PARTIAL" if "APPLIED_VERIFIED_LOCAL" in labels
        else sorted(labels)[0] if labels else "UNKNOWN"
    )
    return {
        "label": label,
        "levels": levels,
        "verified": [k for k, v in levels.items() if v == "verified"],
        "not_verified": [k for k, v in levels.items() if v != "verified"],
        "note": "local verified 只证明原问题消失且目标状态符合预期；"
                "连通性/DRC/电气功能未经验证，不得作为投板签核",
    }


def attach_scope(result: dict[str, Any], *, live: bool = False) -> dict[str, Any]:
    """Attach per-board + aggregate verification scope to a service result."""
    boards = [b for b in result.get("boards") or [] if isinstance(b, dict)]
    for board in boards:
        results = [r for r in board.get("results") or [] if isinstance(r, dict)]
        if results:
            for r in results:
                if not isinstance(r.get("verification_scope"), dict):
                    r["verification_scope"] = verification_scope(
                        str(r.get("status") or ""),
                        format_validation=board.get("format_validation"),
                        live=live)
                r["not_verified"] = r["verification_scope"]["not_verified"]
            board["verification_scope"] = aggregate_scope([board])
        else:
            wb = board.get("writeback") if isinstance(board.get("writeback"), dict) else {}
            status = (
                "APPLIED_VERIFIED" if wb.get("changed") and wb.get("validated")
                else "APPLIED_UNVERIFIED_FORMAT" if wb.get("changed")
                else "APPLIED_UNVERIFIED" if not result.get("dry_run")
                else "PREVIEW"
            )
            board["verification_scope"] = verification_scope(
                status, format_ok=wb.get("format_ok"), live=live)
        board["not_verified"] = board["verification_scope"]["not_verified"]
    result["verification_scope"] = aggregate_scope(boards)
    result["not_verified"] = result["verification_scope"]["not_verified"]
    return result
