#!/usr/bin/env python3
"""PreToolUse hook: block agent edits to protected paths.

Local guardrail against accidents, not a security boundary. The hard layer is
CODEOWNERS + branch protection. Fails open (with a warning) if input is malformed,
so a hook bug never bricks the session. Blocks if it has a path and cannot check it.

A human can allow edits for a session:  KAZI_ALLOW_PROTECTED=1 claude
Exit code 2 = block; stderr is shown to the agent.
"""
import fnmatch
import json
import os
import sys
from pathlib import Path

ROOT = Path(os.environ.get("CLAUDE_PROJECT_DIR", ".")).resolve()
PATTERNS = Path(".claude") / "protected_paths.txt"


def matches(rel: str, pattern: str) -> bool:
    return fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(rel, pattern.replace("**/", ""))


def matching_pattern(rel: str, checkout: Path) -> str | None:
    """The first pattern that protects ``rel``, in the session's list or the edited checkout's own."""
    for pattern_file in dict.fromkeys((ROOT / PATTERNS, checkout / PATTERNS)):
        if not pattern_file.exists():
            continue
        for line in pattern_file.read_text(encoding="utf-8").splitlines():
            pattern = line.strip()
            if not pattern or pattern.startswith("#"):
                continue
            if matches(rel, pattern):
                return pattern
    return None


def git_dir(checkout: Path) -> Path:
    """The repository a checkout belongs to: the same folder for the main checkout and every worktree."""
    dot_git = checkout / ".git"
    if dot_git.is_dir():
        return dot_git.resolve()
    own = checkout / dot_git.read_text(encoding="utf-8").strip().removeprefix("gitdir: ")
    common = own / "commondir"
    return (own / common.read_text(encoding="utf-8").strip()).resolve() if common.exists() else own.resolve()


def checkout_of(path: Path) -> Path:
    """The checkout of this repository that holds ``path``, or the project folder.

    The desktop app sets CLAUDE_PROJECT_DIR to the main checkout even for a session in a worktree.
    """
    for parent in path.parents:
        if (parent / ".git").exists():
            try:
                return parent if git_dir(parent) == git_dir(ROOT) else ROOT
            except (OSError, ValueError):  # an odd .git: keep to the project folder
                return ROOT
    return ROOT


def protecting(path: Path) -> tuple[str, str] | None:
    """``(relative path, pattern)`` when the project folder or the file's own checkout protects ``path``."""
    for checkout in dict.fromkeys((ROOT, checkout_of(path))):
        if path.is_relative_to(checkout):
            rel = path.relative_to(checkout).as_posix()
            pattern = matching_pattern(rel, checkout)
            if pattern:
                return rel, pattern
    return None


def main() -> int:
    if os.environ.get("KAZI_ALLOW_PROTECTED") == "1":
        return 0
    try:
        payload = json.load(sys.stdin)
        file_path = (payload.get("tool_input") or {}).get("file_path")
    except Exception as exc:  # malformed input: warn, allow
        print(f"protect_paths: cannot parse hook input ({exc}); allowing", file=sys.stderr)
        return 0
    if not file_path:
        return 0
    try:
        found = protecting((ROOT / file_path).resolve())
    except Exception as exc:  # cannot tell: any other exit code than 2 would allow the edit
        print(
            f"BLOCKED: cannot check whether '{file_path}' is protected ({type(exc).__name__}: {exc}).\n"
            "Do not route around this. Tell the human what could not be read.",
            file=sys.stderr,
        )
        return 2
    if found:
        rel, pattern = found
        print(
            f"BLOCKED: '{rel}' is a protected path (matches '{pattern}').\n"
            "Do not route around this. Copy docs/plans/TEMPLATE.md, state why the change "
            "is needed and what verifies it, then ask the human. They can allow edits for a "
            "session with KAZI_ALLOW_PROTECTED=1.",
            file=sys.stderr,
        )
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
