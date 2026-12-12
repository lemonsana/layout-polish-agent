"""BSD-board defects (follow-up to Task 2, same commit).

Defect 1 -- M5 misclassified buck-with-catch-diode as BOOST
(domain_semantics.py: any diode on SW forced BOOST and set vout_net to
the diode's other end). Correct rule: the diode's other end decides --
GND -> buck freewheeling diode (vout is the inductor's other end);
a power net -> boost rectifier (vout is the diode's other end).
Regression: BSD PCB1 U2/U3 + PCB1_1 U4 (MP1584EN bucks with SS34
freewheeling diodes) must be BUCK with vout = the inductor's other end
and the output capacitors found; Lin Hai power-board U1 (no diode)
stays BUCK.

Defect 3 -- radar-module pads 7200 mil off-origin (U7 on PCB1_1, U8
on PCB10). Root cause: the *library footprint* MS60-3015S80M4 carries
its pads ~7157 mil from its own origin (centerY 7156.7717 mil in the
source .epcb2 FOOTPRINT document). The component instances sit inside
the board and the loader applies the documented local->world transform
faithfully, so this is source data, not a loader bug: no loader fix,
no data rewrite. M3's U7 findings (187.86 mm TOO_FAR + UNROUTED ERROR)
are artifacts of that bad library data. These tests pin the loader
behaviour and record the artifact numbers; the recommended guard (M3
flagging implausible off-origin placement as a data-quality warning
instead of emitting TOO_FAR/UNROUTED) is recorded in PHASE4-REPORT.md
-- M3 changes are out of scope for this task.

BSD/Lin Hai tests need the real `.epro2` files (see test_stackup.py
header); they skip cleanly when the evidence files are absent.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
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

from layout_polish.agent.domain_semantics import _detect_power_modules  # noqa: E402
from layout_polish.parser.eprj3_loader import (  # noqa: E402
    ComponentItem,
    PadWorld,
    PcbModel,
    _rotate_local_to_world,
    load_eprj3_project,
)
from layout_polish.parser.epro2_unpacker import unpack_epro2_to_eprj3  # noqa: E402
from layout_polish.services import build_audit_report  # noqa: E402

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


def _evidence_available(path: Path, sha: str) -> bool:
    if not path.is_file():
        return False
    return hashlib.sha256(path.read_bytes()).hexdigest() == sha


def _pad(des: str, num: str, net: str, x: float = 0.0, y: float = 0.0) -> PadWorld:
    return PadWorld(
        component_id=des, designator=des, pad_id=f"{des}.{num}", pad_num=num,
        net_name=net, layer_id=1, x=x, y=y, width=40.0, height=40.0,
    )


def _buck_like_board(diode_other_net: str) -> tuple[PcbModel, dict[str, ComponentItem]]:
    """Minimal buck: U1 (MP1584EN) + L1 (SW -> +5V) + D1 (SW -> `diode_other_net`)."""
    u1 = ComponentItem(
        comp_id="U1", designator="U1", footprint_uuid="fp-u1", layer_id=1,
        x=100.0, y=100.0, angle=0.0, attrs={"Value": "MP1584EN"},
        pads=[
            _pad("U1", "1", "+12V", 90.0, 100.0),
            _pad("U1", "2", "GND", 100.0, 90.0),
            _pad("U1", "3", "$1N1", 110.0, 100.0),
            _pad("U1", "4", "$1N2", 100.0, 110.0),
        ],
    )
    l1 = ComponentItem(
        comp_id="L1", designator="L1", footprint_uuid="fp-l1", layer_id=1,
        x=200.0, y=100.0, angle=0.0, attrs={},
        pads=[_pad("L1", "1", "$1N1", 190.0, 100.0), _pad("L1", "2", "+5V", 210.0, 100.0)],
    )
    d1 = ComponentItem(
        comp_id="D1", designator="D1", footprint_uuid="fp-d1", layer_id=1,
        x=150.0, y=50.0, angle=0.0, attrs={},
        pads=[
            _pad("D1", "1", "$1N1", 145.0, 50.0),
            _pad("D1", "2", diode_other_net, 155.0, 50.0),
        ],
    )
    pcb = PcbModel(pcb_path=Path("synth.epcb2"), title="Synth")
    comp_by_des = {"U1": u1, "L1": l1, "D1": d1}
    return pcb, comp_by_des


class TestCatchDiodeRuleSynthetic(unittest.TestCase):
    def test_diode_to_gnd_is_buck_freewheeling(self) -> None:
        pcb, comps = _buck_like_board("GND")
        mods = _detect_power_modules(pcb, None, comps)
        self.assertEqual(len(mods), 1)
        mod = mods[0]
        self.assertEqual(mod.topology, "BUCK")
        self.assertEqual(mod.vout_net, "+5V")
        self.assertEqual(mod.catch_diode, "D1")
        self.assertEqual(mod.inductor, "L1")

    def test_diode_to_power_net_is_boost_rectifier(self) -> None:
        pcb, comps = _buck_like_board("+12V")
        mods = _detect_power_modules(pcb, None, comps)
        self.assertEqual(len(mods), 1)
        mod = mods[0]
        self.assertEqual(mod.topology, "BOOST")
        self.assertEqual(mod.vout_net, "+12V")
        self.assertEqual(mod.catch_diode, "D1")

    def test_diode_to_unclassified_net_decides_nothing(self) -> None:
        """An anonymous-net diode is neither a proven freewheeling diode
        nor a proven rectifier: the module stays BUCK (inductor feeds
        SW from the output side, not from VIN) and the diode is not
        recorded as a catch diode -- the ambiguity is not guessed."""
        pcb, comps = _buck_like_board("$1N9")
        mods = _detect_power_modules(pcb, None, comps)
        self.assertEqual(len(mods), 1)
        mod = mods[0]
        self.assertEqual(mod.topology, "BUCK")
        self.assertEqual(mod.vout_net, "+5V")
        self.assertIsNone(mod.catch_diode)


def _footprint_local_pads(epcb2_path: Path, uuid: str) -> dict[str, tuple[float, float]]:
    """Read a FOOTPRINT document's PAD local coords from the raw file."""
    data = epcb2_path.read_text(encoding="utf-8")
    heads = [m for m in re.finditer(r'\{"type":"DOCHEAD","ticket":\d+\}\|\|', data)]
    for i, head in enumerate(heads):
        m = re.search(
            r'"docType":"([A-Z_]+)","client":"[^"]*","uuid":"([0-9a-f]+)"',
            data[head.end():head.end() + 300],
        )
        if not m or m.group(2) != uuid:
            continue
        start = head.end()
        end = heads[i + 1].start() if i + 1 < len(heads) else len(data)
        body = data[start:end]
        pads: dict[str, tuple[float, float]] = {}
        for pm in re.finditer(r'\{"type":"PAD","ticket":\d+,"id":"([^"]+)"[^}]*\}\|\|(\{.*?\})\|\n', body):
            payload = json.loads(pm.group(2))
            pads[str(payload.get("num"))] = (
                float(payload.get("centerX")), float(payload.get("centerY")),
            )
        return pads
    raise AssertionError(f"FOOTPRINT doc {uuid} not found in {epcb2_path}")


@unittest.skipUnless(_evidence_available(BSD_EPRO2, BSD_SHA256), "BSD .epro2 evidence file not present")
class TestDefect1BSD(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        manifest = unpack_epro2_to_eprj3(BSD_EPRO2, Path(cls._tmp.name), sanitize=True)
        cls._manifest = manifest
        cls._rep = build_audit_report(manifest)
        cls.by_title = {b["pcb_title"]: b for b in cls._rep["boards"]}

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def _modules(self, title: str) -> dict[str, dict]:
        return {m["designator"]: m for m in self.by_title[title]["M5_ground_system"]["power_modules"]}

    def test_pcb1_both_bucks_are_buck_not_boost(self) -> None:
        mods = self._modules("PCB1")
        for des, vout, out_caps in (("U2", "+5V", ["C11"]), ("U3", "3.3V", ["C14"])):
            mod = mods[des]
            self.assertEqual(mod["topology"], "BUCK", des)
            self.assertEqual(mod["vout_net"], vout, des)
            self.assertEqual(mod["output_caps"], out_caps, des)
            self.assertIsNotNone(mod["catch_diode"], des)

    def test_pcb1_1_buck_u4_is_buck_with_output_caps(self) -> None:
        u4 = self._modules("PCB1_1")["U4"]
        self.assertEqual(u4["model"], "MP1584EN-LF-Z-JSM")
        self.assertEqual(u4["topology"], "BUCK")
        self.assertEqual(u4["vin_net"], "$1N227")
        self.assertEqual(u4["sw_net"], "$1N206")
        self.assertEqual(u4["vout_net"], "+5V")
        self.assertEqual(u4["input_caps"], ["C6", "C5"])
        self.assertEqual(u4["output_caps"], ["C11"])
        self.assertEqual(u4["inductor"], "L1")
        self.assertEqual(u4["catch_diode"], "D2")

    def test_pcb1_1_ldo_u3_unchanged(self) -> None:
        u3 = self._modules("PCB1_1")["U3"]
        self.assertEqual(u3["module_type"], "LDO")
        self.assertEqual(u3["topology"], "LINEAR")
        self.assertEqual(u3["output_caps"], ["C8"])


@unittest.skipUnless(_evidence_available(LINHAI_EPRO2, LINHAI_SHA256), "Lin Hai .epro2 evidence file not present")
class TestDefect1Linhai(unittest.TestCase):
    def test_power_board_u1_stays_buck_with_output_caps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest = unpack_epro2_to_eprj3(LINHAI_EPRO2, Path(tmp), sanitize=True)
            rep = build_audit_report(manifest)
        by_title = {b["pcb_title"]: b for b in rep["boards"]}
        mods = {m["designator"]: m for m in by_title["电源板V2.0"]["M5_ground_system"]["power_modules"]}
        u1 = mods["U1"]
        self.assertEqual(u1["topology"], "BUCK")
        self.assertEqual(u1["vout_net"], "F5V")
        self.assertEqual(u1["output_caps"], ["C3", "C4"])
        self.assertIsNone(u1["catch_diode"])


@unittest.skipUnless(_evidence_available(BSD_EPRO2, BSD_SHA256), "BSD .epro2 evidence file not present")
class TestDefect3RadarPads(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls._manifest = unpack_epro2_to_eprj3(BSD_EPRO2, Path(cls._tmp.name), sanitize=True)
        cls.project = load_eprj3_project(cls._manifest)
        cls.by_title = {p.title: p for p in cls.project.pcbs}
        cls._rep = build_audit_report(cls._manifest)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_library_footprint_pads_are_7157mil_off_origin_in_source(self) -> None:
        """The offset is in the source file: both radar footprints carry
        their 5 pads at centerY 7156.7717 mil in their FOOTPRINT document
        (title MS60-3015S80M4, source ...|雷达产品)."""
        proj_dir = Path(self._manifest).parent
        pcb11 = proj_dir / "pcb" / "PCB1_1.epcb2"
        pcb10 = proj_dir / "pcb" / "PCB10.epcb2"
        for path, uuid in (
            (pcb11, "5da8f05c7c550afe"),
            (pcb10, "5aa3eb2ca9179af0"),
        ):
            pads = _footprint_local_pads(path, uuid)
            self.assertEqual(sorted(pads), ["1", "2", "3", "4", "5"])
            for num, (lx, ly) in pads.items():
                self.assertAlmostEqual(ly, 7156.7717, delta=0.001, msg=(uuid, num))
            self.assertAlmostEqual(pads["1"][0], 472.7953, delta=0.001)
            self.assertAlmostEqual(pads["5"][0], 787.7561, delta=0.001)

    def test_loader_applies_documented_transform_faithfully(self) -> None:
        """U7's world pads are exactly the documented local->world
        transform (bottom-layer mirror, rotate 270, translate) of the
        library's local coords -- the loader introduces no offset."""
        pcb = self.by_title["PCB1_1"]
        u7 = next(c for c in pcb.components.values() if c.designator == "U7")
        self.assertEqual((u7.x, u7.y), (1325.0, 985.0))
        self.assertEqual(u7.angle, 270.0)
        self.assertEqual(u7.layer_id, 2)
        local = _footprint_local_pads(
            Path(self._manifest).parent / "pcb" / "PCB1_1.epcb2", u7.footprint_uuid
        )
        for pad in u7.pads:
            lx, ly = local[pad.pad_num]
            wx, wy = _rotate_local_to_world(u7.x, u7.y, u7.angle, lx, ly, True)
            self.assertAlmostEqual(pad.x, wx, delta=0.01, msg=pad.pad_num)
            self.assertAlmostEqual(pad.y, wy, delta=0.01, msg=pad.pad_num)

    def test_u7_pads_far_from_component_u4_pads_close(self) -> None:
        """Same board, same loader: U7's pads sit ~7172 mil from its
        component origin while a correctly placed component's pads sit
        within ~106 mil of its origin."""
        pcb = self.by_title["PCB1_1"]
        by_des = {c.designator: c for c in pcb.components.values()}
        u7 = by_des["U7"]
        for pad in u7.pads:
            dist = math.hypot(pad.x - u7.x, pad.y - u7.y)
            self.assertGreater(dist, 7000.0, pad.pad_num)
        u4 = by_des["U4"]
        for pad in u4.pads:
            dist = math.hypot(pad.x - u4.x, pad.y - u4.y)
            self.assertLess(dist, 200.0, pad.pad_num)

    def test_u8_on_pcb10_same_pattern(self) -> None:
        pcb = self.by_title["PCB10"]
        by_des = {c.designator: c for c in pcb.components.values()}
        u8 = by_des["U8"]
        for pad in u8.pads:
            dist = math.hypot(pad.x - u8.x, pad.y - u8.y)
            self.assertGreater(dist, 7000.0, pad.pad_num)

    def test_m3_u7_findings_are_the_recorded_artifacts(self) -> None:
        """M3's U7 findings (TOO_FAR 187.86 mm + UNROUTED ERROR) are the
        artifact of the bad library data, recorded here so a future
        data-quality guard can be checked against them."""
        by_title = {b["pcb_title"]: b for b in self._rep["boards"]}
        m3 = by_title["PCB1_1"]["M3_decoupling_audit"]
        u7_samples = [s for s in m3["samples"] if s.get("ic") == "U7"]
        self.assertEqual(
            sorted((s["issue"], s["severity"]) for s in u7_samples),
            [("TOO_FAR", "WARN"), ("UNROUTED", "ERROR")],
        )
        for s in u7_samples:
            self.assertAlmostEqual(s["distance_mm"], 187.86, delta=0.01)
            self.assertAlmostEqual(s["x_mil"], 8481.77, delta=0.01)


if __name__ == "__main__":
    unittest.main()
