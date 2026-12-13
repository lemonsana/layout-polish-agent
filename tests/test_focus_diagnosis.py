"""Read-only chat diagnosis and follow-ups on the USB hub sample."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from layout_polish.agent.focus_diagnosis import _resolve
from layout_polish.parser.eprj3_loader import load_pcb_file
from layout_polish.server.app import BridgeBackend


class FocusDiagnosisTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = self.root / "usb_hub_board"
        shutil.copytree(Path(__file__).resolve().parents[1] / "samples/usb_hub_board", self.project)
        self.backend = BridgeBackend(live_snapshot_dir=self.root / "live", studio_workspace_dir=self.root / "studio")
        self.addCleanup(self.backend.cleanup)

    def query(self, message: str, **extra):
        pcb = self.project / "pcb/PCB1.epcb2"
        before = pcb.read_bytes()
        with patch.object(self.backend, "execute", side_effect=AssertionError("unexpected general command")), patch(
            "layout_polish.server.app._find_endpoint", side_effect=AssertionError("unexpected cloud route")
        ):
            res = self.backend.chat(
                {
                    "message": message,
                    "project": str(self.project),
                    "pcb_index": 0,
                    "model": "Google-Gemini",
                    "yolo": True,
                    **extra,
                }
            )
        self.assertEqual(pcb.read_bytes(), before)
        self.assertFalse(res["pending_write"])
        self.assertFalse(res["pending_live_apply"])
        self.assertNotIn("studio_preview", res)
        self.assertNotIn("execution_token", res)
        return res

    def test_component_and_capacitor_match_without_expanding_power_rail(self) -> None:
        chip = self.query("只检查 U3 的去耦")["diagnosis"]
        self.assertEqual(chip["name"], "U3")
        self.assertTrue(chip["evidence"])
        self.assertTrue(all(e["module"] == "M3" and e["designator"] == "U3" for e in chip["evidence"]))
        cap = self.query("检查器件 C7 的去耦")["diagnosis"]
        self.assertTrue(any(e["designator"] == "U3" and "C7" in e["detail"] for e in cap["evidence"]))
        self.assertTrue(all("C7" in e["related_designators"] for e in cap["evidence"]))

    def test_negative_leg_and_followup(self) -> None:
        res = self.query("检查网络 DM2 的差分")
        data = res["diagnosis"]
        self.assertIn("8.757", res["reply"])
        self.assertEqual(data["kind"], "net")
        self.assertTrue(any(e["kind"] == "DIFF_WARN" for e in data["evidence"]))
        self.assertTrue(all(e["module"] == "M4" and e["related_nets"] == ["DP2", "DM2"] for e in data["evidence"]))
        follow = self.query("那回流呢？", diagnosis_context=data["context"])["diagnosis"]
        self.assertEqual(follow["name"], "DM2")
        self.assertTrue(follow["evidence"])
        self.assertTrue(all(e["module"] == "M5" and e["net"] == "DM2" for e in follow["evidence"]))
        self.assertTrue(all(e["x"] is not None for e in follow["evidence"]))
        self.assertEqual(len(follow["evidence"]), 3)
        self.assertEqual(follow["summary"].count("DM2 跨参考缝"), 1)
        self.assertIn("× 3", follow["summary"])

    def test_net_endpoints_and_no_findings_are_not_unknown(self) -> None:
        dp = self.query("DP2 有哪些问题？")["diagnosis"]
        self.assertEqual(set(dp["connections"]), {"U3.6", "USB3.3"})
        self.assertEqual(self.query("检查网络 +3V3")["diagnosis"]["name"], "+3V3")
        clean = self.query("检查 DP3 的差分")
        self.assertIn("0.002", clean["reply"])
        self.assertIn("diagnosis", clean)
        for msg in ("检查 U999 的去耦", "检查网络 DP20", "那回流呢？"):
            self.assertNotIn("diagnosis", self.query(msg))

    def test_context_is_not_reused_on_different_project_or_board(self) -> None:
        ctx = self.query("检查 DP2")["diagnosis"]["context"]
        other = self.root / "other"
        shutil.copytree(self.project, other)
        for opts in ({"project": str(other)}, {"pcb_index": 1}):
            self.assertNotIn("diagnosis", self.query("那回流呢", diagnosis_context=ctx, **opts))
        with patch("layout_polish.agent.focus_diagnosis.fingerprint_paths", return_value="other-revision"):
            self.assertNotIn("diagnosis", self.query("那回流呢", diagnosis_context=ctx))

    def test_ambiguous_identifier_needs_a_kind(self) -> None:
        pcb = load_pcb_file(self.project / "pcb/PCB1.epcb2")
        with patch.object(pcb, "nets", [*pcb.nets, "U3"]):
            with self.assertRaisesRegex(ValueError, "多个对象"):
                _resolve(pcb, "U3", "")
            self.assertEqual(_resolve(pcb, "u3", "component"), ("component", "U3"))
            self.assertEqual(_resolve(pcb, "U3", "net"), ("net", "U3"))

    def test_explicit_silk_edit_still_uses_scoped_preview(self) -> None:
        res = self.backend.chat(
            {
                "project": str(self.project),
                "message": "只改 R1 的丝印",
                "diagnosis_context": {"name": "U3"},
                "model": "rules",
            }
        )
        self.assertEqual(res["write_scope"]["changed"], ["R1"])


class FocusFirstImportTests(unittest.TestCase):
    def test_focus_diagnosis_imports_without_server_app_first(self) -> None:
        # Regression: focus_diagnosis -> studio.geometry -> studio/__init__
        # -> launcher -> server.app -> focus_diagnosis circular import.
        import os
        import subprocess
        import sys

        env = dict(os.environ)
        src = str(Path(__file__).resolve().parents[1] / "src")
        env["PYTHONPATH"] = src + os.pathsep + env.get("PYTHONPATH", "")
        proc = subprocess.run(
            [sys.executable, "-c", "import layout_polish.agent.focus_diagnosis"],
            capture_output=True, text=True, env=env, timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
