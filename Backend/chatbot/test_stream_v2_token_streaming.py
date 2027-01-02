"""Replies show up as the model writes them (#217b-2).

Everything is real but the model and the tools: the socket, the consumer, the
turn runner, the loop, the coordinator, both wire formats and the saved row.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from asgiref.sync import sync_to_async
from channels.layers import get_channel_layer
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from chatbot import stream_reducer as reducer
from chatbot.models import Member
from chatbot.stream_protocol import TurnEventSink
from chatbot.stream_schema import validate_frame
from chatbot.stream_v2_testkit import (
    TERMINAL_TYPES,
    StreamV2TestCase,
    _response,
    _text,
    _tool,
)
from chatbot.test_stream_contract import StreamContractTests
from orchestration import agent_loop, coordinator
from orchestration.agent_loop import (
    AGENT_TAINT_KEY,
    DAILY_SEARCH_LIMIT,
    AgentEvent,
    get_remaining_searches,
)
from orchestration.coordinator import STOP_CUT_REPLY_LINE, STOP_ENDED_REPLY_LINE
from orchestration.llm_client import TokenQuotaExceeded
from orchestration.models import Turn
from orchestration.turns import get_paused_turn

SECRET = "sk-" + "ant-" + "Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8Qr9St0"


async def _out_of_quota():
    raise TokenQuotaExceeded(600)


@override_settings(KAZI_TOKEN_STREAMING=True)
class StreamContractWhileStreamingTests(StreamContractTests):
    """Reconnects, resumes and races hold when the text arrives in pieces."""


@override_settings(KAZI_TOKEN_STREAMING=True)
class TokenStreamingTests(StreamV2TestCase):
    validate_v2_frames = True

    def setUp(self):
        super().setUp()
        # A long reply queues more frames than the default test layer holds.
        layer = get_channel_layer()
        self.addCleanup(setattr, layer, "capacity", layer.capacity)
        layer.capacity = 10000

    # ---- driving one turn ------------------------------------------------

    async def _turn(self, message="@kazi hello", *, hello=True, during=None):
        """Send one message and return everything until its turn has ended."""
        comm, _ = await self._connect(hello=hello)
        before = await sync_to_async(
            lambda: set(Turn.objects.values_list("pk", flat=True)),
        )()
        await self._send(comm, message)
        if during is not None:
            await during(comm)
        self.assertTrue(await self._wait_for(
            lambda: Turn.objects.exclude(pk__in=before).exclude(
                state__in=("queued", "running", "committing"),
            ).exists(),
        ))
        await self.runner.drain(timeout=15)
        frames = await self._drain(comm)
        turn = await sync_to_async(
            lambda: Turn.objects.exclude(pk__in=before).get(),
        )()
        return SimpleNamespace(
            comm=comm, turn=turn, frames=frames,
            v2=self._turn_frames(frames, turn_id=turn.pk),
            v1=[f for f in frames if f.get("command")],
        )

    @staticmethod
    def _state(frames):
        state = reducer.empty_state()
        for frame in frames:
            state = reducer.reduce(state, frame)
        return state

    @staticmethod
    def _v1_text(frames):
        return "".join(
            f["chunk"] for f in frames
            if f["command"] == "ai_stream" and not f["is_final"]
        )

    @staticmethod
    def _shown(frames):
        return "".join(f["text"] for f in frames if f.get("type") == "text.delta")

    async def _wait_until_shown(self, comm, text):
        """Wait for the socket to have been sent ``text``, leaving it unread."""
        for _ in range(250):
            queued = [
                json.loads(item["text"]) for item in list(comm.output_queue._queue)
                if item.get("text")
            ]
            if text in self._shown(queued):
                return
            await asyncio.sleep(0.02)
        self.fail(f"{text!r} was never shown")

    def _saved(self, turn):
        texts = self._turn_reply_texts(turn.pk)
        self.assertEqual(len(texts), 1, texts)
        return texts[0]

    def _cut_after(self, word):
        """Wait, when the model has written ``word``, until the test says go."""
        gate = SimpleNamespace(reached=asyncio.Event(), go=asyncio.Event())
        written = []

        async def between(_index, event):
            if word in "".join(written):
                gate.reached.set()
                await gate.go.wait()
            written.append(event.get("text") or "")

        self.llm.between = between
        return gate

    def test_an_address_streams_as_it_is_saved_alone_and_in_a_shared_room(self):
        said = f"I wrote to ann@example.com and rang 0712 345 678. Key {SECRET} is set."
        alone = said.replace(SECRET, "[REDACTED SECRET]")
        shared = alone.replace("ann@example.com", "[REDACTED EMAIL]").replace("0712 345 678", "[REDACTED PHONE]")
        other = get_user_model().objects.create_user(username="juma", password="pw")  # nosec B106 - test fixture

        def joins():
            self.room.participants.add(Member.objects.get(User=other))

        def account_closes():
            get_user_model().objects.filter(pk=other.pk).update(is_active=False)

        for before, expected in ((None, alone), (joins, shared), (account_closes, alone)):
            with self.subTest(before=before):
                if before:
                    before()
                self.llm.queue(_response([_text(said)]))
                ran = self._run(self._turn())
                self.assertEqual(self._shown(ran.v2), expected)
                self.assertEqual(self._saved(ran.turn), expected)
                self.assertNotIn(SECRET, json.dumps(ran.frames))

    # ---- what a tool turn looks like -------------------------------------

    def _queue_tool_turn(self):
        self.llm.queue(
            _response(
                [_text("Let me check."), _tool("c1", "get_weather", {"city": "Paris"})],
                stop_reason="tool_use",
            ),
            _response([_text("It is 22C in Paris.")]),
        )

    def test_text_arrives_unlabelled_and_is_named_before_the_tool_starts(self):
        self._queue_tool_turn()
        seen = self._run(self._turn())

        started = [f for f in seen.v2 if f["type"] == "part.started"]
        self.assertEqual([f["channel"] for f in started], ["pending", "pending"])
        ended = {
            f["part_id"]: f for f in seen.v2
            if f["type"] == "part.ended" and "channel" in f
        }
        self.assertEqual(
            [ended[f["part_id"]]["channel"] for f in started],
            ["narration", "answer"],
        )
        order = [f["type"] for f in seen.v2]
        self.assertLess(order.index("part.ended"), order.index("tool.started"))
        state = self._state(seen.v2)
        self.assertEqual(reducer.narration_text(state, seen.turn.pk), "Let me check.")
        self.assertEqual(reducer.answer_text(state, seen.turn.pk), "It is 22C in Paris.")
        self.assertEqual(reducer.pending_text(state, seen.turn.pk), "")
        self.assertEqual(self._saved(seen.turn), "It is 22C in Paris.")

    def test_todays_page_gets_a_blank_line_after_the_narration(self):
        self._queue_tool_turn()
        seen = self._run(self._turn(hello=False))
        self.assertEqual(
            self._v1_text(seen.v1), "Let me check.\n\nIt is 22C in Paris.",
        )

    def test_the_same_turn_ends_the_same_with_streaming_off(self):
        outcomes = []
        for streaming in (True, False):
            with override_settings(KAZI_TOKEN_STREAMING=streaming):
                self.llm.calls.clear()
                self._queue_tool_turn()
                seen = self._run(self._turn())
            state = self._state(seen.v2)
            outcomes.append({
                "state": seen.turn.state, "reason": seen.turn.end_reason,
                "partial": seen.turn.partial, "saved": self._saved(seen.turn),
                "answer": reducer.answer_text(state, seen.turn.pk),
                "narration": reducer.narration_text(state, seen.turn.pk),
                "terminal": [f["type"] for f in seen.v2 if f["type"] in TERMINAL_TYPES],
                "to_model": [m for m in self.llm.calls[1]["messages"][-2:]],
            })
        self.assertEqual(outcomes[0], outcomes[1])

    def test_a_reply_with_only_narration_still_saves_the_last_of_it(self):
        self.llm.queue(
            _response(
                [_text("First I look."), _tool("c1", "get_weather", {"city": "Paris"})],
                stop_reason="tool_use",
            ),
            _response(
                [_text("Then I look again."), _tool("c2", "get_weather", {"city": "Rome"})],
                stop_reason="tool_use",
            ),
            _response([]),
        )
        seen = self._run(self._turn())
        self.assertEqual(self._saved(seen.turn), "Then I look again.")

    # ---- pace ------------------------------------------------------------

    def test_both_pages_get_at_most_one_piece_per_window(self):
        words = " ".join(f"word{n}" for n in range(100))
        self.llm.piece_size = 7

        async def between(_index, _event):
            await asyncio.sleep(0.02)

        self.llm.between = between
        self.llm.queue(_response([_text(words)]))

        async def scenario():
            page, _ = await self._connect(hello=False)
            start = time.monotonic()
            seen = await self._turn()
            return seen, time.monotonic() - start, await self._drain(page)

        seen, seconds, page = self._run(scenario())
        limit = seconds / 0.08 + 2
        deltas = [f for f in seen.v2 if f["type"] == "text.delta"]
        chunks = [
            f for f in page if f.get("command") == "ai_stream" and f["chunk"]
        ]
        for kind, pieces in (("v2", deltas), ("v1", chunks)):
            with self.subTest(kind=kind):
                self.assertGreaterEqual(len(pieces), 10)
                self.assertLessEqual(len(pieces), limit)
        self.assertEqual("".join(f["text"] for f in deltas), words)
        self.assertEqual("".join(f["chunk"] for f in chunks), words)

    # ---- secrets ---------------------------------------------------------

    def test_a_secret_written_in_pieces_never_leaves_the_server(self):
        self.llm.queue(_response([_text(f"The key is {SECRET} so keep it safe.")]))

        async def between(_index, _event):
            await asyncio.sleep(0.03)

        self.llm.between = between

        async def scenario():
            page, _ = await self._connect(hello=False)
            return await self._turn(), await self._drain(page)

        seen, page = self._run(scenario())
        for size in range(8, len(SECRET), 5):
            self.assertNotIn(SECRET[:size], json.dumps(seen.frames + page))
        expected = "The key is [REDACTED SECRET] so keep it safe."
        self.assertEqual(self._saved(seen.turn), expected)
        self.assertEqual(
            "".join(f["text"] for f in seen.v2 if f["type"] == "text.delta"), expected,
        )
        self.assertEqual(self._v1_text([f for f in page if f.get("command")]), expected)

    # ---- stop ------------------------------------------------------------

    def _stop_mid_reply(self):
        self.llm.queue(_response([_text("The capital of France is Paris, and more.")]))
        gate = self._cut_after("Paris")
        timing = {}

        async def during(comm):
            await asyncio.wait_for(gate.reached.wait(), timeout=5)
            await self._wait_until_shown(comm, "The capital of France is")
            turn = await sync_to_async(lambda: Turn.objects.get(state="running"))()
            start = time.monotonic()
            await comm.send_json_to({"type": "turn.cancel", "turn_id": str(turn.pk)})
            # The provider stays silent: only the stop can end this turn.
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(pk=turn.pk, state="cancelled").exists(),
            ))
            timing["seconds"] = time.monotonic() - start

        return during, timing

    def test_a_stop_while_the_reply_is_written_ends_the_turn_in_a_second(self):
        during, timing = self._stop_mid_reply()
        with patch.object(self.llm, "record_work_tokens") as charged:
            seen = self._run(self._turn(during=during))

        self.assertLess(timing["seconds"], 1.5)
        self.assertEqual((seen.turn.state, seen.turn.partial), ("cancelled", True))
        terminals = [f for f in seen.v2 if f["type"] in TERMINAL_TYPES]
        self.assertEqual(
            [(f["type"], f.get("reason")) for f in terminals],
            [("turn.cancelled", "user_cancel")],
        )
        # "Paris," is unfinished, so it was held back and is gone.
        shown = "The capital of France is"
        self.assertEqual(self._shown(seen.v2).rstrip(), shown)
        self.assertEqual(self._saved(seen.turn), shown + STOP_CUT_REPLY_LINE)
        self.assertNotIn(STOP_ENDED_REPLY_LINE.strip(), json.dumps(seen.frames))
        closed = [f for f in seen.v2 if f["type"] == "part.ended" and "channel" in f]
        self.assertEqual([f["channel"] for f in closed], ["narration"])
        # The provider sent no usage, so what it wrote is charged by length.
        charged.assert_called_once()
        self.assertGreater(charged.call_args.args[0], 0)
        self.assertEqual(charged.call_args.args[1], self.user.id)

    def test_a_stop_mid_reply_shows_the_new_stop_notice(self):
        from chatbot.history import decrypt_stored
        from chatbot.models import Message

        during, _timing = self._stop_mid_reply()
        seen = self._run(self._turn(during=during))
        notices = []
        for message in Message.objects.filter(
            member__User__username="kazi",
        ):
            content, payload = decrypt_stored(self.room, message)
            if (payload or {}).get("origin") == "turn_notice":
                notices.append(content)
        self.assertIn(
            "Stopped: nothing after this will start, and a step already "
            "running may still finish.",
            notices,
        )
        self.assertEqual(seen.turn.state, "cancelled")

    def test_a_reply_that_was_stopped_is_not_told_to_the_model_as_its_answer(self):
        during, _timing = self._stop_mid_reply()

        async def scenario():
            await self._turn(during=during)
            self.llm.between = None
            self.llm.queue(_response([_text("Hi again.")]))
            await self._turn("@kazi and now?")

        self._run(scenario())
        told = json.dumps([
            m for m in self.llm.calls[-1]["messages"] if m["role"] == "assistant"
        ])
        self.assertNotIn("capital of France", told)

    # ---- a provider that breaks ------------------------------------------

    def test_an_error_mid_reply_fails_the_turn_and_keeps_what_was_shown(self):
        self.llm.queue(_response([_text("The capital of France is Paris, and more.")]))
        written = []

        async def between(_index, event):
            if "Paris" in "".join(written):
                await asyncio.sleep(0.3)
                raise RuntimeError("API error: 529 {'host': 'internal-host-17'}")
            written.append(event.get("text") or "")

        self.llm.between = between
        with patch.object(self.llm, "record_work_tokens") as charged:
            seen = self._run(self._turn())

        terminals = [f for f in seen.v2 if f["type"] in TERMINAL_TYPES]
        self.assertEqual(
            [(f["type"], f.get("reason_code"), f.get("partial")) for f in terminals],
            [("turn.failed", "error", True)],
        )
        closed = [f for f in seen.v2 if f["type"] == "part.ended" and "channel" in f]
        self.assertEqual([f["channel"] for f in closed], ["narration"])
        saved = self._saved(seen.turn)
        self.assertTrue(saved.startswith("The capital of France is\n\n"), saved)
        self.assertIn("(HTTP 529)", saved)
        self.assertNotIn("internal-host-17", saved + json.dumps(seen.frames))
        charged.assert_called_once()

    def test_a_notice_after_a_cut_reply_keeps_its_own_paragraph(self):
        async def boom():
            raise RuntimeError("API error: 529")

        saved = {}
        for streaming in (True, False):
            self.llm.between = None
            self.llm.queue(_response(
                [_tool("e1", "send_email", {"to": "a@b.c", "body": "hi"})],
                stop_reason="tool_use",
            ))
            if streaming:
                self.llm.queue(_response([_text("The capital of France is Paris, and more.")]))
            else:
                self.llm.queue(boom)

            async def scenario(streaming=streaming):
                await self._turn("@kazi send it")
                if streaming:
                    gate = self._cut_after("Paris")
                    real = self.llm.between

                    async def between(index, event):
                        if gate.reached.is_set():
                            await boom()
                        gate.go.set()
                        await real(index, event)

                    self.llm.between = between
                return await self._turn("@kazi what is the capital of france")

            with override_settings(KAZI_TOKEN_STREAMING=streaming):
                seen = self._run(scenario())
            self.assertEqual(seen.turn.state, "failed")
            saved[streaming] = self._saved(seen.turn)
            self._run(sync_to_async(Turn.objects.all().delete)())
            cache.clear()
        note = "Please try again."
        for streaming, text in saved.items():
            with self.subTest(streaming=streaming):
                self.assertIn(note + "\n\nI'd like to", text)

    # ---- the provider's own web search -----------------------------------

    def _search_reply(self):
        return _response([
            {"type": "server_tool_use", "id": "srv1", "name": "web_search",
             "input": {"query": "paris"}},
            _text("The page says that Paris is warm."),
        ])

    def _assert_the_search_counted(self, turn):
        self.assertTrue(cache.get(AGENT_TAINT_KEY.format(room_id=self.room.id)))
        self.assertEqual(
            get_remaining_searches(self.user.id), DAILY_SEARCH_LIMIT - 1,
        )
        self.assertEqual(turn.server_tool_uses, 1)

    def test_a_search_counts_when_the_reply_after_it_is_stopped(self):
        self.llm.queue(self._search_reply())
        gate = self._cut_after("Paris")

        async def during(comm):
            await asyncio.wait_for(gate.reached.wait(), timeout=5)
            await self._wait_until_shown(comm, "The page says")
            turn = await sync_to_async(lambda: Turn.objects.get(state="running"))()
            await comm.send_json_to({"type": "turn.cancel", "turn_id": str(turn.pk)})

        seen = self._run(self._turn(during=during))
        self.assertEqual(seen.turn.state, "cancelled")
        self._assert_the_search_counted(seen.turn)

    def test_a_search_counts_when_the_provider_breaks_after_it(self):
        self.llm.queue(self._search_reply())
        written = []

        async def between(_index, event):
            if "Paris" in "".join(written):
                raise RuntimeError("API error: 529")
            written.append(event.get("text") or "")

        self.llm.between = between
        seen = self._run(self._turn())
        self.assertEqual(seen.turn.state, "failed")
        self._assert_the_search_counted(seen.turn)

    # ---- shutdown while a piece is being sent ----------------------------

    def _shut_down_mid_send(self, start=None, say="@kazi hello"):
        """End the server while a piece of a reply is on its way out.

        Returns the run that was going, and whether the provider was closed by
        the time it had ended, not some moments later when Python collects it.
        """
        sending = asyncio.Event()
        closed, at_the_end = [], []
        real_stream, real_pace = self.llm.stream_message, TurnEventSink._pace_text

        async def stream_message(**kwargs):
            try:
                async with contextlib.aclosing(real_stream(**kwargs)) as events:
                    async for event in events:
                        yield event
                        await asyncio.sleep(0)
            finally:
                closed.append(True)

        async def pace(sink, event, turn_id):
            if "Ready" in (event.text or ""):
                sending.set()
                await asyncio.sleep(30)
            return await real_pace(sink, event, turn_id)

        def watched(name):
            real_run = getattr(coordinator, name)

            async def run(**kwargs):
                events = real_run(**kwargs)
                try:
                    async for event in events:
                        yield event
                finally:
                    await events.aclose()
                    at_the_end.append((name, bool(closed)))

            return patch.object(coordinator, name, run)

        async def scenario():
            comm, _ = await self._connect(hello=True)
            if start is not None:
                await start(comm)
                await self.runner.drain(timeout=10)
                await self._drain(comm)
            self.llm.queue(_response([_text("Ready now. " + "word " * 500)]))
            closed.clear()
            at_the_end.clear()
            with patch.object(TurnEventSink, "_pace_text", new=pace):
                await self._send(comm, say)
                await asyncio.wait_for(sending.wait(), timeout=8)
                self.assertEqual(closed, [])
                await self.runner.shutdown(grace_seconds=0)
            ended = list(at_the_end)
            return ended, await self._drain(comm)

        self.llm.stream_message = stream_message
        for name in (
            "run_agent_loop", "resume_after_confirmation", "resume_after_expiry",
            "resume_after_quota", "resume_with_more_budget",
        ):
            watch = watched(name)
            watch.start()
            self.addCleanup(watch.stop)
        with self.assertNoLogs("orchestration.agent_loop", level="ERROR"):
            return self._run(scenario())

    def test_a_shutdown_mid_send_closes_the_provider_and_names_the_text_narration(self):
        closed, frames = self._shut_down_mid_send()
        self.assertEqual(closed, [("run_agent_loop", True)])
        v2 = self._turn_frames(frames)
        self.assertEqual(
            [f["reason_code"] for f in v2 if f["type"] == "turn.failed"], ["shutdown"],
        )

    def test_a_shutdown_mid_reply_never_calls_the_half_reply_an_answer(self):
        self.llm.queue(_response([_text("The capital of France is Paris, and more.")]))
        gate = self._cut_after("Paris")

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi hello")
            await asyncio.wait_for(gate.reached.wait(), timeout=5)
            await self._wait_until_shown(comm, "The capital of France is")
            await self.runner.shutdown(grace_seconds=0)
            return self._turn_frames(await self._drain(comm))

        v2 = self._run(scenario())
        self.assertEqual(
            [(f["type"], f.get("channel"), f.get("partial")) for f in v2[-2:]],
            [("part.ended", "narration", None), ("turn.failed", None, True)],
        )
        state = self._state(v2)
        self.assertEqual(reducer.answer_text(state, v2[0]["turn_id"]), "")

    def test_a_shutdown_mid_reply_still_counts_the_search_and_the_work(self):
        self.llm.queue(self._search_reply())
        gate = self._cut_after("Paris")

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi hello")
            await asyncio.wait_for(gate.reached.wait(), timeout=5)
            await self._wait_until_shown(comm, "The page says")
            await self.runner.shutdown(grace_seconds=0)
            return self._turn_frames(await self._drain(comm))

        with patch.object(self.llm, "record_work_tokens") as charged:
            v2 = self._run(scenario())
        self.assertEqual(v2[-1]["type"], "turn.failed")
        # What the page has seen came from the web, so the next turn must know.
        self.assertTrue(cache.get(AGENT_TAINT_KEY.format(room_id=self.room.id)))
        self.assertEqual(
            get_remaining_searches(self.user.id), DAILY_SEARCH_LIMIT - 1,
        )
        charged.assert_called_once()
        self.assertGreater(charged.call_args.args[0], 0)

    def test_a_shutdown_while_the_step_ending_is_sent_still_counts_it(self):
        # The whole response is in and its text is on screen; the server stops
        # while the loop hands over the ending of that text.
        searched = self._search_reply()
        searched["usage"] = {
            "input_tokens": 10, "output_tokens": 5,
            "server_tool_use": {"web_search_requests": 1},
        }
        self.llm.queue(searched)
        ending = asyncio.Event()
        real_emit = TurnEventSink.emit

        async def emit(sink, event):
            if event.kind == "part_end":
                ending.set()
                await asyncio.sleep(30)
            return await real_emit(sink, event)

        async def scenario():
            comm, _ = await self._connect(hello=True)
            with patch.object(TurnEventSink, "emit", new=emit):
                await self._send(comm, "@kazi hello")
                await asyncio.wait_for(ending.wait(), timeout=5)
                await self._wait_until_shown(comm, "Paris is warm")
                await self.runner.shutdown(grace_seconds=0)
            return self._turn_frames(await self._drain(comm))

        with patch.object(self.llm, "record_work_tokens") as charged:
            v2 = self._run(scenario())
        self.assertEqual(v2[-1]["type"], "turn.failed")
        self.assertTrue(cache.get(AGENT_TAINT_KEY.format(room_id=self.room.id)))
        self.assertEqual(
            get_remaining_searches(self.user.id), DAILY_SEARCH_LIMIT - 1,
        )
        charged.assert_called_once()
        self.assertGreater(charged.call_args.args[0], 0)

    def _paused_by(self, *responses):
        async def start(comm):
            self.llm.queue(*responses)
            await self._send(comm, "@kazi start")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="paused").exists(),
            ))
        return start

    _EMAIL = staticmethod(lambda: _response(
        [_tool("e1", "send_email", {"to": "a@b.c", "body": "hi"})],
        stop_reason="tool_use",
    ))

    def test_a_shutdown_mid_send_closes_the_provider_after_an_approval(self):
        self.assertEqual(
            self._shut_down_mid_send(self._paused_by(self._EMAIL()), "@kazi yes")[0],
            [("resume_after_confirmation", True)],
        )

    def test_a_shutdown_mid_send_closes_the_provider_after_more_budget(self):
        start = self._paused_by(_response(
            [_tool("b1", "request_more_budget", {"reason": "more"})],
            stop_reason="tool_use",
        ))
        self.assertEqual(
            self._shut_down_mid_send(start, "@kazi continue")[0],
            [("resume_with_more_budget", True)],
        )

    def test_a_shutdown_mid_send_closes_the_provider_after_the_hourly_limit(self):
        start = self._paused_by(_out_of_quota)
        with patch(
            "orchestration.coordinator._quota_resume_still_blocked",
            new=AsyncMock(return_value=None),
        ):
            self.assertEqual(
                self._shut_down_mid_send(start, "@kazi continue")[0],
                [("resume_after_quota", True)],
            )

    def test_the_run_that_answers_an_expired_pause_closes_with_its_reader(self):
        closed = []

        async def run(**kwargs):
            self.assertTrue(kwargs["expired_pending"])
            try:
                yield AgentEvent("text", {"text": "Ready"})
                yield AgentEvent("done", {})
            finally:
                closed.append(True)

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._paused_by(self._EMAIL())(comm)
            await self.runner.drain(timeout=10)
            await sync_to_async(Turn.objects.filter(state="paused").update)(
                pause_expires_at=timezone.now() - timedelta(minutes=1),
            )
            await sync_to_async(get_paused_turn)(self.room.id, self.user.id)
            events = agent_loop.resume_after_expiry(context={
                "room_id": self.room.id, "user_id": self.user.id,
            })
            async for event in events:
                if event.kind == "text":
                    break
            self.assertEqual(closed, [])
            await events.aclose()
            return list(closed)

        with patch.object(agent_loop, "run_agent_loop", run):
            self.assertEqual(self._run(scenario()), [True])

    # ---- what must not change --------------------------------------------

    def _ending_of(self, streaming, responses):
        self.llm.queue(*responses)

        async def scenario():
            page, _ = await self._connect(hello=False)
            return await self._turn(), await self._drain(page)

        with override_settings(KAZI_TOKEN_STREAMING=streaming):
            seen, page = self._run(scenario())
        approval = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}|approval id [0-9a-f]{8}")
        outcome = {
            "turn": (
                seen.turn.state, seen.turn.end_reason, seen.turn.pause_kind,
                seen.turn.partial,
            ),
            "saved": self._turn_reply_texts(seen.turn.pk),
            "v1": self._v1_text([f for f in page if f.get("command")]),
            "v2": [f["type"] for f in seen.v2 if f["type"] != "text.delta"],
        }
        self._run(sync_to_async(Turn.objects.all().delete)())
        cache.clear()
        return json.loads(approval.sub("ID", json.dumps(outcome)))

    def test_every_kind_of_ending_is_the_same_with_streaming_off(self):
        tool = [_text("Let me look."), _tool("c1", "get_weather", {"city": "Paris"})]
        endings = {
            "hourly limit": ("paused", lambda: [
                _response(tool, stop_reason="tool_use"), _out_of_quota,
            ]),
            "length": ("failed", lambda: [
                _response([_text("A long answ")], stop_reason="max_tokens"),
            ]),
            "refusal": ("completed", lambda: [
                _response([_text("I cannot.")], stop_reason="refusal"),
            ]),
            "more budget": ("paused", lambda: [_response(
                [_text("I need more."),
                 _tool("b1", "request_more_budget", {"reason": "more"})],
                stop_reason="tool_use",
            )]),
            "approval": ("paused", lambda: [_response(
                [_text("I will send it."),
                 _tool("e1", "send_email", {"to": "a@b.c", "body": "hi"})],
                stop_reason="tool_use",
            )]),
            "pause_turn": ("completed", lambda: [
                _response([_text("Searching. ")], stop_reason="pause_turn"),
                _response([_text("Found it.")]),
            ]),
        }
        for name, (state, responses) in endings.items():
            with self.subTest(ending=name):
                on = self._ending_of(True, responses())
                self.assertEqual(on["turn"][0], state)
                self.assertEqual(on, self._ending_of(False, responses()))

    def test_a_sub_agent_still_answers_whole(self):
        streamed = []
        real = self.llm.stream_message

        def stream_message(**kwargs):
            streamed.append(kwargs)
            return real(**kwargs)

        self.llm.stream_message = stream_message
        self.llm.queue(
            _response(
                [_tool("d1", "delegate_task", {"task": "look it up", "prompt": "look it up"})],
                stop_reason="tool_use",
            ),
            _response([_text("Found it.")]),
            _response([_text("All done.")]),
        )
        with patch(
            "orchestration.agent_loop.update_memory_state_batch", new=AsyncMock(),
        ):
            seen = self._run(self._turn())
        self.assertEqual(self._saved(seen.turn), "All done.")
        # Its stream is read, so that it can be stopped (#491). The main turn gets the whole, the person no piece.
        self.assertIn("Found it.", str(self.llm.calls[2]["messages"]))
        self.assertNotIn("Found it.", self._shown(seen.v2))
        self.assertEqual(len(self.llm.calls), 3)
        self.assertEqual([call.get("unseen", False) for call in streamed], [False, True, False])

    def test_every_frame_of_a_streamed_turn_fits_the_contract(self):
        self._queue_tool_turn()
        seen = self._run(self._turn())
        for frame in seen.v2:
            self.assertEqual(validate_frame(frame), [], frame)
