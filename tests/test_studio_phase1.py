"""Tests for LayoutPolish Studio Phase 1 MVP (geometry, workspace, launcher, and HTTP API)."""

from __future__ import annotations

import base64
import io
import json
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish import services  # noqa: E402
from layout_polish.optimizers.chamfer import chamfer_pcb  # noqa: E402
from layout_polish.optimizers.gnd_vias import place_gnd_vias  # noqa: E402
from layout_polish.optimizers.pin_labels import generate_pin_labels  # noqa: E402
from layout_polish.optimizers.silkscreen import optimize_silkscreen  # noqa: E402
from layout_polish.parser.eprj3_loader import load_eprj3_project  # noqa: E402
from layout_polish.report.svg_renderer import render_board_svg  # noqa: E402
from layout_polish.server.app import BridgeBackend, create_server  # noqa: E402
from layout_polish.server.lifecycle import TOKEN_HEADER  # noqa: E402
from layout_polish.studio.geometry import (  # noqa: E402
    STUDIO_GEOMETRY_SCHEMA,
    apply_canvas_ops_to_geometry,
    serialize_pcb_geometry,
)
from layout_polish.studio.launcher import StudioJsApi, find_studio_dist_dir, launch_studio  # noqa: E402
from layout_polish.studio.workspace import (  # noqa: E402
    StudioWorkspaceManager,
    default_samples_dirs,
    get_bundle_root,
)
from tests._test_helpers import has_live_lceda, slow_test  # noqa: E402

SAMPLES_DIR = ROOT / "samples"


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


def _pack_sample_epro2_b64(project_dir: Path) -> str:
    epru_lines: list[str] = []
    seen_libs: set[tuple[str, str]] = set()
    for epcb2 in sorted((project_dir / "pcb").glob("*.epcb2")):
        cur_type = ""
        cur_uuid = ""
        cur_lines: list[str] = []

        def _flush() -> None:
            if not cur_lines:
                return
            if cur_type in ("BLOB", "FONT", "SYMBOL", "FOOTPRINT", "DEVICE"):
                if (cur_type, cur_uuid) in seen_libs:
                    return
                seen_libs.add((cur_type, cur_uuid))
            epru_lines.extend(cur_lines)

        for raw in epcb2.read_text(encoding="utf-8", errors="replace").splitlines():
            if not raw.strip() or "||" not in raw:
                continue
            outer_s, inner_s = raw.split("||", 1)
            outer = json.loads(outer_s)
            if outer.get("type") == "DOCHEAD":
                _flush()
                inner = json.loads(inner_s.rstrip("|") or "{}")
                cur_type = str(inner.get("docType", ""))
                cur_uuid = str(inner.get("uuid", ""))
                cur_lines = [raw]
            else:
                cur_lines.append(raw)
        _flush()

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("project.epru", "\n".join(epru_lines) + "\n")
    return base64.b64encode(buf.getvalue()).decode("ascii")


class TestStudioGeometrySerialization(unittest.TestCase):
    def test_serialize_three_real_boards_and_apply_canvas_ops(self) -> None:
        for board_name in ("stm32f405_board", "current_0_20ma_board", "usb_hub_board"):
            proj = load_eprj3_project(SAMPLES_DIR / board_name)
            pcb = proj.pcbs[0]
            snap = services._audit_single_snapshot(pcb, proj.schematic)
            geom = serialize_pcb_geometry(
                pcb,
                silk_audit=snap.silk,
                angles=snap.angles,
                decouple_audit=snap.decouple,
                diff_audit=snap.diff_audit,
                ground_audit=snap.ground,
            )
            self.assertEqual(geom["schema_version"], STUDIO_GEOMETRY_SCHEMA)
            self.assertGreater(len(geom["outlines"]), 0)
            self.assertGreater(len(geom["tracks"]), 50)
            self.assertGreater(len(geom["pads"]), 20)
            self.assertGreater(len(geom["silkscreen"]["designators"]), 10)
            self.assertEqual(len(geom["bounds"]["svg_viewbox"]), 4)
            self.assertGreater(len(geom["overlays"]), 0)

            # Pads must come from placed components only (world coords), never from raw FOOTPRINT
            # library documents, and every serialized id must be unique so React list keys are stable.
            self.assertEqual(len(geom["pads"]), sum(len(c.pads) for c in pcb.components.values()))
            pad_ids = [p["id"] for p in geom["pads"]]
            self.assertEqual(len(pad_ids), len(set(pad_ids)))

            outline_xs = [pt[0] for poly in geom["outlines"] for pt in poly]
            outline_ys = [pt[1] for poly in geom["outlines"] for pt in poly]
            tol = 1.0
            for pad in geom["pads"]:
                self.assertGreaterEqual(pad["x"], min(outline_xs) - tol, f"{board_name} {pad['id']} x")
                self.assertLessEqual(pad["x"], max(outline_xs) + tol, f"{board_name} {pad['id']} x")
                self.assertGreaterEqual(pad["y"], min(outline_ys) - tol, f"{board_name} {pad['id']} y")
                self.assertLessEqual(pad["y"], max(outline_ys) + tol, f"{board_name} {pad['id']} y")

            # POURED thermal-relief spokes must be parsed, deduplicated, and inside board bounds.
            spokes = geom.get("pour_spokes", [])
            self.assertGreater(len(spokes), 50, f"{board_name} expected thermal-relief spokes")
            raw_spoke_total = sum(len(p.thermal_spokes) for p in pcb.pours)
            self.assertLessEqual(len(spokes), raw_spoke_total)
            for sp in spokes:
                self.assertGreaterEqual(len(sp["points"]), 2)
                self.assertGreater(sp["w"], 0.0)
                for sx, sy in sp["points"]:
                    self.assertGreaterEqual(sx, min(outline_xs) - 5.0)
                    self.assertLessEqual(sx, max(outline_xs) + 5.0)
                    self.assertGreaterEqual(sy, min(outline_ys) - 5.0)
                    self.assertLessEqual(sy, max(outline_ys) + 5.0)

        # Verify SVG diagnostic renderer also emits thermal-relief spokes.
        cur_proj = load_eprj3_project(SAMPLES_DIR / "current_0_20ma_board")
        cur_svg = render_board_svg(cur_proj.pcbs[0])
        self.assertIn('data-primitive="pour-spoke"', cur_svg)

        # Verify apply_canvas_ops_to_geometry for M1 silkscreen, M1 pin-labels, and M2 chamfer
        stm_proj = load_eprj3_project(SAMPLES_DIR / "stm32f405_board")
        stm_pcb = stm_proj.pcbs[0]
        stm_snap = services._audit_single_snapshot(stm_pcb, stm_proj.schematic)
        stm_geom = serialize_pcb_geometry(
            stm_pcb,
            silk_audit=stm_snap.silk,
            angles=stm_snap.angles,
            decouple_audit=stm_snap.decouple,
            diff_audit=stm_snap.diff_audit,
            ground_audit=stm_snap.ground,
        )

        silk_res = optimize_silkscreen(stm_pcb, dry_run=True).to_dict()
        after_silk, diff_silk = apply_canvas_ops_to_geometry(stm_geom, silk_res["canvas_ops"])
        self.assertEqual(
            diff_silk["summary"]["moved_count"],
            len(silk_res["canvas_ops"]["modify_attributes"]),
        )
        self.assertGreater(diff_silk["summary"]["moved_count"], 0)
        self.assertEqual(len(after_silk["pads"]), len(stm_geom["pads"]))

        pin_res = generate_pin_labels(stm_pcb, stm_proj.schematic, dry_run=True).to_dict()
        after_pin, diff_pin = apply_canvas_ops_to_geometry(stm_geom, pin_res["canvas_ops"])
        self.assertGreater(diff_pin["summary"]["added_strings_count"], 0)
        self.assertGreater(
            len(after_pin["silkscreen"]["strings"]),
            len(stm_geom["silkscreen"]["strings"]),
        )

        usb_proj = load_eprj3_project(SAMPLES_DIR / "usb_hub_board")
        usb_pcb = usb_proj.pcbs[0]
        usb_geom = serialize_pcb_geometry(usb_pcb)
        chamfer_res = chamfer_pcb(usb_pcb, dry_run=True).to_dict()
        after_ch, diff_ch = apply_canvas_ops_to_geometry(usb_geom, chamfer_res["canvas_ops"])
        self.assertEqual(
            diff_ch["summary"]["added_tracks_count"],
            len(chamfer_res["canvas_ops"]["create_lines"]),
        )
        self.assertGreater(diff_ch["summary"]["added_tracks_count"], 0)
        self.assertGreater(len(after_ch["tracks"]), len(usb_geom["tracks"]))


class TestStudioWorkspaceManager(unittest.TestCase):
    def test_import_epro2_security_and_snapshots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ws = StudioWorkspaceManager(workspace_dir=tmp_path / "studio_ws")

            # 1. Invalid base64 / non-zip / zip-bomb / size limit
            with self.assertRaises(ValueError):
                ws.import_epro2_base64("bad.epro2", "not-valid-base64!!!")

            raw_text_b64 = base64.b64encode(b"plain text not zip").decode("ascii")
            with self.assertRaises(ValueError):
                ws.import_epro2_base64("bad.epro2", raw_text_b64)

            # Zip without .epru
            no_epru_buf = io.BytesIO()
            with zipfile.ZipFile(no_epru_buf, "w") as zf:
                zf.writestr("readme.txt", "hello")
            with self.assertRaises(ValueError):
                ws.import_epro2_base64(
                    "no_epru.epro2",
                    base64.b64encode(no_epru_buf.getvalue()).decode("ascii"),
                )

            # Zip-bomb size guard
            bomb_buf = io.BytesIO()
            with zipfile.ZipFile(bomb_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("huge.epru", "A" * 20000)
            with self.assertRaises(ValueError):
                ws.import_epro2_base64(
                    "bomb.epro2",
                    base64.b64encode(bomb_buf.getvalue()).decode("ascii"),
                    max_uncompressed_bytes=4096,
                )

            # 2. Valid .epro2 import
            b64 = _pack_sample_epro2_b64(SAMPLES_DIR / "usb_hub_board")
            imported = ws.import_epro2_base64("usb_demo.epro2", b64, sanitize=True)
            manifest_path = Path(imported["project"]["manifest"])
            self.assertTrue(manifest_path.is_file())
            self.assertTrue(Path(imported["project"]["path"]).is_dir())
            self.assertEqual(imported["unpack"]["pcb_count"], 1)

            # 3. Snapshot listing and path traversal rejection
            backup_dir = manifest_path.parent / ".layout_polish_backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            orig_epcb2 = next((manifest_path.parent / "pcb").glob("*.epcb2"))
            bak_path = backup_dir / f"{orig_epcb2.stem}_20261206_210000_000001.epcb2.bak"
            shutil.copy2(orig_epcb2, bak_path)

            snaps = ws.list_snapshots(manifest_path)
            self.assertEqual(len(snaps), 1)
            self.assertEqual(snaps[0]["id"], bak_path.name)
            resolved_snap = ws.resolve_snapshot(manifest_path, bak_path.name)
            self.assertEqual(resolved_snap, bak_path.resolve())

            with self.assertRaises(FileNotFoundError):
                ws.resolve_snapshot(manifest_path, "../../etc/passwd")


@slow_test
class TestStudioHttpAndLauncher(unittest.TestCase):
    def test_studio_http_endpoints_auth_preview_and_spa(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ws_dir = tmp_path / "studio_ws"
            board_copy = tmp_path / "stm32_copy"
            shutil.copytree(SAMPLES_DIR / "stm32f405_board", board_copy)

            backend = BridgeBackend(
                samples_dirs=[tmp_path],
                report_dir=tmp_path / "reports",
                studio_workspace_dir=ws_dir,
            )
            httpd = create_server(
                "127.0.0.1",
                0,
                backend=backend,
                session_token="studio-test-token",
                state_dir=tmp_path / "state",
            )
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{port}"
            try:
                # 1. Health includes studio_supported
                st, _h, body = _http_request(base, "/api/health")
                self.assertEqual(st, 200)
                health = json.loads(body.decode("utf-8"))
                self.assertTrue(health["studio_supported"])

                # 2. If built dist exists, /studio serves the SPA without
                #    embedding the session token in the HTML.
                if find_studio_dist_dir() is not None:
                    st, _h, html_bytes = _http_request(base, "/studio")
                    self.assertEqual(st, 200)
                    html_text = html_bytes.decode("utf-8")
                    self.assertNotIn("studio-test-token", html_text)
                    self.assertNotIn("__LP_SESSION_TOKEN__", html_text)

                # 3. Unauthenticated studio API returns 401
                st, _h, _ = _http_request(base, f"/api/studio/geometry?project={board_copy}")
                self.assertEqual(st, 401)
                st, _h, _ = _http_request(base, f"/api/studio/snapshots?project={board_copy}")
                self.assertEqual(st, 401)

                hdr = {TOKEN_HEADER: "studio-test-token"}

                # 4. Authenticated geometry & snapshots fetch
                st, _h, body = _http_request(
                    base,
                    f"/api/studio/geometry?project={urllib.request.quote(str(board_copy))}",
                    headers=hdr,
                )
                self.assertEqual(st, 200)
                geom_res = json.loads(body.decode("utf-8"))
                self.assertTrue(geom_res["ok"])
                self.assertGreater(geom_res["audit"]["M1_silkscreen_audit"]["total_conflict_count"], 0)
                recs = geom_res["audit"].get("recommendations") or []
                self.assertGreater(len(recs), 0)
                first_rec = recs[0]
                self.assertIsInstance(first_rec.get("title"), str)
                self.assertIsInstance(first_rec.get("reason"), str)
                self.assertIsInstance(first_rec.get("action"), dict)
                self.assertIn("kind", first_rec["action"])

                st, _h, body = _http_request(
                    base,
                    f"/api/studio/snapshots?project={urllib.request.quote(str(board_copy))}",
                    headers=hdr,
                )
                self.assertEqual(st, 200)
                self.assertTrue(json.loads(body.decode("utf-8"))["ok"])

                # 5. Preview does not mutate disk
                pcb_file = next((board_copy / "pcb").glob("*.epcb2"))
                before_bytes = pcb_file.read_bytes()
                st, _h, body = _http_request(
                    base,
                    "/api/studio/preview",
                    method="POST",
                    headers=hdr,
                    payload={
                        "project": str(board_copy),
                        "command": "silkscreen",
                        "options": {"pad_margin_mil": 2.0},
                    },
                )
                self.assertEqual(st, 200)
                prev_res = json.loads(body.decode("utf-8"))
                self.assertTrue(prev_res["ok"])
                self.assertGreater(prev_res["diff_meta"]["summary"]["moved_count"], 0)
                self.assertEqual(prev_res["summary"]["after_conflicts"], 0)
                self.assertEqual(pcb_file.read_bytes(), before_bytes)

                # 6. Import .epro2 over HTTP & verify discovery in /api/projects
                b64 = _pack_sample_epro2_b64(SAMPLES_DIR / "usb_hub_board")
                st, _h, body = _http_request(
                    base,
                    "/api/studio/import-epro2",
                    method="POST",
                    headers=hdr,
                    payload={"filename": "usb.epro2", "content_base64": b64, "sanitize": True},
                )
                self.assertEqual(st, 200)
                imp_res = json.loads(body.decode("utf-8"))
                self.assertTrue(imp_res["ok"])
                self.assertTrue(Path(imp_res["project"]["manifest"]).is_file())
                self.assertTrue(Path(imp_res["project"]["path"]).is_dir())

                st, _h, body = _http_request(base, "/api/projects", headers=hdr)
                self.assertEqual(st, 200)
                proj_paths = {p["path"] for p in json.loads(body.decode("utf-8"))["projects"]}
                self.assertIn(imp_res["project"]["path"], proj_paths)
            finally:
                httpd.shutdown()
                httpd.server_close()
                t.join(timeout=2)

    def test_launcher_with_mocked_pywebview(self) -> None:
        fake_webview = mock.MagicMock()
        with tempfile.TemporaryDirectory() as tmp:
            fake_dist = Path(tmp)
            (fake_dist / "index.html").write_text("<html><head></head><body>ok</body></html>", encoding="utf-8")
            with (
                mock.patch("layout_polish.studio.launcher.find_studio_dist_dir", return_value=fake_dist),
                mock.patch.dict(sys.modules, {"webview": fake_webview}),
            ):
                res = launch_studio(host="127.0.0.1", port=0, use_browser=False)
                self.assertTrue(res["ok"])
                self.assertEqual(res["mode"], "pywebview")
                fake_webview.create_window.assert_called_once()
                fake_webview.start.assert_called_once()

    def test_busy_port_fallback_and_js_api_dialogs(self) -> None:
        import socket

        fake_webview = mock.MagicMock()
        fake_webview.FileDialog.FOLDER = 20
        fake_webview.FileDialog.OPEN = 10
        api = StudioJsApi(fake_webview)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sample_epro2 = tmp_path / "demo.epro2"
            sample_epro2.write_bytes(b"PK\x03\x04demo")

            fake_win = mock.MagicMock()
            fake_win.create_file_dialog.side_effect = [[str(tmp_path)], [str(sample_epro2)]]
            api.bind_window(fake_win)

            folder_res = api.pick_project_folder()
            self.assertTrue(folder_res["ok"])
            self.assertEqual(folder_res["path"], str(tmp_path))

            file_res = api.pick_epro2_file()
            self.assertTrue(file_res["ok"])
            self.assertEqual(file_res["filename"], "demo.epro2")
            self.assertEqual(base64.b64decode(file_res["content_base64"]), b"PK\x03\x04demo")

            fake_dist = tmp_path / "dist"
            fake_dist.mkdir()
            (fake_dist / "index.html").write_text("<html><head></head><body>ok</body></html>", encoding="utf-8")

            # Occupy an ephemeral port to verify launch_studio automatically falls back to port=0
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            sock.listen(1)
            busy_port = sock.getsockname()[1]
            try:
                with (
                    mock.patch("layout_polish.studio.launcher.find_studio_dist_dir", return_value=fake_dist),
                    mock.patch.dict(sys.modules, {"webview": fake_webview}),
                ):
                    res = launch_studio(host="127.0.0.1", port=busy_port, use_browser=False)
                    self.assertTrue(res["ok"])
                    self.assertNotEqual(res["port"], busy_port)
            finally:
                sock.close()

    def test_pywebview_runtime_error_falls_back_to_browser_app_mode(self) -> None:
        failing_webview = mock.MagicMock()
        failing_webview.start.side_effect = RuntimeError(
            "Failed to resolve Python.Runtime.Loader.Initialize"
        )
        with tempfile.TemporaryDirectory() as tmp:
            fake_dist = Path(tmp)
            (fake_dist / "index.html").write_text("<html><head></head><body>ok</body></html>", encoding="utf-8")
            with (
                mock.patch("layout_polish.studio.launcher.find_studio_dist_dir", return_value=fake_dist),
                mock.patch.dict(sys.modules, {"webview": failing_webview}),
                mock.patch(
                    "layout_polish.studio.launcher._open_standalone_browser_window",
                    return_value=None,
                ) as mock_open_win,
                mock.patch("layout_polish.studio.launcher._wait_for_browser_session") as mock_wait,
            ):
                res = launch_studio(host="127.0.0.1", port=0, use_browser=False)
                self.assertTrue(res["ok"])
                self.assertEqual(res["mode"], "browser")
                mock_open_win.assert_called_once()
                self.assertIn("/studio", mock_open_win.call_args.args[0])
                mock_wait.assert_called_once()

    def test_bundle_root_and_png_to_ico_builder(self) -> None:
        import inspect

        sys.path.insert(0, str(ROOT / "scripts"))
        try:
            from build_studio_exe import (  # type: ignore[import-not-found]
                DOTNET_APP_CONFIG_XML,
                _build_arg_parser,
                build_studio_exe,
                png_to_ico,
            )
        finally:
            sys.path.pop(0)

        self.assertIn('<loadFromRemoteSources enabled="true"/>', DOTNET_APP_CONFIG_XML)

        sig = inspect.signature(build_studio_exe)
        self.assertTrue(sig.parameters["onedir"].default)
        parser = _build_arg_parser()
        default_args = parser.parse_args([])
        self.assertTrue(default_args.onedir)
        onefile_args = parser.parse_args(["--onefile", "--dist-dir", str(ROOT / "dist"), "--zip"])
        self.assertFalse(onefile_args.onedir)
        self.assertTrue(onefile_args.zip)
        self.assertEqual(onefile_args.dist_dir, ROOT / "dist")

        self.assertTrue(any(d.name == "samples" for d in default_samples_dirs()))
        with mock.patch.object(sys, "frozen", True, create=True), mock.patch.object(
            sys, "_MEIPASS", str(ROOT), create=True
        ):
            self.assertEqual(get_bundle_root(), ROOT.resolve())

        logo_png = ROOT / "extensions" / "layout-polish-eext" / "images" / "logo.png"
        with tempfile.TemporaryDirectory() as tmp:
            ico_out = png_to_ico(logo_png, Path(tmp) / "studio.ico")
            raw = ico_out.read_bytes()
            self.assertEqual(raw[:6], b"\x00\x00\x01\x00\x01\x00")
            self.assertIn(b"\x89PNG\r\n\x1a\n", raw[22:32])

    def test_gnd_vias_optimizer_and_chat_studio_preview_apply(self) -> None:
        # 1. Dry-run across all 3 real boards reduces M3 far-via issues to 0
        for board_name in ("stm32f405_board", "current_0_20ma_board", "usb_hub_board"):
            proj = load_eprj3_project(SAMPLES_DIR / board_name)
            rep = place_gnd_vias(proj.pcbs[0], schematic=proj.schematic, dry_run=True)
            self.assertGreater(rep.before_far_vias, 0, board_name)
            self.assertEqual(rep.after_far_vias, 0, board_name)
            self.assertGreater(len(rep.placed), 0, board_name)
            ops = rep.canvas_ops
            self.assertEqual(ops.get("command"), "gnd-vias")
            self.assertEqual(len(ops.get("create_vias") or []), len(rep.placed))
            self.assertEqual(len(ops.get("create_lines") or []), len(rep.placed))

        # 2. End-to-end Studio HTTP: /api/chat (with studio_preview) -> /api/studio/apply (format validate)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            board_copy = tmp_path / "stm32_copy"
            shutil.copytree(SAMPLES_DIR / "stm32f405_board", board_copy)

            backend = BridgeBackend(
                report_dir=tmp_path / "reports",
                studio_workspace_dir=tmp_path / "studio_ws",
            )
            token = "studio-gnd-vias-token"
            server = create_server(
                "127.0.0.1",
                0,
                backend=backend,
                session_token=token,
                state_dir=tmp_path / "state",
            )
            base_url = f"http://127.0.0.1:{server.server_address[1]}"
            headers = {TOKEN_HEADER: token}
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                # Natural language chat triggers dry-run preview with live canvas diff
                status, _, body = _http_request(
                    base_url,
                    "/api/chat",
                    method="POST",
                    payload={
                        "project": str(board_copy),
                        "message": "帮我给电容补打地过孔",
                        "model": "rules",
                        "include_studio_preview": True,
                        "pcb_index": 0,
                    },
                    headers=headers,
                )
                self.assertEqual(status, 200)
                chat_data = json.loads(body.decode("utf-8"))
                self.assertEqual(chat_data["command"], "gnd-vias")
                self.assertTrue(chat_data["pending_write"])
                sp = chat_data.get("studio_preview") or {}
                self.assertTrue(sp.get("has_changes"))
                self.assertGreater(sp["diff_meta"]["summary"]["added_vias_count"], 0)
                self.assertEqual(
                    sp["after_geometry"]["stats"]["vias"],
                    sp["before_geometry"]["stats"]["vias"] + sp["diff_meta"]["summary"]["added_vias_count"],
                )

                # P0-1: Studio apply without a preview execution token is
                # refused with zero writes; the authorized flow is
                # /api/studio/preview (issues token) -> apply with token,
                # exactly what the Studio frontend does.
                apply_opts = {} if has_live_lceda() else {"validate": False}
                pcb_bytes_before = (board_copy / "pcb" / "PCB1.epcb2").read_bytes()
                status_n, _, body_n = _http_request(
                    base_url,
                    "/api/studio/apply",
                    method="POST",
                    payload={
                        "project": str(board_copy),
                        "command": "gnd-vias",
                        "options": apply_opts,
                        "model": "rules",
                        "pcb_index": 0,
                    },
                    headers=headers,
                )
                self.assertEqual(status_n, 200)
                refused = json.loads(body_n.decode("utf-8"))
                self.assertFalse(refused["ok"])
                self.assertEqual(refused["error_code"], "AUTHORIZATION_TOKEN_MISSING")
                self.assertEqual((board_copy / "pcb" / "PCB1.epcb2").read_bytes(), pcb_bytes_before)

                status_p, _, body_p = _http_request(
                    base_url,
                    "/api/studio/preview",
                    method="POST",
                    payload={
                        "project": str(board_copy),
                        "command": "gnd-vias",
                        "options": apply_opts,
                        "model": "rules",
                        "pcb_index": 0,
                    },
                    headers=headers,
                )
                self.assertEqual(status_p, 200)
                preview_data = json.loads(body_p.decode("utf-8"))
                self.assertTrue(preview_data["ok"])
                self.assertEqual((board_copy / "pcb" / "PCB1.epcb2").read_bytes(), pcb_bytes_before)

                # Confirm apply writes VIA + fanout LINE safely with lceda-pro format validate (when available)
                status_a, _, body_a = _http_request(
                    base_url,
                    "/api/studio/apply",
                    method="POST",
                    payload={
                        "project": str(board_copy),
                        "command": "gnd-vias",
                        "options": apply_opts,
                        "model": "rules",
                        "pcb_index": 0,
                        "execution_token": preview_data["execution_token"],
                    },
                    headers=headers,
                )
                self.assertEqual(status_a, 200)
                apply_data = json.loads(body_a.decode("utf-8"))
                self.assertTrue(apply_data["ok"])
                self.assertGreaterEqual(len(apply_data["snapshots"]), 1)
                self.assertEqual(
                    apply_data["audit"]["M3_decoupling_audit"]["counts_by_type"].get("GND_VIA_TOO_FAR", 0),
                    0,
                )
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
