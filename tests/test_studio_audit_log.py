"""Tests for the Studio audit-log viewer (read-only).

Contract: events merge across the fingerprint files one project's
history fragmented into (fingerprint hashes board contents, so it
changes after writeback); chains verify per file; tampering is
reported, never hidden; secret keys never surface on read; unrelated
projects and the shared no-project bucket stay out. GUI click-through
is pending-live (no Studio window in this env).
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.audit_log import AuditLog  # noqa: E402
from layout_polish.server.app import BridgeBackend  # noqa: E402

PCB = "/proj/pcb/PCB1.epcb2"


def _seed(log: AuditLog) -> None:
    # Two fingerprint files for the same board (pre/post writeback).
    log.append({
        "event_type": "execution_started", "command": "silkscreen",
        "entrypoint": "studio", "project_fingerprint": "fp-before",
        "boards_before": [{"pcb_path": PCB}], "at": 1000.0,
    })
    log.append({
        "event_type": "execution_finished", "status": "APPLIED",
        "project_fingerprint": "fp-before", "at": 1001.0,
    })
    log.append({
        "event_type": "execution_started", "command": "chamfer",
        "entrypoint": "cli", "project_fingerprint": "fp-after",
        "boards_before": [{"pcb_path": PCB}], "at": 2000.0,
    })
    # Unrelated project + shared bucket must not leak in.
    log.append({
        "event_type": "execution_started", "project_fingerprint": "fp-other",
        "boards_before": [{"pcb_path": "/elsewhere/PCB9.epcb2"}], "at": 3000.0,
    })
    log.append({
        "event_type": "egress", "project_fingerprint": "no-project", "at": 4000.0,
    })


class ListEventsForProjectTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.log = AuditLog(Path(self.td.name) / "audit")
        _seed(self.log)

    def tearDown(self):
        self.td.cleanup()

    def test_merges_across_fingerprint_files_newest_first(self):
        view = self.log.list_events_for_project("fp-after", pcb_paths=[PCB])
        self.assertEqual(view["total"], 3)
        self.assertTrue(view["chain_ok"])
        self.assertEqual(len(view["chains"]), 2)
        ats = [e["at"] for e in view["events"]]
        self.assertEqual(ats, sorted(ats, reverse=True))
        self.assertIn("chamfer", view["events"][0]["summary"])

    def test_pagination(self):
        view = self.log.list_events_for_project(
            "fp-after", pcb_paths=[PCB], limit=2, offset=2)
        self.assertEqual(view["total"], 3)
        self.assertEqual(len(view["events"]), 1)

    def test_empty_when_no_log(self):
        view = self.log.list_events_for_project(
            "fp-none", pcb_paths=["/nope/PCB0.epcb2"])
        self.assertEqual(view["total"], 0)
        self.assertEqual(view["events"], [])
        self.assertEqual(view["chains"], [])

    def test_tampered_chain_detected(self):
        path = self.log.path_for("fp-before")
        lines = path.read_text(encoding="utf-8").splitlines()
        rec = json.loads(lines[0])
        rec["command"] = "tampered"
        lines[0] = json.dumps(rec, ensure_ascii=False, sort_keys=True)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        view = self.log.list_events_for_project("fp-after", pcb_paths=[PCB])
        self.assertFalse(view["chain_ok"])
        broken = [c for c in view["chains"] if not c["ok"]]
        self.assertEqual(len(broken), 1)
        self.assertEqual(broken[0]["broken_at"], 0)

    def test_secret_keys_stripped_on_read(self):
        # Hand-edited log line carrying a token: read path re-sanitizes.
        path = self.log.path_for("fp-after")
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "event_type": "execution_started",
                "project_fingerprint": "fp-after",
                "execution_token": "SECRET-VALUE",
                "api_key": "SECRET-KEY",
                "at": 5000.0,
            }) + "\n")
        view = self.log.list_events_for_project("fp-after", pcb_paths=[PCB])
        blob = json.dumps(view, ensure_ascii=False)
        self.assertNotIn("SECRET-VALUE", blob)
        self.assertNotIn("SECRET-KEY", blob)


class StudioAuditLogEndpointTest(unittest.TestCase):
    def test_backend_lists_sample_project_events(self):
        with tempfile.TemporaryDirectory() as td:
            backend = BridgeBackend(
                live_snapshot_dir=Path(td) / "snap",
                audit_dir=Path(td) / "audit",
                samples_dirs=[ROOT / "samples"],
            )
            project = str(ROOT / "samples" / "usb_hub_board")
            pcb = str(ROOT / "samples" / "usb_hub_board" / "pcb" / "PCB1.epcb2")
            backend.audit_log.append({
                "event_type": "execution_started", "command": "silkscreen",
                "entrypoint": "studio", "project_fingerprint": "fp-old",
                "boards_before": [{"pcb_path": pcb}],
            })
            res = backend.studio_audit_log({"project": project})
            self.assertTrue(res["ok"])
            self.assertEqual(res["total"], 1)
            self.assertTrue(res["chain_ok"])
            self.assertEqual(res["events"][0]["command"], "silkscreen")

    def test_backend_empty_state(self):
        with tempfile.TemporaryDirectory() as td:
            backend = BridgeBackend(
                live_snapshot_dir=Path(td) / "snap",
                audit_dir=Path(td) / "audit",
                samples_dirs=[ROOT / "samples"],
            )
            res = backend.studio_audit_log(
                {"project": str(ROOT / "samples" / "usb_hub_board")})
            self.assertTrue(res["ok"])
            self.assertEqual(res["total"], 0)


if __name__ == "__main__":
    unittest.main()
