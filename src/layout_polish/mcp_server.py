"""Standard stdio JSON-RPC 2.0 MCP Server for LayoutPolish Agent (stdlib only).

Supports both newline-delimited JSON (NDJSON) and LSP-style ``Content-Length``
stdio framing, auto-mirroring the client's transport format. Exposes deterministic
PCB audit, safe dry-run-by-default writeback optimizers, SVG/HTML reporting,
remediation advice, validation, project discovery, and multi-step workflow execution.
"""

from __future__ import annotations

import argparse
import copy
import io
import json
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, BinaryIO

from layout_polish import __version__, approvals, services
from layout_polish.audit_log import AuditLog
from layout_polish.checkers.constraint_sheet import ConstraintSheetStore
from layout_polish.agent.eval_matrix import run_multi_model_eval
from layout_polish.agent.llm_client import (
    DEFAULT_VENDOR_PRESETS,
    RECOMMENDED_VENDOR,
    load_local_env,
    redact_secrets,
    resolve_endpoint,
    test_endpoint,
)
from layout_polish.parser.epro2_unpacker import unpack_epro2_with_manifest

JSONRPC_VERSION = "2.0"
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
MAX_CONTENT_LENGTH = 32 * 1024 * 1024  # 32 MiB safety cap

SERVER_INSTRUCTIONS = (
    "LayoutPolish Agent MCP Server for JLCEDA Pro (.eprj3 / .epcb2). "
    "Use audit_pcb for read-only M1-M5 checks; writeback tools "
    "(optimize_silkscreen, generate_pin_labels, chamfer_tracks, add_ground_vias, run_workflow_pipeline) "
    "default to dry_run=true. A dry-run/staged preview is queued for human approval and returns "
    "operation_id; after a human approves it via the local 'layout-polish approvals approve' CLI, "
    "call execute_approved_operation with only that operation_id. Direct dry_run=false calls are rejected."
)


class FramingParseError(ValueError):
    """Raised when an incoming stdio JSON-RPC frame cannot be parsed."""


def read_stdio_message(stream: BinaryIO) -> tuple[Any, str] | None:
    """Read one JSON-RPC message from ``stream`` (NDJSON or ``Content-Length`` framed)."""
    while True:
        first_line = stream.readline()
        if not first_line:
            return None
        stripped = first_line.strip()
        if not stripped:
            continue

        if stripped.startswith((b"{", b"[")):
            try:
                return json.loads(stripped.decode("utf-8")), "ndjson"
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise FramingParseError(f"Invalid JSON line: {exc}") from exc

        headers: dict[str, str] = {}
        line = first_line
        while line and line.strip():
            try:
                decoded = line.decode("ascii", errors="strict")
            except UnicodeDecodeError as exc:
                raise FramingParseError(f"Non-ASCII header line: {exc}") from exc
            if ":" not in decoded:
                raise FramingParseError(f"Malformed frame header: {decoded.strip()!r}")
            k, v = decoded.split(":", 1)
            headers[k.strip().lower()] = v.strip()
            line = stream.readline()

        if "content-length" not in headers:
            raise FramingParseError("Missing Content-Length header")
        try:
            length = int(headers["content-length"])
        except ValueError as exc:
            raise FramingParseError(f"Invalid Content-Length: {headers['content-length']!r}") from exc
        if length < 0 or length > MAX_CONTENT_LENGTH:
            raise FramingParseError(f"Content-Length out of range: {length}")

        body = stream.read(length)
        if len(body) < length:
            raise FramingParseError(f"Unexpected EOF: expected {length} bytes, got {len(body)}")
        try:
            return json.loads(body.decode("utf-8")), "content-length"
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise FramingParseError(f"Invalid JSON payload: {exc}") from exc


def write_stdio_message(stream: BinaryIO, payload: dict[str, Any], framing: str = "ndjson") -> None:
    """Serialize and flush one JSON-RPC message using either NDJSON or Content-Length framing."""
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if framing == "content-length":
        stream.write(f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw)
    else:
        stream.write(raw + b"\n")
    stream.flush()


def _schema(properties: dict[str, Any], required: tuple[str, ...] = ()) -> dict[str, Any]:
    out: dict[str, Any] = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        out["required"] = list(required)
    return out


def _tool(name: str, desc: str, props: dict[str, Any], *, required: tuple[str, ...] = (), read_only: bool = False) -> dict[str, Any]:
    return {
        "name": name,
        "description": desc,
        "annotations": {"readOnlyHint": read_only, "destructiveHint": False},
        "inputSchema": _schema(props, required=required),
    }


def _build_tool_definitions() -> list[dict[str, Any]]:
    p_proj = {"type": "string", "description": "Path to .eprj3 directory, .eprj3 manifest, or .epcb2 file."}
    p_lceda = {"type": "string", "description": "Optional path to lceda-pro executable."}
    p_vendor = {"type": "string", "default": "rules", "description": "Semantic backend: 'rules' (offline) or LLM vendor."}
    p_timeout = {"type": "integer", "default": 35, "description": "Timeout in seconds for optional LLM calls."}
    p_egress = {"type": "boolean", "default": False,
                "description": "Explicitly authorize sending project-derived data to a non-local model endpoint. Default false: unconfirmed egress falls back to offline rules and returns the egress manifest."}
    write_opts = {
        "dry_run": {"type": "boolean", "default": True, "description": "Preview without modifying disk (default: true)."},
        "validate": {"type": "boolean", "default": True, "description": "Run lceda-pro format validate gate after writeback."},
        "backup_dir": {"type": "string", "description": "Optional custom backup snapshot directory."},
        "lceda_bin": p_lceda,
        "execution_token": {"type": "string", "description": "Token issued by the dry-run preview; required for real writes (binds fingerprint/params/ops)."},
        "allow_unvalidated_write": {"type": "boolean", "default": False, "description": "Explicitly allow write without lceda-pro format validate (downgraded result)."},
        "expected_fingerprint": {"type": "string", "description": "Optional baseline fingerprint; aborts with PCB_CHANGED if disk changed since preview."},
        "request_id": {"type": "string", "description": "Optional cross-process idempotency key; reusing with different params fails with REQUEST_ID_CONFLICT."},
    }
    audit_thresh = {
        "max_decouple_mm": {"type": "number", "default": 5.0},
        "max_gnd_via_mm": {"type": "number", "default": 3.0},
        "max_skew_mm": {"type": ["number", "null"], "description": "Explicit skew override in mm; omit/null = per-protocol threshold"},
        "board_margin_mil": {"type": "number", "default": 8.0},
        "vendor": p_vendor,
        "timeout": p_timeout,
    }
    silk_margins = {
        "pad_margin_mil": {"type": "number", "default": 2.0},
        "silk_margin_mil": {"type": "number", "default": 2.0},
        "board_margin_mil": {"type": "number", "default": 8.0},
    }
    board_sel = {
        "pcb_index": {"type": "integer", "description": "Optional 0-based PCB index in a multi-PCB project."},
        "pcb_title": {"type": "string", "description": "Optional PCB title or stem to select."},
    }
    multilayer_and_constraints = {
        "multilayer_config": {"type": "string", "description": "Optional multilayer JSON config path (thresholds, support range, stitching window)."},
        "role_overrides": {"type": "string", "description": "Optional human layer-role override JSON path (validated against declared stackup)."},
        "constraint_sheets": {"type": "string", "description": "Optional datasheet constraint sheets ('bundled' or directory path; omitted = off)."},
        "user_constraints": {"type": "string", "description": "Optional user constraints JSON path (from constraint-sheets user-add)."},
        "resolution_log": {"type": "string", "description": "Optional conflict resolution log JSON path (from constraint-sheets resolve)."},
    }
    return [
        _tool(
            "audit_pcb",
            "Read-only 4+1 PCB audit (M1 silkscreen, M2 angles, M3 decoupling BFS, M4 diff pairs, M5 power/ground plane, plus M6 multilayer summary on 4+ layer boards).",
            {
                "project": p_proj, **audit_thresh, **board_sel, **multilayer_and_constraints,
                "allow_cloud_egress": p_egress,
                "aggregate": {"type": "boolean", "default": False, "description": "Optional: attach deterministic cross-module conflict and 7-class evidence correlation summary (0 LLM calls)."},
                "modules": {"type": "array", "items": {"type": "string"}, "description": "Optional requested module IDs (M1..M6, SCH, BOM, DS, CORR). Omitted = legacy full audit."},
            },
            required=("project",),
            read_only=True,
        ),
        _tool(
            "optimize_silkscreen",
            "M1 collision-free silkscreen auto-relayout with safe snapshot writeback (defaults to dry_run=true).",
            {
                "project": p_proj, **write_opts, **silk_margins,
                "min_font_size_mil": {"type": "number", "default": 31.5},
                "min_stroke_mil": {"type": "number", "default": 5.5},
                "target_font_size_mil": {"type": "number"},
                "target_stroke_mil": {"type": "number"},
                "allow_adaptive_font_shrink": {"type": "boolean", "default": True},
                "preferred_angle_deg": {
                    "type": "number",
                    "enum": [0, 90],
                    "description": "Optional unified silkscreen orientation in degrees (0 or 90; omit for auto-detect).",
                },
                "repack_all": {"type": "boolean", "default": False},
                "seed": {"type": "integer", "default": 42},
            },
            required=("project",),
        ),
        _tool(
            "generate_pin_labels",
            "M1 schematic/AI semantic header & interface pin silkscreen generator (defaults to dry_run=true).",
            {
                "project": p_proj, **write_opts, **silk_margins,
                "vendor": p_vendor, "timeout": p_timeout, "allow_cloud_egress": p_egress,
                "designators": {"type": "array", "items": {"type": "string"}},
                "font_size_mil": {"type": "number", "default": 35.0},
                "min_font_size_mil": {"type": "number", "default": 31.5},
                "stroke_width_mil": {"type": "number", "default": 6.0},
                "skip_existing": {"type": "boolean", "default": True},
            },
            required=("project",),
        ),
        _tool(
            "chamfer_tracks",
            "M2 safe 45-degree chamfer optimizer for right/acute corners with clearance pre-check (defaults to dry_run=true).",
            {
                "project": p_proj, **write_opts,
                "chamfer_mil": {"type": "number"},
                "min_chamfer_mil": {"type": "number", "default": 4.0},
                "min_clearance_mil": {"type": "number", "description": "Clearance threshold mil; omitted = design-rule/default resolution with source reported."},
                "include_acute": {"type": "boolean", "default": True},
            },
            required=("project",),
        ),
        _tool(
            "generate_report",
            "Generate standalone zero-CDN SVG/HTML redline diagnostic or before/after comparison report (supports multi-PCB projects).",
            {
                "project": p_proj,
                "out": {"type": "string", "description": "Output HTML path (defaults to temp report directory)."},
                "compare_after": {"type": "string", "description": "Optional post-optimization .eprj3/.epcb2 path."},
                **board_sel,
                "all_boards": {"type": "boolean", "description": "Generate reports for all boards in multi-PCB project."},
                **audit_thresh, "allow_cloud_egress": p_egress,
            },
            required=("project",),
        ),
        _tool(
            "advise_pcb",
            "Generate zero-hallucination M2-M5 engineering remediation advice from real audit output.",
            {
                "project": p_proj,
                "focus": {"type": "string", "enum": ["M2", "M3", "M4", "M5"], "default": "M3"},
                **board_sel, **audit_thresh, "allow_cloud_egress": p_egress,
                "context_packet": {"type": "boolean", "default": False, "description": "Optional: build task-scoped EngineeringContextPacket with chunking and traceability."},
                "max_chars": {"type": "integer", "description": "Max characters per context packet chunk (default 12000)."},
                "modules": {"type": "array", "items": {"type": "string"}, "description": "Optional module filter when building context packets."},
                "target_finding_ids": {"type": "array", "items": {"type": "string"}},
                "target_designators": {"type": "array", "items": {"type": "string"}},
                "target_nets": {"type": "array", "items": {"type": "string"}},
            },
            required=("project",),
            read_only=True,
        ),
        _tool(
            "validate_project",
            "Run official lceda-pro format validate on every .epcb2 board in the project.",
            {"project": p_proj, "lceda_bin": p_lceda},
            required=("project",),
            read_only=True,
        ),
        _tool(
            "discover_projects",
            "Discover candidate .eprj3 projects from open JLCEDA Pro sessions, extra paths, and samples.",
            {
                "include_sessions": {"type": "boolean", "default": True},
                "extra_paths": {"type": "array", "items": {"type": "string"}},
                "samples_dirs": {"type": "array", "items": {"type": "string"}},
                "lceda_bin": p_lceda,
            },
            read_only=True,
        ),
        _tool(
            "run_workflow_pipeline",
            "Execute a multi-step LayoutPolish pipeline or 9-stage resumable workflow (staged=true pauses at Stage 6 awaiting confirmation; resume=true resumes Stages 7-9); defaults to dry_run=true.",
            {
                "project": p_proj,
                "instruction": {"type": "string", "description": "Natural language or slash workflow plan."},
                "steps": {"type": "array", "description": "Explicit ordered list of step names or step objects."},
                **write_opts, **board_sel,
                "all_boards": {"type": "boolean"},
                "report_out": {"type": "string"},
                "vendor": p_vendor,
                "timeout": p_timeout,
                "allow_cloud_egress": p_egress,
                "stop_on_error": {"type": "boolean", "default": True},
                "staged": {"type": "boolean", "default": False, "description": "Use the 9-stage resumable workflow engine (pauses at Stage 6 until confirmed)."},
                "resume": {"type": "boolean", "default": False, "description": "Resume a Stage-6 paused workflow into Stages 7-9."},
                "workflow_id": {"type": "string", "description": "Checkpoint workflow_id required when resume=true."},
                "confirm": {"type": "boolean", "default": False, "description": "Explicit user confirmation required alongside execution_token for Stage 7 writes."},
                "modules": {"type": "array", "items": {"type": "string"}, "description": "Requested module IDs for staged workflow (e.g. ['M1','M2','M3'])."},
                "task_focus": {"type": "string", "description": "Coarse task focus for staged workflow (ALL, M1, POWER, DIFF, etc.)."},
                "selected_finding_ids": {"type": "array", "items": {"type": "string"}},
                "skip_ids": {"type": "array", "items": {"type": "string"}},
                "select_all_fixable": {"type": "boolean", "default": False},
                "read_only": {"type": "boolean", "default": False},
                "max_chars": {"type": "integer"},
                "checkpoint_dir": {"type": "string"},
                "constraint_sheets": {"type": "string"},
                "allow_unvalidated_write": {"type": "boolean", "default": False},
            },
            required=(),
        ),
        _tool(
            "unpack_project",
            "Unpack a JLCEDA Pro .epro2 cloud archive into a standard local .eprj3 directory (sanitized by default).",
            {
                "epro2": {"type": "string", "description": "Path to source .epro2 archive file."},
                "output": {"type": "string", "description": "Destination .eprj3 project directory."},
                "name": {"type": "string", "description": "Optional project name (defaults to output dir name)."},
                "sanitize": {"type": "boolean", "default": True, "description": "Strip identity metadata fail-closed (default: true; false = explicit retain-original, recorded)."},
                "sanitize_tier": {"type": "string", "enum": ["local", "sharing"], "default": "local", "description": "local keeps device models/BOM for audit; sharing also strips free text/silkscreen/device identity."},
            },
            required=("epro2", "output"),
        ),
        _tool(
            "add_ground_vias",
            "M3/M5 collision-safe nearby GND via placement for decoupling caps and power modules (defaults to dry_run=true).",
            {
                "project": p_proj, **write_opts, **board_sel,
                "max_gnd_via_mm": {"type": "number", "default": 3.0},
                "max_offset_mm": {"type": "number", "default": 1.6},
                "via_diameter_mil": {"type": "number"},
                "hole_diameter_mil": {"type": "number"},
                "min_clearance_mil": {"type": "number", "default": 6.0},
                "board_margin_mil": {"type": "number", "default": 15.0},
                "include_power_modules": {"type": "boolean", "default": True},
            },
            required=("project",),
        ),
        _tool(
            "test_model",
            "Probe OpenAI-compatible LLM endpoint connectivity without exposing any API key.",
            {
                "vendor": {"type": "string", "default": RECOMMENDED_VENDOR, "description": "Vendor preset name or 'llm' for .env config."},
                "timeout": {"type": "integer", "default": 20, "description": "Request timeout in seconds (default: 20)."},
                "allow_cloud_egress": p_egress,
            },
            read_only=True,
        ),
        _tool(
            "eval_models",
            "Read-only multi-vendor LLM benchmark matrix returning a secret-redacted evaluation report.",
            {
                "vendors": {"type": "array", "items": {"type": "string"}, "description": "Optional list of vendor preset names to evaluate."},
                "tasks": {"type": "array", "items": {"type": "string"}, "description": "Optional list of task IDs or categories."},
                "samples_dir": {"type": "string", "description": "Optional samples directory (defaults to repo samples/)."},
                "timeout": {"type": "integer", "default": 45, "description": "Per-request timeout in seconds (default: 45)."},
                "probe_local": {"type": "boolean", "default": True, "description": "Probe local Ollama endpoint before running."},
                "allow_cloud_egress": p_egress,
            },
            read_only=True,
        ),
        _tool(
            "tapeout_check",
            "Read-only lightweight three-way tapeout signoff (.esch2/.epcb2/BOM/CPL) with tri-state PASS/FAIL/UNMEASURED status (no Gerber parsing).",
            {
                "project": p_proj,
                "bom_path": {"type": "string", "description": "Optional external BOM CSV/TSV/JSON file path."},
                "cpl_path": {"type": "string", "description": "Optional CPL pick-and-place CSV/TSV/JSON file path."},
                **board_sel,
                "cpl_pos_tol_mm": {"type": "number", "default": 1.5, "description": "Max allowed CPL-to-pad offset in mm (default: 1.5)."},
                "rot_tol_deg": {"type": "number", "default": 5.0, "description": "Max allowed CPL rotation mismatch in deg (default: 5.0)."},
            },
            required=("project",),
            read_only=True,
        ),
        _tool(
            "schematic_check",
            "Read-only schematic-level audit (.esch2 as check subject: floating pins, dangling nets, pin-number sets, alias-aware sch/PCB net agreement, power-pin nets, unparseable R/C/L values) with PASS/WARN/FAIL/UNMEASURED status.",
            {
                "project": p_proj,
                **board_sel,
            },
            required=("project",),
            read_only=True,
        ),
        _tool(
            "bom_gate",
            "Read-only BOM gate (hard pre-tapeout gate: designator/quantity/value/MPN/DNP checks reusing tapeout three-way comparison; missing external BOM is UNMEASURED, never PASS on self-consistency).",
            {
                "project": p_proj,
                "bom_path": {"type": "string", "description": "Optional external BOM CSV/TSV/JSON file path."},
                "cpl_path": {"type": "string", "description": "Optional CPL pick-and-place CSV/TSV/JSON file path."},
                **board_sel,
                "require_bom": {"type": "boolean", "default": False, "description": "Upgrade missing external BOM from UNMEASURED to FAIL."},
                "strict": {"type": "boolean", "default": False, "description": "Upgrade PCB parts missing from CPL (G6) from WARN to FAIL."},
                "cpl_pos_tol_mm": {"type": "number", "default": 1.5, "description": "Max allowed CPL-to-pad offset in mm (default: 1.5)."},
                "rot_tol_deg": {"type": "number", "default": 5.0, "description": "Max allowed CPL rotation mismatch in deg (default: 5.0)."},
            },
            required=("project",),
            read_only=True,
        ),
        _tool(
            "list_findings",
            "Read-only list of all M1-M5 findings (plus optional SCH/BOM/M6 projections and deterministic cross-module conflict aggregation), each with a stable finding_id.",
            {
                "project": p_proj, **audit_thresh, **board_sel, **multilayer_and_constraints,
                "allow_cloud_egress": p_egress,
                "modules": {"type": "array", "items": {"type": "string"}, "description": "Optional requested module IDs (M1..M6, SCH, BOM, DS, CORR). Omitted = legacy full list."},
                "include_cross_doc": {"type": "boolean", "default": False, "description": "Project read-only SCH/BOM/M6 findings into the unified list and run cross-module aggregation."},
                "include_m6": {"type": "boolean", "default": False, "description": "Project read-only M6 multilayer role/stitching/return-risk findings into the unified list."},
                "aggregate": {"type": "boolean", "description": "Run pure-deterministic cross-module deduplication, conflict, root-cause, and 7-class evidence correlation aggregation (0 LLM calls)."},
                "bom_path": {"type": "string", "description": "Optional external BOM CSV/TSV/JSON path (used with include_cross_doc)."},
                "cpl_path": {"type": "string", "description": "Optional external CPL CSV/TSV/JSON path (used with include_cross_doc)."},
            },
            required=("project",),
            read_only=True,
        ),
        _tool(
            "run_selective_fix",
            "Fix ONLY the given finding_ids (or all fixable ones with select_all_fixable); unselected objects are never modified. Prechecks and per-item verification included (defaults to dry_run=true).",
            {
                "project": p_proj, **write_opts, **board_sel, **audit_thresh,
                "allow_cloud_egress": p_egress,
                "finding_ids": {"type": "array", "items": {"type": "string"}, "description": "Finding ids to fix (from list_findings)."},
                "select_all_fixable": {"type": "boolean", "default": False, "description": "Select every fixable finding (unfixable ones stay excluded)."},
                "skip_ids": {"type": "array", "items": {"type": "string"}, "description": "Finding ids the user actively skips."},
                "request_id": {"type": "string", "description": "Idempotency key; resubmitting it returns the first result."},
                "cancel_after": {"type": "integer", "description": "Cancel after N batches (rest are SKIPPED)."},
                "allow_unvalidated_write": {"type": "boolean", "default": False, "description": "Explicitly allow disk write without lceda-pro format validate (default: refuse; result downgraded to APPLIED_UNVERIFIED_FORMAT)."},
                "repair_mode": {"type": "string", "enum": ["manual", "auto"], "description": "Repair mode: manual = explicit switches; auto = level whitelist (default auto/conservative). Recorded in audit log, bound into execution token."},
                "auto_level": {"type": "string", "enum": ["conservative", "balanced", "aggressive"], "description": "Auto level: conservative (silkscreen/chamfer/landed GND vias/stitching vias), balanced (+pour/reference-layer, requires verify_drc), aggressive (+layout moves behind layout gate). AGND/DGND connection, ground-net merge and unconfirmed-pour edits are never auto."},
                "manual_switches": {"type": "array", "items": {"type": "string", "enum": ["agnd_dgnd_connection", "ground_net_merge", "unconfirmed_pour", "reference_layer_change"]}, "description": "Manual-mode explicit authorization switches."},
                "layout_gate_approved": {"type": "boolean", "default": False, "description": "Legacy layout-gate boolean; alone it does NOT approve a layout-level action in the service layer."},
                "layout_gate_approved_hashes": {"type": "array", "items": {"type": "string"}, "description": "Layout-judgment gate assessment hashes confirmed by the user (from list_findings layout_gate_assessments: move count, affected nets, benefit, risks). Bound into execution token and audit log; unconfirmed layout-level actions never execute."},
                "include_m6": {"type": "boolean", "default": False, "description": "Collect M6 multilayer findings so evidence-sufficient stitching events can be selected."},
                "permission_mode": {"type": "string", "enum": ["read_only", "authorized", "auto_review", "full_access"], "description": "Permission four modes: read_only zero-write, authorized per-item approval (default), auto_review experience buckets (unlocked after >=30 human decisions across >=3 sessions or >=2 boards; low confidence falls back per-item with reason), full_access (hard list still needs manual switch; transaction/rollback/audit retained). Hard list (AGND/DGND, ground merge, reference layer, capacitor value/power net, REVIEW/UNKNOWN) never auto, never learned. Real writes still go through the human approval queue."},
                "permission_session_id": {"type": "string", "description": "Session id for experience counting (auto-review unlock spans sessions)."},
                "verify_drc": {"type": "boolean", "default": False, "description": "Fail-closed native JLCEDA DRC gate: complete pre-write baseline required (else zero writes), post-write multiset compare distinguishes pre-existing vs new violations; new violations or incomplete/failed/timed-out re-check roll back the whole batch. Proves only no new DRC violations, not connectivity/electrical function. Dry-run reports DRY_RUN_SKIPPED."},
            },
            required=("project",),
        ),
        _tool(
            "analyze_smt_cost",
            "Read-only SMT Extended-to-Basic passive savings advisor: strict physical imperial 0402/0603/0805 verification against a dated bundled Basic-Part catalog snapshot (zero egress; savings are estimates requiring human verification of library class/footprint/pinout).",
            {"project": p_proj, **board_sel},
            required=("project",),
            read_only=True,
        ),
        _tool(
            "generate_assembly_drawing",
            "Export an offline interactive SVG/HTML soldering assembly drawing (mirrored bottom view, Pin-1 markers, grouped checklist) to the explicit out path; writes that one file only, never modifies the project. Visualization aid, not a manufacturing sign-off.",
            {
                "project": p_proj,
                "out": {"type": "string", "description": "Required output .html or .svg file path."},
                "side": {"type": "string", "enum": ["top", "bottom", "both"], "default": "both"},
                "format": {"type": "string", "enum": ["html", "svg"]},
                **board_sel,
            },
            required=("project", "out"),
        ),
        _tool(
            "execute_approved_operation",
            "Execute a previously previewed write operation after a human approves it in the local approval queue. "
            "Only the opaque operation_id is accepted; stored tool arguments and the preview token come from the server-side queue.",
            {
                "operation_id": {"type": "string", "description": "Opaque operation_id returned by an approved preview."},
            },
            required=("operation_id",),
        ),
    ]


TOOL_DEFINITIONS: list[dict[str, Any]] = _build_tool_definitions()
TOOL_SCHEMA_MAP: dict[str, dict[str, Any]] = {t["name"]: t["inputSchema"] for t in TOOL_DEFINITIONS}


def _validate_args_against_schema(tool_name: str, args: dict[str, Any]) -> None:
    schema = TOOL_SCHEMA_MAP[tool_name]
    props: dict[str, Any] = schema.get("properties") or {}
    unknown = sorted(k for k in args if k not in props)
    if unknown:
        raise ValueError(f"工具 {tool_name} 不支持的参数：{', '.join(unknown)}")
    for req in schema.get("required") or ():
        if req not in args or args[req] is None or (isinstance(args[req], str) and not args[req].strip()):
            raise ValueError(f"工具 {tool_name} 缺少必填参数：{req}")
    for key, val in args.items():
        if val is None:
            continue
        spec = props[key]
        ptype = spec.get("type")
        if ptype == "string" and not isinstance(val, str):
            raise ValueError(f"参数 {key} 需要 string，收到 {type(val).__name__}")
        elif ptype == "boolean" and not isinstance(val, bool):
            raise ValueError(f"参数 {key} 需要 boolean，收到 {type(val).__name__}")
        elif ptype == "integer" and (isinstance(val, bool) or not isinstance(val, int)):
            raise ValueError(f"参数 {key} 需要 integer，收到 {type(val).__name__}")
        elif ptype == "number" and (isinstance(val, bool) or not isinstance(val, (int, float))):
            raise ValueError(f"参数 {key} 需要 number，收到 {type(val).__name__}")
        elif ptype == "array":
            if not isinstance(val, list):
                raise ValueError(f"参数 {key} 需要 array，收到 {type(val).__name__}")
            if (spec.get("items") or {}).get("type") == "string" and any(not isinstance(it, str) for it in val):
                raise ValueError(f"参数 {key} 的所有元素必须为 string")
        if "enum" in spec and val not in spec["enum"]:
            raise ValueError(f"参数 {key} 取值无效：{val!r}（允许：{spec['enum']}）")


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": JSONRPC_VERSION, "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": JSONRPC_VERSION, "id": req_id, "error": err}


class McpServer:
    """Transport-independent MCP JSON-RPC 2.0 server backed by ``layout_polish.services``."""

    def __init__(self, *, lceda_bin: str | None = None, default_framing: str = "auto") -> None:
        self.lceda_bin = lceda_bin
        self.default_framing = default_framing
        self.audit_log = AuditLog()
        self.initialized = False
        self.client_info: dict[str, Any] = {}

    def _effective_lceda(self, args: dict[str, Any]) -> str | None:
        raw = args.pop("lceda_bin", None)
        return str(raw) if raw else self.lceda_bin

    @staticmethod
    def _requires_human_approval(name: str, args: dict[str, Any]) -> bool:
        """Return True when a model call asks for a real disk-mutating operation."""
        if name != "run_workflow_pipeline":
            return not bool(args.get("dry_run", True))
        if bool(args.get("resume")):
            return True
        if bool(args.get("staged")):
            return bool(args.get("confirm")) and not bool(args.get("dry_run", False))
        if not bool(args.get("dry_run", True)):
            return True
        steps = args.get("steps")
        if isinstance(steps, list):
            return any(isinstance(step, dict) and step.get("dry_run") is False for step in steps)
        return False

    def _execute_approved_operation(self, operation_id: str) -> dict[str, Any]:
        try:
            approvals.claim_operation(operation_id)
        except approvals.ApprovalError as exc:
            return {"ok": False, "error_code": exc.code, "error": exc.message, "operation_id": operation_id}
        try:
            record = approvals.get_execution_record(operation_id)
            tool_name = str(record.get("tool") or "")
            stored_args = dict(record.get("arguments") or {})
            token = str((record.get("preview") or {}).get("execution_token") or "")
            if not approvals.is_write_tool(tool_name) or not token:
                raise approvals.ApprovalError("APPROVAL_INVALID_RECORD", "审批记录缺少有效的工具或预览令牌")
            stored_args["dry_run"] = False
            stored_args["execution_token"] = token
            if tool_name == "run_workflow_pipeline":
                stored_args["confirm"] = True
                preview = record.get("preview") or {}
                if (
                    stored_args.get("staged")
                    and preview.get("status") == "AWAITING_CONFIRMATION"
                    and preview.get("workflow_id")
                ):
                    # A staged preview created a checkpoint; executing the
                    # approval must resume that exact workflow instead of
                    # re-running Stages 1-6 and minting a new workflow_id.
                    selected_ids = list(stored_args.get("selected_finding_ids") or [])
                    select_all = bool(stored_args.get("select_all_fixable", False))
                    if not selected_ids and not select_all:
                        candidates = list(preview.get("candidate_fixable_ids") or [])
                        if candidates:
                            selected_ids = [str(candidates[0])]
                    stored_args = {
                        "resume": True,
                        "workflow_id": str(preview["workflow_id"]),
                        "confirm": True,
                        "execution_token": token,
                        "selected_finding_ids": selected_ids or None,
                        "skip_ids": stored_args.get("skip_ids"),
                        "select_all_fixable": select_all,
                        "allow_unvalidated_write": stored_args.get("allow_unvalidated_write"),
                        "validate": stored_args.get("validate"),
                        "checkpoint_dir": stored_args.get("checkpoint_dir"),
                    }
            result = self._dispatch_tool_core(tool_name, stored_args)
            ok = bool(result.get("ok", True)) if isinstance(result, dict) else True
            if isinstance(result, dict):
                result.pop("execution_token", None)
                result["operation_id"] = operation_id
                result["approval_status"] = "approved"
            approvals.complete_operation(operation_id, ok=ok, result=result if isinstance(result, dict) else {})
            return result
        except approvals.ApprovalError as exc:
            return {"ok": False, "error_code": exc.code, "error": exc.message, "operation_id": operation_id}
        except Exception as exc:
            redacted = redact_secrets(str(exc))
            try:
                approvals.fail_operation(operation_id, error_code="APPROVAL_EXECUTION_FAILED", error=redacted)
            except approvals.ApprovalError:
                pass
            return {"ok": False, "error_code": "APPROVAL_EXECUTION_FAILED", "error": redacted, "operation_id": operation_id}

    def dispatch_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Validate arguments, route real writes through the approval queue, and dispatch."""
        _validate_args_against_schema(name, arguments)
        args = {k: v for k, v in arguments.items() if v is not None}
        if approvals.is_write_tool(name):
            try:
                approvals._reject_forbidden_args(args)
            except approvals.ApprovalError as exc:
                return {"ok": False, "error_code": exc.code, "error": exc.message}
            if self._requires_human_approval(name, args):
                return {
                    "ok": False,
                    "error_code": "APPROVAL_REQUIRED",
                    "approval_required": True,
                    "error": (
                        "模型不能直接执行写回。请先以 dry_run=true（或 staged=true）预演获取 operation_id，"
                        "由人工在本地运行 `layout-polish approvals approve <operation_id>` 批准后，再调用 execute_approved_operation。"
                    ),
                }
        result = self._dispatch_tool_core(name, arguments)
        if approvals.is_write_tool(name) and isinstance(result, dict) and result.get("execution_token"):
            try:
                created = approvals.create_operation(name, copy.deepcopy(args), result, requested_by="mcp")
                result["operation_id"] = created["operation_id"]
                result["approval_status"] = "pending"
                result["approval_required"] = True
                result["approval_hint"] = (
                    f"人工审批：layout-polish approvals approve {created['operation_id']}；"
                    "之后调用 execute_approved_operation(operation_id)。"
                )
            except approvals.ApprovalError as exc:
                result["approval_status"] = "queue_error"
                result["approval_error"] = f"{exc.code}: {exc.message}"
        return result

    def _dispatch_tool_core(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Validate ``arguments`` and invoke the corresponding ``services`` function."""
        _validate_args_against_schema(name, arguments)
        args = {k: v for k, v in arguments.items() if v is not None}
        if name in ("optimize_silkscreen", "generate_pin_labels", "chamfer_tracks",
                    "add_ground_vias", "run_selective_fix") and not bool(args.get("dry_run", True)):
            args["require_execution_token"] = True
        if name == "run_workflow_pipeline" and not (bool(args.get("staged")) or bool(args.get("resume"))):
            # Always enforce execution_token on any real write step (both top-level
            # dry_run=False and per-step {"dry_run": False} overrides).
            args["require_execution_token"] = True
        if name in ("optimize_silkscreen", "generate_pin_labels", "chamfer_tracks",
                    "add_ground_vias", "run_selective_fix", "run_workflow_pipeline"):
            args.setdefault("audit_log", self.audit_log)
            args.setdefault("audit_entrypoint", "mcp")

        if name == "audit_pcb":
            args.setdefault("audit_log", self.audit_log)
            args.setdefault("egress_entrypoint", "mcp")
            if isinstance(args.get("constraint_sheets"), str):
                cs_val = args["constraint_sheets"]
                args["constraint_sheets"] = (
                    ConstraintSheetStore.load_bundled() if cs_val == "bundled" else ConstraintSheetStore.load_dir(cs_val)
                )
            return services.build_audit_report(args.pop("project"), **args)
        if name == "optimize_silkscreen":
            return services.run_silkscreen(
                args.pop("project"), dry_run=bool(args.pop("dry_run", True)), lceda_bin=self._effective_lceda(args), **args
            )
        if name == "generate_pin_labels":
            return services.run_pin_labels(
                args.pop("project"),
                vendor=str(args.pop("vendor", "rules")),
                dry_run=bool(args.pop("dry_run", True)),
                lceda_bin=self._effective_lceda(args),
                **args,
            )
        if name == "chamfer_tracks":
            return services.run_chamfer(
                args.pop("project"), dry_run=bool(args.pop("dry_run", True)), lceda_bin=self._effective_lceda(args), **args
            )
        if name == "generate_report":
            proj = args.pop("project")
            out = args.pop("out", None) or str(
                Path(tempfile.gettempdir()) / "layout_polish_reports" / f"{Path(str(proj)).stem or 'board'}_mcp_report.html"
            )
            args.setdefault("audit_log", self.audit_log)
            args.setdefault("egress_entrypoint", "mcp")
            return services.run_report(proj, out=out, **args)
        if name == "advise_pcb":
            args.setdefault("audit_log", self.audit_log)
            args.setdefault("egress_entrypoint", "mcp")
            return services.run_advise(args.pop("project"), **args)
        if name == "validate_project":
            return services.run_validate(args.pop("project"), lceda_bin=self._effective_lceda(args))
        if name == "discover_projects":
            sdirs = [Path(p) for p in args["samples_dirs"]] if "samples_dirs" in args else None
            items = services.discover_projects(
                samples_dirs=sdirs,
                extra_paths=args.get("extra_paths"),
                lceda_bin=self._effective_lceda(args),
                include_sessions=bool(args.get("include_sessions", True)),
            )
            return {"count": len(items), "projects": items}
        if name == "run_workflow_pipeline":
            is_resume = bool(args.pop("resume", False))
            is_staged = bool(args.pop("staged", False))
            wf_id = args.pop("workflow_id", None)
            if is_resume:
                if not str(wf_id or "").strip():
                    raise ValueError("工具 run_workflow_pipeline 缺少必填参数：workflow_id")
                args.pop("audit_entrypoint", None)
                resume_keys = {
                    "selected_finding_ids", "skip_ids", "execution_token",
                    "confirm", "select_all_fixable", "allow_unvalidated_write",
                    "validate", "checkpoint_dir", "audit_log",
                }
                rk = {k: args[k] for k in resume_keys if k in args}
                return services.resume_staged_workflow(
                    str(wf_id), lceda_bin=self._effective_lceda(args), entrypoint="mcp", **rk,
                )
            proj_arg = args.pop("project", None)
            if not str(proj_arg or "").strip():
                raise ValueError("工具 run_workflow_pipeline 缺少必填参数：project")
            if is_staged:
                args.pop("audit_entrypoint", None)
                if isinstance(args.get("constraint_sheets"), str):
                    cs_val = args["constraint_sheets"]
                    args["constraint_sheets"] = (
                        ConstraintSheetStore.load_bundled() if cs_val == "bundled" else ConstraintSheetStore.load_dir(cs_val)
                    )
                staged_keys = {
                    "modules", "task_focus", "selected_finding_ids", "skip_ids",
                    "read_only", "dry_run", "confirm", "execution_token",
                    "allow_unvalidated_write", "validate", "pcb_index", "pcb_title",
                    "max_chars", "constraint_sheets", "checkpoint_dir", "audit_log",
                }
                sk = {k: args[k] for k in staged_keys if k in args}
                return services.run_staged_workflow(
                    proj_arg, lceda_bin=self._effective_lceda(args), entrypoint="mcp", **sk,
                )
            return services.run_workflow_pipeline(
                proj_arg, dry_run=bool(args.pop("dry_run", True)), lceda_bin=self._effective_lceda(args), **args
            )
        if name == "list_findings":
            args.setdefault("audit_log", self.audit_log)
            args.setdefault("egress_entrypoint", "mcp")
            if isinstance(args.get("constraint_sheets"), str):
                cs_val = args["constraint_sheets"]
                args["constraint_sheets"] = (
                    ConstraintSheetStore.load_bundled() if cs_val == "bundled" else ConstraintSheetStore.load_dir(cs_val)
                )
            return services.list_findings(args.pop("project"), **args)
        if name == "run_selective_fix":
            args.setdefault("egress_entrypoint", "mcp")
            return services.run_selective_fix(
                args.pop("project"), dry_run=bool(args.pop("dry_run", True)), lceda_bin=self._effective_lceda(args), **args
            )
        if name == "unpack_project":
            sanitize = bool(args.get("sanitize", True))
            manifest, san_manifest = unpack_epro2_with_manifest(
                epro2_path=args["epro2"],
                output_dir=args["output"],
                project_name=args.get("name"),
                sanitize=sanitize,
                sanitize_tier=str(args.get("sanitize_tier") or "local"),
            )
            return {"ok": True, "manifest": str(manifest), "sanitize": sanitize,
                    "sanitization": san_manifest}
        if name == "add_ground_vias":
            return services.run_gnd_vias(
                args.pop("project"), dry_run=bool(args.pop("dry_run", True)), lceda_bin=self._effective_lceda(args), **args
            )
        if name == "analyze_smt_cost":
            return services.run_smt_cost(args.pop("project"), **args)
        if name == "generate_assembly_drawing":
            return services.run_assembly(args.pop("project"), **args)
        if name == "test_model":
            vendor = str(args.get("vendor") or RECOMMENDED_VENDOR)
            timeout = int(args.get("timeout", 20))
            ep = resolve_endpoint(vendor)
            if ep is None:
                known = ", ".join(p.vendor for p in DEFAULT_VENDOR_PRESETS)
                raise ValueError(f"未知模型厂商：{vendor}（可选：{known}）")
            try:
                res = test_endpoint(
                    ep, timeout=timeout,
                    allow_cloud_egress=bool(args.get("allow_cloud_egress", False)),
                    audit_log=self.audit_log, entrypoint="mcp")
            except Exception as exc:
                manifest = getattr(exc, "manifest", None)
                if manifest:
                    return {"ok": False, "egress_confirmation_required": True,
                            "egress_manifest": manifest, "error": str(exc),
                            "vendor": ep.vendor, "model": ep.model}
                raise
            return {
                "ok": bool(res.get("ok", True)),
                "vendor": str(res.get("vendor") or ep.vendor),
                "model": str(res.get("model") or ep.model),
                "base_url": redact_secrets(str(res.get("base_url") or ep.base_url)),
                "latency_ms": res.get("latency_ms"),
                "reply": redact_secrets(str(res.get("reply") or "")),
            }
        if name == "eval_models":
            vendors = args.get("vendors")
            tasks = set(args["tasks"]) if args.get("tasks") else None
            samples_dir = Path(args["samples_dir"]) if args.get("samples_dir") else None
            res = run_multi_model_eval(
                vendors=vendors,
                task_filter=tasks,
                samples_dir=samples_dir,
                timeout=int(args.get("timeout", 45)),
                md_out=None,
                log_out=None,
                probe_local=bool(args.get("probe_local", True)),
                reproduce_command="python -m layout_polish.cli eval-models",
                allow_cloud_egress=bool(args.get("allow_cloud_egress", False)),
                audit_log=self.audit_log, egress_entrypoint="mcp",
            )
            log = res["log"]
            compact_vendors = [
                {
                    "vendor": v["vendor"],
                    "model": v["model"],
                    "status": v["status"],
                    "tasks_passed": v["tasks_passed"],
                    "tasks_total": v["tasks_total"],
                    "schema_pass_rate": v["schema_pass_rate"],
                    "avg_key_hit_rate": v["avg_key_hit_rate"],
                    "anti_hallucination_rate": v["anti_hallucination_rate"],
                    "avg_latency_ms": v["avg_latency_ms"],
                    "pending_env": v["pending_env"],
                }
                for v in log["vendors"]
            ]
            return {
                "ok": True,
                "read_only": True,
                "git": log["git"],
                "summary": log["summary"],
                "vendors": compact_vendors,
                "markdown": res["markdown"],
            }
        if name == "tapeout_check":
            return services.run_tapeout_check(args.pop("project"), **args)
        if name == "schematic_check":
            return services.run_schematic_check(args.pop("project"), **args)
        if name == "bom_gate":
            return services.run_bom_gate(args.pop("project"), **args)
        if name == "execute_approved_operation":
            return self._execute_approved_operation(str(args.get("operation_id") or ""))
        raise KeyError(f"Unknown tool: {name}")

    def handle_message(self, message: Any) -> dict[str, Any] | None:
        """Process a single parsed JSON-RPC 2.0 object; returns ``None`` for notifications."""
        if not isinstance(message, dict):
            return _jsonrpc_error(None, INVALID_REQUEST, "JSON-RPC message must be an object")

        req_id = message.get("id")
        is_notification = "id" not in message
        method = message.get("method")
        if message.get("jsonrpc") != JSONRPC_VERSION or not isinstance(method, str) or not method:
            return None if is_notification else _jsonrpc_error(req_id, INVALID_REQUEST, "Invalid JSON-RPC 2.0 request")

        params = message.get("params") if message.get("params") is not None else {}
        if method in ("notifications/initialized", "initialized", "notifications/cancelled"):
            if method in ("notifications/initialized", "initialized"):
                self.initialized = True
            return None
        if is_notification:
            return None

        if method == "initialize":
            if not isinstance(params, dict):
                return _jsonrpc_error(req_id, INVALID_PARAMS, "initialize params must be an object")
            requested = str(params.get("protocolVersion") or "")
            version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
            if isinstance(params.get("clientInfo"), dict):
                self.client_info = dict(params["clientInfo"])
            return _jsonrpc_result(
                req_id,
                {
                    "protocolVersion": version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "layout-polish-mcp", "version": __version__},
                    "instructions": SERVER_INSTRUCTIONS,
                },
            )
        if method == "ping":
            return _jsonrpc_result(req_id, {})
        if method == "tools/list":
            return _jsonrpc_result(req_id, {"tools": TOOL_DEFINITIONS})
        if method == "tools/call":
            if not isinstance(params, dict):
                return _jsonrpc_error(req_id, INVALID_PARAMS, "tools/call params must be an object")
            tool_name = params.get("name")
            if not isinstance(tool_name, str) or not tool_name:
                return _jsonrpc_error(req_id, INVALID_PARAMS, "tools/call requires a non-empty string 'name'")
            if tool_name not in TOOL_SCHEMA_MAP:
                return _jsonrpc_error(req_id, INVALID_PARAMS, f"Unknown tool: {tool_name}")
            raw_args = params.get("arguments") if params.get("arguments") is not None else {}
            if not isinstance(raw_args, dict):
                return _jsonrpc_error(req_id, INVALID_PARAMS, "tools/call 'arguments' must be an object")

            sink = io.StringIO()
            try:
                with redirect_stdout(sink):
                    result_obj = self.dispatch_tool(tool_name, raw_args)
                text = json.dumps(result_obj, ensure_ascii=False, indent=2)
                return _jsonrpc_result(req_id, {"content": [{"type": "text", "text": text}], "isError": False})
            except Exception as exc:
                text = json.dumps({"ok": False, "tool": tool_name, "error": redact_secrets(str(exc))}, ensure_ascii=False, indent=2)
                return _jsonrpc_result(req_id, {"content": [{"type": "text", "text": text}], "isError": True})

        return _jsonrpc_error(req_id, METHOD_NOT_FOUND, f"Method not found: {method}")

    def serve(self, in_stream: BinaryIO, out_stream: BinaryIO) -> int:
        """Run the blocking stdio request loop until EOF."""
        while True:
            try:
                item = read_stdio_message(in_stream)
            except FramingParseError as exc:
                framing = "ndjson" if self.default_framing == "auto" else self.default_framing
                write_stdio_message(out_stream, _jsonrpc_error(None, PARSE_ERROR, str(exc)), framing=framing)
                continue
            if item is None:
                return 0
            msg, detected = item
            out_framing = detected if self.default_framing == "auto" else self.default_framing
            response = self.handle_message(msg)
            if response is not None:
                write_stdio_message(out_stream, response, framing=out_framing)


def serve_stdio(*, framing: str = "auto", lceda_bin: str | None = None) -> int:
    """Start the MCP server over process stdin/stdout binary buffers."""
    load_local_env()
    return McpServer(lceda_bin=lceda_bin, default_framing=framing).serve(sys.stdin.buffer, sys.stdout.buffer)


def main(argv: list[str] | None = None) -> int:
    """Standalone console script entry point (`layout-polish-mcp`)."""
    parser = argparse.ArgumentParser(
        prog="layout-polish-mcp",
        description="LayoutPolish Agent — Stdio JSON-RPC 2.0 MCP Server (zero third-party dependencies)",
    )
    parser.add_argument("--lceda-bin", default=None, help="可选：手动指定 lceda-pro.exe 路径")
    parser.add_argument(
        "--framing",
        choices=["auto", "ndjson", "content-length"],
        default="auto",
        help="stdio 传输帧格式（默认 auto：自动镜像客户端 Content-Length 或 NDJSON）",
    )
    args = parser.parse_args(argv)
    return serve_stdio(framing=args.framing, lceda_bin=args.lceda_bin)


if __name__ == "__main__":
    sys.exit(main())
