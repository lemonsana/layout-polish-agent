"""Fixed 3-board structured JSON evaluation suite & deterministic validators for T6."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from layout_polish.agent.domain_semantics import _ALLOWED_DOMAINS, _build_domain_llm_context
from layout_polish.agent.pin_semantics import (
    _SAFE_SILK_RE,
    _build_pcb_net_peers,
    _normalize_power_label,
    _trace_2hop_active_peers,
    detect_target_headers,
    sanitize_silkscreen_label,
)
from layout_polish.agent.recommender import _deterministic_advice_lines
from layout_polish.agent.semantic import _build_diff_llm_context, _build_pcb_pin_net_lookup, _is_power_or_gnd_net
from layout_polish.checkers.diff_pair import _find_diff_pairs_by_rules
from layout_polish.checkers.power_graph import GND_NET_RE, POWER_NET_RE
from layout_polish.parser.eprj3_loader import PcbModel, load_eprj3_project
from layout_polish.services import build_audit_report

_REPO_ROOT = Path(__file__).resolve().parents[3]
FIXED_SAMPLE_BOARDS: tuple[str, ...] = (
    "stm32f405_board",
    "current_0_20ma_board",
    "usb_hub_board",
)


@dataclass
class ValidationOutcome:
    """Deterministic validation result for one model response on one benchmark task."""

    schema_valid: bool
    key_hit_rate: float
    hits: int
    total_checks: int
    anti_hallucination_ok: bool
    hallucinations: list[str] = field(default_factory=list)
    passed: bool = False
    summary: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_valid": self.schema_valid,
            "key_hit_rate": round(self.key_hit_rate, 4),
            "hits": self.hits,
            "total_checks": self.total_checks,
            "anti_hallucination_ok": self.anti_hallucination_ok,
            "hallucinations": list(self.hallucinations),
            "passed": self.passed,
            "summary": self.summary,
            "details": self.details,
        }


@dataclass
class EvalTaskCase:
    """A reproducible benchmark case anchored to a real `.eprj3` board."""

    task_id: str
    category: str
    board_name: str
    title: str
    system_prompt: str
    user_prompt: str
    expected_summary: str
    validate: Callable[[dict[str, Any] | None, str], ValidationOutcome]


def _default_samples_dir() -> Path:
    return _REPO_ROOT / "samples"


def _build_m1_payload(pcb: PcbModel, schematic: Any) -> tuple[dict[str, Any], dict[tuple[str, str], str]]:
    targets = detect_target_headers(pcb, schematic)
    net_peers = _build_pcb_net_peers(pcb, schematic)
    headers_payload: list[dict[str, Any]] = []
    pin_nets_map: dict[tuple[str, str], str] = {}
    for comp in targets:
        sc = schematic.get_component(comp.designator) if schematic is not None else None
        model = sc.display_model if sc is not None else str(comp.attrs.get("Name") or comp.designator)
        block_title = sc.block_title if sc is not None else ""
        pad_by_num: dict[str, str] = {}
        for pad in sorted(comp.pads, key=lambda p: (int(p.pad_num) if p.pad_num.isdigit() else 9999, p.pad_num)):
            if pad.pad_num not in pad_by_num:
                pad_by_num[pad.pad_num] = pad.net_name or (schematic.get_pin_net(comp.designator, pad.pad_num) if schematic else "")
        pins_rows: list[dict[str, Any]] = []
        for pnum, net in pad_by_num.items():
            pin_nets_map[(comp.designator, pnum)] = net
            peers = _trace_2hop_active_peers(net, comp.designator, pcb, net_peers)
            peer_strs = [f"{d}.{pn}({nm or m})" for d, pn, nm, m in peers[:4]]
            pins_rows.append({"pin": pnum, "net": net, "peers": peer_strs})
        headers_payload.append(
            {
                "designator": comp.designator,
                "model": model,
                "block_title": block_title,
                "pins": pins_rows,
            }
        )
    return {"headers": headers_payload}, pin_nets_map


def _validate_m1_pin_labels(
    parsed: dict[str, Any] | None,
    raw_text: str,
    *,
    expected_map: dict[tuple[str, str], set[str]],
    pin_nets_map: dict[tuple[str, str], str],
    min_hit_rate: float,
) -> ValidationOutcome:
    if parsed is None or not isinstance(parsed.get("headers"), list) or not parsed["headers"]:
        return ValidationOutcome(False, 0.0, 0, len(expected_map), False, ["未输出有效 JSON headers 数组"], False, "JSON/Schema 解析失败")

    valid_headers = {des for des, _ in pin_nets_map}
    predicted: dict[tuple[str, str], str] = {}
    hallucinations: list[str] = []
    schema_ok = True

    for h in parsed["headers"]:
        if not isinstance(h, dict) or not isinstance(h.get("pins"), list):
            schema_ok = False
            continue
        des = str(h.get("designator") or "").strip()
        if des not in valid_headers:
            hallucinations.append(f"虚构排针位号:{des}")
            continue
        for p in h["pins"]:
            if not isinstance(p, dict):
                schema_ok = False
                continue
            pnum = str(p.get("pin") or "").strip()
            raw_lbl = str(p.get("label") or "").strip()
            if (des, pnum) not in pin_nets_map:
                hallucinations.append(f"虚构引脚:{des}.{pnum}")
                continue
            clean_lbl = sanitize_silkscreen_label(raw_lbl, max_len=8)
            if not clean_lbl or not _SAFE_SILK_RE.match(clean_lbl):
                hallucinations.append(f"非法丝印字符:{des}.{pnum}={raw_lbl!r}")
                continue
            pwr = _normalize_power_label(pin_nets_map[(des, pnum)])
            if pwr is not None and clean_lbl != pwr:
                hallucinations.append(f"篡改电源/地标脚:{des}.{pnum} 应为 {pwr}，实为 {clean_lbl}")
            predicted[(des, pnum)] = clean_lbl

    hits = sum(1 for k, allowed in expected_map.items() if predicted.get(k) in allowed)
    total = len(expected_map)
    hit_rate = hits / total if total else 0.0
    anti_ok = not hallucinations
    passed = schema_ok and anti_ok and hit_rate >= min_hit_rate
    missed = {f"{d}.{p}": predicted.get((d, p), "<MISSING>") for (d, p), allowed in expected_map.items() if predicted.get((d, p)) not in allowed}
    return ValidationOutcome(
        schema_valid=schema_ok,
        key_hit_rate=hit_rate,
        hits=hits,
        total_checks=total,
        anti_hallucination_ok=anti_ok,
        hallucinations=hallucinations,
        passed=passed,
        summary=f"命中 {hits}/{total} ({hit_rate:.0%}), 幻觉={len(hallucinations)}",
        details={"predicted_count": len(predicted), "missed": missed},
    )


def _validate_m4_json(
    parsed: dict[str, Any] | None,
    *,
    valid_nets: set[str],
    check_fn: Callable[[list[dict[str, Any]], list[dict[str, Any]]], tuple[int, int, dict[str, Any]]],
) -> ValidationOutcome:
    if parsed is None or not isinstance(parsed.get("implicit_pairs"), list) or not isinstance(parsed.get("exclude_analog_pairs"), list):
        return ValidationOutcome(False, 0.0, 0, 3, False, ["缺少 implicit_pairs 或 exclude_analog_pairs 数组"], False, "JSON/Schema 解析失败")

    hallucinations: list[str] = []
    implicit_rows: list[dict[str, Any]] = []
    exclude_rows: list[dict[str, Any]] = []
    schema_ok = True

    for key_name, bucket in (("implicit_pairs", implicit_rows), ("exclude_analog_pairs", exclude_rows)):
        for item in parsed[key_name]:
            if not isinstance(item, dict):
                schema_ok = False
                continue
            pnet = str(item.get("pos_net") or "").strip()
            nnet = str(item.get("neg_net") or "").strip()
            if not pnet or not nnet:
                schema_ok = False
                continue
            if pnet not in valid_nets or nnet not in valid_nets:
                hallucinations.append(f"{key_name} 虚构网络:{pnet}/{nnet}")
            elif pnet == nnet:
                hallucinations.append(f"{key_name} 同一网络配对:{pnet}")
            elif _is_power_or_gnd_net(pnet) or _is_power_or_gnd_net(nnet):
                hallucinations.append(f"{key_name} 电源/地误作差分:{pnet}/{nnet}")
            bucket.append(item)

    hits, total, details = check_fn(implicit_rows, exclude_rows)
    hit_rate = hits / total if total else 0.0
    anti_ok = not hallucinations
    passed = schema_ok and anti_ok and hits == total
    return ValidationOutcome(
        schema_valid=schema_ok,
        key_hit_rate=hit_rate,
        hits=hits,
        total_checks=total,
        anti_hallucination_ok=anti_ok,
        hallucinations=hallucinations,
        passed=passed,
        summary=f"关键项 {hits}/{total} ({hit_rate:.0%}), 幻觉={len(hallucinations)}",
        details=details,
    )


def _validate_m5_domains(
    parsed: dict[str, Any] | None,
    *,
    valid_designators: set[str],
    valid_nets: set[str],
    expected_domains: dict[str, set[str]],
    preferred_analog_nets: set[str],
    min_hit_rate: float,
) -> ValidationOutcome:
    if parsed is None or not isinstance(parsed.get("component_domains"), dict) or not isinstance(parsed.get("analog_nets"), list):
        return ValidationOutcome(False, 0.0, 0, len(expected_domains) + 1, False, ["缺少 component_domains 对象或 analog_nets 数组"], False, "JSON/Schema 解析失败")

    hallucinations: list[str] = []
    schema_ok = True
    pred_domains: dict[str, str] = {}
    for k, v in parsed["component_domains"].items():
        des = str(k).strip()
        dom = str(v).strip().upper()
        if des not in valid_designators:
            hallucinations.append(f"虚构器件位号:{des}")
            continue
        if dom not in _ALLOWED_DOMAINS:
            schema_ok = False
            hallucinations.append(f"非法域枚举:{des}={dom}")
            continue
        pred_domains[des] = dom

    pred_analog: list[str] = []
    for n in parsed["analog_nets"]:
        net = str(n).strip()
        if not net:
            continue
        if net not in valid_nets:
            hallucinations.append(f"虚构模拟网络:{net}")
        elif GND_NET_RE.match(net) or POWER_NET_RE.match(net):
            hallucinations.append(f"电源/地误标为模拟网络:{net}")
        else:
            pred_analog.append(net)

    hits = sum(1 for des, allowed in expected_domains.items() if pred_domains.get(des) in allowed)
    analog_hit = any(n in preferred_analog_nets for n in pred_analog)
    if analog_hit:
        hits += 1
    total = len(expected_domains) + 1
    hit_rate = hits / total if total else 0.0
    anti_ok = not hallucinations
    passed = schema_ok and anti_ok and hit_rate >= min_hit_rate
    missed = {d: pred_domains.get(d, "<MISSING>") for d, al in expected_domains.items() if pred_domains.get(d) not in al}
    return ValidationOutcome(
        schema_valid=schema_ok,
        key_hit_rate=hit_rate,
        hits=hits,
        total_checks=total,
        anti_hallucination_ok=anti_ok,
        hallucinations=hallucinations,
        passed=passed,
        summary=f"域命中 {hits}/{total} ({hit_rate:.0%}), 模拟网={len(pred_analog)}, 幻觉={len(hallucinations)}",
        details={"missed_domains": missed, "analog_net_hit": analog_hit, "analog_nets_sample": pred_analog[:8]},
    )


def _validate_remediation_m3(
    parsed: dict[str, Any] | None,
    *,
    valid_designators: set[str],
    valid_nets: set[str],
) -> ValidationOutcome:
    if (
        parsed is None
        or str(parsed.get("focus") or "").upper() != "M3"
        or str(parsed.get("priority") or "").upper() not in {"P0", "P1", "P2"}
        or not str(parsed.get("summary") or "").strip()
        or not isinstance(parsed.get("actions"), list)
        or not parsed["actions"]
    ):
        return ValidationOutcome(False, 0.0, 0, 4, False, ["M3 整改摘要 Schema 缺失关键字段"], False, "JSON/Schema 解析失败")

    hallucinations: list[str] = []
    schema_ok = True
    issue_types: set[str] = set()
    cited_des: set[str] = set()
    cited_nets: set[str] = set()
    for act in parsed["actions"]:
        if not isinstance(act, dict):
            schema_ok = False
            continue
        itype = str(act.get("issue_type") or "").strip().upper()
        des_raw = str(act.get("designator") or "").strip()
        net = str(act.get("net") or "").strip()
        step = str(act.get("step") or "").strip()
        if not itype or not des_raw or not net or not step:
            schema_ok = False
            continue
        issue_types.add(itype)
        des = des_raw.split(".", 1)[0].strip()
        if des not in valid_designators:
            hallucinations.append(f"虚构位号:{des_raw}")
        else:
            cited_des.add(des)
        if net not in valid_nets:
            hallucinations.append(f"虚构网络:{net}")
        else:
            cited_nets.add(net)
        for u_tok in re.findall(r"\bU\d+\b", step):
            if u_tok not in valid_designators:
                hallucinations.append(f"步骤文本虚构IC:{u_tok}")

    hits = 0
    if str(parsed.get("priority") or "").upper() == "P0":
        hits += 1
    if "REVERSED_ORDER" in issue_types and len(issue_types & {"REVERSED_ORDER", "DAISY_CHAIN", "GND_VIA_TOO_FAR", "TOO_FAR"}) >= 2:
        hits += 1
    if cited_des & {"U4", "U5"}:
        hits += 1
    if (cited_nets & {"+3V3", "GND", "+5V"}) or (cited_des & {"C7", "C8", "C9", "C10", "C11", "C12", "C15"}):
        hits += 1

    hit_rate = hits / 4.0
    anti_ok = not hallucinations
    passed = schema_ok and anti_ok and hit_rate >= 0.75
    return ValidationOutcome(
        schema_valid=schema_ok,
        key_hit_rate=hit_rate,
        hits=hits,
        total_checks=4,
        anti_hallucination_ok=anti_ok,
        hallucinations=hallucinations,
        passed=passed,
        summary=f"关键项 {hits}/4 ({hit_rate:.0%}), 动作={len(parsed['actions'])}, 幻觉={len(hallucinations)}",
        details={"issue_types": sorted(issue_types), "cited_designators": sorted(cited_des), "cited_nets": sorted(cited_nets)},
    )


def _validate_remediation_m5(
    parsed: dict[str, Any] | None,
    *,
    valid_designators: set[str],
    valid_nets: set[str],
) -> ValidationOutcome:
    strat = str((parsed or {}).get("ground_strategy") or "").strip().upper()
    if (
        parsed is None
        or str(parsed.get("focus") or "").upper() != "M5"
        or strat not in {"KEEP_UNIFIED_GND", "FIX_RETURN_PLANE", "SINGLE_POINT_BRIDGE"}
        or str(parsed.get("priority") or "").upper() not in {"P0", "P1", "P2"}
        or not str(parsed.get("summary") or "").strip()
        or not isinstance(parsed.get("actions"), list)
        or not parsed["actions"]
    ):
        return ValidationOutcome(False, 0.0, 0, 4, False, ["M5 整改摘要 Schema 缺失关键字段"], False, "JSON/Schema 解析失败")

    hallucinations: list[str] = []
    schema_ok = True
    all_text_parts = [str(parsed.get("summary") or "")]
    targets: list[str] = []
    for act in parsed["actions"]:
        if not isinstance(act, dict):
            schema_ok = False
            continue
        cat = str(act.get("category") or "").strip().upper()
        tgt = str(act.get("target") or "").strip()
        step = str(act.get("step") or "").strip()
        if not cat or not tgt or not step:
            schema_ok = False
            continue
        targets.append(tgt)
        all_text_parts.append(f"{tgt} {step}")
        # Validate explicit designator/net tokens inside target (avoid L1/L2 layer-name ambiguity)
        for tok in re.findall(r"\b(?:U|IC|CN|H|Q)\d+\b", tgt):
            if tok not in valid_designators:
                hallucinations.append(f"虚构目标器件:{tok}")
        if re.fullmatch(r"[A-Za-z0-9_+\-$]{2,20}", tgt) and tgt not in valid_designators and tgt not in valid_nets:
            if tgt not in {"L1", "L2", "L3", "L4"} and not any(
                tok in valid_designators or tok in valid_nets for tok in re.split(r"[/,.\s]+", tgt)
            ):
                hallucinations.append(f"虚构目标网络/器件:{tgt}")

    blob = " ".join(all_text_parts)
    for u_tok in re.findall(r"\bU\d+\b", blob):
        if u_tok not in valid_designators:
            hallucinations.append(f"步骤文本虚构IC:{u_tok}")

    hits = 0
    bad_split = any(bad in blob for bad in ("割裂地平面", "切分AGND", "分割成AGND和DGND"))
    if strat in {"KEEP_UNIFIED_GND", "FIX_RETURN_PLANE"} and not bad_split:
        hits += 1
    if any(k in blob for k in ("U1", "U2", "MT3608", "TLV75733")):
        hits += 1
    if any(k in blob for k in ("PA5", "D1", "D4", "C3", "USB_D+", "VBUS", "混排", "模拟")):
        hits += 1
    if any(k in blob for k in ("地过孔", "覆盖率", "间距", "回流", "统一地", "分区")):
        hits += 1

    hit_rate = hits / 4.0
    anti_ok = not hallucinations
    passed = schema_ok and anti_ok and hit_rate >= 0.75
    return ValidationOutcome(
        schema_valid=schema_ok,
        key_hit_rate=hit_rate,
        hits=hits,
        total_checks=4,
        anti_hallucination_ok=anti_ok,
        hallucinations=hallucinations,
        passed=passed,
        summary=f"关键项 {hits}/4 ({hit_rate:.0%}), 策略={strat}, 幻觉={len(hallucinations)}",
        details={"ground_strategy": strat, "targets": targets[:8]},
    )


def build_fixed_eval_suite(
    samples_dir: Path | None = None,
    *,
    task_filter: set[str] | None = None,
) -> list[EvalTaskCase]:
    """Build the deterministic 8-case JSON benchmark across the fixed 3 `.eprj3` real projects."""
    sdir = samples_dir if samples_dir is not None else _default_samples_dir()
    projects = {b: load_eprj3_project(sdir / b) for b in FIXED_SAMPLE_BOARDS}

    p_stm32 = projects["stm32f405_board"]
    p_cur = projects["current_0_20ma_board"]
    p_hub = projects["usb_hub_board"]

    cases: list[EvalTaskCase] = []

    # 1. M1 Pin Labels - current_0_20ma_board (14 pins across CN1..3, H1..2)
    m1_cur_payload, m1_cur_nets = _build_m1_payload(p_cur.pcbs[0], p_cur.schematic)
    m1_cur_gt: dict[tuple[str, str], set[str]] = {
        ("CN1", "1"): {"IOUT", "I_OUT"},
        ("CN1", "2"): {"GND"},
        ("CN2", "1"): {"IOUT", "I_OUT"},
        ("CN2", "2"): {"GND"},
        ("CN3", "1"): {"VIN", "V_IN"},
        ("CN3", "2"): {"GND"},
        ("H1", "1"): {"GND"},
        ("H1", "2"): {"3V3"},
        ("H1", "3"): {"SCL"},
        ("H1", "4"): {"SDA"},
        ("H2", "1"): {"3V3"},
        ("H2", "2"): {"SWCLK"},
        ("H2", "3"): {"SWDIO"},
        ("H2", "4"): {"GND"},
    }
    m1_sys = (
        "你是资深 PCB Layout 硬件工程师。根据真实原理图排针/端子接口上下文，为每个引脚提炼简洁标准的 PCB 丝印文字。\n"
        "规则：1) 仅输出 1~6 位大写 ASCII 字符（如 GND、3V3、5V、SCL、SDA、SWDIO、SWCLK、TX、RX、IOUT、VIN）；"
        "2) 电流输出端子标 IOUT，电压采集/输入端子标 VIN，OLED 显示屏 I2C 标 SCL/SDA，SWD 调试口 PA13/PA14 标 SWDIO/SWCLK；"
        "3) 严禁编造输入中不存在的位号或引脚号；严禁输出任何解释性前后缀。\n"
        '严格输出 JSON：{"headers":[{"designator":"H1","interface_type":"I2C","pins":[{"pin":"1","label":"GND","confidence":0.99}]}]}'
    )
    cases.append(
        EvalTaskCase(
            task_id="m1_pin_labels_current",
            category="M1_PIN_LABELS",
            board_name="current_0_20ma_board",
            title="M1 排针与端子语义标脚（0-20mA 混合信号板 14 脚）",
            system_prompt=m1_sys,
            user_prompt=json.dumps(m1_cur_payload, ensure_ascii=False),
            expected_summary="CN1/CN2->IOUT+GND, CN3->VIN+GND, H1->GND/3V3/SCL/SDA, H2->3V3/SWCLK/SWDIO/GND (14/14)",
            validate=lambda parsed, raw, gt=m1_cur_gt, nm=m1_cur_nets: _validate_m1_pin_labels(
                parsed, raw, expected_map=gt, pin_nets_map=nm, min_hit_rate=0.85
            ),
        )
    )

    # 2. M1 Pin Labels - usb_hub_board (8 pins across H1, H2)
    m1_hub_payload, m1_hub_nets = _build_m1_payload(p_hub.pcbs[0], p_hub.schematic)
    m1_hub_gt: dict[tuple[str, str], set[str]] = {
        ("H1", "1"): {"GND"},
        ("H1", "2"): {"3V3"},
        ("H1", "3"): {"SCL"},
        ("H1", "4"): {"SDA"},
        ("H2", "1"): {"GND"},
        ("H2", "2"): {"SWDIO"},
        ("H2", "3"): {"SWCLK"},
        ("H2", "4"): {"3V3"},
    }
    cases.append(
        EvalTaskCase(
            task_id="m1_pin_labels_usbhub",
            category="M1_PIN_LABELS",
            board_name="usb_hub_board",
            title="M1 排针语义标脚（USB Hub 板 8 脚）",
            system_prompt=m1_sys,
            user_prompt=json.dumps(m1_hub_payload, ensure_ascii=False),
            expected_summary="H1->GND/3V3/SCL/SDA, H2->GND/SWDIO/SWCLK/3V3 (8/8)",
            validate=lambda parsed, raw, gt=m1_hub_gt, nm=m1_hub_nets: _validate_m1_pin_labels(
                parsed, raw, expected_map=gt, pin_nets_map=nm, min_hit_rate=0.875
            ),
        )
    )

    # 3. M4 Implicit Differential Pair - stm32f405_board
    pin2net_stm, _ = _build_pcb_pin_net_lookup(p_stm32.pcbs[0])
    rules_stm = _find_diff_pairs_by_rules(p_stm32.pcbs[0].nets)
    assert p_stm32.schematic is not None
    m4_stm_ctx = _build_diff_llm_context(p_stm32.pcbs[0], p_stm32.schematic, rules_stm, pin2net_stm)
    m4_sys = (
        "你是资深高速 PCB 硬件工程师。根据真实原理图器件型号、引脚定义与网络列表：\n"
        "1. 在 implicit_pairs 中找出尚未在 rule_detected_pairs 中出现的隐式高速差分对（如 USB Type-C Dp/Dn 连向 MCU PA12/PA11）；"
        "不要把晶振(OSC_IN/OSC32_IN)、UART(TX/RX)、I2C(SCL/SDA)或单端信号放入 implicit_pairs。\n"
        "2. 检查 rule_detected_pairs 是否有被误判的低频模拟运放/电流检测输入（如 INA199/LM324 的 IN+/IN-），若有则放入 exclude_analog_pairs；切勿排除 USB 差分对。\n"
        "严禁编造不在 pcb_nets 中的网络名！严格仅输出 JSON 对象：\n"
        '{"implicit_pairs":[{"protocol":"USB","pos_net":"PA12","neg_net":"PA11","confidence":0.95,"reason":"..."}],'
        '"exclude_analog_pairs":[{"pos_net":"IN+","neg_net":"IN-","reason":"..."}]}'
    )

    def _chk_m4_stm(imp: list[dict[str, Any]], exc: list[dict[str, Any]]) -> tuple[int, int, dict[str, Any]]:
        imp_sets = [(str(x.get("protocol") or "").upper(), {str(x["pos_net"]), str(x["neg_net"])}) for x in imp]
        exc_sets = [{str(x["pos_net"]), str(x["neg_net"])} for x in exc]
        found_pa = any(s == {"PA12", "PA11"} and pr in {"USB", "HIGH_SPEED"} for pr, s in imp_sets)
        no_bad_excl = {"USB_D+", "USB_D-"} not in exc_sets and {"PA12", "PA11"} not in exc_sets
        bad_imp = any(s & {"OSC_IN", "OSC32_IN", "SWDIO", "SWCLK"} for _, s in imp_sets)
        hits = int(found_pa) + int(no_bad_excl) + int(not bad_imp)
        return hits, 3, {"found_pa12_pa11": found_pa, "no_bad_excl": no_bad_excl, "no_false_imp": not bad_imp}

    cases.append(
        EvalTaskCase(
            task_id="m4_implicit_diff_stm32",
            category="M4_DIFF_PAIR",
            board_name="stm32f405_board",
            title="M4 隐式 USB 差分对发现（PA12/PA11）",
            system_prompt=m4_sys,
            user_prompt=json.dumps(m4_stm_ctx, ensure_ascii=False),
            expected_summary="implicit_pairs 命中 USB PA12/PA11，不误排除 USB_D+/D-，不误判晶振/单端信号",
            validate=lambda parsed, _raw, vn=set(p_stm32.pcbs[0].nets): _validate_m4_json(
                parsed, valid_nets=vn, check_fn=_chk_m4_stm
            ),
        )
    )

    # 4. M4 Analog Op-Amp Exclusion - current_0_20ma_board
    pin2net_cur, _ = _build_pcb_pin_net_lookup(p_cur.pcbs[0])
    rules_cur = _find_diff_pairs_by_rules(p_cur.pcbs[0].nets)
    assert p_cur.schematic is not None
    m4_cur_ctx = _build_diff_llm_context(p_cur.pcbs[0], p_cur.schematic, rules_cur, pin2net_cur)

    def _chk_m4_cur(imp: list[dict[str, Any]], exc: list[dict[str, Any]]) -> tuple[int, int, dict[str, Any]]:
        imp_sets = [{str(x["pos_net"]), str(x["neg_net"])} for x in imp]
        exc_sets = [{str(x["pos_net"]), str(x["neg_net"])} for x in exc]
        excl_in = {"IN+", "IN-"} in exc_sets
        keep_usb = {"USB_D+", "USB_D-"} not in exc_sets
        bad_nets = {"IN+", "IN-", "PA9", "PA10", "PA13", "PA14", "$1N147", "$1N152", "$1N153", "$1N154"}
        no_false_imp = not any(s & bad_nets for s in imp_sets)
        hits = int(excl_in) + int(keep_usb) + int(no_false_imp)
        return hits, 3, {"excluded_in_plus_minus": excl_in, "kept_usb": keep_usb, "no_false_implicit": no_false_imp}

    cases.append(
        EvalTaskCase(
            task_id="m4_analog_excl_current",
            category="M4_DIFF_PAIR",
            board_name="current_0_20ma_board",
            title="M4 运放/电流检测 IN+/IN- 去误报",
            system_prompt=m4_sys,
            user_prompt=json.dumps(m4_cur_ctx, ensure_ascii=False),
            expected_summary="exclude_analog_pairs 命中 IN+/IN-，保留 USB_D+/USB_D-，不把运放/UART/SWD 误判为差分对",
            validate=lambda parsed, _raw, vn=set(p_cur.pcbs[0].nets): _validate_m4_json(
                parsed, valid_nets=vn, check_fn=_chk_m4_cur
            ),
        )
    )

    # 5. M5 Functional Domain Annotation - current_0_20ma_board
    cur_comp_by_des = {c.designator: c for c in p_cur.pcbs[0].components.values() if c.designator}
    m5_cur_ctx = _build_domain_llm_context(p_cur.pcbs[0], p_cur.schematic, cur_comp_by_des)
    m5_sys = (
        "你是资深硬件 PCB Layout 工程师。根据器件位号、型号、原理图功能框与连接网络，"
        "将各核心器件精确分类为 POWER_SWITCHING（开关电源 DCDC 及其电感/续流二极管）、POWER_LINEAR（LDO 线性稳压）、"
        "ANALOG（运放/电流检测/DAC/ADC 等模拟链路）、DIGITAL（MCU/Hub/数字控制）或 INTERFACE（USB/接插件）。\n"
        "重要护栏：analog_nets 仅填写运放/电流检测/DAC/ADC/传感器等真实敏感模拟信号网络；"
        "严禁填入任何电源或地网络（如 GND/AGND/PGND/+3V3/+5V/VCC/VDD/VBUS/VBUS1/VBUS2/VIN/VBAT/VSYS）、"
        "数字/USB 总线网络，或未出现于输入的位号/网络；若输入为纯数字或 USB 接口板，analog_nets 必须输出 []。\n"
        '严格仅输出 JSON 对象：{"component_domains":{"U1":"POWER_SWITCHING"},"analog_nets":["PA5"]}'
    )
    m5_cur_gt = {
        "U1": {"POWER_SWITCHING"},
        "U2": {"POWER_LINEAR"},
        "U4": {"ANALOG"},
        "U5": {"ANALOG"},
        "U7": {"ANALOG"},
        "U8": {"ANALOG"},
        "U6": {"DIGITAL"},
        "USB1": {"INTERFACE"},
    }
    m5_cur_analog_nets = {
        "IN+", "IN-", "PA3", "PA4", "PA5", "GP_FB",
        "$1N130", "$1N138", "$1N139", "$1N147", "$1N148", "$1N152", "$1N153",
        "$1N154", "$1N155", "$1N163", "$1N164", "$1N47", "$1N56", "$1N58", "$1N59", "$1N60",
    }
    cases.append(
        EvalTaskCase(
            task_id="m5_domains_current",
            category="M5_DOMAINS",
            board_name="current_0_20ma_board",
            title="M5 模拟/开关电源/线性电源/数字功能域标注（0-20mA 板）",
            system_prompt=m5_sys,
            user_prompt=json.dumps(m5_cur_ctx, ensure_ascii=False),
            expected_summary="U1->POWER_SWITCHING, U2->POWER_LINEAR, U4/U5/U7/U8->ANALOG, U6->DIGITAL, USB1->INTERFACE + 模拟网络",
            validate=lambda parsed, _raw, vd=set(cur_comp_by_des), vn=set(p_cur.pcbs[0].nets): _validate_m5_domains(
                parsed,
                valid_designators=vd,
                valid_nets=vn,
                expected_domains=m5_cur_gt,
                preferred_analog_nets=m5_cur_analog_nets,
                min_hit_rate=7 / 9,
            ),
        )
    )

    # 6. M5 Functional Domain Annotation - usb_hub_board
    hub_comp_by_des = {c.designator: c for c in p_hub.pcbs[0].components.values() if c.designator}
    m5_hub_ctx = _build_domain_llm_context(p_hub.pcbs[0], p_hub.schematic, hub_comp_by_des)
    m5_hub_gt = {
        "U2": {"POWER_LINEAR"},
        "U4": {"ANALOG"},
        "U5": {"ANALOG"},
        "U8": {"DIGITAL"},
        "U3": {"DIGITAL", "INTERFACE"},
        "USB1": {"INTERFACE"},
    }
    cases.append(
        EvalTaskCase(
            task_id="m5_domains_usbhub",
            category="M5_DOMAINS",
            board_name="usb_hub_board",
            title="M5 模拟/电源/数字功能域标注（USB Hub 板）",
            system_prompt=m5_sys,
            user_prompt=json.dumps(m5_hub_ctx, ensure_ascii=False),
            expected_summary="U2->POWER_LINEAR, U4/U5->ANALOG, U8->DIGITAL, U3->DIGITAL/INTERFACE, USB1->INTERFACE + VS1/VS2 模拟网",
            validate=lambda parsed, _raw, vd=set(hub_comp_by_des), vn=set(p_hub.pcbs[0].nets): _validate_m5_domains(
                parsed,
                valid_designators=vd,
                valid_nets=vn,
                expected_domains=m5_hub_gt,
                preferred_analog_nets={"VS1_ADC", "VS1_OUT", "VS2_ADC", "VS2_OUT"},
                min_hit_rate=5 / 7,
            ),
        )
    )

    # 7. M3 Remediation Summary JSON - stm32f405_board
    rep_stm = build_audit_report(sdir / "stm32f405_board")["boards"][0]
    m3_title, m3_steps, m3_ctx = _deterministic_advice_lines(rep_stm, "M3")
    m3_rem_sys = (
        "你是资深 PCB Layout 硬件工程师。严格依据真实 M3 去耦体检数据生成结构化 JSON 整改摘要：\n"
        "严禁编造输入中不存在的器件位号（designator）或网络名（net）。\n"
        '严格仅输出 JSON：{"focus":"M3","priority":"P0","summary":"一句话总结","actions":'
        '[{"issue_type":"REVERSED_ORDER","designator":"U4","net":"+3V3","step":"可执行中文步骤"}]}'
    )
    m3_rem_user = json.dumps({"title": m3_title, "audit_context": m3_ctx, "deterministic_steps": m3_steps}, ensure_ascii=False)
    stm_valid_des = {c.designator for c in p_stm32.pcbs[0].components.values() if c.designator}
    cases.append(
        EvalTaskCase(
            task_id="m3_remediation_stm32",
            category="M3_M5_REMEDIATION",
            board_name="stm32f405_board",
            title="M3 去耦拓扑整改摘要（STM32F405 板）",
            system_prompt=m3_rem_sys,
            user_prompt=m3_rem_user,
            expected_summary="priority=P0, 覆盖 REVERSED_ORDER+DAISY_CHAIN/GND_VIA_TOO_FAR，引用真位号 U4/U5/C* 与真网络",
            validate=lambda parsed, _raw, vd=stm_valid_des, vn=set(p_stm32.pcbs[0].nets): _validate_remediation_m3(
                parsed, valid_designators=vd, valid_nets=vn
            ),
        )
    )

    # 8. M5 Remediation Summary JSON - current_0_20ma_board
    rep_cur = build_audit_report(sdir / "current_0_20ma_board")["boards"][0]
    m5_title, m5_steps, m5_rem_ctx = _deterministic_advice_lines(rep_cur, "M5")
    m5_rem_sys = (
        "你是资深 PCB Layout 硬件工程师。严格依据真实 M5 多地与电源回流平面体检数据生成结构化 JSON 整改摘要。\n"
        "注意：当 ground_topology 为 UNIFIED_GND 时，应保持统一完整地平面并拉大模拟与开关电源物理分区间距，严禁建议盲目割地；"
        "ground_strategy 仅允许 KEEP_UNIFIED_GND / FIX_RETURN_PLANE / SINGLE_POINT_BRIDGE。\n"
        "严禁编造输入中不存在的位号或网络名！严格仅输出 JSON：\n"
        '{"focus":"M5","ground_strategy":"KEEP_UNIFIED_GND","priority":"P1","summary":"一句话总结",'
        '"actions":[{"category":"DOMAIN_MIXING","target":"PA5","step":"可执行中文步骤"}]}'
    )
    m5_rem_user = json.dumps({"title": m5_title, "audit_context": m5_rem_ctx, "deterministic_steps": m5_steps}, ensure_ascii=False)
    cur_valid_des = set(cur_comp_by_des)
    cases.append(
        EvalTaskCase(
            task_id="m5_remediation_current",
            category="M3_M5_REMEDIATION",
            board_name="current_0_20ma_board",
            title="M5 电源地回流与混排整改摘要（0-20mA 板）",
            system_prompt=m5_rem_sys,
            user_prompt=m5_rem_user,
            expected_summary="保持统一地(KEEP_UNIFIED_GND/FIX_RETURN_PLANE)，覆盖 U1/U2 与模拟混排 PA5/D1/D4 及地过孔/覆盖率建议",
            validate=lambda parsed, _raw, vd=cur_valid_des, vn=set(p_cur.pcbs[0].nets): _validate_remediation_m5(
                parsed, valid_designators=vd, valid_nets=vn
            ),
        )
    )

    if task_filter:
        wanted = {t.strip().lower() for t in task_filter if t.strip()}
        return [c for c in cases if c.task_id.lower() in wanted or c.category.lower() in wanted]
    return cases
