"""Tests for the SMT Extended-to-Basic cost advisor and assembly drawing export
(engine + CLI + MCP; Studio HTTP endpoints are covered with the frontend wiring)."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish import cli  # noqa: E402
from layout_polish.checkers.smt_cost import analyze_project_smt_cost  # noqa: E402
from layout_polish.mcp_server import TOOL_SCHEMA_MAP, McpServer  # noqa: E402
from layout_polish.report.assembly_drawing import generate_assembly_drawing  # noqa: E402
from layout_polish.server.app import BridgeBackend, create_server  # noqa: E402
from layout_polish.server.lifecycle import TOKEN_HEADER  # noqa: E402

SAMPLES_DIR = ROOT / "samples"


def _http_request(base_url, path, *, method="GET", payload=None, headers=None):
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


def _log_line(rec_type: str, rec_id: str, ticket: int, inner: dict | None) -> str:
    outer = json.dumps({"type": rec_type, "id": rec_id, "ticket": ticket}, ensure_ascii=False)
    inner_s = json.dumps(inner, ensure_ascii=False) if inner is not None else '""'
    return f"{outer}||{inner_s}|"


def _build_synthetic_t7_epcb2(path: Path) -> Path:
    lines: list[str] = []

    def add_footprint(uuid: str, title: str, pads: list[tuple[str, float, float, float, float]]) -> None:
        lines.append(_log_line("DOCHEAD", "", 1, {"docType": "FOOTPRINT", "uuid": uuid}))
        lines.append(_log_line("META", "META", 1, {"title": title}))
        for idx, (pnum, px, py, pw, ph) in enumerate(pads, start=1):
            lines.append(
                _log_line(
                    "PAD",
                    f"{uuid}_pad_{idx}",
                    1,
                    {
                        "num": pnum,
                        "layerId": 1,
                        "centerX": px,
                        "centerY": py,
                        "defaultPad": {"width": pw, "height": ph},
                    },
                )
            )
        # Body outline on TopSilk (3)
        if pads:
            lines.append(_log_line("LINE", f"{uuid}_outline", 1, {"layerId": 3, "startX": -25, "startY": -15, "endX": 25, "endY": 15, "width": 4}))

    def add_device(uuid: str, fp_uuid: str, attrs: dict[str, str]) -> None:
        lines.append(_log_line("DOCHEAD", "", 1, {"docType": "DEVICE", "uuid": uuid}))
        lines.append(_log_line("META", "META", 1, {"attributes": {"Footprint": fp_uuid, **attrs}}))

    # Footprints: imperial 0402, 0603, 0805, metric 0603(=0201), 4-pin IC, 0-pad QR
    add_footprint("fp_0402", "R0402", [("1", -19.7, 0, 20.0, 22.0), ("2", 19.7, 0, 20.0, 22.0)])
    add_footprint("fp_0603", "C0603", [("1", -27.56, 0, 31.5, 35.4), ("2", 27.56, 0, 31.5, 35.4)])
    add_footprint("fp_0805", "R0805", [("1", -39.37, 0, 42.0, 48.0), ("2", 39.37, 0, 42.0, 48.0)])
    # Metric 0603 = imperial 0201 (~21.6 mil pitch, 11x13 mil pad) intentionally labeled "0603"
    add_footprint("fp_metric0603", "R0603_METRIC", [("1", -10.8, 0, 11.0, 13.0), ("2", 10.8, 0, 11.0, 13.0)])
    add_footprint("fp_ic4", "SOT-23-4", [("1", -20, -20, 16, 20), ("2", 20, -20, 16, 20), ("3", 20, 20, 16, 20), ("4", -20, 20, 16, 20)])
    add_footprint("fp_qr0", "QR_CODE_5X5MM", [])

    add_device(
        "dev_qr",
        "fp_qr0",
        {"Name": "QR_CODE", "Supplier Part": "C990001", "JLCPCB Part Class": "Extended Part"},
    )
    add_device(
        "dev_fid",
        "fp_qr0",
        {"Name": "Fiducial", "Add into BOM": "no", "Supplier Part": "C990002", "JLCPCB Part Class": "Extended Part"},
    )
    add_device(
        "dev_metric_trick",
        "fp_metric0603",
        {
            "Value": "10kΩ",
            "Supplier Footprint": "0603",
            "Supplier Part": "C777777",
            "JLCPCB Part Class": "Extended Part",
        },
    )
    add_device(
        "dev_c_cn_ext",
        "fp_0603",
        {
            "Value": "100nF",
            "Supplier Footprint": "0603",
            "Supplier Part": "C1591",
            "库别": "扩展库",
        },
    )
    add_device(
        "dev_r_0805_ext",
        "fp_0805",
        {
            "Value": "1kΩ ±1%",
            "Supplier Footprint": "0805",
            "Supplier Part": "C888888",
            "JLCPCB Part Class": "Extended Part",
        },
    )
    add_device(
        "dev_r_0402_basic",
        "fp_0402",
        {
            "Value": "10kΩ",
            "Supplier Footprint": "0402",
            "Supplier Part": "C25744",
            "JLCPCB Part Class": "基础库",
        },
    )
    add_device(
        "dev_u1",
        "fp_ic4",
        {"Value": "AMS1117", "Supplier Footprint": "SOT-23-4", "Supplier Part": "C6186", "JLCPCB Part Class": "Basic Part"},
    )
    add_device(
        "dev_d1",
        "fp_0603",
        {"Value": "1N4148", "Supplier Footprint": "0603", "Supplier Part": "C81598", "JLCPCB Part Class": "Basic Part"},
    )

    lines.append(_log_line("DOCHEAD", "", 1, {"docType": "PCB", "uuid": "pcb_t7_test"}))
    lines.append(_log_line("META", "META", 1, {"title": "SyntheticT7Board"}))
    lines.append(_log_line("POLY", "outline1", 1, {"layerId": 11, "path": [[0, 0], [1000, 0], [1000, 800], [0, 800]]}))

    comps = [
        ("c_qr", "QR1", "dev_qr", 1, 100.0, 100.0, 0.0),
        ("c_fid", "FID1", "dev_fid", 1, 150.0, 100.0, 0.0),
        ("c_met", "R_MET", "dev_metric_trick", 1, 250.0, 200.0, 0.0),
        ("c_c1", "C1", "dev_c_cn_ext", 2, 400.0, 300.0, 0.0),
        ("c_c2", "C2", "dev_c_cn_ext", 2, 500.0, 300.0, 45.0),
        ("c_r8", "R1", "dev_r_0805_ext", 1, 350.0, 500.0, 0.0),
        ("c_r4", "R2", "dev_r_0402_basic", 1, 480.0, 500.0, 0.0),
        ("c_u1", "U1", "dev_u1", 1, 700.0, 450.0, 0.0),
        ("c_d1", "D1", "dev_d1", 2, 720.0, 220.0, 90.0),
    ]
    for cid, des, dev_uuid, lid, cx, cy, ang in comps:
        lines.append(_log_line("COMPONENT", cid, 1, {"layerId": lid, "x": cx, "y": cy, "angle": ang, "attrs": {"Device": dev_uuid}}))
        lines.append(_log_line("ATTR", f"attr_des_{cid}", 1, {"parentId": cid, "key": "Designator", "value": des, "layerId": 3 if lid == 1 else 4, "x": cx, "y": cy + 35, "angle": ang, "fontSize": 32, "strokeWidth": 6, "showName": False, "showVal": True}))

    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return path


class TestT7SmtCostAdvisor(unittest.TestCase):
    def test_real_sample_boards_smt_savings(self) -> None:
        stm_res = analyze_project_smt_cost(SAMPLES_DIR / "stm32f405_board")
        self.assertTrue(stm_res["ok"])
        self.assertEqual(stm_res["replaceable_group_count"], 1)
        self.assertEqual(stm_res["estimated_savings_cny"], 20)
        self.assertEqual(stm_res["replaceable_groups"][0]["current_lcsc"], "C1591")
        self.assertEqual(stm_res["replaceable_groups"][0]["recommended_basic"]["lcsc_part"], "C14663")
        self.assertEqual(stm_res["replaceable_groups"][0]["package"], "0603")
        self.assertTrue(any(g["match_kind"] == "NEAR_VALUE" for g in stm_res["conditional_groups"]))

        cur_res = analyze_project_smt_cost(SAMPLES_DIR / "current_0_20ma_board")
        self.assertEqual(cur_res["replaceable_group_count"], 1)
        self.assertEqual(cur_res["estimated_savings_cny"], 20)
        self.assertTrue(any(g["match_kind"] == "PRECISION_REVIEW" for g in cur_res["conditional_groups"]))
        self.assertTrue(any("R16" == s["designator"] for s in cur_res["package_mismatch_skips"]))

        usb_res = analyze_project_smt_cost(SAMPLES_DIR / "usb_hub_board")
        self.assertEqual(usb_res["replaceable_group_count"], 0)
        self.assertEqual(usb_res["estimated_savings_cny"], 0)
        self.assertTrue(any(s["designator"] in ("R5", "R6") for s in usb_res["package_mismatch_skips"]))

    def test_zero_pad_qr_metric_0603_guard_and_bilingual_classes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            epcb = _build_synthetic_t7_epcb2(Path(tmp) / "synthetic_t7.epcb2")
            res = analyze_project_smt_cost(epcb)
            self.assertEqual(res["skipped_zero_pad_count"], 2)
            ignored_des = {item["designator"] for item in res["ignored_marks"]}
            self.assertIn("QR1", ignored_des)
            self.assertIn("FID1", ignored_des)

            # Metric 0603 (= 0201) must NEVER match imperial 0603 Basic Part
            skips = {item["designator"]: item["reason"] for item in res["package_mismatch_skips"]}
            self.assertIn("R_MET", skips)
            self.assertIn("0603", skips["R_MET"])

            # Chinese "扩展库" C1/C2 (0603 100nF) + English "Extended Part" R1 (0805 1k) -> 2 replaceable groups = ¥40
            self.assertEqual(res["replaceable_group_count"], 2)
            self.assertEqual(res["estimated_savings_cny"], 40)
            # Chinese "基础库" R2 (0402 10k C25744) must NOT be counted as replaceable savings
            self.assertGreaterEqual(res["basic_passive_groups"], 1)
            rep_des = {d for g in res["replaceable_groups"] for d in g["designators"]}
            self.assertEqual(rep_des, {"C1", "C2", "R1"})

    def test_cli_and_mcp_smt_cost(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["smt-cost", str(SAMPLES_DIR / "stm32f405_board")])
        self.assertEqual(rc, 0)
        cli_out = json.loads(buf.getvalue())
        self.assertEqual(cli_out["estimated_savings_cny"], 20)

        self.assertIn("analyze_smt_cost", TOOL_SCHEMA_MAP)
        srv = McpServer()
        mcp_out = srv.dispatch_tool("analyze_smt_cost", {"project": str(SAMPLES_DIR / "current_0_20ma_board")})
        self.assertEqual(mcp_out["replaceable_group_count"], 1)
        # Dated static catalog: staleness must be visible in output.
        self.assertEqual(mcp_out["catalog_snapshot_date"], "2026-12-07")
        self.assertIn("not live", mcp_out["catalog_provenance"])
        self.assertEqual(mcp_out["schematic_pairing"], "paired")


class TestT7AssemblyDrawing(unittest.TestCase):
    def test_double_sided_html_and_mirrored_bottom_svg(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            epcb = _build_synthetic_t7_epcb2(tmp_dir / "double_side.epcb2")

            html_res = generate_assembly_drawing(epcb, out=tmp_dir / "asm.html", side="both")
            self.assertTrue(html_res["ok"])
            self.assertEqual(html_res["format"], "html")
            html_text = (tmp_dir / "asm.html").read_text(encoding="utf-8")

            # Offline zero-CDN verification (allow XML namespace URI only)
            self.assertNotIn("https://", html_text)
            html_no_xmlns = html_text.replace('xmlns="http://www.w3.org/2000/svg"', "")
            self.assertNotIn("http://", html_no_xmlns)
            # Bottom horizontal mirror + upright counter-compensated text + Pin1 + body + @media print
            self.assertIn("BOTTOM VIEW (MIRRORED)", html_text)
            self.assertIn('data-mirrored="true"', html_text)
            self.assertIn("scale(-1 1)", html_text)
            self.assertIn('data-upright-mirrored="true"', html_text)
            self.assertIn('data-role="pin1-marker"', html_text)
            self.assertIn('class="asm-body"', html_text)
            self.assertIn("@media print", html_text)
            self.assertIn("window.print()", html_text)
            # C1 and C2 share bottom 100nF 0603 group -> grouped BOM
            c_groups = [g for g in html_res["groups"] if g["value_label"] == "100nF"]
            self.assertEqual(len(c_groups), 1)
            self.assertEqual(c_groups[0]["quantity"], 2)
            self.assertEqual(c_groups[0]["designators"], ["C1", "C2"])

            # Standalone mirrored bottom SVG export
            svg_res = generate_assembly_drawing(epcb, out=tmp_dir / "bot.svg", side="bottom", format="svg")
            self.assertEqual(svg_res["format"], "svg")
            svg_text = (tmp_dir / "bot.svg").read_text(encoding="utf-8")
            self.assertTrue(svg_text.lstrip().startswith("<svg"))
            self.assertIn('data-side="bottom"', svg_text)
            self.assertIn('data-mirrored="true"', svg_text)
            self.assertIn("BOTTOM VIEW (MIRRORED)", svg_text)
            self.assertIn('data-upright-mirrored="true"', svg_text)

    def test_cli_and_mcp_assembly_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            out_html = tmp_dir / "cli_asm.html"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["assembly", str(SAMPLES_DIR / "stm32f405_board"), "--out", str(out_html)])
            self.assertEqual(rc, 0)
            self.assertTrue(out_html.is_file())
            cli_data = json.loads(buf.getvalue())
            self.assertGreater(cli_data["group_count"], 5)

            self.assertIn("generate_assembly_drawing", TOOL_SCHEMA_MAP)
            srv = McpServer()
            mcp_svg = tmp_dir / "mcp_bot.svg"
            mcp_res = srv.dispatch_tool(
                "generate_assembly_drawing",
                {"project": str(SAMPLES_DIR / "stm32f405_board"), "out": str(mcp_svg), "side": "bottom", "format": "svg"},
            )
            self.assertTrue(mcp_svg.is_file())
            self.assertEqual(mcp_res["format"], "svg")
            self.assertIn("not a manufacturing sign-off", mcp_res["scope"])


class TestT7StudioHttpEndpoints(unittest.TestCase):
    def test_http_smt_cost_and_assembly_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            backend = BridgeBackend(
                samples_dirs=[SAMPLES_DIR],
                report_dir=tmp_dir / "reports",
                studio_workspace_dir=tmp_dir / "ws",
                live_snapshot_dir=tmp_dir / "live",
            )
            httpd = create_server("127.0.0.1", 0, backend=backend, write_state=False)
            try:
                base = f"http://127.0.0.1:{httpd.server_address[1]}"
                t = threading.Thread(target=httpd.serve_forever, daemon=True)
                t.start()
                hdrs = {TOKEN_HEADER: httpd.session_token}

                # Token required.
                st, _, _ = _http_request(
                    base, "/api/studio/smt-cost", method="POST",
                    payload={"project": str(SAMPLES_DIR / "stm32f405_board")},
                )
                self.assertEqual(st, 401)

                st, _, body = _http_request(
                    base, "/api/studio/smt-cost", method="POST",
                    payload={"project": str(SAMPLES_DIR / "stm32f405_board")},
                    headers=hdrs,
                )
                self.assertEqual(st, 200)
                data = json.loads(body.decode("utf-8"))
                self.assertEqual(data["estimated_savings_cny"], 20)
                self.assertEqual(data["catalog_snapshot_date"], "2026-12-07")

                st, _, body = _http_request(
                    base, "/api/studio/assembly-export", method="POST",
                    payload={"project": str(SAMPLES_DIR / "stm32f405_board"),
                             "side": "bottom", "format": "svg"},
                    headers=hdrs,
                )
                self.assertEqual(st, 200)
                exp = json.loads(body.decode("utf-8"))
                self.assertEqual(exp["format"], "svg")
                # Export lands in the report dir, never the project dir.
                # Compare resolved paths: Windows 8.3 short paths (e.g. RUNNER~1)
                # resolve to long paths inside BridgeBackend/services.
                self.assertEqual(
                    Path(exp["output_path"]).resolve().parent,
                    (tmp_dir / "reports").resolve(),
                )

                st, resp_hdrs, svg_bytes = _http_request(
                    base, exp["download_url"], headers=hdrs,
                )
                self.assertEqual(st, 200)
                self.assertIn("image/svg+xml", resp_hdrs.get("Content-Type", ""))
                self.assertIn("attachment;", resp_hdrs.get("Content-Disposition", ""))
                self.assertIn(b"BOTTOM VIEW (MIRRORED)", svg_bytes)
            finally:
                httpd.shutdown()
                httpd.server_close()
                backend.cleanup()


if __name__ == "__main__":
    unittest.main()
