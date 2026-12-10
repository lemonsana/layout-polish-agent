"""Phase 2 tests: E13 LAYER fix + Stackup parsing (LAYER_PHYS / PREFERENCE).

Lin Hai board tests need the real `.epro2` project file. It lives outside
the repo (third-party CC-BY-NC-SA project, not vendored); locate it via the
`LINHAI_EPRO2` env var or the default evidence path, verify its SHA256, and
skip cleanly when it is absent.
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

from layout_polish.parser.eprj3_loader import (  # noqa: E402
    PcbModel,
    _PcbLoadState,
    _on_pcb_layer,
    load_eprj3_project,
    load_pcb_file,
)
from layout_polish.parser.epro2_unpacker import unpack_epro2_to_eprj3  # noqa: E402
from layout_polish.parser.stackup import build_stackup  # noqa: E402

LINHAI_EPRO2 = Path(
    os.environ.get(
        "LINHAI_EPRO2",
        str(Path.home() / "workspace/multilayer-cases/evidence"
            / "linhai-feikong-087c7b347c3244579c76167bc487ca72.epro2"),
    )
)
LINHAI_SHA256 = "04ef9897fad544d1985b743af4c13b0a61e46726d550cd17e0beaab36eba1bee"

SAMPLES = ("stm32f405_board", "usb_hub_board", "current_0_20ma_board")


def _linhai_available() -> bool:
    if not LINHAI_EPRO2.is_file():
        return False
    digest = hashlib.sha256(LINHAI_EPRO2.read_bytes()).hexdigest()
    return digest == LINHAI_SHA256


def _load_linhai_project(tmp_dir: Path):
    manifest = unpack_epro2_to_eprj3(LINHAI_EPRO2, tmp_dir, sanitize=True)
    return load_eprj3_project(manifest)


class TestE13LayerIdFallback(unittest.TestCase):
    def test_new_format_layer_record_without_layer_id(self) -> None:
        """E13: new-format LAYER records carry the layer number only in the record id."""
        model = PcbModel(pcb_path=Path("x.epcb2"), title="x")
        _on_pcb_layer(model, _PcbLoadState(), '["LAYER",15]', {"layerType": "SIGNAL", "layerName": "Inner1", "use": True})
        self.assertIn(15, model.layers)
        self.assertEqual(model.layers[15]["layerType"], "SIGNAL")
        self.assertEqual(model.layers[15]["layerName"], "Inner1")

    def test_old_format_data_layer_id_still_wins(self) -> None:
        """Old-format records keep using `data.layerId` (byte-identical behaviour)."""
        model = PcbModel(pcb_path=Path("x.epcb2"), title="x")
        _on_pcb_layer(model, _PcbLoadState(), '["LAYER",15]', {"layerId": 15, "layerType": "SIGNAL", "use": False})
        self.assertIn(15, model.layers)
        self.assertIs(model.layers[15]["use"], False)

    def test_old_format_sample_layers_intact(self) -> None:
        """Old-format samples: every LAYER record still loads, contents unchanged."""
        for name in SAMPLES:
            pcb = load_pcb_file(ROOT / "samples" / name / "pcb" / "PCB1.epcb2")
            self.assertEqual(sorted(pcb.layers), list(range(1, 60)) + [361], name)
            self.assertEqual(pcb.layers[1]["layerType"], "TOP")
            self.assertEqual(pcb.layers[2]["layerType"], "BOTTOM")
            self.assertEqual(pcb.layers[15]["layerType"], "SIGNAL")
            self.assertIs(pcb.layers[15]["use"], False)
            self.assertEqual(pcb.layers[361]["layerType"], "SUBSTRATE")
            self.assertEqual(pcb.active_copper_layers, [1, 2], name)


@unittest.skipUnless(_linhai_available(), "Lin Hai .epro2 evidence file not present")
class TestE13LinhaiLayers(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.project = _load_linhai_project(Path(cls._tmp.name))
        cls.by_title = {pcb.title: pcb for pcb in cls.project.pcbs}

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_all_five_pcbs_have_layers(self) -> None:
        """E13 regression: Lin Hai's 5 PCBs previously loaded with empty `pcb.layers`."""
        self.assertEqual(len(self.project.pcbs), 5)
        for pcb in self.project.pcbs:
            self.assertGreater(len(pcb.layers), 0, pcb.title)
            self.assertIn(1, pcb.layers)
            self.assertIn(2, pcb.layers)

    def test_main_board_inner_and_dielectric_layers(self) -> None:
        main = self.by_title["主控板V2.1-4层"]
        self.assertEqual(main.layers[15]["layerType"], "SIGNAL")
        self.assertEqual(main.layers[15]["layerName"], "Inner1")
        self.assertIs(main.layers[15]["use"], True)
        self.assertEqual(main.layers[16]["layerName"], "Inner2")
        self.assertIs(main.layers[16]["use"], True)
        for phys in (361, 362, 363, 364, 365):
            self.assertEqual(main.layers[phys]["layerType"], "SUBSTRATE", phys)


class TestStackupParsing(unittest.TestCase):
    def test_two_layer_samples(self) -> None:
        for name in SAMPLES:
            pcb = load_pcb_file(ROOT / "samples" / name / "pcb" / "PCB1.epcb2")
            stackup = pcb.stackup
            self.assertEqual(stackup.copper_layers, [1, 2], name)
            self.assertEqual(stackup.completeness, "complete", name)
            self.assertIsNone(stackup.template_code, name)
            self.assertEqual(stackup.template_status, "absent", name)
            self.assertIsNone(stackup.dielectric_constant, name)
            self.assertAlmostEqual(stackup.total_thickness_mil or 0.0, 62.206, delta=0.01, msg=name)
            core = next(layer for layer in stackup.layers if layer.phys_id == 361)
            self.assertEqual(core.kind, "dielectric")
            self.assertEqual(core.material, "FR4")

    def test_zindex_order_not_layer_id_order(self) -> None:
        """Physical order comes from zIndex, never from layerId numeric size."""
        phys = {
            16: {"material": "内层铜厚", "thickness": 0.598, "zIndex": 6,
                 "permittivity": 0, "lossTangent": 0, "isKeepIsland": True},
            1: {"material": "外层铜厚1oz", "thickness": 1.378, "zIndex": 4,
                "permittivity": 0, "lossTangent": 0, "isKeepIsland": True},
            361: {"material": "7628 RC49% 8.6mil", "thickness": 8.283, "zIndex": 5,
                  "permittivity": 0, "lossTangent": 0, "isKeepIsland": True},
            15: {"material": "内层铜厚", "thickness": 0.598, "zIndex": 8,
                 "permittivity": 0, "lossTangent": 0, "isKeepIsland": True},
            2: {"material": "外层铜厚1oz", "thickness": 1.378, "zIndex": 10,
                "permittivity": 0, "lossTangent": 0, "isKeepIsland": True},
        }
        layers = {lid: {"layerType": t} for lid, t in
                  ((1, "TOP"), (2, "BOTTOM"), (15, "SIGNAL"), (16, "SIGNAL"), (361, "SUBSTRATE"))}
        stackup = build_stackup(phys, {"preferenceConfig": "JLC04161H-7628"}, layers)
        self.assertEqual(stackup.copper_layers, [1, 16, 15, 2])
        self.assertEqual(stackup.template_code, "JLC04161H-7628")
        self.assertEqual(stackup.completeness, "complete")
        self.assertIsNone(stackup.dielectric_constant)

    def test_missing_stackup_is_unknown_not_guessed(self) -> None:
        stackup = build_stackup({}, None, {})
        self.assertEqual(stackup.completeness, "unknown")
        self.assertEqual(stackup.copper_layers, [])
        self.assertIsNone(stackup.total_thickness_mil)
        self.assertTrue(stackup.missing)
        self.assertIsNone(stackup.dielectric_constant)

    def test_missing_thickness_is_incomplete(self) -> None:
        phys = {
            1: {"material": "外层铜厚1oz", "thickness": 1.378, "zIndex": 4,
                "permittivity": 0, "lossTangent": 0, "isKeepIsland": True},
            2: {"material": "外层铜厚1oz", "thickness": 0, "zIndex": 10,
                "permittivity": 0, "lossTangent": 0, "isKeepIsland": True},
        }
        stackup = build_stackup(phys, None, {1: {"layerType": "TOP"}, 2: {"layerType": "BOTTOM"}})
        self.assertEqual(stackup.completeness, "incomplete")
        self.assertEqual(stackup.copper_layers, [1, 2])
        self.assertTrue(any("layer 2" in item for item in stackup.missing))

    def test_permittivity_is_never_read_as_dk(self) -> None:
        """E11: even a plausible-looking permittivity (FR4 core 4.5) is not a Dk."""
        phys = {
            1: {"material": None, "thickness": 1.379, "zIndex": 1000,
                "permittivity": None, "lossTangent": None, "isKeepIsland": True},
            361: {"material": "FR4", "thickness": 59.449, "zIndex": 1001,
                  "permittivity": 4.5, "lossTangent": 0, "isKeepIsland": True},
            2: {"material": None, "thickness": 1.378, "zIndex": 9000,
                "permittivity": None, "lossTangent": None, "isKeepIsland": True},
        }
        stackup = build_stackup(phys, None, {})
        self.assertIsNone(stackup.dielectric_constant)
        core = next(layer for layer in stackup.layers if layer.phys_id == 361)
        self.assertEqual(core.permittivity_raw, 4.5)


@unittest.skipUnless(_linhai_available(), "Lin Hai .epro2 evidence file not present")
class TestStackupLinhai(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.project = _load_linhai_project(Path(cls._tmp.name))
        cls.by_title = {pcb.title: pcb for pcb in cls.project.pcbs}

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_main_board_matches_jlc_template_code(self) -> None:
        main = self.by_title["主控板V2.1-4层"]
        stackup = main.stackup
        self.assertEqual(stackup.copper_layers, [1, 15, 16, 2])
        self.assertEqual(stackup.completeness, "complete")
        self.assertEqual(stackup.template_code, "JLC04161H-7628")
        self.assertEqual(stackup.template_status, "declared")
        self.assertAlmostEqual(stackup.total_thickness_mil or 0.0, 62.447, delta=0.01)
        by_id = {layer.phys_id: layer for layer in stackup.layers}
        self.assertEqual(by_id[361].material, "7628 RC49% 8.6mil")
        self.assertEqual(by_id[362].material, "1.1mm H/HOZ Copper")
        self.assertAlmostEqual(by_id[362].thickness_mil or 0.0, 41.929, delta=0.001)
        self.assertIsNone(stackup.dielectric_constant)

    def test_power_board_declares_four_layers(self) -> None:
        """V1 misclassification case: inner layers carry no traces/pours, still 4-layer."""
        power = self.by_title["电源板V2.0"]
        self.assertEqual(power.stackup.copper_layers, [1, 15, 16, 2])
        self.assertEqual(power.stackup.completeness, "complete")
        self.assertEqual(power.stackup.template_code, "JLC04161H-7628")

    def test_two_layer_boards(self) -> None:
        for title in ("顶盖板V2.0", "USB小板", "USB小板_1"):
            pcb = self.by_title[title]
            self.assertEqual(pcb.stackup.copper_layers, [1, 2], title)
            self.assertEqual(pcb.stackup.completeness, "complete", title)
            self.assertIsNone(pcb.stackup.template_code, title)
            self.assertEqual(pcb.stackup.template_status, "absent", title)


if __name__ == "__main__":
    unittest.main()
