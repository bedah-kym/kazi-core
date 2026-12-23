"""scripts/demo.sh, run for real with stand-ins for docker and curl."""
from __future__ import annotations

import os
import shutil
import subprocess  # nosec B404 - fixed argv, runs our own script
import tempfile
from pathlib import Path
from unittest import skipIf, skipUnless

from django.test import SimpleTestCase

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


@skipIf(os.name == "nt", "bash on Windows may be WSL's, which sees other paths")
@skipUnless(shutil.which("bash"), "needs bash")
class DemoScriptTests(SimpleTestCase):
    def _run(self, env_file, docker):
        """Run the script in an empty checkout; return its exit code, its words and docker's calls."""
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        (folder / "scripts").mkdir()
        shutil.copy(SCRIPTS / "demo.sh", folder / "scripts" / "demo.sh")
        (folder / ".env").write_text(env_file, encoding="utf-8")
        for name, body in (("docker", f'echo "$@" >> "{folder}/calls"\n{docker}\n'), ("curl", "exit 0\n")):
            tool = folder / "bin" / name
            tool.parent.mkdir(exist_ok=True)
            tool.write_text("#!/bin/bash\n" + body, encoding="utf-8")
            tool.chmod(0o755)
        proc = subprocess.run(  # nosec B603 B607 - fixed argv
            ["bash", "scripts/demo.sh"], cwd=folder, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
            env={**os.environ, "PATH": f"{folder}/bin{os.pathsep}{os.environ['PATH']}"},
        )
        calls = folder / "calls"
        return proc.returncode, proc.stdout + proc.stderr, calls.read_text(encoding="utf-8") if calls.exists() else ""

    def test_it_starts_nothing_on_a_database_that_is_not_its_own(self):
        code, said, calls = self._run('DATABASE_URL="postgres://me:fake-token@db.example.com:5432/live"\n', "exit 0")
        self.assertEqual((code, calls), (1, ""))
        self.assertIn("Nothing was started.", said)
        self.assertNotIn("fake-token", said)

    def test_a_login_token_that_cannot_be_made_is_said_with_the_reason(self):
        code, said, _ = self._run(
            "DATABASE_URL=postgres://kazi:fake-token@db:5432/kazi\n",
            'case "$*" in *drf_create_token*) echo "User demo does not exist" >&2; exit 1 ;; esac',
        )
        self.assertEqual(code, 1)
        self.assertIn("Could not make a login token for the demo user:\nUser demo does not exist\n", said)
