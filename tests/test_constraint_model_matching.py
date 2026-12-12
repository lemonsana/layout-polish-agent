"""Constraint-sheet model matching: genuine manufacturer suffixes match,
different parts do not.

Regression for the BSD-board defect (TEST-DCDC-BSD.md §5.4): the real BOM
models ``MP1584EN-LF-Z-JSM`` and ``AMS1117-3.3S`` matched no sheet, so
``store.get()`` returned None and the DS checks never started -- the BSD
audit's "0 DS findings" was vacuous, not a pass.

Fix (this task): the suffix knowledge lives in each sheet's
``model_pattern`` (``re.fullmatch`` on the normalized model); the matcher
itself is unchanged.  See ``ConstraintSheet.matches`` for the explicit
suffix rules: ignorable is a trailing token that changes only the
ordering/packaging variant of the same die (lead-free/RoHS ordering
codes, a distributor suffix, a package code with the same die and
pinout), attested by a datasheet or a real BOM; a different part is any
change to the base number, any change to the electrical value, or any
undocumented trailing code.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from layout_polish.checkers.constraint_sheet import (  # noqa: E402
    ConstraintSheetStore,
)

BUNDLED = ConstraintSheetStore.load_bundled()


def _mpn(model: str) -> str | None:
    sheet = BUNDLED.get(model)
    return sheet.mpn if sheet else None


class TestRealBomSuffixesMatch(unittest.TestCase):
    def test_bsd_board_models_match(self):
        # The two real BOM models from the BSD board (TEST-DCDC-BSD.md
        # §5.2/§5.4) must reach their sheets -- this is the defect.
        self.assertEqual(_mpn("MP1584EN-LF-Z-JSM"), "MP1584EN")
        self.assertEqual(_mpn("AMS1117-3.3S"), "AMS1117-3.3")

    def test_distributor_suffix_alone_matches(self):
        # -JSM is a distributor suffix; it is ignorable with or without
        # the MPS ordering suffixes in front of it.
        self.assertEqual(_mpn("MP1584EN-JSM"), "MP1584EN")
        self.assertEqual(_mpn("MP1584EN-LF-Z"), "MP1584EN")

    def test_exact_matches_still_work(self):
        # The fix must not loosen the already-working exact matches.
        self.assertEqual(_mpn("MP1584EN"), "MP1584EN")
        self.assertEqual(_mpn("AMS1117-3.3"), "AMS1117-3.3")
        self.assertEqual(_mpn("AMS1117CD-3.3"), "AMS1117-3.3")
        self.assertEqual(_mpn("AMS1117CS-3.3"), "AMS1117-3.3")
        self.assertEqual(_mpn("AMS1117-3V3"), "AMS1117-3.3")
        self.assertEqual(_mpn("ME6210A33M3G"), "ME6210")


class TestDifferentPartsStillDoNotMatch(unittest.TestCase):
    def test_bare_trailing_letter_is_a_different_part(self):
        # MP1584ENX: X is not a documented suffix for this part.
        self.assertIsNone(BUNDLED.get("MP1584ENX"))
        self.assertIsNone(BUNDLED.get("MP1584ENZ"))
        # A trailing code after a genuine suffix is still not a match.
        self.assertIsNone(BUNDLED.get("MP1584EN-LF-Z-JSMX"))

    def test_different_output_voltage_is_a_different_part(self):
        # AMS1117-5.0 is a different output voltage, with or without the
        # SOT-223 package code.
        self.assertIsNone(BUNDLED.get("AMS1117-5.0"))
        self.assertIsNone(BUNDLED.get("AMS1117-5.0S"))

    def test_package_letter_after_wrong_voltage_does_not_match(self):
        self.assertIsNone(BUNDLED.get("AMS1117-3.3SX"))

    def test_unrelated_parts_still_match_nothing(self):
        self.assertIsNone(BUNDLED.get("SY8089"))
        self.assertIsNone(BUNDLED.get("ME6211A33M3G"))


class TestSuffixPatternsAreSheetData(unittest.TestCase):
    def test_patterns_are_declared_and_valid(self):
        # The fix is sheet data, not a matcher change: both sheets carry
        # a compiling pattern, and the pattern + the suffix rule are
        # recorded in the sheet notes (traceability for the next reader).
        for mpn in ("MP1584EN", "AMS1117-3.3"):
            sheet = BUNDLED.get_by_mpn(mpn)
            self.assertIsNotNone(sheet)
            self.assertTrue(sheet.model_pattern, mpn)
            self.assertIn("model_pattern", " ".join(sheet.notes), mpn)

    def test_no_schema_change(self):
        # Matching fix only: schema v2, sheet versions untouched.
        from layout_polish.checkers.constraint_sheet import SCHEMA_VERSION

        self.assertEqual(SCHEMA_VERSION, 2)
        for sheet in BUNDLED.sheets:
            self.assertEqual(sheet.sheet_version, 1)


if __name__ == "__main__":
    unittest.main()
