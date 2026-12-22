"""#363 and #364: a notification email really goes out, and nothing claims a send that did not happen."""
from __future__ import annotations

from unittest.mock import patch

import httpx
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from notifications.models import Notification
from notifications.services import NotificationService
from notifications.tasks import deliver_notification_email
from orchestration.connectors.mailgun_connector import MailgunConnector
from users.models import Workspace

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
        self.client.post(reverse("users:settings"), {"section": "notifications", "notif__workflow.failed__in_app": "on"})
        with patch("notifications.tasks.deliver_notification_email.delay") as queued:
            NotificationService.notify(get_user_model().objects.get(pk=self.user.pk), "workflow.failed", "Backup failed")
        queued.assert_not_called()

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
        self.assertNotIn("status", result)
        self.assertIn("Email was not sent", result["error"])
        self.assertIn("MAILGUN_API_KEY", result["error"])

    def test_demo_mode_still_simulates_and_says_so(self):
        with install(NO_KEYS, demo=True), mailgun_answers() as post:
            result = self._send()
        post.assert_not_called()
        self.assertEqual((result["status"], result["mock"]), ("success", True))
