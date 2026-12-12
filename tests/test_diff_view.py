"""Tests for the provenance diff view (``layout_polish.diff_view``).

The view renders the repair pipeline's own operation log — it never
compares two board states and never infers a change. These tests prove:

- every logged op renders exactly once, with before/after values taken
  from the op's own fields;
- a FAILED / BLOCKED / SKIPPED finding is shown with its real status
  (never as applied), and a finding with no ops still gets a group;
- nothing is attributed by guessing: ops that match no finding stay
  batch-level, and objects absent from the log appear nowhere;
- malformed or unknown logged items are reported, not silently dropped.
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from layout_polish.diff_view import (
    DIFF_VIEW_SCHEMA,
    build_diff_view_from_payload,
    build_ops_diff_view,
    build_selective_diff_view,
    build_selective_diff_view_from_board,
)

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.server.app import BridgeBackend, create_server  # noqa: E402
from layout_polish.server.lifecycle import TOKEN_HEADER  # noqa: E402
from tests.test_live_canvas import _http_request, _pack_eprj3_to_epro2_b64  # noqa: E402

REPO_ROOT = ROOT
SAMPLES_DIR = REPO_ROOT / "samples"

# ---------------------------------------------------------------------------
# Fixtures — hand-built records mirroring the real canvas_ops / finding shapes.
# ---------------------------------------------------------------------------

SILKSCREEN_OPS = {
    "command": "silkscreen",
    "modify_attributes": [
        {
            "primitiveId": "a1",
            "designator": "R5",
            "oldX": 100.0, "oldY": 200.0, "oldRotation": 0.0,
            "oldFontSize": 35.0, "oldLineWidth": 6.0,
            "x": 120.5, "y": 200.0, "rotation": 90.0,
            "fontSize": 35.0, "lineWidth": 6.0,
        },
        {
            "primitiveId": "a2",
            "designator": "C3",
            "oldX": 50.0, "oldY": 60.0, "oldRotation": 0.0,
            "oldFontSize": 35.0, "oldLineWidth": 6.0,
            "x": 50.0, "y": 60.0, "rotation": 0.0,
            "fontSize": 45.0, "lineWidth": 6.0,
        },
    ],
    "create_strings": [
        {
            "designator": "J1", "pinNumber": "3", "text": "VCC",
            "x": 12.0, "y": 34.0, "rotation": 0.0, "fontSize": 35.0,
            "net": "VCC",
        },
    ],
}

CHAMFER_OPS = {
    "command": "chamfer",
    "modify_lines": [
        {
            "primitiveId": "L3", "net": "GND",
            "oldStartX": 0.0, "oldStartY": 0.0, "oldEndX": 10.0, "oldEndY": 10.0,
            "startX": 0.0, "startY": 0.0, "endX": 7.0, "endY": 7.0,
        },
    ],
    "create_lines": [
        {
            "lineId": "c1", "net": "GND", "layer": 1,
            "startX": 7.0, "startY": 7.0, "endX": 10.0, "endY": 10.0,
        },
    ],
}

VIA_OPS = {
    "command": "gnd-vias",
    "create_vias": [
        {
            "viaId": "v1", "designator": "C5", "padNum": "1", "net": "GND",
            "x": 300.0, "y": 400.0, "viaDiameter": 24.0, "holeDiameter": 12.0,
        },
    ],
}

F_R5 = {
    "finding_id": "M1:PAD_OVERLAP:R5:100.00:200.00",
    "module": "M1", "rule": "PAD_OVERLAP", "title": "丝印与焊盘重叠",
    "detail": "R5 丝印与焊盘重叠 12mil",
    "target_ids": ["a1"],
    "before_state": {"designator": "R5", "attr_id": "a1"},
    "fix_command": "silkscreen",
}
F_C3 = {
    "finding_id": "M1:SILK_OVERLAP:C3:50.00:60.00",
    "module": "M1", "rule": "SILK_OVERLAP", "title": "丝印重叠",
    "detail": "C3 丝印重叠",
    "target_ids": ["a2"],
    "before_state": {"designator": "C3", "attr_id": "a2"},
    "fix_command": "silkscreen",
}
F_CORNER = {
    "finding_id": "M2:SHARP_CORNER:L1:L2",
    "module": "M2", "rule": "SHARP_CORNER", "title": "直角拐角",
    "detail": "L1 拐角 90°",
    "target_ids": ["L1", "L2"],
    "before_state": {"line_id": "L1", "net": "GND"},
    "fix_command": "chamfer",
}
F_CORNER2 = {
    # 与 F_CORNER 同一批次的另一条走线：它的倒角操作确实生成了。
    "finding_id": "M2:SHARP_CORNER:L3:L4",
    "module": "M2", "rule": "SHARP_CORNER", "title": "直角拐角",
    "detail": "L3 拐角 90°",
    "target_ids": ["L3", "L4"],
    "before_state": {"line_id": "L3", "net": "GND"},
    "fix_command": "chamfer",
}
F_VIA_U1 = {
    "finding_id": "M3:U1:1:GND_VIA_TOO_FAR:C5",
    "module": "M3", "rule": "GND_VIA_TOO_FAR", "title": "回流过孔过远",
    "detail": "U1 GND 引脚最近过孔 90mil",
    "target_ids": ["U1", "C5"],
    "before_state": {"fix_designator": "C5", "ic": "U1", "ic_pin": "1"},
    "fix_command": "gnd-vias",
}
F_VIA_U2 = {
    "finding_id": "M3:U2:3:MISSING_GND_VIA:C5",
    "module": "M3", "rule": "MISSING_GND_VIA", "title": "缺回流过孔",
    "detail": "U2 GND 引脚无过孔",
    "target_ids": ["U2", "C5"],
    "before_state": {"fix_designator": "C5", "ic": "U2", "ic_pin": "3"},
    "fix_command": "gnd-vias",
}

FINDINGS = [F_R5, F_C3, F_CORNER, F_CORNER2, F_VIA_U1, F_VIA_U2]
RESULTS = [
    {"finding_id": F_R5["finding_id"], "status": "APPLIED_VERIFIED",
     "detail": "修复后重新检查，问题已解决", "batch": "silkscreen"},
    {"finding_id": F_C3["finding_id"], "status": "FAILED",
     "detail": "修复后重新检查，原问题仍然存在", "batch": "silkscreen"},
    {"finding_id": F_CORNER["finding_id"], "status": "BLOCKED",
     "detail": "预检失败（TARGET_LOCKED）", "batch": "chamfer"},
    {"finding_id": F_CORNER2["finding_id"], "status": "APPLIED_VERIFIED",
     "detail": "修复后重新检查，问题已解决", "batch": "chamfer"},
    {"finding_id": F_VIA_U1["finding_id"], "status": "APPLIED_UNVERIFIED",
     "detail": "写回成功，未做验证", "batch": "gnd-vias"},
    {"finding_id": F_VIA_U2["finding_id"], "status": "SKIPPED",
     "detail": "用户主动跳过", "batch": None},
]
OP_BATCHES = [
    {"command": "silkscreen", "finding_ids": [F_R5["finding_id"], F_C3["finding_id"]],
     "canvas_ops": SILKSCREEN_OPS},
    {"command": "chamfer", "finding_ids": [F_CORNER2["finding_id"]],
     "canvas_ops": CHAMFER_OPS},
    {"command": "gnd-vias", "finding_ids": [F_VIA_U1["finding_id"], F_VIA_U2["finding_id"]],
     "canvas_ops": VIA_OPS},
]


def _all_entries(view: dict) -> list:
    return [e for g in view["groups"] for e in g["entries"]]


def _group(view: dict, finding_id: str) -> dict:
    for g in view["groups"]:
        if g.get("finding_id") == finding_id:
            return g
    raise AssertionError(f"没有 finding 分组：{finding_id}")


class OpsDiffViewTest(unittest.TestCase):
    """Path 1: one canvas_ops payload (Studio preview / disk apply)."""

    def test_preview_silkscreen_exact_before_after(self) -> None:
        view = build_ops_diff_view(SILKSCREEN_OPS, mode="preview")
        self.assertEqual(view["schema"], DIFF_VIEW_SCHEMA)
        self.assertEqual(view["source"], "provenance")
        self.assertEqual(view["mode"], "preview")
        self.assertEqual(view["summary"]["moved"], 1)
        self.assertEqual(view["summary"]["modified"], 1)  # C3 仅改字号
        self.assertEqual(view["summary"]["added"], 1)  # J1 标脚
        self.assertEqual(view["summary"]["removed"], 0)  # v1 无删除操作
        self.assertEqual(view["summary"]["total_ops"], 3)
        entries = _all_entries(view)
        r5 = next(e for e in entries if e["object"] == "R5")
        self.assertEqual(r5["before"], {"x": 100.0, "y": 200.0, "angle": 0.0,
                                        "font_size": 35.0, "line_width": 6.0})
        self.assertEqual(r5["after"], {"x": 120.5, "y": 200.0, "angle": 90.0,
                                       "font_size": 35.0, "line_width": 6.0})
        self.assertEqual(r5["status"], "PREVIEW")
        self.assertIsNone(r5["finding_id"])
        # Detail lists only the fields that actually changed.
        self.assertIn("120.50", r5["detail"])
        self.assertIn("90.0°", r5["detail"])
        self.assertNotIn("字号", r5["detail"])
        c3 = next(e for e in entries if e["object"] == "C3")
        self.assertEqual(c3["kind"], "modified")
        self.assertIn("字号 35.0→45.0mil", c3["detail"])
        self.assertNotIn("→ (", c3["detail"])  # 位置没变，不写坐标箭头
        label = next(e for e in entries if e["op"] == "create_strings")
        self.assertEqual(label["kind"], "added")
        self.assertIsNone(label["before"])
        self.assertEqual(label["after"]["text"], "VCC")
        self.assertIn("VCC", label["detail"])

    def test_preview_chamfer_lines_exact(self) -> None:
        view = build_ops_diff_view(CHAMFER_OPS, mode="applied")
        entries = _all_entries(view)
        self.assertEqual(view["summary"]["modified"], 1)
        self.assertEqual(view["summary"]["added"], 1)
        line = next(e for e in entries if e["op"] == "modify_lines")
        self.assertEqual(line["before"], {"x1": 0.0, "y1": 0.0, "x2": 10.0, "y2": 10.0})
        self.assertEqual(line["after"]["x2"], 7.0)
        self.assertEqual(line["status"], "APPLIED")
        seg = next(e for e in entries if e["op"] == "create_lines")
        self.assertEqual(seg["after"]["net"], "GND")
        self.assertIsNone(seg["before"])

    def test_preview_gnd_via_added(self) -> None:
        view = build_ops_diff_view(VIA_OPS, mode="preview")
        entry = _all_entries(view)[0]
        self.assertEqual(entry["kind"], "added")
        self.assertEqual(entry["after"]["via_diameter"], 24.0)
        self.assertEqual(entry["after"]["hole_diameter"], 12.0)
        self.assertEqual(entry["after"]["net"], "GND")
        self.assertIn("C5-1", entry["detail"])

    def test_preview_identity_op_is_honest(self) -> None:
        ops = {"command": "silkscreen", "modify_attributes": [{
            "primitiveId": "a9", "designator": "R9",
            "oldX": 1.0, "oldY": 2.0, "oldRotation": 0.0,
            "oldFontSize": 35.0, "oldLineWidth": 6.0,
            "x": 1.0, "y": 2.0, "rotation": 0.0,
            "fontSize": 35.0, "lineWidth": 6.0,
        }]}
        entry = _all_entries(build_ops_diff_view(ops, mode="preview"))[0]
        self.assertEqual(entry["kind"], "modified")
        self.assertIn("无变化", entry["detail"])

    def test_empty_ops_empty_view_with_coverage(self) -> None:
        view = build_ops_diff_view({"command": "silkscreen"}, mode="preview")
        self.assertEqual(view["summary"]["total_ops"], 0)
        self.assertEqual(view["groups"], [])
        self.assertIs(view["coverage"]["inferred"], False)
        self.assertIn("仅包含本次修复会话", view["coverage"]["covers"])
        self.assertIn("手工改动", view["coverage"]["not_covered"])
        self.assertEqual(build_ops_diff_view(None, mode="preview")["groups"], [])

    def test_malformed_and_unknown_ops_are_reported_not_dropped(self) -> None:
        ops = {
            "command": "silkscreen",
            "modify_attributes": [{"primitiveId": "a1", "designator": "R5",
                                   "oldX": 0.0, "oldY": 0.0, "x": 1.0, "y": 1.0},
                                  "not-a-dict"],
            "delete_primitives": [{"primitiveId": "d1"}],
        }
        view = build_ops_diff_view(ops, mode="preview")
        self.assertEqual(view["summary"]["total_ops"], 1)
        self.assertEqual(view["unrenderable"], ["not-a-dict"])
        self.assertEqual(view["unrendered_keys"], ["delete_primitives"])


class SelectiveDiffViewTest(unittest.TestCase):
    """Path 2: selective-fix records (findings + results + op batches)."""

    def test_failed_finding_shows_its_op_as_failed_not_applied(self) -> None:
        view = build_selective_diff_view(FINDINGS, RESULTS, OP_BATCHES)
        group = _group(view, F_C3["finding_id"])
        self.assertEqual(group["status"], "FAILED")
        self.assertEqual(len(group["entries"]), 1)
        self.assertEqual(group["entries"][0]["status"], "FAILED")
        self.assertEqual(group["entries"][0]["object"], "C3")

    def test_verified_finding_shows_exact_op(self) -> None:
        view = build_selective_diff_view(FINDINGS, RESULTS, OP_BATCHES)
        group = _group(view, F_R5["finding_id"])
        self.assertEqual(group["status"], "APPLIED_VERIFIED")
        self.assertEqual(len(group["entries"]), 1)
        entry = group["entries"][0]
        self.assertEqual(entry["before"]["x"], 100.0)
        self.assertEqual(entry["after"]["x"], 120.5)

    def test_blocked_and_skipped_findings_have_zero_ops_but_a_group(self) -> None:
        view = build_selective_diff_view(FINDINGS, RESULTS, OP_BATCHES)
        corner = _group(view, F_CORNER["finding_id"])
        self.assertEqual(corner["status"], "BLOCKED")
        self.assertEqual(corner["entries"], [])
        skipped = _group(view, F_VIA_U2["finding_id"])
        self.assertEqual(skipped["status"], "SKIPPED")
        self.assertEqual(skipped["entries"], [])

    def test_shared_via_target_stays_batch_level_with_mixed_status(self) -> None:
        view = build_selective_diff_view(FINDINGS, RESULTS, OP_BATCHES)
        # C5 同时是 F_VIA_U1 和 F_VIA_U2 的 fix_designator：不能猜归属谁。
        via = [e for e in _all_entries(view) if e["op"] == "create_vias"]
        self.assertEqual(len(via), 1)
        self.assertIsNone(via[0]["finding_id"])
        self.assertEqual(via[0]["status"], "MIXED")
        self.assertIn("APPLIED_UNVERIFIED", via[0]["status_detail"])
        self.assertIn("SKIPPED", via[0]["status_detail"])
        cmd_groups = [g for g in view["groups"] if g["kind"] == "command"]
        gnd = next(g for g in cmd_groups if g["command"] == "gnd-vias")
        self.assertEqual(set(gnd["finding_ids"]),
                         {F_VIA_U1["finding_id"], F_VIA_U2["finding_id"]})
        # U1 分组本身没有过孔条目（过孔未被错误地归属给它）。
        self.assertEqual(_group(view, F_VIA_U1["finding_id"])["entries"], [])

    def test_chamfer_line_attributed_and_new_segment_batch_level(self) -> None:
        view = build_selective_diff_view(FINDINGS, RESULTS, OP_BATCHES)
        corner2 = _group(view, F_CORNER2["finding_id"])
        self.assertEqual(len(corner2["entries"]), 1)  # 只有 modify_lines
        self.assertEqual(corner2["entries"][0]["op"], "modify_lines")
        self.assertEqual(corner2["entries"][0]["status"], "APPLIED_VERIFIED")
        # 新增拐角线段没有 finding 身份：批次组，不归属。
        new_seg = [e for e in _all_entries(view) if e["op"] == "create_lines"]
        self.assertEqual(len(new_seg), 1)
        self.assertIsNone(new_seg[0]["finding_id"])

    def test_nothing_is_inferred(self) -> None:
        view = build_selective_diff_view(FINDINGS, RESULTS, OP_BATCHES)
        # 视图里的条目数 == 日志里的操作数，一一对应，不多不少。
        total_ops = sum(
            len(b["canvas_ops"].get(k, []))
            for b in OP_BATCHES
            for k in ("modify_attributes", "create_strings", "modify_lines",
                      "create_lines", "create_vias")
        )
        self.assertEqual(view["summary"]["total_ops"], total_ops)
        self.assertEqual(len(_all_entries(view)), total_ops)
        # 日志里没有的对象，视图里不存在（没有“推断出”的改动）。
        blob = json.dumps(view, ensure_ascii=False)
        self.assertNotIn("R99", blob)
        self.assertNotIn("U9", blob)
        # removed 恒为 0（v1 没有删除操作），而不是漏统计。
        self.assertEqual(view["summary"]["removed"], 0)
        self.assertIs(view["coverage"]["inferred"], False)
        self.assertEqual(view["summary"]["by_status"]["APPLIED_VERIFIED"], 2)
        self.assertEqual(view["summary"]["by_status"]["FAILED"], 1)
        self.assertEqual(view["summary"]["by_status"]["BLOCKED"], 1)
        self.assertEqual(view["summary"]["by_status"]["SKIPPED"], 1)

    def test_orphan_result_is_shown_not_dropped(self) -> None:
        results = RESULTS + [{"finding_id": "M9:GHOST", "status": "FAILED",
                              "detail": "记录有，finding 无", "batch": "silkscreen"}]
        view = build_selective_diff_view(FINDINGS, results, OP_BATCHES)
        orphan = _group(view, "M9:GHOST")
        self.assertEqual(orphan["kind"], "orphan")
        self.assertEqual(orphan["status"], "FAILED")

    def test_unattributable_op_never_lands_on_a_wrong_finding(self) -> None:
        # 一个 primitiveId 匹配不到任何 finding 的操作：批次组，不归属。
        batches = [{"command": "silkscreen", "finding_ids": [F_R5["finding_id"]],
                    "canvas_ops": {"command": "silkscreen", "modify_attributes": [{
                        "primitiveId": "zzz", "designator": "R77",
                        "oldX": 0.0, "oldY": 0.0, "x": 5.0, "y": 5.0,
                    }]}}]
        view = build_selective_diff_view(FINDINGS, RESULTS, batches)
        self.assertEqual(_group(view, F_R5["finding_id"])["entries"], [])
        stray = [e for e in _all_entries(view) if e["object"] == "R77"]
        self.assertEqual(len(stray), 1)
        self.assertIsNone(stray[0]["finding_id"])

    def test_from_board_record(self) -> None:
        board = {"results": RESULTS, "canvas_ops_batches": OP_BATCHES}
        view = build_selective_diff_view_from_board(board, FINDINGS)
        self.assertEqual(view["summary"]["total_ops"], 6)
        self.assertEqual(view["summary"]["findings_total"], 6)


class DispatcherTest(unittest.TestCase):
    """build_diff_view_from_payload — exactly one record source."""

    def test_canvas_ops_path(self) -> None:
        view = build_diff_view_from_payload(
            {"canvas_ops": SILKSCREEN_OPS, "mode": "preview"})
        self.assertEqual(view["mode"], "preview")
        self.assertEqual(view["summary"]["total_ops"], 3)

    def test_selective_path(self) -> None:
        view = build_diff_view_from_payload(
            {"findings": FINDINGS, "results": RESULTS,
             "canvas_ops_batches": OP_BATCHES})
        self.assertEqual(view["mode"], "selective")
        self.assertEqual(view["summary"]["findings_total"], 6)

    def test_selective_board_path(self) -> None:
        view = build_diff_view_from_payload(
            {"selective_board": {"results": RESULTS,
                                 "canvas_ops_batches": OP_BATCHES},
             "findings": FINDINGS})
        self.assertEqual(view["mode"], "selective")

    def test_empty_and_ambiguous_payloads_raise(self) -> None:
        for bad in ({}, {"mode": "preview"}, {"canvas_ops": {}, "findings": []}):
            with self.assertRaises(ValueError, msg=str(bad)):
                build_diff_view_from_payload(bad)
        with self.assertRaises(ValueError):
            build_ops_diff_view(SILKSCREEN_OPS, mode="bogus")


class StudioDiffBridgeTest(unittest.TestCase):
    """Server wiring: preview carries diff_view; /api/studio/diff renders."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.td_path = Path(self._td.name)
        self.backend = BridgeBackend(
            samples_dirs=[SAMPLES_DIR],
            env_path=self.td_path / ".env",
            report_dir=self.td_path / "reports",
            live_snapshot_dir=self.td_path / "live_snapshots",
        )
        self.httpd = create_server(
            "127.0.0.1", 0, backend=self.backend, state_dir=self.td_path / "bridge_state"
        )
        self.token = self.httpd.session_token
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        epro2_b64 = _pack_eprj3_to_epro2_b64(SAMPLES_DIR / "usb_hub_board")
        code, _, raw = _http_request(
            self.base_url,
            "/api/live/snapshot",
            method="POST",
            payload={"mode": "epro2", "project_name": "diff_view_test", "epro2_base64": epro2_b64},
            headers={TOKEN_HEADER: self.token},
        )
        self.assertEqual(code, 200, raw.decode("utf-8", errors="replace"))
        self.snap = json.loads(raw)

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self._td.cleanup()

    def _post(self, path: str, payload: dict) -> tuple[int, dict]:
        code, _, raw = _http_request(
            self.base_url, path, method="POST", payload=payload,
            headers={TOKEN_HEADER: self.token},
        )
        return code, json.loads(raw)

    def test_preview_returns_diff_view_matching_canvas_ops(self) -> None:
        code, body = self._post("/api/studio/preview", {
            "command": "silkscreen",
            "project": f"live:{self.snap['snapshot_id']}",
        })
        self.assertEqual(code, 200, json.dumps(body, ensure_ascii=False))
        view = body["diff_view"]
        self.assertEqual(view["schema"], DIFF_VIEW_SCHEMA)
        self.assertEqual(view["source"], "provenance")
        self.assertEqual(view["mode"], "preview")
        self.assertIs(view["coverage"]["inferred"], False)
        ops = body["canvas_ops"]
        expected = sum(
            len(ops.get(k, []))
            for k in ("modify_attributes", "create_strings", "modify_lines",
                      "create_lines", "create_vias")
        )
        self.assertEqual(view["summary"]["total_ops"], expected)
        self.assertEqual(view["summary"]["removed"], 0)
        for entry in _all_entries(view):
            self.assertIn("before", entry)
            self.assertIn("after", entry)
            self.assertIn("detail", entry)
            self.assertEqual(entry["status"], "PREVIEW")

    def test_diff_endpoint_renders_canvas_ops(self) -> None:
        code, body = self._post("/api/studio/diff", {"canvas_ops": SILKSCREEN_OPS})
        self.assertEqual(code, 200, json.dumps(body, ensure_ascii=False))
        self.assertTrue(body["ok"])
        self.assertEqual(body["diff_view"]["summary"]["total_ops"], 3)
        self.assertEqual(body["diff_view"]["mode"], "preview")

    def test_diff_endpoint_renders_selective_records(self) -> None:
        code, body = self._post("/api/studio/diff", {
            "findings": FINDINGS, "results": RESULTS,
            "canvas_ops_batches": OP_BATCHES,
        })
        self.assertEqual(code, 200, json.dumps(body, ensure_ascii=False))
        view = body["diff_view"]
        self.assertEqual(view["mode"], "selective")
        self.assertEqual(view["summary"]["findings_total"], 6)
        failed = _group(view, F_C3["finding_id"])
        self.assertEqual(failed["status"], "FAILED")
        self.assertEqual(len(failed["entries"]), 1)

    def test_diff_endpoint_rejects_empty_payload(self) -> None:
        code, body = self._post("/api/studio/diff", {})
        self.assertEqual(code, 400)
        self.assertFalse(body["ok"])


class StudioPanelSourceGateTest(unittest.TestCase):
    """Studio 前端必须包含 Diff 视图面板（源码门）。"""

    def test_types_and_panel_exist(self) -> None:
        types = (REPO_ROOT / "studio" / "src" / "types" / "studio.ts").read_text(
            encoding="utf-8")
        self.assertIn("DiffView", types)
        self.assertIn("diff_view", types)
        drawer = (REPO_ROOT / "studio" / "src" / "components"
                  / "ContextDrawer.tsx").read_text(encoding="utf-8")
        self.assertIn("Diff 视图", drawer)
        # 覆盖说明由视图的 coverage 字段提供（服务端文本），前端只渲染它。
        self.assertIn("view.coverage", drawer)
        server = (REPO_ROOT / "src" / "layout_polish" / "diff_view.py").read_text(
            encoding="utf-8")
        self.assertIn("仅包含本次修复会话", server)


if __name__ == "__main__":
    unittest.main()
