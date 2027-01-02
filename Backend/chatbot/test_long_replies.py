"""A reply that our own budget or the hour cut off: what the person reads, and how it goes on (#491).

Everything is real but the provider and the tools: the socket, the runner, the loop, the model client, the pause in the
database and the saved reply.
"""
from __future__ import annotations

from django.test import override_settings

from chatbot.stream_v2_testkit import StreamV2TestCase
from orchestration.fake_provider import FakeDeepSeek, reply
from orchestration.llm_client import LLMClient
from orchestration.models import Turn

START = "The page starts here. "
END = "The page ends here."
PAGE = START + "More of the page. " * 40 + END
CALL = ("c1", "get_weather", {"city": "Nairobi " * 20})


@override_settings(
    KAZI_TOKEN_STREAMING=True, AGENT_TURN_TOKEN_BUDGET=10_000, AGENT_TURN_TOKEN_BUDGET_MAX=60_000,
    LLM_TOKEN_QUOTA_ENABLED=True, LLM_TOKEN_LIMIT_PER_USER_PER_HOUR=200_000,
)
class CutOffByOurOwnLimitTests(StreamV2TestCase):
    validate_v2_frames = True

    def _say(self, text):
        """Send one message and wait for its run to end. Returns the turn."""
        async def scenario():
            comm, _ = await self._connect(hello=True)
            asked = len(self.provider.requests)
            await self._send(comm, text)
            self.assertTrue(await self._wait_for(lambda: len(self.provider.requests) > asked))
            self.assertTrue(await self._wait_for(
                lambda: not Turn.objects.filter(state__in=("queued", "running", "committing")).exists(),
            ))
            await self.runner.drain(timeout=15)
            await self._drain(comm)
        self._run(scenario())
        return Turn.objects.order_by("-created_at").first()

    def _provider(self, *script):
        self.provider = FakeDeepSeek(*script).plugged_in(self)
        return self.provider

    def _all_saved(self):
        return "\n".join(self._kazi_texts())

    def _assert_valid(self, request):
        """What a provider refuses: a call without its result, or an answer as the last message."""
        messages = request["messages"]
        calls = [call["id"] for message in messages for call in message.get("tool_calls") or []]
        results = [message["tool_call_id"] for message in messages if message["role"] == "tool"]
        self.assertEqual(calls, results)
        self.assertNotEqual(messages[-1]["role"], "assistant")

    def test_a_page_cut_off_by_the_budget_pauses_and_goes_on_after_more_budget(self):
        provider = self._provider(
            reply(PAGE, tokens=12_000, thinking=0), reply("And the rest. " + END, tokens=3_000, thinking=0, prompt=11_100),
        )
        turn = self._say("@kazi write the page")
        self.assertEqual(provider.requests[0]["max_tokens"], 10_000)
        self.assertEqual((turn.state, turn.pause_kind), ("paused", "budget"))
        shown = self._all_saved()
        self.assertIn(START.strip(), shown)
        self.assertNotIn(END, shown)
        self.assertLess(shown.index(START.strip()), shown.index("My reply was cut off here."))
        self.assertIn("Reply **more budget**", shown)

        self._say("@kazi more budget")
        turn.refresh_from_db()
        self.assertEqual(turn.state, "completed")
        [_, second] = provider.requests
        self._assert_valid(second)
        cut, note = second["messages"][-2:]
        self.assertEqual(cut["role"], "assistant")
        self.assertTrue(cut["content"].startswith(START))
        self.assertIn("your last reply was cut off", note["content"])
        saved = self._all_saved()
        self.assertIn(START.strip(), saved)
        self.assertIn(END, saved)

    def test_what_kazi_says_after_half_a_code_block_is_not_inside_it(self):
        provider = self._provider(
            reply("```html\n" + PAGE, tokens=12_000, thinking=0), reply(END, thinking=0, prompt=11_100),
        )
        self._say("@kazi write the page")
        code, after = self._all_saved().split("```html\n")[1].split("\n```\n")
        self.assertIn(START.strip(), code)
        self.assertNotIn("cut off", code)
        self.assertIn("My reply was cut off here.", after)
        self.assertIn("Reply **more budget**", after)

        self._say("@kazi more budget")
        # The model gets its own words back, without the end that we added.
        self.assertEqual(provider.requests[1]["messages"][-2]["content"].count("```"), 1)

    def test_a_call_cut_off_by_the_budget_does_not_run_and_is_written_again(self):
        provider = self._provider(
            reply(tool=CALL, tokens=12_000, thinking=0), reply(tool=CALL, tokens=500, thinking=0, prompt=1_100),
            reply(END, thinking=0, prompt=1_700),
        )
        turn = self._say("@kazi write the page")
        self.assertEqual((turn.state, turn.pause_kind), ("paused", "budget"))
        self.execute_tool.assert_not_awaited()
        self.assertIn("That step did not run.", self._all_saved())

        self._say("@kazi more budget")
        turn.refresh_from_db()
        self.assertEqual(turn.state, "completed")
        for request in provider.requests[1:]:
            self._assert_valid(request)
        self.assertNotIn("tool_calls", str(provider.requests[1]["messages"]))
        self.assertIn("write it again in full", provider.requests[1]["messages"][-1]["content"])
        self.assertEqual(self.execute_tool.await_count, 1)

    def test_a_page_cut_off_by_the_hour_pauses_for_the_hour_and_goes_on(self):
        LLMClient().record_work_tokens(195_000, self.user.id)
        provider = self._provider(
            reply(PAGE, tokens=12_000, thinking=0), reply("And the rest. " + END, tokens=3_000, thinking=0, prompt=6_100),
        )
        turn = self._say("@kazi write the page")
        self.assertEqual(provider.requests[0]["max_tokens"], 5_000)
        self.assertEqual((turn.state, turn.pause_kind), ("paused", "quota"))
        shown = self._all_saved()
        self.assertLess(shown.index("My reply was cut off here."), shown.index("this hour's token limit"))

        with override_settings(LLM_TOKEN_LIMIT_PER_USER_PER_HOUR=400_000):  # the hour has room again
            self._say("@kazi continue")
        turn.refresh_from_db()
        self.assertEqual(turn.state, "completed")
        self._assert_valid(provider.requests[1])
        self.assertIn(END, self._all_saved())

    @override_settings(AGENT_TURN_TOKEN_BUDGET_MAX=10_000)
    def test_at_the_highest_budget_the_turn_ends_and_says_so(self):
        provider = self._provider(reply(PAGE, tokens=12_000, thinking=0))
        turn = self._say("@kazi write the page")
        self.assertEqual(len(provider.requests), 1)
        self.assertEqual((turn.state, turn.end_reason), ("failed", "budget"))  # as when the budget runs out between calls
        shown = self._all_saved()
        self.assertIn(START.strip(), shown)
        self.assertIn("My reply was cut off here.", shown)
        self.assertIn("I've used the maximum budget for this turn", shown)
        self.assertNotIn("more budget**", shown)

    def test_a_provider_that_reports_too_little_cannot_make_the_turn_go_on_by_itself(self):
        provider = self._provider(reply(PAGE, tokens=12_000), reply("never asked for"))
        under_reports = provider.answer

        def answer(request):
            response = under_reports(request)
            response._content = response.content.replace(b'"completion_tokens": 10000', b'"completion_tokens": 900')
            return response
        provider.answer = answer
        turn = self._say("@kazi write the page")
        self.assertEqual(len(provider.requests), 1)
        self.assertEqual((turn.state, turn.pause_kind), ("paused", "budget"))
