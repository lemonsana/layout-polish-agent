"""Provenance diff view (ECO Diff 视图) — changes known by construction.

Renders the Diff view for one repair session from the repair
pipeline's own records (selective-fix per-item results, the
``canvas_ops`` batches the optimizers generated, the Live Canvas batch
registry) — a *view over a log*, not a comparison of two board states.

- Source of truth is the operation log. Every entry corresponds to
  exactly one op the pipeline itself recorded, with before/after
  values from that op's own fields (see ``diff_view_ops``). Nothing
  is inferred, nothing is guessed, nothing is matched across two
  versions of a board.
- An op is attributed to a finding only by deterministic key match
  on the log's own fields (``primitiveId`` == finding target id,
  designator == finding ``fix_designator``). Unmatched ops stay at
  the batch/command level — never dropped, never guessed.
- Findings with no ops (FAILED / BLOCKED / SKIPPED) still get a group
  with zero entries and their recorded status, so a failed item can
  never look applied. The view states its own coverage limits in the
  payload: it covers ONLY changes made through LayoutPolish repairs
  in this session.

How this differs from eprj3-lens (full record in
``workspace/studio-phase2/DIFF-VIEW.md`` §"与 eprj3-lens 的区别"):
eprj3-lens parses TWO versions of a ``.eprj3`` project into semantic
objects, matches objects across the two versions, and INFERS what
changed — a state-matching semantic diff. This module never reads a
second board state, never matches objects across versions, and never
infers a change; it renders the log of what LayoutPolish itself did.
Different question, different algorithm, no shared code or matching.

Stdlib only. Pure functions over plain dicts — no I/O, no checker or
optimizer imports, no M1–M5 logic.
"""

from __future__ import annotations

from typing import Any

from layout_polish.diff_view_ops import iter_ops

DIFF_VIEW_SCHEMA = "layout-polish-diff-view-v1"

# Per-item statuses, carried verbatim from the repair log. Never invented.
ITEM_STATUSES = (
    "APPLIED_VERIFIED",
    "APPLIED_UNVERIFIED",
    "FAILED",
    "BLOCKED",
    "SKIPPED",
)
PREVIEW_STATUS = "PREVIEW"  # Dry-Run: ops generated, nothing applied yet.
APPLIED_STATUS = "APPLIED"  # Disk writeback executed by the optimizer.
MIXED_STATUS = "MIXED"  # Batch-level op whose owning findings disagree.
UNKNOWN_STATUS = "UNKNOWN"  # Op with no owning finding record at all.

_COMMAND_LABELS = {
    "silkscreen": "丝印重排",
    "pin-labels": "排针标脚",
    "chamfer": "45° 倒角",
    "gnd-vias": "补打地过孔",
}

_COVERAGE = {
    "source": "provenance",
    "covers": "仅包含本次修复会话操作日志中记录的改动（按 construction 已知，前后值取自操作本身）",
    "not_covered": (
        "在嘉立创 EDA 内手工改动、或其他会话的改动不在此视图中；"
        "重新审计可看到它们。本视图不推断、不补全。"
    ),
    "inferred": False,
    "removed_note": "canvas_ops v1 没有删除类操作，因此 removed 恒为 0，不是漏统计",
}


def _summarize(entries: list[dict[str, Any]], findings_total: int,
               by_status: dict[str, int]) -> dict[str, Any]:
    counts = {"moved": 0, "modified": 0, "added": 0, "removed": 0}
    for e in entries:
        if e["kind"] in counts:
            counts[e["kind"]] += 1
    return {
        **counts,
        "total_ops": len(entries),
        "findings_total": findings_total,
        "by_status": dict(by_status),
    }


def _empty_view(mode: str, command: str | None) -> dict[str, Any]:
    return {
        "schema": DIFF_VIEW_SCHEMA,
        "source": "provenance",
        "mode": mode,
        "command": command,
        "title": "Diff 视图 — 本次修复的改动记录",
        "summary": _summarize([], 0, {}),
        "groups": [],
        "unrenderable": [],
        "unrendered_keys": [],
        "coverage": dict(_COVERAGE),
        # Traceable linkage to the repair session's own records
        # (board fingerprint / snapshot paths / writeback hashes),
        # copied verbatim from the board record when present. Empty
        # means the caller supplied no linkage -- never invented.
        "provenance": {},
    }


# --------------------------------------------------------------------------
# Path 1: one canvas_ops payload (Studio preview / disk apply).
# --------------------------------------------------------------------------

def build_ops_diff_view(
    canvas_ops: dict[str, Any] | None,
    *,
    command: str | None = None,
    mode: str = "preview",
) -> dict[str, Any]:
    """Diff view for a single ``canvas_ops`` payload.

    ``mode`` is ``"preview"`` (Dry-Run: nothing applied yet) or
    ``"applied"`` (disk writeback executed). All entries carry that mode
    status — the view never claims per-item verification here, because a
    single-command preview/apply has no finding records to verify against.
    """
    if mode not in ("preview", "applied"):
        raise ValueError(f"build_ops_diff_view mode 须为 preview/applied，收到：{mode}")
    cmd = str(command or (canvas_ops or {}).get("command") or "")
    entries, unrendered_keys, unrenderable = iter_ops(canvas_ops)
    status = PREVIEW_STATUS if mode == "preview" else APPLIED_STATUS
    for e in entries:
        e["finding_id"] = None
        e["status"] = status
        e["status_detail"] = (
            "预演：仅生成操作，未应用到画布/磁盘" if mode == "preview"
            else "已执行写回；逐项验证状态见审计重跑"
        )
    view = _empty_view(mode, cmd or None)
    view["summary"] = _summarize(entries, 0, {status: len(entries)} if entries else {})
    if entries:
        view["groups"] = [{
            "kind": "command",
            "command": cmd,
            "label": _COMMAND_LABELS.get(cmd, cmd or "—"),
            "finding_ids": [],
            "status": status,
            "status_detail": "本组操作来自单次预演/写回的操作日志，未关联 finding",
            "entries": entries,
        }]
    view["unrenderable"] = unrenderable
    view["unrendered_keys"] = unrendered_keys
    return view


# --------------------------------------------------------------------------
# Path 2: selective-fix records (findings + per-item results + op batches).
# --------------------------------------------------------------------------

def _index_findings(findings: list[dict[str, Any]]) -> dict[str, Any]:
    """Deterministic key indexes over the finding records themselves.

    - ``by_attr``: silkscreen attr_id -> finding_id (M1 modify_attributes).
    - ``by_line``: track line_id -> finding_id (M2 modify_lines).
    - ``by_designator``: designator -> [finding_id] (M1 fallback).
    - ``by_fix_designator``: fix_designator -> [finding_id] (M3/M5 vias).
    Only exact key equality is used — no similarity, no proximity.
    """
    by_attr: dict[str, str] = {}
    by_line: dict[str, str] = {}
    by_designator: dict[str, list[str]] = {}
    by_fix_designator: dict[str, list[str]] = {}
    for f in findings:
        if not isinstance(f, dict):
            continue
        fid = str(f.get("finding_id") or "")
        if not fid:
            continue
        before = f.get("before_state") or {}
        if not isinstance(before, dict):
            before = {}
        for tid in f.get("target_ids") or []:
            tid = str(tid)
            if f.get("module") == "M1":
                by_attr.setdefault(tid, fid)
            if f.get("module") == "M2":
                by_line.setdefault(tid, fid)
        des = str(before.get("designator") or "")
        if des:
            by_designator.setdefault(des, []).append(fid)
        fix_des = str(before.get("fix_designator") or "")
        if fix_des:
            by_fix_designator.setdefault(fix_des, []).append(fid)
    return {
        "by_attr": by_attr,
        "by_line": by_line,
        "by_designator": by_designator,
        "by_fix_designator": by_fix_designator,
    }


def _attribute(entry: dict[str, Any], indexes: dict[str, Any]) -> str | None:
    """Attribute one rendered op entry to a finding, or None (batch-level).

    Rules, in order — all exact key matches on the log's own fields:
    1. modify_attributes: primitiveId == a finding's M1 target id.
    2. modify_attributes: designator == a finding's designator, but only
       when it maps to exactly one finding in this session.
    3. modify_lines: primitiveId == a finding's M2 target id.
    4. create_vias: designator == a finding's fix_designator, but only
       when it maps to exactly one finding (shared via targets stay
       batch-level; see selective.py dependency_groups).
    5. create_strings / create_lines: never attributed. A pin label is a
       new object, not the designator silkscreen a finding is about, and
       a chamfer segment carries no finding identity — attributing either
       by designator or by proximity would be guessing.
    """
    op = entry["op"]
    if op == "modify_attributes":
        fid = indexes["by_attr"].get(entry["target_id"])
        if fid:
            return fid
        cands = indexes["by_designator"].get(entry["object"]) or []
        if len(cands) == 1:
            return cands[0]
        return None
    if op == "modify_lines":
        return indexes["by_line"].get(entry["target_id"])
    if op == "create_vias":
        cands = indexes["by_fix_designator"].get(entry["object"].split("-")[0]) or []
        if len(cands) == 1:
            return cands[0]
        return None
    return None


def _status_of(fid: str, results: dict[str, dict[str, Any]]) -> tuple[str, str]:
    rec = results.get(fid)
    if rec is None:
        return UNKNOWN_STATUS, "该 finding 在本次会话的结果记录中没有状态"
    return str(rec.get("status") or UNKNOWN_STATUS), str(rec.get("detail") or "")


def _render_applied_action(record: dict[str, Any]) -> dict[str, Any] | None:
    """Render one disk-path ``applied_actions`` record as a diff entry.

    The disk selective-fix path records optimizer actions (with their
    own before/after fields) instead of ``canvas_ops_batches`` (live
    only). Rendering them here keeps the ECO view non-empty for disk
    repairs without touching execution-token binding, which hashes the
    service result. Attribution is the record's own ``finding_id`` --
    exact key, no inference. Unknown/malformed records return None and
    are reported as unrenderable by the caller, never dropped.
    """
    if not isinstance(record, dict):
        return None
    command = str(record.get("command") or "")
    action = record.get("action")
    if not isinstance(action, dict):
        return None
    if command == "silkscreen":
        before, after = action.get("from"), action.get("to")
        if not isinstance(before, dict) or not isinstance(after, dict):
            return None
        des = str(action.get("designator") or "")
        moved = (before.get("x_mil"), before.get("y_mil"), before.get("angle_deg")) != (
            after.get("x_mil"), after.get("y_mil"), after.get("angle_deg"))
        return {
            "kind": "moved" if moved else "modified",
            "op": "applied_action:silkscreen",
            "object": des,
            "target_id": str(action.get("attr_id") or ""),
            "command": command,
            "before": dict(before),
            "after": dict(after),
            "detail": (
                f"{des} 丝印 ({before.get('x_mil')}, {before.get('y_mil')})"
                f" → ({after.get('x_mil')}, {after.get('y_mil')})"
            ),
        }
    if command == "chamfer":
        if not action.get("line_ids"):
            return None
        return {
            "kind": "modified",
            "op": "applied_action:chamfer",
            "object": str(action.get("net") or ""),
            "target_id": str(action.get("chamfer_line_id") or ""),
            "command": command,
            "before": {
                "corner_mil": action.get("corner_mil"),
                "line_ids": list(action.get("line_ids") or []),
                "original_angle_deg": action.get("original_angle_deg"),
            },
            "after": {
                "chamfer_line_id": action.get("chamfer_line_id"),
                "p1_mil": action.get("p1_mil"),
                "p2_mil": action.get("p2_mil"),
                "chamfer_setback_mil": action.get("chamfer_setback_mil"),
            },
            "detail": (
                f"走线 {action.get('net') or ''} 拐角 {action.get('corner_mil')}"
                f" 倒角切距 {action.get('chamfer_setback_mil')}mil"
            ),
        }
    if command == "gnd-vias":
        if not action.get("via_id"):
            return None
        des = str(action.get("designator") or "")
        pad = str(action.get("pad_num") or "")
        return {
            "kind": "added",
            "op": "applied_action:gnd-vias",
            "object": f"{des}-{pad}" if des and pad else des,
            "target_id": str(action.get("via_id") or ""),
            "command": command,
            "before": {
                "pad_mil": action.get("pad_mil"),
                "before_dist_mm": action.get("before_dist_mm"),
            },
            "after": {
                "via_id": action.get("via_id"),
                "via_mil": action.get("via_mil"),
                "via_diameter_mil": action.get("via_diameter_mil"),
                "hole_diameter_mil": action.get("hole_diameter_mil"),
                "after_dist_mm": action.get("after_dist_mm"),
                "net": action.get("net"),
            },
            "detail": (
                f"新增地过孔 {action.get('net') or 'GND'} @ {action.get('via_mil')}"
                f"（{des}-{pad}）"
            ),
        }
    return None


def _board_provenance(board: dict[str, Any]) -> dict[str, Any]:
    """Verbatim linkage fields from a selective-fix board record."""
    prov: dict[str, Any] = {}
    if board.get("fingerprint"):
        prov["board_fingerprint_sha256"] = board["fingerprint"]
    if board.get("snapshot_paths"):
        prov["snapshot_paths"] = list(board["snapshot_paths"])
    writebacks = []
    for batch in board.get("batches") or []:
        if isinstance(batch, dict) and isinstance(batch.get("writeback"), dict):
            wb = {k: v for k, v in batch["writeback"].items() if v is not None}
            if wb:
                writebacks.append({"command": batch.get("command"), **wb})
    if writebacks:
        prov["writebacks"] = writebacks
    if isinstance(board.get("transaction"), dict):
        prov["transaction"] = board["transaction"]
    return prov


def build_selective_diff_view(
    findings: list[dict[str, Any]] | None,
    results: list[dict[str, Any]] | None,
    op_batches: list[dict[str, Any]] | None,
    *,
    source_label: str = "selective-fix",
    applied_actions: list[dict[str, Any]] | None = None,
    provenance: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Diff view for one selective-fix session, from its own records.

    ``findings``: Finding dicts (finding_id, module, rule, title, detail,
    target_ids, before_state, fix_command). ``results``: per-item records
    ({finding_id, status, detail, batch}). ``op_batches``: canvas_ops
    batches ({command, finding_ids, canvas_ops}) as recorded by
    ``run_selective_fix`` for live mode.
    """
    findings = [f for f in (findings or []) if isinstance(f, dict)]
    results_list = [r for r in (results or []) if isinstance(r, dict)]
    results_by_id = {str(r.get("finding_id") or ""): r
                     for r in results_list if r.get("finding_id")}
    by_id = {str(f.get("finding_id") or ""): f for f in findings if f.get("finding_id")}
    indexes = _index_findings(findings)

    # Render every logged op exactly once; attribute by key match only.
    attributed: dict[str, list[dict[str, Any]]] = {}
    batch_entries: dict[str, list[dict[str, Any]]] = {}
    batch_owners: dict[str, list[str]] = {}
    unrenderable: list[Any] = []
    unrendered_keys: list[str] = []
    for batch in op_batches or []:
        if not isinstance(batch, dict):
            continue
        cmd = str(batch.get("command") or "")
        owners = [str(x) for x in (batch.get("finding_ids") or [])]
        entries, keys, bad = iter_ops(batch.get("canvas_ops"))
        unrendered_keys.extend(k for k in keys if k not in unrendered_keys)
        unrenderable.extend(bad)
        for e in entries:
            fid = _attribute(e, indexes)
            if fid is not None and fid in by_id:
                e["finding_id"] = fid
                status, detail = _status_of(fid, results_by_id)
                e["status"] = status
                e["status_detail"] = detail
                attributed.setdefault(fid, []).append(e)
            else:
                e["finding_id"] = None
                e["status"] = UNKNOWN_STATUS
                e["status_detail"] = "操作未携带可唯一匹配的 finding 标识，归属到批次组"
                batch_entries.setdefault(cmd, []).append(e)
                batch_owners.setdefault(cmd, [])
                for o in owners:
                    if o not in batch_owners[cmd]:
                        batch_owners[cmd].append(o)

    # Disk-path fallback: no canvas_ops were recorded (live only), so
    # render the optimizer applied_actions the session itself logged.
    # Only when zero op entries exist -- live sessions carry both and
    # must not double-count the same change.
    if not attributed and not batch_entries and applied_actions:
        for record in applied_actions:
            entry = _render_applied_action(record)
            if entry is None:
                unrenderable.append(record)
                continue
            fid = str(record.get("finding_id") or "")
            if fid and fid in by_id:
                entry["finding_id"] = fid
                status, detail = _status_of(fid, results_by_id)
                entry["status"] = status
                entry["status_detail"] = detail
                attributed.setdefault(fid, []).append(entry)
            else:
                entry["finding_id"] = None
                entry["status"] = UNKNOWN_STATUS
                entry["status_detail"] = "applied_action 的 finding_id 不在本次会话 finding 记录中，归属到批次组"
                cmd = entry["command"]
                batch_entries.setdefault(cmd, []).append(entry)
                batch_owners.setdefault(cmd, [])
                if fid and fid not in batch_owners[cmd]:
                    batch_owners[cmd].append(fid)

    # Batch-level entries inherit the owning findings' status when they
    # agree; mixed owners -> MIXED. This is arithmetic on the log, not
    # an inference about the board.
    for cmd, entries in batch_entries.items():
        owners = batch_owners.get(cmd) or []
        owner_statuses = [
            (o, _status_of(o, results_by_id)) for o in owners if o in results_by_id
        ]
        distinct = sorted({s for _, (s, _) in owner_statuses})
        if len(distinct) == 1:
            status = distinct[0]
            detail = next(d for _, (s, d) in owner_statuses if s == status)
            for e in entries:
                e["status"] = status
                e["status_detail"] = detail or e["status_detail"]
        elif len(distinct) > 1:
            for e in entries:
                e["status"] = MIXED_STATUS
                e["status_detail"] = f"归属 findings 状态不一致：{', '.join(distinct)}"

    groups: list[dict[str, Any]] = []
    by_status: dict[str, int] = {}
    all_entries: list[dict[str, Any]] = []
    for f in findings:
        fid = str(f.get("finding_id") or "")
        status, detail = _status_of(fid, results_by_id)
        by_status[status] = by_status.get(status, 0) + 1
        entries = attributed.get(fid, [])
        all_entries.extend(entries)
        groups.append({
            "kind": "finding",
            "finding_id": fid,
            "module": str(f.get("module") or ""),
            "rule": str(f.get("rule") or ""),
            "title": str(f.get("title") or ""),
            "detail": str(f.get("detail") or ""),
            "status": status,
            "status_detail": detail,
            "entries": entries,
        })
    # Results referencing findings the caller did not supply: shown as
    # orphan groups, never dropped.
    for fid in sorted(results_by_id):
        if fid not in by_id:
            status, detail = _status_of(fid, results_by_id)
            by_status[status] = by_status.get(status, 0) + 1
            groups.append({
                "kind": "orphan",
                "finding_id": fid,
                "module": "",
                "rule": "",
                "title": "未知 finding（结果记录有，finding 记录无）",
                "detail": detail,
                "status": status,
                "status_detail": detail,
                "entries": [],
            })
    for cmd in sorted(batch_entries):
        entries = batch_entries[cmd]
        all_entries.extend(entries)
        groups.append({
            "kind": "command",
            "command": cmd,
            "label": _COMMAND_LABELS.get(cmd, cmd or "—"),
            "finding_ids": batch_owners.get(cmd) or [],
            "status": entries[0]["status"] if entries else UNKNOWN_STATUS,
            "status_detail": entries[0]["status_detail"] if entries else "",
            "entries": entries,
        })

    view = _empty_view("selective", None)
    view["title"] = f"Diff 视图 — 本次修复的改动记录（{source_label}）"
    view["summary"] = _summarize(all_entries, len(findings), by_status)
    view["groups"] = groups
    view["unrenderable"] = unrenderable
    view["unrendered_keys"] = sorted(unrendered_keys)
    if provenance:
        view["provenance"] = dict(provenance)
    return view


def build_selective_diff_view_from_board(
    board: dict[str, Any] | None,
    findings: list[dict[str, Any]] | None,
    *,
    source_label: str = "selective-fix",
) -> dict[str, Any]:
    """Convenience wrapper over one ``run_selective_fix`` board dict.

    Pulls ``results`` and ``canvas_ops_batches`` from the board record;
    ``findings`` must be supplied by the caller (the board record itself
    does not carry the full finding list).
    """
    board = board if isinstance(board, dict) else {}
    return build_selective_diff_view(
        findings,
        board.get("results"),
        board.get("canvas_ops_batches"),
        source_label=source_label,
        applied_actions=board.get("applied_actions"),
        provenance=_board_provenance(board),
    )


def build_diff_view_from_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Endpoint dispatcher: build a diff view from a request payload.

    Accepted shapes (exactly one must be present):
    - ``{"canvas_ops": {...}, "command": "silkscreen", "mode": "preview"|"applied"}``
    - ``{"findings": [...], "results": [...], "canvas_ops_batches": [...]}``
    - ``{"selective_board": {...}, "findings": [...]}``
    Raises ValueError on an empty or ambiguous payload — the view never
    guesses which records the caller meant.
    """
    if not isinstance(payload, dict):
        raise ValueError("diff 请求须为 JSON 对象")
    has_ops = isinstance(payload.get("canvas_ops"), dict)
    has_board = isinstance(payload.get("selective_board"), dict)
    # Board 形式自带 findings；它不算第二种来源。
    has_selective = isinstance(payload.get("results"), list) or (
        isinstance(payload.get("findings"), list) and not has_board
    )
    modes = sum([has_ops, has_selective, has_board])
    if modes == 0:
        raise ValueError("diff 请求须包含 canvas_ops 或 selective 记录（findings/results/selective_board）")
    if modes > 1:
        raise ValueError("diff 请求一次只能指定一种记录来源")
    if has_ops:
        mode = str(payload.get("mode") or "preview")
        return build_ops_diff_view(
            payload.get("canvas_ops"),
            command=payload.get("command"),
            mode=mode,  # type: ignore[arg-type]
        )
    if has_board:
        return build_selective_diff_view_from_board(
            payload.get("selective_board"),
            payload.get("findings"),
            source_label=str(payload.get("source_label") or "selective-fix"),
        )
    return build_selective_diff_view(
        payload.get("findings"),
        payload.get("results"),
        payload.get("canvas_ops_batches"),
        source_label=str(payload.get("source_label") or "selective-fix"),
        applied_actions=payload.get("applied_actions"),
        provenance=payload.get("provenance") if isinstance(payload.get("provenance"), dict) else None,
    )
