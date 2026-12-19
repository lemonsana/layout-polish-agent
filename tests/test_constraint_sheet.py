"""Tests for per-chip constraint sheets (约束单): store, matching, value
parsing, M3/M5 consumption, and the zero-difference gate.

Pilot chips: MP1584EN (buck) + AMS1117-3.3 (LDO) + ME6210 (LDO).
Boards are synthetic (constructed ``PcbModel``), following the ``_make_comp``
pattern in ``test_m5_ground_and_report.py`` -- none of the three sample
boards contains a pilot chip, so a real-board violation test is impossible
until the BSD board is fetched (see CONSTRAINT-SHEET.md).
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.agent.domain_semantics import PowerModuleCandidate
from layout_polish.checkers.constraint_sheet import (
    ConstraintSheet,
    ConstraintSheetError,
    ConstraintSheetStore,
    parse_capacitance_uF,
    parse_inductance_uH,
)
from layout_polish.checkers.copper_index import CopperLayerIndex
from layout_polish.checkers.decoupling import audit_decoupling
from layout_polish.checkers.ground_plane import check_ground_system
from layout_polish.checkers.power_module_audit import audit_power_modules
from layout_polish.parser.eprj3_loader import (
    ComponentItem,
    CopperPour,
    PadWorld,
    PcbModel,
    TrackSegment,
    ViaItem,
    load_eprj3_project,
)

SAMPLES = ROOT / "samples"
STORE = ConstraintSheetStore.load_bundled()


def _make_comp(
    comp_id: str,
    designator: str,
    x: float,
    y: float,
    pads_spec: list[tuple[str, str, float, float, float, float]],
    *,
    layer_id: int = 1,
    attrs: dict[str, object] | None = None,
) -> ComponentItem:
    pads = [
        PadWorld(
            component_id=comp_id,
            designator=designator,
            pad_id=f"{comp_id}_p{pnum}",
            pad_num=pnum,
            net_name=net,
            layer_id=layer_id,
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
        layer_id=layer_id,
        x=x,
        y=y,
        angle=0.0,
        attrs=dict(attrs or {}),
        pads=pads,
    )


def _base_pcb(components: dict[str, ComponentItem], nets: list[str], tracks=None, vias=None) -> PcbModel:
    return PcbModel(
        pcb_path=Path("synthetic.epcb2"),
        title="Synthetic",
        nets=nets,
        board_outline=[["R", 0, 1000, 1000, 1000, 0, 0]],
        pours=[CopperPour("p1", "GND", 2, "P1", [["R", 20, 980, 960, 960, 0, 0]])],
        vias=list(vias or []),
        tracks=list(tracks or []),
        components=components,
    )


def _mp1584_pcb(
    *,
    with_bootstrap: bool = True,
    with_diode: bool = True,
    ep_net: str = "GND",
    inductor_value: str = "18uH",  # inside the Table 3 row for +5V (15–22µH)
) -> tuple[PcbModel, dict[str, str], dict[str, str]]:
    """MP1584EN buck: 12V -> SW -> L1 -> +5V, with input/output caps.

    Returns (pcb, schematic_values, component_models).
    """
    comps = {
        "u1": _make_comp(
            "u1", "U1", 500.0, 530.0,
            [
                ("1", "SW", 460.0, 560.0, 24.0, 24.0),
                ("2", "EN", 460.0, 540.0, 24.0, 24.0),
                ("3", "COMP", 460.0, 520.0, 24.0, 24.0),
                ("4", "FB", 460.0, 500.0, 24.0, 24.0),
                ("5", "GND", 540.0, 560.0, 24.0, 24.0),
                ("6", "FREQ", 540.0, 540.0, 24.0, 24.0),
                ("7", "12V", 540.0, 520.0, 24.0, 24.0),
                ("8", "BST", 540.0, 500.0, 24.0, 24.0),
                ("EP", ep_net, 500.0, 530.0, 100.0, 80.0),
            ],
            attrs={"Manufacturer Part": "MP1584EN"},
        ),
        "l1": _make_comp(
            "l1", "L1", 725.0, 500.0,
            [("1", "SW", 690.0, 500.0, 40.0, 40.0), ("2", "+5V", 760.0, 500.0, 40.0, 40.0)],
        ),
        "c1": _make_comp(
            "c1", "C1", 600.0, 520.0,
            [("1", "12V", 600.0, 550.0, 24.0, 24.0), ("2", "GND", 600.0, 490.0, 24.0, 24.0)],
        ),
        "c2": _make_comp(
            "c2", "C2", 830.0, 500.0,
            [("1", "+5V", 830.0, 530.0, 24.0, 24.0), ("2", "GND", 830.0, 470.0, 24.0, 24.0)],
        ),
    }
    if with_bootstrap:
        comps["c3"] = _make_comp(
            "c3", "C3", 600.0, 460.0,
            [("1", "BST", 600.0, 480.0, 24.0, 24.0), ("2", "SW", 600.0, 440.0, 24.0, 24.0)],
        )
    if with_diode:
        comps["d1"] = _make_comp(
            "d1", "D1", 460.0, 620.0,
            [("1", "SW", 460.0, 640.0, 24.0, 24.0), ("2", "GND", 460.0, 600.0, 24.0, 24.0)],
        )
    pcb = _base_pcb(
        comps,
        ["GND", "12V", "+5V", "SW", "BST", "FB", "EN", "COMP", "FREQ"],
        tracks=[TrackSegment("fb1", "FB", 1, 650.0, 600.0, 750.0, 600.0, 8.0)],
        vias=[
            ViaItem("v1", "GND", 490.0, 530.0, 24.0, 12.0),
            ViaItem("v2", "GND", 510.0, 530.0, 24.0, 12.0),
        ],
    )
    values = {"C1": "10uF", "C2": "22uF", "L1": inductor_value, "C3": "100nF"}
    return pcb, values, {"U1": "MP1584EN"}


def _ams1117_pcb(*, vout_net: str = "+3V3", output_cap_value: str = "47uF") -> tuple[PcbModel, dict[str, str], dict[str, str]]:
    comps = {
        "u2": _make_comp(
            "u2", "U2", 500.0, 500.0,
            [
                ("1", "GND", 460.0, 540.0, 24.0, 24.0),
                ("2", vout_net, 500.0, 500.0, 60.0, 80.0),
                ("3", "+5V", 540.0, 540.0, 24.0, 24.0),
            ],
            attrs={"Manufacturer Part": "AMS1117-3.3"},
        ),
        "c4": _make_comp(
            "c4", "C4", 650.0, 500.0,
            [("1", "+3V3", 650.0, 530.0, 24.0, 24.0), ("2", "GND", 650.0, 470.0, 24.0, 24.0)],
        ),
        "c5": _make_comp(
            "c5", "C5", 650.0, 600.0,
            [("1", "+5V", 650.0, 630.0, 24.0, 24.0), ("2", "GND", 650.0, 570.0, 24.0, 24.0)],
        ),
    }
    pcb = _base_pcb(comps, ["GND", "+5V", "+3V3"])
    return pcb, {"C4": output_cap_value, "C5": "10uF"}, {"U2": "AMS1117-3.3"}


def _me6210_pcb(*, input_cap_value: str = "10uF") -> tuple[PcbModel, dict[str, str], dict[str, str]]:
    comps = {
        "u3": _make_comp(
            "u3", "U3", 500.0, 500.0,
            [
                ("1", "GND", 460.0, 540.0, 24.0, 24.0),
                ("2", "+3V3", 500.0, 500.0, 24.0, 24.0),
                ("3", "+5V", 540.0, 540.0, 24.0, 24.0),
            ],
            attrs={"Manufacturer Part": "ME6210A33M3G"},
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
    pcb = _base_pcb(comps, ["GND", "+5V", "+3V3"])
    return pcb, {"C6": input_cap_value, "C7": "10uF"}, {"U3": "ME6210A33M3G"}


def _ds_codes(summary) -> set[str]:
    return {i.issue_type for i in summary.issues if i.issue_type.startswith("DS_")}


class TestConstraintSheetStore(unittest.TestCase):
    def test_bundled_sheets_load_and_validate(self) -> None:
        self.assertEqual(STORE.mpns(), ["AMS1117-3.3", "ME6210", "MP1584EN"])
        self.assertEqual(STORE.validate_all(), [])

    def test_every_constraint_has_source_citation(self) -> None:
        """No constraint value may lack a source citation (traceability)."""
        for sheet in STORE.sheets:
            self.assertTrue(sheet.datasheet.get("url"), sheet.mpn)
            self.assertTrue(sheet.datasheet.get("title"), sheet.mpn)
            for c in sheet.constraints:
                self.assertTrue(c.get("requirement"), f"{sheet.mpn} {c.get('id')}")
                source = c.get("source") or {}
                self.assertTrue(source.get("section"), f"{sheet.mpn} {c.get('id')}: no source section")
                self.assertTrue(sheet.datasheet_ref(c).startswith(sheet.mpn), sheet.mpn)

    def test_constraint_counts_and_stations(self) -> None:
        counts = {s.mpn: len(s.constraints) for s in STORE.sheets}
        self.assertEqual(counts, {"AMS1117-3.3": 8, "ME6210": 6, "MP1584EN": 12})
        stations = {c["station"] for c in STORE.get("MP1584EN").constraints}
        self.assertEqual(
            stations,
            {"pin_functions", "abs_max", "recommended_op", "typical_application", "layout"},
        )

    def test_model_matching(self) -> None:
        self.assertIsNotNone(STORE.get("MP1584EN"))
        self.assertIsNotNone(STORE.get("MP1584EN-LF-Z"))
        self.assertIsNotNone(STORE.get("MP1584"))
        self.assertIsNotNone(STORE.get("AMS1117-3.3"))
        self.assertIsNotNone(STORE.get("AMS1117CD-3.3"))
        self.assertIsNotNone(STORE.get("ME6210"))
        self.assertIsNotNone(STORE.get("ME6210A33M3G"))
        self.assertIsNotNone(STORE.get("ME6210A30PG"))
        self.assertIsNone(STORE.get("MP1584ENX"))
        self.assertIsNone(STORE.get("SY8089"))
        self.assertIsNone(STORE.get("AMS1117-5.0"))
        self.assertIsNone(STORE.get(""))
        self.assertIsNone(STORE.get(None))

    def test_value_parsing(self) -> None:
        self.assertEqual(parse_capacitance_uF("10uF"), 10.0)
        self.assertEqual(parse_capacitance_uF("100nF"), 0.1)
        self.assertEqual(parse_capacitance_uF("22µF"), 22.0)
        self.assertEqual(parse_capacitance_uF("10UF/50V"), 10.0)
        self.assertEqual(parse_capacitance_uF("0.1uF"), 0.1)
        self.assertEqual(parse_capacitance_uF("1mF"), 1000.0)
        self.assertIsNone(parse_capacitance_uF("10"))  # bare number: never guessed
        self.assertIsNone(parse_capacitance_uF("abc"))
        self.assertIsNone(parse_capacitance_uF(None))
        self.assertEqual(parse_inductance_uH("22uH"), 22.0)
        self.assertEqual(parse_inductance_uH("4.7uH"), 4.7)
        self.assertEqual(parse_inductance_uH("1mH"), 1000.0)
        self.assertIsNone(parse_inductance_uH("abc"))

    def _valid_sheet_kwargs(self) -> dict:
        return {
            "mpn": "TEST1",
            "match_names": ("TEST1",),
            "model_pattern": None,
            "lcsc": None,
            "manufacturer": "Test",
            "category": "ldo",
            "datasheet": {"title": "T", "revision": "Rev 1", "url": "https://example.invalid/t.pdf"},
            "pin_maps": ({"package": "SOT-223", "pins": [
                {"num": "1", "name": "GND", "role": "power_ground"},
                {"num": "2", "name": "VOUT", "role": "power_output"},
                {"num": "3", "name": "VIN", "role": "power_input"},
            ]},),
            "thermal_pad": None,
            "constraints": ({"id": "T-1", "station": "pin_functions", "kind": "reference_only",
                             "requirement": "ref", "source": {"section": "Pinout", "pages": "1"},
                             "check": None, "provenance": "A", "constraint_type": "ADVISORY",
                             "verification_capability": "pcb_2d", "confidence": "high",
                             "original_evidence": "ref", "fix_permission": "DETECT_ONLY",
                             "enabled": True, "user_confirmed": False,
                             "related_components": [], "related_nets": []},),
            "notes": (),
        }

    def test_invalid_sheet_fails_loudly(self) -> None:
        kwargs = self._valid_sheet_kwargs()
        ConstraintSheet(**kwargs)  # valid baseline

        bad = self._valid_sheet_kwargs()
        bad["constraints"] = (dict(bad["constraints"][0], source={"section": ""}),)
        with self.assertRaises(ConstraintSheetError):
            ConstraintSheet(**bad)

        bad = self._valid_sheet_kwargs()
        bad["constraints"] = (dict(bad["constraints"][0], station="magic"),)
        with self.assertRaises(ConstraintSheetError):
            ConstraintSheet(**bad)

        bad = self._valid_sheet_kwargs()
        bad["constraints"] = (dict(bad["constraints"][0], kind="cap_value_min",
                                   check={"type": "cap_value_min", "net_role": "output"}),)
        with self.assertRaises(ConstraintSheetError):
            ConstraintSheet(**bad)


class TestM3ConstraintChecks(unittest.TestCase):
    def test_mp1584_clean_board_no_ds_findings(self) -> None:
        pcb, values, models = _mp1584_pcb()
        summary = audit_decoupling(
            pcb, constraint_sheets=STORE, component_models=models, schematic_values=values
        )
        self.assertEqual(_ds_codes(summary), set())
        self.assertEqual(summary.datasheet_checked_chips, ["U1"])
        kinds = {m["kind"] for m in summary.datasheet_measurements}
        self.assertIn("input_cap_close", kinds)
        self.assertIn("pin_net_match", kinds)
        self.assertIn("exposed_pad_gnd", kinds)
        close = next(m for m in summary.datasheet_measurements if m["kind"] == "input_cap_close")
        self.assertEqual(close["verdict"], "MEASURED")
        self.assertEqual(close["measured"]["nearest_cap"], "C1")
        self.assertAlmostEqual(close["measured"]["distance_mm"], 1.70, places=2)

    def test_mp1584_exposed_pad_not_gnd_is_error(self) -> None:
        pcb, values, models = _mp1584_pcb(ep_net="+5V")
        summary = audit_decoupling(
            pcb, constraint_sheets=STORE, component_models=models, schematic_values=values
        )
        self.assertIn("DS_EXPOSED_PAD_GND", _ds_codes(summary))
        finding = next(i for i in summary.issues if i.issue_type == "DS_EXPOSED_PAD_GND")
        self.assertEqual(finding.severity, "ERROR")
        self.assertEqual(finding.constraint_id, "MP1584EN-PIN-EP-GND")
        self.assertIn("PIN FUNCTIONS", finding.datasheet_ref)

    def test_ams1117_tab_grounded_is_error(self) -> None:
        pcb, values, models = _ams1117_pcb(vout_net="GND")
        summary = audit_decoupling(
            pcb, constraint_sheets=STORE, component_models=models, schematic_values=values
        )
        self.assertIn("DS_TAB_GROUNDED", _ds_codes(summary))
        finding = next(i for i in summary.issues if i.issue_type == "DS_TAB_GROUNDED")
        self.assertEqual(finding.severity, "ERROR")
        self.assertEqual(finding.constraint_id, "AMS1117-PIN-TAB-NOT-GND")

    def test_me6210_input_cap_below_test_condition_warns_honestly(self) -> None:
        pcb, values, models = _me6210_pcb(input_cap_value="4.7uF")
        summary = audit_decoupling(
            pcb, constraint_sheets=STORE, component_models=models, schematic_values=values
        )
        self.assertIn("DS_INPUT_CAP_VALUE", _ds_codes(summary))
        finding = next(i for i in summary.issues if i.issue_type == "DS_INPUT_CAP_VALUE")
        self.assertEqual(finding.severity, "WARN")
        self.assertEqual(finding.constraint_id, "ME6210-APP-CIN")
        # Test-condition basis must be worded as such, never as a stated minimum.
        self.assertIn("测试条件", finding.detail)
        self.assertIn("并未规定最小电容值", finding.detail)

    def test_me6210_caps_at_test_condition_no_finding(self) -> None:
        pcb, values, models = _me6210_pcb(input_cap_value="10uF")
        summary = audit_decoupling(
            pcb, constraint_sheets=STORE, component_models=models, schematic_values=values
        )
        self.assertEqual(_ds_codes(summary), set())

    def test_no_matching_chip_behaves_exactly_as_before(self) -> None:
        pcb, values, models = _mp1584_pcb()
        base = audit_decoupling(pcb)
        no_match = audit_decoupling(
            pcb, constraint_sheets=STORE,
            component_models={"U1": "SY8089"}, schematic_values=values,
        )
        self.assertEqual(
            [i.to_dict() for i in base.issues],
            [i.to_dict() for i in no_match.issues],
        )
        # Issues identical; the only delta is the explicit coverage gap
        # (P2: uncovered chips are reported, never silent).
        no_match_dict = no_match.to_dict()
        cov = no_match_dict.pop("datasheet_coverage")
        self.assertEqual(base.to_dict(), no_match_dict)
        self.assertEqual([g["reason"] for g in cov["gaps"]], ["no_sheet_for_model"])
        self.assertEqual(no_match.datasheet_checked_chips, [])


class TestM5ConstraintChecks(unittest.TestCase):
    def _gnd_index(self, pcb: PcbModel) -> dict[int, CopperLayerIndex]:
        return {2: CopperLayerIndex(pcb, 2, allowed_nets={"GND"})}

    def _mp1584_candidate(self) -> PowerModuleCandidate:
        return PowerModuleCandidate(
            designator="U1", model="MP1584EN", module_type="DCDC", topology="BUCK",
            inductor="L1", sw_net="SW", vin_net="12V", vout_net="+5V",
            gnd_net="GND", fb_net="FB",
        )

    def test_mp1584_clean_board_no_ds_findings(self) -> None:
        pcb, values, _models = _mp1584_pcb()
        reports = audit_power_modules(
            pcb, [self._mp1584_candidate()], self._gnd_index(pcb), [1, 2], {"GND"},
            constraint_sheets=STORE, schematic_values=values,
        )
        self.assertEqual(len(reports), 1)
        report = reports[0]
        self.assertEqual(report.constraint_sheet_mpn, "MP1584EN")
        self.assertEqual({i.code for i in report.issues if i.code.startswith("DS_")}, set())
        kinds = {m["kind"] for m in report.datasheet_measurements}
        for expected in ("bootstrap_cap_present", "catch_diode_present", "fb_clearance",
                         "loop_area", "thermal_vias", "inductor_value_range"):
            self.assertIn(expected, kinds)
        thermal = next(m for m in report.datasheet_measurements if m["kind"] == "thermal_vias")
        self.assertEqual(thermal["measured"]["via_count"], 2)
        fb = next(m for m in report.datasheet_measurements if m["kind"] == "fb_clearance")
        self.assertAlmostEqual(fb["measured"]["min_distance_mm"], 1.93, places=2)

    def test_mp1584_missing_bootstrap_and_diode_are_errors(self) -> None:
        pcb, values, _models = _mp1584_pcb(with_bootstrap=False, with_diode=False)
        reports = audit_power_modules(
            pcb, [self._mp1584_candidate()], self._gnd_index(pcb), [1, 2], {"GND"},
            constraint_sheets=STORE, schematic_values=values,
        )
        report = reports[0]
        codes = {i.code for i in report.issues if i.code.startswith("DS_")}
        self.assertEqual(codes, {"DS_BOOTSTRAP_CAP_MISSING", "DS_CATCH_DIODE_MISSING"})
        self.assertEqual(report.status, "ERROR")
        for issue in report.issues:
            if issue.code.startswith("DS_"):
                self.assertEqual(issue.severity, "ERROR")
                self.assertEqual(issue.category, "DATASHEET")
                self.assertTrue(issue.datasheet_ref)

    def test_mp1584_inductor_outside_table_warns(self) -> None:
        pcb, values, _models = _mp1584_pcb(inductor_value="47uH")
        reports = audit_power_modules(
            pcb, [self._mp1584_candidate()], self._gnd_index(pcb), [1, 2], {"GND"},
            constraint_sheets=STORE, schematic_values=values,
        )
        codes = {i.code for i in reports[0].issues if i.code.startswith("DS_")}
        self.assertIn("DS_INDUCTOR_VALUE", codes)
        finding = next(i for i in reports[0].issues if i.code == "DS_INDUCTOR_VALUE")
        self.assertEqual(finding.severity, "WARN")
        # +5V parses to the Table 3 5V row (15–22µH), so the row basis applies.
        self.assertIn("对应行 VOUT=5.0V", finding.detail)

    def test_mp1584_inductor_row_match(self) -> None:
        # +5V row is L 15–22µH; 10µH is inside the union range but outside
        # the 5V row -- the row is only used when VOUT parses to a Table 3
        # row, so 10µH on +5V must warn (it is outside 15–22µH).
        pcb, values, _models = _mp1584_pcb(inductor_value="10uH")
        reports = audit_power_modules(
            pcb, [self._mp1584_candidate()], self._gnd_index(pcb), [1, 2], {"GND"},
            constraint_sheets=STORE, schematic_values=values,
        )
        codes = {i.code for i in reports[0].issues if i.code.startswith("DS_")}
        self.assertIn("DS_INDUCTOR_VALUE", codes)
        # 18µH is inside the 5V row: no finding.
        pcb2, values2, _m2 = _mp1584_pcb(inductor_value="18uH")
        reports2 = audit_power_modules(
            pcb2, [self._mp1584_candidate()], self._gnd_index(pcb2), [1, 2], {"GND"},
            constraint_sheets=STORE, schematic_values=values2,
        )
        codes2 = {i.code for i in reports2[0].issues if i.code.startswith("DS_")}
        self.assertNotIn("DS_INDUCTOR_VALUE", codes2)

    def test_ams1117_output_cap_below_22uF_warns(self) -> None:
        pcb, values, _models = _ams1117_pcb(output_cap_value="10uF")
        candidate = PowerModuleCandidate(
            designator="U2", model="AMS1117-3.3", module_type="LDO", topology="LINEAR",
            vin_net="+5V", vout_net="+3V3", gnd_net="GND",
        )
        reports = audit_power_modules(
            pcb, [candidate], self._gnd_index(pcb), [1, 2], {"GND"},
            constraint_sheets=STORE, schematic_values=values,
        )
        codes = {i.code for i in reports[0].issues if i.code.startswith("DS_")}
        self.assertIn("DS_OUTPUT_CAP_VALUE", codes)
        finding = next(i for i in reports[0].issues if i.code == "DS_OUTPUT_CAP_VALUE")
        self.assertEqual(finding.severity, "WARN")
        self.assertEqual(finding.constraint_id, "AMS1117-APP-OUTCAP")
        # 47µF meets the 22µF requirement: no finding.
        pcb2, values2, _m2 = _ams1117_pcb(output_cap_value="47uF")
        reports2 = audit_power_modules(
            pcb2, [candidate], self._gnd_index(pcb2), [1, 2], {"GND"},
            constraint_sheets=STORE, schematic_values=values2,
        )
        codes2 = {i.code for i in reports2[0].issues if i.code.startswith("DS_")}
        self.assertNotIn("DS_OUTPUT_CAP_VALUE", codes2)

    def test_no_sheet_no_change(self) -> None:
        pcb, values, _models = _mp1584_pcb()
        candidate = PowerModuleCandidate(
            designator="U1", model="SY8089", module_type="DCDC", topology="BUCK",
            inductor="L1", sw_net="SW", vin_net="12V", vout_net="+5V",
            gnd_net="GND", fb_net="FB",
        )
        base = audit_power_modules(
            pcb, [candidate], self._gnd_index(pcb), [1, 2], {"GND"}
        )
        with_store = audit_power_modules(
            pcb, [candidate], self._gnd_index(pcb), [1, 2], {"GND"},
            constraint_sheets=STORE, schematic_values=values,
        )
        self.assertEqual(
            [r.to_dict() for r in base], [r.to_dict() for r in with_store]
        )


class TestGroundSystemIntegration(unittest.TestCase):
    def test_check_ground_system_runs_ds_hook_for_mp1584(self) -> None:
        pcb, _values, _models = _mp1584_pcb(with_bootstrap=False, with_diode=False)
        summary = check_ground_system(pcb, constraint_sheets=STORE)
        self.assertEqual(len(summary.power_modules), 1)
        report = summary.power_modules[0]
        self.assertEqual(report.constraint_sheet_mpn, "MP1584EN")
        codes = {i.code for i in report.issues if i.code.startswith("DS_")}
        self.assertIn("DS_BOOTSTRAP_CAP_MISSING", codes)
        self.assertIn("DS_CATCH_DIODE_MISSING", codes)

    def test_check_ground_system_without_store_has_no_ds_findings(self) -> None:
        pcb, _values, _models = _mp1584_pcb(with_bootstrap=False, with_diode=False)
        summary = check_ground_system(pcb)
        report = summary.power_modules[0]
        self.assertIsNone(report.constraint_sheet_mpn)
        self.assertEqual({i.code for i in report.issues if i.code.startswith("DS_")}, set())


class TestRealBoardZeroDifference(unittest.TestCase):
    def test_sample_boards_identical_with_and_without_store(self) -> None:
        """Two-layer output zero-difference gate: a board with no matching
        chip must audit identically with the store loaded or not, apart
        from the explicit datasheet_coverage gap report (P2)."""
        for name in ("stm32f405_board", "current_0_20ma_board", "usb_hub_board"):
            proj = load_eprj3_project(SAMPLES / name)
            for pcb in proj.pcbs:
                base_dec = audit_decoupling(pcb)
                with_dec = audit_decoupling(pcb, constraint_sheets=STORE)
                with_dict = with_dec.to_dict()
                cov = with_dict.pop("datasheet_coverage")
                self.assertEqual(base_dec.to_dict(), with_dict, name)
                self.assertEqual(cov["covered_count"], 0, name)
                self.assertGreater(cov["gap_count"], 0, name)
                base_gnd = check_ground_system(pcb)
                with_gnd = check_ground_system(pcb, constraint_sheets=STORE)
                self.assertEqual(base_gnd.to_dict(), with_gnd.to_dict(), name)


if __name__ == "__main__":
    unittest.main()
