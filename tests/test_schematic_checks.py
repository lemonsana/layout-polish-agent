"""Tests for schematic-level checks (`layout-polish schematic-check`, S1-S7)."""

from __future__ import annotations

import copy
import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish import services  # noqa: E402
from layout_polish.checkers.constraint_sheet import parse_resistance_ohm  # noqa: E402
from layout_polish.checkers.schematic import audit_schematic  # noqa: E402
from layout_polish.cli import main as cli_main  # noqa: E402
from layout_polish.parser.eprj3_loader import load_eprj3_project  # noqa: E402
from layout_polish.parser.esch2_loader import SchNet, SchPinRef  # noqa: E402

SAMPLES_DIR = ROOT / "samples"
# Measured 2026-12-11 (proposal §2.2): named sch/PCB net comparisons.
NET_COMPARED = {
    "stm32f405_board": 244,
    "current_0_20ma_board": 164,
    "usb_hub_board": 213,
}


def _load(board: str):
    proj = load_eprj3_project(SAMPLES_DIR / board)
    return proj.schematic, proj.pcbs[0]


class TestSchematicBaselines(unittest.TestCase):
    def test_three_samples_zero_findings_and_compared_counts(self) -> None:
        for board, compared in NET_COMPARED.items():
            res = services.run_schematic_check(SAMPLES_DIR / board)
            self.assertEqual(res["status"], "PASS", msg=f"{board}: {res['findings']}")
            self.assertEqual(res["exit_code"], 0)
            self.assertEqual(res["finding_count"], 0)
            self.assertEqual(res["stats"]["net_compared"], compared, msg=board)

    def test_duplicate_pad_numbers_are_not_pin_count_mismatch(self) -> None:
        # TYPE-C shell pads 13/14 repeat on the PCB; S3 compares number
        # sets, so USB1 must not be flagged on any sample.
        for board in NET_COMPARED:
            res = services.run_schematic_check(SAMPLES_DIR / board)
            flagged = [f for f in res["findings"] if f["code"] == "SCH_PCB_PIN_COUNT"]
            self.assertEqual(flagged, [], msg=board)

    def test_alias_net_names_are_not_mismatch(self) -> None:
        # stm32f405: PB2 (schematic) and BOOT1 (PCB) are one net, two names.
        sch, _pcb = _load("stm32f405_board")
        self.assertIn("BOOT1", sch.nets["PB2"].aliases)
        res = services.run_schematic_check(SAMPLES_DIR / "stm32f405_board")
        self.assertEqual(
            [f for f in res["findings"] if f["code"] == "SCH_PCB_NET_MISMATCH"], []
        )


class TestSchematicFaults(unittest.TestCase):
    def test_s1_floating_pin_warns_and_nc_pin_does_not(self) -> None:
        sch, pcb = _load("stm32f405_board")
        sch = copy.deepcopy(sch)
        # Pick a connected pin, disconnect it without an NC mark.
        comp = sch.components["R1"]
        pin = next(iter(comp.pins.values()))
        pin.net_name = ""
        pin.no_connect = False
        # An NC-marked pin stays silent.
        nc_pin = next(
            p for c in sch.components.values() for p in c.pins.values() if p.no_connect
        )
        self.assertEqual(nc_pin.net_name, "")
        report = audit_schematic(sch, pcb, project_name="mutant")
        s1 = [f for f in report.findings if f.code == "SCH_FLOATING_PIN"]
        self.assertEqual(len(s1), 1)
        self.assertEqual(s1[0].designator, "R1")
        self.assertEqual(s1[0].severity, "WARN")
        self.assertEqual(report.status, "WARN")
        self.assertEqual(report.exit_code, 0)

    def test_s2_dangling_named_net_warns(self) -> None:
        sch, pcb = _load("stm32f405_board")
        sch = copy.deepcopy(sch)
        sch.nets["ORPHAN_NET"] = SchNet(
            name="ORPHAN_NET",
            pins=[SchPinRef(designator="R1", pin_number="1", pin_name="")],
        )
        report = audit_schematic(sch, pcb, project_name="mutant")
        s2 = [f for f in report.findings if f.code == "SCH_DANGLING_NET"]
        self.assertEqual(len(s2), 1)
        self.assertEqual(s2[0].net_name, "ORPHAN_NET")
        self.assertEqual(s2[0].severity, "WARN")

    def test_s3_pin_number_set_mismatch_is_error(self) -> None:
        sch, pcb = _load("stm32f405_board")
        pcb = copy.deepcopy(pcb)
        comp = next(c for c in pcb.components.values() if c.designator == "R1")
        comp.pads = comp.pads[:1]  # drop pad 2
        report = audit_schematic(sch, pcb, project_name="mutant")
        s3 = [f for f in report.findings if f.code == "SCH_PCB_PIN_COUNT"]
        self.assertEqual(len(s3), 1)
        self.assertEqual(s3[0].designator, "R1")
        self.assertEqual(s3[0].severity, "ERROR")
        self.assertEqual(report.status, "FAIL")
        self.assertEqual(report.exit_code, 1)

    def test_s4_net_mismatch_is_error_and_auto_names_skipped(self) -> None:
        sch, pcb = _load("stm32f405_board")
        pcb = copy.deepcopy(pcb)
        # Find a pad whose schematic net is named, then rename the pad net.
        target = None
        for (des, pin), net in sorted(sch.pin_net_map.items()):
            if net and not net.startswith("N$"):
                target = (des, pin, net)
                break
        self.assertIsNotNone(target)
        des, pin, _net = target
        comp = next(c for c in pcb.components.values() if c.designator == des)
        for pad in comp.pads:
            if str(pad.pad_num) == str(pin):
                pad.net_name = "TOTALLY_WRONG_NET"
        report = audit_schematic(sch, pcb, project_name="mutant")
        s4 = [f for f in report.findings if f.code == "SCH_PCB_NET_MISMATCH"]
        self.assertEqual(len(s4), 1)
        self.assertEqual(s4[0].designator, des)
        self.assertEqual(s4[0].pcb_net_name, "TOTALLY_WRONG_NET")
        self.assertEqual(report.status, "FAIL")

        # Auto-generated PCB net names are skipped, not mismatches.
        for pad in comp.pads:
            if str(pad.pad_num) == str(pin):
                pad.net_name = "$1N999"
        report2 = audit_schematic(sch, pcb, project_name="mutant")
        self.assertEqual(
            [f for f in report2.findings if f.code == "SCH_PCB_NET_MISMATCH"], []
        )

    def test_s7_unparseable_value_warns_dnp_and_empty_skipped(self) -> None:
        sch, pcb = _load("stm32f405_board")
        sch = copy.deepcopy(sch)
        sch.components["R1"].value = "not-a-value"
        sch.components["R2"].value = "DNP"
        sch.components["C1"].value = ""
        report = audit_schematic(sch, pcb, project_name="mutant")
        s7 = [f for f in report.findings if f.code == "SCH_VALUE_UNPARSEABLE"]
        self.assertEqual([f.designator for f in s7], ["R1"])
        self.assertEqual(s7[0].severity, "WARN")

    def test_missing_schematic_is_unmeasured(self) -> None:
        _sch, pcb = _load("stm32f405_board")
        report = audit_schematic(None, pcb, project_name="mutant")
        self.assertEqual(report.status, "UNMEASURED")
        self.assertEqual(report.exit_code, 2)

    def test_missing_pcb_marks_s3_s4_unmeasured(self) -> None:
        sch, _pcb = _load("stm32f405_board")
        report = audit_schematic(sch, None, project_name="mutant")
        self.assertEqual(report.status, "UNMEASURED")
        self.assertEqual(
            report.stats["unmeasured_checks"],
            ["SCH_PCB_PIN_COUNT", "SCH_PCB_NET_MISMATCH"],
        )


class TestResistanceParser(unittest.TestCase):
    def test_parse_resistance_ohm_forms(self) -> None:
        cases = {
            "5.1kΩ": 5100.0,
            "10k": 10000.0,
            "10K": 10000.0,
            "0R": 0.0,
            "30mΩ": 0.03,
            "1MΩ": 1_000_000.0,
            "4k7": 4700.0,
            "5R1": 5.1,
            "0R5": 0.5,
            "100Ω": 100.0,
            "10kΩ 1%": 10000.0,
        }
        for text, expected in cases.items():
            self.assertAlmostEqual(parse_resistance_ohm(text), expected, places=9, msg=text)

    def test_parse_resistance_ohm_refuses_bare_numbers(self) -> None:
        for text in ("10", "10uF", "abc", "", None):
            self.assertIsNone(parse_resistance_ohm(text), msg=repr(text))


class TestSchematicCheckCli(unittest.TestCase):
    def test_cli_exit_codes(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["schematic-check", str(SAMPLES_DIR / "usb_hub_board")])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(buf.getvalue())["status"], "PASS")

        # Single .epcb2 target has no schematic -> UNMEASURED (2).
        pcb_file = next((SAMPLES_DIR / "usb_hub_board").rglob("*.epcb2"))
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = cli_main(["schematic-check", str(pcb_file)])
        self.assertEqual(rc2, 2)
        self.assertEqual(json.loads(buf2.getvalue())["status"], "UNMEASURED")


class TestPowerPinNet(unittest.TestCase):
    def test_s5_baseline_samples_no_findings(self) -> None:
        for board in NET_COMPARED:
            res = services.run_schematic_check(SAMPLES_DIR / board)
            self.assertEqual(
                [f for f in res["findings"] if f["code"] == "SCH_POWER_PIN_NET"],
                [],
                msg=board,
            )
        # usb_hub has zero Power-typed pins: S5 checks nothing there.
        res = services.run_schematic_check(SAMPLES_DIR / "usb_hub_board")
        self.assertEqual(res["stats"]["power_pins_checked"], 0)
        self.assertGreater(res["stats"]["power_pin_cannot_judge"], 0)

    def test_s5_power_pin_on_signal_net_warns(self) -> None:
        sch, pcb = _load("stm32f405_board")
        sch = copy.deepcopy(sch)
        power_pin = next(
            p
            for c in sch.components.values()
            for p in c.pins.values()
            if p.pin_type == "Power" and p.net_name
        )
        signal_net = next(
            n.name for n in sch.nets.values() if not n.is_power and not n.is_ground and not n.is_unnamed
        )
        power_pin.net_name = signal_net
        report = audit_schematic(sch, pcb, project_name="mutant")
        s5 = [f for f in report.findings if f.code == "SCH_POWER_PIN_NET"]
        self.assertEqual(len(s5), 1)
        self.assertEqual(s5[0].severity, "WARN")
        self.assertEqual(s5[0].net_name, signal_net)


if __name__ == "__main__":
    unittest.main()
