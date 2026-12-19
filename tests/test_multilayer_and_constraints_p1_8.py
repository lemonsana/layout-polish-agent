"""P1-8 tests: M6 multilayer config/role_overrides/stitching + UserConstraint/resolution_log."""

from __future__ import annotations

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
from layout_polish.agent.domain_semantics import PowerModuleCandidate  # noqa: E402
from layout_polish.checkers.constraint_checks import (  # noqa: E402
    build_constraint_resolution_context,
)
from layout_polish.checkers.constraint_checks_m3 import check_ic_constraints  # noqa: E402
from layout_polish.checkers.constraint_checks_m5 import check_power_module_constraints  # noqa: E402
from layout_polish.checkers.constraint_conflict import (  # noqa: E402
    UserConstraint,
    detect_conflicts,
    resolve_conflict,
    save_user_constraints,
)
from layout_polish.checkers.constraint_sheet import ConstraintSheetStore  # noqa: E402
from layout_polish.checkers.multilayer_config import (  # noqa: E402
    MultilayerConfig,
    resolve_multilayer_context,
)
from layout_polish.checkers.role_overrides import RoleOverrideError  # noqa: E402
from layout_polish.cli import main as cli_main  # noqa: E402
from layout_polish.mcp_server import McpServer  # noqa: E402
from layout_polish.parser.eprj3_loader import (  # noqa: E402
    ComponentItem,
    CopperPour,
    Eprj3Project,
    PadWorld,
    PcbModel,
    TrackSegment,
    ViaItem,
)
from layout_polish.parser.esch2_loader import SchComponent, SchematicModel  # noqa: E402
from layout_polish.parser.stackup import Stackup, StackupLayer  # noqa: E402
from layout_polish.selective import collect_findings  # noqa: E402

SAMPLES = ROOT / "samples"
BUNDLED = ConstraintSheetStore.load_bundled()


def _make_stackup(copper: list[int]) -> Stackup:
    layers: list[StackupLayer] = []
    for i, lid in enumerate(copper):
        layers.append(StackupLayer(
            phys_id=i, kind="copper", layer_id=lid, material="copper",
            thickness_mil=1.4, z_index=i * 2, permittivity_raw=None,
            loss_tangent_raw=None, layer_type=None, layer_name=f"L{lid}", use=True,
        ))
        if i < len(copper) - 1:
            layers.append(StackupLayer(
                phys_id=100 + i, kind="dielectric", layer_id=None, material="FR4",
                thickness_mil=8.0, z_index=i * 2 + 1, permittivity_raw=None,
                loss_tangent_raw=None, layer_type=None, layer_name=None, use=True,
            ))
    return Stackup(layers=layers, copper_layers=list(copper), completeness="complete")


def _full_pour(net: str, layer: int, frac: float = 1.0) -> CopperPour:
    w = 4000.0 * frac
    ring = [(0.0, 0.0), (w, 0.0), (w, 4000.0), (0.0, 4000.0)]
    return CopperPour(
        f"p_{net}_{layer}", net, layer, net,
        [["R", 0.0, 4000.0, 4000.0, 4000.0, 0, 0]],
        filled_regions=[(ring, [])],
    )


def _four_layer_project() -> Eprj3Project:
    """4L board with L15=GND, L16=+3V3 (disjoint reference sets for L1->L2 transition).

    Via ``v_sig`` changes SIG_A from L1 (ref L15=GND) to L2 (ref L16=+3V3),
    and a GND via sits 2.0 mm away (within default 3.0 mm window, outside 0.5 mm).
    """
    copper = [1, 15, 16, 2]
    tracks = [
        TrackSegment("t1", "SIG_A", 1, 500.0, 2000.0, 2000.0, 2000.0, 8.0),
        TrackSegment("t2", "SIG_A", 2, 2000.0, 2000.0, 3500.0, 2000.0, 8.0),
        TrackSegment("t3", "SIG_B", 1, 500.0, 1000.0, 3500.0, 1000.0, 8.0),
        TrackSegment("t4", "SIG_C", 2, 500.0, 3000.0, 3500.0, 3000.0, 8.0),
    ]
    vias = [
        ViaItem("v_sig", "SIG_A", 2000.0, 2000.0, 24.0, 12.0),
        # GND via 78.74 mil (~2.0 mm) away from v_sig; only contacts L15 GND, not L16 +3V3 -> B
        ViaItem("v_gnd_near", "GND", 2078.74, 2000.0, 24.0, 12.0),
    ]
    pours = [_full_pour("GND", 15), _full_pour("+3V3", 16)]
    pcb = PcbModel(
        pcb_path=Path("synth4l.epcb2"),
        title="Synth4L",
        tracks=tracks,
        vias=vias,
        pours=pours,
        nets=["+3V3", "GND", "SIG_A", "SIG_B", "SIG_C"],
        board_outline=[["R", 0.0, 4000.0, 4000.0, 4000.0, 0, 0]],
        active_copper_layers=copper,
        stackup=_make_stackup(copper),
    )
    return Eprj3Project(
        name="synth4l_proj",
        root_dir=Path("."),
        manifest_path=Path("synth4l.eprj3"),
        manifest={},
        pcb_files=[Path("synth4l.epcb2")],
        pcbs=[pcb],
    )


def _make_comp(cid: str, des: str, x: float, y: float, pads_spec: list[tuple]) -> ComponentItem:
    pads = [
        PadWorld(cid, des, f"{cid}_p{num}", num, net, 1, px, py, w, h)
        for num, net, px, py, w, h in pads_spec
    ]
    return ComponentItem(cid, des, "", 1, x, y, 0.0, {}, pads)


def _ldo_project(mpn: str, cap_uF: str, *, designator: str = "U2") -> tuple[Eprj3Project, PcbModel, SchematicModel]:
    comps = {
        designator.lower(): _make_comp(designator.lower(), designator, 500.0, 500.0, [
            ("1", "GND", 460.0, 540.0, 24.0, 24.0),
            ("2", "+3V3", 500.0, 500.0, 60.0, 80.0),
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
    pcb = PcbModel(
        pcb_path=Path("ldo_synth.epcb2"),
        title="LdoSynth",
        nets=["GND", "+5V", "+3V3"],
        board_outline=[["R", 0, 1000, 1000, 1000, 0, 0]],
        pours=[CopperPour("p1", "GND", 2, "P1", [["R", 20, 980, 960, 960, 0, 0]])],
        components=comps,
    )
    sch = SchematicModel(
        sch_path=Path("ldo_synth.esch2"),
        title="P1",
        components={
            designator: SchComponent(designator=designator, part_number=mpn),
            "C4": SchComponent(designator="C4", value=cap_uF),
            "C5": SchComponent(designator="C5", value=cap_uF),
        },
    )
    proj = Eprj3Project(
        name="ldo_proj",
        root_dir=Path("."),
        manifest_path=Path("ldo_proj.eprj3"),
        manifest={},
        pcb_files=[Path("ldo_synth.epcb2")],
        pcbs=[pcb],
        schematic=sch,
        schematics=[sch],
    )
    return proj, pcb, sch


class TestM6MultilayerWiring(unittest.TestCase):
    def test_resolve_multilayer_context_applies_role_overrides_and_rejects_invalid(self) -> None:
        proj = _four_layer_project()
        pcb = proj.pcbs[0]
        with tempfile.TemporaryDirectory() as td:
            ov_path = Path(td) / "overrides.json"
            ov_path.write_text(json.dumps({
                "version": 1,
                "overrides": {"16": {"role": "GROUND_PLANE", "asserted_by": "hw-eng", "note": "test override"}},
            }), encoding="utf-8")
            _cfg, table, dispatch = resolve_multilayer_context(pcb, role_overrides=ov_path)
            self.assertEqual(table.layers[16].role, "GROUND_PLANE")
            self.assertEqual(table.layers[16].confidence, "human-annotated")
            self.assertEqual(len(table.role_disagreements), 1)
            self.assertEqual(table.role_disagreements[0].machine_role, "POWER_PLANE")
            self.assertTrue(any("role overrides applied" in n for n in dispatch.notes))

            # Out-of-stackup layer must fail loudly.
            bad_path = Path(td) / "bad_overrides.json"
            bad_path.write_text(json.dumps({"version": 1, "overrides": {"18": "GROUND_PLANE"}}), encoding="utf-8")
            with self.assertRaises(RoleOverrideError):
                resolve_multilayer_context(pcb, role_overrides=bad_path)

    def test_four_layer_audit_emits_m6_summary_and_two_layer_unchanged(self) -> None:
        # 2-layer sample board must NOT emit M6_multilayer (zero-difference gate).
        rep2 = services.build_audit_report(SAMPLES / "stm32f405_board")
        self.assertNotIn("M6_multilayer", rep2["boards"][0])

        # 4-layer board emits M6_multilayer with layer_roles, cross_layer, stitching, unified findings.
        proj = _four_layer_project()
        with tempfile.TemporaryDirectory() as td:
            cfg_dict = MultilayerConfig.defaults().to_dict()
            cfg_dict.pop("source", None)
            cfg_dict["stitching"]["stitch_window_mm"] = 1.0
            cfg_path = Path(td) / "ml.json"
            cfg_path.write_text(json.dumps(cfg_dict), encoding="utf-8")

            ov_path = Path(td) / "ov.json"
            ov_path.write_text(json.dumps({
                "version": 1,
                "overrides": {"16": {"role": "MIXED_POWER_GND", "asserted_by": "eng"}},
            }), encoding="utf-8")

            rep4 = services.build_audit_report_for_project(
                proj, multilayer_config=cfg_path, role_overrides=ov_path,
            )
            m6 = rep4["boards"][0]["M6_multilayer"]
            self.assertEqual(m6["dispatch"]["route"], "multilayer")
            self.assertEqual(m6["layer_roles"]["declared_layer_count"], 4)
            self.assertEqual(m6["layer_roles"]["layers"]["16"]["role"], "MIXED_POWER_GND")
            self.assertEqual(len(m6["layer_roles"]["role_disagreements"]), 1)
            self.assertEqual(m6["cross_layer"]["event_count"], 1)
            self.assertEqual(m6["stitching"]["window_mm"], 1.0)
            self.assertEqual(m6["stitching"]["summary"]["n_verdict_B"], 1)
            # Stage 6 heat layer: compact all-events list incl. verdict.
            events = m6["stitching"]["events"]
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["verdict"], "B")
            self.assertIn("x", events[0])
            self.assertIn("from_layer", events[0])

            rules = {f["rule"] for f in m6["findings"]}
            self.assertIn("LAYER_ROLE_DISAGREEMENT", rules)
            self.assertIn("STITCHING_MISSING", rules)
            self.assertEqual(m6["alert_counts"]["total"], len(m6["findings"]))
            # Collect findings with include_m6=True matches M6 findings cleanly.
            coll = collect_findings(
                proj.pcbs[0], multilayer_config=cfg_path, role_overrides=ov_path, include_m6=True,
            )
            self.assertTrue(any(f.module == "M6" and f.rule == "STITCHING_MISSING" for f in coll.findings))
            self.assertTrue(any(f.module == "M6" and f.rule == "LAYER_ROLE_DISAGREEMENT" for f in coll.findings))

    def test_cli_and_mcp_expose_multilayer_and_role_overrides(self) -> None:
        board = str(SAMPLES / "stm32f405_board")
        with tempfile.TemporaryDirectory() as td:
            cfg_dict = MultilayerConfig.defaults().to_dict()
            cfg_dict.pop("source", None)
            cfg_path = Path(td) / "ml.json"
            cfg_path.write_text(json.dumps(cfg_dict), encoding="utf-8")
            # L1 is a valid copper layer on a 2-layer board.
            ov_path = Path(td) / "ov.json"
            ov_path.write_text(json.dumps({"version": 1, "overrides": {"1": "SIGNAL"}}), encoding="utf-8")

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main([
                    "audit", board, "--multilayer-config", str(cfg_path), "--role-overrides", str(ov_path),
                ])
            self.assertEqual(rc, 0)
            self.assertEqual(len(json.loads(buf.getvalue())["boards"]), 1)

            # Invalid layer L15 on 2-layer board fails loudly via CLI (exit 2).
            bad_ov = Path(td) / "bad_ov.json"
            bad_ov.write_text(json.dumps({"version": 1, "overrides": {"15": "GROUND_PLANE"}}), encoding="utf-8")
            buf_err = io.StringIO()
            with redirect_stdout(buf_err):
                rc_err = cli_main(["audit", board, "--role-overrides", str(bad_ov)])
            self.assertEqual(rc_err, 2)
            self.assertFalse(json.loads(buf_err.getvalue())["ok"])

            # MCP accepts multilayer_config & role_overrides cleanly.
            server = McpServer()
            res = server.dispatch_tool("audit_pcb", {
                "project": board,
                "multilayer_config": str(cfg_path),
                "role_overrides": str(ov_path),
            })
            self.assertEqual(len(res["boards"]), 1)


class TestUserConstraintAndResolutionChain(unittest.TestCase):
    def test_recommended_override_requires_confirmation_or_resolution(self) -> None:
        proj, pcb, sch = _ldo_project("ME6210A33M3G", "4.7uF", designator="U3")
        sheet = BUNDLED.get("ME6210A33M3G")
        assert sheet is not None
        comp = pcb.components["u3"]
        values = {"C4": "4.7uF", "C5": "4.7uF"}

        # Baseline: 4.7uF < 10uF triggers DS_INPUT_CAP_VALUE.
        base_f, _ = check_ic_constraints(pcb, comp, sheet, values_by_des=values)
        self.assertIn("DS_INPUT_CAP_VALUE", [f.code for f in base_f])

        with tempfile.TemporaryDirectory() as td:
            uc_path = Path(td) / "user.json"
            log_path = Path(td) / "res.json"
            # Unconfirmed user constraint via CLI user-add -> MUST NOT silence DS_INPUT_CAP_VALUE.
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main([
                    "constraint-sheets", "user-add", "--file", str(uc_path),
                    "--id", "UC-ME6210-CIN", "--target-mpn", "ME6210",
                    "--kind", "device_override", "--parameter", "ME6210-APP-CIN",
                    "--value", "4.7", "--reason", "4.7uF verified on bench",
                ])
            self.assertEqual(rc, 0)
            unconf_f, _ = check_ic_constraints(pcb, comp, sheet, values_by_des=values, user_constraints=uc_path)
            self.assertIn("DS_INPUT_CAP_VALUE", [f.code for f in unconf_f])

            # Resolve conflict in favor of user via CLI resolve -> NOW DS_INPUT_CAP_VALUE clears!
            conflicts = detect_conflicts(BUNDLED, [UserConstraint(
                id="UC-ME6210-CIN", target_mpn="ME6210", kind="device_override",
                parameter="ME6210-APP-CIN", value=4.7, reason="4.7uF verified on bench",
            )])
            cid = next(c.conflict_id for c in conflicts if c.kind == "device_override")
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli_main([
                    "constraint-sheets", "resolve", "--log", str(log_path),
                    "--conflict-id", cid, "--decision", "user", "--confirm",
                    "--reason", "bench ripple < 15mV with 4.7uF",
                    "--store", "bundled", "--user-constraints", str(uc_path),
                ])
            self.assertEqual(rc2, 0)

            resolved_f, resolved_m = check_ic_constraints(
                pcb, comp, sheet, values_by_des=values,
                user_constraints=uc_path, resolution_log=log_path,
            )
            self.assertNotIn("DS_INPUT_CAP_VALUE", [f.code for f in resolved_f])
            cap_m = next(m for m in resolved_m if m["kind"] == "cap_value_input")
            self.assertEqual(cap_m["measured"]["min_uF"], 4.7)
            self.assertIn("effective_override", cap_m["measured"])

            # End-to-end build_audit_report_for_project reflects the resolution too!
            rep = services.build_audit_report_for_project(
                proj, constraint_sheets=BUNDLED, user_constraints=uc_path, resolution_log=log_path,
            )
            self.assertIn("constraint_resolutions", rep)
            m3_types = rep["boards"][0]["M3_decoupling_audit"]["counts_by_type"]
            self.assertNotIn("DS_INPUT_CAP_VALUE", m3_types)

    def test_mandatory_override_never_auto_applies_without_resolution_log(self) -> None:
        proj, pcb, _sch = _ldo_project("AMS1117-3.3", "10uF", designator="U2")
        sheet = BUNDLED.get("AMS1117-3.3")
        assert sheet is not None
        comp = pcb.components["u2"]
        mod = PowerModuleCandidate(
            designator="U2", model="AMS1117-3.3", module_type="LDO", topology="LDO",
            vin_net="+5V", vout_net="+3V3", gnd_net="GND",
            input_caps=["C5"], output_caps=["C4"],
        )
        values = {"C4": "10uF", "C5": "10uF"}

        # Even with confirmed=True on UserConstraint, MANDATORY must stay enforced without resolution_log!
        uc = UserConstraint(
            id="UC-AMS-OUT", target_mpn="AMS1117-3.3", target_designator="U2",
            kind="device_override", parameter="AMS1117-APP-OUTCAP", value=10.0,
            reason="trying to lower mandatory cap", confirmed=True,
        )
        f_blocked, _ = check_power_module_constraints(
            pcb, mod, comp, sheet, values_by_des=values, user_constraints=[uc],
        )
        self.assertIn("DS_OUTPUT_CAP_VALUE", [f.code for f in f_blocked])

        # With explicit resolution_log deciding "user", MANDATORY override takes effect on U2 ONLY!
        conflicts = detect_conflicts(BUNDLED, [uc])
        mand = next(c for c in conflicts if c.kind == "mandatory_override")
        with tempfile.TemporaryDirectory() as td:
            log_path = Path(td) / "res.json"
            resolve_conflict(
                log_path, mand.conflict_id, "user", "using LCSC 10uF tantalum revision",
                "lead-ee", confirm=True, conflict_kind="mandatory_override",
            )
            f_after, _ = check_power_module_constraints(
                pcb, mod, comp, sheet, values_by_des=values,
                user_constraints=[uc], resolution_log=log_path,
            )
            self.assertNotIn("DS_OUTPUT_CAP_VALUE", [f.code for f in f_after])

            # Designator scoping: another chip U9 with same MPN is NOT exempted by target_designator="U2".
            comp_u9 = _make_comp("u9", "U9", 500.0, 500.0, [
                ("1", "GND", 460.0, 540.0, 24.0, 24.0),
                ("2", "+3V3", 500.0, 500.0, 60.0, 80.0),
                ("3", "+5V", 540.0, 540.0, 24.0, 24.0),
            ])
            mod_u9 = PowerModuleCandidate(
                designator="U9", model="AMS1117-3.3", module_type="LDO", topology="LDO",
                vin_net="+5V", vout_net="+3V3", gnd_net="GND",
                input_caps=["C5"], output_caps=["C4"],
            )
            f_u9, _ = check_power_module_constraints(
                pcb, mod_u9, comp_u9, sheet, values_by_des=values,
                user_constraints=[uc], resolution_log=log_path,
            )
            self.assertIn("DS_OUTPUT_CAP_VALUE", [f.code for f in f_u9])

        # Variant resolution (device_vs_device -> "variant") also applies 10uF on AMS1117.
        var_conf = next(c for c in detect_conflicts(BUNDLED, []) if c.kind == "device_vs_device")
        with tempfile.TemporaryDirectory() as td:
            vlog = Path(td) / "vres.json"
            resolve_conflict(vlog, var_conf.conflict_id, "variant", "board uses LCSC AMS1117(M) 2020 rev", "ee")
            f_var, _ = check_power_module_constraints(
                pcb, mod, comp, sheet, values_by_des=values, resolution_log=vlog,
            )
            self.assertNotIn("DS_OUTPUT_CAP_VALUE", [f.code for f in f_var])

    def test_generic_override_changes_m3_audit_threshold(self) -> None:
        board = SAMPLES / "stm32f405_board"
        base = services.list_findings(board)
        base_far = [f for f in base["boards"][0]["findings"] if f["module"] == "M3" and f["rule"] == "TOO_FAR"]

        with tempfile.TemporaryDirectory() as td:
            uc_path = Path(td) / "gen_uc.json"
            log_path = Path(td) / "gen_log.json"
            uc = UserConstraint(
                id="UC-M3-TIGHT", kind="generic_override",
                parameter="m3_max_decouple_mm", value=0.5,
                reason="tight high-speed decoupling budget", confirmed=False,
            )
            save_user_constraints(uc_path, [uc])

            # Unconfirmed generic_override must NOT change threshold!
            unconf = services.list_findings(board, user_constraints=uc_path)
            unconf_far = [f for f in unconf["boards"][0]["findings"] if f["module"] == "M3" and f["rule"] == "TOO_FAR"]
            self.assertEqual(len(unconf_far), len(base_far))
            self.assertEqual(len(unconf["constraint_resolutions"]["ignored"]), 1)

            # After resolve --decision user --confirm, threshold tightens to 0.5mm -> more TOO_FAR!
            conf = detect_conflicts(ConstraintSheetStore(), [uc])[0]
            resolve_conflict(
                log_path, conf.conflict_id, "user", "approved tight decoupling spec",
                "lead-ee", confirm=True, conflict_kind="generic_vs_user",
            )
            tight = services.list_findings(board, user_constraints=uc_path, resolution_log=log_path)
            tight_far = [f for f in tight["boards"][0]["findings"] if f["module"] == "M3" and f["rule"] == "TOO_FAR"]
            self.assertGreater(len(tight_far), len(base_far))
            self.assertEqual(tight["constraint_resolutions"]["generic_overrides"]["m3_max_decouple_mm"], 0.5)

            # Also verify build_constraint_resolution_context ignores resolved_to_generic.
            log_gen = Path(td) / "gen_keep.json"
            resolve_conflict(
                log_gen, conf.conflict_id, "generic", "keep default 5mm",
                "lead-ee", confirm=False, conflict_kind="generic_vs_user",
            )
            ctx_keep = build_constraint_resolution_context(None, user_constraints=uc_path, resolution_log=log_gen)
            assert ctx_keep is not None
            self.assertEqual(ctx_keep.generic_overrides, {})


if __name__ == "__main__":
    unittest.main()
