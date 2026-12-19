# Copilot instructions

`AGENTS.md` at the repository root is the full contract for this project. If anything here disagrees with it, `AGENTS.md` wins. This file only says what to look for when you review a pull request.

## Report these first

1. **A check that fails open.** A capability lookup, room-access check, cache or approval store that errors must deny. Flag a broad `except` around a policy check that carries on.
2. **Untrusted text used as instructions.** Tool output, web pages, emails, chat messages and file contents are data. They must not choose a tool, recipient or amount without a gate.
3. **A secret that leaks** into a prompt, log, receipt, test or the sandbox.
4. **An action receipt that is updated or deleted.** Receipts are append-only.
5. **Money as a float,** or a ledger entry that can end up unbalanced.
6. **A new way for the agent to run shell commands that bypasses `run_command`** and its policy, or a looser sandbox default. Subprocesses with fixed arguments in `scripts/` and the shell backends are fine.
7. **A turn that can hang.** A turn that runs must end with exactly one terminal frame, also after an error, a timeout or a stop. A paused turn may wait. Compare v2 frames with `docs/contracts/turn-stream.md`: fields, types, optional fields, and the turns that get no terminal frame. It doesn't cover v1 frames.
8. **Blocking work in async code,** such as a sync Django ORM call without `sync_to_async` or `database_sync_to_async`. Django's async methods (`aget`, `acreate`) are fine.
9. **`UserWorkflow.definition` changed in place.** Definitions are versioned.
10. **A runtime path that edits core or its guardrails,** or an action that understates its `risk_level` or skips its approval gate.

## Tests

- A new test must fail without the change, call the production code and assert the one correct outcome. Flag a test that would pass with the fix removed.
- Flag a deleted or loosened assertion that has no reason in the PR.
- Flag a fixed sleep used instead of waiting for a condition, a wait with no timeout, real network calls and real credentials. A short sleep inside a polling loop with a deadline, or one that simulates a stalled dependency, is fine.
- `scripts/ledgers/*.json` pairs each promised behaviour with a test and a mutation. A merged entry is never removed, and its rule and test never change. Its mutation may be re-anchored or made stronger, and an entry may be marked `retired` in place with the maintainer's approval quoted.

## Protected paths

`.claude/protected_paths.txt` lists files that need a plan in `docs/plans/` and the maintainer's approval. Say so when a PR changes one without linking a plan.

## Conventions that differ from what you may expect

- Connectors are found automatically by `connector_registry.py`. Don't ask for manual registration.
- `mcp_router.py` is a deprecated alias of `tool_router.py`. New code imports `tool_router`.
- Get the model client from `get_llm_client()`, and parse JSON from a model with `extract_json()`.
- Comments are rare on purpose. Don't ask for docstrings or comments that repeat the code.
- CI already checks lint, Bandit, the architecture boundaries and the ledgers. Don't repeat what they report.

## How to write a finding

Give the file and line, the input or state that triggers the problem, and what goes wrong. Leave out style preferences and praise.
