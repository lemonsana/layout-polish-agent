"""Live-side multilayer provenance: stackup/roles/topology are `unknown` (E12).

LIMITATIONS-REPORT.md item 9 (PHASE2-REPORT.md §6 item 8,
PHASE3-REPORT.md §7 item 8): the live side (extension iframe + bridge) has
no stackup source and the `pcb_Layer` API is unverified, so offline
stackup / layer-role / cross-layer-topology conclusions must never be
presented as live conclusions.

Trace verified by these tests (2026-12-10, HEAD 9584ce1):

- No live entry point imports the multilayer modules: nothing under
  `src/layout_polish/server/`, `src/layout_polish/bridge/` or the
  extension iframe imports `parser.stackup`, `checkers.layer_roles`,
  `checkers.cross_layer` or `checkers.role_overrides`, and no checker
  calls `identify_layer_roles` / `build_cross_layer_topology`
  (only tests do). The only production importers are the OFFLINE file
  loaders (`parser/eprj3_loader.py`, `parser/kicad_pcb.py`).
- The extension iframe only reads per-primitive layer ids via
  `getState_Layer`; `pcb_Layer` is never called anywhere in `src/` or
  `extensions/` (verified by a call-pattern scan below).
- The one live->audit bridge is `server/app.py` `execute("audit")` on a
  live snapshot ref: it resolves to the snapshot's re-materialised
  `.eprj3` manifest and runs `services.build_audit_report`, which is
  M1-M5 only and emits no stackup/roles/topology fields. A live snapshot
  is re-loaded by the OFFLINE loader, so an offline stackup may be
  computable from the re-materialised stream -- but that is an offline
  conclusion about a file, not a live-verified one (whether the real
  live `documentSource` even carries LAYER_PHYS records is unverified).
  The live report surface therefore states all three fields as
  "unknown" explicitly (`LiveSnapshot.to_public_dict()["multilayer"]`),
  in a separate field from any offline result, instead of inheriting
  the offline conclusion or leaving the field absent.
"""

from __future__ import annotations

import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.checkers.layer_roles import identify_layer_roles  # noqa: E402
from layout_polish.parser.eprj3_loader import load_pcb_file  # noqa: E402
from layout_polish.server.live_snapshot import (  # noqa: E402
    LIVE_MULTILAYER_UNKNOWN,
    LiveSnapshot,
)
from layout_polish.services import build_audit_report  # noqa: E402

SAMPLES_DIR = ROOT / "samples"
EXT_IFRAME = ROOT / "extensions" / "layout-polish-eext" / "iframe" / "index.html"

# Qualified references that would mean a live code path consumes the
# offline multilayer modules. Bare words (e.g. the "layer_roles" key of
# the unknown block itself) are not matches: only module paths and the
# public entry-point names count.
_MULTILAYER_REFS = (
    "parser.stackup",
    "parser/kicad",
    "checkers.layer_roles",
    "checkers.cross_layer",
    "checkers.role_overrides",
    "identify_layer_roles",
    "build_cross_layer_topology",
    "build_stackup",
    "load_role_overrides",
)

# Multilayer field names that must never appear in an audit report:
# the audit the server runs for a live snapshot cannot carry multilayer
# conclusions, because the audit never emits them.
_MULTILAYER_FIELDS = ("stackup", "layer_roles", "cross_layer_topology", "multilayer")


def _make_snapshot(base: Path) -> LiveSnapshot:
    return LiveSnapshot(
        snapshot_id="live_20261210_000000_aaaaaaaa",
        mode="document_source",
        project_name="LiveProject",
        root_dir=base,
        eprj3_dir=base / "project",
        manifest_path=base / "project" / "LiveProject.eprj3",
        active_pcb_path=base / "project" / "pcb" / "PCB1.epcb2",
        active_pcb_title="PCB1",
        active_pcb_uuid="live-pcb-uuid",
        active_pcb_index=0,
        pcb_count=1,
        has_schematic=False,
    )


def _walk_dicts(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk_dicts(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk_dicts(item)


class TestLiveMultilayerUnknown(unittest.TestCase):
    def test_live_snapshot_public_dict_marks_multilayer_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            snap = _make_snapshot(Path(tmp))
            public = snap.to_public_dict()
        block = public["multilayer"]
        self.assertEqual(block["stackup"], "unknown")
        self.assertEqual(block["layer_roles"], "unknown")
        self.assertEqual(block["cross_layer_topology"], "unknown")
        self.assertEqual(block["source"], "live")
        self.assertIn("E12", block["reason"])
        self.assertIn("pcb_Layer", block["reason"])
        self.assertIn("offline conclusions must not", block["reason"])
        # The block is a copy: mutating a returned dict must not change
        # the shared constant or the next report.
        block["stackup"] = "complete"
        self.assertEqual(LIVE_MULTILAYER_UNKNOWN["stackup"], "unknown")
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                _make_snapshot(Path(tmp)).to_public_dict()["multilayer"]["stackup"],
                "unknown",
            )

    def test_no_live_entry_point_imports_multilayer_modules(self) -> None:
        live_roots = [
            ROOT / "src" / "layout_polish" / "server",
            ROOT / "src" / "layout_polish" / "bridge",
        ]
        hits: list[str] = []
        for root in live_roots:
            for path in sorted(root.rglob("*.py")):
                text = path.read_text(encoding="utf-8")
                for ref in _MULTILAYER_REFS:
                    if ref in text:
                        hits.append(f"{path.relative_to(ROOT)}: {ref}")
        iframe = EXT_IFRAME.read_text(encoding="utf-8")
        for ref in _MULTILAYER_REFS:
            if ref in iframe:
                hits.append(f"extensions iframe: {ref}")
        self.assertEqual(hits, [])

    def test_pcb_layer_api_is_never_called(self) -> None:
        # Call-pattern scan (not a bare-word scan: the unknown block's
        # reason text legitimately names the API as unverified).
        call_re = re.compile(r"pcb_Layer\s*[\.(]")
        hits: list[str] = []
        for root in (ROOT / "src", ROOT / "extensions"):
            for path in sorted(root.rglob("*")):
                if path.suffix not in (".py", ".js", ".html"):
                    continue
                if "__pycache__" in path.parts:
                    continue
                if call_re.search(path.read_text(encoding="utf-8", errors="replace")):
                    hits.append(str(path.relative_to(ROOT)))
        self.assertEqual(hits, [])

    def test_live_audit_path_delegates_to_offline_m1_m5_audit(self) -> None:
        app_source = (
            ROOT / "src" / "layout_polish" / "server" / "app.py"
        ).read_text(encoding="utf-8")
        audit_at = app_source.index('command == "audit"')
        branch = app_source[audit_at : audit_at + 800]
        self.assertIn("services.build_audit_report", branch)
        self.assertNotIn("layer_roles", branch)
        self.assertNotIn("cross_layer", branch)
        self.assertNotIn("stackup", branch)

    def test_offline_audit_report_carries_no_multilayer_fields(self) -> None:
        report = build_audit_report(SAMPLES_DIR / "stm32f405_board")
        offenders: list[str] = []
        for node in _walk_dicts(report):
            for field in _MULTILAYER_FIELDS:
                if field in node:
                    offenders.append(field)
        self.assertEqual(offenders, [])
        # The audit really ran (not an empty report): M1-M5 present.
        board = report["boards"][0]
        self.assertIn("M1_silkscreen_audit", board)
        self.assertIn("M5_ground_system", board)

    def test_live_unknown_does_not_inherit_offline_stackup(self) -> None:
        # Same board, two provenances kept in separate fields: the
        # OFFLINE loader computes a complete stackup and a real role
        # table from the file, while the LIVE report still says unknown.
        pcb = load_pcb_file(SAMPLES_DIR / "stm32f405_board" / "pcb" / "PCB1.epcb2")
        self.assertEqual(pcb.stackup.completeness, "complete")
        roles = identify_layer_roles(pcb).to_dict()
        self.assertTrue(roles["layers"])  # offline roles really exist
        with tempfile.TemporaryDirectory() as tmp:
            live_block = _make_snapshot(Path(tmp)).to_public_dict()["multilayer"]
        self.assertEqual(live_block["stackup"], "unknown")
        self.assertEqual(live_block["layer_roles"], "unknown")
        self.assertEqual(live_block["cross_layer_topology"], "unknown")


if __name__ == "__main__":
    unittest.main()
