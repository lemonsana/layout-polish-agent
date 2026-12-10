"""Tests for Studio exe diagnostics (D-STUDIO-EXE-01).

The windowed `.exe` has no console, so a window-open failure used to be
completely silent. `layout_polish.studio.diag` is the file-log surface for
it, and `launcher._open_studio_window` records each step plus a watchdog
stack dump when `webview.start()` never returns.
"""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.studio import diag as diag_mod  # noqa: E402
from layout_polish.studio.launcher import (  # noqa: E402
    _open_studio_window,
    _watch_start_block,
)


class DiagLogTest(unittest.TestCase):
    def test_diag_writes_timestamped_lines_to_override_path(self) -> None:
        with mock.patch.dict(os.environ, {}):
            with tempfile.TemporaryDirectory() as tmp:
                log_path = Path(tmp) / "nested" / "studio_diag.log"
                with mock.patch.dict(
                    os.environ, {"LAYOUTPOLISH_STUDIO_DIAG_LOG": str(log_path)}
                ):
                    diag_mod.diag("hello diag")
                    diag_mod.diag("second line")
                text = log_path.read_text(encoding="utf-8")
                self.assertIn("hello diag", text)
                self.assertIn("second line", text)
                # First line carries a [YYYY-MM-DD HH:MM:SS] stamp.
                self.assertRegex(text.splitlines()[0], r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\] hello diag$")

    def test_diag_never_raises_on_unwritable_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # The override points at a directory: open(..., "a") fails.
            with mock.patch.dict(
                os.environ, {"LAYOUTPOLISH_STUDIO_DIAG_LOG": tmp}
            ):
                diag_mod.diag("must not raise")  # must not raise


class WatchdogTest(unittest.TestCase):
    def test_watchdog_dumps_main_thread_stack_when_start_never_returns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "studio_diag.log"
            with mock.patch.dict(
                os.environ, {"LAYOUTPOLISH_STUDIO_DIAG_LOG": str(log_path)}
            ):
                done = threading.Event()  # never set: start() is "stuck"
                _watch_start_block(
                    threading.main_thread().ident,
                    done,
                    delays=(0.05, 0.08),
                )
            text = log_path.read_text(encoding="utf-8")
            self.assertIn("pywebview start() 未返回", text)
            self.assertIn("thread.Join", text)
            # The dump names this test file/frame, proving it is a real stack.
            self.assertIn("test_studio_exe_diag.py", text)

    def test_watchdog_stays_quiet_when_start_returns_in_time(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "studio_diag.log"
            with mock.patch.dict(
                os.environ, {"LAYOUTPOLISH_STUDIO_DIAG_LOG": str(log_path)}
            ):
                done = threading.Event()
                done.set()  # start() already returned
                _watch_start_block(
                    threading.main_thread().ident,
                    done,
                    delays=(0.05,),
                )
            self.assertFalse(log_path.exists())


class OpenStudioWindowDiagTest(unittest.TestCase):
    def test_failing_webview_start_logs_traceback_and_falls_back(self) -> None:
        fake_webview = mock.MagicMock()
        fake_webview.create_window.return_value = mock.MagicMock()
        fake_webview.start.side_effect = RuntimeError("boom in start")
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "studio_diag.log"
            with mock.patch.dict(
                os.environ, {"LAYOUTPOLISH_STUDIO_DIAG_LOG": str(log_path)}
            ):
                with mock.patch.dict(sys.modules, {"webview": fake_webview}):
                    with mock.patch(
                        "layout_polish.studio.launcher._open_standalone_browser_window",
                        return_value=None,
                    ) as mock_browser:
                        mode = _open_studio_window(
                            "http://127.0.0.1:8765/studio",
                            use_browser=False,
                            auto_open=True,
                            wait_thread=None,
                        )
            self.assertEqual(mode, "browser")
            mock_browser.assert_called_once()
            text = log_path.read_text(encoding="utf-8")
            self.assertIn("open_studio_window: pywebview 已导入", text)
            self.assertIn("create_window 完成", text)
            self.assertIn("pywebview 初始化失败", text)
            self.assertIn("RuntimeError: boom in start", text)
            # The logged URL must not carry a query string (token hygiene).
            self.assertNotIn("token", text)


class BuildScriptConsoleFlagTest(unittest.TestCase):
    def test_console_flag_parses(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "build_studio_exe", ROOT / "scripts" / "build_studio_exe.py"
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        args = module._build_arg_parser().parse_args(
            ["--console", "--skip-frontend-build", "--name", "LayoutPolishStudioDebug"]
        )
        self.assertTrue(args.console)
        self.assertEqual(args.name, "LayoutPolishStudioDebug")
        default_args = module._build_arg_parser().parse_args([])
        self.assertFalse(default_args.console)


class TempDirFallbackTest(unittest.TestCase):
    """_ensure_usable_temp_dir repairs a broken TEMP (D-STUDIO-EXE-01)."""

    def test_broken_temp_falls_back_to_per_user_tmp(self) -> None:
        import tempfile

        from layout_polish.studio.launcher import _ensure_usable_temp_dir

        # gettempdir() on Linux always falls back to the (writable) cwd, so
        # a broken TEMP cannot be reproduced with env vars alone: simulate
        # the frozen-exe failure by making gettempdir() raise once, then
        # succeed after the repair. (The Windows branch uses
        # %LOCALAPPDATA%\\Temp and is exercised by the Windows run.)
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            missing = Path(tmp) / "no-such-temp"
            saved_env = {k: os.environ.get(k) for k in ("TEMP", "TMP", "TMPDIR", "HOME")}
            saved_tempdir = tempfile.tempdir
            try:
                with mock.patch.dict(
                    os.environ,
                    {
                        "TEMP": str(missing),
                        "TMP": str(missing),
                        "TMPDIR": str(missing),
                        "HOME": str(fake_home),
                    },
                ):
                    tempfile.tempdir = None
                    calls = {"n": 0}

                    def _fake_gettempdir():
                        calls["n"] += 1
                        if calls["n"] == 1:
                            raise OSError("No usable temporary directory found")
                        return str(fake_home / ".layout_polish" / "tmp")

                    with mock.patch.object(
                        tempfile, "gettempdir", side_effect=_fake_gettempdir
                    ):
                        _ensure_usable_temp_dir()
                    fallback = fake_home / ".layout_polish" / "tmp"
                    self.assertEqual(os.environ["TEMP"], str(fallback))
                    self.assertEqual(os.environ["TMP"], str(fallback))
                    self.assertTrue(fallback.is_dir())
            finally:
                for k, v in saved_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
                tempfile.tempdir = saved_tempdir

    def test_usable_temp_is_left_alone(self) -> None:
        import tempfile

        from layout_polish.studio.launcher import _ensure_usable_temp_dir

        with tempfile.TemporaryDirectory() as tmp:
            saved = {k: os.environ.get(k) for k in ("TEMP", "TMP")}
            try:
                with mock.patch.dict(os.environ, {"TEMP": tmp, "TMP": tmp}):
                    _ensure_usable_temp_dir()
                    self.assertEqual(os.environ["TEMP"], tmp)
            finally:
                for k, v in saved.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v


class StoragePathTest(unittest.TestCase):
    """webview.start() gets an explicit storage_path (no tempfile)."""

    def test_start_receives_explicit_storage_path(self) -> None:
        fake_webview = mock.MagicMock()
        fake_webview.create_window.return_value = mock.MagicMock()
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "studio_diag.log"
            with mock.patch.dict(
                os.environ,
                {"LAYOUTPOLISH_STUDIO_DIAG_LOG": str(log_path), "HOME": tmp},
            ):
                with mock.patch.dict(sys.modules, {"webview": fake_webview}):
                    mode = _open_studio_window(
                        "http://127.0.0.1:8765/studio",
                        use_browser=False,
                        auto_open=True,
                        wait_thread=None,
                    )
        self.assertEqual(mode, "pywebview")
        _, kwargs = fake_webview.start.call_args
        self.assertIn("storage_path", kwargs)
        self.assertTrue(
            kwargs["storage_path"].endswith("webview2-data"),
            kwargs["storage_path"],
        )
        # The storage path lives under the per-user app dir, never the
        # system Temp dir.
        self.assertNotIn("Temp", kwargs["storage_path"])

    def test_no_writable_dir_means_legacy_tempfile_start(self) -> None:
        from layout_polish.studio import launcher as launcher_mod

        fake_webview = mock.MagicMock()
        fake_webview.create_window.return_value = mock.MagicMock()
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "studio_diag.log"
            with mock.patch.dict(
                os.environ, {"LAYOUTPOLISH_STUDIO_DIAG_LOG": str(log_path)}
            ):
                with mock.patch.dict(sys.modules, {"webview": fake_webview}):
                    with mock.patch.object(
                        launcher_mod, "_webview_storage_path", return_value=None
                    ):
                        mode = _open_studio_window(
                            "http://127.0.0.1:8765/studio",
                            use_browser=False,
                            auto_open=True,
                            wait_thread=None,
                        )
            self.assertEqual(mode, "pywebview")
            _, kwargs = fake_webview.start.call_args
            self.assertNotIn("storage_path", kwargs)
            text = log_path.read_text(encoding="utf-8")
            self.assertIn("沿用 pywebview 默认", text)


class ProbeWritableDirTest(unittest.TestCase):
    def test_probe_accepts_writable_and_rejects_blocked(self) -> None:
        from layout_polish.studio.diag import probe_writable_dir

        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "new-dir"
            self.assertTrue(probe_writable_dir(good))
            self.assertTrue(good.is_dir())
            self.assertFalse((good / ".layout_polish_write_probe").exists())
            blocker = Path(tmp) / "a-file"
            blocker.write_bytes(b"x")
            self.assertFalse(probe_writable_dir(blocker / "sub"))

    def test_diag_falls_back_to_exe_dir_when_profile_unwritable(self) -> None:
        from layout_polish.studio import diag as diag_mod

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            exe_dir = tmp_path / "app"
            exe_dir.mkdir()
            blocker = tmp_path / "a-file"
            blocker.write_bytes(b"x")
            bad_profile_log = blocker / "studio_diag.log"
            with mock.patch.dict(
                os.environ,
                {"LAYOUTPOLISH_STUDIO_DIAG_LOG": str(bad_profile_log)},
            ):
                with mock.patch.object(sys, "frozen", True, create=True):
                    with mock.patch.object(
                        sys, "executable", str(exe_dir / "LayoutPolishStudio.exe")
                    ):
                        diag_mod.diag("via exe dir")
            exe_log = exe_dir / "studio_diag.log"
            self.assertTrue(exe_log.is_file())
            self.assertIn("via exe dir", exe_log.read_text(encoding="utf-8"))


class FallbackLoggingTest(unittest.TestCase):
    """The Edge fallback logs its command, pid and early exit."""

    def _run_fallback(self, poll_result):
        from layout_polish.studio import launcher as launcher_mod

        fake_webview = mock.MagicMock()
        fake_webview.create_window.return_value = mock.MagicMock()
        fake_webview.start.side_effect = RuntimeError("webview broken")
        fake_proc = mock.MagicMock()
        fake_proc.pid = 4242
        fake_proc.poll.return_value = poll_result
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "studio_diag.log"
            with mock.patch.dict(
                os.environ, {"LAYOUTPOLISH_STUDIO_DIAG_LOG": str(log_path)}
            ):
                with mock.patch.dict(sys.modules, {"webview": fake_webview}):
                    with mock.patch.object(
                        launcher_mod, "_find_edge_or_chrome",
                        return_value="/fake/msedge",
                    ):
                        with mock.patch.object(
                            launcher_mod.subprocess, "Popen",
                            return_value=fake_proc,
                        ) as mock_popen:
                            with mock.patch.object(
                                launcher_mod.time, "sleep"
                            ):
                                mode = _open_studio_window(
                                    "http://127.0.0.1:8765/studio",
                                    use_browser=False,
                                    auto_open=True,
                                    wait_thread=None,
                                )
            text = log_path.read_text(encoding="utf-8")
        return mode, mock_popen, text

    def test_fallback_logs_command_and_surviving_browser(self) -> None:
        mode, mock_popen, text = self._run_fallback(poll_result=None)
        self.assertEqual(mode, "browser")
        cmd = mock_popen.call_args.args[0]
        self.assertEqual(cmd[0], "/fake/msedge")
        self.assertTrue(cmd[1].startswith("--app=http://127.0.0.1:8765/studio"))
        self.assertIn("fallback: 启动独立浏览器 /fake/msedge", text)
        self.assertIn("pid=4242", text)
        self.assertIn("浏览器进程 3s 后仍在运行", text)

    def test_fallback_logs_browser_dying_instantly(self) -> None:
        _, _, text = self._run_fallback(poll_result=1)
        self.assertIn("浏览器进程 3s 内已退出（exit=1）", text)


if __name__ == "__main__":
    unittest.main()
