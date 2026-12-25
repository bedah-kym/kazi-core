import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from chatbot import tasks as chatbot_tasks
from chatbot.models import Chatroom, Reminder
from orchestration.initiative import build_digest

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

    def _missed(self, user, content):
        reminder = Reminder.objects.create(
            user=user,
            content=content,
            scheduled_time=timezone.now() + timedelta(hours=2),
            via_email=False,
            via_whatsapp=False,
        )
        Reminder.objects.filter(pk=reminder.pk).update(
            scheduled_time=timezone.now() - timedelta(hours=5),
            status="missed",
        )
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
