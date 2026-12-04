"""Pure-Python `.eext` packager for the JLCEDA Pro sidebar extension.

Builds a standalone `.eext` zip archive directly from `extensions/lceda-sidebar/`
and `src/layout_polish/server/static/` without requiring Node.js or third-party packages.
"""

from __future__ import annotations

import json
import re
import struct
import zipfile
import zlib
from pathlib import Path

from layout_polish.server.app import STATIC_DIR
from layout_polish.services import REPO_ROOT

EXTENSION_SRC_DIR = REPO_ROOT / "extensions" / "lceda-sidebar"
_UUID_RE = re.compile(r"^[a-z0-9]{32}$")


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)


def generate_logo_png(size: int = 128) -> bytes:
    """Render a minimal 128x128 RGBA PNG logo using only Python stdlib (`zlib` + `struct`)."""
    bg = (30, 30, 32, 255)
    border = (62, 62, 68, 255)
    accent = (24, 144, 255, 255)
    sparkle = (105, 192, 255, 255)
    pad_gold = (232, 184, 96, 255)

    cx = cy = size / 2.0
    radius = size * 0.44
    rows = bytearray()
    for y in range(size):
        rows.append(0)  # PNG filter type 0 (None)
        for x in range(size):
            # Rounded square mask
            dx = max(abs(x - cx) - (radius - 18), 0.0)
            dy = max(abs(y - cy) - (radius - 18), 0.0)
            dist = (dx * dx + dy * dy) ** 0.5
            if dist > 18.5:
                px = (0, 0, 0, 0)
            elif dist > 15.5:
                px = border
            else:
                px = bg
                # 45-degree PCB trace (terracotta)
                u = x / size
                v = y / size
                on_h1 = abs(v - 0.68) < 0.042 and 0.22 <= u <= 0.44
                on_diag = abs((u - 0.44) + (v - 0.68)) < 0.055 and 0.43 <= u <= 0.68 and 0.42 <= v <= 0.69
                on_h2 = abs(v - 0.44) < 0.042 and 0.67 <= u <= 0.78
                if on_h1 or on_diag or on_h2:
                    px = accent
                # Two circular pads at trace ends
                d1 = ((u - 0.24) ** 2 + (v - 0.68) ** 2) ** 0.5
                d2 = ((u - 0.76) ** 2 + (v - 0.44) ** 2) ** 0.5
                if d1 < 0.085 or d2 < 0.085:
                    px = pad_gold if (d1 > 0.038 and d2 > 0.038) else bg
                # Polish 4-point sparkle in top-left quadrant (sky blue)
                sx, sy = abs(u - 0.34), abs(v - 0.32)
                if (sx < 0.024 and sy < 0.11) or (sy < 0.024 and sx < 0.11) or (sx + sy < 0.065):
                    px = sparkle
            rows.extend(px)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(rows), level=9)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


def build_standalone_iframe_html(default_port: int = 8765) -> str:
    """Inline CSS and JS into a single HTML file safe for JLCEDA Pro IndexedDB iframe loading."""
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    css = (STATIC_DIR / "style.css").read_text(encoding="utf-8")
    renderers_js = (STATIC_DIR / "renderers.js").read_text(encoding="utf-8")
    app_js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")

    html = html.replace(
        '<link rel="stylesheet" href="/static/style.css" />',
        f"<style>\n{css}\n    </style>",
    )
    inlined_scripts = (
        f"<script>window.__LP_DEFAULT_PORT__ = {int(default_port)};</script>\n"
        f"    <script>\n{renderers_js}\n    </script>\n"
        f"    <script>\n{app_js}\n    </script>"
    )
    html = html.replace(
        '<script src="/static/renderers.js"></script>\n    <script src="/static/app.js"></script>',
        inlined_scripts,
    )
    return html


def build_extension(
    output_dir: str | Path = "dist",
    *,
    default_port: int = 8765,
    extension_src: Path | None = None,
) -> Path:
    """Validate and package the JLCEDA Pro sidebar extension into a `.eext` archive."""
    src_dir = Path(extension_src or EXTENSION_SRC_DIR).resolve()
    manifest_path = src_dir / "extension.json"
    entry_js_path = src_dir / "dist" / "index.js"
    logo_path = src_dir / "images" / "logo.png"

    if not manifest_path.is_file():
        raise FileNotFoundError(f"缺少扩展清单文件：{manifest_path}")
    if not entry_js_path.is_file():
        raise FileNotFoundError(f"缺少扩展入口脚本：{entry_js_path}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    uuid = str(manifest.get("uuid", "")).strip()
    if not _UUID_RE.match(uuid) or uuid == "0" * 32:
        raise ValueError(f"extension.json 中的 uuid 非法（需 32 位小写十六进制）：{uuid!r}")

    logo_bytes = logo_path.read_bytes() if logo_path.is_file() else generate_logo_png(128)
    iframe_html = build_standalone_iframe_html(default_port=default_port)

    name = str(manifest.get("name") or "layout-polish-sidebar")
    version = str(manifest.get("version") or "0.1.0")
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = (out_dir / f"{name}_v{version}.eext").resolve()

    entry_js = entry_js_path.read_text(encoding="utf-8").replace("\r\n", "\n")
    entry_js = entry_js.replace("var DEFAULT_PORT = 8765;", f"var DEFAULT_PORT = {int(default_port)};")

    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        zf.writestr("extension.json", manifest_path.read_text(encoding="utf-8").replace("\r\n", "\n"))
        zf.writestr("dist/index.js", entry_js)
        zf.writestr("iframe/index.html", iframe_html.replace("\r\n", "\n"))
        zf.writestr("images/logo.png", logo_bytes)

    return out_path
