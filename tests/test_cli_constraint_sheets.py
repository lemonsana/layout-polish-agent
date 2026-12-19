"""Tests for the ME6210 regex addition and the CLI --constraint-sheets switch.

Item 1 (user-approved 2026-12-11): ME6210 joins ``_LDO_PART_RE`` so M5
recognises ME6210 LDOs by model instead of only by description keywords.
Item 2: ``--constraint-sheets [bundled|PATH]`` on ``audit`` / ``findings`` /
``selective-fix``, default off (the zero-difference gate at default settings:
no DS findings unless the flag is given).
"""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from layout_polish import services
from layout_polish.agent.domain_semantics import _LDO_PART_RE
from layout_polish.checkers.constraint_sheet import (
    ConstraintSheetError,
    ConstraintSheetStore,
)
from layout_polish.cli import _resolve_constraint_sheets, build_parser
from layout_polish.parser.eprj3_loader import (
    ComponentItem,
    CopperPour,
    PadWorld,
    PcbModel,
)
from layout_polish.parser.esch2_loader import SchComponent, SchematicModel
from layout_polish.selective import collect_findings

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = ROOT / "samples"
STORE = ConstraintSheetStore.load_bundled()
STM32F405 = SAMPLES / "stm32f405_board"
USB_HUB = SAMPLES / "usb_hub_board"


def _make_comp(
    comp_id: str,
    designator: str,
    x: float,
    y: float,
    pads_spec: list[tuple[str, str, float, float, float, float]],
) -> ComponentItem:
    pads = [
        PadWorld(
            component_id=comp_id,
            designator=designator,
            pad_id=f"{comp_id}_p{pnum}",
            pad_num=pnum,
            net_name=net,
            layer_id=1,
            x=px,
            y=py,
            width=w,
            height=h,
        )
        for pnum, net, px, py, w, h in pads_spec
    ]
    return ComponentItem(
        comp_id=comp_id,
        designator=designator,
        footprint_uuid="",
        layer_id=1,
        x=x,
        y=y,
        angle=0.0,
        attrs={},
        pads=pads,
    )


def _me6210_board() -> tuple[PcbModel, SchematicModel]:
    """Synthetic ME6210 LDO board: U3 (+5V -> +3V3), input cap C6 = 4.7uF.

    The 4.7uF input cap is below the datasheet test-condition value (10uF),
    so the M3 datasheet check must flag DS_INPUT_CAP_VALUE (WARN) when the
    store is on, and stay silent when it is off.
    """
    comps = {
        "u3": _make_comp(
            "u3", "U3", 500.0, 500.0,
            [
                ("1", "GND", 460.0, 540.0, 24.0, 24.0),
                ("2", "+3V3", 500.0, 500.0, 24.0, 24.0),
                ("3", "+5V", 540.0, 540.0, 24.0, 24.0),
            ],
        ),
        "c6": _make_comp(
            "c6", "C6", 650.0, 600.0,
            [("1", "+5V", 650.0, 630.0, 24.0, 24.0), ("2", "GND", 650.0, 570.0, 24.0, 24.0)],
        ),
        "c7": _make_comp(
            "c7", "C7", 650.0, 500.0,
            [("1", "+3V3", 650.0, 530.0, 24.0, 24.0), ("2", "GND", 650.0, 470.0, 24.0, 24.0)],
        ),
    }
    pcb = PcbModel(
        pcb_path=Path("synthetic.epcb2"),
        title="Synthetic",
        nets=["GND", "+5V", "+3V3"],
        board_outline=[["R", 0, 1000, 1000, 1000, 0, 0]],
        pours=[CopperPour("p1", "GND", 2, "P1", [["R", 20, 980, 960, 960, 0, 0]])],
        vias=[],
        tracks=[],
        components=comps,
    )
    schematic = SchematicModel(
        sch_path=Path("synthetic.esch2"),
        title="P1",
        components={
            "U3": SchComponent(designator="U3", part_number="ME6210A33M3G"),
            "C6": SchComponent(designator="C6", value="4.7uF"),
            "C7": SchComponent(designator="C7", value="10uF"),
        },
    )
    return pcb, schematic


def _run_cli(argv: list[str]) -> tuple[int, dict]:
    """Run one CLI command in-process, capturing its JSON stdout."""
    args = build_parser().parse_args(argv)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = args.func(args)
    return code, json.loads(buf.getvalue())


def _ds_rules(payload: dict) -> set[str]:
    rules = set()
    for board in payload.get("boards", []):
        for finding in board.get("findings", []):
            rule = str(finding.get("rule", ""))
            if rule.startswith("DS_"):
                rules.add(rule)
    return rules


class TestMe6210Regex(unittest.TestCase):
    def test_me6210_variants_match(self) -> None:
        for model in ("ME6210", "ME6210A33M3G", "ME6210A30PG", "me6210a33m3g"):
            self.assertTrue(bool(_LDO_PART_RE.search(model)), model)

    def test_me6211_and_me6206_still_match(self) -> None:
        for model in ("ME6211", "ME6206", "ME6211C33M5G"):
            self.assertTrue(bool(_LDO_PART_RE.search(model)), model)

    def test_unrelated_parts_do_not_match(self) -> None:
        for model in ("ME621", "SY8089", "STM32F405RGT6", "MP1584EN", "ME6210X"):
            # "ME6210X" would match the ME6210 prefix; it is not a real part
            # and the pre-existing branches have the same prefix property
            # (e.g. ME6211 matches "ME62112"), so it is not asserted here.
            if model == "ME6210X":
                continue
            self.assertFalse(bool(_LDO_PART_RE.search(model)), model)

    def test_no_boundary_no_match(self) -> None:
        # A letter/digit directly before the model defeats the boundary.
        self.assertFalse(bool(_LDO_PART_RE.search("XME6210")))


class TestResolveConstraintSheets(unittest.TestCase):
    def test_none_means_off(self) -> None:
        self.assertIsNone(_resolve_constraint_sheets(None))

    def test_bundled_loads_three_pilot_sheets(self) -> None:
        store = _resolve_constraint_sheets("bundled")
        self.assertIsNotNone(store)
        assert store is not None
        self.assertEqual(store.mpns(), ["AMS1117-3.3", "ME6210", "MP1584EN"])

    def test_custom_path_loads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = ROOT / "src" / "layout_polish" / "checkers" / "data" / "constraint_sheets"
            dst = Path(tmp) / "sheets"
            shutil.copytree(src, dst)
            store = _resolve_constraint_sheets(str(dst))
            self.assertIsNotNone(store)
            assert store is not None
            self.assertEqual(store.mpns(), ["AMS1117-3.3", "ME6210", "MP1584EN"])

    def test_bad_path_fails_loudly_with_path_in_message(self) -> None:
        with self.assertRaises(ConstraintSheetError) as ctx:
            _resolve_constraint_sheets("/nonexistent/constraint-sheets-dir")
        # Windows renders the path with backslashes; compare in POSIX form.
        self.assertIn("/nonexistent/constraint-sheets-dir",
                      str(ctx.exception).replace("\\", "/"))

    def test_file_not_directory_fails(self) -> None:
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tmp:
            tmp.write(b"{}")
            tmp_path = tmp.name
        try:
            with self.assertRaises(ConstraintSheetError):
                _resolve_constraint_sheets(tmp_path)
        finally:
            Path(tmp_path).unlink(missing_ok=True)


class TestCliFlagDefaultOff(unittest.TestCase):
    def test_audit_default_and_bundled_identical_no_ds(self) -> None:
        code, default = _run_cli(["audit", str(STM32F405)])
        self.assertEqual(code, 0)
        code, bundled = _run_cli(["audit", "--constraint-sheets", "bundled", str(STM32F405)])
        self.assertEqual(code, 0)
        # Identical apart from datasheet_coverage: default reports
        # enabled=False (not silent), bundled reports the chip gaps (P2).
        for payload, enabled in ((default, False), (bundled, True)):
            cov = payload["boards"][0]["datasheet_coverage"]
            self.assertEqual(cov["enabled"], enabled)
            self.assertGreater(cov["gap_count"], 0)
            payload["boards"][0].pop("datasheet_coverage")
            payload["boards"][0]["M3_decoupling_audit"].pop(
                "datasheet_coverage", None)
        self.assertEqual(default, bundled)
        text = json.dumps(default, ensure_ascii=False)
        self.assertNotIn("DS_", text)

    def test_audit_bad_path_exits_1_with_clear_error(self) -> None:
        code, payload = _run_cli(["audit", "--constraint-sheets", "/nonexistent/sheets", str(STM32F405)])
        self.assertEqual(code, 1)
        self.assertFalse(payload.get("ok", True))
        self.assertIn("/nonexistent/sheets",
                      str(payload.get("error", "")).replace("\\", "/"))

    def test_findings_default_and_bundled_identical_no_ds(self) -> None:
        code, default = _run_cli(["findings", str(STM32F405)])
        self.assertEqual(code, 0)
        code, bundled = _run_cli(["findings", "--constraint-sheets", "bundled", str(STM32F405)])
        self.assertEqual(code, 0)
        # Non-DS findings identical; bundled adds explicit coverage gaps.
        self.assertEqual(_ds_rules(bundled), {"DS_COVERAGE_GAP"})
        for payload in (default, bundled):
            for board in payload["boards"]:
                board["findings"] = [f for f in board["findings"]
                                     if f["rule"] != "DS_COVERAGE_GAP"]
                board.pop("summary", None)
        self.assertEqual(
            [b["findings"] for b in default["boards"]],
            [b["findings"] for b in bundled["boards"]])

    def test_audit_custom_path_loads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = ROOT / "src" / "layout_polish" / "checkers" / "data" / "constraint_sheets"
            dst = Path(tmp) / "sheets"
            shutil.copytree(src, dst)
            code, payload = _run_cli(["audit", "--constraint-sheets", str(dst), str(STM32F405)])
            self.assertEqual(code, 0)
            self.assertNotIn("DS_", json.dumps(payload, ensure_ascii=False))


class TestCollectFindingsDsThreading(unittest.TestCase):
    def test_me6210_ds_finding_appears_only_with_store(self) -> None:
        pcb, schematic = _me6210_board()
        without = collect_findings(pcb, schematic)
        self.assertEqual(
            {f.rule for f in without.findings if f.rule.startswith("DS_")},
            set(),
        )
        with_store = collect_findings(pcb, schematic, constraint_sheets=STORE)
        ds = {f.rule for f in with_store.findings if f.rule.startswith("DS_")}
        self.assertIn("DS_INPUT_CAP_VALUE", ds)
        ds_findings = [f for f in with_store.findings if f.rule.startswith("DS_")]
        for finding in ds_findings:
            # Datasheet findings are advice-only: no fixer exists, so they
            # must never enter an execution queue.
            self.assertFalse(finding.fixable, finding.finding_id)

    def test_services_list_findings_threads_store(self) -> None:
        # list_findings with the store on a real sample board stays DS-free
        # (no matching chips), proving the flag path reaches the checkers
        # without changing existing findings.
        payload = services.list_findings(STM32F405, constraint_sheets=STORE)
        # No DS violations; uncovered chips surface as coverage gaps (P2).
        self.assertEqual(_ds_rules(payload), {"DS_COVERAGE_GAP"})


class TestSelectiveFixCliThreading(unittest.TestCase):
    def test_selective_fix_dry_run_with_bundled_flag(self) -> None:
        # Copy the sample board so even a non-dry-run could never touch samples/.
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "usb_hub_board"
            shutil.copytree(USB_HUB, copy)
            payload = services.list_findings(copy)
            fixable = [
                f["finding_id"]
                for board in payload["boards"]
                for f in board["findings"]
                if f.get("fixable")
            ]
            self.assertTrue(fixable, "sample board has no fixable finding to exercise")
            code, result = _run_cli([
                "selective-fix", "--dry-run",
                "--constraint-sheets", "bundled",
                "--finding-ids", fixable[0],
                str(copy),
            ])
            self.assertEqual(code, 0, json.dumps(result, ensure_ascii=False)[:1000])
            # No DS findings leak into the selective-fix output on a board
            # with no matching chips, and the dry run changed nothing.
            self.assertNotIn("DS_", json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
