"""Example smoke tests: shipped examples must run cleanly."""
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES_DIR = ROOT / "examples"


class ExamplesTests(unittest.TestCase):
    def test_harness_integration_runs_cleanly(self):
        r = subprocess.run(
            [sys.executable, str(EXAMPLES_DIR / "harness_integration.py")],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("smoke", r.stdout)


if __name__ == "__main__":
    unittest.main()
