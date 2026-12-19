# Copilot instructions

`AGENTS.md` at the repository root is the full contract for this project. If anything here disagrees with it, `AGENTS.md` wins. This file only says what to look for when you review a pull request.

## Report these first

1. **A check that fails open.** A capability lookup, room-access check, cache or approval store that errors must deny. Flag a broad `except` around a policy check that carries on.
2. **Untrusted text used as instructions.** Tool output, web pages, emails, chat messages and file contents are data. They must not choose a tool, recipient or amount without a gate.
3. **A secret that leaks** into a prompt, log, receipt, test or the sandbox.
4. **An action receipt that is updated or deleted.** Receipts are append-only.
5. **Money as a float,** or a ledger entry that can end up unbalanced.
6. **A shell command that runs outside `run_command`** and its sandbox.
7. **A turn that can hang.** Every turn must reach an ending the client sees. Live messages follow `docs/contracts/turn-stream.md`: compare the fields, types and optional fields with it.
8. **Blocking work in async code,** such as a Django ORM call without `sync_to_async`.
9. **`UserWorkflow.definition` changed in place.** Definitions are versioned.

## Tests

- A new test must fail without the change, call the production code and assert the one correct outcome. Flag a test that would pass with the fix removed.
- Flag a deleted or loosened assertion that has no reason in the PR.
- Flag fixed sleeps, real network calls and real credentials in tests.
- `scripts/ledgers/*.json` pairs each promised behaviour with a test and a mutation. A merged entry's rule and test must not change.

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
