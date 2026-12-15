"""Phase 3 Batch 2 tests: multi-entry state consistency & unified ExecutionState.

Covers all 8 acceptance scenarios from Phase 2 §3.3 (offline only; all disk writes
run inside TemporaryDirectory copies of sample boards with isolated lease & audit dirs).
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish import approvals, cli, services  # noqa: E402
from layout_polish.audit_log import AuditLog  # noqa: E402
from layout_polish.execution_state import ExecutionState, normalize_execution_state  # noqa: E402
from layout_polish.execution_token import fingerprint_paths  # noqa: E402
from layout_polish.mcp_server import McpServer  # noqa: E402
from layout_polish.parser.epcb2_writer import Epcb2Writer  # noqa: E402
from layout_polish.parser.eprj3_loader import _PARSE_CACHE, invalidate_parse_cache, load_eprj3_project, load_pcb_file  # noqa: E402
from layout_polish.selective import collect_findings  # noqa: E402
from layout_polish.server.app import BridgeBackend, create_server  # noqa: E402
from layout_polish.server.lifecycle import TOKEN_HEADER  # noqa: E402
from layout_polish.server.live_state import reconcile_evidence_hash  # noqa: E402
from layout_polish.studio.workspace import StudioWorkspaceManager  # noqa: E402
from layout_polish.write_lease import acquire_lease, inspect_lease  # noqa: E402
from tests.test_live_canvas import _http_request, _pack_eprj3_to_epro2_b64  # noqa: E402

SAMPLES = ROOT / "samples"


def _cli_json(argv: list[str]) -> tuple[int, dict]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli.main(argv)
    return rc, json.loads((out.getvalue().strip() or err.getvalue().strip()))


def _mcp_call(tool_name: str, arguments: dict) -> dict:
    resp = McpServer().handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool_name, "arguments": arguments}})
    assert resp is not None and "result" in resp, resp
    return json.loads(resp["result"]["content"][0]["text"])


def _mcp_approved_write(tool_name: str, token: str, preview_arguments: dict) -> dict:
    created = approvals.create_operation(
        tool_name, preview_arguments, {"execution_token": token},
    )
    approvals.approve_operation(created["operation_id"], approver="test")
    return _mcp_call("execute_approved_operation", {"operation_id": created["operation_id"]})


def _is_ok(res: dict) -> bool:
    return res.get("ok") is not False and not res.get("error_code")


class MultiEntryConsistencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.td = Path(self._td.name)
        self.addCleanup(self._td.cleanup)
        self._old_env = {
            k: os.environ.get(k)
            for k in ("LAYOUT_POLISH_LEASE_DIR", "LAYOUT_POLISH_AUDIT_DIR", "LAYOUT_POLISH_APPROVAL_DIR")
        }
        os.environ["LAYOUT_POLISH_LEASE_DIR"] = str(self.td / "leases")
        os.environ["LAYOUT_POLISH_AUDIT_DIR"] = str(self.td / "audit")
        os.environ["LAYOUT_POLISH_APPROVAL_DIR"] = str(self.td / "approvals")

        def _cleanup() -> None:
            for k, v in self._old_env.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
            services._SELECTIVE_RESULT_REGISTRY.clear()
            invalidate_parse_cache()

        self.addCleanup(_cleanup)

    def _copy_board(self, name: str = "usb_hub_board", alias: str | None = None) -> tuple[Path, Path]:
        dest = self.td / (alias or name)
        shutil.copytree(SAMPLES / name, dest)
        return dest, next(iter(sorted((dest / "pcb").glob("*.epcb2"))))

    def _fixable_ids(self, board: Path, module: str = "M2") -> list[str]:
        proj = load_eprj3_project(board)
        ids = [f.finding_id for f in collect_findings(proj.pcbs[0], proj.schematic).findings if f.module == module and f.fixable]
        self.assertGreaterEqual(len(ids), 1)
        return ids

    def _make_backup(self, board: Path, pcb_file: Path, tag: str = "20261213_100000_000001") -> Path:
        bdir = board / ".layout_polish_backups"
        bdir.mkdir(parents=True, exist_ok=True)
        bak = bdir / f"{pcb_file.stem}_{tag}.epcb2.bak"
        bak.write_bytes(pcb_file.read_bytes())
        return bak

    def _make_backend(self, tag: str = "b1") -> BridgeBackend:
        return BridgeBackend(
            samples_dirs=[SAMPLES], studio_workspace_dir=self.td / f"ws_{tag}",
            live_snapshot_dir=self.td / f"live_{tag}", report_dir=self.td / f"rep_{tag}",
            audit_dir=self.td / "audit",
        )

    def test_01_expected_fingerprint_drift_rejected_across_entrypoints(self) -> None:
        board, pcb_file = self._copy_board()
        fid, base_fp, bak = self._fixable_ids(board, "M2")[0], fingerprint_paths([pcb_file]), self._make_backup(board, pcb_file)
        backend = self._make_backend()
        prev = backend.studio_preview({"command": "selective-fix", "project": str(board), "options": {"finding_ids": [fid], "allow_unvalidated_write": True}})
        self.assertTrue(prev["ok"] and prev["baseline_fingerprint"] == base_fp, prev)
        sel_tok = prev["execution_token"]
        silk_tok = services.run_silkscreen(board, dry_run=True)["execution_token"]
        ch_tok = services.run_chamfer(board, dry_run=True)["execution_token"]

        mutated = pcb_file.read_bytes() + b"\n"
        pcb_file.write_bytes(mutated)
        self.assertNotEqual(fingerprint_paths([pcb_file]), base_fp)

        with mock.patch("layout_polish.studio.workspace.detect_open_eda_sessions", return_value=[]):
            rc_sel, cli_sel = _cli_json(["selective-fix", str(board), "--finding-ids", fid, "--execution-token", sel_tok, "--expected-fingerprint", base_fp, "--no-validate", "--allow-unvalidated-write"])
            rc_silk, cli_silk = _cli_json(["silkscreen", str(board), "--execution-token", silk_tok, "--expected-fingerprint", base_fp, "--no-validate"])
            mcp_sel = _mcp_approved_write("run_selective_fix", sel_tok, {"project": str(board), "finding_ids": [fid], "expected_fingerprint": base_fp, "dry_run": True, "validate": False, "allow_unvalidated_write": True})
            mcp_ch = _mcp_approved_write("chamfer_tracks", ch_tok, {"project": str(board), "expected_fingerprint": base_fp, "dry_run": True, "validate": False})
            st_apply = backend.studio_apply({"command": "selective-fix", "project": str(board), "execution_token": sel_tok, "options": {"finding_ids": [fid], "allow_unvalidated_write": True, "expected_fingerprint": base_fp}})
            st_restore = backend.studio_restore_snapshot({"project": str(board), "snapshot_id": bak.name, "expected_fingerprint": base_fp})

        self.assertTrue(rc_sel != 0 and rc_silk != 0)
        for label, res in (("cli-sel", cli_sel), ("cli-silk", cli_silk), ("mcp-sel", mcp_sel), ("mcp-ch", mcp_ch), ("studio-apply", st_apply), ("studio-restore", st_restore)):
            self.assertEqual((res.get("ok"), res.get("error_code")), (False, "PCB_CHANGED"), f"{label}: {res}")
        self.assertEqual(pcb_file.read_bytes(), mutated)
        tools_resp = McpServer().handle_message({"jsonrpc": "2.0", "id": 9, "method": "tools/list", "params": {}})
        self.assertEqual(len(tools_resp["result"]["tools"]), 21)

    def test_02_cross_process_write_lease_blocks_concurrent_entries(self) -> None:
        board, pcb_file = self._copy_board()
        fid, bak, orig_bytes = self._fixable_ids(board, "M2")[0], self._make_backup(board, pcb_file), pcb_file.read_bytes()
        base_fp = fingerprint_paths([pcb_file])
        holder = (
            "import sys; from layout_polish.write_lease import acquire_lease; "
            "lease = acquire_lease(sys.argv[1], holder='child-proc', ttl_seconds=60); "
            "print('LOCKED', flush=True); sys.stdin.readline(); lease.release()"
        )
        with subprocess.Popen(
            [sys.executable, "-c", holder, str(pcb_file.resolve())],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=dict(os.environ, PYTHONPATH=str(SRC)),
        ) as proc:
            try:
                line = proc.stdout.readline().strip() if proc.stdout else ""
                if line != "LOCKED":
                    self.fail(f"child failed to lock ({line!r}): {proc.stderr.read() if proc.stderr else ''}")
                ws, audit_log = StudioWorkspaceManager(workspace_dir=self.td / "ws_lock"), AuditLog(self.td / "audit")
                with mock.patch("layout_polish.studio.workspace.detect_open_eda_sessions", return_value=[]):
                    results = [
                        ("sel", services.run_selective_fix(board, finding_ids=[fid], dry_run=False, validate=False, allow_unvalidated_write=True, audit_log=audit_log)),
                        ("silk", services.run_silkscreen(board, dry_run=False, validate=False, audit_log=audit_log)),
                        ("restore", ws.restore_snapshot(board, bak.name, audit_log=audit_log)),
                        ("reconcile", services.reconcile_project_state(board, confirmed_by="qa", expected_fingerprint=base_fp, audit_log=audit_log)),
                    ]
                snap = services.get_project_state_snapshot(board, audit_log=audit_log)
                self.assertEqual((snap["lease_state"], snap["canonical_state"]), ("ACTIVE", ExecutionState.APPLYING.value))
                for label, res in results:
                    self.assertEqual((res.get("ok"), res.get("error_code")), (False, "WRITE_LEASE_BUSY"), f"{label}: {res}")
                self.assertEqual(pcb_file.read_bytes(), orig_bytes)
            finally:
                if proc.stdin:
                    proc.stdin.write("unlock\n")
                    proc.stdin.flush()
                proc.wait(timeout=15)

        with mock.patch("layout_polish.studio.workspace.detect_open_eda_sessions", return_value=[]):
            ok_rest = StudioWorkspaceManager(workspace_dir=self.td / "ws_lock").restore_snapshot(board, bak.name, audit_log=AuditLog(self.td / "audit"))
        self.assertTrue(ok_rest["ok"] and ok_rest["canonical_state"] == ExecutionState.APPLIED_VERIFIED.value, ok_rest)

    def test_03_expired_lease_never_auto_takeover_until_reconciled(self) -> None:
        board, pcb_file = self._copy_board()
        fid, bak, orig_bytes = self._fixable_ids(board, "M2")[0], self._make_backup(board, pcb_file), pcb_file.read_bytes()
        base_fp, audit_log = fingerprint_paths([pcb_file]), AuditLog(self.td / "audit")
        acquire_lease(str(pcb_file.resolve()), holder="crashed-writer", ttl_seconds=-1)
        ws = StudioWorkspaceManager(workspace_dir=self.td / "ws_exp")
        with mock.patch("layout_polish.studio.workspace.detect_open_eda_sessions", return_value=[]):
            blocked = (
                services.run_selective_fix(board, finding_ids=[fid], dry_run=False, validate=False, allow_unvalidated_write=True, audit_log=audit_log),
                services.run_chamfer(board, dry_run=False, validate=False, audit_log=audit_log),
                ws.restore_snapshot(board, bak.name, audit_log=audit_log),
            )
        for res in blocked:
            self.assertEqual((res["ok"], res["error_code"], bool(res.get("reconcile_required"))), (False, "WRITE_LEASE_EXPIRED_STATE_UNKNOWN", True))
        self.assertEqual(pcb_file.read_bytes(), orig_bytes)

        snap = services.get_project_state_snapshot(board, audit_log=audit_log)
        self.assertEqual((snap["canonical_state"], snap["lease_state"], snap["reconcile_required"]), ("STATE_UNKNOWN", "EXPIRED_UNKNOWN", True))

        blocked_audit = self.td / "audit_is_file"
        blocked_audit.write_text("block", encoding="utf-8")
        self.assertEqual(services.reconcile_project_state(board, confirmed_by="", expected_fingerprint=base_fp, audit_log=audit_log)["error_code"], "RECONCILE_REJECTED")
        self.assertEqual(services.reconcile_project_state(board, confirmed_by="qa", expected_fingerprint="deadbeef", audit_log=audit_log)["error_code"], "RECONCILE_FINGERPRINT_MISMATCH")
        self.assertEqual(services.reconcile_project_state(board, confirmed_by="qa", expected_fingerprint=base_fp, audit_log=blocked_audit)["error_code"], "AUDIT_LOG_UNAVAILABLE")
        self.assertEqual(inspect_lease(str(pcb_file.resolve()))["lease_state"], "EXPIRED_UNKNOWN")

        rc, rec = _cli_json(["reconcile", str(board), "--confirmed-by", "qa-eng", "--expected-fingerprint", base_fp, "--note", "verified"])
        self.assertEqual((rc, rec["ok"], rec["cleared_lease"], rec["reconcile_required"], rec["canonical_state"]), (0, True, True, False, "APPLIED_VERIFIED"))
        after_snap = services.get_project_state_snapshot(board, audit_log=audit_log)
        self.assertEqual((after_snap["lease_state"], after_snap["reconcile_required"]), ("NONE", False))
        self.assertTrue(_is_ok(services.run_selective_fix(board, finding_ids=[fid], dry_run=False, validate=False, allow_unvalidated_write=True, audit_log=audit_log)))

    def test_04_cross_process_request_id_idempotency_and_param_conflict(self) -> None:
        board, pcb_file = self._copy_board()
        fid, audit_log = self._fixable_ids(board, "M2")[0], AuditLog(self.td / "audit")
        first = services.run_selective_fix(board, finding_ids=[fid], request_id="req-sel-1", dry_run=False, validate=False, allow_unvalidated_write=True, audit_log=audit_log)
        self.assertTrue(_is_ok(first), first)
        after_bytes = pcb_file.read_bytes()

        services._SELECTIVE_RESULT_REGISTRY.clear()
        replay = services.run_selective_fix(board, finding_ids=[fid], request_id="req-sel-1", dry_run=False, validate=False, allow_unvalidated_write=True, audit_log=audit_log)
        self.assertTrue(_is_ok(replay) and replay.get("idempotent_replay"), replay)
        c1 = services.run_selective_fix(board, finding_ids=["other-finding"], request_id="req-sel-1", dry_run=False, validate=False, allow_unvalidated_write=True, audit_log=audit_log)
        c2 = services.run_selective_fix(board, select_all_fixable=True, request_id="req-sel-1", dry_run=False, validate=False, allow_unvalidated_write=True, audit_log=audit_log)
        self.assertEqual((c1["error_code"], c2["error_code"], pcb_file.read_bytes()), ("REQUEST_ID_CONFLICT", "REQUEST_ID_CONFLICT", after_bytes))

        b2, pcb2 = self._copy_board(alias="usb_hub_bulk")
        ch1 = services.run_chamfer(b2, chamfer_mil=10.0, request_id="req-ch-1", dry_run=False, validate=False, audit_log=audit_log)
        self.assertTrue(_is_ok(ch1), ch1)
        ch_bytes = pcb2.read_bytes()
        self.assertTrue(services.run_chamfer(b2, chamfer_mil=10.0, request_id="req-ch-1", dry_run=False, validate=False, audit_log=audit_log).get("idempotent_replay"))
        ch_conf = services.run_chamfer(b2, chamfer_mil=25.0, request_id="req-ch-1", dry_run=False, validate=False, audit_log=audit_log)
        self.assertEqual((ch_conf["ok"], ch_conf["error_code"], pcb2.read_bytes()), (False, "REQUEST_ID_CONFLICT", ch_bytes))

    def test_05_cross_process_token_nonce_replay_blocked(self) -> None:
        board, pcb_file = self._copy_board()
        orig_bytes = pcb_file.read_bytes()
        fid, b1 = self._fixable_ids(board, "M2")[0], self._make_backend("s1")
        sel_opts = {"finding_ids": [fid], "allow_unvalidated_write": True}
        tok = b1.studio_preview({"command": "selective-fix", "project": str(board), "options": sel_opts})["execution_token"]
        with mock.patch("layout_polish.bridge.lceda_cli.LcedaCli.discover_executable", side_effect=FileNotFoundError("no eda")):
            applied = b1.studio_apply({"command": "selective-fix", "project": str(board), "options": sel_opts, "execution_token": tok})
        self.assertTrue(applied["ok"], applied)
        after_bytes = pcb_file.read_bytes()

        # Even if PCB is restored to original fingerprint, cross-process nonce blocks replay everywhere
        pcb_file.write_bytes(orig_bytes)
        b1._used_token_nonces.clear()
        b2 = self._make_backend("s2")
        rep_studio = b2.studio_apply({"command": "selective-fix", "project": str(board), "options": sel_opts, "execution_token": tok})
        rc_cli, rep_cli = _cli_json(["selective-fix", str(board), "--finding-ids", fid, "--execution-token", tok, "--no-validate", "--allow-unvalidated-write"])
        rep_mcp = _mcp_approved_write("run_selective_fix", tok, {"project": str(board), "finding_ids": [fid], "dry_run": True, "validate": False, "allow_unvalidated_write": True})
        self.assertNotEqual(rc_cli, 0)
        for label, res in (("studio", rep_studio), ("cli", rep_cli), ("mcp", rep_mcp)):
            self.assertEqual((res.get("ok"), res.get("error_code")), (False, "AUTHORIZATION_TOKEN_REPLAYED"), f"{label}: {res}")
        self.assertEqual(pcb_file.read_bytes(), orig_bytes)
        self.assertNotEqual(after_bytes, orig_bytes)

        b_bulk, _ = self._copy_board(alias="usb_silk_tok")
        stok = services.run_silkscreen(b_bulk, dry_run=True)["execution_token"]
        self.assertTrue(_is_ok(services.run_silkscreen(b_bulk, dry_run=False, validate=False, execution_token=stok, require_execution_token=True)))
        s2 = services.run_silkscreen(b_bulk, dry_run=False, validate=False, execution_token=stok, require_execution_token=True)
        self.assertEqual((s2["ok"], s2["error_code"]), (False, "AUTHORIZATION_TOKEN_REPLAYED"))

    def test_06_audit_failure_releases_lease_and_claim(self) -> None:
        board, pcb_file = self._copy_board()
        fid, blocked = self._fixable_ids(board, "M2")[0], self.td / "unwritable_audit"
        blocked.write_text("file-blocking-dir", encoding="utf-8")

        f_sel = services.run_selective_fix(board, finding_ids=[fid], request_id="req-r-sel", dry_run=False, validate=False, allow_unvalidated_write=True, audit_log=blocked)
        f_ch = services.run_chamfer(board, request_id="req-r-ch", dry_run=False, validate=False, audit_log=blocked)
        self.assertEqual((f_sel["error_code"], f_ch["error_code"]), ("AUDIT_LOG_UNAVAILABLE", "AUDIT_LOG_UNAVAILABLE"))
        self.assertEqual(inspect_lease(str(pcb_file.resolve()))["lease_state"], "NONE")

        good = AuditLog(self.td / "good_audit")
        self.assertTrue(_is_ok(services.run_selective_fix(board, finding_ids=[fid], request_id="req-r-sel", dry_run=False, validate=False, allow_unvalidated_write=True, audit_log=good)))
        self.assertTrue(_is_ok(services.run_chamfer(board, request_id="req-r-ch", dry_run=False, validate=False, audit_log=good)))

    def test_07_rollback_and_state_unknown_reconcile_closure(self) -> None:
        for raw, kw, expected in (
            ("PREVIEW", {}, "PENDING"), ("queued", {}, "PENDING"), ("STARTED", {}, "VALIDATING"),
            ("dispatched", {}, "APPLYING"), ("APPLIED_UNVERIFIED_FORMAT", {}, "APPLIED"), ("PARTIAL_SUCCESS", {}, "APPLIED"),
            ("COMMITTED", {}, "APPLIED_VERIFIED"), ("RESTORED_VERIFIED", {}, "APPLIED_VERIFIED"),
            ("done", {"ok": True}, "APPLIED_VERIFIED"), ("done", {"ok": False}, "FAILED"), ("FAILED_NO_CHANGES", {}, "FAILED"),
            ("ROLLBACK_VERIFIED", {}, "ROLLED_BACK"), ("PARTIAL_FAILURE_ROLLED_BACK", {}, "ROLLED_BACK"),
            ("WRITE_LEASE_EXPIRED_STATE_UNKNOWN", {}, "STATE_UNKNOWN"), ("", {}, "STATE_UNKNOWN"), ("UNMAPPED_XYZ", {}, "STATE_UNKNOWN"),
        ):
            self.assertEqual(normalize_execution_state(raw, **kw), expected, raw)

        # (a) Mid-batch failure (batch 1 commits M2, batch 2 fails M3) -> auto-rollback -> ROLLED_BACK
        b_rb, pcb_rb = self._copy_board(alias="usb_rb")
        pair_rb = [self._fixable_ids(b_rb, "M2")[0], self._fixable_ids(b_rb, "M3")[0]]
        orig_rb, orig_commit = pcb_rb.read_bytes(), Epcb2Writer.commit
        calls_rb = {"n": 0}

        def _fail_second_rb(self_w, *a, **k):
            calls_rb["n"] += 1
            if calls_rb["n"] >= 2:
                raise RuntimeError("injected batch-2 failure")
            return orig_commit(self_w, *a, **k)

        with mock.patch.object(Epcb2Writer, "commit", _fail_second_rb):
            rb = services.run_selective_fix(b_rb, finding_ids=pair_rb, dry_run=False, validate=False, allow_unvalidated_write=True, audit_log=AuditLog(self.td / "audit"))
        self.assertEqual((rb["ok"], rb["error_code"], rb["canonical_state"], pcb_rb.read_bytes()), (False, "PARTIAL_FAILURE_ROLLED_BACK", "ROLLED_BACK", orig_rb))

        # (b) Forced rollback failure -> STATE_UNKNOWN -> HTTP GET /api/state/snapshot & POST /api/state/reconcile
        board, pcb_file = self._copy_board(alias="usb_unknown")
        pair_u = [self._fixable_ids(board, "M2")[0], self._fixable_ids(board, "M3")[0]]
        orig_bytes, bak, backend = pcb_file.read_bytes(), self._make_backup(board, pcb_file), self._make_backend("http")
        calls_u = {"n": 0}

        def _fail_second_u(self_w, *a, **k):
            calls_u["n"] += 1
            if calls_u["n"] >= 2:
                shutil.rmtree(pcb_file.parent / ".layout_polish_backups" / "txn_req-unk-1", ignore_errors=True)
                raise RuntimeError("injected batch-2 failure")
            return orig_commit(self_w, *a, **k)

        with mock.patch.object(Epcb2Writer, "commit", _fail_second_u):
            unk = services.run_selective_fix(board, finding_ids=pair_u, request_id="req-unk-1", dry_run=False, validate=False, allow_unvalidated_write=True, audit_log=backend.audit_log)
        self.assertEqual((unk["ok"], unk["error_code"], unk["canonical_state"], unk.get("reconcile_required")), (False, "STATE_UNKNOWN", "STATE_UNKNOWN", True))

        httpd = create_server("127.0.0.1", 0, backend=backend, write_state=False)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base, hdrs = f"http://127.0.0.1:{httpd.server_address[1]}", {TOKEN_HEADER: httpd.session_token}
        try:
            q = urllib.parse.urlencode({"project": str(board)})
            c1, _, r1 = _http_request(base, f"/api/state/snapshot?{q}", method="GET", headers=hdrs)
            snap1 = json.loads(r1.decode("utf-8"))
            self.assertEqual((c1, snap1["canonical_state"], snap1["reconcile_required"]), (200, "STATE_UNKNOWN", True))

            c2, _, r2 = _http_request(base, "/api/state/reconcile", method="POST", headers=hdrs, payload={
                "project": str(board), "confirmed_by": "qa-lead", "expected_fingerprint": snap1["current_fingerprint"],
                "restore_backup": bak.name, "note": "restored verified backup",
            })
            rec_http = json.loads(r2.decode("utf-8"))
            self.assertEqual((c2, rec_http["ok"], rec_http["canonical_state"], rec_http["reconcile_required"]), (200, True, "ROLLED_BACK", False))
            self.assertEqual(pcb_file.read_bytes(), orig_bytes)
            _, _, r3 = _http_request(base, f"/api/state/snapshot?{q}", method="GET", headers=hdrs)
            self.assertFalse(json.loads(r3.decode("utf-8"))["reconcile_required"])

            # (c) Live path regression via /api/state/snapshot & /api/state/reconcile
            ing0 = backend.upload_live_snapshot({"epro2_base64": _pack_eprj3_to_epro2_b64(SAMPLES / "usb_hub_board"), "project_name": "usb_live", "active_pcb_title": "PCB1"})
            pcb_uuid = ing0["active_pcb_uuid"]
            backend.live_state_store.register_batch("b-live-1", pcb_uuid, "ops-hash-1")
            backend.live_state_store.freeze(pcb_uuid, "b-live-1", "LIVE_ROLLBACK_FAILED")
            _, _, r_ls = _http_request(base, f"/api/state/snapshot?{urllib.parse.urlencode({'pcb_uuid': pcb_uuid})}", method="GET", headers=hdrs)
            self.assertEqual(json.loads(r_ls.decode("utf-8"))["canonical_state"], "STATE_UNKNOWN")
            time.sleep(0.02)
            # Upload a fresh post-freeze snapshot (force_new via mutated copy) so created_at > frozen.at
            b_live, pcb_live = self._copy_board(alias="usb_live_post")
            pcb_live.write_bytes(pcb_live.read_bytes() + b"\n")
            ing = backend.upload_live_snapshot({"epro2_base64": _pack_eprj3_to_epro2_b64(b_live), "project_name": "usb_live", "active_pcb_title": "PCB1"})
            ev = {
                "pcb_uuid": pcb_uuid, "batch_id": "b-live-1", "ops_hash": "ops-hash-1", "canvas_inventory_hash": "a" * 64,
                "snapshot_id": ing["snapshot_id"], "before_fingerprint": ing0["content_hash"], "after_fingerprint": ing["content_hash"],
            }
            ev["confirmation_receipt"] = {"confirmed_by": "live-eng", "batch_id": "b-live-1", "evidence_hash": reconcile_evidence_hash(ev), "expires_at": time.time() + 300}
            c_lr, _, r_lr = _http_request(base, "/api/state/reconcile", method="POST", headers=hdrs, payload={
                "pcb_uuid": pcb_uuid, "snapshot_id": ing["snapshot_id"], "confirmed_by": "live-eng", "state": "APPLIED_VERIFIED", "evidence": ev,
            })
            live_rec = json.loads(r_lr.decode("utf-8"))
            self.assertEqual((c_lr, live_rec["ok"], live_rec["canonical_state"]), (200, True, "APPLIED_VERIFIED"))
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_08_parse_cache_invalidation_and_snapshot_consistency(self) -> None:
        board, pcb_file = self._copy_board()
        bak, backend = self._make_backup(board, pcb_file), self._make_backend("cache")
        pcb0 = load_pcb_file(pcb_file)
        self.assertGreater(len(_PARSE_CACHE), 0)
        fp0 = services.get_project_state_snapshot(board, audit_log=backend.audit_log)["current_fingerprint"]
        self.assertEqual(backend.studio_geometry(str(board))["state_snapshot"]["current_fingerprint"], fp0)

        raw_text = pcb_file.read_text(encoding="utf-8")
        des0 = next(c.designator for c in pcb0.components.values() if f'"key":"Designator","value":"{c.designator}"' in raw_text and len(c.designator) >= 2)
        new_des = ("Z" if des0[0] != "Z" else "Q") + des0[1:]
        target_tok, replacement_tok = f'"key":"Designator","value":"{des0}"', f'"key":"Designator","value":"{new_des}"'
        st = pcb_file.stat()
        new_text = raw_text.replace(target_tok, replacement_tok, 1)
        self.assertEqual(len(new_text.encode("utf-8")), st.st_size)
        pcb_file.write_text(new_text, encoding="utf-8")
        os.utime(pcb_file, ns=(st.st_atime_ns, st.st_mtime_ns))

        self.assertIn(new_des, {c.designator for c in load_pcb_file(pcb_file).components.values()})
        fp1 = services.get_project_state_snapshot(board, audit_log=backend.audit_log)["current_fingerprint"]
        self.assertNotEqual(fp1, fp0)
        self.assertTrue(_is_ok(services.list_findings(board)) and _is_ok(services.build_audit_report(board)))
        geom1 = backend.studio_geometry(str(board))
        self.assertEqual(geom1["state_snapshot"]["current_fingerprint"], fp1)
        geom_des = {p.get("designator") for p in geom1["geometry"].get("pads", [])} | {d.get("designator") or d.get("text") for d in geom1["geometry"].get("silkscreen", {}).get("designators", [])}
        self.assertIn(new_des, geom_des)

        mutated_keys = [k for k in _PARSE_CACHE if k[0] == str(pcb_file.resolve())]
        with mock.patch("layout_polish.studio.workspace.detect_open_eda_sessions", return_value=[]):
            rest = StudioWorkspaceManager(workspace_dir=self.td / "ws_cache").restore_snapshot(board, bak.name, audit_log=backend.audit_log)
        self.assertTrue(rest["ok"], rest)
        self.assertTrue(all(k not in _PARSE_CACHE for k in mutated_keys))
        self.assertEqual(services.get_project_state_snapshot(board, audit_log=backend.audit_log)["current_fingerprint"], fp0)
        self.assertNotIn(new_des, {c.designator for c in load_pcb_file(pcb_file).components.values()})


if __name__ == "__main__":
    unittest.main()
