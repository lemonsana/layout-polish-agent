"""Wheel package-data + clean-venv install smoke (P1-20).

Builds the wheel, asserts every runtime resource is inside it and no
secrets/samples are, then installs it non-editable into a fresh venv
and smokes import + resource lookup + the doctor CLI entry point.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REQUIRED_SUFFIXES = (
    "layout_polish/server/static/index.html",
    "layout_polish/server/static/app.js",
    "layout_polish/server/static/renderers.js",
    "layout_polish/server/static/style.css",
    "layout_polish/studio/web_dist/index.html",
    "layout_polish/examples_manifest.json",
    "layout_polish/onsite/SOP.md",
    "layout_polish/checkers/data/constraint_sheets/mp1584en.json",
    "layout_polish/checkers/data/constraint_sheets/ams1117-3.3.json",
    "layout_polish/checkers/data/constraint_sheets/me6210.json",
)
FORBIDDEN_PARTS = (".env", "samples/", "_raw_epro2", ".epcb2", ".esch2", ".epro2")


def build_wheel(out_dir: Path) -> Path:
    res = subprocess.run(
        [sys.executable, "-m", "pip", "wheel", str(ROOT), "-w", str(out_dir),
         "--no-deps", "--no-build-isolation", "--no-cache-dir", "-q"],
        capture_output=True, text=True, timeout=300,
    )
    if res.returncode != 0:
        raise RuntimeError(
            f"pip wheel failed (rc={res.returncode}): {(res.stderr or res.stdout).strip()[:800]}"
        )
    wheels = sorted(out_dir.glob("*.whl"))
    if len(wheels) != 1:
        raise RuntimeError(f"expected exactly one wheel, got {wheels}")
    return wheels[0]


def inspect_wheel(wheel: Path) -> list[str]:
    with zipfile.ZipFile(wheel) as zf:
        names = zf.namelist()
    problems = [f"missing from wheel: {s}" for s in REQUIRED_SUFFIXES
                if not any(n.endswith(s) for n in names)]
    if not any("studio/web_dist/assets/" in n and n.endswith(".js") for n in names):
        problems.append("missing from wheel: studio web_dist JS asset")
    if not any("studio/web_dist/assets/" in n and n.endswith(".css") for n in names):
        problems.append("missing from wheel: studio web_dist CSS asset")
    for name in names:
        if any(part in name for part in FORBIDDEN_PARTS):
            problems.append(f"forbidden content in wheel: {name}")
    return problems


def venv_smoke(wheel: Path, work: Path) -> None:
    venv = work / "venv"
    subprocess.run([sys.executable, "-m", "venv", str(venv)],
                   check=True, capture_output=True, text=True, timeout=300)
    py = venv / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    subprocess.run([str(py), "-I", "-m", "pip", "install", "--no-index", "--no-deps", "-q", str(wheel)],
                   check=True, capture_output=True, text=True, timeout=300)
    probe = (
        "import layout_polish, pathlib\n"
        "root = pathlib.Path(layout_polish.__file__).parent\n"
        "assert (root/'server/static/index.html').is_file()\n"
        "assert (root/'studio/web_dist/index.html').is_file()\n"
        "assert (root/'onsite/SOP.md').is_file()\n"
        "assert list((root/'checkers/data/constraint_sheets').glob('*.json'))\n"
        "print('venv smoke ok', layout_polish.__version__)\n"
    )
    out = subprocess.run([str(py), "-I", "-c", probe], check=True,
                         capture_output=True, text=True, timeout=120)
    print(out.stdout.strip())
    # Doctor entry point must run; without lceda-pro it reports
    # LCEDA_NOT_FOUND with a non-zero exit, which is the honest result.
    cli = venv / ("Scripts/layout-polish.exe" if sys.platform == "win32" else "bin/layout-polish")
    doc = subprocess.run([str(cli), "doctor"], capture_output=True, text=True, timeout=120,
                         env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"})
    if "compatibility_matrix" not in doc.stdout:
        raise RuntimeError(f"doctor smoke failed: rc={doc.returncode} out={doc.stdout[:400]}")


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        work = Path(td)
        wheel = build_wheel(work)
        problems = inspect_wheel(wheel)
        if problems:
            for problem in problems:
                print(f"WHEEL CHECK FAILED: {problem}")
            return 1
        print(f"wheel contents OK: {wheel.name}")
        venv_smoke(wheel, work)
    print("wheel install smoke OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
