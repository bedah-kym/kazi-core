"""217a delta cadence: v2 sends text at most every ~80 ms per part (G7).

A v2 socket gets one ``text.delta`` per part per window, held text goes out
before any other frame and within the window when the model goes quiet, and
v1's chunks stay exactly what they were. The socket, sink and channel layer
are real; only the clock is pinned.
"""
from __future__ import annotations

from contextlib import contextmanager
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

    def _sink(self):
        transport = GroupStreamTransport(
            get_channel_layer(), f"chat_{self.room.id}",
        )
        sink = build_stream_sink(
            transport.send_chunk, transport.send_step,
            v2_transport=transport,
            room_id=self.room.id, user_id=self.user.id,
        )
        sink.set_turn(TURN_ID)
        return sink

    @staticmethod
    def _text(text, channel="answer", is_final=False):
        return TurnEvent(
            kind="text",
            text=text,
            channel=channel,
            is_final=is_final,
            segments=[TextSegment("text", channel, text)],
            data={"turn_id": TURN_ID},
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
    def _terminal(frame="turn.completed"):
        return TurnEvent(
            kind="terminal",
            data={"turn_id": TURN_ID, "frame": frame, "fields": {}},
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
            sink = self._sink()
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
            sink = self._sink()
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
            sink = self._sink()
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
            sink = self._sink()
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
            sink = self._sink()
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
            sink = self._sink()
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
            sink = self._sink()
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
            sink = self._sink()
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
            sink = self._sink()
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
            sink = self._sink()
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
            sink = self._sink()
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
            sink = self._sink()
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
            sink = self._sink()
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
