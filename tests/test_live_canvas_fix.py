"""Regression tests for the Live Canvas red-team fix (LC-01..LC-14).

Covers only what can be verified offline without real JLCEDA Pro:
- Python-side builders stamp ``batch_id``/``pcb_uuid`` (LC-07/LC-08).
- ``_match_active_pcb`` refuses to default to the first board (LC-07).
- Snapshot eviction skips pinned before-baselines (LC-12).
- Static JS contracts: rejection of ``create_vias`` (LC-01), no false
  "already rolled back" claim (LC-02/LC-10), verified-rollback /
  post-commit verification / STATE_UNKNOWN markers (LC-02/LC-09/LC-10),
  ``beforeunload`` guard (LC-14), unverified badge (LC-11).
- Three-copy consistency: the apply body in ``static/app.js`` equals the
  one inlined into ``extensions/layout-polish-eext/iframe/index.html``
  (LC-13), and ``dist/index.js`` carries the same fixes.
- Third-round (D-R3-01..D-R3-08) markers + the Node fault-injection
  suite ``tests/test_live_canvas_fix3.js`` (split guard, full-state
  rollback verification, server replay, RPC_UNAVAILABLE, lock checks,
  unknown-field rejection, pour rebuild verification, full-field
  post-commit verification).

Mock passing here does NOT prove real-EDA reliability: R-01..R-10 and
the ``pcb_PrimitiveVia.create`` existence question (LC-01) still need
Windows + JLCEDA Pro V4.1.123 verification.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.optimizers.canvas_ops import (  # noqa: E402
    build_chamfer_canvas_ops,
    build_gnd_vias_canvas_ops,
    build_pin_labels_canvas_ops,
    build_silkscreen_canvas_ops,
)
from layout_polish.optimizers.chamfer import chamfer_pcb  # noqa: E402
from layout_polish.optimizers.pin_labels import generate_pin_labels  # noqa: E402
from layout_polish.optimizers.silkscreen import optimize_silkscreen  # noqa: E402
from layout_polish.parser.eprj3_loader import load_eprj3_project  # noqa: E402
from layout_polish.server.app import BridgeBackend, create_server  # noqa: E402
from layout_polish.server.lifecycle import TOKEN_HEADER  # noqa: E402
from layout_polish.server.live_snapshot import LiveSnapshotManager, _match_active_pcb  # noqa: E402
from tests._test_helpers import slow_test  # noqa: E402
from tests.test_live_canvas import _http_request, _pack_eprj3_to_epro2_b64  # noqa: E402

SAMPLES_DIR = ROOT / "samples"
EXT_DIR = ROOT / "extensions" / "layout-polish-eext"
STATIC_DIR = SRC / "layout_polish" / "server" / "static"

_BATCH_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def _extract_fn(src: str, marker: str) -> str:
    start = src.index(marker)
    brace = src.index("{", start)
    depth = 0
    for j in range(brace, len(src)):
        if src[j] == "{":
            depth += 1
        elif src[j] == "}":
            depth -= 1
            if depth == 0:
                return src[start : j + 1]
    raise AssertionError(f"unbalanced braces for {marker!r}")


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


class TestCanvasOpsBatchId(unittest.TestCase):
    """LC-07/LC-08: every canvas_ops carries a unique batch_id and a pcb_uuid slot."""

    def test_all_four_builders_stamp_batch_id_and_pcb_uuid(self) -> None:
        proj = load_eprj3_project(SAMPLES_DIR / "usb_hub_board")
        pcb = proj.pcbs[0]

        silk_ops = optimize_silkscreen(pcb, dry_run=True).to_dict()["canvas_ops"]
        pin_ops = generate_pin_labels(pcb, proj.schematic, dry_run=True).to_dict()["canvas_ops"]
        ch_rep = chamfer_pcb(pcb, dry_run=True).to_dict()
        ch_ops = ch_rep["canvas_ops"]
        via_ops = build_gnd_vias_canvas_ops(
            [
                SimpleNamespace(
                    via_id="via-1",
                    designator="C1",
                    pad_num="1",
                    net_name="GND",
                    via_x=100.0,
                    via_y=100.0,
                    via_diameter_mil=24.0,
                    hole_diameter_mil=12.0,
                    fanout_line_id="",
                    layer_id=1,
                    pad_x=100.0,
                    pad_y=100.0,
                    fanout_width_mil=10.0,
                )
            ],
            pour_layers=[1],
        )

        seen: set[str] = set()
        for ops in (silk_ops, pin_ops, ch_ops, via_ops):
            self.assertIn("batch_id", ops)
            self.assertRegex(ops["batch_id"], _BATCH_ID_RE)
            self.assertNotIn(ops["batch_id"], seen)
            seen.add(ops["batch_id"])
            # pcb_uuid is stamped by the Bridge from the live snapshot
            # (server/app.py); builders leave an empty slot behind.
            self.assertIn("pcb_uuid", ops)
            self.assertEqual(ops["pcb_uuid"], "")

        # The direct builders agree with the optimizer-produced payloads.
        self.assertEqual(
            build_silkscreen_canvas_ops([])["command"],
            silk_ops["command"],
        )
        self.assertEqual(
            build_pin_labels_canvas_ops([])["command"],
            pin_ops["command"],
        )
        self.assertEqual(
            build_chamfer_canvas_ops([], [], [])["command"],
            ch_ops["command"],
        )
        self.assertEqual(via_ops["command"], "gnd-vias")
        self.assertEqual(len(via_ops["create_vias"]), 1)

    def test_silkscreen_ops_record_old_field_values(self) -> None:
        """R4-01: every modify_attributes op records the old values of all
        fields it sets, so reconcile's isOld branch can compare them
        symmetrically with isNew instead of judging by coordinates alone."""
        proj = load_eprj3_project(SAMPLES_DIR / "usb_hub_board")
        pcb = proj.pcbs[0]
        ops = optimize_silkscreen(pcb, dry_run=True).to_dict()["canvas_ops"]
        self.assertGreater(len(ops["modify_attributes"]), 0)
        for op in ops["modify_attributes"]:
            for key in ("oldX", "oldY", "oldRotation", "oldFontSize", "oldLineWidth", "oldLayer", "oldMirror"):
                self.assertIn(key, op, f"modify_attributes op {op.get('designator')} lacks {key}")
            self.assertGreater(op["oldFontSize"], 0)
            self.assertGreater(op["oldLineWidth"], 0)
            self.assertEqual(op["oldLayer"], op["layer"])
            self.assertEqual(op["oldMirror"], op["mirror"])

    def test_chamfer_ops_record_old_line_width(self) -> None:
        """R4-01 (lines): every modify_lines op records oldLineWidth so
        reconcile's isOld branch can compare width, not just endpoints."""
        proj = load_eprj3_project(SAMPLES_DIR / "usb_hub_board")
        pcb = proj.pcbs[0]
        ops = chamfer_pcb(pcb, dry_run=True).to_dict()["canvas_ops"]
        self.assertGreater(len(ops["modify_lines"]), 0)
        for op in ops["modify_lines"]:
            self.assertIn("oldLineWidth", op)
            self.assertGreater(op["oldLineWidth"], 0)
            # Chamfer never changes a segment's width.
            self.assertEqual(op["oldLineWidth"], op["lineWidth"])


class TestMatchActivePcbRefusesDefault(unittest.TestCase):
    """LC-07: a multi-PCB project with no exact match must raise, never default."""

    def test_unmatched_uuid_and_name_raise_on_multi_pcb(self) -> None:
        proj = load_eprj3_project(SAMPLES_DIR / "usb_hub_board")
        pcb = proj.pcbs[0]
        multi = [pcb, pcb]
        with self.assertRaises(ValueError):
            _match_active_pcb(multi, {}, pcb_uuid="0000000000000000")
        with self.assertRaises(ValueError):
            _match_active_pcb(multi, {}, pcb_name="SomeOtherBoard")
        # Single-PCB projects still fall back to the only board.
        idx, _uuid, _warn = _match_active_pcb([pcb], {})
        self.assertEqual(idx, 0)


class TestSnapshotPinEviction(unittest.TestCase):
    """LC-12: eviction must skip snapshots pinned as a pending op's before-baseline."""

    def test_pinned_snapshot_survives_eviction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mgr = LiveSnapshotManager(base_dir=Path(td), max_retained=2)
            b64 = _pack_eprj3_to_epro2_b64(SAMPLES_DIR / "usb_hub_board")
            # NOTE: identical re-uploads dedupe to one snapshot (see
            # test_live_snapshot_dedupe.py), so the three snapshots
            # under test need distinct project names to be distinct.
            first = mgr.ingest_epro2(epro2_base64=b64, project_name="pin_test_1")
            self.assertTrue(mgr.pin_snapshot(first.snapshot_id))
            second = mgr.ingest_epro2(epro2_base64=b64, project_name="pin_test_2")
            third = mgr.ingest_epro2(epro2_base64=b64, project_name="pin_test_3")
            kept = {s["snapshot_id"] for s in mgr.list_snapshots()}
            self.assertIn(first.snapshot_id, kept, "pinned before-baseline must not be evicted")
            self.assertIn(third.snapshot_id, kept)
            self.assertNotIn(second.snapshot_id, kept, "oldest unpinned snapshot is evicted first")
            self.assertIn(first.snapshot_id, mgr.pinned_snapshot_ids())
            self.assertTrue(mgr.unpin_snapshot(first.snapshot_id))
            self.assertEqual(mgr.pinned_snapshot_ids(), [])
            self.assertTrue(mgr.delete_snapshot(first.snapshot_id))
            self.assertIsNone(mgr.get(first.snapshot_id))


class TestLiveCanvasJsContracts(unittest.TestCase):
    """Static contracts for the three JS copies (LC-01..LC-14)."""

    def setUp(self) -> None:
        self.app_js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
        self.dist_js = (EXT_DIR / "dist" / "index.js").read_text(encoding="utf-8")
        self.iframe_html = (EXT_DIR / "iframe" / "index.html").read_text(encoding="utf-8")
        self.renderers_js = (STATIC_DIR / "renderers.js").read_text(encoding="utf-8")

    def test_create_vias_is_rejected_not_dropped(self) -> None:
        # LC-01: explicit rejection, never ok:true and never silent.
        for src in (self.app_js, self.dist_js):
            self.assertIn("不支持实时创建过孔", src)
            self.assertIn("create_vias", src)
        # No guessed PrimitiveVia.create call anywhere in the JS copies.
        # (The LC-01 comments name the unverified API, and dist/index.js
        # has a pre-existing read-only pcb_PrimitiveVia.getAll for via
        # counting; neither must become a create call.)
        for src in (self.app_js, self.dist_js):
            self.assertNotIn("pcb_PrimitiveVia.create(", src)
            self.assertNotIn("PrimitiveVia.create(", src)

    def test_no_false_rollback_claim_and_state_unknown_markers(self) -> None:
        # LC-02/LC-10: the old false claim must be gone from both copies.
        self.assertNotIn("已自动回滚全部修改", self.app_js)
        self.assertNotIn("已自动回滚全部修改", self.dist_js)
        for src in (self.app_js, self.dist_js):
            self.assertIn("STATE_UNKNOWN", src)
            self.assertIn("回滚失败", src)
            self.assertIn("verifyRollback", src)
            self.assertIn("verifyAppliedAfterCommit", src)
            self.assertIn("verified: true", src)
            self.assertIn("poursRebuilt: counts.rebuilt_pours > 0", src)
            self.assertIn("batch_id", src)
            self.assertIn("pcb_uuid", src)
            self.assertIn("replayedFromBatch", src)
            self.assertIn("APPLIED_UNVERIFIED", src)

    def test_cancel_and_unverified_ui(self) -> None:
        # LC-14: AbortSignal threading + beforeunload guard in the workbench.
        self.assertIn("beforeunload", self.app_js)
        self.assertIn("liveApplyAbortController", self.app_js)
        self.assertIn("AbortController", self.app_js)
        self.assertIn("signal", self.dist_js)
        # LC-11: the unverified state is visible in the UI, not swallowed.
        self.assertIn('live_applied === "unverified"', self.renderers_js)
        self.assertIn("已提交但未验证", self.renderers_js)
        self.assertIn("APPLIED_UNVERIFIED", self.app_js)

    def test_three_copy_consistency_gate(self) -> None:
        # LC-13: app.js and the generated iframe must carry the identical
        # apply logic (whitespace-normalized); dist carries the same fixes
        # in its own bundle shape (checked by the marker tests above).
        for marker in (
            "async applyCanvasOps(canvasOps, opts) {",
            "function resolveLiveAttrTarget(op, attrsById, allAttrs) {",
        ):
            self.assertEqual(
                _norm(_extract_fn(self.app_js, marker)),
                _norm(_extract_fn(self.iframe_html, marker)),
                f"iframe drifted from app.js for {marker}",
            )

    def test_round3_markers_in_both_copies(self) -> None:
        # D-R3-01..D-R3-08: every fix must be present in both JS copies.
        for src in (self.app_js, self.dist_js):
            for marker in (
                "SPLIT_RISK",
                "segmentsCrossAtInterior",
                "UNKNOWN_OP_FIELD",
                "serverReported",
                "lookupServerBatch",
                "serverRegistryMissing",
                "validateComplexPolygonInput",
                "verifyPourRollback",
                "poursVerified",
                "geometry+pour-fills",
                "degeneratePours",
                "lineRollbackSnapshot",
            ):
                self.assertIn(marker, src, f"missing R3 marker {marker!r}")
        # D-R3-03: the RPC failure is classified, not swallowed.
        self.assertIn("RPC_UNAVAILABLE", self.app_js)
        self.assertIn("注册 Live Canvas RPC 服务失败", self.dist_js)
        # Stale claims from before the Windows verification must be gone:
        # the pour read API exists (doc api 4.1.123) and the via create API
        # is confirmed to exist (still deliberately unimplemented).
        for src in (self.app_js, self.dist_js):
            self.assertNotIn("no pour read API", src)
            self.assertNotIn("There is no pour read API", src)
            self.assertNotIn("NOT verified in lceda-pro", src)
        # The iframe (generated from app.js) carries the same R3 markers.
        for marker in ("SPLIT_RISK", "segmentsCrossAtInterior", "verifyPourRollback"):
            self.assertIn(marker, self.iframe_html)

    def test_round4_reconcile_old_fields_in_both_copies(self) -> None:
        # D-R4-01: reconcile's isOld branch compares all fields (with
        # recorded old values) in both JS copies, and the misleading
        # "坐标既非期望新值也非旧值" reason is gone from both.
        for src in (self.app_js, self.dist_js):
            for marker in (
                "oldFontSize",
                "oldLineWidth",
                "R4-01",
                "字段与期望不符",
            ):
                self.assertIn(marker, src, f"missing R4-01 marker {marker!r}")
            self.assertNotIn("坐标既非期望新值也非旧值", src)
            self.assertNotIn("端点/线宽既非期望新值也非旧值", src)
        for marker in ("oldFontSize", "R4-01"):
            self.assertIn(marker, self.iframe_html)

    def test_round4_rollback_full_fields_in_both_copies(self) -> None:
        # R4-02 (follow-up to D-R4-01): verifyRollback compares all fields
        # the op sets in both JS copies, using the recheck snapshot
        # (item.preBegin) as primary evidence and the op's old* values
        # as fallback; the old "未恢复到原坐标" / "未恢复到原端点"
        # reasons (which blamed only coordinates) are gone.
        for src in (self.app_js, self.dist_js):
            for marker in (
                "R4-02",
                "_rbFieldProblem",
                "preBegin",
                "旧值未记录，无法确认是否恢复",
            ):
                self.assertIn(marker, src, f"missing R4-02 marker {marker!r}")
            self.assertNotIn("未恢复到原坐标。", src)
            self.assertNotIn("未恢复到原端点。", src)
        for marker in ("R4-02", "_rbFieldProblem"):
            self.assertIn(marker, self.iframe_html)

    def test_round3_polygon_validator_consistent(self) -> None:
        # R3-06: the complexPolygon gate is identical in app.js and the
        # generated iframe (whitespace-normalized); dist carries the same
        # validator in its own bundle shape.
        self.assertEqual(
            _norm(_extract_fn(self.app_js, "function validateComplexPolygonInput(")),
            _norm(_extract_fn(self.iframe_html, "function validateComplexPolygonInput(")),
            "iframe drifted from app.js for validateComplexPolygonInput",
        )
        self.assertIn("function validateComplexPolygonInput(", self.dist_js)


class TestStudioPhase2LinkJs(unittest.TestCase):
    """Studio Phase 2 (extension side): push canvas to Studio + poll the
    bridge mailbox and execute link requests. Markers must exist in all
    three JS copies; no second apply implementation may appear."""

    # beginCommandGroup counts measured before the Phase 2 change
    # (2026-12-10): the new code reuses the existing apply entry point
    # and must not add another command-group implementation.
    # Exact mention counts.  +2 per copy since Live Sync: the read-only
    # capability probe names beginCommandGroup (key + typeof check); it
    # is not an apply implementation.  Any further increase means a
    # second apply path appeared and must be reviewed.
    BEGIN_COMMAND_GROUP_COUNTS = {
        "app.js": 10,
        "dist/index.js": 9,
        "iframe/index.html": 10,
    }

    def setUp(self) -> None:
        self.app_js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
        self.dist_js = (EXT_DIR / "dist" / "index.js").read_text(encoding="utf-8")
        self.iframe_html = (EXT_DIR / "iframe" / "index.html").read_text(encoding="utf-8")

    def test_phase2_markers_in_all_three_copies(self) -> None:
        for src in (self.app_js, self.dist_js, self.iframe_html):
            for marker in (
                "pushCurrentCanvasToStudio",
                "startLiveLinkPoller",
                "stopLiveLinkPoller",
                "/api/live/link/requests",
                "/api/live/link/result",
                "/api/live/link/push",
                "推送到 Studio",
            ):
                self.assertIn(marker, src, f"missing Phase 2 marker {marker!r}")

    def test_no_second_apply_implementation(self) -> None:
        for name, src in (
            ("app.js", self.app_js),
            ("dist/index.js", self.dist_js),
            ("iframe/index.html", self.iframe_html),
        ):
            self.assertEqual(
                src.count("beginCommandGroup"),
                self.BEGIN_COMMAND_GROUP_COUNTS[name],
                f"{name} gained a second apply implementation",
            )

    def test_poller_calls_existing_apply_entry_point(self) -> None:
        self.assertIn("LiveCanvasBridge.applyCanvasOps(req.canvas_ops", self.app_js)
        self.assertIn("liveApplyCanvasOps(req.canvas_ops)", self.dist_js)
        # The poller must reuse the existing navigate helper too.
        self.assertIn("LiveCanvasBridge.navigate(", self.app_js)
        self.assertIn("liveNavigate(req)", self.dist_js)


class TestLiveCanvasFix3NodeSuite(unittest.TestCase):
    """D-R3-01..D-R3-08 + D-R4-01: Node fault-injection suite against the real
    extracted apply functions (fake EDA models native line splitting).
    The extractor regenerates the _under_test bundles from the shipped
    files first, so the suite always tests current code."""

    def test_node_fix3_suite_passes(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        extractor = ROOT / "tests" / "extract_live_apply_fix3.py"
        # encoding pinned: text=True alone decodes with the locale
        # codec (GBK on Chinese Windows), which chokes on the UTF-8
        # output and leaves stdout/stderr as None.
        ext = subprocess.run(
            [sys.executable, str(extractor)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        self.assertEqual(ext.returncode, 0, ext.stdout + ext.stderr)
        suite = ROOT / "tests" / "test_live_canvas_fix3.js"
        res = subprocess.run(
            [node, str(suite)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        # 60 third-round cases + 6 fourth-round (D-R4-01) cases + 6 R4-02 cases.
        self.assertIn("72/72 passed", res.stdout)


@slow_test
class TestBridgeStampsPcbUuidAndPinsSnapshot(unittest.TestCase):
    """LC-07/LC-12 via HTTP: the Bridge stamps pcb_uuid/batch_id and pins the before snapshot."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.td_path = Path(self._td.name)
        self.snap_dir = self.td_path / "live_snapshots"
        self.backend = BridgeBackend(
            samples_dirs=[SAMPLES_DIR],
            env_path=self.td_path / ".env",
            report_dir=self.td_path / "reports",
            live_snapshot_dir=self.snap_dir,
        )
        self.httpd = create_server("127.0.0.1", 0, backend=self.backend, state_dir=self.td_path / "bridge_state")
        self.token = self.httpd.session_token
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self._td.cleanup()

    def _auth(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        hdrs = {TOKEN_HEADER: self.token}
        if extra:
            hdrs.update(extra)
        return hdrs

    def test_live_silkscreen_ops_carry_pcb_uuid_batch_id_and_pin(self) -> None:
        epro2_b64 = _pack_eprj3_to_epro2_b64(SAMPLES_DIR / "usb_hub_board")
        c1, _, raw1 = _http_request(
            self.base_url,
            "/api/live/snapshot",
            method="POST",
            payload={"mode": "epro2", "project_name": "fix_test", "epro2_base64": epro2_b64},
            headers=self._auth({"Origin": "https://pro.lceda.cn"}),
        )
        self.assertEqual(c1, 200, raw1.decode("utf-8", errors="replace"))
        snap = json.loads(raw1)
        self.assertTrue(snap["ok"])

        c2, _, raw2 = _http_request(
            self.base_url,
            "/api/run",
            method="POST",
            payload={"command": "silkscreen", "project": snap["project_ref"], "dry_run": False},
            headers=self._auth(),
        )
        self.assertEqual(c2, 200, raw2.decode("utf-8", errors="replace"))
        res = json.loads(raw2)
        self.assertTrue(res["live_mode"])
        self.assertTrue(res["pending_live_apply"])
        ops = res["result"]["boards"][0]["canvas_ops"]
        self.assertGreater(ops["total_ops"], 0)
        # LC-07: the Bridge stamps the snapshot's active PCB uuid.
        self.assertEqual(ops["pcb_uuid"], snap["active_pcb_uuid"])
        # LC-08: one fresh batch_id per response.
        self.assertRegex(ops["batch_id"], _BATCH_ID_RE)
        # LC-12: the pending op's before snapshot is pinned against eviction.
        self.assertIn(snap["snapshot_id"], self.backend.live_snapshots.pinned_snapshot_ids())


if __name__ == "__main__":
    unittest.main()
