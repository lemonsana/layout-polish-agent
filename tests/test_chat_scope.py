"""Constrained chat requests on a real USB hub board."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from layout_polish.agent.chat_scope import resolve_silk_targets, silk_scope_preview
from layout_polish.parser.eprj3_loader import load_pcb_file
from layout_polish.server.app import BridgeBackend
from tests._test_helpers import requires_lceda


class ChatScopeTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.project = root / "usb_hub_board"
        shutil.copytree(Path(__file__).resolve().parents[1] / "samples/usb_hub_board", self.project)
        self.pcb = self.project / "pcb/PCB1.epcb2"
        self.before = self.pcb.read_bytes()
        self.backend = BridgeBackend(live_snapshot_dir=root / "live", studio_workspace_dir=root / "studio")
        self.addCleanup(self.backend.cleanup)

    def chat(self, text: str, **kwargs):
        return self.backend.chat({"message": text, "project": str(self.project), "model": "rules",
                                  "pcb_index": 0, "include_studio_preview": True, **kwargs})

    def test_preview_only_moves_named_designators(self) -> None:
        response = self.chat("只改 R1、C1 的丝印，不要动走线")
        preview = response["studio_preview"]
        ops = preview["canvas_ops"]
        self.assertEqual({row["designator"] for row in ops["modify_attributes"]}, {"R1", "C1"})
        self.assertEqual(ops["total_ops"], 2)
        self.assertEqual(preview["write_scope"]["changed"], ["C1", "R1"])
        self.assertEqual(preview["options"]["only_designators"], ["C1", "R1"])
        self.assertEqual(preview["execution_token"], response["result"]["execution_token"])
        self.assertEqual(self.pcb.read_bytes(), self.before)

    def test_negative_terms_do_not_select_an_optimizer(self) -> None:
        with patch("layout_polish.server.app._find_endpoint", side_effect=AssertionError("cloud routing")):
            response = self.chat("只改丝印，不要倒角，也不要补地过孔", yolo=True, model="Google-Gemini")
        self.assertEqual(response["command"], "silkscreen")
        self.assertTrue(response["dry_run"])
        self.assertEqual(self.pcb.read_bytes(), self.before)

    def test_unresolved_or_conflicting_requests_never_preview_the_whole_board(self) -> None:
        with patch.object(self.backend, "execute", side_effect=AssertionError("unexpected action")):
            for text in ("只改 R9999 的丝印", "只改 R1、R9999 的丝印", "只改 USB 附近的丝印",
                         "只改 R1-R5 的丝印", "只改丝印，但不要改丝印", "补地过孔，禁止修改走线",
                         "不要重排丝印", "只调整 R1 的丝印，顺便倒角"):
                with self.subTest(text=text):
                    response = self.chat(text, yolo=True)
                    self.assertIsNone(response["command"])
                    self.assertFalse(response["pending_write"])
                    self.assertNotIn("studio_preview", response)
        self.assertEqual(self.pcb.read_bytes(), self.before)

    def test_read_only_prompt_does_not_create_a_pending_write(self) -> None:
        response = self.chat("只检查丝印，不要修改走线", yolo=True)
        self.assertEqual(response["command"], "audit")
        self.assertFalse(response["pending_write"])
        self.assertNotIn("studio_preview", response)
        self.assertEqual(self.pcb.read_bytes(), self.before)

    def test_review_does_not_expand_the_preview(self) -> None:
        response = self.chat("先检查，只改 R1 的丝印，不动走线，其他问题只给建议")
        self.assertEqual(response["write_scope"]["changed"], ["R1"])
        self.assertTrue(any(note["module"] == "M4" for note in response["review_notes"]))
        self.assertFalse(any("action" in note for note in response["review_notes"]))
        self.assertIn("仅建议", response["reply"])
        self.assertEqual(self.pcb.read_bytes(), self.before)

    def test_component_and_label_locks_are_independent(self) -> None:
        import copy
        pcb = copy.deepcopy(load_pcb_file(self.pcb))
        by_name = {c.designator: c for c in pcb.components.values()}
        by_name["R1"].locked = True
        by_name["C1"].silkscreen.locked = True
        allowed = resolve_silk_targets(pcb, ())
        self.assertNotIn("R1", allowed)
        self.assertNotIn("C1", allowed)
        with self.assertRaises(ValueError):
            resolve_silk_targets(pcb, ("R1", "C1"))

    def test_unapproved_operations_are_rejected(self) -> None:
        ops = {"command": "silkscreen", "total_ops": 1, "modify_attributes": [{"designator": "R1"}]}
        for extra in ({"create_lines": [{}]}, {"rebuild_pours": True},
                      {"modify_attributes": [{"designator": "R2"}]}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                silk_scope_preview({"boards": [{"canvas_ops": {**ops, **extra}}]}, ["R1"])

    def test_scope_change_and_identical_project_copy_are_rejected(self) -> None:
        preview = self.chat("只改 R1 的丝印")["studio_preview"]
        other = self.project.parent / "other"
        shutil.copytree(self.project, other)
        for project, options in [(other, preview["options"]), (self.project, {}),
                                 (self.project, {"only_designators": ["R1", "C1"]})]:
            with self.subTest(project=project, options=options):
                res = self.backend.studio_apply({"project": str(project), "pcb_index": 0,
                    "command": "silkscreen", "options": options, "execution_token": preview["execution_token"]})
                self.assertFalse(res["ok"])
                self.assertEqual((project / "pcb/PCB1.epcb2").read_bytes(), self.before)

    @requires_lceda
    def test_confirmed_write_is_limited_to_approved_attributes(self) -> None:
        original = load_pcb_file(self.pcb)
        preview = self.chat("只改 R1、C1 的丝印，不动走线")["studio_preview"]
        result = self.backend.studio_apply({"project": str(self.project), "pcb_index": 0,
            "command": preview["command"], "options": preview["options"],
            "execution_token": preview["execution_token"]})
        self.assertTrue(result["ok"])
        wb = result["result"]["boards"][0]["writeback"]
        self.assertTrue(wb["format_ok"])
        self.assertEqual(Path(wb["snapshot_path"]).read_bytes(), self.before)
        after = load_pcb_file(self.pcb)
        self.assertEqual(original.tracks, after.tracks)
        self.assertEqual(original.vias, after.vias)
        changed = {c.designator for key, c in original.components.items()
                   if c.silkscreen != after.components[key].silkscreen}
        self.assertEqual(changed, {"R1", "C1"})
