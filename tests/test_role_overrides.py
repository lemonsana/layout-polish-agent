"""Human role annotation + machine check (limitations chunk 1, item 1).

Ground truth:
- Synthetic 4-layer benchmark (textbook stackup): machine roles
  {1: SIGNAL, 15: GROUND_PLANE, 16: POWER_PLANE, 2: SIGNAL} -- L16 is
  POWER_PLANE because +3V3 holds 73% of the layer's pour area, above the
  50% machine-check default (`POWER_SINGLE_NET_SHARE`).
- Lin Hai main board (evidence-gated): L15 MIXED_GND_ROUTING.
- Lin Hai power board (evidence-gated): L15/L16 UNUSED_DECLARED.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.checkers.layer_roles import (  # noqa: E402
    POWER_SINGLE_NET_SHARE,
    identify_layer_roles,
)
from layout_polish.checkers.role_overrides import (  # noqa: E402
    LAYER_ROLES,
    RoleOverrideError,
    load_role_overrides,
)
from layout_polish.parser.eprj3_loader import load_pcb_file  # noqa: E402
from layout_polish.parser.stackup import Stackup  # noqa: E402
from tests.test_four_layer_benchmark import (  # noqa: E402
    _build_four_layer_high_density_board,
)
from tests.test_layer_roles import _linhai_available  # noqa: E402

SAMPLES = ("stm32f405_board", "usb_hub_board", "current_0_20ma_board")
# to_dict() key set of the Phase 2/3 baseline (no-annotation) table.
BASELINE_TABLE_KEYS = {
    "board_title", "stackup_status", "declared_copper_layers",
    "declared_layer_count", "layers", "net_roles", "reference_map", "notes",
}


def _declared_4l_board():
    """Synthetic benchmark board with a declared 4-layer stackup attached."""
    pcb = _build_four_layer_high_density_board()
    pcb.stackup = Stackup(copper_layers=[1, 15, 16, 2], completeness="complete")
    return pcb


def _write_override_file(directory: Path, payload: object, name: str = "roles.json") -> Path:
    path = directory / name
    if isinstance(payload, str):
        path.write_text(payload, encoding="utf-8")
    else:
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


class TestRoleOverrideLoading(unittest.TestCase):
    def test_valid_annotation_accepted(self) -> None:
        pcb = _declared_4l_board()
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_override_file(
                Path(tmp),
                {"version": 1, "overrides": {"16": {
                    "role": "POWER_PLANE", "asserted_by": "designer",
                    "asserted_at": "2026-12-10", "note": "dedicated +3V3 plane",
                }}},
            )
            overrides = load_role_overrides(path, pcb.stackup)
        self.assertEqual(len(overrides), 1)
        self.assertTrue(overrides.stackup_validated)
        entry = overrides.get(16)
        assert entry is not None
        self.assertEqual(entry.role, "POWER_PLANE")
        self.assertEqual(entry.asserted_by, "designer")
        self.assertEqual(entry.asserted_at, "2026-12-10")

    def test_string_form_annotation_accepted(self) -> None:
        pcb = _declared_4l_board()
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_override_file(
                Path(tmp), {"overrides": {"15": "GROUND_PLANE"}})
            overrides = load_role_overrides(path, pcb.stackup)
        self.assertEqual(overrides.get(15).role, "GROUND_PLANE")
        self.assertIsNone(overrides.get(15).asserted_by)

    def test_no_file_means_no_annotations(self) -> None:
        overrides = load_role_overrides(None)
        self.assertEqual(len(overrides), 0)
        self.assertIsNone(overrides.source_path)

    def test_missing_named_file_rejected(self) -> None:
        with self.assertRaises(RoleOverrideError) as ctx:
            load_role_overrides(Path("/tmp/does-not-exist-roles-xyz.json"))
        self.assertIn("not found", str(ctx.exception))

    def test_bad_json_rejected_with_clear_error(self) -> None:
        pcb = _declared_4l_board()
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_override_file(Path(tmp), '{"overrides": {"15": ')
            with self.assertRaises(RoleOverrideError) as ctx:
                load_role_overrides(path, pcb.stackup)
        self.assertIn("not valid JSON", str(ctx.exception))
        self.assertIn(str(path), str(ctx.exception))

    def test_wrong_shape_rejected(self) -> None:
        pcb = _declared_4l_board()
        with tempfile.TemporaryDirectory() as tmp:
            for payload in ([{"role": "GROUND_PLANE"}], {"version": 1},
                            {"version": 2, "overrides": {}},
                            {"overrides": {"15": {"role": "GROUND_PLANE"}, "x": 1}}):
                path = _write_override_file(Path(tmp), payload)
                with self.assertRaises(RoleOverrideError, msg=repr(payload)):
                    load_role_overrides(path, pcb.stackup)

    def test_unknown_role_rejected_listing_valid_roles(self) -> None:
        pcb = _declared_4l_board()
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_override_file(
                Path(tmp), {"overrides": {"15": {"role": "SUPER_PLANE"}}})
            with self.assertRaises(RoleOverrideError) as ctx:
                load_role_overrides(path, pcb.stackup)
        self.assertIn("SUPER_PLANE", str(ctx.exception))
        self.assertIn("GROUND_PLANE", str(ctx.exception))

    def test_nonexistent_layer_rejected_against_declared_stackup(self) -> None:
        pcb = _declared_4l_board()
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_override_file(
                Path(tmp), {"overrides": {"17": {"role": "GROUND_PLANE"}}})
            with self.assertRaises(RoleOverrideError) as ctx:
                load_role_overrides(path, pcb.stackup)
        self.assertIn("17", str(ctx.exception))
        self.assertIn("not in the declared stackup", str(ctx.exception))
        self.assertIn("[1, 15, 16, 2]", str(ctx.exception))

    def test_inner_layer_annotation_on_two_layer_board_rejected(self) -> None:
        pcb = load_pcb_file(ROOT / "samples" / "stm32f405_board" / "pcb" / "PCB1.epcb2")
        self.assertEqual(pcb.stackup.copper_layers, [1, 2])
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_override_file(
                Path(tmp), {"overrides": {"15": {"role": "POWER_PLANE"}}})
            with self.assertRaises(RoleOverrideError) as ctx:
                load_role_overrides(path, pcb.stackup)
        self.assertIn("not in the declared stackup", str(ctx.exception))

    def test_unknown_stackup_only_checks_copper_id_range(self) -> None:
        # Synthetic benchmark has stackup unknown: layer existence cannot be
        # checked, so any copper id is accepted but flagged unvalidated,
        # and a non-copper id is still rejected.
        pcb = _build_four_layer_high_density_board()
        self.assertEqual(pcb.stackup.completeness, "unknown")
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_override_file(
                Path(tmp), {"overrides": {"17": {"role": "GROUND_PLANE"}}})
            overrides = load_role_overrides(path, pcb.stackup)
        self.assertFalse(overrides.stackup_validated)
        self.assertEqual(overrides.get(17).role, "GROUND_PLANE")
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_override_file(
                Path(tmp), {"overrides": {"50": {"role": "GROUND_PLANE"}}})
            with self.assertRaises(RoleOverrideError) as ctx:
                load_role_overrides(path, pcb.stackup)
        self.assertIn("not a copper layer id", str(ctx.exception))


class TestRoleOverrideApplication(unittest.TestCase):
    def test_agreeing_annotation_is_ground_truth_without_disagreement(self) -> None:
        pcb = _declared_4l_board()
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_override_file(
                Path(tmp),
                {"overrides": {"16": {
                    "role": "POWER_PLANE", "asserted_by": "designer",
                    "asserted_at": "2026-12-10",
                }}},
            )
            overrides = load_role_overrides(path, pcb.stackup)
        table = identify_layer_roles(pcb, role_overrides=overrides)
        entry = table.layers[16]
        self.assertEqual(entry.role, "POWER_PLANE")
        self.assertEqual(entry.confidence, "human-annotated")
        self.assertEqual(entry.evidence["machine_role"], "POWER_PLANE")
        self.assertEqual(entry.evidence["human_annotation"]["asserted_by"], "designer")
        self.assertEqual(entry.evidence["human_annotation"]["asserted_at"], "2026-12-10")
        # Machine evidence is untouched: the pour fractions are still there.
        self.assertIn("+3V3", entry.evidence["pour_by_net"])
        self.assertEqual(table.role_disagreements, [])
        self.assertNotIn("role_disagreements", table.to_dict())
        # The other layers are exactly the machine's roles.
        self.assertEqual(
            {lid: e.role for lid, e in table.layers.items()},
            {1: "SIGNAL", 15: "GROUND_PLANE", 16: "POWER_PLANE", 2: "SIGNAL"},
        )

    def test_disagreement_produces_finding_with_both_sides(self) -> None:
        pcb = _declared_4l_board()
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_override_file(
                Path(tmp),
                {"overrides": {"15": {
                    "role": "POWER_PLANE", "asserted_by": "designer",
                    "asserted_at": "2026-12-10", "note": "I think this is power",
                }}},
            )
            overrides = load_role_overrides(path, pcb.stackup)
        table = identify_layer_roles(pcb, role_overrides=overrides)
        # Reported role is the human one, not the machine one.
        self.assertEqual(table.layers[15].role, "POWER_PLANE")
        self.assertEqual(table.layers[15].confidence, "human-annotated")
        self.assertEqual(len(table.role_disagreements), 1)
        finding = table.role_disagreements[0]
        self.assertEqual(finding.layer_id, 15)
        self.assertEqual(finding.human_role, "POWER_PLANE")
        self.assertEqual(finding.machine_role, "GROUND_PLANE")
        # Human side: assertion metadata is present.
        self.assertEqual(finding.human_assertion["asserted_by"], "designer")
        self.assertEqual(finding.human_assertion["asserted_at"], "2026-12-10")
        self.assertEqual(finding.human_assertion["note"], "I think this is power")
        # Machine side: the numbers that produced GROUND_PLANE are present.
        machine = finding.machine_evidence
        self.assertEqual(machine["role"], "GROUND_PLANE")
        self.assertIn("GND", machine["pour_area_frac_of_board"])
        self.assertGreater(machine["pour_area_frac_of_board"]["GND"], 0.2)
        self.assertIn("routing_significant", machine)
        # The disagreement is serialised in to_dict(); the machine evidence
        # also stays on the layer entry itself.
        serialised = table.to_dict()["role_disagreements"]
        self.assertEqual(len(serialised), 1)
        self.assertEqual(serialised[0]["machine_role"], "GROUND_PLANE")
        self.assertEqual(serialised[0]["human_role"], "POWER_PLANE")
        # Reference map reads the REPORTED (human) role for the neighbour.
        neighbours = {n["layer_id"]: n["role"] for n in table.reference_map[1]}
        self.assertEqual(neighbours[15], "POWER_PLANE")

    def test_threshold_is_machine_default_only_value_unchanged(self) -> None:
        # L16's machine role is POWER_PLANE only because +3V3 holds 73% >=
        # the 50% default. A human may still call it SPLIT_POWER; the
        # threshold value itself must not move.
        self.assertEqual(POWER_SINGLE_NET_SHARE, 0.50)
        pcb = _declared_4l_board()
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_override_file(
                Path(tmp), {"overrides": {"16": "SPLIT_POWER"}})
            overrides = load_role_overrides(path, pcb.stackup)
        table = identify_layer_roles(pcb, role_overrides=overrides)
        self.assertEqual(table.layers[16].role, "SPLIT_POWER")
        self.assertEqual(len(table.role_disagreements), 1)
        self.assertEqual(table.role_disagreements[0].machine_role, "POWER_PLANE")
        self.assertEqual(table.role_disagreements[0].human_role, "SPLIT_POWER")
        self.assertEqual(POWER_SINGLE_NET_SHARE, 0.50)

    def test_no_annotation_is_identical_to_baseline(self) -> None:
        boards = [
            load_pcb_file(ROOT / "samples" / name / "pcb" / "PCB1.epcb2")
            for name in SAMPLES
        ]
        boards.append(_build_four_layer_high_density_board())
        boards.append(_build_four_layer_high_density_board(dual_gnd_planes=True))
        boards.append(_declared_4l_board())
        for pcb in boards:
            plain = identify_layer_roles(pcb)
            self.assertEqual(set(plain.to_dict()), BASELINE_TABLE_KEYS, pcb.title)
            self.assertEqual(plain.role_disagreements, [])
            # An explicitly loaded but empty override file changes nothing.
            empty = identify_layer_roles(pcb, role_overrides=load_role_overrides(None))
            self.assertEqual(empty.to_dict(), plain.to_dict(), pcb.title)
            with tempfile.TemporaryDirectory() as tmp:
                path = _write_override_file(Path(tmp), {"version": 1, "overrides": {}})
                also_empty = identify_layer_roles(
                    pcb, role_overrides=load_role_overrides(path, pcb.stackup))
            self.assertEqual(also_empty.to_dict(), plain.to_dict(), pcb.title)

    def test_unknown_stackup_annotation_is_flagged_unvalidated(self) -> None:
        pcb = _build_four_layer_high_density_board()  # stackup unknown
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_override_file(
                Path(tmp), {"overrides": {"15": "POWER_PLANE"}})
            overrides = load_role_overrides(path, pcb.stackup)
        table = identify_layer_roles(pcb, role_overrides=overrides)
        self.assertEqual(table.layers[15].role, "POWER_PLANE")
        self.assertEqual(len(table.role_disagreements), 1)
        self.assertTrue(
            any("NOT validated against a declared stackup" in n for n in table.notes)
        )


@unittest.skipUnless(_linhai_available(), "Lin Hai .epro2 evidence file not present")
class TestRoleOverrideLinhai(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        import tempfile as _tf
        from layout_polish.parser.epro2_unpacker import unpack_epro2_to_eprj3
        from layout_polish.parser.eprj3_loader import load_eprj3_project
        from tests.test_layer_roles import LINHAI_EPRO2
        cls._tmp = _tf.TemporaryDirectory()
        manifest = unpack_epro2_to_eprj3(LINHAI_EPRO2, Path(cls._tmp.name), sanitize=True)
        cls.by_title = {pcb.title: pcb for pcb in load_eprj3_project(manifest).pcbs}

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_main_board_l15_disagreement_is_visible(self) -> None:
        main = self.by_title["主控板V2.1-4层"]
        self.assertEqual(main.stackup.copper_layers, [1, 15, 16, 2])
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_override_file(
                Path(tmp),
                {"overrides": {"15": {
                    "role": "POWER_PLANE", "asserted_by": "designer",
                    "asserted_at": "2026-12-10",
                }}},
            )
            overrides = load_role_overrides(path, main.stackup)
        table = identify_layer_roles(main, role_overrides=overrides)
        self.assertEqual(table.layers[15].role, "POWER_PLANE")
        self.assertEqual(len(table.role_disagreements), 1)
        finding = table.role_disagreements[0]
        self.assertEqual(finding.machine_role, "MIXED_GND_ROUTING")
        self.assertGreater(
            finding.machine_evidence["pour_area_frac_of_board"]["GND"], 0.5)
        self.assertTrue(finding.machine_evidence["routing_significant"])
        # All other main-board roles are unchanged by the annotation.
        self.assertEqual(
            {lid: e.role for lid, e in table.layers.items() if lid != 15},
            {1: "MIXED_SIGNAL_POUR", 2: "MIXED_POWER_GND", 16: "MIXED_GND_ROUTING"},
        )

    def test_power_board_unused_layer_annotation(self) -> None:
        # L15 is UNUSED_DECLARED by the machine (declared, no copper). A
        # human annotation still applies and the disagreement is recorded
        # with the machine side showing it had no evidence either way.
        power = self.by_title["电源板V2.0"]
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_override_file(
                Path(tmp), {"overrides": {"15": "GROUND_PLANE"}})
            overrides = load_role_overrides(path, power.stackup)
        table = identify_layer_roles(power, role_overrides=overrides)
        self.assertEqual(table.layers[15].role, "GROUND_PLANE")
        self.assertEqual(len(table.role_disagreements), 1)
        self.assertEqual(table.role_disagreements[0].machine_role, "UNUSED_DECLARED")


if __name__ == "__main__":
    unittest.main()
