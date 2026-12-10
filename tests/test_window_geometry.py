"""Regression tests for the workbench window-size persistence bug.

User report 2026-12-10: the plugin workbench reopens at the fixed default
size after the user resized it smaller; collapse/re-expand also loses the
size.

Root cause (verified against the shipped code): ``eda.sys_Storage.
getExtensionUserConfig`` is ASYNC — it is awaited everywhere else (e.g.
the token read in ``dist/index.js`` and the ``set`` result's ``.catch``
check in ``persistWindowGeometry``) — but ``readWindowGeometry`` in all
three JS copies called it WITHOUT await. A Promise is truthy and
``typeof === "object"``, so ``saved.width`` was ``undefined`` and the code
always fell back to the default geometry; the host side then wrote that
default back to storage on open, destroying any persisted user size.

Covers:
- Static contracts: ``readWindowGeometry`` is async and awaits the
  storage read in all three copies; the host side awaits the read and
  only writes a restored geometry back (never the computed default);
  the iframe copy flushes the last size on ``beforeunload``.
- Three-copy consistency: the geometry block in ``static/app.js`` equals
  the one inlined into ``extensions/layout-polish-eext/iframe/index.html``
  (same gate shape as the ``validateComplexPolygonInput`` gate).
- Behaviour: ``tests/test_window_geometry.js`` drives the REAL shipped
  geometry code from all three copies with fake async EDA storage / DOM:
  async read restores a saved small geometry, localStorage fallback is
  reachable, native resize persists, the edge-drag gesture starts from
  the real size, and flush writes immediately.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

EXT_DIR = ROOT / "extensions" / "layout-polish-eext"
STATIC_DIR = SRC / "layout_polish" / "server" / "static"

GEOMETRY_BLOCK_START = "// ---- Native window"
GEOMETRY_BLOCK_END = "// ---- Bootstrap ----"


def _geometry_block(src: str) -> str:
    start = src.index(GEOMETRY_BLOCK_START)
    end = src.index(GEOMETRY_BLOCK_END, start)
    return src[start:end]


class TestWindowGeometryContracts(unittest.TestCase):
    """Static contracts for the window-size fix in all three JS copies."""

    def setUp(self) -> None:
        self.app_js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
        self.dist_js = (EXT_DIR / "dist" / "index.js").read_text(encoding="utf-8")
        self.iframe_html = (EXT_DIR / "iframe" / "index.html").read_text(encoding="utf-8")

    def test_geometry_block_identical_app_iframe(self) -> None:
        # app.js is the source of truth; the build inlines it into the
        # iframe. Any drift means the user gets a different window
        # behaviour in Studio vs the plugin.
        self.assertEqual(
            _geometry_block(self.app_js),
            _geometry_block(self.iframe_html),
            "geometry block drifted: app.js != iframe/index.html "
            "(regenerate with scripts/build_eext.py)",
        )

    def test_read_window_geometry_is_async_in_all_copies(self) -> None:
        for name, src in (
            ("app.js", self.app_js),
            ("dist/index.js", self.dist_js),
            ("iframe/index.html", self.iframe_html),
        ):
            self.assertRegex(
                src,
                r"async function readWindowGeometry\s*\(",
                f"{name}: readWindowGeometry must be async",
            )

    def test_read_window_geometry_awaits_storage(self) -> None:
        for name, src in (
            ("app.js", self.app_js),
            ("dist/index.js", self.dist_js),
            ("iframe/index.html", self.iframe_html),
        ):
            self.assertIn(
                "await",
                src,
                f"{name}: missing await",
            )
            self.assertRegex(
                src,
                r"await\s+\w+\.sys_Storage\.getExtensionUserConfig\(WINDOW_GEOMETRY_KEY\)",
                f"{name}: readWindowGeometry must await getExtensionUserConfig",
            )

    def test_host_awaits_read_and_never_writes_back_default(self) -> None:
        # openOrShowPopup must await the async read ...
        self.assertIn("await readWindowGeometry(", self.dist_js)
        # ... and must not unconditionally persist the geometry it just
        # read: when nothing was saved, read returns the computed
        # default, and writing it back would destroy a persisted size
        # the next time the read is (correctly) awaited.
        open_fn = re.search(
            r"async function openOrShowPopup\(\) \{(.*?)\n\t\}\n",
            self.dist_js,
            re.S,
        )
        self.assertIsNotNone(open_fn, "openOrShowPopup not found")
        body = open_fn.group(1)
        set_idx = body.find("setExtensionUserConfig(WINDOW_GEOMETRY_KEY")
        self.assertGreaterEqual(set_idx, 0, "openOrShowPopup must persist geometry")
        guard_idx = body.find("geometryWasRestored")
        self.assertGreaterEqual(
            guard_idx, 0, "openOrShowPopup must guard the write-back"
        )
        self.assertLess(
            guard_idx,
            set_idx,
            "the write-back must sit inside the geometryWasRestored guard",
        )
        self.assertIn(
            "defaultWindowGeometry(vp.width, vp.height)",
            body,
            "the guard must compare against the computed default",
        )

    def test_init_awaits_read_and_flushes_on_beforeunload(self) -> None:
        for name, src in (
            ("app.js", self.app_js),
            ("iframe/index.html", self.iframe_html),
        ):
            self.assertIn("winGeom = await readWindowGeometry();", src, name)
            self.assertIn("function flushWindowGeometry()", src, name)
            beforeunload = re.search(
                r'addEventListener\("beforeunload", \(e\) => \{(.*?)\n    \}\);',
                src,
                re.S,
            )
            self.assertIsNotNone(beforeunload, f"{name}: beforeunload handler not found")
            self.assertIn(
                "flushWindowGeometry()",
                beforeunload.group(1),
                f"{name}: beforeunload must flush the last size",
            )


class TestWindowGeometryNodeSuite(unittest.TestCase):
    """Behavioural suite: real shipped geometry code, fake async EDA."""

    def test_node_window_geometry_suite_passes(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        suite = ROOT / "tests" / "test_window_geometry.js"
        res = subprocess.run(
            [node, str(suite)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()
