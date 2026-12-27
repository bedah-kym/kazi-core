# Plan: #581 The ledger gate builds the test database once
Status: approved by the maintainer on 2026-12-27

## Goal
A ledger check that needs a database starts from a ready-made copy instead of running every migration, and the gate's verdicts stay the same.

## Non-goals
- No check is dropped, skipped or weakened.
- The ledger tests, the named suites and normal test runs still build their own database.
- No workflow change. Moving shard 1's extra tests to a job of their own is a later step.

## Touches
- Paths: `scripts/gate.py`, `Backend/tests/runner.py`, `Backend/tests/test_gate_script.py`, `Backend/tests/test_saved_database.py`
- Protected paths? yes (`scripts/gate.py`)
- Contracts, migrations, approvals, payments, secrets? none

## Risk class of any new action
None. This is test tooling. The risk is a gate that misses something, so the rules below fail towards the slow way.

## Approach
- Measured on a 2-core codespace: building the database takes about 10 of the 13 to 15 seconds of a check that uses one, and 1,010 of 1,727 checks do. On CI such a check fell from a median of 9.3 to 2.4 seconds.
- Each shard saves the test database once, before any mutation, from the unchanged code. Every check then gets a fresh in-memory copy, still in a process of its own.
- A mutation in a migration, a model, the settings, an app config or the test runner always builds its own database.
- A mutation that passes from the copy is never called "survived" on that basis: its test runs again on its own database, and that run decides.
- Before any mutation, a shard runs its own ledger tests from the copy on unchanged code. If one fails, the copy is not used: such a test would make every mutation look caught.
- If the database cannot be saved, every check builds its own.
- The log shows the time, the result and the kind of database for each check, as it happens.

## Verification (executable)
- `python Backend/manage.py test tests.test_gate_script tests.test_saved_database`
- The full gate twice on CI, once with copies and once with every check on its own database. All verdicts, and the reason for each (a failed assertion or an error), must be the same.
- A control run on a throwaway branch, where every ledger mutation is replaced by a harmless edit. Every check must report "survived". One that says "caught" fails from the copy for a reason of its own.
- Failure paths covered: no copy, a copy that unchanged code fails from, a copy with nothing in it, a mutation that passes from the copy, a test that hangs there.
- Injection corpus cases added: none.

## Known limits
The shard's tests run together from the copy, but each check runs its test alone. A future test that passes in the group and fails alone from the copy would always read as caught. None does today: the control run checked each one alone. Repeat that run if the way the copy is made changes.

A test that catches its mutation only sometimes gets a second try after passing from the copy. The log marks those checks "copy, then own", and the comparison run lists them.

## Rollback
Revert the commit. Nothing is stored between runs.

## Open questions for the human
None. The exact patch was approved on 2026-12-27.
