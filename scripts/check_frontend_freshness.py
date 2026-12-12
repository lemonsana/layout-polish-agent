"""Frontend freshness gate (P2-10).

`frontend-manifest.json` pins SHA-256 of every frontend source and
built artifact (Studio web_dist, server static, plugin iframe and
entry).  Changing a source without rebuilding, or hand-editing an
artifact, makes the check fail until the build is re-run and the
manifest regenerated with ``--write``.  The plugin iframe is also
compared byte-for-byte against a fresh inline build from server
static, so the three frontend copies cannot drift silently.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST_NAME = "frontend-manifest.json"
SOURCE_GLOBS = (
    "studio/src/**/*",
    "studio/index.html",
    "studio/package.json",
    "studio/vite.config.ts",
    "studio/tailwind.config.js",
    "studio/postcss.config.js",
    "studio/tsconfig.json",
    "src/layout_polish/server/static/*",
    "extensions/layout-polish-eext/extension.json",
    "extensions/layout-polish-eext/dist/index.js",
)
ARTIFACT_GLOBS = (
    "src/layout_polish/studio/web_dist/**/*",
    "extensions/layout-polish-eext/iframe/index.html",
)
BUILD_COMMANDS = {
    "studio_web_dist": "cd studio && npm run build",
    "plugin_iframe": "python scripts/build_eext.py --out-dir /tmp/eext --no-refresh-logo",
    "manifest": "python scripts/check_frontend_freshness.py --write",
}


def _collect(root: Path) -> dict[str, str]:
    files: dict[str, str] = {}
    for pattern in (*SOURCE_GLOBS, *ARTIFACT_GLOBS):
        for path in sorted(root.glob(pattern)):
            if path.is_file() and "node_modules" not in path.parts:
                # POSIX separators always: the manifest is committed and
                # checked cross-platform; str() would record backslashes
                # on Windows and false-positive every file as missing.
                rel = path.relative_to(root).as_posix()
                files[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return files


def write_manifest(root: Path = ROOT) -> Path:
    manifest = {"build_commands": BUILD_COMMANDS, "files": _collect(root)}
    out = root / MANIFEST_NAME
    out.write_text(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                   encoding="utf-8", newline="\n")
    return out


def check(root: Path = ROOT) -> list[str]:
    problems: list[str] = []
    manifest_path = root / MANIFEST_NAME
    if not manifest_path.is_file():
        return [f"{MANIFEST_NAME} missing; run scripts/check_frontend_freshness.py --write"]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return [f"{MANIFEST_NAME} invalid JSON: {exc}"]
    # Tolerate a manifest written with Windows separators (pre-fix
    # --write on Windows); keys are compared in POSIX form.
    recorded: dict[str, str] = {
        key.replace("\\", "/"): value
        for key, value in (manifest.get("files") or {}).items()
    }
    current = _collect(root)
    for rel in sorted(set(recorded) | set(current)):
        if rel not in recorded:
            problems.append(f"untracked frontend file (rebuild + --write): {rel}")
        elif rel not in current:
            problems.append(f"frontend file missing (stale manifest): {rel}")
        elif recorded[rel] != current[rel]:
            problems.append(
                f"frontend hash mismatch (stale build or hand-edited artifact): {rel}")
    # Iframe must equal a fresh inline build from server static.
    iframe = root / "extensions/layout-polish-eext/iframe/index.html"
    static_dir = root / "src/layout_polish/server/static"
    if iframe.is_file() and (static_dir / "index.html").is_file():
        sys.path.insert(0, str(root / "src"))
        try:
            from layout_polish.eext_pack import build_standalone_iframe_html

            expected = build_standalone_iframe_html(static_dir=static_dir)
            actual = iframe.read_text(encoding="utf-8").replace("\r\n", "\n")
            if actual != expected:
                problems.append(
                    "plugin iframe drifted from server static; rebuild with "
                    "scripts/build_eext.py")
        except Exception as exc:  # pragma: no cover - defensive
            problems.append(f"iframe freshness check failed to run: {exc}")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true",
                        help="regenerate frontend-manifest.json from current files")
    args = parser.parse_args()
    if args.write:
        print(f"wrote {write_manifest()}")
        return 0
    problems = check()
    if problems:
        for problem in problems:
            print(f"FRONTEND FRESHNESS FAILED: {problem}")
        return 1
    print("frontend freshness OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
