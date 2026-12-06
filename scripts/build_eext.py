"""Build the v0.9 `.eext` extension package with Live Canvas Mode, inlined Claudian UI and authentic JLCEDA Pro silkscreen icon.

Usage:
    python scripts/build_eext.py
    python scripts/build_eext.py --out-dir dist --port 8765
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from layout_polish.eext_pack import DEFAULT_EXTENSION_SRC, build_eext  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="build_eext.py",
        description="打包 LayoutPolish Agent v0.9 嘉立创 EDA 扩展（.eext）并内联交互工作台与同款丝印图标",
    )
    parser.add_argument("--out-dir", default="dist", help="输出 .eext 目录（默认 dist/）")
    parser.add_argument("--port", type=int, default=8765, help="默认连接的本地桥接端口（默认 8765）")
    parser.add_argument("--no-refresh-logo", action="store_true", help="保留现有 images/logo.png 不重新渲染")
    parser.add_argument("--no-sync-iframe", action="store_true", help="不写回更新 extensions/layout-polish-eext/iframe/index.html")
    args = parser.parse_args(argv)

    out_path = build_eext(
        output_dir=args.out_dir,
        extension_src=DEFAULT_EXTENSION_SRC,
        default_port=args.port,
        refresh_logo=not args.no_refresh_logo,
        sync_iframe=not args.no_sync_iframe,
    )
    logo_png = DEFAULT_EXTENSION_SRC / "images" / "logo.png"
    logo_svg = DEFAULT_EXTENSION_SRC / "images" / "logo.svg"
    payload = {
        "ok": True,
        "eext_path": str(out_path),
        "size_bytes": out_path.stat().st_size,
        "port": args.port,
        "logo_png": str(logo_png),
        "logo_svg": str(logo_svg),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
