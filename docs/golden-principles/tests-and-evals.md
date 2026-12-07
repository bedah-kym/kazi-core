# Golden principles: tests and evals

> **Never be lazy in testing, tokens be damned.**
> Tests are the last line of defense against bad code. Writing the extra test, running the extra
> lane and proving the test can fail always cost less than a bug in an agent that runs commands on
> someone's machine. This applies to every author: people, Claude, DeepSeek, any agent.

Prefer tasks that are hard to solve and easy to verify. Every change ships its verifier.

## A test must be able to fail
- DO write the failing test first for a bug fix. Show it failing, then passing.
- DO show every new test failing without the change: against `main` for a bug fix, against the
  previous commit for a review fix. Paste that failure in the PR. A test that passes either way proves
  nothing. (#303, caught in review: a history test never sent the message it claimed to exclude.)
- DO make it fail for the right reason: the assertion, not an import or setup error. For a new feature
  or a test-only change, where `main` has nothing to fail against, revert or break the guarded line and
  show the test failing on that. (#303 ran its new websocket tests on `main` with the runner stubbed.)
- DO call the production code. A test that re-implements the logic it checks can never fail when that
  logic breaks. (#303, caught in review: a claim-race test in `orchestration/test_turns.py` wrote the
  database update by hand instead of calling `claim_next_queued`.)
- DO assert the one correct outcome. Accepting any of several end states hides the bug. (#303: a
  shutdown test accepted any terminal state, including `completed`, so it passed without the fix.)
- DO assert what the user sees, not only the state: the saved notice, its exact text, the frame that
  reaches the room. (#303, caught in review: queued messages that never ran got the notice "Some steps
  may already have run".)

## Never weaken a test to make it pass
- DON'T delete or loosen an assertion without saying why in the PR. (#303: the lite test stopped
  checking the "reply saved" frame, which is the frame behind the old empty-bubble bug.)
- DON'T raise a pinned number (query count, token count, timing) without the measured list behind it
  in the PR, and remove what is duplicated first. (#303: a query pin went from 9 to 20 with a one-line
  reason and no measured list.)
- DON'T change an existing test's expectation unless the contract really changed. Say what changed.

## Test at the real layer
- DO mock below the boundary you are testing, never above it. Fake the model at the LLM client; use
  the real consumer, runner, database rows and channel layer. (#298: a DeepSeek cut-off mapped to
  `tool_use`, and a delegated stop reason cut from the result, both passed tests that mocked above them.)
- DO mock the LLM (`get_llm_client()`). Tests never touch the network or a real provider.
- DO build provider tests from recorded real responses: cut-offs, broken arguments, refusals, errors.
- Provider adapters: one multi-step tool-call fixture per provider. Check that reasoning and tool
  results stay coherent inside a turn and reset on a new user message.

## Concurrency, timing and bounds
- DO make racers really race: synchronise them with a barrier or event at the production seam, so both
  have read before either writes. Two tasks on one executor cannot overlap and prove nothing. (#303.)
- DO wait on the condition that matters (the paused row leaves `paused`), never a fixed sleep or a
  condition that is already true. Give every wait a timeout so a regression fails instead of hanging.
- DO prove a time bound by stalling the dependency (a database call that never returns) and asserting
  the bound still holds.
- DO pin time and timezone in reminder and schedule tests.

## Isolation
- DO reset module-level state in `setUp` with `addCleanup`: circuit breakers, caches, registries,
  singletons. (#303: one test left a tool's circuit breaker open and broke a later module, but only in
  the full-suite order.)
- DO run every touched test module alone and in the full suite. Order-dependent failures hide in both.
- DO close every DB connection a worker thread opens (`connection.close()` in a `finally`). When you
  stall a helper that already closes, patch below it, not the helper itself. In a serial run (as in
  CI) the test runner fails a test that leaves one open. (Until it did, the leak only showed on the
  Postgres lane, after every test had passed: "test_kazi_test is being accessed by other users". On
  SQLite, Django ignores `close()`, so the hermetic lane never sees it.)

## Failure paths and honesty
- DO test failure paths: provider timeout, Redis eviction, approval expired, circuit breaker open,
  a write that fails, a shutdown mid-step.
- DO test that what Kazi says matches what happened. In #303 the most serious finds were of this kind:
  a pending approval reported as waiting after it was erased, and a shutdown recorded as the user's
  cancel.
- DON'T assert on LLM prose. Assert on structure: chosen tool, parameters, status, receipt, saved text
  that the harness wrote.

## Fix rounds never undo earlier rounds
A PR that goes through review rounds keeps an **invariant ledger**, `scripts/ledgers/<pr>-<slug>.json`.
Each entry is one behaviour the PR promised, the test that proves it, and a one-line mutation that
must make that test fail. `python scripts/gate.py <ledger>` runs every ledger test, then every
mutation, then the named suites and CI's lint and bandit. It exits 1 on anything, including a ledger
that checks nothing or a mutation that only breaks an import. The format is in
`scripts/ledgers/README.md`.

The PR's author creates the ledger at the first review round, or in round 1 when the plan already
lists what must hold. A PR merged in one round needs none.

Why: in #328, round 2 silently dropped round 1's stop line after a cleanup error, and round 3 lost a
cancel guard that round 2 relied on. Each round's own tests were green. The tests pinned one
assertion each, not everything the function promised. Each fix was free to rewrite settled code, and
each review read only the round's delta.

- DO add a ledger entry for every finding you fix (review, reviewer subagent, CodeRabbit), in the same
  commit. An entry is a behaviour ("a cleanup error still sends the stop line and one terminal"), not
  a line number.
- DO run the gate at the start of a fix round, before touching code (the health check), and again
  on the round's final commit. Paste both outputs in the PR. The `Ledger gate` CI check (on every PR,
  and nightly on `main`) counts as either run when it is green on that pushed commit (the round's
  starting head, or its final commit), its log lists this PR's ledger, and the rest of CI is green on
  that commit. Link that run. CI splits the
  mutations across four shard jobs, so the evidence is the whole run: every shard job and the
  `ledger-gate` job green. A local `--shard I/N` run is never the final run. A mutation from an earlier round that
  now survives is a regression, whatever the new tests say.
- DON'T change an entry's `rule` or `test`, and never remove an entry, to get the gate green. You may
  add entries. The allowed edits are both to the `mutation`: re-anchor it to the same behaviour when
  the code has moved (a broken anchor fails the gate on purpose), or make it stronger when it survives
  against a sound test. Retire an entry only when its behaviour is removed on purpose, with the
  maintainer's OK quoted in the PR, by marking it in place (`"retired": {"pr": ..., "ok": "..."}`,
  see `scripts/ledgers/README.md`), never by deleting it.
- DON'T rewrite code that an existing entry covers unless the finding you are fixing needs it. When
  you must, say which entries you re-proved.
- DO run `python scripts/gate.py --touching origin/main` before a PR leaves draft, so earlier PRs'
  promises keep holding after merge. It picks every ledger whose mutation files or test modules the
  branch changes, and fails if a merged ledger was deleted or renamed, or an entry was removed or had
  its rule or test changed. It passes at once when no ledger covers your files, and it sees
  uncommitted changes too. Every CI check green on the PR's current head counts for it: `Ledger gate`
  runs the same ledgers and mutations across four shards, its shard 1 runs the ledgers' named suites
  with `--parallel 2`, and `lint-and-test` runs the lint. A green run on an older commit does not
  count. Prefer CI on a small machine: a branch that touches the turn stream reruns most v2 ledgers,
  and on 2026-12-07 the local run took over 30 minutes and timed out where CI takes a few.
- DO review the whole PR against its base with the ledger in hand, never only the latest round's diff.
  Check that each entry is still true in the code, not only that its test passes.
- DO turn a bug class that comes back twice into a standing rule in the agent's instructions. Example,
  from #328 rounds 4 and 6: a caught `CancelledError` is re-raised only when the task really is being
  cancelled (`asyncio.current_task().cancelling()`). One the channel layer raises on its own is a
  failed send, and is handled at every await: cleanup, stop line, flush, and the send itself
  (`send_group`). Test each await with a layer that raises there, and give each one its own ledger
  entry.
- The gate refuses to run in a checkout that has an env file, because settings load it with override
  and the tests would reach real services. Run it in a worktree without one. Tests get only an
  allowlisted environment (no provider keys).
- A test run that outlives 15 minutes (`GATE_RUN_TIMEOUT`) is killed and fails the gate as "hung". A
  test with an unbounded wait must fail, never hang. (#328: removing one guard made a test hang at
  event-loop teardown instead of failing, and the gate waited all night.)
- If a gate run is killed mid-mutation, the next run restores the file from its `.gate-orig` copy
  first. Never "fix" code that a killed run left mutated.

## Before calling it done
- DO run CI's exact commands, not a narrower version. (#303: a narrower Bandit run passed and CI
  failed.) The blocking set, from `.github/workflows/main.yml`:
  ```bash
  flake8 Backend --count --statistics --select=E,W,F --ignore=E501,E402,W503 --max-line-length=127 --max-complexity=10
  flake8 scripts --count --statistics --select=E,W,F --ignore=E501,E402,W503 --max-line-length=127 --max-complexity=10
  bandit -r Backend --skip B101 -lll
  bandit -r Backend --skip B101,B110
  bandit -r scripts --skip B101,B110
  python scripts/check_boundaries.py
  python scripts/check_architecture_model.py
  ```
  For a PR in fix rounds, add the round's gate run: `python scripts/gate.py scripts/ledgers/<name>.json`,
  or the green `Ledger gate` CI run on the final pushed commit that counts for it (see "Fix rounds never
  undo earlier rounds").
  If the workflow changes, update this list in the same PR.
- DO run a live check for sensitive or core changes, driven like a real user, plus a stress test past
  the limits. Tests are the last line of defense, not the only one: live runs and outside review found
  bugs every test missed.
- DO give each new capability a scenario: a goal, a fixture, and a verifier script that exits 0 or 1.
  No verifier, no merge.
- DON'T call work done on "should work". Paste the command and the output tail.
