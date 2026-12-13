"""Deterministic LLM context budgeting, priority filtering, and grounding guards.

Each specialist module in ``layout_polish.agent`` owns a narrow domain slice
(never sharing a giant whole-board prompt). This module provides shared,
pure-Python standard-library helpers so every LLM call:

1. Prioritizes high-signal pins, components, and nets instead of blindly
   slicing by index (e.g. preserving LQFP-64+ MCU USB/CAN pins past pin 24).
2. Enforces bounded payload sizes and batch chunking for domestic / smaller
   context-window models without silent data loss (reporting truncation counts).
3. Verifies free-text advice against deterministic context entities and emits
   a uniform machine-readable ``llm_status``.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Iterable, TypeVar

T = TypeVar("T")

LLM_STATUS_OFFLINE_RULES = "offline_rules"
LLM_STATUS_SKIPPED_UNCONFIGURED = "skipped_unconfigured"
LLM_STATUS_SUCCEEDED = "succeeded"
LLM_STATUS_SUCCEEDED_PARTIAL = "succeeded_partial"
LLM_STATUS_FALLBACK_RULES = "fallback_rules"

_HIGH_SIGNAL_PIN_RE = re.compile(
    r"(?:D[+-]|DP\d*|DM\d*|USB|CAN[HL_]?|RS?485|485[AB]|LVDS|HDMI|MIPI|ETH|"
    r"TX[PN+-]|RX[PN+-]|IN[+-]|PA1[12]\b|PB1[45]\b|OSC|XTAL|CLK|SWD|SENSE|AIN|ADC|DAC)",
    re.I,
)
_HIGH_SIGNAL_COMP_RE = re.compile(
    r"(?:STM32|GD32|CH32|ESP32|RP2040|NRF5|USB|TYPE-?C|CH34\d|CH33\d|FT232|CP210\d|"
    r"TJA10|SN65HVD|MAX485|SP3485|LM324|LM358|INA\d{3}|OPA\d{3}|DCDC|BUCK|BOOST|LDO|"
    r"MP15\d|SY80\d|MT36\d|TPS5\d|AMS1117|TLV7\d|ME62\d|ADS1\d|DAC\d|GP8\d)",
    re.I,
)
_DESIGNATOR_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])((?:R|C|U|Q|D|J|H|FB|SW|CN|TP)\d{1,4})(?![A-Za-z0-9_])")
_PACKAGE_LIKE_RE = re.compile(r"^(?:C|R)(?:0201|0402|0603|0805|1206|1210|2010|2512)$")


def is_high_signal_pin(pin_name: str, net_name: str, priority_nets: set[str] | frozenset[str] = frozenset()) -> bool:
    if net_name and net_name in priority_nets:
        return True
    return bool(_HIGH_SIGNAL_PIN_RE.search(f"{pin_name or ''} {net_name or ''}"))


def select_priority_pins(
    pin_rows: list[dict[str, Any]],
    *,
    max_pins: int = 32,
    priority_nets: set[str] | frozenset[str] = frozenset(),
) -> tuple[list[dict[str, Any]], int]:
    """Select up to ``max_pins`` pin rows, preserving high-signal pins first.

    Avoids blind ``pin_rows[:24]`` slicing that drops high-numbered MCU pins
    (e.g. STM32F405 LQFP-64 USB PA11/PA12 at pins 44/45). Preserves original
    pin ordering among the selected rows.
    """
    if len(pin_rows) <= max_pins:
        return list(pin_rows), 0

    def _tier(row: dict[str, Any]) -> int:
        name = str(row.get("name") or "")
        net = str(row.get("net") or "")
        if is_high_signal_pin(name, net, priority_nets):
            return 3
        if net and not net.startswith(("$", "N$")):
            return 2
        return 1

    indexed = list(enumerate(pin_rows))
    ranked = sorted(indexed, key=lambda item: (-_tier(item[1]), item[0]))
    chosen_indices = sorted(idx for idx, _ in ranked[:max_pins])
    return [pin_rows[i] for i in chosen_indices], len(pin_rows) - max_pins


def budget_list(
    items: list[T],
    *,
    max_items: int,
    score_fn: Callable[[T], int] | None = None,
) -> tuple[list[T], int]:
    """Deterministically cap a list to ``max_items`` using optional priority score."""
    if len(items) <= max_items:
        return list(items), 0
    if score_fn is None:
        return list(items[:max_items]), len(items) - max_items
    indexed = list(enumerate(items))
    ranked = sorted(indexed, key=lambda pair: (-int(score_fn(pair[1])), pair[0]))
    chosen = sorted(idx for idx, _ in ranked[:max_items])
    return [items[i] for i in chosen], len(items) - max_items


def score_component_text(model: str, description: str, block: str = "") -> int:
    blob = f"{model} {description} {block}"
    return 2 if _HIGH_SIGNAL_COMP_RE.search(blob) else 1


def budget_nets(
    nets: Iterable[str],
    *,
    priority_nets: Iterable[str] = (),
    max_nets: int = 160,
) -> tuple[list[str], int]:
    """Bound ``pcb_nets`` while retaining all referenced/high-signal nets first."""
    all_nets = sorted({n for n in nets if n})
    if len(all_nets) <= max_nets:
        return all_nets, 0
    prio = {n for n in priority_nets if n}

    def _net_score(net: str) -> int:
        if net in prio:
            return 3
        if _HIGH_SIGNAL_PIN_RE.search(net):
            return 2
        if not net.startswith(("$", "N$")):
            return 1
        return 0

    return budget_list(all_nets, max_items=max_nets, score_fn=_net_score)


def chunk_headers(
    headers: list[T],
    *,
    pin_count_fn: Callable[[T], int],
    max_headers_per_batch: int = 6,
    max_pins_per_batch: int = 48,
) -> list[list[T]]:
    """Split header plans into bounded batches so multi-header boards stay in budget."""
    if not headers:
        return []
    batches: list[list[T]] = []
    cur: list[T] = []
    cur_pins = 0
    for h in headers:
        pins = max(1, int(pin_count_fn(h)))
        if cur and (len(cur) >= max_headers_per_batch or cur_pins + pins > max_pins_per_batch):
            batches.append(cur)
            cur = []
            cur_pins = 0
        cur.append(h)
        cur_pins += pins
    if cur:
        batches.append(cur)
    return batches


def serialize_with_char_budget(payload: Any, *, max_chars: int = 16000) -> tuple[str, bool]:
    """Serialize JSON context cleanly; if still above ``max_chars``, truncate deterministically."""
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(raw) <= max_chars:
        return raw, False
    return raw[: max_chars - 32] + "...[truncated_by_budget]", True


def verify_advice_grounding(
    advice_text: str,
    *,
    context: Any,
    deterministic_steps: list[str],
    extra_allowed_designators: Iterable[str] = (),
) -> tuple[bool, list[str]]:
    """Detect fabricated component designators in free-text LLM remediation advice.

    Any standard component designator token (e.g. ``U99``, ``C42``, ``R17``)
    appearing in ``advice_text`` must already appear in the deterministic
    context, deterministic steps, or known board designators (standard imperial
    package tokens like ``C0603``/``R0402`` are ignored).
    """
    allowed_blob = (
        json.dumps(context, ensure_ascii=False)
        + "\n"
        + "\n".join(deterministic_steps)
        + "\n"
        + " ".join(str(d) for d in extra_allowed_designators if d)
    )
    allowed_tokens = {m.group(1).upper() for m in _DESIGNATOR_TOKEN_RE.finditer(allowed_blob)}
    allowed_tokens.update(str(d).strip().upper() for d in extra_allowed_designators if d)
    invented: list[str] = []
    seen: set[str] = set()
    for m in _DESIGNATOR_TOKEN_RE.finditer(advice_text or ""):
        tok = m.group(1).upper()
        if tok in seen or _PACKAGE_LIKE_RE.match(tok):
            continue
        seen.add(tok)
        if tok not in allowed_tokens:
            invented.append(tok)
    return (len(invented) == 0), sorted(invented)


def gate_cross_module_advice_relations(
    proposals: Any,
    *,
    board_context: dict[str, Any] | None = None,
    known_finding_ids: Iterable[str] = (),
    known_designators: Iterable[str] = (),
    known_nets: Iterable[str] = (),
    known_via_ids: Iterable[str] = (),
    known_evidence_ids: Iterable[str] = (),
    deterministic_relations: Iterable[Any] = (),
) -> dict[str, Any]:
    """Ground and cap LLM-proposed cross-module relations against deterministic entities."""
    from layout_polish.checkers.evidence_correlation import gate_llm_cross_module_relations

    fids = {str(x) for x in known_finding_ids if x}
    des = {str(x) for x in known_designators if x}
    nets = {str(x) for x in known_nets if x}
    vias = {str(x) for x in known_via_ids if x}
    evs = {str(x) for x in known_evidence_ids if x}
    if isinstance(board_context, dict):
        cm = board_context.get("cross_module") if isinstance(board_context.get("cross_module"), dict) else {}
        for rel in cm.get("evidence_relations") or ():
            if not isinstance(rel, dict):
                continue
            fids.update(str(x) for x in rel.get("finding_ids") or () if x)
            des.update(str(x) for x in rel.get("related_designators") or () if x)
            nets.update(str(x) for x in rel.get("related_nets") or () if x)
            vias.update(str(x) for x in rel.get("via_ids") or () if x)
            evs.update(str(x) for x in rel.get("evidence_ids") or () if x)
        for fd in board_context.get("findings") or ():
            if isinstance(fd, dict) and fd.get("finding_id"):
                fids.add(str(fd["finding_id"]))
                for tid in fd.get("target_ids") or ():
                    if tid:
                        des.add(str(tid))
                        nets.add(str(tid))
        blob = json.dumps(board_context, ensure_ascii=False)
        for m in _DESIGNATOR_TOKEN_RE.finditer(blob):
            tok = m.group(1).upper()
            if not _PACKAGE_LIKE_RE.match(tok):
                des.add(tok)
        for d in board_context.get("M4_diff_pairs") or ():
            if isinstance(d, dict):
                for k in ("pos_net", "neg_net"):
                    if d.get(k):
                        nets.add(str(d[k]))
        for sc in (board_context.get("M5_ground_system") or {}).get("split_crossings") or ():
            if isinstance(sc, dict) and sc.get("net"):
                nets.add(str(sc["net"]))
        for iss in (board_context.get("M3_decoupling_audit") or {}).get("samples") or ():
            if isinstance(iss, dict) and iss.get("net"):
                nets.add(str(iss["net"]))
            if isinstance(iss, dict) and iss.get("nearest_gnd_via_id"):
                vias.add(str(iss["nearest_gnd_via_id"]))
    return gate_llm_cross_module_relations(
        proposals,
        known_finding_ids=fids,
        known_designators=des,
        known_nets=nets,
        known_via_ids=vias,
        known_evidence_ids=evs,
        deterministic_relations=deterministic_relations,
    )
