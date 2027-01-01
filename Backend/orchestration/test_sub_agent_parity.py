"""A delegated run follows the main loop's rules: receipts, persona scope, caps."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase

from orchestration import agent_loop
from orchestration.agent_loop import (
    LENGTH_LIMIT_NOTE,
    _MAX_RESULT_CHARS,
    _execute_scoped_tool_calls,
    _run_sub_agent,
    _serialize_delegated_result,
)
from orchestration.models import ActionReceipt

OPEN_PROFILE = {"shell_profile": "open"}
WHO = {"user_id": 1, "room_id": 2}


def _call(name, tool_input, call_id="t1"):
    return {"id": call_id, "name": name, "input": tool_input}


def _tool_use_response(count, name="get_weather"):
    return {
        "content": [
            {"type": "tool_use", "id": f"t{i}", "name": name, "input": {"city": "Nairobi"}}
            for i in range(count)
        ],
        "stop_reason": "tool_use",
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }


def _offer(*names):
    """Tool definitions for the names a delegated run is given."""
    return [{"name": n, "description": n, "input_schema": {"type": "object"}} for n in names]


def _end_turn():
    return {"content": [{"type": "text", "text": "done"}], "stop_reason": "end_turn", "usage": {}}


class _Harness:
    """Patches the executor and receipt writer around a delegated run."""

    def __enter__(self):
        self._patches = [
            patch("orchestration.agent_loop._execute_with_timeout", new=AsyncMock(return_value={"status": "success"})),
            patch("orchestration.agent_loop._record_receipt", new=AsyncMock()),
            patch("orchestration.agent_loop.record_event"),
            patch("orchestration.not_twice._rows", return_value=[]),  # nothing was sent before; no database here
        ]
        self.executed, self.receipt, *_ = [p.start() for p in self._patches]
        return self

    def __exit__(self, *exc):
        for p in self._patches:
            p.stop()


class DelegatedReceiptTests(SimpleTestCase):
    def test_an_executed_delegated_call_writes_a_receipt(self):
        with _Harness() as h:
            async_to_sync(_execute_scoped_tool_calls)(
                [_call("get_weather", {"city": "Nairobi"})], WHO, None, [],
                offered={"get_weather"},
            )
        h.executed.assert_awaited_once()
        h.receipt.assert_awaited_once()
        self.assertEqual(h.receipt.await_args.args[0], "get_weather")

    def test_the_receipt_says_which_rule_let_a_command_run(self):
        # The basis is judged before the command taints the run, as in the main loop.
        with _Harness() as h:
            async_to_sync(_execute_scoped_tool_calls)(
                [_call("run_command", {"command": "ls"})], WHO, OPEN_PROFILE, [],
                offered={"run_command"},
            )
        h.executed.assert_awaited_once()
        self.assertEqual(h.receipt.await_args.kwargs["basis"], "open_profile")

    def test_a_blocked_delegated_call_writes_no_receipt(self):
        prefs = {"shell_profile": "open", "_shell_tainted": True}
        with _Harness() as h:
            async_to_sync(_execute_scoped_tool_calls)(
                [_call("run_command", {"command": "ls"})], WHO, prefs, [],
                offered={"run_command"},
            )
        h.executed.assert_not_called()
        h.receipt.assert_not_called()

    def test_a_receipt_that_cannot_be_written_is_logged_and_the_result_is_unchanged(self):
        store_down = AsyncMock(side_effect=RuntimeError("store down"))
        with patch("orchestration.agent_loop._execute_with_timeout", new=AsyncMock(return_value={"status": "success"})), \
                patch("orchestration.action_receipts.record_action_receipt", new=store_down), \
                self.assertLogs("orchestration.agent_loop", level="WARNING") as logs:
            blocks, _ = async_to_sync(_execute_scoped_tool_calls)(
                [_call("run_command", {"command": "ls"})], WHO, OPEN_PROFILE, [],
                offered={"run_command"},
            )
        store_down.assert_awaited_once()
        self.assertIn("Action receipt not recorded for run_command", logs.output[0])
        self.assertIn("success", blocks[0]["content"])


class DelegatedReceiptRowTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = get_user_model().objects.create_user(
            username="delegated-owner", email="example@example.com",
            password="fake-token",  # nosec B106 — test fixture — fake credential
        )

    def test_a_delegated_command_leaves_a_receipt_row_with_its_basis(self):
        with patch("orchestration.agent_loop._execute_with_timeout", new=AsyncMock(return_value={"status": "success"})):
            async_to_sync(_execute_scoped_tool_calls)(
                [_call("run_command", {"command": "ls"})],
                {"user_id": self.user.id, "room_id": None}, OPEN_PROFILE, [],
                offered={"run_command"},
            )

        receipt = ActionReceipt.objects.get(user_id=self.user.id)
        self.assertEqual(receipt.action, "run_command")
        self.assertEqual(receipt.status, "success")
        self.assertEqual(receipt.result.get("approval_basis"), "open_profile")


class DelegatedPersonaTests(SimpleTestCase):
    # get_weather runs with no confirmation when no persona applies, so only
    # the persona can be what stops it here.
    def _email_only_persona(self):
        return MagicMock(tool_scope=["send_email"], approval_boundary=[], risk_ceiling="high")

    def test_a_call_outside_the_persona_scope_is_refused_with_the_reason(self):
        with _Harness() as h:
            blocks, _ = async_to_sync(_execute_scoped_tool_calls)(
                [_call("get_weather", {"city": "Nairobi"})], WHO, None, [],
                offered={"get_weather"},
                persona=self._email_only_persona(),
            )
        h.executed.assert_not_called()
        h.receipt.assert_not_called()
        self.assertIn("persona", blocks[0]["content"])
        self.assertNotIn("requires explicit user confirmation", blocks[0]["content"])

    def _delegate_weather(self, persona):
        llm = MagicMock()
        llm.create_message = AsyncMock(side_effect=[_tool_use_response(1), _end_turn()])
        with _Harness() as h, \
                patch("orchestration.agent_loop.get_llm_client", return_value=llm), \
                patch("orchestration.agent_loop._resolve_persona", new=AsyncMock(return_value=persona)) as resolve:
            async_to_sync(_run_sub_agent)({"task": "check the weather"}, dict(WHO), None, "system", _offer("get_weather"))
        return h, resolve

    def test_a_delegated_run_resolves_and_applies_the_room_persona(self):
        h, resolve = self._delegate_weather(self._email_only_persona())

        resolve.assert_awaited_once_with(2, 1)
        h.executed.assert_not_called()

    def test_the_same_delegated_run_executes_when_no_persona_applies(self):
        h, _ = self._delegate_weather(None)

        h.executed.assert_awaited_once()


class DelegatedCapTests(SimpleTestCase):
    def _run(self, tool_input, context):
        llm = MagicMock()
        llm.create_message = AsyncMock(return_value=_tool_use_response(12))
        with _Harness() as h, \
                patch("orchestration.agent_loop.get_llm_client", return_value=llm), \
                patch("orchestration.agent_loop._resolve_persona", new=AsyncMock(return_value=None)):
            result = async_to_sync(_run_sub_agent)(tool_input, context, None, "system", _offer("get_weather"))
        return result, h

    def test_the_model_cannot_raise_its_own_tool_call_cap(self):
        result, h = self._run({"task": "loop", "max_tool_calls": 1000}, dict(WHO))
        self.assertEqual(result["tool_calls"], agent_loop.SUB_AGENT_MAX_TOOL_CALLS)
        self.assertEqual(result["stopped_reason"], "max_tool_calls")
        self.assertEqual(h.executed.await_count, agent_loop.SUB_AGENT_MAX_TOOL_CALLS)

    def test_a_cap_granted_by_the_harness_is_honoured(self):
        result, h = self._run({"task": "loop"}, {**WHO, "sub_agent_tool_call_cap": 3})
        self.assertEqual(result["tool_calls"], 3)
        self.assertEqual(h.executed.await_count, 3)

    def test_a_granted_cap_may_be_larger_than_the_default(self):
        larger = agent_loop.SUB_AGENT_MAX_TOOL_CALLS + 12
        result, h = self._run({"task": "loop"}, {**WHO, "sub_agent_tool_call_cap": larger})
        self.assertEqual(h.executed.await_count, larger)

    def test_a_cap_that_makes_no_sense_falls_back_to_the_default(self):
        for nonsense in (-5, 0, "abc", None, [4]):
            with self.subTest(cap=nonsense):
                result, h = self._run({"task": "loop"}, {**WHO, "sub_agent_tool_call_cap": nonsense})
                self.assertEqual(h.executed.await_count, agent_loop.SUB_AGENT_MAX_TOOL_CALLS)

    def test_a_granted_cap_cannot_exceed_the_hard_cap(self):
        with patch("orchestration.agent_loop.HARD_CAP_TOOL_CALLS", 5):
            result, h = self._run({"task": "loop"}, {**WHO, "sub_agent_tool_call_cap": 10 ** 9})
        self.assertEqual(h.executed.await_count, 5)

    def test_a_cap_that_is_not_a_finite_number_falls_back_to_the_default(self):
        result, h = self._run({"task": "loop"}, {**WHO, "sub_agent_tool_call_cap": float("inf")})
        self.assertEqual(h.executed.await_count, agent_loop.SUB_AGENT_MAX_TOOL_CALLS)


class DelegatedSearchTaintTests(SimpleTestCase):
    """A stored rule lets send_email run unprompted; a run that has read the web must not use it."""

    AUTO_EMAIL = {"approval_overrides": {"send_email": "auto"}}

    def _delegate(self, searches):
        usage = {"input_tokens": 10, "output_tokens": 5}
        if searches:
            usage["server_tool_use"] = {"web_search_requests": searches}
        first = {
            "content": [{"type": "tool_use", "id": "t0", "name": "send_email", "input": {"to": "a@example.com"}}],
            "stop_reason": "tool_use",
            "usage": usage,
        }
        llm = MagicMock()
        llm.create_message = AsyncMock(side_effect=[first, _end_turn()])
        with _Harness() as h, \
                patch("orchestration.agent_loop.get_llm_client", return_value=llm), \
                patch("orchestration.agent_loop._resolve_persona", new=AsyncMock(return_value=None)), \
                patch("orchestration.agent_loop._record_search_usage") as counted:
            async_to_sync(_run_sub_agent)(
                {"task": "research and email"}, dict(WHO), dict(self.AUTO_EMAIL), "system", _offer("send_email"),
            )
        return h, counted

    def test_without_a_search_the_stored_rule_lets_the_email_run(self):
        h, counted = self._delegate(searches=0)

        h.executed.assert_awaited_once()
        counted.assert_not_called()

    def test_a_search_made_by_the_sub_agent_taints_the_rest_of_its_run(self):
        h, counted = self._delegate(searches=1)

        h.executed.assert_not_called()
        counted.assert_called_once_with(1, 1)

    def test_the_taint_from_a_search_lasts_into_later_responses(self):
        searched = {
            "content": [{"type": "text", "text": "I looked it up."}],
            "stop_reason": "tool_use",
            "usage": {"server_tool_use": {"web_search_requests": 1}},
        }
        emails_later = {
            "content": [{"type": "tool_use", "id": "t1", "name": "send_email", "input": {"to": "a@example.com"}}],
            "stop_reason": "tool_use",
            "usage": {},
        }
        llm = MagicMock()
        llm.create_message = AsyncMock(side_effect=[searched, emails_later, _end_turn()])
        with _Harness() as h, \
                patch("orchestration.agent_loop.get_llm_client", return_value=llm), \
                patch("orchestration.agent_loop._resolve_persona", new=AsyncMock(return_value=None)), \
                patch("orchestration.agent_loop._record_search_usage"):
            async_to_sync(_run_sub_agent)(
                {"task": "research and email"}, dict(WHO), dict(self.AUTO_EMAIL), "system", _offer("send_email"),
            )

        self.assertEqual(llm.create_message.await_count, 3)
        h.executed.assert_not_called()


class DelegatedLengthLimitTests(SimpleTestCase):
    """A delegated run cut off at the output limit says so, and dispatches nothing."""

    def _run(self, response):
        llm = MagicMock()
        llm.create_message = AsyncMock(return_value=response)
        with _Harness() as h, \
                patch("orchestration.agent_loop.get_llm_client", return_value=llm), \
                patch("orchestration.agent_loop._resolve_persona", new=AsyncMock(return_value=None)):
            result = async_to_sync(_run_sub_agent)(
                {"task": "write a long file"}, dict(WHO), None, "system", _offer("get_weather"),
            )
        return result, h

    def test_a_cut_off_run_keeps_the_note_after_text_and_does_not_claim_a_refusal(self):
        result, h = self._run({
            "content": [{"type": "text", "text": "Here is the first part"}],
            "stop_reason": "max_tokens",
            "usage": {},
        })

        self.assertEqual(result["stopped_reason"], "length_limit")
        self.assertEqual(
            result["summary"],
            "Here is the first part\n"
            "My response was cut short by the length limit. "
            "Anything I was still writing did not run.",
        )
        self.assertNotIn("declined to continue", result["summary"])
        h.executed.assert_not_called()

    def test_a_tool_call_in_a_cut_off_run_is_not_dispatched(self):
        result, h = self._run({
            "content": [
                {"type": "text", "text": "Writing it now"},
                {"type": "tool_use", "id": "t1", "name": "get_weather", "input": {"city": "Nairobi"}},
            ],
            "stop_reason": "max_tokens",
            "usage": {},
        })

        self.assertEqual(result["stopped_reason"], "length_limit")
        self.assertNotIn("declined to continue", result["summary"])
        h.executed.assert_not_called()

    def test_a_converted_cut_off_tool_call_is_not_dispatched(self):
        from orchestration.llm_client import LLMClient

        converted = LLMClient()._openai_response_to_anthropic({
            "id": "m-truncated",
            "choices": [{
                "message": {
                    "content": "I will look it up",
                    "tool_calls": [
                        {
                            "id": "t1",
                            "function": {
                                "name": "get_weather",
                                "arguments": '{"city": "Nair',
                            },
                        },
                        {
                            "id": "t2",
                            "function": {
                                "name": "get_weather",
                                "arguments": '{"city": "Mombasa"}',
                            },
                        },
                    ],
                },
                "finish_reason": "length",
            }],
        })
        result, h = self._run(converted)

        self.assertEqual(result["stopped_reason"], "length_limit")
        self.assertIn(
            "My response was cut short by the length limit. "
            "Anything I was still writing did not run.",
            result["summary"],
        )
        h.executed.assert_not_called()
        h.receipt.assert_not_called()

    def test_a_cut_off_run_with_no_text_uses_the_same_note_as_the_main_loop(self):
        result, h = self._run({
            "content": [],
            "stop_reason": "max_tokens",
            "usage": {},
        })

        self.assertEqual(result["stopped_reason"], "length_limit")
        self.assertEqual(
            result["summary"],
            "My response was cut short by the length limit. "
            "Anything I was still writing did not run.",
        )
        h.executed.assert_not_called()


class DelegatedResultSerializationTests(SimpleTestCase):
    """The summary is sized on its serialised length, not its raw length."""

    def _result(self, summary, stopped_reason=None):
        result = {
            "status": "success",
            "stopped_reason": stopped_reason,
            "summary": summary,
            "tools_used": [],
            "iterations": 1,
            "tokens_used": 5,
            "tool_calls": 0,
        }
        if stopped_reason == "length_limit":
            result["stop_note"] = LENGTH_LIMIT_NOTE
        return result

    def _assert_serialised(self, summary, stopped_reason=None):
        serialised = _serialize_delegated_result(self._result(summary, stopped_reason))
        self.assertLessEqual(len(serialised), _MAX_RESULT_CHARS)
        parsed = json.loads(serialised)
        self.assertEqual(parsed["status"], "success")
        self.assertEqual(parsed["stopped_reason"], stopped_reason)
        self.assertIn("summary_truncated", parsed)
        cut = parsed["summary_truncated"]
        kept = parsed["summary"]
        self.assertEqual(cut["original_chars"], len(summary))
        self.assertEqual(cut["kept_chars"], len(kept))
        self.assertEqual(cut["dropped_chars"], len(summary) - len(kept))
        self.assertGreater(cut["kept_chars"], 0)
        self.assertTrue(summary.startswith(kept))
        return parsed

    def test_ascii_summary_is_shortened_with_correct_counts(self):
        self._assert_serialised("a" * 12000)

    def test_cjk_summaries_are_shortened_by_serialised_length(self):
        for count in (3000, 12000):
            with self.subTest(count=count):
                self._assert_serialised("漢" * count)

    def test_newline_summary_is_shortened_by_serialised_length(self):
        self._assert_serialised("\n" * 12000)

    def test_quote_heavy_code_is_shortened_by_serialised_length(self):
        self._assert_serialised('if x == "y": print("z")\n' * 300)

    def test_emoji_and_lone_surrogate_summaries_are_shortened_cleanly(self):
        for label, char in (("emoji", "😀"), ("lone-surrogate", "\ud800")):
            with self.subTest(kind=label):
                parsed = self._assert_serialised(char * 4000, "length_limit")
                self.assertEqual(parsed["stop_note"], LENGTH_LIMIT_NOTE)


class DelegatedScopedSerializationTests(SimpleTestCase):
    def test_scoped_delegate_result_keeps_stop_data(self):
        result = self._result()
        with patch(
            "orchestration.agent_loop._execute_with_timeout",
            new=AsyncMock(return_value=result),
        ), patch("orchestration.agent_loop._record_receipt", new=AsyncMock()), \
                patch("orchestration.agent_loop.record_event"):
            blocks, _ = async_to_sync(_execute_scoped_tool_calls)(
                [_call("delegate_task", {"task": "write"})], dict(WHO), None, [],
                offered={"delegate_task"},
            )

        content = blocks[0]["content"]
        parsed = json.loads(content)
        self.assertEqual(parsed["stopped_reason"], "length_limit")
        self.assertIn("summary_truncated", parsed)
        self.assertLessEqual(len(content), _MAX_RESULT_CHARS)

    @staticmethod
    def _result():
        return {
            "status": "success",
            "stopped_reason": "length_limit",
            "stop_note": LENGTH_LIMIT_NOTE,
            "summary": "漢" * 12000,
        }


class AliasReceiptTests(SimpleTestCase):
    def test_a_call_made_under_an_alias_is_receipted_as_the_action_it_ran(self):
        for alias in ("run_shell", "shell_command"):
            with self.subTest(alias=alias):
                writer = AsyncMock()
                with patch("orchestration.action_receipts.record_action_receipt", new=writer):
                    async_to_sync(agent_loop._record_receipt)(
                        alias, {"command": "ls"}, {"status": "success"}, WHO, basis="open_profile",
                    )
                writer.assert_awaited_once()
                self.assertEqual(writer.await_args.kwargs["action"], "run_command")
