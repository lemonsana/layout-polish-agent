#!/usr/bin/env python3
"""Extract the REAL Live Canvas apply functions from the FIXED shipped code.

Third-round (D-R3-01..D-R3-08) regression suite. Functions are copied
byte-for-byte (brace-matched, strings/comments/template-literals skipped)
from
  <repo>/extensions/layout-polish-eext/dist/index.js          (extension/RPC side)
  <repo>/src/layout_polish/server/static/app.js              (Studio side)
NOT re-implemented. The harness drives the extracted code with a fake `eda`
object that models EDA-native line splitting, so every observation is an
observation of the shipped code.

Outputs (next to this script, gitignored — regenerate before running the
Node suite):
  _live_apply_fix3_dist.js   -- dist liveApplyCanvasOps + helpers
  _live_apply_fix3_studio.js -- app.js LiveCanvasBridge.applyCanvasOps + helpers

Restart simulation: the harness deletes the module from require.cache and
re-requires it, which re-creates the module-level registries exactly as a
workbench/extension reload would (fresh JS context, old in-memory state
lost).
"""
from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
OUT_DIR = Path(__file__).resolve().parent


def extract(src: str, pat: str) -> str:
    """Brace-match a function starting at regex `pat`, skipping strings,
    template literals and comments so braces inside them don't count."""
    m = re.search(pat, src)
    if not m:
        raise SystemExit(f"pattern not found: {pat}")
    i = src.index("{", m.start())
    depth = 0
    j = i
    state = "code"  # code | sq | dq | tpl | line_comment | block_comment
    while j < len(src):
        c = src[j]
        nxt = src[j + 1] if j + 1 < len(src) else ""
        if state == "code":
            if c == "/" and nxt == "/":
                state = "line_comment"
                j += 2
                continue
            if c == "/" and nxt == "*":
                state = "block_comment"
                j += 2
                continue
            if c == "'":
                state = "sq"
            elif c == '"':
                state = "dq"
            elif c == "`":
                state = "tpl"
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    return src[m.start() : j + 1]
        elif state == "line_comment":
            if c == "\n":
                state = "code"
        elif state == "block_comment":
            if c == "*" and nxt == "/":
                state = "code"
                j += 2
                continue
        elif state in ("sq", "dq"):
            if c == "\\":
                j += 2
                continue
            if (state == "sq" and c == "'") or (state == "dq" and c == '"'):
                state = "code"
        elif state == "tpl":
            if c == "\\":
                j += 2
                continue
            if c == "`":
                state = "code"
            elif c == "$" and nxt == "{":
                depth += 1
                j += 2
                continue
        j += 1
    raise SystemExit(f"unbalanced braces for {pat}")


def norm(body: str) -> str:
    body = re.sub(r"//[^\n]*", "", body)
    body = re.sub(r"/\*.*?\*/", "", body, flags=re.S)
    return re.sub(r"\s+", " ", body).strip()


def main() -> int:
    dist_path = REPO / "extensions/layout-polish-eext/dist/index.js"
    app_path = REPO / "src/layout_polish/server/static/app.js"
    iframe_path = REPO / "extensions/layout-polish-eext/iframe/index.html"
    dist = dist_path.read_text(encoding="utf-8")
    app_js = app_path.read_text(encoding="utf-8")
    iframe = iframe_path.read_text(encoding="utf-8")
    dist_sha = hashlib.sha256(dist.encode("utf-8")).hexdigest()
    app_sha = hashlib.sha256(app_js.encode("utf-8")).hexdigest()

    # --- drift check: app.js apply == iframe apply (normalised) ---
    app_apply = extract(app_js, r"async applyCanvasOps\(canvasOps, opts\) \{")
    iframe_apply = extract(iframe, r"async applyCanvasOps\(canvasOps, opts\) \{")
    drift_ok = norm(app_apply) == norm(iframe_apply)
    print("drift check: app.js apply == iframe apply (normalised):", drift_ok)
    if not drift_ok:
        raise SystemExit("iframe drifted from app.js — regenerate with scripts/build_eext.py")

    # --- dist bundle ---
    dist_parts = [
        extract(dist, r"function readState\("),
        extract(dist, r"function errMsg\("),
        extract(dist, r"function ptDist\("),
        extract(dist, r"function liveDeepCopy\("),
        extract(dist, r"function canonicalJson\("),
        extract(dist, r"function liveCanvasPayloadHash\("),
        extract(dist, r"function validateComplexPolygonInput\("),
        extract(dist, r"async function liveGetContext\("),
        extract(dist, r"function resolveAttributeTarget\("),
        extract(dist, r"function resolveLineTarget\("),
        extract(dist, r"async function liveApplyCanvasOps\("),
        extract(dist, r"async function reconcileLiveBatch\("),
    ]
    dist_out = (
        "// AUTO-GENERATED by extract_live_apply_fix3.py — DO NOT EDIT BY HAND.\n"
        f"// Source: extensions/layout-polish-eext/dist/index.js sha256={dist_sha}\n"
        "// Functions below are byte-identical excerpts of the shipped bundle.\n"
        "// `eda` is expected as a free global supplied by the harness.\n"
        "'use strict';\n"
        "var appliedLiveBatches = new Map();\n"
        "var liveApplyInFlight = new Map();\n"
        "var liveFrozenPcbs = new Set();\n"
        "var liveReportFailures = [];\n\n"
        + "\n\n".join(dist_parts)
        + "\n\nmodule.exports = { liveApplyCanvasOps, reconcileLiveBatch, validateComplexPolygonInput, liveReportFailures };\n"
    )
    (OUT_DIR / "_live_apply_fix3_dist.js").write_text(dist_out, encoding="utf-8")
    print("wrote _live_apply_fix3_dist.js", len(dist_out), "bytes")

    # --- Studio bundle (app.js) ---
    studio_parts = [
        extract(app_js, r"function readEdaState\("),
        extract(app_js, r"function validateComplexPolygonInput\("),
        extract(app_js, r"function ptDist2d\("),
        extract(app_js, r"function liveDeepCopy\("),
        extract(app_js, r"function canonicalJson\("),
        extract(app_js, r"function liveCanvasPayloadHash\("),
        extract(app_js, r"async function checkLiveFrozen\("),
        extract(app_js, r"async function tryRpcCall\("),
        extract(app_js, r"async function directGetLiveContext\("),
        extract(app_js, r"function resolveLiveAttrTarget\("),
        extract(app_js, r"function resolveLiveLineTarget\("),
    ]
    studio_out = (
        "// AUTO-GENERATED by extract_live_apply_fix3.py — DO NOT EDIT BY HAND.\n"
        f"// Source: src/layout_polish/server/static/app.js sha256={app_sha}\n"
        "// applyCanvasOps below is a byte-identical excerpt of the shipped\n"
        "// LiveCanvasBridge method; helpers are byte-identical excerpts.\n"
        "// `getEda()` reads global.eda supplied by the harness.\n"
        "'use strict';\n"
        "const RPC_LIVE_APPLY = \"lp_live_apply\";\n"
        "const RPC_LIVE_RECONCILE = \"lp_live_reconcile\";\n"
        "const appliedLiveBatches = new Map();\n"
        "const liveApplyInFlight = new Map();\n"
        "const liveFrozenPcbs = new Set();\n"
        "const liveReportFailures = [];\n"
        "const getEda = () => global.eda;\n\n"
        + "\n\n".join(studio_parts)
        + "\n\nconst LiveCanvasBridge = {\n"
        + app_apply
        + ",\n"
        + extract(app_js, r"async reconcileLiveBatch\(canvasOps, opts\) \{")
        + "\n};\n\nmodule.exports = { LiveCanvasBridge, validateComplexPolygonInput, liveReportFailures };\n"
    )
    (OUT_DIR / "_live_apply_fix3_studio.js").write_text(studio_out, encoding="utf-8")
    print("wrote _live_apply_fix3_studio.js", len(studio_out), "bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
