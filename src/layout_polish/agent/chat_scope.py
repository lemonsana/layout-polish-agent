"""Local, single-board write boundaries for natural-language chat."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from layout_polish.parser.eprj3_loader import PcbModel


_REF = r"[A-Za-z]+[0-9]+[A-Za-z]?"
_REFS = rf"{_REF}(?:[、,，和及\s]+{_REF})*"
_ACTION = r"(?:修改|重排|调整|优化|美化|整理|改|动|处理)"
_SILK = r"(?:位号丝印|丝印位号|丝印|位号)"
_PROTECT = re.compile(
    r"(?:也|并|同时)?(?:不要|不允许|禁止|不|别|不得)(?:再|自动)?"
    r"(?:修改|改动|调整|动|改|补打|补|新增|加|做|移动)?(?:任何|已有|原有)?"
    r"(?:走线|布线|铜线|地过孔|过孔|倒角|标脚|铺铜|器件|锁定器件|锁定位号|锁定的器件|元件)"
)
_CLARIFY = "未生成预演。请明确限定范围，例如「只改 R1、C1 的丝印，不动走线」。"


@dataclass(frozen=True)
class ChatScope:
    command: str | None
    targets: tuple[str, ...] = ()
    reason: str = ""
    review: bool = False


def parse_chat_scope(message: str) -> ChatScope | None:
    """None leaves ordinary chat and explicit slash commands on the existing router."""
    if message.startswith("/"):
        return None
    text = re.sub(r"^(?:请|麻烦)?(?:帮我|给我)?", "", message.strip()).strip(" 。！!")
    review = re.search(r"[，,。;； ]+(?:其他|其它|其余)(?:问题|项)?只给建议$", text)
    if review:
        text = text[:review.start()]
    if re.search(r"(?:只|仅)(?:做)?(?:检查|读|体检|审查|扫描|看|给建议)|(?:不要|禁止|不许|不得|不)(?:修改工程|写回|改板|写盘)", text):
        return ChatScope("audit")
    if not re.search(r"丝印|位号|走线|过孔|地孔|倒角|布线|标脚|铺铜|铜线", text):
        return None
    if not (review or re.search(r"只|仅|不要|不动|不改|不得|禁止|别|不允许|保持|排除|跳过|除了|不许|不做|不加|不补|不重排", text)
            or (re.search(_REF, text) and re.search(_SILK, text) and re.search(_ACTION, text))):
        return None

    # Parse whole clauses, never drop an unrecognized qualifier or widen a range.
    audit = re.match(r"^先(?:检查|体检|审查)(?:一下)?(?:这块板|当前板|PCB)?[，,。;； ]+", text, re.I)
    if audit:
        text = text[audit.end():]
    clauses = re.split(r"[，,。;；、\s]+(?=(?:也|并|同时)?(?:不|别|禁止|只|仅|允许))", text)
    positive = [part for part in clauses if not _PROTECT.fullmatch(part)]
    if len(positive) != 1:
        return ChatScope(None, reason=_CLARIFY)
    clause = re.sub(r"^(?:只允许|仅允许|只|仅|允许)?(?:自动)?", "", positive[0].strip()).strip()
    match = re.fullmatch(
        rf"{_ACTION}\s*(?:(?P<refs>{_REFS})\s*的?\s*)?{_SILK}", clause)
    if not match:
        return ChatScope(None, reason=_CLARIFY)
    refs = re.findall(_REF, match.group("refs") or "")
    return ChatScope("silkscreen", tuple(sorted({s.upper() for s in refs})), review=bool(audit or review))


def resolve_silk_targets(pcb: PcbModel, requested: tuple[str, ...]) -> list[str]:
    available: dict[str, str] = {}
    seen = set()
    for comp in pcb.components.values():
        silk = comp.silkscreen
        key = comp.designator.upper()
        if key in seen:
            available.pop(key, None)
        elif key and not comp.locked and silk and silk.visible and not silk.locked:
            available[key] = silk.designator
        seen.add(key)
    if not requested:
        if not available:
            raise ValueError("当前板没有可移动的位号丝印。未生成预演。")
        return sorted(available.values())
    invalid = [name for name in requested if name not in available]
    if invalid:
        raise ValueError(f"位号不存在、重复、隐藏或已锁定：{'、'.join(invalid)}。未生成预演。")
    return sorted(available[name] for name in requested)


def silk_scope_preview(result: dict[str, Any], allowed: list[str]) -> dict[str, Any]:
    boards = result.get("boards") or []
    if len(boards) != 1:
        raise ValueError("限定丝印操作必须只选择一块 PCB。")
    ops = boards[0].get("canvas_ops") or {}
    attrs = ops.get("modify_attributes") or []
    changed = sorted({row["designator"] for row in attrs})
    if (ops.get("command") != "silkscreen" or ops.get("total_ops") != len(attrs)
            or not set(changed).issubset(allowed) or ops.get("rebuild_pours")
            or any(ops.get(key) for key in ("modify_lines", "create_lines", "create_vias", "create_strings"))):
        raise ValueError("预演含超出授权范围的操作，已停止。")
    return {"allowed": allowed, "changed": changed,
            "protected": ["走线", "过孔", "铺铜", "器件位置", "锁定器件及丝印", "新增标脚"]}
