## Linked issue

<!-- Required. `Closes #N` if this PR finishes the issue, `Part of #N` if it is one step. No issue yet? Open one first. -->

## Summary

<!-- What changed and why? -->

## Type of change

- [ ] Bug fix
- [ ] Feature
- [ ] Refactor
- [ ] Documentation
- [ ] Test-only

## Scope

<!-- List key modules/files touched -->

## Validation

- [ ] `python Backend/manage.py check`
- [ ] `python Backend/manage.py test` (or targeted test run)
- [ ] Manual verification completed (if UI or integration change)
- [ ] Each new test shown failing without the change, for the right reason (paste the failure below)
- [ ] Touched test modules run alone and in the full suite
- [ ] CI's exact blocking lint, Bandit and check commands run (the list is in the golden-principles file)
- [ ] No assertion removed or loosened without a reason below; no pinned number raised without the measured list
- [ ] `python scripts/gate.py --touching origin/main` passes, or every CI check is green on this PR's current head (earlier PRs' ledgers still hold)
- [ ] In review rounds: the PR's ledger has an entry for every fixed finding, and the gate's start-of-round and end-of-round outputs are pasted below, or linked as green `Ledger gate` CI runs that count for them

Never be lazy in testing, tokens be damned: see
[the testing golden principles](https://github.com/bedah-kym/kazi-core/blob/main/docs/golden-principles/tests-and-evals.md).

Validation details:

```text
# Paste key command output or short summary
```

## Risk and rollback

<!-- Any migration, data, or operational risk? -->
<!-- How to roll back safely? -->

## Checklist

- [ ] Tests added/updated for changed behavior
- [ ] Docs updated (`README.md`, `AGENTS.md`, or `docs/*`) if needed
- [ ] Security considerations reviewed (auth, permissions, input sanitization)
- [ ] No unrelated changes included
