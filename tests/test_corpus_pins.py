"""29-board KiCad corpus regression pins (credibility program Phase 3).

Pins the v2 headline numbers per board (findings by alert class and
module, UNKNOWN layer count, layer-role string, dispatch route) measured
at engine commit a8206e7, stored in tests/corpus_pins_v2.json with
provenance.  Purpose: future engine changes show explicit per-board
deltas instead of silently shifting audit output.  A delta is not
automatically a regression or an improvement -- record the reason and
update the pins deliberately.

There is NO per-finding ground truth for these boards; the pins are
engine output, not accuracy (docs/VERIFICATION-LEVELS.md, L2).

Board files are opt-in downloads and are never vendored, so this test
is opt-in and slow (full corpus ~16 min, sequential):

    LAYOUT_POLISH_CORPUS_DIR=<dir containing cache/pcb + cache/fetch-orig> \
        PYTHONPATH=src python -m unittest tests.test_corpus_pins -v

Optional LAYOUT_POLISH_CORPUS_ONLY=slug,slug restricts to a subset.
Without the env var (fresh clone / default suite) the test skips
honestly -- it never fails for a missing cache and never fabricates
a pass.
"""

from __future__ import annotations

import collections
import json
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

PINS_PATH = ROOT / "tests" / "corpus_pins_v2.json"
CORPUS_DIR = os.environ.get("LAYOUT_POLISH_CORPUS_DIR", "").strip()
ONLY = {s.strip() for s in os.environ.get("LAYOUT_POLISH_CORPUS_ONLY", "").split(",")
        if s.strip()}


def _resolve_pcb(corpus: Path, slug: str) -> Path | None:
    direct = corpus / "cache" / "pcb" / f"{slug}.kicad_pcb"
    if direct.is_file():
        return direct
    fetched = sorted((corpus / "cache" / "fetch-orig" / slug).rglob("*.kicad_pcb"))
    if fetched:
        return max(fetched, key=lambda p: p.stat().st_size)
    return None


def _measure(path: Path) -> dict:
    """Same pipeline as the v2 measurement: parse -> roles -> dispatch
    -> collect_findings (rules, no schematic, no LLM)."""
    from layout_polish.checkers.layer_roles import identify_layer_roles
    from layout_polish.checkers.multilayer_config import dispatch_for_board
    from layout_polish.parser.kicad_pcb import parse_kicad_pcb_file
    from layout_polish.selective import collect_findings

    try:
        pcb, _report = parse_kicad_pcb_file(path)
    except Exception:
        return {"parse_ok": False}
    table = identify_layer_roles(pcb)
    order = table.declared_copper_layers or pcb.active_copper_layers or []
    roles = [(table.layers[lid].role if lid in table.layers else "UNKNOWN")
             for lid in order]
    findings = collect_findings(pcb, None).findings
    by_class = collections.Counter(f.alert_class for f in findings)
    by_module = collections.Counter(f.module for f in findings)
    return {
        "parse_ok": True,
        "findings_total": len(findings),
        "findings_by_class": {c: by_class.get(c, 0) for c in "ABCD"},
        "findings_by_module": dict(sorted(by_module.items())),
        "layer_role_unknown_count": sum(1 for r in roles if r == "UNKNOWN"),
        "layer_roles": roles,
        "dispatch_route": dispatch_for_board(pcb, role_table=table).route,
        "requires_human_review_count": sum(
            1 for f in findings if f.requires_human_review),
    }


class TestCorpusPinsFile(unittest.TestCase):
    """Always-on: the pins file itself is well-formed and honest."""

    def test_pins_file_provenance_and_shape(self):
        pins = json.loads(PINS_PATH.read_text(encoding="utf-8"))
        prov = pins["provenance"]
        self.assertEqual(prov["engine_commit"], "a8206e7")
        self.assertIn("not accuracy", prov["ground_truth"])
        boards = pins["boards"]
        self.assertEqual(len(boards), 29)
        self.assertEqual(
            collections.Counter(b["manifest_layers"] for b in boards),
            {4: 10, 6: 10, 8: 9})
        for b in boards:
            if b["parse_ok"]:
                self.assertEqual(
                    sum(b["findings_by_class"].values()), b["findings_total"],
                    b["slug"])
                self.assertEqual(
                    sum(b["findings_by_module"].values()), b["findings_total"],
                    b["slug"])
                self.assertEqual(len(b["layer_roles"]), b["manifest_layers"],
                                 b["slug"])


@unittest.skipUnless(
    CORPUS_DIR,
    "opt-in corpus regression: set LAYOUT_POLISH_CORPUS_DIR to a directory "
    "containing cache/pcb + cache/fetch-orig (board files are opt-in "
    "downloads, never vendored; full run ~16 min)")
class TestCorpusPinsOptIn(unittest.TestCase):
    def test_corpus_headlines_match_pins(self):
        corpus = Path(CORPUS_DIR)
        pins = json.loads(PINS_PATH.read_text(encoding="utf-8"))
        deltas: list[str] = []
        measured = 0
        for pin in pins["boards"]:
            slug = pin["slug"]
            if ONLY and slug not in ONLY:
                continue
            path = _resolve_pcb(corpus, slug)
            if path is None:
                deltas.append(f"{slug}: board file missing under {corpus}")
                continue
            got = _measure(path)
            measured += 1
            for key, expected in pin.items():
                if key in ("slug", "manifest_layers"):
                    continue
                if got.get(key) != expected:
                    deltas.append(
                        f"{slug}.{key}: pin={expected!r} now={got.get(key)!r}")
        self.assertGreater(measured, 0, "no corpus boards measured")
        self.assertEqual(
            deltas, [],
            "corpus headline deltas vs pins (engine a8206e7); a delta is "
            "not automatically a regression -- record the reason and "
            "update tests/corpus_pins_v2.json deliberately:\n"
            + "\n".join(deltas))


if __name__ == "__main__":
    unittest.main()
