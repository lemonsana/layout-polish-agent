"""Single-board, read-only questions grounded in the Studio audit overlays."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from typing import Any

from layout_polish import services
from layout_polish.execution_token import canonical_hash, fingerprint_paths
from layout_polish.parser.eprj3_loader import PcbModel, load_eprj3_project


_TOPICS = {
    "丝印": "M1",
    "拐角": "M2",
    "去耦": "M3",
    "差分": "M4",
    "等长": "M4",
    "耦合": "M4",
    "回流": "M5",
    "跨缝": "M5",
    "跨分割": "M5",
    "全部": "",
}
_TOPIC = "|".join(_TOPICS)
_QUESTION = re.compile(
    rf"(?:请)?(?:帮我)?(?P<verb>只检查|只看|检查|查看|分析|诊断|查一下|看看)?(?:一下)?\s*"
    rf"(?P<kind>网络|器件|芯片|位号)?\s*(?P<name>[A-Za-z0-9_+$.#:/\-]+)"
    rf"(?:\s*的?\s*(?P<topic>{_TOPIC}))?\s*(?P<suffix>有哪些问题|有什么问题|怎么样|呢)?"
)


@dataclass(frozen=True)
class FocusQuery:
    name: str
    kind: str
    topic: str
    followup: bool = False


def parse_focus_query(message: str) -> FocusQuery | None:
    text = message.strip(" ？?。！!")
    if text.startswith("/"):
        return None
    follow = re.fullmatch(rf"(?:那|再看|只看|再查|看看)?({_TOPIC})呢", text)
    if follow:
        return FocusQuery("", "", follow[1], True)
    m = _QUESTION.fullmatch(text)
    if not m or not (m["verb"] or m["suffix"]):
        return None
    if not m["kind"] and m["name"].upper() in {"M1", "M2", "M3", "M4", "M5", "DRC", "PCB", "EDA"}:
        return None
    kind = ("net" if m["kind"] == "网络" else "component") if m["kind"] else ""
    return FocusQuery(m["name"], kind, m["topic"] or "全部")


def _resolve(pcb: PcbModel, name: str, kind: str) -> tuple[str, str]:
    refs = [c.designator for c in pcb.components.values() if c.designator]
    nets = set(pcb.nets) | {p.net_name for c in pcb.components.values() for p in c.pads}
    nets.update(t.net_name for t in pcb.tracks)
    matches = [
        (k, n)
        for k, names in (("component", refs), ("net", nets))
        if not kind or k == kind
        for n in names
        if n and n.casefold() == name.casefold()
    ]
    if not matches:
        raise ValueError(f"当前板未找到 {name}，请核对完整位号或网络名。")
    if len(matches) != 1:
        raise ValueError(f"{name} 对应多个对象，请明确器件或网络并检查重名。")
    return matches[0]


def diagnose(target: str, index: int | None, query: FocusQuery, context: Any) -> dict[str, Any]:
    project = load_eprj3_project(target)
    if index is None and len(project.pcbs) == 1:
        index = 0
    if index is None or not 0 <= index < len(project.pcbs):
        raise ValueError("请先选择一块 PCB，再查询具体对象。")
    pcb = project.pcbs[index]
    board = canonical_hash([str(pcb.pcb_path.resolve()), index, fingerprint_paths([pcb.pcb_path])])
    name, kind = query.name, query.kind
    if query.followup:
        if not isinstance(context, dict) or context.get("board") != board:
            raise ValueError("没有当前板的有效查询，请重新指定位号或网络名。")
        name, kind = str(context.get("name") or ""), str(context.get("kind") or "")
    kind, name = _resolve(pcb, name, kind)
    pads = [
        p
        for c in pcb.components.values()
        for p in c.pads
        if (c.designator if kind == "component" else p.net_name) == name
    ]
    connections = sorted(
        {
            f"{p.designator}.{p.pad_num}" + (f" · {p.net_name or 'NC'}" if kind == "component" else "")
            for p in pads
        }
    )
    nets = {p.net_name for p in pads if p.net_name} if kind == "component" else {name}
    from layout_polish.studio.geometry import _build_overlays

    snap = services._audit_single_snapshot(pcb, services._board_schematic(project, pcb))
    overlays = _build_overlays(
        pcb,
        silk_audit=snap.silk,
        angles=snap.angles,
        decouple_audit=snap.decouple,
        diff_audit=snap.diff_audit,
        ground_audit=snap.ground,
    )
    module = _TOPICS[query.topic]
    evidence = []
    for item in overlays:
        if module and item["module"] != module:
            continue
        if kind == "component" and item["module"] != "M4":
            match = name == item.get("designator") or name in item.get("related_designators", [])
        else:
            match = item.get("net") in nets or not nets.isdisjoint(item.get("related_nets", []))
        if match:
            evidence.append(item)

    label = "器件" if kind == "component" else "网络"
    lines = [f"{label} {name} · {query.topic} · {len(evidence)} 条关联标记"]
    if module in ("", "M4"):
        for pair in snap.diff_audit.pairs:
            if pair.pos_net in nets or pair.neg_net in nets:
                measurement = (
                    "未布线"
                    if pair.status == "UNROUTED"
                    else f"长度差 {pair.skew_mm:.3f} mm，阈值 {pair.skew_threshold_mm:g} mm"
                )
                lines.append(f"{pair.pos_net}/{pair.neg_net}：{measurement}。")
    if not evidence:
        lines.append("当前范围未匹配到诊断标记，不代表整板通过。")
    else:
        counts = Counter((item["module"], item["title"]) for item in evidence)
        for (category, title), count in counts.most_common(3):
            lines.append(f"{category} · {title}" + (f" × {count}" if count > 1 else ""))
    return {
        "kind": kind,
        "name": name,
        "topic": query.topic,
        "pcb_index": index,
        "connections": connections,
        "evidence": evidence,
        "summary": "\n".join(lines),
        "context": {"board": board, "kind": kind, "name": name},
    }
