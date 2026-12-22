"""CI runs every browser check there is. The checks themselves are in e2e/harness and test themselves in selftest.js."""
from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess  # nosec B404 - runs our own script
import tempfile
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

    @unittest.skipUnless(shutil.which("bash"), "run.sh needs bash")
    def test_run_sh_refuses_what_would_check_nothing(self):
        """A misspelt step or an argument nobody reads must not look like a pass."""
        for steps, arguments, said in (
            ("contrst", [], "no such check: contrst"),
            ("contrast", ["--check"], "--check is for the run check"),
        ):
            with self.subTest(steps=steps):
                # Without the refusal it would go on to migrate and serve: the stand-in for python stops it there.
                command = 'python() { return 3; }; export -f python; HARNESS_STEPS="$0" exec bash e2e/harness/run.sh "$@"'
                ran = subprocess.run(  # nosec B603 - fixed command, our own script
                    [shutil.which("bash"), "-c", command, steps, *arguments],
                    cwd=HARNESS.parents[1], capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(ran.returncode, 2, ran.stderr)
                self.assertIn(said, ran.stderr)

    def test_a_page_with_a_theme_is_found_however_it_gets_it(self):
        spec = importlib.util.spec_from_file_location("themed_pages", HARNESS / "themed_pages.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        script = '<script src="{% static \'js/theme.js\' %}"></script>'
        templates = {
            "base.html": script, "own.html": script, "child.html": '{% extends "app/base.html" %}',
            "grandchild.html": '{% extends "app/child.html" %}', "partial.html": script,
            "including.html": '{% include "app/partial.html" %}', "plain.html": "<p>No theme</p>",
        }
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder) / "app"
            (app / "templates" / "app").mkdir(parents=True)
            for name, text in templates.items():
                (app / "templates" / "app" / name).write_text(text, encoding="utf-8")
            pages = ("own", "child", "grandchild", "including", "plain")
            (app / "views.py").write_text("\n".join(f'render(request, "app/{page}.html")' for page in pages), encoding="utf-8")
            found = module.themed_pages(Path(folder))
        self.assertEqual(found, {"app/own.html", "app/child.html", "app/grandchild.html", "app/including.html"})
