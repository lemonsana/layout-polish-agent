"""Unified engineering rule registry + four-state verdict (M3/M4/M5 deepening).

Single source of truth for what each M3/M4/M5/M6/DS rule means: its
engineering basis, applicability, required inputs, constraints, evidence,
confidence, severity, limitations, suggested action and auto-fix boundary.

Honesty rules enforced here:
- Experience thresholds are labelled ``parameter_source="experience"`` and
  are never presented as mandatory industry standards.
- Verdicts are exactly PASS / FAIL / REVIEW / UNKNOWN.  UNKNOWN never
  converts to FAIL; REVIEW and UNKNOWN never count as confirmed problems.
- Missing required inputs yield UNKNOWN, not an assumed PASS/FAIL.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

VERDICTS = ("PASS", "FAIL", "REVIEW", "UNKNOWN")
# Parameter source priority, highest first (task-book order).
PARAMETER_SOURCES = ("user", "board", "datasheet", "constraint_sheet", "experience")


@dataclass(frozen=True)
class RuleSpec:
    rule_id: str
    module: str
    description: str
    engineering_basis: str
    applicability: str
    required_inputs: tuple[str, ...]
    constraints: str
    evidence: str
    confidence: str  # high | medium | low | unknown (evidence grade)
    severity: str  # ERROR | WARN (compatibility label; verdict is primary)
    limitations: tuple[str, ...]
    suggested_action: str
    auto_fix_allowed: bool = False
    parameter_source: str = "experience"

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id, "module": self.module,
            "description": self.description,
            "engineering_basis": self.engineering_basis,
            "applicability": self.applicability,
            "required_inputs": list(self.required_inputs),
            "constraints": self.constraints, "evidence": self.evidence,
            "confidence": self.confidence, "severity": self.severity,
            "limitations": list(self.limitations),
            "suggested_action": self.suggested_action,
            "auto_fix_allowed": self.auto_fix_allowed,
            "parameter_source": self.parameter_source,
        }


def _s(module, rule, desc, basis, appl, inputs, cons, ev, conf, sev, lim, act,
       fix=False, src="experience"):
    return RuleSpec(rule, module, desc, basis, appl, tuple(inputs), cons, ev,
                    conf, sev, tuple(lim), act, fix, src)


_EXP = "工程经验阈值，非强制行业标准；须结合器件手册与系统要求复核"
_GEO = "2D 几何/拓扑测量，不等于电气性能或 SI/EMC 结论"

_SPECS = [
    # ---- M3 decoupling ----
    _s("M3", "MISSING_CAP", "电源网上无去耦电容", "IC 电源脚需本地电荷储备抑制瞬态压降",
       "识别到的 IC 电源脚与电源网", ["components", "nets"], "同网至少一颗去耦电容",
       "IC/引脚/电源网/已识别电容数", "medium", "WARN",
       ["器件识别含启发式", "片内电容与特殊电源结构需人工确认"], "核对电源域后补去耦或确认片内电容"),
    _s("M3", "TOO_FAR", "去耦电容距 IC 电源脚过远", _EXP, "同电源网最近电容",
       ["components", "pads"], "几何距离 ≤ max_dist_mm（默认 5.0，可用户覆盖）",
       "几何距离/走线距离/阈值及来源", "medium", "WARN",
       [_GEO, "有效去耦还取决于容值 ESR/ESL"], "将电容移近电源脚并缩短回路"),
    _s("M3", "ROUTED_PATH_DETOUR", "几何近但走线绕行显著", "回路电感由实际铜路径决定而非直线距离",
       "铜图可达的电容-电源脚对", ["tracks", "vias", "pours"],
       "走线距离与几何距离比/差在经验范围内", "几何距离/走线距离/比值", "medium", "WARN",
       [_GEO, "平面 0 距离近似"], "复核供电路径绕行，必要时改走线或移电容"),
    _s("M3", "UNROUTED", "电源脚铜图不可达", "连通性由解析铜图确定", "有铜的电源网",
       ["tracks", "vias", "pours"], "电源脚与电源源铜连通", "网络/引脚/可达集",
       "high", "ERROR", ["不判断未解析的特殊连接"], "补齐供电连接", src="board"),
    _s("M3", "REVERSED_ORDER", "电容位于 IC 下游（顺序反）", "去耦电容应在电源到达 IC 前分流瞬态电流",
       "本地电容拓扑顺序", ["tracks", "vias", "pours"], "电源→电容→IC 顺序或平面/星形等效",
       "铜图顺序证据", "medium", "WARN", ["实际阻抗影响需结合布线与器件参数"], "调整电容位置或供电拓扑"),
    _s("M3", "DAISY_CHAIN", "去耦电容串联菊花链", "串联共享路径增大共模阻抗；源端滤波组除外",
       "同网多电容链", ["tracks", "vias", "pours"], "电容独立并联支路优先",
       "链成员/铜距跳变", "medium", "WARN", ["容值组合意图未知时仅风险提示"], "复核是否为有意 bulk+高频排布"),
    _s("M3", "MISSING_GND_VIA", "电容地端无同网地过孔且未直连地铜", "地端需低阻抗回参考平面",
       "SMD 去耦电容", ["vias", "pours"], "同网地过孔或直连地 pour",
       "地网/过孔存在性/pour 直连", "medium", "WARN", ["回流质量不由单个过孔证明"],
       "在地焊盘旁补地过孔", fix=True),
    _s("M3", "GND_VIA_TOO_FAR", "电容地过孔过远", _EXP, "SMD 去耦电容",
       ["vias"], "几何距离 ≤ max_gnd_via_dist_mm（默认 3.0，可用户覆盖）",
       "距离/阈值及来源", "medium", "WARN", [_GEO], "地过孔移近地焊盘", fix=True),
    _s("M3", "CAP_COMBINATION", "用户约束的电容组合不满足", "用户提供的设计约束优先于经验值",
       "用户指定 IC/电源域", ["user_constraints", "components"],
       "颗数/总容值/最大距离满足用户约束", "组合清单/总容值/约束来源",
       "medium", "WARN", ["容值解析依赖 attrs/原理图值"], "按用户约束调整组合", src="user"),
    # ---- M4 differential ----
    _s("M4", "SKEW_OR_COUPLING", "差分对长度差超协议阈值", "偏斜预算由协议/速率决定；阈值为经验档案",
       "已识别差分对", ["tracks", "arcs", "vias"], "skew ≤ 协议档案 max_skew_mm",
       "双侧主路径长/skew/阈值及来源/识别依据", "medium", "WARN",
       [_GEO, "几何等长不等于电气延迟相等", "未做 SI 仿真"], "复核短线补偿空间与拓扑"),
    _s("M4", "DECOUPLED_SPLIT", "差分对耦合分离段过长", "紧耦合降低共模辐射与阻抗不连续",
       "已识别差分对", ["tracks"], "失耦长度/耦合比在经验范围内",
       "失耦段清单/耦合比", "medium", "WARN", [_GEO, "采样为几何代理量"], "缩短分离段或复核参考连续性"),
    _s("M4", "END_TO_END_SKEW", "串联链端到端长度差超阈值", "端到端偏斜包含串联器件两侧走线",
       "有串联电阻链的差分对", ["tracks", "components"], "端到端 skew ≤ 协议阈值",
       "分段网名/端到端长度", "medium", "WARN", [_GEO], "按端到端总量复核补偿"),
    _s("M4", "TOPOLOGY_ASYMMETRY", "差分对拓扑不对称", "过孔/换层/支路不对称引入偏斜与模式转换风险",
       "已识别差分对", ["tracks", "vias"], "过孔数差/换层差/支路差在档案范围内",
       "双侧过孔数/换层数/层分布/stub", "medium", "WARN",
       [_GEO, "电气影响需仿真确认"], "复核不对称来源是否可接受"),
    _s("M4", "ORPHAN_DIFF_NET", "疑似差分网无伙伴", "单侧命名可能是漏配对或非差分信号",
       "命名命中单侧", ["nets"], "差分网成对出现", "网名/命名模式",
       "unknown", "WARN", ["仅名称证据，不得确认差分关系"], "人工确认是否为差分信号"),
    _s("M4", "UNROUTED", "差分网未布线", "连通性由解析铜图确定", "已识别差分对",
       ["tracks"], "双侧主路径长度 > 0", "双侧长度", "high", "ERROR",
       ["识别错误时结论随之错误"], "补齐布线或确认识别", src="board"),
    _s("M4", "SEMANTIC_CANDIDATE", "语义差分候选未经证据准入", "LLM 候选须过确定性拓扑证据门",
       "LLM 候选", ["schematic"], "同器件互补引脚等确定性证据", "候选/拒绝原因",
       "unknown", "WARN", ["未经准入不得当作已确认差分对"], "人工确认或补原理图证据"),
    # ---- M5 ground / reference / return ----
    _s("M5", "MISSING_SINGLE_POINT_BRIDGE", "多地系统无汇接", "多地汇接策略取决于系统接地设计",
       "多地拓扑", ["components", "nets"], "地网间存在设计意图内的汇接",
       "地网清单/桥接边", "medium", "WARN", ["隔离设计不得据此跨隔离桥接"], "结合系统设计确认汇接策略"),
    _s("M5", "MULTIPLE_GROUND_BRIDGES", "多地多点远距桥接", "多点桥接可能形成地环路；机壳搭接常为有意多点",
       "非机壳地网对", ["components"], "桥接跨距在经验范围内", "桥接器件/跨距/器件分类",
       "medium", "WARN", ["环路影响取决于系统结构"], "复核桥接意图与位置"),
    _s("M5", "GROUND_ISOLATION_INTENT_UNKNOWN", "多地未连通且疑似隔离", "隔离意图无法由几何确定",
       "多地拓扑", ["components", "nets"], "隔离边界内不得擅自桥接", "隔离证据",
       "unknown", "WARN", ["禁止据此跨隔离补桥"], "人工确认隔离设计意图"),
    _s("M5", "NO_GROUND_POUR", "无地铺铜", "地平面提供回流与屏蔽；是否必需取决于电路",
       "有器件/走线的板", ["pours"], "存在地网铺铜", "铺铜存在性", "high", "WARN",
       ["是否需要地平面取决于 EMC 要求"], "评估是否需要地平面"),
    _s("M5", "REFERENCE_UNRESOLVED", "参考层无法唯一确定", "相邻地参考歧义时不得猜测",
       "多层板走线层", ["stackup", "pours"], "唯一相邻地参考", "候选层/介质厚度",
       "unknown", "WARN", ["不能据此判断回流连续性"], "补叠层信息或人工标注层角色"),
    _s("M5", "CROSS_GROUND_DOMAIN", "信号跨地参考域", "参考域切换迫使回流绕行", "有参考层证据的信号",
       ["tracks", "pours"], "信号不跨异地参考沟槽", "采样 runs/缝宽", "high", "WARN",
       [_GEO], "改线至桥接处上方或调整分区"),
    _s("M5", "SW_NODE_SPLIT_CROSSING", "开关节点跨地铜空洞", "开关噪声回流绕行增大辐射", "开关网",
       ["tracks", "pours"], "不跨 ≥0.45mm 空洞（经验）", "缝宽/位置", "high", "WARN",
       [_GEO, "噪声影响未仿真"], "缩短开关环路并保证参考连续"),
    _s("M5", "REF_PLANE_SLOT_CROSSING", "信号跨参考平面槽", _EXP, "按信号等级分档",
       ["tracks", "pours"], "缝宽低于等级阈值", "缝宽/信号等级", "high", "WARN",
       [_GEO], "改线避开槽或补参考铜"),
    _s("M5", "SPLIT_CROSSING", "信号跨参考分割（汇总）", _GEO, "跨分割汇总项",
       ["tracks", "pours"], "见具体跨分割规则", "跨分割清单", "high", "WARN", [_GEO], "见具体项"),
    _s("M5", "RETURN_PATH_BROKEN", "电源模块回流走廊断裂", "电容地网与芯片地网不一致使回流断裂",
       "已识别电源模块", ["components", "nets"], "Cin/芯片/Cout 地网一致", "地网三方对照",
       "high", "ERROR", ["不声明电气安全"], "统一回流地网", src="board"),
    _s("M5", "RETURN_PATH_SPLIT", "回流走廊参考空洞", _EXP, "电源模块走廊",
       ["pours"], "走廊无 ≥1.2mm 无地铜空洞", "空洞宽度/半区归属", "high", "WARN",
       [_GEO], "补参考铜或调整电容位置"),
    _s("M5", "LONG_GND_RETURN_LOOP", "地回路过长", _EXP, "电源模块",
       ["components"], "地焊盘间距在经验范围内", "间距", "medium", "WARN", [_GEO], "缩短地回路"),
    _s("M5", "LOW_REF_GND_COVERAGE", "芯片下参考地覆盖不足", _EXP, "电源模块",
       ["pours"], "覆盖率高于经验阈值", "覆盖率", "medium", "WARN", [_GEO], "补参考地铜"),
    _s("M5", "THERMAL_PAD_LOW_GND_COVERAGE", "散热焊盘下参考覆盖不足", _EXP, "有散热焊盘模块",
       ["pours"], "覆盖率 ≥85%（经验）", "覆盖率", "medium", "WARN", ["热性能未仿真"], "补铜与热过孔"),
    _s("M5", "INDUCTOR_REF_PLANE_SPLIT", "电感下参考不连续", _EXP, "DCDC 电感",
       ["pours"], "覆盖率 ≥85%（经验代理）", "覆盖率", "high", "WARN", [_GEO], "保证电感下参考连续"),
    _s("M5", "MISSING_POWER_GND_VIA", "电源模块无地过孔", "地端需连接参考平面", "SMD 地焊盘模块",
       ["vias"], "存在同网地过孔", "过孔存在性", "medium", "WARN", ["回流质量不由单个过孔证明"],
       "补地过孔"),
    _s("M5", "FAR_POWER_GND_VIA", "电源模块地过孔过远", _EXP, "电源模块", ["vias"],
       "距离 ≤2.5/3.0mm（DCDC/LDO 经验）", "距离", "medium", "WARN", [_GEO], "过孔移近"),
    _s("M5", "FAR_CAP_GND_VIA", "电容地过孔过远", _EXP, "电源模块电容", ["vias"],
       "距离 ≤3.0/3.5mm（经验）", "距离/半区", "medium", "WARN", [_GEO], "过孔移近"),
    _s("M5", "RETURN_VIA_UNVERIFIED", "回流过孔未验证", "跨度/落铜证据不足不得判连通", "多层板",
       ["vias", "pours", "stackup"], "过孔跨度覆盖且孔心落同网实铺铜", "候选/拒绝原因",
       "unknown", "WARN", ["未证明电气连通"], "人工核对过孔跨度与落铜"),
    _s("M5", "INSUFFICIENT_THERMAL_VIAS", "热过孔不足", _EXP, "有散热焊盘模块", ["vias"],
       "3mm 内同网地过孔 ≥2（经验）", "计数", "medium", "WARN", ["散热取决于叠层功耗"], "补热过孔"),
    _s("M5", "UNIFIED_GND_ANALOG_POWER_MIX", "模拟与开关电源混排", _EXP, "有 DCDC 与模拟域",
       ["components", "tracks"], "间距高于经验阈值", "距离", "medium", "WARN",
       [_GEO, "耦合未仿真"], "拉开距离或分区"),
    _s("M5", "DOMAIN_ZONE_OVERLAP", "模拟区与电源包络重叠", _EXP, "有 DCDC 与模拟 IC",
       ["components"], "包络不重叠", "包络交叠", "medium", "WARN", [_GEO], "调整分区"),
    _s("M5", "DOMAIN_MIXING", "功能域混排（汇总）", _GEO, "混排汇总项", ["components"],
       "见具体混排规则", "混排清单", "medium", "WARN", [_GEO], "见具体项"),
    _s("M5", "POWER_MODULE_UNCONFIRMED", "电源模块定型证据不足", "拓扑单证据不得定型 DCDC/LDO",
       "疑似电源模块", ["components", "schematic"], "型号/描述/SW 语义等独立证据",
       "候选证据清单", "unknown", "WARN", ["未确认前不跑 DCDC 全套判定"], "人工确认器件类型"),
    _s("M5", "POWER_MODULE_DCDC", "DCDC 模块清单", "识别结果不单独构成违规", "已识别模块",
       ["components"], "—", "模块清单", "medium", "WARN", ["识别含启发式"], "—"),
    _s("M5", "POWER_MODULE_LDO", "LDO 模块清单", "识别结果不单独构成违规", "已识别模块",
       ["components"], "—", "模块清单", "medium", "WARN", ["识别含启发式"], "—"),
    # ---- M6 multilayer ----
    _s("M6", "STITCHING_MISSING", "换层缺缝合过孔", "参考集不相交时需地过孔桥接回流", "多层换层事件",
       ["vias", "pours", "stackup"], "窗口内桥接双侧参考的地过孔", "事件/窗口/候选",
       "medium", "WARN", [_GEO, "不构成 SI 失败判定"], "在换层旁补缝合地过孔"),
    _s("M6", "STITCHING_DEGRADED_PLANE", "换层参考面退化", "分割/混排参考面回流不完整", "多层换层事件",
       ["pours", "stackup"], "共享/桥接面为连续地平面", "参考角色", "medium", "WARN",
       [_GEO], "结合信号等级复核"),
    _s("M6", "STITCHING_UNJUDGEABLE", "换层缝合无法判定", "参考角色/接触数据不足", "多层换层事件",
       ["stackup", "pours"], "参考集可确定", "未知原因", "unknown", "WARN", ["不得猜测"], "补叠层/标注"),
    _s("M6", "LAYER_ROLE_UNKNOWN", "铜层角色未知", "证据不匹配确定性角色规则时保持 UNKNOWN", "逐铜层",
       ["pours", "tracks"], "角色可由铜/走线证据确定", "层统计证据", "unknown", "WARN",
       ["不以层数推断叠层"], "人工标注层角色"),
    _s("M6", "LAYER_ROLE_DISAGREEMENT", "人工层角色与机器推断不一致", "人工标注为准并保留双边证据",
       "有人工标注层", ["role_overrides"], "双边证据可复核", "人工/机器角色", "high", "WARN",
       ["以人工为准"], "复核标注"),
    _s("M6", "RETURN_RISK_BROKEN", "多层回流确定断裂", "2D 铜皮与层角色确定走廊断裂", "多层电源模块",
       ["pours", "stackup"], "双半回流完整", "分半评级", "high", "ERROR", ["不声明电气安全"],
       "修复回流走廊", src="board"),
    _s("M6", "RETURN_RISK_POTENTIAL", "多层回流潜在风险", "完整性未完全建立属复核提醒", "多层电源模块",
       ["pours", "stackup"], "双半 complete 且参考连续", "分半评级", "medium", "WARN",
       [_GEO], "人工复核回流"),
    _s("M6", "RETURN_RISK_UNJUDGEABLE", "多层回流无法判定", "缺参考层/电容数据", "多层电源模块",
       ["stackup"], "必要输入齐全", "缺失项", "unknown", "WARN", ["不得猜测"], "补数据后重评"),
]

RULE_REGISTRY: dict[tuple[str, str], RuleSpec] = {(s.module, s.rule_id): s for s in _SPECS}


def get_rule_spec(module: str, rule_id: str) -> RuleSpec | None:
    return RULE_REGISTRY.get((str(module or ""), str(rule_id or "")))


def verdict_for_alert(alert_class: str, *, requires_human_review: bool = False) -> str:
    """Map alert class to four-state verdict for a produced Finding.

    A (deterministic violation) -> FAIL; B/C (risk/suggestion) -> REVIEW;
    D (insufficient information) -> UNKNOWN.  PASS is never produced for a
    Finding; it only comes from an explicit completeness assessment.
    Unknown alert classes are UNKNOWN, never FAIL.
    """
    cls = str(alert_class or "").strip().upper()
    if cls == "A":
        return "FAIL"
    if cls in ("B", "C"):
        return "REVIEW"
    return "UNKNOWN"


def verdict_counts(findings: Any) -> dict[str, int]:
    """Count verdicts; confirmed problems are FAIL only.

    REVIEW/UNKNOWN are reported separately and never added to confirmed.
    """
    counts = {"FAIL": 0, "REVIEW": 0, "UNKNOWN": 0, "confirmed": 0}
    for f in findings or []:
        v = f.get("verdict") if isinstance(f, dict) else getattr(f, "verdict", "")
        if v not in counts:
            cls = f.get("alert_class") if isinstance(f, dict) else getattr(f, "alert_class", "")
            v = verdict_for_alert(str(cls or ""))
        counts[v] += 1
    counts["confirmed"] = counts["FAIL"]
    return counts


def registry_completeness(modules: tuple[str, ...] = ("M3", "M4", "M5", "M6")) -> dict[str, Any]:
    """Self-check: every registered spec has all twelve fields populated."""
    missing: list[str] = []
    for (module, rule), spec in sorted(RULE_REGISTRY.items()):
        if module not in modules:
            continue
        for name in ("description", "engineering_basis", "applicability",
                     "constraints", "evidence", "confidence", "severity",
                     "suggested_action", "parameter_source"):
            if not str(getattr(spec, name) or "").strip():
                missing.append(f"{module}:{rule}:{name}")
        if not spec.required_inputs or not spec.limitations:
            missing.append(f"{module}:{rule}:required_inputs/limitations")
        if spec.parameter_source not in PARAMETER_SOURCES:
            missing.append(f"{module}:{rule}:parameter_source")
    return {"rule_count": sum(1 for m, _ in RULE_REGISTRY if m in modules),
            "missing_fields": missing, "complete": not missing}
