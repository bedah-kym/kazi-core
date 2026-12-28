# Plan: #590 Hiding secrets in a long text needs little memory
Status: approved by the maintainer on 2026-12-28

## Goal
The memory that `_pattern_finds` needs grows with the number of secrets it finds, not with the length of the text.

## Non-goals
- No pattern, label or order of patterns changes.
- What is hidden stays exactly the same.

## Touches
- Paths: `Backend/orchestration/security_policy.py`, `Backend/orchestration/test_quoted_secrets.py`, `scripts/ledgers/580-quoted-secrets.json` (Q08's mutation is anchored on the new line; its rule and test stay)
- Protected paths? yes (`security_policy.py`)
- Contracts, migrations, approvals, payments, secrets? it is the code that hides secrets

## Risk class of any new action
None.

## Approach
- Today two lists hold one entry per character once a pattern has matched.
- The patch keeps one entry per label instead: where the label is now, and which part of the original text it stands for. A place between labels is worked out from the label before it.
- A later pattern that cuts a label keeps what is left of it, as today.

## Verification (executable)
- `python Backend/manage.py test orchestration.test_quoted_secrets orchestration.test_stream_redaction`
- Old and new code compared on 390,018 random texts with 3,951,123 finds, also with made-up patterns that cut labels in every way: the same places every time.
- Measured on 1,000,000 characters:

| Text | Before | After |
|---|---|---|
| one secret | 80.9 MB, 0.50 s | 2.0 MB, 0.44 s |
| 37,000 secrets | 73.8 MB, 0.62 s | 15.5 MB, 0.45 s |

- New tests: one holds the memory down, one pins the exact places when patterns cut each other's labels. The old behaviour stays covered by the random texts already in the file.
- Injection corpus cases added: none.

## Rollback
Revert the commit. Nothing is stored.
