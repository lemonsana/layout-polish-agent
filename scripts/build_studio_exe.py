"""Build a double-click, zero-console Windows executable (`dist/LayoutPolishStudio.exe`).

Uses PyInstaller (`--windowed --noconsole --onefile`) and a pure-Python PNG-to-ICO
wrapper around `extensions/layout-polish-eext/images/logo.png` (zero Pillow dependency).
"""

from __future__ import annotations

import argparse
import os
import shutil
import struct
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LOGO_PNG = REPO_ROOT / "extensions" / "layout-polish-eext" / "images" / "logo.png"
PUBLIC_SAMPLE_BOARDS = ("stm32f405_board", "current_0_20ma_board", "usb_hub_board")


def png_to_ico(png_path: Path, ico_path: Path) -> Path:
    """Wrap a PNG image (e.g. 256x256) inside a valid Windows `.ico` container."""
    png_bytes = png_path.read_bytes()
    if len(png_bytes) < 24 or png_bytes[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError(f"非合法 PNG 文件：{png_path}")
    width, height = struct.unpack(">II", png_bytes[16:24])
    w_byte = 0 if width >= 256 else width
    h_byte = 0 if height >= 256 else height

    # ICONDIR (reserved=0, type=1 icon, count=1) + ICONDIRENTRY (16 bytes) + raw PNG
    icondir = struct.pack("<HHH", 0, 1, 1)
    entry = struct.pack(
        "<BBBBHHII",
        w_byte,
        h_byte,
        0,      # color count
        0,      # reserved
        1,      # color planes
        32,     # bits per pixel
        len(png_bytes),
        6 + 16, # image data offset
    )
    ico_path.parent.mkdir(parents=True, exist_ok=True)
    ico_path.write_bytes(icondir + entry + png_bytes)
    return ico_path


def check_pe_gui_subsystem(exe_path: Path) -> int:
    """Read Windows PE OptionalHeader.Subsystem (`2` = GUI without console, `3` = CUI)."""
    with exe_path.open("rb") as fh:
        dos_header = fh.read(64)
        if len(dos_header) < 64 or dos_header[:2] != b"MZ":
            raise ValueError(f"非有效 PE 文件：{exe_path}")
        pe_offset = struct.unpack("<I", dos_header[0x3C:0x40])[0]
        fh.seek(pe_offset)
        pe_sig = fh.read(4)
        if pe_sig != b"PE\x00\x00":
            raise ValueError(f"PE 头签名无效：{exe_path}")
        fh.seek(20, os.SEEK_CUR)  # skip COFF FileHeader (20 bytes)
        opt_hdr = fh.read(72)
        if len(opt_hdr) < 70:
            raise ValueError("PE OptionalHeader 不完整")
        magic = struct.unpack("<H", opt_hdr[:2])[0]
        if magic not in (0x10B, 0x20B):
            raise ValueError(f"未知 PE OptionalHeader magic: {hex(magic)}")
        return int(struct.unpack("<H", opt_hdr[68:70])[0])


def stage_public_samples(staging_dir: Path) -> Path:
    """Copy only sanitized public `.eprj3` sample boards into `staging_dir` (never `_raw_epro2`)."""
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)
    src_samples = REPO_ROOT / "samples"
    for board in PUBLIC_SAMPLE_BOARDS:
        src_board = src_samples / board
        if src_board.is_dir():
            shutil.copytree(
                src_board,
                staging_dir / board,
                ignore=shutil.ignore_patterns(".layout_polish_backups", "*.bak"),
            )
    return staging_dir


def build_studio_exe(
    *,
    skip_frontend_build: bool = False,
    onedir: bool = False,
    name: str = "LayoutPolishStudio",
) -> Path:
    if not skip_frontend_build:
        studio_dir = REPO_ROOT / "studio"
        npm_cmd = "npm.cmd" if os.name == "nt" else "npm"
        subprocess.run([npm_cmd, "run", "build"], cwd=str(studio_dir), check=True)

    web_dist = REPO_ROOT / "src" / "layout_polish" / "studio" / "web_dist"
    if not (web_dist / "index.html").is_file():
        raise FileNotFoundError(f"未找到前端构建产物：{web_dist / 'index.html'}")

    build_dir = REPO_ROOT / "build" / "pyinstaller_studio"
    build_dir.mkdir(parents=True, exist_ok=True)

    ico_path = png_to_ico(DEFAULT_LOGO_PNG, build_dir / "studio.ico")
    staged_samples = stage_public_samples(build_dir / "exe_samples")

    entry_script = build_dir / "studio_exe_entry.py"
    entry_script.write_text(
        "from __future__ import annotations\n"
        "from layout_polish.studio.launcher import launch_studio\n"
        "if __name__ == '__main__':\n"
        "    launch_studio(use_browser=False)\n",
        encoding="utf-8",
        newline="\n",
    )

    sep = ";" if os.name == "nt" else ":"
    dist_dir = REPO_ROOT / "dist"
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--windowed",
        "--noconsole",
        "--onedir" if onedir else "--onefile",
        "--name",
        name,
        "--icon",
        str(ico_path),
        "--distpath",
        str(dist_dir),
        "--workpath",
        str(build_dir / "work"),
        "--specpath",
        str(build_dir),
        "--paths",
        str(REPO_ROOT / "src"),
        "--add-data",
        f"{web_dist}{sep}layout_polish/studio/web_dist",
        "--add-data",
        f"{staged_samples}{sep}samples",
        "--collect-submodules",
        "webview",
        "--collect-data",
        "webview",
        "--collect-all",
        "clr_loader",
        "--collect-all",
        "pythonnet",
        "--hidden-import",
        "clr",
        "--hidden-import",
        "pythonnet",
        str(entry_script),
    ]
    subprocess.run(cmd, cwd=str(REPO_ROOT), check=True)

    out_exe = (dist_dir / name / f"{name}.exe") if onedir else (dist_dir / f"{name}.exe")
    if not out_exe.is_file():
        raise FileNotFoundError(f"打包完成但未找到目标可执行文件：{out_exe}")
    subsystem = check_pe_gui_subsystem(out_exe)
    if subsystem != 2:
        raise RuntimeError(f"可执行文件非 Windows GUI 子系统（期望 2，实际 {subsystem}）")
    size_mb = out_exe.stat().st_size / (1024 * 1024)
    print(f"[build_studio_exe] OK: {out_exe} ({size_mb:.1f} MB, PE Subsystem={subsystem} GUI)")
    return out_exe


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="打包零黑框双击运行的 LayoutPolishStudio.exe")
    parser.add_argument("--skip-frontend-build", action="store_true", help="跳过 studio/ npm run build")
    parser.add_argument("--onedir", action="store_true", help="生成目录版而非单文件 exe")
    parser.add_argument("--name", default="LayoutPolishStudio", help="输出文件名（默认 LayoutPolishStudio）")
    args = parser.parse_args(argv)
    build_studio_exe(
        skip_frontend_build=args.skip_frontend_build,
        onedir=args.onedir,
        name=args.name,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
