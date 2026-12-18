"""M5: Multi-ground (AGND/DGND/PGND), DCDC/LDO return-plane & domain-mixing auditor."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from layout_polish.agent.domain_semantics import DomainSemanticsResult, infer_domain_semantics
from layout_polish.board_context import get_copper_index
from layout_polish.checkers.copper_index import CopperLayerIndex, resolve_active_copper_layers
from layout_polish.checkers.ground_system import (
    GROUND_CLASS_PATTERNS as _UNIFIED_GND_PATTERNS,
)
from layout_polish.checkers.ground_system import (
    classify_ground_net,
    ground_system_inventory,
)
from layout_polish.checkers.recognition import is_dnp
from layout_polish.checkers.m5_reference import GroundPlanes, ReferenceChoice, choose_reference
from layout_polish.checkers.multilayer_config import dispatch_note, resolve_multilayer_context
from layout_polish.checkers.power_graph import MIL_TO_MM, POWER_NET_RE
from layout_polish.checkers.power_plane import (
    DomainMixingIssue,
    GroundIssue,
    PowerModuleReport,
    SplitPlaneCrossing,
    audit_analog_power_mixing,
    audit_power_modules,
    audit_split_plane_crossings,
)
from layout_polish.optimizers.geometry2d import pad_world_aabb
from layout_polish.parser.eprj3_loader import ComponentItem, PcbModel

if TYPE_CHECKING:
    from layout_polish.agent.llm_client import ModelEndpoint
    from layout_polish.checkers.constraint_sheet import ConstraintSheetStore
    from layout_polish.parser.esch2_loader import SchematicModel

# Unified classification lives in ground_system.py (CHASSIS_GND/SGND/GND_1
# etc. classify consistently); kept name for compatibility.
GND_CLASS_PATTERNS = _UNIFIED_GND_PATTERNS


@dataclass
class GroundAuditSummary:
    ground_nets: dict[str, list[str]]
    ground_pours_by_layer: dict[int, list[str]]
    bridge_components: list[str]
    warnings: list[str]
    ground_topology: str = "UNIFIED_GND"  # "NO_GND" | "UNIFIED_GND" | "MULTI_GND"
    active_copper_layers: list[int] = field(default_factory=list)
    power_modules: list[PowerModuleReport] = field(default_factory=list)
    split_crossings: list[SplitPlaneCrossing] = field(default_factory=list)
    domain_mixing: list[DomainMixingIssue] = field(default_factory=list)
    issues: list[GroundIssue] = field(default_factory=list)
    domain_zones: dict[str, dict[str, Any]] = field(default_factory=dict)
    semantic_source: str = "rules"
    notices: list[str] = field(default_factory=list)
    recognition_coverage: dict[str, Any] = field(default_factory=dict)
    reference_choices: dict[int, ReferenceChoice] = field(default_factory=dict)
    model_review: list[dict[str, Any]] = field(default_factory=list)
    ground_inventory: dict[str, Any] = field(default_factory=dict)
    stackup_route: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ground_nets": self.ground_nets,
            "ground_pours_by_layer": self.ground_pours_by_layer,
            "bridge_components": self.bridge_components,
            "warnings": self.warnings,
            "ground_topology": self.ground_topology,
            "active_copper_layers": list(self.active_copper_layers),
            "semantic_source": self.semantic_source,
            "power_module_count": len(self.power_modules),
            "split_crossing_count": len(self.split_crossings),
            "cross_ground_domain_count": sum(1 for c in self.split_crossings if c.kind == "CROSS_GROUND_DOMAIN"),
            "domain_mixing_count": len(self.domain_mixing),
            "issue_count": len(self.issues),
            "summary_only_issue_count": sum(
                1 for i in self.issues if i.finding_source == "summary_only"
            ),
            "finding_issue_count": (
                sum(1 for i in self.issues if i.finding_source != "summary_only")
                + len(self.split_crossings) + len(self.domain_mixing)
            ),
            "error_count": (
                sum(1 for i in self.issues
                    if i.finding_source != "summary_only" and i.severity == "ERROR")
                + sum(1 for c in self.split_crossings if c.severity == "ERROR")
                + sum(1 for d in self.domain_mixing if d.severity == "ERROR")
            ),
            "power_modules": [m.to_dict() for m in self.power_modules],
            "split_crossings": [c.to_dict() for c in self.split_crossings[:25]],
            "domain_mixing": [d.to_dict() for d in self.domain_mixing[:20]],
            "issues": [i.to_dict() for i in self.issues[:30]],
            "domain_zones": self.domain_zones,
            "notices": list(self.notices),
            "recognition_coverage": dict(self.recognition_coverage),
            **({"reference_choices": {str(lid): c.to_dict() for lid, c in self.reference_choices.items()}}
               if self.reference_choices else {}),
            **({"model_review": self.model_review} if self.model_review else {}),
            **({"ground_inventory": self.ground_inventory} if self.ground_inventory else {}),
            **({"stackup_route": self.stackup_route} if self.stackup_route else {}),
        }


def _build_domain_zones(pcb: PcbModel, semantics: DomainSemanticsResult) -> dict[str, dict[str, Any]]:
    comp_by_des = {c.designator: c for c in pcb.components.values() if c.designator}
    grouped: dict[str, list[ComponentItem]] = {}
    for des, dom in semantics.component_domains.items():
        if des in comp_by_des:
            grouped.setdefault(dom, []).append(comp_by_des[des])
    zones: dict[str, dict[str, Any]] = {}
    for dom, comps in grouped.items():
        boxes = [
            pad_world_aabb(p)
            for c in comps
            for p in c.pads
        ]
        bbox = (
            [
                round(min(b[0] for b in boxes), 2),
                round(min(b[1] for b in boxes), 2),
                round(max(b[2] for b in boxes), 2),
                round(max(b[3] for b in boxes), 2),
            ]
            if boxes
            else None
        )
        zones[dom] = {
            "designators": sorted(c.designator for c in comps),
            "count": len(comps),
            "bbox_mil": bbox,
        }
    return zones


def _find_ground_components(all_gnd_names: set[str], edges: set[tuple[str, str]]) -> list[set[str]]:
    adj: dict[str, set[str]] = {g: set() for g in all_gnd_names}
    for a, b in edges:
        adj.setdefault(a, set()).add(b)
        adj.setdefault(b, set()).add(a)
    visited: set[str] = set()
    comps: list[set[str]] = []
    for g in sorted(all_gnd_names):
        if g in visited:
            continue
        stack = [g]
        visited.add(g)
        cur: set[str] = set()
        while stack:
            node = stack.pop()
            cur.add(node)
            for nxt in adj.get(node, ()):
                if nxt not in visited:
                    visited.add(nxt)
                    stack.append(nxt)
        comps.append(cur)
    return comps


def _ground_cluster_domains(cluster: set[str], ground_nets: dict[str, list[str]]) -> set[str]:
    return {cls for cls, nets in ground_nets.items() if cluster & set(nets)}


def _ground_connectivity_counts(pcb: PcbModel, cluster: set[str]) -> tuple[int, int]:
    """Return (grounded pads, pour regions) that physically touch a cluster."""
    pads = sum(
        1
        for comp in pcb.components.values()
        for pad in comp.pads
        if pad.net_name in cluster
    )
    regions = sum(
        max(1, len(pour.filled_regions)) for pour in pcb.pours if pour.net_name in cluster
    )
    return pads, regions


def _select_primary_ground_cluster(
    pcb: PcbModel,
    ground_nets: dict[str, list[str]],
    clusters: list[set[str]],
) -> tuple[set[str] | None, str, str]:
    """Pick the main ground cluster from evidence, never from DFS order.

    Returns ``(cluster, basis, gap)``. ``cluster`` is None when the evidence is
    ambiguous so the caller can degrade instead of picking an arbitrary cluster.
    """
    generic = [c for c in clusters if "GND" in _ground_cluster_domains(c, ground_nets)]
    if len(generic) > 1:
        return None, "", f"多个地簇都包含通用 GND 网络：{[sorted(c) for c in generic]}"
    if len(generic) == 1:
        return generic[0], "通用 GND 网络", ""
    candidates = [
        c for c in clusters
        if not (_ground_cluster_domains(c, ground_nets) <= {"PE", "ISO"})
    ] or clusters
    if len(candidates) == 1:
        return candidates[0], "唯一非 PE/隔离类地簇", ""
    scored = [(c, _ground_connectivity_counts(pcb, c)) for c in candidates]
    top = max(score for _, score in scored)
    leaders = [c for c, score in scored if score == top]
    if len(leaders) == 1:
        pads, regions = top
        return leaders[0], f"接地焊盘 {pads} 个、铺铜区域 {regions} 处", ""
    return None, "", f"候选主地簇的接地证据相同：{[sorted(c) for c in leaders]}"


def _copper_keepouts(pcb: PcbModel) -> list:
    """Keepouts that can remove copper (empty type list = all layers)."""
    result = []
    for keepout in getattr(pcb, "keepout_regions", None) or ():
        types = {str(t).lower() for t in (getattr(keepout, "prohibit_types", None) or ())}
        if not types or "copper" in types:
            result.append(keepout)
    return result


_ISOLATION_KEYWORDS = (
    "optocoupler", "opto-isolator", "isolated", "isolation", "galvanic",
    "光耦", "隔离", "变压器", "transformer",
)


def _isolation_intent_evidence(pcb, ground_nets, disconnected):
    """Deterministic evidence that unbridged grounds may be intentional
    isolation (P0-7): PE/earth/chassis or ISO-class nets in a disconnected
    cluster, an isolation device touching two grounds, or a copper keepout
    (possible isolation barrier). Returns a reason string or ""."""
    pe_iso = {n for cls in ("PE", "ISO") for n in ground_nets.get(cls, [])}
    hit = sorted(pe_iso & disconnected)
    if hit:
        return f"未汇接地网包含 PE/隔离类地网 {hit}"
    for comp in pcb.components.values():
        touched = {p.net_name for p in comp.pads}
        if len(touched & disconnected) < 1:
            continue
        text = " ".join(str(v) for v in (comp.attrs or {}).values()).lower()
        if any(k in text for k in _ISOLATION_KEYWORDS):
            return f"器件 {comp.designator} 带隔离语义（光耦/隔离电源/变压器）"
    if getattr(pcb, "keepout_regions", None):
        return "板上有铜皮禁布区，可能是隔离带（证据不足以判定）"
    return ""


def check_ground_system(
    pcb: PcbModel,
    schematic: SchematicModel | None = None,
    *,
    diff_pair_nets: set[str] | None = None,
    endpoint: ModelEndpoint | None = None,
    timeout: int = 35,
    constraint_sheets: ConstraintSheetStore | None = None,
    multilayer_config: Any | None = None,
    role_table: Any | None = None,
    role_overrides: Any | None = None,
) -> GroundAuditSummary:
    """Audit multi-ground bridges, DCDC/LDO return planes, 2D split crossings & analog/power mixing.

    ``constraint_sheets`` / ``multilayer_config`` / ``role_table`` all
    default to None (sheet check off, dispatch on defaults); the output
    stays byte-identical unless a sheet matches or the board is a known
    multilayer board (Phase 4 return-risk assessment then attaches).
    """
    # Phase 4 hook: dispatch keyed by the role table (never by inferred
    # layer count); the table is built once here and handed to M5.
    _mcfg, _mtable, _mdispatch = resolve_multilayer_context(
        pcb, config=multilayer_config, role_table=role_table, role_overrides=role_overrides,
    )
    ground_nets: dict[str, list[str]] = {}
    all_gnd_names: set[str] = set()

    for net in pcb.nets:
        for domain, pat in GND_CLASS_PATTERNS.items():
            if pat.match(net.rsplit("/", 1)[-1]):
                ground_nets.setdefault(domain, []).append(net)
                all_gnd_names.add(net)
                break

    ground_pours_by_layer: dict[int, list[str]] = {}
    for pour in pcb.pours:
        if pour.net_name in all_gnd_names:
            ground_pours_by_layer.setdefault(pour.layer_id, []).append(pour.net_name)

    if not all_gnd_names:
        ground_topology = "NO_GND"
    elif len(all_gnd_names) > 1:
        ground_topology = "MULTI_GND"
    else:
        ground_topology = "UNIFIED_GND"

    planes = GroundPlanes(pcb, _mtable, all_gnd_names) if _mdispatch.route == "multilayer" else None
    active_layers = list(_mtable.declared_copper_layers) if planes else resolve_active_copper_layers(pcb)

    # 1. Explicit multi-ground single-point bridge analysis
    bridge_components: list[str] = []
    bridge_objs_by_pair: dict[tuple[str, str], list[ComponentItem]] = {}
    connected_pairs: set[tuple[str, str]] = set()
    for comp in pcb.components.values():
        gnd_touched = {p.net_name for p in comp.pads if p.net_name in all_gnd_names}
        if len(gnd_touched) >= 2 and is_dnp(comp, None):
            # DNP bridge is not a connection; record for inventory only.
            glist = sorted(gnd_touched)
            for i in range(len(glist)):
                for j in range(i + 1, len(glist)):
                    bridge_objs_by_pair.setdefault((glist[i], glist[j]), []).append(comp)
            continue
        if len(gnd_touched) >= 2:
            bridge_components.append(f"{comp.designator}({' <-> '.join(sorted(gnd_touched))})")
            glist = sorted(gnd_touched)
            for i in range(len(glist)):
                for j in range(i + 1, len(glist)):
                    pair = (glist[i], glist[j])
                    connected_pairs.add(pair)
                    bridge_objs_by_pair.setdefault(pair, []).append(comp)

    issues: list[GroundIssue] = []
    warnings: list[str] = []

    if len(all_gnd_names) > 1:
        gnd_clusters = _find_ground_components(all_gnd_names, connected_pairs)
        main_cluster: set[str] | None = None
        main_basis = ""
        disconnected: set[str] = set()
        if not connected_pairs:
            disconnected = set(all_gnd_names)
        elif len(gnd_clusters) > 1:
            # The DFS cluster order is arbitrary (sorted nets), so never treat
            # gnd_clusters[0] as "the" main ground silently: select it from
            # evidence and degrade to cannot-judge when the evidence ties.
            main_cluster, main_basis, main_gap = _select_primary_ground_cluster(
                pcb, ground_nets, gnd_clusters
            )
            if main_cluster is None:
                msg = (
                    f"多地网络 {sorted(all_gnd_names)} 虽已通过桥接器件连通，但无法确定唯一主地"
                    f"（{main_gap}）；不能据此判定孤立地岛或单点汇接是否合理。"
                )
                warnings.append(msg)
                issues.append(GroundIssue(
                    code="GROUND_ISOLATION_INTENT_UNKNOWN",
                    severity="WARN",
                    category="MULTI_GROUND",
                    title="多地系统主地不唯一：孤立地岛无法判定",
                    detail=msg,
                    recommendation="请硬件工程师确认系统主地网络及各地之间的单点汇接关系；确认前不要补桥接。",
                    alert_class="D",
                    requires_human_review=True,
                ))
            else:
                disconnected = set(all_gnd_names) - main_cluster
        if disconnected:
            # P0-7: never order a conductive bridge across a possible
            # isolation boundary. PE/ISO grounds, isolation devices or a
            # possible barrier keepout downgrade this to a D-class
            # human-review item with NO bridge instruction; only plain
            # same-domain grounds (AGND/DGND/PGND/GND) keep the ERROR.
            iso_reason = _isolation_intent_evidence(pcb, ground_nets, disconnected)
            if iso_reason:
                msg = (f"多地网络 {sorted(all_gnd_names)} 未发现导电单点汇接；{iso_reason}，"
                       "可能是合法隔离结构，无法判定是否应汇接。")
                warnings.append(msg)
                issues.append(GroundIssue(
                    code="GROUND_ISOLATION_INTENT_UNKNOWN",
                    severity="WARN",
                    category="MULTI_GROUND",
                    title="多地未汇接：隔离意图未知，需人工确认",
                    detail=msg,
                    recommendation="请硬件工程师确认地系统类型（隔离/PE/机壳/同域分区）；"
                                   "确认是同域分区前，不要跨隔离边界补 0Ω/磁珠桥接。",
                    alert_class="D",
                    requires_human_review=True,
                ))
            elif not connected_pairs:
                msg = f"检测到多个独立地网络 {sorted(all_gnd_names)}，但未发现 0Ω 电阻/磁珠单点汇接器件，可能存在地浮空断路风险。"
                warnings.append(msg)
                issues.append(GroundIssue(
                    code="MISSING_SINGLE_POINT_BRIDGE",
                    severity="ERROR",
                    category="MULTI_GROUND",
                    title="多地系统缺少单点汇接器件",
                    detail=msg,
                    recommendation=f"在 {sorted(all_gnd_names)} 分界处就近放置 0Ω 电阻、磁珠或 Net-Tie 实现单点接地。",
                ))
            else:
                isolated = [sorted(c) for c in gnd_clusters if c is not main_cluster]
                main_label = sorted(main_cluster) if main_cluster else []
                msg = (
                    f"多地系统存在未连通的孤立地岛 {isolated}（主地 {main_label}，"
                    f"依据：{main_basis}），缺少单点汇接器件。"
                )
                warnings.append(msg)
                issues.append(GroundIssue(
                    code="MISSING_SINGLE_POINT_BRIDGE",
                    severity="ERROR",
                    category="MULTI_GROUND",
                    title="部分地网络未与主地单点汇接",
                    detail=msg,
                    recommendation="补充 0Ω 电阻或磁珠将孤立地网单点连接至系统主地。",
                    net_name=isolated[0][0] if isolated else "",
                ))
        for pair, comps in bridge_objs_by_pair.items():
            comps = [c for c in comps if not is_dnp(c, None)]
            if "PE" in {classify_ground_net(pair[0]), classify_ground_net(pair[1])}:
                continue  # chassis multi-point bonding is often intentional
            if len(comps) >= 2:
                max_sep = max(
                    math.hypot(comps[i].x - comps[j].x, comps[i].y - comps[j].y) * MIL_TO_MM
                    for i in range(len(comps))
                    for j in range(i + 1, len(comps))
                )
                if max_sep > 10.0:
                    names = "、".join(c.designator for c in comps)
                    msg = f"{pair[0]} 与 {pair[1]} 存在多个相距较远的桥接器件（{names}，跨距 {max_sep:.1f}mm），可能形成地环路。"
                    warnings.append(msg)
                    issues.append(
                        GroundIssue(
                            code="MULTIPLE_GROUND_BRIDGES",
                            severity="WARN",
                            category="MULTI_GROUND",
                            title=f"{pair[0]}/{pair[1]} 多点桥接形成地环路风险",
                            detail=msg,
                            recommendation="将多处跨地桥接收敛为单一 0Ω 电阻/磁珠单点汇接。",
                            x_mil=comps[0].x,
                            y_mil=comps[0].y,
                            designator=comps[0].designator,
                        )
                    )

    keepouts = _copper_keepouts(pcb)
    if keepouts and all_gnd_names and not any(
        i.code == "GROUND_ISOLATION_INTENT_UNKNOWN" for i in issues
    ):
        # A copper keepout can split a ground pour or act as an isolation
        # barrier; filled-region geometry alone cannot prove continuity across
        # it, so degrade to cannot-judge instead of a silent clean PASS.
        anchor_net = (ground_nets.get("GND") or [sorted(all_gnd_names)[0]])[0]
        msg = (
            f"板上有 {len(keepouts)} 处铜皮禁布区；禁布区可能割裂地平面或构成隔离带，"
            "现有铺铜/禁布数据无法确认地平面连续性与隔离意图，M5 结论不能视为通过。"
        )
        warnings.append(msg)
        issues.append(GroundIssue(
            code="GROUND_ISOLATION_INTENT_UNKNOWN",
            severity="WARN",
            category="MULTI_GROUND",
            title="禁布区使地平面连续性/隔离意图不可判定",
            detail=msg,
            recommendation="请人工确认禁布区是否割裂地平面或构成隔离边界；确认前不要判定地平面无问题，也不要跨禁布区补桥接。",
            net_name=anchor_net,
            alert_class="D",
            requires_human_review=True,
        ))

    if not ground_pours_by_layer:
        msg = "未检测到任何地网络铺铜（POUR），建议在参考层铺设完整 GND 回流平面。"
        warnings.append(msg)
        if pcb.components or pcb.tracks:
            issues.append(
                GroundIssue(
                    code="NO_GROUND_POUR",
                    severity="WARN",
                    category="POWER_PLANE",
                    title="板面未检测到地网络铺铜",
                    detail=msg,
                    recommendation="在参考层（如底层或内电层）铺设完整 GND 铜皮并通过地过孔充分连接。",
                )
            )

    # 2. Build 2D copper layer spatial index per ground-poured layer
    choices: dict[int, ReferenceChoice] = {}
    if planes:
        gnd_indices_by_layer = planes.indices()
        for lid in sorted({t.layer_id for t in pcb.tracks if t.net_name and t.net_name not in all_gnd_names}):
            choice = choose_reference(_mtable, lid, set(gnd_indices_by_layer))
            choices[lid] = choice
            if choice.layer_id is None:
                detail = f"L{lid} 未判定跨缝：{choice.reason}。"
                warnings.append(detail)
                issues.append(GroundIssue(
                    "REFERENCE_UNRESOLVED", "WARN", "POWER_PLANE",
                    f"L{lid} 地参考待确认", detail, "核对物理叠层与实铺铜，再复查走线参考面。",
                    layer_id=lid, alert_class="D", requires_human_review=True,
                ))
    else:
        gnd_indices_by_layer = {}
        for lid in sorted(ground_pours_by_layer):
            idx = get_copper_index(pcb, lid, allowed_nets=all_gnd_names)
            if idx.regions:
                gnd_indices_by_layer[lid] = idx

    # 3. Power module & functional domain semantics (offline rules + optional LLM)
    semantics = infer_domain_semantics(pcb, schematic, endpoint=endpoint, timeout=timeout)
    high_speed_nets = set(diff_pair_nets or set())
    for net in pcb.nets:
        # Power rails (USB1_VBUS_FUSED, VBUS1, +5V...) match the ^USB
        # prefix but are DC power, not high-speed signals.
        if (
            not POWER_NET_RE.match(net)
            and "VBUS" not in net.upper()
            and re.match(r"^(?:USB|DP\d*|DM\d*|CAN[HL_]|485_|ETH_|TX[+-]|RX[+-])", net, re.I)
        ):
            high_speed_nets.add(net)

    # 4. Audit DCDC/LDO power modules
    # Schematic values (capacitor/inductor values live only in the schematic;
    # PCB components carry no "Value" attrs) feed the datasheet value checks.
    schematic_values: dict[str, str] | None = None
    if constraint_sheets is not None and schematic is not None:
        schematic_values = {
            des: sc.value for des, sc in schematic.components.items() if sc.value
        }
    confirmed_modules = []
    for cand in semantics.power_modules:
        if getattr(cand, "classification", "confirmed") == "unconfirmed":
            issues.append(GroundIssue(
                code="POWER_MODULE_UNCONFIRMED", severity="WARN",
                category="POWER_PLANE",
                title=f"{cand.designator} 电源模块定型证据不足",
                detail=(f"{cand.designator} 仅有拓扑单证据（连接电感），无型号/描述/SW 引脚语义，"
                        "不判定为 DCDC/LDO，也不跑电源模块全套检查；可能是连接器等器件。"),
                recommendation="人工确认器件类型后再评估回流；补原理图型号可自动确认。",
                designator=cand.designator, alert_class="D",
                requires_human_review=True,
            ))
        else:
            confirmed_modules.append(cand)
    power_reports = audit_power_modules(
        pcb, confirmed_modules, gnd_indices_by_layer, active_layers, all_gnd_names,
        constraint_sheets=constraint_sheets, schematic_values=schematic_values,
        role_table=_mtable, multilayer_config=_mcfg, planes=planes,
    )
    for pr in power_reports:
        issues.extend(pr.issues)
        if pr.status != "OK" and pr.issues:
            warnings.append(pr.issues[0].detail)

    # 5. Audit 2D split-plane crossings
    split_crossings = audit_split_plane_crossings(
        pcb,
        gnd_indices_by_layer,
        active_layers,
        all_gnd_names,
        high_speed_nets=high_speed_nets,
        analog_nets=semantics.analog_nets,
        switching_nets=semantics.switching_nets,
        clock_nets=semantics.clock_nets,
        references={lid: choice.layer_id for lid, choice in choices.items()} if planes else None,
    )
    cross_domain_cnt = sum(1 for c in split_crossings if c.kind == "CROSS_GROUND_DOMAIN")
    sw_split_cnt = sum(1 for c in split_crossings if c.kind == "SW_NODE_SPLIT_CROSSING")
    hs_ana_split_cnt = sum(
        1
        for c in split_crossings
        if c.kind == "REF_PLANE_SLOT_CROSSING" and c.signal_class in ("HIGH_SPEED", "ANALOG", "CLOCK")
    )
    if cross_domain_cnt:
        sample = next(c for c in split_crossings if c.kind == "CROSS_GROUND_DOMAIN")
        msg = f"检测到 {cross_domain_cnt} 处走线跨越不同地铜皮分割沟槽（如 {sample.net_name} 在 ({sample.x_mil:.0f}, {sample.y_mil:.0f}) mil 跨越 {sample.from_ground}/{sample.to_ground}）。"
        warnings.append(msg)
    if sw_split_cnt:
        sample = next(c for c in split_crossings if c.kind == "SW_NODE_SPLIT_CROSSING")
        warnings.append(f"检测到 {sw_split_cnt} 处开关节点跨越参考地平面分割缝（如 {sample.net_name} 缝宽 {sample.gap_mm:.2f}mm）。")
    if hs_ana_split_cnt:
        sample = next(
            c
            for c in split_crossings
            if c.kind == "REF_PLANE_SLOT_CROSSING" and c.signal_class in ("HIGH_SPEED", "ANALOG", "CLOCK")
        )
        warnings.append(
            f"检测到 {hs_ana_split_cnt} 处高速/模拟/时钟信号跨越参考地缝隙（如 {sample.net_name} 在 L{sample.layer_id} 跨过 L{sample.ref_layer_id} {sample.gap_mm:.2f}mm 缝隙）。"
        )
    elif split_crossings and not cross_domain_cnt and not sw_split_cnt:
        sample = split_crossings[0]
        warnings.append(
            f"检测到 {len(split_crossings)} 处走线跨越参考层 L{sample.ref_layer_id} 地铜皮分割缝（最大缝宽 {sample.gap_mm:.2f}mm，网络 {sample.net_name}）。"
        )

    for sc in split_crossings[:15]:
        issues.append(
            GroundIssue(
                code=sc.kind,
                severity=sc.severity,
                category="SPLIT_CROSSING",
                title=f"{sc.net_name} 跨参考平面分割（{sc.gap_mm:.2f}mm）",
                detail=sc.detail,
                recommendation=(
                    f"禁止跨 {sc.from_ground}/{sc.to_ground} 沟槽走线，请绕行至单点汇接处上方"
                    if sc.kind == "CROSS_GROUND_DOMAIN"
                    else f"将 {sc.net_name} 改线避开 L{sc.ref_layer_id} 铜皮缺口，或在两侧就近打 GND 过孔缝合回流路径。"
                ),
                x_mil=sc.x_mil,
                y_mil=sc.y_mil,
                layer_id=sc.layer_id,
                net_name=sc.net_name,
                finding_source="summary_only",
            )
        )

    # 6. Audit unified-ground analog/power mixing
    domain_mixing = audit_analog_power_mixing(pcb, semantics, power_reports, ground_topology)
    if domain_mixing:
        top_mix = domain_mixing[0]
        warnings.append(
            f"检测到 {len(domain_mixing)} 处模拟链路与开关电源空间混排/过近耦合风险（最近 {top_mix.analog_item} 距 {top_mix.power_item} 仅 {top_mix.distance_mm:.2f}mm）；建议保持统一地平面并拉大物理分区间距而非盲目割地。"
        )
        for dm in domain_mixing[:10]:
            issues.append(
                GroundIssue(
                    code=dm.kind,
                    severity=dm.severity,
                    category="DOMAIN_MIXING",
                    title=f"模拟/功率混排：{dm.analog_item} 距 {dm.power_item} {dm.distance_mm:.2f}mm",
                    detail=dm.detail,
                    recommendation=dm.recommendation,
                    x_mil=dm.x_mil,
                    y_mil=dm.y_mil,
                    designator=dm.analog_item if dm.analog_kind == "COMPONENT" else dm.power_module,
                    net_name=dm.analog_item if dm.analog_kind == "TRACK" else "",
                    finding_source="summary_only",
                )
            )

    domain_zones = _build_domain_zones(pcb, semantics)
    issues.sort(key=lambda i: (0 if i.severity == "ERROR" else 1, i.category, i.code))

    return GroundAuditSummary(
        ground_nets=ground_nets,
        ground_pours_by_layer=ground_pours_by_layer,
        bridge_components=bridge_components,
        warnings=warnings,
        ground_topology=ground_topology,
        active_copper_layers=active_layers,
        power_modules=power_reports,
        split_crossings=split_crossings,
        domain_mixing=domain_mixing,
        issues=issues,
        domain_zones=domain_zones,
        semantic_source=semantics.source,
        notices=list(semantics.notices) + ([n] if (n := dispatch_note(_mdispatch)) else []),
        recognition_coverage=dict(semantics.recognition_coverage),
        reference_choices=choices,
        model_review=semantics.adjudications,
        ground_inventory=ground_system_inventory(pcb, ground_nets, bridge_objs_by_pair),
        stackup_route=_mdispatch.route,
    )
