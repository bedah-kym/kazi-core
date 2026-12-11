"""217a-2b-0: a won ending always sends its one terminal.

The awaits between a won CAS and its terminal are gated one by one; a shutdown
cancel or an unrelated error there must still reach a v2 socket, exactly once.
A late-landing ending write and a stalled out-of-run send are covered too, as is
the summary refresh never holding the terminal back. Every test drives the real
consumer, sink, coordinator, runner and Turn row; only the model and the
side-effect seams are faked.
"""
from __future__ import annotations

import asyncio
import threading
from unittest.mock import patch

from asgiref.sync import sync_to_async
from django.utils import timezone

from chatbot.stream_v2_testkit import (
    TERMINAL_TYPES,
    GatedLayer,
    StreamV2TestCase,
    _response,
    _tool,
    cancel_while,
)
from orchestration.models import Turn


class WonEndingTests(StreamV2TestCase):
    async def _await_gate(self, gate, label, timeout=10.0):
        try:
            await asyncio.wait_for(gate.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            self.fail(f"{label} gate not reached within {timeout}s")

    def _one_terminal(self, frames, turn_id, frame_type):
        terminals = self._turn_frames(
            frames, turn_id=turn_id, types=TERMINAL_TYPES,
        )
        self.assertEqual([f["type"] for f in terminals], [frame_type])
        return terminals[0]

    def _assert_stop_line(self, frames, turn, *, saved=True):
        from orchestration.coordinator import STOP_ENDED_REPLY_LINE

        needle = STOP_ENDED_REPLY_LINE.strip()
        text = " ".join(
            str(frame.get("text") or frame.get("chunk") or "")
            for frame in frames
        )
        self.assertIn(needle, text, "the stop line did not reach the socket")
        if saved:
            self.assertTrue(
                any(
                    needle in reply
                    for reply in self._turn_reply_texts(turn.pk)
                ),
                "the stop line was not saved in the reply",
            )

    def _install_gated_layer(self, *, mode="block", **gate):
        from channels.layers import channel_layers

        inner = channel_layers["default"]
        gated = GatedLayer(inner).gate(mode=mode, **gate)
        previous = channel_layers.set("default", gated)

        def _restore():
            if previous is None:
                channel_layers.backends.pop("default", None)
            else:
                channel_layers.set("default", previous)

        self.addCleanup(_restore)
        return gated

    async def _make_paused(self, comm):
        self.llm.queue(_response(
            [_tool("w1", "send_email", {"to": "a@b.c", "body": "hi"})],
            stop_reason="tool_use",
        ))
        await self._send(comm, "@kazi send it")
        self.assertTrue(await self._wait_for(
            lambda: Turn.objects.filter(state="paused").exists(),
        ))
        await self.runner.drain(timeout=15)
        await self._drain(comm)
        return await sync_to_async(
            lambda: Turn.objects.get(state="paused")
        )()

    async def _stop_edge_frames(self, kind):
        from orchestration import agent_loop as loop_mod

        self.llm.queue(_response(
            [_tool("w2", "send_email", {"to": "a@b.c", "body": "hi"})],
            stop_reason="tool_use",
        ))
        comm, _ = await self._connect(hello=True)
        gate = asyncio.Event()
        hold = asyncio.Event()
        holder = {}
        loop = asyncio.get_running_loop()
        thread_release = threading.Event()

        async def async_gate(*args, **kwargs):
            holder["task"] = asyncio.current_task()
            gate.set()
            await hold.wait()

        def sync_gate(*args, **kwargs):
            loop.call_soon_threadsafe(gate.set)
            thread_release.wait(10)
            return []

        release = thread_release if kind == "rows" else hold
        if kind == "rows":
            target = "orchestration.coordinator.record_tool_calls"
            replacement = sync_gate
        elif kind == "memory":
            target = "orchestration.memory_state.update_memory_state_batch"
            replacement = async_gate
        else:
            target = "orchestration.coordinator._resolve_pending_approval"
            replacement = async_gate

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
        ), patch(target, new=replacement):
            await self._send(comm, "@kazi send it")
            await self._await_gate(gate, "stop-edge cleanup")
            task = holder.get("task")
            if task is None:
                task = next(iter(self.runner._tasks))
            started = loop.time()
            await cancel_while(task, gate, release=release)
        frames = await self._drain(
            comm,
            done=lambda seen: bool(self._turn_frames(
                seen, types=TERMINAL_TYPES,
            )),
        )
        frames += await self._drain(comm)
        return frames, loop.time() - started

    def test_stop_pause_edge_cancel_at_approval_still_sends_terminal(self):
        frames, _ = self._run(self._stop_edge_frames("approval"))
        turn = Turn.objects.order_by("created_at").first()
        self._one_terminal(frames, turn.pk, "turn.cancelled")
        self.assertEqual(turn.state, "cancelled")

    def test_stop_pause_edge_cancel_at_not_run_rows_still_sends_terminal(self):
        from orchestration.coordinator import STOP_ENDED_REPLY_LINE

        frames, elapsed = self._run(self._stop_edge_frames("rows"))
        turn = Turn.objects.order_by("created_at").first()
        self._one_terminal(frames, turn.pk, "turn.cancelled")
        # A real cancel skips the stop line and flush: the terminal alone.
        needle = STOP_ENDED_REPLY_LINE.strip()
        text = " ".join(
            str(frame.get("text") or frame.get("chunk") or "")
            for frame in frames
        )
        self.assertNotIn(needle, text, "a real cancel ran the stop line")
        self.assertFalse(
            any(needle in reply for reply in self._turn_reply_texts(turn.pk)),
            "a real cancel saved the stop line",
        )
        self.assertLess(elapsed, 6.0, f"the ending took {elapsed}s")
        self.assertEqual(turn.state, "cancelled")

    def test_stop_pause_edge_cancel_at_memory_still_sends_terminal(self):
        frames, _ = self._run(self._stop_edge_frames("memory"))
        turn = Turn.objects.order_by("created_at").first()
        self._one_terminal(frames, turn.pk, "turn.cancelled")
        self.assertEqual(turn.state, "cancelled")

    def test_stop_pause_edge_exception_at_not_run_rows_still_sends_terminal(self):
        from unittest.mock import Mock

        from orchestration import agent_loop as loop_mod

        async def scenario():
            comm, _ = await self._connect(hello=True)
            self.llm.queue(_response(
                [_tool("w3", "send_email", {"to": "a@b.c", "body": "hi"})],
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

            def broken(*args, **kwargs):
                class _PoisonRows:
                    def __iter__(self):
                        raise RuntimeError("rows down")

                return _PoisonRows()

            cleared = Mock()
            with patch(
                "orchestration.agent_loop._persist_pause_state",
                new=persist_then_stop,
            ), patch(
                "orchestration.coordinator.record_tool_calls", new=broken,
            ), patch(
                "orchestration.coordinator.clear_loop_state", new=cleared,
            ):
                await self._send(comm, "@kazi send it")
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(self._turn_frames(
                        seen, types=TERMINAL_TYPES,
                    )),
                )
                frames += await self._drain(comm)
            return frames, cleared

        frames, cleared = self._run(scenario())
        self.assertTrue(cleared.called, "the loop state was not cleared")
        turn = Turn.objects.order_by("created_at").first()
        self._one_terminal(frames, turn.pk, "turn.cancelled")
        self._assert_stop_line(frames, turn)
        self.assertEqual(turn.state, "cancelled")

    async def _resume_stopped_frames(self, kind):
        from orchestration.turns import PauseContinuationStopped

        comm, _ = await self._connect(hello=True)
        paused = await self._make_paused(comm)
        gate = asyncio.Event()
        hold = asyncio.Event()
        holder = {}
        loop = asyncio.get_running_loop()
        thread_release = threading.Event()

        async def async_gate(*args, **kwargs):
            holder["task"] = asyncio.current_task()
            gate.set()
            await hold.wait()

        def sync_gate(*args, **kwargs):
            loop.call_soon_threadsafe(gate.set)
            thread_release.wait(10)
            return []

        release = thread_release if kind == "rows" else hold
        if kind == "rows":
            target = "orchestration.coordinator.record_tool_calls"
            replacement = sync_gate
        elif kind == "memory":
            target = "orchestration.memory_state.update_memory_state_batch"
            replacement = async_gate
        else:
            target = "orchestration.coordinator.cancel_pending_action"
            replacement = async_gate

        with patch(
            "chatbot.turn_runner.continue_pause_turn",
            side_effect=PauseContinuationStopped("paused"),
        ), patch(target, new=replacement):
            await self._send(comm, "@kazi yes")
            await self._await_gate(gate, "resume-stopped cleanup")
            task = holder.get("task")
            if task is None:
                task = next(iter(self.runner._tasks))
            await cancel_while(task, gate, release=release)
        frames = await self._drain(
            comm,
            done=lambda seen: bool(self._turn_frames(
                seen, turn_id=paused.pk, types={"turn.cancelled"},
            )),
        )
        frames += await self._drain(comm)
        return paused, frames

    def test_end_resume_stopped_cancel_at_cancel_action_sends_terminal(self):
        paused, frames = self._run(self._resume_stopped_frames("cancel"))
        self._one_terminal(frames, paused.pk, "turn.cancelled")
        paused.refresh_from_db()
        self.assertEqual(paused.state, "cancelled")

    def test_end_resume_stopped_cancel_at_not_run_rows_sends_terminal(self):
        paused, frames = self._run(self._resume_stopped_frames("rows"))
        self._one_terminal(frames, paused.pk, "turn.cancelled")
        paused.refresh_from_db()
        self.assertEqual(paused.state, "cancelled")

    def test_end_resume_stopped_cancel_at_memory_sends_terminal(self):
        paused, frames = self._run(self._resume_stopped_frames("memory"))
        self._one_terminal(frames, paused.pk, "turn.cancelled")
        paused.refresh_from_db()
        self.assertEqual(paused.state, "cancelled")

    def test_turn_cancel_paused_cancel_at_cleanup_sends_terminal(self):
        async def scenario():
            actor, _ = await self._connect(hello=True)
            spectator, _ = await self._connect(hello=True)
            paused = await self._make_paused(actor)
            await self._drain(spectator)
            gate = asyncio.Event()
            hold = asyncio.Event()
            holder = {}

            async def gated(*args, **kwargs):
                holder["task"] = asyncio.current_task()
                gate.set()
                await hold.wait()

            with patch(
                "orchestration.agent_loop.cancel_pending_action", new=gated,
            ):
                await actor.send_json_to({
                    "type": "turn.cancel", "turn_id": str(paused.pk),
                })
                await self._await_gate(gate, "turn.cancel cleanup")
                await cancel_while(holder["task"], gate, release=hold)
            frames = await self._drain(
                spectator,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=paused.pk, types={"turn.cancelled"},
                )),
            )
            frames += await self._drain(spectator)
            return paused, frames

        paused, frames = self._run(scenario())
        self._one_terminal(frames, paused.pk, "turn.cancelled")
        paused.refresh_from_db()
        self.assertEqual(paused.state, "cancelled")

    def test_an_out_of_run_terminal_is_bounded_with_a_stalled_layer(self):
        from chatbot import stream_protocol
        from orchestration import stream_seq

        async def scenario():
            gated = self._install_gated_layer(
                contains_type="turn.failed", mode="stall",
                stall_seconds=2.0,
            )
            turn = await sync_to_async(self._create_turn)("running")
            loop = asyncio.get_running_loop()
            call = asyncio.ensure_future(sync_to_async(stream_seq.emit_terminal)(
                turn.pk, self.room.id, "turn.failed",
                reason_code="error", partial=False,
            ))
            timed_out = False
            with patch.object(
                stream_protocol, "TRANSPORT_SEND_SECONDS", 0.2,
            ):
                started = loop.time()
                try:
                    seq = await asyncio.wait_for(
                        asyncio.shield(call), timeout=1.5,
                    )
                except asyncio.TimeoutError:
                    timed_out = True
                    seq = None
                elapsed = loop.time() - started
                gated.release.set()
                try:
                    await asyncio.wait_for(call, timeout=2)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    pass
            return seq, elapsed, timed_out, gated.started.is_set()

        seq, elapsed, timed_out, gated = self._run(scenario())
        self.assertFalse(timed_out, f"emit_terminal did not return ({elapsed})")
        self.assertTrue(gated)
        self.assertIsNotNone(seq)
        self.assertLess(elapsed, 1.0)

    def test_a_late_landing_ending_write_sends_one_terminal(self):
        from chatbot.stream_protocol import (
            GroupStreamTransport,
            build_stream_sink,
        )
        from channels.layers import get_channel_layer
        from orchestration import turns as turns_mod
        from orchestration.turns import TurnRef

        async def scenario():
            comm, _ = await self._connect(hello=True)
            turn = await sync_to_async(self._create_turn)("running")
            layer = get_channel_layer()
            transport = GroupStreamTransport(layer, f"chat_{self.room.id}")
            sink = build_stream_sink(
                transport.send_chunk, transport.send_step,
                send_saved=transport.send_saved,
                v2_transport=transport,
                room_id=self.room.id, user_id=self.user.id,
            )
            await sink.set_turn(str(turn.pk), next_seq=0, started=False)
            release = asyncio.Event()
            real_transition = turns_mod.atransition

            async def gated(*args, **kwargs):
                await release.wait()
                return await real_transition(*args, **kwargs)

            loop = asyncio.get_running_loop()
            self.runner._shutdown_deadline = loop.time() + 0.05
            try:
                with patch(
                    "orchestration.turns.atransition", new=gated,
                ):
                    moved = await self.runner._end_still_running(
                        TurnRef(
                            id=str(turn.pk), version=turn.version,
                            state="running",
                        ),
                        sink=sink, room_id=self.room.id,
                    )
                    self.assertFalse(moved)
                    release.set()
                    frames = await self._drain(
                        comm,
                        timeout=2.0,
                        done=lambda seen: bool(self._turn_frames(
                            seen, turn_id=turn.pk, types={"turn.failed"},
                        )),
                    )
            finally:
                self.runner._shutdown_deadline = None
            return turn, frames

        turn, frames = self._run(scenario())
        turn.refresh_from_db()
        self.assertEqual(turn.state, "failed")
        self._one_terminal(frames, turn.pk, "turn.failed")

    def test_a_losing_late_ending_write_sends_no_terminal(self):
        from chatbot.stream_protocol import (
            GroupStreamTransport,
            build_stream_sink,
        )
        from channels.layers import get_channel_layer
        from orchestration import turns as turns_mod
        from orchestration.turns import TurnRef

        async def scenario():
            import chatbot.turn_runner as runner_mod

            comm, _ = await self._connect(hello=True)
            turn = await sync_to_async(self._create_turn)("running")
            layer = get_channel_layer()
            transport = GroupStreamTransport(layer, f"chat_{self.room.id}")
            sink = build_stream_sink(
                transport.send_chunk, transport.send_step,
                send_saved=transport.send_saved,
                v2_transport=transport,
                room_id=self.room.id, user_id=self.user.id,
            )
            await sink.set_turn(str(turn.pk), next_seq=0, started=False)
            release = asyncio.Event()
            real_transition = turns_mod.atransition

            async def gated(*args, **kwargs):
                await release.wait()
                return await real_transition(*args, **kwargs)

            marked = asyncio.Event()
            marked_ids = []
            real_mark = runner_mod._mark_sink_turn_ended

            def recording_mark(sink_arg, turn_id):
                marked_ids.append(str(turn_id))
                marked.set()
                return real_mark(sink_arg, turn_id)

            loop = asyncio.get_running_loop()
            self.runner._shutdown_deadline = loop.time() + 0.05
            try:
                with patch(
                    "orchestration.turns.atransition", new=gated,
                ), patch(
                    "chatbot.turn_runner._mark_sink_turn_ended",
                    new=recording_mark,
                ):
                    moved = await self.runner._end_still_running(
                        TurnRef(
                            id=str(turn.pk), version=turn.version,
                            state="running",
                        ),
                        sink=sink, room_id=self.room.id,
                    )
                    self.assertFalse(moved)
                    # Another writer ends the row while the late write waits.
                    await sync_to_async(turns_mod.transition)(
                        str(turn.pk), turn.version, "cancelled",
                        from_state="running", end_reason="user_cancel",
                    )
                    release.set()
                    try:
                        await asyncio.wait_for(marked.wait(), timeout=2.0)
                    except asyncio.TimeoutError:
                        self.fail(
                            "the losing late write did not mark the sink ended",
                        )
                    await self.runner.drain(timeout=2)
                    frames = await self._drain(comm, timeout=0.5)
            finally:
                self.runner._shutdown_deadline = None
            return turn, frames, marked_ids

        turn, frames, marked_ids = self._run(scenario())
        self.assertIn(str(turn.pk), marked_ids)
        self.assertEqual(
            self._turn_frames(frames, turn_id=turn.pk, types=TERMINAL_TYPES),
            [],
        )

    def test_the_summary_refresh_does_not_hold_the_terminal(self):
        from chatbot.models import Message

        async def scenario():
            comm, _ = await self._connect(hello=True)
            entered = asyncio.Event()
            release = threading.Event()
            calls = {"n": 0}
            loop = asyncio.get_running_loop()

            def gated_summary(room_id, message_id):
                # The consumer refreshes the user's own message first; only
                # the saved reply's refresh must not hold the terminal.
                is_reply = Message.objects.filter(
                    pk=message_id, member__User__username="kazi",
                ).exists()
                if not is_reply:
                    return
                calls["n"] += 1
                loop.call_soon_threadsafe(entered.set)
                release.wait(10)

            with patch(
                "chatbot.context_summary.schedule_context_summary",
                new=gated_summary,
            ):
                await self._send(comm, "@kazi hi")
                try:
                    await asyncio.wait_for(entered.wait(), timeout=10)
                    arrived = await self._wait_for_socket(
                        comm,
                        lambda frame: frame.get("type") == "turn.completed",
                        timeout=2.0,
                    )
                finally:
                    release.set()
                    await self.runner.drain(timeout=15)
            frames = await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, types={"turn.completed"},
                )),
            )
            return arrived, calls["n"], frames

        arrived, calls, frames = self._run(scenario())
        self.assertTrue(arrived, "turn.completed waited for the summary refresh")
        self.assertEqual(calls, 1)
        turn = Turn.objects.order_by("created_at").last()
        self._one_terminal(frames, turn.pk, "turn.completed")

    # --- round 2 ---------------------------------------------------------

    def test_a_failed_narration_does_not_shape_the_answer_separator(self):
        from unittest.mock import AsyncMock

        from chatbot.stream_protocol import (
            TEXT_CHANNEL_ANSWER,
            TEXT_CHANNEL_NARRATION,
            TextSegment,
            TurnEvent,
            V1Adapter,
        )

        async def scenario():
            delivered = []
            calls = {"n": 0}

            async def send_chunk(correlation_id, text, is_final):
                calls["n"] += 1
                if calls["n"] == 2:
                    return False
                delivered.append(text)
                return True

            adapter = V1Adapter(send_chunk, AsyncMock(), correlation_id="c1")

            def event(text, channel):
                return TurnEvent(
                    kind="text", channel=channel,
                    segments=[TextSegment("text", channel, text)],
                )

            await adapter.emit(event("First.", TEXT_CHANNEL_NARRATION))
            await adapter.emit(event("Second.\n\n", TEXT_CHANNEL_NARRATION))
            await adapter.emit(event("Done.", TEXT_CHANNEL_ANSWER))
            return delivered

        self.assertEqual(
            self._run(scenario()), ["First.", "\n\nDone."],
        )

    def test_a_failed_progress_send_records_sent_false(self):
        from channels.layers import get_channel_layer

        async def scenario():
            comm, _ = await self._connect(hello=True)
            layer = get_channel_layer()
            original = layer.group_send

            async def fail_steps(group, message):
                if message.get("type") == "ai_step_event":
                    raise RuntimeError("steps down")
                return await original(group, message)

            with patch.object(
                layer, "group_send", new=fail_steps,
            ), patch(
                "orchestration.coordinator.record_event",
            ) as record:
                await self._send(comm, "@kazi hi")
                frames = await self._drain(
                    comm, timeout=8.0,
                    done=lambda seen: bool(self._turn_frames(
                        seen, types=TERMINAL_TYPES,
                    )),
                )
            progress = [
                call.args[1] for call in record.call_args_list
                if call.args and call.args[0] == "progress_event"
            ]
            return progress, frames

        progress, frames = self._run(scenario())
        self.assertTrue(
            any(entry.get("sent") is False for entry in progress), progress,
        )

    def test_a_failed_send_is_counted_once_with_the_event_kind(self):
        from chatbot.stream_protocol import (
            GroupStreamTransport,
            TextSegment,
            TurnEvent,
            build_stream_sink,
        )

        class _FailingLayer:
            async def group_send(self, group, message):
                raise RuntimeError("send down")

        async def scenario():
            transport = GroupStreamTransport(_FailingLayer(), "chat_test")
            sink = build_stream_sink(
                transport.send_chunk, transport.send_step,
                send_saved=transport.send_saved,
                v2_transport=transport,
            )
            with patch("orchestration.telemetry.record_event") as record:
                sent = await sink.emit(TurnEvent(
                    kind="text", text="Hi.", channel="answer",
                    is_final=True,
                    segments=[TextSegment("text", "answer", "Hi.")],
                ))
            failures = [
                call.args for call in record.call_args_list
                if call.args and call.args[0] == "stream_send_failed"
            ]
            return sent, failures

        sent, failures = self._run(scenario())
        self.assertFalse(sent)
        self.assertEqual(len(failures), 1, failures)
        self.assertEqual(failures[0][1]["kind"], "text")
        self.assertTrue(failures[0][1]["is_final"])

    def test_a_late_ending_write_during_shutdown_uses_the_grace(self):
        from chatbot.stream_protocol import (
            GroupStreamTransport,
            build_stream_sink,
        )
        from channels.layers import get_channel_layer
        from orchestration.turns import TurnRef

        class _StallingLayer:
            def __init__(self, inner):
                self.inner = inner
                self.started = asyncio.Event()

            async def group_send(self, group, message):
                self.started.set()
                await asyncio.sleep(2)
                return await self.inner.group_send(group, message)

            def __getattr__(self, name):
                return getattr(self.inner, name)

        async def scenario():
            from orchestration import turns as turns_mod

            turn = await sync_to_async(self._create_turn)("running")
            release = asyncio.Event()
            real_transition = turns_mod.atransition

            async def gated(*args, **kwargs):
                await release.wait()
                return await real_transition(*args, **kwargs)

            layer = _StallingLayer(get_channel_layer())
            transport = GroupStreamTransport(layer, f"chat_{self.room.id}")
            sink = build_stream_sink(
                transport.send_chunk, transport.send_step,
                send_saved=transport.send_saved,
                v2_transport=transport,
                room_id=self.room.id, user_id=self.user.id,
            )
            await sink.set_turn(str(turn.pk), next_seq=0, started=False)
            loop = asyncio.get_running_loop()
            self.runner._shutdown_deadline = loop.time() + 0.05
            try:
                with patch(
                    "orchestration.turns.atransition", new=gated,
                ):
                    moved = await self.runner._end_still_running(
                        TurnRef(
                            id=str(turn.pk), version=turn.version,
                            state="running",
                        ),
                        sink=sink, room_id=self.room.id,
                    )
                    self.assertFalse(moved)
                    self.runner._stopping = True
                    self.runner._shutdown_deadline = loop.time() + 0.3
                    released_at = loop.time()
                    release.set()
                    try:
                        await asyncio.wait_for(
                            layer.started.wait(), timeout=1.0,
                        )
                    except asyncio.TimeoutError:
                        self.fail("the late terminal send did not start")
                    await self.runner.drain(timeout=2)
                    elapsed = loop.time() - released_at
            finally:
                self.runner._shutdown_deadline = None
            return elapsed

        self.assertLess(self._run(scenario()), 0.8)

    def test_paused_turn_cancel_uses_the_coordinator_bound(self):
        from unittest.mock import AsyncMock

        async def scenario():
            comm, _ = await self._connect(hello=True)
            paused = await self._make_paused(comm)
            bound = AsyncMock()
            with patch(
                "chatbot.consumers.finish_won_ending", new=bound,
            ), patch(
                "orchestration.turn_leases.shutdown_grace_seconds",
                return_value=20.0,
            ):
                await comm.send_json_to({
                    "type": "turn.cancel", "turn_id": str(paused.pk),
                })
                self.assertTrue(await self._wait_for(
                    lambda: bound.await_count == 1,
                ))
            return bound

        bound = self._run(scenario())
        self.assertEqual(bound.await_args.kwargs["timeout"], 5.0)

    def test_a_failed_finalize_still_schedules_the_summary(self):
        from unittest.mock import AsyncMock

        async def scenario():
            from chatbot.models import Message

            comm, _ = await self._connect(hello=True)
            calls = {"n": 0}

            def summary(room_id, message_id):
                if Message.objects.filter(
                    pk=message_id, member__User__username="kazi",
                ).exists():
                    calls["n"] += 1

            with patch(
                "orchestration.coordinator.OrchestrationCoordinator"
                ".finalize_turn",
                new=AsyncMock(side_effect=RuntimeError("finalize down")),
            ), patch(
                "chatbot.context_summary.schedule_context_summary",
                new=summary,
            ):
                await self._send(comm, "@kazi hi")
                self.assertTrue(await self._wait_for(
                    lambda: calls["n"] == 1,
                ))
                await self.runner.drain(timeout=15)
            return calls["n"]

        self.assertEqual(self._run(scenario()), 1)

    def test_cancel_while_re_raises_a_task_crash(self):
        async def scenario():
            async def boom():
                raise RuntimeError("boom")

            task = asyncio.create_task(boom())
            await asyncio.sleep(0)
            gate = asyncio.Event()
            gate.set()
            with self.assertRaises(RuntimeError):
                await cancel_while(task, gate)

        self._run(scenario())

    def test_a_won_stop_uses_one_send_bound(self):
        from chatbot import stream_protocol

        real_cancel = stream_protocol.send_through_cancel
        calls = []

        async def counting(send, timeout):
            calls.append(timeout)
            return await real_cancel(send, timeout)

        async def scenario():
            from orchestration import agent_loop

            comm, _ = await self._connect(hello=True)
            self.llm.queue(_response(
                [_tool("b1", "send_email", {"to": "a@b.c", "body": "hi"})],
                stop_reason="tool_use",
            ))
            real_persist = agent_loop._persist_pause_state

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
            ), patch.object(
                stream_protocol, "send_through_cancel", new=counting,
            ):
                await self._send(comm, "@kazi send it")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        state="cancelled",
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)
                seen = await self._drain(
                    comm,
                    done=lambda frames: bool(self._turn_frames(
                        frames, types={"turn.cancelled"},
                    )),
                )
            return calls, self._turn_frames(
                seen, types={"turn.cancelled"},
            )

        calls, cancelled = self._run(scenario())
        self.assertEqual(len(calls), 1, calls)
        self.assertEqual(len(cancelled), 1, cancelled)

    # --- round 3 ---------------------------------------------------------

    def test_a_failed_pause_send_records_is_final_false(self):
        from chatbot.stream_protocol import (
            GroupStreamTransport,
            build_stream_sink,
        )

        class _FailingLayer:
            async def group_send(self, group, message):
                raise RuntimeError("send down")

        async def scenario():
            transport = GroupStreamTransport(_FailingLayer(), "chat_test")
            sink = build_stream_sink(
                transport.send_chunk, transport.send_step,
                send_saved=transport.send_saved,
                v2_transport=transport, room_id=7, user_id=9,
            )
            # A final chunk went out just before the pause send.
            transport.event_is_final = True
            with patch("orchestration.telemetry.record_event") as record:
                await sink.send_v2_frames([{
                    "v": 2, "type": "turn.paused",
                    "turn_id": "turn-p", "seq": 3,
                }])
            return [
                call.args for call in record.call_args_list
                if call.args and call.args[0] == "stream_send_failed"
            ]

        failures = self._run(scenario())
        self.assertEqual(len(failures), 1, failures)
        self.assertFalse(failures[0][1]["is_final"])

    def test_failed_sends_keep_room_user_and_turn_ids(self):
        from chatbot.stream_protocol import (
            GroupStreamTransport,
            TextSegment,
            TurnEvent,
            build_stream_sink,
        )

        class _FailingLayer:
            async def group_send(self, group, message):
                raise RuntimeError("send down")

        async def scenario():
            transport = GroupStreamTransport(_FailingLayer(), "chat_test")
            sink = build_stream_sink(
                transport.send_chunk, transport.send_step,
                send_saved=transport.send_saved,
                v2_transport=transport, room_id=12, user_id=34,
            )
            with patch("orchestration.telemetry.record_event") as record:
                await sink.emit(TurnEvent(
                    kind="text", text="Hi.", channel="answer",
                    data={"turn_id": "turn-a"},
                    segments=[TextSegment("text", "answer", "Hi.")],
                ))
                await sink.send_v2_frames([{
                    "v": 2, "type": "turn.paused",
                    "turn_id": "turn-b", "seq": 0,
                }])
            return [
                call.args for call in record.call_args_list
                if call.args and call.args[0] == "stream_send_failed"
            ]

        failures = self._run(scenario())
        self.assertEqual(len(failures), 2, failures)
        for record, turn_id in ((failures[0], "turn-a"),
                                (failures[1], "turn-b")):
            payload = record[1]
            self.assertEqual(payload["room_id"], 12)
            self.assertEqual(payload["user_id"], 34)
            self.assertEqual(payload["turn_id"], turn_id)

    def test_a_cleanup_cancel_bounds_the_terminal_attempt(self):
        from chatbot.stream_protocol import finish_won_ending

        async def scenario():
            release = asyncio.Event()

            async def cleanup():
                raise asyncio.CancelledError

            async def send():
                await release.wait()

            loop = asyncio.get_running_loop()
            timed_out = False
            started = loop.time()
            try:
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(
                        finish_won_ending(cleanup, send, timeout=0.2),
                        timeout=1.0,
                    )
            except asyncio.TimeoutError:
                timed_out = True
            elapsed = loop.time() - started
            release.set()
            await asyncio.sleep(0)
            return timed_out, elapsed

        timed_out, elapsed = self._run(scenario())
        self.assertFalse(timed_out, f"the attempt was not bounded ({elapsed}s)")
        self.assertLess(elapsed, 0.8)

    def test_a_failed_finalize_does_not_hold_the_ending_for_the_summary(self):
        from unittest.mock import AsyncMock

        async def scenario():
            from chatbot.models import Message

            comm, _ = await self._connect(hello=True)
            entered = asyncio.Event()
            release = threading.Event()
            calls = {"n": 0}
            loop = asyncio.get_running_loop()

            def summary(room_id, message_id):
                if Message.objects.filter(
                    pk=message_id, member__User__username="kazi",
                ).exists():
                    calls["n"] += 1
                    loop.call_soon_threadsafe(entered.set)
                    release.wait(10)

            with patch(
                "orchestration.coordinator.OrchestrationCoordinator"
                ".finalize_turn",
                new=AsyncMock(side_effect=RuntimeError("finalize down")),
            ), patch(
                "chatbot.context_summary.schedule_context_summary",
                new=summary,
            ):
                await self._send(comm, "@kazi hi")
                await asyncio.wait_for(entered.wait(), timeout=10)
                arrived = await self._wait_for_socket(
                    comm,
                    lambda frame: frame.get("type") in TERMINAL_TYPES,
                    timeout=1.0,
                )
                release.set()
                await self.runner.drain(timeout=15)
            return arrived, calls["n"]

        arrived, calls = self._run(scenario())
        self.assertTrue(
            arrived, "the failed ending waited for the summary refresh",
        )
        self.assertEqual(calls, 1)

    def test_the_gated_layer_matches_a_v2_frame_type(self):
        from chatbot.stream_protocol import GroupStreamTransport

        class _Layer:
            async def group_send(self, group, message):
                return None

        async def scenario():
            gate = GatedLayer(_Layer()).gate(
                contains_type="text.delta", mode="block",
            )
            transport = GroupStreamTransport(gate, "chat_test")
            transport.v2 = [{
                "v": 2, "type": "text.delta",
                "turn_id": "turn-t", "seq": 1, "text": "x",
            }]
            task = asyncio.create_task(transport.send_chunk("c", "x", False))
            try:
                await asyncio.wait_for(gate.started.wait(), timeout=0.5)
            except asyncio.TimeoutError:
                task.cancel()
                self.fail("a v2-only frame type did not fire the gate")
            gate.release.set()
            await task

        self._run(scenario())

    def test_cancel_while_gives_up_on_a_stuck_task(self):
        async def scenario():
            stop = asyncio.Event()

            async def stuck():
                while not stop.is_set():
                    try:
                        await stop.wait()
                    except asyncio.CancelledError:
                        continue

            task = asyncio.create_task(stuck())
            await asyncio.sleep(0)
            gate = asyncio.Event()
            gate.set()
            runner = asyncio.create_task(
                cancel_while(task, gate, timeout=0.1),
            )
            _, pending = await asyncio.wait({runner}, timeout=1.0)
            failure = None
            try:
                if pending:
                    runner.cancel()
                    await asyncio.wait({runner}, timeout=0.5)
                else:
                    try:
                        runner.result()
                    except AssertionError:
                        pass
                    else:
                        failure = "cancel_while did not fail on a stuck task"
            finally:
                # Whatever the runner raised (AssertionError, InvalidStateError,
                # a crash), the stuck task must be released before teardown.
                stop.set()
                task.cancel()
                try:
                    await asyncio.wait_for(task, timeout=0.5)
                except BaseException:
                    pass
            if pending:
                self.fail("cancel_while did not finish within its bound")
            if failure:
                self.fail(failure)
            return False

        self.assertFalse(
            self._run(scenario()),
            "cancel_while hung on a task that swallowed its cancel",
        )

    # --- round 4 ---------------------------------------------------------

    def test_a_layer_cancelled_error_does_not_end_a_stop_as_shutdown(self):
        from channels.layers import get_channel_layer
        from orchestration import agent_loop as loop_mod

        class _CancelOnceLayer:
            def __init__(self, inner):
                self.inner = inner
                self.raised = False

            async def group_send(self, group, message):
                if not self.raised:
                    frames = (
                        message.get("frames")
                        or message.get("v2")
                        or (
                            [message["frame"]]
                            if message.get("frame") else []
                        )
                    )
                    if any(
                        (frame or {}).get("type") in {
                            "text.delta", "notice",
                            "part.started", "part.ended",
                        }
                        for frame in frames
                    ):
                        self.raised = True
                        raise asyncio.CancelledError
                return await self.inner.group_send(group, message)

            def __getattr__(self, name):
                return getattr(self.inner, name)

        async def scenario():
            comm, _ = await self._connect(hello=True)
            self.llm.queue(
                _response(
                    [_tool(
                        "k1", "send_email", {"to": "a@b.c", "body": "hi"},
                    )],
                    stop_reason="tool_use",
                ),
                _response([{"type": "text", "text": "second ok"}]),
            )
            layer = _CancelOnceLayer(get_channel_layer())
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
                "chatbot.turn_runner.get_channel_layer", return_value=layer,
            ), patch(
                "orchestration.agent_loop._persist_pause_state",
                new=persist_then_stop,
            ):
                await self._send(comm, "@kazi send it")
                await self._send(comm, "@kazi second")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        state__in=("cancelled", "completed", "failed"),
                    ).count() >= 2,
                    timeout=12,
                ))
                await self.runner.drain(timeout=20)
                frames = await self._drain(comm)
            return frames, layer.raised

        frames, raised = self._run(scenario())
        turns = list(Turn.objects.order_by("created_at"))
        self.assertTrue(raised, "the layer never raised CancelledError")
        self.assertEqual(len(turns), 2, turns)
        self.assertEqual(turns[0].state, "cancelled")
        self.assertEqual(turns[0].end_reason, "user_cancel")
        self.assertEqual(turns[1].state, "completed")
        self.assertEqual(
            len(self._turn_frames(
                frames, turn_id=turns[0].pk, types={"turn.cancelled"},
            )),
            1,
        )

    def test_a_stalled_normal_terminal_records_one_failure(self):
        from chatbot import stream_protocol
        from chatbot.stream_protocol import (
            GroupStreamTransport,
            TurnEvent,
            build_stream_sink,
        )

        class _StallLayer:
            async def group_send(self, group, message):
                await asyncio.sleep(2)

        async def scenario():
            transport = GroupStreamTransport(_StallLayer(), "chat_test")
            sink = build_stream_sink(
                transport.send_chunk, transport.send_step,
                send_saved=transport.send_saved,
                v2_transport=transport, room_id=1, user_id=2,
            )
            warnings = []

            def capture(message, *args, **kwargs):
                warnings.append(message % args if args else message)

            with patch.object(
                stream_protocol, "TRANSPORT_SEND_SECONDS", 0.2,
            ), patch(
                "orchestration.telemetry.record_event",
            ) as record, patch.object(
                stream_protocol.logger, "warning", new=capture,
            ):
                await stream_protocol.finish_won_ending(
                    None,
                    lambda: sink.emit(TurnEvent(
                        kind="terminal",
                        data={
                            "turn_id": "turn-n",
                            "frame": "turn.completed",
                            "fields": {},
                        },
                    )),
                    timeout=0.2,
                )
                for _ in range(50):
                    await asyncio.sleep(0.01)
                    if any(
                        call.args and call.args[0] == "stream_send_failed"
                        for call in record.call_args_list
                    ):
                        break
                await asyncio.sleep(0.1)
            failures = [
                call.args for call in record.call_args_list
                if call.args and call.args[0] == "stream_send_failed"
            ]
            return failures, warnings

        failures, warnings = self._run(scenario())
        self.assertEqual(len(failures), 1, failures)
        self.assertFalse(
            [line for line in warnings if "exceeded its bound" in line],
            warnings,
        )

    def test_a_cancelled_ending_late_write_still_sends_one_terminal(self):
        from chatbot.stream_protocol import (
            GroupStreamTransport,
            build_stream_sink,
        )
        from channels.layers import get_channel_layer
        from orchestration import turns as turns_mod
        from orchestration.turns import TurnRef

        async def scenario():
            comm, _ = await self._connect(hello=True)
            turn = await sync_to_async(self._create_turn)("running")
            layer = get_channel_layer()
            transport = GroupStreamTransport(layer, f"chat_{self.room.id}")
            sink = build_stream_sink(
                transport.send_chunk, transport.send_step,
                send_saved=transport.send_saved,
                v2_transport=transport,
                room_id=self.room.id, user_id=self.user.id,
            )
            await sink.set_turn(str(turn.pk), next_seq=0, started=False)
            release = asyncio.Event()
            started = asyncio.Event()
            real_transition = turns_mod.atransition

            async def gated(*args, **kwargs):
                started.set()
                await release.wait()
                return await real_transition(*args, **kwargs)

            loop = asyncio.get_running_loop()
            self.runner._shutdown_deadline = loop.time() + 0.1
            try:
                with patch(
                    "orchestration.turns.atransition", new=gated,
                ):
                    task = asyncio.create_task(
                        self.runner._end_still_running(
                            TurnRef(
                                id=str(turn.pk), version=turn.version,
                                state="running",
                            ),
                            sink=sink, room_id=self.room.id,
                        ),
                    )
                    await asyncio.wait_for(started.wait(), timeout=1.0)
                    task.cancel()
                    try:
                        # Bounded, and the write is released whatever happens,
                        # so a regression fails here instead of hanging.
                        _, pending = await asyncio.wait({task}, timeout=2.0)
                        self.assertFalse(
                            pending,
                            "the cancelled ending did not finish within its bound",
                        )
                        self.assertTrue(
                            task.cancelled(),
                            "the cancelled ending returned instead of re-raising",
                        )
                        self.runner._stopping = True
                        self.runner._shutdown_deadline = loop.time() + 0.3
                    finally:
                        release.set()
                    frames = await self._drain(
                        comm,
                        timeout=2.0,
                        done=lambda seen: bool(self._turn_frames(
                            seen, turn_id=turn.pk, types={"turn.failed"},
                        )),
                    )
            finally:
                self.runner._shutdown_deadline = None
            return turn, frames

        turn, frames = self._run(scenario())
        turn.refresh_from_db()
        self.assertEqual(turn.state, "failed")
        self._one_terminal(frames, turn.pk, "turn.failed")

    def test_a_layer_cancelled_error_at_the_flush_does_not_end_a_stop_as_shutdown(self):
        from channels.layers import get_channel_layer
        from orchestration import agent_loop as loop_mod
        from orchestration import coordinator as coordinator_mod
        from types import SimpleNamespace

        class _CancelAtFlushLayer:
            def __init__(self, inner):
                self.inner = inner
                self.armed = False
                self.raised = False

            async def group_send(self, group, message):
                if self.armed and not self.raised:
                    frames = (
                        message.get("frames")
                        or message.get("v2")
                        or (
                            [message["frame"]]
                            if message.get("frame") else []
                        )
                    )
                    if any(
                        (frame or {}).get("type") in {
                            "text.delta", "notice",
                            "part.started", "part.ended",
                        }
                        for frame in frames
                    ):
                        self.raised = True
                        raise asyncio.CancelledError
                return await self.inner.group_send(group, message)

            def __getattr__(self, name):
                return getattr(self.inner, name)

        async def scenario():
            comm, _ = await self._connect(hello=True)
            self.llm.queue(
                _response(
                    [
                        {"type": "text", "text": "Let me check. "},
                        _tool(
                            "f1", "send_email", {"to": "a@b.c", "body": "hi"},
                        ),
                    ],
                    stop_reason="tool_use",
                ),
                _response([{"type": "text", "text": "second ok"}]),
            )
            layer = _CancelAtFlushLayer(get_channel_layer())
            real_persist = loop_mod._persist_pause_state

            async def persist_then_stop(context, *args, **kwargs):
                saved = await real_persist(context, *args, **kwargs)
                turn_id = context.get("turn_id")
                await sync_to_async(
                    lambda: Turn.objects.filter(pk=turn_id).update(
                        cancel_requested_at=timezone.now(),
                    )
                )()
                layer.armed = True
                return saved

            with patch(
                "chatbot.turn_runner.get_channel_layer", return_value=layer,
            ), patch(
                "orchestration.agent_loop._persist_pause_state",
                new=persist_then_stop,
            ), patch.object(
                coordinator_mod, "STOP_ENDED_REPLY_LINE", "stop",
            ), patch.object(
                coordinator_mod, "time",
                SimpleNamespace(time=lambda: 1000.0),
            ):
                await self._send(comm, "@kazi send it")
                await self._send(comm, "@kazi second")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        state__in=("cancelled", "completed", "failed"),
                    ).count() >= 2,
                    timeout=12,
                ))
                await self.runner.drain(timeout=20)
                frames = await self._drain(comm)
            return frames, layer.raised

        frames, raised = self._run(scenario())
        turns = list(Turn.objects.order_by("created_at"))
        self.assertTrue(raised, "the layer never raised at the flush")
        self.assertEqual(len(turns), 2, turns)
        self.assertEqual(turns[0].state, "cancelled")
        self.assertEqual(turns[0].end_reason, "user_cancel")
        self.assertEqual(turns[1].state, "completed")
        self.assertEqual(
            len(self._turn_frames(
                frames, turn_id=turns[0].pk, types={"turn.cancelled"},
            )),
            1,
        )

    def test_a_layer_cancelled_error_in_ending_cleanup_does_not_end_a_stop_as_shutdown(self):
        from orchestration import agent_loop as loop_mod

        async def scenario():
            comm, _ = await self._connect(hello=True)
            self.llm.queue(
                _response(
                    [_tool(
                        "c1", "send_email", {"to": "a@b.c", "body": "hi"},
                    )],
                    stop_reason="tool_use",
                ),
                _response([{"type": "text", "text": "second ok"}]),
            )
            real_persist = loop_mod._persist_pause_state
            cleanup_raised = []

            async def persist_then_stop(context, *args, **kwargs):
                saved = await real_persist(context, *args, **kwargs)
                turn_id = context.get("turn_id")
                await sync_to_async(
                    lambda: Turn.objects.filter(pk=turn_id).update(
                        cancel_requested_at=timezone.now(),
                    )
                )()
                return saved

            def cancel_in_cleanup(*args, **kwargs):
                cleanup_raised.append(True)
                raise asyncio.CancelledError

            class _CancelLayer:
                async def group_send(self, group, message):
                    await sync_to_async(cancel_in_cleanup)()
                    return None

            cleanup_layer = _CancelLayer()

            async def resolve_via_cancelling_layer(*args, **kwargs):
                return await cleanup_layer.group_send("chat_test", {})

            with patch(
                "orchestration.agent_loop._persist_pause_state",
                new=persist_then_stop,
            ), patch(
                "orchestration.coordinator._resolve_pending_approval",
                new=resolve_via_cancelling_layer,
            ):
                await self._send(comm, "@kazi send it")
                await self._send(comm, "@kazi second")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        state__in=("cancelled", "completed", "failed"),
                    ).count() >= 2,
                    timeout=12,
                ))
                await self.runner.drain(timeout=20)
                frames = await self._drain(comm)
            return frames, bool(cleanup_raised)

        frames, raised = self._run(scenario())
        turns = list(Turn.objects.order_by("created_at"))
        self.assertTrue(raised, "the cleanup never raised CancelledError")
        self.assertEqual(len(turns), 2, turns)
        self.assertEqual(turns[0].state, "cancelled")
        self.assertEqual(turns[0].end_reason, "user_cancel")
        self.assertEqual(turns[1].state, "completed")
        self.assertEqual(
            len(self._turn_frames(
                frames, turn_id=turns[0].pk, types={"turn.cancelled"},
            )),
            1,
        )

    def test_a_layer_cancelled_error_on_the_terminal_does_not_end_the_turn_as_shutdown(self):
        from channels.layers import get_channel_layer

        class _CancelTerminalOnceLayer:
            """Raises CancelledError once, on the first turn.completed frame.

            The task is never cancelled: only the layer raises, as a channel
            layer can on its own.
            """

            def __init__(self, inner):
                self.inner = inner
                self.raised = False

            async def group_send(self, group, message):
                if not self.raised:
                    frames = (
                        message.get("frames")
                        or message.get("v2")
                        or ([message["frame"]] if message.get("frame") else [])
                    )
                    if any(
                        (frame or {}).get("type") == "turn.completed"
                        for frame in frames
                    ):
                        self.raised = True
                        raise asyncio.CancelledError
                return await self.inner.group_send(group, message)

            def __getattr__(self, name):
                return getattr(self.inner, name)

        async def scenario():
            comm, _ = await self._connect(hello=True)
            self.llm.queue(
                _response([{"type": "text", "text": "first ok"}]),
                _response([{"type": "text", "text": "second ok"}]),
            )
            layer = _CancelTerminalOnceLayer(get_channel_layer())
            with patch(
                "chatbot.turn_runner.get_channel_layer", return_value=layer,
            ), patch("orchestration.telemetry.record_event") as record:
                await self._send(comm, "@kazi first")
                await self._send(comm, "@kazi second")
                both_ended = await self._wait_for(
                    lambda: Turn.objects.filter(
                        state__in=("cancelled", "completed", "failed"),
                    ).count() >= 2,
                    timeout=12,
                )
                await self.runner.drain(timeout=20)
                await self._drain(comm)
            failed = [
                call.args[1] for call in record.call_args_list
                if call.args and call.args[0] == "stream_send_failed"
            ]
            return both_ended, layer.raised, failed

        both_ended, raised, failed = self._run(scenario())
        turns = list(Turn.objects.order_by("created_at"))
        self.assertTrue(raised, "the layer never raised on the terminal")
        self.assertEqual(
            [entry["error_class"] for entry in failed], ["CancelledError"], failed,
        )
        self.assertTrue(both_ended, [(t.state, t.end_reason) for t in turns])
        self.assertEqual(
            [t.state for t in turns], ["completed", "completed"],
            [(t.state, t.end_reason) for t in turns],
        )
