"""End-to-end tests for the sidebar bridge server, intent routing, and JLCEDA `.eext` packaging."""

from __future__ import annotations

import hashlib
import io
import json
import re
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from layout_polish.agent.intent import parse_slash_command, route_by_rules, route_with_llm
from layout_polish.agent.llm_client import ModelEndpoint
from layout_polish.bridge.lceda_cli import LcedaCli
from layout_polish.cli import main as cli_main
from layout_polish.optimizers.silkscreen import audit_silkscreen
from layout_polish.parser.eprj3_loader import load_eprj3_project
from layout_polish.server.app import SidebarBackend, create_server
from layout_polish.server.autostart import (
    autostart_status,
    install_autostart,
    render_vbs_launcher,
    uninstall_autostart,
)
from layout_polish.server.desktop_dock import (
    adjust_rect_for_dwm_frame,
    compute_split_rects,
    install_dock_shortcut,
)
from layout_polish.server.extension_pack import build_extension

REPO_ROOT = Path(__file__).resolve().parents[1]
SAMPLES_DIR = REPO_ROOT / "samples"


def _has_live_eda() -> bool:
    try:
        return bool(LcedaCli().doctor().ok)
    except Exception:
        return False


LIVE_EDA = _has_live_eda()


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


class TestIntentRouting(unittest.TestCase):
    def test_slash_parsing_and_flags(self) -> None:
        it = parse_slash_command("/audit @stm32f405_board --max-skew-mm 1.5 --max-decouple-mm 4.0 --board-margin-mil 10")
        self.assertEqual(it.command, "audit")
        self.assertEqual(it.project_hint, "stm32f405_board")
        self.assertEqual(it.options, {"max_skew_mm": 1.5, "max_decouple_mm": 4.0, "board_margin_mil": 10.0})
        self.assertEqual(it.errors, [])

        it2 = parse_slash_command("/silkscreen --repack-all --seed 7")
        self.assertEqual(it2.command, "silkscreen")
        self.assertEqual(it2.options, {"repack_all": True, "seed": 7})

        it3 = parse_slash_command("/chamfer --right-angle-only")
        self.assertEqual(it3.command, "chamfer")
        self.assertEqual(it3.options, {"include_acute": False})

        # Chinese slash command aliases map to the exact same internal commands
        it_cn1 = parse_slash_command("/一键体检 @stm32f405_board")
        self.assertEqual(it_cn1.command, "audit")
        self.assertEqual(it_cn1.project_hint, "stm32f405_board")
        self.assertEqual(parse_slash_command("/丝印重排").command, "silkscreen")
        self.assertEqual(parse_slash_command("/45°倒角").command, "chamfer")
        self.assertEqual(parse_slash_command("/格式校验").command, "validate")
        self.assertEqual(parse_slash_command("/连接诊断").command, "doctor")
        self.assertEqual(parse_slash_command("/帮助").command, "help")

        bad = parse_slash_command("/unknown_cmd")
        self.assertIsNone(bad.command)
        self.assertTrue(bad.errors)

        bad_num = parse_slash_command("/audit --max-skew-mm abc")
        self.assertEqual(bad_num.command, "audit")
        self.assertTrue(bad_num.errors)

    def test_rule_based_nl_routing(self) -> None:
        self.assertEqual(route_by_rules("帮我体检一下 @usb_hub_board 的去耦和差分线").command, "audit")
        self.assertEqual(route_by_rules("帮我体检一下 @usb_hub_board 的去耦和差分线").project_hint, "usb_hub_board")
        self.assertEqual(route_by_rules("自动重排所有丝印位号").command, "silkscreen")
        self.assertEqual(route_by_rules("把超出板框的丝印处理一下").command, "silkscreen")
        self.assertEqual(route_by_rules("检查丝印有没有超出板框").command, "audit")
        self.assertEqual(route_by_rules("把直角走线做 45 度倒角修复").command, "chamfer")
        self.assertEqual(route_by_rules("校验一下工程格式是否完整").command, "validate")
        self.assertEqual(route_by_rules("看看嘉立创客户端连上了没").command, "doctor")
        self.assertIsNone(route_by_rules("今天天气怎么样").command)

    def test_llm_routing_mocked(self) -> None:
        ep = ModelEndpoint("Mock", "mock-1", "http://127.0.0.1:1/v1", "MOCK_KEY")
        fake = {
            "vendor": "Mock",
            "model": "mock-1",
            "content": '{"command": "silkscreen", "options": {"--repack-all": true}, "reply": "准备重排丝印"}',
        }
        with mock.patch("layout_polish.agent.intent.call_chat_completion", return_value=fake):
            it = route_with_llm("把 @stm32f405_board 全部丝印重新排一下", ep)
        self.assertEqual(it.command, "silkscreen")
        self.assertEqual(it.source, "llm")
        self.assertEqual(it.project_hint, "stm32f405_board")
        self.assertEqual(it.options, {"repack_all": True})


class TestSidebarBridgeServer(unittest.TestCase):
    def setUp(self) -> None:
        self._env_td = tempfile.TemporaryDirectory()
        self.env_file = Path(self._env_td.name) / ".env"
        self.backend = SidebarBackend(samples_dirs=[SAMPLES_DIR], env_path=self.env_file)
        self.httpd = create_server("127.0.0.1", 0, backend=self.backend)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self._env_td.cleanup()

    def test_static_assets_and_traversal_guard(self) -> None:
        code, _, body = _http_request(self.base_url, "/")
        self.assertEqual(code, 200)
        self.assertIn(b"LayoutPolish", body)

        for asset in ("/static/style.css", "/static/renderers.js", "/static/app.js"):
            c, _, b = _http_request(self.base_url, asset)
            self.assertEqual(c, 200, asset)
            self.assertGreater(len(b), 100)
            if asset == "/static/renderers.js":
                txt = b.decode("utf-8")
                self.assertIn("出板框", txt)
                self.assertIn("[丝印出板框]", txt)
            if asset == "/static/app.js":
                self.assertIn("board_margin_mil", b.decode("utf-8"))

        code_trav, _, _ = _http_request(self.base_url, "/static/../../pyproject.toml")
        self.assertEqual(code_trav, 404)

    def test_security_host_and_cors_guards(self) -> None:
        # Allowed JLCEDA origin
        code, hdrs, _ = _http_request(
            self.base_url,
            "/api/health",
            headers={"Origin": "https://pro.lceda.cn"},
        )
        self.assertEqual(code, 200)
        lower_hdrs = {k.lower(): v for k, v in hdrs.items()}
        self.assertEqual(lower_hdrs.get("access-control-allow-origin"), "https://pro.lceda.cn")

        # Preflight OPTIONS for JLCEDA origin
        code_opt, _, _ = _http_request(
            self.base_url,
            "/api/chat",
            method="OPTIONS",
            headers={"Origin": "https://pro.lceda.cn"},
        )
        self.assertEqual(code_opt, 204)

        # Untrusted web origin rejected
        code_evil, _, _ = _http_request(
            self.base_url,
            "/api/health",
            headers={"Origin": "https://evil.example.com"},
        )
        self.assertEqual(code_evil, 403)

        # DNS rebinding Host rejected
        code_host, _, _ = _http_request(
            self.base_url,
            "/api/health",
            headers={"Host": "evil.example.com:8765"},
        )
        self.assertEqual(code_host, 403)

    def test_metadata_endpoints_and_audit_via_chat(self) -> None:
        code, _, raw = _http_request(self.base_url, "/api/commands")
        self.assertEqual(code, 200)
        cmds = {c["name"] for c in json.loads(raw)["commands"]}
        self.assertTrue({"audit", "silkscreen", "chamfer", "validate", "doctor", "projects", "help"}.issubset(cmds))

        code, _, raw = _http_request(self.base_url, "/api/models")
        self.assertEqual(code, 200)
        models = json.loads(raw)["models"]
        self.assertEqual(models[0]["id"], "rules")
        self.assertTrue(models[0]["configured"])

        code, _, raw = _http_request(self.base_url, "/api/projects")
        self.assertEqual(code, 200)
        names = {p["name"] for p in json.loads(raw)["projects"]}
        self.assertTrue({"stm32f405_board", "current_0_20ma_board", "usb_hub_board"}.issubset(names))

        # Run real 4+1 audit via /api/chat
        code, _, raw = _http_request(
            self.base_url,
            "/api/chat",
            method="POST",
            payload={"message": "/audit @stm32f405_board", "model": "rules", "yolo": False},
        )
        self.assertEqual(code, 200)
        data = json.loads(raw)
        self.assertTrue(data["ok"])
        self.assertEqual(data["command"], "audit")
        self.assertFalse(data["pending_write"])
        self.assertIn("出板框", data["reply"])
        board = data["result"]["boards"][0]
        self.assertGreater(board["M1_silkscreen_audit"]["out_of_board_count"], 0)
        self.assertEqual(board["M2_right_acute_angles"]["total"], 7)
        self.assertEqual(board["M2_right_acute_angles"]["right_angle_count"], 0)
        self.assertEqual(board["M2_right_acute_angles"]["chamferable_count"], 0)
        self.assertEqual(board["M2_right_acute_angles"]["branch_acute_count"], 7)
        # Smart next-step recommendations map M2 branch-only acutes to manual advice (not empty auto-chamfer)
        rec_ids = [r["id"] for r in board.get("recommendations", [])]
        self.assertIn("advise_m2_angles", rec_ids)
        self.assertNotIn("fix_m2_chamfer", rec_ids)
        self.assertIn("advise_m3_decoupling", rec_ids)

        # On usb_hub_board (which has a real free 90° bend), recommender emits auto fix_m2_chamfer
        c_uh, _, raw_uh = _http_request(
            self.base_url,
            "/api/chat",
            method="POST",
            payload={"message": "/audit @usb_hub_board", "model": "rules", "yolo": False},
        )
        self.assertEqual(c_uh, 200)
        uh_board = json.loads(raw_uh)["result"]["boards"][0]
        self.assertEqual(uh_board["M2_right_acute_angles"]["right_angle_count"], 1)
        self.assertEqual(uh_board["M2_right_acute_angles"]["chamferable_count"], 1)
        uh_recs = {r["id"]: r for r in uh_board.get("recommendations", [])}
        self.assertIn("fix_m2_chamfer", uh_recs)
        self.assertEqual(uh_recs["fix_m2_chamfer"]["action"]["options"], {"include_acute": False})

        # Targeted /api/advise endpoint for M2 branch acutes (deterministic offline mode)
        c_m2, _, raw_m2 = _http_request(
            self.base_url,
            "/api/advise",
            method="POST",
            payload={"project": "stm32f405_board", "focus": "M2", "model": "rules"},
        )
        self.assertEqual(c_m2, 200)
        adv_m2 = json.loads(raw_m2)
        self.assertTrue(adv_m2["ok"])
        self.assertGreater(len(adv_m2["result"]["steps"]), 0)
        self.assertIn("分叉锐角", adv_m2["result"]["steps"][0])

        # Targeted /api/advise endpoint (deterministic offline mode)
        c_adv, _, raw_adv = _http_request(
            self.base_url,
            "/api/advise",
            method="POST",
            payload={"project": "stm32f405_board", "focus": "M3", "model": "rules"},
        )
        self.assertEqual(c_adv, 200)
        adv = json.loads(raw_adv)
        self.assertTrue(adv["ok"])
        self.assertEqual(adv["command"], "advise")
        self.assertGreater(len(adv["result"]["steps"]), 0)

        # /api/advise with mocked LLM enrichment
        fake_llm = {"vendor": "DeepSeek", "model": "deepseek-chat", "content": "1. 优先整改 U5.19 去耦走线顺序。"}
        with mock.patch("layout_polish.agent.recommender.call_chat_completion", return_value=fake_llm):
            c_adv2, _, raw_adv2 = _http_request(
                self.base_url,
                "/api/advise",
                method="POST",
                payload={"project": "stm32f405_board", "focus": "M3", "model": "DeepSeek"},
            )
        self.assertEqual(c_adv2, 200)
        adv2 = json.loads(raw_adv2)
        self.assertEqual(adv2["result"]["source"], "DeepSeek")
        self.assertIn("U5.19", adv2["reply"])

    def test_dry_run_preview_then_confirm_writeback_on_temp_board(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            board_dir = Path(td) / "stm32f405_board"
            shutil.copytree(SAMPLES_DIR / "stm32f405_board", board_dir)
            pcb_file = board_dir / "pcb" / "PCB1.epcb2"
            before_sha = hashlib.sha256(pcb_file.read_bytes()).hexdigest()

            # 1) Add project via API
            code, _, raw = _http_request(
                self.base_url,
                "/api/projects/add",
                method="POST",
                payload={"path": str(board_dir)},
            )
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(raw)["project"]["name"], "stm32f405_board")

            # 2) Natural-language silkscreen with YOLO=False -> preview only, disk untouched
            code, _, raw = _http_request(
                self.base_url,
                "/api/chat",
                method="POST",
                payload={"message": "帮我把丝印重新排版美化一下", "project": str(board_dir), "yolo": False},
            )
            self.assertEqual(code, 200)
            preview = json.loads(raw)
            self.assertEqual(preview["command"], "silkscreen")
            self.assertTrue(preview["dry_run"])
            self.assertTrue(preview["pending_write"])
            self.assertEqual(preview["result"]["boards"][0]["summary"]["after_conflicts"], 0)
            self.assertEqual(hashlib.sha256(pcb_file.read_bytes()).hexdigest(), before_sha)

            # 3) Confirm write-back via /api/run with dry_run=False
            code, _, raw = _http_request(
                self.base_url,
                "/api/run",
                method="POST",
                payload={
                    "command": "silkscreen",
                    "project": str(board_dir),
                    "options": {"validate": LIVE_EDA},
                    "dry_run": False,
                },
            )
            self.assertEqual(code, 200)
            confirmed = json.loads(raw)
            self.assertFalse(confirmed["dry_run"])
            self.assertFalse(confirmed["pending_write"])
            wb = confirmed["result"]["boards"][0]["writeback"]
            self.assertTrue(wb["changed"])
            self.assertFalse(wb["rolled_back"])
            if LIVE_EDA:
                self.assertTrue(wb["format_ok"])
            self.assertNotEqual(hashlib.sha256(pcb_file.read_bytes()).hexdigest(), before_sha)

            # Reload from disk and verify conflicts really dropped to 0
            reloaded = load_eprj3_project(board_dir).pcbs[0]
            self.assertEqual(audit_silkscreen(reloaded).total_conflicts, 0)

    def test_yolo_direct_chamfer_and_llm_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            board_dir = Path(td) / "usb_hub_board"
            shutil.copytree(SAMPLES_DIR / "usb_hub_board", board_dir)

            # Unconfigured LLM falls back cleanly to rule engine with a notice
            with mock.patch.dict("os.environ", {"DEEPSEEK_API_KEY": ""}, clear=False):
                code, _, raw = _http_request(
                    self.base_url,
                    "/api/chat",
                    method="POST",
                    payload={
                        "message": "帮我倒 45 度角修复直角走线",
                        "project": str(board_dir),
                        "model": "DeepSeek",
                        "yolo": False,
                    },
                )
            self.assertEqual(code, 200)
            resp = json.loads(raw)
            self.assertEqual(resp["command"], "chamfer")
            self.assertTrue(resp["dry_run"])
            self.assertTrue(any("回退规则引擎" in n for n in resp["notices"]))
            self.assertGreater(resp["result"]["boards"][0]["summary"]["applied_count"], 0)

            # YOLO=True runs direct write-back (validate gated on live EDA availability)
            if LIVE_EDA:
                code, _, raw = _http_request(
                    self.base_url,
                    "/api/chat",
                    method="POST",
                    payload={"message": "/chamfer", "project": str(board_dir), "yolo": True},
                )
                self.assertEqual(code, 200)
                yresp = json.loads(raw)
                self.assertFalse(yresp["dry_run"])
                self.assertFalse(yresp["pending_write"])
                self.assertTrue(yresp["result"]["boards"][0]["writeback"]["format_ok"])

    def test_error_handling_missing_project(self) -> None:
        code, _, raw = _http_request(
            self.base_url,
            "/api/run",
            method="POST",
            payload={"command": "audit", "project": None},
        )
        self.assertEqual(code, 400)
        self.assertFalse(json.loads(raw)["ok"])

        code2, _, raw2 = _http_request(
            self.base_url,
            "/api/projects/add",
            method="POST",
            payload={"path": "C:/does_not_exist_12345"},
        )
        self.assertEqual(code2, 400)
        self.assertFalse(json.loads(raw2)["ok"])

    def test_save_model_api_key_to_local_env(self) -> None:
        with mock.patch.dict("os.environ", {"DEEPSEEK_API_KEY": ""}, clear=False):
            code, _, raw = _http_request(
                self.base_url,
                "/api/models/key",
                method="POST",
                payload={"vendor": "DeepSeek", "api_key": "sk-test-dummy-value"},
            )
            self.assertEqual(code, 200)
            resp = json.loads(raw)
            self.assertTrue(resp["ok"])
            self.assertTrue(resp["configured"])
            self.assertNotIn("sk-test-dummy-value", raw.decode("utf-8"))
            self.assertIn("DEEPSEEK_API_KEY=sk-test-dummy-value", self.env_file.read_text(encoding="utf-8"))

            # Clearing with empty string removes key
            code2, _, raw2 = _http_request(
                self.base_url,
                "/api/models/key",
                method="POST",
                payload={"vendor": "DeepSeek", "api_key": ""},
            )
            self.assertEqual(code2, 200)
            self.assertFalse(json.loads(raw2)["configured"])

    def test_gemini_featured_model_overrides_and_ping(self) -> None:
        env_clean = {
            "GEMINI_API_KEY": "",
            "GOOGLE_API_KEY": "",
            "GEMINI_MODEL": "",
            "GEMINI_BASE_URL": "",
        }
        with mock.patch.dict("os.environ", env_clean, clear=False):
            code0, _, raw0 = _http_request(self.base_url, "/api/models")
            self.assertEqual(code0, 200)
            mdata = json.loads(raw0)
            self.assertEqual(mdata["recommended_vendor"], "Google-Gemini")
            self.assertEqual(mdata["models"][1]["id"], "Google-Gemini")
            self.assertTrue(mdata["models"][1]["recommended"])

            # Save Gemini key + custom model + relay base_url
            code1, _, raw1 = _http_request(
                self.base_url,
                "/api/models/key",
                method="POST",
                payload={
                    "vendor": "Google-Gemini",
                    "api_key": "AIza-dummy-gemini-key",
                    "model": "gemini-2.5-pro",
                    "base_url": "https://relay.example.com/v1",
                },
            )
            self.assertEqual(code1, 200)
            r1 = json.loads(raw1)
            self.assertTrue(r1["configured"])
            self.assertEqual(r1["model"], "gemini-2.5-pro")
            self.assertEqual(r1["base_url"], "https://relay.example.com/v1")
            self.assertNotIn("AIza-dummy-gemini-key", raw1.decode("utf-8"))

            # Updating only model without passing api_key preserves saved key
            code2, _, raw2 = _http_request(
                self.base_url,
                "/api/models/key",
                method="POST",
                payload={"vendor": "Google-Gemini", "model": "gemini-3.5-flash-lite"},
            )
            self.assertEqual(code2, 200)
            r2 = json.loads(raw2)
            self.assertTrue(r2["configured"])
            self.assertEqual(r2["model"], "gemini-3.5-flash-lite")

            # Connectivity test endpoint (/api/models/test)
            fake_pong = {"vendor": "Google-Gemini", "model": "gemini-3.5-flash-lite", "content": "OK", "usage": None}
            with mock.patch("layout_polish.agent.llm_client.call_chat_completion", return_value=fake_pong):
                code3, _, raw3 = _http_request(
                    self.base_url,
                    "/api/models/test",
                    method="POST",
                    payload={"vendor": "Google-Gemini"},
                )
            self.assertEqual(code3, 200)
            r3 = json.loads(raw3)
            self.assertTrue(r3["ok"])
            self.assertEqual(r3["vendor"], "Google-Gemini")
            self.assertEqual(r3["reply"], "OK")

            # Clearing all Gemini fields resets cleanly
            code4, _, raw4 = _http_request(
                self.base_url,
                "/api/models/key",
                method="POST",
                payload={"vendor": "Google-Gemini", "api_key": "", "model": "", "base_url": ""},
            )
            self.assertEqual(code4, 200)
            self.assertFalse(json.loads(raw4)["configured"])

    def test_chunked_transfer_encoding_post_supported(self) -> None:
        """JLCEDA Pro's `eda.sys_ClientUrl.request` sends POST bodies as HTTP chunked encoding."""
        import http.client

        body = json.dumps({"command": "help"}).encode("utf-8")
        chunked = f"{len(body):x}\r\n".encode("ascii") + body + b"\r\n0\r\n\r\n"
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.putrequest("POST", "/api/run")
            conn.putheader("Host", f"127.0.0.1:{self.port}")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Transfer-Encoding", "chunked")
            conn.endheaders()
            conn.send(chunked)
            resp = conn.getresponse()
            data = json.loads(resp.read().decode("utf-8"))
        finally:
            conn.close()
        self.assertEqual(resp.status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["command"], "help")


class TestExtensionPackaging(unittest.TestCase):
    def test_build_extension_produces_valid_eext(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eext = build_extension(output_dir=td, default_port=9123)
            self.assertTrue(eext.is_file())
            self.assertEqual(eext.suffix, ".eext")

            with zipfile.ZipFile(eext, "r") as zf:
                names = set(zf.namelist())
                self.assertEqual(names, {"extension.json", "dist/index.js", "iframe/index.html", "images/logo.png"})

                manifest = json.loads(zf.read("extension.json").decode("utf-8"))
                self.assertRegex(manifest["uuid"], r"^[a-z0-9]{32}$")
                self.assertEqual(manifest["entry"], "./dist/index")
                self.assertTrue(manifest.get("activationEvents", {}).get("onStartupFinished"))
                self.assertTrue({"home", "sch", "pcb"}.issubset(manifest["headerMenus"].keys()))

                entry_js = zf.read("dist/index.js").decode("utf-8")
                self.assertIn("edaEsbuildExportName", entry_js)
                self.assertIn("var DEFAULT_PORT = 9123;", entry_js)
                # Every registered menu function must be exported by dist/index.js
                for env_menus in manifest["headerMenus"].values():
                    for top in env_menus:
                        for item in top.get("menuItems", []):
                            fn = item["registerFn"]
                            self.assertRegex(entry_js, rf"\b{re.escape(fn)}\s*:")

                iframe_html = zf.read("iframe/index.html").decode("utf-8")
                self.assertIn("window.__LP_DEFAULT_PORT__ = 9123;", iframe_html)
                self.assertNotIn("/static/style.css", iframe_html)
                self.assertNotIn("/static/app.js", iframe_html)
                self.assertNotIn("/static/renderers.js", iframe_html)
                self.assertIn("LayoutPolish", iframe_html)

                logo = zf.read("images/logo.png")
                self.assertTrue(logo.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_cli_build_extension_subcommand(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["build-extension", "-o", td, "--port", "8765"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["ok"])
            self.assertTrue(Path(payload["eext"]).is_file())


class TestAutostartAndLauncher(unittest.TestCase):
    def test_vbs_launcher_utf16_install_status_and_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            startup_dir = Path(td) / "Startup"
            # Verify initial uninstalled status
            st0 = autostart_status(port=19876, startup_dir=startup_dir)
            self.assertFalse(st0["installed"])
            self.assertFalse(st0["server_alive"])

            # Install into temp Startup dir without spawning a real process
            res = install_autostart(host="127.0.0.1", port=19876, startup_dir=startup_dir, start_now=False)
            self.assertTrue(res["ok"])
            self.assertTrue(res["installed"])
            script = Path(res["script_path"])
            self.assertTrue(script.is_file())

            # Must be UTF-16 LE with BOM so wscript.exe handles Chinese workspace paths cleanly
            raw_bytes = script.read_bytes()
            self.assertTrue(raw_bytes.startswith(b"\xff\xfe"))
            decoded = raw_bytes.decode("utf-16")
            self.assertIn("layout_polish.cli serve --host 127.0.0.1 --port 19876", decoded)
            self.assertIn("PYTHONPATH", decoded)
            self.assertIn(", 0, False", decoded)

            st1 = autostart_status(port=19876, startup_dir=startup_dir)
            self.assertTrue(st1["installed"])

            # Uninstall cleanly
            un = uninstall_autostart(startup_dir=startup_dir)
            self.assertTrue(un["ok"])
            self.assertTrue(un["removed"])
            self.assertFalse(script.exists())

            # Idempotent second uninstall
            un2 = uninstall_autostart(startup_dir=startup_dir)
            self.assertFalse(un2["removed"])

    def test_render_vbs_escapes_chinese_and_quotes(self) -> None:
        text = render_vbs_launcher(
            python_bin=Path(r'C:\Program Files\Python313\pythonw.exe'),
            src_dir=Path(r'C:\硬件工程\示例项目\layout-polish-agent\src'),
            workdir=Path(r'C:\硬件工程\示例项目\layout-polish-agent'),
            host="127.0.0.1",
            port=8765,
        )
        self.assertIn("硬件工程", text)
        self.assertIn("--port 8765", text)

    def test_desktop_dock_geometry_and_shortcut_generation(self) -> None:
        eda_r, side_r = compute_split_rects((0, 0, 1920, 1032), sidebar_width=410)
        self.assertEqual(eda_r, (0, 0, 1510, 1032))
        self.assertEqual(side_r, (1510, 0, 1920, 1032))
        # Clamp extreme width to <= 45% of screen
        eda_r2, side_r2 = compute_split_rects((0, 0, 1000, 800), sidebar_width=900)
        self.assertEqual(side_r2[2] - side_r2[0], 450)
        self.assertEqual(eda_r2[2], side_r2[0])

        # DWM 7px shadow compensation on left/right/bottom
        x, y, w, h = adjust_rect_for_dwm_frame(
            desired=(1510, 0, 1920, 1032),
            window_rect=(93, 100, 507, 907),
            extended_rect=(100, 100, 500, 900),
        )
        self.assertEqual((x, y, w, h), (1503, 0, 424, 1039))

        with tempfile.TemporaryDirectory() as td:
            res = install_dock_shortcut(target_dir=Path(td), host="127.0.0.1", port=8765, width=420)
            self.assertTrue(res["ok"])
            script = Path(res["shortcut_path"])
            self.assertTrue(script.is_file())
            raw = script.read_bytes()
            self.assertTrue(raw.startswith(b"\xff\xfe"))
            decoded = raw.decode("utf-16")
            self.assertIn("layout_polish.cli dock --host 127.0.0.1 --port 8765 --width 420", decoded)

    def test_stale_temp_project_path_recovers_by_name(self) -> None:
        backend = SidebarBackend(samples_dirs=[SAMPLES_DIR])
        resolved = backend.resolve_project(r"C:\Temp\deleted_dir_xyz\stm32f405_board", None)
        self.assertIsNotNone(resolved)
        self.assertTrue(Path(resolved).is_dir())
        self.assertEqual(Path(resolved).name, "stm32f405_board")


if __name__ == "__main__":
    unittest.main()
