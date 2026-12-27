# Plan: #584 The protected-path guard covers every worktree
Status: approved by the maintainer on 2026-12-27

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
- Always do today's check against the project folder as well, so nothing blocked today becomes allowed.
- An unreadable or malformed `.git` file leaves the project folder's protection in place. A worktree whose own `.git` file is like that is not recognised, so only the project folder is checked. Git does not work in such a worktree either.
- Anything else that stops the check, such as a list that cannot be read or a `.git` pointer that loops, blocks the edit and says why. The cost: a damaged list blocks every edit in that checkout until a human repairs it.
- Use the project's pattern list and the edited checkout's own list, so an old main checkout or a shortened list in a worktree does not open a gap.
- Read git's own pointer files. No git command runs on each edit.

## Verification (executable)
- `python Backend/manage.py test tests.test_protect_paths_hook`: runs the real hook against real git worktrees. CI shows 6 of the first 10 tests failing on the commit without the fix. The ledger shows that all 19 can fail.
- Failure paths covered: nested worktree, sibling worktree, a session in a worktree editing another checkout, a new folder, a list that differs between checkouts, another repository, odd `.git` files, the human override.
- Ledger `585-guard-worktrees.json`: 19 entries, one per behaviour, each with a mutation its test must catch, run by the `Ledger gate` CI check.
- Injection corpus cases added: none.

## After the merge
The desktop app runs the hook from the main checkout. Update that checkout, then try one edit of a protected file in a worktree: it must be blocked.

## Rollback
Revert the commit. Nothing is stored.

## Open questions for the human
None. Both exact patches were approved on 2026-12-27.
