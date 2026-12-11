"""Batch E P1-20: wheel package-data completeness (venv smoke is in CI)."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import check_wheel  # noqa: E402


class TestWheelContents(unittest.TestCase):
    def test_runtime_resources_in_wheel_no_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wheel = check_wheel.build_wheel(Path(td))
            self.assertEqual(check_wheel.inspect_wheel(wheel), [])


if __name__ == "__main__":
    unittest.main()
