# Invariant ledgers

One ledger per PR that goes through review rounds (AGENTS.md non-negotiable 10). The gate,
`scripts/gate.py`, runs it at the start and end of every round (the `Ledger gate` CI check runs it on
every PR and nightly on `main`; a green run on the round's starting head or final commit counts as
that run only when its log lists this PR's ledger and the rest of CI is green on that commit, and the
PR links it), so a later fix can never quietly undo
an earlier one. CI splits the mutations across four shards that run side by side (`--shard I/N`;
shard 1 also runs the ledger tests), and the check passes only when all four pass. The rules and the incident behind them are in
[`docs/golden-principles/tests-and-evals.md`](../../docs/golden-principles/tests-and-evals.md),
"Fix rounds never undo earlier rounds".

## Format

```json
{
  "pr": 328,
  "branch": "feat/stream-v2-won-endings",
  "suites": ["chatbot.test_stream_won_endings", "chatbot.test_stream_v2"],
  "entries": [
    {
      "id": "L01",
      "since": "r1",
      "rule": "Every turn-path group send is bounded, so a stalled layer cannot hold a terminal.",
      "test": "chatbot.test_stream_won_endings.WonEndingTests.test_an_out_of_run_terminal_is_bounded_with_a_stalled_layer",
      "mutation": {
        "file": "chatbot/stream_protocol.py",
        "old": "            timeout=TRANSPORT_SEND_SECONDS,",
        "new": "            timeout=None,"
      }
    }
  ]
}
```

- `rule`: one sentence, a behaviour, not a line number.
- `test`: a Django test label, run from `Backend/`.
- `mutation`: `old` must occur exactly once in `Backend/<file>` (LF; a CRLF checkout is handled). With
  `new` in place, `test` must FAIL. The gate restores the file byte for byte afterwards.
- `mutation` may also be a list of such sites, broken together. Use one only when a behaviour is
  held by several walls on purpose, so no single break can fail the test. (#328: a layer-raised
  `CancelledError` is absorbed both in `send_group` and in the coordinator's guards.) Each site's
  anchor must still occur exactly once, and every site is restored afterwards.
- `suites`: the touched modules, run once with `--parallel 2`.
- No commit hash goes in the ledger: a commit cannot name itself, so recording one only adds
  commits. The gate output pasted in the PR names the head it ran on.

## Rules
- Name it `<pr>-<slug>.json`. The PR's author creates it at the first review round.
- Add an entry in the same commit as the fix it proves.
- Never change an entry's `rule` or `test`, and never remove an entry, to get the gate green. The one
  allowed edits are both to the `mutation`, never the test: re-anchor it when code moves and the anchor
  breaks, or make it stronger when it survives against a sound test.
  Retire an entry only when its behaviour is removed on purpose, with the maintainer's OK quoted in
  the PR. Retire it in place, never delete it: add
  `"retired": {"pr": <the PR that removes the behaviour>, "ok": "<the maintainer's OK, quoted>"}` and
  leave its id, rule, test and mutation as they were. The gate then neither tests nor mutates it, logs
  it with its quoted OK, and fails a retirement without both fields or of an entry that was never
  merged. Within a PR, a merged retirement keeps its record; removing the record brings the entry back.
- A mutation must make its test fail (an assertion or an exception in the code under test). One that
  only breaks an import or the syntax is reported as broken, not caught.
- Use the strongest one-line break: remove the guard (`if guard:` to `if False:`), don't nudge a
  constant. (#328: cutting a 0.05 s grace to 0 survived on Windows' 15 ms timer tick. Removing the
  grace was caught.)
- When the same guard appears in several places, give each one its own entry and test. (#328: one
  test covered a cancel guard repeated at three stages, and it reached only one of them.)
- Ledgers stay after merge: `python scripts/gate.py --touching origin/main` runs every ledger whose
  files a later branch changes.
- Run the gate in a checkout with no env file: it refuses otherwise.
