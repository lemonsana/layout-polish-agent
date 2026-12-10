"""Studio Phase 2 follow-up fixes (D-S2-01 / D-S2-02 / D-S2-03).

Offline only (no real EDA session, no Windows host): a real
``LiveSnapshotManager`` round-tripped through a fresh instance, a real
``BridgeBackend`` + ``create_server`` on an ephemeral port for the
preview-stamping check, and mocked ``subprocess``/``bridge_status``
probes for the Windows-only WMI spawn path.
"""

from __future__ import annotations

import base64
import json
import re
import sys
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.server.app import BridgeBackend, create_server  # noqa: E402
from layout_polish.server.lifecycle import (  # noqa: E402
    TOKEN_HEADER,
    _build_wmi_bridge_command,
    _spawn_bridge_via_wmi,
    start_bridge_background,
)
from layout_polish.server.live_link import LiveLinkStore  # noqa: E402
from layout_polish.server.live_snapshot import LiveSnapshotManager  # noqa: E402
from tests.test_live_canvas import _http_request, _pack_eprj3_to_epro2_b64  # noqa: E402

SAMPLES_DIR = ROOT / "samples"
_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")


def _ingest_usb_hub(manager: LiveSnapshotManager):
    epro2_b64 = _pack_eprj3_to_epro2_b64(SAMPLES_DIR / "usb_hub_board")
    return manager.ingest_epro2(
        epro2_base64=epro2_b64,
        project_name="s2_fix_test",
        pcb_uuid="",
    )


class SnapshotRegistryPersistenceTest(unittest.TestCase):
    """D-S2-02: the snapshot registry survives a bridge restart."""

    def test_registry_survives_new_manager_instance(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "live_snapshots"
            mgr = LiveSnapshotManager(base_dir=base)
            snap = _ingest_usb_hub(mgr)
            self.assertTrue((base / "snapshots.json").is_file())
            # Simulate a bridge restart: a brand-new manager on the same dir.
            mgr2 = LiveSnapshotManager(base_dir=base)
            restored = mgr2.get(snap.snapshot_id)
            self.assertIsNotNone(restored)
            assert restored is not None
            self.assertEqual(restored.active_pcb_uuid, snap.active_pcb_uuid)
            self.assertEqual(restored.active_pcb_title, snap.active_pcb_title)
            self.assertEqual(restored.project_name, snap.project_name)
            self.assertEqual(restored.mode, "epro2")
            self.assertEqual(
                [s["snapshot_id"] for s in mgr2.list_snapshots()],
                [snap.snapshot_id],
            )
            # A mailbox push against the restored registry still validates.
            link = LiveLinkStore(base_dir=base, snapshot_getter=mgr2.get)
            rec = link.register_push(
                snapshot_id=snap.snapshot_id,
                pcb_uuid=snap.active_pcb_uuid,
            )
            self.assertEqual(rec["snapshot_id"], snap.snapshot_id)

    def test_orphan_dir_recovered_when_registry_missing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "live_snapshots"
            mgr = LiveSnapshotManager(base_dir=base)
            snap = _ingest_usb_hub(mgr)
            (base / "snapshots.json").unlink()
            mgr2 = LiveSnapshotManager(base_dir=base)
            restored = mgr2.get(snap.snapshot_id)
            self.assertIsNotNone(restored)
            assert restored is not None
            self.assertEqual(restored.active_pcb_uuid, snap.active_pcb_uuid)
            self.assertTrue(any("恢复" in w for w in restored.warnings))

    def test_corrupt_registry_backed_up_not_fatal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "live_snapshots"
            base.mkdir(parents=True)
            (base / "snapshots.json").write_text("{not json", encoding="utf-8")
            mgr = LiveSnapshotManager(base_dir=base)
            self.assertEqual(mgr.list_snapshots(), [])
            backups = list(base.glob("snapshots.json.corrupt-*"))
            self.assertEqual(len(backups), 1)

    def test_delete_removes_registry_entry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "live_snapshots"
            mgr = LiveSnapshotManager(base_dir=base)
            snap = _ingest_usb_hub(mgr)
            self.assertTrue(mgr.delete_snapshot(snap.snapshot_id))
            mgr2 = LiveSnapshotManager(base_dir=base)
            self.assertIsNone(mgr2.get(snap.snapshot_id))
            self.assertEqual(mgr2.list_snapshots(), [])


class StudioPreviewStampingTest(unittest.TestCase):
    """D-S2-03: ``studio_preview`` on a live project stamps pcb_uuid."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.td_path = Path(self._td.name)
        self.snap_dir = self.td_path / "live_snapshots"
        self.backend = BridgeBackend(
            samples_dirs=[SAMPLES_DIR],
            env_path=self.td_path / ".env",
            report_dir=self.td_path / "reports",
            live_snapshot_dir=self.snap_dir,
        )
        self.httpd = create_server(
            "127.0.0.1", 0, backend=self.backend, state_dir=self.td_path / "bridge_state"
        )
        self.token = self.httpd.session_token
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        epro2_b64 = _pack_eprj3_to_epro2_b64(SAMPLES_DIR / "usb_hub_board")
        code, _, raw = _http_request(
            self.base_url,
            "/api/live/snapshot",
            method="POST",
            payload={"mode": "epro2", "project_name": "s2_fix_test", "epro2_base64": epro2_b64},
            headers={TOKEN_HEADER: self.token},
        )
        self.assertEqual(code, 200, raw.decode("utf-8", errors="replace"))
        self.snap = json.loads(raw)
        self.pcb_uuid = self.snap["active_pcb_uuid"]

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self._td.cleanup()

    def test_preview_fills_pcb_uuid_and_batch(self) -> None:
        code, _, raw = _http_request(
            self.base_url,
            "/api/studio/preview",
            method="POST",
            payload={"command": "silkscreen", "project": f"live:{self.snap['snapshot_id']}"},
            headers={TOKEN_HEADER: self.token},
        )
        self.assertEqual(code, 200, raw.decode("utf-8", errors="replace"))
        body = json.loads(raw)
        ops = body["canvas_ops"]
        self.assertEqual(ops["pcb_uuid"], self.pcb_uuid)
        self.assertRegex(str(ops.get("batch_id") or ""), _HEX32_RE)
        self.assertTrue(str(ops.get("payload_hash") or ""))
        self.assertEqual(body.get("live_snapshot_id"), self.snap["snapshot_id"])
        self.assertGreater(int(ops.get("total_ops", 0) or 0), 0)

    def test_preview_ops_now_submittable_to_mailbox(self) -> None:
        code, _, raw = _http_request(
            self.base_url,
            "/api/studio/preview",
            method="POST",
            payload={"command": "silkscreen", "project": f"live:{self.snap['snapshot_id']}"},
            headers={TOKEN_HEADER: self.token},
        )
        self.assertEqual(code, 200, raw.decode("utf-8", errors="replace"))
        ops = json.loads(raw)["canvas_ops"]
        # Before D-S2-03 this was refused with
        # "canvas_ops.pcb_uuid 与请求 pcb_uuid 不一致".
        code, _, raw = _http_request(
            self.base_url,
            "/api/live/link/apply",
            method="POST",
            payload={
                "request_id": uuid.uuid4().hex,
                "kind": "apply",
                "pcb_uuid": self.pcb_uuid,
                "snapshot_id": self.snap["snapshot_id"],
                "canvas_ops": ops,
                "command": "silkscreen",
            },
            headers={TOKEN_HEADER: self.token},
        )
        self.assertEqual(code, 200, raw.decode("utf-8", errors="replace"))
        self.assertEqual(json.loads(raw)["request"]["status"], "queued")


class WmiSpawnTest(unittest.TestCase):
    """D-S2-01: WMI bridge spawn (Windows-only path, probed offline)."""

    def test_command_shape_matches_verified_manual_restart(self) -> None:
        inner, script = _build_wmi_bridge_command(
            exe=Path(r"C:\python\pythonw.exe"),
            host="127.0.0.1",
            port=8765,
            lceda_bin=None,
            open_browser=False,
            repo_root=Path(r"C:\dsh\个人学习\layout-polish-agent"),
            pythonpath=r"C:\dsh\个人学习\layout-polish-agent\src",
            state_dir=Path(r"C:\Users\ink\AppData\Local\LayoutPolish\bridge"),
            log_path=Path(r"C:\Users\ink\AppData\Local\LayoutPolish\bridge\bridge_8765.log"),
        )
        self.assertIn('cmd /c cd /d "C:\\dsh\\个人学习\\layout-polish-agent"', inner)
        self.assertIn("-m layout_polish.cli serve --host 127.0.0.1 --port 8765", inner)
        self.assertIn('> "C:\\Users\\ink\\AppData\\Local\\LayoutPolish\\bridge\\bridge_8765.log" 2>&1', inner)
        self.assertIn("Invoke-CimMethod -ClassName Win32_Process -MethodName Create", script)
        self.assertIn("RETURNVALUE=", script)
        self.assertIn("PROCESSID=", script)
        # No session token travels on the WMI command line.
        self.assertNotIn("LAYOUT_POLISH_TOKEN", inner)
        self.assertNotIn("LAYOUT_POLISH_TOKEN", script)

    def test_spawn_parses_powershell_output(self) -> None:
        fake = mock.MagicMock()
        fake.stdout = "RETURNVALUE=0\r\nPROCESSID=32976\r\n"
        fake.stderr = ""
        fake.returncode = 0
        with (
            mock.patch(
                "layout_polish.server.lifecycle.shutil.which", return_value="powershell"
            ),
            mock.patch(
                "layout_polish.server.lifecycle.subprocess.run", return_value=fake
            ) as mock_run,
        ):
            res = _spawn_bridge_via_wmi(
                exe=Path(r"C:\python\pythonw.exe"),
                host="127.0.0.1",
                port=8765,
                lceda_bin=None,
                open_browser=False,
                repo_root=Path(r"C:\repo"),
                pythonpath=r"C:\repo\src",
                state_dir=Path(r"C:\state"),
                log_path=Path(r"C:\state\bridge_8765.log"),
            )
        self.assertEqual(res, {"ok": True, "pid": 32976})
        argv = mock_run.call_args.args[0]
        self.assertEqual(argv[0], mock_run.call_args.args[0][0])
        encoded = argv[argv.index("-EncodedCommand") + 1]
        decoded = base64.b64decode(encoded).decode("utf-16-le")
        self.assertIn("Invoke-CimMethod", decoded)
        self.assertIn("Win32_Process", decoded)

    def test_spawn_reports_nonzero_return_value(self) -> None:
        fake = mock.MagicMock()
        fake.stdout = "RETURNVALUE=5\r\nPROCESSID=\r\n"
        fake.stderr = "Access is denied."
        fake.returncode = 5
        with (
            mock.patch(
                "layout_polish.server.lifecycle.shutil.which", return_value="powershell"
            ),
            mock.patch(
                "layout_polish.server.lifecycle.subprocess.run", return_value=fake
            ),
        ):
            res = _spawn_bridge_via_wmi(
                exe=Path(r"C:\python\pythonw.exe"),
                host="127.0.0.1",
                port=8765,
                lceda_bin=None,
                open_browser=False,
                repo_root=Path(r"C:\repo"),
                pythonpath=r"C:\repo\src",
                state_dir=Path(r"C:\state"),
                log_path=Path(r"C:\state\bridge_8765.log"),
            )
        self.assertFalse(res["ok"])
        self.assertIn("5", res["error"])

    def test_spawn_without_powershell_fails_cleanly(self) -> None:
        with mock.patch(
            "layout_polish.server.lifecycle.shutil.which", return_value=None
        ):
            res = _spawn_bridge_via_wmi(
                exe=Path(r"C:\python\pythonw.exe"),
                host="127.0.0.1",
                port=8765,
                lceda_bin=None,
                open_browser=False,
                repo_root=Path(r"C:\repo"),
                pythonpath=r"C:\repo\src",
                state_dir=Path(r"C:\state"),
                log_path=Path(r"C:\state\bridge_8765.log"),
            )
        self.assertFalse(res["ok"])

    def test_start_prefers_wmi_on_windows_and_falls_back(self) -> None:
        fresh = {
            "ok": True,
            "running": True,
            "url": "http://127.0.0.1:8765",
            "version": "0.9.0",
            "pid": 32976,
            "live_canvas_supported": True,
        }
        not_running = {"ok": True, "running": False, "url": "http://127.0.0.1:8765"}
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td) / "bridge_state"
            # WMI succeeds: no Popen at all, spawn_method == "wmi".
            with (
                mock.patch(
                    "layout_polish.server.lifecycle._is_windows", return_value=True
                ),
                mock.patch(
                    "layout_polish.server.lifecycle._spawn_bridge_via_wmi",
                    return_value={"ok": True, "pid": 32976},
                ) as mock_wmi,
                mock.patch(
                    "layout_polish.server.lifecycle.bridge_status",
                    side_effect=[not_running, fresh],
                ),
                mock.patch(
                    "layout_polish.server.lifecycle.subprocess.Popen",
                    side_effect=AssertionError("Popen must not run on the WMI path"),
                ),
            ):
                res = start_bridge_background(
                    "127.0.0.1", 8765, timeout=2.0, state_dir=state_dir
                )
            mock_wmi.assert_called_once()
            self.assertTrue(res["ok"])
            self.assertEqual(res["spawn_method"], "wmi")
            self.assertEqual(res["spawned_pid"], 32976)
            # WMI fails: fall back to the detached Popen spawn.
            fake_proc = mock.MagicMock()
            fake_proc.poll.return_value = None
            fake_proc.pid = 12345
            with (
                mock.patch(
                    "layout_polish.server.lifecycle._is_windows", return_value=True
                ),
                mock.patch(
                    "layout_polish.server.lifecycle._spawn_bridge_via_wmi",
                    return_value={"ok": False, "error": "WMI 启动失败：测试注入"},
                ),
                mock.patch(
                    "layout_polish.server.lifecycle.bridge_status",
                    side_effect=[not_running, fresh],
                ),
                mock.patch(
                    "layout_polish.server.lifecycle.subprocess.Popen",
                    return_value=fake_proc,
                ) as mock_popen,
            ):
                res = start_bridge_background(
                    "127.0.0.1", 8765, timeout=2.0, state_dir=state_dir
                )
            mock_popen.assert_called_once()
            self.assertTrue(res["ok"])
            self.assertEqual(res["spawn_method"], "popen")
            self.assertIn("wmi_fallback_reason", res)


if __name__ == "__main__":
    unittest.main()
