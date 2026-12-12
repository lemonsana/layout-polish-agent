"""Tests for the onsite constraint-sheet pipeline (identify -> fetch ->
extract -> validate -> wire).

Covers: per-board designator pairing (the §13 U1 collision), twin boards,
unknown models (never guessed), fetch failure handling (no public datasheet
-> honest no-sheet), extraction citation enforcement and station coverage,
validation gating, the CLI entry, and the bundled store staying at the
three pilot sheets (the demo sheet is generated, not bundled).
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.checkers.constraint_sheet import (
    STATIONS,
    ConstraintSheetError,
    ConstraintSheetStore,
)
from layout_polish.cli import main
from layout_polish.onsite.extract import (
    scaffold_work_order,
    validate_extracted_sheet,
    write_sheet,
)
from layout_polish.onsite.fetch import fetch_datasheet
from layout_polish.onsite.identify import identify_project
from layout_polish.onsite.pipeline import apply_sheet, run_onsite
from layout_polish.parser.eprj3_loader import (
    ComponentItem,
    CopperPour,
    Eprj3Project,
    PadWorld,
    PcbModel,
)
from layout_polish.parser.esch2_loader import SchComponent, SchPin, SchematicModel

STORE = ConstraintSheetStore.load_bundled()


def _pads(comp_id: str, designator: str, count: int) -> list[PadWorld]:
    return [
        PadWorld(
            component_id=comp_id,
            designator=designator,
            pad_id=f"{comp_id}_p{n}",
            pad_num=str(n),
            net_name="GND",
            layer_id=1,
            x=float(n),
            y=0.0,
            width=10.0,
            height=10.0,
        )
        for n in range(1, count + 1)
    ]


def _comp(comp_id: str, designator: str, pad_count: int) -> ComponentItem:
    return ComponentItem(
        comp_id=comp_id,
        designator=designator,
        footprint_uuid="",
        layer_id=1,
        x=0.0,
        y=0.0,
        angle=0.0,
        attrs={},
        pads=_pads(comp_id, designator, pad_count),
    )


def _sch_comp(designator: str, model: str | None, pin_count: int) -> SchComponent:
    comp = SchComponent(designator=designator, part_number=model or "")
    comp.pins = {
        str(n): SchPin(designator=designator, pin_id=str(n), pin_number=str(n), pin_name="")
        for n in range(1, pin_count + 1)
    }
    return comp


def _project() -> Eprj3Project:
    """Synthetic two-board project: main board U1=AT7456E (28 pins),
    top board U1=ME6210A33M3G (3 pins) -- the §13 designator collision."""
    main_pcb = PcbModel(
        pcb_path=Path("main.epcb2"),
        title="主控板",
        components={
            "u1": _comp("u1", "U1", 28),
            "u2": _comp("u2", "U2", 64),
            "r1": _comp("r1", "R1", 2),
        },
    )
    top_pcb = PcbModel(
        pcb_path=Path("top.epcb2"),
        title="顶盖板",
        components={
            "u1t": _comp("u1t", "U1", 3),
            "u2t": _comp("u2t", "U2", 8),
        },
    )
    main_sch = SchematicModel(
        sch_path=Path("main.esch2"),
        title="Schematic-main",
        components={
            "U1": _sch_comp("U1", "AT7456E", 28),
            "U2": _sch_comp("U2", "STM32F405RGT6W", 64),
            "R1": _sch_comp("R1", "10k", 2),
        },
    )
    top_sch = SchematicModel(
        sch_path=Path("top.esch2"),
        title="Schematic-top",
        components={
            "U1": _sch_comp("U1", "ME6210A33M3G", 3),
            "U2": _sch_comp("U2", "SPL06-001", 8),
        },
    )
    return Eprj3Project(
        root_dir=Path("synthetic"),
        manifest_path=Path("synthetic/.eprj3"),
        name="Synthetic",
        manifest={},
        pcbs=[main_pcb, top_pcb],
        schematics=[main_sch, top_sch],
    )


def _valid_sheet_dict(**overrides) -> dict:
    """A minimal valid sheet for a fake chip, covering all five stations."""
    sheet = {
        "schema_version": 1,
        "mpn": "TEST123",
        "match_names": ["TEST123"],
        "lcsc": None,
        "manufacturer": "Test Semi",
        "category": "mcu",
        "datasheet": {
            "title": "TEST123 datasheet",
            "revision": "Rev 1.0",
            "url": "https://example.invalid/test123.pdf",
        },
        "pin_maps": [
            {
                "package": "LQFP-64",
                "pins": [
                    {"num": "1", "name": "VBAT", "role": "power_input"},
                    {"num": "2", "name": "VSS", "role": "power_ground"},
                ],
            }
        ],
        "thermal_pad": None,
        "constraints": [
            {
                "id": "TEST123-PIN-MAP",
                "station": "pin_functions",
                "kind": "pin_net_match",
                "requirement": "VSS on GND, VBAT not on GND.",
                "source": {"section": "Pinouts and pin description", "pages": "5"},
                "check": {"type": "pin_net_match"},
            },
            {
                "id": "TEST123-ABS",
                "station": "abs_max",
                "kind": "reference_only",
                "requirement": "VDD-VSS -0.3 to 4.0 V.",
                "source": {"section": "Absolute maximum ratings", "pages": "10"},
                "check": None,
            },
            {
                "id": "TEST123-REC",
                "station": "recommended_op",
                "kind": "reference_only",
                "requirement": "VDD 1.8 to 3.6 V.",
                "source": {"section": "General operating conditions", "pages": "11"},
                "check": None,
            },
            {
                "id": "TEST123-APP",
                "station": "typical_application",
                "kind": "reference_only",
                "requirement": "100 nF per VDD pair, close to the pins.",
                "source": {"section": "Power supply scheme", "pages": "9"},
                "check": None,
            },
            {
                "id": "TEST123-LAYOUT",
                "station": "layout",
                "kind": "reference_only",
                "requirement": "Searched: no layout section in Rev 1.0.",
                "source": {"section": "Pinouts and pin description", "pages": "5"},
                "check": None,
            },
        ],
        "notes": ["layout: searched, no layout section in Rev 1.0"],
    }
    sheet.update(overrides)
    return sheet


def _fake_http(responses: dict[tuple[str, str], tuple[int, bytes]]):
    """A fake HTTP getter: {(method, url): (status, body)}; records calls."""
    calls: list[tuple[str, str]] = []

    def http_get(url: str, method: str = "GET"):
        calls.append((method, url))
        status, body = responses.get((method, url), (404, b""))
        return status, {}, body

    http_get.calls = calls  # type: ignore[attr-defined]
    return http_get


class TestIdentify(unittest.TestCase):
    def test_per_board_designator_collision(self):
        """§13: main-board U1 is AT7456E while top-board U1 is ME6210.

        The merged schematic would report one U1 for the whole project;
        per-board pairing must report both, correctly.
        """
        inventory = identify_project(_project(), store=STORE)
        main, top = inventory.boards
        self.assertEqual(main.board_title, "主控板")
        self.assertEqual(top.board_title, "顶盖板")
        main_u1 = next(c for c in main.chips if c.designator == "U1")
        top_u1 = next(c for c in top.chips if c.designator == "U1")
        self.assertEqual(main_u1.model, "AT7456E")
        self.assertEqual(top_u1.model, "ME6210A33M3G")
        self.assertEqual(main_u1.pcb_pad_count, 28)
        self.assertEqual(top_u1.pcb_pad_count, 3)
        # ME6210 has a bundled sheet; AT7456E does not.
        self.assertTrue(top_u1.has_sheet)
        self.assertEqual(top_u1.sheet_mpn, "ME6210")
        self.assertFalse(main_u1.has_sheet)

    def test_twin_boards_pair_harmlessly(self):
        """Two boards with identical designator sets and models pair fine."""
        project = _project()
        # A second, identical top schematic sheet (the Lin Hai USB-twin case).
        project.schematics.append(
            SchematicModel(
                sch_path=Path("top_1.esch2"),
                title="Schematic-top_1",
                components={
                    "U1": _sch_comp("U1", "ME6210A33M3G", 3),
                    "U2": _sch_comp("U2", "SPL06-001", 8),
                },
            )
        )
        twin = PcbModel(
            pcb_path=Path("top2.epcb2"),
            title="顶盖板_1",
            components={
                "u1x": _comp("u1x", "U1", 3),
                "u2x": _comp("u2x", "U2", 8),
            },
        )
        project.pcbs.append(twin)
        inventory = identify_project(project, store=STORE)
        twin_board = next(b for b in inventory.boards if b.board_title == "顶盖板_1")
        self.assertIn("twin", twin_board.pairing)
        self.assertEqual(
            next(c for c in twin_board.chips if c.designator == "U1").model,
            "ME6210A33M3G",
        )

    def test_unknown_model_never_guessed(self):
        """A chip with no schematic model is unknown -- not the designator."""
        project = _project()
        # Blank U2's model (designator set still matches, so the board still
        # pairs): the PCB still has the part, but its model is unknown.
        project.schematics[0].components["U2"].part_number = ""
        inventory = identify_project(project, store=STORE)
        main = inventory.boards[0]
        u2 = next(c for c in main.chips if c.designator == "U2")
        self.assertIsNone(u2.model)
        self.assertFalse(u2.has_sheet)
        self.assertIn("unknown", u2.note)
        self.assertIn("U2", main.unknown_models)
        # The sibling chip on the same board is unaffected.
        u1 = next(c for c in main.chips if c.designator == "U1")
        self.assertEqual(u1.model, "AT7456E")

    def test_pin_count_mismatch_flagged(self):
        """PCB 28 pads vs schematic 3 pins: model uncertain, flagged."""
        project = _project()
        project.schematics[0].components["U1"].pins = {
            str(n): SchPin(designator="U1", pin_id=str(n), pin_number=str(n), pin_name="")
            for n in range(1, 4)
        }
        inventory = identify_project(project, store=STORE)
        u1 = next(c for c in inventory.boards[0].chips if c.designator == "U1")
        self.assertFalse(u1.pin_count_match)
        self.assertIn("mismatch", u1.note)

    def test_non_chips_listed_without_sheet(self):
        """Passives are listed, not sheeted, and never counted as chips."""
        inventory = identify_project(_project(), store=STORE)
        main = inventory.boards[0]
        self.assertEqual([c.designator for c in main.non_chips], ["R1"])
        self.assertEqual(inventory.chips_total, 4)
        self.assertEqual(inventory.with_sheet, 1)  # only the top-board ME6210
        self.assertEqual(inventory.missing_sheet, 3)
        self.assertEqual(inventory.unknown_model, 0)

    def test_u_designated_connector_not_sheeted(self):
        """A U part whose model is a pin header (e.g. 'HX PZ1.27-2x8P TP')
        is listed as a connector, not a chip needing a sheet."""
        project = _project()
        project.pcbs[0].components["u4"] = _comp("u4", "U4", 16)
        project.schematics[0].components["U4"] = _sch_comp("U4", "HX PZ1.27-2x8P TP", 16)
        inventory = identify_project(project, store=STORE)
        main = inventory.boards[0]
        u4 = next(c for c in main.non_chips if c.designator == "U4")
        self.assertFalse(u4.is_chip)
        self.assertEqual(u4.model, "HX PZ1.27-2x8P TP")
        self.assertIn("connector", u4.note)
        self.assertEqual(inventory.chips_total, 4)  # U4 does not add a chip


class TestFetch(unittest.TestCase):
    def test_st_direct_success(self):
        fake = _fake_http(
            {
                ("HEAD", "https://www.st.com/resource/en/datasheet/stm32f405rgt6.pdf"): (200, b""),
                ("GET", "https://www.st.com/resource/en/datasheet/stm32f405rgt6.pdf"): (200, b"%PDF-fake"),
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            result = fetch_datasheet("STM32F405RGT6", work_dir=tmp, http_get=fake)
            self.assertEqual(result.status, "downloaded")
            self.assertEqual(
                result.pdf_url,
                "https://www.st.com/resource/en/datasheet/stm32f405rgt6.pdf",
            )
            self.assertTrue(Path(result.pdf_path).is_file())

    def test_st_family_fallback(self):
        """ST names STM32 datasheets by line+ pins + flash, not the full
        order code: STM32F405RGT6W -> stm32f405rg.pdf."""
        fake = _fake_http(
            {
                ("HEAD", "https://www.st.com/resource/en/datasheet/stm32f405rgt6w.pdf"): (404, b""),
                ("HEAD", "https://www.st.com/resource/en/datasheet/stm32f405rg.pdf"): (200, b""),
                ("GET", "https://www.st.com/resource/en/datasheet/stm32f405rg.pdf"): (200, b"%PDF-fake"),
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            result = fetch_datasheet("STM32F405RGT6W", work_dir=tmp, http_get=fake)
            self.assertEqual(result.status, "downloaded")
            self.assertEqual(
                result.pdf_url,
                "https://www.st.com/resource/en/datasheet/stm32f405rg.pdf",
            )
            self.assertTrue(Path(result.pdf_path).is_file())

    def test_ti_package_suffix_fallback(self):
        """TI names datasheets by family: TPS5430DDA -> tps5430.pdf."""
        fake = _fake_http(
            {
                ("HEAD", "https://www.ti.com/lit/ds/symlink/tps5430dda.pdf"): (404, b""),
                ("HEAD", "https://www.ti.com/lit/ds/symlink/tps5430.pdf"): (200, b""),
                ("GET", "https://www.ti.com/lit/ds/symlink/tps5430.pdf"): (200, b"%PDF-fake"),
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            result = fetch_datasheet("TPS5430DDA", work_dir=tmp, http_get=fake)
            self.assertEqual(result.status, "downloaded")
            self.assertEqual(
                result.pdf_url, "https://www.ti.com/lit/ds/symlink/tps5430.pdf"
            )

    def test_lcsc_product_prefers_canonical_pdf(self):
        fake = _fake_http(
            {
                ("HEAD", "https://www.lcsc.com/datasheet/C7420590.pdf"): (200, b""),
                ("GET", "https://www.lcsc.com/datasheet/C7420590.pdf"): (200, b"%PDF-fake"),
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            result = fetch_datasheet("NDP23501KC", lcsc="C7420590", work_dir=tmp, http_get=fake)
        self.assertEqual(result.status, "downloaded")
        self.assertEqual(result.pdf_url, "https://www.lcsc.com/datasheet/C7420590.pdf")
        # The product page is never fetched when the canonical URL works.
        self.assertNotIn(
            ("GET", "https://www.lcsc.com/product-detail/C7420590.html"),
            fake.calls,
        )

    def test_no_datasheet_is_honest_failure(self):
        """NDP23511KC: no resolver matches -> not_found, never a guess."""
        fake = _fake_http({})
        with tempfile.TemporaryDirectory() as tmp:
            result = fetch_datasheet("NDP23511KC", work_dir=tmp, http_get=fake)
        self.assertEqual(result.status, "not_found")
        self.assertIsNone(result.pdf_url)
        self.assertIsNone(result.pdf_path)
        self.assertIn("No public datasheet", result.note)
        self.assertTrue(any(a.source == "st-direct" for a in result.attempts))
        self.assertTrue(any(a.source == "ti-direct" for a in result.attempts))

    def test_lcsc_search_is_never_attempted(self):
        """LCSC MPN search is a documented dead end; the pipeline must not
        call it (JS-rendered page, dead wmsc API)."""
        fake = _fake_http({})
        with tempfile.TemporaryDirectory() as tmp:
            fetch_datasheet("NDP23511KC", work_dir=tmp, http_get=fake)
        urls = [url for _, url in fake.calls]
        self.assertFalse(any("search" in url or "wmsc" in url for url in urls))
        # ...but the limitation IS recorded in the attempt log.
        with tempfile.TemporaryDirectory() as tmp:
            result = fetch_datasheet("NDP23511KC", work_dir=tmp, http_get=fake)
        search_attempt = next(a for a in result.attempts if a.source == "lcsc-search")
        self.assertFalse(search_attempt.ok)
        self.assertIn("not feasible", search_attempt.detail)


class TestExtract(unittest.TestCase):
    def test_citation_enforcement(self):
        """A constraint without a source section is rejected loudly."""
        sheet = _valid_sheet_dict()
        del sheet["constraints"][0]["source"]["section"]
        with self.assertRaises(ConstraintSheetError) as ctx:
            validate_extracted_sheet(sheet)
        self.assertIn("source section", str(ctx.exception))

    def test_station_coverage_gate(self):
        """Every station needs a constraint or a searched-and-absent note."""
        sheet = _valid_sheet_dict()
        sheet["constraints"] = [c for c in sheet["constraints"] if c["station"] != "layout"]
        sheet["notes"] = []
        with self.assertRaises(ConstraintSheetError) as ctx:
            validate_extracted_sheet(sheet)
        self.assertIn("layout", str(ctx.exception))
        # The honest note ("searched, none exists") satisfies the gate.
        sheet["notes"] = ["layout: searched, no layout section in Rev 1.0"]
        validate_extracted_sheet(sheet)

    def test_test_condition_basis_preserved(self):
        """cap_value_min needs basis requirement|test_condition; a missing
        basis is rejected -- the AMS1117/ME6210 honesty rule, enforced."""
        sheet = _valid_sheet_dict()
        sheet["constraints"].append(
            {
                "id": "TEST123-CAP",
                "station": "typical_application",
                "kind": "cap_value_min",
                "requirement": "10uF input cap (test condition).",
                "source": {"section": "Electrical characteristics", "pages": "8"},
                "check": {"type": "cap_value_min", "net_role": "input", "min_uF": 10.0, "basis": "test_condition"},
            }
        )
        validate_extracted_sheet(sheet)
        bad = _valid_sheet_dict()
        bad["constraints"].append(
            {
                "id": "TEST123-CAP",
                "station": "typical_application",
                "kind": "cap_value_min",
                "requirement": "10uF input cap.",
                "source": {"section": "Electrical characteristics", "pages": "8"},
                "check": {"type": "cap_value_min", "net_role": "input", "min_uF": 10.0},
            }
        )
        with self.assertRaises(ConstraintSheetError):
            validate_extracted_sheet(bad)

    def test_write_sheet_rejects_invalid_and_writes_nothing(self):
        sheet = _valid_sheet_dict()
        sheet["constraints"][0]["kind"] = "not_a_kind"
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ConstraintSheetError):
                write_sheet(sheet, tmp)
            self.assertEqual(list(Path(tmp).glob("*.json")), [])

    def test_write_sheet_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_sheet(_valid_sheet_dict(), tmp)
            self.assertTrue(path.is_file())
            store = ConstraintSheetStore.load_dir(tmp)
            self.assertEqual(store.get("TEST123").mpn, "TEST123")

    def test_scaffold_work_order(self):
        order = scaffold_work_order(
            "STM32F405RGT6",
            datasheet_title="STM32F405xx datasheet",
            datasheet_revision="DS8626 Rev 12",
            datasheet_url="https://www.st.com/resource/en/datasheet/stm32f405rg.pdf",
            board="主控板V2.1-4层",
            designators=["主控板V2.1-4层:U2"],
            package="LQFP-64",
        )
        self.assertEqual(order.mpn, "STM32F405RGT6")
        self.assertEqual(order.stations, list(STATIONS))
        self.assertEqual(order.status, "pending")
        parsed = json.loads(order.to_json())
        self.assertEqual(parsed["package"], "LQFP-64")


class TestPerBoardWiring(unittest.TestCase):
    """The merged schematic is first-wins per designator, so on a
    multi-board project it resolves the wrong chip (main-board U2 is an
    STM32, top-board U2 is an SPL06; merged U2 is whichever sheet comes
    first). The audit must use each board's own paired sheet for model
    resolution, or the datasheet checks silently check the wrong chip --
    or no chip at all."""

    def test_audit_uses_paired_sheet_per_board(self):
        from layout_polish.checkers.constraint_sheet import ConstraintSheet
        from layout_polish.parser.esch2_loader import merge_schematics
        from layout_polish.services import build_audit_report_for_project

        def board(title, u2_pads, u1_pads):
            comps = {
                "u1": _comp("u1", "U1", u1_pads),
                "u2": _comp("u2", "U2", u2_pads),
            }
            # Re-net the U2 pads for the test sheet's 2-pin map:
            # pin 1 (VBAT) on 3V3, pin 2 (VSS) on GND, the rest on SIG.
            for pad in comps["u2"].pads:
                pad.net_name = (
                    "3V3" if pad.pad_num == "1" else "GND" if pad.pad_num == "2" else "SIG"
                )
            # U1: pin 1 GND, pin 2 3V3, pin 3 5V (the ME6210 SOT-23 map),
            # the rest GND (no sheet checks them).
            for pad in comps["u1"].pads:
                pad.net_name = {"1": "GND", "2": "3V3", "3": "5V"}.get(pad.pad_num, "GND")
            return PcbModel(
                pcb_path=Path(f"{title}.epcb2"),
                title=title,
                nets=["GND", "3V3", "5V", "SIG"],
                board_outline=[["R", 0, 1000, 1000, 1000, 0, 0]],
                pours=[
                    CopperPour(
                        "p1", "GND", 2, "P1", [["R", 20, 980, 960, 960, 0, 0]]
                    )
                ],
                components=comps,
            )

        # Realistic pad/pin counts: main U1 is a 28-pin OSD chip, main U2
        # a 64-pin MCU; top U1 a 3-pin LDO, top U2 an 8-pin sensor. The
        # designator sets are identical ({U1, U2}), so only the pin-count
        # tiebreak can tell the boards apart.
        main_pcb = board("主控板", 64, 28)
        top_pcb = board("顶盖板", 8, 3)
        main_sch = SchematicModel(
            sch_path=Path("main.esch2"),
            title="Schematic-main",
            components={
                "U1": _sch_comp("U1", "AT7456E", 28),
                "U2": _sch_comp("U2", "STM32F405RGT6W", 64),
            },
        )
        top_sch = SchematicModel(
            sch_path=Path("top.esch2"),
            title="Schematic-top",
            components={
                "U1": _sch_comp("U1", "ME6210A33M3G", 3),
                "U2": _sch_comp("U2", "SPL06-001", 8),
            },
        )
        # Top sheet FIRST: the merged schematic resolves U1=ME6210 and
        # U2=SPL06-001 for the whole project -- wrong for the main board.
        project = Eprj3Project(
            root_dir=Path("synthetic"),
            manifest_path=Path("synthetic/.eprj3"),
            name="Synthetic",
            manifest={},
            pcbs=[main_pcb, top_pcb],
            schematics=[top_sch, main_sch],
        )
        project.schematic = merge_schematics([top_sch, main_sch])
        self.assertEqual(project.schematic.components["U2"].part_number, "SPL06-001")
        self.assertEqual(project.schematic.components["U1"].part_number, "ME6210A33M3G")

        stm32_sheet = ConstraintSheet.from_dict(
            _valid_sheet_dict(
                mpn="STM32F405RGT6W",
                match_names=["STM32F405RGT6W"],
            )
        )
        store = ConstraintSheetStore(sheets=[stm32_sheet, *STORE.sheets])
        report = build_audit_report_for_project(
            project, constraint_sheets=store
        )
        main_board, top_board = report["boards"]
        main_ds = main_board["M3_decoupling_audit"]["datasheet_checked_chips"]
        top_ds = top_board["M3_decoupling_audit"]["datasheet_checked_chips"]
        # Main-board U2 is the STM32: its sheet must be applied...
        self.assertIn("U2", main_ds)
        # ...and must NOT leak onto the top board's U2 (an SPL06).
        self.assertNotIn("U2", top_ds)
        # Main-board U1 is an AT7456E (no sheet): the merged ME6210 must
        # not be applied to it...
        self.assertNotIn("U1", main_ds)
        # ...while the top board's real ME6210 U1 is checked.
        self.assertIn("U1", top_ds)


class TestPipeline(unittest.TestCase):
    def test_plan_without_fetch(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = run_onsite(
                _project(),
                store=STORE,
                work_dir=Path(tmp) / "work",
                out_dir=Path(tmp) / "out",
                do_fetch=False,
            )
        self.assertEqual(plan["inventory"]["summary"]["missing_sheet"], 3)
        models = {m["model"]: m for m in plan["models"]}
        self.assertEqual(set(models), {"AT7456E", "STM32F405RGT6W", "SPL06-001"})
        self.assertEqual(models["AT7456E"]["status"], "pending")
        self.assertIsNone(models["AT7456E"]["fetch"])
        # ME6210 (has a sheet) is not in the plan at all.
        self.assertNotIn("ME6210A33M3G", models)

    def test_apply_sheet_wires_and_rejects(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "sheets"
            # Write a valid sheet file first, then apply it.
            sheet_path = Path(tmp) / "test123.json"
            sheet_path.write_text(json.dumps(_valid_sheet_dict()), encoding="utf-8")
            applied = apply_sheet(sheet_path, out_dir)
            self.assertEqual(applied["mpn"], "TEST123")
            self.assertTrue(Path(applied["path"]).is_file())
            store = ConstraintSheetStore.load_dir(out_dir)
            self.assertIsNotNone(store.get("TEST123"))
            # An invalid sheet is rejected and writes nothing.
            bad_path = Path(tmp) / "bad.json"
            bad = _valid_sheet_dict()
            bad["constraints"][0]["kind"] = "not_a_kind"
            bad_path.write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaises(ConstraintSheetError):
                apply_sheet(bad_path, out_dir)
            self.assertEqual(len(list(out_dir.glob("*.json"))), 1)

    def test_bundled_store_unchanged(self):
        """The demo sheet is generated, not bundled: the bundled store
        still holds exactly the three pilot sheets."""
        self.assertEqual(STORE.mpns(), ["AMS1117-3.3", "ME6210", "MP1584EN"])


class TestCli(unittest.TestCase):
    def test_scaffold_and_write_via_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "order.json"
            rc = main(
                [
                    "constraint-sheets", "scaffold",
                    "--mpn", "TEST123",
                    "--datasheet-title", "TEST123 datasheet",
                    "--datasheet-revision", "Rev 1.0",
                    "--datasheet-url", "https://example.invalid/test123.pdf",
                    "--out", str(out),
                ]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out.read_text(encoding="utf-8"))["mpn"], "TEST123")
            sheet_path = Path(tmp) / "sheet.json"
            sheet_path.write_text(json.dumps(_valid_sheet_dict()), encoding="utf-8")
            rc = main(
                [
                    "constraint-sheets", "write",
                    "--sheet", str(sheet_path),
                    "--out-dir", str(Path(tmp) / "sheets"),
                ]
            )
            self.assertEqual(rc, 0)
            self.assertTrue((Path(tmp) / "sheets" / "test123.json").is_file())

    def test_write_bad_sheet_fails_loudly(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = _valid_sheet_dict()
            del bad["constraints"][0]["source"]["section"]
            bad_path = Path(tmp) / "bad.json"
            bad_path.write_text(json.dumps(bad), encoding="utf-8")
            rc = main(
                [
                    "constraint-sheets", "write",
                    "--sheet", str(bad_path),
                    "--out-dir", str(Path(tmp) / "sheets"),
                ]
            )
            self.assertEqual(rc, 1)
            self.assertFalse((Path(tmp) / "sheets").exists())

    def test_list_via_cli_with_mocked_project(self):
        project = _project()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "inv.json"
            with mock.patch(
                "layout_polish.cli.load_eprj3_project", return_value=project
            ):
                rc = main(
                    [
                        "constraint-sheets", "list",
                        str(Path(tmp) / "synthetic"),
                        "--store", "bundled",
                        "--out", str(out),
                    ]
                )
            self.assertEqual(rc, 0)
            inventory = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(inventory["summary"]["chips_total"], 4)
            self.assertEqual(inventory["summary"]["missing_sheet"], 3)


if __name__ == "__main__":
    unittest.main()
