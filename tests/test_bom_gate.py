"""Tests for the BOM gate (`layout-polish bom-gate`, G1-G7)."""

from __future__ import annotations

import csv
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish import services  # noqa: E402
from layout_polish.checkers.tapeout import MIL_TO_MM  # noqa: E402
from layout_polish.cli import main as cli_main  # noqa: E402
from layout_polish.parser.eprj3_loader import load_eprj3_project  # noqa: E402

SAMPLES_DIR = ROOT / "samples"
BOARD = SAMPLES_DIR / "stm32f405_board"
BOM_FIELDS = ["Designator", "Value", "MPN", "Footprint", "Quantity"]
CPL_FIELDS = ["Designator", "Mid X", "Mid Y", "Rotation", "Layer"]


def _bom_rows(board: Path = BOARD) -> list[dict[str, object]]:
    """A BOM that agrees with the schematic by construction."""
    proj = load_eprj3_project(board)
    rows: list[dict[str, object]] = []
    for des in sorted(proj.schematic.components):
        comp = proj.schematic.components[des]
        rows.append(
            {
                "Designator": des,
                "Value": comp.value,
                "MPN": comp.part_number,
                "Footprint": comp.footprint_name,
                "Quantity": 1,
            }
        )
    return rows


def _cpl_rows(board: Path = BOARD) -> list[dict[str, object]]:
    proj = load_eprj3_project(board)
    rows: list[dict[str, object]] = []
    for comp in sorted(proj.pcbs[0].components.values(), key=lambda c: c.designator):
        if comp.pads:
            cx = sum(p.x for p in comp.pads) / len(comp.pads)
            cy = sum(p.y for p in comp.pads) / len(comp.pads)
        else:
            cx, cy = comp.x, comp.y
        rows.append(
            {
                "Designator": comp.designator,
                "Mid X": f"{cx * MIL_TO_MM:.3f}mm",
                "Mid Y": f"{cy * MIL_TO_MM:.3f}mm",
                "Rotation": f"{comp.angle % 360.0:.1f}",
                "Layer": "Top" if comp.layer_id == 1 else "Bottom",
            }
        )
    return rows


def _write_csv(path: Path, fields: list[str], rows: list[dict[str, object]]) -> Path:
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    return path


class TestBomGate(unittest.TestCase):
    def _run(self, td: Path, bom_rows=None, cpl_rows=None, **kwargs):
        bom = _write_csv(td / "bom.csv", BOM_FIELDS, bom_rows) if bom_rows is not None else None
        cpl = _write_csv(td / "cpl.csv", CPL_FIELDS, cpl_rows) if cpl_rows is not None else None
        return services.run_bom_gate(BOARD, bom_path=bom, cpl_path=cpl, **kwargs)

    def test_complete_bom_and_cpl_pass(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            res = self._run(Path(td), _bom_rows(), _cpl_rows())
            self.assertEqual(res["status"], "PASS", msg=str(res["checks"]))
            self.assertEqual(res["exit_code"], 0)
            self.assertTrue(res["ok"])

    def test_missing_external_bom_is_unmeasured_never_pass(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            res = self._run(Path(td), None, _cpl_rows())
            self.assertEqual(res["status"], "UNMEASURED")
            self.assertEqual(res["exit_code"], 2)
            self.assertEqual(res["checks"]["bom_consistency"]["status"], "UNMEASURED")
            # tapeout-check on the same input passes on self-consistency;
            # the gate must not.
            tape = services.run_tapeout_check(BOARD, cpl_path=_write_csv(Path(td) / "c.csv", CPL_FIELDS, _cpl_rows()))
            self.assertEqual(tape["status"], "PASS")

    def test_require_bom_upgrades_missing_bom_to_fail(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            res = self._run(Path(td), None, _cpl_rows(), require_bom=True)
            self.assertEqual(res["status"], "FAIL")
            self.assertEqual(res["exit_code"], 1)

    def test_missing_cpl_is_unmeasured(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            res = self._run(Path(td), _bom_rows(), None)
            self.assertEqual(res["status"], "UNMEASURED")
            self.assertEqual(res["exit_code"], 2)
            self.assertEqual(res["checks"]["dnp_in_cpl"]["status"], "UNMEASURED")

    def test_g1_deleted_designator_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rows = _bom_rows()[1:]
            res = self._run(Path(td), rows, _cpl_rows())
            self.assertEqual(res["status"], "FAIL")
            self.assertEqual(res["checks"]["bom_consistency"]["status"], "FAIL")

    def test_g2_wrong_quantity_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rows = _bom_rows()
            rows[0]["Quantity"] = 5
            res = self._run(Path(td), rows, _cpl_rows())
            self.assertEqual(res["status"], "FAIL")
            self.assertEqual(res["checks"]["bom_consistency"]["status"], "FAIL")

    def test_g3_wrong_value_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rows = _bom_rows()
            r1 = next(r for r in rows if r["Designator"] == "R1")
            self.assertEqual(r1["Value"], "5.1kΩ")
            r1["Value"] = "10kΩ"
            res = self._run(Path(td), rows, _cpl_rows())
            self.assertEqual(res["status"], "FAIL")
            self.assertEqual(res["checks"]["bom_values"]["status"], "FAIL")
            self.assertEqual(res["checks"]["bom_values"]["mismatches"][0]["designator"], "R1")

    def test_g3_equivalent_value_forms_pass(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rows = _bom_rows()
            r1 = next(r for r in rows if r["Designator"] == "R1")
            r1["Value"] = "5.1k"  # same nominal as schematic 5.1kΩ
            c2 = next(r for r in rows if r["Designator"] == "C2")
            self.assertEqual(c2["Value"], "100nF")
            c2["Value"] = "0.1uF"  # same nominal, different unit prefix
            res = self._run(Path(td), rows, _cpl_rows())
            self.assertEqual(res["checks"]["bom_values"]["status"], "PASS", msg=str(res["checks"]["bom_values"]))

    def test_g3_unparseable_bom_value_is_unmeasured_not_fail(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rows = _bom_rows()
            next(r for r in rows if r["Designator"] == "R1")["Value"] = "TBD"
            res = self._run(Path(td), rows, _cpl_rows())
            self.assertEqual(res["checks"]["bom_values"]["status"], "UNMEASURED")
            self.assertEqual(res["status"], "UNMEASURED")

    def test_g4_wrong_mpn_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rows = _bom_rows()
            next(r for r in rows if r["Designator"] == "U1")["MPN"] = "WRONG-PART-123"
            res = self._run(Path(td), rows, _cpl_rows())
            self.assertEqual(res["status"], "FAIL")
            self.assertEqual(res["checks"]["bom_mpn"]["status"], "FAIL")

    def test_g4_missing_mpn_column_is_unmeasured(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            rows = [{k: v for k, v in r.items() if k != "MPN"} for r in _bom_rows()]
            bom = _write_csv(td_path / "bom.csv", [f for f in BOM_FIELDS if f != "MPN"], rows)
            cpl = _write_csv(td_path / "cpl.csv", CPL_FIELDS, _cpl_rows())
            res = services.run_bom_gate(BOARD, bom_path=bom, cpl_path=cpl)
            self.assertEqual(res["checks"]["bom_mpn"]["status"], "UNMEASURED")
            self.assertEqual(res["status"], "UNMEASURED")

    def test_g5_dnp_in_cpl_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rows = _bom_rows()
            next(r for r in rows if r["Designator"] == "R1")["Value"] = "DNP"
            res = self._run(Path(td), rows, _cpl_rows())  # CPL still contains R1
            self.assertEqual(res["status"], "FAIL")
            self.assertEqual(res["checks"]["dnp_in_cpl"]["status"], "FAIL")
            self.assertEqual(res["checks"]["dnp_in_cpl"]["dnp_in_cpl"], ["R1"])

    def test_dnp_row_exempt_from_designator_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rows = _bom_rows()
            rows.append(
                {"Designator": "R999", "Value": "DNP", "MPN": "", "Footprint": "0603", "Quantity": 1}
            )
            res = self._run(Path(td), rows, _cpl_rows())
            self.assertEqual(res["checks"]["bom_consistency"]["status"], "PASS", msg=str(res["checks"]["bom_consistency"]))
            self.assertIn("R999", res["checks"]["bom_consistency"]["dnp_exempted"])
            self.assertEqual(res["status"], "PASS", msg=str(res["checks"]))

    def test_cli_bom_gate_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            bom = _write_csv(td_path / "bom.csv", BOM_FIELDS, _bom_rows())
            cpl = _write_csv(td_path / "cpl.csv", CPL_FIELDS, _cpl_rows())

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["bom-gate", str(BOARD), "--bom", str(bom), "--cpl", str(cpl)])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue())["status"], "PASS")

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli_main(["bom-gate", str(BOARD), "--cpl", str(cpl)])
            self.assertEqual(rc2, 2)
            self.assertEqual(json.loads(buf2.getvalue())["status"], "UNMEASURED")

            buf3 = io.StringIO()
            with redirect_stdout(buf3):
                rc3 = cli_main(["bom-gate", str(BOARD), "--cpl", str(cpl), "--require-bom"])
            self.assertEqual(rc3, 1)
            self.assertEqual(json.loads(buf3.getvalue())["status"], "FAIL")


class TestBomGateBatch2(unittest.TestCase):
    def _run(self, td: Path, bom_rows=None, cpl_rows=None, **kwargs):
        bom = _write_csv(td / "bom.csv", BOM_FIELDS, bom_rows) if bom_rows is not None else None
        cpl = _write_csv(td / "cpl.csv", CPL_FIELDS, cpl_rows) if cpl_rows is not None else None
        return services.run_bom_gate(BOARD, bom_path=bom, cpl_path=cpl, **kwargs)

    def test_g6_missing_from_cpl_warns_and_strict_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cpl = [r for r in _cpl_rows() if r["Designator"] != "R1"]
            res = self._run(Path(td), _bom_rows(), cpl)
            self.assertEqual(res["checks"]["cpl_completeness"]["status"], "WARN")
            self.assertEqual(res["checks"]["cpl_completeness"]["missing_from_cpl"], ["R1"])
            self.assertEqual(res["status"], "PASS")  # WARN does not block in v1
            res_strict = self._run(Path(td), _bom_rows(), cpl, strict=True)
            self.assertEqual(res_strict["checks"]["cpl_completeness"]["status"], "FAIL")
            self.assertEqual(res_strict["status"], "FAIL")
            self.assertEqual(res_strict["exit_code"], 1)

    def test_g7_footprint_mismatch_warns_prefix_forms_agree(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rows = _bom_rows()
            r1 = next(r for r in rows if r["Designator"] == "R1")
            sch_fp = r1["Footprint"]
            r1["Footprint"] = "C" + sch_fp  # C0603-style prefix form agrees
            res = self._run(Path(td), rows, _cpl_rows())
            self.assertEqual(res["checks"]["bom_footprint"]["status"], "PASS", msg=str(res["checks"]["bom_footprint"]))
            r1["Footprint"] = "SOT-23"  # genuinely different package
            res2 = self._run(Path(td), rows, _cpl_rows())
            self.assertEqual(res2["checks"]["bom_footprint"]["status"], "WARN")
            self.assertEqual(res2["status"], "PASS")  # WARN never blocks

    def test_g6_dnp_on_pcb_absent_from_cpl_passes_under_strict(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rows = _bom_rows()
            next(r for r in rows if r["Designator"] == "R1")["Value"] = "DNP"
            cpl = [r for r in _cpl_rows() if r["Designator"] != "R1"]
            res = self._run(Path(td), rows, cpl, strict=True)
            self.assertEqual(res["checks"]["dnp_in_cpl"]["status"], "PASS")
            self.assertEqual(res["checks"]["cpl_completeness"]["status"], "PASS", msg=str(res["checks"]))
            self.assertEqual(res["checks"]["cpl_completeness"]["missing_from_cpl"], [])
            self.assertEqual(res["checks"]["cpl_completeness"]["dnp_exempted"], ["R1"])
            self.assertEqual(res["status"], "PASS", msg=str(res["checks"]))
            self.assertEqual(res["exit_code"], 0)

    def test_g3_missing_value_column_is_unmeasured(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            rows = [{k: v for k, v in r.items() if k != "Value"} for r in _bom_rows()]
            bom = _write_csv(td_path / "bom.csv", [f for f in BOM_FIELDS if f != "Value"], rows)
            cpl = _write_csv(td_path / "cpl.csv", CPL_FIELDS, _cpl_rows())
            res = services.run_bom_gate(BOARD, bom_path=bom, cpl_path=cpl)
            self.assertEqual(res["checks"]["bom_values"]["status"], "UNMEASURED")
            self.assertEqual(res["status"], "UNMEASURED")
            self.assertEqual(res["exit_code"], 2)


if __name__ == "__main__":
    unittest.main()
