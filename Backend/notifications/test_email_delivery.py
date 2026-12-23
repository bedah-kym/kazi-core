"""#363 and #364: a notification email really goes out, and nothing claims a send that did not happen."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import transaction
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from Backend.mail_options import mail_options
from chatbot.inbound import _handle_admin_escalation
from chatbot.models import Chatroom, Reminder
from chatbot.tasks import _finalize_failed_delivery
from notifications.models import Notification
from notifications.services import NotificationService
from notifications.tasks import deliver_notification_email
from orchestration.connectors.mailgun_connector import MailgunConnector
from orchestration.tool_executor import execute_tool
from users.models import Workspace
from workflows.health import pause_workflow_after_spike, send_workflow_health_digest
from workflows.models import UserWorkflow, WorkflowExecution
from workflows.temporal_integration import notify_workflow_event

KEYS = {"MAILGUN_API_KEY": "fake-key", "MAILGUN_DOMAIN": "mg.example.com"}
NO_KEYS = {"MAILGUN_API_KEY": "", "MAILGUN_DOMAIN": ""}


def install(keys, demo=False):
    """An install with or without Mailgun keys, in or out of demo mode."""
    return patch.dict("os.environ", {**keys, "MAILGUN_USE_SANDBOX": "", "KAZI_DEMO_MODE": "true" if demo else "false"})


def mailgun_answers(status=200):
    """Mailgun's server, faked below the connector; yields the mock that saw the request."""
    return patch("httpx.AsyncClient.post", return_value=httpx.Response(status, json={"id": "<1@mg>"}))


class NotificationEmailTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(
            username="mailme", email="mailme@example.com", password="pw",  # nosec B106 — fake test credential
        )
        Workspace.objects.create(user=cls.user, onboarding_completed=True)

    def _deliver(self):
        """Run the real task and say whether the row is marked as emailed."""
        row = Notification.objects.create(user=self.user, event_type="workflow.failed", title="Backup failed", body="At 02:00")
        deliver_notification_email.run(row.id, self.user.id, row.event_type, row.title, row.body)
        row.refresh_from_db()
        return row.delivered_email

    @contextmanager
    def _emails(self):
        """The emails the block queues once its changes are saved."""
        emails = []
        with patch("notifications.tasks.deliver_notification_email.delay") as delay:
            with self.captureOnCommitCallbacks(execute=True):
                yield emails
        emails.extend(SimpleNamespace(event=call.args[2], title=call.args[3], body=call.args[4])
                      for call in delay.call_args_list)

    def test_a_change_that_rolls_back_sends_no_email(self):
        with self._emails() as emails:
            with self.assertRaises(RuntimeError), transaction.atomic():
                NotificationService.notify(self.user, "payment.withdrawal", "Withdrawal processed")
                raise RuntimeError("the withdrawal failed")
            NotificationService.notify(self.user, "payment.deposit", "Deposit received", "500 KES")
        self.assertEqual([(email.title, email.body) for email in emails], [("Deposit received", "500 KES")])

    def test_a_deactivated_person_gets_no_email(self):
        get_user_model().objects.filter(pk=self.user.pk).update(is_active=False)
        with install(KEYS), mailgun_answers() as post:
            self.assertFalse(self._deliver())
        post.assert_not_called()

    def test_text_a_person_wrote_stays_in_the_app(self):
        cache.clear()  # one @admin message per five minutes
        self.addCleanup(cache.clear)
        private = "my salary is 90,000"
        get_user_model().objects.filter(pk=self.user.pk).update(is_superuser=True)
        room = Chatroom.objects.create()
        reminder = Reminder.objects.create(user=self.user, room=room, content=private,
                                           scheduled_time=timezone.now() + timedelta(hours=1))

        def workflow_waits():
            async_to_sync(notify_workflow_event)(self.user.id, "workflow.approval", "Approval required", private)

        routine = UserWorkflow.objects.create(user=self.user, name="Backup", status="active", definition={})
        WorkflowExecution.objects.create(
            workflow=routine, temporal_workflow_id="run-1", status="failed", failure_summary=private, started_at=timezone.now(),
        )

        cases = {
            "message.mention": (lambda: async_to_sync(_handle_admin_escalation)(
                room, room.id, f"@admin {private}", self.user, None,
            ), "Open Kazi to read the message."),
            "system.warning": (lambda: _finalize_failed_delivery(reminder, 1, "in_app"),
                               "Open Kazi to see which reminder it was."),
            "workflow.approval": (workflow_waits, "Open Kazi to see the details."),
            "workflow.health": (lambda: pause_workflow_after_spike(routine, {"failed": 3}),
                                "Open Kazi to see which runs failed."),
        }
        for event, (happen, emailed) in cases.items():
            with self.subTest(event):
                with self._emails() as emails:
                    happen()
                self.assertEqual([email.event for email in emails], [event])
                self.assertEqual(emails[0].body, emailed)
                self.assertIn(private, Notification.objects.get(event_type=event).body)

    def test_the_weekly_routine_digest_stays_in_the_app(self):
        UserWorkflow.objects.create(user=self.user, name="Backup", status="active", definition={})
        with self._emails() as emails:
            self.assertEqual(send_workflow_health_digest(), {"sent": 1})
        self.assertEqual(emails, [])
        self.assertTrue(Notification.objects.filter(title="Weekly routine health").exists())

    def test_the_email_reaches_mailgun_and_is_marked_delivered(self):
        with install(KEYS), mailgun_answers() as post:
            self.assertTrue(self._deliver())
        post.assert_called_once()
        self.assertEqual(post.call_args.args[0], "https://api.mailgun.net/v3/mg.example.com/messages")
        sent = post.call_args.kwargs["data"]
        self.assertEqual((sent["to"], sent["subject"], sent["text"]),
                         ("mailme@example.com", "[Kazi] Backup failed", "At 02:00"))

    def test_a_send_that_failed_or_was_simulated_is_not_marked_delivered(self):
        cases = {"mailgun refuses": (KEYS, False), "no keys": (NO_KEYS, False), "demo": (NO_KEYS, True)}
        for name, (keys, demo) in cases.items():
            with self.subTest(name), install(keys, demo), mailgun_answers(status=401) as post:
                self.assertFalse(self._deliver())
                self.assertEqual(post.called, name == "mailgun refuses")

    def test_every_event_that_emails_can_be_turned_off_in_settings(self):
        self.client.force_login(self.user)
        page = self.client.get(reverse("users:settings")).content.decode()
        for event in ("workflow.approval", "workflow.failed", "workflow.deferred", "workflow.routine_checkin",
                      "workflow.routine_paused", "workflow.health"):
            with self.subTest(event):
                self.assertIn(f'name="notif__{event}__email"', page)
                self.assertTrue(NotificationService._get_channel_prefs(self.user, event)["email"])
        self.client.post(reverse("users:settings"), {
            "section": "notifications", "notif__workflow.failed__in_app": "on", "notif__workflow.deferred__email": "on",
        })
        person = get_user_model().objects.get(pk=self.user.pk)
        with self._emails() as emails:
            NotificationService.notify(person, "workflow.failed", "Backup failed")
            NotificationService.notify(person, "workflow.deferred", "Backup waits")
        self.assertEqual([email.title for email in emails], ["Backup waits"])

    def test_every_event_on_the_settings_page_has_a_name(self):
        self.client.force_login(self.user)
        context = self.client.get(reverse("users:settings")).context
        self.assertEqual(set(context["notify_matrix"]), set(context["notify_event_labels"]))


class MailgunWithoutKeysTests(SimpleTestCase):
    def _send(self):
        return async_to_sync(MailgunConnector().execute)(
            {"action": "send_email", "to": "a@example.com", "subject": "Hi", "text": "Hello"}, {},
        )

    def test_outside_demo_mode_it_is_an_error_that_names_the_missing_keys(self):
        with install(NO_KEYS), mailgun_answers() as post:
            result = self._send()
        post.assert_not_called()
        self.assertEqual(result["status"], "error")
        self.assertIn("Email was not sent", result["error"])
        self.assertIn("MAILGUN_API_KEY", result["error"])

    def test_a_send_mailgun_refuses_is_not_a_success_for_the_agent(self):
        """The executor reads a result without a status as a success, and the receipt repeats it."""
        tool = {"to": "a@example.com", "subject": "Hi", "text": "Hello"}
        for name, keys in (("refused", KEYS), ("no keys", NO_KEYS)):
            with self.subTest(name), install(keys), mailgun_answers(status=401) as post, patch(
                "orchestration.tool_executor._get_connector_map", return_value={"send_email": MailgunConnector()},
            ):
                result = async_to_sync(execute_tool)("send_email", tool, {"user_id": 1, "room_id": 1})
                self.assertEqual(post.called, name == "refused")
                self.assertEqual(result["status"], "error")
                self.assertIn("Failed to send email: 401" if keys is KEYS else "Email was not sent", result["message"])

    def test_demo_mode_still_simulates_and_says_so(self):
        with install(NO_KEYS, demo=True), mailgun_answers() as post:
            result = self._send()
        post.assert_not_called()
        self.assertEqual((result["status"], result["mock"]), ("success", True))


class MailOptionsTests(SimpleTestCase):
    def test_the_login_is_never_sent_in_the_clear_by_accident(self):
        for value in ("", "1", "on", "true", "maybe"):
            with self.subTest(value):
                self.assertEqual(mail_options({"EMAIL_USE_TLS": value})[:3], (587, True, False))
        for value in ("0", "false", "No", " off "):
            with self.subTest(value):
                self.assertEqual(mail_options({"EMAIL_USE_TLS": value})[:3], (587, False, False))

    def test_port_465_speaks_tls_from_the_first_byte(self):
        self.assertEqual(mail_options({"EMAIL_PORT": "465", "EMAIL_USE_TLS": "1"})[:3], (465, False, True))

    def test_the_sender_is_always_an_address(self):
        cases = (
            ({"EMAIL_HOST_USER": "kazi@example.com"}, "kazi@example.com"),
            ({"EMAIL_HOST_USER": "apikey"}, "kazi@localhost"),
            ({"EMAIL_HOST_USER": "apikey", "DEFAULT_FROM_EMAIL": "hi@example.com"}, "hi@example.com"),
        )
        for env, sender in cases:
            with self.subTest(env):
                self.assertEqual(mail_options(env)[3], sender)
