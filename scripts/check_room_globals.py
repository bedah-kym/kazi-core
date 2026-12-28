#!/usr/bin/env python3
"""Ratchet: page scripts that ask which chat is on screen.

A script that asks at the moment it acts gets the wrong answer once another chat was opened. Parts in
`js/rooms/` are handed their room instead (see `js/room-host.js`). This counts the old way per file:
a new use fails, and so does a count that is no longer reached, so `scripts/room_globals_baseline.json`
only shrinks. `--update-baseline` lowers counts and never raises one.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASELINE = Path("scripts") / "room_globals_baseline.json"
ASKS = re.compile(r"\b(?:currentRoomId|getCurrentSocket)\b")


def counts(root: Path) -> dict[str, int]:
    backend = root / "Backend"
    files = [*backend.glob("*/static/**/*.js"), *backend.glob("*/templates/**/*.html")]
    found = {path.relative_to(root).as_posix(): len(ASKS.findall(path.read_text(encoding="utf-8")))
             for path in files if "vendor" not in path.parts}
    return {name: found[name] for name in sorted(found) if found[name]}


def problems(now: dict[str, int], allowed: dict[str, int]) -> list[str]:
    wrong = []
    for name in sorted({*now, *allowed}):
        have, may = now.get(name, 0), allowed.get(name, 0)
        if have > may:
            wrong.append(f"{name}: asks {have} times which chat is on screen, {may} allowed. "
                         "Make it a part in Backend/chatbot/static/js/rooms/, which is handed its room.")
        elif have < may:
            wrong.append(f"{name}: asks {have} times, the list says {may}. "
                         "Good: run scripts/check_room_globals.py --update-baseline and commit the list.")
    return wrong


def main(argv: list[str], root: Path = ROOT) -> int:
    now = counts(root)
    allowed = json.loads((root / BASELINE).read_text(encoding="utf-8"))
    if "--update-baseline" in argv:
        allowed = {name: min(have, allowed[name]) for name, have in now.items() if name in allowed}
        (root / BASELINE).write_text(json.dumps(allowed, indent=2) + "\n", encoding="utf-8", newline="\n")
    wrong = problems(now, allowed)
    print("\n".join(wrong) or f"check_room_globals: OK ({sum(now.values())} uses left in {len(now)} files)")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
