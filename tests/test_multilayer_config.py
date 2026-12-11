"""Phase 4 tests: multilayer config separation + dispatch hook (item 2).

Ground truth:
- Defaults are today's hard-coded values (DESIGN-DISPATCH-BY-LAYER.md §12):
  role thresholds 0.20/0.80/0.50/0.80/0.05, support {2,4,6,8} capped at 8,
  stitch window 3.0 mm, return-risk on.
- The dispatch is keyed by the role table's *declared* copper-layer count
  (stackup), never by inferred layer count: the Lin Hai power board
  declares 4 copper layers while only 2 carry copper, and must route
  "multilayer" (§3.2 trap).
- Unknown stackup routes "unknown" and never defaults to the 2-layer route.

Lin Hai tests need the real `.epro2` (see test_stackup.py header); they
skip cleanly when the evidence file is absent.
"""

from __future__ import annotations

import hashlib
import json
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

from layout_polish.checkers.multilayer_config import (  # noqa: E402
    MultilayerConfig,
    MultilayerConfigError,
    dispatch_for_board,
    dispatch_note,
    load_multilayer_config,
    resolve_multilayer_context,
)
from layout_polish.parser.eprj3_loader import load_eprj3_project, load_pcb_file  # noqa: E402
from layout_polish.parser.epro2_unpacker import unpack_epro2_to_eprj3  # noqa: E402
from test_four_layer_benchmark import _build_four_layer_high_density_board  # noqa: E402
from test_stackup import _jlc_stackup  # noqa: E402

LINHAI_EPRO2 = Path(
    os.environ.get(
        "LINHAI_EPRO2",
        str(Path.home() / "workspace/multilayer-cases/evidence"
            / "linhai-feikong-087c7b347c3244579c76167bc487ca72.epro2"),
    )
)
LINHAI_SHA256 = "04ef9897fad544d1985b743af4c13b0a61e46726d550cd17e0beaab36eba1bee"


def _linhai_available() -> bool:
    if not LINHAI_EPRO2.is_file():
        return False
    return hashlib.sha256(LINHAI_EPRO2.read_bytes()).hexdigest() == LINHAI_SHA256


def _valid_dict(**overrides):
    data = MultilayerConfig.defaults().to_dict()
    data.pop("source", None)
    for key, value in overrides.items():
        data[key] = value
    return data


def _four_layer_board():
    """The synthetic 4-layer benchmark board with a declared JLC stackup.

    The benchmark builder carries no stackup records, so without this the
    role table's declared count is None and the board routes "unknown"
    (correct behaviour -- no declared basis, no multilayer claim).
    """
    pcb = _build_four_layer_high_density_board()
    pcb.stackup = _jlc_stackup([1, 15, 16, 2], "JLC04161H-7628")
    return pcb


class TestConfigDefaults(unittest.TestCase):
    def test_defaults_are_todays_hard_coded_values(self) -> None:
        cfg = MultilayerConfig.defaults()
        self.assertEqual(cfg.pour_significant_frac, 0.20)
        self.assertEqual(cfg.pour_dominant_share, 0.80)
        self.assertEqual(cfg.power_single_net_share, 0.50)
        self.assertEqual(cfg.connected_frac, 0.80)
        self.assertEqual(cfg.pour_present_frac, 0.05)
        self.assertEqual(cfg.supported_copper_layer_counts, frozenset({2, 4, 6, 8}))
        self.assertEqual(cfg.max_supported_copper_layers, 8)
        self.assertEqual(cfg.stitch_window_mm, 3.0)
        self.assertTrue(cfg.return_risk_enabled)
        self.assertEqual(cfg.source, "defaults")

    def test_to_dict_round_trips_through_from_dict(self) -> None:
        cfg = MultilayerConfig.defaults()
        back = MultilayerConfig.from_dict(cfg.to_dict(), source="defaults")
        self.assertEqual(back, cfg)

    def test_load_none_returns_defaults_with_explicit_status(self) -> None:
        cfg, status = load_multilayer_config(None)
        self.assertEqual(cfg, MultilayerConfig.defaults())
        self.assertEqual(status, "default-no-config-file")

    def test_load_config_object_returns_it_as_provided(self) -> None:
        cfg = MultilayerConfig(stitch_window_mm=2.5)
        back, status = load_multilayer_config(cfg)
        self.assertIs(back, cfg)
        self.assertEqual(status, "provided")


class TestConfigValidation(unittest.TestCase):
    def test_valid_custom_config_loads(self) -> None:
        data = _valid_dict()
        data["stitching"] = {"stitch_window_mm": 2.5}
        data["return_risk"] = {"enabled": False}
        cfg = MultilayerConfig.from_dict(data, source="<test>")
        self.assertEqual(cfg.stitch_window_mm, 2.5)
        self.assertFalse(cfg.return_risk_enabled)
        self.assertEqual(cfg.pour_significant_frac, 0.20)

    def test_unknown_top_level_key_raises(self) -> None:
        with self.assertRaises(MultilayerConfigError):
            MultilayerConfig.from_dict(_valid_dict(typo_key={}))

    def test_missing_key_raises(self) -> None:
        data = _valid_dict()
        del data["support"]
        with self.assertRaises(MultilayerConfigError):
            MultilayerConfig.from_dict(data)

    def test_wrong_version_raises(self) -> None:
        with self.assertRaises(MultilayerConfigError):
            MultilayerConfig.from_dict(_valid_dict(version=2))

    def test_wrong_type_raises(self) -> None:
        data = _valid_dict()
        data["role_thresholds"] = dict(data["role_thresholds"])
        data["role_thresholds"]["pour_significant_frac"] = "0.2"
        with self.assertRaises(MultilayerConfigError):
            MultilayerConfig.from_dict(data)

    def test_out_of_range_fraction_raises(self) -> None:
        data = _valid_dict()
        data["role_thresholds"] = dict(data["role_thresholds"])
        data["role_thresholds"]["pour_significant_frac"] = 1.5
        with self.assertRaises(MultilayerConfigError):
            MultilayerConfig.from_dict(data)

    def test_zero_stitch_window_raises(self) -> None:
        with self.assertRaises(MultilayerConfigError):
            MultilayerConfig.from_dict(_valid_dict(stitching={"stitch_window_mm": 0}))

    def test_non_bool_enabled_raises(self) -> None:
        with self.assertRaises(MultilayerConfigError):
            MultilayerConfig.from_dict(_valid_dict(return_risk={"enabled": "yes"}))

    def test_missing_file_raises_never_silent_fallback(self) -> None:
        with self.assertRaises(MultilayerConfigError):
            load_multilayer_config("/nonexistent/multilayer.json")

    def test_invalid_json_file_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.json"
            path.write_text("{not json", encoding="utf-8")
            with self.assertRaises(MultilayerConfigError):
                load_multilayer_config(path)

    def test_valid_file_loads_with_loaded_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ml.json"
            path.write_text(json.dumps(_valid_dict()), encoding="utf-8")
            cfg, status = load_multilayer_config(path)
            # Equal to the defaults in every field except `source` (the file path).
            self.assertEqual({**cfg.to_dict(), "source": "defaults"}, MultilayerConfig.defaults().to_dict())
            self.assertTrue(status.startswith("loaded:"))


class TestDispatch(unittest.TestCase):
    def test_two_layer_sample_routes_legacy_with_no_note(self) -> None:
        pcb = load_pcb_file(ROOT / "samples" / "stm32f405_board" / "pcb" / "PCB1.epcb2")
        dispatch = dispatch_for_board(pcb)
        self.assertEqual(dispatch.route, "legacy-2-layer")
        self.assertEqual(dispatch.declared_layer_count, 2)
        self.assertIsNone(dispatch_note(dispatch))

    def test_synthetic_four_layer_routes_multilayer(self) -> None:
        pcb = _four_layer_board()
        dispatch = dispatch_for_board(pcb)
        self.assertEqual(dispatch.route, "multilayer")
        self.assertEqual(dispatch.declared_layer_count, 4)
        note = dispatch_note(dispatch)
        self.assertIsNotNone(note)
        assert note is not None
        self.assertIn("4 copper layers", note)
        self.assertIn("default-no-config-file", note)

    def test_unknown_stackup_routes_unknown_never_legacy(self) -> None:
        from layout_polish.parser.eprj3_loader import PcbModel

        pcb = PcbModel(pcb_path=Path("nostack.epcb2"), title="NoStack")
        dispatch = dispatch_for_board(pcb)
        self.assertEqual(dispatch.route, "unknown")
        self.assertIsNone(dispatch.declared_layer_count)
        note = dispatch_note(dispatch)
        self.assertIsNotNone(note)
        assert note is not None
        self.assertIn("stackup unknown", note)

    def test_ten_layer_synthetic_routes_unsupported(self) -> None:
        from layout_polish.parser.eprj3_loader import PcbModel

        pcb = PcbModel(
            pcb_path=Path("synth10.epcb2"),
            title="Synth10",
            stackup=_jlc_stackup([1, 15, 16, 17, 18, 19, 20, 21, 22, 2], None),
            active_copper_layers=[1, 15, 16, 17, 18, 19, 20, 21, 22, 2],
        )
        dispatch = dispatch_for_board(pcb)
        self.assertEqual(dispatch.route, "unsupported")
        self.assertEqual(dispatch.declared_layer_count, 10)
        note = dispatch_note(dispatch)
        self.assertIsNotNone(note)
        assert note is not None
        self.assertIn("8-layer cap", note)

    def test_resolve_context_reuses_supplied_role_table(self) -> None:
        from layout_polish.checkers.layer_roles import identify_layer_roles

        pcb = _four_layer_board()
        table = identify_layer_roles(pcb)
        cfg, table2, dispatch = resolve_multilayer_context(pcb, role_table=table)
        self.assertIs(table2, table)
        self.assertEqual(dispatch.route, "multilayer")
        self.assertEqual(cfg, MultilayerConfig.defaults())

    def test_return_risk_disabled_config_still_routes_multilayer(self) -> None:
        pcb = _four_layer_board()
        cfg = MultilayerConfig(return_risk_enabled=False)
        dispatch = dispatch_for_board(pcb, config=cfg)
        self.assertEqual(dispatch.route, "multilayer")
        self.assertEqual(dispatch.config_status, "provided")


@unittest.skipUnless(_linhai_available(), "Lin Hai .epro2 evidence file not present")
class TestDispatchLinhai(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        manifest = unpack_epro2_to_eprj3(LINHAI_EPRO2, Path(cls._tmp.name), sanitize=True)
        cls.project = load_eprj3_project(manifest)
        cls.by_title = {pcb.title: pcb for pcb in cls.project.pcbs}

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_power_board_declared_four_layers_routes_multilayer(self) -> None:
        """§3.2 trap: the power board declares 4 copper layers while only
        2 carry copper (L15/L16 UNUSED_DECLARED). The dispatch must key on
        the declared count, not the used layers."""
        power = self.by_title["电源板V2.0"]
        dispatch = dispatch_for_board(power)
        self.assertEqual(dispatch.route, "multilayer")
        self.assertEqual(dispatch.declared_layer_count, 4)

    def test_main_board_routes_multilayer(self) -> None:
        main = self.by_title["主控板V2.1-4层"]
        dispatch = dispatch_for_board(main)
        self.assertEqual(dispatch.route, "multilayer")
        self.assertEqual(dispatch.declared_layer_count, 4)


if __name__ == "__main__":
    unittest.main()
