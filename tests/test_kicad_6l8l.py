"""6/8-layer KiCad end-to-end checks (Phase 4, item 4).

Boards (public repos, fetched read-only into /tmp, never copied into
the project tree or samples/):
- 6L: antmicro/stm32h7-hdmi-board-sodimm,
  `stm32h7-hdmi-board-sodimm-module.kicad_pcb` (Apache-2.0).
- 8L: pinguz97/Zynq-SoM, `Zynq_SoM.kicad_pcb` (CERN-OHL-S-2.0).

Declared stackups (read from the files' `(setup (stackup ...))`
headers as plain text):
- 6L: F.Cu + In1..In4.Cu + B.Cu, 0.035 mm copper, prepreg 0.1195 /
  core 0.13 / prepreg 0.239 / core 0.13 / prepreg 0.1195 mm, FR4
  (epsilon_r 4.3), copper finish None; total ~0.97 mm.
- 8L: F.Cu + In1..In6.Cu + B.Cu, 0.035 mm outer / 0.0152 mm inner
  copper, prepreg 0.0764 / core 0.2 / prepreg 0.1528 / core 0.2 /
  prepreg 0.1528 / core 0.2 / prepreg 0.0764 mm, FR4 (epsilon_r
  3.91/4.36), ENIG finish; total ~1.24 mm.

First engine run: 2026-12-11, after the user's plain-words approval
(KICAD_6L8L_APPROVED=1). Both tests pass; exact first-run measurements
are pinned below (roles per layer, event counts, stitching verdicts,
parse counts) and recorded in PHASE4-REPORT.md §4.4. A future parser
change that moves these numbers fails loudly here instead of drifting
silently.

NOTE (P1 remediation): the pinned stitching counts below are the
2026-12-11 first-run numbers. The M6c evidence-grading fix (disjoint
transition with an unconfirmed reference side grades C, not B; bridging
is existential over the window) will move the B/C split -- on the 8L
role pattern every routed transition has an unconfirmed reference side,
so B405/C66 is expected to become predominantly C with the same total.
Re-pin from a board-present run; do not edit these numbers blind.

APPROVAL GATE: the engine runs are blocked in this session by a system
execution-risk notice on the fetched files. These tests skip unless
ALL of: the file is present, its sha256 matches, AND the environment
variable KICAD_6L8L_APPROVED=1 is set (user approval to process the
fetched content). Set KICAD_6L_PCB / KICAD_8L_PCB to point at another
copy of the same files.
"""

from __future__ import annotations

import hashlib
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.checkers.cross_layer import build_cross_layer_topology  # noqa: E402
from layout_polish.checkers.layer_roles import identify_layer_roles  # noqa: E402
from layout_polish.checkers.multilayer_config import dispatch_for_board  # noqa: E402
from layout_polish.checkers.stitching import assess_layer_change_stitching  # noqa: E402
from layout_polish.parser.kicad_pcb import parse_kicad_pcb_file  # noqa: E402

KICAD_6L_PCB = Path(
    os.environ.get(
        "KICAD_6L_PCB",
        "/tmp/kicad-6l/stm32h7-hdmi-board-sodimm-module.kicad_pcb",
    )
)
KICAD_6L_SHA256 = "72ba10d7a92f976e731acc248958ac02d0b7b3dbe5e2f5ccbab0b2008803bf3e"
KICAD_8L_PCB = Path(
    os.environ.get(
        "KICAD_8L_PCB",
        "/tmp/kicad-8l/Zynq_SoM.kicad_pcb",
    )
)
KICAD_8L_SHA256 = "35bdb391b1d4c6bc5c60e27e1a4c9378aa1796ea270fef3d52b2730b4f8f8c0b"


def _approved(path: Path, sha: str) -> bool:
    """File present + sha matches + explicit user approval to process it."""
    if os.environ.get("KICAD_6L8L_APPROVED") != "1":
        return False
    if not path.is_file():
        return False
    return hashlib.sha256(path.read_bytes()).hexdigest() == sha


class TestKicadSixLayer(unittest.TestCase):
    @unittest.skipUnless(
        _approved(KICAD_6L_PCB, KICAD_6L_SHA256),
        "6L KiCad board not approved for processing (see module docstring)",
    )
    def test_parse_roles_topology(self) -> None:
        pcb, report = parse_kicad_pcb_file(KICAD_6L_PCB)
        self.assertEqual(len(pcb.stackup.copper_layers), 6)
        # First-run measurements (2026-12-11, PHASE4-REPORT.md §4.4).
        self.assertEqual(report.converted["segments"], 3929)
        self.assertEqual(report.converted["vias"], 247)
        self.assertEqual(report.converted["footprints"], 90)
        table = identify_layer_roles(pcb)
        self.assertEqual(table.declared_layer_count, 6)
        self.assertEqual(len(table.layers), 6)
        self.assertEqual(
            {lid: table.layers[lid].role for lid in table.declared_copper_layers},
            {1: "SIGNAL", 15: "GROUND_PLANE", 16: "SIGNAL",
             17: "SIGNAL", 18: "POWER_PLANE", 2: "SIGNAL"},
        )
        self.assertEqual(dispatch_for_board(pcb, role_table=table).route, "multilayer")
        topo = build_cross_layer_topology(pcb, config=None)
        self.assertEqual(topo.support_status, "supported")
        self.assertEqual(len(topo.ordered_copper_layers), 6)
        self.assertEqual(topo.summary["n_layer_change_vias"], 217)
        self.assertEqual(topo.summary["n_layer_change_events"], 309)
        stitching = assess_layer_change_stitching(pcb, topo, role_table=table)
        self.assertEqual(stitching.summary["n_events"], len(topo.events))
        self.assertEqual(
            stitching.summary,
            {"n_events": 309, "n_verdict_A": 85, "n_verdict_B": 224, "n_verdict_C": 0},
        )
        self.assertNotIn("电气安全", repr(topo.to_dict()))


class TestKicadEightLayer(unittest.TestCase):
    @unittest.skipUnless(
        _approved(KICAD_8L_PCB, KICAD_8L_SHA256),
        "8L KiCad board not approved for processing (see module docstring)",
    )
    def test_parse_roles_topology(self) -> None:
        pcb, report = parse_kicad_pcb_file(KICAD_8L_PCB)
        self.assertEqual(len(pcb.stackup.copper_layers), 8)
        # First-run measurements (2026-12-11, PHASE4-REPORT.md §4.4).
        self.assertEqual(report.converted["segments"], 6304)
        self.assertEqual(report.converted["vias"], 941)
        self.assertEqual(report.converted["footprints"], 288)
        table = identify_layer_roles(pcb)
        self.assertEqual(table.declared_layer_count, 8)
        self.assertEqual(len(table.layers), 8)
        self.assertEqual(
            {lid: table.layers[lid].role for lid in table.declared_copper_layers},
            {1: "MIXED_SIGNAL_POUR", 15: "UNUSED_DECLARED", 16: "UNKNOWN",
             17: "MIXED_SIGNAL_POUR", 18: "UNUSED_DECLARED",
             19: "MIXED_SIGNAL_POUR", 20: "UNUSED_DECLARED",
             2: "MIXED_SIGNAL_POUR"},
        )
        self.assertEqual(dispatch_for_board(pcb, role_table=table).route, "multilayer")
        topo = build_cross_layer_topology(pcb, config=None)
        self.assertEqual(topo.support_status, "supported")
        self.assertEqual(len(topo.ordered_copper_layers), 8)
        self.assertEqual(topo.summary["n_layer_change_vias"], 454)
        self.assertEqual(topo.summary["n_layer_change_events"], 471)
        stitching = assess_layer_change_stitching(pcb, topo, role_table=table)
        self.assertEqual(stitching.summary["n_events"], len(topo.events))
        self.assertEqual(
            stitching.summary,
            {"n_events": 471, "n_verdict_A": 0, "n_verdict_B": 405, "n_verdict_C": 66},
        )
        self.assertNotIn("电气安全", repr(topo.to_dict()))


if __name__ == "__main__":
    unittest.main()
