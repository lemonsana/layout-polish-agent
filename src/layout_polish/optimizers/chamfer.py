"""M2: Safe 45-degree auto-chamfer optimizer for PCB right-angle / acute-angle trace bends.

Performs exact 2D obstacle clearance pre-checks against other-net copper (tracks, pads, vias)
and topology safety guards (pads/vias at vertex, multi-branch junctions, locked tracks, short
segments) before writing back via `Epcb2Writer` (snapshot + LF + `lceda-pro format validate`).
"""

from __future__ import annotations

import copy
import math
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from layout_polish.bridge.lceda_cli import LcedaCli
from layout_polish.checkers.right_angle import CornerIssue, check_right_angles
from layout_polish.optimizers.geometry2d import (
    point_inside_pad,
    point_to_segment_distance,
    segment_to_pad_distance,
    segment_to_segment_distance,
)
from layout_polish.parser.epcb2_writer import Epcb2Writer, WriteBackResult
from layout_polish.parser.eprj3_loader import PadWorld, PcbModel, TrackSegment, load_pcb_file


@dataclass
class ChamferAction:
    net_name: str
    layer_id: int
    corner_x: float
    corner_y: float
    original_angle_deg: float
    severity: str
    line_ids: tuple[str, str]
    chamfer_line_id: str
    chamfer_setback_mil: float
    p1: tuple[float, float]
    p2: tuple[float, float]
    width_mil: float
    min_clearance_mil: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "net": self.net_name,
            "layerId": self.layer_id,
            "corner_mil": [round(self.corner_x, 3), round(self.corner_y, 3)],
            "original_angle_deg": round(self.original_angle_deg, 1),
            "severity": self.severity,
            "line_ids": list(self.line_ids),
            "chamfer_line_id": self.chamfer_line_id,
            "chamfer_setback_mil": round(self.chamfer_setback_mil, 3),
            "p1_mil": [round(self.p1[0], 3), round(self.p1[1], 3)],
            "p2_mil": [round(self.p2[0], 3), round(self.p2[1], 3)],
            "width_mil": round(self.width_mil, 3),
            "min_clearance_mil": round(self.min_clearance_mil, 3) if self.min_clearance_mil is not None else None,
        }


@dataclass
class ChamferSkipped:
    net_name: str
    layer_id: int
    corner_x: float
    corner_y: float
    angle_deg: float
    severity: str
    line_ids: tuple[str, str]
    reason_code: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "net": self.net_name,
            "layerId": self.layer_id,
            "corner_mil": [round(self.corner_x, 3), round(self.corner_y, 3)],
            "angle_deg": round(self.angle_deg, 1),
            "severity": self.severity,
            "line_ids": list(self.line_ids),
            "reason_code": self.reason_code,
            "detail": self.detail,
        }


@dataclass
class ChamferReport:
    pcb_path: str
    dry_run: bool
    before_total_corners: int
    before_right_angles: int
    before_acute_angles: int
    after_total_corners: int
    after_right_angles: int
    after_acute_angles: int
    applied: list[ChamferAction] = field(default_factory=list)
    skipped: list[ChamferSkipped] = field(default_factory=list)
    writeback: WriteBackResult | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "pcb_path": self.pcb_path,
            "dry_run": self.dry_run,
            "before": {
                "total": self.before_total_corners,
                "right_angle_count": self.before_right_angles,
                "acute_count": self.before_acute_angles,
            },
            "after": {
                "total": self.after_total_corners,
                "right_angle_count": self.after_right_angles,
                "acute_count": self.after_acute_angles,
            },
            "summary": {
                "applied_count": len(self.applied),
                "skipped_count": len(self.skipped),
                "skip_reasons": dict(Counter(s.reason_code for s in self.skipped)),
            },
            "applied": [a.to_dict() for a in self.applied],
            "skipped": [s.to_dict() for s in self.skipped],
            "writeback": self.writeback.to_dict() if self.writeback is not None else None,
        }


def _evaluate_chamfer_clearance(
    p1: tuple[float, float],
    p2: tuple[float, float],
    width: float,
    layer_id: int,
    net_name: str,
    tracks: list[TrackSegment],
    pads: list[PadWorld],
    vias: list[Any],
    search_margin: float,
) -> tuple[float | None, str]:
    """Return `(min_edge_clearance_mil, obstacle_label)` for candidate chamfer `p1->p2`."""
    x1, y1 = p1
    x2, y2 = p2
    min_x, max_x = min(x1, x2), max(x1, x2)
    min_y, max_y = min(y1, y2), max(y1, y2)
    half_w = width * 0.5
    min_clr: float | None = None
    worst_label = ""

    for seg in tracks:
        if seg.layer_id != layer_id or seg.net_name == net_name:
            continue
        pad_m = search_margin + half_w + seg.width * 0.5
        if (
            max(seg.x1, seg.x2) < min_x - pad_m
            or min(seg.x1, seg.x2) > max_x + pad_m
            or max(seg.y1, seg.y2) < min_y - pad_m
            or min(seg.y1, seg.y2) > max_y + pad_m
        ):
            continue
        clr = segment_to_segment_distance(x1, y1, x2, y2, seg.x1, seg.y1, seg.x2, seg.y2) - half_w - seg.width * 0.5
        if min_clr is None or clr < min_clr:
            min_clr = clr
            worst_label = f"TRACK({seg.net_name or 'NO_NET'}, id={seg.line_id})"

    for pad in pads:
        if pad.net_name == net_name or not (pad.is_through_hole or pad.layer_id == layer_id):
            continue
        rad = math.hypot(pad.width, pad.height) * 0.5 + half_w + search_margin
        if pad.x < min_x - rad or pad.x > max_x + rad or pad.y < min_y - rad or pad.y > max_y + rad:
            continue
        clr = segment_to_pad_distance(x1, y1, x2, y2, pad) - half_w
        if min_clr is None or clr < min_clr:
            min_clr = clr
            worst_label = f"PAD({pad.designator}.{pad.pad_num}, net={pad.net_name or 'NO_NET'})"

    for via in vias:
        if via.net_name == net_name:
            continue
        rad = via.diameter * 0.5 + half_w + search_margin
        if via.x < min_x - rad or via.x > max_x + rad or via.y < min_y - rad or via.y > max_y + rad:
            continue
        clr = point_to_segment_distance(via.x, via.y, x1, y1, x2, y2) - half_w - via.diameter * 0.5
        if min_clr is None or clr < min_clr:
            min_clr = clr
            worst_label = f"VIA({via.net_name or 'NO_NET'}, id={via.via_id})"

    return min_clr, worst_label


def _candidate_setbacks(d_max: float, min_chamfer: float) -> list[float]:
    ratios = (1.0, 0.85, 0.70, 0.55, 0.40)
    raw = [round(d_max * r, 4) for r in ratios if d_max * r >= min_chamfer - 1e-6]
    raw.append(round(min_chamfer, 4))
    out = sorted({round(max(min_chamfer, min(d_max, v)), 4) for v in raw if v >= min_chamfer - 1e-6}, reverse=True)
    return out


def _endpoint_at_vertex(seg: TrackSegment, vx: float, vy: float, tol: float = 1.0) -> str | None:
    d1 = math.hypot(seg.x1 - vx, seg.y1 - vy)
    d2 = math.hypot(seg.x2 - vx, seg.y2 - vy)
    if d1 <= tol and d1 <= d2:
        return "start"
    return "end" if d2 <= tol else None


def _count_corners(issues: list[CornerIssue]) -> tuple[int, int, int]:
    return (
        len(issues),
        sum(1 for a in issues if a.severity == "RIGHT_ANGLE"),
        sum(1 for a in issues if a.severity == "ACUTE"),
    )


def _check_topology_safety(
    issue: CornerIssue,
    seg_a: TrackSegment | None,
    seg_b: TrackSegment | None,
    all_live: list[TrackSegment],
    all_pads: list[PadWorld],
    vias: list[Any],
    include_acute: bool,
) -> tuple[str, str] | None:
    """Return `(reason_code, detail)` if corner cannot be safely chamfered, else None."""
    if issue.severity == "ACUTE" and not include_acute:
        return ("ACUTE_EXCLUDED", "配置为仅倒角直角拐点（include_acute=False）")
    if seg_a is None or seg_b is None:
        return ("MISSING_SEGMENT", "未能定位对应导线图元")
    if seg_a.locked or seg_b.locked:
        return ("LOCKED_TRACK", "拐点相邻导线已锁定（locked=true），禁止自动修改")

    for pad in all_pads:
        if (pad.is_through_hole or pad.layer_id == issue.layer_id) and point_inside_pad(issue.x, issue.y, pad, 1.0):
            return (
                "ANCHORED_ON_PAD",
                f"拐点位于焊盘 {pad.designator}.{pad.pad_num}（网络 {pad.net_name or 'NO_NET'}）上，倒角会导致开路",
            )
    for via in vias:
        if math.hypot(via.x - issue.x, via.y - issue.y) <= via.diameter * 0.5 + 1.0:
            return (
                "ANCHORED_ON_VIA",
                f"拐点位于过孔 {via.via_id}（网络 {via.net_name or 'NO_NET'}）上，倒角会导致开路",
            )

    incident = [
        s for s in all_live
        if s.layer_id == issue.layer_id and s.net_name == issue.net_name
        and _endpoint_at_vertex(s, issue.x, issue.y, tol=1.0) is not None
    ]
    if len(incident) != 2:
        return ("MULTI_BRANCH_JUNCTION", f"拐点连接了 {len(incident)} 条同网走线（T型/星型分支），不可直接斜切")

    max_w = max(seg_a.width, seg_b.width)
    id_a, id_b = issue.line_ids
    for s in all_live:
        if s.line_id in (id_a, id_b) or s.layer_id != issue.layer_id or s.net_name != issue.net_name:
            continue
        if point_to_segment_distance(issue.x, issue.y, s.x1, s.y1, s.x2, s.y2) <= (s.width + max_w) * 0.5 + 0.5:
            return ("UNSPLIT_TEE_JUNCTION", f"拐点落在同网连续走线 {s.line_id} 中段上（非分割 T 节点），不可直接斜切")
    return None


def chamfer_pcb(
    pcb: PcbModel | str | Path,
    *,
    chamfer_mil: float | None = None,
    min_chamfer_mil: float = 4.0,
    min_remaining_mil: float = 3.0,
    min_clearance_mil: float = 6.0,
    min_seg_mil: float = 3.0,
    include_acute: bool = True,
    dry_run: bool = False,
    validate: bool = True,
    allow_preexisting_errors: bool = True,
    backup_dir: str | Path | None = None,
    cli: LcedaCli | None = None,
    lceda_bin: str | None = None,
) -> ChamferReport:
    """Detect and safely 45°-chamfer PCB right-angle/acute trace corners, with snapshot writeback."""
    model = load_pcb_file(Path(pcb)) if isinstance(pcb, (str, Path)) else pcb
    before_issues = check_right_angles(model, min_seg_mil=min_seg_mil)
    before_total, before_right, before_acute = _count_corners(before_issues)

    all_pads: list[PadWorld] = [pad for comp in model.components.values() for pad in comp.pads]
    live_tracks: dict[str, TrackSegment] = {t.line_id: copy.copy(t) for t in model.tracks}
    new_chamfers: list[TrackSegment] = []
    modified_ids: set[str] = set()
    applied: list[ChamferAction] = []
    skipped: list[ChamferSkipped] = []

    for issue in before_issues:
        id_a, id_b = issue.line_ids
        seg_a, seg_b = live_tracks.get(id_a), live_tracks.get(id_b)
        all_live = list(live_tracks.values()) + new_chamfers

        def _record_skip(code: str, detail: str) -> None:
            skipped.append(
                ChamferSkipped(
                    issue.net_name, issue.layer_id, issue.x, issue.y,
                    issue.angle_deg, issue.severity, issue.line_ids, code, detail,
                )
            )

        block = _check_topology_safety(issue, seg_a, seg_b, all_live, all_pads, model.vias, include_acute)
        if block is not None:
            _record_skip(*block)
            continue
        assert seg_a is not None and seg_b is not None

        end_a = _endpoint_at_vertex(seg_a, issue.x, issue.y, tol=1.0)
        end_b = _endpoint_at_vertex(seg_b, issue.x, issue.y, tol=1.0)
        if end_a is None or end_b is None:
            _record_skip("SEGMENT_SHIFTED", "相邻拐点调整后该顶点已变更")
            continue

        vx, vy = (seg_a.x1, seg_a.y1) if end_a == "start" else (seg_a.x2, seg_a.y2)
        ox_a, oy_a = (seg_a.x2, seg_a.y2) if end_a == "start" else (seg_a.x1, seg_a.y1)
        ox_b, oy_b = (seg_b.x2, seg_b.y2) if end_b == "start" else (seg_b.x1, seg_b.y1)
        len_a, len_b = math.hypot(ox_a - vx, oy_a - vy), math.hypot(ox_b - vx, oy_b - vy)
        if len_a < 1e-6 or len_b < 1e-6:
            _record_skip("SEGMENT_TOO_SHORT", "相邻线段长度为 0")
            continue

        uax, uay = (ox_a - vx) / len_a, (oy_a - vy) / len_a
        ubx, uby = (ox_b - vx) / len_b, (oy_b - vy) / len_b
        live_angle = math.degrees(math.acos(max(-1.0, min(1.0, uax * ubx + uay * uby))))
        if live_angle < 15.0 or live_angle > 95.0:
            _record_skip("DEGENERATE_ANGLE", f"拐角角度 {live_angle:.1f}° 超出可安全倒角范围 [15°, 95°]")
            continue

        chamfer_w = min(seg_a.width, seg_b.width)
        preferred = chamfer_mil if chamfer_mil is not None else max(12.0, chamfer_w)
        d_max = min(preferred, len_a - min_remaining_mil - 0.01, len_b - min_remaining_mil - 0.01)
        if d_max < min_chamfer_mil:
            _record_skip(
                "SEGMENT_TOO_SHORT",
                f"相邻段长 ({len_a:.1f}, {len_b:.1f} mil) 扣除最小保留段 {min_remaining_mil:.1f} mil 后不足最小倒角 {min_chamfer_mil:.1f} mil",
            )
            continue

        chosen: tuple[float, tuple[float, float], tuple[float, float], float | None] | None = None
        last_clr: float | None = None
        last_obj = ""
        for d in _candidate_setbacks(d_max, min_chamfer_mil):
            p1 = (round(vx + d * uax, 4), round(vy + d * uay, 4))
            p2 = (round(vx + d * ubx, 4), round(vy + d * uby, 4))
            if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) < 1.0:
                continue
            min_clr, worst_obj = _evaluate_chamfer_clearance(
                p1, p2, chamfer_w, issue.layer_id, issue.net_name,
                all_live, all_pads, model.vias, min_clearance_mil + 4.0,
            )
            if min_clr is None or min_clr >= min_clearance_mil:
                chosen = (d, p1, p2, min_clr)
                break
            last_clr, last_obj = min_clr, worst_obj

        if chosen is None:
            clr_txt = f"{last_clr:.2f} mil" if last_clr is not None else "未知"
            _record_skip(
                "CLEARANCE_CONFLICT",
                f"狭窄冲突区：即使缩小至 {min_chamfer_mil:.1f} mil 倒角，与异网 {last_obj} 间距仅 {clr_txt} < 安全阈值 {min_clearance_mil:.1f} mil",
            )
            continue

        d_ok, p1, p2, min_clr = chosen
        if end_a == "start":
            seg_a.x1, seg_a.y1 = p1
        else:
            seg_a.x2, seg_a.y2 = p1
        if end_b == "start":
            seg_b.x1, seg_b.y1 = p2
        else:
            seg_b.x2, seg_b.y2 = p2

        modified_ids.update((id_a, id_b))
        temp_id = f"dry_chamfer_{len(applied) + 1}"
        new_chamfers.append(
            TrackSegment(temp_id, issue.net_name, issue.layer_id, p1[0], p1[1], p2[0], p2[1], chamfer_w, False)
        )
        applied.append(
            ChamferAction(
                issue.net_name, issue.layer_id, vx, vy, live_angle, issue.severity,
                (id_a, id_b), temp_id, d_ok, p1, p2, chamfer_w, min_clr,
            )
        )

    writeback_res: WriteBackResult | None = None
    if not dry_run and applied:
        writer = Epcb2Writer(model.pcb_path)
        for lid in sorted(modified_ids):
            seg = live_tracks[lid]
            writer.update_record("LINE", lid, {"startX": seg.x1, "startY": seg.y1, "endX": seg.x2, "endY": seg.y2})
        for action in applied:
            template = writer.get_record("LINE", action.line_ids[0]) or {}
            payload = {
                "partitionId": template.get("partitionId", ""),
                "groupId": 0,
                "netName": action.net_name,
                "layerId": action.layer_id,
                "startX": action.p1[0],
                "startY": action.p1[1],
                "endX": action.p2[0],
                "endY": action.p2[1],
                "width": action.width_mil,
                "locked": False,
                "zIndex": -1,
            }
            action.chamfer_line_id, _ = writer.add_record("LINE", payload)

        writeback_res = writer.commit(
            backup_dir=backup_dir,
            validate=validate,
            lenient=True,
            allow_preexisting_errors=allow_preexisting_errors,
            cli=cli,
            lceda_bin=lceda_bin,
        )
        after_issues = check_right_angles(load_pcb_file(model.pcb_path), min_seg_mil=min_seg_mil)
    else:
        sim_pcb = copy.copy(model)
        sim_pcb.tracks = list(live_tracks.values()) + new_chamfers
        after_issues = check_right_angles(sim_pcb, min_seg_mil=min_seg_mil)

    after_total, after_right, after_acute = _count_corners(after_issues)
    return ChamferReport(
        pcb_path=str(model.pcb_path),
        dry_run=dry_run,
        before_total_corners=before_total,
        before_right_angles=before_right,
        before_acute_angles=before_acute,
        after_total_corners=after_total,
        after_right_angles=after_right,
        after_acute_angles=after_acute,
        applied=applied,
        skipped=skipped,
        writeback=writeback_res,
    )
