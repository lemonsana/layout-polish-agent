"""Unified Finding semantic contract (Batch B P1-1).

Alert class is engineering semantics, not display severity:
A deterministic violation, B engineering risk, C design suggestion,
D insufficient information.  Confidence is an evidence grade with an
explicit basis; it is never an LLM self-reported probability.
"""

from __future__ import annotations

from typing import Any

ALERT_CLASSES = ("A", "B", "C", "D")
CONFIDENCE_LEVELS = ("high", "medium", "low", "unknown")

# Explicit rule -> (alert_class, confidence, limitations, human_review).
# Unknown rules deliberately fall to D/unknown below: a new producer must
# add its mapping here instead of silently inheriting class A.
_RULE_SEMANTICS: dict[tuple[str, str], tuple[str, str, tuple[str, ...], bool]] = {
    ("M1", "PAD_OVERLAP"): ("A", "high", ("几何重叠由解析坐标确定；不判断制造工艺余量",), False),
    ("M1", "OUT_OF_BOARD"): ("A", "high", ("板框来自解析模型；不判断板厂拼板/铣边余量",), False),
    ("M1", "SILK_OVERLAP"): ("A", "high", ("丝印包络重叠由解析几何确定；不判断印刷可读性",), False),
    ("M1", "NON_STANDARD_ANGLE"): ("C", "high", ("朝向规范是项目可读性约定，不是电气违规",), False),
    ("M1", "UNDERSIZED_TEXT"): ("C", "medium", ("字号阈值为项目规范；板厂最小印刷能力需另行确认",), False),
    ("M2", "RIGHT_ANGLE"): ("B", "high", ("角度由几何确定；电气影响取决于网络等级、工艺与阻抗要求",), False),
    ("M2", "ACUTE_ANGLE"): ("B", "high", ("角度由几何确定；酸陷/阻抗影响取决于工艺与网络等级",), False),
    ("M3", "MISSING_CAP"): ("B", "medium", ("器件/电源脚识别含启发式；片内电容与特殊电源结构需人工确认",), True),
    ("M3", "TOO_FAR"): ("B", "medium", ("距离为几何测量；有效去耦还取决于容值、ESR/ESL 与电源完整性",), False),
    ("M3", "UNROUTED"): ("A", "high", ("连通性由解析铜线图确定；不判断未解析的特殊连接",), False),
    ("M3", "REVERSED_ORDER"): ("B", "medium", ("拓扑顺序确定；实际阻抗影响需结合布线与器件参数",), False),
    ("M3", "DAISY_CHAIN"): ("B", "medium", ("拓扑关系确定；风险程度取决于电流与电源完整性要求",), False),
    ("M3", "MISSING_GND_VIA"): ("B", "medium", ("过孔存在性由解析模型确定；回流质量不由单个过孔证明",), False),
    ("M3", "GND_VIA_TOO_FAR"): ("B", "medium", ("距离为几何测量；阈值是工程经验而非电气安全证明",), False),
    ("M4", "SKEW_OR_COUPLING"): ("B", "medium", ("差分对识别与协议阈值决定结论；未做 SI 仿真",), False),
    ("M4", "UNROUTED"): ("A", "high", ("已识别差分网络的连通性由解析铜线图确定",), False),
    ("M4", "DECOUPLED_SPLIT"): ("B", "medium", ("耦合采样为几何代理量；未做 SI 仿真",), False),
    ("M4", "SEMANTIC_CANDIDATE"): ("D", "unknown", ("语义候选未经确定性拓扑证据准入",), True),
    ("M5", "GROUND_ISOLATION_INTENT_UNKNOWN"): ("D", "unknown", ("隔离意图无法由现有数据确定，禁止据此跨隔离桥接",), True),
    ("M5", "MISSING_SINGLE_POINT_BRIDGE"): ("B", "medium", ("地系统分类含命名启发式；汇接策略需结合系统接地设计",), True),
    ("M5", "MULTIPLE_GROUND_BRIDGES"): ("B", "medium", ("桥接关系确定；地环路影响取决于系统结构",), True),
    ("M5", "NO_GROUND_POUR"): ("B", "high", ("铺铜存在性确定；是否需要地平面取决于电路与 EMC 要求",), False),
    ("M5", "SPLIT_CROSSING"): ("B", "high", ("2D 参考层几何确定；不等于完整电气回流/EMC 结论",), False),
    ("M5", "CROSS_GROUND_DOMAIN"): ("B", "high", ("2D 参考层几何确定；不等于完整电气回流/EMC 结论",), False),
    ("M5", "SW_NODE_SPLIT_CROSSING"): ("B", "high", ("2D 参考层几何确定；开关噪声影响未仿真",), False),
    ("M5", "REF_PLANE_SLOT_CROSSING"): ("B", "high", ("2D 参考层几何确定；不等于完整电气回流结论",), False),
    ("M5", "DOMAIN_MIXING"): ("B", "medium", ("功能域分类含语义启发式；混排影响需人工复核",), True),
    # Actual producer kinds (domain_mixing_audit); previously
    # unregistered, so they fell to D/unknown despite a measured
    # distance + recommendation (DEF-COH-01).
    ("M5", "UNIFIED_GND_ANALOG_POWER_MIX"): ("B", "medium", ("模拟/开关电源距离为几何测量；耦合影响取决于电路与叠层，未仿真",), True),
    ("M5", "DOMAIN_ZONE_OVERLAP"): ("B", "medium", ("功能域包络重叠为几何测量；分区策略需结合系统设计人工复核",), True),
    ("M5", "RETURN_PATH_BROKEN"): ("A", "high", ("回流走廊断裂由解析铜几何确定；不声明电气安全",), False),
    ("M5", "RETURN_PATH_SPLIT"): ("B", "high", ("参考层分割为 2D 几何证据；实际回流阻抗未测量",), False),
    ("M5", "LONG_GND_RETURN_LOOP"): ("B", "medium", ("回路长度为几何代理量；电感/噪声未仿真",), False),
    ("M5", "FAR_CAP_GND_VIA"): ("B", "medium", ("距离为几何测量；阈值是工程经验",), False),
    ("M5", "FAR_POWER_GND_VIA"): ("B", "medium", ("距离为几何测量；阈值是工程经验",), False),
    ("M5", "MISSING_POWER_GND_VIA"): ("B", "medium", ("过孔存在性确定；回流质量不能由此单独证明",), False),
    ("M5", "LOW_REF_GND_COVERAGE"): ("B", "medium", ("覆盖率为 2D 几何测量；不等于平面阻抗结论",), False),
    ("M5", "THERMAL_PAD_LOW_GND_COVERAGE"): ("B", "medium", ("覆盖率为 2D 几何测量；热性能未仿真",), False),
    ("M5", "INDUCTOR_REF_PLANE_SPLIT"): ("B", "high", ("电感下参考层几何确定；磁场/噪声影响未仿真",), False),
    ("M5", "INSUFFICIENT_THERMAL_VIAS"): ("B", "medium", ("过孔计数确定；散热能力取决于叠层与功耗",), False),
    ("SCH", "SCH_FLOATING_PIN"): ("B", "high", ("悬空状态确定；故意悬空与漏连需设计意图确认",), True),
    ("SCH", "SCH_DANGLING_NET"): ("B", "high", ("单端点状态确定；残留线标与漏连需人工确认",), True),
    ("SCH", "SCH_PCB_PIN_COUNT"): ("A", "high", ("引脚号集合差异由解析数据确定",), False),
    ("SCH", "SCH_PCB_NET_MISMATCH"): ("A", "high", ("别名感知后的网络不一致由解析数据确定",), False),
    ("SCH", "SCH_POWER_PIN_NET"): ("B", "medium", ("引脚类型完整性有限；特殊电源结构需人工确认",), True),
    ("SCH", "SCH_VALUE_UNPARSEABLE"): ("D", "unknown", ("值无法解析，后续数值判断信息不足",), True),
    ("SCH", "SCH_UNMEASURED"): ("D", "unknown", ("缺少可检查的原理图或 PCB 数据",), True),
    ("BOM", "BOM_GATE_FAIL"): ("A", "high", ("外部 BOM/CPL 与工程数据的不一致由文件比对确定",), False),
    ("BOM", "BOM_GATE_WARN"): ("B", "medium", ("门禁警告需结合装配变体与贴片策略确认",), True),
    ("BOM", "BOM_GATE_UNMEASURED"): ("D", "unknown", ("缺少外部 BOM/CPL 或必要列，无法完成门禁判断",), True),
    ("M5", "POWER_MODULE_DCDC"): ("C", "medium", ("电源模块清单为识别结果，不单独构成违规",), False),
    ("M5", "POWER_MODULE_LDO"): ("C", "medium", ("电源模块清单为识别结果，不单独构成违规",), False),
    ("PARSER", "KICAD_PARSE_LOSS"): ("D", "unknown", ("未转换对象可能改变相关模块结论；覆盖率口径见 parse_loss",), True),
    ("PARSER", "NET_NAME_UNRESOLVED"): ("D", "unknown", ("未解析/冲突的 numeric net 以合成身份保留；基于 net 名的语义检查对这些网受限，M3/M4/M5 零命中不等于无问题",), True),
    ("PARSER", "SILKSCREEN_NOT_CONVERTED"): ("D", "unknown", ("KiCad 丝印文本未转换，M1 不适用；M1 零命中不等于丝印无冲突",), True),
    ("RECOGNITION", "UNRECOGNIZED_OBJECT"): ("D", "unknown", ("启发式未识别不等于对象不存在或无风险",), True),
    ("PARSER", "NO_AUDITABLE_OBJECTS"): ("D", "unknown", ("板上无可审计对象，零命中不等于审计通过",), True),
    ("PARSER", "SILKSCREEN_COVERAGE_UNKNOWN"): ("D", "unknown", ("无可见位号丝印可审计（可能有意隐藏或未转换），M1 零命中不等于丝印无冲突",), True),
    ("PARSER", "BOARD_OUTLINE_UNKNOWN"): ("D", "unknown", ("无板框数据，丝印出板/边距无法判定，零命中不等于在板内",), True),
}

_SEVERITY_BY_CLASS = {"A": "ERROR", "B": "WARN", "C": "WARN", "D": "WARN"}


def severity_for(alert_class: str, rule_severity: str = "") -> str:
    """Compatibility severity: A is ERROR; B/C/D never masquerade as ERROR.

    A rule may keep ERROR only inside class A.  This intentionally
    downgrades legacy B/C/D ERROR labels at the Finding boundary while
    preserving the producer's original value in evidence.
    """
    if alert_class == "A":
        return "ERROR" if rule_severity != "WARN" else "WARN"
    return _SEVERITY_BY_CLASS.get(alert_class, "WARN")


def semantic_fields(
    module: str,
    rule: str,
    *,
    severity: str = "",
    evidence: dict[str, Any] | None = None,
    location: dict[str, Any] | None = None,
    alert_class: str = "",
    confidence_level: str = "",
    confidence_basis: str = "",
    source: str = "rules",
    limitations: list[str] | tuple[str, ...] | None = None,
    requires_human_review: bool | None = None,
    constraint_type: str = "",
) -> dict[str, Any]:
    """Return normalized semantic fields for one finding.

    Datasheet findings use constraint_type: MANDATORY with a measured
    mismatch is A, RECOMMENDED is B, ADVISORY is C.  CANNOT_JUDGE-like
    DS rules are handled by callers as D because no measured violation
    exists.
    """
    mapped = _RULE_SEMANTICS.get((module, rule))
    if alert_class not in ALERT_CLASSES:
        if rule.startswith("DS_") and constraint_type:
            alert_class = {"MANDATORY": "A", "RECOMMENDED": "B", "ADVISORY": "C"}.get(
                constraint_type, "D"
            )
        elif mapped is not None:
            alert_class = mapped[0]
        else:
            alert_class = "D"
    if confidence_level not in CONFIDENCE_LEVELS:
        if mapped is not None and alert_class == mapped[0]:
            confidence_level = mapped[1]
        elif alert_class == "D":
            confidence_level = "unknown"
        elif rule.startswith("DS_"):
            confidence_level = "medium"
        else:
            confidence_level = "low"
    if not confidence_basis:
        if alert_class == "D":
            confidence_basis = "证据不足，无法可靠计算置信度"
        elif mapped is not None:
            confidence_basis = "确定性规则/几何或拓扑测量 + 数据完整性"
        elif rule.startswith("DS_"):
            confidence_basis = "数据手册约束出处 + 工程实测值"
        else:
            confidence_basis = "规则映射未声明，按低证据等级处理"
    lims = list(limitations) if limitations is not None else list(mapped[2] if mapped else ("规则语义未声明，需人工复核",))
    human = mapped[3] if mapped and requires_human_review is None else bool(requires_human_review)
    if alert_class == "D":
        human = True
    ev = dict(evidence or {})
    if severity and severity != severity_for(alert_class, severity):
        ev.setdefault("producer_severity", severity)
    ev.setdefault("source", source)
    return {
        "alert_class": alert_class,
        "confidence": {
            "level": confidence_level,
            "basis": confidence_basis,
            "source": source,
        },
        "evidence": ev,
        "location": dict(location or {}),
        "limitations": lims,
        "requires_human_review": human,
        "severity": severity_for(alert_class, severity),
    }


def alert_counts(findings: list[Any]) -> dict[str, int]:
    counts = {c: 0 for c in ALERT_CLASSES}
    for finding in findings:
        cls = finding.get("alert_class") if isinstance(finding, dict) else getattr(finding, "alert_class", "")
        if cls in counts:
            counts[cls] += 1
    counts["total"] = sum(counts[c] for c in ALERT_CLASSES)
    return counts
