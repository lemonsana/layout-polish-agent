"""Pure-Python `.eext` packager and authentic JLCEDA Pro PCB silkscreen icon renderer.

Uses the exact `default` vector stroke glyph polylines and `#FFCC00` (`TopSilkLayer`)
color extracted from JLCEDA Pro (`pcb.js`), with zero third-party dependencies.
"""

from __future__ import annotations

import json
import math
import re
import struct
import zipfile
import zlib
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_EXTENSION_SRC = _REPO_ROOT / "extensions" / "layout-polish-eext"
DEFAULT_STATIC_DIR = Path(__file__).resolve().parent / "server" / "static"
_UUID_RE = re.compile(r"^[a-z0-9]{32}$")

# Authentic JLCEDA Pro TopSilkLayer (layer 3) color: 16763904 -> #FFCC00
TOP_SILK_RGB: tuple[int, int, int] = (255, 204, 0)
TOP_SILK_HEX = "#FFCC00"
PCB_BG_RGB: tuple[int, int, int] = (20, 24, 31)
PCB_BG_HEX = "#14181F"
PCB_GRID_RGB: tuple[int, int, int] = (29, 36, 48)
PCB_GRID_HEX = "#1D2430"
PCB_BORDER_RGB: tuple[int, int, int] = (46, 55, 70)
PCB_BORDER_HEX = "#2E3746"

# Exact JLCEDA Pro `default` vector stroke font polylines (y=0 bottom, y=21 cap height).
JLCEDA_PCB_STROKE_GLYPHS: dict[str, tuple[float, list[list[tuple[float, float]]]]] = {
    "R": (
        19.0,
        [
            [(4, 21), (4, 0)],
            [(4, 21), (13, 21), (16, 20), (17, 19), (18, 17), (18, 15), (17, 13), (16, 12), (13, 11), (4, 11)],
            [(11, 11), (18, 0)],
        ],
    ),
    "C": (
        18.5,
        [
            [
                (18, 16),
                (17, 18),
                (15, 20),
                (13, 21),
                (9, 21),
                (7, 20),
                (5, 18),
                (4, 16),
                (3, 13),
                (3, 8),
                (4, 5),
                (5, 3),
                (7, 1),
                (9, 0),
                (13, 0),
                (15, 1),
                (17, 3),
                (18, 5),
            ]
        ],
    ),
    "1": (
        16.0,
        [
            [(6, 17), (8, 18), (11, 21), (11, 0)],
        ],
    ),
}


def _layout_text_segments(
    text: str,
    *,
    x0: float,
    y_top: float,
    scale: float,
) -> list[tuple[float, float, float, float]]:
    """Convert ``text`` into top-down 2D line segments using JLCEDA Pro stroke glyphs."""
    segments: list[tuple[float, float, float, float]] = []
    cursor_x = x0
    for ch in text:
        advance, strokes = JLCEDA_PCB_STROKE_GLYPHS[ch]
        for poly in strokes:
            for i in range(len(poly) - 1):
                gx1, gy1 = poly[i]
                gx2, gy2 = poly[i + 1]
                px1 = cursor_x + gx1 * scale
                py1 = y_top + (21.0 - gy1) * scale
                px2 = cursor_x + gx2 * scale
                py2 = y_top + (21.0 - gy2) * scale
                segments.append((px1, py1, px2, py2))
        cursor_x += advance * scale
    return segments


def _layout_icon_primitives(size: int) -> tuple[list[tuple[float, float, float, float]], list[tuple[float, float, float, float]], float]:
    """Compute pixel-space stroke segments for overlapping ``R1`` and ``C1``."""
    scale = size * (0.37 / 21.0)
    stroke_w = max(2.0, size * 0.048)
    r1_segs = _layout_text_segments("R1", x0=size * 0.115, y_top=size * 0.165, scale=scale)
    c1_segs = _layout_text_segments("C1", x0=size * 0.275, y_top=size * 0.435, scale=scale)
    return r1_segs, c1_segs, stroke_w


def generate_silkscreen_logo_svg(size: int = 256) -> str:
    """Render overlapping yellow ``R1`` and ``C1`` in authentic JLCEDA Pro PCB stroke font as SVG."""
    r1_segs, c1_segs, stroke_w = _layout_icon_primitives(size)
    radius = round(size * 0.18, 2)
    border_w = max(1.5, round(size * 0.018, 2))
    inset = border_w / 2.0
    grid_step = max(12.0, size / 8.0)

    def _polylines_d(segs: list[tuple[float, float, float, float]]) -> str:
        return " ".join(f"M {x1:.2f} {y1:.2f} L {x2:.2f} {y2:.2f}" for x1, y1, x2, y2 in segs)

    grid_lines: list[str] = []
    pos = grid_step
    while pos < size - 1:
        grid_lines.append(f'<line x1="{pos:.1f}" y1="0" x2="{pos:.1f}" y2="{size}"/>')
        grid_lines.append(f'<line x1="0" y1="{pos:.1f}" x2="{size}" y2="{pos:.1f}"/>')
        pos += grid_step

    r1_d = _polylines_d(r1_segs)
    c1_d = _polylines_d(c1_segs)
    halo_w = stroke_w + max(2.0, size * 0.022)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" viewBox="0 0 {size} {size}">\n'
        f'  <defs>\n'
        f'    <clipPath id="pcb-clip">\n'
        f'      <rect x="{inset:.2f}" y="{inset:.2f}" width="{size - border_w:.2f}" height="{size - border_w:.2f}" rx="{radius}" ry="{radius}"/>\n'
        f'    </clipPath>\n'
        f'  </defs>\n'
        f'  <g clip-path="url(#pcb-clip)">\n'
        f'    <rect width="{size}" height="{size}" fill="{PCB_BG_HEX}"/>\n'
        f'    <g stroke="{PCB_GRID_HEX}" stroke-width="1" opacity="0.85">\n'
        f'      {" ".join(grid_lines)}\n'
        f'    </g>\n'
        f'    <path d="{r1_d}" fill="none" stroke="{TOP_SILK_HEX}" stroke-width="{stroke_w:.2f}" stroke-linecap="round" stroke-linejoin="round"/>\n'
        f'    <path d="{c1_d}" fill="none" stroke="{PCB_BG_HEX}" stroke-width="{halo_w:.2f}" stroke-linecap="round" stroke-linejoin="round" opacity="0.45"/>\n'
        f'    <path d="{c1_d}" fill="none" stroke="{TOP_SILK_HEX}" stroke-width="{stroke_w:.2f}" stroke-linecap="round" stroke-linejoin="round"/>\n'
        f'  </g>\n'
        f'  <rect x="{inset:.2f}" y="{inset:.2f}" width="{size - border_w:.2f}" height="{size - border_w:.2f}" rx="{radius}" ry="{radius}" '
        f'fill="none" stroke="{PCB_BORDER_HEX}" stroke-width="{border_w:.2f}"/>\n'
        f'</svg>\n'
    )


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)


def _dist_to_segment(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    dx = x2 - x1
    dy = y2 - y1
    len_sq = dx * dx + dy * dy
    if len_sq <= 1e-9:
        return math.hypot(px - x1, py - y1)
    t = ((px - x1) * dx + (py - y1) * dy) / len_sq
    if t < 0.0:
        t = 0.0
    elif t > 1.0:
        t = 1.0
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def _min_seg_dist(px: float, py: float, segs: list[tuple[float, float, float, float]]) -> float:
    best = 1e9
    for x1, y1, x2, y2 in segs:
        d = _dist_to_segment(px, py, x1, y1, x2, y2)
        if d < best:
            best = d
    return best


def _rounded_rect_sdf(px: float, py: float, half: float, corner_r: float) -> float:
    inner = half - corner_r
    qx = max(abs(px) - inner, 0.0)
    qy = max(abs(py) - inner, 0.0)
    return math.hypot(qx, qy) - corner_r


def _blend(dst: tuple[int, int, int], src: tuple[int, int, int], alpha: float) -> tuple[int, int, int]:
    if alpha <= 0.0:
        return dst
    if alpha >= 1.0:
        return src
    inv = 1.0 - alpha
    return (
        int(round(dst[0] * inv + src[0] * alpha)),
        int(round(dst[1] * inv + src[1] * alpha)),
        int(round(dst[2] * inv + src[2] * alpha)),
    )


def generate_silkscreen_logo_png(size: int = 256) -> bytes:
    """Rasterize overlapping yellow ``R1``/``C1`` JLCEDA PCB stroke icon into an RGBA PNG (stdlib only)."""
    r1_segs, c1_segs, stroke_w = _layout_icon_primitives(size)
    half = size / 2.0
    corner_r = size * 0.18
    border_w = max(1.5, size * 0.018)
    stroke_r = stroke_w * 0.5
    halo_r = stroke_r + max(1.0, size * 0.011)
    grid_step = max(12.0, size / 8.0)

    # Precompute 3x3 supersample offsets for crisp anti-aliased edges
    ss_offsets = [(-0.33, -0.33), (0.0, -0.33), (0.33, -0.33), (-0.33, 0.0), (0.0, 0.0), (0.33, 0.0), (-0.33, 0.33), (0.0, 0.33), (0.33, 0.33)]
    inv_ss = 1.0 / len(ss_offsets)

    rows = bytearray()
    for y in range(size):
        rows.append(0)
        py_c = y + 0.5
        for x in range(size):
            px_c = x + 0.5
            # Quick alpha from rounded-rect outer SDF
            sdf = _rounded_rect_sdf(px_c - half, py_c - half, half - 0.5, corner_r)
            if sdf >= 1.0:
                rows.extend((0, 0, 0, 0))
                continue

            # Subtle PCB grid check
            gx = abs((px_c % grid_step) - 0.0)
            gy = abs((py_c % grid_step) - 0.0)
            on_grid = (gx < 0.6 or (grid_step - gx) < 0.6) or (gy < 0.6 or (grid_step - gy) < 0.6)
            base_rgb = _blend(PCB_BG_RGB, PCB_GRID_RGB, 0.85) if on_grid else PCB_BG_RGB

            # Border blend
            if sdf > -border_w - 0.8:
                border_cov = max(0.0, min(1.0, (sdf + border_w + 0.5)))
                base_rgb = _blend(base_rgb, PCB_BORDER_RGB, border_cov)

            # Fast bounding rejection before supersampling strokes
            d_r1_c = _min_seg_dist(px_c, py_c, r1_segs)
            d_c1_c = _min_seg_dist(px_c, py_c, c1_segs)
            if d_r1_c > stroke_r + 1.5 and d_c1_c > halo_r + 1.5:
                rgb = base_rgb
            else:
                acc_r = acc_g = acc_b = 0.0
                for ox, oy in ss_offsets:
                    sx = px_c + ox
                    sy = py_c + oy
                    col = base_rgb
                    if _min_seg_dist(sx, sy, r1_segs) <= stroke_r:
                        col = TOP_SILK_RGB
                    dc = _min_seg_dist(sx, sy, c1_segs)
                    if dc <= halo_r:
                        col = _blend(col, PCB_BG_RGB, 0.45)
                    if dc <= stroke_r:
                        col = TOP_SILK_RGB
                    acc_r += col[0]
                    acc_g += col[1]
                    acc_b += col[2]
                rgb = (int(round(acc_r * inv_ss)), int(round(acc_g * inv_ss)), int(round(acc_b * inv_ss)))

            alpha = int(round(max(0.0, min(1.0, 0.8 - sdf)) * 255.0))
            rows.extend((rgb[0], rgb[1], rgb[2], alpha))

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(rows), level=9)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


def write_icon_assets(images_dir: Path, size: int = 256) -> tuple[Path, Path]:
    """Generate and write ``logo.png`` and ``logo.svg`` into ``images_dir``."""
    images_dir.mkdir(parents=True, exist_ok=True)
    png_path = images_dir / "logo.png"
    svg_path = images_dir / "logo.svg"
    png_path.write_bytes(generate_silkscreen_logo_png(size=size))
    svg_path.write_text(generate_silkscreen_logo_svg(size=size), encoding="utf-8", newline="\n")
    return png_path, svg_path


def build_standalone_iframe_html(
    default_port: int = 8765,
    *,
    static_dir: Path | None = None,
) -> str:
    """Inline CSS and JS into a single HTML file compatible with JLCEDA Pro IndexedDB iframe loading."""
    sdir = Path(static_dir or DEFAULT_STATIC_DIR).resolve()
    html = (sdir / "index.html").read_text(encoding="utf-8").replace("\r\n", "\n")
    css = (sdir / "style.css").read_text(encoding="utf-8").replace("\r\n", "\n")
    renderers_js = (sdir / "renderers.js").read_text(encoding="utf-8").replace("\r\n", "\n")
    app_js = (sdir / "app.js").read_text(encoding="utf-8").replace("\r\n", "\n")

    css_link = '<link rel="stylesheet" href="/static/style.css" />'
    if css_link not in html:
        raise ValueError(f"index.html 缺少样式占位标记：{css_link}")
    html = html.replace(css_link, f"<style>\n{css}\n    </style>")

    js_tags = '<script src="/static/renderers.js"></script>\n    <script src="/static/app.js"></script>'
    if js_tags not in html:
        raise ValueError("index.html 缺少脚本占位标记")
    inlined_scripts = (
        f"<script>window.__LP_DEFAULT_PORT__ = {int(default_port)};</script>\n"
        f"    <script>\n{renderers_js}\n    </script>\n"
        f"    <script>\n{app_js}\n    </script>"
    )
    return html.replace(js_tags, inlined_scripts).replace("\r\n", "\n")


def build_eext(
    output_dir: str | Path = "dist",
    *,
    extension_src: Path | None = None,
    default_port: int = 8765,
    refresh_logo: bool = True,
    sync_iframe: bool = False,
    icon_size: int = 256,
) -> Path:
    """Validate and package the v0.9 `.eext` extension archive with inlined Claudian UI."""
    src_dir = Path(extension_src or DEFAULT_EXTENSION_SRC).resolve()
    manifest_path = src_dir / "extension.json"
    entry_js_path = src_dir / "dist" / "index.js"
    iframe_html_path = src_dir / "iframe" / "index.html"

    if not manifest_path.is_file():
        raise FileNotFoundError(f"缺少扩展清单文件：{manifest_path}")
    if not entry_js_path.is_file():
        raise FileNotFoundError(f"缺少扩展入口脚本：{entry_js_path}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    uuid = str(manifest.get("uuid", "")).strip()
    if not _UUID_RE.match(uuid) or uuid == "0" * 32:
        raise ValueError(f"extension.json 中的 uuid 非法（需 32 位小写十六进制）：{uuid!r}")

    images_dir = src_dir / "images"
    if refresh_logo:
        logo_png_path, logo_svg_path = write_icon_assets(images_dir, size=icon_size)
    else:
        logo_png_path = images_dir / "logo.png"
        logo_svg_path = images_dir / "logo.svg"
        if not logo_png_path.is_file():
            logo_png_path, logo_svg_path = write_icon_assets(images_dir, size=icon_size)

    if (DEFAULT_STATIC_DIR / "index.html").is_file():
        iframe_html = build_standalone_iframe_html(default_port=default_port, static_dir=DEFAULT_STATIC_DIR)
        if sync_iframe:
            iframe_html_path.parent.mkdir(parents=True, exist_ok=True)
            iframe_html_path.write_text(iframe_html, encoding="utf-8", newline="\n")
    elif iframe_html_path.is_file():
        iframe_html = iframe_html_path.read_text(encoding="utf-8").replace("\r\n", "\n")
    else:
        raise FileNotFoundError(f"缺少内联工作台页面：{iframe_html_path}")

    entry_js = entry_js_path.read_text(encoding="utf-8").replace("\r\n", "\n")
    entry_js = entry_js.replace("var DEFAULT_PORT = 8765;", f"var DEFAULT_PORT = {int(default_port)};")

    name = str(manifest.get("name") or "layout-polish-agent")
    version = str(manifest.get("version") or "0.9.0")
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = (out_dir / f"{name}_v{version}.eext").resolve()

    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        zf.writestr("extension.json", manifest_path.read_text(encoding="utf-8").replace("\r\n", "\n"))
        zf.writestr("dist/index.js", entry_js)
        zf.writestr("iframe/index.html", iframe_html)
        zf.writestr("images/logo.png", logo_png_path.read_bytes())
        if logo_svg_path.is_file():
            zf.writestr("images/logo.svg", logo_svg_path.read_text(encoding="utf-8").replace("\r\n", "\n"))

    return out_path
