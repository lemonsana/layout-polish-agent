"""M4: Differential pair recognizer (naming rules + `.esch2` / LLM semantics) & length-skew auditor."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from layout_polish.parser.eprj3_loader import PcbModel

if TYPE_CHECKING:
    from layout_polish.agent.llm_client import ModelEndpoint
    from layout_polish.agent.semantic import DiffPairSemanticResult, ExcludedAnalogPair
    from layout_polish.parser.esch2_loader import SchematicModel

MIL_TO_MM = 0.0254

DIFF_PATTERNS: list[tuple[str, re.Pattern[str], re.Pattern[str]]] = [
    ("USB", re.compile(r"^(.*?(?:USB|D|DP|UD))(?:\+|_P|P)$", re.I), re.compile(r"^(.*?(?:USB|D|DM|UD))(?:-|(?<=D)M|_N|N)$", re.I)),
    ("CAN", re.compile(r"^(.*?CAN.*?)H$", re.I), re.compile(r"^(.*?CAN.*?)L$", re.I)),
    ("RS485", re.compile(r"^(.*?485.*?)A$", re.I), re.compile(r"^(.*?485.*?)B$", re.I)),
    ("GENERIC_PN", re.compile(r"^(.+?)(?:_P|_DP|\+)$", re.I), re.compile(r"^(.+?)(?:_N|_DM|-)$", re.I)),
]


@dataclass
class DiffPairReport:
    protocol: str
    pos_net: str
    neg_net: str
    pos_length_mm: float
    neg_length_mm: float
    skew_mm: float
    status: str  # "OK" | "WARN" | "UNROUTED"
    source: str = "rules"
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "protocol": self.protocol,
            "pos_net": self.pos_net,
            "neg_net": self.neg_net,
            "pos_length_mm": round(self.pos_length_mm, 3),
            "neg_length_mm": round(self.neg_length_mm, 3),
            "skew_mm": round(self.skew_mm, 3),
            "status": self.status,
            "source": self.source,
        }
        if self.reason:
            out["reason"] = self.reason
        return out


@dataclass
class DiffPairAuditResult:
    pairs: list[DiffPairReport] = field(default_factory=list)
    excluded_analog_pairs: list[ExcludedAnalogPair] = field(default_factory=list)
    semantic_source: str = "rules"
    notices: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "semantic_source": self.semantic_source,
            "pair_count": len(self.pairs),
            "implicit_pair_count": sum(1 for p in self.pairs if p.source != "rules"),
            "warn_count": sum(1 for p in self.pairs if p.status == "WARN"),
            "excluded_analog_count": len(self.excluded_analog_pairs),
            "pairs": [p.to_dict() for p in self.pairs],
            "excluded_analog_pairs": [e.to_dict() for e in self.excluded_analog_pairs],
            "notices": self.notices,
        }


def _find_diff_pairs_by_rules(nets: list[str]) -> list[tuple[str, str, str]]:
    net_set = set(nets)
    pairs: list[tuple[str, str, str]] = []
    used: set[str] = set()

    # Exact high-confidence suffix pairs first
    suffix_rules = [
        ("USB", "D+", "D-"),
        ("USB", "DP", "DM"),
        ("USB", "_DP", "_DM"),
        ("CAN", "CANH", "CANL"),
        ("CAN", "CAN_H", "CAN_L"),
        ("RS485", "485_A", "485_B"),
        ("RS485", "RS485_A", "RS485_B"),
        ("HIGH_SPEED", "_P", "_N"),
        ("HIGH_SPEED", "+", "-"),
    ]

    for proto, pos_suf, neg_suf in suffix_rules:
        for n in sorted(nets):
            if n in used:
                continue
            upper = n.upper()
            if upper.endswith(pos_suf):
                prefix = n[: len(n) - len(pos_suf)]
                # Avoid matching "+3V3" or "+5V"
                if pos_suf == "+" and not prefix:
                    continue
                cand = prefix + neg_suf
                for target in net_set:
                    if target != n and target not in used and target.upper() == cand.upper():
                        pairs.append((proto, n, target))
                        used.add(n)
                        used.add(target)
                        break

    # Numbered DPx / DMx (e.g., DP1/DM1, DP2/DM2)
    for n in sorted(nets):
        if n in used:
            continue
        m = re.match(r"^(.*?)DP(\d+)$", n, re.I)
        if m:
            cand = f"{m.group(1)}DM{m.group(2)}"
            for target in net_set:
                if target not in used and target.upper() == cand.upper():
                    pairs.append(("USB", n, target))
                    used.add(n)
                    used.add(target)
                    break

    return pairs


def audit_diff_pairs(
    pcb: PcbModel,
    *,
    schematic: SchematicModel | None = None,
    extra_pairs: list[tuple[str, str, str]] | None = None,
    semantic_result: DiffPairSemanticResult | None = None,
    warn_skew_mm: float = 2.0,
    endpoint: ModelEndpoint | None = None,
    timeout: int = 35,
) -> DiffPairAuditResult:
    """Audit explicit & implicit differential pairs for physical length skew, excluding op-amp false positives."""
    net_lengths_mil: dict[str, float] = {}
    for seg in pcb.tracks:
        if seg.net_name:
            net_lengths_mil[seg.net_name] = net_lengths_mil.get(seg.net_name, 0.0) + seg.length

    rule_pairs = _find_diff_pairs_by_rules(pcb.nets)

    sem = semantic_result
    if sem is None and schematic is not None:
        from layout_polish.agent.semantic import infer_semantic_diff_pairs

        sem = infer_semantic_diff_pairs(pcb, schematic, rule_pairs, endpoint=endpoint, timeout=timeout)

    excluded_keys = {frozenset((e.pos_net, e.neg_net)) for e in (sem.excluded_analog_pairs if sem else [])}

    # Build final deduplicated candidate list: (protocol, pos_net, neg_net, source, reason)
    final_entries: list[tuple[str, str, str, str, str]] = []
    seen_keys: set[frozenset[str]] = set()

    for proto, p, n in rule_pairs:
        key = frozenset((p, n))
        if key in excluded_keys or key in seen_keys:
            continue
        seen_keys.add(key)
        final_entries.append((proto, p, n, "rules", ""))

    if sem is not None:
        for sp in sem.implicit_pairs:
            key = frozenset((sp.pos_net, sp.neg_net))
            if key in excluded_keys or key in seen_keys:
                continue
            seen_keys.add(key)
            final_entries.append((sp.protocol, sp.pos_net, sp.neg_net, sp.source, sp.reason))

    for proto, p, n in (extra_pairs or []):
        key = frozenset((p, n))
        if key not in seen_keys:
            seen_keys.add(key)
            final_entries.append((proto, p, n, "manual", "用户显式指定差分对"))

    reports: list[DiffPairReport] = []
    for proto, pos_net, neg_net, source, reason in final_entries:
        lp = net_lengths_mil.get(pos_net, 0.0) * MIL_TO_MM
        ln = net_lengths_mil.get(neg_net, 0.0) * MIL_TO_MM
        skew = abs(lp - ln)
        if lp == 0.0 or ln == 0.0:
            status = "UNROUTED"
        elif skew > warn_skew_mm:
            status = "WARN"
        else:
            status = "OK"
        reports.append(
            DiffPairReport(
                protocol=proto,
                pos_net=pos_net,
                neg_net=neg_net,
                pos_length_mm=lp,
                neg_length_mm=ln,
                skew_mm=skew,
                status=status,
                source=source,
                reason=reason,
            )
        )

    return DiffPairAuditResult(
        pairs=reports,
        excluded_analog_pairs=list(sem.excluded_analog_pairs) if sem else [],
        semantic_source=sem.source if sem else "rules",
        notices=list(sem.notices) if sem else [],
    )


def check_diff_pairs(
    pcb: PcbModel,
    extra_pairs: list[tuple[str, str, str]] | None = None,
    warn_skew_mm: float = 2.0,
    *,
    schematic: SchematicModel | None = None,
    semantic_result: DiffPairSemanticResult | None = None,
    endpoint: ModelEndpoint | None = None,
    timeout: int = 35,
) -> list[DiffPairReport]:
    """Audit detected differential pairs for physical length skew (returns list of `DiffPairReport`)."""
    return audit_diff_pairs(
        pcb,
        schematic=schematic,
        extra_pairs=extra_pairs,
        semantic_result=semantic_result,
        warn_skew_mm=warn_skew_mm,
        endpoint=endpoint,
        timeout=timeout,
    ).pairs
