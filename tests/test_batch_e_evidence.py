"""Batch E P1-15: evidence pack, CI wiring, expected-skip documentation."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import check_evidence  # noqa: E402


class TestEvidencePack(unittest.TestCase):
    def test_manifest_and_hashes_valid(self) -> None:
        self.assertEqual(check_evidence.check(ROOT), [])

    def test_external_boards_are_truth_table_only(self) -> None:
        manifest = json.loads((ROOT / "evidence" / "manifest.json").read_text(encoding="utf-8"))
        external = [e for e in manifest["entries"] if e["kind"] == "external_truth_table_only"]
        self.assertGreaterEqual(len(external), 5)
        for entry in external:
            self.assertNotIn("input_path", entry, entry["id"])
            self.assertIn("not vendored", entry["license_status"], entry["id"])

    def test_expected_skips_documented(self) -> None:
        manifest = json.loads((ROOT / "evidence" / "manifest.json").read_text(encoding="utf-8"))
        categories = {s["category"] for s in manifest["expected_skips_default_clone"]}
        self.assertEqual(
            categories,
            {"external_evidence_absent", "live_lceda_absent", "fast_mode"},
        )

    def test_six_eight_layer_evidence_level_is_first_run_only(self) -> None:
        manifest = json.loads((ROOT / "evidence" / "manifest.json").read_text(encoding="utf-8"))
        by_id = {e["id"]: e for e in manifest["entries"]}
        for eid in ("kicad-antmicro-6l", "kicad-pinguz-8l"):
            self.assertEqual(by_id[eid]["evidence_level"], "offline_first_run_no_human_truth")
            self.assertIn("no human layer-role truth", by_id[eid]["expected"])


if __name__ == "__main__":
    unittest.main()
