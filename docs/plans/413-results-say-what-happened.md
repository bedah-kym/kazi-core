# Plan: #413 A result says what really happened
Status: design approved by the maintainer on 28 December 2026; the changes to protected files wait for their own OK.

## Goal
The tool's result, the turn record, the receipt and what Kazi does next all agree on what happened.

## Non-goals
- No new yes-prompt, no reading of the reply for claims, no second model that judges.
- Two identical calls in one step, and what a turn that ends early shows: later steps of the same plan.
- A failing command inside a saved workflow keeps its present behaviour.
- A service with a shorter time limit of its own still reports a late answer as failed: a later step.

## Touches
- `orchestration/`: `tool_calls.py`, `tool_arguments.py` (new), `llm_client.py`, `llm_openai.py`, `telemetry_rollups.py`
- `chatbot/activity_api.py`, `notifications/services.py`, `notifications/tasks.py`, `workflows/handoffs.py`
- Protected paths? Yes: `agent_loop.py`, `action_receipts.py`, `tool_executor.py`
- Contracts, migrations, payments, secrets? None. Receipts: only what a new receipt says; no saved one changes.

## Risk class of any new action
No new action. WhatsApp notifications start to work: outside-world, only to active people who turned them on and have a number in their profile. A person's own text stays in the app, as with email.

## Approach
1. One place (`tool_calls.py`) says whether a call landed, failed or is unknown. The record, the receipt and the repeat guard all use it.
2. A command with an exit code other than 0 is an error. It does not count against the shell: no retry limit, no block.
3. The repeat guard knows every word for success, so a message that was sent is not sent again by the same call later in the turn.
   A receipt says success only for those words; any other word reads as "Not sure it happened".
4. No answer within the loop's own limit is "unknown", for a helper's call too, and its receipt says "Not sure it happened".
   The nightly error watch counts it as an error, and leaves out a command that failed by itself.
5. No receipt for a call that did not run, a repeat, or a tool that only asked a question back.
6. Arguments that cannot be read are marked by all three provider readers, and the loop refuses the call with a reason.
7. A helper that stopped early returns `partial` with its work, and its row is not "ok".

## What grows, what must hold, what timing it relies on
- Nothing new is stored. There are fewer receipts than before.
- Must hold: only the harness can say that a call did not run, so a tool cannot hide its output from the taint check.
- Timing: the tool time limits are unchanged.

## Verification (executable)
- `python Backend/manage.py test orchestration.test_results_say_what_happened`, first on the old code, then on the new.
- Ledger: `scripts/ledgers/<pr>-results-say-what-happened.json`.
- Failure paths: a failed command, a broken shell, a service that is down, no answer in time, a lost start marker, broken arguments.
- Injection cases: a tool that claims it did not run is still recorded as run.

## Rollback
Revert the PR. There is no migration, and old receipts stay as they are.

## Open questions for the human
None on the design.
