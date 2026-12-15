"""End-to-end tests for on-demand local HTTP bridge, Claudian UI assets, intent routing, and v0.9 capabilities."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish import __version__  # noqa: E402
from layout_polish.agent.intent import parse_slash_command, route_by_rules, route_with_llm  # noqa: E402
from layout_polish.agent.llm_client import ModelEndpoint  # noqa: E402
from layout_polish.bridge import lceda_cli  # noqa: E402
from layout_polish.bridge.lceda_cli import CliResult, LcedaCli, match_active_sessions  # noqa: E402
from layout_polish.cli import main as cli_main  # noqa: E402
from layout_polish.optimizers.silkscreen import audit_silkscreen  # noqa: E402
from layout_polish.parser.epcb2_writer import Epcb2ValidationError, Epcb2Writer  # noqa: E402
from layout_polish.parser.eprj3_loader import load_eprj3_project  # noqa: E402
from layout_polish.server.app import (  # noqa: E402
    CLIENT_HEADER,
    STATIC_DIR,
    BridgeBackend,
    create_server,
    origin_allowed,
)
from tests._test_helpers import slow_test  # noqa: E402
from layout_polish.server.lifecycle import (  # noqa: E402
    TOKEN_ENV_VAR,
    TOKEN_HEADER,
    bridge_state_file,
    bridge_status,
    build_protocol_command,
    handle_bridge_uri,
    parse_bridge_uri,
    read_bridge_state,
    stop_bridge,
    write_bridge_state,
)

SAMPLES_DIR = ROOT / "samples"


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


class TestIntentRoutingV08(unittest.TestCase):
    def test_slash_parsing_and_v08_aliases(self) -> None:
        it = parse_slash_command("/audit @stm32f405_board --max-skew-mm 1.5 --max-decouple-mm 4.0 --board-margin-mil 10")
        self.assertEqual(it.command, "audit")
        self.assertEqual(it.project_hint, "stm32f405_board")
        self.assertEqual(it.options, {"max_skew_mm": 1.5, "max_decouple_mm": 4.0, "board_margin_mil": 10.0})
        self.assertEqual(it.errors, [])

        it_pin = parse_slash_command("/pin-labels @usb_hub_board --designators H1,H2 --font-size-mil 33.5")
        self.assertEqual(it_pin.command, "pin-labels")
        self.assertEqual(it_pin.project_hint, "usb_hub_board")
        self.assertEqual(it_pin.options, {"designators": ["H1", "H2"], "font_size_mil": 33.5})

        it_rep = parse_slash_command("/红线报告 @current_0_20ma_board --vendor Google-Gemini")
        self.assertEqual(it_rep.command, "report")
        self.assertEqual(it_rep.options, {"vendor": "Google-Gemini"})

        it_adv = parse_slash_command("/改板建议 --focus M5")
        self.assertEqual(it_adv.command, "advise")
        self.assertEqual(it_adv.options, {"focus": "M5"})

        it_ev = parse_slash_command("/模型横评 --vendors Google-Gemini,DeepSeek --refresh")
        self.assertEqual(it_ev.command, "eval-models")
        self.assertEqual(it_ev.options, {"vendors": ["Google-Gemini", "DeepSeek"], "refresh": True})

        self.assertEqual(parse_slash_command("/一键体检").command, "audit")
        self.assertEqual(parse_slash_command("/丝印重排").command, "silkscreen")
        self.assertEqual(parse_slash_command("/排针标脚").command, "pin-labels")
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

    def test_rule_based_nl_routing_v08(self) -> None:
        self.assertEqual(route_by_rules("帮我体检一下 @usb_hub_board 的去耦和差分线").command, "audit")
        self.assertEqual(route_by_rules("帮我体检一下 @usb_hub_board 的去耦和差分线").project_hint, "usb_hub_board")
        self.assertEqual(route_by_rules("自动重排所有丝印位号").command, "silkscreen")
        self.assertEqual(route_by_rules("把超出板框的丝印处理一下").command, "silkscreen")
        self.assertEqual(route_by_rules("检查丝印有没有超出板框").command, "audit")
        self.assertEqual(route_by_rules("帮我给排针加上功能丝印标脚").command, "pin-labels")
        self.assertEqual(route_by_rules("把直角走线做 45 度倒角修复").command, "chamfer")
        self.assertEqual(route_by_rules("生成交互式 SVG 红线报告").command, "report")

        adv = route_by_rules("给我 @stm32f405_board 的 M5 地平面整改建议")
        self.assertEqual(adv.command, "advise")
        self.assertEqual(adv.options.get("focus"), "M5")
        self.assertEqual(adv.project_hint, "stm32f405_board")

        ev = route_by_rules("复跑一下 12 家大模型横评对比")
        self.assertEqual(ev.command, "eval-models")
        self.assertTrue(ev.options.get("refresh"))

        self.assertEqual(route_by_rules("校验一下工程格式是否完整").command, "validate")
        self.assertEqual(route_by_rules("看看嘉立创客户端连上了没").command, "doctor")
        self.assertIsNone(route_by_rules("今天天气怎么样").command)

    def test_llm_routing_mocked_with_think_tags(self) -> None:
        ep = ModelEndpoint("Mock", "mock-1", "http://127.0.0.1:1/v1", "MOCK_KEY")
        fake = {
            "vendor": "Mock",
            "model": "mock-1",
            "content": '<think>route to pin-labels</think>\n{"command": "pin-labels", "options": {"--font-size-mil": 34}, "reply": "准备标脚"}',
        }
        with mock.patch("layout_polish.agent.intent.call_chat_completion", return_value=fake):
            it = route_with_llm("给 @stm32f405_board 排针标上功能名", ep)
        self.assertEqual(it.command, "pin-labels")
        self.assertEqual(it.source, "llm")
        self.assertEqual(it.project_hint, "stm32f405_board")
        self.assertEqual(it.options, {"font_size_mil": 34.0})


@slow_test
class TestBridgeServerAndV08Capabilities(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.td_path = Path(self._td.name)
        self.env_file = self.td_path / ".env"
        self.report_dir = self.td_path / "reports"
        self.state_dir = self.td_path / "bridge_state"
        self.backend = BridgeBackend(
            samples_dirs=[SAMPLES_DIR],
            env_path=self.env_file,
            report_dir=self.report_dir,
            audit_dir=self.td_path / "audit",
            live_snapshot_dir=self.td_path / "live",
            studio_workspace_dir=self.td_path / "studio",
        )
        self.httpd = create_server("127.0.0.1", 0, backend=self.backend, state_dir=self.state_dir)
        self.token = self.httpd.session_token
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def _auth_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        hdrs = {TOKEN_HEADER: self.token}
        if extra:
            hdrs.update(extra)
        return hdrs

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self._td.cleanup()

    def test_static_assets_zero_sidebar_and_traversal_guard(self) -> None:
        code, _, body = _http_request(self.base_url, "/")
        self.assertEqual(code, 200)
        html_txt = body.decode("utf-8")
        self.assertIn("LayoutPolish", html_txt)
        self.assertNotIn("侧边栏", html_txt)
        self.assertNotIn("install-autostart", html_txt)

        for asset in ("/static/style.css", "/static/renderers.js", "/static/app.js"):
            c, _, b = _http_request(self.base_url, asset)
            self.assertEqual(c, 200, asset)
            txt = b.decode("utf-8")
            self.assertGreater(len(txt), 200)
            self.assertNotIn("侧边栏", txt, asset)
            if asset == "/static/renderers.js":
                self.assertIn("renderPinLabels", txt)
                self.assertIn("renderReport", txt)
                self.assertIn("renderEvalModels", txt)
                self.assertIn("电源与地回流 (M5)", txt)
                self.assertIn("renderWriteBackAlerts", txt)
                self.assertIn("Ctrl+S", txt)
                self.assertIn("重建铺铜", txt)
            if asset == "/static/app.js":
                self.assertIn("pin-labels", txt)
                self.assertIn("eval-models", txt)
                self.assertIn("compareReport", txt)
                self.assertIn("X-LayoutPolish-Token", txt)
                self.assertIn("/api/auth/handshake", txt)

        code_trav, _, _ = _http_request(self.base_url, "/static/../../pyproject.toml")
        self.assertEqual(code_trav, 404)
        code_rpt_trav, _, _ = _http_request(
            self.base_url, "/reports/../../pyproject.toml", headers=self._auth_headers()
        )
        self.assertEqual(code_rpt_trav, 404)

    def test_security_host_cors_and_chunked_post(self) -> None:
        code, hdrs, raw_h = _http_request(
            self.base_url,
            "/api/health",
            headers={"Origin": "https://pro.lceda.cn"},
        )
        self.assertEqual(code, 200)
        hdata = json.loads(raw_h)
        self.assertTrue(hdata["ok"])
        self.assertTrue(hdata["auth_required"])
        self.assertTrue(hdata["live_canvas_supported"])
        self.assertEqual(hdata["version"], __version__)
        self.assertNotIn(self.token, raw_h.decode("utf-8"))
        lower_hdrs = {k.lower(): v for k, v in hdrs.items()}
        self.assertEqual(lower_hdrs.get("access-control-allow-origin"), "https://pro.lceda.cn")
        self.assertIn(TOKEN_HEADER, lower_hdrs.get("access-control-allow-headers", ""))

        code_opt, opt_hdrs, _ = _http_request(
            self.base_url,
            "/api/chat",
            method="OPTIONS",
            headers={"Origin": "https://pro.lceda.cn"},
        )
        self.assertEqual(code_opt, 204)
        self.assertIn(
            TOKEN_HEADER,
            {k.lower(): v for k, v in opt_hdrs.items()}.get("access-control-allow-headers", ""),
        )

        # Reject Origin: null (sandboxed iframe CSRF) & file:// & untrusted origins
        for bad_origin in ("null", "NULL", "file://", "file:///C:/evil.html", "https://evil.example.com"):
            c_get, _, _ = _http_request(self.base_url, "/api/health", headers={"Origin": bad_origin})
            self.assertEqual(c_get, 403, f"GET /api/health should reject Origin={bad_origin!r}")
            c_opt, _, _ = _http_request(
                self.base_url, "/api/run", method="OPTIONS", headers={"Origin": bad_origin}
            )
            self.assertEqual(c_opt, 403, f"OPTIONS /api/run should reject Origin={bad_origin!r}")
            c_post, _, _ = _http_request(
                self.base_url,
                "/api/run",
                method="POST",
                payload={"command": "help"},
                headers=self._auth_headers({"Origin": bad_origin}),
            )
            self.assertEqual(c_post, 403, f"POST /api/run should reject Origin={bad_origin!r}")

        code_host, _, _ = _http_request(
            self.base_url,
            "/api/health",
            headers={"Host": "evil.example.com:8765"},
        )
        self.assertEqual(code_host, 403)

        # JLCEDA sys_ClientUrl chunked POST body support (requires valid token)
        body = json.dumps({"command": "help"}).encode("utf-8")
        chunked = f"{len(body):x}\r\n".encode("ascii") + body + b"\r\n0\r\n\r\n"
        conn_noauth = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn_noauth.putrequest("POST", "/api/run")
            conn_noauth.putheader("Host", f"127.0.0.1:{self.port}")
            conn_noauth.putheader("Content-Type", "application/json")
            conn_noauth.putheader("Transfer-Encoding", "chunked")
            conn_noauth.endheaders()
            conn_noauth.send(chunked)
            resp_noauth = conn_noauth.getresponse()
            resp_noauth.read()
        finally:
            conn_noauth.close()
        self.assertEqual(resp_noauth.status, 401)

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.putrequest("POST", "/api/run")
            conn.putheader("Host", f"127.0.0.1:{self.port}")
            conn.putheader("Content-Type", "application/json")
            conn.putheader(TOKEN_HEADER, self.token)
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

    def test_origin_allowed_policy_and_token_auth_matrix(self) -> None:
        # Unit-test tightened origin_allowed rules
        self.assertTrue(origin_allowed(None, []))
        self.assertTrue(origin_allowed("", []))
        self.assertTrue(origin_allowed("http://127.0.0.1:8765", [], port=8765))
        self.assertTrue(origin_allowed("http://localhost:8765", [], port=8765))
        self.assertTrue(origin_allowed("http://[::1]:8765", [], port=8765))
        self.assertFalse(origin_allowed("http://127.0.0.1:8765", []))
        self.assertFalse(origin_allowed("http://localhost:5173", [], port=8765))
        self.assertFalse(origin_allowed("http://127.0.0.1:9999", [], port=8765))
        self.assertTrue(origin_allowed("https://pro.lceda.cn", []))
        self.assertTrue(origin_allowed("https://easyeda.com", []))
        self.assertTrue(origin_allowed("app://lceda", []))
        self.assertTrue(origin_allowed("eda://pro", []))
        self.assertTrue(origin_allowed("https://dev.example.test", ["https://dev.example.test"], port=8765))
        self.assertFalse(origin_allowed("https://sub.pro.lceda.cn", []))
        self.assertFalse(origin_allowed("https://evil.pro.lceda.cn", []))

        self.assertFalse(origin_allowed("null", []))
        self.assertFalse(origin_allowed("NULL", []))
        self.assertFalse(origin_allowed("null", ["*"]))
        self.assertFalse(origin_allowed("file://", []))
        self.assertFalse(origin_allowed("file:///tmp/evil.html", []))
        self.assertFalse(origin_allowed("https://evil.example.com", []))
        self.assertFalse(origin_allowed("https://lceda.cn.evil.com", []))
        self.assertFalse(origin_allowed("javascript://lceda.cn", []))
        self.assertFalse(origin_allowed("https://dev.example.test", ["*"]))
        with self.assertRaises(ValueError):
            create_server("127.0.0.1", 0, backend=self.backend, allow_origins=["*"], write_state=False)

        # Same-origin HTML no longer embeds the session token; X-Frame-Options: SAMEORIGIN remains
        code_idx, hdrs_idx, body_idx = _http_request(self.base_url, "/")
        self.assertEqual(code_idx, 200)
        idx_text = body_idx.decode("utf-8")
        self.assertNotIn("window.__LP_SESSION_TOKEN__", idx_text)
        self.assertNotIn(self.token, idx_text)
        lower_idx = {k.lower(): v for k, v in hdrs_idx.items()}
        self.assertNotIn("access-control-allow-origin", lower_idx)
        self.assertEqual(lower_idx.get("x-frame-options"), "SAMEORIGIN")

        # Handshake requires valid origin + recognized X-LayoutPolish-Client + non-navigate mode
        c_hs_noclient, _, _ = _http_request(self.base_url, "/api/auth/handshake", method="POST", payload={})
        self.assertEqual(c_hs_noclient, 403)
        c_hs_null, _, _ = _http_request(
            self.base_url,
            "/api/auth/handshake",
            method="POST",
            payload={},
            headers={"Origin": "null", CLIENT_HEADER: "jlceda-eext"},
        )
        self.assertEqual(c_hs_null, 403)
        c_hs_nav, _, _ = _http_request(
            self.base_url,
            "/api/auth/handshake",
            method="POST",
            payload={},
            headers={CLIENT_HEADER: "jlceda-eext", "Sec-Fetch-Mode": "navigate"},
        )
        self.assertEqual(c_hs_nav, 403)
        c_hs_no_origin, _, _ = _http_request(
            self.base_url,
            "/api/auth/handshake",
            method="POST",
            payload={},
            headers={CLIENT_HEADER: "layout-polish-ui"},
        )
        self.assertEqual(c_hs_no_origin, 403)
        c_hs_wrong_port, _, _ = _http_request(
            self.base_url,
            "/api/auth/handshake",
            method="POST",
            payload={},
            headers={"Origin": "http://127.0.0.1:1", CLIENT_HEADER: "layout-polish-ui"},
        )
        self.assertEqual(c_hs_wrong_port, 403)
        c_hs_ok, _, raw_hs = _http_request(
            self.base_url,
            "/api/auth/handshake",
            method="POST",
            payload={"client": "jlceda-eext"},
            headers={"Origin": "https://pro.lceda.cn", CLIENT_HEADER: "jlceda-eext"},
        )
        self.assertEqual(c_hs_ok, 200)
        self.assertEqual(json.loads(raw_hs)["token"], self.token)
        c_hs_same_origin, _, raw_hs_same = _http_request(
            self.base_url,
            "/api/auth/handshake",
            method="POST",
            payload={},
            headers={"Origin": f"http://127.0.0.1:{self.port}", CLIENT_HEADER: "layout-polish-ui"},
        )
        self.assertEqual(c_hs_same_origin, 200)
        self.assertEqual(json.loads(raw_hs_same)["token"], self.token)

        # All protected GET/POST endpoints reject missing or wrong X-LayoutPolish-Token with 401
        for path in (
            "/api/commands",
            "/api/models",
            "/api/projects",
            "/api/eval-models",
            "/api/live/snapshots",
            "/reports/nonexistent.html",
        ):
            c_miss, _, _ = _http_request(self.base_url, path)
            self.assertEqual(c_miss, 401, f"GET {path} must reject missing token")
            c_bad, _, _ = _http_request(self.base_url, path, headers={TOKEN_HEADER: "wrong-token"})
            self.assertEqual(c_bad, 401, f"GET {path} must reject wrong token")

        for path, body_obj in (
            ("/api/run", {"command": "help"}),
            ("/api/chat", {"message": "/help"}),
            ("/api/advise", {"project": "stm32f405_board", "focus": "M3"}),
            ("/api/eval-models", {"vendors": ["Google-Gemini"]}),
            ("/api/models/key", {"vendor": "Google-Gemini", "api_key": ""}),
            ("/api/models/test", {"vendor": "Google-Gemini"}),
            ("/api/projects/add", {"path": str(SAMPLES_DIR / "usb_hub_board")}),
            ("/api/live/snapshot", {"mode": "epro2", "epro2_base64": ""}),
            ("/api/live/cleanup", {}),
            ("/api/reports/open", {"report_id": "missing.html"}),
            ("/api/shutdown", {}),
        ):
            c_miss, _, _ = _http_request(self.base_url, path, method="POST", payload=body_obj)
            self.assertEqual(c_miss, 401, f"POST {path} must reject missing token")
            c_bad, _, _ = _http_request(
                self.base_url,
                path,
                method="POST",
                payload=body_obj,
                headers={TOKEN_HEADER: "wrong-token"},
            )
            self.assertEqual(c_bad, 401, f"POST {path} must reject wrong token")

        # Verify explicit session_token injection and env-var fallback in create_server
        custom_srv = create_server(
            "127.0.0.1",
            0,
            backend=self.backend,
            session_token="explicit-test-token-42",
            write_state=False,
        )
        try:
            self.assertEqual(custom_srv.session_token, "explicit-test-token-42")
            self.assertIsNone(custom_srv.state_file)
        finally:
            custom_srv.server_close()

        with mock.patch.dict(os.environ, {TOKEN_ENV_VAR: "env-injected-token-99"}, clear=False):
            env_srv = create_server("127.0.0.1", 0, backend=self.backend, write_state=False)
            try:
                self.assertEqual(env_srv.session_token, "env-injected-token-99")
            finally:
                env_srv.server_close()

    def test_metadata_12_models_eval_cache_and_audit_m1_to_m5(self) -> None:
        code, _, raw = _http_request(self.base_url, "/api/commands", headers=self._auth_headers())
        self.assertEqual(code, 200)
        cmds = {c["name"] for c in json.loads(raw)["commands"]}
        self.assertTrue(
            {
                "audit",
                "silkscreen",
                "pin-labels",
                "chamfer",
                "report",
                "advise",
                "eval-models",
                "validate",
                "doctor",
                "projects",
                "help",
            }.issubset(cmds)
        )

        code, _, raw = _http_request(self.base_url, "/api/models", headers=self._auth_headers())
        self.assertEqual(code, 200)
        mdata = json.loads(raw)
        models = mdata["models"]
        self.assertEqual(models[0]["id"], "rules")
        self.assertEqual(len(models), 2)  # rules + unified OpenAI-compatible LLM
        self.assertEqual(mdata["recommended_vendor"], "llm")
        self.assertGreaterEqual(len(mdata.get("presets") or []), 8)

        # Cached T6 matrix GET
        code_ev, _, raw_ev = _http_request(self.base_url, "/api/eval-models", headers=self._auth_headers())
        self.assertEqual(code_ev, 200)
        ev_data = json.loads(raw_ev)
        self.assertTrue(ev_data["ok"])
        self.assertEqual(len(ev_data["live_readiness"]), 1)

        # Full 4+1 audit via /api/chat (M1-M5 + .esch2)
        code_au, _, raw_au = _http_request(
            self.base_url,
            "/api/chat",
            method="POST",
            payload={"message": "/audit @stm32f405_board", "model": "rules", "yolo": False},
            headers=self._auth_headers(),
        )
        self.assertEqual(code_au, 200)
        au = json.loads(raw_au)
        self.assertTrue(au["ok"])
        self.assertEqual(au["command"], "audit")
        self.assertIsNotNone(au["result"]["schematic_stats"])
        board = au["result"]["boards"][0]
        self.assertGreater(board["M1_silkscreen_audit"]["out_of_board_count"], 0)
        self.assertGreaterEqual(board["M4_diff_pair_audit"]["implicit_pair_count"], 1)
        self.assertGreaterEqual(board["M5_ground_system"]["power_module_count"], 1)
        self.assertGreater(board["M5_ground_system"]["split_crossing_count"], 0)

        # Advise M5 via /api/advise
        code_adv, _, raw_adv = _http_request(
            self.base_url,
            "/api/advise",
            method="POST",
            payload={"project": "current_0_20ma_board", "focus": "M5", "model": "rules"},
            headers=self._auth_headers(),
        )
        self.assertEqual(code_adv, 200)
        adv = json.loads(raw_adv)
        self.assertTrue(adv["ok"])
        self.assertEqual(adv["result"]["focus"], "M5")
        self.assertGreater(len(adv["result"]["steps"]), 0)

    def test_pin_labels_silkscreen_and_before_after_report_serving(self) -> None:
        board_dir = self.td_path / "usb_hub_board"
        shutil.copytree(SAMPLES_DIR / "usb_hub_board", board_dir)
        pcb_file = board_dir / "pcb" / "PCB1.epcb2"
        before_sha = hashlib.sha256(pcb_file.read_bytes()).hexdigest()

        # 1) Add project
        code_add, _, _ = _http_request(
            self.base_url,
            "/api/projects/add",
            method="POST",
            payload={"path": str(board_dir)},
            headers=self._auth_headers(),
        )
        self.assertEqual(code_add, 200)

        # 2) Pin-labels preview (no disk change)
        code_pl0, _, raw_pl0 = _http_request(
            self.base_url,
            "/api/chat",
            method="POST",
            payload={"message": "给排针加上功能丝印", "project": str(board_dir), "model": "rules", "yolo": False},
            headers=self._auth_headers(),
        )
        self.assertEqual(code_pl0, 200)
        pl0 = json.loads(raw_pl0)
        self.assertEqual(pl0["command"], "pin-labels")
        self.assertTrue(pl0["dry_run"])
        self.assertTrue(pl0["pending_write"])
        self.assertEqual(pl0["result"]["boards"][0]["summary"]["placed_count"], 8)
        self.assertEqual(hashlib.sha256(pcb_file.read_bytes()).hexdigest(), before_sha)

        # 3) Pin-labels writeback. P0-1: /api/run real write-back without
        # a preview execution token is refused with zero writes; the
        # authorized flow is dry-run preview (issues token) -> execute
        # carrying the token in options.
        code_n, _, raw_n = _http_request(
            self.base_url,
            "/api/run",
            method="POST",
            payload={
                "command": "pin-labels",
                "project": str(board_dir),
                "model": "rules",
                "options": {"validate": LIVE_EDA},
                "dry_run": False,
            },
            headers=self._auth_headers(),
        )
        self.assertEqual(code_n, 200)
        refused = json.loads(raw_n)
        self.assertEqual(refused["result"]["error_code"], "AUTHORIZATION_TOKEN_MISSING")
        self.assertEqual(hashlib.sha256(pcb_file.read_bytes()).hexdigest(), before_sha)

        code_p, _, raw_p = _http_request(
            self.base_url,
            "/api/run",
            method="POST",
            payload={
                "command": "pin-labels",
                "project": str(board_dir),
                "model": "rules",
                "options": {"validate": LIVE_EDA},
                "dry_run": True,
            },
            headers=self._auth_headers(),
        )
        self.assertEqual(code_p, 200)
        pl_preview = json.loads(raw_p)
        self.assertEqual(hashlib.sha256(pcb_file.read_bytes()).hexdigest(), before_sha)

        code_pl1, _, raw_pl1 = _http_request(
            self.base_url,
            "/api/run",
            method="POST",
            payload={
                "command": "pin-labels",
                "project": str(board_dir),
                "model": "rules",
                "options": {
                    "validate": LIVE_EDA,
                    "execution_token": pl_preview["result"]["execution_token"],
                },
                "dry_run": False,
            },
            headers=self._auth_headers(),
        )
        self.assertEqual(code_pl1, 200)
        pl1 = json.loads(raw_pl1)
        self.assertFalse(pl1["dry_run"])
        self.assertTrue(pl1["result"]["boards"][0]["writeback"]["changed"])
        self.assertNotEqual(hashlib.sha256(pcb_file.read_bytes()).hexdigest(), before_sha)

        # 4) Silkscreen writeback -> capture snapshot_path (.epcb2.bak).
        # P0-1: preview first to obtain the execution token.
        code_sp, _, raw_sp = _http_request(
            self.base_url,
            "/api/run",
            method="POST",
            payload={
                "command": "silkscreen",
                "project": str(board_dir),
                "options": {"validate": LIVE_EDA},
                "dry_run": True,
            },
            headers=self._auth_headers(),
        )
        self.assertEqual(code_sp, 200)
        sk_preview = json.loads(raw_sp)

        code_sk, _, raw_sk = _http_request(
            self.base_url,
            "/api/run",
            method="POST",
            payload={
                "command": "silkscreen",
                "project": str(board_dir),
                "options": {
                    "validate": LIVE_EDA,
                    "execution_token": sk_preview["result"]["execution_token"],
                },
                "dry_run": False,
            },
            headers=self._auth_headers(),
        )
        self.assertEqual(code_sk, 200)
        sk = json.loads(raw_sk)
        wb = sk["result"]["boards"][0]["writeback"]
        self.assertTrue(wb["changed"])
        snap_path = wb["snapshot_path"]
        self.assertTrue(Path(snap_path).is_file())
        reloaded = load_eprj3_project(board_dir).pcbs[0]
        self.assertEqual(audit_silkscreen(reloaded).total_conflicts, 0)

        # 5) Before/after SVG/HTML comparison report using the .epcb2.bak snapshot
        code_rp, _, raw_rp = _http_request(
            self.base_url,
            "/api/run",
            method="POST",
            payload={
                "command": "report",
                "project": snap_path,
                "options": {"compare_after": str(board_dir)},
                "dry_run": True,
            },
            headers=self._auth_headers(),
        )
        self.assertEqual(code_rp, 200)
        rp = json.loads(raw_rp)
        self.assertEqual(rp["command"], "report")
        res = rp["result"]
        self.assertTrue(res["compare_mode"])
        self.assertGreater(res["before_metrics"]["silk_conflicts"], 0)
        self.assertEqual(res["after_metrics"]["silk_conflicts"], 0)
        report_url = res["report_url"]
        self.assertTrue(report_url.startswith("/reports/"))

        # Fetch report via HTTP (requires token header or ?token=)
        code_html_unauth, _, _ = _http_request(self.base_url, report_url)
        self.assertEqual(code_html_unauth, 401)

        code_html, hdrs, html_bytes = _http_request(self.base_url, report_url, headers=self._auth_headers())
        self.assertEqual(code_html, 200)
        self.assertIn("text/html", {k.lower(): v for k, v in hdrs.items()}.get("content-type", ""))
        self.assertIn(b"<svg", html_bytes)

        code_html_qs, _, _ = _http_request(self.base_url, f"{report_url}?token={self.token}")
        self.assertEqual(code_html_qs, 200)

    def test_models_key_test_endpoint_and_redaction(self) -> None:
        with mock.patch.dict(os.environ, {"LLM_API_KEY": "", "LLM_BASE_URL": "", "LLM_MODEL": ""}, clear=False):
            code1, _, raw1 = _http_request(
                self.base_url,
                "/api/models/key",
                method="POST",
                payload={
                    "vendor": "llm",
                    "api_key": "AIza-dummy-key-1234567890",
                    "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
                    "model": "gemini-3.5-flash-lite",
                },
                headers=self._auth_headers(),
            )
            self.assertEqual(code1, 200)
            self.assertTrue(json.loads(raw1)["configured"])
            self.assertNotIn("AIza-dummy-key-1234567890", raw1.decode("utf-8"))

            fake_pong = {"vendor": "Google-Gemini", "model": "gemini-3.5-flash-lite", "content": "OK", "usage": None}
            with mock.patch("layout_polish.agent.llm_client.call_chat_completion", return_value=fake_pong) as mock_call:
                code2, _, raw2 = _http_request(
                    self.base_url,
                    "/api/models/test",
                    method="POST",
                    payload={"vendor": "llm"},
                    headers=self._auth_headers(),
                )
                # P1-12: first probe is egress; unconfirmed = manifest, zero requests.
                self.assertEqual(code2, 200)
                gate = json.loads(raw2)
                self.assertTrue(gate["egress_confirmation_required"])
                mock_call.assert_not_called()
                code2, _, raw2 = _http_request(
                    self.base_url,
                    "/api/models/test",
                    method="POST",
                    payload={"vendor": "llm",
                             "egress_confirmation_ids": [gate["egress_manifest"]["manifest_id"]]},
                    headers=self._auth_headers(),
                )
            self.assertEqual(code2, 200)
            self.assertEqual(json.loads(raw2)["reply"], "OK")

    def test_eval_models_post_mock_and_chat_llm_fallback(self) -> None:
        # Unconfigured LLM falls back cleanly to rule engine with a notice
        with mock.patch.dict(os.environ, {"LLM_API_KEY": "", "LLM_BASE_URL": "https://api.deepseek.com/v1"}, clear=False):
            code, _, raw = _http_request(
                self.base_url,
                "/api/chat",
                method="POST",
                payload={
                    "message": "帮我倒 45 度角修复直角走线",
                    "project": str(SAMPLES_DIR / "usb_hub_board"),
                    "model": "llm",
                    "yolo": False,
                },
                headers=self._auth_headers(),
            )
        self.assertEqual(code, 200)
        resp = json.loads(raw)
        self.assertEqual(resp["command"], "chamfer")
        self.assertTrue(resp["dry_run"])
        self.assertTrue(any("回退规则引擎" in n for n in resp["notices"]))

        # Mocked POST /api/eval-models live run (does not touch docs/benchmarks when save=False)
        fake_m4 = json.dumps(
            {
                "implicit_pairs": [{"protocol": "USB", "pos_net": "PA12", "neg_net": "PA11", "confidence": 0.96}],
                "exclude_analog_pairs": [],
            },
            ensure_ascii=False,
        )
        with mock.patch.dict(
            os.environ,
            {
                "LLM_API_KEY": "AIza-dummy-eval-123456",
                "LLM_BASE_URL": "https://generativelanguage.googleapis.com/v1beta/openai/",
                "LLM_MODEL": "gemini-3.5-flash-lite",
            },
            clear=False,
        ):
            with mock.patch(
                "layout_polish.agent.eval_matrix.call_chat_completion",
                return_value={"vendor": "Google-Gemini", "model": "gemini-3.5-flash-lite", "content": fake_m4, "usage": None},
            ):
                code_ev, _, raw_ev = _http_request(
                    self.base_url,
                    "/api/eval-models",
                    method="POST",
                    payload={
                        "tasks": ["m4_implicit_diff_stm32"],
                        "probe_local": False,
                        "save": False,
                    },
                    headers=self._auth_headers(),
                )
                gate = json.loads(raw_ev)
                self.assertTrue(gate["egress_confirmation_required"])
                code_ev, _, raw_ev = _http_request(
                    self.base_url,
                    "/api/eval-models",
                    method="POST",
                    payload={
                        "tasks": ["m4_implicit_diff_stm32"],
                        "probe_local": False,
                        "save": False,
                        "egress_confirmation_ids": [
                            m["manifest_id"] for m in gate["egress_manifests"]],
                    },
                    headers=self._auth_headers(),
                )
        self.assertEqual(code_ev, 200)
        ev = json.loads(raw_ev)
        self.assertTrue(ev["ok"])
        self.assertFalse(ev["cached"])
        self.assertNotIn("AIza-dummy-eval-123456", raw_ev.decode("utf-8"))
        self.assertEqual(ev["log"]["vendors"][0]["status"], "PASS")

    def test_writeback_open_session_warning_and_chamfer_pour_rebuild(self) -> None:
        board_dir = self.td_path / "open_session_usb_hub"
        shutil.copytree(SAMPLES_DIR / "usb_hub_board", board_dir)
        manifest = board_dir / "usb_hub_board.eprj3"
        pcb_file = board_dir / "pcb" / "PCB1.epcb2"
        fake_sessions = [
            {
                "sessionId": "sess-live-1",
                "status": "alive",
                "headless": False,
                "origin": "user",
                "path": str(manifest).replace("\\", "/"),
                "title": "usb_hub_board | 嘉立创EDA",
            },
            {
                "sessionId": "sess-closed-2",
                "status": "closed",
                "headless": True,
                "origin": "cli",
                "path": str(manifest).replace("\\", "/"),
                "title": None,
            },
        ]

        class _OpenSessionCliStub:
            def session_list(self) -> CliResult:
                return CliResult(ok=True, value=fake_sessions)

        # 1) Direct Epcb2Writer: silkscreen ATTR edit triggers Ctrl+S overwrite warning, no pour rebuild
        w_silk = Epcb2Writer(pcb_file)
        attr_id = w_silk.list_records("ATTR")[0][1]
        w_silk.update_record("ATTR", attr_id, {"angle": 0})
        # P0-4: active session blocks by default (zero write); explicit
        # allow_active_session proceeds and still warns.
        before = pcb_file.read_bytes()
        with self.assertRaises(Epcb2ValidationError) as ctx:
            w_silk.commit(validate=False, cli=_OpenSessionCliStub())  # type: ignore[arg-type]
        self.assertEqual(ctx.exception.code, "ACTIVE_EDA_SESSION")
        self.assertEqual(pcb_file.read_bytes(), before)
        res_silk = w_silk.commit(validate=False, cli=_OpenSessionCliStub(), allow_active_session=True)  # type: ignore[arg-type]
        self.assertEqual(len(res_silk.active_eda_sessions), 1)
        self.assertEqual(res_silk.active_eda_sessions[0]["sessionId"], "sess-live-1")
        self.assertFalse(res_silk.rebuild_pour_recommended)
        self.assertTrue(any("Ctrl+S" in w for w in res_silk.warnings))
        self.assertFalse(any("重建铺铜" in w for w in res_silk.warnings))

        # 2) Direct Epcb2Writer: copper LINE edit triggers BOTH Ctrl+S overwrite & Shift+B pour-rebuild warnings
        w_line = Epcb2Writer(pcb_file)
        line_id = w_line.list_records("LINE")[0][1]
        w_line.update_record("LINE", line_id, {"width": 10.0})
        res_line = w_line.commit(validate=False, cli=_OpenSessionCliStub(), allow_active_session=True)  # type: ignore[arg-type]
        self.assertEqual(len(res_line.active_eda_sessions), 1)
        self.assertTrue(res_line.rebuild_pour_recommended)
        self.assertTrue(any("Ctrl+S" in w for w in res_line.warnings))
        self.assertTrue(any("重建铺铜" in w for w in res_line.warnings))
        self.assertIn("warnings", res_line.to_dict())

        # 3) Offline / no-EDA environment: missing lceda-pro never breaks offline commit
        with mock.patch.object(LcedaCli, "discover_executable", side_effect=FileNotFoundError("no eda")):
            w_off = Epcb2Writer(pcb_file)
            w_off.update_record("ATTR", attr_id, {"angle": 90})
            res_off = w_off.commit(validate=False)
        self.assertTrue(res_off.changed)
        self.assertEqual(res_off.active_eda_sessions, [])

        # 4) Bridge HTTP chamfer preview + real writeback surface active-session & pour-rebuild alerts
        chamfer_dir = self.td_path / "chamfer_open_usb"
        shutil.copytree(SAMPLES_DIR / "usb_hub_board", chamfer_dir)
        matched_live = [
            {
                "sessionId": "sess-live-9",
                "path": str((chamfer_dir / "usb_hub_board.eprj3")).replace("\\", "/"),
                "title": "usb_hub_board",
                "headless": False,
                "origin": "user",
                "status": "alive",
            }
        ]
        with mock.patch("layout_polish.server.app.detect_open_eda_sessions", return_value=matched_live):
            c_prev, _, raw_prev = _http_request(
                self.base_url,
                "/api/run",
                method="POST",
                payload={
                    "command": "chamfer",
                    "project": str(chamfer_dir),
                    # Same options as the execute below: the P0-1 token
                    # binds parameters, so preview must match execution.
                    "options": {"validate": False, "allow_active_session": True},
                    "dry_run": True,
                },
                headers=self._auth_headers(),
            )
        self.assertEqual(c_prev, 200)
        prev = json.loads(raw_prev)
        self.assertEqual(len(prev["result"]["active_eda_sessions"]), 1)
        self.assertTrue(any("Ctrl+S" in n for n in prev["notices"]))

        # P0-1: execute without the preview token is refused, zero writes.
        chamfer_pcb_bytes = (chamfer_dir / "pcb" / "PCB1.epcb2").read_bytes()
        with mock.patch("layout_polish.parser.epcb2_writer.detect_open_eda_sessions", return_value=matched_live):
            c_n, _, raw_n = _http_request(
                self.base_url,
                "/api/run",
                method="POST",
                payload={
                    "command": "chamfer",
                    "project": str(chamfer_dir),
                    "options": {"validate": False, "allow_active_session": True},
                    "dry_run": False,
                },
                headers=self._auth_headers(),
            )
        self.assertEqual(c_n, 200)
        refused = json.loads(raw_n)
        self.assertEqual(refused["result"]["error_code"], "AUTHORIZATION_TOKEN_MISSING")
        self.assertEqual((chamfer_dir / "pcb" / "PCB1.epcb2").read_bytes(), chamfer_pcb_bytes)

        with mock.patch("layout_polish.parser.epcb2_writer.detect_open_eda_sessions", return_value=matched_live):
            c_wb, _, raw_wb = _http_request(
                self.base_url,
                "/api/run",
                method="POST",
                payload={
                    "command": "chamfer",
                    "project": str(chamfer_dir),
                    "options": {
                        "validate": False,
                        "allow_active_session": True,
                        "execution_token": prev["result"]["execution_token"],
                    },
                    "dry_run": False,
                },
                headers=self._auth_headers(),
            )
        self.assertEqual(c_wb, 200)
        wb_resp = json.loads(raw_wb)
        wb_info = wb_resp["result"]["boards"][0]["writeback"]
        self.assertTrue(wb_info["changed"])
        self.assertTrue(wb_info["rebuild_pour_recommended"])
        self.assertEqual(len(wb_info["active_eda_sessions"]), 1)
        self.assertTrue(any("Ctrl+S" in w for w in wb_info["warnings"]))
        self.assertTrue(any("重建铺铜" in w for w in wb_info["warnings"]))
        self.assertTrue(any("Ctrl+S" in n for n in wb_resp["notices"]))
        self.assertTrue(any("重建铺铜" in n for n in wb_resp["notices"]))

    def test_bridge_lifecycle_status_and_graceful_stop(self) -> None:
        # Use a separate ephemeral server & isolated state dir so tearDown doesn't race with stop_bridge
        temp_state_dir = self.td_path / "ephemeral_state"
        temp_httpd = create_server(
            "127.0.0.1",
            0,
            backend=BridgeBackend(samples_dirs=[SAMPLES_DIR]),
            state_dir=temp_state_dir,
        )
        tport = temp_httpd.server_address[1]
        tthread = threading.Thread(target=temp_httpd.serve_forever, daemon=True)
        tthread.start()
        try:
            st_file = bridge_state_file(tport, state_dir=temp_state_dir)
            self.assertTrue(st_file.is_file())
            st_data = read_bridge_state(tport, state_dir=temp_state_dir)
            self.assertIsNotNone(st_data)
            assert st_data is not None
            self.assertEqual(st_data["token"], temp_httpd.session_token)

            st1 = bridge_status("127.0.0.1", tport)
            self.assertTrue(st1["running"])
            self.assertEqual(st1["version"], __version__)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["bridge", "status", "--port", str(tport)])
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(buf.getvalue())["running"])

            # Wrong token must fail to stop the bridge
            bad_stop = stop_bridge("127.0.0.1", tport, token="invalid-tok", state_dir=temp_state_dir)
            self.assertFalse(bad_stop["ok"])
            self.assertTrue(bridge_status("127.0.0.1", tport)["running"])

            # Valid stop reads token from restricted local state file and cleans it up
            stopped = stop_bridge("127.0.0.1", tport, state_dir=temp_state_dir)
            self.assertTrue(stopped["ok"])
            self.assertTrue(stopped["stopped"])
            self.assertFalse(bridge_status("127.0.0.1", tport)["running"])
            self.assertFalse(st_file.exists())
        finally:
            tthread.join(timeout=3)
            temp_httpd.server_close()

    def test_write_bridge_state_permission_error_fails_fast(self) -> None:
        # Regression: tempfile.mkstemp retries PermissionError on Windows
        # when the directory looks writable. Security software denying a
        # frozen exe under %LOCALAPPDATA% therefore spun CPU before the
        # Studio window appeared. The UUID temp name must fail immediately.
        with mock.patch(
            "layout_polish.server.lifecycle.os.open",
            side_effect=PermissionError("denied"),
        ) as m_open:
            with self.assertRaises(PermissionError):
                write_bridge_state(
                    "127.0.0.1",
                    8765,
                    "token-for-test",
                    state_dir=self.td_path / "denied_state",
                )
        self.assertEqual(m_open.call_count, 1)

    def test_create_server_continues_when_state_file_write_denied(self) -> None:
        with mock.patch(
            "layout_polish.server.app.write_bridge_state",
            side_effect=PermissionError("denied"),
        ):
            httpd = create_server(
                "127.0.0.1",
                0,
                backend=BridgeBackend(samples_dirs=[SAMPLES_DIR]),
                state_dir=self.td_path / "denied_state",
            )
        try:
            self.assertIsNone(httpd.state_file)
            self.assertGreater(httpd.server_address[1], 0)
        finally:
            httpd.server_close()

    def test_protocol_uri_parsing_and_dispatch(self) -> None:
        self.assertEqual(parse_bridge_uri("layoutpolish://start"), ("start", 8765))
        self.assertEqual(parse_bridge_uri("layoutpolish://start?port=9123"), ("start", 9123))
        self.assertEqual(parse_bridge_uri("layoutpolish://stop?port=8765"), ("stop", 8765))
        self.assertEqual(parse_bridge_uri("layoutpolish:status?port=8888"), ("status", 8888))

        for bad in (
            "http://127.0.0.1:8765/start",
            "layoutpolish://exec?cmd=calc",
            "layoutpolish://start?port=80",
            "layoutpolish://start?port=abc",
            "layoutpolish://start?port=99999",
        ):
            with self.assertRaises(ValueError):
                parse_bridge_uri(bad)

        cmd = build_protocol_command(Path("C:/python/pythonw.exe"))
        self.assertIn("bridge handle-uri", cmd)
        self.assertIn('"%1"', cmd)

        bad_res = handle_bridge_uri("layoutpolish://evil?port=8765")
        self.assertFalse(bad_res["ok"])

        with mock.patch("layout_polish.server.lifecycle.start_bridge_background") as m_start:
            m_start.return_value = {"ok": True, "running": True, "url": "http://127.0.0.1:9123", "pid": 42}
            res = handle_bridge_uri("layoutpolish://start?port=9123")
        self.assertTrue(res["ok"])
        self.assertEqual(res["action"], "start")
        m_start.assert_called_once_with(host="127.0.0.1", port=9123, lceda_bin=None, open_browser=False)


class TestLcedaCliDiscoveryAndSessions(unittest.TestCase):
    def test_no_hardcoded_personal_directory(self) -> None:
        src_text = Path(lceda_cli.__file__).read_text(encoding="utf-8")
        self.assertNotIn("C:\\软件", src_text)
        self.assertNotIn("软件\\lceda-pro", src_text)

    def test_discover_executable_env_path_registry_and_standard_fallbacks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            exe_name = "lceda-pro.exe" if sys.platform == "win32" else "lceda-pro"
            fake_exe = td_path / exe_name
            fake_exe.write_bytes(b"stub")

            # 1) LCEDA_PRO_BIN pointing to file
            with mock.patch.dict(os.environ, {"LCEDA_PRO_BIN": str(fake_exe), "EASYEDA_PRO_BIN": ""}, clear=False):
                self.assertEqual(LcedaCli.discover_executable(), str(fake_exe))

            # 2) LCEDA_PRO_BIN pointing to install directory
            with mock.patch.dict(os.environ, {"LCEDA_PRO_BIN": str(td_path), "EASYEDA_PRO_BIN": ""}, clear=False):
                self.assertEqual(LcedaCli.discover_executable(), str(fake_exe))

            # 3) LCEDA_PRO_BIN pointing to missing path raises clear FileNotFoundError
            with mock.patch.dict(
                os.environ, {"LCEDA_PRO_BIN": str(td_path / "missing_lceda"), "EASYEDA_PRO_BIN": ""}, clear=False
            ):
                with self.assertRaises(FileNotFoundError) as ctx:
                    LcedaCli.discover_executable()
                self.assertIn("LCEDA_PRO_BIN", str(ctx.exception))

            # 4) PATH discovery via shutil.which
            with mock.patch.dict(os.environ, {"LCEDA_PRO_BIN": "", "EASYEDA_PRO_BIN": ""}, clear=False):
                with mock.patch.object(lceda_cli.shutil, "which", side_effect=[str(fake_exe)]):
                    self.assertEqual(LcedaCli.discover_executable(), str(fake_exe))

            # 5) Windows Registry discovery fallback when PATH has no entry
            with mock.patch.dict(os.environ, {"LCEDA_PRO_BIN": "", "EASYEDA_PRO_BIN": ""}, clear=False):
                with mock.patch.object(lceda_cli.shutil, "which", return_value=None):
                    with mock.patch.object(lceda_cli, "_discover_from_windows_registry", return_value=str(fake_exe)):
                        self.assertEqual(LcedaCli.discover_executable(), str(fake_exe))

            # 6) Standard install path fallback when PATH & registry miss
            with mock.patch.dict(os.environ, {"LCEDA_PRO_BIN": "", "EASYEDA_PRO_BIN": ""}, clear=False):
                with mock.patch.object(lceda_cli.shutil, "which", return_value=None):
                    with mock.patch.object(lceda_cli, "_discover_from_windows_registry", return_value=None):
                        with mock.patch.object(lceda_cli, "_standard_install_candidates", return_value=[str(fake_exe)]):
                            self.assertEqual(LcedaCli.discover_executable(), str(fake_exe))

            # 7) Cross-platform candidate lists contain expected standard roots
            win_cands = lceda_cli._standard_install_candidates("win32")
            mac_cands = lceda_cli._standard_install_candidates("darwin")
            linux_cands = lceda_cli._standard_install_candidates("linux")
            self.assertTrue(any("lceda-pro.exe" in c for c in win_cands))
            self.assertTrue(any("LCEDA-Pro.app" in c for c in mac_cands))
            self.assertTrue(any("/opt/lceda-pro/lceda-pro" == c for c in linux_cands))

            # 8) Registry entry directory parser handles quoted DisplayIcon & UninstallString
            dirs = lceda_cli._dirs_from_registry_entry(
                str(td_path),
                f'"{fake_exe}",0',
                f'"{td_path / "unins000.exe"}" /SILENT',
            )
            self.assertIn(str(td_path), dirs)

    def test_match_active_sessions_normalizes_paths_and_filters_closed(self) -> None:
        board_dir = SAMPLES_DIR / "stm32f405_board"
        manifest = board_dir / "stm32f405_board.eprj3"
        pcb_file = board_dir / "pcb" / "PCB1.epcb2"
        sessions = [
            {"sessionId": "s1", "status": "alive", "path": str(manifest).replace("\\", "/"), "title": "STM32"},
            {"sessionId": "s2", "status": "closed", "path": str(manifest), "title": None},
            {"sessionId": "s3", "status": "alive", "path": None, "title": "Cloud"},
            {"sessionId": "s4", "status": "alive", "path": str(SAMPLES_DIR / "usb_hub_board" / "usb_hub_board.eprj3")},
        ]
        hits = match_active_sessions(sessions, pcb_file)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["sessionId"], "s1")


if __name__ == "__main__":
    unittest.main()
