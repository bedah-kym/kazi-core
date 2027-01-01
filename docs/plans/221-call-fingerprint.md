# Plan: #221 tell two sends apart exactly (first of two parts)
Status: approved by Bedan on 2027-01-01, the migration too.

## Goal
Kazi knows whether a send is the very same as an earlier one, also when the record hides or shortens what it said.

## Non-goals
How a turn ends does not change here. That is the second part of #221, and it builds on this.

## Why
The record of a call hides addresses and shortens long texts. An email to one person that got no answer and the same email to somebody else look alike there. So Kazi asked about messages that were never in doubt, and went on asking for 24 hours after the same email had gone out.

## Touches
- Paths: `orchestration/call_fingerprint.py` (new), `tool_calls.py`, `not_twice.py`, `models.py`.
- Protected paths: `orchestration/migrations/0011_turntoolcall_call_fingerprint.py` (new).
- Contracts, approvals, payments: none.

## Approach
- A save or a send keeps a fingerprint on its call row: HMAC-SHA256 over the action's main name and the full input, 32 characters.
- The input is first put in one fixed form: sorted keys, empty values left out, whole numbers as text. Words are not changed. Two Telegram options stay when they are empty (`parse_mode`, `media_type`): the connector fills them in when they are left out, so an empty one is another message.
- The key is derived from the room's key under a label of its own. It is never the encryption key itself.
- `not_twice.py` compares fingerprints when a row has one. A row without one is compared as before.
- No usable key gives an empty fingerprint, and an empty one never equals anything.

## Where it stays
Only in the database. It is not in a frame, the saved steps, Activity, the export, the admin page, the model's messages, a log, telemetry or a receipt.

A deleted person takes the rows along. A deleted chat leaves the rows without a room, and its key is gone, so nobody can test a guess. If a later cleanup clears the input, it must clear the fingerprint in the same write (the column's comment says so).

## What changes for safety
- Asks less: the same text to another address, and a repeat in a new message after the same send went out.
- Answers "already sent" more: a repeat in the same turn whose input has a hidden or shortened part.
- Never looser for rows without a fingerprint, for a room whose key changed, or for a row that cannot be read: those still ask.
- Still asks when the input has a hidden or shortened part in it and the record looks the same. Kazi reads its own record in later turns, so it may mean the earlier send and hold only what is left of it.
- No longer asks when the same address or number is written in another way (`Ann@` and `ann@`), because words are not changed. Before, both were hidden in the record and looked alike.

## Verification (executable)
- `python Backend/manage.py test orchestration.test_call_fingerprint orchestration.test_not_twice_lookup orchestration.test_not_twice`
- `python scripts/gate.py` on this PR's ledger: each guarded line is broken once.
- Failure paths: no key, a changed key, an unreadable row, a deleted chat, a deleted person.
- Injection case: a result or an input that brings its own fingerprint changes nothing.

## Rollback
Revert the PR and leave the column: it has a database default, so the older code can write rows. To remove the column too, stop the app and run `migrate orchestration 0010` before the revert.
