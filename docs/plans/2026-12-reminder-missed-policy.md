# Plan: #223 Stale commitment delivery policy: missed, not late
Status: approved in review (2026-12-25): 4-hour default, `REMINDER_MISSED_WINDOW_HOURS`, `missed` status/migration, and a digest report once per miss.

## Goal
A pending reminder more than `REMINDER_MISSED_WINDOW_HOURS` past its scheduled
time becomes `missed` without any delivery, and appears once in the user's daily
digest instead of firing as a late notification.

## Non-goals
- No `Commitment` model or shared lifecycle (T-C1).
- No automatic re-arming, retry, or "snooze" of a missed reminder.
- No new connector action or delivery channel.
- No fix for the wider cancel-during-delivery race (#456).

## Touches
- Paths: `Backend/chatbot/models.py`, `Backend/chatbot/tasks.py`,
  `Backend/orchestration/initiative.py`, `Backend/Backend/settings.py`,
  `Backend/chatbot/static/css/page-reminders.css`,
  `Backend/chatbot/test_reminder_missed_policy.py`,
  `e2e/harness/seed_pages.py`, `docs/configuration.md`,
  `docs/architecture/model.js`, `scripts/ledgers/558-reminder-missed-policy.json`.
- Protected paths? **yes**: `Backend/chatbot/migrations/0021_reminder_status_missed.py`
  (adds the `missed` choice and nullable `missed_reported_at` to `Reminder`; no backfill).
- Contracts, migrations, approvals, payments, secrets? Migration only.

## Risk class of any new action
No new action. Existing delivery is reduced for stale rows (no late chat,
email, WhatsApp, Telegram, or in-app notification).

## Approach
Max 10 lines:
1. Add `REMINDER_MISSED_WINDOW_HOURS` (default 4, env-configurable). A number above
   zero and up to 8760 (one year) is accepted; anything else falls back to 4 with a
   logged warning and never stops startup.
2. Add `missed` to `Reminder.STATUS_CHOICES`, plus nullable `missed_reported_at`,
   in migration `0021`.
3. `_is_reminder_stale` uses a strict `<` against `now - window`, so a reminder
   exactly at the boundary stays eligible.
4. `_mark_reminder_missed` moves `pending -> missed` once under the existing cache
   delivery claim, repeating the stale-time predicate in the update so a
   reminder rescheduled meanwhile stays `pending`.
5. `check_due_reminders` marks stale due rows missed and dispatches only recent
   due rows; repeated runs are idempotent. A stale row whose claim another
   worker holds is skipped.
6. `send_reminder` marks a stale task missed before claiming; after taking the
   claim it reloads the row and revalidates status, time, and the window so a
   committed miss is never overwritten. An urgent retry that crosses the cutoff
   ends on the existing failed-delivery path because the first attempt may
   already have delivered its in-app notification.
7. `initiative.missed_reminders` lists only unreported `missed` rows
   (`missed_reported_at is null`), newest first, up to five, with a count of
   any others. The due time is rendered in the reminder's own `timezone`.
8. `send_digest_for_user` stamps `missed_reported_at` only after the digest
   notification has been created, so a failed send leaves the rows unreported.
   Each miss is reported once, and the remaining backlog is shown on later runs.
9. `send_reminder` still refuses any row whose status is no longer `pending`, so
   only an explicit user request (a new reminder) can re-arm the commitment.

## Verification (executable)
- Commands and evidence for the PR:
  `DJANGO_SECRET_KEY=ci-test-key-not-for-prod DJANGO_DEBUG=true DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1 ENCRYPTION_KEY='I2m1pOTNatH-LkRdlnWXZXqZ9-8oQRm-JCwpwshx6dc=' python Backend/manage.py test chatbot.test_reminder_missed_policy orchestration.test_reminder_delivery_policy orchestration.test_initiative --noinput`
  New tests fail on `main` and pass with the change.
- Failure paths covered: stale ETA task, repeated sweep, configurable and invalid
  window values, exact boundary, reschedule during sweep, claim held elsewhere,
  post-claim missed race, urgent retry crossing the cutoff, digest once-only,
  six-miss overflow, failed digest send, timezone display, user isolation, and
  missed row not re-armed by a late task.
- Injection corpus cases added: none (no new untrusted input path; digest
  entries still pass through `_sanitize`).

## Rollback
Revert the PR. The migration is additive (`missed` choice plus nullable
`missed_reported_at`) and needs no data backfill; existing rows keep their
status strings. Rows already marked `missed` remain in the database and still
show on the Reminders page. After a revert the old pending-only sweep and old
digest no longer report them, including misses that had not yet been reported;
to retain missed-reminder visibility while rolled back, inspect the Reminders
page or query `Reminder.objects.filter(status="missed")` rather than replaying
them through the old delivery channels.
