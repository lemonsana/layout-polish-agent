"""Deterministic next-step recommender and targeted remediation advice generator.

Follows ADR-001 strictly:
- Every priority, count, option choice, and auto-fix command mapping is derived
  deterministically from real engine audit output (zero fabricated metrics).
- Optional LLM enrichment (e.g., DeepSeek) only turns those verified issues into
  concise pin-by-pin / net-by-net PCB engineering remediation steps.
"""

from __future__ import annotations

import json
from typing import Any

from layout_polish.agent.context_budget import (
    LLM_STATUS_FALLBACK_RULES,
    LLM_STATUS_OFFLINE_RULES,
    LLM_STATUS_SUCCEEDED,
    LLM_STATUS_SUCCEEDED_PARTIAL,
    gate_cross_module_advice_relations,
    serialize_with_char_budget,
    verify_advice_grounding,
)
from layout_polish.agent.llm_client import ModelEndpoint, call_chat_completion
from layout_polish.agent.semantic import extract_json_object

_DECOUPLE_CN = {
    "REVERSED_ORDER": "先芯片后电容",
    "DAISY_CHAIN": "多电容串联",
    "GND_VIA_TOO_FAR": "地过孔偏远",
    "MISSING_GND_VIA": "缺少地过孔",
    "TOO_FAR": "电容偏远",
    "MISSING_CAP": "缺少去耦电容",
    "UNROUTED": "未布线",
}


def build_board_recommendations(board_summary: dict[str, Any]) -> list[dict[str, Any]]:
    """Inspect a single board's 4+1 audit summary and emit prioritized next-step actions."""
    recs: list[dict[str, Any]] = []
    silk = board_summary.get("M1_silkscreen_audit") or {}
    ang = board_summary.get("M2_right_acute_angles") or {}
    dec = board_summary.get("M3_decoupling_audit") or {}
    diffs = board_summary.get("M4_diff_pairs") or []
    gnd = board_summary.get("M5_ground_system") or {}

    # 1. M1 Silkscreen auto-layout
    silk_conflicts = int(silk.get("total_conflict_count") or 0)
    silk_issues = int(silk.get("total_issue_count") or 0)
    if silk_issues > 0:
        parts = []
        if silk.get("pad_overlap_count"):
            parts.append(f"压焊盘 {silk['pad_overlap_count']}")
        if silk.get("silk_overlap_count"):
            parts.append(f"丝印互叠 {silk['silk_overlap_count']}")
        if silk.get("out_of_board_count"):
            parts.append(f"出板框 {silk['out_of_board_count']}")
        if silk.get("non_standard_angle_count"):
            parts.append(f"倒字朝向 {silk['non_standard_angle_count']}")
        if silk.get("undersized_text_count"):
            parts.append(f"字号偏小 {silk['undersized_text_count']}")
        recs.append(
            {
                "id": "fix_m1_silkscreen",
                "module": "M1",
                "priority": "P1" if silk.get("pad_overlap_count") or silk.get("out_of_board_count") else "P2",
                "mode": "auto",
                "title": (
                    f"自动重排丝印，消除 {silk_conflicts} 处空间冲突"
                    if silk_conflicts > 0
                    else f"统一规范 {silk_issues} 处丝印朝向与字号"
                ),
                "reason": "检测到 " + " · ".join(parts) + "，可自动无碰撞重排，贴近所属器件并尽量统一朝向。",
                "action": {
                    "kind": "run",
                    "command": "silkscreen",
                    "options": {},
                    "dry_run": True,
                    "button_label": "一键预览丝印重排",
                },
            }
        )

    # 2. M2 Safe 45° chamfer (auto-fix for 2-way bends; manual advice for multi-branch acute Y-junctions)
    ang_total = int(ang.get("total") or 0)
    acute_cnt = int(ang.get("acute_count") or 0)
    right_cnt = int(ang.get("right_angle_count") or 0)
    chamferable_cnt = int(ang["chamferable_count"]) if "chamferable_count" in ang else ang_total
    branch_cnt = int(ang.get("branch_acute_count") or max(0, ang_total - chamferable_cnt))
    if chamferable_cnt > 0:
        free_acute = max(0, chamferable_cnt - right_cnt)
        include_acute = free_acute > 0
        if include_acute and right_cnt > 0:
            title = f"安全 45° 自动倒角，修复 {right_cnt} 处直角与 {free_acute} 处锐角拐点"
            reason = "在异网间距安全区内自动切 45° 斜角，自动避让异网焊盘/过孔并跳过多分支分叉节点。"
        elif include_acute:
            title = f"安全 45° 自动倒角，消除 {free_acute} 处锐角拐点"
            reason = "优先修复 2 线锐角酸蚀陷阱，碰撞预检不安全的区域会自动跳过。"
        else:
            title = f"安全 45° 自动倒角，修复 {right_cnt} 处直角走线"
            reason = "已自动选择「仅倒直角」模式，在碰撞安全区内自动切 45° 斜角。"
        recs.append(
            {
                "id": "fix_m2_chamfer",
                "module": "M2",
                "priority": "P2",
                "mode": "auto",
                "title": title,
                "reason": reason,
                "action": {
                    "kind": "run",
                    "command": "chamfer",
                    "options": {"include_acute": include_acute},
                    "dry_run": True,
                    "button_label": "一键预览 45° 倒角",
                },
            }
        )
    elif ang_total > 0:
        recs.append(
            {
                "id": "advise_m2_angles",
                "module": "M2",
                "priority": "P2",
                "mode": "manual",
                "title": f"人工复核 {branch_cnt or ang_total} 处分叉锐角（酸蚀陷阱）",
                "reason": "当前无自由 2 线直角拐点，检出项均为 3 线以上 T/Y 型分叉锐角，不宜自动切角；建议改为 90° T 型引出或补充泪滴。",
                "action": {
                    "kind": "advise",
                    "focus": "M2",
                    "button_label": "生成锐角整改建议",
                },
            }
        )

    # 3. M3 Decoupling topology: auto GND via placement + manual routing advice
    dec_cnt = int(dec.get("issue_count") or 0)
    if dec_cnt > 0:
        counts = dec.get("counts_by_type") or {}
        far_via_cnt = int(counts.get("GND_VIA_TOO_FAR") or 0) + int(counts.get("MISSING_GND_VIA") or 0)
        if far_via_cnt > 0:
            recs.append(
                {
                    "id": "fix_m3_gnd_vias",
                    "module": "M3",
                    "priority": "P1",
                    "mode": "auto",
                    "title": f"自动补打就近地过孔，消除 {far_via_cnt} 处电容远地过孔告警",
                    "reason": "在多层铜皮/焊盘/过孔碰撞安全预检下，自动在电容 GND 焊盘旁补打过孔并连出短扇出线。",
                    "action": {
                        "kind": "run",
                        "command": "gnd-vias",
                        "options": {},
                        "dry_run": True,
                        "button_label": "一键预览补打地过孔",
                    },
                }
            )
        top_tags = [f"{_DECOUPLE_CN.get(k, k)} {v}" for k, v in counts.items()]
        disconnected = int(counts.get("UNROUTED") or 0)
        recs.append(
            {
                "id": "advise_m3_decoupling",
                "module": "M3",
                "priority": "P0" if disconnected else "P1",
                "mode": "manual",
                "title": f"整改 {dec_cnt} 处芯片去耦电容布局与走线拓扑",
                "reason": ("先核查未布线的供电支路。" if disconnected else "核对器件手册与实际供电路径。") + " · ".join(top_tags),
                "action": {
                    "kind": "advise",
                    "focus": "M3",
                    "button_label": "生成去耦整改方案",
                },
            }
        )

    # 4. M4 Differential pair skew
    bad_diffs = [d for d in diffs if d["status"] == "WARN"]
    if bad_diffs:
        worst = max(bad_diffs, key=lambda d: d["skew_mm"] - d["skew_threshold_mm"])
        skew, limit = worst["skew_mm"], worst["skew_threshold_mm"]
        recs.append(
            {
                "id": "advise_m4_diff_pair",
                "module": "M4",
                "priority": "P1",
                "mode": "manual",
                "title": f"调整 {len(bad_diffs)} 组差分对等长（最多超出阈值 {skew - limit:g} mm）",
                "reason": f"{worst['pos_net']}/{worst['neg_net']} 长度差 {skew:g} mm，阈值 {limit:g} mm，建议复核短线补偿空间。",
                "action": {
                    "kind": "advise",
                    "focus": "M4",
                    "button_label": "生成等长绕线建议",
                },
            }
        )

    unrouted = [d for d in diffs if d["status"] == "UNROUTED"]
    if unrouted:
        nets = "、".join(f"{d['pos_net']}/{d['neg_net']}" for d in unrouted)
        recs.append({
            "id": "advise_m4_unrouted",
            "module": "M4",
            "priority": "P0",
            "mode": "manual",
            "title": f"复核 {len(unrouted)} 组未布线的差分对",
            "reason": f"{nets} 缺少完整走线，确认连通后再检查等长。",
            "action": {"kind": "advise", "focus": "M4", "button_label": "生成布线建议"},
        })

    coupling = [d for d in diffs if (d.get("coupling") or {}).get("coupling_status") == "WARN"]
    if coupling:
        recs.append({
            "id": "advise_m4_coupling",
            "module": "M4",
            "priority": "P1",
            "mode": "manual",
            "title": f"复核 {len(coupling)} 组差分对的并行耦合",
            "reason": "、".join(f"{d['pos_net']}/{d['neg_net']}" for d in coupling) + " 存在间距或并行度风险，未做 SI 仿真。",
            "action": {"kind": "advise", "focus": "M4", "button_label": "查看差分整改建议"},
        })

    # 5. M5 Ground system, power return-plane, split-plane crossing & domain mixing
    gnd_warnings = gnd.get("warnings") or []
    gnd_issues = gnd.get("issues") or []
    broken_return = any(i.get("code") == "RETURN_PATH_BROKEN" for i in gnd_issues)
    if gnd_issues or gnd_warnings:
        m5_summary_parts = []
        if gnd.get("power_module_count"):
            m5_summary_parts.append(f"电源模块 {gnd['power_module_count']} 处")
        if gnd.get("split_crossing_count"):
            m5_summary_parts.append(f"跨分割 {gnd['split_crossing_count']} 处")
        if gnd.get("domain_mixing_count"):
            m5_summary_parts.append(f"模拟/功率混排 {gnd['domain_mixing_count']} 处")
        head_reason = str(gnd_warnings[0]) if gnd_warnings else str(gnd_issues[0].get("detail") or "")
        recs.append(
            {
                "id": "advise_m5_ground",
                "module": "M5",
                "priority": "P0" if broken_return else "P1",
                "mode": "manual",
                "title": (
                    f"处理 {len(gnd_issues) or len(gnd_warnings)} 项地回流平面、跨分割与电源/模拟分区问题"
                    + (f"（{' · '.join(m5_summary_parts)}）" if m5_summary_parts else "")
                ),
                "reason": head_reason,
                "action": {
                    "kind": "advise",
                    "focus": "M5",
                    "button_label": "生成 M5 地平面整改方案",
                },
            }
        )

    # 6. Clean board -> final format validation gate
    if not recs:
        recs.append(
            {
                "id": "run_validate",
                "module": "CLI",
                "priority": "P2",
                "mode": "auto",
                "title": "体检全部通过，可执行官方工程格式校验",
                "reason": "当前 4+1 体检未发现告警，建议打板前做一次格式完整性校验。",
                "action": {
                    "kind": "run",
                    "command": "validate",
                    "options": {},
                    "dry_run": False,
                    "button_label": "执行格式校验",
                },
            }
        )

    # Review order is independent of confidence and never authorizes a write.
    order = {"M4": 0, "M5": 1, "M3": 2, "M1": 3, "M2": 4, "CLI": 5}
    return sorted(recs, key=lambda r: (r["priority"], order[r["module"]], r["mode"]))


def _deterministic_advice_lines(board: dict[str, Any], focus: str) -> tuple[str, list[str], dict[str, Any]]:
    """Build exact, zero-hallucination remediation steps from real board audit data."""
    focus_u = focus.upper()
    if focus_u == "M2":
        ang = board.get("M2_right_acute_angles") or {}
        samples = ang.get("samples") or []
        steps: list[str] = []
        for item in samples[:10]:
            net = item.get("net") or "未命名网络"
            layer = item.get("layerId")
            x_mil, y_mil = item.get("x_mil"), item.get("y_mil")
            deg = item.get("angle_deg")
            if item.get("is_branch"):
                steps.append(
                    f"【分叉锐角 {deg}°】{net}（层 {layer}，坐标 {x_mil}, {y_mil} mil）："
                    "多线 Y 型分叉存在蚀刻酸角风险，建议将分支线改为垂直 90° T 型引出后再走 45° 斜线，或在该分叉处补加泪滴/铜箔倒圆。"
                )
            else:
                steps.append(
                    f"【自由拐点 {deg}°】{net}（层 {layer}，坐标 {x_mil}, {y_mil} mil）："
                    "可执行 45° 自动倒角或手动拉出 45° 过渡短线。"
                )
        if not steps:
            steps.append("当前未检测到直角/锐角走线违例。")
        return "走线直角与锐角整改方案", steps, {"M2_right_acute_angles": ang}

    if focus_u == "M3":
        dec = board.get("M3_decoupling_audit") or {}
        samples = dec.get("samples") or []
        steps: list[str] = []
        for item in samples[:10]:
            kind = item.get("issue") or ""
            ic_pin = f"{item.get('ic')}.{item.get('pin')}" if item.get("pin") else str(item.get("ic"))
            net = item.get("net") or ""
            cap = item.get("nearest_cap") or "去耦电容"
            if kind == "REVERSED_ORDER":
                steps.append(f"【先芯片后电容】{ic_pin}（{net}）：切断直连走线，让电源主干先进入 {cap} 焊盘，再从 {cap} 引短粗线到 {ic_pin}。")
            elif kind == "DAISY_CHAIN":
                chain = " -> ".join(item.get("daisy_chain_caps") or [cap])
                steps.append(f"【多电容串联】{ic_pin}（{net}，串联链 {chain}）：改为星型并联供电或就近打电源平面过孔，避免多颗电容串接。")
            elif kind in ("GND_VIA_TOO_FAR", "MISSING_GND_VIA"):
                dist = item.get("gnd_via_distance_mm")
                d_txt = f"当前距地过孔 {dist}mm" if dist is not None else "未发现就近同网地过孔"
                steps.append(f"【地过孔偏远】{cap}（{item.get('gnd_net') or 'GND'}，{d_txt}）：在电容 GND 焊盘旁 1~2mm 内就近补打同网络地过孔。")
            elif kind == "TOO_FAR":
                steps.append(f"【电容偏远】{ic_pin}（{net}）距 {cap} 约 {item.get('distance_mm')}mm：将 {cap} 移近至 3~5mm 内以减小回路电感。")
            elif kind == "MISSING_CAP":
                steps.append(f"【缺去耦电容】{ic_pin}（{net}）：在芯片该电源引脚旁就近补放 100nF 陶瓷去耦电容并就近打地过孔。")
            else:
                steps.append(f"【{_DECOUPLE_CN.get(kind, kind)}】{ic_pin}（{net}）：{item.get('detail') or '检查供电路径连通性'}。")
        if not steps:
            steps.append("当前未检测到去耦电容拓扑告警。")
        return "去耦电容拓扑整改方案", steps, {"counts_by_type": dec.get("counts_by_type"), "samples": samples[:10]}

    if focus_u == "M4":
        diffs = [d for d in (board.get("M4_diff_pairs") or []) if d.get("status") != "OK"
                 or (d.get("coupling") or {}).get("coupling_status") == "WARN"]
        steps = []
        for d in diffs:
            nets = f"{d['pos_net']}/{d['neg_net']}"
            if d.get("status") == "UNROUTED":
                steps.append(f"【未布线】{d.get('pos_net')} / {d.get('neg_net')}：请成对平行布线，保持等距并尽量减少换层。")
            elif d.get("status") == "WARN":
                skew, limit = d["skew_mm"], d["skew_threshold_mm"]
                steps.append(
                    f"【线长超差】{nets} 长度差 {skew:g} mm，阈值 {limit:g} mm，超出 {skew - limit:g} mm。"
                    "核对接口时序要求，再评估短线补偿空间。"
                )
            if (d.get("coupling") or {}).get("coupling_status") == "WARN":
                steps.append(f"【耦合风险】{nets}：复核分叉位置、走线间距和并行长度。等长不能替代耦合检查。")
        if not steps:
            steps.append("已识别差分对未检出线长或耦合告警。" if board.get("M4_diff_pairs") else "未识别到差分对，无法判断等长与耦合。")
        return "差分对连通、等长与耦合整改方案", steps, {"diff_pairs": diffs}

    if focus_u == "M5":
        gnd = board.get("M5_ground_system") or {}
        steps: list[str] = []
        for iss in gnd.get("issues") or []:
            if iss.get("category") == "MULTI_GROUND" or (iss.get("code") == "REFERENCE_UNRESOLVED" and not iss.get("designator")):
                steps.append(f"【{iss['title']}】{iss['detail']} → {iss['recommendation']}")
        for pm in gnd.get("power_modules") or []:
            for iss in pm.get("issues") or []:
                steps.append(f"【电源模块 {pm.get('designator')}({pm.get('model')})】{iss.get('detail')} → {iss.get('recommendation')}")
            risk = pm.get("return_risk") or {}
            if risk.get("verdict") == "C" and not pm.get("issues"):
                steps.append(f"【{pm['designator']} 回流待确认】核对输入输出电容、地过孔和参考层，现有证据不足。")
        for sc in (gnd.get("split_crossings") or [])[:6]:
            steps.append(
                f"【跨参考缝隙 {sc.get('net')}】L{sc.get('layerId')} 跨越 L{sc.get('ref_layerId')} "
                f"{sc.get('gap_mm')}mm 缝隙（{sc.get('x_mil')}, {sc.get('y_mil')} mil）："
                + (
                    f"先核对 {sc.get('from_ground')}/{sc.get('to_ground')} 隔离意图，优先检查绕行路径，勿直接跨地桥接。"
                    if sc.get("kind") == "CROSS_GROUND_DOMAIN"
                    else f"优先绕避 L{sc.get('ref_layerId')} 铜皮缺口，复核同网回流和过孔跨度。"
                )
            )
        for dm in (gnd.get("domain_mixing") or [])[:5]:
            steps.append(f"【模拟/功率混排】{dm.get('detail')} → {dm.get('recommendation')}")
        if not steps:
            for w in (gnd.get("warnings") or []):
                steps.append(f"【多地系统】{w}")
        if not steps:
            steps.append("当前范围未检出地回流告警，不代表完整电气验证。")
        compact_pms = [
            {
                "designator": pm.get("designator"),
                "model": pm.get("model"),
                "module_type": pm.get("module_type"),
                "status": pm.get("status"),
                "ref_gnd_coverage_pct": pm.get("ref_gnd_coverage_pct"),
                "issues": [
                    {
                        "code": iss.get("code"),
                        "severity": iss.get("severity"),
                        "detail": iss.get("detail"),
                    }
                    for iss in (pm.get("issues") or [])[:3]
                    if isinstance(iss, dict)
                ],
            }
            for pm in (gnd.get("power_modules") or [])[:6]
            if isinstance(pm, dict)
        ]
        return "多地系统与电源地回流平面整改方案", steps, {
            "ground_topology": gnd.get("ground_topology"),
            "power_modules": compact_pms,
            "power_module_total": len(gnd.get("power_modules") or []),
            "split_crossings": (gnd.get("split_crossings") or [])[:10],
            "domain_mixing": (gnd.get("domain_mixing") or [])[:8],
            "warnings": (gnd.get("warnings") or [])[:10],
        }

    return "综合整改建议", ["请先运行一键体检定位具体问题项。"], {}


def gate_llm_cross_module_advice(
    board: dict[str, Any],
    proposals: Any,
    *,
    known_finding_ids: list[str] | tuple[str, ...] = (),
    known_via_ids: list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    """Apply the deterministic cross-module evidence gate to LLM relation proposals."""
    return gate_cross_module_advice_relations(
        proposals,
        board_context=board,
        known_finding_ids=known_finding_ids,
        known_via_ids=known_via_ids,
    )


def generate_focused_advice(
    board: dict[str, Any],
    focus: str,
    endpoint: ModelEndpoint | None = None,
    timeout: int = 35,
) -> dict[str, Any]:
    """Return structured remediation advice; uses LLM to synthesize if configured, never invents data."""
    title, deterministic_steps, context = _deterministic_advice_lines(board, focus)
    cm = board.get("cross_module")
    if isinstance(cm, dict) and cm.get("evidence_relations"):
        context = {
            **context,
            "cross_module_evidence_relations": list(cm["evidence_relations"])[:12],
        }
    source = "rules"
    llm_status = LLM_STATUS_OFFLINE_RULES
    llm_summary: str | None = None
    notices: list[str] = []
    context_compacted = False
    cross_module_gate: dict[str, Any] | None = None
    focus_u = focus.upper()

    if endpoint is not None and focus_u == "M5" and len(deterministic_steps) > 1:
        # M5 accepts an ordering only (aligned with codex/release-ready guardrail):
        # never display free text or drop a deterministic rule finding.
        choices = dict(enumerate(deterministic_steps[:12]))
        try:
            res = call_chat_completion(
                endpoint,
                '按工程复核优先级排序。只返回 JSON {"order":[0,1,...]}，每个输入编号使用一次。',
                json.dumps(choices, ensure_ascii=False),
                temperature=0.0,
                timeout=timeout,
            )
            parsed = extract_json_object(str(res.get("content") or ""))
            order = parsed.get("order") if isinstance(parsed, dict) else None
            if not (
                isinstance(order, list)
                and all(type(i) is int for i in order)
                and sorted(order) == list(choices)
            ):
                raise ValueError("invalid order")
            deterministic_steps[: len(order)] = [choices[i] for i in order]
            source = endpoint.vendor
            llm_status = (
                LLM_STATUS_SUCCEEDED_PARTIAL if len(deterministic_steps) > len(order) else LLM_STATUS_SUCCEEDED
            )
            llm_summary = f"模型仅排序前 {len(order)} 项，全部 {len(deterministic_steps)} 条建议均来自规则引擎。"
        except Exception:
            llm_status = LLM_STATUS_FALLBACK_RULES
            notices.append("M5 模型排序不可用，保留原始规则建议和顺序。")
    elif endpoint is not None and deterministic_steps and focus_u != "M5":
        ctx_json, context_compacted = serialize_with_char_budget(context, max_chars=12000)
        if context_compacted:
            notices.append(f"{focus_u} 上下文超出预算，已按上限截断后发送。")
        sys_prompt = (
            "你是资深 PCB Layout 硬件工程师助手。严格依据下面给出的真实确定性体检数据，"
            "输出 3~5 条可直接照做的中文改板建议（优先指出最关键的器件、引脚、网络和实操动作）。"
            "严禁编造数据中不存在的位号、引脚号或数值；不要使用 Markdown 标题符号，直接分点简洁输出。"
        )
        user_prompt = (
            f"关注模块：{title}（{focus}）\n"
            f"真实检出数据：{ctx_json}\n"
            f"确定性初步清单：\n" + "\n".join(f"- {s}" for s in deterministic_steps)
        )
        try:
            res = call_chat_completion(endpoint, sys_prompt, user_prompt, temperature=0.2, timeout=timeout)
            text = str(res.get("content") or "").strip()
            if text:
                try:
                    parsed_obj = extract_json_object(text)
                except Exception:
                    parsed_obj = None
                if isinstance(parsed_obj, dict) and (
                    "cross_module_relations" in parsed_obj or "relations" in parsed_obj
                ):
                    cross_module_gate = gate_cross_module_advice_relations(
                        parsed_obj, board_context=board,
                    )
                grounded, invented = verify_advice_grounding(
                    text, context=context, deterministic_steps=deterministic_steps
                )
                if not grounded:
                    llm_status = LLM_STATUS_FALLBACK_RULES
                    notices.append(
                        f"大模型建议包含未检出器件位号（{', '.join(invented[:6])}），已拦截并展示确定性整改清单。"
                    )
                else:
                    llm_summary = text
                    source = endpoint.vendor
                    llm_status = LLM_STATUS_SUCCEEDED_PARTIAL if context_compacted else LLM_STATUS_SUCCEEDED
            else:
                llm_status = LLM_STATUS_FALLBACK_RULES
                notices.append("大模型返回为空，已展示本地工程整改清单。")
        except Exception as exc:
            llm_status = LLM_STATUS_FALLBACK_RULES
            notices.append(f"大模型生成建议失败，已展示本地工程整改清单：{exc}")

    out: dict[str, Any] = {
        "title": title,
        "focus": focus_u,
        "source": source,
        "llm_status": llm_status,
        "llm_advice": llm_summary,
        "steps": deterministic_steps,
        "notices": notices,
    }
    if context_compacted:
        out["context_budget"] = {"compacted": True, "max_chars": 12000}
    if cross_module_gate is not None:
        out["cross_module_gate"] = cross_module_gate
    return out
