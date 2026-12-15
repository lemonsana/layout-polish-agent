"""Strongly typed result contracts shared by service orchestration modules.

Returned dicts remain the public JSON-compatible wire format, but internal
state machines construct these dataclasses instead of ad-hoc string-keyed
dictionaries with implicit key conventions.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Refusal:
    """A deterministic refusal before any disk write."""

    error_code: str
    error: str = ""
    reconcile_required: bool = False
    extras: dict[str, Any] = field(default_factory=dict)

    def apply_to(self, result: dict[str, Any]) -> dict[str, Any]:
        result["ok"] = False
        if self.error_code:
            result["error_code"] = self.error_code
        if self.error:
            result["error"] = self.error
        if self.reconcile_required:
            result["reconcile_required"] = True
        result.update(self.extras)
        return result

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "ok": False,
            "error_code": self.error_code,
        }
        if self.error:
            data["error"] = self.error
        if self.reconcile_required:
            data["reconcile_required"] = True
        data.update(self.extras)
        return data


@dataclass(frozen=True)
class TransactionOutcome:
    mode: str
    state: str
    applied: list[str]
    rolled_back: list[str]
    failed: list[str]
    blocked_or_skipped: list[str]
    unknown: list[dict[str, Any]]
    rolled_back_boards: list[str]
    manifest: list[dict[str, Any]]
    transaction_id: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "state": self.state,
            "applied": self.applied,
            "rolled_back": self.rolled_back,
            "failed": self.failed,
            "blocked_or_skipped": self.blocked_or_skipped,
            "unknown": self.unknown,
            "rolled_back_boards": self.rolled_back_boards,
            "manifest": self.manifest,
            "transaction_id": self.transaction_id,
        }


@dataclass(frozen=True)
class AuditFinishOutcome:
    status: str
    ok: bool
    reconcile_required: bool


@dataclass(frozen=True)
class AuditExitVerdict:
    fail_on: str
    passed: bool
    exit_code: int
    error_count: int
    warn_count: int
    by_module: dict[str, dict[str, int]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "fail_on": self.fail_on,
            "passed": self.passed,
            "exit_code": self.exit_code,
            "error_count": self.error_count,
            "warn_count": self.warn_count,
            "by_module": self.by_module,
        }


@dataclass(frozen=True)
class SnapshotDecision:
    raw_state: str
    ok: bool
