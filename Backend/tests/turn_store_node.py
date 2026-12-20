"""Subprocess helper for the JS turn-store tests."""
from __future__ import annotations

import subprocess  # nosec B404 - test infra spawns fixed-argv node


def run_node(args, stdin_text, timeout):
    return subprocess.run(  # nosec B603 B607 - fixed argv node, no shell
        args,
        input=stdin_text,
        capture_output=True,
        encoding="utf-8",
        timeout=timeout,
        check=False,
    )
