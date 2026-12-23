"""scripts/demo.sh, run for real with stand-ins for docker and curl."""
from __future__ import annotations

import os
import shutil
import subprocess  # nosec B404 - fixed argv, runs our own script
import sys
import tempfile
from pathlib import Path
from unittest import skipIf, skipUnless

from django.test import SimpleTestCase

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


@skipIf(os.name == "nt", "bash on Windows may be WSL's, which sees other paths")
@skipUnless(shutil.which("bash"), "needs bash")
class DemoScriptTests(SimpleTestCase):
    def _run(self, docker):
        """Run the script in an empty checkout; return its exit code and its words."""
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        (folder / "scripts").mkdir()
        shutil.copy(SCRIPTS / "demo.sh", folder / "scripts" / "demo.sh")
        (folder / ".env").touch()
        for name, body in (("docker", docker + "\n"), ("curl", "exit 0\n")):
            tool = folder / "bin" / name
            tool.parent.mkdir(exist_ok=True)
            tool.write_text("#!/bin/bash\n" + body, encoding="utf-8")
            tool.chmod(0o755)
        proc = subprocess.run(  # nosec B603 B607 - fixed argv
            ["bash", "scripts/demo.sh"], cwd=folder, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
            env={**os.environ, "PATH": f"{folder}/bin{os.pathsep}{os.environ['PATH']}"},
        )
        return proc.returncode, proc.stdout + proc.stderr

    def test_on_linux_the_containers_write_as_the_person_who_started_them(self):
        _, said = self._run('case "$*" in *up*) echo "as=$KAZI_RUN_AS;" ;; esac')
        me = f"{os.getuid()}:{os.getgid()}" if sys.platform == "linux" else ""
        self.assertIn(f"as={me};", said)

    def test_a_login_token_that_cannot_be_made_is_said_with_the_reason(self):
        code, said = self._run(
            'case "$*" in *drf_create_token*) echo "User demo does not exist" >&2; exit 1 ;; esac',
        )
        self.assertEqual(code, 1)
        self.assertIn("Could not make a login token for the demo user:\nUser demo does not exist\n", said)
