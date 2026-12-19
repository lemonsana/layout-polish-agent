"""Constraint-system gaps: schema v2, NEEDS_SIMULATION / NEEDS_MEASUREMENT,
constraint management, conflict handling, per-constraint fix permission.

Covers the spec's 10 test types as far as they apply to this system:
1. multi-version conflicts (two revisions of one device);
2. human-edit re-check (edit a sheet -> re-run audit -> results change);
3. unverifiable downgrade (NEEDS_SIMULATION / NEEDS_MEASUREMENT, not a
   violation, and distinct from CANNOT_JUDGE);
4. missing-sheet no-false-conclusions (a chip with no sheet produces no
   DS verdicts at all);
5. wrong-model matching (a near-miss model matches no sheet);
6. MANDATORY vs RECOMMENDED distinction (same severity discipline, but
   the type is carried on the finding and decides conflicts);
7. page / evidence traceability (every A constraint has a verbatim
   quote; every constraint cites section + pages, or an honest no_page);
8. false-positive protection (a clean board stays clean);
9. false-negative protection (a real violation is still caught);
10. normal-design protection (a board that satisfies every checked
    requirement yields zero DS findings, and default-off output is
    byte-identical -- the zero-difference gate).

Synthetic boards are built with the same helpers as
``test_constraint_sheet.py`` (copied here -- there is no
``tests/__init__.py``, so cross-module test imports are not available).
Real-board assertions use the Lin Hai project evidence file and skip
cleanly when it is absent.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import io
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
from layout_polish.checkers.constraint_conflict import (  # noqa: E402
    UserConstraint,
    apply_resolutions,
    detect_conflicts,
    load_resolution_log,
    load_user_constraints,
    resolve_conflict,
    save_user_constraints,
)
from layout_polish.checkers.constraint_manage import (  # noqa: E402
    delete_constraint,
    edit_constraint,
    export_sheet,
    import_sheet,
    list_sheets,
    set_constraint_enabled,
    show_sheet,
)
from layout_polish.checkers.constraint_sheet import (  # noqa: E402
    ConstraintSheet,
    ConstraintSheetError,
    ConstraintSheetStore,
    migrate_v1_dict,
)
from layout_polish.agent.domain_semantics import PowerModuleCandidate  # noqa: E402
from layout_polish.checkers.copper_index import CopperLayerIndex  # noqa: E402
from layout_polish.checkers.decoupling import audit_decoupling  # noqa: E402
from layout_polish.checkers.ground_plane import check_ground_system  # noqa: E402
from layout_polish.checkers.power_module_audit import audit_power_modules  # noqa: E402
from layout_polish.cli import build_parser  # noqa: E402
from layout_polish.parser.eprj3_loader import (  # noqa: E402
    ComponentItem,
    CopperPour,
    PadWorld,
    PcbModel,
    TrackSegment,
    ViaItem,
)
from layout_polish.parser.epro2_unpacker import unpack_epro2_to_eprj3  # noqa: E402
from layout_polish.parser.eprj3_loader import load_eprj3_project  # noqa: E402
from layout_polish.parser.esch2_loader import SchComponent, SchematicModel  # noqa: E402
from layout_polish.selective import collect_findings  # noqa: E402

BUNDLED = ConstraintSheetStore.load_bundled()
BUNDLED_DIR = ROOT / "src/layout_polish/checkers/data/constraint_sheets"
SAMPLES = ROOT / "samples"

LINHAI_EPRO2 = Path(
    os.environ.get(
        "LINHAI_EPRO2",
        str(Path.home() / "workspace/multilayer-cases/evidence"
            / "linhai-feikong-087c7b347c3244579c76167bc487ca72.epro2"),
    )
)
LINHAI_SHA256 = "04ef9897fad544d1985b743af4c13b0a61e46726d550cd17e0beaab36eba1bee"
STM32_SHEET = Path.home() / "workspace/multilayer-cases/evidence" / "onsite-demo" / "sheets" / "stm32f405rgt6w.json"
MAIN_TITLE = "主控板V2.1-4层"
POWER_TITLE = "电源板V2.0"


def _linhai_available() -> bool:
    return (
        LINHAI_EPRO2.is_file()
        and hashlib.sha256(LINHAI_EPRO2.read_bytes()).hexdigest() == LINHAI_SHA256
    )


def _make_comp(comp_id, designator, x, y, pads_spec, *, layer_id=1):
    pads = [
        PadWorld(
            component_id=comp_id, designator=designator,
            pad_id=f"{comp_id}_p{pnum}", pad_num=pnum, net_name=net,
            layer_id=layer_id, x=px, y=py, width=w, height=h,
        )
        for pnum, net, px, py, w, h in pads_spec
    ]
    return ComponentItem(
        comp_id=comp_id, designator=designator, footprint_uuid="",
        layer_id=layer_id, x=x, y=y, angle=0.0, attrs={}, pads=pads,
    )


def _base_pcb(components, nets, tracks=None, vias=None):
    return PcbModel(
        pcb_path=Path("synthetic.epcb2"), title="Synthetic", nets=nets,
        board_outline=[["R", 0, 1000, 1000, 1000, 0, 0]],
        pours=[CopperPour("p1", "GND", 2, "P1", [["R", 20, 980, 960, 960, 0, 0]])],
        vias=list(vias or []), tracks=list(tracks or []), components=components,
    )


def _ams1117_pcb(*, output_cap_value="47uF", tab_net="+3V3"):
    """AMS1117-3.3 LDO: +5V -> U2 -> +3V3, output cap C4, input cap C5."""
    comps = {
        "u2": _make_comp("u2", "U2", 500.0, 500.0, [
            ("1", "GND", 460.0, 540.0, 24.0, 24.0),
            ("2", tab_net, 500.0, 500.0, 60.0, 80.0),
            ("3", "+5V", 540.0, 540.0, 24.0, 24.0),
        ]),
        "c4": _make_comp("c4", "C4", 650.0, 500.0, [
            ("1", "+3V3", 650.0, 530.0, 24.0, 24.0),
            ("2", "GND", 650.0, 470.0, 24.0, 24.0),
        ]),
        "c5": _make_comp("c5", "C5", 650.0, 600.0, [
            ("1", "+5V", 650.0, 630.0, 24.0, 24.0),
            ("2", "GND", 650.0, 570.0, 24.0, 24.0),
        ]),
    }
    pcb = _base_pcb(comps, ["GND", "+5V", "+3V3"])
    return pcb, {"C4": output_cap_value, "C5": "10uF"}, {"U2": "AMS1117-3.3"}


def _me6210_pcb(*, input_cap_value="10uF"):
    comps = {
        "u3": _make_comp("u3", "U3", 500.0, 500.0, [
            ("1", "GND", 460.0, 540.0, 24.0, 24.0),
            ("2", "+3V3", 500.0, 500.0, 24.0, 24.0),
            ("3", "+5V", 540.0, 540.0, 24.0, 24.0),
        ]),
        "c6": _make_comp("c6", "C6", 650.0, 600.0, [
            ("1", "+5V", 650.0, 630.0, 24.0, 24.0),
            ("2", "GND", 650.0, 570.0, 24.0, 24.0),
        ]),
        "c7": _make_comp("c7", "C7", 650.0, 500.0, [
            ("1", "+3V3", 650.0, 530.0, 24.0, 24.0),
            ("2", "GND", 650.0, 470.0, 24.0, 24.0),
        ]),
    }
    pcb = _base_pcb(comps, ["GND", "+5V", "+3V3"])
    return pcb, {"C6": input_cap_value, "C7": "10uF"}, {"U3": "ME6210A33M3G"}


def _mp1584_pcb(*, with_bootstrap=True, with_diode=True, inductor_value="18uH"):
    comps = {
        "u1": _make_comp("u1", "U1", 500.0, 530.0, [
            ("1", "SW", 460.0, 560.0, 24.0, 24.0),
            ("2", "EN", 460.0, 540.0, 24.0, 24.0),
            ("3", "COMP", 460.0, 520.0, 24.0, 24.0),
            ("4", "FB", 460.0, 500.0, 24.0, 24.0),
            ("5", "GND", 540.0, 560.0, 24.0, 24.0),
            ("6", "FREQ", 540.0, 540.0, 24.0, 24.0),
            ("7", "12V", 540.0, 520.0, 24.0, 24.0),
            ("8", "BST", 540.0, 500.0, 24.0, 24.0),
            ("EP", "GND", 500.0, 530.0, 100.0, 80.0),
        ]),
        "l1": _make_comp("l1", "L1", 725.0, 500.0, [
            ("1", "SW", 690.0, 500.0, 40.0, 40.0),
            ("2", "+5V", 760.0, 500.0, 40.0, 40.0),
        ]),
        "c1": _make_comp("c1", "C1", 600.0, 520.0, [
            ("1", "12V", 600.0, 550.0, 24.0, 24.0),
            ("2", "GND", 600.0, 490.0, 24.0, 24.0),
        ]),
        "c2": _make_comp("c2", "C2", 830.0, 500.0, [
            ("1", "+5V", 830.0, 530.0, 24.0, 24.0),
            ("2", "GND", 830.0, 470.0, 24.0, 24.0),
        ]),
    }
    if with_bootstrap:
        comps["c3"] = _make_comp("c3", "C3", 600.0, 460.0, [
            ("1", "BST", 600.0, 480.0, 24.0, 24.0),
            ("2", "SW", 600.0, 440.0, 24.0, 24.0),
        ])
    if with_diode:
        comps["d1"] = _make_comp("d1", "D1", 460.0, 620.0, [
            ("1", "SW", 460.0, 640.0, 24.0, 24.0),
            ("2", "GND", 460.0, 600.0, 24.0, 24.0),
        ])
    pcb = _base_pcb(
        comps, ["GND", "12V", "+5V", "SW", "BST", "FB", "EN", "COMP", "FREQ"],
        tracks=[TrackSegment("fb1", "FB", 1, 650.0, 600.0, 750.0, 600.0, 8.0)],
        vias=[
            ViaItem("v1", "GND", 490.0, 530.0, 24.0, 12.0),
            ViaItem("v2", "GND", 510.0, 530.0, 24.0, 12.0),
        ],
    )
    return pcb, {"C1": "10uF", "C2": "22uF", "L1": inductor_value, "C3": "100nF"}, {"U1": "MP1584EN"}


def _v2_constraint(
    cid, kind, check, *, station="typical_application",
    requirement="Test requirement.", provenance="A",
    constraint_type="RECOMMENDED", capability="pcb_2d", confidence="high",
    fix_permission="DETECT_ONLY", enabled=True, evidence="Test requirement.",
    section="Test section", pages="1",
):
    c = {
        "id": cid, "station": station, "kind": kind,
        "requirement": requirement, "check": check,
        "source": {"section": section, "pages": pages},
        "provenance": provenance, "constraint_type": constraint_type,
        "verification_capability": capability, "confidence": confidence,
        "fix_permission": fix_permission, "enabled": enabled,
        "user_confirmed": False,
        "original_evidence": evidence,
        "related_components": [], "related_nets": [],
    }
    return c


def _v2_sheet(mpn="TEST1", constraints=(), *, match_names=("TEST1",), revision="Rev 1"):
    """A minimal valid v2 sheet dict for synthetic tests."""
    return {
        "schema_version": 2,
        "sheet_version": 1,
        "mpn": mpn,
        "match_names": list(match_names),
        "model_pattern": None,
        "lcsc": None,
        "manufacturer": "Test",
        "category": "ldo",
        "datasheet": {
            "title": "T", "revision": revision, "url": "https://example.invalid/t.pdf",
        },
        "pin_maps": [{"package": "SOT-223", "pins": [
            {"num": "1", "name": "GND", "role": "power_ground"},
            {"num": "2", "name": "VOUT", "role": "power_output"},
            {"num": "3", "name": "VIN", "role": "power_input"},
        ]}],
        "thermal_pad": None,
        "constraints": list(constraints),
        "notes": [],
    }


def _store_with(sheet_dicts):
    return ConstraintSheetStore(
        sheets=[ConstraintSheet.from_dict(d) for d in sheet_dicts]
    )


def _run_cli(argv):
    """Run one CLI command in-process, capturing its JSON stdout."""
    args = build_parser().parse_args(argv)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = args.func(args)
    return code, json.loads(buf.getvalue())


def _ds_codes(summary):
    return {i.issue_type for i in summary.issues if i.issue_type.startswith("DS_")}


def _measurements_by_kind(measurements, kind):
    return [m for m in measurements if m.get("kind") == kind]


# ---------------------------------------------------------------- schema v2

class TestSchemaV2(unittest.TestCase):
    def test_bundled_sheets_are_v2_with_all_fields(self):
        for sheet in BUNDLED.sheets:
            self.assertEqual(sheet.sheet_version, 1)
            for c in sheet.constraints:
                self.assertIn(c["provenance"], ("A", "B", "C"), c["id"])
                self.assertIn(
                    c["constraint_type"], ("MANDATORY", "RECOMMENDED", "ADVISORY"), c["id"]
                )
                self.assertIn(
                    c["verification_capability"],
                    ("pcb_2d", "needs_simulation", "needs_measurement", "not_verifiable"),
                    c["id"],
                )
                self.assertIn(c["confidence"], ("high", "medium", "low"), c["id"])
                self.assertIn(
                    c["fix_permission"],
                    ("DETECT_ONLY", "SUGGEST_FIX", "AUTO_FIX_ALLOWED"),
                    c["id"],
                )
                self.assertIsInstance(c["enabled"], bool)
                self.assertIsInstance(c["user_confirmed"], bool)
                self.assertIsInstance(c["related_components"], list)
                self.assertIsInstance(c["related_nets"], list)
                # Page numbers enforced where available.
                source = c["source"]
                self.assertTrue(
                    source.get("pages") or source.get("no_page"), c["id"]
                )

    def test_no_provenance_c_in_bundled_sheets(self):
        # Nothing in the shipped sheets is AI engineering experience
        # presented as a datasheet requirement: C appears nowhere.
        for sheet in BUNDLED.sheets:
            self.assertFalse(
                [c["id"] for c in sheet.constraints if c["provenance"] == "C"]
            )

    def test_v1_sheet_still_loads_with_honest_defaults(self):
        v1 = _v2_sheet("V1CHIP")
        v1["schema_version"] = 1
        v1["constraints"] = [
            {
                "id": "V1-PIN", "station": "pin_functions", "kind": "pin_net_match",
                "requirement": "Pin 1 is GND.",
                "source": {"section": "Pinout", "pages": "1"},
                "check": {"type": "pin_net_match"},
            },
            {
                "id": "V1-CAP", "station": "typical_application",
                "kind": "cap_value_min",
                "requirement": "Test condition CIN = 10uF.",
                "source": {"section": "Electrical", "pages": "2"},
                "check": {
                    "type": "cap_value_min", "net_role": "input",
                    "min_uF": 10.0, "basis": "test_condition",
                },
            },
            {
                "id": "V1-REF", "station": "abs_max", "kind": "reference_only",
                "requirement": "Reference data.",
                "source": {"section": "Abs max", "pages": "3"},
                "check": None,
            },
        ]
        sheet = ConstraintSheet.from_dict(copy.deepcopy(v1))
        pin = sheet.constraint("V1-PIN")
        self.assertEqual(pin["provenance"], "A")
        self.assertEqual(pin["constraint_type"], "MANDATORY")
        self.assertEqual(pin["original_evidence"], "Pin 1 is GND.")
        cap = sheet.constraint("V1-CAP")
        self.assertEqual(cap["constraint_type"], "RECOMMENDED")
        ref = sheet.constraint("V1-REF")
        self.assertEqual(ref["constraint_type"], "ADVISORY")
        # migrate_v1_dict is the pure form of the same migration.
        migrated = migrate_v1_dict(copy.deepcopy(v1))
        self.assertEqual(migrated["schema_version"], 2)
        self.assertEqual(
            ConstraintSheet.from_dict(migrated).constraint("V1-PIN")["provenance"], "A"
        )

    def test_v1_searched_absent_becomes_provenance_b(self):
        v1 = _v2_sheet("V1B")
        v1["schema_version"] = 1
        v1["constraints"] = [
            {
                "id": "V1-LAYOUT", "station": "layout", "kind": "reference_only",
                "requirement": "Searched; no layout section.",
                "source": {"section": "(entire document searched; no layout section)"},
                "check": None,
            }
        ]
        sheet = ConstraintSheet.from_dict(v1)
        c = sheet.constraint("V1-LAYOUT")
        self.assertEqual(c["provenance"], "B")
        self.assertIsNone(c["original_evidence"])
        self.assertTrue(c["source"].get("no_page"))

    def test_strict_v2_rejects_missing_provenance(self):
        bad = _v2_sheet("BAD1", [_v2_constraint(
            "BAD1-C", "reference_only", None, station="abs_max")])
        del bad["constraints"][0]["provenance"]
        with self.assertRaises(ConstraintSheetError):
            ConstraintSheet.from_dict(bad)

    def test_provenance_a_requires_original_evidence(self):
        bad = _v2_sheet("BAD2", [_v2_constraint(
            "BAD2-C", "reference_only", None, station="abs_max", evidence=None)])
        with self.assertRaises(ConstraintSheetError):
            ConstraintSheet.from_dict(bad)

    def test_provenance_c_must_not_carry_evidence_or_be_mandatory(self):
        bad = _v2_sheet("BAD3", [_v2_constraint(
            "BAD3-C", "reference_only", None, station="layout",
            provenance="C", evidence="A quote.", constraint_type="ADVISORY")])
        with self.assertRaises(ConstraintSheetError):
            ConstraintSheet.from_dict(bad)
        bad2 = _v2_sheet("BAD3B", [_v2_constraint(
            "BAD3B-C", "pin_net_match", {"type": "pin_net_match"},
            station="pin_functions", provenance="C", evidence=None,
            constraint_type="MANDATORY")])
        with self.assertRaises(ConstraintSheetError):
            ConstraintSheet.from_dict(bad2)
        ok = _v2_sheet("OK3", [_v2_constraint(
            "OK3-C", "reference_only", None, station="layout",
            provenance="C", evidence=None, constraint_type="ADVISORY")])
        ConstraintSheet.from_dict(ok)  # C + ADVISORY + no evidence is valid

    def test_reference_only_must_be_advisory(self):
        bad = _v2_sheet("BAD4", [_v2_constraint(
            "BAD4-C", "reference_only", None, station="abs_max",
            constraint_type="MANDATORY")])
        with self.assertRaises(ConstraintSheetError):
            ConstraintSheet.from_dict(bad)

    def test_page_number_enforced(self):
        no_pages = _v2_sheet("BAD5", [_v2_constraint(
            "BAD5-C", "reference_only", None, station="abs_max", pages="")])
        with self.assertRaises(ConstraintSheetError):
            ConstraintSheet.from_dict(no_pages)
        # Honest no-page: "no_page": true + a searched section.
        honest = _v2_sheet("OK5", [_v2_constraint(
            "OK5-C", "reference_only", None, station="layout",
            provenance="B", evidence=None, pages="",
            constraint_type="ADVISORY",
            section="(entire document searched; no layout section)")])
        honest["constraints"][0]["source"]["no_page"] = True
        ConstraintSheet.from_dict(honest)

    def test_mandatory_vs_recommended_distinction(self):
        ams = BUNDLED.get("AMS1117-3.3")
        self.assertIsNotNone(ams)
        outcap = ams.constraint("AMS1117-APP-OUTCAP")
        self.assertEqual(outcap["constraint_type"], "MANDATORY")
        self.assertEqual(outcap["check"]["basis"], "requirement")
        me = BUNDLED.get("ME6210A33M3G")
        cin = me.constraint("ME6210-APP-CIN")
        self.assertEqual(cin["constraint_type"], "RECOMMENDED")
        self.assertEqual(cin["check"]["basis"], "test_condition")
        # The same distinction is visible on the findings themselves.
        # AMS1117 output cap is an M5 check (output net); ME6210 input
        # cap is an M3 check (input net).
        pcb, values, _models = _ams1117_pcb(output_cap_value="10uF")
        candidate = PowerModuleCandidate(
            designator="U2", model="AMS1117-3.3", module_type="LDO",
            topology="LINEAR", vin_net="+5V", vout_net="+3V3", gnd_net="GND",
        )
        reports = audit_power_modules(
            pcb, [candidate], {2: CopperLayerIndex(pcb, 2, allowed_nets={"GND"})},
            [1, 2], {"GND"}, constraint_sheets=BUNDLED, schematic_values=values,
        )
        ds = [i for i in reports[0].issues if i.code == "DS_OUTPUT_CAP_VALUE"]
        self.assertEqual(len(ds), 1)
        self.assertEqual(ds[0].constraint_type, "MANDATORY")
        self.assertEqual(ds[0].severity, "WARN")  # type never changes severity
        pcb2, values2, models2 = _me6210_pcb(input_cap_value="4.7uF")
        summary2 = audit_decoupling(
            pcb2, constraint_sheets=BUNDLED, component_models=models2,
            schematic_values=values2,
        )
        ds2 = [i for i in summary2.issues if i.issue_type == "DS_INPUT_CAP_VALUE"]
        self.assertEqual(len(ds2), 1)
        self.assertEqual(ds2[0].constraint_type, "RECOMMENDED")

    def test_page_and_evidence_traceability(self):
        # Every A constraint has a verbatim quote that is a substring of
        # its own requirement, and every datasheet_ref cites pages.
        for sheet in BUNDLED.sheets:
            for c in sheet.constraints:
                if c["provenance"] == "A":
                    self.assertTrue(c.get("original_evidence"), c["id"])
                    self.assertIn(c["original_evidence"], c["requirement"], c["id"])
                ref = sheet.datasheet_ref(c)
                self.assertIn(sheet.mpn, ref)
                if c["source"].get("pages"):
                    self.assertIn("p.", ref, c["id"])

    def test_wrong_model_matches_no_sheet(self):
        # Near-miss models must not match: no sheet, no DS verdicts.
        self.assertIsNone(BUNDLED.get("SY8089"))
        self.assertIsNone(BUNDLED.get("AMS1117-5.0"))
        self.assertIsNone(BUNDLED.get("MP1584ENX"))
        self.assertIsNone(BUNDLED.get("ME6211A33M3G"))


# ------------------------------------------------- NEEDS_SIMULATION / MEASUREMENT

class TestNeedsSimulationMeasurement(unittest.TestCase):
    def _needs_store(self, capability):
        sheet = _v2_sheet("NEED1", [
            _v2_constraint(
                "NEED1-CAP", "cap_value_min",
                {"type": "cap_value_min", "net_role": "input",
                 "min_uF": 10.0, "basis": "requirement"},
                requirement="Input ripple requires simulation to verify.",
                evidence="Input ripple requires simulation to verify.",
                capability=capability,
            ),
            _v2_constraint(
                "NEED1-PIN", "pin_net_match", {"type": "pin_net_match"},
                station="pin_functions",
                requirement="Pin 1 is GND.",
                evidence="Pin 1 is GND.",
            ),
        ], match_names=("NEED1",))
        return _store_with([sheet])

    def test_needs_simulation_is_not_a_violation(self):
        # A board whose input cap is far below the value: with
        # verification_capability needs_simulation the checker must NOT
        # flag a violation -- it reports NEEDS_SIMULATION instead.
        store = self._needs_store("needs_simulation")
        pcb, values, models = _me6210_pcb(input_cap_value="1uF")
        models = {"U3": "NEED1"}
        summary = audit_decoupling(
            pcb, constraint_sheets=store, component_models=models,
            schematic_values=values,
        )
        self.assertNotIn("DS_INPUT_CAP_VALUE", _ds_codes(summary))
        needs = [
            m for m in summary.datasheet_measurements
            if m.get("constraint_id") == "NEED1-CAP"
        ]
        self.assertEqual(len(needs), 1)
        self.assertEqual(needs[0]["verdict"], "NEEDS_SIMULATION")

    def test_needs_measurement_is_not_a_violation(self):
        store = self._needs_store("needs_measurement")
        pcb, values, models = _me6210_pcb(input_cap_value="1uF")
        summary = audit_decoupling(
            pcb, constraint_sheets=store, component_models={"U3": "NEED1"},
            schematic_values=values,
        )
        self.assertNotIn("DS_INPUT_CAP_VALUE", _ds_codes(summary))
        needs = [
            m for m in summary.datasheet_measurements
            if m.get("constraint_id") == "NEED1-CAP"
        ]
        self.assertEqual(needs[0]["verdict"], "NEEDS_MEASUREMENT")

    def test_needs_verdict_distinct_from_cannot_judge(self):
        # Same board, no schematic values: the pcb_2d pin check cannot
        # judge (no values), while the needs_simulation cap check says
        # NEEDS_SIMULATION -- two different verdicts, two different
        # meanings (data missing vs simulation required).
        store = self._needs_store("needs_simulation")
        pcb, _, _ = _me6210_pcb(input_cap_value="1uF")
        summary = audit_decoupling(
            pcb, constraint_sheets=store, component_models={"U3": "NEED1"},
            schematic_values=None,
        )
        verdicts = {
            m["constraint_id"]: m["verdict"]
            for m in summary.datasheet_measurements
        }
        self.assertEqual(verdicts.get("NEED1-CAP"), "NEEDS_SIMULATION")
        # The pin check is pcb_2d and judges fine here (pins are wired);
        # the cap check with values missing would be CANNOT_JUDGE if it
        # were pcb_2d -- prove the contrast on a pcb_2d twin sheet.
        store2 = self._needs_store("pcb_2d")
        summary2 = audit_decoupling(
            pcb, constraint_sheets=store2, component_models={"U3": "NEED1"},
            schematic_values=None,
        )
        verdicts2 = {
            m["constraint_id"]: m["verdict"]
            for m in summary2.datasheet_measurements
        }
        self.assertEqual(verdicts2.get("NEED1-CAP"), "CANNOT_JUDGE")
        self.assertNotEqual(
            verdicts.get("NEED1-CAP"), verdicts2.get("NEED1-CAP")
        )

    def test_bundled_ams1117_thermal_surfaces_as_needs_simulation(self):
        # Real bundled case: the AMS1117 thermal formula (TJ from load
        # current) cannot be verified from 2D PCB data. It must appear
        # as NEEDS_SIMULATION in the M3 measurements -- and never as a
        # DS finding.
        pcb, values, models = _ams1117_pcb(output_cap_value="47uF")
        summary = audit_decoupling(
            pcb, constraint_sheets=BUNDLED, component_models=models,
            schematic_values=values,
        )
        self.assertEqual(_ds_codes(summary), set())
        thermal = [
            m for m in summary.datasheet_measurements
            if m.get("constraint_id") == "AMS1117-THERMAL"
        ]
        self.assertEqual(len(thermal), 1)
        self.assertEqual(thermal[0]["verdict"], "NEEDS_SIMULATION")
        abs_vin = [
            m for m in summary.datasheet_measurements
            if m.get("constraint_id") == "AMS1117-ABS-VIN"
        ]
        self.assertEqual(len(abs_vin), 1)
        self.assertEqual(abs_vin[0]["verdict"], "NEEDS_SIMULATION")

    def test_not_verifiable_reference_produces_no_verdict(self):
        # not_verifiable reference data (voltages, load currents) stays
        # reference data: no NEEDS_* record, no finding, no noise.
        pcb, values, models = _ams1117_pcb(output_cap_value="47uF")
        summary = audit_decoupling(
            pcb, constraint_sheets=BUNDLED, component_models=models,
            schematic_values=values,
        )
        ids = {m.get("constraint_id") for m in summary.datasheet_measurements}
        self.assertNotIn("AMS1117-REC-OP", ids)
        self.assertNotIn("AMS1117-APP-INCAP", ids)


if __name__ == "__main__":
    unittest.main()


# ------------------------------------------------------------ management

class TestConstraintManagement(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.store_dir = self.tmp / "store"
        self.store_dir.mkdir()
        for p in BUNDLED_DIR.glob("*.json"):
            shutil.copy(p, self.store_dir / p.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _load_store(self):
        return ConstraintSheetStore.load_dir(self.store_dir)

    def _ams1117_reports(self, store):
        pcb, values, _m = _ams1117_pcb(output_cap_value="10uF")
        candidate = PowerModuleCandidate(
            designator="U2", model="AMS1117-3.3", module_type="LDO",
            topology="LINEAR", vin_net="+5V", vout_net="+3V3", gnd_net="GND",
        )
        return audit_power_modules(
            pcb, [candidate], {2: CopperLayerIndex(pcb, 2, allowed_nets={"GND"})},
            [1, 2], {"GND"}, constraint_sheets=store, schematic_values=values,
        )

    def _read_ams(self):
        return json.loads(
            (self.store_dir / "ams1117-3.3.json").read_text(encoding="utf-8")
        )

    def test_human_edit_recheck(self):
        # Type 2 (human-edit re-check): a 10uF output cap violates the
        # bundled 22uF rule. Edit the sheet's min to 10uF, re-run the
        # audit, and the finding must disappear; edit it back to 22uF
        # and it must return. The sheet on disk is what the audit reads.
        before = self._ams1117_reports(self._load_store())
        self.assertIn(
            "DS_OUTPUT_CAP_VALUE",
            {i.code for i in before[0].issues if i.code.startswith("DS_")},
        )
        raw = self._read_ams()
        edited = edit_constraint(raw, "AMS1117-APP-OUTCAP", {"check.min_uF": 10.0})
        self.assertEqual(edited["sheet_version"], raw["sheet_version"] + 1)
        (self.store_dir / "ams1117-3.3.json").write_text(
            json.dumps(edited, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        after = self._ams1117_reports(self._load_store())
        self.assertNotIn(
            "DS_OUTPUT_CAP_VALUE",
            {i.code for i in after[0].issues if i.code.startswith("DS_")},
        )
        restored = edit_constraint(
            self._read_ams(), "AMS1117-APP-OUTCAP", {"check.min_uF": 22.0}
        )
        (self.store_dir / "ams1117-3.3.json").write_text(
            json.dumps(restored, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        again = self._ams1117_reports(self._load_store())
        self.assertIn(
            "DS_OUTPUT_CAP_VALUE",
            {i.code for i in again[0].issues if i.code.startswith("DS_")},
        )

    def test_edit_via_cli_round_trip(self):
        code, payload = _run_cli([
            "constraint-sheets", "edit", "--store", str(self.store_dir),
            "--mpn", "AMS1117-3.3", "--constraint-id", "AMS1117-APP-OUTCAP",
            "--set", "check.min_uF=10", "--confirm",
        ])
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["sheet_version"], 2)
        raw = self._read_ams()
        c = next(x for x in raw["constraints"] if x["id"] == "AMS1117-APP-OUTCAP")
        self.assertEqual(c["check"]["min_uF"], 10)
        self.assertTrue(c["user_confirmed"])

    def test_invalid_edit_refused_and_file_unchanged(self):
        before = (self.store_dir / "ams1117-3.3.json").read_bytes()
        raw = self._read_ams()
        with self.assertRaises(ConstraintSheetError):
            edit_constraint(raw, "AMS1117-APP-OUTCAP", {"check.min_uF": "xx"})
        with self.assertRaises(ConstraintSheetError):
            edit_constraint(raw, "AMS1117-APP-OUTCAP", {"bogus_field": 1})
        with self.assertRaises(ConstraintSheetError):
            edit_constraint(raw, "NO-SUCH-ID", {"check.min_uF": 10})
        code, payload = _run_cli([
            "constraint-sheets", "edit", "--store", str(self.store_dir),
            "--mpn", "AMS1117-3.3", "--constraint-id", "AMS1117-APP-OUTCAP",
            "--set", "check.min_uF=xx",
        ])
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertEqual((self.store_dir / "ams1117-3.3.json").read_bytes(), before)

    def test_delete_constraint(self):
        raw = self._read_ams()
        deleted = delete_constraint(raw, "AMS1117-APP-OUTCAP")
        self.assertEqual(deleted["sheet_version"], raw["sheet_version"] + 1)
        self.assertIsNone(
            ConstraintSheet.from_dict(deleted).constraint("AMS1117-APP-OUTCAP")
        )
        (self.store_dir / "ams1117-3.3.json").write_text(
            json.dumps(deleted, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        reports = self._ams1117_reports(self._load_store())
        self.assertNotIn(
            "DS_OUTPUT_CAP_VALUE",
            {i.code for i in reports[0].issues if i.code.startswith("DS_")},
        )

    def test_disable_enable_changes_audit(self):
        # Disable the output-cap rule: the 10uF board stops flagging.
        # Re-enable it: the finding returns. The disabled constraint is
        # still validated (a bad sheet still fails to load).
        raw = self._read_ams()
        disabled = set_constraint_enabled(raw, "AMS1117-APP-OUTCAP", False)
        (self.store_dir / "ams1117-3.3.json").write_text(
            json.dumps(disabled, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        reports = self._ams1117_reports(self._load_store())
        self.assertNotIn(
            "DS_OUTPUT_CAP_VALUE",
            {i.code for i in reports[0].issues if i.code.startswith("DS_")},
        )
        enabled = set_constraint_enabled(self._read_ams(), "AMS1117-APP-OUTCAP", True)
        (self.store_dir / "ams1117-3.3.json").write_text(
            json.dumps(enabled, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        reports2 = self._ams1117_reports(self._load_store())
        self.assertIn(
            "DS_OUTPUT_CAP_VALUE",
            {i.code for i in reports2[0].issues if i.code.startswith("DS_")},
        )

    def test_import_export_round_trip(self):
        out_dir = self.tmp / "imported"
        code, payload = _run_cli([
            "constraint-sheets", "export", "--store", "bundled",
            "--mpn", "ME6210", "--out", str(self.tmp / "me6210-export.json"),
        ])
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        result = import_sheet(self.tmp / "me6210-export.json", out_dir)
        self.assertEqual(result["mpn"], "ME6210")
        store = ConstraintSheetStore.load_dir(out_dir)
        self.assertEqual(store.get("ME6210A33M3G").mpn, "ME6210")
        # Export again from the imported store: identical constraints.
        exported = export_sheet(store, "ME6210", self.tmp / "me6210-again.json")
        self.assertEqual(exported["mpn"], "ME6210")
        again = json.loads((self.tmp / "me6210-again.json").read_text(encoding="utf-8"))
        first = json.loads((self.tmp / "me6210-export.json").read_text(encoding="utf-8"))
        self.assertEqual(again["constraints"], first["constraints"])

    def test_sheets_and_show_cli(self):
        code, payload = _run_cli(["constraint-sheets", "sheets", "--store", "bundled"])
        self.assertEqual(code, 0)
        self.assertEqual(len(payload["sheets"]), 3)
        self.assertEqual(
            {s["mpn"] for s in payload["sheets"]},
            {"MP1584EN", "AMS1117-3.3", "ME6210"},
        )
        code2, shown = _run_cli([
            "constraint-sheets", "show", "--store", "bundled", "--mpn", "ME6210",
        ])
        self.assertEqual(code2, 0)
        self.assertEqual(shown["sheet"]["mpn"], "ME6210")
        self.assertEqual(shown["sheet"]["schema_version"], 2)
        self.assertEqual(list_sheets(BUNDLED)[0]["constraints_total"], 8)


# --------------------------------------------------------- version conflicts

class TestVersionConflicts(unittest.TestCase):
    def _sheet(self, mpn, revision, min_uF=22.0):
        return _v2_sheet(mpn, [
            _v2_constraint(
                f"{mpn}-CAP", "cap_value_min",
                {"type": "cap_value_min", "net_role": "output",
                 "min_uF": min_uF, "basis": "requirement"},
                requirement="Output capacitor requirement.",
                evidence="Output capacitor requirement.",
            ),
            _v2_constraint(
                f"{mpn}-PIN", "pin_net_match", {"type": "pin_net_match"},
                station="pin_functions", requirement="Pin 1 is GND.",
                evidence="Pin 1 is GND.",
            ),
        ], match_names=(mpn,), revision=revision)

    def test_two_revisions_same_device_refused_loudly(self):
        # Type 1 (multi-version conflict): two sheets claim AMS1117-3.3
        # with different datasheet revisions -- loading must refuse and
        # name both revisions.
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            a = self._sheet("AMS1117-3.3", "Rev A")
            b = self._sheet("AMS1117-3.3", "Rev B")
            (d / "a.json").write_text(json.dumps(a), encoding="utf-8")
            (d / "b.json").write_text(json.dumps(b), encoding="utf-8")
            with self.assertRaises(ConstraintSheetError) as ctx:
                ConstraintSheetStore.load_dir(d)
            msg = str(ctx.exception)
            self.assertIn("Rev A", msg)
            self.assertIn("Rev B", msg)
            self.assertIn("version conflict", msg.lower())

    def test_same_device_same_revision_loads(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            a = self._sheet("AMS1117-3.3", "Rev A")
            b = self._sheet("AMS1117-3.3", "Rev A")
            (d / "a.json").write_text(json.dumps(a), encoding="utf-8")
            (d / "b.json").write_text(json.dumps(b), encoding="utf-8")
            store = ConstraintSheetStore.load_dir(d)
            self.assertEqual(len(store.sheets), 2)

    def test_different_devices_different_revisions_fine(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            a = self._sheet("CHIP-A", "Rev 1")
            b = self._sheet("CHIP-B", "Rev 2")
            (d / "a.json").write_text(json.dumps(a), encoding="utf-8")
            (d / "b.json").write_text(json.dumps(b), encoding="utf-8")
            store = ConstraintSheetStore.load_dir(d)
            self.assertEqual(len(store.sheets), 2)

    def test_import_refuses_version_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "store"
            d.mkdir()
            a = self._sheet("AMS1117-3.3", "Rev A")
            (d / "a.json").write_text(json.dumps(a), encoding="utf-8")
            incoming = self.tmp_path(tmp, "incoming.json", self._sheet("AMS1117-3.3", "Rev B"))
            with self.assertRaises(ConstraintSheetError) as ctx:
                import_sheet(incoming, d)
            self.assertIn("version conflict", str(ctx.exception).lower())
            self.assertEqual(len(list(d.glob("*.json"))), 1)  # nothing written

    @staticmethod
    def tmp_path(tmp, name, payload):
        p = Path(tmp) / name
        p.write_text(json.dumps(payload), encoding="utf-8")
        return p

    def test_show_sheet_lists_version(self):
        rows = {r["mpn"]: r for r in list_sheets(BUNDLED)}
        self.assertEqual(rows["AMS1117-3.3"]["sheet_version"], 1)
        self.assertIn("DS1117", rows["AMS1117-3.3"]["datasheet_revision"])


# ----------------------------------------------------------- conflict handling

class TestConflictHandling(unittest.TestCase):
    def test_variant_conflict_surfaced_with_both_sides(self):
        conflicts = detect_conflicts(BUNDLED, [])
        self.assertEqual(len(conflicts), 1)
        c = conflicts[0]
        self.assertEqual(c.kind, "device_vs_device")
        self.assertEqual(c.conflict_id, "device_vs_device-d3e5a4e65c47")
        sides = {s["side"]: s for s in c.sides}
        self.assertIn("22µF", sides["datasheet"]["evidence"])
        self.assertIn("10µF", sides["variant"]["evidence"])
        self.assertIn("2020 REV 1.0", sides["variant"]["label"])
        self.assertTrue(c.requires_confirmation)

    def test_mandatory_override_requires_confirmation(self):
        uc = UserConstraint(
            id="UC-1", target_mpn="AMS1117-3.3", kind="device_override",
            parameter="AMS1117-APP-OUTCAP", value=10.0,
            reason="board uses 10uF and works",
        )
        conflicts = detect_conflicts(BUNDLED, [uc])
        self.assertEqual(len(conflicts), 2)  # variant + mandatory override
        mandatory = next(x for x in conflicts if x.kind == "mandatory_override")
        self.assertTrue(mandatory.requires_confirmation)
        sides = {s["side"]: s for s in mandatory.sides}
        self.assertIn("MANDATORY", sides["datasheet"]["label"])
        self.assertIn("10.0", sides["user"]["evidence"])
        # Resolving user-side without --confirm refuses loudly.
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "log.json"
            with self.assertRaises(ConstraintSheetError) as ctx:
                resolve_conflict(
                    log, mandatory.conflict_id, "user", "we accept the risk",
                    confirm=False, conflict_kind="mandatory_override",
                )
            self.assertIn("MANDATORY", str(ctx.exception))
            self.assertFalse(log.exists())  # nothing recorded
            # With confirmation + reason it records.
            entry = resolve_conflict(
                log, mandatory.conflict_id, "user",
                "10uF verified on the bench at full load; see test report",
                decided_by="tester", confirm=True,
                conflict_kind="mandatory_override",
            )
            self.assertEqual(entry["decision"], "user")
            self.assertEqual(entry["decided_by"], "tester")
            self.assertIn("decided_at", entry)
            self.assertEqual(len(load_resolution_log(log)), 1)

    def test_recommended_override_user_may_win_with_confirmation(self):
        uc = UserConstraint(
            id="UC-2", target_mpn="ME6210", kind="device_override",
            parameter="ME6210-APP-CIN", value=4.7,
            reason="4.7uF input cap is enough for this load",
        )
        conflicts = detect_conflicts(BUNDLED, [uc])
        device = [x for x in conflicts if x.kind == "device_override"]
        self.assertEqual(len(device), 1)
        self.assertIn("RECOMMENDED", device[0].sides[0]["label"])
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "log.json"
            entry = resolve_conflict(
                log, device[0].conflict_id, "user", "bench-verified",
                confirm=True, conflict_kind="device_override",
            )
            self.assertEqual(entry["decision"], "user")

    def test_generic_override_conflict(self):
        uc = UserConstraint(
            id="UC-3", kind="generic_override",
            parameter="m3_max_decouple_mm", value=10.0,
            reason="dense board needs a longer allowance",
        )
        conflicts = detect_conflicts(BUNDLED, [uc])
        generic = [x for x in conflicts if x.kind == "generic_vs_user"]
        self.assertEqual(len(generic), 1)
        sides = {s["side"]: s for s in generic[0].sides}
        self.assertIn("5.0", sides["generic"]["evidence"])
        self.assertIn("10.0", sides["user"]["evidence"])
        # Agreeing with the default is no conflict at all.
        uc2 = UserConstraint(
            id="UC-4", kind="generic_override",
            parameter="m3_max_decouple_mm", value=5.0, reason="same",
        )
        self.assertEqual(
            [x for x in detect_conflicts(BUNDLED, [uc2]) if x.kind == "generic_vs_user"],
            [],
        )

    def test_resolution_log_marks_conflicts_resolved(self):
        uc = UserConstraint(
            id="UC-5", target_mpn="AMS1117-3.3", kind="device_override",
            parameter="AMS1117-APP-OUTCAP", value=10.0, reason="bench ok",
        )
        conflicts = detect_conflicts(BUNDLED, [uc])
        self.assertTrue(all(c.resolution is None for c in conflicts))
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "log.json"
            mandatory = next(x for x in conflicts if x.kind == "mandatory_override")
            resolve_conflict(
                log, mandatory.conflict_id, "datasheet",
                "keep the 22uF requirement", confirm=True,
                conflict_kind="mandatory_override",
            )
            apply_resolutions(conflicts, load_resolution_log(log))
            self.assertEqual(mandatory.winner, "datasheet")
            self.assertIsNotNone(mandatory.resolution)
            unresolved = [c for c in conflicts if c.resolution is None]
            self.assertEqual(len(unresolved), 1)  # the variant conflict

    def test_resolve_requires_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "log.json"
            with self.assertRaises(ConstraintSheetError):
                resolve_conflict(log, "x", "datasheet", "  ", confirm=True)

    def test_user_add_and_list_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "user.json"
            code, payload = _run_cli([
                "constraint-sheets", "user-add", "--file", str(f),
                "--id", "UC-CLI", "--target-mpn", "ME6210",
                "--parameter", "ME6210-APP-CIN", "--value", "4.7",
                "--reason", "bench ok", "--confirm", "--by", "tester",
            ])
            self.assertEqual(code, 0, payload)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["user_constraint"]["value"], 4.7)
            self.assertTrue(payload["user_constraint"]["confirmed"])
            code2, listed = _run_cli(["constraint-sheets", "user-list", "--file", str(f)])
            self.assertEqual(code2, 0)
            self.assertEqual(listed["total"], 1)
            # Duplicate id refused.
            code3, dup = _run_cli([
                "constraint-sheets", "user-add", "--file", str(f),
                "--id", "UC-CLI", "--target-mpn", "ME6210",
                "--parameter", "ME6210-APP-CIN", "--value", "4.7",
            ])
            self.assertEqual(code3, 1)
            self.assertFalse(dup["ok"])

    def test_conflicts_cli_with_user_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "user.json"
            save_user_constraints(f, [UserConstraint(
                id="UC-6", target_mpn="AMS1117-3.3", kind="device_override",
                parameter="AMS1117-APP-OUTCAP", value=10.0, reason="bench ok",
            )])
            code, payload = _run_cli([
                "constraint-sheets", "conflicts", "--store", "bundled",
                "--user-constraints", str(f),
            ])
            self.assertEqual(code, 0)
            self.assertEqual(payload["total"], 2)
            kinds = {c["kind"] for c in payload["conflicts"]}
            self.assertEqual(kinds, {"device_vs_device", "mandatory_override"})


# ------------------------------------------------------------ fix permission

class TestFixPermission(unittest.TestCase):
    def test_ds_finding_carries_type_and_permission(self):
        pcb, values, models = _me6210_pcb(input_cap_value="4.7uF")
        summary = audit_decoupling(
            pcb, constraint_sheets=BUNDLED, component_models=models,
            schematic_values=values,
        )
        ds = [i for i in summary.issues if i.issue_type == "DS_INPUT_CAP_VALUE"]
        self.assertEqual(len(ds), 1)
        self.assertEqual(ds[0].constraint_type, "RECOMMENDED")
        self.assertEqual(ds[0].fix_permission, "DETECT_ONLY")
        self.assertEqual(ds[0].to_dict()["fix_permission"], "DETECT_ONLY")
        self.assertEqual(ds[0].to_dict()["constraint_type"], "RECOMMENDED")

    def test_auto_fix_allowed_never_makes_ds_fixable(self):
        # A sheet that (hypothetically) allows auto-fix on a pin-net
        # rule: the finding still comes back fixable=False in selective
        # findings -- there is no fixer for power/ground/return/
        # high-speed changes, and the permission is advisory metadata.
        sheet = _v2_sheet("AUTOFIX", [
            _v2_constraint(
                "AUTOFIX-PIN", "pin_net_match", {"type": "pin_net_match"},
                station="pin_functions", requirement="Pin 1 is GND.",
                evidence="Pin 1 is GND.",
                constraint_type="MANDATORY", fix_permission="AUTO_FIX_ALLOWED",
            ),
        ], match_names=("AUTOFIX",))
        store = _store_with([sheet])
        pcb, _v, _m = _me6210_pcb()
        # U3 pin 1 is on GND (fine); force a mismatch: move pin 1 to +5V.
        comps = dict(pcb.components)
        u3 = comps["u3"]
        pads = [p if p.pad_num != "1" else PadWorld(
            component_id=p.component_id, designator=p.designator,
            pad_id=p.pad_id, pad_num=p.pad_num, net_name="+5V",
            layer_id=p.layer_id, x=p.x, y=p.y, width=p.width, height=p.height,
        ) for p in u3.pads]
        comps["u3"] = ComponentItem(
            comp_id=u3.comp_id, designator=u3.designator,
            footprint_uuid=u3.footprint_uuid, layer_id=u3.layer_id,
            x=u3.x, y=u3.y, angle=u3.angle, attrs=u3.attrs, pads=pads,
        )
        pcb2 = PcbModel(
            pcb_path=pcb.pcb_path, title=pcb.title, nets=pcb.nets,
            board_outline=pcb.board_outline, pours=pcb.pours,
            vias=pcb.vias, tracks=pcb.tracks, components=comps,
        )
        schematic = SchematicModel(
            sch_path=Path("synthetic.esch2"), title="P1",
            components={
                "U3": SchComponent(designator="U3", part_number="AUTOFIX"),
                "C6": SchComponent(designator="C6", value="10uF"),
                "C7": SchComponent(designator="C7", value="10uF"),
            },
        )
        collection = collect_findings(
            pcb2, schematic, constraint_sheets=store,
        )
        ds = [f for f in collection.findings if f.rule == "DS_PIN_NET_MISMATCH"]
        self.assertEqual(len(ds), 1)
        self.assertFalse(ds[0].fixable)
        self.assertEqual(ds[0].fix_permission, "AUTO_FIX_ALLOWED")
        self.assertEqual(ds[0].constraint_type, "MANDATORY")
        self.assertEqual(ds[0].to_dict()["fix_permission"], "AUTO_FIX_ALLOWED")

    def test_suggest_fix_surfaced_on_finding(self):
        sheet = _v2_sheet("SUGFIX", [
            _v2_constraint(
                "SUGFIX-CAP", "cap_value_min",
                {"type": "cap_value_min", "net_role": "input",
                 "min_uF": 10.0, "basis": "test_condition"},
                requirement="Test condition CIN = 10uF.",
                evidence="Test condition CIN = 10uF.",
                constraint_type="RECOMMENDED", fix_permission="SUGGEST_FIX",
            ),
            _v2_constraint(
                "SUGFIX-PIN", "pin_net_match", {"type": "pin_net_match"},
                station="pin_functions", requirement="Pin 1 is GND.",
                evidence="Pin 1 is GND.",
            ),
        ], match_names=("SUGFIX",))
        store = _store_with([sheet])
        pcb, values, _m = _me6210_pcb(input_cap_value="4.7uF")
        summary = audit_decoupling(
            pcb, constraint_sheets=store, component_models={"U3": "SUGFIX"},
            schematic_values=values,
        )
        ds = [i for i in summary.issues if i.issue_type == "DS_INPUT_CAP_VALUE"]
        self.assertEqual(len(ds), 1)
        self.assertEqual(ds[0].fix_permission, "SUGGEST_FIX")


# ------------------------------------------------------- real-board protection

class TestRealBoardProtection(unittest.TestCase):
    def test_clean_mp1584_board_stays_clean(self):
        # Type 8 (false-positive protection): a board that satisfies
        # every checked requirement yields zero DS findings.
        pcb, values, models = _mp1584_pcb()
        summary = audit_decoupling(
            pcb, constraint_sheets=BUNDLED, component_models=models,
            schematic_values=values,
        )
        self.assertEqual(_ds_codes(summary), set())
        self.assertIn("U1", summary.datasheet_checked_chips)

    def test_missing_bootstrap_is_still_caught(self):
        # Type 9 (false-negative protection): a real violation is still
        # caught, as MANDATORY ERROR.
        pcb, values, _models = _mp1584_pcb(with_bootstrap=False, with_diode=False)
        candidate = PowerModuleCandidate(
            designator="U1", model="MP1584EN", module_type="DCDC",
            topology="BUCK", inductor="L1", sw_net="SW", vin_net="12V",
            vout_net="+5V", gnd_net="GND", fb_net="FB",
        )
        reports = audit_power_modules(
            pcb, [candidate], {2: CopperLayerIndex(pcb, 2, allowed_nets={"GND"})},
            [1, 2], {"GND"}, constraint_sheets=BUNDLED, schematic_values=values,
        )
        codes = {i.code for i in reports[0].issues if i.code.startswith("DS_")}
        self.assertEqual(codes, {"DS_BOOTSTRAP_CAP_MISSING", "DS_CATCH_DIODE_MISSING"})
        for issue in reports[0].issues:
            if issue.code.startswith("DS_"):
                self.assertEqual(issue.severity, "ERROR")
                self.assertEqual(issue.constraint_type, "MANDATORY")

    def test_missing_sheet_produces_no_ds_verdicts(self):
        # Type 4 (missing-sheet no-false-conclusions): a chip with no
        # sheet (SY8089 on the sample board, or any unmatched model)
        # produces no DS findings and no DS measurements at all.
        pcb, values, models = _me6210_pcb()
        summary = audit_decoupling(
            pcb, constraint_sheets=BUNDLED,
            component_models={"U3": "SY8089"}, schematic_values=values,
        )
        self.assertEqual(_ds_codes(summary), set())
        self.assertEqual(summary.datasheet_measurements, [])
        self.assertEqual(summary.datasheet_checked_chips, [])

    def test_zero_difference_gate_on_sample_boards(self):
        # Type 10 (normal-design protection): at default settings (no
        # store) output is byte-identical to the with-store output on
        # boards whose chips match no bundled sheet -- and, on the
        # samples, identical with or without the store.
        for name in ("stm32f405_board", "usb_hub_board", "current_0_20ma_board"):
            project = load_eprj3_project(SAMPLES / name)
            for pcb in project.pcbs:
                base = audit_decoupling(pcb)
                with_store = audit_decoupling(pcb, constraint_sheets=BUNDLED)
                with_dict = with_store.to_dict()
                cov = with_dict.pop("datasheet_coverage")  # P2 gap report
                self.assertEqual(base.to_dict(), with_dict, name)
                self.assertGreater(cov["gap_count"], 0, name)
                base_g = check_ground_system(pcb, project.schematics[0] if project.schematics else None)
                with_g = check_ground_system(
                    pcb, project.schematics[0] if project.schematics else None,
                    constraint_sheets=BUNDLED,
                )
                self.assertEqual(base_g.to_dict(), with_g.to_dict(), name)


@unittest.skipUnless(_linhai_available(), "Lin Hai .epro2 evidence file not present")
class TestLinhaiFourSheets(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.tmp = Path(cls._tmp.name)
        manifest = unpack_epro2_to_eprj3(LINHAI_EPRO2, cls.tmp, sanitize=True)
        cls.manifest = str(manifest)
        cls.project = load_eprj3_project(manifest)
        store_dir = cls.tmp / "sheets4"
        store_dir.mkdir()
        for p in BUNDLED_DIR.glob("*.json"):
            shutil.copy(p, store_dir / p.name)
        if STM32_SHEET.is_file():
            shutil.copy(STM32_SHEET, store_dir / STM32_SHEET.name)
        cls.store4 = ConstraintSheetStore.load_dir(store_dir)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def _board(self, payload, title):
        for b in payload["boards"]:
            if b["pcb_title"] == title:
                return b
        raise AssertionError(f"board {title!r} not in payload")

    def test_main_board_zero_ds_findings_with_four_sheets(self):
        # The main board is correct on every checked datasheet item:
        # STM32 pin map MEASURED, ME6210 pins + caps MEASURED, 0 DS.
        payload = services.list_findings(
            self.manifest, constraint_sheets=self.store4
        )
        main = self._board(payload, MAIN_TITLE)
        ds = [f for f in main["findings"]
              if f["rule"].startswith("DS_") and f["rule"] != "DS_COVERAGE_GAP"]
        self.assertEqual(ds, [])
        # Uncovered chips (e.g. AT7456E) are explicit UNKNOWN gaps (P2).
        gaps = [f for f in main["findings"] if f["rule"] == "DS_COVERAGE_GAP"]
        self.assertTrue(gaps)
        self.assertTrue(all(f["verdict"] == "UNKNOWN" and not f["fixable"]
                            for f in gaps))

    def test_power_board_no_sheet_no_ds(self):
        # NDP23511KC / TP181A1-CR have no sheets: the power board must
        # show no DS findings at all (missing-sheet, no false
        # conclusions), while its ordinary M5 findings still appear.
        payload = services.list_findings(
            self.manifest, constraint_sheets=self.store4
        )
        power = self._board(payload, POWER_TITLE)
        ds = [f for f in power["findings"]
              if f["rule"].startswith("DS_") and f["rule"] != "DS_COVERAGE_GAP"]
        self.assertEqual(ds, [])
        gaps = [f for f in power["findings"] if f["rule"] == "DS_COVERAGE_GAP"]
        self.assertTrue(gaps)  # missing sheets reported, not silent (P2)
        self.assertTrue(any(f["module"] == "M5" for f in power["findings"]))

    def test_stm32_pin_match_measured_on_main_board(self):
        by_title = {pcb.title: pcb for pcb in self.project.pcbs}
        pcb = by_title[MAIN_TITLE]
        sch = services._board_schematic(self.project, pcb)
        models, values = services._schematic_model_maps(sch, self.store4)
        summary = audit_decoupling(
            pcb, constraint_sheets=self.store4,
            component_models=models, schematic_values=values,
        )
        pin = [
            m for m in summary.datasheet_measurements
            if m.get("kind") == "pin_net_match" and m.get("designator") == "U2"
        ]
        self.assertEqual(len(pin), 1)
        self.assertEqual(pin[0]["verdict"], "MEASURED")
        self.assertEqual(_ds_codes(summary), set())


if __name__ == "__main__":
    unittest.main()
