# Plan: #223 Stale commitment delivery policy: missed, not late
Status: draft — submitted for maintainer approval with the PR (issue #223)

## Goal
A pending reminder more than `REMINDER_MISSED_WINDOW_HOURS` past its scheduled
time becomes `missed` without any delivery, and appears in the user's daily
digest instead of firing as a late notification.

## Non-goals
- No `Commitment` model or shared lifecycle (T-C1).
- No automatic re-arming, retry, or "snooze" of a missed reminder.
- No new connector action or delivery channel.

## Touches
- Paths: `Backend/chatbot/models.py`, `Backend/chatbot/tasks.py`,
  `Backend/orchestration/initiative.py`, `Backend/Backend/settings.py`,
  `Backend/chatbot/test_reminder_missed_policy.py`, `docs/configuration.md`.
- Protected paths? **yes**: `Backend/chatbot/migrations/0021_reminder_status_missed.py`
  (adds the `missed` choice to `Reminder.status`; no schema/data rewrite).
- Contracts, migrations, approvals, payments, secrets? Migration only.

## Risk class of any new action
No new action. Existing delivery is reduced for stale rows (no late chat,
email, WhatsApp, Telegram, or in-app notification).

## Approach
Max 10 lines:
1. Add `REMINDER_MISSED_WINDOW_HOURS` (default 4, env-configurable).
2. Add `missed` to `Reminder.STATUS_CHOICES` plus an `AlterField` migration.
3. `_is_reminder_stale` compares `scheduled_time` with `now - window`.
4. `_mark_reminder_missed` moves `pending -> missed` exactly once under the
   existing cache delivery claim, so the sweep and ETA task cannot double-handle.
5. `check_due_reminders` marks stale due rows missed and dispatches only recent
   due rows; repeated runs are idempotent.
6. `send_reminder` marks a stale ETA task missed before claiming/delivering.
7. `initiative.build_digest` lists up to five `missed` reminders for the user
   under a `Missed:` section and returns them as `missed_reminders`.
8. `send_reminder` still refuses any row whose status is no longer `pending`, so
   only an explicit user request (a new reminder) can re-arm the commitment.

## Verification (executable)
- Commands and evidence for the PR:
  `DJANGO_SECRET_KEY=ci-test-key-not-for-prod DJANGO_DEBUG=true DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1 ENCRYPTION_KEY='I2m1pOTNatH-LkRdlnWXZXqZ9-8oQRm-JCwpwshx6dc=' python Backend/manage.py test chatbot.test_reminder_missed_policy orchestration.test_reminder_delivery_policy orchestration.test_initiative --noinput`
  New tests fail on `main` (stale row sent, no `missed` digest entry) and pass
  with the change.
- Failure paths covered: stale ETA task, repeated sweep, configurable window,
  digest isolation by user, missed row not re-armed by a late task.
- Injection corpus cases added: none (no new untrusted input path; digest
  entries still pass through `_sanitize`).

## Rollback
Revert the PR. The migration is an `AlterField` choices-only change; existing
rows keep their status strings and no data backfill is needed.

## Open questions for the human
- Is the default 4-hour window and the `REMINDER_MISSED_WINDOW_HOURS` env name
  acceptable, and does the `missed` status/migration have your OK?
