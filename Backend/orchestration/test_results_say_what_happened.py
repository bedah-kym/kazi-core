"""#413: what a tool answers, the turn record, the receipt and the next step all agree.

The real loop, executor, records and receipts run here. Only the model and the
connector behind the executor are fakes.
"""
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TransactionTestCase, override_settings

from chatbot.models import Chatroom
from orchestration.action_receipts import format_receipt_summary
from orchestration.agent_loop import LoopState, reset_circuit_breakers, run_agent_loop
from orchestration.llm_client import LLMClient
from orchestration.models import ActionReceipt, Turn, TurnToolCall
from orchestration.tool_calls import record_from_event

TELEGRAM = ("send_telegram_message", {"chat_id": "5", "text": "hi"})
WHATSAPP = ("send_message", {"phone_number": "+254700000000", "message": "hi"})
NEVER_ASK = {"approval_overrides": {"send_message": "auto"}}
REMINDER = ("set_reminder", {"content": "call the bank"})
BROKEN = '{"chat_id": "5", "text": "hel'


def _step(*calls, start=0):
    blocks = [{"type": "tool_use", "id": f"c{start + i}", "name": name, "input": given}
              for i, (name, given) in enumerate(calls)]
    return {"content": blocks, "stop_reason": "tool_use", "usage": {"input_tokens": 1, "output_tokens": 1}}


def _say(text="Done."):
    return {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn", "usage": {}}


def _exit(code):
    return {"status": "success", "message": f"Command exited with code {code}.",
            "data": {"stdout": "", "stderr": "", "exit_code": code}}


class _Tool:
    """The service behind the executor: it counts what really reaches it."""

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    async def execute(self, parameters, context):
        self.calls.append(parameters)
        answer = self.answers[min(len(self.calls), len(self.answers)) - 1]
        if answer == "hang":
            await asyncio.sleep(30)
        return json.loads(json.dumps(answer))


@override_settings(SHELL_EXEC_PROFILE="standard", KAZI_TOKEN_STREAMING=False)
class ResultsSayWhatHappenedTests(TransactionTestCase):
    def setUp(self):
        for reset in (cache.clear, reset_circuit_breakers):
            reset()
            self.addCleanup(reset)
        self.user = get_user_model().objects.create_user(username="results", password="pw")  # nosec B106 (fake)
        self.room = Chatroom.objects.get(participants__User=self.user)
        self.turn = Turn.objects.create(room=self.room, user=self.user, state="running")
        waits = patch("orchestration.agent_loop._retry_backoff_seconds", return_value=0)
        waits.start()
        self.addCleanup(waits.stop)

    def _run(self, tool, *replies, preferences=None, **more):
        """Run the loop to its end and keep each result the way a turn does. Returns the results."""
        model = MagicMock()
        model.create_message = AsyncMock(side_effect=[*replies, _say()])
        self.model = model
        actions = ("send_telegram_message", "send_message", "set_reminder", "run_command", "get_weather", "schedule_meeting")

        async def drive():
            context = {"user_id": self.user.id, "room_id": self.room.id, "username": "results"}
            return [event async for event in run_agent_loop(
                user_message="" if more else "go", context=context, preferences=preferences or {}, **more)]

        with patch("orchestration.agent_loop.get_llm_client", return_value=model), \
                patch("orchestration.tool_executor._get_connector_map", return_value=dict.fromkeys(actions, tool)):
            events = async_to_sync(drive)()
        results = [event.data for event in events if event.kind == "tool_result"]
        for data in results:
            record_from_event(self.turn.id, self.room, data)
        return results

    def _confirmed(self, tool, call):
        """The person said yes to a held call."""
        name, given = call
        held = {"id": "c0", "name": name, "input": given}
        state = LoopState(messages=[{"role": "user", "content": "go"}, _step(call) | {"role": "assistant"}],
                          pending_tools=[held], pending_tool=held, paused_for_confirmation=True)
        state.messages[1] = {"role": "assistant", "content": _step(call)["content"]}
        return self._run(tool, resumed_state=state, confirmed_tool=True)

    def _rows(self):
        return list(TurnToolCall.objects.filter(turn=self.turn).order_by("seq").values_list("status", flat=True))

    def _receipts(self):
        return list(ActionReceipt.objects.filter(user=self.user).order_by("id"))

    def _told(self):
        """Every tool result that a model was shown, the helper's too."""
        shown = [message for call in self.model.create_message.await_args_list for message in call.kwargs["messages"]]
        return json.dumps([m["content"] for m in shown if m["role"] == "user" and isinstance(m["content"], list)])

    # --- commands -------------------------------------------------------- #

    def test_a_failed_command_is_a_failure_everywhere(self):
        data = self._run(_Tool(_exit(7)), _step(("run_command", {"command": "ls a"})))[0]

        self.assertEqual(data["result"]["status"], "error")
        self.assertEqual(data["result"]["data"]["exit_code"], 7)
        self.assertEqual(self._rows(), ["error"])
        self.assertEqual([r.status for r in self._receipts()], ["error"])

    def test_the_error_watch_hears_of_a_broken_shell_only(self):
        down = {"status": "error", "message": "The shell sidecar is unreachable."}
        with patch("orchestration.action_receipts.record_event") as told:
            self._run(_Tool(_exit(1), down), *[_step(("run_command", {"command": f"ls {n}"}), start=n) for n in range(2)])

        self.assertEqual([call.args[1]["status"] for call in told.call_args_list], ["command_failed", "error"])

    def test_a_command_that_works_is_still_a_success(self):
        self._run(_Tool(_exit(0)), _step(("run_command", {"command": "ls a"})))

        self.assertEqual(self._rows(), ["ok"])
        self.assertEqual([r.status for r in self._receipts()], ["success"])

    def test_failing_commands_never_block_the_shell(self):
        tool = _Tool(*[_exit(1)] * 5, _exit(0))
        commands = [_step(("run_command", {"command": f"ls {n}"}), start=n) for n in range(6)]
        results = self._run(tool, *commands)

        self.assertEqual(len(tool.calls), 6)
        self.assertEqual(results[-1]["result"]["status"], "success")

    def test_the_same_failing_command_can_run_again_and_again(self):
        tool = _Tool(*[_exit(1)] * 4, _exit(0))
        self._run(tool, *[_step(("run_command", {"command": "ls a"}), start=n) for n in range(5)])

        self.assertEqual(len(tool.calls), 5)
        self.assertEqual(self._rows(), ["error"] * 4 + ["ok"])

    def test_a_broken_shell_is_still_blocked(self):
        tool = _Tool({"status": "error", "message": "The shell sidecar is unreachable."})
        self._run(tool, *[_step(("run_command", {"command": f"ls {n}"}), start=n) for n in range(4)])

        self.assertEqual(len(tool.calls), 3)

    # --- repeats --------------------------------------------------------- #

    def test_the_same_message_is_sent_once(self):
        for word in ("sent", "Sent", "success"):
            with self.subTest(word):
                cache.clear()
                tool = _Tool({"status": word, "sid": "SM1"})
                results = self._run(tool, *[_step(WHATSAPP, start=n) for n in range(4)], preferences=NEVER_ASK)

                self.assertEqual(len(tool.calls), 1)
                self.assertTrue(results[3]["result"]["repeated"])
                self.assertIn("nothing ran again", results[3]["result"]["note"])

    def test_a_different_message_is_sent(self):
        tool = _Tool({"status": "sent"})
        other = (WHATSAPP[0], {**WHATSAPP[1], "message": "bye"})
        self._run(tool, _step(WHATSAPP), _step(other, start=1), preferences=NEVER_ASK)

        self.assertEqual([call["message"] for call in tool.calls], ["hi", "bye"])

    def test_a_status_that_can_change_is_asked_for_again(self):
        tool = _Tool({"status": "pending"}, {"status": "success"})
        self._run(tool, _step(("get_weather", {"city": "Nairobi"})), _step(("get_weather", {"city": "Nairobi"}), start=1))

        self.assertEqual(len(tool.calls), 2)

    # --- receipts -------------------------------------------------------- #

    def test_a_sent_message_has_a_success_receipt(self):
        self._confirmed(_Tool({"status": "sent", "sid": "SM1"}), WHATSAPP)

        self.assertEqual(self._rows(), ["ok"])
        self.assertEqual([format_receipt_summary(r) for r in self._receipts()], ["WhatsApp to +254700000000: hi"])

    def test_a_tool_that_only_asked_has_no_receipt(self):
        self._run(_Tool({"status": "needs_clarification", "message": "When?"}), _step(REMINDER))

        self.assertEqual(self._receipts(), [])

    def test_a_repeat_adds_no_second_receipt(self):
        done = {"status": "success", "reminder_id": 3}
        results = self._run(_Tool(done), _step(REMINDER), _step(REMINDER, start=1))

        self.assertEqual(len(self._receipts()), 1)
        self.assertEqual([data["receipt_id"] for data in results], [self._receipts()[0].id, None])
        self.assertEqual(self._rows(), ["ok", "ok"])

    def test_a_call_that_was_held_back_did_not_run(self):
        tool = _Tool({"status": "error", "message": "down"})
        results = self._run(tool, *[_step(REMINDER, start=n) for n in range(3)])

        self.assertEqual(len(tool.calls), 2)
        self.assertEqual(self._rows(), ["error", "error", "skipped"])
        self.assertEqual(len(self._receipts()), 2)
        self.assertEqual([data["not_run"] for data in results], [False, False, True])

    def test_a_blocked_service_did_not_run(self):
        tool = _Tool({"status": "error", "message": "down"})
        self._run(tool, *[_step(("set_reminder", {"content": str(n)}), start=n) for n in range(4)])

        self.assertEqual(self._rows(), ["error"] * 3 + ["skipped"])
        self.assertEqual(len(self._receipts()), 3)

    def test_an_approved_call_the_turn_could_not_start_has_no_receipt(self):
        with patch("orchestration.agent_loop._refresh_dispatched_marker", AsyncMock(return_value=False)):
            tool = _Tool({"status": "sent"})
            data = self._confirmed(tool, WHATSAPP)[0]

        self.assertEqual((tool.calls, data["not_run"], self._receipts()), ([], True, []))

    def test_an_approved_tool_cannot_say_that_it_did_not_run(self):
        self._confirmed(_Tool({"status": "skipped", "not_run": True}), WHATSAPP)

        self.assertEqual((self._rows(), [r.status for r in self._receipts()]), (["ok"], ["pending"]))

    def test_only_a_clear_answer_makes_a_success_receipt(self):
        for word in ("queued", "pending", "cancelled", "strange"):
            with self.subTest(word):
                self._confirmed(_Tool({"status": word}), WHATSAPP)
                self.assertEqual(self._receipts()[-1].status, "pending")

    def test_the_booking_link_is_not_called_a_meeting(self):
        self._run(_Tool({"status": "success", "data": {"url": "https://example.com/me"}}),
                  _step(("schedule_meeting", {"target_user": "Jane"})))

        self.assertEqual([format_receipt_summary(r) for r in self._receipts()], ["Booking link for Jane"])

    # --- no answer in time ------------------------------------------------ #

    def test_no_answer_in_time_is_not_known(self):
        with patch("orchestration.agent_loop._execute_with_timeout.__defaults__", (0.05,)):
            self._confirmed(_Tool("hang"), WHATSAPP)

        self.assertEqual(self._rows(), ["outcome_unknown"])
        self.assertEqual([format_receipt_summary(r) for r in self._receipts()],
                         ["Not sure it happened: WhatsApp to +254700000000: hi"])
        self.assertIn("It may or may not have happened", self._told())

    def test_no_answer_to_a_helper_is_not_known_either(self):
        with patch("orchestration.agent_loop._execute_with_timeout.__defaults__", (0.05,)):
            self._run(_Tool("hang"), _step(("delegate_task", {"task": "remind me"})),
                      _step(REMINDER, start=5), _say("Finished."))

        helper = TurnToolCall.objects.get(turn=self.turn, provenance="delegated")
        self.assertEqual((helper.status, [r.status for r in self._receipts()]), ("outcome_unknown", ["pending"]))

    # --- arguments that cannot be read ------------------------------------ #

    def test_a_call_with_unreadable_arguments_never_runs(self):
        reply = LLMClient()._openai_response_to_anthropic({"choices": [{"finish_reason": "tool_calls", "message": {
            "tool_calls": [{"id": "c0", "function": {"name": TELEGRAM[0], "arguments": BROKEN}}]}}]})
        tool = _Tool({"status": "sent"})
        shown = self._run(tool, reply)[0]

        self.assertEqual((tool.calls, shown["input"]), ([], {}))
        self.assertEqual(self._rows(), ["skipped"])
        self.assertIn("were not a readable JSON object", self._told())

    def test_a_helpers_call_with_unreadable_arguments_never_runs(self):
        for written, runs in (('{"content": "x"}', 1), ("[1]", 0)):
            with self.subTest(written):
                reply = LLMClient()._openai_response_to_anthropic({"choices": [{"finish_reason": "tool_calls", "message": {
                    "tool_calls": [{"id": "s0", "function": {"name": "set_reminder", "arguments": written}}]}}]})
                tool = _Tool({"status": "success"})
                self._run(tool, _step(("delegate_task", {"task": "remind me"})), reply, _say("Finished."))

                self.assertEqual(len(tool.calls), runs)
                self.assertEqual("were not a readable JSON object" in self._told(), not runs)

    # --- helpers ---------------------------------------------------------- #

    def test_a_helper_that_stopped_early_is_not_a_success(self):
        cut = {"content": [{"type": "text", "text": "Half of"}], "stop_reason": "max_tokens", "usage": {}}
        data = self._run(_Tool({"status": "success"}), _step(("delegate_task", {"task": "write"})), cut)[0]

        self.assertEqual((data["result"]["status"], data["result"]["stopped_reason"]), ("partial", "length_limit"))
        self.assertIn("Half of", data["result"]["summary"])
        self.assertEqual(self._rows(), ["error"])

    def test_a_helper_that_finished_is_a_success(self):
        self._run(_Tool({"status": "success"}), _step(("delegate_task", {"task": "write"})), _say("All of it."))

        self.assertEqual(self._rows(), ["ok"])


class UnreadableArgumentsTests(SimpleTestCase):
    """Each provider's own reader, down to the bytes on the wire."""

    ANTHROPIC = {"type": "tool_use", "id": "t", "name": "get_weather", "input": {}}

    @staticmethod
    def _input(content):
        return next(block["input"] for block in content if "input" in block)

    def _stream(self, block, written):
        events = [
            {"type": "message_start", "message": {"id": "m", "role": "assistant", "content": [], "usage": {}}},
            {"type": "content_block_start", "index": 0, "content_block": block},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": written}},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 1}},
            {"type": "message_stop"},
        ]
        body = "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()
        client = LLMClient()
        client.anthropic_key, client.openai_key, client.deepseek_key, client.hf_key = "fake", None, None, None

        async def drive():
            transport = httpx.MockTransport(
                lambda request: httpx.Response(200, content=body, headers={"content-type": "text/event-stream"}))
            async with httpx.AsyncClient(transport=transport) as http:
                with patch("orchestration.llm_client._get_http_client", return_value=http):
                    return [event async for event in client.stream_message(messages=[{"role": "user", "content": "hi"}])]
        return self._input(next(e for e in asyncio.run(drive()) if e["type"] == "message_done")["content"])

    def _openai(self, written):
        from orchestration.llm_openai import parse_responses_body

        return self._input(parse_responses_body({"id": "r", "status": "completed", "output": [
            {"type": "function_call", "id": "f", "call_id": "t", "name": "get_weather", "arguments": written}]})["content"])

    def _compatible(self, written):
        return self._input(LLMClient()._openai_response_to_anthropic({"choices": [{"finish_reason": "tool_calls", "message": {
            "tool_calls": [{"id": "t", "function": {"name": "get_weather", "arguments": written}}]}}]})["content"])

    def test_every_provider_marks_what_it_cannot_read(self):
        marked = {"_unreadable_arguments": True}
        for written, expected in ((BROKEN, marked), ("[1]", marked), ("", {}), ('{"city": "X"}', {"city": "X"})):
            with self.subTest(written):
                self.assertEqual(self._stream(self.ANTHROPIC, written), expected)
                self.assertEqual(self._openai(written), expected)
                self.assertEqual(self._compatible(written), expected)

    def test_a_search_the_provider_ran_keeps_a_plain_input(self):
        block = {**self.ANTHROPIC, "type": "server_tool_use", "name": "web_search"}
        self.assertEqual(self._stream(block, BROKEN), {})
