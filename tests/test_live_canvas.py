"""Offline unit & HTTP integration tests for Live Canvas Mode (v0.9.0)."""

from __future__ import annotations

import base64
import http.client
import io
import json
import math
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.optimizers.canvas_ops import (  # noqa: E402
    ALIGN_MODE_TO_EDA_ENUM,
    LIVE_CANVAS_OPS_SCHEMA,
    origin_to_eda_align_mode,
)
from layout_polish.optimizers.chamfer import chamfer_pcb  # noqa: E402
from layout_polish.optimizers.pin_labels import generate_pin_labels  # noqa: E402
from layout_polish.optimizers.silkscreen import audit_silkscreen, optimize_silkscreen  # noqa: E402
from layout_polish.parser.epcb2_writer import Epcb2Writer  # noqa: E402
from layout_polish.parser.eprj3_loader import load_eprj3_project, load_pcb_file, parse_log_documents  # noqa: E402
from layout_polish.server.app import BridgeBackend, create_server  # noqa: E402
from layout_polish.server.lifecycle import TOKEN_HEADER  # noqa: E402
from layout_polish.server.live_snapshot import LiveSnapshotManager  # noqa: E402
from tests._test_helpers import slow_test  # noqa: E402

SAMPLES_DIR = ROOT / "samples"
EXT_DIR = ROOT / "extensions" / "layout-polish-eext"
STATIC_DIR = SRC / "layout_polish" / "server" / "static"


def _http_request(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    hdrs = dict(headers or {})
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(base_url + path, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers.items()), err.read()


def _pack_eprj3_to_epro2_b64(
    project_dir: Path,
    *,
    extra_pcb_specs: list[tuple[str, str]] | None = None,
) -> str:
    """Pack a real `.eprj3` directory into a valid `.epro2` zip (base64) for offline testing."""
    epru_lines: list[str] = []
    seen_lib_uuids: set[tuple[str, str]] = set()

    def _append_blocks(file_path: Path, *, include_libs: bool, override_pcb: tuple[str, str] | None = None) -> None:
        cur_type = ""
        cur_uuid = ""
        cur_lines: list[str] = []

        def _flush() -> None:
            if not cur_lines:
                return
            if cur_type in ("BLOB", "FONT", "SYMBOL", "FOOTPRINT", "DEVICE"):
                if not include_libs or (cur_type, cur_uuid) in seen_lib_uuids:
                    return
                seen_lib_uuids.add((cur_type, cur_uuid))
            if cur_type == "PCB" and override_pcb is not None:
                new_uuid, new_title = override_pcb
                patched: list[str] = []
                for ln in cur_lines:
                    outer_s, inner_s = ln.split("||", 1)
                    outer = json.loads(outer_s)
                    inner = json.loads(inner_s.rstrip("|") or "{}")
                    if outer.get("type") == "DOCHEAD" and isinstance(inner, dict):
                        inner["uuid"] = new_uuid
                        ln = f'{outer_s}||{json.dumps(inner, ensure_ascii=False, separators=(",", ":"))}|'
                    elif outer.get("type") == "META" and isinstance(inner, dict):
                        inner["title"] = new_title
                        ln = f'{outer_s}||{json.dumps(inner, ensure_ascii=False, separators=(",", ":"))}|'
                    patched.append(ln)
                epru_lines.extend(patched)
            else:
                epru_lines.extend(cur_lines)

        for raw in file_path.read_text(encoding="utf-8").splitlines():
            if not raw.strip() or "||" not in raw:
                continue
            outer_s, inner_s = raw.split("||", 1)
            outer = json.loads(outer_s)
            if outer.get("type") == "DOCHEAD":
                _flush()
                inner = json.loads(inner_s.rstrip("|") or "{}")
                cur_type = str(inner.get("docType", "")) if isinstance(inner, dict) else ""
                cur_uuid = str(inner.get("uuid", "")) if isinstance(inner, dict) else ""
                cur_lines = [raw]
            else:
                cur_lines.append(raw)
        _flush()

    for sf in sorted(project_dir.glob("sch/**/*.esch2")):
        _append_blocks(sf, include_libs=True)
    pcb_files = sorted(project_dir.glob("pcb/*.epcb2"))
    for pf in pcb_files:
        _append_blocks(pf, include_libs=True)
    for extra_uuid, extra_title in extra_pcb_specs or []:
        _append_blocks(pcb_files[0], include_libs=False, override_pcb=(extra_uuid, extra_title))

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{project_dir.name}.epru", "\n".join(epru_lines) + "\n")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _split_epcb2_into_doc_and_footprints(epcb2_path: Path) -> tuple[str, list[dict[str, str]]]:
    """Split a real `.epcb2` into `(pcb_doc_source, footprint_sources)` simulating JLCEDA fallback APIs."""
    pcb_lines: list[str] = []
    fp_sources: list[dict[str, str]] = []
    cur_type = ""
    cur_uuid = ""
    cur_lines: list[str] = []

    def _flush() -> None:
        if not cur_lines:
            return
        if cur_type == "FOOTPRINT":
            fp_sources.append({"footprintUuid": cur_uuid, "documentSource": "\n".join(cur_lines)})
        elif cur_type == "PCB":
            pcb_lines.extend(cur_lines)

    for line in epcb2_path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or "||" not in line:
            continue
        outer_s, inner_s = line.split("||", 1)
        outer = json.loads(outer_s)
        if outer.get("type") == "DOCHEAD":
            _flush()
            inner = json.loads(inner_s.rstrip("|") or "{}")
            cur_type = str(inner.get("docType", "")) if isinstance(inner, dict) else ""
            cur_uuid = str(inner.get("uuid", "")) if isinstance(inner, dict) else ""
            cur_lines = [line]
        else:
            cur_lines.append(line)
    _flush()
    return "\n".join(pcb_lines), fp_sources


class TestCanvasOpsGeneration(unittest.TestCase):
    def test_align_mode_mapping_covers_all_9_ealign_values(self) -> None:
        expected = {
            "LEFT_TOP": 1,
            "LEFT_MIDDLE": 2,
            "LEFT_BOTTOM": 3,
            "CENTER_TOP": 4,
            "CENTER_MIDDLE": 5,
            "CENTER": 5,
            "CENTER_BOTTOM": 6,
            "RIGHT_TOP": 7,
            "RIGHT_MIDDLE": 8,
            "RIGHT_BOTTOM": 9,
        }
        for name, enum_val in expected.items():
            self.assertEqual(ALIGN_MODE_TO_EDA_ENUM[name], enum_val)
            self.assertEqual(origin_to_eda_align_mode(name), enum_val)
            self.assertEqual(origin_to_eda_align_mode(enum_val), enum_val)
        self.assertEqual(origin_to_eda_align_mode("UNKNOWN", default=3), 3)

    def test_m1_silkscreen_pin_labels_and_m2_chamfer_canvas_ops(self) -> None:
        proj = load_eprj3_project(SAMPLES_DIR / "usb_hub_board")
        pcb = proj.pcbs[0]

        # M1 silkscreen dry_run generates deterministic modify_attributes + audit coordinates
        audit = audit_silkscreen(pcb)
        self.assertGreater(audit.total_conflicts, 0)
        for sample_key in ("pad_overlaps", "silk_overlaps", "out_of_board"):
            for item in audit.to_dict()["samples"][sample_key]:
                self.assertIn("x_mil", item)
                self.assertIn("y_mil", item)

        silk_rep = optimize_silkscreen(pcb, dry_run=True).to_dict()
        silk_ops = silk_rep["canvas_ops"]
        self.assertEqual(silk_ops["schema_version"], LIVE_CANVAS_OPS_SCHEMA)
        self.assertEqual(silk_ops["command"], "silkscreen")
        self.assertGreater(silk_ops["total_ops"], 0)
        self.assertEqual(len(silk_ops["modify_attributes"]), len(silk_rep["applied"]))
        self.assertFalse(silk_ops["rebuild_pours"])
        for op in silk_ops["modify_attributes"]:
            for req_key in ("primitiveId", "designator", "x", "y", "rotation", "fontSize", "lineWidth", "alignMode", "layer", "mirror"):
                self.assertIn(req_key, op)
            self.assertIn(op["alignMode"], range(1, 10))
            self.assertIn(op["layer"], (3, 4))

        # M1 pin-labels dry_run generates deterministic create_strings
        pin_rep = generate_pin_labels(pcb, proj.schematic, dry_run=True).to_dict()
        pin_ops = pin_rep["canvas_ops"]
        self.assertEqual(pin_ops["command"], "pin-labels")
        self.assertEqual(pin_ops["total_ops"], len(pin_rep["placed"]))
        self.assertEqual(pin_ops["total_ops"], 8)
        for op in pin_ops["create_strings"]:
            for req_key in ("layer", "x", "y", "text", "fontFamily", "fontSize", "lineWidth", "rotation", "alignMode", "mirror"):
                self.assertIn(req_key, op)
            self.assertEqual(op["fontFamily"], "default")
            self.assertEqual(op["alignMode"], 3)

        # M2 chamfer dry_run generates modify_lines + create_lines + rebuild_pours
        ch_rep = chamfer_pcb(pcb, dry_run=True).to_dict()
        ch_ops = ch_rep["canvas_ops"]
        self.assertEqual(ch_ops["command"], "chamfer")
        self.assertGreater(len(ch_ops["modify_lines"]), 0)
        self.assertGreater(len(ch_ops["create_lines"]), 0)
        self.assertEqual(ch_ops["rebuild_pours"], bool(ch_rep["affected_pours"]))
        self.assertTrue(ch_ops["rebuild_pours"])
        for ml in ch_ops["modify_lines"]:
            for req_key in ("primitiveId", "oldStartX", "oldStartY", "oldEndX", "oldEndY", "startX", "startY", "endX", "endY", "net", "layer", "lineWidth"):
                self.assertIn(req_key, ml)
        for cl in ch_ops["create_lines"]:
            for req_key in ("net", "layer", "startX", "startY", "endX", "endY", "lineWidth"):
                self.assertIn(req_key, cl)


@slow_test
class TestLiveSnapshotAndHttpApi(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.td_path = Path(self._td.name)
        self.snap_dir = self.td_path / "live_snapshots"
        self.report_dir = self.td_path / "reports"
        self.state_dir = self.td_path / "bridge_state"
        self.backend = BridgeBackend(
            samples_dirs=[SAMPLES_DIR],
            env_path=self.td_path / ".env",
            report_dir=self.report_dir,
            live_snapshot_dir=self.snap_dir,
        )
        self.httpd = create_server("127.0.0.1", 0, backend=self.backend, state_dir=self.state_dir)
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

    def test_epro2_base64_upload_multi_pcb_matching_and_live_compare_report(self) -> None:
        # Pack usb_hub_board with a 2nd PCB ("SubBoard_2") to verify active PCB UUID/name matching
        epro2_b64 = _pack_eprj3_to_epro2_b64(
            SAMPLES_DIR / "usb_hub_board",
            extra_pcb_specs=[("deadbeef00001111", "SubBoard_2")],
        )

        # 1) Upload before snapshot targeting SubBoard_2 by UUID
        c1, _, raw1 = _http_request(
            self.base_url,
            "/api/live/snapshot",
            method="POST",
            payload={
                "mode": "epro2",
                "project_name": "usb_hub_multi",
                "pcb_name": "SubBoard_2",
                "pcb_uuid": "deadbeef00001111",
                "canvas_origin": {"offsetX": 120.5, "offsetY": -45.0},
                "epro2_base64": epro2_b64,
            },
            headers=self._auth({"Origin": "https://pro.lceda.cn"}),
        )
        self.assertEqual(c1, 200, raw1.decode("utf-8", errors="replace"))
        snap1 = json.loads(raw1)
        self.assertTrue(snap1["ok"])
        self.assertEqual(snap1["mode"], "epro2")
        self.assertEqual(snap1["pcb_count"], 2)
        self.assertEqual(snap1["active_pcb_title"], "SubBoard_2")
        self.assertEqual(snap1["active_pcb_uuid"], "deadbeef00001111")
        self.assertTrue(snap1["has_schematic"])
        self.assertEqual(snap1["canvas_origin"], {"offsetX": 120.5, "offsetY": -45.0})
        self.assertGreater(snap1["stats"]["pads"], 200)

        # 2) Run audit & silkscreen against live snapshot (targets ONLY matched SubBoard_2!)
        c_au, _, raw_au = _http_request(
            self.base_url,
            "/api/run",
            method="POST",
            payload={"command": "audit", "project": snap1["project_ref"], "dry_run": True},
            headers=self._auth(),
        )
        self.assertEqual(c_au, 200)
        au = json.loads(raw_au)
        self.assertTrue(au["live_mode"])
        self.assertEqual(len(au["result"]["boards"]), 1)
        self.assertEqual(au["result"]["boards"][0]["pcb_title"], "SubBoard_2")

        # Even if client passes dry_run=False, live mode NEVER touches disk and emits canvas_ops
        c_sk, _, raw_sk = _http_request(
            self.base_url,
            "/api/run",
            method="POST",
            payload={"command": "silkscreen", "project": snap1["project_ref"], "dry_run": False},
            headers=self._auth(),
        )
        self.assertEqual(c_sk, 200)
        sk = json.loads(raw_sk)
        self.assertTrue(sk["live_mode"])
        self.assertTrue(sk["pending_live_apply"])
        self.assertFalse(sk["pending_write"])
        self.assertIsNone(sk["result"]["boards"][0]["writeback"])
        self.assertNotIn("writeback_warnings", sk["result"])
        ops = sk["result"]["boards"][0]["canvas_ops"]
        self.assertGreater(ops["total_ops"], 0)

        # 3) Simulate applying silkscreen canvas_ops onto a modified copy -> upload as AFTER snapshot
        after_dir = self.td_path / "usb_hub_after"
        shutil.copytree(SAMPLES_DIR / "usb_hub_board", after_dir)
        writer = Epcb2Writer(after_dir / "pcb" / "PCB1.epcb2")
        for ao in ops["modify_attributes"]:
            writer.update_record(
                "ATTR",
                ao["primitiveId"],
                {
                    "x": ao["x"],
                    "y": ao["y"],
                    "angle": ao["rotation"],
                    "fontSize": ao["fontSize"],
                    "strokeWidth": ao["lineWidth"],
                },
            )
        writer.commit(validate=False)
        after_b64 = _pack_eprj3_to_epro2_b64(after_dir, extra_pcb_specs=[("deadbeef00001111", "SubBoard_2")])
        c2, _, raw2 = _http_request(
            self.base_url,
            "/api/live/snapshot",
            method="POST",
            payload={
                "mode": "epro2",
                "project_name": "usb_hub_multi",
                "pcb_name": "SubBoard_2",
                "pcb_uuid": "deadbeef00001111",
                "epro2_base64": after_b64,
            },
            headers=self._auth(),
        )
        self.assertEqual(c2, 200)
        snap2 = json.loads(raw2)

        # 4) Generate live before/after redline comparison report
        c_rep, _, raw_rep = _http_request(
            self.base_url,
            "/api/run",
            method="POST",
            payload={
                "command": "report",
                "project": snap1["project_ref"],
                "options": {"compare_after": snap2["project_ref"]},
                "dry_run": True,
            },
            headers=self._auth(),
        )
        self.assertEqual(c_rep, 200)
        rep = json.loads(raw_rep)
        self.assertTrue(rep["result"]["compare_mode"])
        self.assertGreater(rep["result"]["before_metrics"]["silk_conflicts"], 0)
        self.assertEqual(rep["result"]["after_metrics"]["silk_conflicts"], 0)
        c_html, _, html_bytes = _http_request(self.base_url, rep["result"]["report_url"], headers=self._auth())
        self.assertEqual(c_html, 200)
        self.assertIn(b"<svg", html_bytes)

        # 5) List & cleanup live snapshots
        c_ls, _, raw_ls = _http_request(self.base_url, "/api/live/snapshots", headers=self._auth())
        self.assertEqual(c_ls, 200)
        self.assertEqual(len(json.loads(raw_ls)["snapshots"]), 2)

        c_cl, _, raw_cl = _http_request(
            self.base_url,
            "/api/live/cleanup",
            method="POST",
            payload={"snapshot_id": snap1["snapshot_id"]},
            headers=self._auth(),
        )
        self.assertEqual(c_cl, 200)
        self.assertEqual(json.loads(raw_cl)["removed"], 1)
        self.assertFalse((self.snap_dir / snap1["snapshot_id"]).exists())

    def test_document_source_fallback_with_footprints_and_component_pads_synthesis(self) -> None:
        orig_pcb_path = SAMPLES_DIR / "stm32f405_board" / "pcb" / "PCB1.epcb2"
        orig_pcb = load_pcb_file(orig_pcb_path)
        doc_src, fp_sources = _split_epcb2_into_doc_and_footprints(orig_pcb_path)
        self.assertGreater(len(fp_sources), 5)

        # Case A: Fallback with getDocumentSource + getDocumentFootprintSources
        c_a, _, raw_a = _http_request(
            self.base_url,
            "/api/live/snapshot",
            method="POST",
            payload={
                "mode": "document_source",
                "project_name": "cloud_readonly_board",
                "pcb_name": "PCB1",
                "document_source": doc_src,
                "footprint_sources": fp_sources,
                "fallback_reason": "无下载工程权限",
            },
            headers=self._auth(),
        )
        self.assertEqual(c_a, 200, raw_a.decode("utf-8", errors="replace"))
        snap_a = json.loads(raw_a)
        self.assertEqual(snap_a["mode"], "document_source")
        self.assertFalse(snap_a["has_schematic"])
        self.assertEqual(snap_a["stats"]["components"], len(orig_pcb.components))
        self.assertGreater(snap_a["stats"]["pads"], 200)
        self.assertTrue(any("降级" in w for w in snap_a["warnings"]))

        # Audit & M1 silkscreen & M2 chamfer all work cleanly on fallback snapshot
        c_au, _, raw_au = _http_request(
            self.base_url,
            "/api/run",
            method="POST",
            payload={"command": "audit", "project": snap_a["project_ref"], "dry_run": True},
            headers=self._auth(),
        )
        self.assertEqual(c_au, 200)
        au = json.loads(raw_au)
        self.assertGreater(au["result"]["boards"][0]["M1_silkscreen_audit"]["total_conflict_count"], 0)
        # No schematic in fallback: topology-only module stays UNCONFIRMED
        # (UNKNOWN) instead of a fabricated DCDC count.
        m5 = au["result"]["boards"][0]["M5_ground_system"]
        self.assertTrue(
            m5["power_module_count"] > 0
            or any(i.get("code") == "POWER_MODULE_UNCONFIRMED" for i in m5["issues"])
        )

        # Case B: Fallback when getDocumentFootprintSources returns [] but component_pads are captured
        comp_pads_payload = []
        for comp in orig_pcb.components.values():
            if not comp.pads:
                continue
            comp_pads_payload.append(
                {
                    "compId": comp.comp_id,
                    "designator": comp.designator,
                    "pads": [
                        {
                            "padId": p.pad_id,
                            "padNum": p.pad_num,
                            "net": p.net_name,
                            "layer": p.layer_id,
                            "x": p.x,
                            "y": p.y,
                            "rotation": p.angle,
                            "width": p.width,
                            "height": p.height,
                            "holeWidth": p.hole_width,
                            "holeHeight": p.hole_height,
                            "plated": p.plated,
                        }
                        for p in comp.pads
                    ],
                }
            )
        c_b, _, raw_b = _http_request(
            self.base_url,
            "/api/live/snapshot",
            method="POST",
            payload={
                "mode": "document_source",
                "project_name": "synth_pads_board",
                "pcb_name": "PCB1",
                "document_source": doc_src,
                "footprint_sources": [],
                "component_pads": comp_pads_payload,
            },
            headers=self._auth(),
        )
        self.assertEqual(c_b, 200, raw_b.decode("utf-8", errors="replace"))
        snap_b = json.loads(raw_b)
        orig_pad_total = sum(len(c.pads) for c in orig_pcb.components.values())
        self.assertEqual(snap_b["stats"]["pads"], orig_pad_total)

        # Verify world pad coordinates round-tripped accurately (including bottom-layer / rotated components)
        reloaded_b = load_eprj3_project(self.backend.live_snapshots.get(snap_b["snapshot_id"]).manifest_path).pcbs[0]  # type: ignore[union-attr]
        for cid, orig_c in orig_pcb.components.items():
            rec_c = reloaded_b.components[cid]
            self.assertEqual(len(rec_c.pads), len(orig_c.pads))
            orig_by_id = {p.pad_id: p for p in orig_c.pads}
            for rp in rec_c.pads:
                op = orig_by_id[rp.pad_id]
                self.assertLess(math.hypot(rp.x - op.x, rp.y - op.y), 0.05)
                self.assertEqual(rp.layer_id, op.layer_id)
                self.assertEqual(rp.net_name, op.net_name)

    def test_live_security_auth_origin_size_limit_zip_guard_and_shutdown_cleanup(self) -> None:
        # 1) Token & Origin enforcement on /api/live/*
        for method, path, body in (
            ("GET", "/api/live/snapshots", None),
            ("POST", "/api/live/snapshot", {"mode": "epro2", "epro2_base64": ""}),
            ("POST", "/api/live/cleanup", {}),
        ):
            c_no, _, _ = _http_request(self.base_url, path, method=method, payload=body)
            self.assertEqual(c_no, 401, f"{method} {path} must require token")
            c_bad, _, _ = _http_request(self.base_url, path, method=method, payload=body, headers={TOKEN_HEADER: "wrong"})
            self.assertEqual(c_bad, 401)
            c_org, _, _ = _http_request(
                self.base_url,
                path,
                method=method,
                payload=body,
                headers=self._auth({"Origin": "null"}),
            )
            self.assertEqual(c_org, 403, f"{method} {path} must reject Origin: null")

        # 2) Corrupt base64 / non-zip rejected with 400 and leaves zero temp subdirs
        before_dirs = list(self.snap_dir.iterdir()) if self.snap_dir.exists() else []
        c_inv, _, _ = _http_request(
            self.base_url,
            "/api/live/snapshot",
            method="POST",
            payload={"mode": "epro2", "epro2_base64": base64.b64encode(b"not-a-zip").decode("ascii")},
            headers=self._auth(),
        )
        self.assertEqual(c_inv, 400)
        after_dirs = list(self.snap_dir.iterdir()) if self.snap_dir.exists() else []
        self.assertEqual(len(after_dirs), len(before_dirs))

        # 3) Upload size limit enforced for both Content-Length and chunked POST -> 413
        tiny_snap_dir = self.td_path / "tiny_snaps"
        tiny_backend = BridgeBackend(
            samples_dirs=[SAMPLES_DIR],
            live_snapshot_dir=tiny_snap_dir,
            max_live_upload_bytes=512,
        )
        tiny_srv = create_server("127.0.0.1", 0, backend=tiny_backend, write_state=False)
        tiny_port = tiny_srv.server_address[1]
        tiny_tok = tiny_srv.session_token
        tiny_thread = threading.Thread(target=tiny_srv.serve_forever, daemon=True)
        tiny_thread.start()
        try:
            big_payload = {"mode": "epro2", "epro2_base64": "A" * 1024}
            c_big, _, _ = _http_request(
                f"http://127.0.0.1:{tiny_port}",
                "/api/live/snapshot",
                method="POST",
                payload=big_payload,
                headers={TOKEN_HEADER: tiny_tok},
            )
            self.assertEqual(c_big, 413)

            # Chunked POST exceeding limit also returns 413
            body_bytes = json.dumps(big_payload).encode("utf-8")
            chunked = f"{len(body_bytes):x}\r\n".encode("ascii") + body_bytes + b"\r\n0\r\n\r\n"
            conn = http.client.HTTPConnection("127.0.0.1", tiny_port, timeout=10)
            try:
                conn.putrequest("POST", "/api/live/snapshot")
                conn.putheader("Host", f"127.0.0.1:{tiny_port}")
                conn.putheader("Content-Type", "application/json")
                conn.putheader(TOKEN_HEADER, tiny_tok)
                conn.putheader("Transfer-Encoding", "chunked")
                conn.endheaders()
                conn.send(chunked)
                resp = conn.getresponse()
                resp.read()
            finally:
                conn.close()
            self.assertEqual(resp.status, 413)
        finally:
            tiny_srv.shutdown()
            tiny_srv.server_close()
            tiny_thread.join(timeout=5)

        # 4) Zip-bomb guard on uncompressed .epru size
        mgr = LiveSnapshotManager(base_dir=self.td_path / "bomb_snaps", max_epru_bytes=200)
        zbuf = io.BytesIO()
        with zipfile.ZipFile(zbuf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("big.epru", "A" * 2000)
        with self.assertRaises(ValueError):
            mgr.ingest_epro2(epro2_base64=base64.b64encode(zbuf.getvalue()).decode("ascii"))
        self.assertEqual(mgr.list_snapshots(), [])

        # 5) Server shutdown keeps live snapshot dirs for forensics /
        # reconciliation (R2-13); only explicit /api/live/cleanup removes them.
        clean_dir = self.td_path / "shutdown_snaps"
        clean_backend = BridgeBackend(samples_dirs=[SAMPLES_DIR], live_snapshot_dir=clean_dir)
        epro2_b64 = _pack_eprj3_to_epro2_b64(SAMPLES_DIR / "usb_hub_board")
        s_info = clean_backend.upload_live_snapshot({"mode": "epro2", "epro2_base64": epro2_b64})
        snap_folder = clean_dir / s_info["snapshot_id"]
        self.assertTrue(snap_folder.is_dir())
        clean_srv = create_server("127.0.0.1", 0, backend=clean_backend, write_state=False)
        clean_srv.server_close()
        self.assertTrue(snap_folder.is_dir())
        self.assertTrue((clean_dir / "live_state.json").is_file())
        removed = clean_backend.cleanup_live_snapshots(
            {"snapshot_id": s_info["snapshot_id"]}
        )
        self.assertEqual(removed["removed"], 1)
        self.assertFalse(snap_folder.exists())

    def test_extension_and_ui_live_canvas_static_contracts(self) -> None:
        index_js = (EXT_DIR / "dist" / "index.js").read_text(encoding="utf-8")
        app_js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
        renderers_js = (STATIC_DIR / "renderers.js").read_text(encoding="utf-8")

        required_eda_apis = (
            "sys_FileManager.getProjectFile",
            "sys_FileManager.getDocumentSource",
            "sys_FileManager.getDocumentFootprintSources",
            "dmt_Pcb.getCurrentPcbInfo",
            "dmt_SelectControl.getCurrentDocumentInfo",
            "pcb_Document.beginCommandGroup",
            "pcb_Document.commitCommandGroup",
            "pcb_Document.rollbackCommandGroup",
            "pcb_Document.getCanvasOrigin",
            "pcb_Document.convertDataOriginToCanvasOrigin",
            "pcb_Document.navigateToCoordinates",
            "pcb_PrimitiveAttribute.getAll",
            "pcb_PrimitiveAttribute.modify",
            "pcb_PrimitiveString.create",
            "pcb_PrimitiveLine.getAll",
            "pcb_PrimitiveLine.modify",
            "pcb_PrimitiveLine.create",
            "pcb_PrimitivePour.rebuildAllCopperRegions",
        )
        for token in required_eda_apis:
            self.assertIn(token, index_js, f"dist/index.js missing verified API: {token}")
            self.assertIn(token, app_js, f"app.js missing verified API: {token}")

        # MessageBus RPC bridge between iframe & dist/index.js
        self.assertIn("sys_MessageBus.rpcService", index_js)
        self.assertIn("sys_MessageBus.rpcCall", app_js)
        self.assertIn("/api/live/snapshot", app_js)
        self.assertIn("当前画布（实时直连）", app_js)

        # Distinct UI copy for Live Canvas Mode vs Disk Mode + Click-to-Jump + stale bridge upgrade guard
        self.assertIn("应用到当前画布（支持 Ctrl+Z 撤销）", renderers_js)
        self.assertIn("确认写回", renderers_js)
        self.assertIn("⌖ 定位", renderers_js)
        self.assertIn("compareLiveReport", renderers_js)
        self.assertIn("jumpToCoords", renderers_js)
        self.assertIn("switchToLiveCanvas", renderers_js)
        self.assertIn("liveDefaultApplied", app_js)
        self.assertIn("stale-bridge-banner", (STATIC_DIR / "index.html").read_text(encoding="utf-8"))
        self.assertIn("restartBridgeToLatest", app_js)
        self.assertIn("layoutpolish://restart?port=", index_js)

    def test_bridge_start_auto_restarts_stale_version_and_supports_restart_uri(self) -> None:
        from unittest import mock

        from layout_polish.server.lifecycle import parse_bridge_uri, start_bridge_background

        self.assertEqual(parse_bridge_uri("layoutpolish://restart?port=8765"), ("restart", 8765))
        stale_status = {
            "ok": True,
            "running": True,
            "url": "http://127.0.0.1:8765",
            "version": "0.8.0",
            "pid": 99999,
            "live_canvas_supported": False,
        }
        fresh_status = {
            "ok": True,
            "running": True,
            "url": "http://127.0.0.1:8765",
            "version": "0.9.0",
            "pid": 12345,
            "live_canvas_supported": True,
        }
        fake_proc = mock.MagicMock()
        fake_proc.poll.return_value = None
        fake_proc.pid = 12345
        with (
            # Hermetic on Windows too: without this, _is_windows() is
            # really True there and start_bridge_background takes the
            # real WMI spawn path instead of the mocked Popen.
            mock.patch(
                "layout_polish.server.lifecycle._is_windows", return_value=False
            ),
            mock.patch(
                "layout_polish.server.lifecycle.bridge_status",
                side_effect=[stale_status, fresh_status],
            ),
            mock.patch(
                "layout_polish.server.lifecycle.stop_bridge",
                return_value={"ok": True, "stopped": True, "running": False},
            ) as mock_stop,
            mock.patch("layout_polish.server.lifecycle.subprocess.Popen", return_value=fake_proc),
        ):
            res = start_bridge_background("127.0.0.1", 8765, timeout=2.0)
        mock_stop.assert_called_once()
        self.assertTrue(res["ok"])
        self.assertTrue(res["running"])
        self.assertFalse(res["already_running"])
        self.assertEqual(res["restarted_from_version"], "0.8.0")
        self.assertEqual(res["version"], "0.9.0")


if __name__ == "__main__":
    unittest.main()
