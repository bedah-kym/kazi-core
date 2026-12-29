"""Subprocess helper for the JS turn-store tests."""
from __future__ import annotations

import subprocess  # nosec B404 - test infra spawns fixed-argv node
import tempfile
from pathlib import Path

LONGEST_ARGUMENT = 30_000  # Windows takes 32,767 characters in all, Linux 131,072 in one argument


def run_node(args, stdin_text, timeout):
    with tempfile.TemporaryDirectory() as folder:
        if len(args) == 3 and args[1] == "-e" and len(args[2]) > LONGEST_ARGUMENT:
            script = Path(folder) / "script.cjs"
            script.write_text(args[2], encoding="utf-8")
            args = [args[0], str(script)]
        return subprocess.run(  # nosec B603 B607 - fixed argv node, no shell
            args,
            input=stdin_text,
            capture_output=True,
            encoding="utf-8",
            timeout=timeout,
            check=False,
        )
