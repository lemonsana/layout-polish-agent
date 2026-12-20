"""Evidence Q&A for one Finding (Studio right sidebar, stage 5).

The sidebar answers three questions about a clicked finding -- why it
was reported, why it is fixed this way, and what happens if it is not
fixed -- from an *evidence packet* assembled deterministically from the
finding itself, the rule registry, and (when the caller already holds
one) the selective-repair before/after record for that finding.

Honesty contract:

- No model configured -> structured evidence display only.  The text
  is assembled from packet fields verbatim; nothing is inferred.
- Model configured -> the model may only restate the packet.  Every
  claim must cite a packet citation (``[E1]`` ...) and the rule id;
  an answer whose citations do not resolve against the packet is
  rejected wholesale and replaced by an explicit "不知道" plus the
  structured evidence.  A model that cannot cite must say so.
- REVIEW / UNKNOWN verdicts are never upgraded to confirmed problems,
  and unverified items (pour rebuild, DRC scope, missing before/after)
  are listed as unverified, never smoothed over.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable

from layout_polish.checkers.rule_registry import get_rule_spec

QUESTION_KINDS: dict[str, str] = {
    "why_reported": "为什么报这个问题？",
    "why_fix": "为什么这么修？",
    "if_not_fixed": "不修会怎样？",
    # Free-form follow-up typed in the sidebar chat box.  Same packet,
    # same citation gate; without a model it degrades explicitly.
    "followup": "追问",
}

_MAX_QUESTION_CHARS = 500
_MAX_HISTORY_TURNS = 12
_MAX_HISTORY_CHARS = 6000

_CITATION_RE = re.compile(r"\[(E\d+)\]")
_MAX_VALUE_CHARS = 1200


def _clip(value: Any) -> Any:
    """Bound one evidence value so a packet stays prompt-sized."""
    if isinstance(value, str):
        return value[:_MAX_VALUE_CHARS]
    if isinstance(value, dict):
        return {str(k): _clip(v) for k, v in list(value.items())[:24]}
    if isinstance(value, (list, tuple)):
        return [_clip(v) for v in list(value)[:24]]
    return value


def _unverified_items(finding: dict[str, Any],
                      repair_context: dict[str, Any] | None) -> list[str]:
    items: list[str] = [str(x) for x in (finding.get("limitations") or []) if x]
    verdict = str(finding.get("verdict") or "")
    if verdict == "REVIEW":
        items.append("裁决为 REVIEW（风险/建议）：不是已确认问题，需人工判断")
    elif verdict == "UNKNOWN":
        items.append("裁决为 UNKNOWN（信息不足）：不可判定，不得当作违规")
    if finding.get("requires_human_review"):
        items.append("该 finding 标记 requires_human_review，需人工复核")
    fix_command = finding.get("fix_command")
    if finding.get("fixable") and fix_command in ("gnd-vias", "stitching-vias"):
        items.append("补孔后须重建铺铜并复检；DRC 通过不等于电气安全，"
                     "回流改善未经电气验证")
    if not finding.get("fixable"):
        reason = str(finding.get("unfixable_reason") or "无自动修复器")
        items.append(f"无自动修复路径：{reason}")
    if repair_context is None:
        items.append("未提供修复 before/after 记录：修复效果未验证")
    else:
        record = repair_context.get("record")
        if isinstance(record, dict):
            repair_context = record
        status = str(repair_context.get("status") or "")
        if status and "UNVERIFIED" in status:
            items.append(f"修复状态 {status}：已应用但未验证")
        scope = repair_context.get("verification_scope")
        if isinstance(scope, dict):
            for key, val in scope.items():
                if str(val) == "not_verified":
                    items.append(f"验证范围 {key}=not_verified")
    # Stable de-duplication, order preserved.
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def build_evidence_packet(
    finding: dict[str, Any],
    *,
    repair_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble the citable evidence packet for one finding dict."""
    module = str(finding.get("module") or "")
    rule = str(finding.get("rule") or "")
    spec = get_rule_spec(module, rule)
    rule_dict = spec.to_dict() if spec is not None else None
    unverified = _unverified_items(finding, repair_context)

    citations: list[dict[str, Any]] = []

    def cite(kind: str, label: str, value: Any) -> str:
        cid = f"E{len(citations) + 1}"
        citations.append({"id": cid, "kind": kind, "label": label,
                          "value": _clip(value)})
        return cid

    cite("finding", "finding 标题/详情/裁决", {
        "finding_id": finding.get("finding_id"),
        "module": module, "rule": rule,
        "title": finding.get("title"), "detail": finding.get("detail"),
        "severity": finding.get("severity"),
        "alert_class": finding.get("alert_class"),
        "verdict": finding.get("verdict"),
        "confidence": finding.get("confidence"),
        "fixable": finding.get("fixable"),
        "fix_command": finding.get("fix_command"),
        "unfixable_reason": finding.get("unfixable_reason"),
    })
    cite("evidence", "检查器证据", finding.get("evidence") or {})
    cite("location", "位置/对象", {
        "target_ids": finding.get("target_ids") or [],
        "location": finding.get("location") or {},
        "before_state": finding.get("before_state") or {},
    })
    if rule_dict is not None:
        cite("rule", f"规则 {module}:{rule} 依据", {
            "description": rule_dict["description"],
            "engineering_basis": rule_dict["engineering_basis"],
            "applicability": rule_dict["applicability"],
            "required_inputs": rule_dict["required_inputs"],
            "constraints": rule_dict["constraints"],
            "evidence": rule_dict["evidence"],
            "confidence": rule_dict["confidence"],
            "parameter_source": rule_dict["parameter_source"],
            "suggested_action": rule_dict["suggested_action"],
            "auto_fix_allowed": rule_dict["auto_fix_allowed"],
        })
    cite("unverified", "限制与未验证项", {
        "limitations": finding.get("limitations") or [],
        "unverified": unverified,
    })
    if repair_context is not None:
        cite("before_after", "修复 before/after 记录", repair_context)

    return {
        "schema": "layout-polish-evidence-packet-v1",
        "finding_id": finding.get("finding_id"),
        "module": module,
        "rule": rule,
        "rule_registered": rule_dict is not None,
        "rule_spec": rule_dict,
        "verdict": finding.get("verdict"),
        "alert_class": finding.get("alert_class"),
        "confidence": finding.get("confidence") or {},
        "fixable": bool(finding.get("fixable")),
        "fix_command": finding.get("fix_command"),
        "before_after": _clip(repair_context) if repair_context else None,
        "unverified": unverified,
        "citations": citations,
    }


def _fmt(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def structured_answer(packet: dict[str, Any], question_kind: str) -> str:
    """Deterministic evidence display (no model, no inference)."""
    by_kind = {c["kind"]: c for c in packet["citations"]}
    f = by_kind["finding"]["value"]
    lines: list[str] = []
    if question_kind == "why_reported":
        lines.append(
            f"[{by_kind['finding']['id']}] {f.get('title') or ''}："
            f"{f.get('detail') or ''}（裁决 {f.get('verdict')}，"
            f"告警类 {f.get('alert_class')}，证据等级 "
            f"{(f.get('confidence') or {}).get('level', '未标注')}）")
        lines.append(f"[{by_kind['evidence']['id']}] 检查器证据："
                     f"{_fmt(by_kind['evidence']['value'])}")
        lines.append(f"[{by_kind['location']['id']}] 对象/位置："
                     f"{_fmt(by_kind['location']['value'])}")
        if "rule" in by_kind:
            r = by_kind["rule"]["value"]
            lines.append(
                f"[{by_kind['rule']['id']}] 规则 {packet['module']}:"
                f"{packet['rule']}：{r.get('description')}；依据："
                f"{r.get('engineering_basis')}；约束：{r.get('constraints')}"
                f"（参数来源 {r.get('parameter_source')}）")
        else:
            lines.append(f"规则 {packet['module']}:{packet['rule']} "
                         "不在规则注册表中，无注册依据可引用。")
    elif question_kind == "why_fix":
        if packet["fixable"]:
            lines.append(
                f"[{by_kind['finding']['id']}] 该 finding 可修复，修复器为 "
                f"{packet['fix_command']}；仅选中项会被修复，未授权对象不改动。")
        else:
            lines.append(
                f"[{by_kind['finding']['id']}] 该 finding 无自动修复路径"
                f"（{f.get('unfixable_reason') or '仅建议'}），只能人工处理。")
        if "rule" in by_kind:
            r = by_kind["rule"]["value"]
            lines.append(
                f"[{by_kind['rule']['id']}] 规则 {packet['module']}:"
                f"{packet['rule']} 建议动作：{r.get('suggested_action')}；"
                f"自动修复许可 auto_fix_allowed={r.get('auto_fix_allowed')}。")
        if "before_after" in by_kind:
            lines.append(f"[{by_kind['before_after']['id']}] 已有修复记录："
                         f"{_fmt(by_kind['before_after']['value'])}")
        else:
            lines.append("尚无修复 before/after 记录：修复效果未验证，"
                         "预演后才有可引用记录。")
    else:  # if_not_fixed
        verdict = str(packet.get("verdict") or "")
        if verdict == "FAIL":
            lines.append(
                f"[{by_kind['finding']['id']}] 裁决 FAIL（已确认问题）："
                "不修则该问题保留在板上；具体电气后果未经仿真/实测验证，"
                "证据包不支持更强的结论。")
        elif verdict == "REVIEW":
            lines.append(
                f"[{by_kind['finding']['id']}] 裁决 REVIEW（风险/建议，"
                "非已确认问题）：不修意味着接受该风险提示，需人工判断"
                "是否与设计意图一致。")
        elif verdict == "UNKNOWN":
            lines.append(
                f"[{by_kind['finding']['id']}] 裁决 UNKNOWN（信息不足）："
                "证据不足以判定后果，先补齐输入再决定。")
        else:
            lines.append(f"[{by_kind['finding']['id']}] 裁决 {verdict or '未标注'}，"
                         "证据包未给出不修后果的确定结论。")
        if "rule" in by_kind:
            r = by_kind["rule"]["value"]
            lines.append(
                f"[{by_kind['rule']['id']}] 规则 {packet['module']}:"
                f"{packet['rule']} 依据：{r.get('engineering_basis')}；"
                f"建议动作：{r.get('suggested_action')}。")
    if packet["unverified"]:
        lines.append(f"[{by_kind['unverified']['id']}] 未验证/限制："
                     + "；".join(packet["unverified"]))
    return "\n".join(lines)


def validate_citations(answer: str, packet: dict[str, Any]) -> dict[str, Any]:
    """Check a model answer cites only real packet evidence + rule id."""
    valid_ids = {c["id"] for c in packet["citations"]}
    cited = _CITATION_RE.findall(answer or "")
    invalid = sorted({c for c in cited if c not in valid_ids})
    rule = str(packet.get("rule") or "")
    has_rule = bool(rule) and rule in (answer or "")
    says_unknown = "不知道" in (answer or "")
    ok = bool(cited) and not invalid and (has_rule or not packet["rule_registered"])
    return {"ok": ok, "cited": sorted(set(cited)), "invalid": invalid,
            "has_rule_id": has_rule, "says_unknown": says_unknown}


_SYSTEM_PROMPT = (
    "你是 LayoutPolish 的证据问答助手。只能依据用户给出的证据包回答，"
    "禁止使用证据包之外的知识，禁止推测电气后果。"
    "每个论断必须引用证据包引用编号（如 [E1]），并写明规则 ID。"
    "REVIEW/UNKNOWN 不得说成已确认问题；未验证项必须明示。"
    "证据包不足以回答时，只回复：不知道（证据包未包含该信息）。"
)


def _clean_history(history: Any) -> list[dict[str, str]]:
    """Bound client-supplied chat history (context only, never evidence)."""
    if not isinstance(history, list):
        return []
    out: list[dict[str, str]] = []
    total = 0
    for turn in history[-_MAX_HISTORY_TURNS:]:
        if not isinstance(turn, dict):
            continue
        role = str(turn.get("role") or "")
        content = str(turn.get("content") or "").strip()
        if role not in ("user", "assistant") or not content:
            continue
        content = content[:1000]
        total += len(content)
        if total > _MAX_HISTORY_CHARS:
            break
        out.append({"role": role, "content": content})
    return out


def answer_evidence_question(
    finding: dict[str, Any],
    question_kind: str,
    *,
    endpoint: Any = None,
    repair_context: dict[str, Any] | None = None,
    call_fn: Callable[..., dict[str, Any]] | None = None,
    user_question: str | None = None,
    history: Any = None,
) -> dict[str, Any]:
    """Answer one of the three sidebar questions about a finding.

    ``endpoint=None`` (no model configured / rules mode / egress not
    confirmed) degrades to structured evidence display.  With an
    endpoint, the answer is citation-validated; a failing answer is
    rejected, never shown as-is.
    """
    if question_kind not in QUESTION_KINDS:
        raise ValueError(
            f"未知问题类型：{question_kind}（可选 {'/'.join(QUESTION_KINDS)}）")
    question_text = QUESTION_KINDS[question_kind]
    if question_kind == "followup":
        question_text = str(user_question or "").strip()[:_MAX_QUESTION_CHARS]
        if not question_text:
            raise ValueError("追问内容不能为空")
    packet = build_evidence_packet(finding, repair_context=repair_context)
    # Follow-up has no deterministic template; the structured fallback
    # is the why-reported evidence display, labelled as such.
    structured = structured_answer(
        packet, "why_reported" if question_kind == "followup" else question_kind)
    base: dict[str, Any] = {
        "ok": True,
        "question_kind": question_kind,
        "question": question_text,
        "packet": packet,
        "structured_answer": structured,
    }
    if endpoint is None:
        if question_kind == "followup":
            return {**base, "mode": "structured",
                    "answer": "不知道（未配置/未选用模型，追问无法生成推断性"
                              "回答；以下为该 finding 的结构化证据）。\n"
                              + structured,
                    "model": None, "citation_check": None,
                    "notice": "未配置/未选用模型：追问已降级为结构化证据展示，"
                              "未虚构回答。配置模型后可继续追问。"}
        return {**base, "mode": "structured", "answer": structured,
                "model": None, "citation_check": None,
                "notice": "未配置/未选用模型：结构化证据展示，未生成推断性回答。"}
    if call_fn is None:
        from layout_polish.agent.llm_client import call_chat_completion
        call_fn = call_chat_completion
    history_text = ""
    turns = _clean_history(history)
    if turns:
        history_text = "此前对话（仅作上下文，不是证据，不得引用为依据）：\n" + "\n".join(
            f"{'用户' if t['role'] == 'user' else '助手'}：{t['content']}"
            for t in turns) + "\n"
    user_prompt = (
        f"问题：{question_text}\n"
        f"规则 ID：{packet['module']}:{packet['rule']}\n"
        + history_text
        + "证据包（引用编号见 citations[].id）：\n"
        + json.dumps(packet, ensure_ascii=False)
    )
    try:
        res = call_fn(endpoint, _SYSTEM_PROMPT, user_prompt,
                      temperature=0.0, timeout=35)
    except Exception as exc:  # network/key/egress: degrade, never fabricate
        from layout_polish.agent.llm_client import redact_secrets
        return {**base, "mode": "structured_fallback", "answer": structured,
                "model": getattr(endpoint, "model", None),
                "citation_check": None,
                "notice": f"模型调用失败，已降级结构化证据展示："
                          f"{redact_secrets(str(exc))}"}
    answer = str(res.get("content") or "").strip()
    check = validate_citations(answer, packet)
    if check["says_unknown"] and not check["invalid"]:
        return {**base, "mode": "model_unknown",
                "answer": "不知道（证据包未包含足够信息回答该问题）。",
                "model": res.get("model"), "citation_check": check,
                "notice": "模型表示证据不足，未生成推断性回答。"}
    if not check["ok"]:
        return {**base, "mode": "citation_rejected",
                "answer": "不知道（模型回答未通过引用校验："
                          f"引用 {check['cited'] or '无'}，"
                          f"无效引用 {check['invalid'] or '无'}，"
                          f"规则 ID {'已引用' if check['has_rule_id'] else '缺失'}；"
                          "已拒绝展示该回答，以下为结构化证据）。\n" + structured,
                "model": res.get("model"), "citation_check": check,
                "notice": "模型回答引用校验失败，已拒绝并降级结构化证据。"}
    return {**base, "mode": "model", "answer": answer,
            "model": res.get("model"), "citation_check": check,
            "notice": "回答已通过引用校验（引用均可回溯到证据包）。"}
