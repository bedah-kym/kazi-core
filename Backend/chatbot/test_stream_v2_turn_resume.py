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

from asgiref.sync import sync_to_async
from channels.layers import get_channel_layer
from django.db.backends.utils import CursorWrapper
from django.utils import timezone

from chatbot.models import Chatroom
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
            await self._resume(comm, turn.pk, 0)
            denied = await self._wait_for_error(comm, "resume_unavailable")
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
        clock = PinnedClock()

        async def scenario():
            with clock.patcher(turn_buffer):
                await self._append([_frame(turn_id, 0), _frame(turn_id, 1)])
                clock.advance(turn_buffer.BUFFER_TTL_SECONDS + 1)
                comm = await self._open()
                await self._resume(comm, turn_id, 0)
                return await self._wait_for_error(comm, "resume_unavailable")

        frames = self._run(scenario())
        self.assertEqual(_error(frames)["code"], "resume_unavailable")

    def test_past_500_frames_only_the_tail_resumes(self):
        turn_id = str(self.turn.pk)
        total = self._buffer_module().MAX_FRAMES + 5

        async def scenario():
            await self._append([_frame(turn_id, seq) for seq in range(total)])
            first = await self._open()
            await self._resume(first, turn_id, 0)
            denied = await self._wait_for_error(first, "resume_unavailable")
            tail = await self._open()
            await self._resume(tail, turn_id, total - 2)
            replayed = await self._drain(tail)
            return denied, replayed

        denied, replayed = self._run(scenario())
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

        async def scenario():
            buffer = turn_buffer.TurnBuffer(lite=False)
            with patch.object(
                turn_buffer, "get_turn_buffer", return_value=buffer,
            ), patch.object(
                turn_buffer.TurnBuffer, "_client", return_value=fake,
            ):
                comm = await self._open()
                await self._resume(comm, turn_id, 0)
                return await self._wait_for_error(
                    comm, "resume_unavailable",
                )

        frames = self._run(scenario())
        self.assertEqual(_error(frames)["code"], "resume_unavailable")

    def test_a_gap_in_the_buffer_is_unavailable(self):
        turn_id = str(self.turn.pk)

        async def scenario():
            await self._append([
                _frame(turn_id, seq) for seq in (0, 1, 2, 4, 5)
            ])
            comm = await self._open()
            await self._resume(comm, turn_id, 1)
            return await self._wait_for_error(comm, "resume_unavailable")

        frames = self._run(scenario())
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
            comm, _ = await self._connect(hello=True)
            return getattr(comm, "_v2_initial", [])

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
            return await self._wait_for_error(comm, "resume_unavailable")

        frames = self._run(scenario())
        # Contiguity can't see a hole right before a terminal: only the
        # broken mark keeps "turn.completed" alone from passing as complete.
        self.assertEqual(_error(frames)["code"], "resume_unavailable")
        self.assertFalse(
            any(frame.get("type") == "turn.completed" for frame in frames),
            frames,
        )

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
