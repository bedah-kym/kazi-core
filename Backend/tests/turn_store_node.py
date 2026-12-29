"""Subprocess helper for the JS turn-store tests."""
from __future__ import annotations

import os
import subprocess  # nosec B404 - test infra spawns fixed-argv node
import tempfile

# Windows takes 32,767 characters for the whole command line, Linux 128 KB for one argument.
LONGEST_ARGUMENT = 20_000


def run_node(args, stdin_text, timeout):
    if args[1] != "-e" or len(args[2]) <= LONGEST_ARGUMENT:
        return _run(args, stdin_text, timeout)
    with tempfile.TemporaryDirectory(prefix="kazi-node-") as folder:
        name = os.path.join(folder, "script.js")
        with open(name, "w", encoding="utf-8", newline="\n") as script:
            script.write("process.argv.splice(1, 1);\n" + args[2])  # the arguments stand where "-e" puts them
        return _run([args[0], name, *args[3:]], stdin_text, timeout)


def _run(args, stdin_text, timeout):
    return subprocess.run(  # nosec B603 B607 - fixed argv node, no shell
        args,
        input=stdin_text,
        capture_output=True,
        encoding="utf-8",
        timeout=timeout,
        check=False,
    )
