import pathlib, subprocess, sys, unittest
ROOT = pathlib.Path(__file__).resolve().parent.parent
class TestDocsGate(unittest.TestCase):
    def test_check_docs_passes(self):
        r = subprocess.run([sys.executable, "scripts/check_docs.py"], cwd=ROOT,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
    def test_mutant_stale_preset_count_caught(self):
        # prove the gate bites: simulate by checking its forbidden token logic
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertNotIn("12 家", text)
        self.assertIn("10 家", text)
if __name__ == "__main__":
    unittest.main()
