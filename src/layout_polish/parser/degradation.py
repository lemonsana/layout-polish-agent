"""Unified, aggregatable parser degradation report.

Parsers record every lossy/skipped/unresolved step here instead of silently
dropping data.  Callers can merge reports across boards/sheets and expose
``to_dict()`` in audit output so conclusions that depend on missing data are
visibly qualified.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

_SEVERITY_ORDER = {"info": 0, "warning": 1, "error": 2}


@dataclass(frozen=True)
class Degradation:
    code: str
    message: str
    severity: str = "warning"
    source: str = ""
    count: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "severity": self.severity,
            "source": self.source,
            "count": self.count,
        }


@dataclass
class DegradationReport:
    items: list[Degradation] = field(default_factory=list)

    def add(
        self,
        code: str,
        message: str,
        *,
        severity: str = "warning",
        source: str = "",
        count: int = 1,
    ) -> None:
        if severity not in _SEVERITY_ORDER:
            severity = "warning"
        for idx, item in enumerate(self.items):
            if item.code == code and item.source == source and item.severity == severity:
                merged = Degradation(
                    code=item.code,
                    message=message or item.message,
                    severity=item.severity,
                    source=item.source,
                    count=item.count + max(1, int(count)),
                )
                self.items[idx] = merged
                return
        self.items.append(
            Degradation(code, message, severity, source, max(1, int(count)))
        )

    def extend(self, other: "DegradationReport | None") -> None:
        if other is None:
            return
        for item in other.items:
            self.add(
                item.code,
                item.message,
                severity=item.severity,
                source=item.source,
                count=item.count,
            )

    @property
    def degraded(self) -> bool:
        return bool(self.items)

    @property
    def has_errors(self) -> bool:
        return any(item.severity == "error" for item in self.items)

    @property
    def max_severity(self) -> str:
        if not self.items:
            return "ok"
        return max(self.items, key=lambda i: _SEVERITY_ORDER[i.severity]).severity

    def to_dict(self) -> dict[str, Any]:
        return {
            "degraded": self.degraded,
            "max_severity": self.max_severity,
            "count": sum(item.count for item in self.items),
            "items": [item.to_dict() for item in self.items],
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "DegradationReport":
        report = cls()
        if not isinstance(raw, dict):
            return report
        for item in raw.get("items") or []:
            if not isinstance(item, dict):
                continue
            report.add(
                str(item.get("code") or "UNKNOWN"),
                str(item.get("message") or ""),
                severity=str(item.get("severity") or "warning"),
                source=str(item.get("source") or ""),
                count=int(item.get("count") or 1),
            )
        return report
