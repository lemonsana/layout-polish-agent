"""Tests for lightweight three-way tapeout signoff (`layout-polish tapeout-check`)."""

from __future__ import annotations

import csv
import io
import json
import shutil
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
from layout_polish.checkers.tapeout import MIL_TO_MM, export_bom_from_pcb  # noqa: E402
from layout_polish.cli import main as cli_main  # noqa: E402
from layout_polish.parser.epcb2_writer import Epcb2Writer  # noqa: E402
from layout_polish.parser.eprj3_loader import load_eprj3_project  # noqa: E402

SAMPLES_DIR = ROOT / "samples"
FIXED_DIR = ROOT / "examples" / "faulty-vs-fixed" / "fixed"


def _write_bom_csv(path: Path, rows: list[dict[str, object]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["Designator", "Value", "Footprint", "Quantity"])
        writer.writeheader()
        for r in rows:
            writer.writerow(
                {
                    "Designator": r["designator"],
                    "Value": r["value"],
                    "Footprint": r["footprint"],
                    "Quantity": 1,
                }
            )


def _write_cpl_csv(path: Path, project_dir: Path) -> list[dict[str, object]]:
    proj = load_eprj3_project(project_dir)
    pcb = proj.pcbs[0]
    cpl_rows: list[dict[str, object]] = []
    for comp in sorted(pcb.components.values(), key=lambda c: c.designator):
        if comp.pads:
            cx_mil = sum(p.x for p in comp.pads) / len(comp.pads)
            cy_mil = sum(p.y for p in comp.pads) / len(comp.pads)
        else:
            cx_mil, cy_mil = comp.x, comp.y
        cpl_rows.append(
            {
                "Designator": comp.designator,
                "Mid X": f"{cx_mil * MIL_TO_MM:.3f}mm",
                "Mid Y": f"{cy_mil * MIL_TO_MM:.3f}mm",
                "Rotation": f"{comp.angle % 360.0:.1f}",
                "Layer": "Top" if comp.layer_id == 1 else "Bottom",
            }
        )
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["Designator", "Mid X", "Mid Y", "Rotation", "Layer"])
        writer.writeheader()
        writer.writerows(cpl_rows)
    return cpl_rows


class TestTapeoutCheck(unittest.TestCase):
    def test_three_samples_and_fixed_missing_cpl_return_unmeasured_not_fail(self) -> None:
        targets = [
            SAMPLES_DIR / "stm32f405_board",
            SAMPLES_DIR / "current_0_20ma_board",
            SAMPLES_DIR / "usb_hub_board",
            FIXED_DIR,
        ]
        for proj_dir in targets:
            res = services.run_tapeout_check(proj_dir)
            self.assertEqual(res["status"], "UNMEASURED", msg=f"{proj_dir}: {res}")
            self.assertEqual(res["exit_code"], 2)
            self.assertFalse(res["ok"])
            self.assertIsNone(res["first_failure"])
            self.assertEqual(res["checks"]["sch_pcb_designators"]["status"], "PASS")
            self.assertEqual(res["checks"]["bom_consistency"]["status"], "PASS")
            self.assertEqual(res["checks"]["cpl_placement"]["status"], "UNMEASURED")

    def test_mutant_deleted_bom_designator_and_sch_pcb_mismatch_fail(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            proj_copy = td_path / "stm32_mutant"
            shutil.copytree(SAMPLES_DIR / "stm32f405_board", proj_copy)
            proj = load_eprj3_project(proj_copy)
            bom_rows = export_bom_from_pcb(proj.pcbs[0])

            # 1. Mutant BOM with 1 designator deleted -> FAIL (exit_code=1)
            deleted_des = str(bom_rows[0]["designator"])
            bom_csv = td_path / "bom_missing.csv"
            _write_bom_csv(bom_csv, bom_rows[1:])
            res_bom = services.run_tapeout_check(proj_copy, bom_path=bom_csv)
            self.assertEqual(res_bom["status"], "FAIL")
            self.assertEqual(res_bom["exit_code"], 1)
            self.assertEqual(res_bom["checks"]["bom_consistency"]["status"], "FAIL")
            self.assertIn(deleted_des, res_bom["checks"]["bom_consistency"]["missing_in_bom"])
            self.assertIn(deleted_des, str(res_bom["first_failure"]))

            # 2. Mutant PCB with 1 COMPONENT deleted -> .esch2/.epcb2 mismatch -> FAIL (exit_code=1)
            pcb_file = proj_copy / "pcb" / "PCB1.epcb2"
            first_comp = next(iter(proj.pcbs[0].components.values()))
            writer = Epcb2Writer(pcb_file)
            writer.delete_record("COMPONENT", first_comp.comp_id)
            writer.commit(backup_dir=td_path / "bak", validate=False, check_open_sessions=False)

            res_sch = services.run_tapeout_check(proj_copy)
            self.assertEqual(res_sch["status"], "FAIL")
            self.assertEqual(res_sch["exit_code"], 1)
            self.assertEqual(res_sch["checks"]["sch_pcb_designators"]["status"], "FAIL")
            self.assertIn(first_comp.designator, res_sch["checks"]["sch_pcb_designators"]["only_in_sch"])
            self.assertIsNotNone(res_sch["first_failure"])

    def test_valid_cpl_passes_with_exit_code_zero(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cpl_csv = td_path / "cpl_valid.csv"
            _write_cpl_csv(cpl_csv, SAMPLES_DIR / "stm32f405_board")

            res = services.run_tapeout_check(SAMPLES_DIR / "stm32f405_board", cpl_path=cpl_csv)
            self.assertEqual(res["status"], "PASS")
            self.assertEqual(res["exit_code"], 0)
            self.assertTrue(res["ok"])
            self.assertIsNone(res["first_failure"])
            self.assertEqual(
                res["summary"]["passed"],
                ["sch_pcb_designators", "bom_consistency", "cpl_placement"],
            )
            self.assertEqual(res["checks"]["cpl_placement"]["violation_count"], 0)

    def test_invalid_cpl_mutations_fail(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            base_cpl = td_path / "base_cpl.csv"
            rows = _write_cpl_csv(base_cpl, SAMPLES_DIR / "stm32f405_board")

            def _run_with_rows(mut_rows: list[dict[str, object]], fname: str) -> dict:
                p = td_path / fname
                with p.open("w", encoding="utf-8", newline="") as f:
                    w = csv.DictWriter(f, fieldnames=["Designator", "Mid X", "Mid Y", "Rotation", "Layer"])
                    w.writeheader()
                    w.writerows(mut_rows)
                return services.run_tapeout_check(SAMPLES_DIR / "stm32f405_board", cpl_path=p)

            # (a) Out of board
            r_oob = [dict(r) for r in rows]
            r_oob[0]["Mid X"] = "-50.000mm"
            res_oob = _run_with_rows(r_oob, "cpl_oob.csv")
            self.assertEqual(res_oob["status"], "FAIL")
            self.assertEqual(res_oob["exit_code"], 1)
            self.assertEqual(res_oob["checks"]["cpl_placement"]["violations"][0]["code"], "OUT_OF_BOARD")

            # (b) Inside board but far from component pads
            r_pad = [dict(r) for r in rows]
            r_pad[0]["Mid X"] = "5.000mm"
            r_pad[0]["Mid Y"] = "5.000mm"
            res_pad = _run_with_rows(r_pad, "cpl_pad.csv")
            self.assertEqual(res_pad["status"], "FAIL")
            self.assertEqual(res_pad["checks"]["cpl_placement"]["violations"][0]["code"], "PAD_MISMATCH")

            # (c) Rotation mismatch
            r_rot = [dict(r) for r in rows]
            r_rot[0]["Rotation"] = f"{(float(r_rot[0]['Rotation']) + 90.0) % 360.0:.1f}"
            res_rot = _run_with_rows(r_rot, "cpl_rot.csv")
            self.assertEqual(res_rot["status"], "FAIL")
            self.assertEqual(res_rot["checks"]["cpl_placement"]["violations"][0]["code"], "ROTATION_MISMATCH")

            # (d) Unknown designator
            r_unk = [dict(r) for r in rows] + [
                {"Designator": "U999", "Mid X": "10.0mm", "Mid Y": "10.0mm", "Rotation": "0", "Layer": "Top"}
            ]
            res_unk = _run_with_rows(r_unk, "cpl_unk.csv")
            self.assertEqual(res_unk["status"], "FAIL")
            self.assertEqual(res_unk["checks"]["cpl_placement"]["violations"][0]["code"], "UNKNOWN_DESIGNATOR")

    def test_cli_tapeout_check_tri_state_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            bom_rows = export_bom_from_pcb(load_eprj3_project(SAMPLES_DIR / "stm32f405_board").pcbs[0])
            bom_bad = td_path / "bom_bad.csv"
            _write_bom_csv(bom_bad, bom_rows[1:])
            cpl_ok = td_path / "cpl_ok.csv"
            _write_cpl_csv(cpl_ok, SAMPLES_DIR / "stm32f405_board")

            # UNMEASURED -> 2
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli_main(["tapeout-check", str(SAMPLES_DIR / "stm32f405_board")])
            self.assertEqual(rc2, 2)
            self.assertEqual(json.loads(buf2.getvalue())["status"], "UNMEASURED")

            # FAIL -> 1
            buf1 = io.StringIO()
            with redirect_stdout(buf1):
                rc1 = cli_main(["tapeout-check", str(SAMPLES_DIR / "stm32f405_board"), "--bom", str(bom_bad)])
            self.assertEqual(rc1, 1)
            self.assertEqual(json.loads(buf1.getvalue())["status"], "FAIL")

            # PASS -> 0
            buf0 = io.StringIO()
            with redirect_stdout(buf0):
                rc0 = cli_main(["tapeout-check", str(SAMPLES_DIR / "stm32f405_board"), "--cpl", str(cpl_ok)])
            self.assertEqual(rc0, 0)
            self.assertEqual(json.loads(buf0.getvalue())["status"], "PASS")

    def test_multiboard_tapeout_and_schematic_use_per_board_pairing(self) -> None:
        from types import SimpleNamespace
        from unittest import mock

        from layout_polish.parser.esch2_loader import merge_schematics

        p_stm = load_eprj3_project(SAMPLES_DIR / "stm32f405_board")
        p_usb = load_eprj3_project(SAMPLES_DIR / "usb_hub_board")
        pcb0, sch0 = p_stm.pcbs[0], p_stm.schematic
        pcb1, sch1 = p_usb.pcbs[0], p_usb.schematic
        assert sch0 is not None and sch1 is not None
        merged = merge_schematics([sch0, sch1])

        # 1. Paired 2-board project: board 1 must pair to sch1, not merged
        paired_proj = SimpleNamespace(
            name="dual_board", pcbs=[pcb0, pcb1], schematic=merged, schematics=[sch0, sch1]
        )
        from layout_polish import service_tools
        with mock.patch.object(
            service_tools, "_resolve_project_models",
            return_value=("dual_board", paired_proj, [pcb0, pcb1], merged),
        ):
            res_to = services.run_tapeout_check(SAMPLES_DIR / "usb_hub_board", pcb_index=1)
            res_sc = services.run_schematic_check(SAMPLES_DIR / "usb_hub_board", pcb_index=1)
            res_bg = services.run_bom_gate(SAMPLES_DIR / "usb_hub_board", pcb_index=1)

        self.assertEqual(res_to["schematic_pairing"], "paired")
        self.assertEqual(res_to["checks"]["sch_pcb_designators"]["status"], "PASS", msg=str(res_to["checks"]))
        self.assertEqual(res_sc["schematic_pairing"], "paired")
        self.assertEqual(res_sc["status"], "PASS", msg=str(res_sc))
        self.assertEqual(res_bg["schematic_pairing"], "paired")

        # 2. Unpaired 2-board project: explicitly surfaces unpaired-merged-fallback + warning
        unpaired_proj = SimpleNamespace(
            name="dual_board", pcbs=[pcb0, pcb1], schematic=merged, schematics=[sch0]
        )
        with mock.patch.object(
            service_tools, "_resolve_project_models",
            return_value=("dual_board", unpaired_proj, [pcb0, pcb1], merged),
        ):
            res_to_u = services.run_tapeout_check(SAMPLES_DIR / "usb_hub_board", pcb_index=1)
            res_sc_u = services.run_schematic_check(SAMPLES_DIR / "usb_hub_board", pcb_index=1)
            res_bg_u = services.run_bom_gate(SAMPLES_DIR / "usb_hub_board", pcb_index=1)

        for label, payload in (("tapeout", res_to_u), ("schematic", res_sc_u), ("bom_gate", res_bg_u)):
            self.assertEqual(payload["schematic_pairing"], "unpaired-merged-fallback", label)
            self.assertTrue(
                any("合并原理图" in w for w in (payload.get("warnings") or [])),
                f"{label} missing fallback warning: {payload.get('warnings')}",
            )


if __name__ == "__main__":
    unittest.main()
