"""How a send ends when the service's answer never comes back (#220, step 4).

"Failed" is said only when nothing can have gone out. Everything else is "not known", and "sent" needs the
service's own message id. Only the HTTP call is replaced here.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from asgiref.sync import async_to_sync
from django.test import SimpleTestCase, override_settings

from orchestration import effects
from orchestration.connectors.gmail_connector import GmailConnector
from orchestration.connectors.mailgun_connector import MailgunConnector
from orchestration.connectors.telegram_bot_connector import TelegramBotConnector
from orchestration.tool_executor import execute_tool

MAIL = {"action": "send_email", "to": "a@example.com", "subject": "Hi", "text": "Hello"}
TELEGRAM_SENDS = (
    {"action": "send_telegram_message", "chat_id": "5", "message": "hi"},
    {"action": "send_telegram_media", "chat_id": "5", "media_url": "https://example.com/a.png"},
    {"action": "send_telegram_keyboard", "chat_id": "5", "text": "pick", "buttons": [[{"text": "A", "callback_data": "a"}]]},
    {"action": "edit_telegram_message", "chat_id": "5", "message_id": 7, "text": "new"},
    {"action": "delete_telegram_message", "chat_id": "5", "message_id": 7},
)
MAYBE_SENT = (httpx.ReadTimeout("late"), httpx.WriteTimeout("late"), httpx.ReadError("cut"),
              httpx.RemoteProtocolError("closed"), httpx.Response(503, text="busy"), httpx.Response(200, text="<html>"))
NEVER_SENT = (httpx.ConnectError("no route"), httpx.ConnectTimeout("no answer"), httpx.PoolTimeout("no room"))


class _Service:
    """The far end of the HTTP call: gives its answers in turn, and counts what reaches the send address."""

    def __init__(self, *answers):
        self.answers, self.sends = list(answers), 0

    async def post(self, url, **given):
        self.sends += "oauth2" not in str(url)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        answer.request = httpx.Request("POST", url)
        return answer


@override_settings(TELEGRAM_BOT_TOKEN="fake-token")  # nosec B106 - test fixture
class SendEndingsTests(SimpleTestCase):
    def setUp(self):
        # Kazi registers these at start when Telegram is set up; the tests have no Telegram.
        entries = {entry["action"]: entry for entry in TelegramBotConnector().get_action_catalog_entries()}
        registered = patch.dict("orchestration.action_catalog._ACTION_INDEX", entries)
        registered.start()
        self.addCleanup(registered.stop)

    def _ask(self, connector, parameters, *answers):
        """The call as the loop makes it: through the real executor, and then checked."""
        service, name = _Service(*answers), parameters["action"]
        given = {key: value for key, value in parameters.items() if key != "action"}
        context = {"user_id": 1, "room_id": 1}

        async def run():
            return await effects.settle(name, given, await execute_tool(name, given, context), context)

        with patch("orchestration.tool_executor._get_connector_map", return_value={name: connector}), \
                patch.object(httpx.AsyncClient, "post", new=lambda client, url, **sent: service.post(url, **sent)):
            return async_to_sync(run)(), service

    def _gmail(self, **more):
        connector = GmailConnector()
        connector.client_id, connector.client_secret = "id", "fake-secret"  # nosec B105 - test fixture
        linked = SimpleNamespace(is_connected=True, encrypted_credentials="enc", metadata={"gmail_address": "me@example.com"})
        for name, value in (("_get_integration", AsyncMock(return_value=linked)),
                            ("_decrypt_credentials", lambda *_: {"access_token": "fake-token", **more})):  # nosec B105 - a made-up token for the test
            setattr(connector, name, value)
        return connector

    def _mailgun(self):
        connector = MailgunConnector()
        connector.api_key, connector.domain = "fake-key", "example.com"  # nosec B105 - test fixture
        connector.base_url = "https://api.example.com/v3/example.com"
        return connector

    def _each(self):
        yield "gmail", self._gmail, MAIL
        yield "mailgun", self._mailgun, MAIL
        for parameters in TELEGRAM_SENDS:
            yield parameters["action"], TelegramBotConnector, parameters

    def _endings(self, answers):
        for name, build, parameters in self._each():
            for answer in answers:
                yield {"send": name, "answer": repr(answer)}, build(), parameters, answer

    def test_a_lost_answer_is_not_known(self):
        for case, connector, parameters, answer in self._endings(MAYBE_SENT):
            with self.subTest(**case):
                result, service = self._ask(connector, parameters, answer)
                self.assertEqual((result["status"], service.sends), ("error", 1))
                self.assertIs(result.get("outcome_unknown"), True)
                self.assertIn("may or may not have gone", result["message"])

    def test_no_connection_is_a_plain_failure(self):
        for case, connector, parameters, answer in self._endings(NEVER_SENT):
            with self.subTest(**case):
                result, _ = self._ask(connector, parameters, answer)
                self.assertEqual(result["status"], "error")
                self.assertNotIn("outcome_unknown", result)
                self.assertIn("Nothing was sent", result["message"])

    def test_a_refusal_is_a_plain_failure(self):
        refusal = httpx.Response(400, json={"ok": False, "error_code": 400, "description": "Bad Request: chat not found"})
        for case, connector, parameters, answer in self._endings([refusal]):
            with self.subTest(**case):
                result, _ = self._ask(connector, parameters, answer)
                self.assertEqual(result["status"], "error")
                self.assertNotIn("outcome_unknown", result)
                if "telegram" in parameters["action"]:
                    self.assertIn("chat not found", result["message"])

    def test_a_late_new_gmail_login_sent_nothing(self):
        gmail = self._gmail(refresh_token="fake-refresh")  # nosec B106 - test fixture

        result, service = self._ask(gmail, MAIL, httpx.Response(401, text="old"), httpx.ReadTimeout("late"))

        self.assertEqual((result["status"], service.sends), ("error", 1))
        self.assertNotIn("outcome_unknown", result)
        self.assertIn("Nothing was sent", result["message"])

    def test_telegram_is_accepted_only_with_its_message_id(self):
        for parameters in TELEGRAM_SENDS[:4]:
            for body, effect in (({"message_id": 42}, "accepted"), ({}, "unknown"), (True, "unknown")):
                with self.subTest(send=parameters["action"], body=body):
                    answer = httpx.Response(200, json={"ok": True, "result": body})
                    result, _ = self._ask(TelegramBotConnector(), parameters, answer)
                    self.assertEqual(result.get("effect"), effect)

    def test_a_deleted_telegram_message_is_accepted(self):
        answer = httpx.Response(200, json={"ok": True, "result": True})
        result, _ = self._ask(TelegramBotConnector(), TELEGRAM_SENDS[4], answer)
        self.assertEqual(result.get("effect"), "accepted")

    def test_a_late_telegram_send_leaves_an_unknown_effect(self):
        for parameters in TELEGRAM_SENDS:
            with self.subTest(send=parameters["action"]):
                result, _ = self._ask(TelegramBotConnector(), parameters, httpx.ReadTimeout("late"))
                self.assertEqual(result.get("effect"), "unknown")

    def test_mail_is_accepted_only_with_its_message_id(self):
        for name, build in (("gmail", self._gmail), ("mailgun", self._mailgun)):
            for body, seen in (({"id": "m1"}, True), ({}, None)):
                with self.subTest(send=name, body=body):
                    connector = build()
                    result, _ = self._ask(connector, MAIL, httpx.Response(200, json=body))
                    self.assertIs(async_to_sync(connector.verify)(MAIL, result, {}), seen)
