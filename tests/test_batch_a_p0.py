"""Batch A (P0-1..P0-7) regression tests — client-perspective reliability audit."""
from __future__ import annotations

import inspect
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from layout_polish import cli, mcp_server, selective, services  # noqa: E402
from layout_polish.checkers.diff_pair import MIL_TO_MM, audit_diff_pairs  # noqa: E402
from layout_polish.parser.eprj3_loader import PcbModel, TrackSegment  # noqa: E402


def _pair_pcb() -> PcbModel:
    pcb = PcbModel(pcb_path=Path("/tmp/batch_a.epcb2"), title="batch-a")
    nets = ["USB_HS_D+", "USB_HS_D-", "CANH", "CANL", "SIGA", "SIGB"]
    pcb.nets = list(nets)
    specs = [("USB_HS_D+", 20.0), ("USB_HS_D-", 20.8), ("CANH", 40.0),
             ("CANL", 45.0), ("SIGA", 30.0), ("SIGB", 32.5)]
    for i, (net, length_mm) in enumerate(specs):
        length_mil = length_mm / MIL_TO_MM
        y = 1000.0 + i * 200.0
        pcb.tracks.append(TrackSegment(
            line_id=f"L{i}", net_name=net, layer_id=1,
            x1=0.0, y1=y, x2=length_mil, y2=y, width=6.0))
    return pcb


class P02SkewThresholdTests(unittest.TestCase):
    def test_upper_layer_defaults_are_none(self) -> None:
        for fn in (services.build_audit_report, services.build_audit_report_for_project,
                   services.list_findings, services.run_selective_fix,
                   services.run_report, services.run_advise,
                   selective.collect_findings):
            self.assertIsNone(
                inspect.signature(fn).parameters["max_skew_mm"].default, fn.__name__)
        parser = cli.build_parser()
        for argv in (["audit", "x"], ["findings", "x"], ["selective-fix", "x"],
                     ["advise", "x"], ["report", "x"]):
            self.assertIsNone(parser.parse_args(argv).max_skew_mm, argv)
        explicit = parser.parse_args(["audit", "x", "--max-skew-mm", "2.0"])
        self.assertEqual(explicit.max_skew_mm, 2.0)
        schema = str(mcp_server._build_tool_definitions())
        self.assertNotIn("'max_skew_mm': {'type': 'number', 'default': 2.0}", schema)

    def test_protocol_thresholds_apply_by_default(self) -> None:
        res = audit_diff_pairs(_pair_pcb(),
                               extra_pairs=[("UNKNOWN_PROTO", "SIGA", "SIGB")])
        by = {p.pos_net: p for p in res.pairs}
        self.assertEqual((by["USB_HS_D+"].status, by["USB_HS_D+"].skew_threshold_mm,
                          by["USB_HS_D+"].skew_threshold_source), ("WARN", 0.5, "protocol"))
        self.assertEqual((by["CANH"].status, by["CANH"].skew_threshold_mm), ("OK", 10.0))
        self.assertEqual((by["SIGA"].status, by["SIGA"].skew_threshold_mm,
                          by["SIGA"].skew_threshold_source), ("WARN", 2.0, "default"))

    def test_explicit_override_wins(self) -> None:
        res = audit_diff_pairs(_pair_pcb(), warn_skew_mm=3.0,
                               extra_pairs=[("UNKNOWN_PROTO", "SIGA", "SIGB")])
        for p in res.pairs:
            self.assertEqual(p.skew_threshold_mm, 3.0)
            self.assertEqual(p.skew_threshold_source, "explicit")
        by = {p.pos_net: p for p in res.pairs}
        self.assertEqual(by["CANH"].status, "WARN")  # 5mm > explicit 3mm
        self.assertEqual(by["USB_HS_D+"].status, "OK")


class P05PerBoardDirectTests(unittest.TestCase):
    def _fake_project(self, paired: bool):
        from types import SimpleNamespace
        from unittest import mock

        def comp(des, pads):
            return SimpleNamespace(designator=des, pads=[object()] * pads)
        def sch_comp(des, pins, model):
            return SimpleNamespace(designator=des, pins=[object()] * pins,
                                   display_model=model)
        board_a = PcbModel(pcb_path=Path("/tmp/a.epcb2"), title="A")
        board_a.components = {"u1": comp("U1", 8), "r1": comp("R1", 2)}
        board_b = PcbModel(pcb_path=Path("/tmp/b.epcb2"), title="B")
        board_b.components = {"u1": comp("U1", 3), "c1": comp("C1", 2)}
        sch_a = SimpleNamespace(components={"U1": sch_comp("U1", 8, "CHIP-A"),
                                            "R1": sch_comp("R1", 2, "10k")})
        sch_b = SimpleNamespace(components={"U1": sch_comp("U1", 3, "CHIP-B"),
                                            "C1": sch_comp("C1", 2, "10uF")})
        merged = SimpleNamespace(components={**sch_b.components, **sch_a.components})
        proj = SimpleNamespace(pcbs=[board_a, board_b], schematic=merged,
                               schematics=[sch_a, sch_b] if paired else [sch_a])
        return proj, board_a, board_b, sch_a, sch_b, merged, mock

    def test_direct_entries_use_own_sheet(self) -> None:
        proj, a, b, sch_a, sch_b, merged, mock = self._fake_project(paired=True)
        seen = []
        fake_rep = mock.Mock()
        fake_rep.to_dict.return_value = {"ok": True}
        def capture_pin(pcb, sch, **kw):
            seen.append((pcb.title, sch)); return fake_rep
        def capture_gnd(pcb, schematic=None, **kw):
            seen.append((pcb.title, schematic)); return fake_rep
        from layout_polish import service_writes
        with mock.patch.object(service_writes, "_resolve_project_models",
                               return_value=("proj", proj, [a, b], merged)), \
             mock.patch.object(service_writes, "generate_pin_labels", side_effect=capture_pin), \
             mock.patch.object(service_writes, "place_gnd_vias", side_effect=capture_gnd):
            out1 = services.run_pin_labels("x", dry_run=True)
            out2 = services.run_gnd_vias("x", dry_run=True)
        self.assertEqual(seen, [("A", sch_a), ("B", sch_b), ("A", sch_a), ("B", sch_b)])
        for out in (out1, out2):
            self.assertEqual([r["schematic_pairing"] for r in out["boards"]],
                             ["paired", "paired"])

    def test_unpaired_multiboard_write_blocked_dry_run_flagged(self) -> None:
        proj, a, b, sch_a, sch_b, merged, mock = self._fake_project(paired=False)
        fake_rep = mock.Mock()
        fake_rep.to_dict.return_value = {"ok": True}
        from layout_polish import service_writes
        with mock.patch.object(service_writes, "_resolve_project_models",
                               return_value=("proj", proj, [a, b], merged)), \
             mock.patch.object(service_writes, "generate_pin_labels",
                               return_value=fake_rep) as gen, \
             mock.patch.object(service_writes, "place_gnd_vias",
                               return_value=fake_rep) as gnd:
            out = services.run_pin_labels("x", dry_run=False)
            out_g = services.run_gnd_vias("x", dry_run=False)
            dry = services.run_gnd_vias("x", dry_run=True)
        # Only board A (paired) reached the optimizers on write; B blocked.
        self.assertEqual(gen.call_count, 1)
        self.assertEqual(out["boards"][1]["error_code"], "SCHEMATIC_PAIRING_UNVERIFIED")
        self.assertEqual(out_g["boards"][1]["status"], "BLOCKED")
        self.assertEqual(dry["boards"][1]["schematic_pairing"],
                         "unpaired-merged-fallback")


class P07GroundIsolationTests(unittest.TestCase):
    def _pcb(self, nets, comps=None):
        pcb = PcbModel(pcb_path=Path("/tmp/g.epcb2"), title="g", nets=list(nets))
        pcb.components = comps or {}
        return pcb

    def _comp(self, des, pad_nets, attrs=None, x=0.0):
        from layout_polish.parser.eprj3_loader import ComponentItem, PadWorld
        pads = [PadWorld(component_id=des.lower(), designator=des,
                         pad_id=f"{des}_{i}", pad_num=str(i + 1), net_name=n,
                         layer_id=1, x=x + i * 50.0, y=0.0, width=24.0, height=24.0)
                for i, n in enumerate(pad_nets)]
        return ComponentItem(comp_id=des.lower(), designator=des, footprint_uuid="",
                             layer_id=1, x=x, y=0.0, angle=0.0,
                             attrs=attrs or {}, pads=pads)

    def test_pe_and_iso_grounds_are_d_class_not_error(self) -> None:
        from layout_polish.checkers.ground_plane import check_ground_system
        for nets in (["GND", "PE"], ["GND", "ISO_GND"], ["AGND", "CHASSIS"]):
            g = check_ground_system(self._pcb(nets))
            codes = {i.code: i for i in g.issues}
            self.assertNotIn("MISSING_SINGLE_POINT_BRIDGE", codes, nets)
            d = codes["GROUND_ISOLATION_INTENT_UNKNOWN"]
            self.assertEqual((d.severity, d.alert_class, d.requires_human_review),
                             ("WARN", "D", True))
            self.assertIn("不要跨隔离边界补", d.recommendation)

    def test_same_domain_unbridged_stays_error(self) -> None:
        from layout_polish.checkers.ground_plane import check_ground_system
        g = check_ground_system(self._pcb(["AGND", "PGND"]))
        err = [i for i in g.issues if i.code == "MISSING_SINGLE_POINT_BRIDGE"]
        self.assertEqual(len(err), 1)
        self.assertEqual(err[0].severity, "ERROR")

    def test_bridged_ok_and_multipoint_warn(self) -> None:
        from layout_polish.checkers.ground_plane import check_ground_system
        one = {"r1": self._comp("R1", ["AGND", "DGND"])}
        g = check_ground_system(self._pcb(["AGND", "DGND"], one))
        self.assertNotIn("MISSING_SINGLE_POINT_BRIDGE", {i.code for i in g.issues})
        two = {"r1": self._comp("R1", ["AGND", "DGND"], x=0.0),
               "r2": self._comp("R2", ["AGND", "DGND"], x=1000.0)}
        g2 = check_ground_system(self._pcb(["AGND", "DGND"], two))
        warn = [i for i in g2.issues if i.code == "MULTIPLE_GROUND_BRIDGES"]
        self.assertEqual(len(warn), 1)
        self.assertEqual(warn[0].severity, "WARN")


class P04WriterToctouTests(unittest.TestCase):
    def _copy_epcb2(self, td: str) -> Path:
        import shutil
        src = (Path(__file__).resolve().parents[1]
               / "samples/usb_hub_board/pcb/PCB1.epcb2")
        dst = Path(td) / "PCB1.epcb2"
        shutil.copyfile(src, dst)
        return dst

    def test_external_change_blocks_commit_mtime_only_passes(self) -> None:
        import os
        import tempfile
        import time

        from layout_polish.parser.epcb2_writer import (
            Epcb2ValidationError, Epcb2Writer)
        with tempfile.TemporaryDirectory() as td:
            path = self._copy_epcb2(td)
            w = Epcb2Writer(path)
            attr_id = w.list_records("ATTR")[0][1]
            w.update_record("ATTR", attr_id, {"angle": 0})
            external = path.read_bytes() + b"\n"
            path.write_bytes(external)
            with self.assertRaises(Epcb2ValidationError) as ctx:
                w.commit(validate=False, backup_dir=td)
            self.assertEqual(ctx.exception.code, "FILE_CHANGED")
            self.assertEqual(path.read_bytes(), external)
            # mtime-only touch: content identical -> commit proceeds
            w2 = Epcb2Writer(path)
            w2.update_record("ATTR", attr_id, {"angle": 90})
            future = time.time() + 3600
            os.utime(path, (future, future))
            res = w2.commit(validate=False, backup_dir=td)
            self.assertTrue(res.changed)
            self.assertTrue(res.file_sha256_before)
            self.assertNotEqual(res.file_sha256_before, res.file_sha256_after)

    def test_rollback_never_overwrites_external_version(self) -> None:
        import tempfile

        from layout_polish.bridge.lceda_cli import CliResult
        from layout_polish.parser.epcb2_writer import (
            Epcb2ValidationError, Epcb2Writer)
        with tempfile.TemporaryDirectory() as td:
            path = self._copy_epcb2(td)
            external = b"EXTERNAL-VERSION"

            class _BadCli:
                def validate_format(self, p, **kw):
                    Path(p).write_bytes(external)  # external save mid-validate
                    return CliResult(ok=True, value={
                        "ok": False,
                        "summary": {"error": 1},
                        "problems": [{"severity": "error", "code": "X"}],
                    })

            w = Epcb2Writer(path)
            attr_id = w.list_records("ATTR")[0][1]
            w.update_record("ATTR", attr_id, {"angle": 0})
            with self.assertRaises(Epcb2ValidationError) as ctx:
                w.commit(validate=True, cli=_BadCli(), backup_dir=td, allow_preexisting_errors=False)  # type: ignore[arg-type]
            self.assertEqual(ctx.exception.code, "STATE_UNKNOWN")
            self.assertFalse(ctx.exception.rolled_back)
            self.assertEqual(path.read_bytes(), external)
            self.assertTrue(ctx.exception.snapshot_path
                            and Path(ctx.exception.snapshot_path).is_file())


class P03FormatValidatorGateTests(unittest.TestCase):
    def test_missing_validator_refuses_then_explicit_opt_in_downgrades(self) -> None:
        import hashlib
        import shutil
        import tempfile
        from unittest import mock

        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as td:
            board = Path(td) / "usb_hub_board"
            shutil.copytree(root / "samples/usb_hub_board", board)
            findings = services.list_findings(board)["boards"][0]["findings"]
            target = next(f["finding_id"] for f in findings
                          if f["fixable"] and f["module"] == "M2")
            pcb_file = board / "pcb/PCB1.epcb2"
            before = hashlib.sha256(pcb_file.read_bytes()).hexdigest()
            with mock.patch("layout_polish.bridge.lceda_cli.LcedaCli",
                            side_effect=FileNotFoundError("no cli")):
                refused = services.run_selective_fix(
                    board, finding_ids=[target], request_id="p03-refuse")
                self.assertFalse(refused["ok"])
                self.assertEqual(refused["error_code"], "FORMAT_VALIDATOR_UNAVAILABLE")
                self.assertEqual(hashlib.sha256(pcb_file.read_bytes()).hexdigest(), before)
                allowed = services.run_selective_fix(
                    board, finding_ids=[target], request_id="p03-allow",
                    allow_unvalidated_write=True)
            st = {r["finding_id"]: r["status"]
                  for r in allowed["boards"][0]["results"]}
            self.assertEqual(st[target], "APPLIED_UNVERIFIED_FORMAT")
            self.assertEqual(allowed["boards"][0]["format_validation"],
                             "unvalidated-explicit-opt-in")

    def test_cli_missing_validator_exit_nonzero(self) -> None:
        import io
        import shutil
        import tempfile
        from contextlib import redirect_stdout
        from unittest import mock

        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as td:
            board = Path(td) / "usb_hub_board"
            shutil.copytree(root / "samples/usb_hub_board", board)
            findings = services.list_findings(board)["boards"][0]["findings"]
            target = next(f["finding_id"] for f in findings
                          if f["fixable"] and f["module"] == "M2")
            with mock.patch("layout_polish.bridge.lceda_cli.LcedaCli",
                            side_effect=FileNotFoundError("no cli")):
                with redirect_stdout(io.StringIO()):
                    rc = cli.main(["selective-fix", str(board),
                                   "--finding-ids", target])
            self.assertEqual(rc, 1)


class P01ExecutionTokenTests(unittest.TestCase):
    def test_token_tamper_expiry_and_binding(self) -> None:
        from layout_polish.execution_token import issue_token, verify_token
        binding = {"kind": "chamfer", "fingerprint": "abc", "opts": {"a": 1}}
        tok = issue_token(binding, now=1000.0)
        self.assertEqual(verify_token(tok, binding, now=1001.0), (True, ""))
        self.assertEqual(verify_token(tok, {**binding, "opts": {"a": 2}},
                                      now=1001.0)[1], "AUTHORIZATION_STALE")
        self.assertEqual(verify_token(tok[:-2] + "xx", binding, now=1001.0)[1],
                         "AUTHORIZATION_TOKEN_INVALID")
        self.assertEqual(verify_token(tok, binding, now=1000.0 + 1801)[1],
                         "AUTHORIZATION_TOKEN_EXPIRED")
        self.assertEqual(verify_token(None, binding)[1],
                         "AUTHORIZATION_TOKEN_MISSING")

    def test_selective_preview_token_binds_execution(self) -> None:
        import hashlib
        import shutil
        import tempfile

        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as td:
            board = Path(td) / "usb_hub_board"
            shutil.copytree(root / "samples/usb_hub_board", board)
            findings = services.list_findings(board)["boards"][0]["findings"]
            target = next(f["finding_id"] for f in findings
                          if f["fixable"] and f["module"] == "M2")
            preview = services.run_selective_fix(
                board, finding_ids=[target], dry_run=True, request_id="p01-prev", allow_unvalidated_write=True)
            token = preview["execution_token"]
            pcb_file = board / "pcb/PCB1.epcb2"
            before = hashlib.sha256(pcb_file.read_bytes()).hexdigest()
            # No token + required -> refusal, zero writes
            refused = services.run_selective_fix(
                board, finding_ids=[target], request_id="p01-notok",
                validate=False, allow_unvalidated_write=True,
                require_execution_token=True)
            self.assertEqual(refused["error_code"], "AUTHORIZATION_TOKEN_MISSING")
            self.assertEqual(hashlib.sha256(pcb_file.read_bytes()).hexdigest(), before)
            # Finding set changed -> stale
            stale = services.run_selective_fix(
                board, finding_ids=[target], skip_ids=[target],
                request_id="p01-stale", validate=False,
                allow_unvalidated_write=True, execution_token=token,
                require_execution_token=True)
            self.assertEqual(stale["error_code"], "AUTHORIZATION_STALE")
            self.assertEqual(hashlib.sha256(pcb_file.read_bytes()).hexdigest(), before)
            # Exact approved execution proceeds
            done = services.run_selective_fix(
                board, finding_ids=[target], request_id="p01-ok",
                validate=False, allow_unvalidated_write=True,
                execution_token=token, require_execution_token=True)
            self.assertTrue(done["boards"][0]["ok"], done)
            # Replay after write: persistent cross-process nonce registry rejects
            # the consumed token before binding check (unified with Studio apply).
            replay = services.run_selective_fix(
                board, finding_ids=[target], request_id="p01-replay",
                validate=False, allow_unvalidated_write=True,
                execution_token=token, require_execution_token=True)
            self.assertEqual(replay["error_code"], "AUTHORIZATION_TOKEN_REPLAYED")

    def test_bulk_preview_then_project_change_refused(self) -> None:
        import hashlib
        import shutil
        import tempfile

        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as td:
            board = Path(td) / "usb_hub_board"
            shutil.copytree(root / "samples/usb_hub_board", board)
            preview = services.run_chamfer(board, dry_run=True)
            token = preview["execution_token"]
            pcb_file = board / "pcb/PCB1.epcb2"
            with open(pcb_file, "ab") as fh:
                fh.write(b"\n")
            changed = hashlib.sha256(pcb_file.read_bytes()).hexdigest()
            refused = services.run_chamfer(
                board, dry_run=False, validate=False,
                execution_token=token, require_execution_token=True)
            self.assertEqual(refused["error_code"], "AUTHORIZATION_STALE")
            self.assertEqual(hashlib.sha256(pcb_file.read_bytes()).hexdigest(), changed)


class P06MailboxGateTests(unittest.TestCase):
    def _backend(self, td: str):
        from layout_polish.server.app import BridgeBackend
        return BridgeBackend(live_snapshot_dir=Path(td) / "snap",
                             env_path=Path(td) / ".env",
                             report_dir=Path(td) / "reports")

    def _ops(self, backend, pcb_uuid="pcb-1", snapshot_id="snap-1", register=True,
             token=True):
        import uuid

        from layout_polish.execution_token import issue_token
        from layout_polish.optimizers.canvas_ops import canvas_ops_payload_hash
        ops = {"batch_id": uuid.uuid4().hex, "pcb_uuid": pcb_uuid,
               "total_ops": 1, "modify_attributes": [], "create_strings": [],
               "create_lines": [], "modify_lines": [], "create_vias": []}
        ops["payload_hash"] = canvas_ops_payload_hash(ops)
        if register:
            backend.live_state_store.register_batch(
                ops["batch_id"], pcb_uuid, ops["payload_hash"],
                snapshot_id=snapshot_id)
        if token:
            ops["execution_token"] = issue_token({
                "kind": "live-link-apply", "pcb_uuid": pcb_uuid,
                "batch_id": ops["batch_id"], "ops_hash": ops["payload_hash"],
                "snapshot_id": snapshot_id})
        return ops

    def _submit(self, backend, ops, pcb_uuid="pcb-1", snapshot_id="snap-1"):
        import uuid
        return backend.live_link_submit_apply({
            "request_id": uuid.uuid4().hex, "kind": "apply",
            "pcb_uuid": pcb_uuid, "snapshot_id": snapshot_id,
            "canvas_ops": ops, "command": "silkscreen"})

    def test_unregistered_or_tokenless_ops_refused(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            backend = self._backend(td)
            with self.assertRaises(ValueError) as ctx:
                self._submit(backend, self._ops(backend, register=False))
            self.assertIn("AUTHORIZATION_STALE", str(ctx.exception))
            with self.assertRaises(ValueError) as ctx:
                self._submit(backend, self._ops(backend, token=False))
            self.assertIn("AUTHORIZATION_TOKEN_MISSING", str(ctx.exception))
            # Tampered ops after registration: hash mismatch
            ops = self._ops(backend)
            ops["total_ops"] = 99
            with self.assertRaises(ValueError) as ctx:
                self._submit(backend, ops)
            self.assertIn("payload_hash", str(ctx.exception))
            # Wrong board
            with self.assertRaises(ValueError):
                self._submit(backend, self._ops(backend), pcb_uuid="other")
            # Legit preview-issued ops queue fine
            rec = self._submit(backend, self._ops(backend))
            self.assertEqual(rec["request"]["status"], "queued")
            self.assertIn("expires_at", rec["request"])

    def test_expired_request_voided_on_poll(self) -> None:
        import tempfile
        import time

        from layout_polish.server.live_link import LiveLinkStore
        with tempfile.TemporaryDirectory() as td:
            store = LiveLinkStore(base_dir=Path(td))
            rec = store.submit_request(request_id="a" * 32, kind="locate",
                                       pcb_uuid="pcb-1", x=1.0, y=2.0)
            # Force expiry
            store._state["requests"][rec["request_id"]]["expires_at"] = time.time() - 1
            self.assertEqual(store.poll_requests("pcb-1"), [])
            self.assertEqual(store.get_request(rec["request_id"])["status"], "void")


class P0AuditFixRegressionTests(unittest.TestCase):
    def test_bulk_allow_unvalidated_write_opt_in_downgrades(self) -> None:
        import hashlib
        import shutil
        import tempfile
        from unittest import mock

        from layout_polish.parser.epcb2_writer import Epcb2ValidationError

        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as td:
            board = Path(td) / "usb_hub_board"
            shutil.copytree(root / "samples/usb_hub_board", board)
            pcb_file = board / "pcb/PCB1.epcb2"
            before = hashlib.sha256(pcb_file.read_bytes()).hexdigest()

            err = FileNotFoundError("no cli")
            with mock.patch("layout_polish.bridge.lceda_cli.LcedaCli.discover_executable", side_effect=err):
                with self.assertRaises(Epcb2ValidationError) as ctx:
                    services.run_chamfer(board, dry_run=False, validate=True)
                self.assertEqual(ctx.exception.code, "LCEDA_NOT_FOUND")
                self.assertEqual(hashlib.sha256(pcb_file.read_bytes()).hexdigest(), before)

                res = services.run_chamfer(
                    board, dry_run=False, validate=True, allow_unvalidated_write=True
                )
            self.assertEqual(res.get("format_validation"), "unvalidated-explicit-opt-in")
            self.assertTrue(res.get("notices"))
            self.assertNotEqual(hashlib.sha256(pcb_file.read_bytes()).hexdigest(), before)

    def test_studio_apply_propagates_board_level_blocked_refusal(self) -> None:
        import shutil
        import tempfile
        from unittest import mock

        from layout_polish.execution_token import token_nonce
        from layout_polish.server.app import BridgeBackend

        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            board = td_path / "usb_hub_board"
            shutil.copytree(root / "samples/usb_hub_board", board)
            backend = BridgeBackend(
                live_snapshot_dir=td_path / "snap",
                env_path=td_path / ".env",
                report_dir=td_path / "reports",
                studio_workspace_dir=td_path / "ws",
            )
            preview = backend.studio_preview({
                "project": str(board),
                "command": "gnd-vias",
                "options": {},
                "model": "rules",
                "pcb_index": 0,
            })
            token = preview["execution_token"]
            blocked_res = {
                "project": "usb_hub_board",
                "dry_run": False,
                "board_count": 1,
                "boards": [{
                    "pcb_title": "PCB1",
                    "status": "BLOCKED",
                    "error_code": "SCHEMATIC_PAIRING_UNVERIFIED",
                    "error": "多板工程该板未配对到自己的原理图，拒绝写入",
                }],
            }
            orig_execute = backend.execute

            def _fake_exec(cmd, proj, opts, *, dry_run, **kw):
                if dry_run:
                    return orig_execute(cmd, proj, opts, dry_run=True, **kw)
                return blocked_res

            with mock.patch.object(backend, "execute", side_effect=_fake_exec):
                applied = backend.studio_apply({
                    "project": str(board),
                    "command": "gnd-vias",
                    "options": {},
                    "model": "rules",
                    "pcb_index": 0,
                    "execution_token": token,
                })
            self.assertFalse(applied["ok"])
            self.assertEqual(applied["error_code"], "SCHEMATIC_PAIRING_UNVERIFIED")
            self.assertNotIn(token_nonce(token), backend._used_token_nonces)


if __name__ == "__main__":
    unittest.main()
