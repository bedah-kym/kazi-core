# Plan: #380 the migrations that were never written
Status: approved by Bedan on 2026-12-22 ("Yes, add them": check each change first, a short plan, test on a throwaway database only)

## Goal
The migrations describe the models again, and a test fails when they stop doing so.

## Non-goals
- No model changes. No data changes.
- No edit to `.github/workflows` (not approved). CI already runs the whole test suite in two lanes, so the new test does the job of the `makemigrations --check` line the issue asks for.

## Touches
- Protected paths: five new migration files.
- Tests: `Backend/tests/test_migrations_match_models.py`.

## What each change does

| App | Change | Effect on the database |
|---|---|---|
| notifications `0002` | choices of `event_type`, default order | none |
| travel `0004` | choices of `SearchCache.provider` | none; the column is unchanged |
| users `0019` | 3 index renames; choices of `plan`; help text | renames only |
| workflows `0017` | 8 index renames; choices of `status` | renames only |
| orchestration `0009` | 1 index rename; **1 new index** on receipts (`user`, `action`, `created_at`) | the new index is built |

**Which side is right for the indexes?** The model. The older migrations carry names written by hand, and the models give no name, so Django makes its own. Naming 12 indexes in the models to match would keep the hand-written names for no gain.

**The new receipts index** has been in the model since 2026-02-28 (`ebfecbb`), but nobody wrote its migration. It speeds up "this person's receipts for this action". Receipts stay append-only: an index does not touch rows, and the test checks that the trigger still refuses an edit.

## Risk class of any new action
None added.

## Verification (executable)
- `python Backend/manage.py test tests.test_migrations_match_models`: no drift; a database at the old versions, with a receipt in it, moves to the new ones and back. CI runs it on Postgres and on SQLite.
- `python Backend/manage.py makemigrations --check --dry-run`: "No changes detected".

## Rollback
`migrate` each app back to its previous number, then revert the PR. The test runs that path.

## Open questions for the human
None. On Postgres, building the index blocks new receipts while it runs. That is well under a second for the sizes Kazi has today; run `migrate` with the workers stopped if a table is very large.
