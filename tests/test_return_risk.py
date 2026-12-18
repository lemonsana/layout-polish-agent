"""Phase 4 tests: M5 return-risk A/B/C upgrade (item 1).

Verdict convention (TEST-DCDC-BSD.md §5.6): A/B/C qualifies the
*assertion being made*; A does NOT mean "good" -- A is deterministic
(complete OR broken, the reason states which), B is potential risk,
C is cannot judge. B/C are never labelled violations and never output
"电气安全".

Ground truth (BSD board, TEST-DCDC-BSD.md §5.5/§5.6, re-audited after
the defect-1 fix):
- PCB1_1 LDO U3: overall A -- output half deterministically broken
  (2.04 mm GND gap), input half B (far cap vias).
- PCB1_1 buck U4: overall B -- input B, output B (the output half is
  now audited: inductor over a split plane 66.7%, return distance
  19.1 mm). Before the defect-1 fix the output half was C "for the
  wrong reason" (vout_net misjudged as GND, output_caps empty).
- Post-fix PCB1_1 M5 issues: 11 WARNs, 0 ERRORs -- the 6 from the BSD
  report plus LONG_GND_RETURN_LOOP U4 (19.1 mm), which only becomes
  visible once the output half is audited at all, plus 3 from the
  per-capacitor FAR_CAP_GND_VIA split, plus 1 REFERENCE_UNRESOLVED
  (D class, L2 slot crossing; 6f76dd4/ADR-018).

BSD/Lin Hai tests need the real `.epro2` files (see test_stackup.py
header); they skip cleanly when the evidence files are absent.
"""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

from layout_polish.checkers.layer_roles import LayerRoleEntry, LayerRoleTable  # noqa: E402
from layout_polish.checkers.multilayer_config import MultilayerConfig  # noqa: E402
from layout_polish.checkers.power_plane_models import GroundIssue, PowerModuleReport  # noqa: E402
from layout_polish.checkers.return_risk import (  # noqa: E402
    assess_module_return_risk,
    attach_return_risks,
)
from layout_polish.parser.eprj3_loader import load_eprj3_project, load_pcb_file  # noqa: E402
from layout_polish.parser.epro2_unpacker import unpack_epro2_to_eprj3  # noqa: E402
from layout_polish.services import build_audit_report  # noqa: E402
from test_four_layer_benchmark import _build_four_layer_high_density_board  # noqa: E402
from test_stackup import _jlc_stackup  # noqa: E402

BSD_EPRO2 = Path(
    os.environ.get(
        "BSD_EPRO2",
        str(Path.home() / "workspace/multilayer-cases/evidence/bsd-test/bsd-board.epro2"),
    )
)
BSD_SHA256 = "f0533cf80e0f9f3e4ca5fc00f43dad6f7fb2a9a8f16f9688ed5ec56e556ab16f"
LINHAI_EPRO2 = Path(
    os.environ.get(
        "LINHAI_EPRO2",
        str(Path.home() / "workspace/multilayer-cases/evidence"
            / "linhai-feikong-087c7b347c3244579c76167bc487ca72.epro2"),
    )
)
LINHAI_SHA256 = "04ef9897fad544d1985b743af4c13b0a61e46726d550cd17e0beaab36eba1bee"
SAMPLES = ("stm32f405_board", "usb_hub_board", "current_0_20ma_board")


def _evidence_available(path: Path, sha: str) -> bool:
    if not path.is_file():
        return False
    return hashlib.sha256(path.read_bytes()).hexdigest() == sha


def _issue(code: str, title: str, designator: str = "", severity: str = "WARN") -> GroundIssue:
    return GroundIssue(
        code=code, severity=severity, category="POWER_PLANE",
        title=title, detail=title, recommendation="", designator=designator,
    )


def _table(ref_role: str = "GROUND_PLANE", ref_layer: int | None = 15) -> LayerRoleTable:
    layers = {
        1: LayerRoleEntry(1, "MIXED_SIGNAL_POUR", "derived"),
        15: LayerRoleEntry(15, ref_role, "derived"),
        16: LayerRoleEntry(16, "SPLIT_POWER", "derived"),
        2: LayerRoleEntry(2, "MIXED_SIGNAL_POUR", "derived"),
    }
    refmap: dict[int, list[dict]] = {}
    if ref_layer is not None:
        refmap[1] = [{"layer_id": ref_layer, "dielectric_mil": 8.283}]
        refmap[2] = [{"layer_id": 16, "dielectric_mil": 8.283}]
    return LayerRoleTable(
        board_title="Synth4", stackup_status="complete",
        declared_copper_layers=[1, 15, 16, 2], layers=layers, reference_map=refmap,
    )


def _report(**overrides) -> PowerModuleReport:
    base = dict(
        designator="U1", model="MP1584EN", module_type="DCDC", topology="BUCK",
        layer_id=1, ref_layer_id=15, bbox_mil=[0.0, 0.0, 100.0, 100.0],
        inductor="L1", catch_diode="D1", sw_net="SW", vin_net="+12V",
        vout_net="+5V", gnd_net="GND", input_caps=["C1"], output_caps=["C2"],
        ic_gnd_coverage_pct=100.0, inductor_gnd_coverage_pct=100.0,
        thermal_pad_gnd_coverage_pct=None, ic_gnd_via_mm=1.0,
        ic_gnd_vias_nearby=2, cap_gnd_via_max_mm=1.5,
        input_to_ic_gnd_mm=2.0, ic_to_output_gnd_mm=3.0,
        return_path_continuous=True, ref_layer_intruding_nets=[],
        status="OK", issues=[],
    )
    base.update(overrides)
    return PowerModuleReport(**base)


class TestReturnRiskSynthetic(unittest.TestCase):
    def test_intact_gnd_both_halves_complete_is_A(self) -> None:
        a = assess_module_return_risk(_report(), _table())
        self.assertEqual(a.verdict, "A")
        self.assertEqual(a.input_half.verdict, "A")
        self.assertEqual(a.input_half.conclusion, "complete")
        self.assertEqual(a.output_half.verdict, "A")
        self.assertEqual(a.output_half.conclusion, "complete")
        self.assertIn("return loop complete", a.reason)
        self.assertNotIn("电气安全", a.reason)
        self.assertNotIn("违反", a.reason)

    def test_broken_output_half_is_A_broken(self) -> None:
        issue = _issue("RETURN_PATH_SPLIT", "U1 芯片地→输出电容地回流路径被分割（缺地 2.04mm）", "U1", "WARN")
        a = assess_module_return_risk(_report(issues=[issue], return_path_continuous=False), _table())
        self.assertEqual(a.verdict, "A")
        self.assertEqual(a.output_half.verdict, "A")
        self.assertEqual(a.output_half.conclusion, "broken")
        self.assertIn("broken", a.reason)

    def test_no_output_caps_is_C_for_the_right_reason(self) -> None:
        a = assess_module_return_risk(_report(output_caps=[], ic_to_output_gnd_mm=None), _table())
        self.assertEqual(a.verdict, "C")
        self.assertEqual(a.output_half.verdict, "C")
        self.assertEqual(a.output_half.conclusion, "unknown")
        self.assertIn("never audited", a.output_half.reason)

    def test_far_cap_via_is_B_not_a_violation(self) -> None:
        issue = _issue("FAR_CAP_GND_VIA", "U1 电源滤波电容地过孔偏远（最远 C1 6.90mm）", "C1")
        a = assess_module_return_risk(_report(issues=[issue]), _table())
        self.assertEqual(a.verdict, "B")
        self.assertEqual(a.input_half.verdict, "B")
        self.assertEqual(a.input_half.conclusion, "risk")
        self.assertIn("not a violation", a.input_half.reason)
        self.assertNotIn("电气安全", a.input_half.reason)

    def test_mixed_ref_plane_is_B_despite_complete_halves(self) -> None:
        """Strict-A rule: both halves complete on a mixed pour is B, not A
        (Lin Hai power-board U2 analogue: 100% coverage, 0.93 mm via, but
        the reference is MIXED_SIGNAL_POUR)."""
        a = assess_module_return_risk(_report(), _table(ref_role="MIXED_SIGNAL_POUR"))
        self.assertEqual(a.verdict, "B")
        self.assertEqual(a.input_half.conclusion, "complete")
        self.assertEqual(a.output_half.conclusion, "complete")
        self.assertIn("MIXED_SIGNAL_POUR", a.reason)

    def test_b_half_plus_good_plane_is_B_not_A(self) -> None:
        """Regression: the A-complete branch must require both halves
        A-complete, not just good shared factors (BSD U4 post-fix has
        both halves B on a continuous GND plane and is overall B)."""
        issue = _issue("FAR_CAP_GND_VIA", "U1 电源滤波电容地过孔偏远（最远 C1 6.90mm）", "C1")
        a = assess_module_return_risk(_report(issues=[issue]), _table())
        self.assertEqual(a.verdict, "B")

    def test_unknown_ref_role_is_C(self) -> None:
        a = assess_module_return_risk(_report(), _table(ref_role="UNKNOWN"))
        self.assertEqual(a.verdict, "C")
        self.assertIn("UNKNOWN", a.reason)

    def test_no_reference_layer_is_C(self) -> None:
        a = assess_module_return_risk(_report(ref_layer_id=None), _table(ref_layer=None))
        self.assertEqual(a.verdict, "C")

    def test_return_path_broken_counts_for_both_halves(self) -> None:
        issue = _issue(
            "RETURN_PATH_BROKEN", "U1 输入/输出电容与芯片地网络不一致", "U1", "ERROR",
        )
        a = assess_module_return_risk(_report(issues=[issue]), _table())
        self.assertEqual(a.verdict, "A")
        self.assertEqual(a.input_half.conclusion, "broken")
        self.assertEqual(a.output_half.conclusion, "broken")

    def test_inductor_split_makes_output_B(self) -> None:
        issue = _issue("INDUCTOR_REF_PLANE_SPLIT", "功率电感 L1 下方地平面被割裂（66.7%）", "L1")
        a = assess_module_return_risk(
            _report(issues=[issue], inductor_gnd_coverage_pct=66.7), _table()
        )
        self.assertEqual(a.verdict, "B")
        self.assertEqual(a.output_half.verdict, "B")
        self.assertIn("split reference plane", a.output_half.reason)

    def test_long_loop_makes_output_B(self) -> None:
        issue = _issue(
            "LONG_GND_RETURN_LOOP", "U1 芯片地→输出电容回流距离偏长（19.1mm）", "U1",
        )
        a = assess_module_return_risk(_report(issues=[issue]), _table())
        self.assertEqual(a.output_half.verdict, "B")
        self.assertEqual(a.verdict, "B")

    def test_no_electrical_safety_wording_anywhere(self) -> None:
        for report in (
            _report(),
            _report(output_caps=[]),
            _report(issues=[_issue("FAR_CAP_GND_VIA", "x", "C1")]),
        ):
            payload = assess_module_return_risk(report, _table()).to_dict()
            self.assertNotIn("电气安全", repr(payload))


class TestAttachWiring(unittest.TestCase):
    def _four_layer_board(self):
        pcb = _build_four_layer_high_density_board()
        pcb.stackup = _jlc_stackup([1, 15, 16, 2], "JLC04161H-7628")
        return pcb

    def test_attach_only_on_multilayer_route(self) -> None:
        pcb4 = self._four_layer_board()
        reports = [_report()]
        attach_return_risks(reports, pcb4)
        self.assertIsNotNone(reports[0].return_risk)
        assert reports[0].return_risk is not None
        self.assertEqual(reports[0].return_risk["verdict"], "A")

    def test_attach_leaves_two_layer_reports_untouched(self) -> None:
        pcb2 = load_pcb_file(ROOT / "samples" / "stm32f405_board" / "pcb" / "PCB1.epcb2")
        reports = [_report()]
        attach_return_risks(reports, pcb2)
        self.assertIsNone(reports[0].return_risk)

    def test_attach_disabled_by_config(self) -> None:
        pcb4 = self._four_layer_board()
        reports = [_report()]
        attach_return_risks(reports, pcb4, config=MultilayerConfig(return_risk_enabled=False))
        self.assertIsNone(reports[0].return_risk)

    def test_two_layer_samples_have_no_return_risk_key(self) -> None:
        """Zero-difference gate: 2-layer audits emit no return_risk at all."""
        for name in SAMPLES:
            rep = build_audit_report(ROOT / "samples" / name)
            for board in rep["boards"]:
                for mod in board["M5_ground_system"]["power_modules"]:
                    self.assertNotIn("return_risk", mod, (name, mod.get("designator")))
                self.assertEqual(board["M5_ground_system"]["notices"], [])


@unittest.skipUnless(_evidence_available(BSD_EPRO2, BSD_SHA256), "BSD .epro2 evidence file not present")
class TestReturnRiskBSD(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        manifest = unpack_epro2_to_eprj3(BSD_EPRO2, Path(cls._tmp.name), sanitize=True)
        cls._rep = build_audit_report(manifest)
        cls.by_title = {b["pcb_title"]: b for b in cls._rep["boards"]}

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def _modules(self, title: str) -> dict[str, dict]:
        return {m["designator"]: m for m in self.by_title[title]["M5_ground_system"]["power_modules"]}

    def test_ldo_u3_is_A_return_genuinely_broken(self) -> None:
        u3 = self._modules("PCB1_1")["U3"]
        rr = u3["return_risk"]
        self.assertEqual(rr["verdict"], "A")
        self.assertEqual(rr["output_half"]["verdict"], "A")
        self.assertEqual(rr["output_half"]["conclusion"], "broken")
        self.assertIn("2.04mm", rr["output_half"]["reason"])
        self.assertEqual(rr["input_half"]["verdict"], "B")

    def test_buck_u4_is_B_both_halves_no_longer_C(self) -> None:
        """Post-fix: the output half is audited (B: split plane 66.7%,
        return distance 19.1 mm) instead of C-for-the-wrong-reason."""
        u4 = self._modules("PCB1_1")["U4"]
        self.assertEqual(u4["topology"], "BUCK")
        self.assertEqual(u4["vout_net"], "+5V")
        self.assertEqual(u4["output_caps"], ["C11"])
        rr = u4["return_risk"]
        self.assertEqual(rr["verdict"], "B")
        self.assertEqual(rr["input_half"]["verdict"], "B")
        self.assertEqual(rr["output_half"]["verdict"], "B")
        self.assertIn("split reference plane", rr["output_half"]["reason"])

    def test_pcb1_1_m5_issue_count_post_fix(self) -> None:
        """12 WARNs, 0 ERRORs: the 6 from the BSD report plus
        LONG_GND_RETURN_LOOP U4, plus 3 from Batch E P2-2 splitting the
        aggregate FAR_CAP_GND_VIA into one issue per far capacitor
        (5 caps instead of 2 module aggregates), plus 1
        REFERENCE_UNRESOLVED from 6f76dd4/ADR-018 (L2 slot crossing:
        adjacent L16 is UNUSED_DECLARED, so the crossing is honestly
        unjudged, D class -- the U3/U4 modules still resolve to L15)."""
        m5 = self.by_title["PCB1_1"]["M5_ground_system"]
        self.assertEqual(m5["error_count"], 0)
        codes = [i["code"] for i in m5["issues"]]
        self.assertEqual(len(codes), 12)  # 11 +1 GROUND_ISOLATION_INTENT_UNKNOWN D (M345 keepout isolation intent unjudged); 10 +1 REFERENCE_UNRESOLVED D (6f76dd4/ADR-018)
        iso = [i for i in m5["issues"] if i["code"] == "GROUND_ISOLATION_INTENT_UNKNOWN"]
        self.assertEqual(len(iso), 1)
        self.assertEqual(iso[0]["alert_class"], "D")
        self.assertTrue(all(i["severity"] == "WARN" for i in m5["issues"]))
        unres = [i for i in m5["issues"] if i["code"] == "REFERENCE_UNRESOLVED"]
        self.assertEqual(len(unres), 1)
        self.assertEqual(unres[0]["alert_class"], "D")
        self.assertIn("L2 未判定跨缝", unres[0]["detail"])
        self.assertIn("L16=UNUSED_DECLARED", unres[0]["detail"])
        far = [i for i in m5["issues"] if i["code"] == "FAR_CAP_GND_VIA"]
        self.assertEqual(len(far), 5)
        self.assertTrue(all(len(i.get("related_caps") or []) == 1 for i in far))
        self.assertIn("LONG_GND_RETURN_LOOP", codes)
        self.assertEqual(
            [i for i in m5["issues"] if i["code"] == "LONG_GND_RETURN_LOOP"][0]["designator"], "U4",
        )


@unittest.skipUnless(_evidence_available(LINHAI_EPRO2, LINHAI_SHA256), "Lin Hai .epro2 evidence file not present")
class TestReturnRiskLinhai(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        manifest = unpack_epro2_to_eprj3(LINHAI_EPRO2, Path(cls._tmp.name), sanitize=True)
        cls._rep = build_audit_report(manifest)
        cls.by_title = {b["pcb_title"]: b for b in cls._rep["boards"]}

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def _modules(self, title: str) -> dict[str, dict]:
        return {m["designator"]: m for m in self.by_title[title]["M5_ground_system"]["power_modules"]}

    def test_main_board_u3_ldo_is_B(self) -> None:
        u3 = self._modules("主控板V2.1-4层")["U3"]
        self.assertEqual(u3["return_risk"]["verdict"], "B")

    def test_power_board_u1_dcdc_is_C_reference_unresolved(self) -> None:
        """6f76dd4/ADR-018: coverage is measured only against an
        adjacent own-net solid pour; adjacent L15 is UNUSED_DECLARED,
        so no reference can be established -- verdict C (cannot judge),
        coverage null, status WARN. The old B rested on a non-adjacent
        reference measurement."""
        u1 = self._modules("电源板V2.0")["U1"]
        self.assertEqual(u1["module_type"], "DCDC")
        self.assertEqual(u1["status"], "WARN")
        self.assertIsNone(u1["ic_gnd_coverage_pct"])
        self.assertEqual(u1["return_risk"]["verdict"], "C")
        self.assertIn("no reference layer could be established",
                      u1["return_risk"]["reason"])

    def test_power_board_u2_dcdc_is_C_reference_unresolved_not_ok(self) -> None:
        """U2's legacy M5 status was OK (100% coverage, 0.93 mm via
        against a non-adjacent reference) with verdict B for the mixed
        pour. Since 6f76dd4/ADR-018 the adjacent L15 is
        UNUSED_DECLARED, so nothing is measured: status WARN, coverage
        null, verdict C (cannot judge) -- never OK/B on an unmeasured
        reference."""
        u2 = self._modules("电源板V2.0")["U2"]
        self.assertEqual(u2["module_type"], "DCDC")
        self.assertEqual(u2["status"], "WARN")
        self.assertIsNone(u2["ic_gnd_coverage_pct"])
        self.assertEqual(u2["return_risk"]["verdict"], "C")
        self.assertIn("no reference layer could be established",
                      u2["return_risk"]["reason"])


if __name__ == "__main__":
    unittest.main()
