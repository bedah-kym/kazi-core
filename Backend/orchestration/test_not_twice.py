"""#220, step 4: nothing goes out twice.

The real loop, gate, connectors, records and pauses run here. Only the model is a fake, and the HTTP call.
"""
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from asgiref.sync import async_to_sync, sync_to_async
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import DatabaseError
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from chatbot.models import Chatroom, Member, Message
from orchestration import turn_leases
from orchestration.agent_loop import LoopState, reset_circuit_breakers, resume_after_confirmation, run_agent_loop
from orchestration.ask_first import AFTER_UNTRUSTED
from orchestration.connectors.mailgun_connector import MailgunConnector
from orchestration.connectors.telegram_bot_connector import TelegramBotConnector
from orchestration.coordinator import OrchestrationCoordinator
from orchestration.models import ActionReceipt, Turn, TurnToolCall
from orchestration.tool_calls import record_from_event

HELLO = ("send_telegram_message", {"chat_id": "5", "message": "hi"})
MAIL = ("send_email", {"to": "a@example.com", "subject": "Hi", "text": "Hello"})
MAY_HAVE_GONE = "The last try may already have gone out."
LATE = httpx.ReadTimeout("late")


def _ok():
    return httpx.Response(200, json={"ok": True, "result": {"message_id": 42}, "id": "m1"})


def _step(*calls, start=0):
    blocks = [{"type": "tool_use", "id": f"c{start + i}", "name": name, "input": dict(given)}
              for i, (name, given) in enumerate(calls)]
    return {"content": blocks, "stop_reason": "tool_use", "usage": {"input_tokens": 10, "output_tokens": 10}}


def _say(text="Done."):
    return {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn", "usage": {}}


@override_settings(KAZI_TOKEN_STREAMING=False, TELEGRAM_BOT_TOKEN="fake-token")  # nosec B106 - test fixture
class SendLoopCase(TransactionTestCase):
    def setUp(self):
        for reset in (cache.clear, reset_circuit_breakers):
            reset()
            self.addCleanup(reset)
        self.user = get_user_model().objects.create_user(username="sender", password="pw")  # nosec B106 (fake)
        self.room = Chatroom.objects.get(participants__User=self.user)
        self.sent, self.answers, self.gate = [], [_ok()], None
        mail = MailgunConnector()
        mail.api_key, mail.domain, mail.base_url = "fake-key", "example.com", "https://api.example.com/v3/example.com"
        tools = {HELLO[0]: TelegramBotConnector(), MAIL[0]: mail}

        async def post(client, url, **given):
            self.sent.append(url)
            if self.gate:
                await self.gate()
            answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
            if isinstance(answer, Exception):
                raise answer
            answer.request = httpx.Request("POST", url)
            return answer

        for started in (patch("orchestration.tool_executor._get_connector_map", return_value=tools),
                        patch("orchestration.tool_schemas._configured_actions", return_value=set(tools)),
                        patch("orchestration.agent_loop._retry_backoff_seconds", return_value=0),
                        patch.object(httpx.AsyncClient, "post", new=post)):
            started.start()
            self.addCleanup(started.stop)
        self._next_turn()

    def _next_turn(self):
        Turn.objects.filter(state="running").update(state="failed")
        self.turn = Turn.objects.create(room=self.room, user=self.user, state="running", started_at=timezone.now())
        self.context = {"user_id": self.user.id, "room_id": self.room.id, "username": "sender",
                        "turn_id": str(self.turn.pk), "turn_live": lambda: True}

    def _drive(self, loop, *replies):
        """What the person is asked, or None. Each result is saved as it comes, as a turn does it."""
        self.model = MagicMock()
        self.model.create_message = AsyncMock(side_effect=[*replies, _say()])

        async def events():
            seen = []
            async for event in loop():
                seen.append(event)
                if event.kind == "tool_result":
                    await sync_to_async(record_from_event)(self.turn.id, self.room, event.data)
            return seen

        with patch("orchestration.agent_loop.get_llm_client", return_value=self.model):
            self.events = async_to_sync(events)()
        self.results = [event.data["result"] for event in self.events if event.kind == "tool_result"]
        return next((event.data["message"] for event in self.events if event.kind == "confirmation"), None)

    def _run(self, *replies, preferences=None, **more):
        return self._drive(lambda: run_agent_loop(
            user_message="go", context=dict(self.context), preferences=preferences or {}, **more), *replies)

    def _yes(self, *replies):
        return self._drive(lambda: resume_after_confirmation(context=dict(self.context), preferences={}), *replies)

    def _told(self):
        shown = [message for call in self.model.create_message.await_args_list for message in call.kwargs["messages"]]
        return json.dumps([m["content"] for m in shown if m["role"] == "user" and isinstance(m["content"], list)])


class NotTwiceTests(SendLoopCase):
    # --- a send whose answer was lost ----------------------------------------- #

    def test_a_send_that_may_have_gone_is_not_repeated_without_the_person(self):
        self.answers = [LATE, _ok()]
        asked = self._run(_step(HELLO), _step(HELLO, start=1))

        self.assertIn(f"{MAY_HAVE_GONE}\n\nShould I go ahead?", asked or "")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.results[0].get("effect"), "unknown")

        self.assertIsNone(self._yes())
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(list(TurnToolCall.objects.order_by("seq").values_list("effect", flat=True)), ["unknown", "accepted"])

    def test_always_allow_does_not_skip_the_question(self):
        self.answers = [LATE]
        for name, given in (HELLO, MAIL):
            with self.subTest(name):
                self.sent.clear()
                always = {"approval_overrides": {name: "auto"}}
                self.assertIn(MAY_HAVE_GONE, self._run(_step((name, given)), _step((name, given), start=1), preferences=always) or "")
                self.assertEqual(len(self.sent), 1)
                self._next_turn()

    def test_the_question_says_so_after_untrusted_text_too(self):
        self.answers = [LATE]
        self._run(_step(HELLO))
        self._next_turn()
        self.assertIn(f"{MAY_HAVE_GONE} {AFTER_UNTRUSTED}", self._run(_step(HELLO), history_tainted=True) or "")

    def test_a_turn_that_failed_does_not_forget_the_send(self):
        self.answers = [LATE]
        self._run(_step(HELLO), RuntimeError("the model provider failed"))
        self._next_turn()

        self.assertIn(MAY_HAVE_GONE, self._run(_step(HELLO)) or "")
        self.assertEqual(len(self.sent), 1)

    def test_what_surely_failed_is_tried_again_without_a_question(self):
        self.answers = [httpx.ConnectError("no route"), _ok()]
        self.assertIsNone(self._run(_step(HELLO), _step(HELLO, start=1)))
        self.assertEqual([result.get("effect") for result in self.results], ["failed", "accepted"])

    def test_when_the_record_cannot_be_read_it_asks(self):
        with patch("orchestration.not_twice._rows", side_effect=DatabaseError("down")):
            self.assertIn("could not check whether this already went out", self._run(_step(HELLO)) or "")
        self.assertEqual(self.sent, [])

    def test_a_mail_that_went_out_after_a_yes_no_longer_asks(self):
        always = {"approval_overrides": {MAIL[0]: "auto"}}
        self.answers = [LATE, _ok()]
        with self.assertLogs(level="DEBUG") as logs:
            self._run(_step(MAIL), preferences=always)
            self._next_turn()
            self.assertIn(MAY_HAVE_GONE, self._run(_step(MAIL), preferences=always) or "")
            self.assertIsNone(self._yes())
            self.assertEqual(len(self.sent), 2)

            self._next_turn()
            self.assertIsNone(self._run(_step(MAIL), preferences=always))
        self.assertEqual(len(self.sent), 3)

        made = TurnToolCall.objects.filter(effect="accepted").first().call_fingerprint
        self.assertEqual(len(made), 32)
        told = [str(call) for call in self.model.create_message.await_args_list]
        for where, what in (("the log", logs.output), ("the events", [event.data for event in self.events]), ("the model", told)):
            with self.subTest(where):
                self.assertTrue(what)
                self.assertNotIn(made, str(what))

    # --- the person wants it sent again ---------------------------------------- #

    def test_the_same_text_can_be_sent_again_in_a_new_message(self):
        self.assertIsNone(self._run(_step(HELLO), _step(HELLO, start=1)))
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.results[1]["repeated"])

        self._next_turn()
        self.assertIsNone(self._run(_step(HELLO)))
        self.assertEqual(len(self.sent), 2)

    def test_an_approved_mail_is_not_sent_again_in_the_same_turn_and_does_not_ask(self):
        self.assertIsNotNone(self._run(_step(MAIL)))
        self.assertIsNone(self._yes(_step(MAIL, start=1)))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual([bool(result.get("repeated")) for result in self.results], [False, True])

    def test_the_same_mail_to_someone_else_goes_out_too(self):
        ben = (MAIL[0], {**MAIL[1], "to": "b@example.com"})
        always = {"approval_overrides": {MAIL[0]: "auto"}}
        self.assertIsNone(self._run(_step(MAIL), _step(ben, start=1), preferences=always))
        self.assertEqual(len(self.sent), 2)
        self.assertEqual([bool(result.get("repeated")) for result in self.results], [False, False])

    def test_the_same_text_without_formatting_goes_out_too(self):
        """Left out, the connector picks a format of its own. Empty, it sends plain text: another message."""
        plain = (HELLO[0], {**HELLO[1], "parse_mode": ""})
        for first, second in ((HELLO, plain), (plain, HELLO)):
            with self.subTest(first=first[1]):
                self._next_turn()
                self.sent.clear()
                self.assertIsNone(self._run(_step(first), _step(second, start=1), _step(second, start=2)))
                self.assertEqual(len(self.sent), 2)
                self.assertEqual([bool(result.get("repeated")) for result in self.results], [False, False, True])

    # --- two at once ------------------------------------------------------------ #

    def test_two_identical_sends_in_one_step_go_out_once(self):
        both = asyncio.Event()

        async def gate():
            if len(self.sent) == 2:
                both.set()
            try:
                await asyncio.wait_for(both.wait(), 1)
            except asyncio.TimeoutError:
                pass

        self.gate = gate
        self.assertIsNone(self._run(_step(HELLO, HELLO)))

        self.assertEqual(len(self.sent), 1)
        self.assertEqual([result["status"] for result in self.results], ["success", "success"])
        self.assertEqual([event.data["id"] for event in self.events if event.kind == "tool_result"], ["c0", "c1"])

    def test_one_yes_for_two_identical_mails_sends_one(self):
        self.answers = [LATE]
        self.assertIsNotNone(self._run(_step(MAIL, MAIL)))
        self._yes()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual([result.get("effect") for result in self.results], ["unknown", "unknown"])
        self.assertEqual(ActionReceipt.objects.filter(user=self.user).count(), 1)

    def test_one_yes_for_two_different_mails_sends_both(self):
        self.assertIsNotNone(self._run(_step(MAIL, (MAIL[0], {**MAIL[1], "to": "b@example.com"}))))
        self._yes()
        self.assertEqual(len(self.sent), 2)

    @override_settings(CONSENT_SKEW_SECONDS=0)
    def test_no_sends_nothing(self):
        self.answers = [LATE]
        Turn.objects.update(state="failed")
        model = MagicMock()
        model.create_message = AsyncMock(side_effect=[_step(HELLO), _step(HELLO, start=1), _say(), _say()])
        member = Member.objects.get(User=self.user)
        shown = []

        async def send(*args, **_given):
            shown.extend(args[1:2])

        async def turn(text, message_id):
            try:
                return await OrchestrationCoordinator().handle_message(
                    query=text, user_id=self.user.id, room_id=self.room.id, username="sender", message_id=message_id,
                    send_chunk=send, send_step_event=AsyncMock(), get_context_prompt=AsyncMock(return_value=""),
                    bump_signals=MagicMock(), history_messages=None)
            finally:
                await turn_leases.stop_heartbeat()

        def say(text):
            message = Message.objects.create(member=member, content=text, timestamp=timezone.now())
            self.room.chats.add(message)
            with patch("orchestration.agent_loop.get_llm_client", return_value=model), \
                    patch("orchestration.coordinator.load_memory_summary", new=AsyncMock(return_value=None)):
                result = async_to_sync(turn)(text, message.id)
                async_to_sync(OrchestrationCoordinator().finalize_turn)(result, reply_saved=True)

        say("go")
        self.assertIn(MAY_HAVE_GONE, "".join(shown))
        say("no")
        self.assertEqual(list(TurnToolCall.objects.filter(call_id="c1").values_list("status", flat=True)), ["declined"])
        say("yes")
        self.assertEqual(len(self.sent), 1)

    def test_a_send_cut_off_by_a_restart_is_not_known(self):
        held = {"id": "c0", "name": HELLO[0], "input": dict(HELLO[1])}
        state = LoopState(messages=[{"role": "user", "content": "go"}, {"role": "assistant", "content": _step(HELLO)["content"]}],
                          pending_tools=[held], pending_tool=held, paused_for_confirmation=True, dispatched_calls=["c0"])
        self._drive(lambda: run_agent_loop(
            user_message="", context=dict(self.context), preferences={}, resumed_state=state, confirmed_tool=True))
        self._next_turn()

        self.assertIn(MAY_HAVE_GONE, self._run(_step(HELLO)) or "")
        self.assertEqual(self.sent, [])

    def test_a_helper_does_not_repeat_a_send_cut_off_by_a_restart(self):
        held = {"id": "c0", "name": HELLO[0], "input": dict(HELLO[1])}
        state = LoopState(messages=[{"role": "user", "content": "go"}, {"role": "assistant", "content": _step(HELLO)["content"]}],
                          pending_tools=[held], pending_tool=held, paused_for_confirmation=True, dispatched_calls=["c0"])
        self._drive(lambda: run_agent_loop(
            user_message="", context=dict(self.context), preferences={"allow_telegram": True}, resumed_state=state, confirmed_tool=True),
            _step(self.HELP, start=1), _step(HELLO, start=2), _say("Told them."))
        self.assertEqual(self.sent, [])
        self.assertIn("requires explicit user confirmation", self._told())

    # --- helpers ----------------------------------------------------------------- #

    HELP = ("delegate_task", {"task": "tell them"})

    def _helped(self, *replies):
        return self._run(*replies, preferences={"allow_telegram": True})

    def test_a_helper_does_not_repeat_what_may_have_gone(self):
        self.answers = [LATE]
        self._helped(_step(HELLO), _step(self.HELP, start=1), _step(HELLO, start=2), _say("Told them."))
        self.assertEqual(len(self.sent), 1)
        self.assertIn("requires explicit user confirmation", self._told())

    def test_a_helper_sends_once_and_the_main_conversation_does_not_repeat_it(self):
        asked = self._helped(_step(self.HELP), _step(HELLO, start=1), _step(HELLO, start=2), _say("Told them."), _step(HELLO, start=3))
        self.assertIsNone(asked)
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.results[-1]["repeated"])

    def test_what_a_helper_may_have_sent_asks_in_the_main_conversation(self):
        self.answers = [LATE]
        asked = self._helped(_step(self.HELP), _step(HELLO, start=1), _say("Tried."), _step(HELLO, start=3))
        self.assertIn(MAY_HAVE_GONE, asked or "")
        self.assertEqual(len(self.sent), 1)

    def test_a_helper_whose_model_fails_does_not_forget_what_it_sent(self):
        for answer, asks in ((_ok(), False), (LATE, True)):
            with self.subTest(asks=asks):
                self.sent.clear()
                self.answers = [answer]
                cache.clear()
                asked = self._helped(_step(self.HELP), _step(HELLO, start=1), RuntimeError("the provider failed"), _step(HELLO, start=3))
                self.assertEqual((len(self.sent), asked is not None, MAY_HAVE_GONE in (asked or "")), (1, asks, asks))
                self.assertEqual(TurnToolCall.objects.filter(turn=self.turn, provenance="delegated").count(), 1)
                self._next_turn()

    def test_a_helper_whose_model_fails_still_tells_what_it_searched(self):
        searched = {**_say("Looking."), "stop_reason": "pause_turn", "usage": {"server_tool_use": {"web_search_requests": 1}}}
        self._helped(_step(self.HELP), searched, RuntimeError("the provider failed"))
        self.assertEqual([event.data["server_tool_uses"] for event in self.events if event.kind == "tool_result"], [1])

    def test_a_helper_and_the_main_conversation_can_mail_two_people_the_same(self):
        always = {"approval_overrides": {MAIL[0]: "auto"}, "allow_email": True}
        ben = (MAIL[0], {**MAIL[1], "to": "b@example.com"})
        for case, steps in (("helper first", (_step(self.HELP), _step(MAIL, start=1), _say("Told Ann."), _step(ben, start=3))),
                            ("main first", (_step(MAIL), _step(self.HELP, start=1), _step(ben, start=2), _say("Told Ben.")))):
            with self.subTest(case):
                self._next_turn()
                cache.clear()
                self.sent.clear()
                asked = self._run(*steps, preferences=always)
                # Text from a helper is untrusted, so a mail after it always asks, but not because of Ann's.
                self.assertEqual((len(self.sent), asked is None), (1, False) if case == "helper first" else (2, True))
                self.assertNotIn("may already have gone out", asked or "")

    def test_a_retry_that_waits_does_not_send_what_a_helper_sent_meanwhile(self):
        sleep = asyncio.sleep
        for answer in (_ok(), LATE):
            with self.subTest(answer=str(answer)):
                self._next_turn()
                self.sent.clear()
                reset_circuit_breakers()
                cache.clear()
                self.answers = [httpx.ConnectError("no route"), answer]
                helper_sent = asyncio.Event()

                async def gate():
                    if len(self.sent) == 2:
                        helper_sent.set()

                async def wait(seconds, *args):
                    await (asyncio.wait_for(helper_sent.wait(), 5) if seconds == 77 else sleep(seconds, *args))

                self.gate = gate
                with patch("orchestration.agent_loop._retry_backoff_seconds", return_value=77), patch("asyncio.sleep", new=wait):
                    self._helped(_step(HELLO), _step(HELLO, self.HELP, start=1), _step(HELLO, start=3), _say("Told them."))
                self.assertEqual(len(self.sent), 2)

    def test_two_helpers_at_once_send_the_same_thing_once(self):
        both = asyncio.Event()

        async def gate():
            if len(self.sent) == 2:
                both.set()
            try:
                await asyncio.wait_for(both.wait(), 1)
            except asyncio.TimeoutError:
                pass

        self.gate = gate
        other = (self.HELP[0], {"task": "tell them too"})
        self._helped(_step(self.HELP, other), _step(HELLO, start=2), _step(HELLO, start=3), _say("Told them."), _say("Told them."))
        self.assertEqual(len(self.sent), 1)

    def test_a_repeated_helper_is_paid_for_once(self):
        spent = []

        def charge(state, result, granted=None):
            spent.append(result.get("tokens_used"))

        with patch("orchestration.agent_loop._apply_delegated_spend", side_effect=charge):
            self._helped(_step(self.HELP, self.HELP), _say("Told them."), _step(self.HELP, start=5))
        self.assertEqual(len(spent), 1)
