"""M1: PCB silkscreen 2D collision auditor & global collision-free auto-layout optimizer.

Unifies 2D obstacle detection (oriented copper pads, rounded/polygonal board outlines
& cutouts, standalone silkscreen strings, and sibling designators) with multi-objective
candidate scoring (component proximity, unified orientation, ownership unambiguity,
body avoidance, clearance, and stability) + SA/local-search optimization and safe
`Epcb2Writer` writeback (snapshot backup + LF output + `lceda-pro format validate`
zero-new-ERROR gate). Small vias are intentionally excluded from collision rules.
"""

from __future__ import annotations

import copy
import math
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from layout_polish.bridge.lceda_cli import LcedaCli
from layout_polish.optimizers.canvas_ops import build_silkscreen_canvas_ops
from layout_polish.optimizers.geometry2d import SpatialHash2D, aabb_distance, aabb_intersects_aabb
from layout_polish.optimizers.silkscreen_grid import SilkscreenObstacleMap
from layout_polish.optimizers.silkscreen_solver import (
    SilkscreenSolverConfig,
    solve_silkscreen_layout,
)
from layout_polish.parser.epcb2_writer import Epcb2Writer, WriteBackResult
from layout_polish.parser.eprj3_loader import ComponentItem, PcbModel, SilkscreenItem, load_pcb_file


@dataclass
class SilkscreenAuditReport:
    total_visible: int
    pad_overlaps: list[dict[str, Any]]
    silk_overlaps: list[dict[str, Any]]
    non_standard_angles: list[dict[str, Any]]
    undersized_text: list[dict[str, Any]]
    out_of_board: list[dict[str, Any]] = field(default_factory=list)

    @property
    def total_conflicts(self) -> int:
        """Total spatial collision conflicts (pad + silk-to-silk + out-of-board)."""
        return len(self.pad_overlaps) + len(self.silk_overlaps) + len(self.out_of_board)

    @property
    def total_issues(self) -> int:
        """Total M1 DFM issues including non-standard angles and undersized text."""
        return self.total_conflicts + len(self.non_standard_angles) + len(self.undersized_text)

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_visible_designators": self.total_visible,
            "pad_overlap_count": len(self.pad_overlaps),
            "silk_overlap_count": len(self.silk_overlaps),
            "out_of_board_count": len(self.out_of_board),
            "total_conflict_count": self.total_conflicts,
            "non_standard_angle_count": len(self.non_standard_angles),
            "undersized_text_count": len(self.undersized_text),
            "total_issue_count": self.total_issues,
            "samples": {
                "pad_overlaps": self.pad_overlaps[:8],
                "silk_overlaps": self.silk_overlaps[:8],
                "out_of_board": self.out_of_board[:8],
            },
        }


def audit_silkscreen(
    pcb: PcbModel,
    min_font_size_mil: float = 31.5,  # ~0.8mm JLC recommended readable height
    min_stroke_mil: float = 5.5,      # ~0.14mm JLC recommended silkscreen stroke
    *,
    pad_margin_mil: float = 2.0,
    silk_margin_mil: float = 2.0,
    board_margin_mil: float = 8.0,
    mounting_hole_margin_mil: float = 12.0,
    use_solder_mask_expansion: bool = True,
) -> SilkscreenAuditReport:
    """Audit visible PCB designators for pad/board/silk collisions and JLC DFM limits."""
    items: list[SilkscreenItem] = [
        c.silkscreen
        for c in pcb.components.values()
        if c.silkscreen is not None and c.silkscreen.visible and c.silkscreen.designator
    ]
    obs_map = SilkscreenObstacleMap(
        pcb,
        pad_margin_mil=pad_margin_mil,
        silk_margin_mil=silk_margin_mil,
        board_margin_mil=board_margin_mil,
        mounting_hole_margin_mil=mounting_hole_margin_mil,
        use_solder_mask_expansion=use_solder_mask_expansion,
    )
    item_boxes = [(it, it.approx_bbox()) for it in items]

    pad_overlaps: list[dict[str, Any]] = []
    silk_overlaps: list[dict[str, Any]] = []
    out_of_board: list[dict[str, Any]] = []
    non_standard_angles: list[dict[str, Any]] = []
    undersized_text: list[dict[str, Any]] = []

    for it, box in item_boxes:
        cx = round((box[0] + box[2]) * 0.5, 2)
        cy = round((box[1] + box[3]) * 0.5, 2)
        pad_hit = obs_map.find_pad_overlap(box, it.layer_id)
        if pad_hit is not None:
            pad_overlaps.append(
                {"designator": it.designator, "pad": pad_hit.label, "layerId": it.layer_id, "x_mil": cx, "y_mil": cy}
            )

        if not obs_map.is_inside_board(box):
            edge_clr, detail = obs_map.describe_board_violation(box)
            out_of_board.append(
                {
                    "designator": it.designator,
                    "layerId": it.layer_id,
                    "x_mil": cx,
                    "y_mil": cy,
                    "bbox_mil": [round(v, 2) for v in box],
                    "edge_clearance_mil": edge_clr,
                    "detail": detail,
                }
            )

        static_silk_hit = obs_map.find_static_silk_overlap(box, it.layer_id)
        if static_silk_hit is not None:
            silk_overlaps.append(
                {"a": it.designator, "b": static_silk_hit.label, "layerId": it.layer_id, "x_mil": cx, "y_mil": cy}
            )

        norm_ang = round(it.angle) % 360
        if norm_ang not in (0, 90, 180, 270):  # all cardinal orientations are readable/standard
            non_standard_angles.append({"designator": it.designator, "angle": norm_ang, "x_mil": cx, "y_mil": cy})

        if it.font_size < min_font_size_mil or it.stroke_width < min_stroke_mil:
            undersized_text.append(
                {
                    "designator": it.designator,
                    "fontSize_mil": it.font_size,
                    "strokeWidth_mil": it.stroke_width,
                    "x_mil": cx,
                    "y_mil": cy,
                }
            )

    # Spatial-hashed silkscreen-to-silkscreen overlap detection (O(m log m) vs O(m^2))
    silk_grids: dict[int, SpatialHash2D] = {}
    for idx_i, (it_i, box_i) in enumerate(item_boxes):
        g = silk_grids.get(it_i.layer_id)
        if g is None:
            g = SpatialHash2D(120.0)
            silk_grids[it_i.layer_id] = g
        g.insert(box_i, idx_i)
    for i, (it_a, box_a) in enumerate(item_boxes):
        for j in sorted(silk_grids[it_a.layer_id].query(box_a, margin=silk_margin_mil)):
            if j <= i:
                continue
            it_b, box_b = item_boxes[j]
            if aabb_intersects_aabb(box_a, box_b, margin=silk_margin_mil):
                mx = round(((box_a[0] + box_a[2]) + (box_b[0] + box_b[2])) * 0.25, 2)
                my = round(((box_a[1] + box_a[3]) + (box_b[1] + box_b[3])) * 0.25, 2)
                silk_overlaps.append(
                    {"a": it_a.designator, "b": it_b.designator, "layerId": it_a.layer_id, "x_mil": mx, "y_mil": my}
                )

    return SilkscreenAuditReport(
        total_visible=len(items),
        pad_overlaps=pad_overlaps,
        silk_overlaps=silk_overlaps,
        non_standard_angles=non_standard_angles,
        undersized_text=undersized_text,
        out_of_board=out_of_board,
    )


@dataclass
class SilkscreenAction:
    designator: str
    attr_id: str
    layer_id: int
    old_x: float
    old_y: float
    old_angle: float
    old_font_size: float
    old_stroke_width: float
    new_x: float
    new_y: float
    new_angle: float
    new_font_size: float
    new_stroke_width: float
    displacement_mil: float
    dist_to_comp_mil: float
    clearance_mil: float
    reasons: list[str] = field(default_factory=list)
    origin: str = "LEFT_BOTTOM"
    mirror: bool = False
    component_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "designator": self.designator,
            "attr_id": self.attr_id,
            "layerId": self.layer_id,
            "from": {
                "x_mil": round(self.old_x, 3),
                "y_mil": round(self.old_y, 3),
                "angle_deg": round(self.old_angle, 1),
                "fontSize_mil": round(self.old_font_size, 3),
                "strokeWidth_mil": round(self.old_stroke_width, 3),
            },
            "to": {
                "x_mil": round(self.new_x, 3),
                "y_mil": round(self.new_y, 3),
                "angle_deg": round(self.new_angle, 1),
                "fontSize_mil": round(self.new_font_size, 3),
                "strokeWidth_mil": round(self.new_stroke_width, 3),
            },
            "displacement_mil": round(self.displacement_mil, 2),
            "dist_to_comp_mil": round(self.dist_to_comp_mil, 2),
            "clearance_mil": round(self.clearance_mil, 2),
            "reasons": self.reasons,
        }


@dataclass
class SilkscreenSkipped:
    designator: str
    attr_id: str
    layer_id: int
    reason_code: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "designator": self.designator,
            "attr_id": self.attr_id,
            "layerId": self.layer_id,
            "reason_code": self.reason_code,
            "detail": self.detail,
        }


@dataclass
class SilkscreenOptimizeReport:
    pcb_path: str
    dry_run: bool
    before: SilkscreenAuditReport
    after: SilkscreenAuditReport
    applied: list[SilkscreenAction] = field(default_factory=list)
    unchanged_count: int = 0
    skipped: list[SilkscreenSkipped] = field(default_factory=list)
    conflict_reduction_pct: float = 100.0
    issue_reduction_pct: float = 100.0
    sa_steps_run: int = 0
    preferred_angle_deg: float = 0.0
    before_unified_orientation_pct: float = 100.0
    after_unified_orientation_pct: float = 100.0
    before_avg_dist_to_comp_mil: float = 0.0
    after_avg_dist_to_comp_mil: float = 0.0
    after_max_dist_to_comp_mil: float = 0.0
    writeback: WriteBackResult | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "pcb_path": self.pcb_path,
            "dry_run": self.dry_run,
            "before": self.before.to_dict(),
            "after": self.after.to_dict(),
            "summary": {
                "applied_count": len(self.applied),
                "unchanged_count": self.unchanged_count,
                "skipped_count": len(self.skipped),
                "skip_reasons": dict(Counter(s.reason_code for s in self.skipped)),
                "before_conflicts": self.before.total_conflicts,
                "after_conflicts": self.after.total_conflicts,
                "conflict_reduction_pct": round(self.conflict_reduction_pct, 2),
                "before_issues": self.before.total_issues,
                "after_issues": self.after.total_issues,
                "issue_reduction_pct": round(self.issue_reduction_pct, 2),
                "sa_steps_run": self.sa_steps_run,
                "preferred_angle_deg": round(self.preferred_angle_deg, 1),
                "before_unified_orientation_pct": round(self.before_unified_orientation_pct, 2),
                "after_unified_orientation_pct": round(self.after_unified_orientation_pct, 2),
                "before_avg_dist_to_comp_mil": round(self.before_avg_dist_to_comp_mil, 2),
                "after_avg_dist_to_comp_mil": round(self.after_avg_dist_to_comp_mil, 2),
                "after_max_dist_to_comp_mil": round(self.after_max_dist_to_comp_mil, 2),
            },
            "applied": [a.to_dict() for a in self.applied],
            "skipped": [s.to_dict() for s in self.skipped],
            "canvas_ops": build_silkscreen_canvas_ops(self.applied),
            "writeback": self.writeback.to_dict() if self.writeback is not None else None,
        }


def _collect_before_reasons(report: SilkscreenAuditReport) -> dict[str, list[str]]:
    reasons: dict[str, list[str]] = {}
    for hit in report.pad_overlaps:
        reasons.setdefault(hit["designator"], []).append("PAD_OVERLAP")
    for hit in report.out_of_board:
        reasons.setdefault(hit["designator"], []).append("OUT_OF_BOARD")
    for hit in report.silk_overlaps:
        reasons.setdefault(hit["a"], []).append("SILK_OVERLAP")
        b = hit["b"]
        if not str(b).startswith("STRING("):
            reasons.setdefault(b, []).append("SILK_OVERLAP")
    for hit in report.non_standard_angles:
        reasons.setdefault(hit["designator"], []).append("NON_STANDARD_ANGLE")
    for hit in report.undersized_text:
        reasons.setdefault(hit["designator"], []).append("UNDERSIZED_TEXT")
    return {k: sorted(set(v)) for k, v in reasons.items()}


def _reduction_pct(before_cnt: int, after_cnt: int) -> float:
    if before_cnt <= 0:
        return 100.0 if after_cnt == 0 else 0.0
    return max(0.0, (before_cnt - after_cnt) * 100.0 / before_cnt)


def optimize_silkscreen(
    pcb: PcbModel | str | Path,
    *,
    pad_margin_mil: float = 2.0,
    silk_margin_mil: float = 2.0,
    board_margin_mil: float = 8.0,
    mounting_hole_margin_mil: float = 12.0,
    use_solder_mask_expansion: bool = True,
    min_font_size_mil: float = 31.5,
    min_stroke_mil: float = 5.5,
    target_font_size_mil: float | None = None,
    target_stroke_mil: float | None = None,
    allow_adaptive_font_shrink: bool = True,
    preferred_angle_deg: float | None = None,
    max_search_radius_mil: float = 520.0,
    sa_iterations: int = 3200,
    seed: int = 42,
    repack_all: bool = False,
    dry_run: bool = False,
    validate: bool = True,
    allow_preexisting_errors: bool = True,
    allow_active_session: bool = False,
    backup_dir: str | Path | None = None,
    cli: LcedaCli | None = None,
    lceda_bin: str | None = None,
    only_designators: set[str] | frozenset[str] | None = None,
) -> SilkscreenOptimizeReport:
    """Globally optimize visible PCB silkscreen designators and safely write back via `Epcb2Writer`.

    ``only_designators`` restricts movement to the given designators;
    every other visible silkscreen is treated as a fixed obstacle (same
    mechanics as locked silkscreen, but NOT reported as locked-skipped).
    ``None`` keeps the legacy whole-board behaviour.
    """
    model = load_pcb_file(Path(pcb)) if isinstance(pcb, (str, Path)) else pcb
    audit_kwargs = {
        "min_font_size_mil": min_font_size_mil,
        "min_stroke_mil": min_stroke_mil,
        "pad_margin_mil": pad_margin_mil,
        "silk_margin_mil": silk_margin_mil,
        "board_margin_mil": board_margin_mil,
        "mounting_hole_margin_mil": mounting_hole_margin_mil,
        "use_solder_mask_expansion": use_solder_mask_expansion,
    }
    before_report = audit_silkscreen(model, **audit_kwargs)
    before_reasons = _collect_before_reasons(before_report)

    movable_pairs: list[tuple[SilkscreenItem, ComponentItem]] = []
    locked_items: list[SilkscreenItem] = []
    fixed_items: list[SilkscreenItem] = []  # unselected: fixed obstacles, not "locked"
    skipped: list[SilkscreenSkipped] = []

    for comp in sorted(model.components.values(), key=lambda c: (c.designator, c.comp_id)):
        silk = comp.silkscreen
        if silk is None or not silk.visible or not silk.designator:
            continue
        if silk.locked:
            locked_items.append(silk)
            skipped.append(
                SilkscreenSkipped(
                    designator=silk.designator,
                    attr_id=silk.attr_id,
                    layer_id=silk.layer_id,
                    reason_code="LOCKED_SILKSCREEN",
                    detail="丝印属性已锁定（locked=true），自动保留原位并作为固定障碍物避让",
                )
            )
        elif only_designators is not None and silk.designator not in only_designators:
            fixed_items.append(silk)
        else:
            movable_pairs.append((silk, comp))

    obs_map = SilkscreenObstacleMap(
        model,
        pad_margin_mil=pad_margin_mil,
        silk_margin_mil=silk_margin_mil,
        board_margin_mil=board_margin_mil,
        mounting_hole_margin_mil=mounting_hole_margin_mil,
        use_solder_mask_expansion=use_solder_mask_expansion,
        locked_designators=locked_items + fixed_items,
    )
    cfg = SilkscreenSolverConfig(
        pad_margin_mil=pad_margin_mil,
        silk_margin_mil=silk_margin_mil,
        board_margin_mil=board_margin_mil,
        min_font_size_mil=min_font_size_mil,
        min_stroke_mil=min_stroke_mil,
        target_font_size_mil=target_font_size_mil,
        target_stroke_mil=target_stroke_mil,
        allow_adaptive_font_shrink=allow_adaptive_font_shrink,
        preferred_angle_deg=preferred_angle_deg,
        max_search_radius_mil=max_search_radius_mil,
        sa_iterations=sa_iterations,
        seed=seed,
        repack_all=repack_all,
    )

    solver_res = solve_silkscreen_layout(movable_pairs, obs_map, cfg, locked_items=locked_items + fixed_items)
    applied: list[SilkscreenAction] = []
    unchanged_count = 0
    action_by_attr: dict[str, SilkscreenAction] = {}

    for out in solver_res.outcomes:
        if out.skip_reason_code is not None or out.chosen is None:
            skipped.append(
                SilkscreenSkipped(
                    designator=out.item.designator,
                    attr_id=out.item.attr_id,
                    layer_id=out.item.layer_id,
                    reason_code=out.skip_reason_code or "NO_COLLISION_FREE_SLOT",
                    detail=out.skip_detail,
                )
            )
            continue

        if not out.changed:
            unchanged_count += 1
            continue

        cand = out.chosen
        reasons = list(before_reasons.get(out.item.designator, []))
        if round(out.item.angle) % 360 != round(cand.angle) % 360 and "NON_STANDARD_ANGLE" not in reasons:
            reasons.append("ORIENTATION_UNIFIED")
        if target_font_size_mil is not None and abs(cand.font_size - out.item.font_size) > 1e-4:
            reasons.append("FONT_NORMALIZED")
        if target_stroke_mil is not None and abs(cand.stroke_width - out.item.stroke_width) > 1e-4:
            reasons.append("STROKE_NORMALIZED")
        if not reasons:
            orig_box = out.item.approx_bbox()
            orig_dist = aabb_distance(orig_box, obs_map.comp_bodies[out.comp.comp_id])
            _, orig_other_ov, _ = obs_map.body_and_ambiguity_metrics(orig_box, out.comp.comp_id, out.item.layer_id)
            if orig_other_ov > 0.10:
                reasons.append("BODY_AVOIDANCE")
            elif orig_dist > 20.0 and cand.dist_to_comp < orig_dist - 3.0:
                reasons.append("PROXIMITY_OPTIMIZED")
            else:
                reasons.append("REPACK" if repack_all else "NEIGHBOR_NUDGE")

        action = SilkscreenAction(
            designator=out.item.designator,
            attr_id=out.item.attr_id,
            layer_id=out.item.layer_id,
            old_x=out.item.x,
            old_y=out.item.y,
            old_angle=out.item.angle,
            old_font_size=out.item.font_size,
            old_stroke_width=out.item.stroke_width,
            new_x=cand.x,
            new_y=cand.y,
            new_angle=cand.angle,
            new_font_size=cand.font_size,
            new_stroke_width=cand.stroke_width,
            displacement_mil=math.hypot(cand.x - out.item.x, cand.y - out.item.y),
            dist_to_comp_mil=cand.dist_to_comp,
            clearance_mil=cand.clearance_mil,
            reasons=sorted(set(reasons)),
            origin=out.item.origin,
            mirror=bool(out.item.mirror),
            component_id=out.item.component_id,
        )
        applied.append(action)
        action_by_attr[action.attr_id] = action

    writeback_res: WriteBackResult | None = None
    if not dry_run and applied:
        writer = Epcb2Writer(model.pcb_path)
        for act in applied:
            patch: dict[str, Any] = {
                "x": round(act.new_x, 4),
                "y": round(act.new_y, 4),
                "angle": round(act.new_angle, 4),
            }
            if abs(act.new_font_size - act.old_font_size) > 1e-4:
                patch["fontSize"] = round(act.new_font_size, 4)
            if abs(act.new_stroke_width - act.old_stroke_width) > 1e-4:
                patch["strokeWidth"] = round(act.new_stroke_width, 4)
            writer.update_record("ATTR", act.attr_id, patch)

        writeback_res = writer.commit(
            backup_dir=backup_dir,
            validate=validate,
            lenient=True,
            allow_preexisting_errors=allow_preexisting_errors,
            allow_active_session=allow_active_session,
            cli=cli,
            lceda_bin=lceda_bin,
        )
        after_report = audit_silkscreen(load_pcb_file(model.pcb_path), **audit_kwargs)
    else:
        sim_pcb = copy.copy(model)
        sim_comps: dict[str, ComponentItem] = {}
        for cid, comp in model.components.items():
            c_copy = copy.copy(comp)
            if comp.silkscreen is not None and comp.silkscreen.attr_id in action_by_attr:
                act = action_by_attr[comp.silkscreen.attr_id]
                s_copy = copy.copy(comp.silkscreen)
                s_copy.x = act.new_x
                s_copy.y = act.new_y
                s_copy.angle = act.new_angle
                s_copy.font_size = act.new_font_size
                s_copy.stroke_width = act.new_stroke_width
                c_copy.silkscreen = s_copy
            sim_comps[cid] = c_copy
        sim_pcb.components = sim_comps
        after_report = audit_silkscreen(sim_pcb, **audit_kwargs)

    pref_deg = solver_res.preferred_angle_deg
    pref_int = int(pref_deg)
    before_angs: list[int] = []
    after_angs: list[int] = []
    before_dists: list[float] = []
    after_dists: list[float] = []
    for comp in model.components.values():
        sk = comp.silkscreen
        if sk is None or not sk.visible or not sk.designator:
            continue
        b_ang = round(sk.angle) % 360
        b_dist = aabb_distance(sk.approx_bbox(), obs_map.comp_bodies[comp.comp_id])
        before_angs.append(b_ang)
        before_dists.append(b_dist)
        act = action_by_attr.get(sk.attr_id)
        if act is not None:
            after_angs.append(round(act.new_angle) % 360)
            after_dists.append(act.dist_to_comp_mil)
        else:
            after_angs.append(b_ang)
            after_dists.append(b_dist)

    n_vis = len(before_angs)
    before_uni_pct = (sum(1 for a in before_angs if a == pref_int) * 100.0 / n_vis) if n_vis else 100.0
    after_uni_pct = (sum(1 for a in after_angs if a == pref_int) * 100.0 / n_vis) if n_vis else 100.0
    before_avg_dist = (sum(before_dists) / n_vis) if n_vis else 0.0
    after_avg_dist = (sum(after_dists) / n_vis) if n_vis else 0.0
    after_max_dist = max(after_dists) if after_dists else 0.0

    return SilkscreenOptimizeReport(
        pcb_path=str(model.pcb_path),
        dry_run=dry_run,
        before=before_report,
        after=after_report,
        applied=applied,
        unchanged_count=unchanged_count,
        skipped=skipped,
        conflict_reduction_pct=_reduction_pct(before_report.total_conflicts, after_report.total_conflicts),
        issue_reduction_pct=_reduction_pct(before_report.total_issues, after_report.total_issues),
        sa_steps_run=solver_res.sa_steps_run,
        preferred_angle_deg=pref_deg,
        before_unified_orientation_pct=before_uni_pct,
        after_unified_orientation_pct=after_uni_pct,
        before_avg_dist_to_comp_mil=before_avg_dist,
        after_avg_dist_to_comp_mil=after_avg_dist,
        after_max_dist_to_comp_mil=after_max_dist,
        writeback=writeback_res,
    )
