"""Round-2 additions (217a-2b-4 r2), appended to the 2b-4 suite.

Kept in the same module so the ledger's suites and CI's discovery see them.
"""
from __future__ import annotations

import json
import time
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

from asgiref.sync import async_to_sync, sync_to_async
from channels.layers import get_channel_layer
from django.test import SimpleTestCase
from django.utils import timezone

from chatbot.models import Message
from chatbot.stream_protocol import (
    GroupStreamTransport,
    TurnEvent,
    V2Adapter,
    build_stream_sink,
    delegated_pairs,
    provider_search_pair,
    tool_summary,
)
from chatbot.stream_v2_testkit import TERMINAL_TYPES, _response, _text, _tool
from chatbot.test_stream_v2_tool_ledger import (
    ToolLedgerTestCase,
    _search_usage,
    _tool_frames,
)
from orchestration.agent_loop import AgentEvent
from orchestration.coordinator import OrchestrationCoordinator
from orchestration.models import Turn, TurnToolCall
from orchestration.tool_calls import record_from_event
from orchestration import turn_leases


class NotRunLedgerTests(ToolLedgerTestCase):
    """Every call the coordinator records as not run gets its line on v2."""

    async def _paused(self, comm, before=None):
        self.llm.queue(_response(
            [_tool("h1", "send_email", {"to": "a@b.c", "body": "hi"})],
            stop_reason="tool_use",
        ))
        await self._send(comm, "@kazi send it")
        if before is None:
            before = set()
        self.assertTrue(await self._wait_for(
            lambda: Turn.objects.exclude(pk__in=before).filter(
                state="paused",
            ).exists(),
        ))
        await self.runner.drain(timeout=15)
        await self._drain(comm)
        return await sync_to_async(
            lambda: Turn.objects.exclude(pk__in=before).filter(
                state="paused",
            ).get(),
        )()

    async def _ended(self, comm, turn_id):
        return await self._drain(
            comm,
            done=lambda seen: bool(self._turn_frames(
                seen, turn_id=turn_id, types=TERMINAL_TYPES,
            )),
        )

    async def _declined(self):
        comm, _ = await self._connect(hello=True)
        before = await sync_to_async(self._turn_ids)()
        paused = await self._paused(comm, before)
        await self._send(comm, "@kazi no")
        self.assertTrue(await self._wait_for(
            lambda: Turn.objects.filter(pk=paused.pk, state="cancelled").exists(),
        ))
        await self.runner.drain(timeout=15)
        return str(paused.pk), await self._ended(comm, paused.pk)

    async def _stopped_pause(self):
        comm, _ = await self._connect(hello=True)
        before = await sync_to_async(self._turn_ids)()
        paused = await self._paused(comm, before)
        await self._send(comm, "@kazi stop")
        self.assertTrue(await self._wait_for(
            lambda: Turn.objects.filter(pk=paused.pk, state="cancelled").exists(),
        ))
        await self.runner.drain(timeout=15)
        return str(paused.pk), await self._ended(comm, paused.pk)

    async def _pause_not_recorded(self):
        comm, _ = await self._connect(hello=True)
        before = await sync_to_async(self._turn_ids)()
        self.llm.queue(_response(
            [_tool("h1", "send_email", {"to": "a@b.c", "body": "hi"})],
            stop_reason="tool_use",
        ))
        with patch(
            "orchestration.stream_seq.persist_run_seq",
            new=lambda *args, **kwargs: False,
        ):
            await self._send(comm, "@kazi send it")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.exclude(pk__in=before).filter(
                    state="cancelled",
                ).exists(),
            ))
            await self.runner.drain(timeout=15)
            turn = await sync_to_async(
                lambda: Turn.objects.exclude(pk__in=before).filter(
                    state="cancelled",
                ).get(),
            )()
            return str(turn.pk), await self._ended(comm, turn.pk)

    @staticmethod
    def _turn_ids():
        return set(Turn.objects.values_list("pk", flat=True))

    async def _no_approval_record(self):
        comm, _ = await self._connect(hello=True)
        before = await sync_to_async(self._turn_ids)()
        await self._paused(comm, before)
        self.llm.queue(_response([_text("Nothing is running.")]))
        with patch(
            "orchestration.coordinator.pending_approval_prompt",
            new=AsyncMock(return_value={}),
        ):
            await self._send(comm, "@kazi what is happening")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.exclude(pk__in=before).filter(
                    state="completed",
                ).exists(),
            ))
            await self.runner.drain(timeout=15)
            turn = await sync_to_async(
                lambda: Turn.objects.exclude(pk__in=before).filter(
                    state="completed",
                ).get(),
            )()
            frames = await self._ended(comm, turn.pk)
            return str(turn.pk), frames

    def test_every_recorded_not_run_call_renders_its_pair_before_the_terminal(self):
        sites = {
            "declined": self._declined(),
            "stop at the pause": self._stopped_pause(),
            "pause not recorded": self._pause_not_recorded(),
            "no approval record": self._no_approval_record(),
        }
        for site in sites:
            with self.subTest(site=site):
                turn_id, frames = self._run(sites[site])
                rows = list(TurnToolCall.objects.filter(turn_id=turn_id))
                self.assertEqual(len(rows), 1, rows)
                row = rows[0]
                tool = _tool_frames(frames, turn_id)
                self.assertEqual(
                    [(f["type"], f["call_id"]) for f in tool],
                    [("tool.started", row.call_id), ("tool.result", row.call_id)],
                    frames,
                )
                self.assertEqual(tool[1]["status"], row.status)
                self.assertTrue(tool[1].get("not_run_reason"), tool)
                self.assertIsNone(tool[1]["duration_ms"])
                self.assertEqual(tool[0]["name"], "send_email")
                turn_frames = self._turn_frames(frames, turn_id=turn_id)
                seqs = [frame["seq"] for frame in turn_frames]
                self.assertEqual(
                    seqs, list(range(seqs[0], seqs[0] + len(seqs))), seqs,
                )
                terminal_idx = next(
                    i for i, f in enumerate(turn_frames)
                    if f["type"] in TERMINAL_TYPES
                )
                self.assertLess(
                    turn_frames.index(tool[1]), terminal_idx, turn_frames,
                )


class RoundTwoAdapterTests(SimpleTestCase):
    def setUp(self):
        from orchestration.stream_seq import reset_run_seqs

        reset_run_seqs()
        self.addCleanup(reset_run_seqs)
        self.adapter = V2Adapter()
        self.adapter.set_turn("t-1")

    def _render(self, kind, data=None, **fields):
        return self.adapter.render(TurnEvent(kind=kind, data=data or {}, **fields))

    def test_an_undispatched_success_result_puts_no_message_on_the_wire(self):
        marker = "OUTPUT-BODY-MARKER-7f3a"
        data = {
            "id": "x1", "name": "get_weather", "input": {"city": "Paris"},
            "result": {"status": "success", "message": marker},
            "duration_ms": 5, "not_run": False,
        }
        self.adapter.set_turn("t-undispatched", started=True)
        frames = self.adapter.render(TurnEvent(kind="tool_result", data=data))
        tool = [f for f in frames if f["type"].startswith("tool.")]
        self.assertEqual(
            [f["type"] for f in tool], ["tool.started", "tool.result"],
        )
        self.assertNotIn("not_run_reason", tool[1], tool)
        self.assertNotIn(marker, json.dumps(frames))

    def test_the_provider_pair_is_built_by_the_production_helper(self):
        started, result = provider_search_pair("server-77", 4, name="search_info")
        frames = self._render(
            "tool_ledger", {"ledger_pairs": [(started, result)]},
        )
        tool = [f for f in frames if f["type"].startswith("tool.")]
        self.assertEqual(
            [(f["type"], f["call_id"], f.get("name"), f.get("kind")) for f in tool],
            [
                ("tool.started", "server-77", "search_info", "provider"),
                ("tool.result", "server-77", None, None),
            ],
        )
        self.assertIn("4 search_info", tool[0]["summary"])

    def test_a_very_large_input_is_bounded_and_redacted_before_the_cut(self):
        secret = "sk-ant-api03-" + "Q7x" * 12
        data = {"api_key": secret}
        data.update({f"key-{index}": "value text" for index in range(20000)})
        started = time.monotonic()
        summary = tool_summary(data)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.1, elapsed)
        self.assertLessEqual(len(summary), 120)
        self.assertNotIn("sk-ant", summary)
        self.assertNotIn("Q7x", summary)
        cut = "x" * 224 + " " + secret
        self.assertNotIn("sk-ant", tool_summary({"cmd": cut}))
        self.assertNotIn("Q7x", tool_summary({"cmd": cut}))


class RoundTwoTransportTests(ToolLedgerTestCase):
    def test_a_frame_after_the_terminal_never_reaches_the_socket(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            layer = get_channel_layer()
            transport = GroupStreamTransport(layer, f"chat_{self.room.id}")
            sink = build_stream_sink(
                AsyncMock(), AsyncMock(), v2_transport=transport,
                room_id=self.room.id, user_id=self.user.id,
            )
            turn_id = "t-late"
            sink.set_turn(turn_id, started=True)
            await sink.emit(TurnEvent(
                kind="text", text="hi", channel="answer",
            ))
            await sink.emit(TurnEvent(kind="terminal", data={
                "turn_id": turn_id, "frame": "turn.completed",
                "fields": {"final_message_id": None, "end_reason": "finished"},
            }))
            await sink.emit(TurnEvent(kind="tool_dispatch", data={
                "call_id": "z1", "name": "get_weather",
                "input": {"city": "Paris"}, "iteration": 1,
            }))
            await sink.emit(TurnEvent(kind="tool_ledger", data={
                "turn_id": turn_id, "ledger_pairs": [(
                    {"call_id": "z2", "name": "get_weather", "kind": "tool",
                     "summary": "city: Rome"},
                    {"call_id": "z2", "status": "ok", "duration_ms": 3},
                )],
            }))
            return await self._drain(
                comm,
                done=lambda seen: any(
                    f.get("type") == "turn.completed" for f in seen
                ),
            )

        frames = self._run(scenario())
        terminals = [f for f in frames if f.get("type") in TERMINAL_TYPES]
        self.assertEqual([f["type"] for f in terminals], ["turn.completed"])
        self.assertEqual(
            [f for f in frames if str(f.get("type", "")).startswith("tool.")],
            [],
        )


class RoundTwoDelegateTests(ToolLedgerTestCase):
    def test_a_delegate_sub_call_without_an_id_is_neither_written_nor_rendered(self):
        turn = self._create_turn("running")
        data = {
            "id": "d1", "name": "delegate_task", "input": {"task": "x"},
            "result": {"status": "success", "summary": "done"},
            "iteration": 1,
            "delegated_calls": [
                {"call_id": "", "id": "", "name": "get_weather",
                 "input": {"city": "Oslo"}, "status": "success"},
                {"call_id": "s1", "name": "get_weather",
                 "input": {"city": "Paris"}, "status": "success"},
            ],
        }
        self.assertEqual(
            [started["call_id"] for started, _result in delegated_pairs(data)],
            ["s1"],
        )
        rows = record_from_event(str(turn.pk), self.room, data)
        self.assertEqual(
            sorted(row.call_id for row in rows), ["d1", "s1"],
        )

    def test_a_failing_pair_builder_does_not_end_the_turn(self):
        self.llm.queue(
            _response(
                [_tool("d1", "delegate_task", {"task": "check the weather"})],
                stop_reason="tool_use",
            ),
            _response([_text("Oslo is cold.")]),
            _response([_text("It is cold in Oslo.")]),
        )

        async def scenario():
            comm, _ = await self._connect(hello=True)
            with patch(
                "orchestration.coordinator.delegated_pairs",
                side_effect=RuntimeError("pair builder down"),
            ):
                await self._send(comm, "@kazi go")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="completed").exists(),
                ))
                await self.runner.drain(timeout=15)
                turn = await sync_to_async(
                    lambda: Turn.objects.filter(state="completed").get(),
                )()
                return turn, await self._drain(comm)

        turn, frames = self._run(scenario())
        self.assertEqual(turn.state, "completed")
        self.assertTrue(any(
            "cold" in text for text in self._turn_reply_texts(turn.pk)
        ))
        turn_frames = self._turn_frames(frames, turn_id=turn.pk)
        self.assertEqual(turn_frames[-1]["type"], "turn.completed")
        self._assert_contiguous(self, turn_frames)


class _RecordingLayer:
    def __init__(self):
        self.messages = []

    async def group_send(self, group, message):
        self.messages.append(message)

    def frames(self):
        collected = []
        for message in self.messages:
            collected.extend(message.get("frames") or [])
            collected.extend(message.get("v2") or [])
        return collected


class ProviderNameTests(ToolLedgerTestCase):
    """The coordinator gives the provider pair the event's own tool name."""

    def test_a_provider_search_frame_names_its_row_from_the_event(self):
        layer = _RecordingLayer()
        transport = GroupStreamTransport(layer, f"chat_{self.room.id}")
        sink = build_stream_sink(
            AsyncMock(), AsyncMock(), v2_transport=transport,
            room_id=self.room.id, user_id=self.user.id,
        )
        message = Message.objects.create(
            member=self.member,
            content="@kazi search it",
            timestamp=timezone.now(),
        )
        self.room.chats.add(message)

        async def scripted(**kwargs):
            yield AgentEvent("server_tool_use", {
                "count": 2, "name": "search_info", "iteration": 1,
            })
            yield AgentEvent("text", {"text": "Found.", "channel": "answer"})

        patches = {
            "orchestration.coordinator.load_memory_summary": AsyncMock(
                return_value=None,
            ),
            "orchestration.coordinator.get_user_preferences": (
                lambda user_id, profile_obj=None: {}
            ),
            "orchestration.coordinator.has_pending_agent_state": AsyncMock(
                return_value=False,
            ),
            "orchestration.coordinator.has_pending_budget_state": AsyncMock(
                return_value=False,
            ),
            "orchestration.coordinator.cache": MagicMock(),
            "orchestration.coordinator.record_event": MagicMock(),
            "orchestration.coordinator.run_agent_loop": (
                lambda **kwargs: scripted(**kwargs)
            ),
            "orchestration.turn_leases.ensure_heartbeat": MagicMock(
                return_value=None,
            ),
            "orchestration.turn_leases.ensure_cancel_poll": MagicMock(
                return_value=None,
            ),
        }

        async def run():
            try:
                return await OrchestrationCoordinator().handle_message(
                    query="search it",
                    user_id=self.user.id,
                    room_id=self.room.id,
                    username=self.user.username,
                    message_id=message.id,
                    send_chunk=AsyncMock(),
                    send_step_event=AsyncMock(),
                    get_context_prompt=AsyncMock(return_value=""),
                    bump_signals=MagicMock(),
                    sink=sink,
                )
            finally:
                await turn_leases.stop_heartbeat()

        with ExitStack() as stack:
            for target, value in patches.items():
                stack.enter_context(patch(target, new=value))
            async_to_sync(run)()

        frames = layer.frames()
        started = [
            frame for frame in frames
            if frame.get("type") == "tool.started"
            and frame.get("kind") == "provider"
        ]
        self.assertEqual(len(started), 1, frames)
        turn = Turn.objects.latest("created_at")
        row = TurnToolCall.objects.get(turn_id=turn.pk, provenance="provider")
        self.assertEqual(started[0]["name"], "search_info")
        self.assertEqual(started[0]["call_id"], row.call_id)
        self.assertEqual(row.name, "search_info")


class EndingPartTests(ToolLedgerTestCase):
    """A ledger line never sits inside a text part (217a-2b-4 r3)."""

    def _assert_no_tool_frame_inside_a_part(self, frames, turn_id):
        turn_frames = self._turn_frames(frames, turn_id=turn_id)
        types = [frame["type"] for frame in turn_frames]
        self.assertIn("text.delta", types, types)
        self.assertEqual(
            [t for t in types if t.startswith("tool.")],
            ["tool.started", "tool.result"],
            types,
        )
        open_part = None
        for frame in turn_frames:
            if frame["type"] == "part.started":
                open_part = frame["part_id"]
            elif frame["type"] == "part.ended":
                open_part = None
            elif frame["type"].startswith("tool."):
                self.assertIsNone(
                    open_part,
                    f"{frame['type']} inside part {open_part}: {types}",
                )

    async def _stop_at_the_pause(self):
        from orchestration import agent_loop as loop_mod

        comm, _ = await self._connect(hello=True)
        self.llm.queue(_response(
            [
                {"type": "text", "text": "Let me check. "},
                _tool("h1", "send_email", {"to": "a@b.c", "body": "hi"}),
            ],
            stop_reason="tool_use",
        ))
        real_persist = loop_mod._persist_pause_state

        async def persist_then_stop(context, *args, **kwargs):
            saved = await real_persist(context, *args, **kwargs)
            turn_id = context.get("turn_id")
            await sync_to_async(
                lambda: Turn.objects.filter(pk=turn_id).update(
                    cancel_requested_at=timezone.now(),
                )
            )()
            return saved

        with patch(
            "orchestration.agent_loop._persist_pause_state",
            new=persist_then_stop,
        ):
            await self._send(comm, "@kazi send it")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="cancelled").exists(),
            ))
            await self.runner.drain(timeout=15)
            turn = await sync_to_async(
                lambda: Turn.objects.get(state="cancelled"),
            )()
            frames = await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=turn.pk, types=TERMINAL_TYPES,
                )),
            )
        return str(turn.pk), frames

    def test_a_search_line_after_paused_narration_closes_the_text_part_first(self):
        # Anthropic's pause_turn: narration with no tool call, then the next
        # response's provider search. Nothing else closes that part.
        turn, frames = self._one_turn(
            _response([_text("Searching. ")], stop_reason="pause_turn"),
            _response([_text("Found it.")], usage=_search_usage(1)),
        )
        self._assert_no_tool_frame_inside_a_part(frames, turn.pk)

    def test_a_stop_at_the_pause_closes_the_text_part_before_its_ledger_line(self):
        turn_id, frames = self._run(self._stop_at_the_pause())
        self._assert_no_tool_frame_inside_a_part(frames, turn_id)
