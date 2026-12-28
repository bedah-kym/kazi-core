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
from unittest.mock import AsyncMock, patch

from asgiref.sync import sync_to_async
from channels.layers import channel_layers
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.core.cache import cache
from django.test import override_settings

import chatbot.routing
from chatbot import stream_reducer as reducer
from chatbot.models import Chatroom
from chatbot.stream_schema import assert_valid_frame
from chatbot.stream_v2_testkit import (
    GatedLayer,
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
            if not isinstance(frame, dict) or frame.get("v") != 2:
                raise AssertionError(
                    f"v2 socket received a non-v2 frame: {frame!r}",
                )
            assert_valid_frame(frame)

    async def _open_v2(self):
        comm, chosen = await self._connect(subprotocols=["kazi.v2"])
        self.assertEqual(chosen, "kazi.v2")
        initial = getattr(comm, "_v2_initial", [])
        ready = [
            frame for frame in initial
            if frame.get("type") == "session.ready"
        ]
        self.assertEqual(len(ready), 1)
        self.assertEqual(ready[0].get("protocol"), 2)
        self.assertIs(ready[0].get("resumable"), True)
        self._validate_frames(initial)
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

    async def _wait_for_close(self, comm, timeout=5.0):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        frames = []
        while loop.time() < deadline:
            await comm.receive_nothing(timeout=0.05)
            while not comm.output_queue.empty():
                output = await comm.receive_output(timeout=1)
                if output.get("type") == "websocket.close":
                    return output.get("code"), frames
                if output.get("type") == "websocket.send" and output.get("text"):
                    frame = json.loads(output["text"])
                    self._validate_frames([frame])
                    if frame.get("type") not in ("presence", "presence_snapshot"):
                        frames.append(frame)
        raise AssertionError(f"socket did not close: frames={frames!r}")

    @staticmethod
    def _resume_answer_seen(frames, turn_id):
        tid = str(turn_id)
        for frame in frames:
            ftype = frame.get("type")
            if ftype == "turn.resync" and frame.get("turn_id") == tid:
                return True
            if ftype in TERMINAL_TYPES and frame.get("turn_id") == tid:
                return True
            if ftype == "error" and frame.get("turn_id") in (tid, None):
                return True
        return False

    async def _resume_collect(self, comm, turn_id, last_seq, timeout=10.0,
                              done=None):
        await comm.send_json_to({
            "type": "turn.resume",
            "turn_id": str(turn_id),
            "last_seq": last_seq,
        })
        frames = []
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        check = done or (
            lambda seen: self._resume_answer_seen(seen, turn_id)
        )
        while loop.time() < deadline:
            await comm.receive_nothing(timeout=0.05)
            frames.extend(await self._receive_available(comm))
            if frames and check(frames):
                await comm.receive_nothing(timeout=0.05)
                frames.extend(await self._receive_available(comm))
                return frames
        raise AssertionError(
            f"timed out waiting for resume answer for {turn_id}: {frames!r}",
        )

    @staticmethod
    def _recorded_parts(frames, turn_id=None):
        parts = {}
        order = []
        seen = set()
        for frame in frames or []:
            if (
                turn_id is not None
                and frame.get("turn_id") != str(turn_id)
            ):
                continue
            seq = frame.get("seq")
            if isinstance(seq, int):
                key = (frame.get("turn_id"), seq)
                if key in seen:
                    continue
                seen.add(key)
            if frame.get("type") == "part.started":
                pid = frame["part_id"]
                parts[pid] = {"channel": frame["channel"], "text": ""}
                order.append(pid)
            elif frame.get("type") == "text.delta":
                pid = frame.get("part_id")
                if pid in parts:
                    parts[pid]["text"] += frame["text"]
            elif frame.get("type") == "part.ended" and frame.get("channel"):
                parts[frame["part_id"]]["channel"] = frame["channel"]
        return {pid: parts[pid] for pid in order}

    async def _buffer_frames(self, turn_id):
        from orchestration.turn_buffer import get_turn_buffer

        return await get_turn_buffer().read(
            str(turn_id), -1, room=self.room,
        ) or []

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
        self.assertEqual(len(texts), 1, texts)
        return texts[-1]

    def _assert_converged(self, state, turn, persisted, recorded_parts=None):
        turn_state = state["turns"][str(turn.pk)]
        self.assertEqual(reducer.answer_text(state, turn.pk), persisted)
        self.assertIsNotNone(turn_state["terminal"])
        self.assertEqual(turn_state["terminal"]["type"], "turn.completed")
        self.assertEqual(
            len(turn_state["applied_seqs"]),
            len(set(turn_state["applied_seqs"])),
        )
        self.assertEqual(turn_state["terminal"]["type"], "turn.completed")
        self.assertFalse(
            turn_state.get("needs_resume"), turn_state,
        )
        self.assertFalse(turn_state.get("gap"), turn_state)
        terminal_seq = turn_state["terminal"]["seq"]
        self.assertEqual(
            turn_state["applied_seqs"], list(range(0, terminal_seq)),
            turn_state,
        )
        if recorded_parts is not None:
            rendered = {
                pid: {"channel": part["channel"], "text": part["text"]}
                for pid, part in turn_state["parts"].items()
            }
            self.assertEqual(rendered, recorded_parts)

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
            recorded_parts = self._recorded_parts(recorded, turn.pk)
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
                    self._assert_converged(
                        state, turn, persisted, recorded_parts,
                    )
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
            recorded = await self._buffer_frames(turn.pk)
            recorded_parts = self._recorded_parts(recorded, turn.pk)
            self._assert_converged(
                state, turn, persisted, recorded_parts,
            )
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

    async def _running_resume_case(self, mode):
        from chatbot.consumers import ChatConsumer
        from orchestration import turn_buffer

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
            _response([_text("Live answer.")]),
        )

        async def before_call(n):
            if n == 2:
                entered.set()
                await release.wait()

        self.llm.before_call = before_call
        clock = PinnedClock()
        patcher = None
        inner_layer = channel_layers["default"]
        gated = GatedLayer(inner_layer).gate(
            contains_type="part.started", mode="block",
        )
        previous_layer = channel_layers.set("default", gated)

        def restore_layer():
            if previous_layer is None:
                channel_layers.backends.pop("default", None)
            else:
                channel_layers.set("default", previous_layer)

        try:
            if mode == "running_resync":
                patcher = clock.patcher(turn_buffer)
                patcher.start()
            comm = await self._open_v2()
            await self._send(comm, "@kazi live")
            await asyncio.wait_for(entered.wait(), timeout=8)
            frames = await self._collect_until(
                comm,
                lambda seen: any(
                    frame.get("type") == "tool.result"
                    and frame.get("turn_id") for frame in seen
                ),
                timeout=8,
            )
            frames += await self._drain_now(comm)
            state = reducer.apply_replay(reducer.empty_state(), frames)
            turn_obj = await sync_to_async(
                lambda: Turn.objects.exclude(pk__in=before_ids).order_by(
                    "-created_at",
                ).first(),
            )()
            prefix_state = state["turns"][str(turn_obj.pk)]
            prefix_last = prefix_state["last_seq"]
            await comm.disconnect()
            resume_comm = await self._open_v2()
            if mode == "running_resync":
                clock.advance(turn_buffer.BUFFER_TTL_SECONDS + 1)
            resume_open = asyncio.Event()
            resume_allow = asyncio.Event()
            resume_finished = asyncio.Event()
            order = []
            replay_seqs = []
            intercept = {"active": True}
            real_send_v2 = ChatConsumer._send_v2_frames

            async def gated_send_v2(consumer_self, sent_frames):
                sent_frames = list(sent_frames or [])
                is_resume_answer = (
                    intercept["active"]
                    and any(
                        frame.get("turn_id") == str(turn_obj.pk)
                        for frame in sent_frames
                    )
                    and (
                        any(
                            frame.get("type") == "turn.resync"
                            for frame in sent_frames
                        )
                        or any(
                            isinstance(frame.get("seq"), int)
                            for frame in sent_frames
                        )
                    )
                )
                if not is_resume_answer:
                    await real_send_v2(consumer_self, sent_frames)
                    return
                intercept["active"] = False
                if mode == "replay":
                    await real_send_v2(consumer_self, sent_frames[:1])
                order.append("resume_open")
                resume_open.set()
                await resume_allow.wait()
                if mode == "replay":
                    if len(sent_frames) > 1:
                        await real_send_v2(consumer_self, sent_frames[1:])
                else:
                    await real_send_v2(consumer_self, sent_frames)
                order.append("resume_finished")
                resume_finished.set()

            collect_last_seq = (
                prefix_last if mode == "running_resync" else 0
            )

            def done(seen):
                return any(
                    frame.get("type") in TERMINAL_TYPES
                    and frame.get("turn_id") == str(turn_obj.pk)
                    for frame in seen
                )
            with patch.object(ChatConsumer, "_send_v2_frames", new=gated_send_v2):
                collect_task = asyncio.create_task(self._resume_collect(
                    resume_comm, turn_obj.pk, collect_last_seq,
                    timeout=10.0, done=done,
                ))
                await asyncio.wait_for(resume_open.wait(), timeout=8)
                release.set()
                await asyncio.wait_for(gated.started.wait(), timeout=8)
                order.append("live_produced")
                resume_allow.set()
                await asyncio.wait_for(resume_finished.wait(), timeout=8)
                gated.release.set()
                response = await asyncio.wait_for(collect_task, timeout=15)
            resyncs = [
                frame for frame in response
                if frame.get("type") == "turn.resync"
                and frame.get("turn_id") == str(turn_obj.pk)
            ]
            state = self._apply_response(state, response)
            all_frames = frames + response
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
            recorded_parts = self._recorded_parts(all_frames, turn.pk)
            full = await self._buffer_frames(turn.pk)
            if full:
                recorded_parts = self._recorded_parts(full, turn.pk)
            if mode == "replay":
                replay_seqs = [
                    frame.get("seq")
                    for frame in self._turn_frames(
                        response, turn_id=turn_obj.pk,
                    )
                    if isinstance(frame.get("seq"), int)
                    and frame.get("seq") <= prefix_last
                ]
            expected_replay = list(range(1, prefix_last + 1))
            return (
                state, turn, persisted, recorded_parts, resyncs,
                replay_seqs, expected_replay, order,
            )
        finally:
            release.set()
            self.llm.before_call = None
            restore_layer()
            if patcher is not None:
                patcher.stop()

    def test_resume_while_running_overlaps_replay_or_resync_and_converges(self):
        for mode in ("replay", "running_resync"):
            with self.subTest(mode=mode):
                (
                    state, turn, persisted, recorded_parts, resyncs,
                    replay_seqs, expected_replay, order,
                ) = self._run(self._running_resume_case(mode))
                self._assert_converged(
                    state, turn, persisted, recorded_parts,
                )
                self.assertEqual(
                    order,
                    ["resume_open", "live_produced", "resume_finished"],
                )
                if mode == "running_resync":
                    self.assertEqual(len(resyncs), 1)
                    self.assertEqual(resyncs[0]["state"], "running")
                else:
                    self.assertEqual(replay_seqs, expected_replay)

    @override_settings(PRESENCE_BEAT_SECONDS=3600)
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
            resume_comm = await self._open_v2()
            with patch(
                "chatbot.consumers.ChatConsumer.membership_revoked",
                new=AsyncMock(),
            ):
                await sync_to_async(self.room.participants.remove)(self.member)
                cache.clear()
                await resume_comm.send_json_to({
                    "type": "turn.resume",
                    "turn_id": str(turn.pk),
                    "last_seq": 0,
                })
                close_code, frames = await self._wait_for_close(resume_comm)
            app = _ForceUser(
                URLRouter(chatbot.routing.websocket_urlpatterns), self.user,
            )
            raw = WebsocketCommunicator(
                app, f"/ws/chat/{self.room.id}/", subprotocols=["kazi.v2"],
            )
            self.communicators.append(raw)
            opened = await raw.connect(timeout=5)
            again = await self._wait_for_close(raw)
            return close_code, opened, again, frames, turn.pk

        close_code, opened, again, frames, turn_id = self._run(scenario())
        # Accepted only so that the browser can read the final code (#608).
        self.assertEqual(opened, (True, "kazi.v2"))
        self.assertEqual(again, (4003, []))
        self.assertTrue(turn_id)
        self.assertEqual(close_code, 4003)
        self.assertEqual(frames, [])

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
            self.assertFalse(finished.get("needs_resume"))
            self.assertFalse(finished.get("gap"))
            terminal_seq = finished["terminal"]["seq"]
            self.assertEqual(
                finished["applied_seqs"], list(range(0, terminal_seq)),
            )
            recorded = await self._buffer_frames(paused.pk)
            recorded_parts = self._recorded_parts(recorded, paused.pk)
            rendered = {
                pid: {"channel": part["channel"], "text": part["text"]}
                for pid, part in finished["parts"].items()
            }
            self.assertEqual(rendered, recorded_parts)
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
        self.assertFalse(turn_state.get("needs_resume"))
        self.assertFalse(turn_state.get("gap"))
        self.assertFalse(turn_state.get("awaiting_reload"))

    def test_testkit_frame_capture_rejects_a_v2_frame_without_a_type(self):
        with self.assertRaises(AssertionError):
            self._check_v2_frames([{"v": 2, "command": "presence_snapshot"}])

    def test_validate_frames_rejects_a_non_v2_frame(self):
        with self.assertRaises(AssertionError):
            self._validate_frames([
                {"command": "typing", "from": "v2-owner"},
            ])
