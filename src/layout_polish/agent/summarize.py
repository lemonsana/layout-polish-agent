"""Deterministic Chinese one-paragraph summaries of engine results for the interactive bridge."""

from __future__ import annotations

from typing import Any

from layout_polish.agent.intent import COMMAND_SPECS


def _audit_summary(res: dict[str, Any]) -> str:
    parts: list[str] = []
    sch_stats = res.get("schematic_stats") or {}
    sch_note = (
        f"（已关联 .esch2 原理图：{sch_stats.get('components', 0)} 器件 / {sch_stats.get('nets', 0)} 网络）"
        if sch_stats
        else ""
    )
    for b in res.get("boards", []):
        silk = b["M1_silkscreen_audit"]
        ang = b["M2_right_acute_angles"]
        dec = b["M3_decoupling_audit"]
        diffs = b["M4_diff_pairs"]
        diff_meta = b.get("M4_diff_pair_audit") or {}
        gnd = b["M5_ground_system"]
        warn_pairs = sum(1 for d in diffs if d.get("status") != "OK")
        silk_tags = [f"非标准朝向 {silk['non_standard_angle_count']}"]
        if silk.get("out_of_board_count"):
            silk_tags.insert(0, f"出板框 {silk['out_of_board_count']}")

        implicit_cnt = int(diff_meta.get("implicit_pair_count") or 0)
        excl_cnt = int(diff_meta.get("excluded_analog_count") or 0)
        diff_note = f"差分对 {len(diffs)} 组（异常 {warn_pairs}"
        if implicit_cnt:
            diff_note += f"，含隐式 {implicit_cnt}"
        if excl_cnt:
            diff_note += f"，排除运放误报 {excl_cnt}"
        diff_note += "）"

        m5_issues = int(gnd.get("issue_count") or len(gnd.get("warnings", [])))
        m5_mods = int(gnd.get("power_module_count") or 0)
        m5_splits = int(gnd.get("split_crossing_count") or 0)
        m5_mix = int(gnd.get("domain_mixing_count") or 0)
        m5_txt = f"电源地回流 {m5_issues} 项"
        if m5_mods or m5_splits or m5_mix:
            m5_txt += f"（电源模块 {m5_mods}、跨缝 {m5_splits}、混排 {m5_mix}）"

        parts.append(
            f"「{b.get('pcb_title') or res.get('project')}」：丝印冲突 {silk['total_conflict_count']} 处"
            f"（{'、'.join(silk_tags)}）、直角/锐角 {ang['total']} 处、"
            f"去耦告警 {dec['issue_count']} 条、{diff_note}、{m5_txt}"
        )
    return f"已完成 {res.get('project')} 体检{sch_note}。" + "；".join(parts) + "。" if parts else "工程中未找到 PCB。"


def _silk_summary(res: dict[str, Any]) -> str:
    parts = []
    for b in res.get("boards", []):
        s = b["summary"]
        bf_oob = int((b.get("before") or {}).get("out_of_board_count") or 0)
        af_oob = int((b.get("after") or {}).get("out_of_board_count") or 0)
        oob_txt = f"（含出板框 {bf_oob} → {af_oob}）" if (bf_oob > 0 or af_oob > 0) else ""
        quality_txt = ""
        if "after_unified_orientation_pct" in s and "after_avg_dist_to_comp_mil" in s:
            pref_ang = int(round(float(s.get("preferred_angle_deg", 0.0))))
            quality_txt = (
                f"，朝向统一 {s['after_unified_orientation_pct']}%（{pref_ang}°），"
                f"距器件均距 {s['after_avg_dist_to_comp_mil']} mil"
            )
        parts.append(
            f"冲突 {s['before_conflicts']} → {s['after_conflicts']}{oob_txt}（下降 {s['conflict_reduction_pct']}%），"
            f"挪动 {s['applied_count']} 个位号，跳过 {s['skipped_count']} 个{quality_txt}"
        )
    head = "丝印重排预览（未写盘）" if res.get("dry_run") else "丝印重排已写回"
    return f"{head}：" + "；".join(parts) + "。"


def _pin_labels_summary(res: dict[str, Any]) -> str:
    parts = []
    for b in res.get("boards", []):
        s = b.get("summary") or {}
        parts.append(
            f"识别 {s.get('header_count', 0)} 组排针/接口，成功选位标脚 {s.get('placed_count', 0)}/{s.get('total_target_pins', 0)} 脚"
            f"（{s.get('placement_rate_pct', 0)}%），跳过 {s.get('skipped_count', 0)} 脚"
        )
    head = "排针功能标脚预览（未写盘）" if res.get("dry_run") else "排针功能丝印已写回"
    src = res.get("semantic_source") or res.get("vendor") or "rules"
    return f"{head}（语义源：{src}）：" + "；".join(parts) + "。"


def _chamfer_summary(res: dict[str, Any]) -> str:
    parts = []
    for b in res.get("boards", []):
        applied = b["summary"]["applied_count"]
        skipped = b["summary"]["skipped_count"]
        if applied == 0 and skipped > 0:
            parts.append(f"无可直接自动倒角的自由拐点（已安全跳过 {skipped} 处多分支/冲突节点）")
        elif applied == 0 and skipped == 0:
            parts.append("板面无直角/锐角走线问题，无需倒角")
        else:
            parts.append(
                f"拐点 {b['before']['total']} → {b['after']['total']}，"
                f"倒角 {applied} 处，安全跳过 {skipped} 处"
            )
    head = "45° 倒角预览（未写盘）" if res.get("dry_run") else "45° 倒角已写回"
    return f"{head}：" + "；".join(parts) + "。"


def _gnd_vias_summary(res: dict[str, Any]) -> str:
    parts = []
    for b in res.get("boards", []):
        s = b.get("summary") or {}
        bf = b.get("before") or {}
        af = b.get("after") or {}
        placed = int(s.get("placed_count", 0) or 0)
        skipped = int(s.get("skipped_count", 0) or 0)
        if placed == 0 and skipped == 0:
            parts.append("所有去耦电容与电源模块地过孔均已达标，无需补孔")
        else:
            des_list = "、".join(p.get("designator", "") for p in (b.get("placed") or [])[:6] if p.get("designator"))
            des_note = f"（{des_list}）" if des_list else ""
            downgraded = int(s.get("downgraded_no_ref_pour_count", 0) or 0)
            down_note = (
                f"，其中 {downgraded} 处无同网地平面可落已降级"
                "（仅缩短距离未接平面，未打孔、不计已修复）"
                if downgraded else ""
            )
            parts.append(
                f"M3 远地过孔 {bf.get('m3_far_vias', 0)} → {af.get('m3_far_vias', 0)}，"
                f"安全补打 {placed} 颗落同网地平面的地过孔与扇出短线{des_note}，"
                f"跳过 {skipped} 处{down_note}"
            )
    head = "补打地过孔预览（未写盘）" if res.get("dry_run") else "补打地过孔已写回"
    return f"{head}：" + "；".join(parts) + "。"


def _report_summary(res: dict[str, Any]) -> str:
    mode = "前后对比红线报告" if res.get("compare_mode") else "红线诊断报告"
    bm = res.get("before_metrics") or {}
    return (
        f"已生成「{res.get('board_title') or res.get('project')}」交互式 SVG/HTML {mode}："
        f"丝印冲突 {bm.get('silk_conflicts', 0)}、拐角 {bm.get('angles_total', 0)}、"
        f"去耦 {bm.get('decouple_issues', 0)}、M5 问题 {bm.get('m5_issues', 0)}，"
        f"报告文件：{res.get('out', '')}。"
    )


def _advise_summary(res: dict[str, Any]) -> str:
    if res.get("llm_advice"):
        return str(res["llm_advice"])
    steps = res.get("steps") or []
    return f"已基于真实体检数据生成「{res.get('title', '整改方案')}」（共 {len(steps)} 条操作建议）。"


def _eval_models_summary(res: dict[str, Any]) -> str:
    log = res.get("log") or {}
    s = log.get("summary") or {}
    cached_txt = "（展示最近已存基准，点击「复跑实测」可刷新）" if res.get("cached") else ""
    return (
        f"T6 多厂商横评覆盖 {s.get('total_vendors', 12)} 家预设{cached_txt}："
        f"已实测 {s.get('tested_vendors', 0)} 家（PASS {s.get('passed_vendors', 0)}、"
        f"PARTIAL {s.get('partial_vendors', 0)}），待配 Key/服务 {s.get('skipped_vendors', 0)} 家。"
    )


def _validate_summary(res: dict[str, Any]) -> str:
    n = len(res.get("files", []))
    return f"格式校验{'全部通过' if res.get('all_ok') else '存在问题'}（{n} 个 PCB 文件）。"


_MODE_LABELS = {
    "HALF_OFFLINE": "半离线模式",
    "OFFLINE": "全离线模式",
    "ONLINE": "在线模式",
}


def _doctor_summary(res: dict[str, Any]) -> str:
    doc = res.get("doctor") or {}
    raw_mode = (res.get("mode") or {}).get("mode", "") if isinstance(res.get("mode"), dict) else ""
    mode = _MODE_LABELS.get(str(raw_mode).upper(), raw_mode or "未知")
    sessions = res.get("sessions") if isinstance(res.get("sessions"), list) else []
    alive = sum(1 for s in sessions if isinstance(s, dict) and s.get("status") == "alive")
    if res.get("ok") and isinstance(doc, dict) and doc.get("connected"):
        return f"已连接嘉立创 EDA {doc.get('bridgeVersion', '')}，当前为{mode}，活动窗口 {alive} 个。"
    return "未连接到嘉立创 EDA 客户端，请先打开客户端后重试。"


def _projects_summary(res: dict[str, Any]) -> str:
    items = res.get("projects", [])
    return f"找到 {len(items)} 个工程，可在输入框输入 @ 选择。" if items else "未找到工程，请点击文件夹图标手动输入 .eprj3 路径。"


def help_text() -> str:
    lines = ["可用功能（可以直接输入中文需求，也可以输入 / 选择）："]
    for spec in COMMAND_SPECS.values():
        lines.append(f"/{spec['slash']} — {spec['description']}")
    lines.append("输入 @ 可快速切换工程；写回类操作默认先预览再确认，开启「直接写回」后自动安全写回。")
    return "\n".join(lines)


def _selective_fix_summary(res: dict[str, Any]) -> str:
    parts: list[str] = []
    for b in res.get("boards", []):
        counts: dict[str, int] = {}
        for item in b.get("results") or []:
            counts[item.get("status", "?")] = counts.get(item.get("status", "?"), 0) + 1
        tally = "、".join(f"{k} {v} 项" for k, v in sorted(counts.items()))
        flag = "（存在未授权修改告警！）" if b.get("authorization_violation") else ""
        parts.append(f"「{b.get('pcb_title') or res.get('project')}」：{tally}{flag}")
    if res.get("live"):
        parts.append("Live 模式：已生成待应用 canvas_ops，待画布应用后对账确认")
    return f"选择性修复完成。{'；'.join(parts)}。" if parts else "未找到可修复的板。"


def _findings_summary(res: dict[str, Any]) -> str:
    total = sum(int(b.get("total", 0)) for b in res.get("boards", []))
    fixable = sum(int(b.get("fixable_total", 0)) for b in res.get("boards", []))
    return f"共发现 {total} 项问题，其中可自动修复 {fixable} 项，不可修复的已标记为仅建议。"


_SUMMARIZERS = {
    "audit": _audit_summary,
    "silkscreen": _silk_summary,
    "pin-labels": _pin_labels_summary,
    "chamfer": _chamfer_summary,
    "gnd-vias": _gnd_vias_summary,
    "report": _report_summary,
    "advise": _advise_summary,
    "eval-models": _eval_models_summary,
    "validate": _validate_summary,
    "doctor": _doctor_summary,
    "projects": _projects_summary,
    "selective-fix": _selective_fix_summary,
    "findings": _findings_summary,
}


def summarize(command: str, result: dict[str, Any]) -> str:
    fn = _SUMMARIZERS.get(command)
    if fn is None:
        return help_text()
    try:
        return fn(result)
    except (KeyError, TypeError) as exc:  # defensive: never break chat on a summary
        return f"{COMMAND_SPECS[command]['title']}已完成（摘要生成失败：{exc}）。"
