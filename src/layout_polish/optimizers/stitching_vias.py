"""M6c stitching-via optimizer: bridge disjoint reference planes, safely.

Only events whose evidence is sufficient
(:func:`layout_polish.checkers.stitching.stitching_fix_evidence` --
provably missing bridge, continuous ``GROUND_PLANE`` reference on both
sides, same ground net pour on both sides) are attempted. A candidate
position must additionally, all at once:

- lie within the stitch window of the layer-change via;
- pass full barrel clearance (pads / vias / other-net tracks / keepouts /
  board outline) via ``_ViaObstacleIndex.is_via_safe``;
- land (centre inside filled region) on the same-net pour of a
  ground-plane reference layer on BOTH sides -- proximity alone is not
  stitching, and a via landing on only one side is a fake repair;
- not pierce any other-net pour (no reliance on a later pour rebuild
  creating an antipad).

Anything else is a skip with a reason, never a placed via. Writeback
uses ``Epcb2Writer`` (snapshot + LF + format validate) like gnd-vias.
Placed vias still need a pour rebuild in JLCEDA and live verification;
the report says so (``pour_rebuild_status``) instead of claiming
electrical improvement.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from layout_polish.checkers.multilayer_config import MultilayerConfig

from layout_polish.bridge.lceda_cli import LcedaCli
# NOTE: checkers.cross_layer / checkers.stitching / multilayer_config
# are imported lazily inside place_stitching_vias.  Top-level imports
# here close a cycle (checkers.power_graph -> optimizers/__init__ ->
# stitching_vias -> checkers.stitching -> power_graph) that broke
# import-order-sensitive entry points (ablation / eval_models).
from layout_polish.optimizers.canvas_ops import build_gnd_vias_canvas_ops
from layout_polish.optimizers.geometry2d import point_in_filled_region
from layout_polish.optimizers.gnd_vias import (
    MIL_TO_MM,
    _ViaObstacleIndex,
    _infer_board_via_spec,
)
from layout_polish.parser.epcb2_writer import Epcb2Writer, WriteBackResult
from layout_polish.parser.eprj3_loader import PcbModel, ViaItem


@dataclass
class PlacedStitchingVia:
    event_via_id: str
    event_net: str
    ground_net: str
    via_id: str
    via_x: float
    via_y: float
    via_diameter_mil: float
    hole_diameter_mil: float
    dist_to_event_mm: float
    contact_layers_before: list[int]
    contact_layers_after: list[int]

    # canvas_ops builder compatibility (gnd-vias shape, no fanout line)
    designator: str = ""
    pad_num: str = ""
    layer_id: int = 1
    pad_x: float = 0.0
    pad_y: float = 0.0
    fanout_line_id: str = ""
    fanout_width_mil: float = 0.0

    @property
    def net_name(self) -> str:
        return self.ground_net

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_via_id": self.event_via_id,
            "event_net": self.event_net,
            "net": self.ground_net,
            "via_id": self.via_id,
            "via_mil": [round(self.via_x, 3), round(self.via_y, 3)],
            "via_diameter_mil": round(self.via_diameter_mil, 3),
            "hole_diameter_mil": round(self.hole_diameter_mil, 3),
            "dist_to_event_mm": round(self.dist_to_event_mm, 3),
            "contact_layers_before": list(self.contact_layers_before),
            "contact_layers_after": list(self.contact_layers_after),
            "lands_on_ref_pour": True,
            "repair_status": "bridges_both_reference_planes",
            "counts_as_fixed": True,
        }


@dataclass
class StitchingViaReport:
    pcb_path: str
    dry_run: bool
    before_missing: int
    placed: list[PlacedStitchingVia] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    canvas_ops: dict[str, Any] = field(default_factory=dict)
    writeback: WriteBackResult | None = None

    @property
    def after_missing(self) -> int:
        # Same caliber as before: only vias verified to contact the
        # same-net pour on both reference sides reduce the count.
        return max(0, self.before_missing - len(self.placed))

    def to_dict(self) -> dict[str, Any]:
        return {
            "pcb_path": self.pcb_path,
            "dry_run": self.dry_run,
            "before": {"stitching_missing": self.before_missing},
            "after": {"stitching_missing": self.after_missing},
            "summary": {
                "placed_count": len(self.placed),
                "skipped_count": len(self.skipped),
                "fixed_stitching": len(self.placed),
            },
            "placed": [p.to_dict() for p in self.placed],
            "applied": [p.to_dict() for p in self.placed],
            "skipped": list(self.skipped),
            "notices": list(self.notices),
            "pour_rebuild_status": (
                "REQUIRED_UNVERIFIED" if self.placed else "NOT_REQUIRED"),
            "canvas_ops": self.canvas_ops,
            "writeback": self.writeback.to_dict() if self.writeback else None,
        }


def _contact_layers(
    obs: _ViaObstacleIndex, x: float, y: float, net: str, layers: list[int],
) -> list[int]:
    hits: list[int] = []
    for lid in layers:
        for pnet, outer, holes, pbox in obs.layer_pours.get(int(lid), []):
            if pnet != net:
                continue
            if pbox[0] <= x <= pbox[2] and pbox[1] <= y <= pbox[3] and \
                    point_in_filled_region(x, y, outer, holes):
                hits.append(int(lid))
                break
    return hits


def _pierces_other_net_pour(
    obs: _ViaObstacleIndex, x: float, y: float, net: str,
) -> bool:
    for regions in obs.layer_pours.values():
        for pnet, outer, holes, pbox in regions:
            if pnet == net or not pnet:
                continue
            if pbox[0] <= x <= pbox[2] and pbox[1] <= y <= pbox[3] and \
                    point_in_filled_region(x, y, outer, holes):
                return True
    return False


def place_stitching_vias(
    pcb: PcbModel,
    *,
    dry_run: bool = False,
    only_event_via_ids: set[str] | frozenset[str] | None = None,
    window_mm: float | None = None,
    via_diameter_mil: float | None = None,
    hole_diameter_mil: float | None = None,
    min_clearance_mil: float = 6.0,
    board_margin_mil: float = 15.0,
    validate: bool = True,
    allow_preexisting_errors: bool = True,
    allow_active_session: bool = False,
    backup_dir: str | Path | None = None,
    cli: LcedaCli | None = None,
    lceda_bin: str | None = None,
    role_table: Any = None,
    config: MultilayerConfig | None = None,
) -> StitchingViaReport:
    """Place bridging stitching vias for evidence-sufficient M6c events.

    ``only_event_via_ids`` restricts placement to the layer-change vias
    of the selected findings; ``None`` considers every eligible event.
    """
    from layout_polish.checkers.cross_layer import build_cross_layer_topology
    from layout_polish.checkers.multilayer_config import MultilayerConfig
    from layout_polish.checkers.stitching import (
        assess_layer_change_stitching,
        stitching_fix_evidence,
    )

    cfg = config or MultilayerConfig.defaults()
    window = float(window_mm) if window_mm is not None else float(cfg.stitch_window_mm)
    topology = build_cross_layer_topology(pcb, role_table=role_table, config=cfg)
    report = assess_layer_change_stitching(
        pcb, topology, role_table=role_table, config=cfg)
    default_vd, default_hd = _infer_board_via_spec(pcb)
    vd = float(via_diameter_mil) if via_diameter_mil is not None else default_vd
    hd = float(hole_diameter_mil) if hole_diameter_mil is not None else default_hd
    if hd >= vd - 4.0:
        hd = max(6.0, vd - 8.0)
    via_radius = vd * 0.5

    obs = _ViaObstacleIndex(pcb)
    placed: list[PlacedStitchingVia] = []
    skipped: list[dict[str, Any]] = []
    before_missing = 0
    bridged_events: set[str] = set()

    for assessment in report.assessments:
        if only_event_via_ids is not None and \
                assessment.via_id not in only_event_via_ids:
            continue
        evidence = stitching_fix_evidence(assessment, pcb)
        if assessment.verdict == "B":
            before_missing += 1
        if not evidence["eligible"]:
            if only_event_via_ids is not None:
                skipped.append({
                    "event_via_id": assessment.via_id,
                    "designator": "",
                    "reason_code": "STITCHING_EVIDENCE_INSUFFICIENT",
                    "detail": f"换层过孔 {assessment.via_id}：{evidence['reason']}，未打孔。",
                })
            continue
        if assessment.via_id in bridged_events:
            continue
        net = str(evidence["ground_net"])
        layers_before = [int(x) for x in evidence["plane_layers_before"]]
        layers_after = [int(x) for x in evidence["plane_layers_after"]]
        # Candidate rings around the layer-change via, nearest first.
        best: tuple[float, float, float, list[int], list[int]] | None = None
        max_r_mil = window / MIL_TO_MM
        radii = [max_r_mil * (k / 12.0) for k in range(1, 13)]
        for r in radii:
            for deg in range(0, 360, 10):
                rad = math.radians(float(deg))
                vx = round(assessment.x + r * math.cos(rad), 2)
                vy = round(assessment.y + r * math.sin(rad), 2)
                if not obs.is_via_safe(
                        vx, vy, net, via_radius,
                        float(min_clearance_mil), float(board_margin_mil)):
                    continue
                if _pierces_other_net_pour(obs, vx, vy, net):
                    continue
                hits_before = _contact_layers(obs, vx, vy, net, layers_before)
                if not hits_before:
                    continue
                hits_after = _contact_layers(obs, vx, vy, net, layers_after)
                if not hits_after:
                    continue
                dist_mm = math.hypot(vx - assessment.x, vy - assessment.y) * MIL_TO_MM
                if best is None or dist_mm < best[0]:
                    best = (dist_mm, vx, vy, hits_before, hits_after)
            if best is not None:
                break  # nearest ring with a valid bridge wins
        if best is None:
            skipped.append({
                "event_via_id": assessment.via_id,
                "designator": "",
                "reason_code": "NO_BRIDGING_POSITION",
                "detail": (
                    f"换层过孔 {assessment.via_id} 周围 {window:.1f}mm 内无同时"
                    f"落双侧同网（{net}）地平面、间距安全且不穿异网铺铜的位置，"
                    "未打孔、不计已修复，仅建议人工选位。"),
            })
            continue
        dist_mm, vx, vy, hits_before, hits_after = best
        item = PlacedStitchingVia(
            event_via_id=assessment.via_id, event_net=assessment.net,
            ground_net=net, via_id=f"dry_stitch_via_{len(placed) + 1}",
            via_x=vx, via_y=vy, via_diameter_mil=vd, hole_diameter_mil=hd,
            dist_to_event_mm=dist_mm,
            contact_layers_before=hits_before, contact_layers_after=hits_after,
            designator=assessment.via_id, pad_x=vx, pad_y=vy)
        placed.append(item)
        bridged_events.add(assessment.via_id)
        obs.add_via(ViaItem(via_id=item.via_id, net_name=net, x=vx, y=vy,
                            diameter=vd, hole_diameter=hd))

    notices: list[str] = []
    if placed:
        notices.append(
            f"新增 {len(placed)} 颗缝合过孔，均已验证同时落双侧同网地平面；"
            "写回后请在嘉立创 EDA 重建铺铜（Shift+B）并复检，"
            "重建前不计 verified、不声明电气改善。")
    writeback: WriteBackResult | None = None
    if not dry_run and placed:
        writer = Epcb2Writer(pcb.pcb_path)
        for item in placed:
            item.via_id, _ = writer.add_record("VIA", {
                "partitionId": "", "groupId": 0, "netName": item.ground_net,
                "ruleName": "", "centerX": item.via_x, "centerY": item.via_y,
                "holeDiameter": item.hole_diameter_mil,
                "viaDiameter": item.via_diameter_mil, "viaType": "NORMAL",
                "topSolderExpansion": None, "bottomSolderExpansion": None,
                "locked": False, "unusedInnerLayers": [],
            })
        writeback = writer.commit(
            backup_dir=backup_dir, validate=validate, lenient=True,
            allow_preexisting_errors=allow_preexisting_errors,
            allow_active_session=allow_active_session,
            cli=cli, lceda_bin=lceda_bin)
    pour_layers = sorted({int(p.layer_id) for p in pcb.pours})
    canvas_ops = build_gnd_vias_canvas_ops(placed, pour_layers)
    canvas_ops["command"] = "stitching-vias"
    return StitchingViaReport(
        pcb_path=str(pcb.pcb_path), dry_run=dry_run,
        before_missing=before_missing, placed=placed, skipped=skipped,
        notices=notices, canvas_ops=canvas_ops, writeback=writeback)
