import asyncio
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest.mock import AsyncMock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import DatabaseError
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from chatbot import tasks as chatbot_tasks
from chatbot.models import Chatroom, Member, Reminder
from notifications.models import Notification
from orchestration.initiative import build_digest, send_digest_for_user

User = get_user_model()


class MissedReminderPolicyTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = User.objects.create_user(
            username="missed-policy-user",
            email="mp@example.com",
            password="secret",  # nosec B106 — test fixture — fake credential
        )
        self.room = Chatroom.objects.create()
        self.room.participants.add(Member.objects.get(User=self.user))

    def _reminder(self, content, late_by, user=None):
        reminder = Reminder.objects.create(
            user=user or self.user,
            room=self.room,
            content=content,
            scheduled_time=timezone.now() + timedelta(hours=2),
            via_email=False,
            via_whatsapp=False,
        )
        Reminder.objects.filter(pk=reminder.pk).update(
            scheduled_time=timezone.now() - late_by
        )
        reminder.refresh_from_db()
        return reminder

    @override_settings(IN_PROCESS_SCHEDULER=True)
    def test_check_marks_stale_missed_and_still_delivers_recent_due(self):
        stale = self._reminder("Call the bank", timedelta(hours=5))
        fresh = self._reminder("Stretch now", timedelta(hours=1))

        with patch("notifications.services.NotificationService.notify") as notify:
            result = chatbot_tasks.check_due_reminders.run()

        stale.refresh_from_db()
        fresh.refresh_from_db()
        self.assertEqual(stale.status, "missed")
        self.assertIsNone(stale.sent_at)
        self.assertEqual(fresh.status, "sent")
        self.assertEqual(result, {"processed": 1, "missed": 1})
        self.assertEqual(self.room.chats.count(), 1)
        self.assertEqual(notify.call_count, 1)

    @override_settings(IN_PROCESS_SCHEDULER=True)
    def test_check_is_idempotent_and_a_missed_reminder_is_not_rearmed(self):
        stale = self._reminder("Renew the lease", timedelta(hours=5))

        with patch("notifications.services.NotificationService.notify"):
            first = chatbot_tasks.check_due_reminders.run()
            second = chatbot_tasks.check_due_reminders.run()

        stale.refresh_from_db()
        self.assertEqual(first, {"processed": 0, "missed": 1})
        self.assertEqual(second, {"processed": 0, "missed": 0})
        self.assertEqual(stale.status, "missed")
        self.assertIsNone(stale.sent_at)
        self.assertEqual(self.room.chats.count(), 0)

        with patch.object(chatbot_tasks, "_deliver_reminder", return_value=(True, "chat")) as deliver:
            late = chatbot_tasks.send_reminder.run(stale.id)
        self.assertEqual(late, {"status": "skipped", "reason": "not_pending"})
        deliver.assert_not_called()

    @override_settings(IN_PROCESS_SCHEDULER=True, REMINDER_MISSED_WINDOW_HOURS=2)
    def test_missed_window_is_configurable(self):
        stale = self._reminder("Old commitment", timedelta(hours=3))

        with patch("notifications.services.NotificationService.notify"):
            result = chatbot_tasks.check_due_reminders.run()

        stale.refresh_from_db()
        self.assertEqual(result, {"processed": 0, "missed": 1})
        self.assertEqual(stale.status, "missed")
        self.assertEqual(self.room.chats.count(), 0)

    def test_invalid_missed_window_values_fall_back_to_default_with_warning(self):
        default = timedelta(hours=4)
        invalid = (0, 0.0, -1, float("nan"), float("inf"), float("-inf"), "not-a-number", None)
        for value in invalid:
            with self.subTest(value=value), override_settings(REMINDER_MISSED_WINDOW_HOURS=value):
                with self.assertLogs("chatbot.tasks", level="WARNING") as logs:
                    window = chatbot_tasks._reminder_missed_window()
                self.assertEqual(window, default)
                self.assertTrue(
                    any("REMINDER_MISSED_WINDOW_HOURS" in line for line in logs.output)
                )

    @override_settings(
        IN_PROCESS_SCHEDULER=True, REMINDER_MISSED_WINDOW_HOURS=float("nan")
    )
    def test_non_finite_window_does_not_block_stale_or_due_reminders(self):
        stale = self._reminder("Old commitment", timedelta(hours=5))
        fresh = self._reminder("Due now", timedelta(hours=1))

        with self.assertLogs("chatbot.tasks", level="WARNING"), \
             patch("notifications.services.NotificationService.notify"):
            result = chatbot_tasks.check_due_reminders.run()

        stale.refresh_from_db()
        fresh.refresh_from_db()
        self.assertEqual(result, {"processed": 1, "missed": 1})
        self.assertEqual(stale.status, "missed")
        self.assertEqual(fresh.status, "sent")

    def test_window_accepts_a_year_and_no_more(self):
        with override_settings(REMINDER_MISSED_WINDOW_HOURS="8760"):
            self.assertEqual(chatbot_tasks._reminder_missed_window(), timedelta(days=365))
        for value in ("8761", "99999999", "1e300"):
            with self.subTest(value=value), override_settings(REMINDER_MISSED_WINDOW_HOURS=value):
                with self.assertLogs("chatbot.tasks", level="WARNING"):
                    self.assertEqual(chatbot_tasks._reminder_missed_window(), timedelta(hours=4))

    @override_settings(IN_PROCESS_SCHEDULER=True, REMINDER_MISSED_WINDOW_HOURS="99999999")
    def test_oversized_window_does_not_block_stale_or_due_reminders(self):
        stale = self._reminder("Old commitment", timedelta(hours=5))
        due = self._reminder("Due now", timedelta(hours=1))

        with self.assertLogs("chatbot.tasks", level="WARNING"), \
             patch("notifications.services.NotificationService.notify"):
            result = chatbot_tasks.check_due_reminders.run()

        stale.refresh_from_db()
        due.refresh_from_db()
        self.assertEqual(result, {"processed": 1, "missed": 1})
        self.assertEqual(stale.status, "missed")
        self.assertEqual(due.status, "sent")

    @override_settings(REMINDER_MISSED_WINDOW_HOURS=4)
    def test_exact_window_boundary_is_eligible_and_microsecond_later_is_missed(self):
        fixed_now = datetime(2026, 12, 25, 12, 0, 0, tzinfo=dt_timezone.utc)
        boundary = self._reminder("Exactly at boundary", timedelta(hours=1))
        Reminder.objects.filter(pk=boundary.pk).update(
            scheduled_time=fixed_now - timedelta(hours=4)
        )
        older = self._reminder("Just past boundary", timedelta(hours=1))
        Reminder.objects.filter(pk=older.pk).update(
            scheduled_time=fixed_now - timedelta(hours=4) - timedelta(microseconds=1)
        )

        self.assertFalse(
            chatbot_tasks._is_reminder_stale(fixed_now - timedelta(hours=4), fixed_now)
        )
        self.assertTrue(
            chatbot_tasks._is_reminder_stale(
                fixed_now - timedelta(hours=4) - timedelta(microseconds=1), fixed_now
            )
        )
        with patch("chatbot.tasks.timezone.now", return_value=fixed_now), \
             patch.object(chatbot_tasks, "_deliver_reminder", return_value=(True, "chat")) as deliver:
            boundary_result = chatbot_tasks.send_reminder.run(boundary.id)
            older_result = chatbot_tasks.send_reminder.run(older.id)

        self.assertEqual(boundary_result, {"status": "sent", "channel": "chat"})
        self.assertEqual(older_result, {"status": "missed"})
        self.assertEqual(deliver.call_count, 1)
        boundary.refresh_from_db()
        older.refresh_from_db()
        self.assertEqual(boundary.status, "sent")
        self.assertEqual(older.status, "missed")

    def test_rescheduled_reminder_is_not_marked_missed_by_sweep_update(self):
        reminder = self._reminder("Reschedule me", timedelta(hours=5))
        future = timezone.now() + timedelta(hours=3)
        original_claim = chatbot_tasks._claim_reminder_delivery

        def claim_then_reschedule(reminder_id):
            Reminder.objects.filter(pk=reminder_id).update(scheduled_time=future)
            return original_claim(reminder_id)

        with patch.object(
            chatbot_tasks, "_claim_reminder_delivery", side_effect=claim_then_reschedule
        ):
            result = chatbot_tasks.check_due_reminders.run()

        reminder.refresh_from_db()
        self.assertEqual(result, {"processed": 0, "missed": 0})
        self.assertEqual(reminder.status, "pending")
        self.assertAlmostEqual(
            reminder.scheduled_time.timestamp(), future.timestamp(), delta=0.001
        )

    @override_settings(IN_PROCESS_SCHEDULER=True)
    def test_stale_reminder_with_claim_held_is_left_pending(self):
        stale = self._reminder("Claimed elsewhere", timedelta(hours=5))
        claim_key = f"reminder_claim:{stale.id}"
        cache.add(claim_key, "1", timeout=600)
        self.addCleanup(cache.delete, claim_key)

        with patch("notifications.services.NotificationService.notify"):
            sweep = chatbot_tasks.check_due_reminders.run()
            task = chatbot_tasks.send_reminder.run(stale.id)

        stale.refresh_from_db()
        self.assertEqual(sweep, {"processed": 0, "missed": 0})
        self.assertEqual(task, {"status": "skipped", "reason": "delivery_in_progress"})
        self.assertEqual(stale.status, "pending")
        self.assertIsNotNone(cache.get(claim_key))

    def test_send_reminder_does_not_overwrite_missed_after_claim(self):
        reminder = self._reminder("Race me", timedelta(hours=1))
        claim_key = f"reminder_claim:{reminder.id}"

        def claim_after_sweep_missed(reminder_id):
            Reminder.objects.filter(pk=reminder_id).update(status="missed")
            cache.add(claim_key, "1", timeout=600)
            return True

        with patch.object(
            chatbot_tasks, "_claim_reminder_delivery", side_effect=claim_after_sweep_missed
        ), patch.object(
            chatbot_tasks, "_deliver_reminder", return_value=(True, "chat")
        ) as deliver, patch("notifications.services.NotificationService.notify") as notify:
            result = chatbot_tasks.send_reminder.run(reminder.id)

        self.assertEqual(result, {"status": "skipped", "reason": "not_pending"})
        deliver.assert_not_called()
        notify.assert_not_called()
        reminder.refresh_from_db()
        self.assertEqual(reminder.status, "missed")
        self.assertIsNone(reminder.sent_at)
        self.assertIsNone(cache.get(claim_key))

    def test_send_reminder_reschedules_a_row_moved_before_the_claim(self):
        reminder = self._reminder("Moved meanwhile", timedelta(hours=1))
        future = timezone.now() + timedelta(hours=3)
        original_claim = chatbot_tasks._claim_reminder_delivery

        def move_then_claim(reminder_id):
            Reminder.objects.filter(pk=reminder_id).update(scheduled_time=future)
            return original_claim(reminder_id)

        with patch.object(
            chatbot_tasks, "_claim_reminder_delivery", side_effect=move_then_claim
        ), patch.object(
            chatbot_tasks, "schedule_reminder_delivery"
        ) as schedule, patch.object(
            chatbot_tasks, "_deliver_reminder", return_value=(True, "chat")
        ) as deliver:
            result = chatbot_tasks.send_reminder.run(reminder.id)

        self.assertEqual(result, {"status": "rescheduled", "run_at": future.isoformat()})
        deliver.assert_not_called()
        schedule.assert_called_once_with(reminder.id, future)
        reminder.refresh_from_db()
        self.assertEqual(reminder.status, "pending")
        self.assertIsNone(cache.get(f"reminder_claim:{reminder.id}"))

    @override_settings(REMINDER_MISSED_WINDOW_HOURS=4)
    def test_send_reminder_marks_missed_when_the_cutoff_passes_before_the_claim(self):
        reminder = self._reminder("Nearly late", timedelta(hours=3))
        clock = {"now": timezone.now()}
        original_claim = chatbot_tasks._claim_reminder_delivery

        def wait_then_claim(reminder_id):
            clock["now"] += timedelta(hours=2)
            return original_claim(reminder_id)

        with patch("chatbot.tasks.timezone.now", side_effect=lambda: clock["now"]), patch.object(
            chatbot_tasks, "_claim_reminder_delivery", side_effect=wait_then_claim
        ), patch.object(
            chatbot_tasks, "_deliver_reminder", return_value=(True, "chat")
        ) as deliver:
            result = chatbot_tasks.send_reminder.run(reminder.id)

        self.assertEqual(result, {"status": "missed"})
        deliver.assert_not_called()
        reminder.refresh_from_db()
        self.assertEqual(reminder.status, "missed")
        self.assertIsNone(reminder.sent_at)
        self.assertIsNone(cache.get(f"reminder_claim:{reminder.id}"))

    def test_send_reminder_releases_the_claim_when_the_reload_fails(self):
        reminder = self._reminder("Database blip", timedelta(hours=1))
        first_read = Reminder.objects.filter(id=reminder.id)

        with patch.object(
            Reminder.objects, "filter", side_effect=[first_read, DatabaseError("down")]
        ), patch.object(
            chatbot_tasks, "_deliver_reminder", return_value=(True, "chat")
        ) as deliver:
            with self.assertRaises(DatabaseError):
                chatbot_tasks.send_reminder.run(reminder.id)

        deliver.assert_not_called()
        reminder.refresh_from_db()
        self.assertEqual(reminder.status, "pending")
        self.assertIsNone(cache.get(f"reminder_claim:{reminder.id}"))

    def test_send_reminder_skips_a_row_deleted_before_the_claim(self):
        reminder = self._reminder("Deleted meanwhile", timedelta(hours=1))
        reminder_id = reminder.id
        original_claim = chatbot_tasks._claim_reminder_delivery

        def delete_then_claim(claimed_id):
            Reminder.objects.filter(pk=claimed_id).delete()
            return original_claim(claimed_id)

        with patch.object(
            chatbot_tasks, "_claim_reminder_delivery", side_effect=delete_then_claim
        ), patch.object(
            chatbot_tasks, "_deliver_reminder", return_value=(True, "chat")
        ) as deliver:
            result = chatbot_tasks.send_reminder.run(reminder_id)

        self.assertEqual(result, {"status": "skipped", "reason": "not_found"})
        deliver.assert_not_called()
        self.assertIsNone(cache.get(f"reminder_claim:{reminder_id}"))

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True)
    def test_urgent_retry_crossing_cutoff_ends_failed_not_missed(self):
        reminder = Reminder.objects.create(
            user=self.user,
            room=self.room,
            content="Urgent partial",
            priority="high",
            scheduled_time=timezone.now() + timedelta(hours=2),
            via_email=False,
            via_whatsapp=False,
        )
        Reminder.objects.filter(pk=reminder.pk).update(
            scheduled_time=timezone.now() - timedelta(hours=1)
        )

        def fail_chat_and_cross_cutoff(rem):
            Reminder.objects.filter(pk=rem.pk).update(
                scheduled_time=timezone.now() - timedelta(hours=5)
            )
            return False

        with patch("notifications.services.NotificationService.notify") as notify:
            with patch.object(
                chatbot_tasks,
                "_deliver_reminder_to_chat",
                side_effect=fail_chat_and_cross_cutoff,
            ) as chat:
                chatbot_tasks.send_reminder.apply(args=[reminder.id])

        reminder.refresh_from_db()
        self.assertEqual(reminder.status, "failed")
        self.assertIn("dead letter", reminder.error_log)
        self.assertIsNone(reminder.missed_reported_at)
        self.assertEqual(chat.call_count, 1)
        self.assertGreaterEqual(notify.call_count, 2)
        self.assertIsNone(cache.get(f"reminder_claim:{reminder.id}"))

    def test_send_reminder_marks_a_late_task_missed_without_delivery(self):
        stale = self._reminder("Send the report", timedelta(hours=5))

        with patch.object(
            chatbot_tasks, "_deliver_reminder", return_value=(True, "chat")
        ) as deliver, patch("notifications.services.NotificationService.notify") as notify:
            result = chatbot_tasks.send_reminder.run(stale.id)

        self.assertEqual(result, {"status": "missed"})
        deliver.assert_not_called()
        notify.assert_not_called()
        stale.refresh_from_db()
        self.assertEqual(stale.status, "missed")
        self.assertIsNone(stale.sent_at)
        self.assertEqual(self.room.chats.count(), 0)

    @override_settings(IN_PROCESS_SCHEDULER=True)
    def test_explicit_user_request_creates_a_new_pending_reminder(self):
        from orchestration.tool_router import ReminderConnector

        stale = self._reminder("Call the bank", timedelta(hours=5))
        with patch("notifications.services.NotificationService.notify"):
            chatbot_tasks.check_due_reminders.run()
        stale.refresh_from_db()
        self.assertEqual(stale.status, "missed")

        future = timezone.now() + timedelta(hours=2)
        with patch("chatbot.reminder_service.LLMTimeParser") as parser, \
             patch("chatbot.tasks.schedule_reminder_delivery"):
            parser.return_value.parse = AsyncMock(return_value={
                "datetime": future.isoformat(),
                "needs_clarification": False,
                "confidence": 0.9,
                "interpretation": "in 2 hours",
            })
            result = asyncio.run(ReminderConnector().execute(
                {"content": "Call the bank", "time": "in 2 hours", "delivery": "in_app"},
                {"user_id": self.user.id, "room_id": self.room.id},
            ))

        self.assertEqual(result["status"], "success")
        replacement = Reminder.objects.get(pk=result["reminder_id"])
        self.assertNotEqual(replacement.pk, stale.pk)
        self.assertEqual(replacement.status, "pending")
        stale.refresh_from_db()
        self.assertEqual(stale.status, "missed")


class MissedReminderDigestTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = User.objects.create_user(
            username="missed-digest-user",
            email="md@example.com",
            password="secret",  # nosec B106 — test fixture — fake credential
        )
        self.other = User.objects.create_user(
            username="missed-digest-other",
            email="mdo@example.com",
            password="secret",  # nosec B106 — test fixture — fake credential
        )

    def _missed(self, user, content, *, scheduled_time=None, reminder_timezone="UTC"):
        reminder = Reminder.objects.create(
            user=user,
            content=content,
            timezone=reminder_timezone,
            scheduled_time=timezone.now() + timedelta(hours=2),
            via_email=False,
            via_whatsapp=False,
        )
        Reminder.objects.filter(pk=reminder.pk).update(
            scheduled_time=scheduled_time or (timezone.now() - timedelta(hours=5)),
            status="missed",
        )
        reminder.refresh_from_db()
        return reminder

    def test_digest_lists_only_the_users_missed_reminders(self):
        self._missed(self.user, "Call the bank")
        self._missed(self.other, "Other user task")

        with patch("orchestration.initiative.fired_watches", return_value=[]):
            digest = build_digest(self.user.id)

        self.assertFalse(digest["empty"])
        self.assertIn("Missed:", digest["message"])
        self.assertIn("Call the bank", digest["message"])
        self.assertNotIn("Other user task", digest["message"])
        self.assertEqual(
            [item["content"] for item in digest["missed_reminders"]],
            ["Call the bank"],
        )

    def test_the_saved_digest_notification_names_the_miss_once(self):
        reminder = self._missed(self.user, "Call the bank")

        with patch("orchestration.initiative.fired_watches", return_value=[]):
            self.assertTrue(send_digest_for_user(self.user.id))
            self.assertFalse(send_digest_for_user(self.user.id))

        digest = Notification.objects.get(user=self.user, event_type="initiative.digest")
        self.assertIn("Missed:\n- Call the bank (was due ", digest.body)
        reminder.refresh_from_db()
        self.assertIsNotNone(reminder.missed_reported_at)

    def test_second_digest_does_not_repeat_a_reported_miss(self):
        reminder = self._missed(self.user, "Call the bank")

        with patch("orchestration.initiative.fired_watches", return_value=[]):
            with patch(
                "notifications.services.NotificationService.notify",
                return_value=object(),
            ) as notify:
                first = send_digest_for_user(self.user.id)
                reminder.refresh_from_db()
                second = send_digest_for_user(self.user.id)
                digest = build_digest(self.user.id)

        self.assertTrue(first)
        self.assertIsNotNone(reminder.missed_reported_at)
        self.assertFalse(second)
        self.assertEqual(digest["missed_reminders"], [])
        self.assertNotIn("Missed:", digest["message"])
        self.assertEqual(notify.call_count, 1)

    def test_sixth_miss_is_accounted_for_and_reported_in_order(self):
        base = timezone.now() - timedelta(hours=5)
        for index in range(5):
            self._missed(
                self.user,
                f"Old miss {index}",
                scheduled_time=base - timedelta(hours=index + 1),
            )
        self._missed(self.user, "Newest miss", scheduled_time=base)

        with patch("orchestration.initiative.fired_watches", return_value=[]):
            digest = build_digest(self.user.id)

        self.assertEqual(
            [item["content"] for item in digest["missed_reminders"]],
            ["Newest miss", "Old miss 0", "Old miss 1", "Old miss 2", "Old miss 3"],
        )
        self.assertEqual(digest["missed_reminders_more"], 1)
        self.assertIn("and 1 more missed reminder", digest["message"])
        self.assertNotIn("Old miss 4", digest["message"])

        with patch("orchestration.initiative.fired_watches", return_value=[]):
            with patch(
                "notifications.services.NotificationService.notify",
                return_value=object(),
            ):
                self.assertTrue(send_digest_for_user(self.user.id))
                next_digest = build_digest(self.user.id)
                self.assertEqual(
                    [item["content"] for item in next_digest["missed_reminders"]],
                    ["Old miss 4"],
                )
                self.assertEqual(next_digest["missed_reminders_more"], 0)
                self.assertTrue(send_digest_for_user(self.user.id))

        with patch("orchestration.initiative.fired_watches", return_value=[]):
            final_digest = build_digest(self.user.id)
        self.assertEqual(final_digest["missed_reminders"], [])

    def test_failed_digest_send_leaves_missed_rows_unreported(self):
        reminder = self._missed(self.user, "Keep me")

        with patch("orchestration.initiative.fired_watches", return_value=[]):
            with patch(
                "notifications.services.NotificationService.notify",
                side_effect=RuntimeError("notify down"),
            ):
                with self.assertRaises(RuntimeError):
                    send_digest_for_user(self.user.id)

        reminder.refresh_from_db()
        self.assertIsNone(reminder.missed_reported_at)
        with patch("orchestration.initiative.fired_watches", return_value=[]):
            digest = build_digest(self.user.id)
        self.assertEqual(
            [item["content"] for item in digest["missed_reminders"]],
            ["Keep me"],
        )

    def test_digest_does_not_stamp_when_notification_not_created(self):
        reminder = self._missed(self.user, "Keep me")

        with patch("orchestration.initiative.fired_watches", return_value=[]):
            with patch(
                "notifications.services.NotificationService.notify",
                return_value=None,
            ):
                self.assertFalse(send_digest_for_user(self.user.id))

        reminder.refresh_from_db()
        self.assertIsNone(reminder.missed_reported_at)

    def test_digest_shows_due_time_in_the_reminders_timezone(self):
        scheduled = datetime(2026, 12, 25, 6, 30, tzinfo=dt_timezone.utc)
        self._missed(
            self.user,
            "Call the bank",
            scheduled_time=scheduled,
            reminder_timezone="Africa/Nairobi",
        )

        with patch("orchestration.initiative.fired_watches", return_value=[]):
            digest = build_digest(self.user.id)

        self.assertIn("Dec 25, 2026 09:30 (Africa/Nairobi)", digest["message"])
        self.assertNotIn(scheduled.isoformat(), digest["message"])
