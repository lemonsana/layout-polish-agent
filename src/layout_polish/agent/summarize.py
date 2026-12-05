"""Deterministic Chinese one-paragraph summaries of engine results for the sidebar chat."""

from __future__ import annotations

from typing import Any

from layout_polish.agent.intent import COMMAND_SPECS


def _audit_summary(res: dict[str, Any]) -> str:
    parts: list[str] = []
    for b in res.get("boards", []):
        silk = b["M1_silkscreen_audit"]
        ang = b["M2_right_acute_angles"]
        dec = b["M3_decoupling_audit"]
        diffs = b["M4_diff_pairs"]
        gnd = b["M5_ground_system"]
        warn_pairs = sum(1 for d in diffs if d.get("status") != "OK")
        silk_tags = [f"非标准朝向 {silk['non_standard_angle_count']}"]
        if silk.get("out_of_board_count"):
            silk_tags.insert(0, f"出板框 {silk['out_of_board_count']}")
        parts.append(
            f"「{b.get('pcb_title') or res.get('project')}」：丝印冲突 {silk['total_conflict_count']} 处"
            f"（{'、'.join(silk_tags)}）、直角/锐角 {ang['total']} 处、"
            f"去耦告警 {dec['issue_count']} 条、差分对 {len(diffs)} 组（异常 {warn_pairs}）、"
            f"多地告警 {len(gnd.get('warnings', []))} 条"
        )
    return f"已完成 {res.get('project')} 体检。" + "；".join(parts) + "。" if parts else "工程中未找到 PCB。"


def _silk_summary(res: dict[str, Any]) -> str:
    parts = []
    for b in res.get("boards", []):
        s = b["summary"]
        bf_oob = int((b.get("before") or {}).get("out_of_board_count") or 0)
        af_oob = int((b.get("after") or {}).get("out_of_board_count") or 0)
        oob_txt = f"（含出板框 {bf_oob} → {af_oob}）" if (bf_oob > 0 or af_oob > 0) else ""
        parts.append(
            f"冲突 {s['before_conflicts']} → {s['after_conflicts']}{oob_txt}（下降 {s['conflict_reduction_pct']}%），"
            f"挪动 {s['applied_count']} 个位号，跳过 {s['skipped_count']} 个"
        )
    head = "丝印重排预览（未写盘）" if res.get("dry_run") else "丝印重排已写回"
    return f"{head}：" + "；".join(parts) + "。"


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


_SUMMARIZERS = {
    "audit": _audit_summary,
    "silkscreen": _silk_summary,
    "chamfer": _chamfer_summary,
    "validate": _validate_summary,
    "doctor": _doctor_summary,
    "projects": _projects_summary,
}


def summarize(command: str, result: dict[str, Any]) -> str:
    fn = _SUMMARIZERS.get(command)
    if fn is None:
        return help_text()
    try:
        return fn(result)
    except (KeyError, TypeError) as exc:  # defensive: never break chat on a summary
        return f"{COMMAND_SPECS[command]['title']}已完成（摘要生成失败：{exc}）。"
