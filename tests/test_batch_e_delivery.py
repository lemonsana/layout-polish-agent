"""Batch E P2-8/P2-10: update check, delivery docs, frontend freshness."""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

import check_frontend_freshness as freshness  # noqa: E402
from layout_polish.update_check import check_for_update, compare_versions  # noqa: E402


class TestUpdateCheck(unittest.TestCase):
    def test_newer_same_offline(self) -> None:
        newer = check_for_update(current_version="0.9.0",
                                 fetch=lambda u: {"tag_name": "v1.0.0", "html_url": "x"})
        self.assertEqual(newer["status"], "update_available")
        self.assertFalse(newer["auto_update"])
        same = check_for_update(current_version="0.9.0",
                                fetch=lambda u: {"tag_name": "v0.9.0"})
        self.assertEqual(same["status"], "up_to_date")

        def boom(u):
            raise OSError("no network")

        offline = check_for_update(current_version="0.9.0", fetch=boom)
        self.assertEqual(offline["status"], "offline_or_unreachable")
        self.assertEqual(compare_versions("0.9", "0.9.0"), "up_to_date")


class TestDeliveryDocs(unittest.TestCase):
    def test_privacy_upgrade_video_script_honest(self) -> None:
        privacy = (ROOT / "docs/PRIVACY.md").read_text(encoding="utf-8")
        self.assertIn("180 天", privacy)
        self.assertIn("明文", privacy)
        upgrade = (ROOT / "docs/UPGRADE.md").read_text(encoding="utf-8")
        self.assertIn("自动更新", upgrade)
        self.assertIn("无效", upgrade)
        script = (ROOT / "docs/demo-video-script.md").read_text(encoding="utf-8")
        self.assertIn("尚未录制", script)


class TestFrontendFreshness(unittest.TestCase):
    def test_current_tree_fresh(self) -> None:
        self.assertEqual(freshness.check(ROOT), [])

    def test_collect_keys_use_posix_separators(self) -> None:
        # Regression (2026-12-12 Windows run): _collect recorded
        # str(relative_to) keys, i.e. backslashes on Windows, so the
        # gate reported every manifest file missing.  Keys must be
        # POSIX on every platform.
        keys = freshness._collect(ROOT)
        self.assertTrue(keys)
        self.assertFalse([k for k in keys if "\\" in k])

    def test_check_tolerates_backslash_manifest_keys(self) -> None:
        # Simulate a manifest written by the pre-fix Windows --write:
        # same files/hashes, backslash keys.  check() must not
        # false-positive on separator style alone.
        import json

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for rel in (
                "studio/src/App.tsx", "studio/index.html", "studio/package.json",
                "studio/vite.config.ts", "studio/tailwind.config.js",
                "studio/postcss.config.js", "studio/tsconfig.json",
                "src/layout_polish/server/static/index.html",
                "src/layout_polish/server/static/app.js",
                "src/layout_polish/server/static/renderers.js",
                "src/layout_polish/server/static/style.css",
                "src/layout_polish/studio/web_dist/index.html",
                "src/layout_polish/studio/web_dist/assets/index-x.js",
                "extensions/layout-polish-eext/extension.json",
                "extensions/layout-polish-eext/dist/index.js",
                "extensions/layout-polish-eext/iframe/index.html",
            ):
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("x\n", encoding="utf-8")
            for rel in ("src/layout_polish/server/static/index.html",
                        "src/layout_polish/server/static/app.js",
                        "src/layout_polish/server/static/renderers.js",
                        "src/layout_polish/server/static/style.css",
                        "extensions/layout-polish-eext/iframe/index.html"):
                shutil.copyfile(ROOT / rel, root / rel)
            (root / "src/layout_polish/__init__.py").write_text("", encoding="utf-8")
            shutil.copyfile(ROOT / "src/layout_polish/eext_pack.py",
                            root / "src/layout_polish/eext_pack.py")
            manifest_path = freshness.write_manifest(root)
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["files"] = {
                key.replace("/", "\\"): value
                for key, value in manifest["files"].items()
            }
            manifest_path.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8", newline="\n")
            self.assertEqual(freshness.check(root), [])

    def test_mutant_source_and_artifact_caught(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Minimal fixture tree with the required layout.
            for rel in (
                "studio/src/App.tsx", "studio/index.html", "studio/package.json",
                "studio/vite.config.ts", "studio/tailwind.config.js",
                "studio/postcss.config.js", "studio/tsconfig.json",
                "src/layout_polish/server/static/index.html",
                "src/layout_polish/server/static/app.js",
                "src/layout_polish/server/static/renderers.js",
                "src/layout_polish/server/static/style.css",
                "src/layout_polish/studio/web_dist/index.html",
                "src/layout_polish/studio/web_dist/assets/index-x.js",
                "extensions/layout-polish-eext/extension.json",
                "extensions/layout-polish-eext/dist/index.js",
                "extensions/layout-polish-eext/iframe/index.html",
            ):
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("x\n", encoding="utf-8")
            # Iframe must match generated inline build for a clean pass;
            # copy the real static + iframe instead of placeholders.
            for rel in ("src/layout_polish/server/static/index.html",
                        "src/layout_polish/server/static/app.js",
                        "src/layout_polish/server/static/renderers.js",
                        "src/layout_polish/server/static/style.css",
                        "extensions/layout-polish-eext/iframe/index.html"):
                shutil.copyfile(ROOT / rel, root / rel)
            # eext_pack import resolves from the fixture src; link package.
            (root / "src/layout_polish/__init__.py").write_text("", encoding="utf-8")
            shutil.copyfile(ROOT / "src/layout_polish/eext_pack.py",
                            root / "src/layout_polish/eext_pack.py")
            freshness.write_manifest(root)
            self.assertEqual(freshness.check(root), [])
            # Mutant 1: source changed without rebuild.
            (root / "studio/src/App.tsx").write_text("changed\n", encoding="utf-8")
            self.assertTrue(any("App.tsx" in p for p in freshness.check(root)))
            freshness.write_manifest(root)
            # Mutant 2: hand-edited artifact.
            (root / "src/layout_polish/studio/web_dist/assets/index-x.js").write_text(
                "tampered\n", encoding="utf-8")
            self.assertTrue(any("index-x.js" in p for p in freshness.check(root)))


if __name__ == "__main__":
    unittest.main()
