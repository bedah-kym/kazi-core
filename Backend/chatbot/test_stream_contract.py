"""Real-consumer scenarios for the v2 turn stream contract (#218).

The contract is ``docs/contracts/turn-stream.md``. Each scenario drives the
real consumer, runner, sink and Turn rows through a ``WebsocketCommunicator``
using ``chatbot.stream_v2_testkit``, checks every emitted v2 frame against
``chatbot.stream_schema``, and feeds replay/resync answers through
``chatbot.stream_reducer``.
"""
from __future__ import annotations

import asyncio
import importlib
import json
import threading
from unittest.mock import patch

from asgiref.sync import sync_to_async
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.core.cache import cache

import chatbot.routing
from chatbot import stream_reducer as reducer
from chatbot.models import Chatroom
from chatbot.stream_schema import assert_valid_frame
from chatbot.stream_v2_testkit import (
    PinnedClock,
    StreamV2TestCase,
    TERMINAL_TYPES,
    _ForceUser,
    _response,
    _text,
    _tool,
)
from orchestration.models import Turn
from orchestration.turns import supersede_pause


class StreamContractTests(StreamV2TestCase):
    validate_v2_frames = True

    def setUp(self):
        super().setUp()
        from orchestration import turn_buffer

        turn_buffer.reset_turn_buffers()
        self.addCleanup(turn_buffer.reset_turn_buffers)

    def _validate_frames(self, frames):
        for frame in frames:
            if (
                isinstance(frame, dict)
                and frame.get("v") == 2
                and isinstance(frame.get("type"), str)
            ):
                assert_valid_frame(frame)

    async def _open_v2(self):
        comm, _chosen = await self._connect(hello=True)
        self._validate_frames(getattr(comm, "_v2_initial", []))
        return comm

    async def _receive_available(self, comm):
        frames = []
        while not comm.output_queue.empty():
            output = await comm.receive_output(timeout=1)
            if output.get("type") == "websocket.send" and output.get("text"):
                frames.append(json.loads(output["text"]))
        self._validate_frames(frames)
        return frames

    async def _collect_until(self, comm, done, timeout=8.0):
        frames = []
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            await comm.receive_nothing(timeout=0.05)
            frames.extend(await self._receive_available(comm))
            if done(frames):
                return frames
        raise AssertionError(f"timed out waiting for frames: {frames!r}")

    async def _drain_now(self, comm):
        await comm.receive_nothing(timeout=0.05)
        return await self._receive_available(comm)

    async def _resume_collect(self, comm, turn_id, last_seq, timeout=6.0):
        await comm.send_json_to({
            "type": "turn.resume",
            "turn_id": str(turn_id),
            "last_seq": last_seq,
        })
        frames = []
        loop = asyncio.get_running_loop()
        started = loop.time()
        deadline = started + timeout
        while loop.time() < deadline:
            await comm.receive_nothing(timeout=0.05)
            frames.extend(await self._receive_available(comm))
            if frames and any(
                frame.get("type") in ("turn.resync", "error")
                or frame.get("type") in TERMINAL_TYPES
                for frame in frames
            ):
                await comm.receive_nothing(timeout=0.05)
                frames.extend(await self._receive_available(comm))
                break
            if not frames and loop.time() - started > 0.4:
                break
        return frames

    def _apply_response(self, state, frames, persisted_text=None):
        for frame in frames:
            if frame.get("type") == "turn.resync":
                state = reducer.apply_resync(
                    state, frame, persisted_text=persisted_text,
                )
            else:
                state = reducer.reduce(state, frame)
        return state

    async def _persisted_text(self, turn_id):
        texts = await sync_to_async(self._turn_reply_texts)(turn_id)
        self.assertTrue(texts)
        return texts[-1]

    def _assert_converged(self, state, turn, persisted):
        turn_state = state["turns"][str(turn.pk)]
        self.assertEqual(reducer.answer_text(state, turn.pk), persisted)
        self.assertIsNotNone(turn_state["terminal"])
        self.assertEqual(turn_state["terminal"]["type"], "turn.completed")
        self.assertEqual(
            len(turn_state["applied_seqs"]),
            len(set(turn_state["applied_seqs"])),
        )
        self.assertEqual(turn_state["terminal"]["type"], "turn.completed")

    def test_reconnect_from_every_cursor_converges_through_reducer(self):
        self.llm.queue(
            _response(
                [_text("Let me check."), _tool("c1", "get_weather", {"city": "Paris"})],
                stop_reason="tool_use",
            ),
            _response([_text("Paris is sunny.")]),
        )

        async def scenario():
            comm = await self._open_v2()
            await self._send(comm, "@kazi weather?")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="completed").exists(),
            ))
            await self.runner.drain(timeout=15)
            frames = await self._collect_until(
                comm,
                lambda seen: bool(self._turn_frames(seen, types=TERMINAL_TYPES)),
            )
            turn = await sync_to_async(
                lambda: Turn.objects.get(state="completed"),
            )()
            persisted = await self._persisted_text(turn.pk)
            recorded = self._turn_frames(frames, turn_id=turn.pk)
            terminal_seq = recorded[-1]["seq"]
            for cursor in range(0, terminal_seq + 1):
                state = reducer.apply_replay(
                    reducer.empty_state(),
                    [frame for frame in recorded if frame["seq"] <= cursor],
                )
                resume_comm = await self._open_v2()
                response = await self._resume_collect(
                    resume_comm, turn.pk, cursor,
                )
                state = self._apply_response(
                    state, response, persisted_text=persisted,
                )
                with self.subTest(cursor=cursor):
                    self._assert_converged(state, turn, persisted)
            return len(recorded), terminal_seq

        recorded_count, terminal_seq = self._run(scenario())
        self.assertGreaterEqual(recorded_count, 5)
        self.assertGreaterEqual(terminal_seq, 4)

    async def _disconnect_case(self, point):
        turn_runner = importlib.import_module("chatbot.turn_runner")
        before_ids = await sync_to_async(
            lambda: set(Turn.objects.values_list("pk", flat=True)),
        )()
        entered = asyncio.Event()
        release = asyncio.Event()
        self.llm.calls.clear()
        self.llm.before_call = None
        self.execute_tool.side_effect = None
        self.execute_tool.return_value = {"status": "success", "data": {"ok": True}}
        self.llm.queue(
            _response(
                [_tool("c1", "get_weather", {"city": "Paris"})],
                stop_reason="tool_use",
            ),
            _response([_text("All done.")]),
        )
        release_thread = threading.Event()
        loop = asyncio.get_running_loop()
        gate_ctx = None
        if point in ("before_tool_commit", "before_final_persistence",
                     "after_final_persistence"):
            def first_condition(seen):
                return any(
                    frame.get("type") == "turn.started" for frame in seen
                )
        else:
            def first_condition(seen):
                return any(
                    frame.get("type") == "tool.result" for frame in seen
                )
        if point == "before_tool_commit":
            async def gated_execute(*args, **kwargs):
                entered.set()
                await release.wait()
                return {"status": "success", "data": {"ok": True}}

            self.execute_tool.side_effect = gated_execute
        elif point == "after_tool_commit":
            async def before_call(n):
                if n == 2:
                    entered.set()
                    await release.wait()

            self.llm.before_call = before_call
        elif point == "before_final_persistence":
            real_save = turn_runner.save_turn_reply

            def gated_save(*args, **kwargs):
                loop.call_soon_threadsafe(entered.set)
                if not release_thread.wait(timeout=10):
                    raise RuntimeError("save gate timed out")
                return real_save(*args, **kwargs)

            gate_ctx = patch.object(
                turn_runner, "save_turn_reply", new=gated_save,
            )
        else:
            real_send = turn_runner.TurnRunner._send_ending_terminal

            async def gated_send(
                runner_self, ref, frame_type, fields, **kwargs,
            ):
                if frame_type == "turn.completed":
                    entered.set()
                    await release.wait()
                return await real_send(
                    runner_self, ref, frame_type, fields, **kwargs,
                )

            gate_ctx = patch.object(
                turn_runner.TurnRunner, "_send_ending_terminal",
                new=gated_send,
            )
        try:
            if gate_ctx is not None:
                gate_ctx.start()
            comm = await self._open_v2()
            await self._send(comm, "@kazi go")
            await asyncio.wait_for(entered.wait(), timeout=8)
            frames = await self._collect_until(
                comm, first_condition, timeout=6,
            )
            frames += await self._drain_now(comm)
            state = reducer.apply_replay(reducer.empty_state(), frames)
            await comm.disconnect()
            release.set()
            release_thread.set()
            if point == "after_final_persistence":
                await self.runner.drain(timeout=15)
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.exclude(pk__in=before_ids).filter(
                    state="completed",
                ).exists(),
            ))
            await self.runner.drain(timeout=15)
            turn = await sync_to_async(
                lambda: Turn.objects.exclude(pk__in=before_ids).order_by(
                    "-created_at",
                ).first(),
            )()
            persisted = await self._persisted_text(turn.pk)
            turn_state = state["turns"].get(str(turn.pk))
            self.assertIsNotNone(turn_state)
            last_seq = turn_state["last_seq"]
            resume_comm = await self._open_v2()
            response = await self._resume_collect(
                resume_comm, turn.pk, last_seq,
            )
            state = self._apply_response(
                state, response, persisted_text=persisted,
            )
            self.assertEqual(turn.state, "completed")
            self._assert_converged(state, turn, persisted)
        finally:
            release.set()
            release_thread.set()
            if gate_ctx is not None:
                gate_ctx.stop()
            self.llm.before_call = None
            self.execute_tool.side_effect = None

    def test_disconnect_around_tool_commit_and_final_persistence(self):
        for point in (
            "before_tool_commit", "after_tool_commit",
            "before_final_persistence", "after_final_persistence",
        ):
            with self.subTest(point=point):
                self._run(self._disconnect_case(point))

    def test_room_access_revoked_between_drop_and_resume_is_denied(self):
        self.llm.queue(_response([_text("hello")]))

        async def scenario():
            comm = await self._open_v2()
            await self._send(comm, "@kazi hi")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="completed").exists(),
            ))
            await self.runner.drain(timeout=15)
            await self._collect_until(
                comm,
                lambda seen: bool(self._turn_frames(seen, types=TERMINAL_TYPES)),
            )
            turn = await sync_to_async(
                lambda: Turn.objects.get(state="completed"),
            )()
            await comm.disconnect()
            await sync_to_async(self.room.participants.remove)(self.member)
            cache.clear()
            app = _ForceUser(
                URLRouter(chatbot.routing.websocket_urlpatterns), self.user,
            )
            raw = WebsocketCommunicator(
                app, f"/ws/chat/{self.room.id}/", subprotocols=["kazi.v2"],
            )
            self.communicators.append(raw)
            connected, _chosen = await raw.connect(timeout=5)
            return connected, turn.pk

        connected, turn_id = self._run(scenario())
        self.assertFalse(connected)
        self.assertTrue(turn_id)

    def test_superseded_turn_id_resume_and_stale_turn_id_denied(self):
        self.llm.queue(
            _response(
                [_tool("c1", "send_email", {"to": "a@b.c", "body": "hi"})],
                stop_reason="tool_use",
            ),
        )

        async def scenario():
            comm = await self._open_v2()
            await self._send(comm, "@kazi send it")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="paused").exists(),
            ))
            await self.runner.drain(timeout=15)
            paused = await sync_to_async(
                lambda: Turn.objects.get(state="paused"),
            )()
            frames = await self._collect_until(
                comm,
                lambda seen: any(
                    frame.get("type") == "turn.paused"
                    and frame.get("turn_id") == str(paused.pk)
                    for frame in seen
                ),
            )
            state = reducer.apply_replay(reducer.empty_state(), frames)
            await comm.disconnect()
            other = await sync_to_async(self._create_turn)("queued")
            await sync_to_async(supersede_pause)(paused, other.pk)
            turn_state = state["turns"][str(paused.pk)]
            resume_comm = await self._open_v2()
            response = await self._resume_collect(
                resume_comm, paused.pk, turn_state["last_seq"],
            )
            state = self._apply_response(state, response)
            finished = state["turns"][str(paused.pk)]
            self.assertIsNotNone(finished["terminal"])
            self.assertEqual(
                finished["terminal"]["type"], "turn.superseded",
            )
            self.assertEqual(
                finished["terminal"]["by_turn_id"], str(other.pk),
            )
            other_room = await sync_to_async(Chatroom.objects.create)()
            foreign = await sync_to_async(self._create_turn)(
                "failed", room=other_room,
            )
            denied = await self._resume_collect(
                resume_comm, foreign.pk, 0,
            )
            errors = [
                frame for frame in denied if frame.get("type") == "error"
            ]
            return finished, errors, paused.pk

        finished, errors, _paused_id = self._run(scenario())
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["code"], "resume_denied")

    def test_resume_after_buffer_ttl_answers_resync_and_converges(self):
        from orchestration import turn_buffer

        self.llm.queue(_response([_text("saved answer")]))
        clock = PinnedClock()

        async def scenario():
            with clock.patcher(turn_buffer):
                comm = await self._open_v2()
                await self._send(comm, "@kazi hi")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="completed").exists(),
                ))
                await self.runner.drain(timeout=15)
                frames = await self._collect_until(
                    comm,
                    lambda seen: bool(self._turn_frames(
                        seen, types=TERMINAL_TYPES,
                    )),
                )
                turn = await sync_to_async(
                    lambda: Turn.objects.get(state="completed"),
                )()
                persisted = await self._persisted_text(turn.pk)
                recorded = self._turn_frames(frames, turn_id=turn.pk)
                terminal = recorded[-1]
                saved_id = terminal["final_message_id"]
                prefix = [frame for frame in recorded if frame["seq"] < terminal["seq"]]
                state = reducer.apply_replay(reducer.empty_state(), prefix)
                await comm.disconnect()
                clock.advance(turn_buffer.BUFFER_TTL_SECONDS + 1)
                resume_comm = await self._open_v2()
                last_seq = state["turns"][str(turn.pk)]["last_seq"]
                response = await self._resume_collect(
                    resume_comm, turn.pk, last_seq,
                )
                resyncs = [
                    frame for frame in response
                    if frame.get("type") == "turn.resync"
                ]
                state = self._apply_response(
                    state, response, persisted_text=persisted,
                )
                return state, turn, persisted, resyncs, saved_id

        state, turn, persisted, resyncs, saved_id = self._run(scenario())
        self.assertEqual(len(resyncs), 1)
        self.assertEqual(resyncs[0]["state"], "ended")
        self.assertEqual(resyncs[0]["final_message_id"], saved_id)
        self.assertEqual(reducer.answer_text(state, turn.pk), persisted)
        turn_state = state["turns"][str(turn.pk)]
        self.assertTrue(turn_state["ended"])
        self.assertIsNone(turn_state["terminal"])

    def test_testkit_frame_capture_rejects_a_v2_frame_without_a_type(self):
        with self.assertRaises(AssertionError):
            self._check_v2_frames([{"v": 2, "command": "presence_snapshot"}])
