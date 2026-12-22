"""CI runs every browser check there is. The checks themselves are in e2e/harness and test themselves in selftest.js."""
from __future__ import annotations

import re
import unittest
from pathlib import Path

HARNESS = Path(__file__).resolve().parents[2] / "e2e" / "harness"


class UiHarnessTests(unittest.TestCase):
    def test_run_sh_runs_every_browser_check_by_default(self):
        """A check nobody runs is a promise nobody keeps."""
        checks = {path.stem for path in HARNESS.glob("*.js") if "--base-url" in path.read_text(encoding="utf-8")}
        script = (HARNESS / "run.sh").read_text(encoding="utf-8")
        default = re.search(r"\$\{HARNESS_STEPS:-([a-z ]+)\}", script).group(1).split()
        self.assertIn("contrast", checks)
        self.assertEqual(sorted(default), sorted(checks))
