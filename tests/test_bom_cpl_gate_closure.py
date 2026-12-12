"""Phase 5 closure: BOM/CPL gate on derived fixtures + corruptions.

Fixtures are DERIVED/SYNTHETIC: BOM/CPL CSVs generated in-test from the
bundled author boards' parsed data (samples/ read-only). A derived
PASS proves gate self-consistency only -- there is still no real
factory BOM/CPL sample, so the gate stays L2 (see
docs/VERIFICATION-LEVELS.md). Corrupted variants pin strict
PASS/FAIL/UNMEASURED: missing data is UNMEASURED, never PASS, and
self-consistency alone never passes the gate.
"""

from __future__ import annotations

import copy
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
sys.path.insert(0, str(ROOT / "tests"))

from layout_polish import services  # noqa: E402
from test_bom_gate import (  # noqa: E402
    BOM_FIELDS,
    CPL_FIELDS,
    SAMPLES_DIR,
    _bom_rows,
    _cpl_rows,
    _write_csv,
)

BOARD = SAMPLES_DIR / "stm32f405_board"


class BomCplClosureBase(unittest.TestCase):
    def run_gate(self, bom_rows=None, cpl_rows=None, board=BOARD, **kwargs):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            bom = (_write_csv(td / "bom.csv", BOM_FIELDS, bom_rows)
                   if bom_rows is not None else None)
            cpl = (_write_csv(td / "cpl.csv", CPL_FIELDS, cpl_rows)
                   if cpl_rows is not None else None)
            return services.run_bom_gate(board, bom_path=bom, cpl_path=cpl, **kwargs)

    def setUp(self) -> None:
        self.bom = _bom_rows()
        self.cpl = _cpl_rows()


class TestDerivedFixtures(BomCplClosureBase):
    def test_derived_pass_on_two_author_boards(self) -> None:
        for name in ("stm32f405_board", "usb_hub_board"):
            board = SAMPLES_DIR / name
            res = self.run_gate(_bom_rows(board), _cpl_rows(board), board=board)
            self.assertEqual(res["status"], "PASS", (name, res["checks"]))
            self.assertEqual(res["exit_code"], 0)

    def test_missing_both_is_unmeasured_never_pass(self) -> None:
        res = self.run_gate(None, None)
        self.assertEqual(res["status"], "UNMEASURED")
        self.assertEqual(res["exit_code"], 2)
        for key in ("bom_consistency", "bom_values", "bom_mpn",
                    "cpl_placement", "dnp_in_cpl", "cpl_completeness"):
            self.assertEqual(res["checks"][key]["status"], "UNMEASURED", key)

    def test_empty_cpl_is_unmeasured_never_pass(self) -> None:
        # DEF-BOM-01: header-only CPL previously passed vacuously.
        res = self.run_gate(self.bom, [])
        self.assertEqual(res["status"], "UNMEASURED", res["checks"])
        self.assertEqual(res["checks"]["cpl_placement"]["status"], "UNMEASURED")
        self.assertEqual(res["checks"]["cpl_placement"]["checked_count"], 0)

    def test_empty_bom_fails_and_values_unmeasured(self) -> None:
        res = self.run_gate([], self.cpl)
        self.assertEqual(res["status"], "FAIL")
        self.assertEqual(res["checks"]["bom_values"]["status"], "UNMEASURED")
        self.assertEqual(res["checks"]["bom_mpn"]["status"], "UNMEASURED")


class TestCorruptedVariants(BomCplClosureBase):
    def test_duplicate_refdes_in_bom_fails(self) -> None:
        bom = copy.deepcopy(self.bom)
        bom.append(dict(bom[0]))
        res = self.run_gate(bom, self.cpl)
        self.assertEqual(res["status"], "FAIL")
        self.assertEqual(res["checks"]["bom_consistency"]["status"], "FAIL")
        self.assertIn(bom[0]["Designator"],
                      res["checks"]["bom_consistency"]["duplicate_in_bom"])

    def test_duplicate_refdes_in_cpl_fails(self) -> None:
        cpl = copy.deepcopy(self.cpl)
        cpl.append(dict(cpl[0]))
        res = self.run_gate(self.bom, cpl)
        self.assertEqual(res["status"], "FAIL")
        codes = [v["code"] for v in res["checks"]["cpl_placement"]["violations"]]
        self.assertIn("DUPLICATE_DESIGNATOR", codes)

    def test_refdes_mismatch_bom_vs_schematic_pcb_fails(self) -> None:
        bom = copy.deepcopy(self.bom)
        bom[0]["Designator"] = "ZZ9"  # extra in BOM, real part missing
        res = self.run_gate(bom, self.cpl)
        self.assertEqual(res["status"], "FAIL")
        check = res["checks"]["bom_consistency"]
        self.assertIn("ZZ9", check["extra_in_bom"])
        self.assertIn(self.bom[0]["Designator"], check["missing_in_bom"])

    def test_refdes_mismatch_cpl_vs_pcb_fails(self) -> None:
        cpl = copy.deepcopy(self.cpl)
        cpl[0]["Designator"] = "ZZ9"
        res = self.run_gate(self.bom, cpl)
        self.assertEqual(res["status"], "FAIL")
        codes = [v["code"] for v in res["checks"]["cpl_placement"]["violations"]]
        self.assertIn("UNKNOWN_DESIGNATOR", codes)

    def test_missing_component_in_bom_fails(self) -> None:
        res = self.run_gate(self.bom[1:], self.cpl)
        self.assertEqual(res["status"], "FAIL")
        self.assertIn(self.bom[0]["Designator"],
                      res["checks"]["bom_consistency"]["missing_in_bom"])

    def test_cpl_coordinate_out_of_board_fails(self) -> None:
        cpl = copy.deepcopy(self.cpl)
        cpl[0]["Mid X"], cpl[0]["Mid Y"] = "9999mm", "9999mm"
        res = self.run_gate(self.bom, cpl)
        self.assertEqual(res["status"], "FAIL")
        codes = [v["code"] for v in res["checks"]["cpl_placement"]["violations"]]
        self.assertIn("OUT_OF_BOARD", codes)

    def test_cpl_rotation_180_polarity_flip_fails(self) -> None:
        # Rotation is judged against the PCB placement angle, so a
        # 180-degree polarity flip relative to the board is caught.
        cpl = copy.deepcopy(self.cpl)
        cpl[0]["Rotation"] = str(float(cpl[0]["Rotation"]) + 180.0)
        res = self.run_gate(self.bom, cpl)
        self.assertEqual(res["status"], "FAIL")
        codes = [v["code"] for v in res["checks"]["cpl_placement"]["violations"]]
        self.assertIn("ROTATION_MISMATCH", codes)

    def test_cpl_rotation_nonorthogonal_offset_fails(self) -> None:
        cpl = copy.deepcopy(self.cpl)
        cpl[0]["Rotation"] = str(float(cpl[0]["Rotation"]) + 45.0)
        res = self.run_gate(self.bom, cpl)
        self.assertEqual(res["status"], "FAIL")
        codes = [v["code"] for v in res["checks"]["cpl_placement"]["violations"]]
        self.assertIn("ROTATION_MISMATCH", codes)

    def test_footprint_mismatch_warns_not_pass_silently(self) -> None:
        bom = copy.deepcopy(self.bom)
        for row in bom:
            if row["Footprint"]:
                row["Footprint"] = "SOT-999-NOSUCH"
                break
        res = self.run_gate(bom, self.cpl)
        self.assertEqual(res["checks"]["bom_footprint"]["status"], "WARN")
        self.assertTrue(any("bom_footprint" in w for w in res["warnings"]))


if __name__ == "__main__":
    unittest.main()
