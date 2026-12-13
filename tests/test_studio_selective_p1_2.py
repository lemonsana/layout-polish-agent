"""P1-2 tests: unified findings/overlays, selective preview/apply in Studio, and per-Finding ECO Diff."""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.parser.eprj3_loader import load_eprj3_project  # noqa: E402
from layout_polish.selective import M3_VIA_ISSUE_TYPES, M5_VIA_ISSUE_CODES, collect_findings  # noqa: E402
from layout_polish.server.app import BridgeBackend, create_server  # noqa: E402
from layout_polish.server.lifecycle import TOKEN_HEADER  # noqa: E402
from layout_polish.studio.geometry import _build_overlays, serialize_pcb_geometry  # noqa: E402
from tests.test_live_canvas import _http_request, _pack_eprj3_to_epro2_b64  # noqa: E402

SAMPLES_DIR = ROOT / "samples"


class TestOverlayFindingUnification(unittest.TestCase):
    def test_m1_m2_m3_m5_fixability_and_evidence_match_findings(self) -> None:
        from layout_polish.services import _audit_single_snapshot

        proj = load_eprj3_project(SAMPLES_DIR / "stm32f405_board")
        pcb = proj.pcbs[0]
        snap = _audit_single_snapshot(pcb, proj.schematic)
        findings = collect_findings(
            pcb,
            proj.schematic,
            silk_audit=snap.silk,
            angles=snap.angles,
            decouple_audit=snap.decouple,
            diff_audit=snap.diff_audit,
            ground_audit=snap.ground,
        )
        f_by_id = findings.by_id()
        geom = serialize_pcb_geometry(
            pcb,
            silk_audit=snap.silk,
            angles=snap.angles,
            decouple_audit=snap.decouple,
            diff_audit=snap.diff_audit,
            ground_audit=snap.ground,
            findings=findings,
        )
        overlays = geom["overlays"]
        m1_fixable = [o for o in overlays if o["module"] == "M1" and o.get("fixable")]
        self.assertGreater(len(m1_fixable), 0, "M1 fixable overlays must no longer be hardcoded False")
        m3_fixable = [o for o in overlays if o["module"] == "M3" and o.get("fixable")]
        self.assertGreater(len(m3_fixable), 0, "M3 GND via overlays must be fixable")

        for ov in overlays:
            fid = ov.get("finding_id")
            if fid:
                self.assertIn(fid, f_by_id)
                f = f_by_id[fid]
                self.assertEqual(ov["fixable"], f.fixable, f"mismatch for {fid}")
                self.assertEqual(ov["fix_command"], f.fix_command, f"cmd mismatch for {fid}")
                self.assertEqual(ov["alert_class"], f.alert_class, f"class mismatch for {fid}")
            if ov["module"] == "M3" and ov["kind"] in M3_VIA_ISSUE_TYPES:
                self.assertTrue(ov["fixable"])
                self.assertEqual(ov["fix_command"], "gnd-vias")
                self.assertIn("gnd_via_distance_mm", ov["evidence"])
            if ov["module"] == "M5" and ov["kind"] in M5_VIA_ISSUE_CODES:
                self.assertTrue(ov["fixable"])
                self.assertEqual(ov["fix_command"], "gnd-vias")

        # Direct _build_overlays call without explicit findings also preserves fixability & evidence
        usb = load_eprj3_project(SAMPLES_DIR / "usb_hub_board")
        from layout_polish.services import _audit_single_snapshot

        snap = _audit_single_snapshot(usb.pcbs[0], usb.schematic)
        direct = _build_overlays(
            usb.pcbs[0],
            silk_audit=snap.silk,
            angles=snap.angles,
            decouple_audit=snap.decouple,
            diff_audit=snap.diff_audit,
            ground_audit=snap.ground,
        )
        m1_dir = [o for o in direct if o["module"] == "M1" and o["kind"] != "UNDERSIZED_TEXT"]
        self.assertTrue(all(o["fixable"] for o in m1_dir))
        self.assertTrue(all(o.get("finding_id") for o in m1_dir))
        m4_warns = [o for o in direct if o["kind"] == "DIFF_WARN"]
        self.assertTrue(m4_warns)
        self.assertIn("skew_mm", m4_warns[0]["evidence"])
        self.assertFalse(m4_warns[0]["fixable"])


class TestStudioSelectiveFixHttp(unittest.TestCase):
    def _post(self, base: str, path: str, payload: dict, hdrs: dict[str, str]) -> tuple[int, dict]:
        code, _, raw = _http_request(base, path, method="POST", payload=payload, headers=hdrs)
        return code, json.loads(raw.decode("utf-8"))

    def _get(self, base: str, path: str, hdrs: dict[str, str]) -> tuple[int, dict]:
        code, _, raw = _http_request(base, path, method="GET", headers=hdrs)
        return code, json.loads(raw.decode("utf-8"))

    def test_selective_preview_apply_and_diff_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            board_copy = tmp_dir / "stm32_copy"
            shutil.copytree(SAMPLES_DIR / "stm32f405_board", board_copy)
            pcb_file = board_copy / "pcb" / "PCB1.epcb2"
            before_bytes = pcb_file.read_bytes()

            backend = BridgeBackend(
                samples_dirs=[SAMPLES_DIR],
                studio_workspace_dir=tmp_dir / "ws",
                live_snapshot_dir=tmp_dir / "live",
                report_dir=tmp_dir / "reports",
            )
            httpd = create_server("127.0.0.1", 0, backend=backend, write_state=False)
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{httpd.server_address[1]}"
            hdrs = {TOKEN_HEADER: httpd.session_token}
            try:
                import urllib.parse

                st, geom_body = self._get(
                    base, f"/api/studio/geometry?project={urllib.parse.quote(str(board_copy))}", hdrs
                )
                self.assertEqual(st, 200)
                findings = geom_body["findings"]["findings"]
                self.assertGreater(len(findings), 0)
                m1_fixable = [f for f in findings if f["module"] == "M1" and f["fixable"]]
                m3_fixable = [f for f in findings if f["module"] == "M3" and f["fixable"]]
                m4_unfixable = [f for f in findings if f["module"] == "M4" and not f["fixable"]]
                self.assertGreaterEqual(len(m1_fixable), 2)
                self.assertGreaterEqual(len(m3_fixable), 1)

                chosen = m1_fixable[0]
                untouched_m1 = m1_fixable[1]
                untouched_m3 = m3_fixable[0]
                sel_ids = [chosen["finding_id"]]
                if m4_unfixable:
                    sel_ids.append(m4_unfixable[0]["finding_id"])

                # 1. Selective preview: returns token, visual diff_meta, per-Finding diff_view, zero disk write
                st, preview = self._post(
                    base,
                    "/api/studio/preview",
                    {
                        "project": str(board_copy),
                        "command": "selective-fix",
                        "options": {"finding_ids": sel_ids},
                        "pcb_index": 0,
                    },
                    hdrs,
                )
                self.assertEqual(st, 200)
                self.assertTrue(preview["ok"], preview)
                self.assertEqual(pcb_file.read_bytes(), before_bytes)
                self.assertTrue(preview.get("execution_token"))
                self.assertEqual(preview["diff_view"]["mode"], "selective")
                finding_groups = {
                    g["finding_id"]: g for g in preview["diff_view"]["groups"] if g["kind"] == "finding"
                }
                self.assertIn(chosen["finding_id"], finding_groups)
                if m4_unfixable:
                    self.assertEqual(finding_groups[m4_unfixable[0]["finding_id"]]["status"], "BLOCKED")

                # Explicit POST /api/studio/diff endpoint matches selective-preview board
                st, diff_resp = self._post(
                    base,
                    "/api/studio/diff",
                    {
                        "selective_board": preview["board"],
                        "findings": findings,
                        "source_label": "selective-preview",
                    },
                    hdrs,
                )
                self.assertEqual(st, 200)
                self.assertTrue(diff_resp["ok"])
                self.assertEqual(diff_resp["diff_view"]["mode"], "selective")

                # 2. Missing execution token refused with zero writes
                st, refused_missing = self._post(
                    base,
                    "/api/studio/apply",
                    {
                        "project": str(board_copy),
                        "command": "selective-fix",
                        "options": {"finding_ids": [chosen["finding_id"]], "allow_unvalidated_write": True},
                        "pcb_index": 0,
                    },
                    hdrs,
                )
                self.assertEqual(st, 200)
                self.assertFalse(refused_missing["ok"])
                self.assertEqual(refused_missing["error_code"], "AUTHORIZATION_TOKEN_MISSING")
                self.assertEqual(pcb_file.read_bytes(), before_bytes)

                # 3. Missing lceda-pro without allow_unvalidated_write -> FORMAT_VALIDATOR_UNAVAILABLE
                with mock.patch("layout_polish.bridge.lceda_cli.LcedaCli.discover_executable", side_effect=FileNotFoundError("no eda")):
                    st, refused_unval = self._post(
                        base,
                        "/api/studio/apply",
                        {
                            "project": str(board_copy),
                            "command": "selective-fix",
                            "options": {"finding_ids": sel_ids},
                            "pcb_index": 0,
                            "execution_token": preview["execution_token"],
                        },
                        hdrs,
                    )
                    self.assertEqual(st, 200)
                    self.assertFalse(refused_unval["ok"])
                    self.assertEqual(refused_unval["error_code"], "FORMAT_VALIDATOR_UNAVAILABLE")
                    self.assertEqual(pcb_file.read_bytes(), before_bytes)

                # 4. Re-preview with explicit allow_unvalidated_write=True and selective-apply ONLY chosen item
                st, pre2 = self._post(
                    base,
                    "/api/studio/preview",
                    {
                        "project": str(board_copy),
                        "command": "selective-fix",
                        "options": {"finding_ids": sel_ids, "allow_unvalidated_write": True},
                        "pcb_index": 0,
                    },
                    hdrs,
                )
                self.assertEqual(st, 200)
                self.assertTrue(pre2["ok"], pre2)

                with mock.patch("layout_polish.bridge.lceda_cli.LcedaCli.discover_executable", side_effect=FileNotFoundError("no eda")):
                    st, applied = self._post(
                        base,
                        "/api/studio/apply",
                        {
                            "project": str(board_copy),
                            "command": "selective-fix",
                            "options": {"finding_ids": sel_ids, "allow_unvalidated_write": True},
                            "pcb_index": 0,
                            "execution_token": pre2["execution_token"],
                        },
                        hdrs,
                    )
                self.assertEqual(st, 200, applied)
                self.assertTrue(applied["ok"], applied)
                self.assertNotEqual(pcb_file.read_bytes(), before_bytes)
                self.assertEqual(applied["diff_view"]["mode"], "selective")

                # Replaying used token is rejected
                st, replay = self._post(
                    base,
                    "/api/studio/apply",
                    {
                        "project": str(board_copy),
                        "command": "selective-fix",
                        "options": {"finding_ids": sel_ids, "allow_unvalidated_write": True},
                        "pcb_index": 0,
                        "execution_token": pre2["execution_token"],
                    },
                    hdrs,
                )
                self.assertEqual(st, 200)
                self.assertFalse(replay["ok"])
                self.assertEqual(replay["error_code"], "AUTHORIZATION_TOKEN_REPLAYED")

                # Unselected M1 & M3 findings stay untouched; chosen finding is resolved
                after_ids = {f["finding_id"] for f in applied["findings"]["findings"]}
                self.assertNotIn(chosen["finding_id"], after_ids)
                self.assertIn(untouched_m1["finding_id"], after_ids)
                self.assertIn(untouched_m3["finding_id"], after_ids)

                # Explicit POST /api/studio/diff using pre-apply findings still attributes chosen finding
                st, diff_apply = self._post(
                    base,
                    "/api/studio/diff",
                    {
                        "selective_board": applied["board"],
                        "findings": findings,
                        "source_label": "selective-apply",
                    },
                    hdrs,
                )
                self.assertEqual(st, 200)
                app_groups = {
                    g["finding_id"]: g for g in diff_apply["diff_view"]["groups"] if g["kind"] == "finding"
                }
                self.assertEqual(app_groups[chosen["finding_id"]]["status"], "APPLIED_UNVERIFIED_FORMAT")
                self.assertGreaterEqual(len(app_groups[chosen["finding_id"]]["entries"]), 1)
            finally:
                httpd.shutdown()
                httpd.server_close()
                backend.cleanup()

    def test_live_selective_preview_stamps_canvas_ops_batches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            backend = BridgeBackend(
                samples_dirs=[SAMPLES_DIR],
                studio_workspace_dir=tmp_dir / "ws",
                live_snapshot_dir=tmp_dir / "live",
                report_dir=tmp_dir / "reports",
            )
            httpd = create_server("127.0.0.1", 0, backend=backend, write_state=False)
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{httpd.server_address[1]}"
            hdrs = {TOKEN_HEADER: httpd.session_token}
            try:
                epro2_b64 = _pack_eprj3_to_epro2_b64(SAMPLES_DIR / "usb_hub_board")
                st, snap = self._post(
                    base,
                    "/api/live/snapshot",
                    {"mode": "epro2", "project_name": "usb_live", "epro2_base64": epro2_b64},
                    hdrs,
                )
                self.assertEqual(st, 200)
                live_ref = f"live:{snap['snapshot_id']}"

                import urllib.parse

                st, geom = self._get(
                    base, f"/api/studio/geometry?project={urllib.parse.quote(live_ref)}", hdrs
                )
                self.assertEqual(st, 200)
                f_list = geom["findings"]["findings"]
                m2_id = next(f["finding_id"] for f in f_list if f["module"] == "M2" and f["fixable"])
                m1_id = next(f["finding_id"] for f in f_list if f["module"] == "M1" and f["fixable"])

                st, preview = self._post(
                    base,
                    "/api/studio/preview",
                    {
                        "project": live_ref,
                        "command": "selective-fix",
                        "options": {"finding_ids": [m2_id, m1_id]},
                    },
                    hdrs,
                )
                self.assertEqual(st, 200)
                self.assertTrue(preview["ok"], preview)
                batches = preview.get("canvas_ops_batches") or []
                self.assertEqual([b["command"] for b in batches], ["chamfer", "silkscreen"])
                for b in batches:
                    ops = b["canvas_ops"]
                    self.assertTrue(ops.get("batch_id"))
                    self.assertTrue(ops.get("pcb_uuid"))
                    self.assertTrue(ops.get("payload_hash"))
                    self.assertTrue(ops.get("execution_token"))
            finally:
                httpd.shutdown()
                httpd.server_close()
                backend.cleanup()


if __name__ == "__main__":
    unittest.main()
