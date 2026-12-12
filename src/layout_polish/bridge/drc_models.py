"""Data models for the native DRC gate (see bridge.drc_gate)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class DrcViolation:
    """Single normalized DRC violation returned by `PCB_Drc.checkDetailed()`."""

    pcb_name: str
    rule_name: str
    error_type: str
    layer_ids: tuple[str, ...]
    x: float
    y: float
    obj1: str
    obj1_type: str
    obj2: str = ""
    obj2_type: str = ""
    explanation: str = ""
    min_distance: float | None = None
    clearance: float | None = None

    @classmethod
    def from_eda_dict(cls, pcb_name: str, raw: dict[str, Any]) -> DrcViolation:
        pos = raw.get("position") if isinstance(raw.get("position"), dict) else {}
        raw_layers = raw.get("layerIds") if isinstance(raw.get("layerIds"), list) else []
        min_d = raw.get("minDistance")
        clr = raw.get("clearance")
        return cls(
            pcb_name=str(pcb_name),
            rule_name=str(raw.get("ruleName") or ""),
            error_type=str(raw.get("errorType") or ""),
            layer_ids=tuple(str(x) for x in raw_layers),
            x=round(float(pos.get("x") or 0.0), 3),
            y=round(float(pos.get("y") or 0.0), 3),
            obj1=str(raw.get("obj1") or ""),
            obj1_type=str(raw.get("obj1Type") or ""),
            obj2=str(raw.get("obj2") or ""),
            obj2_type=str(raw.get("obj2Type") or ""),
            explanation=str(raw.get("explanation") or ""),
            min_distance=float(min_d) if min_d is not None else None,
            clearance=float(clr) if clr is not None else None,
        )

    def signature(self) -> tuple[Any, ...]:
        """Stable comparison key excluding transient `globalIndex`."""
        return (
            self.pcb_name,
            self.rule_name,
            self.error_type,
            self.layer_ids,
            self.obj1,
            self.obj1_type,
            self.obj2,
            self.obj2_type,
            round(self.x, 2),
            round(self.y, 2),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "pcb_name": self.pcb_name,
            "rule_name": self.rule_name,
            "error_type": self.error_type,
            "layer_ids": list(self.layer_ids),
            "position": {"x": self.x, "y": self.y},
            "obj1": self.obj1,
            "obj1_type": self.obj1_type,
            "obj2": self.obj2 or None,
            "obj2_type": self.obj2_type or None,
            "explanation": self.explanation,
            "min_distance": self.min_distance,
            "clearance": self.clearance,
        }


@dataclass
class BoardDrcResult:
    """Native DRC check result for a single PCB document."""

    pcb_name: str
    pcb_uuid: str
    state: str
    total_count: int
    failed_items: int
    violations: list[DrcViolation] = field(default_factory=list)
    groups: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    checked_at: Any = None

    @property
    def is_complete(self) -> bool:
        return self.state in ("passed", "failed") and self.failed_items == 0 and self.error is None

    def to_dict(self) -> dict[str, Any]:
        return {
            "pcb_name": self.pcb_name,
            "pcb_uuid": self.pcb_uuid,
            "state": self.state,
            "complete": self.is_complete,
            "total_count": self.total_count,
            "failed_items": self.failed_items,
            "violation_count": len(self.violations),
            "groups": list(self.groups),
            "error": self.error,
            "checked_at": self.checked_at,
        }


@dataclass
class DrcSnapshot:
    """Aggregated pre- or post-writeback native DRC snapshot."""

    available: bool
    status: str
    ok: bool
    project_manifest: str | None
    boards: list[BoardDrcResult] = field(default_factory=list)
    violations: list[DrcViolation] = field(default_factory=list)
    rebuilt_pours: bool = False
    offline_reason: str | None = None
    error: str | None = None

    @property
    def total_violations(self) -> int:
        return len(self.violations)

    @property
    def failed_items(self) -> int:
        return sum(b.failed_items for b in self.boards)

    @property
    def has_incomplete(self) -> bool:
        return (not self.boards and self.available) or any(not b.is_complete for b in self.boards)

    @property
    def state(self) -> str:
        if not self.available:
            return self.status
        if not self.ok or self.has_incomplete:
            return "incomplete"
        if any(b.state == "failed" or b.total_count > 0 for b in self.boards) or self.violations:
            return "failed"
        return "passed"

    def to_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "status": self.status,
            "ok": self.ok,
            "state": self.state,
            "project_manifest": self.project_manifest,
            "rebuilt_pours": self.rebuilt_pours,
            "board_count": len(self.boards),
            "violation_count": len(self.violations),
            "failed_items": self.failed_items,
            "has_incomplete": self.has_incomplete,
            "offline_reason": self.offline_reason,
            "error": self.error,
            "boards": [b.to_dict() for b in self.boards],
        }


@dataclass
class DrcGateReport:
    """Comparison report between before/after native PCB DRC snapshots."""

    available: bool
    status: str
    passed: bool | None
    rolled_back: bool
    before: DrcSnapshot | None
    after: DrcSnapshot | None
    new_violations: list[DrcViolation] = field(default_factory=list)
    resolved_violations: list[DrcViolation] = field(default_factory=list)
    reason: str = ""
    notices: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        before_v = [v.to_dict() for v in self.before.violations] if self.before else []
        after_v = [v.to_dict() for v in self.after.violations] if self.after else []
        return {
            "available": self.available,
            "status": self.status,
            "passed": self.passed,
            "rolled_back": self.rolled_back,
            "before_count": len(before_v),
            "after_count": len(after_v),
            "new_count": len(self.new_violations),
            "resolved_count": len(self.resolved_violations),
            "before_violations": before_v,
            "after_violations": after_v,
            "new_violations": [v.to_dict() for v in self.new_violations],
            "resolved_violations": [v.to_dict() for v in self.resolved_violations],
            "before_snapshot": self.before.to_dict() if self.before else None,
            "after_snapshot": self.after.to_dict() if self.after else None,
            "reason": self.reason,
            "notices": list(self.notices),
            "verification_scope": {
                "drc": "verified" if self.passed else "not_verified",
                "connectivity": "not_verified",
                "electrical_function": "not_verified",
            },
            "scope_note": (
                "原生 DRC 门禁仅证明写回未新增 DRC 违例（相对写回前基线、"
                "隔离副本）；连通性与电气功能未经验证，不得作为投板签核。"
            ),
        }


