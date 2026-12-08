"""217a-2b-5b round 2: query counts and guards for approval.resolved.

The two production writers that end an approval pause outside the run are
measured here: the loop's own supersede write and lazy expiry. A budget pause
must pay no short-id read at all.
"""
from __future__ import annotations

import unittest
from datetime import timedelta

from unittest.mock import AsyncMock, MagicMock

from asgiref.sync import sync_to_async
from channels.layers import get_channel_layer
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from chatbot.models import Chatroom, Member, Message
from chatbot.stream_protocol import GroupStreamTransport, build_stream_sink
from chatbot.stream_v2_testkit import (
    StreamV2TestCase,
    _response,
    _text,
    _tool,
)
from orchestration import turns as turns_mod
from orchestration.agent_loop import load_pending_state
from orchestration.coordinator import OrchestrationCoordinator
from orchestration.models import Turn
from workflows.models import WorkflowApprovalRecord
from workflows.tasks import sweep_stuck_approvals

SHORT_ID = "abcd1234"
SEND_EMAIL = {"to": "a@b.c", "body": "hi"}


@override_settings(
    CHANNEL_LAYERS={
        "default": {"BACKEND": "channels.layers.InMemoryChannelLayer"},
    },
)
class ApprovalResolvedQueryTests(TransactionTestCase):
    def setUp(self):
        super().setUp()
        User = get_user_model()
        self.user = User.objects.create_user(
            username="r2-owner", password="pw",  # nosec B106 - fake test password
        )
        self.member = Member.objects.select_related("User").get(User=self.user)
        self.room = Chatroom.objects.get(participants=self.member)

    def _paused(self, kind, *, expires_in=None):
        turn = Turn.objects.create(
            room=self.room, user=self.user, state="paused", pause_kind=kind,
        )
        state = {
            "messages": [],
            "iteration": 0,
            "pending_tools": [],
            "approval_short_id": SHORT_ID,
        }
        encrypted = turns_mod.encrypt_paused_state(
            self.room.id, state, turn_id=turn.pk,
        )
        Turn.objects.filter(pk=turn.pk).update(
            paused_state_enc=encrypted,
            pause_expires_at=(
                timezone.now() + timedelta(seconds=expires_in)
                if expires_in is not None else None
            ),
        )
        return Turn.objects.get(pk=turn.pk)

    def _running(self):
        return Turn.objects.create(
            room=self.room, user=self.user, state="running",
            started_at=timezone.now(),
        )

    def _supersede_count(self, kind):
        paused = self._paused(kind)
        new = self._running()
        context = {
            "room_id": self.room.id,
            "user_id": self.user.id,
            "username": self.user.username,
            "turn_id": str(new.pk),
        }
        from orchestration.agent_loop import _supersede_older_pause_sync

        with CaptureQueriesContext(connection) as queries:
            _supersede_older_pause_sync(context, new.pk)
        Turn.objects.filter(pk=new.pk).update(
            state="completed", ended_at=timezone.now(),
        )
        return paused, len(queries)

    def _expire_count(self, kind):
        paused = self._paused(kind, expires_in=-5)
        with CaptureQueriesContext(connection) as queries:
            turns_mod.get_paused_turn(self.room.id, self.user.id)
        return paused, len(queries)

    # Measured on 7199983 (base) and on this branch. Supersede adds no read;
    # approval lazy expiry adds the one room-key read, budget/quota add none.
    COUNTS = {
        ("approval", "supersede"): 15,
        ("budget", "supersede"): 14,
        ("quota", "supersede"): 14,
        ("approval", "lazy expiry"): 9,
        ("budget", "lazy expiry"): 8,
        ("quota", "lazy expiry"): 8,
    }

    def test_supersede_and_expiry_query_counts(self):
        for kind in ("approval", "budget", "quota"):
            with self.subTest(kind=kind, path="supersede"):
                paused, count = self._supersede_count(kind)
                paused.refresh_from_db()
                self.assertEqual(paused.state, "superseded")
                self.assertEqual(
                    count, self.COUNTS[(kind, "supersede")], (kind, count),
                )
            with self.subTest(kind=kind, path="lazy expiry"):
                paused, count = self._expire_count(kind)
                paused.refresh_from_db()
                self.assertEqual(paused.state, "expired")
                self.assertEqual(
                    count, self.COUNTS[(kind, "lazy expiry")], (kind, count),
                )


class StaleApprovalIdTests(StreamV2TestCase):
    """A budget pause that inherited an approval id still sends no resolved."""

    def _fresh_room(self):
        from chatbot.kazi_messages import get_kazi_member

        room = self.room.__class__.objects.create()
        room.participants.add(self.member, get_kazi_member())
        return room

    async def _pause(self, comm, room):
        self.assertTrue(await self._wait_for(
            lambda: Turn.objects.filter(room=room, state="paused").exists(),
        ))
        await self.runner.drain(timeout=15)
        turn = await sync_to_async(
            lambda: Turn.objects.get(room=room, state="paused"),
        )()
        return turn, await self._drain(comm)

    @staticmethod
    def _card(frames):
        return next(f for f in frames if f.get("type") == "approval.requested")

    async def _stale_budget_pause(self, exit_kind):
        room = await sync_to_async(self._fresh_room)()
        comm, _ = await self._connect(hello=True, room=room)
        self.llm.queue(_response(
            [_tool("s1", "send_email", dict(SEND_EMAIL))],
            stop_reason="tool_use",
        ))
        self.llm.queue(_response(
            [_tool("b1", "request_more_budget", {"reason": "need more"})],
            stop_reason="tool_use",
            usage={"input_tokens": 50, "output_tokens": 50},
        ))
        with override_settings(
            AGENT_TURN_TOKEN_BUDGET=10, AGENT_TURN_TOKEN_BUDGET_MAX=100000,
        ):
            await self._send(comm, "@kazi send it")
            paused, before = await self._pause(comm, room)
            card = self._card(before)
            await self._send(comm, "@kazi yes")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    pk=paused.pk, state="paused", pause_kind="budget",
                ).exists(),
            ))
            await self.runner.drain(timeout=15)
            budget_frames = await self._drain(comm)
            state = await load_pending_state(
                room.id, self.user.id, turn_id=paused.pk,
            )
            self.assertIsNotNone(state)
            self.assertEqual(state.approval_short_id, card["approval_id"])
            if exit_kind == "continue":
                self.llm.queue(_response([_text("Continued.")]))
                await self._send(comm, "@kazi continue")
                state_name, terminal = "completed", "turn.completed"
            elif exit_kind == "decline":
                await self._send(comm, "@kazi no")
                state_name, terminal = "cancelled", "turn.cancelled"
            elif exit_kind == "turn.cancel":
                await comm.send_json_to({
                    "type": "turn.cancel", "turn_id": str(paused.pk),
                })
                state_name, terminal = "cancelled", "turn.cancelled"
            elif exit_kind == "waiting-pause stop":
                await sync_to_async(self._create_turn)(
                    "running", started_at=timezone.now(), room=room,
                )
                from chatbot.turn_runner import _stop_active_turn

                await _stop_active_turn(
                    room.id, self.user.id, username=self.user.username,
                )
                state_name, terminal = "cancelled", "turn.cancelled"
            elif exit_kind == "resume-swap stop":
                from orchestration.turns import PauseContinuationStopped

                with unittest.mock.patch(
                    "chatbot.turn_runner.continue_pause_turn",
                    side_effect=PauseContinuationStopped("paused"),
                ):
                    await self._send(comm, "@kazi yes")
                    self.assertTrue(await self._wait_for(
                        lambda: Turn.objects.filter(
                            pk=paused.pk, state="cancelled",
                        ).exists(),
                    ))
                state_name, terminal = "cancelled", "turn.cancelled"
            else:
                await self._send(comm, "@kazi reset")
                state_name, terminal = "cancelled", "turn.cancelled"
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    pk=paused.pk, state=state_name,
                ).exists(),
            ))
            await self.runner.drain(timeout=15)
            exit_frames = await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=paused.pk, types={terminal},
                )),
            )
        return paused, budget_frames, exit_frames

    def test_the_decline_branch_with_an_orphan_row_sends_no_resolved(self):
        async def scenario():
            room = await sync_to_async(self._fresh_room)()
            comm, _ = await self._connect(hello=True, room=room)
            self.llm.queue(_response(
                [_tool("s2", "send_email", dict(SEND_EMAIL))],
                stop_reason="tool_use",
            ))
            self.llm.queue(_response(
                [_tool("b2", "request_more_budget", {"reason": "need more"})],
                stop_reason="tool_use",
                usage={"input_tokens": 50, "output_tokens": 50},
            ))
            with override_settings(
                AGENT_TURN_TOKEN_BUDGET=10,
                AGENT_TURN_TOKEN_BUDGET_MAX=100000,
            ):
                await self._send(comm, "@kazi send it")
                paused, before = await self._pause(comm, room)
                card = self._card(before)
                await self._send(comm, "@kazi yes")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        pk=paused.pk, state="paused", pause_kind="budget",
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)
                after_pause = await self._drain(comm)
                # The orphan row makes pending_confirmation true, so the "no"
                # enters the decline branch the guard protects.
                await sync_to_async(WorkflowApprovalRecord.objects.create)(
                    requested_by=self.user, kind="agent_loop",
                    room_id=room.id, step_id="orphan", action="send_email",
                    status="pending", turn=None,
                    expires_at=timezone.now() + timedelta(minutes=5),
                )
                state = await load_pending_state(
                    room.id, self.user.id, turn_id=paused.pk,
                )
                self.assertEqual(state.approval_short_id, card["approval_id"])
                await self._send(comm, "@kazi no")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        pk=paused.pk, state="cancelled",
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)
                after = await self._drain(
                    comm,
                    done=lambda seen: bool(self._turn_frames(
                        seen, turn_id=paused.pk, types={"turn.cancelled"},
                    )),
                )
            return paused, before + after_pause, after

        paused, before, after = self._run(scenario())
        earlier = [
            f for f in before
            if f.get("type") == "approval.resolved"
            and str(f.get("turn_id")) == str(paused.pk)
        ]
        self.assertEqual(len(earlier), 1, before)
        self.assertEqual(earlier[0]["decision"], "approved")
        self.assertFalse(any(
            f.get("type") == "approval.resolved"
            and str(f.get("turn_id")) == str(paused.pk)
            for f in after
        ), after)
        self.assertTrue(any(
            f.get("type") == "notice"
            and "cancelled" in str(f.get("text") or "").lower()
            for f in after
        ), after)
        self.assertEqual(
            len(self._turn_frames(
                after, turn_id=paused.pk, types={"turn.cancelled"},
            )),
            1,
        )

    def test_the_not_recorded_branch_with_an_orphan_row_sends_no_resolved(self):
        async def scenario():
            room = await sync_to_async(self._fresh_room)()
            comm, _ = await self._connect(hello=True, room=room)
            self.llm.queue(_response(
                [_tool("s3", "send_email", dict(SEND_EMAIL))],
                stop_reason="tool_use",
            ))
            self.llm.queue(_response(
                [_tool("b3", "request_more_budget", {"reason": "need more"})],
                stop_reason="tool_use",
                usage={"input_tokens": 50, "output_tokens": 50},
            ))
            with override_settings(
                AGENT_TURN_TOKEN_BUDGET=10,
                AGENT_TURN_TOKEN_BUDGET_MAX=100000,
            ):
                await self._send(comm, "@kazi send it")
                paused, before = await self._pause(comm, room)
                card = self._card(before)
                await self._send(comm, "@kazi yes")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        pk=paused.pk, state="paused", pause_kind="budget",
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)
                after_pause = await self._drain(comm)
                await sync_to_async(WorkflowApprovalRecord.objects.create)(
                    requested_by=self.user, kind="agent_loop",
                    room_id=room.id, step_id="orphan-nr",
                    action="send_email", status="pending", turn=None,
                    expires_at=timezone.now() + timedelta(minutes=5),
                )
                state = await load_pending_state(
                    room.id, self.user.id, turn_id=paused.pk,
                )
                self.assertEqual(state.approval_short_id, card["approval_id"])
                with unittest.mock.patch(
                    "orchestration.coordinator.pending_approval_prompt",
                    new=AsyncMock(return_value={}),
                ):
                    await self._send(comm, "@kazi what is happening")
                    self.assertTrue(await self._wait_for(
                        lambda: Turn.objects.filter(
                            pk=paused.pk, state="cancelled",
                        ).exists(),
                    ))
                    await self.runner.drain(timeout=15)
                    after = await self._drain(
                        comm,
                        done=lambda seen: bool(self._turn_frames(
                            seen, turn_id=paused.pk,
                            types={"turn.cancelled"},
                        )),
                    )
            return paused, before + after_pause, after

        paused, before, after = self._run(scenario())
        earlier = [
            f for f in before
            if f.get("type") == "approval.resolved"
            and str(f.get("turn_id")) == str(paused.pk)
        ]
        self.assertEqual(len(earlier), 1, before)
        self.assertEqual(earlier[0]["decision"], "approved")
        self.assertFalse(any(
            f.get("type") == "approval.resolved"
            and str(f.get("turn_id")) == str(paused.pk)
            for f in after
        ), after)
        self.assertEqual(
            len(self._turn_frames(
                after, turn_id=paused.pk, types={"turn.cancelled"},
            )),
            1,
        )

    def test_a_stale_approval_id_on_a_budget_pause_sends_no_resolved(self):
        for exit_kind in (
            "continue", "decline", "turn.cancel", "waiting-pause stop",
            "resume-swap stop", "reset",
        ):
            with self.subTest(exit=exit_kind):
                paused, before, after = self._run(
                    self._stale_budget_pause(exit_kind),
                )
                earlier = [
                    f for f in before
                    if f.get("type") == "approval.resolved"
                    and str(f.get("turn_id")) == str(paused.pk)
                ]
                self.assertEqual(len(earlier), 1, before)
                self.assertEqual(earlier[0]["decision"], "approved")
                self.assertFalse(any(
                    f.get("type") == "approval.resolved"
                    and str(f.get("turn_id")) == str(paused.pk)
                    for f in after
                ), after)
                self.assertTrue(any(
                    f.get("type") in ("turn.completed", "turn.cancelled")
                    and str(f.get("turn_id")) == str(paused.pk)
                    for f in after
                ), after)


class WaitingPauseStopTests(StreamV2TestCase):
    """The waiting-pause stop names the actor and survives an owner-read error."""

    def _fresh_room(self):
        from chatbot.kazi_messages import get_kazi_member

        room = self.room.__class__.objects.create()
        room.participants.add(self.member, get_kazi_member())
        return room

    async def _approval_pause(self, room):
        comm, _ = await self._connect(hello=True, room=room)
        self.llm.queue(_response(
            [_tool("w1", "send_email", dict(SEND_EMAIL))],
            stop_reason="tool_use",
        ))
        await self._send(comm, "@kazi send it")
        self.assertTrue(await self._wait_for(
            lambda: Turn.objects.filter(room=room, state="paused").exists(),
        ))
        await self.runner.drain(timeout=15)
        paused = await sync_to_async(
            lambda: Turn.objects.get(room=room, state="paused"),
        )()
        await self._drain(comm)
        return comm, paused

    @staticmethod
    def _resolved(frames, turn_id):
        matches = [
            f for f in frames
            if f.get("type") == "approval.resolved"
            and str(f.get("turn_id")) == str(turn_id)
        ]
        return matches

    def test_a_failed_owner_read_still_ends_the_waiting_pause(self):
        async def scenario():
            room = await sync_to_async(self._fresh_room)()
            comm, paused = await self._approval_pause(room)
            await sync_to_async(self._create_turn)(
                "running", started_at=timezone.now(), room=room,
            )
            from chatbot.turn_runner import _stop_active_turn

            with unittest.mock.patch(
                "chatbot.turn_runner._owner_username",
                side_effect=RuntimeError("owner store down"),
            ):
                await _stop_active_turn(room.id, self.user.id)
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    pk=paused.pk, state="cancelled",
                ).exists(),
            ))
            await self.runner.drain(timeout=15)
            return paused, await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=paused.pk, types={"turn.cancelled"},
                )),
            )

        paused, frames = self._run(scenario())
        resolved = self._resolved(frames, paused.pk)
        self.assertEqual(len(resolved), 1, frames)
        self.assertIsNone(resolved[0]["by"])
        cancelled = self._turn_frames(
            frames, turn_id=paused.pk, types={"turn.cancelled"},
        )
        self.assertEqual(len(cancelled), 1)
        # One group message, resolved directly before the terminal.
        self.assertEqual(resolved[0]["seq"] + 1, cancelled[0]["seq"])
        self.assertEqual(
            frames[frames.index(resolved[0]) + 1]["type"], "turn.cancelled",
        )

    def test_the_consumer_stop_names_the_scope_user(self):
        async def scenario():
            room = await sync_to_async(self._fresh_room)()
            comm, paused = await self._approval_pause(room)
            await sync_to_async(self._create_turn)(
                "running", started_at=timezone.now(), room=room,
            )
            # A distinct fallback name proves the consumer passed the scope
            # user through instead of relying on the owner read.
            with unittest.mock.patch(
                "chatbot.turn_runner._owner_username",
                return_value="fallback-other",
            ):
                await self._send(comm, "@kazi stop", user=self.user)
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        pk=paused.pk, state="cancelled",
                    ).exists(),
                ))
            await self.runner.drain(timeout=15)
            return paused, await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=paused.pk, types={"turn.cancelled"},
                )),
            )

        paused, frames = self._run(scenario())
        resolved = self._resolved(frames, paused.pk)
        self.assertEqual(len(resolved), 1, frames)
        self.assertEqual(resolved[0]["by"], self.user.username)
        self.assertEqual(resolved[0]["decision"], "cancelled")


class SweepOddPayloadTests(StreamV2TestCase):
    """A non-dict pause body must not abort the sweep's other passes."""

    def _fresh_room(self):
        from chatbot.kazi_messages import get_kazi_member

        room = self.room.__class__.objects.create()
        room.participants.add(self.member, get_kazi_member())
        return room

    def test_a_non_dict_state_still_expires_and_sweeps_the_row(self):
        async def scenario():
            room = await sync_to_async(self._fresh_room)()
            comm, _ = await self._connect(hello=True, room=room)

            def build():
                turn = Turn.objects.create(
                    room=room, user=self.user, state="paused",
                    pause_kind="approval",
                )
                blob = turns_mod.encrypt_paused_state(
                    room.id, ["not-a-dict"], turn_id=turn.pk,
                )
                Turn.objects.filter(pk=turn.pk).update(
                    paused_state_enc=blob,
                    pause_expires_at=timezone.now() - timedelta(seconds=5),
                )
                row = WorkflowApprovalRecord.objects.create(
                    requested_by=self.user, kind="agent_loop",
                    room_id=room.id, step_id="odd", action="send_email",
                    status="pending", turn=turn,
                    expires_at=timezone.now() - timedelta(seconds=5),
                )
                return turn, row

            turn, row = await sync_to_async(build)()
            await sync_to_async(sweep_stuck_approvals)()
            frames = await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=turn.pk, types={"turn.expired"},
                )),
            )
            return turn, row, frames

        turn, row, frames = self._run(scenario())
        turn.refresh_from_db()
        row.refresh_from_db()
        self.assertEqual(turn.state, "expired")
        self.assertEqual(row.status, "timed_out")
        expired = self._turn_frames(
            frames, turn_id=turn.pk, types={"turn.expired"},
        )
        self.assertEqual(len(expired), 1)
        self.assertFalse(any(
            f.get("type") == "approval.resolved"
            and str(f.get("turn_id")) == str(turn.pk)
            for f in frames
        ), frames)

    def test_a_budget_pause_with_a_stale_id_sends_no_resolved(self):
        async def scenario():
            room = await sync_to_async(self._fresh_room)()
            comm, _ = await self._connect(hello=True, room=room)

            def build():
                turn = Turn.objects.create(
                    room=room, user=self.user, state="paused",
                    pause_kind="budget",
                )
                blob = turns_mod.encrypt_paused_state(
                    room.id, {"approval_short_id": "abcd1234"},
                    turn_id=turn.pk,
                )
                Turn.objects.filter(pk=turn.pk).update(
                    paused_state_enc=blob,
                    pause_expires_at=timezone.now() - timedelta(seconds=5),
                )
                return Turn.objects.get(pk=turn.pk)

            turn = await sync_to_async(build)()
            await sync_to_async(sweep_stuck_approvals)()
            frames = await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=turn.pk, types={"turn.expired"},
                )),
            )
            return turn, frames

        turn, frames = self._run(scenario())
        turn.refresh_from_db()
        self.assertEqual(turn.state, "expired")
        self.assertEqual(
            len(self._turn_frames(
                frames, turn_id=turn.pk, types={"turn.expired"},
            )),
            1,
        )
        self.assertFalse(any(
            f.get("type") == "approval.resolved"
            and str(f.get("turn_id")) == str(turn.pk)
            for f in frames
        ), frames)


class NonRunnerResumeStopTests(StreamV2TestCase):
    """The direct-call resume branch: the ref is the paused row, stop wins.

    Production reaches this branch only through ``handle_message`` without a
    claimed turn (the runner always passes one), so the test calls the
    coordinator directly with a real sink and a real v2 socket.
    """

    def _fresh_room(self):
        from chatbot.kazi_messages import get_kazi_member

        room = self.room.__class__.objects.create()
        room.participants.add(self.member, get_kazi_member())
        return room

    def test_the_ref_branch_sends_the_resolved_and_terminal(self):
        async def scenario():
            room = await sync_to_async(self._fresh_room)()
            comm, _ = await self._connect(hello=True, room=room)

            def build():
                turn = Turn.objects.create(
                    room=room, user=self.user, state="paused",
                    pause_kind="approval",
                )
                state = {
                    "messages": [],
                    "iteration": 0,
                    "pending_tools": [],
                    "approval_short_id": "abcd1234",
                }
                blob = turns_mod.encrypt_paused_state(
                    room.id, state, turn_id=turn.pk,
                )
                WorkflowApprovalRecord.objects.create(
                    requested_by=self.user, kind="agent_loop",
                    room_id=room.id, step_id="non-runner",
                    action="send_email", status="pending", turn=turn,
                    expires_at=timezone.now() + timedelta(minutes=5),
                )
                message = Message.objects.create(
                    member=self.member, content="yes",
                    timestamp=timezone.now() + timedelta(seconds=1),
                )
                room.chats.add(message)
                Turn.objects.filter(pk=turn.pk).update(
                    paused_state_enc=blob,
                    cancel_requested_at=timezone.now() + timedelta(seconds=2),
                    paused_at=timezone.now() - timedelta(seconds=10),
                )
                return Turn.objects.get(pk=turn.pk), message

            turn, message = await sync_to_async(build)()
            transport = GroupStreamTransport(
                get_channel_layer(), f"chat_{room.id}",
            )
            sink = build_stream_sink(
                AsyncMock(), AsyncMock(), v2_transport=transport,
                room_id=room.id, user_id=self.user.id,
            )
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
                sink=sink,
            )
            frames = await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=turn.pk, types={"turn.cancelled"},
                )),
            )
            return turn, frames

        turn, frames = self._run(scenario())
        turn.refresh_from_db()
        self.assertEqual(turn.state, "cancelled")
        resolved = [
            f for f in frames
            if f.get("type") == "approval.resolved"
            and str(f.get("turn_id")) == str(turn.pk)
        ]
        self.assertEqual(len(resolved), 1, frames)
        self.assertEqual(resolved[0]["decision"], "cancelled")
        self.assertEqual(resolved[0]["by"], self.user.username)
        self.assertEqual(resolved[0]["approval_id"], "abcd1234")
        cancelled = self._turn_frames(
            frames, turn_id=turn.pk, types={"turn.cancelled"},
        )
        self.assertEqual(len(cancelled), 1)
        # Adjacent, consecutive seq, same group message.
        self.assertEqual(resolved[0]["seq"] + 1, cancelled[0]["seq"])
        self.assertEqual(
            frames[frames.index(resolved[0]) + 1]["type"], "turn.cancelled",
        )

    def test_a_budget_pause_with_a_stale_id_sends_no_resolved(self):
        async def scenario():
            room = await sync_to_async(self._fresh_room)()
            comm, _ = await self._connect(hello=True, room=room)

            def build():
                turn = Turn.objects.create(
                    room=room, user=self.user, state="paused",
                    pause_kind="budget",
                )
                state = {
                    "messages": [],
                    "iteration": 0,
                    "pending_tools": [],
                    "approval_short_id": "abcd1234",
                }
                blob = turns_mod.encrypt_paused_state(
                    room.id, state, turn_id=turn.pk,
                )
                WorkflowApprovalRecord.objects.create(
                    requested_by=self.user, kind="agent_loop",
                    room_id=room.id, step_id="non-runner-budget",
                    action="send_email", status="pending", turn=turn,
                    expires_at=timezone.now() + timedelta(minutes=5),
                )
                message = Message.objects.create(
                    member=self.member, content="yes",
                    timestamp=timezone.now() + timedelta(seconds=1),
                )
                room.chats.add(message)
                Turn.objects.filter(pk=turn.pk).update(
                    paused_state_enc=blob,
                    cancel_requested_at=timezone.now() + timedelta(seconds=2),
                    paused_at=timezone.now() - timedelta(seconds=10),
                )
                return Turn.objects.get(pk=turn.pk), message

            turn, message = await sync_to_async(build)()
            transport = GroupStreamTransport(
                get_channel_layer(), f"chat_{room.id}",
            )
            sink = build_stream_sink(
                AsyncMock(), AsyncMock(), v2_transport=transport,
                room_id=room.id, user_id=self.user.id,
            )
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
                sink=sink,
            )
            frames = await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=turn.pk, types={"turn.cancelled"},
                )),
            )
            return turn, frames

        turn, frames = self._run(scenario())
        turn.refresh_from_db()
        self.assertEqual(turn.state, "cancelled")
        self.assertFalse(any(
            f.get("type") == "approval.resolved"
            and str(f.get("turn_id")) == str(turn.pk)
            for f in frames
        ), frames)
        cancelled = self._turn_frames(
            frames, turn_id=turn.pk, types={"turn.cancelled"},
        )
        self.assertEqual(len(cancelled), 1)


class WaitingResumeStopTests(StreamV2TestCase):
    """_end_resume_stopped's waiting branch, driven through handle_message.

    The waiting pause is created at the aget_turn seam so the run reaches the
    defensive branch where the ref is already terminal and a pause still waits.
    """

    def _fresh_room(self):
        from chatbot.kazi_messages import get_kazi_member

        room = self.room.__class__.objects.create()
        room.participants.add(self.member, get_kazi_member())
        return room

    def _run_waiting(self, *, budget=False):
        async def scenario():
            from orchestration import coordinator as coordinator_mod

            room = await sync_to_async(self._fresh_room)()
            comm, _ = await self._connect(hello=True, room=room)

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
            made = {"waiting": None}
            real_aget_turn = coordinator_mod.aget_turn

            def make_waiting():
                kind = "budget" if budget else "approval"
                waiting = Turn.objects.create(
                    room=room, user=self.user, state="paused",
                    pause_kind=kind, paused_at=timezone.now(),
                )
                blob = turns_mod.encrypt_paused_state(
                    room.id, {"approval_short_id": "abcd1234"},
                    turn_id=waiting.pk,
                )
                Turn.objects.filter(pk=waiting.pk).update(
                    paused_state_enc=blob,
                )
                return Turn.objects.get(pk=waiting.pk)

            async def patched_aget_turn(turn_id):
                row = await real_aget_turn(turn_id)
                if made["waiting"] is None:
                    made["waiting"] = await sync_to_async(make_waiting)()
                return row

            transport = GroupStreamTransport(
                get_channel_layer(), f"chat_{room.id}",
            )
            sink = build_stream_sink(
                AsyncMock(), AsyncMock(), v2_transport=transport,
                room_id=room.id, user_id=self.user.id,
            )
            with unittest.mock.patch.object(
                coordinator_mod, "aget_turn", new=patched_aget_turn,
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

        return self._run(scenario())

    def test_the_waiting_branch_sends_resolved_for_an_approval_pause(self):
        waiting, frames = self._run_waiting(budget=False)
        waiting.refresh_from_db()
        self.assertEqual(waiting.state, "cancelled")
        resolved = [
            f for f in frames
            if f.get("type") == "approval.resolved"
            and str(f.get("turn_id")) == str(waiting.pk)
        ]
        self.assertEqual(len(resolved), 1, frames)
        self.assertEqual(resolved[0]["decision"], "cancelled")
        self.assertEqual(resolved[0]["by"], self.user.username)
        self.assertEqual(resolved[0]["approval_id"], "abcd1234")
        cancelled = self._turn_frames(
            frames, turn_id=waiting.pk, types={"turn.cancelled"},
        )
        self.assertEqual(len(cancelled), 1)
        self.assertEqual(resolved[0]["seq"] + 1, cancelled[0]["seq"])

    def test_the_waiting_branch_sends_no_resolved_for_a_stale_budget_pause(self):
        waiting, frames = self._run_waiting(budget=True)
        waiting.refresh_from_db()
        self.assertEqual(waiting.state, "cancelled")
        self.assertFalse(any(
            f.get("type") == "approval.resolved"
            and str(f.get("turn_id")) == str(waiting.pk)
            for f in frames
        ), frames)
        self.assertEqual(
            len(self._turn_frames(
                frames, turn_id=waiting.pk, types={"turn.cancelled"},
            )),
            1,
        )
