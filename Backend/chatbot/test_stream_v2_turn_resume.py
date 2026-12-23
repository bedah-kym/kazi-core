"""217a-3-1: the replay buffer and ``turn.resume``.

Every test drives the real consumer through a ``WebsocketCommunicator`` socket
in one room, with the real sink, channel layer and Turn rows. The buffer module
is imported lazily so a run without it fails at the capability assertion, never
at collection. Only the clock and (where a test says so) the membership check
are pinned below the seam.
"""
from __future__ import annotations

import asyncio
import importlib.util
import inspect
import threading
import uuid
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync, sync_to_async
from channels.layers import get_channel_layer
from django.contrib.auth import get_user_model
from django.db.backends.utils import CursorWrapper
from django.utils import timezone

from chatbot.models import Chatroom, Message
from chatbot.stream_protocol import (
    GroupStreamTransport,
    TextSegment,
    TurnEvent,
    build_stream_sink,
)
from chatbot.stream_v2_testkit import (
    PinnedClock,
    StreamV2TestCase,
    TERMINAL_TYPES,
    _response,
    _text,
)
from orchestration.models import Turn

MARKER = "replay-buffer-marker"


def _frame(turn_id, seq, frame_type="notice", **fields):
    return {
        "v": 2, "type": frame_type, "turn_id": str(turn_id), "seq": seq,
        **fields,
    }


class _FakePipeline:
    def __init__(self, store, expires):
        self.store = store
        self.expires = expires
        self.ops = []

    def rpush(self, key, value):
        self.ops.append(("rpush", key, value))

    def llen(self, key):
        self.ops.append(("llen", key))

    def ltrim(self, key, start, end):
        self.ops.append(("ltrim", key, start, end))

    def expire(self, key, ttl):
        self.ops.append(("expire", key, ttl))

    def delete(self, key):
        self.ops.append(("delete", key))

    def execute(self):
        results = []
        for op, key, *rest in self.ops:
            if op == "rpush":
                self.store.setdefault(key, []).append(rest[0])
                results.append(len(self.store[key]))
            elif op == "llen":
                results.append(len(self.store.get(key, [])))
            elif op == "ltrim":
                _trim(self.store, key, rest[0], rest[1])
                results.append("OK")
            elif op == "expire":
                self.expires[key] = rest[0]
                results.append(True)
            else:
                self.store.pop(key, None)
                results.append(1)
        return results


def _trim(store, key, start, end):
    items = store.get(key, [])
    size = len(items)
    first = max(0, size + start) if start < 0 else start
    last = (size + end + 1) if end < 0 else end + 1
    store[key] = items[first:last]


class _FakeRedis:
    """Enough of the Redis list API for the full profile's one key."""

    def __init__(self):
        self.store = {}
        self.expires = {}

    def pipeline(self):
        return _FakePipeline(self.store, self.expires)

    def lrange(self, key, start, end):
        return list(self.store.get(key, []))

    def ltrim(self, key, start, end):
        _trim(self.store, key, start, end)

    def expire(self, key, ttl):
        self.expires[key] = ttl

    def delete(self, key):
        self.store.pop(key, None)

    def exists(self, key):
        return 1 if key in self.store else 0

    def get(self, key):
        return self.store.get(key)

    def setex(self, key, ttl, value):
        self.store[key] = value
        self.expires[key] = ttl


class _BlockingPipeline(_FakePipeline):
    def __init__(self, store, expires, gate):
        super().__init__(store, expires)
        self.gate = gate

    def execute(self):
        self.gate.wait()
        return super().execute()


class _BlockingRedis(_FakeRedis):
    """A full-profile client whose writes wait for a test-released event."""

    def __init__(self, gate):
        super().__init__()
        self.gate = gate

    def pipeline(self):
        return _BlockingPipeline(self.store, self.expires, self.gate)


class _FailingPipeline(_FakePipeline):
    def __init__(self, store, expires, redis):
        super().__init__(store, expires)
        self.redis = redis

    def execute(self):
        if self.redis.fail_once and self.ops and self.ops[0][0] == "delete":
            self.redis.fail_once = False
            raise RuntimeError("mark write down")
        return super().execute()


class _FlakyRedis(_FakeRedis):
    """The first mark write fails, as it can in the same outage."""

    def __init__(self):
        super().__init__()
        self.fail_once = True

    def pipeline(self):
        return _FailingPipeline(self.store, self.expires, self)

    def setex(self, key, ttl, value):
        if self.fail_once:
            self.fail_once = False
            raise RuntimeError("mark write down")
        super().setex(key, ttl, value)


class _RecoveringPipeline(_FakePipeline):
    def __init__(self, store, expires, redis):
        super().__init__(store, expires)
        self.redis = redis

    def execute(self):
        is_mark = bool(self.ops and self.ops[0][0] == "delete")
        if is_mark:
            self.redis.mark_attempts += 1
        if self.redis.down:
            raise RuntimeError("redis down")
        result = super().execute()
        if is_mark:
            self.redis.mark_landed.set()
            with self.redis.cond:
                self.redis.marked.add(self.ops[0][1])
                self.redis.cond.notify_all()
        return result


class _RecoveringRedis(_FakeRedis):
    """A full-profile client that stays down until the test recovers it."""

    def __init__(self):
        super().__init__()
        self.down = False
        self.mark_attempts = 0
        self.mark_landed = threading.Event()
        self.marked = set()
        self.cond = threading.Condition()

    def pipeline(self):
        return _RecoveringPipeline(self.store, self.expires, self)

    def wait_for_mark(self, key, timeout=2.0):
        with self.cond:
            return self.cond.wait_for(
                lambda: key in self.marked, timeout=timeout,
            )


class _ManualEvent:
    """A retry event controlled by the test with a real condition."""

    def __init__(self):
        self.cond = threading.Condition()
        self._is_set = False
        self._released = False
        self.set_calls = 0
        self.wait_calls = []
        self.waiting_count = 0

    def set(self):
        with self.cond:
            self.set_calls += 1
            self._is_set = True
            self.cond.notify_all()

    def clear(self):
        with self.cond:
            self._is_set = False

    def release_wait(self):
        with self.cond:
            self._released = True
            self.cond.notify_all()

    def wait(self, timeout=None):
        with self.cond:
            self.wait_calls.append(timeout)
            self.waiting_count += 1
            self.cond.notify_all()
            self.cond.wait_for(
                lambda: self._released or self._is_set, timeout=5,
            )
            self._released = False
            return self._is_set

    def wait_for_count(self, count, timeout=2.0):
        with self.cond:
            return self.cond.wait_for(
                lambda: self.waiting_count >= count, timeout=timeout,
            )


def _error(frames):
    for frame in frames:
        if frame.get("type") == "error":
            return frame
    raise AssertionError(f"no error frame: {frames}")


class ResumeTestCase(StreamV2TestCase):
    maxDiff = None

    def setUp(self):
        super().setUp()
        self.turn = self._create_turn("failed")
        spec = importlib.util.find_spec("orchestration.turn_buffer")
        if spec is not None:
            from orchestration import turn_buffer

            turn_buffer.reset_turn_buffers()
            self.addCleanup(turn_buffer.reset_turn_buffers)

    def _buffer_module(self):
        spec = importlib.util.find_spec("orchestration.turn_buffer")
        self.assertIsNotNone(
            spec, "orchestration.turn_buffer (217a-3-1) is missing",
        )
        from orchestration import turn_buffer

        return turn_buffer

    def _buffer(self):
        return self._buffer_module().get_turn_buffer()

    async def _append(self, frames, turn_id=None, room=None):
        return await self._buffer().append(
            frames, turn_id=turn_id or self.turn.pk, room=room or self.room,
        )

    async def _open(self):
        comm, _chosen = await self._connect(hello=True)
        return comm

    async def _resume(self, comm, turn_id, last_seq):
        await comm.send_json_to({
            "type": "turn.resume",
            "turn_id": str(turn_id),
            "last_seq": last_seq,
        })

    async def _wait_for_error(self, comm, code, timeout=5.0):
        frames = await self._drain(
            comm,
            done=lambda seen: any(
                frame.get("type") == "error"
                and frame.get("code") == code for frame in seen
            ),
            timeout=timeout,
        )
        return frames

    async def _wait_for_resync(self, comm, timeout=5.0):
        return await self._drain(
            comm,
            done=lambda seen: any(
                frame.get("type") in ("turn.resync", "error")
                for frame in seen
            ),
            timeout=timeout,
        )

    async def _resume_on_new_socket(
        self, turn, *, last_seq=0, buffer=None,
    ):
        comm = await self._open()
        if buffer is not None:
            with patch.object(
                self._buffer_module(), "get_turn_buffer",
                return_value=buffer,
            ):
                await self._resume(comm, turn.pk, last_seq)
                return await self._wait_for_resync(comm)
        await self._resume(comm, turn.pk, last_seq)
        return await self._wait_for_resync(comm)

    async def _wait_for_close(self, comm, timeout=5.0):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            while not comm.output_queue.empty():
                output = await comm.receive_output(timeout=1)
                if output.get("type") == "websocket.close":
                    return output.get("code")
            await asyncio.sleep(0.02)
        return None

    async def _assert_open(self, comm):
        """A refusal keeps the socket: a room frame still reaches it."""
        await get_channel_layer().group_send(
            f"chat_{comm._room_id}",
            {"type": "typing_message", "from": MARKER},
        )
        seen = await self._drain(
            comm,
            done=lambda frames: any(
                frame.get("from") == MARKER for frame in frames
            ),
            timeout=3.0,
        )
        self.assertTrue(
            any(frame.get("from") == MARKER for frame in seen), seen,
        )

    # --- deliverable 1/2: the buffer gets exactly the group's frames -----

    def test_every_numbered_frame_lands_in_the_buffer(self):
        self.assertIn(
            "room", inspect.signature(build_stream_sink).parameters,
            "the sink cannot buffer without the room (217a-3-1)",
        )
        turn_id = str(self.turn.pk)

        async def scenario():
            comm = await self._open()
            transport = GroupStreamTransport(
                get_channel_layer(), f"chat_{self.room.id}",
            )
            sink = build_stream_sink(
                transport.send_chunk, transport.send_step,
                v2_transport=transport,
                room_id=self.room.id, user_id=self.user.id, room=self.room,
            )
            await sink.set_turn(turn_id)
            await sink.emit(TurnEvent(
                kind="started",
                data={"turn_id": turn_id, "request_message_id": 1},
            ))
            await sink.emit(TurnEvent(
                kind="text", text="hello ", channel="answer",
                segments=[TextSegment("text", "answer", "hello ")],
                data={"turn_id": turn_id},
            ))
            await sink.emit(TurnEvent(
                kind="text", text="world", channel="answer",
                segments=[TextSegment("text", "answer", "world")],
                data={"turn_id": turn_id},
            ))
            await sink.emit(TurnEvent(
                kind="harness", text="note", channel="harness",
                segments=[TextSegment("harness", "harness", "note")],
                data={"turn_id": turn_id},
            ))
            await sink.emit(TurnEvent(
                kind="tool_dispatch",
                data={
                    "turn_id": turn_id, "call_id": "call_1",
                    "name": "send_email", "input": {},
                },
            ))
            await sink.emit(TurnEvent(
                kind="tool_result",
                data={
                    "turn_id": turn_id, "id": "call_1", "name": "send_email",
                    "result": {"status": "success"}, "not_run": False,
                },
            ))
            await sink.emit(TurnEvent(
                kind="confirmation",
                data={
                    "turn_id": turn_id,
                    "approval_id": "ab12cd34",
                    "message": "Approve?",
                    "calls": [{
                        "call_id": "call_1", "tool_name": "send_email",
                        "tool_input": {"to": "a@b.c"}, "effects": ["send"],
                    }],
                    "effects": ["send"],
                    "tier": 1,
                    "expires_at": "2026-12-11T12:00:00+00:00",
                },
            ))
            pause = TurnEvent(
                kind="paused", pause_kind="approval",
                expires_at="2026-12-11T12:00:00+00:00",
                data={"turn_id": turn_id},
            )
            await sink.flush_held_text(pause)
            paused_frames, _, _ = sink.render_paused(pause)
            await sink.send_v2_frames(paused_frames)
            await sink.emit(TurnEvent(
                kind="resumed",
                data={
                    "turn_id": turn_id,
                    "approval_resolved": {
                        "approval_id": "ab12cd34",
                        "decision": "approved",
                        "by": "v2-owner",
                    },
                },
            ))
            await sink.emit(TurnEvent(
                kind="terminal",
                data={
                    "turn_id": turn_id, "frame": "turn.completed",
                    "fields": {"reason": "completed", "partial": False},
                },
            ))
            seen = await self._drain(
                comm,
                done=lambda frames: any(
                    frame.get("type") in TERMINAL_TYPES for frame in frames
                ),
            )
            buffered = await self._buffer().read(
                turn_id, -1, room=self.room,
            )
            await self._append([
                {
                    "v": 2, "type": "turn.queued", "turn_id": turn_id,
                    "position": 0, "depth": 0,
                },
                {"v": 2, "type": "notice", "seq": 99, "text": "no turn"},
            ])
            filtered = await self._buffer().read(
                turn_id, -1, room=self.room,
            )
            return seen, buffered, filtered

        seen, buffered, filtered = self._run(scenario())
        self.assertTrue(buffered, "the buffer kept nothing")
        self.assertEqual(buffered, self._turn_frames(seen, turn_id=self.turn.pk))
        # turn.queued has no seq and the last frame has no turn_id.
        self.assertEqual(filtered, buffered)

    def test_a_failed_append_keeps_the_turn_and_denies_replay(self):
        turn_buffer = self._buffer_module()
        self.llm.queue(_response([_text("all good")]))

        async def scenario():
            comm = await self._open()
            with patch.object(
                turn_buffer.TurnBuffer, "_store",
                side_effect=RuntimeError("buffer down"),
            ):
                stored = await self._append([_frame(self.turn.pk, 0)])
                await self._send(comm, "@kazi hello")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="completed").exists(),
                ))
                await self.runner.drain(timeout=15)
            seen = await self._drain(
                comm,
                done=lambda frames: any(
                    frame.get("type") in TERMINAL_TYPES for frame in frames
                ),
            )
            turn = await sync_to_async(
                Turn.objects.filter(state="completed").first,
            )()
            with patch(
                "chatbot.consumers._resync_state",
                side_effect=RuntimeError("turn read failed"),
            ):
                await self._resume(comm, turn.pk, 0)
                denied = await self._wait_for_error(
                    comm, "resume_unavailable",
                )
            return stored, seen, denied, turn.pk

        stored, seen, denied, turn_id = self._run(scenario())
        self.assertFalse(stored)
        self.assertTrue(
            any(frame.get("type") == "turn.completed" for frame in seen),
            seen,
        )
        self.assertEqual(_error(denied)["code"], "resume_unavailable")
        self.assertEqual(_error(denied)["turn_id"], str(turn_id))

    # --- deliverable 3: exactly one replay answer -----------------------

    def test_a_resume_replays_after_the_clients_last_seq(self):
        turn_id = str(self.turn.pk)
        Turn.objects.filter(pk=self.turn.pk).update(
            state="running", stream_seq=5,
        )

        async def scenario():
            await self._append([_frame(turn_id, seq) for seq in range(6)])
            comm = await self._open()
            await self._resume(comm, turn_id, 2)
            return await self._drain(comm)

        frames = self._run(scenario())
        got = self._turn_frames(frames, turn_id=self.turn.pk)
        self.assertEqual([frame["seq"] for frame in got], [3, 4, 5])
        self.assertEqual(len(got), 3)

    def test_an_out_of_run_terminal_lands_in_the_buffer(self):
        from orchestration.stream_seq import emit_terminal

        self.assertIn(
            "room", inspect.signature(emit_terminal).parameters,
            "emit_terminal cannot buffer without the room (217a-3-1)",
        )
        turn_id = str(self.turn.pk)

        async def scenario():
            seq = await sync_to_async(emit_terminal)(
                self.turn.pk, self.room.id, "turn.completed",
                room=self.room, reason="completed",
            )
            buffer = self._buffer()
            return seq, await buffer.read(turn_id, 0, room=self.room)

        seq, replayed = self._run(scenario())
        self.assertEqual(seq, 1)
        self.assertEqual(
            [frame["type"] for frame in replayed], ["turn.completed"],
        )

    def test_a_queued_turns_terminal_lands_in_the_buffer(self):
        from orchestration.stream_seq import (
            broadcast_terminal,
            build_terminal_frame,
        )

        self.assertIn(
            "room", inspect.signature(broadcast_terminal).parameters,
            "broadcast_terminal cannot buffer without the room (217a-3-1)",
        )
        turn_id = str(self.turn.pk)
        frame = build_terminal_frame(
            self.turn.pk, "turn.cancelled", 0, reason="user_cancel",
        )

        async def scenario():
            ok = await sync_to_async(broadcast_terminal)(
                self.room.id, frame, room=self.room,
            )
            buffer = self._buffer()
            return ok, await buffer.read(turn_id, -1, room=self.room)

        ok, replayed = self._run(scenario())
        self.assertTrue(ok)
        self.assertEqual(replayed, [frame])

    def test_a_replay_goes_to_one_socket_and_live_frames_keep_flowing(self):
        turn_id = str(self.turn.pk)
        Turn.objects.filter(pk=self.turn.pk).update(
            state="running", stream_seq=1,
        )

        async def scenario():
            await self._append([_frame(turn_id, 0), _frame(turn_id, 1)])
            first = await self._open()
            second = await self._open()
            await self._resume(first, turn_id, 0)
            first_seen = await self._drain(
                first,
                done=lambda frames: any(
                    frame.get("turn_id") == turn_id for frame in frames
                ),
            )
            second_seen = await self._drain(second)
            await get_channel_layer().group_send(
                f"chat_{self.room.id}", {
                    "type": "stream_v2",
                    "frames": [{"v": 2, "type": "typing", "from": MARKER}],
                },
            )
            first_live = await self._drain(
                first,
                done=lambda frames: any(
                    frame.get("from") == MARKER for frame in frames
                ),
            )
            second_live = await self._drain(
                second,
                done=lambda frames: any(
                    frame.get("from") == MARKER for frame in frames
                ),
            )
            return first_seen, second_seen, first_live, second_live

        first_seen, second_seen, first_live, second_live = self._run(scenario())
        self.assertEqual(
            [frame["seq"] for frame in self._turn_frames(first_seen)], [1],
        )
        # The replay never reached the room, and live frames did.
        self.assertEqual(self._turn_frames(second_seen), [])
        self.assertTrue(
            any(frame.get("from") == MARKER for frame in first_live),
        )
        self.assertTrue(
            any(frame.get("from") == MARKER for frame in second_live),
        )

    def test_a_buffered_terminal_is_sent_whatever_its_seq(self):
        turn_id = str(self.turn.pk)
        only_terminal = self._create_turn("failed")

        async def scenario():
            await self._append([
                _frame(turn_id, 0),
                _frame(turn_id, 1),
                _frame(turn_id, 1, "turn.completed", reason="completed"),
            ])
            await self._append(
                [_frame(only_terminal.pk, 600, "turn.completed")],
                turn_id=only_terminal.pk,
            )
            buffer = self._buffer()
            return (
                await buffer.read(turn_id, 1, room=self.room),
                await buffer.read(turn_id, 5, room=self.room),
                await buffer.read(only_terminal.pk, 0, room=self.room),
            )

        at_terminal, past_terminal, before_oldest = self._run(scenario())
        self.assertEqual(
            [frame["type"] for frame in at_terminal], ["turn.completed"],
        )
        self.assertEqual(
            [frame["type"] for frame in past_terminal], ["turn.completed"],
        )
        self.assertIsNone(before_oldest)

    def test_an_expired_buffer_is_unavailable(self):
        turn_buffer = self._buffer_module()
        turn_id = str(self.turn.pk)
        Turn.objects.filter(pk=self.turn.pk).update(
            state="running", stream_seq=1,
        )
        clock = PinnedClock()

        async def scenario():
            with clock.patcher(turn_buffer):
                await self._append([_frame(turn_id, 0), _frame(turn_id, 1)])
                clock.advance(turn_buffer.BUFFER_TTL_SECONDS + 1)
                comm = await self._open()
                await self._resume(comm, turn_id, 0)
                resync = await self._wait_for_resync(comm)
            error_comm = await self._open()
            with patch(
                "chatbot.consumers._resync_state",
                side_effect=RuntimeError("turn read failed"),
            ):
                await self._resume(error_comm, turn_id, 0)
                frames = await self._wait_for_error(
                    error_comm, "resume_unavailable",
                )
            return resync, frames

        resync, frames = self._run(scenario())
        self.assertEqual(
            [
                frame for frame in resync
                if frame.get("type") == "turn.resync"
            ],
            [{
                "v": 2, "type": "turn.resync",
                "turn_id": turn_id, "state": "running",
                "final_message_id": None, "active_part": None,
            }],
            resync,
        )
        self.assertEqual(_error(frames)["code"], "resume_unavailable")

    def test_past_500_frames_only_the_tail_resumes(self):
        turn_id = str(self.turn.pk)
        total = self._buffer_module().MAX_FRAMES + 5
        Turn.objects.filter(pk=self.turn.pk).update(
            state="running", stream_seq=total - 1,
        )

        async def scenario():
            await self._append([_frame(turn_id, seq) for seq in range(total)])
            first = await self._open()
            await self._resume(first, turn_id, 0)
            resync = await self._wait_for_resync(first)
            error_comm = await self._open()
            with patch(
                "chatbot.consumers._resync_state",
                side_effect=RuntimeError("turn read failed"),
            ):
                await self._resume(error_comm, turn_id, 0)
                denied = await self._wait_for_error(
                    error_comm, "resume_unavailable",
                )
            tail = await self._open()
            await self._resume(tail, turn_id, total - 2)
            replayed = await self._drain(tail)
            return resync, denied, replayed

        resync, denied, replayed = self._run(scenario())
        self.assertEqual(
            [
                frame for frame in resync
                if frame.get("type") == "turn.resync"
            ],
            [{
                "v": 2, "type": "turn.resync",
                "turn_id": turn_id, "state": "running",
                "final_message_id": None, "active_part": None,
            }],
            resync,
        )
        self.assertEqual(_error(denied)["code"], "resume_unavailable")
        got = self._turn_frames(replayed, turn_id=self.turn.pk)
        self.assertEqual([frame["seq"] for frame in got], [total - 1])

    def test_a_foreign_turn_and_a_missing_turn_answer_identically(self):
        other_room = Chatroom.objects.create()
        foreign = Turn.objects.create(
            room=other_room, user=self.user, state="running",
        )

        async def scenario():
            comm = await self._open()
            await self._resume(comm, foreign.pk, 0)
            foreign_error = await self._wait_for_error(comm, "resume_denied")
            await self._resume(comm, uuid.uuid4(), 0)
            missing_error = await self._wait_for_error(comm, "resume_denied")
            return foreign_error, missing_error

        foreign_seen, missing_seen = self._run(scenario())
        self.assertEqual(_error(foreign_seen), _error(missing_seen))
        self.assertEqual(_error(foreign_seen)["code"], "resume_denied")

    # --- deliverable 4: access at resume time --------------------------

    def test_a_revoked_member_and_a_failing_check_close_4003(self):
        turn_id = str(self.turn.pk)
        cases = (
            ("revoked", AsyncMock(return_value=False)),
            ("error", AsyncMock(side_effect=RuntimeError("lookup failed"))),
        )
        for label, check in cases:
            with self.subTest(case=label):
                async def scenario():
                    await self._append([_frame(turn_id, 0)])
                    comm = await self._open()
                    with patch(
                        "orchestration.security_policy.user_has_room_access",
                        new=check,
                    ):
                        await self._resume(comm, turn_id, 0)
                        return await self._wait_for_close(comm)

                # The regular room check closes 4003 too, at a random moment: here only the resume may.
                with patch("chatbot.consumers.random.uniform", return_value=3600):
                    self.assertEqual(self._run(scenario()), 4003)

    def test_a_malformed_resume_is_denied_without_a_read(self):
        turn_buffer = self._buffer_module()
        turn_id = str(self.turn.pk)
        cases = (
            {"turn_id": 123, "last_seq": 0},
            {"turn_id": turn_id, "last_seq": "1"},
            {"turn_id": turn_id, "last_seq": -1},
            {"turn_id": turn_id},
        )

        async def scenario():
            await self._append([_frame(turn_id, 0)])
            comm = await self._open()
            errors = []
            with patch.object(
                turn_buffer.TurnBuffer, "read",
                new=AsyncMock(side_effect=AssertionError("nothing may be read")),
            ) as read:
                for case in cases:
                    await comm.send_json_to({
                        "type": "turn.resume", **case,
                    })
                    seen = await self._wait_for_error(comm, "resume_denied")
                    errors.append(_error(seen))
                await self._assert_open(comm)
                self.assertEqual(read.await_count, 0)
            return errors

        errors = self._run(scenario())
        self.assertEqual(len(errors), len(cases))
        self.assertTrue(
            all(error["code"] == "resume_denied" for error in errors), errors,
        )

    # --- deliverable 5: abuse limits -----------------------------------

    def test_resume_limits_are_per_turn_and_per_minute(self):
        turn_id = str(self.turn.pk)
        turns = [self._create_turn("failed") for _ in range(6)]

        async def scenario():
            with patch(
                "chatbot.consumers._resync_state",
                side_effect=RuntimeError("turn read failed"),
            ):
                same = await self._open()
                await self._resume(same, turn_id, 0)
                await self._wait_for_error(same, "resume_unavailable")
                await self._resume(same, turn_id, 0)
                repeat = await self._wait_for_error(same, "resume_limited")
                rate = await self._open()
                codes = []
                for turn in turns:
                    await self._resume(rate, turn.pk, 0)
                    seen = await self._drain(
                        rate,
                        done=lambda frames: any(
                            frame.get("type") == "error" for frame in frames
                        ),
                    )
                    codes.append(_error(seen)["code"])
            await self._assert_open(same)
            await self._assert_open(rate)
            return repeat, codes

        repeat, codes = self._run(scenario())
        self.assertEqual(_error(repeat)["code"], "resume_limited")
        self.assertEqual(codes[:5], ["resume_unavailable"] * 5)
        self.assertEqual(codes[5], "resume_limited")

    # --- deliverable 1: caps and no plaintext --------------------------

    def test_the_stored_frames_hold_no_plaintext(self):
        turn_id = str(self.turn.pk)

        async def scenario():
            await self._append([_frame(turn_id, 0, text=MARKER)])
            buffer = self._buffer()
            blobs = buffer.stored_blobs(turn_id)
            replayed = await buffer.read(turn_id, -1, room=self.room)
            return blobs, replayed

        blobs, replayed = self._run(scenario())
        self.assertTrue(blobs)
        for blob in blobs:
            self.assertNotIn(MARKER, blob)
        self.assertEqual(replayed[0]["text"], MARKER)

    def test_a_room_without_a_key_stores_nothing(self):
        room = Chatroom.objects.create()
        Chatroom.objects.filter(pk=room.pk).update(encryption_key="")
        room.refresh_from_db(fields=["encryption_key"])
        turn_id = str(self.turn.pk)

        async def scenario():
            buffer = self._buffer()
            stored = await buffer.append(
                [_frame(turn_id, 0)], turn_id=turn_id, room=room,
            )
            return stored, await buffer.read(turn_id, -1, room=room)

        stored, replayed = self._run(scenario())
        self.assertFalse(stored)
        self.assertIsNone(replayed)

    def test_lite_evicts_the_oldest_buffer(self):
        turn_buffer = self._buffer_module()
        first, second, third = (
            self._create_turn("failed") for _ in range(3)
        )

        async def scenario():
            buffer = turn_buffer.TurnBuffer(lite=True, max_live_buffers=2)
            for turn in (first, second, third):
                await buffer.append(
                    [_frame(turn.pk, 0)], turn_id=turn.pk, room=self.room,
                )
            return (
                await buffer.read(first.pk, -1, room=self.room),
                await buffer.read(second.pk, -1, room=self.room),
                await buffer.read(third.pk, -1, room=self.room),
            )

        oldest, middle, newest = self._run(scenario())
        self.assertIsNone(oldest)
        self.assertIsNotNone(middle)
        self.assertIsNotNone(newest)

    def test_full_profile_keeps_one_shared_list(self):
        turn_buffer = self._buffer_module()
        fake = _FakeRedis()
        turn_id = str(self.turn.pk)

        async def scenario():
            with patch.object(
                turn_buffer.TurnBuffer, "_client", return_value=fake,
            ):
                buffer = turn_buffer.TurnBuffer(lite=False, max_frames=3)
                for seq in range(5):
                    await buffer.append(
                        [_frame(turn_id, seq)],
                        turn_id=turn_id, room=self.room,
                    )
                return await buffer.read(turn_id, 3, room=self.room)

        replayed = self._run(scenario())
        self.assertEqual([frame["seq"] for frame in replayed], [4])
        self.assertEqual(len(fake.store[f"turnbuf:{turn_id}"]), 3)
        self.assertTrue(fake.expires)
        self.assertEqual(
            fake.expires[f"turnbuf:{turn_id}"],
            turn_buffer.BUFFER_TTL_SECONDS,
        )

    def test_a_missing_full_profile_key_is_unavailable(self):
        turn_buffer = self._buffer_module()
        fake = _FakeRedis()
        turn_id = str(self.turn.pk)
        Turn.objects.filter(pk=self.turn.pk).update(
            state="running", stream_seq=0,
        )

        async def scenario():
            buffer = turn_buffer.TurnBuffer(lite=False)
            with patch.object(
                turn_buffer, "get_turn_buffer", return_value=buffer,
            ), patch.object(
                turn_buffer.TurnBuffer, "_client", return_value=fake,
            ):
                comm = await self._open()
                await self._resume(comm, turn_id, 0)
                resync = await self._wait_for_resync(comm)
                error_comm = await self._open()
                with patch(
                    "chatbot.consumers._resync_state",
                    side_effect=RuntimeError("turn read failed"),
                ):
                    await self._resume(error_comm, turn_id, 0)
                    frames = await self._wait_for_error(
                        error_comm, "resume_unavailable",
                    )
            return resync, frames

        resync, frames = self._run(scenario())
        self.assertEqual(
            [
                frame for frame in resync
                if frame.get("type") == "turn.resync"
            ],
            [{
                "v": 2, "type": "turn.resync",
                "turn_id": turn_id, "state": "running",
                "final_message_id": None, "active_part": None,
            }],
            resync,
        )
        self.assertEqual(_error(frames)["code"], "resume_unavailable")

    def test_a_gap_in_the_buffer_is_unavailable(self):
        turn_id = str(self.turn.pk)
        Turn.objects.filter(pk=self.turn.pk).update(
            state="running", stream_seq=5,
        )

        async def scenario():
            await self._append([
                _frame(turn_id, seq) for seq in (0, 1, 2, 4, 5)
            ])
            comm = await self._open()
            await self._resume(comm, turn_id, 1)
            resync = await self._wait_for_resync(comm)
            error_comm = await self._open()
            with patch(
                "chatbot.consumers._resync_state",
                side_effect=RuntimeError("turn read failed"),
            ):
                await self._resume(error_comm, turn_id, 1)
                frames = await self._wait_for_error(
                    error_comm, "resume_unavailable",
                )
            return resync, frames

        resync, frames = self._run(scenario())
        self.assertEqual(
            [
                frame for frame in resync
                if frame.get("type") == "turn.resync"
            ],
            [{
                "v": 2, "type": "turn.resync",
                "turn_id": turn_id, "state": "running",
                "final_message_id": None, "active_part": None,
            }],
            resync,
        )
        self.assertEqual(_error(frames)["code"], "resume_unavailable")

    def test_a_broken_buffer_is_never_replayed(self):
        from orchestration import tool_calls

        turn_buffer = self._buffer_module()
        fake = _FlakyRedis()
        turn_id = str(self.turn.pk)
        real = tool_calls.encrypt_body
        calls = {"count": 0}

        def flaky(room, value, *, turn_id, seq):
            calls["count"] += 1
            if calls["count"] == 2:
                return None
            return real(room, value, turn_id=turn_id, seq=seq)

        async def scenario():
            buffer = turn_buffer.TurnBuffer(lite=False)
            with patch.object(
                turn_buffer.TurnBuffer, "_client", return_value=fake,
            ), patch.object(tool_calls, "encrypt_body", side_effect=flaky):
                fake.fail_once = False
                await buffer.append(
                    [_frame(turn_id, 0)], turn_id=turn_id, room=self.room,
                )
                fake.fail_once = True
                # The key fails here, and the mark write fails too.
                await buffer.append(
                    [_frame(turn_id, 1)], turn_id=turn_id, room=self.room,
                )
                await buffer.append(
                    [_frame(turn_id, 2, "turn.completed")],
                    turn_id=turn_id, room=self.room,
                )
                return await buffer.read(turn_id, 0, room=self.room)

        self.assertIsNone(self._run(scenario()))

    def test_a_slow_redis_never_holds_the_live_frame(self):
        turn_buffer = self._buffer_module()
        gate = threading.Event()
        fake = _BlockingRedis(gate)
        self.llm.queue(_response([_text("still sent")]))

        async def scenario():
            buffer = turn_buffer.TurnBuffer(lite=False)
            comm = await self._open()
            try:
                with patch.object(
                    turn_buffer, "get_turn_buffer", return_value=buffer,
                ), patch.object(
                    turn_buffer.TurnBuffer, "_client", return_value=fake,
                ):
                    await self._send(comm, "@kazi hello")
                    self.assertTrue(await self._wait_for(
                        lambda: Turn.objects.filter(
                            state="completed",
                        ).exists(),
                    ))
                    await self.runner.drain(timeout=30)
                seen = await self._drain(
                    comm,
                    done=lambda frames: any(
                        frame.get("type") in TERMINAL_TYPES
                        for frame in frames
                    ),
                )
            finally:
                gate.set()
            turn = await sync_to_async(
                Turn.objects.filter(state="completed").first,
            )()
            with patch(
                "chatbot.consumers._resync_state",
                side_effect=RuntimeError("turn read failed"),
            ):
                await self._resume(comm, turn.pk, 0)
                denied = await self._wait_for_error(
                    comm, "resume_unavailable",
                )
            return seen, denied

        seen, denied = self._run(scenario())
        self.assertTrue(
            any(frame.get("type") == "turn.completed" for frame in seen),
            seen,
        )
        self.assertEqual(_error(denied)["code"], "resume_unavailable")

    def test_a_sweep_reads_one_room_per_batch(self):
        from orchestration import turns as turns_mod

        for _ in range(3):
            self._create_turn("queued")
        counts = {"rooms": 0}
        real_execute = CursorWrapper.execute

        def counting_execute(cursor, sql, params=None):
            if "chatbot_chatroom" in sql:
                counts["rooms"] += 1
            return real_execute(cursor, sql, params)

        with patch.object(
            CursorWrapper, "execute", new=counting_execute,
        ):
            expired = turns_mod.expire_queued_for_key(
                self.room.id, self.user.id,
                timezone.now() + timedelta(seconds=1), reason="restart",
            )
        self.assertEqual(expired, 3)
        self.assertEqual(counts["rooms"], 1)

    def test_resume_rate_counts_before_the_lookup(self):
        async def scenario():
            comm = await self._open()
            for _ in range(5):
                await self._resume(comm, uuid.uuid4(), 0)
                await self._wait_for_error(comm, "resume_denied")
            counts = {"turns": 0}
            real_execute = CursorWrapper.execute

            def counting_execute(cursor, sql, params=None):
                if "orchestration_turn" in sql:
                    counts["turns"] += 1
                return real_execute(cursor, sql, params)

            with patch.object(
                CursorWrapper, "execute", new=counting_execute,
            ):
                await self._resume(comm, uuid.uuid4(), 0)
                frames = await self._wait_for_error(
                    comm, "resume_limited",
                )
            return frames, counts["turns"]

        frames, turn_queries = self._run(scenario())
        self.assertEqual(_error(frames)["code"], "resume_limited")
        self.assertEqual(turn_queries, 0)

    def test_a_runner_turn_resumes(self):
        self.llm.queue(_response([_text("runner reply")]))

        async def scenario():
            live_comm = await self._open()
            await self._send(live_comm, "@kazi hello")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="completed").exists(),
            ))
            await self.runner.drain(timeout=15)
            live = await self._drain(
                live_comm,
                done=lambda frames: any(
                    frame.get("type") in TERMINAL_TYPES for frame in frames
                ),
            )
            turn = await sync_to_async(
                Turn.objects.filter(state="completed").first,
            )()
            replay_comm = await self._open()
            await self._resume(replay_comm, turn.pk, 0)
            replayed = await self._drain(replay_comm)
            return live, replayed, turn.pk

        live, replayed, turn_id = self._run(scenario())
        expected = [
            frame for frame in self._turn_frames(live, turn_id=turn_id)
            if frame["seq"] > 0
        ]
        self.assertTrue(expected)
        self.assertEqual(
            self._turn_frames(replayed, turn_id=turn_id), expected,
        )

    def test_session_ready_keeps_resumable_false(self):
        async def scenario():
            comm, _ = await self._connect(hello=False)
            await comm.send_json_to({"type": "hello", "protocols": [1]})
            return await self._drain(comm)

        frames = self._run(scenario())
        ready = next(frame for frame in frames if frame.get("type") == "session.ready")
        self.assertIs(ready["resumable"], False)

    def test_a_lost_frame_before_the_terminal_is_unavailable(self):
        turn_buffer = self._buffer_module()
        turn_id = str(self.turn.pk)
        real_store = turn_buffer.TurnBuffer._store
        calls = {"count": 0}

        def flaky_store(buffer, tid, blobs):
            calls["count"] += 1
            if calls["count"] == 2:
                raise RuntimeError("store down")
            return real_store(buffer, tid, blobs)

        async def scenario():
            with patch.object(
                turn_buffer.TurnBuffer, "_store", autospec=True,
                side_effect=flaky_store,
            ):
                await self._append([_frame(turn_id, 0), _frame(turn_id, 1)])
                await self._append([_frame(turn_id, 2)])
                await self._append([_frame(turn_id, 3, "turn.completed")])
            comm = await self._open()
            await self._resume(comm, turn_id, 1)
            resync = await self._wait_for_resync(comm)
            error_comm = await self._open()
            with patch(
                "chatbot.consumers._resync_state",
                side_effect=RuntimeError("turn read failed"),
            ):
                await self._resume(error_comm, turn_id, 1)
                frames = await self._wait_for_error(
                    error_comm, "resume_unavailable",
                )
            return resync, frames

        resync, frames = self._run(scenario())
        # Contiguity can't see a hole right before a terminal: only the
        # broken mark keeps "turn.completed" alone from passing as complete.
        self.assertEqual(
            [
                frame for frame in resync
                if frame.get("type") == "turn.resync"
            ],
            [{
                "v": 2, "type": "turn.resync",
                "turn_id": turn_id, "state": "ended",
                "final_message_id": None, "active_part": None,
            }],
            resync,
        )
        self.assertFalse(
            any(frame.get("type") == "turn.completed" for frame in frames),
            frames,
        )
        self.assertEqual(_error(frames)["code"], "resume_unavailable")

    def test_another_worker_never_replays_a_broken_turn(self):
        turn_buffer = self._buffer_module()
        fake = _FakeRedis()
        turn_id = str(self.turn.pk)

        async def scenario():
            with patch.object(
                turn_buffer.TurnBuffer, "_client", return_value=fake,
            ):
                worker_a = turn_buffer.TurnBuffer(lite=False)
                worker_b = turn_buffer.TurnBuffer(lite=False)
                await worker_a.append(
                    [_frame(turn_id, 0)], turn_id=turn_id, room=self.room,
                )
                with patch.object(
                    turn_buffer.TurnBuffer, "_store",
                    side_effect=RuntimeError("store down"),
                ):
                    await worker_a.append(
                        [_frame(turn_id, 1)], turn_id=turn_id,
                        room=self.room,
                    )
                # Worker B has no in-process memory of the break: only the
                # shared sentinel can tell it.
                return await worker_b.read(turn_id, 0, room=self.room)

        self.assertIsNone(self._run(scenario()))

    # --- 217a-3-2: turn.resync, resumable, and the #379 fixes --------

    def test_every_unreplayable_resume_answers_turn_resync(self):
        from chatbot.kazi_messages import get_kazi_member
        from django.contrib.auth import get_user_model
        from orchestration import turn_buffer

        clock = PinnedClock()
        causes = (
            "expired", "broken", "evicted", "before_oldest",
            "missing_key", "gap",
        )
        states = ("running", "paused", "completed")
        turns = {}
        replies = {}
        kazi = get_kazi_member()
        User = get_user_model()
        for cause in causes:
            for state in states:
                user = self.user
                if state != "completed":
                    user = User.objects.create_user(
                        username=f"resync-{cause}-{state}",
                        password="pw",  # nosec B106 - fake test credential
                    )
                turn = self._create_turn(state, user=user)
                turns[(cause, state)] = turn
                if state == "completed":
                    reply = Message.objects.create(
                        member=kazi, content="saved reply",
                        timestamp=timezone.now(),
                    )
                    Message.objects.filter(pk=reply.pk).update(
                        turn_id=str(turn.pk),
                    )
                    replies[str(turn.pk)] = reply.id
        evictors = [self._create_turn("failed") for _ in states]

        async def scenario():
            answers = {}
            with clock.patcher(turn_buffer):
                for state in states:
                    turn = turns[("expired", state)]
                    await self._append(
                        [_frame(turn.pk, 0)], turn_id=turn.pk,
                    )
                clock.advance(turn_buffer.BUFFER_TTL_SECONDS + 1)
                for state in states:
                    answers[("expired", state)] = (
                        await self._resume_on_new_socket(
                            turns[("expired", state)],
                        )
                    )
            with patch.object(
                turn_buffer.TurnBuffer, "_store",
                side_effect=RuntimeError("store down"),
            ):
                for state in states:
                    turn = turns[("broken", state)]
                    await self._append(
                        [_frame(turn.pk, 0)], turn_id=turn.pk,
                    )
            for state in states:
                answers[("broken", state)] = (
                    await self._resume_on_new_socket(
                        turns[("broken", state)],
                    )
                )
            for index, state in enumerate(states):
                turn = turns[("evicted", state)]
                buffer = turn_buffer.TurnBuffer(
                    lite=True, max_live_buffers=1,
                )
                await buffer.append(
                    [_frame(turn.pk, 0)], turn_id=turn.pk, room=self.room,
                )
                await buffer.append(
                    [_frame(evictors[index].pk, 0)],
                    turn_id=evictors[index].pk, room=self.room,
                )
                answers[("evicted", state)] = (
                    await self._resume_on_new_socket(turn, buffer=buffer)
                )
            for state in states:
                turn = turns[("before_oldest", state)]
                buffer = turn_buffer.TurnBuffer(lite=True, max_frames=1)
                await buffer.append(
                    [_frame(turn.pk, seq) for seq in (0, 1, 2)],
                    turn_id=turn.pk, room=self.room,
                )
                answers[("before_oldest", state)] = (
                    await self._resume_on_new_socket(turn, buffer=buffer)
                )
            for state in states:
                turn = turns[("missing_key", state)]
                buffer = turn_buffer.TurnBuffer(lite=False)
                with patch.object(
                    turn_buffer.TurnBuffer, "_client",
                    return_value=_FakeRedis(),
                ):
                    answers[("missing_key", state)] = (
                        await self._resume_on_new_socket(
                            turn, buffer=buffer,
                        )
                    )
            for state in states:
                turn = turns[("gap", state)]
                buffer = turn_buffer.TurnBuffer(lite=True, max_frames=10)
                await buffer.append(
                    [
                        _frame(turn.pk, seq)
                        for seq in (0, 1, 2, 4, 5)
                    ],
                    turn_id=turn.pk, room=self.room,
                )
                answers[("gap", state)] = (
                    await self._resume_on_new_socket(
                        turn, last_seq=1, buffer=buffer,
                    )
                )
            return answers

        answers = self._run(scenario())
        labels = {
            "running": "running", "paused": "paused",
            "completed": "ended",
        }
        for cause in causes:
            for state in states:
                with self.subTest(cause=cause, state=state):
                    turn = turns[(cause, state)]
                    expected = {
                        "v": 2, "type": "turn.resync",
                        "turn_id": str(turn.pk),
                        "state": labels[state],
                        "final_message_id": replies.get(str(turn.pk)), "active_part": None,
                    }
                    got = [
                        frame for frame in answers[(cause, state)]
                        if frame.get("type") == "turn.resync"
                    ]
                    self.assertEqual(
                        got, [expected], answers[(cause, state)],
                    )

    def test_turn_resync_maps_active_and_terminal_states(self):
        from chatbot.kazi_messages import get_kazi_member
        from django.contrib.auth import get_user_model

        kazi = get_kazi_member()
        User = get_user_model()
        labels = {
            "running": "running", "queued": "running",
            "committing": "running", "paused": "paused",
            "completed": "ended", "failed": "ended",
            "cancelled": "ended", "superseded": "ended",
            "expired": "ended",
        }
        turns = {}
        reply_ids = {}
        for state in labels:
            user = User.objects.create_user(
                username=f"resync-map-{state}",
                password="pw",  # nosec B106 - fake test credential
            )
            turn = self._create_turn(state, user=user)
            turns[state] = turn
            if state in ("completed", "failed"):
                reply = Message.objects.create(
                    member=kazi, content="saved reply",
                    timestamp=timezone.now(),
                )
                Message.objects.filter(pk=reply.pk).update(
                    turn_id=str(turn.pk),
                )
                reply_ids[state] = reply.id
            elif state in ("cancelled", "superseded", "expired"):
                prompt = Message.objects.create(
                    member=kazi, content="approval prompt",
                    timestamp=timezone.now(),
                )
                Message.objects.filter(pk=prompt.pk).update(
                    turn_id=str(turn.pk),
                )

        async def scenario():
            return {
                state: await self._resume_on_new_socket(turn)
                for state, turn in turns.items()
            }

        answers = self._run(scenario())
        for state in labels:
            with self.subTest(state=state):
                turn = turns[state]
                expected = {
                    "v": 2, "type": "turn.resync",
                    "turn_id": str(turn.pk),
                    "state": labels[state],
                    "final_message_id": reply_ids.get(state), "active_part": None,
                }
                got = [
                    frame for frame in answers[state]
                    if frame.get("type") == "turn.resync"
                ]
                self.assertEqual(got, [expected], answers[state])

    def test_cancelled_at_pause_and_superseded_prompt_are_not_final(
        self,
    ):
        from chatbot.kazi_messages import get_kazi_member
        from django.contrib.auth import get_user_model

        kazi = get_kazi_member()
        User = get_user_model()
        turns = {}
        for state in ("cancelled", "superseded"):
            user = User.objects.create_user(
                username=f"resync-prompt-{state}",
                password="pw",  # nosec B106 - fake test credential
            )
            turn = self._create_turn(state, user=user)
            prompt = Message.objects.create(
                member=kazi, content="approval prompt",
                timestamp=timezone.now(),
            )
            Message.objects.filter(pk=prompt.pk).update(
                turn_id=str(turn.pk),
            )
            turns[state] = turn

        async def scenario():
            return {
                state: await self._resume_on_new_socket(turn)
                for state, turn in turns.items()
            }

        answers = self._run(scenario())
        for state, turn in turns.items():
            with self.subTest(state=state):
                got = [
                    frame for frame in answers[state]
                    if frame.get("type") == "turn.resync"
                ]
                self.assertEqual(
                    got,
                    [{
                        "v": 2, "type": "turn.resync",
                        "turn_id": str(turn.pk), "state": "ended",
                        "final_message_id": None, "active_part": None,
                    }],
                    answers[state],
                )

    def test_pending_overflow_never_drops_an_evicted_turns_mark(self):
        from orchestration import turn_buffer

        fake = _RecoveringRedis()
        cap = 2
        turns = [self._create_turn("failed") for _ in range(3)]
        ids = [str(turn.pk) for turn in turns]
        worker_a = turn_buffer.TurnBuffer(
            lite=False, max_broken_turns=cap,
        )
        worker_b = turn_buffer.TurnBuffer(lite=False)
        self.addCleanup(worker_a.reset)
        self.addCleanup(worker_b.reset)
        self.addCleanup(setattr, fake, "down", False)

        async def scenario():
            with patch.object(
                turn_buffer.TurnBuffer, "_client", return_value=fake,
            ):
                await worker_a.append(
                    [_frame(ids[0], 0), _frame(ids[0], 1)],
                    turn_id=ids[0], room=self.room,
                )
                fake.down = True
                for tid in ids:
                    with patch.object(
                        turn_buffer.TurnBuffer, "_store",
                        side_effect=RuntimeError("store down"),
                    ):
                        await worker_a.append(
                            [_frame(tid, 2)], turn_id=tid,
                            room=self.room,
                        )
                fake.down = False
                landed = await asyncio.to_thread(
                    fake.wait_for_mark, f"turnbuf:{ids[0]}", 2.0,
                )
                with patch.object(
                    turn_buffer, "get_turn_buffer", return_value=worker_b,
                ):
                    frames = await self._resume_on_new_socket(
                        turns[0], last_seq=0,
                    )
                return landed, frames

        landed, frames = self._run(scenario())
        self.assertEqual(
            [
                frame for frame in frames
                if frame.get("type") == "turn.resync"
            ],
            [{
                "v": 2, "type": "turn.resync", "turn_id": ids[0],
                "state": "ended", "final_message_id": None, "active_part": None,
            }],
            frames,
        )
        self.assertTrue(landed, "evicted pending mark was never retried")

    def test_pending_overflow_marks_every_refused_turn(self):
        from orchestration import turn_buffer

        fake = _RecoveringRedis()
        cap = 2
        broken = [self._create_turn("failed") for _ in range(3)]
        turn = self._create_turn("failed")
        refused_id = str(turn.pk)
        worker_a = turn_buffer.TurnBuffer(
            lite=False, max_broken_turns=cap,
        )
        worker_b = turn_buffer.TurnBuffer(lite=False)
        self.addCleanup(worker_a.reset)
        self.addCleanup(worker_b.reset)
        self.addCleanup(setattr, fake, "down", False)

        async def scenario():
            with patch.object(
                turn_buffer.TurnBuffer, "_client", return_value=fake,
            ):
                await worker_a.append(
                    [_frame(refused_id, 0), _frame(refused_id, 1)],
                    turn_id=refused_id, room=self.room,
                )
                fake.down = True
                with patch.object(
                    turn_buffer.TurnBuffer, "_store",
                    side_effect=RuntimeError("store down"),
                ):
                    for broken_turn in broken:
                        await worker_a.append(
                            [_frame(broken_turn.pk, 0)],
                            turn_id=str(broken_turn.pk),
                            room=self.room,
                        )
                refused = await worker_a.append(
                    [_frame(refused_id, 2, "turn.completed")],
                    turn_id=refused_id, room=self.room,
                )
                fake.down = False
                landed = await asyncio.to_thread(
                    fake.wait_for_mark,
                    f"turnbuf:{refused_id}", 2.0,
                )
                with patch.object(
                    turn_buffer, "get_turn_buffer", return_value=worker_b,
                ):
                    frames = await self._resume_on_new_socket(
                        turn, last_seq=0,
                    )
                return refused, landed, frames

        refused, landed, frames = self._run(scenario())
        self.assertFalse(refused)
        self.assertEqual(
            [
                frame for frame in frames
                if frame.get("type") == "turn.resync"
            ],
            [{
                "v": 2, "type": "turn.resync",
                "turn_id": refused_id, "state": "ended",
                "final_message_id": None, "active_part": None,
            }],
            frames,
        )
        self.assertTrue(
            landed, "refused append was not marked broken",
        )

    def test_a_broken_turns_frames_do_not_reset_the_retry_backoff(self):
        from orchestration import turn_buffer

        fake = _RecoveringRedis()
        fake.down = True
        buffer = turn_buffer.TurnBuffer(lite=False)
        manual = _ManualEvent()
        buffer._retry_event = manual
        self.addCleanup(buffer.reset)
        self.addCleanup(setattr, fake, "down", False)
        tid = str(self.turn.pk)
        clock = PinnedClock()

        async def scenario():
            with clock.patcher(turn_buffer), patch.object(
                turn_buffer.TurnBuffer, "_client", return_value=fake,
            ):
                buffer._mark_broken(tid)
                self.assertTrue(
                    await asyncio.to_thread(
                        manual.wait_for_count, 1, 2.0,
                    ),
                )
                first_wait = manual.wait_calls[-1]
                attempts = fake.mark_attempts
                for seq in range(20):
                    self.assertFalse(
                        await buffer.append(
                            [_frame(tid, seq)], turn_id=tid,
                            room=self.room,
                        ),
                    )
                self.assertEqual(manual.set_calls, 0)
                self.assertEqual(fake.mark_attempts, attempts)
                self.assertEqual(manual.wait_calls[-1], first_wait)
                manual.release_wait()
                self.assertTrue(
                    await asyncio.to_thread(
                        manual.wait_for_count, 2, 2.0,
                    ),
                )
                self.assertGreater(fake.mark_attempts, attempts)
                return first_wait, manual.wait_calls[-1]

        first_wait, second_wait = self._run(scenario())
        self.assertEqual(
            second_wait,
            min(first_wait * 2, turn_buffer.BROKEN_RETRY_MAX_SECONDS),
        )

    def test_a_running_turn_resync_keeps_live_frames(self):
        turn = self._create_turn("running")

        async def scenario():
            other = await self._open()
            comm = await self._open()
            await self._resume(comm, turn.pk, 0)
            resync = await self._wait_for_resync(comm)
            other_frames = await self._drain(other)
            await get_channel_layer().group_send(
                f"chat_{self.room.id}", {
                    "type": "stream_v2",
                    "frames": [_frame(
                        turn.pk, 5, "notice", text=MARKER,
                    )],
                },
            )
            live = await self._drain(
                comm,
                done=lambda frames: any(
                    frame.get("type") == "notice"
                    and frame.get("text") == MARKER
                    for frame in frames
                ),
                timeout=3.0,
            )
            return resync, other_frames, live

        resync, other_frames, live = self._run(scenario())
        self.assertEqual(
            [
                frame for frame in resync
                if frame.get("type") == "turn.resync"
            ],
            [{
                "v": 2, "type": "turn.resync",
                "turn_id": str(turn.pk), "state": "running",
                "final_message_id": None, "active_part": None,
            }],
            resync,
        )
        self.assertFalse(
            any(
                frame.get("type") == "turn.resync"
                for frame in other_frames
            ),
            other_frames,
        )
        self.assertTrue(
            any(
                frame.get("type") == "notice"
                and frame.get("text") == MARKER
                for frame in live
            ),
            live,
        )

    def test_a_resync_read_error_answers_resume_unavailable(self):
        labels = {
            "running": "running", "paused": "paused",
            "completed": "ended",
        }
        for state in ("running", "paused", "completed"):
            with self.subTest(state=state):
                turn = self._create_turn(state)

                async def scenario(turn=turn, state=state):
                    first = await self._open()
                    await self._resume(first, turn.pk, 0)
                    first_frames = await self._wait_for_resync(first)
                    second = await self._open()
                    with patch(
                        "chatbot.consumers._resync_state",
                        side_effect=RuntimeError("turn read failed"),
                    ) as resync_read:
                        await self._resume(second, turn.pk, 0)
                        frames = await self._drain(
                            second,
                            done=lambda seen: any(
                                frame.get("type") == "error"
                                for frame in seen
                            ),
                        )
                    return first_frames, frames, resync_read

                first_frames, frames, resync_read = self._run(
                    scenario(),
                )
                self.assertEqual(
                    [
                        frame for frame in first_frames
                        if frame.get("type") == "turn.resync"
                    ],
                    [{
                        "v": 2, "type": "turn.resync",
                        "turn_id": str(turn.pk), "state": labels[state],
                        "final_message_id": None, "active_part": None,
                    }],
                    first_frames,
                )
                self.assertEqual(
                    frames,
                    [{
                        "v": 2, "type": "error",
                        "code": "resume_unavailable",
                        "message": (
                            "That turn can't be replayed. "
                            "Reload the messages."
                        ),
                        "turn_id": str(turn.pk),
                    }],
                    frames,
                )
                resync_read.assert_called_once_with(str(turn.pk))

    def test_a_frame_skip_before_an_out_of_run_terminal_still_replays(
        self,
    ):
        turn_id = str(self.turn.pk)
        Turn.objects.filter(pk=self.turn.pk).update(stream_seq=5)
        terminal = _frame(
            turn_id, 5, "turn.completed", reason="completed",
        )

        async def scenario():
            await self._append([
                _frame(turn_id, 0), _frame(turn_id, 1), terminal,
            ])
            comm = await self._open()
            await self._resume(comm, turn_id, 1)
            return await self._drain(
                comm,
                done=lambda seen: any(
                    frame.get("type") in TERMINAL_TYPES
                    or frame.get("type") in ("turn.resync", "error")
                    for frame in seen
                ),
                timeout=3.0,
            )

        frames = self._run(scenario())
        self.assertEqual(
            self._turn_frames(frames, turn_id=self.turn.pk),
            [terminal],
            frames,
        )
        self.assertEqual(
            [frame for frame in frames if frame.get("type") == "error"],
            [],
            frames,
        )

    def test_pending_broken_marks_are_bounded_and_fail_closed(self):
        turn_buffer = self._buffer_module()
        fake = _RecoveringRedis()
        fake.down = True
        buffer = turn_buffer.TurnBuffer(lite=False, max_broken_turns=3)
        self.addCleanup(buffer.reset)
        ids = [str(uuid.uuid4()) for _ in range(5)]

        async def scenario():
            with patch.object(
                turn_buffer.TurnBuffer, "_client", return_value=fake,
            ):
                for tid in ids:
                    buffer._mark_broken(tid)
                return (
                    len(buffer._pending_marks),
                    buffer._is_broken(ids[0]),
                )

        pending, oldest_broken = self._run(scenario())
        self.assertLessEqual(pending, 3)
        self.assertEqual(pending, 3)
        self.assertTrue(oldest_broken)

    def test_session_ready_is_resumable_on_v2_only(self):
        async def scenario():
            v2, _ = await self._connect(hello=True)
            v2_frames = getattr(v2, "_v2_initial", [])
            v1, _ = await self._connect(hello=False)
            await v1.send_json_to({"type": "hello", "protocols": [1]})
            v1_frames = await self._drain(v1)
            return v2_frames, v1_frames

        v2_frames, v1_frames = self._run(scenario())
        v2_ready = next(
            frame for frame in v2_frames
            if frame.get("type") == "session.ready"
        )
        v1_ready = next(
            frame for frame in v1_frames
            if frame.get("type") == "session.ready"
        )
        self.assertIs(v2_ready["resumable"], True)
        self.assertIs(v1_ready["resumable"], False)

    def test_a_worker_retries_a_failed_broken_mark_so_no_worker_replays(
        self,
    ):
        turn_buffer = self._buffer_module()
        fake = _RecoveringRedis()
        turn_id = str(self.turn.pk)

        async def scenario():
            with patch.object(
                turn_buffer.TurnBuffer, "_client", return_value=fake,
            ):
                worker_a = turn_buffer.TurnBuffer(lite=False)
                worker_b = turn_buffer.TurnBuffer(lite=False)
                self.addCleanup(worker_a.reset)
                self.addCleanup(worker_b.reset)
                await worker_a.append(
                    [_frame(turn_id, 0)], turn_id=turn_id, room=self.room,
                )
                fake.down = True
                with patch.object(
                    turn_buffer.TurnBuffer, "_store",
                    side_effect=RuntimeError("store down"),
                ):
                    failed = await worker_a.append(
                        [_frame(turn_id, 1)], turn_id=turn_id,
                        room=self.room,
                    )
                fake.down = False
                blocked = await worker_a.append(
                    [_frame(turn_id, 2, "turn.completed")],
                    turn_id=turn_id, room=self.room,
                )
                landed = await asyncio.to_thread(
                    fake.mark_landed.wait, 3,
                )
                self.assertTrue(landed, "broken mark was never retried")
                prefix = await worker_b.read(
                    turn_id, 0, room=self.room,
                )
                with patch.object(
                    turn_buffer, "get_turn_buffer", return_value=worker_b,
                ):
                    comm = await self._open()
                    await self._resume(comm, turn_id, 0)
                    frames = await self._wait_for_resync(comm)
                return failed, blocked, prefix, frames

        failed, blocked, prefix, frames = self._run(scenario())
        self.assertFalse(failed)
        self.assertFalse(blocked)
        self.assertIsNone(prefix)
        self.assertEqual(
            [
                frame for frame in frames
                if frame.get("type") == "turn.resync"
            ],
            [{
                "v": 2, "type": "turn.resync", "turn_id": turn_id,
                "state": "ended", "final_message_id": None, "active_part": None,
            }],
            frames,
        )

    def _overflowing_worker(self, fake):
        """A worker with room for one pending mark, and two turns that lost a frame while Redis was down."""
        turn_buffer = self._buffer_module()
        worker = turn_buffer.TurnBuffer(lite=False, max_broken_turns=1)
        self.addCleanup(worker.reset)
        self.addCleanup(setattr, fake, "down", False)
        fake.down = True
        lost = [str(uuid.uuid4()) for _ in range(2)]
        for tid in lost:
            self.assertFalse(worker.append_sync([_frame(tid, 0)], turn_id=tid, room=self.room))
        self.assertEqual(len(worker._overflow_marks), 1)
        return worker, lost

    def test_after_redis_recovers_every_mark_is_written_and_the_retries_end(self):
        turn_buffer = self._buffer_module()
        fake = _RecoveringRedis()
        with patch.object(turn_buffer.TurnBuffer, "_client", return_value=fake):
            worker, lost = self._overflowing_worker(fake)
            retries = worker._retry_thread
            fake.down = False
            for tid in lost:
                self.assertTrue(fake.wait_for_mark(worker._key(tid), timeout=5))
            retries.join(timeout=5)
            self.assertFalse(retries.is_alive())
        self.assertEqual((dict(worker._pending_marks), dict(worker._overflow_marks)), ({}, {}))

    def test_a_turn_that_lost_nothing_replays_while_other_marks_wait(self):
        turn_buffer = self._buffer_module()
        fake = _RecoveringRedis()

        class MarksFail(_RecoveringPipeline):
            def execute(self):
                if self.ops and self.ops[0][0] == "delete":
                    raise RuntimeError("mark write down")
                return super().execute()

        with patch.object(turn_buffer.TurnBuffer, "_client", return_value=fake):
            # Before the retries start: a pipeline they already hold would not change.
            fake.pipeline = lambda: MarksFail(fake.store, fake.expires, fake)
            worker, _lost = self._overflowing_worker(fake)
            fake.down = False
            healthy = str(self.turn.pk)
            sent = [_frame(healthy, 0), _frame(healthy, 1)]
            self.assertTrue(worker.append_sync(sent, turn_id=healthy, room=self.room))
            other = turn_buffer.TurnBuffer(lite=False)
            self.addCleanup(other.reset)
            replay = async_to_sync(other.read)(healthy, 0, room=self.room)
            self.assertEqual(len(worker._overflow_marks), 1)
        self.assertEqual(replay, sent[1:])

    def test_broken_set_is_bounded_and_pruned_turn_is_not_replayed(self):
        turn_buffer = self._buffer_module()
        bound = turn_buffer.MAX_BROKEN_TURNS
        for lite in (True, False):
            with self.subTest(profile="lite" if lite else "full"):
                fake = _FakeRedis()
                buffer = turn_buffer.TurnBuffer(
                    lite=lite, max_live_buffers=bound + 10,
                )
                ids = [str(uuid.uuid4()) for _ in range(bound + 10)]

                async def scenario(buffer=buffer, fake=fake, ids=ids):
                    with patch.object(
                        turn_buffer.TurnBuffer, "_client",
                        return_value=fake,
                    ):
                        await buffer.append(
                            [_frame(ids[0], 0)], turn_id=ids[0],
                            room=self.room,
                        )
                        buffer._mark_broken(ids[0])
                        for tid in ids[1:]:
                            buffer._mark_broken(tid)
                        oldest = await buffer.read(
                            ids[0], -1, room=self.room,
                        )
                        return len(buffer._broken), oldest

                size, oldest = self._run(scenario())
                self.assertLessEqual(size, bound)
                self.assertEqual(size, bound)
                self.assertIsNone(oldest)

    def test_a_lost_terminal_prefix_answers_turn_resync(self):
        from orchestration import turn_buffer

        fake = _RecoveringRedis()
        turn = self._create_turn("failed", stream_seq=2)
        tid = str(turn.pk)
        worker_a = turn_buffer.TurnBuffer(lite=False)
        worker_b = turn_buffer.TurnBuffer(lite=False)
        self.addCleanup(worker_a.reset)
        self.addCleanup(worker_b.reset)
        self.addCleanup(setattr, fake, "down", False)

        async def scenario():
            with patch.object(
                turn_buffer.TurnBuffer, "_client", return_value=fake,
            ):
                await worker_a.append(
                    [_frame(tid, 0), _frame(tid, 1)],
                    turn_id=tid, room=self.room,
                )
                fake.down = True
                failed = await worker_a.append(
                    [_frame(
                        tid, 2, "turn.completed", reason="completed",
                    )],
                    turn_id=tid, room=self.room,
                )
                with patch.object(
                    turn_buffer, "get_turn_buffer", return_value=worker_b,
                ):
                    frames = await self._resume_on_new_socket(
                        turn, last_seq=0,
                    )
                return failed, frames

        failed, frames = self._run(scenario())
        self.assertFalse(failed)
        self.assertEqual(
            [
                frame for frame in frames
                if frame.get("type") == "turn.resync"
            ],
            [{
                "v": 2, "type": "turn.resync", "turn_id": tid,
                "state": "ended", "final_message_id": None, "active_part": None,
            }],
            frames,
        )
        self.assertEqual(
            self._turn_frames(frames, turn_id=turn.pk), [], frames,
        )

    def test_an_in_run_lost_terminal_prefix_answers_turn_resync(self):
        from orchestration import turn_buffer

        fake = _RecoveringRedis()
        turn = self._create_turn("completed", stream_seq=1)
        tid = str(turn.pk)
        worker_a = turn_buffer.TurnBuffer(lite=False)
        worker_b = turn_buffer.TurnBuffer(lite=False)
        self.addCleanup(worker_a.reset)
        self.addCleanup(worker_b.reset)
        self.addCleanup(setattr, fake, "down", False)

        async def scenario():
            with patch.object(
                turn_buffer.TurnBuffer, "_client", return_value=fake,
            ):
                await worker_a.append(
                    [_frame(tid, 0), _frame(tid, 1)],
                    turn_id=tid, room=self.room,
                )
                fake.down = True
                failed = await worker_a.append(
                    [_frame(
                        tid, 2, "turn.completed", reason="completed",
                    )],
                    turn_id=tid, room=self.room,
                )
                with patch.object(
                    turn_buffer, "get_turn_buffer", return_value=worker_b,
                ):
                    frames = await self._resume_on_new_socket(
                        turn, last_seq=0,
                    )
                return failed, frames

        failed, frames = self._run(scenario())
        self.assertFalse(failed)
        self.assertEqual(
            [
                frame for frame in frames
                if frame.get("type") == "turn.resync"
            ],
            [{
                "v": 2, "type": "turn.resync", "turn_id": tid,
                "state": "ended", "final_message_id": None, "active_part": None,
            }],
            frames,
        )
        self.assertEqual(
            self._turn_frames(frames, turn_id=turn.pk), [], frames,
        )

    def test_a_lost_pause_prefix_answers_turn_resync_paused(self):
        from orchestration import turn_buffer

        fake = _RecoveringRedis()
        turn = self._create_turn("paused", stream_seq=2)
        tid = str(turn.pk)
        worker_a = turn_buffer.TurnBuffer(lite=False)
        worker_b = turn_buffer.TurnBuffer(lite=False)
        self.addCleanup(worker_a.reset)
        self.addCleanup(worker_b.reset)
        self.addCleanup(setattr, fake, "down", False)

        async def scenario():
            with patch.object(
                turn_buffer.TurnBuffer, "_client", return_value=fake,
            ):
                await worker_a.append(
                    [_frame(tid, 0), _frame(tid, 1)],
                    turn_id=tid, room=self.room,
                )
                fake.down = True
                failed = await worker_a.append(
                    [_frame(tid, 2, "turn.paused", reason="approval")],
                    turn_id=tid, room=self.room,
                )
                with patch.object(
                    turn_buffer, "get_turn_buffer", return_value=worker_b,
                ):
                    frames = await self._resume_on_new_socket(
                        turn, last_seq=0,
                    )
                return failed, frames

        failed, frames = self._run(scenario())
        self.assertFalse(failed)
        self.assertEqual(
            [
                frame for frame in frames
                if frame.get("type") == "turn.resync"
            ],
            [{
                "v": 2, "type": "turn.resync", "turn_id": tid,
                "state": "paused", "final_message_id": None, "active_part": None,
            }],
            frames,
        )
        self.assertEqual(
            self._turn_frames(frames, turn_id=turn.pk), [], frames,
        )

    def test_a_full_healthy_replay_of_an_ended_turn_is_sent(self):
        from chatbot.kazi_messages import get_kazi_member
        from orchestration import turn_buffer

        fake = _FakeRedis()
        turn = self._create_turn("completed", stream_seq=2)
        tid = str(turn.pk)
        reply = Message.objects.create(
            member=get_kazi_member(), content="saved reply",
            timestamp=timezone.now(),
        )
        Message.objects.filter(pk=reply.pk).update(turn_id=tid)
        frames_in = [
            _frame(tid, 0), _frame(tid, 1),
            _frame(
                tid, 2, "turn.completed", reason="completed",
                final_message_id=reply.id,
            ),
        ]
        worker = turn_buffer.TurnBuffer(lite=False)
        self.addCleanup(worker.reset)

        async def scenario():
            with patch.object(
                turn_buffer.TurnBuffer, "_client", return_value=fake,
            ):
                await worker.append(
                    frames_in, turn_id=tid, room=self.room,
                )
                with patch.object(
                    turn_buffer, "get_turn_buffer", return_value=worker,
                ):
                    comm = await self._open()
                    await self._resume(comm, tid, 0)
                    return await self._drain(
                        comm,
                        done=lambda seen: any(
                            frame.get("type") in TERMINAL_TYPES
                            or frame.get("type") in ("turn.resync", "error")
                            for frame in seen
                        ),
                        timeout=3.0,
                    )

        frames = self._run(scenario())
        self.assertEqual(
            self._turn_frames(frames, turn_id=turn.pk),
            frames_in[1:],
            frames,
        )
        self.assertEqual(
            [
                frame.get("type") for frame in frames
                if frame.get("type") in ("turn.resync", "error")
            ],
            [],
            frames,
        )

    def test_an_empty_replay_at_last_seq_still_sends_nothing(self):
        from orchestration import turn_buffer

        fake = _FakeRedis()
        turn = self._create_turn("running", stream_seq=3)
        tid = str(turn.pk)
        worker = turn_buffer.TurnBuffer(lite=False)
        self.addCleanup(worker.reset)

        async def scenario():
            with patch.object(
                turn_buffer.TurnBuffer, "_client", return_value=fake,
            ):
                await worker.append(
                    [_frame(tid, seq) for seq in range(4)],
                    turn_id=tid, room=self.room,
                )
                with patch.object(
                    turn_buffer, "get_turn_buffer", return_value=worker,
                ):
                    comm = await self._open()
                    await self._resume(comm, tid, 3)
                    await self._resume(comm, tid, 3)
                    return await self._wait_for_error(
                        comm, "resume_limited",
                    )

        frames = self._run(scenario())
        self.assertEqual(
            [frame.get("type") for frame in frames], ["error"], frames,
        )
        self.assertEqual(frames[0].get("code"), "resume_limited")

    def test_turn_resync_carries_the_open_part(self):
        from django.contrib.auth import get_user_model
        from orchestration import turn_buffer

        User = get_user_model()
        for channel in ("pending", "answer"):
            for buffer_gone in (False, True):
                with self.subTest(channel=channel, buffer_gone=buffer_gone):
                    user = User.objects.create_user(
                        username=f"active-{channel}-{buffer_gone}",
                        password="pw",  # nosec B106 - fake test credential
                    )
                    if buffer_gone:
                        turn = self._create_turn(
                            "running", user=user, stream_seq=1,
                        )
                    else:
                        turn = self._create_turn(
                            "running", user=user, stream_seq=2,
                        )
                    tid = str(turn.pk)
                    other = str(uuid.uuid4())

                    async def scenario(
                        turn=turn, tid=tid, other=other, channel=channel,
                        buffer_gone=buffer_gone,
                    ):
                        if buffer_gone:
                            buffer = turn_buffer.TurnBuffer(
                                lite=True, max_live_buffers=1,
                            )
                            await buffer.append(
                                [_frame(
                                    tid, 0, "part.started",
                                    part_id="p0", channel=channel,
                                )],
                                turn_id=tid, room=self.room,
                            )
                            await buffer.append(
                                [_frame(
                                    other, 0, "part.started",
                                    part_id="other", channel="answer",
                                )],
                                turn_id=other, room=self.room,
                            )
                            comm = await self._open()
                            with patch.object(
                                turn_buffer, "get_turn_buffer",
                                return_value=buffer,
                            ):
                                await self._resume(comm, tid, 0)
                                return await self._wait_for_resync(comm)
                        buffer = turn_buffer.TurnBuffer(
                            lite=True, max_frames=1,
                        )
                        await buffer.append(
                            [
                                _frame(
                                    tid, 0, "part.started",
                                    part_id="p0", channel=channel,
                                ),
                                _frame(tid, 1, "text.delta", part_id="p0", text="a"),
                                _frame(tid, 2, "text.delta", part_id="p0", text="b"),
                            ],
                            turn_id=tid, room=self.room,
                        )
                        comm = await self._open()
                        with patch.object(
                            turn_buffer, "get_turn_buffer",
                            return_value=buffer,
                        ):
                            await self._resume(comm, tid, 0)
                            return await self._wait_for_resync(comm)

                    frames = self._run(scenario())
                    resyncs = [
                        frame for frame in frames
                        if frame.get("type") == "turn.resync"
                    ]
                    self.assertEqual(len(resyncs), 1, frames)
                    self.assertEqual(
                        resyncs[0].get("active_part"),
                        {"part_id": "p0", "channel": channel},
                        frames,
                    )

    def test_turn_resync_active_part_is_null_when_no_part_or_not_running(self):
        from django.contrib.auth import get_user_model
        from orchestration import turn_buffer

        User = get_user_model()
        for state, expected_state in (
            ("running", "running"),
            ("paused", "paused"),
            ("completed", "ended"),
        ):
            with self.subTest(state=state):
                user = User.objects.create_user(
                    username=f"null-part-{state}",
                    password="pw",  # nosec B106 - fake test credential
                )
                stream_seq = 2 if state == "running" else 1
                turn = self._create_turn(
                    state, user=user, stream_seq=stream_seq,
                )
                tid = str(turn.pk)

                async def scenario(turn=turn, tid=tid, state=state):
                    buffer = turn_buffer.TurnBuffer(lite=True)
                    if state == "running":
                        await buffer.append(
                            [_frame(tid, 0), _frame(tid, 1)],
                            turn_id=tid, room=self.room,
                        )
                    else:
                        await buffer.append(
                            [_frame(
                                tid, 0, "part.started",
                                part_id="p0", channel="answer",
                            )],
                            turn_id=tid, room=self.room,
                        )
                    comm = await self._open()
                    with patch.object(
                        turn_buffer, "get_turn_buffer", return_value=buffer,
                    ):
                        await self._resume(comm, tid, 0)
                        return await self._wait_for_resync(comm)

                frames = self._run(scenario())
                resyncs = [
                    frame for frame in frames
                    if frame.get("type") == "turn.resync"
                ]
                self.assertEqual(len(resyncs), 1, frames)
                self.assertEqual(resyncs[0]["state"], expected_state)
                self.assertIn("active_part", resyncs[0], frames)
                self.assertIsNone(resyncs[0]["active_part"], frames)

    def test_turn_resync_active_part_store_error_sends_null_not_error(self):
        from orchestration import turn_buffer

        class _FailingGetRedis(_FakeRedis):
            def get(self, key):
                raise RuntimeError("active store read failed")

        fake = _FailingGetRedis()
        turn = self._create_turn("running", stream_seq=1)
        tid = str(turn.pk)
        buffer = turn_buffer.TurnBuffer(lite=False)

        async def scenario():
            with patch.object(
                turn_buffer.TurnBuffer, "_client", return_value=fake,
            ):
                await buffer.append(
                    [_frame(
                        tid, 0, "part.started",
                        part_id="p0", channel="answer",
                    )],
                    turn_id=tid, room=self.room,
                )
                comm = await self._open()
                with patch.object(
                    turn_buffer, "get_turn_buffer", return_value=buffer,
                ):
                    await self._resume(comm, tid, 0)
                    return await self._wait_for_resync(comm)

        frames = self._run(scenario())
        self.assertEqual(
            [frame.get("type") for frame in frames], ["turn.resync"], frames,
        )
        self.assertIn("active_part", frames[0], frames)
        self.assertIsNone(frames[0]["active_part"], frames)

    def test_turn_resync_active_part_is_shared_between_workers(self):
        from orchestration import turn_buffer

        fake = _FakeRedis()
        turn = self._create_turn("running", stream_seq=1)
        tid = str(turn.pk)
        worker_a = turn_buffer.TurnBuffer(lite=False)
        worker_b = turn_buffer.TurnBuffer(lite=False)
        self.addCleanup(worker_a.reset)
        self.addCleanup(worker_b.reset)

        async def scenario():
            with patch.object(
                turn_buffer.TurnBuffer, "_client", return_value=fake,
            ):
                await worker_a.append(
                    [_frame(
                        tid, 0, "part.started",
                        part_id="p0", channel="pending",
                    )],
                    turn_id=tid, room=self.room,
                )
                comm = await self._open()
                with patch.object(
                    turn_buffer, "get_turn_buffer", return_value=worker_b,
                ):
                    await self._resume(comm, tid, 0)
                    return await self._wait_for_resync(comm)

        frames = self._run(scenario())
        resyncs = [
            frame for frame in frames
            if frame.get("type") == "turn.resync"
        ]
        self.assertEqual(len(resyncs), 1, frames)
        self.assertEqual(
            resyncs[0].get("active_part"),
            {"part_id": "p0", "channel": "pending"},
            frames,
        )

    def test_both_resume_limited_errors_carry_the_refused_turn_id(self):
        turn_id = str(self.turn.pk)
        rate_turns = [self._create_turn("failed") for _ in range(5)]
        refused = self._create_turn("failed")
        refused_id = str(refused.pk)

        async def scenario():
            same = await self._open()
            await self._resume(same, turn_id, 0)
            await self._wait_for_resync(same)
            await self._resume(same, turn_id, 0)
            repeat = await self._wait_for_error(same, "resume_limited")
            rate = await self._open()
            for turn in rate_turns:
                await self._resume(rate, turn.pk, 0)
                await self._wait_for_resync(rate)
            await self._resume(rate, refused.pk, 0)
            limited = await self._wait_for_error(rate, "resume_limited")
            return _error(repeat), _error(limited)

        repeat, limited = self._run(scenario())
        self.assertEqual(repeat["code"], "resume_limited")
        self.assertEqual(repeat.get("turn_id"), turn_id)
        self.assertEqual(limited["code"], "resume_limited")
        self.assertEqual(limited.get("turn_id"), refused_id)

    def test_text_delta_frames_make_no_active_part_store_call(self):
        from orchestration import turn_buffer

        class _CountingRedis(_FakeRedis):
            def __init__(self):
                super().__init__()
                self.active_calls = []

            def get(self, key):
                self.active_calls.append(("get", key))
                return super().get(key)

            def setex(self, key, ttl, value):
                self.active_calls.append(("setex", key))
                return super().setex(key, ttl, value)

            def delete(self, key):
                self.active_calls.append(("delete", key))
                return super().delete(key)

        fake = _CountingRedis()
        buffer = turn_buffer.TurnBuffer(lite=False)
        tid = str(self.turn.pk)

        async def scenario():
            with patch.object(
                turn_buffer.TurnBuffer, "_client", return_value=fake,
            ):
                await buffer.append(
                    [_frame(
                        tid, 0, "part.started",
                        part_id="p0", channel="answer",
                    )],
                    turn_id=tid, room=self.room,
                )
                started_calls = list(fake.active_calls)
                active_ttl = fake.expires.get(f"turnactive:{tid}")
                buffer_ttl = fake.expires.get(f"turnbuf:{tid}")
                fake.active_calls.clear()
                for seq in range(1, 6):
                    await buffer.append(
                        [_frame(
                            tid, seq, "text.delta",
                            part_id="p0", text="x",
                        )],
                        turn_id=tid, room=self.room,
                    )
                return (
                    started_calls, active_ttl, buffer_ttl,
                    list(fake.active_calls),
                )

        started, active_ttl, buffer_ttl, deltas = self._run(scenario())
        self.assertTrue(started, started)
        self.assertEqual(active_ttl, turn_buffer.BUFFER_TTL_SECONDS)
        self.assertEqual(active_ttl, buffer_ttl)
        self.assertEqual(deltas, [])

    def test_active_part_update_ignores_another_turns_frames(self):
        from orchestration import turn_buffer

        buffer = turn_buffer.TurnBuffer(lite=True)
        tid = str(self.turn.pk)
        other = str(uuid.uuid4())

        async def scenario():
            await buffer.append(
                [_frame(
                    tid, 0, "part.started",
                    part_id="p0", channel="answer",
                )],
                turn_id=tid, room=self.room,
            )
            await buffer.append(
                [
                    _frame(
                        other, 0, "part.started",
                        part_id="px", channel="answer",
                    ),
                    _frame(tid, 1, "part.ended", part_id="p0"),
                ],
                turn_id=tid, room=self.room,
            )
            return (
                buffer.read_active_part(tid),
                buffer.read_active_part(other),
            )

        active_tid, active_other = self._run(scenario())
        self.assertIsNone(active_tid)
        self.assertIsNone(active_other)

    def test_turn_resync_active_part_clears_on_part_ended_and_tracks_next_part(self):
        from django.contrib.auth import get_user_model
        from orchestration import turn_buffer

        User = get_user_model()
        cases = (
            (
                "ended",
                (
                    ("part.started", {"part_id": "p0", "channel": "answer"}),
                    ("text.delta", {"part_id": "p0", "text": "a"}),
                    ("part.ended", {"part_id": "p0"}),
                ),
                None,
            ),
            (
                "next",
                (
                    ("part.started", {"part_id": "p0", "channel": "answer"}),
                    ("part.ended", {"part_id": "p0"}),
                    ("part.started", {"part_id": "p1", "channel": "pending"}),
                ),
                {"part_id": "p1", "channel": "pending"},
            ),
        )
        for name, specs, expected in cases:
            with self.subTest(case=name):
                user = User.objects.create_user(
                    username=f"part-ended-{name}",
                    password="pw",  # nosec B106 - fake test credential
                )
                turn = self._create_turn(
                    "running", user=user, stream_seq=2,
                )
                tid = str(turn.pk)
                frames_in = [
                    _frame(tid, seq, frame_type, **fields)
                    for seq, (frame_type, fields) in enumerate(specs)
                ]

                async def scenario(frames_in=frames_in, tid=tid):
                    buffer = turn_buffer.TurnBuffer(lite=True, max_frames=1)
                    await buffer.append(
                        frames_in, turn_id=tid, room=self.room,
                    )
                    comm = await self._open()
                    with patch.object(
                        turn_buffer, "get_turn_buffer", return_value=buffer,
                    ):
                        await self._resume(comm, tid, 0)
                        return await self._wait_for_resync(comm)

                frames = self._run(scenario())
                resyncs = [
                    frame for frame in frames
                    if frame.get("type") == "turn.resync"
                ]
                self.assertEqual(len(resyncs), 1, frames)
                self.assertEqual(resyncs[0]["active_part"], expected)

    def test_a_stalled_older_update_never_brings_back_an_ended_part(self):
        """#462: the write for part.started times out, and lands after part.ended was handled."""
        from orchestration import turn_buffer

        class StalledRedis(_FakeRedis):
            def __init__(self):
                super().__init__()
                self.stalled = threading.Event()
                self.go = threading.Event()

            def setex(self, key, ttl, value):
                if '"p0"' in value:
                    self.stalled.set()
                    self.go.wait(10)
                super().setex(key, ttl, value)

        for name, later, expected in (
            ("ended", [("part.ended", {"part_id": "p0"})], None),
            ("next part", [
                ("part.ended", {"part_id": "p0"}), ("part.started", {"part_id": "p1", "channel": "answer"}),
            ], {"part_id": "p1", "channel": "answer"}),
        ):
            with self.subTest(case=name):
                fake = StalledRedis()
                self.addCleanup(fake.go.set)
                user = get_user_model().objects.create_user(username=f"stalled-{len(later)}")
                turn = self._create_turn("running", user=user, stream_seq=9)
                tid = str(turn.pk)
                first_done = threading.Event()
                real_update = turn_buffer.TurnBuffer._update_active_part

                def update(buffer, turn_id, frames, fake=fake, first_done=first_done, real_update=real_update):
                    real_update(buffer, turn_id, frames)
                    if any(frame.get("part_id") == "p0" and frame["type"] == "part.started" for frame in frames):
                        first_done.set()

                async def scenario(fake=fake, tid=tid, turn=turn, later=later, first_done=first_done, update=update):
                    with patch.object(
                        turn_buffer.TurnBuffer, "_client", return_value=fake,
                    ), patch.object(turn_buffer.TurnBuffer, "_update_active_part", update), patch.object(
                        turn_buffer, "BUFFER_APPEND_TIMEOUT_SECONDS", 2.0,  # a busy computer starts threads late
                    ):
                        buffer = turn_buffer.TurnBuffer(lite=False)
                        self.addCleanup(buffer.reset)
                        await buffer.append(
                            [_frame(tid, 0, "part.started", part_id="p0", channel="answer")],
                            turn_id=tid, room=self.room,
                        )
                        self.assertTrue(fake.stalled.is_set())
                        for seq, (frame_type, fields) in enumerate(later, 1):
                            await buffer.append(
                                [_frame(tid, seq, frame_type, **fields)], turn_id=tid, room=self.room,
                            )
                        fake.go.set()
                        self.assertTrue(await asyncio.to_thread(first_done.wait, 5))
                        frames = await self._resume_on_new_socket(turn, last_seq=8, buffer=buffer)
                        return frames, buffer

                frames, buffer = self._run(scenario())
                [resync] = [frame for frame in frames if frame.get("type") == "turn.resync"]
                self.assertEqual(resync["active_part"], expected)
                self.assertEqual(buffer._active_waiting, {})

    def test_a_write_that_is_killed_does_not_hold_back_later_updates(self):
        from orchestration import turn_buffer

        class Killed(BaseException):
            pass

        fake = _FakeRedis()
        buffer = turn_buffer.TurnBuffer(lite=False)
        started = [_frame("t1", 0, "part.started", part_id="p0", channel="answer")]
        with patch.object(turn_buffer.TurnBuffer, "_client", return_value=fake):
            with patch.object(fake, "setex", side_effect=Killed), self.assertRaises(Killed):
                buffer._update_active_part("t1", started)
            buffer._update_active_part("t1", started)
            self.assertEqual(buffer.read_active_part("t1"), {"part_id": "p0", "channel": "answer"})

    def test_a_tail_replay_makes_no_active_part_read(self):
        turn = self._create_turn("running", stream_seq=1)
        tid = str(turn.pk)

        async def scenario():
            await self._append(
                [_frame(tid, 0), _frame(tid, 1)], turn_id=tid,
            )
            comm = await self._open()
            with patch(
                "orchestration.turn_buffer.get_active_part",
                side_effect=AssertionError("active part must not be read"),
            ) as reader:
                await self._resume(comm, tid, 0)
                frames = await self._drain(comm)
            return frames, reader

        frames, reader = self._run(scenario())
        self.assertEqual(
            self._turn_frames(frames, turn_id=turn.pk),
            [_frame(tid, 1)],
            frames,
        )
        reader.assert_not_called()

    def test_a_hanging_active_part_read_resyncs_null_within_the_bound(self):
        import time
        from orchestration import turn_buffer

        turn = self._create_turn("running", stream_seq=1)
        tid = str(turn.pk)
        release = threading.Event()
        self.addCleanup(release.set)

        def slow_active_part(turn_id):
            release.wait(timeout=3)
            return {"part_id": "p0", "channel": "answer"}

        async def scenario():
            buffer = turn_buffer.TurnBuffer(lite=True)
            await buffer.append(
                [_frame(
                    tid, 0, "part.started",
                    part_id="p0", channel="answer",
                )],
                turn_id=tid, room=self.room,
            )
            comm = await self._open()
            with patch.object(
                turn_buffer, "get_turn_buffer", return_value=buffer,
            ), patch(
                "orchestration.turn_buffer.get_active_part",
                side_effect=slow_active_part,
            ):
                started = time.monotonic()
                await self._resume(comm, tid, 0)
                frames = await self._wait_for_resync(comm)
                return frames, time.monotonic() - started

        frames, elapsed = self._run(scenario())
        deltas = [
            frame for frame in frames
            if frame.get("type") == "turn.resync"
        ]
        self.assertEqual(len(deltas), 1, frames)
        self.assertIsNone(deltas[0]["active_part"], frames)
        self.assertLess(
            elapsed, turn_buffer.BUFFER_APPEND_TIMEOUT_SECONDS + 1.0,
        )

    def test_active_and_buffer_updates_share_one_deadline(self):
        import time
        from orchestration import turn_buffer

        gate = threading.Event()
        self.addCleanup(gate.set)

        class _StalledBothRedis(_BlockingRedis):
            def get(self, key):
                self.gate.wait()
                return super().get(key)

        fake = _StalledBothRedis(gate)
        buffer = turn_buffer.TurnBuffer(lite=False)
        self.addCleanup(buffer.reset)
        tid = str(self.turn.pk)

        async def scenario():
            with patch.object(
                turn_buffer.TurnBuffer, "_client", return_value=fake,
            ):
                started = time.monotonic()
                try:
                    stored = await buffer.append(
                        [_frame(
                            tid, 0, "part.started",
                            part_id="p0", channel="answer",
                        )],
                        turn_id=tid, room=self.room,
                    )
                    elapsed = time.monotonic() - started
                finally:
                    gate.set()
                    buffer.reset()
                return stored, elapsed

        stored, elapsed = self._run(scenario())
        self.assertFalse(stored)
        self.assertLess(
            elapsed, turn_buffer.BUFFER_APPEND_TIMEOUT_SECONDS + 0.3,
        )

    def test_active_part_outlives_its_original_ttl_and_renews_with_buffer(self):
        from orchestration import turn_buffer

        tid = str(self.turn.pk)
        clock = PinnedClock()
        lite_buffer = turn_buffer.TurnBuffer(lite=True)

        async def lite_scenario():
            with clock.patcher(turn_buffer):
                await lite_buffer.append(
                    [_frame(
                        tid, 0, "part.started",
                        part_id="p0", channel="answer",
                    )],
                    turn_id=tid, room=self.room,
                )
                clock.advance(turn_buffer.BUFFER_TTL_SECONDS - 100)
                await lite_buffer.append(
                    [_frame(
                        tid, 1, "text.delta",
                        part_id="p0", text="a",
                    )],
                    turn_id=tid, room=self.room,
                )
                clock.advance(200)
                return lite_buffer.read_active_part(tid)

        lite_active = self._run(lite_scenario())
        self.assertEqual(
            lite_active, {"part_id": "p0", "channel": "answer"},
        )

        class _RecordingPipeline(_FakePipeline):
            def __init__(self, store, expires, expired):
                super().__init__(store, expires)
                self.expired = expired

            def expire(self, key, ttl):
                self.expired.append(key)
                super().expire(key, ttl)

        class _RecordingRedis(_FakeRedis):
            def __init__(self):
                super().__init__()
                self.expired = []

            def pipeline(self):
                return _RecordingPipeline(
                    self.store, self.expires, self.expired,
                )

        fake = _RecordingRedis()
        full_buffer = turn_buffer.TurnBuffer(lite=False)
        self.addCleanup(full_buffer.reset)

        async def full_scenario():
            with patch.object(
                turn_buffer.TurnBuffer, "_client", return_value=fake,
            ):
                await full_buffer.append(
                    [_frame(
                        tid, 0, "part.started",
                        part_id="p0", channel="answer",
                    )],
                    turn_id=tid, room=self.room,
                )
                fake.expired.clear()
                await full_buffer.append(
                    [_frame(
                        tid, 1, "text.delta",
                        part_id="p0", text="a",
                    )],
                    turn_id=tid, room=self.room,
                )
                return (
                    list(fake.expired),
                    fake.expires.get(f"turnactive:{tid}"),
                    fake.expires.get(f"turnbuf:{tid}"),
                )

        expired, active_ttl, buffer_ttl = self._run(full_scenario())
        self.assertIn(f"turnactive:{tid}", expired)
        self.assertEqual(active_ttl, buffer_ttl)
        self.assertEqual(active_ttl, turn_buffer.BUFFER_TTL_SECONDS)

    def test_a_slow_active_part_store_never_holds_a_live_frame(self):
        import time
        from orchestration import turn_buffer

        gate = threading.Event()

        class _SlowGetRedis(_FakeRedis):
            def get(self, key):
                gate.wait(timeout=4)
                return super().get(key)

        fake = _SlowGetRedis()
        buffer = turn_buffer.TurnBuffer(lite=False)
        tid = str(self.turn.pk)

        async def scenario():
            with patch.object(
                turn_buffer.TurnBuffer, "_client", return_value=fake,
            ):
                started = time.monotonic()
                try:
                    stored = await asyncio.wait_for(
                        buffer.append(
                            [_frame(
                                tid, 0, "part.started",
                                part_id="p0", channel="answer",
                            )],
                            turn_id=tid, room=self.room,
                        ),
                        timeout=8.0,
                    )
                finally:
                    gate.set()
                return stored, time.monotonic() - started

        stored, elapsed = self._run(scenario())
        self.assertTrue(stored)
        self.assertLess(elapsed, 2.0)

    def test_a_failing_row_read_after_a_buffer_hit_is_resume_unavailable(
        self,
    ):
        from orchestration import turn_buffer

        fake = _FakeRedis()
        turn = self._create_turn("running", stream_seq=1)
        tid = str(turn.pk)
        worker = turn_buffer.TurnBuffer(lite=False)
        self.addCleanup(worker.reset)

        async def scenario():
            with patch.object(
                turn_buffer.TurnBuffer, "_client", return_value=fake,
            ):
                await worker.append(
                    [_frame(tid, 0), _frame(tid, 1)],
                    turn_id=tid, room=self.room,
                )
                with patch.object(
                    turn_buffer, "get_turn_buffer", return_value=worker,
                ):
                    comm = await self._open()
                    with patch(
                        "chatbot.consumers._resync_state",
                        side_effect=RuntimeError("turn read failed"),
                    ):
                        await self._resume(comm, tid, 0)
                        return await self._wait_for_error(
                            comm, "resume_unavailable",
                        )

        frames = self._run(scenario())
        self.assertEqual(
            frames,
            [{
                "v": 2, "type": "error",
                "code": "resume_unavailable",
                "message": (
                    "That turn can't be replayed. Reload the messages."
                ),
                "turn_id": tid,
            }],
            frames,
        )
