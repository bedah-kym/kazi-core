# Plan: #584 The protected-path guard covers every worktree
Status: draft

## Goal
An agent's edit of a protected file is blocked in every worktree of this repository, whichever checkout the session started in.

## Non-goals
- `protect_bash.py` stays as it is.
- Files in other repositories stay out of scope.
- The hook stays a guard against accidents, not a security boundary.

## Touches
- Paths: `.claude/hooks/protect_paths.py`, `Backend/tests/test_protect_paths_hook.py`
- Protected paths? yes (`.claude/hooks/*`)
- Contracts, migrations, approvals, payments, secrets? none

## Risk class of any new action
None. The hook only blocks more edits than before.

## Approach
- Find the checkout that holds the edited file: the nearest parent folder with a `.git`.
- If it belongs to the same repository as the project folder, match the path relative to that checkout.
- Otherwise do what the hook does today.
- Use the project's pattern list and the edited checkout's own list, so an old main checkout or a shortened list in a worktree does not open a gap.
- Read git's own pointer files. No git command runs on each edit.

## Verification (executable)
- `python Backend/manage.py test tests.test_protect_paths_hook`: runs the real hook against real git worktrees. CI shows it failing on the commit without the fix, then passing.
- Failure paths covered: nested worktree, sibling worktree, a session in a worktree editing another checkout, a new folder, a list that differs between checkouts, another repository, the human override.
- Injection corpus cases added: none.

## Rollback
Revert the commit. Nothing is stored.

## Open questions for the human
- OK to apply the exact patch?
