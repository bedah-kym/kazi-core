"""Tests for .claude/hooks/protect_paths.py, run as Claude Code runs it, against real git worktrees."""
from __future__ import annotations

import json
import os
import shutil
import subprocess  # nosec B404 - list argv only, no shell
import sys
import tempfile
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parents[2] / ".claude" / "hooks" / "protect_paths.py"
WORKFLOW = ".github/workflows/ci.yml"
BLOCKED, ALLOWED = 2, 0


def _git(cwd, *args):
    subprocess.run(  # nosec B603 B607 - list argv; git comes from PATH
        ["git", "-c", "user.name=t", "-c", "user.email=example@example.com", *args],
        cwd=str(cwd), check=True, capture_output=True, timeout=60,
    )


def _repo(path):
    (path / ".claude").mkdir(parents=True)
    (path / ".claude" / "protected_paths.txt").write_text(
        "# a comment\n.github/workflows/*\nBackend/**/migrations/*\n", encoding="utf-8")
    _git(path, "init", "-q")
    _git(path, "add", ".")
    _git(path, "commit", "-q", "-m", "start")
    return path


class ProtectPathsHookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="protect-paths-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.main = _repo(self.tmp / "repo")
        self.nested = self.main / ".claude" / "worktrees" / "task"
        self.sibling = self.tmp / "repo-task"
        _git(self.main, "worktree", "add", "-q", "-b", "nested", str(self.nested))
        _git(self.main, "worktree", "add", "-q", "-b", "sibling", str(self.sibling))

    def _run(self, file_path, project, **extra_env):
        env = {k: v for k, v in os.environ.items() if k != "KAZI_ALLOW_PROTECTED"}
        env.update(CLAUDE_PROJECT_DIR=str(project), **extra_env)
        return subprocess.run(  # nosec B603 - list argv, the repo's own hook
            [sys.executable, str(HOOK)], input=json.dumps({"tool_input": {"file_path": str(file_path)}}),
            env=env, cwd=str(self.tmp), capture_output=True, text=True, timeout=60,
        )

    def assert_blocked(self, file_path, project, rel=WORKFLOW):
        done = self._run(file_path, project)
        self.assertEqual(done.returncode, BLOCKED, done.stderr)
        self.assertIn(f"BLOCKED: '{rel}' is a protected path", done.stderr)

    def assert_blocked_unchecked(self, file_path, project):
        done = self._run(file_path, project)
        self.assertEqual(done.returncode, BLOCKED, done.stderr)
        self.assertIn(f"BLOCKED: cannot check whether '{file_path}' is protected", done.stderr)

    def assert_allowed(self, file_path, project, **extra_env):
        done = self._run(file_path, project, **extra_env)
        self.assertEqual((done.returncode, done.stderr), (ALLOWED, ""))

    def test_a_protected_file_in_the_project_folder_is_blocked(self):
        self.assert_blocked(self.main / WORKFLOW, self.main)

    def test_a_protected_file_in_a_nested_worktree_is_blocked(self):
        self.assert_blocked(self.nested / WORKFLOW, self.main)

    def test_a_protected_file_in_a_sibling_worktree_is_blocked(self):
        self.assert_blocked(self.sibling / WORKFLOW, self.main)

    def test_a_session_in_a_worktree_cannot_edit_the_main_checkout_or_another_worktree(self):
        for checkout in (self.main, self.sibling):
            with self.subTest(checkout=checkout.name):
                self.assert_blocked(checkout / WORKFLOW, self.nested)

    def test_a_new_file_in_a_folder_that_does_not_exist_yet_is_blocked(self):
        rel = "Backend/app/migrations/0001_initial.py"
        self.assert_blocked(self.sibling / rel, self.main, rel)

    def test_a_path_only_the_worktrees_own_list_protects_is_blocked(self):
        with open(self.sibling / ".claude" / "protected_paths.txt", "a", encoding="utf-8") as handle:
            handle.write("scripts/gate.py\n")
        self.assert_blocked(self.sibling / "scripts/gate.py", self.main, "scripts/gate.py")

    def test_a_worktree_that_drops_a_pattern_is_still_held_to_the_projects_list(self):
        (self.sibling / ".claude" / "protected_paths.txt").write_text("", encoding="utf-8")
        self.assert_blocked(self.sibling / WORKFLOW, self.main)

    def test_an_unprotected_file_in_any_checkout_is_allowed(self):
        for checkout in (self.main, self.nested, self.sibling):
            with self.subTest(checkout=checkout.name):
                self.assert_allowed(checkout / "Backend/app/views.py", self.main)

    def test_a_file_outside_this_repository_is_allowed(self):
        other = _repo(self.tmp / "other")
        self.assert_allowed(other / WORKFLOW, self.main)
        self.assert_allowed(self.tmp / "notes" / WORKFLOW, self.main)

    def test_a_worktree_with_a_relative_git_pointer_is_covered(self):
        pointer = self.sibling / ".git"
        target = pointer.read_text(encoding="utf-8").strip().removeprefix("gitdir: ")
        pointer.write_text(f"gitdir: {os.path.relpath(target, self.sibling)}\n", encoding="utf-8")
        self.assert_blocked(self.sibling / WORKFLOW, self.main)

    def test_an_unreadable_git_file_does_not_lift_the_projects_protection(self):
        (self.main / ".github").mkdir()
        (self.main / ".github" / ".git").write_bytes(b"\xff\xfe\x81")
        self.assert_blocked(self.main / WORKFLOW, self.main)

    def test_a_git_file_inside_a_protected_folder_does_not_lift_the_protection(self):
        (self.main / ".github").mkdir()
        (self.main / ".github" / ".git").write_text("gitdir: ../.git\n", encoding="utf-8")
        self.assert_blocked(self.main / WORKFLOW, self.main)

    def test_a_project_folder_that_is_not_a_repository_keeps_its_own_protection_only(self):
        plain = self.tmp / "plain"
        (plain / ".claude").mkdir(parents=True)
        shutil.copy(self.main / ".claude" / "protected_paths.txt", plain / ".claude")
        self.assert_blocked(plain / WORKFLOW, plain)
        self.assert_allowed(self.main / WORKFLOW, plain)

    def test_a_project_list_that_cannot_be_decoded_blocks_the_edit(self):
        (self.main / ".claude" / "protected_paths.txt").write_bytes(b"# \xff\n.github/workflows/*\n")
        self.assert_blocked_unchecked(self.main / WORKFLOW, self.main)

    def test_a_worktree_list_that_cannot_be_decoded_blocks_the_edit(self):
        (self.sibling / ".claude" / "protected_paths.txt").write_bytes(b"# \xff\nscripts/gate.py\n")
        self.assert_blocked_unchecked(self.sibling / "scripts/gate.py", self.main)

    def test_a_list_that_cannot_be_read_blocks_the_edit(self):
        own_list = self.sibling / ".claude" / "protected_paths.txt"
        own_list.unlink()
        own_list.mkdir()
        self.assert_blocked_unchecked(self.sibling / "scripts/gate.py", self.main)

    @unittest.skipIf(os.name == "nt", "making a symlink needs extra rights on Windows")
    def test_a_git_pointer_that_loops_blocks_the_edit(self):
        (self.main / ".github").mkdir()
        (self.main / ".github" / ".git").write_text("gitdir: loop\n", encoding="utf-8")
        (self.main / ".github" / "loop").symlink_to("loop")
        self.assert_blocked_unchecked(self.main / WORKFLOW, self.main)

    def test_the_list_is_read_as_utf8_whatever_the_locale(self):
        with open(self.main / ".claude" / "protected_paths.txt", "a", encoding="utf-8") as handle:
            handle.write("# caf\u00e9\n")
        self.assert_allowed(
            self.main / "Backend/app/views.py", self.main, LC_ALL="C", PYTHONUTF8="0", PYTHONCOERCECLOCALE="0")

    def test_a_human_can_still_allow_edits_for_a_session(self):
        self.assert_allowed(self.sibling / WORKFLOW, self.main, KAZI_ALLOW_PROTECTED="1")
