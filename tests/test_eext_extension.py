"""Tests for authentic JLCEDA Pro silkscreen icon rendering and v0.9 `.eext` packaging."""

from __future__ import annotations

import io
import json
import re
import struct
import sys
import tempfile
import unittest
import zipfile
import zlib
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.cli import main as cli_main  # noqa: E402
from layout_polish.eext_pack import (  # noqa: E402
    DEFAULT_EXTENSION_SRC,
    PCB_BG_RGB,
    TOP_SILK_HEX,
    TOP_SILK_RGB,
    build_eext,
    generate_silkscreen_logo_png,
    generate_silkscreen_logo_svg,
)


def _decode_png_rgba(data: bytes) -> tuple[int, int, list[tuple[int, int, int, int]]]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    pos = 8
    width = height = 0
    idat_chunks: list[bytes] = []
    while pos < len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        tag = data[pos + 4 : pos + 8]
        chunk_data = data[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if tag == b"IHDR":
            width, height, bit_depth, color_type = struct.unpack(">IIBB", chunk_data[:10])
            assert bit_depth == 8 and color_type == 6
        elif tag == b"IDAT":
            idat_chunks.append(chunk_data)
        elif tag == b"IEND":
            break
    raw = zlib.decompress(b"".join(idat_chunks))
    stride = 1 + width * 4
    pixels: list[tuple[int, int, int, int]] = []
    for y in range(height):
        row_start = y * stride
        assert raw[row_start] == 0
        for x in range(width):
            px_idx = row_start + 1 + x * 4
            pixels.append(tuple(raw[px_idx : px_idx + 4]))  # type: ignore[arg-type]
    return width, height, pixels


class TestEextExtensionAndIcon(unittest.TestCase):
    def test_silkscreen_logo_png_and_svg_colors_and_geometry(self) -> None:
        svg = generate_silkscreen_logo_svg(256)
        self.assertIn(TOP_SILK_HEX, svg)
        self.assertIn("<path", svg)

        png = generate_silkscreen_logo_png(256)
        w, h, pixels = _decode_png_rgba(png)
        self.assertEqual((w, h), (256, 256))
        rgb_set = {(r, g, b) for r, g, b, a in pixels if a > 200}
        self.assertIn(TOP_SILK_RGB, rgb_set)
        self.assertIn(PCB_BG_RGB, rgb_set)
        self.assertEqual(pixels[0][3], 0)

    def test_build_eext_and_cli_claudian_popup_contract(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_path = build_eext(
                output_dir=td,
                extension_src=DEFAULT_EXTENSION_SRC,
                default_port=9123,
                refresh_logo=False,
                sync_iframe=False,
            )
            self.assertTrue(out_path.is_file())
            self.assertEqual(out_path.name, "layout-polish-agent_v0.9.0.eext")

            with zipfile.ZipFile(out_path, "r") as zf:
                names = set(zf.namelist())
                self.assertEqual(
                    names,
                    {"extension.json", "dist/index.js", "iframe/index.html", "images/logo.png", "images/logo.svg"},
                )
                manifest_raw = zf.read("extension.json").decode("utf-8")
                manifest = json.loads(manifest_raw)
                self.assertEqual(manifest["name"], "layout-polish-agent")
                self.assertEqual(manifest["displayName"], "LayoutPolish Agent")
                self.assertEqual(manifest["uuid"], "7c4e8a2f1d9b4e30a6f5c2d8b1e490a3")
                self.assertEqual(manifest["version"], "0.9.0")
                self.assertTrue({"home", "sch", "pcb"}.issubset(manifest["headerMenus"].keys()))
                self.assertNotIn("侧边栏", manifest_raw)
                self.assertNotIn("toggleSidebar", manifest_raw)

                index_js = zf.read("dist/index.js").decode("utf-8")
                iframe_html = zf.read("iframe/index.html").decode("utf-8")
                self.assertNotIn("\r\n", index_js)
                self.assertNotIn("\r\n", iframe_html)
                self.assertNotIn("侧边栏", index_js)
                self.assertNotIn("侧边栏", iframe_html)
                self.assertNotIn("closeRightPanel", index_js)
                self.assertNotIn("install-autostart", index_js)
                self.assertNotIn("install-autostart", iframe_html)

                self.assertIn("edaEsbuildExportName", index_js)
                self.assertIn("var DEFAULT_PORT = 9123;", index_js)
                self.assertIn("openWorkbench", index_js)
                self.assertIn("startBridge", index_js)
                self.assertIn("quickPcbScan", index_js)
                self.assertIn("checkBridge", index_js)
                self.assertIn("layoutpolish://start", index_js)
                self.assertIn("layoutpolish://", iframe_html)
                self.assertIn("btn-start-bridge", iframe_html)
                self.assertIn("maximizeButton: true", index_js)
                self.assertIn("minimizeButton: true", index_js)
                self.assertIn("/api/auth/handshake", index_js)
                self.assertIn("X-LayoutPolish-Client", index_js)
                self.assertIn("lp_v08_session_token", index_js)
                self.assertIn("beginCommandGroup", index_js)
                self.assertIn("commitCommandGroup", index_js)
                self.assertIn("rollbackCommandGroup", index_js)
                self.assertIn("rebuildAllCopperRegions", index_js)
                self.assertIn("navigateToCoordinates", index_js)
                self.assertIn("sys_MessageBus.rpcService", index_js)

                # Every registered menu function must be exported by dist/index.js
                for env_menus in manifest["headerMenus"].values():
                    for top in env_menus:
                        for item in top.get("menuItems", []):
                            fn = item["registerFn"]
                            self.assertRegex(index_js, rf"\b{re.escape(fn)}\s*:")

                # Inlined Claudian UI safe for IndexedDB iframe loading + token auth + writeback alerts
                self.assertIn("window.__LP_DEFAULT_PORT__ = 9123;", iframe_html)
                self.assertNotIn("/static/style.css", iframe_html)
                self.assertNotIn("/static/app.js", iframe_html)
                self.assertNotIn("/static/renderers.js", iframe_html)
                self.assertIn("LayoutPolish", iframe_html)
                self.assertIn("pin-labels", iframe_html)
                self.assertIn("eval-models", iframe_html)
                self.assertIn("bridge start", iframe_html)
                self.assertIn("X-LayoutPolish-Token", iframe_html)
                self.assertIn("/api/auth/handshake", iframe_html)
                self.assertIn("input-session-token", iframe_html)
                self.assertIn("renderWriteBackAlerts", iframe_html)
                self.assertIn("Ctrl+S", iframe_html)
                self.assertIn("重建铺铜", iframe_html)
                self.assertIn("当前画布（实时直连）", iframe_html)
                self.assertIn("应用到当前画布（支持 Ctrl+Z 撤销）", iframe_html)
                self.assertIn("/api/live/snapshot", iframe_html)
                self.assertIn("navigateToCoordinates", iframe_html)

            # Verify CLI `build-eext` end-to-end
            cli_out_dir = Path(td) / "cli_dist"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["build-eext", "--out-dir", str(cli_out_dir), "--port", "8765", "--no-refresh-logo"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["port"], 8765)
            self.assertTrue(Path(payload["eext_path"]).is_file())


if __name__ == "__main__":
    unittest.main()
