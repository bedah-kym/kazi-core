"""217a-2b-5c: the resolved card survives a deadline race at the three stop
sites, the sweep's sends come after its passes, and the reset's read is pinned.
"""
from __future__ import annotations

import threading
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from asgiref.sync import sync_to_async
from channels.layers import get_channel_layer
from django.test import TransactionTestCase
from django.utils import timezone

from chatbot.models import Chatroom, Message
from chatbot.stream_protocol import GroupStreamTransport, build_stream_sink
from chatbot.stream_v2_testkit import (
    StreamV2TestCase,
    _response,
    _tool,
)
from orchestration import turns as turns_mod
from orchestration.coordinator import OrchestrationCoordinator
from orchestration.models import Turn
from orchestration.turns import PauseContinuationStopped
from workflows.models import (
    UserWorkflow,
    WorkflowApprovalRecord,
    WorkflowExecution,
)
from workflows.tasks import sweep_stuck_approvals

SHORT_ID = "abcd1234"
SEND_EMAIL = {"to": "a@b.c", "body": "hi"}


class StopDeadlineRaceTests(StreamV2TestCase):
    """Every stop site resolves the card when the loader lost the deadline."""

    def _queue_pause(self, call_id):
        self.llm.queue(_response(
            [_tool(call_id, "send_email", dict(SEND_EMAIL))],
            stop_reason="tool_use",
        ))

    async def _pause(self, comm, *, room=None):
        query = Turn.objects.filter(state="paused")
        if room is not None:
            query = query.filter(room=room)
        self.assertTrue(await self._wait_for(lambda: query.exists()))
        await self.runner.drain(timeout=15)
        paused = await sync_to_async(query.get)()
        frames = await self._drain(comm)
        card = next(
            f for f in frames if f.get("type") == "approval.requested"
        )
        return paused, card

    def _assert_resolved_before_cancel(self, frames, paused, card, by):
        turn = self._turn_frames(frames, turn_id=paused.pk)
        resolved = [f for f in turn if f["type"] == "approval.resolved"]
        self.assertEqual(len(resolved), 1, turn)
        self.assertEqual(resolved[0]["decision"], "cancelled")
        self.assertEqual(resolved[0]["by"], by)
        self.assertEqual(resolved[0]["approval_id"], card["approval_id"])
        cancelled = [
            f for f in turn if f["type"] == "turn.cancelled"
        ]
        self.assertEqual(len(cancelled), 1, turn)
        index = turn.index(resolved[0])
        self.assertEqual(turn[index + 1], cancelled[0])
        self.assertEqual(resolved[0]["seq"] + 1, cancelled[0]["seq"])

    def test_the_stop_paused_branch_resolves_on_a_deadline_race(self):
        from orchestration import coordinator as coordinator_mod

        self._queue_pause("p1")

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi send it")
            paused, card = await self._pause(comm)
            real_load = coordinator_mod.load_pending_state

            async def loader(room_id, user_id, *, turn_id=None):
                if turn_id is not None and str(turn_id) == str(paused.pk):
                    return None
                return await real_load(room_id, user_id, turn_id=turn_id)

            with patch.object(
                coordinator_mod, "load_pending_state", new=loader,
            ), patch(
                "chatbot.turn_runner.continue_pause_turn",
                side_effect=PauseContinuationStopped("paused"),
            ):
                await self._send(comm, "@kazi yes")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        pk=paused.pk, state="cancelled",
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(self._turn_frames(
                        seen, turn_id=paused.pk, types={"turn.cancelled"},
                    )),
                )
            return paused, card, frames

        paused, card, frames = self._run(scenario())
        self._assert_resolved_before_cancel(
            frames, paused, card, self.user.username,
        )

    def test_the_stop_waiting_branch_resolves_on_a_deadline_race(self):
        from orchestration import coordinator as coordinator_mod

        async def scenario():
            room = await sync_to_async(self._fresh_room)()
            comm, _ = await self._connect(hello=True, room=room)
            made = {"waiting": None}

            def build_ref():
                ref = Turn.objects.create(
                    room=room, user=self.user, state="completed",
                    ended_at=timezone.now(),
                )
                WorkflowApprovalRecord.objects.create(
                    requested_by=self.user, kind="agent_loop",
                    room_id=room.id, step_id="waiting-ref",
                    action="send_email", status="pending", turn=None,
                    expires_at=timezone.now() + timedelta(minutes=5),
                )
                message = Message.objects.create(
                    member=self.member, content="yes",
                    timestamp=timezone.now() + timedelta(seconds=1),
                )
                room.chats.add(message)
                Turn.objects.filter(pk=ref.pk).update(
                    cancel_requested_at=timezone.now() + timedelta(seconds=2),
                )
                return ref, message

            ref, message = await sync_to_async(build_ref)()
            real_aget = coordinator_mod.aget_turn

            def make_waiting():
                waiting = Turn.objects.create(
                    room=room, user=self.user, state="paused",
                    pause_kind="approval", paused_at=timezone.now(),
                )
                blob = turns_mod.encrypt_paused_state(
                    room.id, {"approval_short_id": SHORT_ID},
                    turn_id=waiting.pk,
                )
                Turn.objects.filter(pk=waiting.pk).update(
                    paused_state_enc=blob,
                )
                return Turn.objects.get(pk=waiting.pk)

            async def patched_aget(turn_id):
                row = await real_aget(turn_id)
                if made["waiting"] is None:
                    made["waiting"] = await sync_to_async(make_waiting)()
                return row

            real_load = coordinator_mod.load_pending_state

            async def loader(room_id, user_id, *, turn_id=None):
                waiting = made["waiting"]
                if (
                    turn_id is not None
                    and waiting is not None
                    and str(turn_id) == str(waiting.pk)
                ):
                    return None
                return await real_load(room_id, user_id, turn_id=turn_id)

            transport = GroupStreamTransport(
                get_channel_layer(), f"chat_{room.id}",
            )
            sink = build_stream_sink(
                AsyncMock(), AsyncMock(), v2_transport=transport,
                room_id=room.id, user_id=self.user.id,
            )
            with patch.object(
                coordinator_mod, "aget_turn", new=patched_aget,
            ), patch.object(
                coordinator_mod, "load_pending_state", new=loader,
            ):
                await OrchestrationCoordinator().handle_message(
                    query="yes",
                    user_id=self.user.id,
                    room_id=room.id,
                    username=self.user.username,
                    message_id=message.id,
                    send_chunk=AsyncMock(),
                    send_step_event=AsyncMock(),
                    get_context_prompt=AsyncMock(return_value=""),
                    bump_signals=MagicMock(),
                    history_messages=[],
                    claimed_turn=ref,
                    sink=sink,
                )
            waiting = made["waiting"]
            frames = await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=waiting.pk, types={"turn.cancelled"},
                )),
            )
            return waiting, frames

        waiting, frames = self._run(scenario())
        waiting.refresh_from_db()
        self.assertEqual(waiting.state, "cancelled")
        resolved = [
            f for f in frames
            if f.get("type") == "approval.resolved"
            and str(f.get("turn_id")) == str(waiting.pk)
        ]
        self.assertEqual(len(resolved), 1, frames)
        self.assertEqual(resolved[0]["approval_id"], SHORT_ID)
        self.assertEqual(resolved[0]["decision"], "cancelled")
        self.assertEqual(resolved[0]["by"], self.user.username)
        cancelled = self._turn_frames(
            frames, turn_id=waiting.pk, types={"turn.cancelled"},
        )
        self.assertEqual(len(cancelled), 1, frames)
        self.assertEqual(resolved[0]["seq"] + 1, cancelled[0]["seq"])

    def _stop_waiting_pause(self, paused):
        from chatbot.turn_runner import _stop_active_turn

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await sync_to_async(self._create_turn)(
                "running", started_at=timezone.now(),
            )
            with patch(
                "orchestration.agent_loop.load_pending_state",
                new=AsyncMock(return_value=None),
            ):
                await _stop_active_turn(
                    self.room.id, self.user.id,
                    username=self.user.username,
                )
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        pk=paused.pk, state="cancelled",
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(self._turn_frames(
                        seen, turn_id=paused.pk, types={"turn.cancelled"},
                    )),
                )
            return frames

        return self._run(scenario())

    def test_the_turn_runner_stop_resolves_on_a_deadline_race(self):
        self._queue_pause("p2")

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi send it")
            paused, card = await self._pause(comm)
            return paused, card

        paused, card = self._run(scenario())
        frames = self._stop_waiting_pause(paused)
        self._assert_resolved_before_cancel(
            frames, paused, card, self.user.username,
        )

    def test_a_budget_pause_under_the_same_race_sends_no_resolved(self):
        def build_budget_pause():
            paused = Turn.objects.create(
                room=self.room, user=self.user, state="paused",
                pause_kind="budget", paused_at=timezone.now(),
                pause_expires_at=timezone.now() + timedelta(minutes=5),
            )
            blob = turns_mod.encrypt_paused_state(
                self.room.id, {"approval_short_id": SHORT_ID},
                turn_id=paused.pk,
            )
            Turn.objects.filter(pk=paused.pk).update(paused_state_enc=blob)
            return Turn.objects.get(pk=paused.pk)

        paused = self._run(sync_to_async(build_budget_pause)())
        frames = self._stop_waiting_pause(paused)
        self.assertFalse(any(
            f.get("type") == "approval.resolved"
            and str(f.get("turn_id")) == str(paused.pk)
            for f in frames
        ), frames)
        self.assertEqual(
            len(self._turn_frames(
                frames, turn_id=paused.pk, types={"turn.cancelled"},
            )),
            1,
        )

    def _fresh_room(self):
        from chatbot.kazi_messages import get_kazi_member

        room = Chatroom.objects.create()
        room.participants.add(self.member, get_kazi_member())
        return room


class _RecorderLayer:
    def __init__(self):
        self.messages = []

    async def group_send(self, group, message):
        self.messages.append((group, message))


class _GateLayer(_RecorderLayer):
    def __init__(self):
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()

    async def group_send(self, group, message):
        self.messages.append((group, message))
        self.entered.set()
        self.release.wait(10)


class SweepOrderTests(TransactionTestCase):
    """The sweep's sends never delay its later passes."""

    def setUp(self):
        super().setUp()
        from django.contrib.auth import get_user_model

        self.user = get_user_model().objects.create_user(
            username="sweep-user", password="pw",  # nosec B106 — fake test credential
        )

    def _pending_turn(self, kind, short_id):
        room = Chatroom.objects.create()
        turn = Turn.objects.create(
            room=room, user=self.user, state="paused", pause_kind=kind,
            paused_at=timezone.now(),
            pause_expires_at=timezone.now() - timedelta(seconds=5),
        )
        if short_id:
            blob = turns_mod.encrypt_paused_state(
                room.id, {"approval_short_id": short_id}, turn_id=turn.pk,
            )
            Turn.objects.filter(pk=turn.pk).update(paused_state_enc=blob)
        return turn

    def _stuck_workflow(self):
        workflow = UserWorkflow.objects.create(
            user=self.user, name="sweep", description="sweep",
            definition={"steps": []},
        )
        execution = WorkflowExecution.objects.create(
            workflow=workflow, temporal_workflow_id="sweep-exec",
            status="waiting", waiting_on="approval",
        )
        approval = WorkflowApprovalRecord.objects.create(
            workflow=workflow, execution=execution,
            requested_by=self.user, kind="workflow", step_id="sweep",
            action="send_email", status="pending",
            expires_at=timezone.now() - timedelta(seconds=5),
        )
        execution.pending_approval = approval
        execution.save(update_fields=["pending_approval"])
        return execution, approval

    def _frames(self, layer):
        frames = []
        for _group, message in layer.messages:
            frames.extend(message.get("frames") or [])
        return frames

    def _assert_turn_frames(self, frames, turn, expected):
        turn_frames = [
            f for f in frames if str(f.get("turn_id")) == str(turn.pk)
        ]
        self.assertEqual(
            [f["type"] for f in turn_frames], expected, turn_frames,
        )
        for index in range(len(turn_frames) - 1):
            self.assertEqual(
                turn_frames[index]["seq"] + 1, turn_frames[index + 1]["seq"],
            )

    def test_the_sends_come_after_the_row_and_execution_passes(self):
        approvals = [
            self._pending_turn("approval", "ap1"),
            self._pending_turn("budget", ""),
            self._pending_turn("approval", "ap2"),
        ]
        expected_order = list(
            Turn.objects.filter(state="paused").order_by(
                "-created_at",
            ).values_list("pk", flat=True),
        )
        execution, row = self._stuck_workflow()
        layer = _GateLayer()
        result = {}

        def run_sweep():
            try:
                result["value"] = sweep_stuck_approvals()
            finally:
                from django.db import connection

                connection.close()

        with patch(
            "channels.layers.get_channel_layer", return_value=layer,
        ):
            worker = threading.Thread(target=run_sweep)
            worker.start()
            try:
                self.assertTrue(
                    layer.entered.wait(10), "the sweep never sent a frame",
                )
                self.assertEqual(
                    WorkflowApprovalRecord.objects.get(pk=row.pk).status,
                    "timed_out",
                )
                execution.refresh_from_db()
                self.assertEqual(execution.status, "failed")
                self.assertEqual(
                    Turn.objects.filter(
                        state="expired", pk__in=[t.pk for t in approvals],
                    ).count(),
                    len(approvals),
                )
            finally:
                layer.release.set()
                worker.join(15)
        self.assertFalse(worker.is_alive())
        self.assertEqual(
            result["value"],
            {
                "swept": 1,
                "failed_executions": 1,
                "expired_turns": len(approvals),
            },
        )
        frames = self._frames(layer)
        sent_order = []
        for frame in frames:
            turn_id = frame.get("turn_id")
            if turn_id not in sent_order:
                sent_order.append(turn_id)
        self.assertEqual(sent_order, [str(pk) for pk in expected_order])
        by_id = {str(turn.pk): turn for turn in approvals}
        for turn_id, expected in (
            (str(approvals[0].pk), ["approval.resolved", "turn.expired"]),
            (str(approvals[1].pk), ["turn.expired"]),
            (str(approvals[2].pk), ["approval.resolved", "turn.expired"]),
        ):
            self._assert_turn_frames(frames, by_id[turn_id], expected)

    def test_the_early_return_path_still_sends_the_terminals(self):
        turns = [
            self._pending_turn("approval", "ap1"),
            self._pending_turn("budget", ""),
        ]
        self.assertFalse(
            WorkflowApprovalRecord.objects.filter(status="pending").exists(),
        )
        layer = _RecorderLayer()
        with patch(
            "channels.layers.get_channel_layer", return_value=layer,
        ):
            result = sweep_stuck_approvals()
        self.assertEqual(
            result,
            {"swept": 0, "failed_executions": 0, "expired_turns": 2},
        )
        frames = self._frames(layer)
        self._assert_turn_frames(
            frames, turns[0], ["approval.resolved", "turn.expired"],
        )
        self._assert_turn_frames(frames, turns[1], ["turn.expired"])

    def test_a_failing_later_pass_still_sends_the_won_terminals(self):
        # A Turn whose expiry already won is never found by the next sweep, so
        # a later pass raising must not swallow its terminal (contract: a
        # terminal is always attempted). The error still surfaces.
        turns = [
            self._pending_turn("approval", "ap1"),
            self._pending_turn("budget", ""),
        ]
        self._stuck_workflow()
        layer = _RecorderLayer()
        with patch(
            "channels.layers.get_channel_layer", return_value=layer,
        ), patch(
            "workflows.tasks.build_failure_summary",
            side_effect=RuntimeError("execution pass down"),
        ):
            with self.assertRaisesMessage(RuntimeError, "execution pass down"):
                sweep_stuck_approvals()
        frames = self._frames(layer)
        self._assert_turn_frames(
            frames, turns[0], ["approval.resolved", "turn.expired"],
        )
        self._assert_turn_frames(frames, turns[1], ["turn.expired"])

    def test_a_failing_later_expiry_still_sends_the_earlier_won_terminal(self):
        # The first Turn's expiry wins; the second's CAS raises. The first is
        # never found by a later sweep, so its terminal must still go out.
        from django.db import OperationalError

        turns = [
            self._pending_turn("approval", "ap1"),
            self._pending_turn("approval", "ap2"),
        ]
        real_transition = turns_mod.transition
        won = []

        def second_raises(turn_id, *args, **kwargs):
            if won:
                raise OperationalError("database went away")
            won.append(str(turn_id))
            return real_transition(turn_id, *args, **kwargs)

        layer = _RecorderLayer()
        with patch(
            "channels.layers.get_channel_layer", return_value=layer,
        ), patch(
            "orchestration.turns.transition", side_effect=second_raises,
        ):
            with self.assertRaisesMessage(OperationalError, "database went away"):
                sweep_stuck_approvals()
        self.assertEqual(len(won), 1)
        first = next(t for t in turns if str(t.pk) == won[0])
        other = next(t for t in turns if str(t.pk) != won[0])
        frames = self._frames(layer)
        self._assert_turn_frames(
            frames, first, ["approval.resolved", "turn.expired"],
        )
        self._assert_turn_frames(frames, other, [])


class ResetReadPinTests(StreamV2TestCase):
    """The reset pays its approval read once, and a budget reset pays none."""

    def _reset(self, kind):
        from orchestration import coordinator as coordinator_mod

        async def scenario():
            comm, _ = await self._connect(hello=True)

            def build():
                turn = Turn.objects.create(
                    room=self.room, user=self.user, state="paused",
                    pause_kind=kind, paused_at=timezone.now(),
                    pause_expires_at=timezone.now() + timedelta(minutes=5),
                )
                payload = (
                    {"approval_short_id": SHORT_ID}
                    if kind == "approval" else {}
                )
                blob = turns_mod.encrypt_paused_state(
                    self.room.id, payload, turn_id=turn.pk,
                )
                Turn.objects.filter(pk=turn.pk).update(
                    paused_state_enc=blob,
                )
                return Turn.objects.get(pk=turn.pk)

            paused = await sync_to_async(build)()
            seen = []
            real = coordinator_mod.approval_short_id_for_turn

            def counting(turn):
                from django.db import connection
                from django.test.utils import CaptureQueriesContext

                with CaptureQueriesContext(connection) as captured:
                    value = real(turn)
                seen.append([query["sql"] for query in captured.captured_queries])
                return value

            with patch.object(
                coordinator_mod,
                "approval_short_id_for_turn",
                new=counting,
            ):
                await self._send(comm, "@kazi reset")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        pk=paused.pk, state="cancelled",
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm,
                    done=lambda seen_frames: bool(self._turn_frames(
                        seen_frames, turn_id=paused.pk,
                        types={"turn.cancelled"},
                    )),
                )
            return paused, seen, frames

        return self._run(scenario())

    def test_a_reset_of_an_approval_pause_pays_one_room_key_read(self):
        paused, seen, frames = self._reset("approval")
        self.assertEqual(len(seen), 1, seen)
        room_reads = [
            sql for sql in seen[0] if "chatbot_chatroom" in sql.lower()
        ]
        self.assertEqual(len(room_reads), 1, seen)
        self.assertEqual(len(seen[0]), 1, seen)
        resolved = [
            f for f in frames
            if f.get("type") == "approval.resolved"
            and str(f.get("turn_id")) == str(paused.pk)
        ]
        self.assertEqual(len(resolved), 1, frames)
        self.assertEqual(resolved[0]["approval_id"], SHORT_ID)

    def test_a_reset_of_a_budget_pause_pays_no_read(self):
        paused, seen, frames = self._reset("budget")
        self.assertEqual(len(seen), 1, seen)
        self.assertEqual(seen[0], [])
        self.assertFalse(any(
            f.get("type") == "approval.resolved"
            and str(f.get("turn_id")) == str(paused.pk)
            for f in frames
        ), frames)
