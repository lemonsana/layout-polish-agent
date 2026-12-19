"""Per-board schematic pairing in list_findings / selective-fix / Studio audit.

Regression for the merged-schematic wiring bug (CONSTRAINT-SHEET-ONSITE.md
§3): ``merge_schematics`` is first-wins per designator, so resolving every
board's chip models from the merged schematic misread Lin Hai boards --
main-board connector U4 as an ME6210 LDO, U5 as an NDP23511KC DCDC,
power-board buck U1 as an LDO -- and, with constraint sheets on, produced
spurious DS pin-mismatch findings for those phantom chips. The fix pairs
each board with its own schematic sheet (``services._board_schematic``),
merged fallback only when unpaired.

These tests prove, on the real Lin Hai project:
- list_findings reports no phantom power modules (U4/U5 gone; the real U3
  LDO with its 0.0% ref-layer ERROR surfaced; power U1 a DCDC, not an LDO);
- with the 4-sheet store the spurious DS findings disappear (0 DS);
- the same calls with the merged schematic still produce the phantoms
  (the test discriminates -- it would have failed before the fix);
- selective-fix baseline / fresh / verify agree (dry-run, no false BLOCKED);
- the Studio snapshot audit (``studio_geometry``) uses the same pairing;
- single-board projects and the twin USB boards are byte-identical to the
  old merged-schematic output (zero-difference gate).

Lin Hai tests skip cleanly when the evidence .epro2 is absent.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish import services  # noqa: E402
from layout_polish.checkers.constraint_sheet import ConstraintSheetStore  # noqa: E402
from layout_polish.parser.eprj3_loader import load_eprj3_project  # noqa: E402
from layout_polish.parser.epro2_unpacker import unpack_epro2_to_eprj3  # noqa: E402
from layout_polish.selective import collect_findings  # noqa: E402
from layout_polish.server.app import BridgeBackend  # noqa: E402

LINHAI_EPRO2 = Path(
    os.environ.get(
        "LINHAI_EPRO2",
        str(Path.home() / "workspace/multilayer-cases/evidence"
            / "linhai-feikong-087c7b347c3244579c76167bc487ca72.epro2"),
    )
)
LINHAI_SHA256 = "04ef9897fad544d1985b743af4c13b0a61e46726d550cd17e0beaab36eba1bee"
STM32_SHEET = Path.home() / "workspace/multilayer-cases/evidence" / "onsite-demo" / "sheets" / "stm32f405rgt6w.json"
BUNDLED_SHEETS = ROOT / "src/layout_polish/checkers/data/constraint_sheets"

MAIN_TITLE = "主控板V2.1-4层"
POWER_TITLE = "电源板V2.0"
SAMPLES = ("stm32f405_board", "usb_hub_board", "current_0_20ma_board")


def _linhai_available() -> bool:
    if not LINHAI_EPRO2.is_file():
        return False
    return hashlib.sha256(LINHAI_EPRO2.read_bytes()).hexdigest() == LINHAI_SHA256


def _hash_tree(root: Path) -> dict[str, str]:
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            out[str(p.relative_to(root))] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def _board(payload: dict, title: str) -> dict:
    for b in payload["boards"]:
        if b["pcb_title"] == title:
            return b
    raise AssertionError(f"board {title!r} not in payload: {[b['pcb_title'] for b in payload['boards']]}")


def _m5_low_ref(board: dict) -> list[dict]:
    return [f for f in board["findings"] if f["rule"] == "LOW_REF_GND_COVERAGE"]


def _ds(board: dict) -> list[dict]:
    # DS violations only; DS_COVERAGE_GAP is the P2 explicit uncovered-chip
    # report (UNKNOWN), not a spurious datasheet finding.
    return [f for f in board["findings"]
            if f["rule"].startswith("DS_") and f["rule"] != "DS_COVERAGE_GAP"]


@unittest.skipUnless(_linhai_available(), "Lin Hai .epro2 evidence file not present")
class TestPerBoardPairingLinhai(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.tmp = Path(cls._tmp.name)
        manifest = unpack_epro2_to_eprj3(LINHAI_EPRO2, cls.tmp, sanitize=True)
        cls.manifest = str(manifest)
        cls.project = load_eprj3_project(manifest)
        cls.by_title = {pcb.title: pcb for pcb in cls.project.pcbs}
        # 4-sheet store: bundled 3 + generated STM32 sheet (evidence, not bundled).
        store_dir = cls.tmp / "sheets4"
        store_dir.mkdir()
        for p in BUNDLED_SHEETS.glob("*.json"):
            shutil.copy(p, store_dir / p.name)
        if STM32_SHEET.is_file():
            shutil.copy(STM32_SHEET, store_dir / STM32_SHEET.name)
        cls.store4 = ConstraintSheetStore.load_dir(store_dir)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_list_findings_main_board_no_phantom_modules(self) -> None:
        """Main board: connector U4/U5 are not power modules; the real U3
        LDO and its 0.0% L15 ref-layer ERROR surface."""
        payload = services.list_findings(self.manifest)
        main = _board(payload, MAIN_TITLE)
        self.assertEqual(main["total"], 69)  # 76 -8 Stage2b 误报消除 +1 a2fba1e SILKSCREEN_COVERAGE_UNKNOWN D 类（无可见位号丝印覆盖提示）
        lows = _m5_low_ref(main)
        anchors = {f["finding_id"].split(":")[2] for f in lows}
        self.assertNotIn("U4", anchors)
        self.assertNotIn("U5", anchors)
        self.assertEqual(anchors, {"U3"})
        u3 = lows[0]
        self.assertEqual(u3["severity"], "WARN")  # Batch B P1-1: B-class unified WARN
        self.assertEqual(u3["alert_class"], "B")
        self.assertIn("LDO 芯片 U3", u3["detail"])
        self.assertIn("0.0%", u3["detail"])
        # No phantom text anywhere in the main board's M5 findings.
        for f in main["findings"]:
            if f["module"] == "M5":
                self.assertNotIn("芯片 U4", f["detail"])
                self.assertNotIn("芯片 U5", f["detail"])

    def test_list_findings_power_board_buck_not_ldo(self) -> None:
        """Power board: U1/U4 are DCDC bucks -- never LDOs. Since
        6f76dd4 (ADR-018) M5 measures coverage only against an adjacent
        own-net solid pour; the adjacent L15 is UNUSED_DECLARED, so
        coverage is honestly unmeasured (REFERENCE_UNRESOLVED, D class)
        instead of the old non-adjacent-reference 77.8%/28.4%
        LOW_REF_GND_COVERAGE values."""
        payload = services.list_findings(self.manifest)
        power = _board(payload, POWER_TITLE)
        self.assertEqual(power["total"], 15)  # 14 +1 M345 GROUND_ISOLATION_INTENT_UNKNOWN D (keepout isolation intent unjudged); 11 +3 net: 6f76dd4/ADR-018 replaces measured-coverage M5 findings with 7 REFERENCE_UNRESOLVED D (U1-U5 + L1/L2 slot)
        self.assertEqual(_m5_low_ref(power), [])
        unres = {f["finding_id"].split(":")[2]: f for f in power["findings"]
                 if f["rule"] == "REFERENCE_UNRESOLVED"}
        # Phase 4 M5: U3 (connector) and U4 are topology-only candidates
        # -> POWER_MODULE_UNCONFIRMED (UNKNOWN), not audited as DCDC.
        self.assertEqual(set(unres), {"L1", "L2", "U1", "U2", "U5"})
        unconf = {f["finding_id"].split(":")[2] for f in power["findings"]
                  if f["rule"] == "POWER_MODULE_UNCONFIRMED"}
        self.assertEqual(unconf, {"U3", "U4"})
        for des in ("U1",):
            self.assertEqual(unres[des]["severity"], "WARN")
            self.assertEqual(unres[des]["alert_class"], "D")
            self.assertIn(f"{des}（GND）", unres[des]["detail"])
            self.assertIn("L15=UNUSED_DECLARED", unres[des]["detail"])
            self.assertIn("未测量覆盖率", unres[des]["detail"])
        self.assertIn("L15=UNUSED_DECLARED", unres["L1"]["detail"])
        self.assertIn("L16=UNUSED_DECLARED", unres["L2"]["detail"])
        for f in power["findings"]:
            if f["module"] == "M5":
                self.assertNotIn("LDO 芯片 U4", f["detail"])
        # Unresolved findings no longer name the module type, so the
        # pairing discrimination is pinned on the audit modules: paired
        # schematic reads U1/U4 as DCDC (merged reads both as LDO, see
        # the contrast test), with coverage unmeasured (null, ADR-018).
        snap = services._audit_single_snapshot(
            self.by_title[POWER_TITLE],
            services._board_schematic(self.project, self.by_title[POWER_TITLE]),
        )
        mods = {m.designator: m for m in snap.ground.power_modules}
        self.assertEqual(mods["U1"].module_type, "DCDC")
        self.assertNotIn("U4", mods)  # topology-only: unconfirmed, not audited
        self.assertIsNone(mods["U1"].ic_gnd_coverage_pct)

    def test_list_findings_with_sheets_no_spurious_ds(self) -> None:
        """With all four sheets, the phantom models no longer trigger DS
        pin-mismatch findings: the boards are correct on every checked
        item (0 DS violations; totals grow only by DS_COVERAGE_GAP
        findings for chips without sheets, P2)."""
        plain = services.list_findings(self.manifest)
        with_sheets = services.list_findings(self.manifest, constraint_sheets=self.store4)
        for plain_board, board in zip(plain["boards"], with_sheets["boards"]):
            gaps = [f for f in board["findings"] if f["rule"] == "DS_COVERAGE_GAP"]
            self.assertEqual(board["total"], plain_board["total"] + len(gaps),
                             board["pcb_title"])
            self.assertEqual(_ds(board), [], board["pcb_title"])

    def test_merged_schematic_contrast_still_produces_phantoms(self) -> None:
        """The old wiring, called directly: the merged schematic still
        produces the phantom modules and the spurious DS findings. This
        is the control -- it proves the tests above discriminate and
        would have failed before the fix."""
        main_pcb = self.by_title[MAIN_TITLE]
        merged = collect_findings(main_pcb, self.project.schematic, constraint_sheets=self.store4)
        lows = {f.finding_id.split(":")[2]: f for f in merged.findings if f.rule == "LOW_REF_GND_COVERAGE"}
        self.assertIn("U4", lows)
        self.assertIn("LDO 芯片 U4", lows["U4"].detail)
        self.assertIn("67.9%", lows["U4"].detail)
        self.assertIn("U5", lows)
        self.assertIn("DCDC 芯片 U5", lows["U5"].detail)
        self.assertIn("25.9%", lows["U5"].detail)
        self.assertNotIn("U3", lows)
        ds = [f for f in merged.findings if f.rule.startswith("DS_") and f.rule != "DS_COVERAGE_GAP"]
        self.assertEqual(len(ds), 2)
        self.assertEqual({f.finding_id.split(":")[1] for f in ds}, {"U1", "U4"})

        power_pcb = self.by_title[POWER_TITLE]
        merged_power = collect_findings(power_pcb, self.project.schematic, constraint_sheets=self.store4)
        # 6f76dd4/ADR-018: the power board's adjacent L15 is
        # UNUSED_DECLARED, so even the merged wiring no longer surfaces
        # the phantom LDO as a measured LOW_REF_GND_COVERAGE detail --
        # U4 is REFERENCE_UNRESOLVED (D class, coverage unmeasured).
        # The control still discriminates via the 2 spurious DS
        # findings and the phantom module types below.
        power_lows = [f for f in merged_power.findings if f.rule == "LOW_REF_GND_COVERAGE"]
        self.assertEqual(power_lows, [])
        power_unres = {f.finding_id.split(":")[2]: f for f in merged_power.findings
                       if f.rule == "REFERENCE_UNRESOLVED"}
        self.assertEqual(set(power_unres), {"L1", "L2", "U1", "U4", "U5"})
        self.assertEqual(power_unres["U4"].severity, "WARN")
        self.assertEqual(power_unres["U4"].alert_class, "D")
        self.assertIn("U4（GND）", power_unres["U4"].detail)
        self.assertIn("未测量覆盖率", power_unres["U4"].detail)
        power_ds = [f for f in merged_power.findings if f.rule.startswith("DS_") and f.rule != "DS_COVERAGE_GAP"]
        self.assertEqual(len(power_ds), 2)
        merged_snap = services._audit_single_snapshot(power_pcb, self.project.schematic)
        merged_mods = {m.designator: m for m in merged_snap.ground.power_modules}
        self.assertEqual(merged_mods["U1"].module_type, "LDO")  # phantom
        self.assertEqual(merged_mods["U4"].module_type, "LDO")  # phantom

    def test_selective_fix_baseline_fresh_verify_agree(self) -> None:
        """list_findings -> selective-fix (dry-run) on the main board:
        the baseline collected by list_findings and the fresh/verify
        collections inside run_selective_fix use the same per-board
        schematic, so the precheck never reports a stale-baseline
        false BLOCKED and the dry-run completes as APPLIED_UNVERIFIED."""
        payload = services.list_findings(self.manifest, pcb_title=MAIN_TITLE)
        main = payload["boards"][0]
        # M3 gnd-via findings apply cleanly in dry-run; the board's three
        # fixable M2 findings are all legitimately skipped by the chamfer
        # optimizer (T-junctions), unrelated to this fix.
        fixable = [f for f in main["findings"] if f["module"] == "M3" and f["fixable"]]
        self.assertTrue(fixable, "main board should have a fixable M3 finding")
        fid = fixable[0]["finding_id"]
        before = _hash_tree(Path(self.manifest))
        res = services.run_selective_fix(
            self.manifest, finding_ids=[fid], dry_run=True, pcb_title=MAIN_TITLE
        )
        board = res["boards"][0]
        statuses = {r["finding_id"]: r["status"] for r in board["results"]}
        self.assertEqual(statuses[fid], "APPLIED_UNVERIFIED")
        self.assertNotIn("BLOCKED", statuses.values())
        self.assertEqual(board["total_findings"], main["total"])
        self.assertEqual(_hash_tree(Path(self.manifest)), before, "dry-run must not touch disk")

        # Explicit-baseline UI flow: collections built with the same
        # per-board schematic the service now uses.
        main_pcb = self.by_title[MAIN_TITLE]
        baseline = collect_findings(main_pcb, services._board_schematic(self.project, main_pcb))
        res2 = services.run_selective_fix(
            self.manifest, finding_ids=[fid], dry_run=True,
            pcb_title=MAIN_TITLE, baseline=[baseline],
        )
        statuses2 = {r["finding_id"]: r["status"] for r in res2["boards"][0]["results"]}
        self.assertEqual(statuses2[fid], "APPLIED_UNVERIFIED")
        self.assertNotIn("BLOCKED", statuses2.values())

    def test_studio_geometry_per_board_audit(self) -> None:
        """The Studio snapshot audit pairs the same way: main board shows
        the real U3 LDO 0.0% ERROR and no U4/U5 phantoms; power board
        shows U1 as a DCDC buck whose coverage is unmeasured since
        6f76dd4/ADR-018 (adjacent L15 UNUSED_DECLARED), not 77.8%."""
        env_file = self.tmp / ".env"
        env_file.write_text("", encoding="utf-8")
        backend = BridgeBackend(
            samples_dirs=[], env_path=env_file, report_dir=self.tmp / "reports",
            live_snapshot_dir=self.tmp / "live", studio_workspace_dir=self.tmp / "studio",
        )
        main_idx = next(i for i, p in enumerate(self.project.pcbs) if p.title == MAIN_TITLE)
        geom = backend.studio_geometry(self.manifest, pcb_index=main_idx)
        ground = geom["audit"]["M5_ground_system"]
        details = [i.get("detail", "") for i in ground.get("issues", [])]
        self.assertTrue(any("LDO 芯片 U3" in d and "0.0%" in d for d in details))
        self.assertFalse(any("芯片 U4" in d or "芯片 U5" in d for d in details))

        power_idx = next(i for i, p in enumerate(self.project.pcbs) if p.title == POWER_TITLE)
        geom_power = backend.studio_geometry(self.manifest, pcb_index=power_idx)
        power_m5 = geom_power["audit"]["M5_ground_system"]
        power_details = [i.get("detail", "") for i in power_m5.get("issues", [])]
        self.assertTrue(any("U1（GND）" in d and "L15=UNUSED_DECLARED" in d
                            and "未测量覆盖率" in d for d in power_details))
        self.assertFalse(any("77.8%" in d for d in power_details))
        self.assertFalse(any("LDO 芯片 U4" in d for d in power_details))
        power_mods = {m["designator"]: m for m in power_m5.get("power_modules", [])}
        self.assertEqual(power_mods["U1"]["module_type"], "DCDC")
        self.assertNotIn("U4", power_mods)  # topology-only unconfirmed
        self.assertIsNone(power_mods["U1"]["ic_gnd_coverage_pct"])
        self.assertEqual(power_mods["U1"]["status"], "WARN")


class TestPerBoardPairingZeroDifference(unittest.TestCase):
    """Single-board projects (and the twin USB boards) must be
    byte-identical to the old merged-schematic output.

    ``list_findings`` additionally attaches the stage-3
    ``layout_gate_assessments`` service-layer key per board; that key
    is asserted present and then stripped before the zero-difference
    comparison (it is not part of the FindingCollection output)."""

    def test_single_board_samples_unchanged(self) -> None:
        for name in SAMPLES:
            with self.subTest(board=name):
                proj = load_eprj3_project(ROOT / "samples" / name)
                self.assertEqual(len(proj.pcbs), 1)
                listed = services.list_findings(str(ROOT / "samples" / name))
                board = dict(listed["boards"][0])
                self.assertIn("layout_gate_assessments", board)
                board.pop("layout_gate_assessments")
                direct = collect_findings(proj.pcbs[0], proj.schematic).to_dict()
                self.assertEqual(
                    json.dumps(board, sort_keys=True, ensure_ascii=False),
                    json.dumps(direct, sort_keys=True, ensure_ascii=False),
                )

    @unittest.skipUnless(_linhai_available(), "Lin Hai .epro2 evidence file not present")
    def test_linhai_usb_twin_boards_unchanged(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        try:
            manifest = unpack_epro2_to_eprj3(LINHAI_EPRO2, Path(tmp.name), sanitize=True)
            proj = load_eprj3_project(manifest)
            listed = services.list_findings(str(manifest))
            by_title = {b["pcb_title"]: b for b in listed["boards"]}
            for pcb in proj.pcbs:
                if pcb.title.startswith("USB小板"):
                    board = dict(by_title[pcb.title])
                    self.assertIn("layout_gate_assessments", board)
                    board.pop("layout_gate_assessments")
                    direct = collect_findings(pcb, proj.schematic).to_dict()
                    self.assertEqual(
                        json.dumps(board, sort_keys=True, ensure_ascii=False),
                        json.dumps(direct, sort_keys=True, ensure_ascii=False),
                        pcb.title,
                    )
        finally:
            tmp.cleanup()


class TestRunReportPairing(unittest.TestCase):
    """run_report (item 6) uses the same per-board pairing as
    list_findings: the HTML report's M5 modules for the Lin Hai main
    board must be the real U3 LDO, not the phantom U4/U5 from the merged
    schematic; single-board reports are byte-identical to before."""

    def test_single_board_samples_metrics_unchanged(self) -> None:
        for name in SAMPLES:
            with self.subTest(board=name):
                proj = load_eprj3_project(ROOT / "samples" / name)
                self.assertEqual(len(proj.pcbs), 1)
                with tempfile.TemporaryDirectory() as tmp:
                    out = Path(tmp) / "report.html"
                    payload = services.run_report(str(ROOT / "samples" / name), out=out)
                    self.assertTrue(out.is_file())
                    self.assertFalse(payload["multi_board"])
                    snap = services._audit_single_snapshot(proj.pcbs[0], proj.schematic)
                    self.assertEqual(payload["before_metrics"], snap.metrics())
                    # Determinism of the audit itself: a second run reports
                    # identical metrics. (The HTML file embeds a generation
                    # timestamp, so its bytes differ run to run -- that is
                    # pre-existing behaviour, not an audit change.)
                    out2 = Path(tmp) / "report2.html"
                    payload2 = services.run_report(str(ROOT / "samples" / name), out=out2)
                    self.assertEqual(payload["before_metrics"], payload2["before_metrics"])


@unittest.skipUnless(_linhai_available(), "Lin Hai .epro2 evidence file not present")
class TestRunReportPairingLinhai(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls._manifest = unpack_epro2_to_eprj3(LINHAI_EPRO2, Path(cls._tmp.name), sanitize=True)
        cls.project = load_eprj3_project(cls._manifest)
        cls.by_title = {p.title: p for p in cls.project.pcbs}

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_main_board_report_has_real_u3_not_phantoms(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            payload = services.run_report(
                str(self._manifest), out=str(Path(tmp) / "index.html"), all_boards=True
            )
        by_title = {b["board_title"]: b for b in payload["boards"]}
        main = by_title[MAIN_TITLE]
        self.assertEqual(main["before_metrics"]["m5_power_modules"], 1)
        self.assertEqual(main["before_metrics"]["m5_issues"], 21)  # 18 + FAR_CAP逐电容拆分 +3 (P2-2)
        # The merged schematic would give 2 phantom modules and 17 issues.
        snap = services._audit_single_snapshot(
            self.by_title[MAIN_TITLE], self.project.schematic
        )
        self.assertEqual(snap.metrics()["m5_power_modules"], 2)
        self.assertEqual(snap.metrics()["m5_issues"], 17)
        self.assertEqual(
            [m.designator for m in snap.ground.power_modules], ["U4", "U5"]
        )
        paired = services._audit_single_snapshot(
            self.by_title[MAIN_TITLE],
            services._board_schematic(self.project, self.by_title[MAIN_TITLE]),
        )
        self.assertEqual([m.designator for m in paired.ground.power_modules], ["U3"])

    def test_power_board_report_modules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            payload = services.run_report(
                str(self._manifest), out=str(Path(tmp) / "index.html"), all_boards=True
            )
        by_title = {b["board_title"]: b for b in payload["boards"]}
        power = by_title[POWER_TITLE]
        # Phase 4 M5: 3 confirmed modules (U1/U2/U5); U3 connector + U4
        # topology-only are POWER_MODULE_UNCONFIRMED instead of audited.
        self.assertEqual(power["before_metrics"]["m5_power_modules"], 3)
        self.assertEqual(power["before_metrics"]["m5_issues"], 9)  # 8 +1 M345 GROUND_ISOLATION_INTENT_UNKNOWN D


if __name__ == "__main__":
    unittest.main()
