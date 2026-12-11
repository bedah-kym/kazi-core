"""217a delta cadence: v2 sends text at most every ~80 ms per part (G7).

A v2 socket gets one ``text.delta`` per part per window, held text goes out
before any other frame and within the window when the model goes quiet, and
v1's chunks stay exactly what they were. The socket, sink and channel layer
are real; only the clock is pinned.
"""
from __future__ import annotations

import asyncio
import inspect
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from channels.layers import get_channel_layer

from chatbot import stream_protocol
from chatbot.stream_protocol import (
    GroupStreamTransport,
    TextSegment,
    TurnEvent,
    build_stream_sink,
)
from chatbot.stream_v2_testkit import PinnedClock, StreamV2TestCase

TURN_ID = "turn_delta_cadence"


async def _set_turn(sink, turn_id, **kwargs):
    """The sink's set_turn, awaited on the head and plain on the base."""
    result = sink.set_turn(turn_id, **kwargs)
    if inspect.isawaitable(result):
        await result


@contextmanager
def _pinned(clock):
    """Pin the sink's clock when the module has one (the base has none)."""
    if not hasattr(stream_protocol, "time"):
        yield
        return
    with patch.object(stream_protocol, "time", clock):
        yield


class DeltaCadenceTests(StreamV2TestCase):
    def setUp(self):
        super().setUp()
        # The stream is paced by time, not by draining: a 2 s burst queues more
        # than the default 100-message test layer, and a full queue drops a
        # frame instead of waiting. Give the in-memory layer room for the test.
        layer = get_channel_layer()
        self.addCleanup(setattr, layer, "capacity", layer.capacity)
        layer.capacity = 10000

    async def _sink(self, layer=None):
        transport = GroupStreamTransport(
            layer or get_channel_layer(), f"chat_{self.room.id}",
        )
        self.transport = transport
        sink = build_stream_sink(
            transport.send_chunk, transport.send_step,
            v2_transport=transport,
            room_id=self.room.id, user_id=self.user.id,
        )
        await _set_turn(sink, TURN_ID)
        return sink

    def _gate_next_text_send(self):
        """Block the next text.delta send at the transport seam, once."""
        real = self.transport.send_v2
        gate = SimpleNamespace(
            armed=True,
            entered=asyncio.Event(),
            release=asyncio.Event(),
        )

        async def send_v2(frames, **kwargs):
            if gate.armed and any(
                frame.get("type") == "text.delta" for frame in frames
            ):
                gate.armed = False
                gate.entered.set()
                await gate.release.wait()
            return await real(frames, **kwargs)

        self.transport.send_v2 = send_v2
        return gate

    async def _pause(self, sink):
        pause = TurnEvent(
            kind="paused", pause_kind="quota", data={"turn_id": TURN_ID},
        )
        await sink.flush_held_text(pause)
        frames, _, _ = sink.render_paused(pause)
        await sink.send_v2_frames(frames)

    @staticmethod
    def _text(text, channel="answer", is_final=False, turn_id=TURN_ID):
        return TurnEvent(
            kind="text",
            text=text,
            channel=channel,
            is_final=is_final,
            segments=[TextSegment("text", channel, text)],
            data={"turn_id": turn_id},
        )

    @staticmethod
    def _harness(text):
        return TurnEvent(
            kind="harness",
            text=text,
            channel="harness",
            segments=[TextSegment("harness", "harness", text)],
            data={"turn_id": TURN_ID},
        )

    @staticmethod
    def _tool():
        return TurnEvent(
            kind="tool_dispatch",
            data={
                "turn_id": TURN_ID,
                "call_id": "call_1",
                "name": "send_email",
                "input": {},
            },
        )

    @staticmethod
    def _terminal(frame="turn.completed", turn_id=TURN_ID):
        return TurnEvent(
            kind="terminal",
            data={"turn_id": turn_id, "frame": frame, "fields": {}},
        )

    @staticmethod
    def _deltas(frames):
        return [frame for frame in frames if frame.get("type") == "text.delta"]

    async def _drain_to(self, comm, frame_type):
        return await self._drain(
            comm,
            done=lambda seen: any(
                frame.get("type") == frame_type for frame in seen
            ),
        )

    def test_a_two_second_stream_sends_at_most_26_deltas(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            sink = await self._sink()
            clock = PinnedClock()
            with _pinned(clock):
                for index in range(200):
                    clock.now = index * 0.01
                    await sink.emit(self._text("ab"))
                clock.now = 2.0
                await sink.emit(self._text("end", is_final=True))
                await sink.emit(self._terminal())
            return await self._drain_to(comm, "turn.completed")

        frames = self._run(scenario())
        deltas = self._deltas(frames)
        self.assertLessEqual(
            len(deltas), 26,
            f"one delta per ~80 ms window: got {len(deltas)} for 2 s",
        )
        self.assertGreaterEqual(
            len(deltas), 22,
            f"the window is too wide: got {len(deltas)} for 2 s",
        )
        self.assertEqual(
            "".join(frame["text"] for frame in deltas),
            "ab" * 200 + "end",
            f"{len(deltas)} deltas, tail={[f['text'] for f in deltas][-3:]}",
        )

    def test_the_first_text_of_a_part_goes_at_once(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            sink = await self._sink()
            clock = PinnedClock()
            with _pinned(clock):
                clock.now = 0.0
                await sink.emit(self._text("first"))
                held = dict(getattr(sink, "_held_text", {}))
                arrived = await self._wait_for_socket(
                    comm,
                    lambda frame: (
                        frame.get("type") == "text.delta"
                        and frame.get("text") == "first"
                    ),
                )
                await sink.emit(self._terminal())
            return held, arrived, await self._drain_to(
                comm, "turn.completed",
            )

        held, arrived, frames = self._run(scenario())
        self.assertEqual(held, {}, "the first text waited for a window")
        self.assertTrue(arrived, "the first text never reached the socket")
        deltas = self._deltas(frames)
        self.assertEqual([frame["text"] for frame in deltas], ["first"])

    def test_held_text_precedes_a_tool_frame(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            sink = await self._sink()
            clock = PinnedClock()
            with _pinned(clock):
                clock.now = 0.0
                await sink.emit(self._text("Hello "))
                clock.now = 0.01
                await sink.emit(self._text("world"))
                await sink.emit(self._tool())
                await sink.emit(self._terminal())
            return await self._drain_to(comm, "turn.completed")

        frames = self._run(scenario())
        deltas = self._deltas(frames)
        types = [frame.get("type") for frame in frames]
        self.assertEqual(
            "".join(frame["text"] for frame in deltas), "Hello world",
        )
        self.assertLess(
            frames.index(deltas[-1]), types.index("tool.started"),
            "held text arrived after the tool line",
        )

    def test_held_text_precedes_the_terminal(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            sink = await self._sink()
            clock = PinnedClock()
            with _pinned(clock):
                clock.now = 0.0
                await sink.emit(self._text("Hello "))
                clock.now = 0.01
                await sink.emit(self._text("world"))
                await sink.emit(self._terminal("turn.cancelled"))
            return await self._drain_to(comm, "turn.cancelled")

        frames = self._run(scenario())
        deltas = self._deltas(frames)
        terminal = next(
            frame for frame in frames
            if frame.get("type") == "turn.cancelled"
        )
        self.assertEqual(
            "".join(frame["text"] for frame in deltas), "Hello world",
        )
        self.assertLess(
            frames.index(deltas[-1]), frames.index(terminal),
            "held text arrived after the terminal",
        )

    def test_every_part_starts_at_once(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            sink = await self._sink()
            clock = PinnedClock()
            with _pinned(clock):
                clock.now = 0.0
                await sink.emit(self._text("Think ", "narration"))
                clock.now = 0.0
                await sink.emit(self._text("Answer "))
                switched_held = dict(getattr(sink, "_held_text", {}))
                await sink.emit(self._tool())
                clock.now = 0.0
                await sink.emit(self._text("More"))
                tool_held = dict(getattr(sink, "_held_text", {}))
                await sink.emit(self._terminal())
            return switched_held, tool_held, await self._drain_to(
                comm, "turn.completed",
            )

        switched_held, tool_held, frames = self._run(scenario())
        self.assertEqual(switched_held, {}, "the switch waited for a window")
        self.assertEqual(tool_held, {}, "the part after the tool waited")
        self.assertEqual(
            "".join(frame["text"] for frame in self._deltas(frames)),
            "Think Answer More",
        )

    def test_a_channel_switch_keeps_held_text_in_its_own_part(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            sink = await self._sink()
            clock = PinnedClock()
            with _pinned(clock):
                clock.now = 0.0
                await sink.emit(self._text("A"))
                clock.now = 0.0
                await sink.emit(self._text("B"))
                await sink.emit(self._text("N", "narration"))
                await sink.emit(self._terminal())
            return await self._drain_to(comm, "turn.completed")

        frames = self._run(scenario())
        started = [
            frame for frame in frames if frame.get("type") == "part.started"
        ]
        by_part = {}
        for frame in frames:
            if frame.get("type") == "text.delta":
                by_part.setdefault(frame["part_id"], []).append(frame["text"])
        self.assertEqual(
            [frame["channel"] for frame in started], ["answer", "narration"],
        )
        self.assertEqual(
            [
                "".join(by_part.get(frame["part_id"], []))
                for frame in started
            ],
            ["AB", "N"],
            "held answer text moved into the narration part",
        )

    def test_held_text_precedes_a_paused_frame(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            sink = await self._sink()
            clock = PinnedClock()
            with _pinned(clock):
                clock.now = 0.0
                await sink.emit(self._text("Hello "))
                clock.now = 0.0
                await sink.emit(self._text("world"))
                pause = TurnEvent(
                    kind="paused", pause_kind="quota",
                    data={"turn_id": TURN_ID},
                )
                await sink.flush_held_text(pause)
                frames, _, _ = sink.render_paused(pause)
                await sink.send_v2_frames(frames)
            return await self._drain_to(comm, "turn.paused")

        frames = self._run(scenario())
        deltas = self._deltas(frames)
        paused = next(f for f in frames if f.get("type") == "turn.paused")
        self.assertEqual(
            "".join(frame["text"] for frame in deltas), "Hello world",
        )
        self.assertLess(
            frames.index(deltas[-1]), frames.index(paused),
            "held text arrived after turn.paused",
        )

    def test_emit_v2_only_sends_held_text_first(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            sink = await self._sink()
            clock = PinnedClock()
            with _pinned(clock):
                clock.now = 0.0
                await sink.emit(self._text("Hello "))
                clock.now = 0.0
                await sink.emit(self._text("world"))
                await sink.emit_v2_only(self._text("!"))
                await sink.emit(self._terminal())
            return await self._drain_to(comm, "turn.completed")

        frames = self._run(scenario())
        self.assertEqual(
            "".join(frame["text"] for frame in self._deltas(frames)),
            "Hello world!",
            "the forced tail overtook the held text",
        )

    def test_mark_turn_ended_drops_held_text_and_its_timer(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            sink = await self._sink()
            clock = PinnedClock()
            with _pinned(clock):
                clock.now = 0.0
                await sink.emit(self._text("Hello "))
                clock.now = 0.0
                await sink.emit(self._text("world"))
                sink.mark_turn_ended(TURN_ID)
                pending = dict(getattr(sink, "_release_timers", {}))
                held = dict(getattr(sink, "_held_text", {}))
                await sink.emit(self._text("late"))
            return pending, held, await self._drain(comm)

        pending, held, frames = self._run(scenario())
        self.assertEqual(pending, {}, "a release timer outlived its turn")
        self.assertEqual(held, {}, "held text outlived its turn")
        self.assertEqual(
            "".join(frame["text"] for frame in self._deltas(frames)),
            "Hello ",
            "text reached the socket after the turn ended",
        )

    def test_a_quiet_gap_releases_held_text_before_the_next_token(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            sink = await self._sink()
            clock = PinnedClock()
            with _pinned(clock):
                clock.now = 0.0
                await sink.emit(self._text("first"))
                clock.now = 0.01
                await sink.emit(self._text(" held-"))
                clock.now = 0.02
                await sink.emit(self._text("text"))
                # The model goes quiet: no later token arrives to flush it.
                clock.now = 0.52
                arrived = await self._wait_for_socket(
                    comm,
                    lambda frame: (
                        frame.get("type") == "text.delta"
                        and "held-" in frame.get("text", "")
                    ),
                    timeout=0.5,
                )
                await sink.emit(self._terminal())
            return arrived, await self._drain_to(comm, "turn.completed")

        arrived, frames = self._run(scenario())
        self.assertTrue(arrived, "held text waited for the next token")
        self.assertEqual(
            "".join(frame["text"] for frame in self._deltas(frames)),
            "first held-text",
        )

    def test_nothing_reaches_the_socket_after_the_terminal(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            sink = await self._sink()
            clock = PinnedClock()
            with _pinned(clock):
                clock.now = 0.0
                await sink.emit(self._text("Hello "))
                clock.now = 0.0
                await sink.emit(self._text("world"))
                await sink.emit(self._terminal())
                pending = dict(getattr(sink, "_release_timers", {}))
                await sink.emit(self._text("late"))
            return pending, await self._drain_to(comm, "turn.completed")

        pending, frames = self._run(scenario())
        self.assertEqual(pending, {}, "the held-text timer outlived its turn")
        terminal = next(
            frame for frame in frames
            if frame.get("type") == "turn.completed"
        )
        self.assertEqual(
            [frame for frame in frames if frame.get("type") == "text.delta"
             and frames.index(frame) > frames.index(terminal)],
            [],
            "text reached the socket after the terminal",
        )

    def test_v1_chunks_are_unchanged(self):
        async def scenario():
            comm, _ = await self._connect()
            sink = await self._sink()
            clock = PinnedClock()
            with _pinned(clock):
                clock.now = 0.0
                await sink.emit(self._text("Thinking. ", "narration"))
                clock.now = 0.01
                await sink.emit(self._text("Answer."))
                await sink.emit(self._harness("Note."))
                await sink.emit(self._terminal())
            return await self._drain(
                comm,
                done=lambda seen: len([
                    frame for frame in seen
                    if frame.get("command") == "ai_stream"
                ]) >= 3,
            )

        frames = self._run(scenario())
        chunks = [
            (frame.get("chunk"), frame.get("is_final"))
            for frame in frames
            if frame.get("command") == "ai_stream"
        ]
        self.assertEqual(
            chunks,
            [
                ("Thinking. ", False),
                ("\n\nAnswer.", False),
                ("Note.", False),
            ],
            "v1 chunk boundaries changed",
        )

    def test_a_channel_switch_keeps_every_part_and_its_text(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            sink = await self._sink()
            clock = PinnedClock()
            with _pinned(clock):
                clock.now = 0.0
                await sink.emit(self._text("Thinking. ", "narration"))
                clock.now = 0.01
                await sink.emit(self._text("Answer one. "))
                clock.now = 0.02
                await sink.emit(self._text("Answer two."))
                clock.now = 0.03
                await sink.emit(self._harness("Note."))
                await sink.emit(self._terminal())
            return await self._drain_to(comm, "turn.completed")

        frames = self._run(scenario())
        text_frames = [
            frame for frame in frames
            if frame.get("type") in ("part.started", "part.ended", "text.delta")
        ]
        started = [
            frame for frame in text_frames if frame["type"] == "part.started"
        ]
        self.assertEqual(
            [frame["channel"] for frame in started], ["narration", "answer"],
        )
        by_part = {}
        for frame in text_frames:
            if frame["type"] == "text.delta":
                by_part.setdefault(frame["part_id"], []).append(frame["text"])
        self.assertEqual(
            [
                "".join(by_part.get(frame["part_id"], []))
                for frame in started
            ],
            ["Thinking. ", "Answer one. Answer two."],
        )
        self.assertEqual(
            [frame.get("text") for frame in frames if frame["type"] == "notice"],
            ["Note."],
        )
        seqs = [frame["seq"] for frame in frames if "seq" in frame]
        self.assertEqual(seqs, list(range(len(seqs))), "seq has a gap")

    def test_frames_arrive_in_seq_order_around_a_blocked_timer(self):
        async def scenario(kind):
            comm, _ = await self._connect(hello=True)
            sink = await self._sink()
            clock = PinnedClock()
            with _pinned(clock):
                clock.now = 0.0
                await sink.emit(self._text("A"))
                clock.now = 0.0
                await sink.emit(self._text("B"))
                gate = self._gate_next_text_send()
                clock.now = 0.09
                await asyncio.wait_for(gate.entered.wait(), timeout=1.5)
                if kind == "tool":
                    task = asyncio.create_task(sink.emit(self._tool()))
                elif kind == "terminal":
                    task = asyncio.create_task(sink.emit(self._terminal()))
                elif kind == "text":
                    # Past a full window, so the next part text is due now.
                    clock.now = 0.19
                    task = asyncio.create_task(sink.emit(self._text("C")))
                elif kind == "v2_only":
                    clock.now = 0.19
                    task = asyncio.create_task(
                        sink.emit_v2_only(self._text("C")),
                    )
                elif kind == "send_frames":
                    pause = TurnEvent(
                        kind="paused", pause_kind="quota",
                        data={"turn_id": TURN_ID},
                    )
                    frames, _, _ = sink.render_paused(pause)
                    task = asyncio.create_task(sink.send_v2_frames(frames))
                else:
                    task = asyncio.create_task(self._pause(sink))
                for _ in range(3):
                    await asyncio.sleep(0)
                gate.release.set()
                await asyncio.wait_for(task, timeout=3)
                if kind not in ("terminal", "pause", "send_frames"):
                    await asyncio.wait_for(
                        sink.emit(self._terminal()), timeout=3,
                    )
            done = (
                "turn.paused" if kind in ("pause", "send_frames")
                else "turn.completed"
            )
            return await self._drain_to(comm, done)

        for kind in ("tool", "terminal", "text", "v2_only", "pause", "send_frames"):
            with self.subTest(kind=kind):
                frames = self._run(scenario(kind))
                seqs = [frame["seq"] for frame in frames if "seq" in frame]
                self.assertEqual(
                    seqs, list(range(len(seqs))),
                    f"{kind}: frames did not arrive in seq order",
                )
                deltas = self._deltas(frames)
                text = "".join(frame["text"] for frame in deltas)
                self.assertIn("AB", text, f"{kind}: text was lost")
                if kind == "tool":
                    tool = next(
                        f for f in frames if f.get("type") == "tool.started"
                    )
                    self.assertLess(
                        frames.index(deltas[-1]), frames.index(tool),
                        "held text arrived after tool.started",
                    )
                elif kind == "terminal":
                    terminal = next(
                        f for f in frames
                        if f.get("type") == "turn.completed"
                    )
                    self.assertLess(
                        frames.index(deltas[-1]), frames.index(terminal),
                        "held text arrived after the terminal",
                    )
                    self.assertEqual(
                        frames[frames.index(terminal) + 1:], [],
                        "a frame of the turn arrived after turn.completed",
                    )
                elif kind in ("text", "v2_only"):
                    self.assertEqual(text, "ABC")
                else:
                    paused = next(
                        f for f in frames if f.get("type") == "turn.paused"
                    )
                    self.assertLess(
                        frames.index(deltas[-1]), frames.index(paused),
                        "held text arrived after turn.paused",
                    )

    def test_a_failed_v1_send_still_delivers_v2_text(self):
        real = get_channel_layer()

        class V1Fails:
            async def group_send(self, group, message):
                if message.get("type") == "ai_stream_chunk":
                    raise RuntimeError("v1 down")
                return await real.group_send(group, message)

        async def scenario():
            comm, _ = await self._connect(hello=True)
            sink = await self._sink(layer=V1Fails())
            clock = PinnedClock()
            with _pinned(clock):
                clock.now = 0.0
                await sink.emit(self._text("A"))
                await sink.emit(self._terminal())
            return await self._drain_to(comm, "turn.completed")

        frames = self._run(scenario())
        self.assertEqual(
            "".join(frame["text"] for frame in self._deltas(frames)),
            "A",
            "v1's failure dropped v2 text",
        )

    def test_a_failed_v1_send_still_delivers_a_mixed_text_notice(self):
        real = get_channel_layer()

        class V1Fails:
            async def group_send(self, group, message):
                if message.get("type") == "ai_stream_chunk":
                    raise RuntimeError("v1 down")
                return await real.group_send(group, message)

        async def scenario():
            comm, _ = await self._connect(hello=True)
            sink = await self._sink(layer=V1Fails())
            clock = PinnedClock()
            with _pinned(clock):
                clock.now = 0.0
                await sink.emit(TurnEvent(
                    kind="text",
                    text="hi",
                    channel="answer",
                    segments=[
                        TextSegment("text", "answer", "hi"),
                        TextSegment("harness", "harness", "note"),
                    ],
                    data={"turn_id": TURN_ID},
                ))
                await sink.emit(self._terminal())
            return await self._drain_to(comm, "turn.completed")

        frames = self._run(scenario())
        self.assertEqual(
            "".join(frame["text"] for frame in self._deltas(frames)), "hi",
        )
        self.assertEqual(
            [frame["text"] for frame in frames if frame["type"] == "notice"],
            ["note"],
        )

    def test_a_split_text_failure_is_counted_once(self):
        class AllFails:
            async def group_send(self, group, message):
                raise RuntimeError("down")

        async def scenario():
            sink = await self._sink(layer=AllFails())
            with patch("orchestration.telemetry.record_event") as record:
                await sink.emit(self._text("A"))
            return [
                call for call in record.call_args_list
                if call.args and call.args[0] == "stream_send_failed"
            ]

        failures = self._run(scenario())
        self.assertEqual(
            len(failures), 1,
            "one split text event was counted more than once",
        )

    def test_set_turn_flushes_the_old_turns_held_text(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            sink = await self._sink()
            clock = PinnedClock()
            with _pinned(clock):
                clock.now = 0.0
                await sink.emit(self._text("A"))
                clock.now = 0.0
                await sink.emit(self._text("B"))
                await _set_turn(sink, "turn_new")
                pending = dict(getattr(sink, "_release_timers", {}))
                held = dict(getattr(sink, "_held_text", {}))
                await sink.emit(self._text("N", turn_id="turn_new"))
                await sink.emit(self._terminal(turn_id="turn_new"))
            return pending, held, await self._drain_to(
                comm, "turn.completed",
            )

        pending, held, frames = self._run(scenario())
        self.assertEqual(pending, {}, "the old turn's timer survived")
        self.assertEqual(held, {}, "the old turn's text stayed held")
        old = [f for f in frames if f.get("turn_id") == TURN_ID]
        new = [f for f in frames if f.get("turn_id") == "turn_new"]
        old_deltas = [f for f in old if f.get("type") == "text.delta"]
        self.assertEqual(
            "".join(f["text"] for f in old_deltas), "AB",
            "the old turn's text did not go out under its id",
        )
        self.assertLess(
            frames.index(old_deltas[-1]), frames.index(new[0]),
            "old held text arrived after the new turn started",
        )

    def test_a_cancelled_set_turn_still_points_at_the_new_turn(self):
        """A turn switch cancelled while it waits to flush still switches.

        The resumed turn's ending must carry its stored number, not start a
        fresh turn at 0, even when the run is cancelled mid-switch.
        """
        async def scenario():
            comm, _ = await self._connect(hello=True)
            sink = await self._sink()
            clock = PinnedClock()
            with _pinned(clock):
                clock.now = 0.0
                await sink.emit(self._text("A"))
                clock.now = 0.0
                await sink.emit(self._text("B"))
                gate = self._gate_next_text_send()
                clock.now = 0.09
                await asyncio.wait_for(gate.entered.wait(), timeout=1.5)
                switch = asyncio.create_task(
                    sink.set_turn("turn_new", next_seq=8, started=True),
                )
                for _ in range(3):
                    await asyncio.sleep(0)
                switch.cancel()
                gate.release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(switch, timeout=3)
                await sink.emit(self._terminal(turn_id="turn_new"))
            return await self._drain_to(comm, "turn.completed")

        frames = self._run(scenario())
        new = [
            (f.get("type"), f.get("seq")) for f in frames
            if f.get("turn_id") == "turn_new"
        ]
        self.assertEqual(new, [("turn.completed", 8)], new)

    def test_the_coordinator_flushes_held_text_before_rendering_a_pause(self):
        source = (
            Path(__file__).resolve().parents[1]
            / "orchestration" / "coordinator.py"
        ).read_text(encoding="utf-8")
        flush = source.find("await flusher(paused_event)")
        render = source.find("render_paused(paused_event)")
        self.assertGreaterEqual(flush, 0, "the pause flush is not wired")
        self.assertGreaterEqual(render, 0, "the pause render moved")
        self.assertLess(
            flush, render,
            "the coordinator renders turn.paused before flushing held text",
        )

    def test_a_timer_exception_is_logged_with_the_turn(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            sink = await self._sink()
            clock = PinnedClock()
            with _pinned(clock):
                clock.now = 0.0
                await sink.emit(self._text("A"))
                clock.now = 0.0
                await sink.emit(self._text("B"))
                entered = asyncio.Event()

                def boom(event):
                    entered.set()
                    raise RuntimeError("render down")

                sink._v2.render = boom
                clock.now = 0.09
                with self.assertLogs(
                    stream_protocol.logger, level="WARNING",
                ) as logs:
                    await asyncio.wait_for(entered.wait(), timeout=1.5)
            return logs.output

        logs = self._run(scenario())
        self.assertTrue(
            any(TURN_ID in line for line in logs),
            f"the timer did not log its turn id: {logs}",
        )
