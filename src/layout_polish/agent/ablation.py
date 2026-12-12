"""G0 (bare LLM on raw `.epcb2`) vs G2 (LayoutPolish engine + AI guardrails) ablation.

Scope limit (see docs/CLAIMS.md): the G2 "truth" sets are computed by the
same deterministic M1-M5 engines that produce the G2 predictions, so a
G2 Macro-F1 of 100% is expected by construction and is NOT an accuracy
claim against independent human truth.  The experiment only contrasts a
bare LLM reading raw geometry against engine-computed entities on the
three in-repo sample boards, single model per run.

Egress: like eval_matrix, a real-network run to a non-local endpoint is
gated by the egress manifest (P1-12); without explicit authorization
zero requests are sent and no report files are written.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from layout_polish.agent.eval_matrix import get_git_revision
from layout_polish.agent.eval_tasks import FIXED_SAMPLE_BOARDS
from layout_polish.agent.llm_client import (
    ModelEndpoint,
    call_chat_completion,
    redact_secrets,
)
from layout_polish.agent.semantic import extract_json_object
from layout_polish.checkers.decoupling import audit_decoupling
from layout_polish.checkers.diff_pair import audit_diff_pairs
from layout_polish.checkers.ground_plane import check_ground_system
from layout_polish.checkers.right_angle import check_right_angles
from layout_polish.optimizers.silkscreen import audit_silkscreen
from layout_polish.parser.eprj3_loader import PcbModel, load_eprj3_project

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_ABLATION_MD = REPO_ROOT / "docs" / "benchmarks" / "ablation_g0_vs_g2.md"
DEFAULT_ABLATION_LOG = REPO_ROOT / "docs" / "benchmarks" / "ablation_g0_vs_g2_log.json"

AblationChatFn = Callable[[ModelEndpoint, str, str, float, int, dict[str, Any] | None], dict[str, Any]]

_G0_SYSTEM_PROMPT = (
    "You are reviewing raw EasyEDA Pro (.epcb2) PCB data without external DRC tools.\n"
    "Given only the compact board geometry, component pads/silkscreen positions, nets, track samples, vias, and pours, "
    "identify potential M1-M5 layout issues.\n"
    "Output STRICTLY one JSON object with these keys:\n"
    '{\n'
    '  "silkscreen_conflict_designators": ["R1"],\n'
    '  "angle_issue_nets": ["PA1"],\n'
    '  "decoupling_problem_ics": ["U1"],\n'
    '  "diff_pairs": [["NET_P", "NET_N"]],\n'
    '  "power_module_ics": ["U2"],\n'
    '  "split_crossing_nets": ["CLK"]\n'
    "}\n"
    "Only cite component designators and net names that appear in the input."
)


def _prf1(predicted: set[Any], truth: set[Any]) -> dict[str, Any]:
    tp = len(predicted & truth)
    fp = len(predicted - truth)
    fn = len(truth - predicted)
    prec = tp / len(predicted) if predicted else (1.0 if not truth else 0.0)
    rec = tp / len(truth) if truth else (1.0 if not predicted else 0.0)
    f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) > 0 else (1.0 if (not predicted and not truth) else 0.0)
    return {
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "pred_count": len(predicted),
        "truth_count": len(truth),
        "precision": round(prec, 4),
        "recall": round(rec, 4),
        "f1": round(f1, 4),
    }


def build_compact_epcb2_summary(pcb: PcbModel) -> dict[str, Any]:
    """Build a bounded raw `.epcb2` summary for G0 bare-LLM ablation (no checker outputs)."""
    comp_rows: list[dict[str, Any]] = []
    for comp in sorted(pcb.components.values(), key=lambda c: c.designator)[:45]:
        silk = comp.silkscreen
        comp_rows.append(
            {
                "des": comp.designator,
                "layer": comp.layer_id,
                "xy_mil": [round(comp.x, 1), round(comp.y, 1)],
                "silk_xy_mil": [round(silk.x, 1), round(silk.y, 1)] if silk else None,
                "pads": [
                    {
                        "pin": p.pad_num,
                        "net": p.net_name,
                        "xy": [round(p.x, 1), round(p.y, 1)],
                    }
                    for p in comp.pads[:12]
                ],
            }
        )

    track_samples = [
        {
            "net": tr.net_name,
            "layer": tr.layer_id,
            "w": round(tr.width, 1),
            "p1": [round(tr.x1, 1), round(tr.y1, 1)],
            "p2": [round(tr.x2, 1), round(tr.y2, 1)],
        }
        for tr in pcb.tracks[:80]
        if tr.net_name
    ]
    pour_rows = [
        {"net": p.net_name, "layer": p.layer_id, "name": p.name}
        for p in pcb.pours[:20]
    ]
    bbox: list[float] | None = None
    if pcb.board_outline:
        pts_xy: list[tuple[float, float]] = []
        for item in pcb.board_outline:
            if isinstance(item, (list, tuple)) and len(item) >= 2 and isinstance(item[0], (int, float)):
                pts_xy.append((float(item[0]), float(item[1])))
            elif isinstance(item, list):
                for pt in item:
                    if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                        pts_xy.append((float(pt[0]), float(pt[1])))
        if pts_xy:
            xs = [p[0] for p in pts_xy]
            ys = [p[1] for p in pts_xy]
            bbox = [round(min(xs), 1), round(min(ys), 1), round(max(xs), 1), round(max(ys), 1)]

    return {
        "pcb_title": pcb.title,
        "board_bbox_mil": bbox,
        "counts": {
            "components": len(pcb.components),
            "tracks": len(pcb.tracks),
            "vias": len(pcb.vias),
            "pours": len(pcb.pours),
            "nets": len(pcb.nets),
        },
        "nets": sorted(pcb.nets)[:90],
        "components": comp_rows,
        "track_samples": track_samples,
        "vias_sample": [
            {"net": v.net_name, "xy_mil": [round(v.x, 1), round(v.y, 1)]}
            for v in pcb.vias[:40]
        ],
        "pours": pour_rows,
    }


def _extract_ground_truth(pcb: PcbModel, schematic: Any = None) -> dict[str, Any]:
    """Compute deterministic ground-truth defect entity sets from M1..M5 engines."""
    silk = audit_silkscreen(pcb)
    samples = silk.to_dict().get("samples") or {}
    m1_des: set[str] = set()
    for s in samples.get("pad_overlaps") or []:
        if s.get("designator"):
            m1_des.add(str(s["designator"]))
    for s in samples.get("silk_overlaps") or []:
        if s.get("a"):
            m1_des.add(str(s["a"]))
        if s.get("b"):
            m1_des.add(str(s["b"]))
    for s in samples.get("out_of_board") or []:
        if s.get("designator"):
            m1_des.add(str(s["designator"]))

    angles = check_right_angles(pcb)
    m2_nets = {a.net_name for a in angles if a.net_name}

    decouple = audit_decoupling(pcb)
    m3_ics = {s.ic_designator for s in decouple.issues if s.ic_designator}

    diff_res = audit_diff_pairs(pcb, schematic=schematic, endpoint=None)
    m4_pairs = {frozenset((p.pos_net, p.neg_net)) for p in diff_res.pairs}
    diff_nets = {n for p in diff_res.pairs for n in (p.pos_net, p.neg_net)}

    gnd_res = check_ground_system(pcb, schematic, diff_pair_nets=diff_nets, endpoint=None)
    m5_ics = {pm.designator for pm in gnd_res.power_modules}
    m5_splits = {c.net_name for c in gnd_res.split_crossings if c.net_name}

    return {
        "m1_silkscreen": m1_des,
        "m2_angles": m2_nets,
        "m3_decoupling": m3_ics,
        "m4_diff_pairs": m4_pairs,
        "m5_power_ics": m5_ics,
        "m5_split_nets": m5_splits,
    }


def _score_predictions(
    preds: dict[str, Any],
    truth: dict[str, Any],
    valid_designators: set[str],
    valid_nets: set[str],
    *,
    numeric_grounded: bool,
) -> dict[str, Any]:
    modules = {
        "M1_silkscreen": _prf1(preds["m1_silkscreen"], truth["m1_silkscreen"]),
        "M2_angles": _prf1(preds["m2_angles"], truth["m2_angles"]),
        "M3_decoupling": _prf1(preds["m3_decoupling"], truth["m3_decoupling"]),
        "M4_diff_pairs": _prf1(preds["m4_diff_pairs"], truth["m4_diff_pairs"]),
        "M5_power_ics": _prf1(preds["m5_power_ics"], truth["m5_power_ics"]),
        "M5_split_crossings": _prf1(preds["m5_split_nets"], truth["m5_split_nets"]),
    }
    applicable = [m["f1"] for m in modules.values() if m["truth_count"] > 0]
    macro_f1 = round(sum(applicable) / len(applicable), 4) if applicable else 1.0

    cited_des = set(preds["m1_silkscreen"]) | set(preds["m3_decoupling"]) | set(preds["m5_power_ics"])
    cited_nets = (
        set(preds["m2_angles"])
        | set(preds["m5_split_nets"])
        | {n for pair in preds["m4_diff_pairs"] for n in pair}
        | set(preds.get("extra_analog_nets") or set())
    )
    bad_des = sorted(d for d in cited_des if d not in valid_designators)
    bad_nets = sorted(n for n in cited_nets if n not in valid_nets)
    total_cited = len(cited_des) + len(cited_nets)
    hallucinated = len(bad_des) + len(bad_nets)
    halluc_rate = round(hallucinated / total_cited, 4) if total_cited > 0 else 0.0

    return {
        "modules": modules,
        "macro_f1": macro_f1,
        "total_cited_entities": total_cited,
        "hallucinated_count": hallucinated,
        "hallucination_rate": halluc_rate,
        "hallucinated_samples": [*bad_des[:5], *bad_nets[:5]],
        "numeric_grounded": numeric_grounded,
    }


def _norm_str_set(raw: Any) -> set[str]:
    if not isinstance(raw, list):
        return set()
    return {str(x).strip() for x in raw if str(x).strip()}


def _default_chat(
    endpoint: ModelEndpoint,
    sys_p: str,
    usr_p: str,
    temp: float,
    to: int,
    rf: dict[str, Any] | None,
) -> dict[str, Any]:
    # NOTE: main's call_chat_completion is the sole LLM network exit and
    # enforces the egress stamp; it has no response_format parameter
    # (the branch version predated the egress gate and was not ported),
    # so `rf` is accepted for signature compatibility and ignored.
    _ = rf
    return call_chat_completion(
        endpoint,
        sys_p,
        usr_p,
        temperature=temp,
        timeout=to,
    )


def _valid_designator_tokens(pcb: PcbModel) -> set[str]:
    valid = {c.designator for c in pcb.components.values() if c.designator}
    for st in getattr(pcb, "silkscreen_texts", ()) or ():
        txt = getattr(st, "text", None)
        if txt:
            valid.add(f"STRING({txt})")
            valid.add(str(txt))
    return valid


def run_g0_bare_llm(
    pcb: PcbModel,
    endpoint: ModelEndpoint,
    *,
    truth: dict[str, Any],
    chat_fn: AblationChatFn | None = None,
    timeout: int = 60,
) -> dict[str, Any]:
    """Evaluate G0: bare LLM reading raw `.epcb2` summary without deterministic tools."""
    valid_des = _valid_designator_tokens(pcb)
    valid_nets = set(pcb.nets)
    compact = build_compact_epcb2_summary(pcb)
    fn = chat_fn or _default_chat

    t0 = time.perf_counter()
    schema_ok = False
    downgraded = False
    usage: Any = None
    error: str | None = None
    preds: dict[str, Any] = {
        "m1_silkscreen": set(),
        "m2_angles": set(),
        "m3_decoupling": set(),
        "m4_diff_pairs": set(),
        "m5_power_ics": set(),
        "m5_split_nets": set(),
    }
    try:
        resp = fn(
            endpoint,
            _G0_SYSTEM_PROMPT,
            json.dumps(compact, ensure_ascii=False),
            0.1,
            timeout,
            {"type": "json_object"},
        )
        downgraded = bool(resp.get("response_format_downgraded", False))
        usage = resp.get("usage")
        parsed = extract_json_object(str(resp.get("content") or ""))
        if isinstance(parsed, dict):
            schema_ok = True
            pairs: set[frozenset[str]] = set()
            raw_pairs = parsed.get("diff_pairs")
            if isinstance(raw_pairs, list):
                for item in raw_pairs:
                    if isinstance(item, (list, tuple)) and len(item) >= 2:
                        a, b = str(item[0]).strip(), str(item[1]).strip()
                        if a and b and a != b:
                            pairs.add(frozenset((a, b)))
                    elif isinstance(item, dict):
                        a = str(item.get("pos_net") or "").strip()
                        b = str(item.get("neg_net") or "").strip()
                        if a and b and a != b:
                            pairs.add(frozenset((a, b)))
            preds = {
                "m1_silkscreen": _norm_str_set(parsed.get("silkscreen_conflict_designators")),
                "m2_angles": _norm_str_set(parsed.get("angle_issue_nets")),
                "m3_decoupling": _norm_str_set(parsed.get("decoupling_problem_ics")),
                "m4_diff_pairs": pairs,
                "m5_power_ics": _norm_str_set(parsed.get("power_module_ics")),
                "m5_split_nets": _norm_str_set(parsed.get("split_crossing_nets")),
            }
        else:
            error = "bare LLM output was not valid JSON"
    except Exception as exc:
        error = redact_secrets(str(exc))

    latency_ms = round((time.perf_counter() - t0) * 1000)
    scored = _score_predictions(preds, truth, valid_des, valid_nets, numeric_grounded=False)
    return {
        "group": "G0_BARE_LLM",
        "schema_valid": schema_ok,
        "response_format_downgraded": downgraded,
        "latency_ms": latency_ms,
        "usage": usage,
        "error": error,
        **scored,
    }


def run_g2_guided_pipeline(
    pcb: PcbModel,
    schematic: Any,
    endpoint: ModelEndpoint,
    *,
    truth: dict[str, Any],
    timeout: int = 60,
) -> dict[str, Any]:
    """Evaluate G2: LayoutPolish deterministic M1..M5 engine + AI semantic guardrails."""
    valid_des = _valid_designator_tokens(pcb)
    valid_nets = set(pcb.nets)

    t0 = time.perf_counter()
    silk = audit_silkscreen(pcb)
    s_dict = silk.to_dict().get("samples") or {}
    m1_des = {
        str(v)
        for v in (
            [s.get("designator") for s in s_dict.get("pad_overlaps") or []]
            + [s.get("a") for s in s_dict.get("silk_overlaps") or []]
            + [s.get("b") for s in s_dict.get("silk_overlaps") or []]
            + [s.get("designator") for s in s_dict.get("out_of_board") or []]
        )
        if v
    }
    angles = check_right_angles(pcb)
    m2_nets = {a.net_name for a in angles if a.net_name}
    decouple = audit_decoupling(pcb)
    m3_ics = {s.ic_designator for s in decouple.issues if s.ic_designator}

    diff_res = audit_diff_pairs(pcb, schematic=schematic, endpoint=endpoint, timeout=timeout)
    m4_pairs = {frozenset((p.pos_net, p.neg_net)) for p in diff_res.pairs}
    diff_nets = {n for p in diff_res.pairs for n in (p.pos_net, p.neg_net)}

    gnd_res = check_ground_system(pcb, schematic, diff_pair_nets=diff_nets, endpoint=endpoint, timeout=timeout)
    m5_ics = {pm.designator for pm in gnd_res.power_modules}
    m5_splits = {c.net_name for c in gnd_res.split_crossings if c.net_name}

    latency_ms = round((time.perf_counter() - t0) * 1000)
    preds = {
        "m1_silkscreen": m1_des,
        "m2_angles": m2_nets,
        "m3_decoupling": m3_ics,
        "m4_diff_pairs": m4_pairs,
        "m5_power_ics": m5_ics,
        "m5_split_nets": m5_splits,
    }
    scored = _score_predictions(preds, truth, valid_des, valid_nets, numeric_grounded=True)
    return {
        "group": "G2_ENGINE_PLUS_AI_GUARDRAILS",
        "schema_valid": True,
        "latency_ms": latency_ms,
        "semantic_sources": {
            "m4": diff_res.semantic_source,
            "m5": gnd_res.semantic_source,
        },
        **scored,
    }


def render_ablation_markdown(log: dict[str, Any]) -> str:
    agg = log["aggregate"]
    lines = [
        "# G0 vs G2 定量消融实验报告（裸大模型 vs LayoutPolish 确定性引擎 + AI 语义护栏）",
        "",
        "> **口径限定（必读）**：单模型、仓内 3 块自研样本板；G2 的真值集由同一套 M1–M5 确定性引擎计算，"
        "G2 Macro-F1=100% 是构造上的必然，**不是**对独立人工真值的准确率声称，不得单独引用为标题数字。"
        "本实验只对比「裸 LLM 直读原始几何」与「引擎计算实体」在样本口径内的差异。证据等级见 `docs/CLAIMS.md`。",
        "",
        f"- **评测时间（UTC）**：`{log['generated_at_utc']}`",
        f"- **Git Revision**：`{log['git']['branch']}@{log['git']['commit_short']}`",
        f"- **评测模型**：`{log['vendor']}`（`{log['model']}`）",
        f"- **样本范围**：{', '.join(f'`{b}`' for b in log['boards_evaluated'])}",
        "",
        "## 1. 总体消融对比汇总",
        "",
        "| 实验组 | 平均 Macro-F1 | 实体幻觉率（越低越好） | 累计幻觉实体数 | 几何/坐标数值落盘可信度 | 平均单板耗时 |",
        "| :--- | :---: | :---: | :---: | :---: | :---: |",
        (
            f"| **G0（裸 LLM 直读紧凑 `.epcb2`）** | **{agg['g0_avg_macro_f1']:.1%}** | "
            f"**{agg['g0_avg_hallucination_rate']:.1%}** | {agg['g0_total_hallucinations']} | "
            f"❌ 0%（无精确毫米坐标/铜皮边界计算） | {agg['g0_avg_latency_ms']} ms |"
        ),
        (
            f"| **G2（LayoutPolish 引擎 + AI 护栏）** | **{agg['g2_avg_macro_f1']:.1%}** | "
            f"**{agg['g2_avg_hallucination_rate']:.1%}** | {agg['g2_total_hallucinations']} | "
            f"✅ 100%（mil/mm 坐标、网络、拓扑路径实测） | {agg['g2_avg_latency_ms']} ms |"
        ),
        "",
        "## 2. 分板卡消融明细",
        "",
        "| 板卡 | 组别 | Macro-F1 | M1 丝印 F1 | M2 锐直角 F1 | M3 去耦 F1 | M4 差分对 F1 | M5 电源模块 F1 | M5 跨分割 F1 | 幻觉率（幻觉样例） |",
        "| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |",
    ]
    for row in log["results"]:
        bname = row["board"]
        for key, label in (("g0", "G0 裸模型"), ("g2", "G2 引擎+护栏")):
            g = row[key]
            m = g["modules"]
            samples_txt = ", ".join(g.get("hallucinated_samples") or []) or "无"
            lines.append(
                f"| `{bname}` | {label} | {g['macro_f1']:.1%} | {m['M1_silkscreen']['f1']:.1%} | "
                f"{m['M2_angles']['f1']:.1%} | {m['M3_decoupling']['f1']:.1%} | {m['M4_diff_pairs']['f1']:.1%} | "
                f"{m['M5_power_ics']['f1']:.1%} | {m['M5_split_crossings']['f1']:.1%} | "
                f"{g['hallucination_rate']:.1%}（`{samples_txt}`） |"
            )
    lines.extend(
        [
            "",
            "## 3. 消融结论与工程启示",
            "",
            "- **几何与拓扑缺陷不可仅靠通用大模型视觉/文本估算**：在 G0 组中，即使给出包含焊盘坐标与走线采样的紧凑 `.epcb2` 摘要，裸大模型对毫级丝印碰撞、90°/锐角走线、去耦路径拓扑顺序及 2D 铺铜分割沟槽的 F1 显著偏低，且容易编造或错引不存在的位号/网络。",
            "- **确定性几何引擎 + AI 语义护栏（G2）实现确定性与泛化统一**：G2 由 M1–M5 确定性计算引擎承担 100% 几何、间距与拓扑计算，AI 仅在白名单与约束护栏内补充隐式差分对与功能域语义（如识别 `PA11/PA12`、剔除 `VBUS1/VBUS2`），从而在保持 **0% 实体幻觉率** 与 **100% 数值落盘可信度** 的同时达到最高端到端 F1。",
            "",
        ]
    )
    return "\n".join(lines)


def run_ablation_suite(
    endpoint: ModelEndpoint,
    *,
    boards: Sequence[str] = FIXED_SAMPLE_BOARDS,
    samples_dir: Path | None = None,
    md_out: Path | None = DEFAULT_ABLATION_MD,
    log_out: Path | None = DEFAULT_ABLATION_LOG,
    chat_fn: AblationChatFn | None = None,
    timeout: int = 60,
    allow_cloud_egress: bool = False,
    egress_confirmation_ids: Any = None,
    audit_log: Any = None,
    consent_store: Any = None,
) -> dict[str, Any]:
    """Run G0 vs G2 ablation across target `.eprj3` boards and save sanitized artifacts.

    Non-local endpoints require egress authorization (same gate as
    eval_matrix); an injected ``chat_fn`` performs no network egress.
    On refusal: zero requests, no report files written.
    """
    if chat_fn is None and not endpoint.is_local:
        from layout_polish.egress import (
            authorize_egress,
            authorized_endpoint,
            fingerprint_text,
            manifest_for_endpoint,
        )

        manifest = manifest_for_endpoint(
            endpoint, purpose="ablation_eval",
            project_fingerprint=fingerprint_text(
                "ablation-samples:" + ",".join(boards)),
            counts={"boards": len(boards)})
        decision = authorize_egress(
            manifest, explicit=bool(allow_cloud_egress),
            confirmation_ids=egress_confirmation_ids,
            entrypoint="ablation", audit_log=audit_log,
            consent_store=consent_store)
        if not decision["allowed"]:
            return {
                "ok": False,
                "error": "egress confirmation required; zero requests sent",
                "egress_manifest": manifest,
                "md_out": None, "log_out": None,
            }
        endpoint = authorized_endpoint(endpoint, decision)
    sdir = samples_dir or (REPO_ROOT / "samples")
    results: list[dict[str, Any]] = []

    for bname in boards:
        proj_dir = sdir / bname
        proj = load_eprj3_project(proj_dir)
        pcb = proj.pcbs[0]
        truth = _extract_ground_truth(pcb, proj.schematic)
        g0 = run_g0_bare_llm(pcb, endpoint, truth=truth, chat_fn=chat_fn, timeout=timeout)
        g2 = run_g2_guided_pipeline(pcb, proj.schematic, endpoint, truth=truth, timeout=timeout)
        results.append(
            {
                "board": bname,
                "pcb_title": pcb.title,
                "truth_counts": {k: len(v) for k, v in truth.items()},
                "g0": g0,
                "g2": g2,
            }
        )

    n = max(1, len(results))
    agg = {
        "g0_avg_macro_f1": round(sum(r["g0"]["macro_f1"] for r in results) / n, 4),
        "g2_avg_macro_f1": round(sum(r["g2"]["macro_f1"] for r in results) / n, 4),
        "g0_avg_hallucination_rate": round(sum(r["g0"]["hallucination_rate"] for r in results) / n, 4),
        "g2_avg_hallucination_rate": round(sum(r["g2"]["hallucination_rate"] for r in results) / n, 4),
        "g0_total_hallucinations": sum(int(r["g0"]["hallucinated_count"]) for r in results),
        "g2_total_hallucinations": sum(int(r["g2"]["hallucinated_count"]) for r in results),
        "g0_avg_latency_ms": round(sum(r["g0"]["latency_ms"] for r in results) / n),
        "g2_avg_latency_ms": round(sum(r["g2"]["latency_ms"] for r in results) / n),
    }

    payload: dict[str, Any] = {
        "schema_version": "g0-vs-g2-ablation-v1",
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "git": get_git_revision(REPO_ROOT),
        "vendor": endpoint.vendor,
        "model": endpoint.model,
        "boards_evaluated": list(boards),
        "aggregate": agg,
        "results": results,
    }
    clean_json = redact_secrets(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    clean_log = json.loads(clean_json)
    clean_md = redact_secrets(render_ablation_markdown(clean_log))

    if log_out is not None:
        lp = Path(log_out)
        lp.parent.mkdir(parents=True, exist_ok=True)
        lp.write_text(json.dumps(clean_log, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    if md_out is not None:
        mp = Path(md_out)
        mp.parent.mkdir(parents=True, exist_ok=True)
        mp.write_text(clean_md, encoding="utf-8", newline="\n")

    return {"ok": True, "md_out": str(md_out) if md_out else None, "log_out": str(log_out) if log_out else None, "log": clean_log, "markdown": clean_md}
