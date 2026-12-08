"""217a-2b-5b: ``approval.resolved`` from every exit of an approval pause.

Every test drives the real consumer, runner, sink and Turn/approval rows
through a ``WebsocketCommunicator``. Only the model, the executor and the
dry-run preview are faked, as the shared kit does. A recorder around the
channel layer proves the resolved and the frame it rides are one group message.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
from unittest.mock import AsyncMock, patch

from asgiref.sync import sync_to_async
from channels.layers import channel_layers
from django.utils import timezone

from chatbot.stream_v2_testkit import (
    TERMINAL_TYPES,
    StreamV2TestCase,
    _response,
    _text,
    _tool,
    normalise,
)
from orchestration.models import Turn
from orchestration.turns import PauseContinuationStopped, supersede_pause
from workflows.models import WorkflowApprovalRecord
from workflows.tasks import sweep_stuck_approvals

SEND_EMAIL = {"to": "a@b.c", "body": "hi"}
OWNER = "v2-owner"


class _Recorder:
    """A channel layer that records every group message and delegates the send."""

    def __init__(self, inner):
        self.inner = inner
        self.messages = []

    async def group_send(self, group, message):
        self.messages.append(message)
        return await self.inner.group_send(group, message)

    def __getattr__(self, name):
        return getattr(self.inner, name)


class ApprovalResolvedTests(StreamV2TestCase):
    # --- helpers ---------------------------------------------------------

    def _record_layer(self):
        inner = channel_layers["default"]
        recorder = _Recorder(inner)
        previous = channel_layers.set("default", recorder)

        def restore():
            if previous is None:
                channel_layers.backends.pop("default", None)
            else:
                channel_layers.set("default", previous)

        self.addCleanup(restore)
        return recorder

    async def _pause(self, comm, *, room=None, text="@kazi send it"):
        query = Turn.objects.filter(state="paused")
        if room is not None:
            query = query.filter(room=room)
        self.assertTrue(await self._wait_for(lambda: query.exists()))
        await self.runner.drain(timeout=15)
        paused = await sync_to_async(query.get)()
        frames = await self._drain(comm)
        return paused, frames

    async def _ending_exit(self, comm, paused, exit_kind):
        if exit_kind == "continue":
            self.llm.queue(_response([_text("Continued.")]))
            await self._send(comm, "@kazi continue")
            state, terminal = "completed", "turn.completed"
        else:
            await self._send(comm, "@kazi no")
            state, terminal = "cancelled", "turn.cancelled"
        self.assertTrue(await self._wait_for(
            lambda: Turn.objects.filter(pk=paused.pk, state=state).exists(),
        ))
        await self.runner.drain(timeout=15)
        return paused, await self._drain(
            comm,
            done=lambda seen: bool(self._turn_frames(
                seen, turn_id=paused.pk, types={terminal},
            )),
        )

    @staticmethod
    def _card(frames):
        cards = [f for f in frames if f.get("type") == "approval.requested"]
        assert len(cards) == 1, cards
        return cards[0]

    @staticmethod
    def _row(turn):
        return WorkflowApprovalRecord.objects.filter(turn=turn).first()

    def _queue_pause(self, call_id="c1", tool="send_email", tool_input=None):
        self.llm.queue(_response(
            [_tool(call_id, tool, dict(tool_input or SEND_EMAIL))],
            stop_reason="tool_use",
        ))

    def _resolved_groups(self, recorder, turn_id, approval_id):
        """Every recorder message with any resolved for the turn, and the
        matches in it. The id is checked by the caller, so a second resolved
        with a different id is counted and fails."""
        groups = []
        for message in recorder.messages:
            frames = list(message.get("frames") or [])
            frames += list(message.get("v2") or [])
            matches = [
                f for f in frames
                if f.get("type") == "approval.resolved"
                and str(f.get("turn_id")) == str(turn_id)
            ]
            if matches:
                groups.append((frames, matches))
        return groups

    def _assert_rides_in(
        self, frames, turn_id, approval_id, *, frame_type, decision, by,
    ):
        """The resolved sits directly before ``frame_type`` on this socket."""
        indexes = [
            i for i, f in enumerate(frames)
            if f.get("type") == "approval.resolved"
            and str(f.get("turn_id")) == str(turn_id)
        ]
        self.assertEqual(len(indexes), 1, [
            f.get("type") for f in frames
        ])
        index = indexes[0]
        resolved = frames[index]
        self.assertEqual(resolved.get("approval_id"), approval_id)
        self.assertEqual(resolved["decision"], decision)
        self.assertEqual(resolved["by"], by)
        self.assertLess(index + 1, len(frames), frames)
        rides = frames[index + 1]
        self.assertEqual(rides["type"], frame_type)
        self.assertEqual(rides["turn_id"], str(turn_id))
        self.assertEqual(rides["seq"], resolved["seq"] + 1)
        return resolved, rides

    def _assert_rides(
        self, recorder, turn_id, approval_id, *, frame_type, decision, by,
        contiguous_from=None,
    ):
        """The resolved sits directly before ``frame_type`` in one message."""
        groups = self._resolved_groups(recorder, turn_id, approval_id)
        self.assertEqual(len(groups), 1, groups)
        frames, matches = groups[0]
        self.assertEqual(len(matches), 1, matches)
        self.assertEqual(matches[0].get("approval_id"), approval_id, matches)
        index = frames.index(matches[0])
        resolved = frames[index]
        self.assertEqual(resolved["decision"], decision)
        self.assertEqual(resolved["by"], by)
        self.assertLess(index + 1, len(frames), frames)
        rides = frames[index + 1]
        self.assertEqual(rides["type"], frame_type)
        self.assertEqual(rides["turn_id"], str(turn_id))
        self.assertEqual(rides["seq"], resolved["seq"] + 1)
        if contiguous_from is not None:
            self.assertEqual(resolved["seq"], contiguous_from)
        return resolved, rides

    async def _team_room(self):
        def build():
            from chatbot.kazi_messages import get_kazi_member

            room = self.room.__class__.objects.create()
            room.participants.add(
                self.member, self.other_member, get_kazi_member(),
            )
            return room

        return await sync_to_async(build)()

    # --- approved --------------------------------------------------------

    def test_an_approved_pause_sends_resolved_approved_before_resumed(self):
        recorder = self._record_layer()

        async def reply_site():
            team = await self._team_room()
            owner, _ = await self._connect(user=self.user, hello=True, room=team)
            other, _ = await self._connect(
                user=self.other, hello=True, room=team,
            )
            self._queue_pause()
            self.llm.queue(_response([_text("Sent.")]))
            await self._send(owner, "@kazi send it", user=self.user)
            paused, before = await self._pause(owner, room=team)
            other_pause = await self._drain(other)
            card = self._card(before)
            row = await sync_to_async(self._row)(paused)
            await self._send(owner, "@kazi yes", user=self.user)
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    pk=paused.pk, state="completed",
                ).exists(),
            ))
            await self.runner.drain(timeout=15)
            return (
                paused, card, row, before + await self._drain(owner),
                other_pause + await self._drain(other),
            )

        async def autopilot_site():
            def fresh_room():
                from chatbot.kazi_messages import get_kazi_member

                room = self.room.__class__.objects.create()
                room.participants.add(self.member, get_kazi_member())
                return room

            def open_profile(room_id=None, preferences=None):
                from orchestration.shell.profiles import PROFILES

                return PROFILES["open"]

            room = await sync_to_async(fresh_room)()
            comm, _ = await self._connect(hello=True, room=room)
            self.llm.queue(_response(
                [_tool("a1", "run_command", {"command": "rm -f notes.txt"})],
                stop_reason="tool_use",
            ))
            self.llm.queue(_response([_text("Listed.")]))
            with patch(
                "orchestration.shell.profiles.resolve_profile",
                new=open_profile,
            ), patch(
                "orchestration.shell.autopilot.is_armed", return_value=False,
            ), patch(
                "orchestration.coordinator._conversation_tainted",
                return_value=False,
            ):
                await self._send(comm, "@kazi list files")
                paused, before = await self._pause(comm, room=room)
                card = self._card(before)
                row = await sync_to_async(self._row)(paused)
                await self._send(comm, "@kazi autopilot")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        pk=paused.pk, state="completed",
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)
                after = await self._drain(comm)
            return paused, card, row, before + after

        for site, scenario in (
            ("a reply", reply_site), ("autopilot", autopilot_site),
        ):
            with self.subTest(site=site):
                result = self._run(scenario())
                if site == "a reply":
                    paused, card, row, owner_frames, other_frames = result
                    sockets = (
                        ("owner", owner_frames), ("second tab", other_frames),
                    )
                else:
                    paused, card, row, owner_frames = result
                    sockets = (("owner", owner_frames),)
                self.assertEqual(
                    card["approval_id"], row.metadata["short_id"],
                )
                for label, frames in sockets:
                    with self.subTest(site=site, socket=label):
                        self._assert_rides(
                            recorder, paused.pk, card["approval_id"],
                            frame_type="turn.resumed", decision="approved",
                            by=self.user.username,
                        )
                        self._assert_rides_in(
                            frames, paused.pk, card["approval_id"],
                            frame_type="turn.resumed", decision="approved",
                            by=self.user.username,
                        )

    # --- every cancel-type exit -----------------------------------------

    def test_every_cancel_type_exit_sends_one_cancelled_resolved_before_its_terminal(self):
        recorder = self._record_layer()

        def fresh_room():
            from chatbot.kazi_messages import get_kazi_member

            room = self.room.__class__.objects.create()
            room.participants.add(self.member, get_kazi_member())
            return room

        async def exit_site(site):
            room = await sync_to_async(fresh_room)()
            comm, _ = await self._connect(hello=True, room=room)
            self._queue_pause()
            await self._send(comm, "@kazi send it")
            paused, before = await self._pause(comm, room=room)
            card = self._card(before)
            row = await sync_to_async(self._row)(paused)
            if site == "waiting-pause stop":
                await sync_to_async(self._create_turn)(
                    "running", started_at=timezone.now(), room=room,
                )
                from chatbot.turn_runner import _stop_active_turn

                await _stop_active_turn(room.id, self.user.id)
                context = contextlib.nullcontext()
            elif site == "not recorded":
                context = patch(
                    "orchestration.coordinator.pending_approval_prompt",
                    new=AsyncMock(return_value={}),
                )
            elif site == "resume-swap stop":
                context = patch(
                    "chatbot.turn_runner.continue_pause_turn",
                    side_effect=PauseContinuationStopped("paused"),
                )
            else:
                context = contextlib.nullcontext()
            with context:
                if site == "decline":
                    await self._send(comm, "@kazi no")
                elif site == "turn.cancel":
                    await comm.send_json_to({
                        "type": "turn.cancel", "turn_id": str(paused.pk),
                    })
                elif site == "reset":
                    await self._send(comm, "@kazi reset")
                elif site == "not recorded":
                    await self._send(comm, "@kazi what is happening")
                elif site == "resume-swap stop":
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
            return paused, card, row, frames

        decisions = {
            "decline": "declined",
            "turn.cancel": "cancelled",
            "waiting-pause stop": "cancelled",
            "reset": "cancelled",
            "not recorded": "cancelled",
            "resume-swap stop": "cancelled",
        }
        for site, decision in decisions.items():
            with self.subTest(site=site):
                paused, card, row, frames = self._run(exit_site(site))
                self.assertEqual(
                    card["approval_id"], row.metadata["short_id"],
                )
                self._assert_rides(
                    recorder, paused.pk, card["approval_id"],
                    frame_type="turn.cancelled", decision=decision,
                    by=self.user.username,
                )
                terminals = self._turn_frames(
                    frames, turn_id=paused.pk, types={"turn.cancelled"},
                )
                self.assertEqual(len(terminals), 1)
                if site == "resume-swap stop":
                    # The placeholder the "yes" created is a different turn; it
                    # must not repeat the pause's card in its own terminal.
                    self.assertEqual(
                        [
                            f for f in frames
                            if f.get("type") == "approval.resolved"
                        ],
                        [
                            f for f in frames
                            if f.get("type") == "approval.resolved"
                            and str(f.get("turn_id")) == str(paused.pk)
                        ],
                        frames,
                    )
                    self.assertEqual(
                        len([
                            f for f in frames
                            if f.get("type") == "approval.resolved"
                        ]),
                        1,
                        frames,
                    )

    # --- superseded and both expiries -----------------------------------

    def test_supersede_and_both_expiry_paths_send_one_resolved(self):
        recorder = self._record_layer()

        def fresh_room():
            from chatbot.kazi_messages import get_kazi_member

            room = self.room.__class__.objects.create()
            room.participants.add(self.member, get_kazi_member())
            return room

        async def superseded_site():
            room = await sync_to_async(fresh_room)()
            comm, _ = await self._connect(hello=True, room=room)
            self._queue_pause()
            await self._send(comm, "@kazi send it")
            paused, before = await self._pause(comm, room=room)
            card = self._card(before)
            row = await sync_to_async(self._row)(paused)
            other = await sync_to_async(self._create_turn)(
                "queued", room=room,
            )
            await sync_to_async(supersede_pause)(paused, other.pk)
            frames = await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=paused.pk, types={"turn.superseded"},
                )),
            )
            return paused, card, row, frames

        async def lazy_expiry_site():
            from orchestration.turns import get_paused_turn

            room = await sync_to_async(fresh_room)()
            comm, _ = await self._connect(hello=True, room=room)
            self._queue_pause()
            await self._send(comm, "@kazi send it")
            paused, before = await self._pause(comm, room=room)
            card = self._card(before)
            row = await sync_to_async(self._row)(paused)
            await sync_to_async(Turn.objects.filter(pk=paused.pk).update)(
                pause_expires_at=timezone.now(),
            )
            await sync_to_async(get_paused_turn)(room.id, self.user.id)
            frames = await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=paused.pk, types={"turn.expired"},
                )),
            )
            return paused, card, row, frames

        async def sweep_site():
            room = await sync_to_async(fresh_room)()
            comm, _ = await self._connect(hello=True, room=room)
            self._queue_pause()
            await self._send(comm, "@kazi send it")
            paused, before = await self._pause(comm, room=room)
            card = self._card(before)
            row = await sync_to_async(self._row)(paused)
            await sync_to_async(Turn.objects.filter(pk=paused.pk).update)(
                pause_expires_at=timezone.now(),
            )
            await sync_to_async(sweep_stuck_approvals)()
            frames = await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=paused.pk, types={"turn.expired"},
                )),
            )
            return paused, card, row, frames

        for site, scenario, frame_type, decision, by in (
            ("superseded", superseded_site, "turn.superseded", "superseded",
             OWNER),
            ("lazy expiry", lazy_expiry_site, "turn.expired", "expired", None),
            ("sweep", sweep_site, "turn.expired", "expired", None),
        ):
            with self.subTest(site=site):
                paused, card, row, frames = self._run(scenario())
                self.assertEqual(
                    card["approval_id"], row.metadata["short_id"],
                )
                self._assert_rides(
                    recorder, paused.pk, card["approval_id"],
                    frame_type=frame_type, decision=decision, by=by,
                )
                terminals = self._turn_frames(
                    frames, turn_id=paused.pk, types={frame_type},
                )
                self.assertEqual(len(terminals), 1)

    # --- the sweep's missing terminal -----------------------------------

    def test_the_sweep_sends_an_expired_terminal_frame(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            self._queue_pause()
            await self._send(comm, "@kazi send it")
            paused, _before = await self._pause(comm)
            await sync_to_async(Turn.objects.filter(pk=paused.pk).update)(
                pause_expires_at=timezone.now(),
            )
            await sync_to_async(sweep_stuck_approvals)()
            return paused, await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=paused.pk, types={"turn.expired"},
                )),
            )

        paused, frames = self._run(scenario())
        expired = self._turn_frames(
            frames, turn_id=paused.pk, types={"turn.expired"},
        )
        self.assertEqual(len(expired), 1)
        self.assertEqual(expired[0]["reason"], "pause_expired")

    # --- stop at the pause edge -----------------------------------------

    def test_a_stop_at_either_pause_edge_sends_no_resolved(self):
        def gate_notice():
            from chatbot.stream_v2_testkit import GatedLayer

            inner = channel_layers["default"]
            gated = GatedLayer(inner).gate(
                contains_type="notice", mode="block",
            )
            previous = channel_layers.set("default", gated)

            def restore():
                if previous is None:
                    channel_layers.backends.pop("default", None)
                else:
                    channel_layers.set("default", previous)

            self.addCleanup(restore)
            return gated

        def fresh_room():
            from chatbot.kazi_messages import get_kazi_member

            room = self.room.__class__.objects.create()
            room.participants.add(self.member, get_kazi_member())
            return room

        async def before_confirmation():
            async def preview(name, tool_input, context):
                await sync_to_async(
                    lambda: Turn.objects.filter(
                        pk=context.get("turn_id"),
                    ).update(cancel_requested_at=timezone.now()),
                )()
                return None

            self.llm.queue(_response(
                [_tool("e1", "send_email", dict(SEND_EMAIL))],
                stop_reason="tool_use",
            ))
            comm, _ = await self._connect(hello=True)
            with patch(
                "orchestration.agent_loop.preview_tool", side_effect=preview,
            ):
                await self._send(comm, "@kazi send it")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        state="cancelled", end_reason="user_cancel",
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)
                return await self._drain(comm)

        async def between_confirmation_and_paused():
            room = await sync_to_async(fresh_room)()
            gated = gate_notice()
            self.llm.queue(_response(
                [_tool("e2", "send_email", dict(SEND_EMAIL))],
                stop_reason="tool_use",
            ))
            comm, _ = await self._connect(hello=True, room=room)
            await self._send(comm, "@kazi send it")
            await asyncio.wait_for(gated.started.wait(), timeout=5)
            await sync_to_async(
                lambda: Turn.objects.filter(
                    room=room, state__in=("running", "paused"),
                ).update(cancel_requested_at=timezone.now()),
            )()
            gated.release.set()
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    room=room, state="cancelled",
                ).exists(),
            ))
            await self.runner.drain(timeout=15)
            return await self._drain(
                comm,
                done=lambda seen: bool(
                    self._turn_frames(seen, types=TERMINAL_TYPES)
                ),
            )

        async def failed_pause_write():
            self.llm.queue(_response(
                [_tool("f1", "send_email", dict(SEND_EMAIL))],
                stop_reason="tool_use",
            ))
            comm, _ = await self._connect(hello=True)
            with patch(
                "orchestration.stream_seq.persist_run_seq",
                new=lambda *args, **kwargs: False,
            ):
                await self._send(comm, "@kazi send it")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        state__in=("cancelled", "failed"),
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)
                return await self._drain(
                    comm,
                    done=lambda seen: bool(
                        self._turn_frames(seen, types=TERMINAL_TYPES)
                    ),
                )

        for label, scenario in (
            ("before confirmation", before_confirmation),
            ("between confirmation and paused", between_confirmation_and_paused),
            ("pause write failed", failed_pause_write),
        ):
            with self.subTest(edge=label):
                frames = self._run(scenario())
                self.assertFalse(any(
                    f.get("type") == "approval.resolved" for f in frames
                ), frames)
                terminals = self._turn_frames(frames, types=TERMINAL_TYPES)
                self.assertEqual(
                    [f["type"] for f in terminals], ["turn.cancelled"],
                )

    # --- budget and quota pauses send none ------------------------------

    def test_budget_and_quota_pause_exits_send_no_resolved(self):
        from django.test import override_settings

        from orchestration.llm_client import TokenQuotaExceeded

        def fresh_room():
            from chatbot.kazi_messages import get_kazi_member

            room = self.room.__class__.objects.create()
            room.participants.add(self.member, get_kazi_member())
            return room

        async def budget_site(exit_kind):
            room = await sync_to_async(fresh_room)()
            comm, _ = await self._connect(hello=True, room=room)
            self.llm.queue(_response(
                [_tool("b1", "request_more_budget", {"reason": "need more"})],
                stop_reason="tool_use",
                usage={"input_tokens": 50, "output_tokens": 50},
            ))
            with override_settings(
                AGENT_TURN_TOKEN_BUDGET=10,
                AGENT_TURN_TOKEN_BUDGET_MAX=100000,
            ):
                await self._send(comm, "@kazi keep going")
                paused, _before = await self._pause(comm, room=room)
                return await self._ending_exit(comm, paused, exit_kind)

        async def quota_site(exit_kind):
            async def raised():
                raise TokenQuotaExceeded(3600)

            room = await sync_to_async(fresh_room)()
            comm, _ = await self._connect(hello=True, room=room)
            self.llm.queue(raised)
            await self._send(comm, "@kazi keep going")
            paused, _before = await self._pause(comm, room=room)
            return await self._ending_exit(comm, paused, exit_kind)

        for label, scenario in (("budget", budget_site), ("quota", quota_site)):
            for exit_kind, state, terminal in (
                ("decline", "cancelled", "turn.cancelled"),
                ("continue", "completed", "turn.completed"),
            ):
                with self.subTest(pause=label, exit=exit_kind):
                    paused, frames = self._run(scenario(exit_kind))
                    self.assertFalse(any(
                        f.get("type") == "approval.resolved"
                        and str(f.get("turn_id")) == str(paused.pk)
                        for f in frames
                    ), frames)
                    terminals = self._turn_frames(
                        frames, turn_id=paused.pk, types={terminal},
                    )
                    self.assertEqual(len(terminals), 1)
                    self.assertTrue(Turn.objects.filter(
                        pk=paused.pk, state=state,
                    ).exists())

    # --- a loser sends nothing ------------------------------------------

    def test_a_writer_that_lost_its_cas_sends_no_resolved(self):
        from orchestration.turns import atransition as real_atransition

        async def scenario():
            comm, _ = await self._connect(hello=True)
            self._queue_pause()
            await self._send(comm, "@kazi send it")
            paused, before = await self._pause(comm)
            card = self._card(before)
            await self._drain(comm)

            async def losing(turn_id, version, to_state, **kwargs):
                # Another writer wins first; this one then loses its CAS.
                await real_atransition(
                    str(turn_id), version, to_state, **kwargs,
                )
                return False

            with patch("orchestration.turns.atransition", new=losing):
                await comm.send_json_to({
                    "type": "turn.cancel", "turn_id": str(paused.pk),
                })
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        pk=paused.pk, state="cancelled",
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)
            return paused, card, await self._drain(comm)

        paused, card, frames = self._run(scenario())
        self.assertFalse(any(
            f.get("type") == "approval.resolved"
            and str(f.get("turn_id")) == str(paused.pk)
            for f in frames
        ), frames)
        self.assertEqual(
            self._turn_frames(
                frames, turn_id=paused.pk, types=TERMINAL_TYPES,
            ),
            [],
        )

    # --- the approval id is the card's and the row's --------------------

    def test_the_resolved_approval_id_is_the_cards_and_the_rows(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            self._queue_pause()
            self.llm.queue(_response([_text("Sent.")]))
            await self._send(comm, "@kazi send it")
            paused, before = await self._pause(comm)
            card = self._card(before)
            row = await sync_to_async(self._row)(paused)
            await self._send(comm, "@kazi yes")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    pk=paused.pk, state="completed",
                ).exists(),
            ))
            await self.runner.drain(timeout=15)
            return paused, card, row, before + await self._drain(comm)

        paused, card, row, frames = self._run(scenario())
        resolved = [
            f for f in self._turn_frames(frames, turn_id=paused.pk)
            if f.get("type") == "approval.resolved"
        ]
        self.assertEqual(len(resolved), 1)
        short = row.metadata["short_id"]
        self.assertEqual(card["approval_id"], short)
        self.assertEqual(resolved[0]["approval_id"], card["approval_id"])
        self.assertEqual(resolved[0]["approval_id"], short)

    # --- the out-of-run seq block ---------------------------------------

    def test_an_out_of_run_resolved_and_terminal_take_consecutive_numbers(self):
        from orchestration.stream_seq import emit_terminal

        async def scenario():
            comm, _ = await self._connect(hello=True)
            self._queue_pause()
            await self._send(comm, "@kazi send it")
            paused, before = await self._pause(comm)
            card = self._card(before)
            await self._drain(comm)
            await comm.send_json_to({
                "type": "turn.cancel", "turn_id": str(paused.pk),
            })
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    pk=paused.pk, state="cancelled",
                ).exists(),
            ))
            await self.runner.drain(timeout=15)
            first = await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=paused.pk, types={"turn.cancelled"},
                )),
            )
            # A later out-of-run writer continues after the same increment.
            later = await sync_to_async(emit_terminal)(
                paused.pk, self.room.id, "turn.failed",
                reason_code="late", partial=False,
            )
            await self.runner.drain(timeout=15)
            return paused, card, first + await self._drain(comm), later

        paused, card, frames, later = self._run(scenario())
        resolved_frames = [
            f for f in frames
            if f.get("type") == "approval.resolved"
            and str(f.get("turn_id")) == str(paused.pk)
        ]
        self.assertEqual(len(resolved_frames), 1, [
            f.get("type") for f in frames
        ])
        terminal_frames = [
            f for f in frames
            if f.get("type") == "turn.cancelled"
            and str(f.get("turn_id")) == str(paused.pk)
        ]
        self.assertEqual(len(terminal_frames), 1)
        resolved = resolved_frames[0]
        terminal = terminal_frames[0]
        self.assertEqual(resolved["seq"], paused.stream_seq + 1)
        self.assertEqual(terminal["seq"], resolved["seq"] + 1)
        self.assertEqual(later, terminal["seq"] + 1)

    # --- v1 stays byte-identical ----------------------------------------

    def test_v1_frames_of_an_approval_decline_are_unchanged(self):
        self.llm.queue(_response(
            [_tool("v1", "send_email", dict(SEND_EMAIL))],
            stop_reason="tool_use",
        ))

        async def scenario():
            comm, _ = await self._connect(hello=False)
            await self._send(comm, "@kazi send it")
            paused, before = await self._pause(comm)
            await self._send(comm, "@kazi no")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    pk=paused.pk, state="cancelled",
                ).exists(),
            ))
            await self.runner.drain(timeout=15)
            return before + await self._drain(
                comm,
                # v1 has no typed terminal; wait for the saved decline line.
                done=lambda seen: any(
                    f.get("command") == "ai_message_saved"
                    and f.get("message", {}).get("content")
                    == "Cancelled the pending send email."
                    for f in seen
                ),
            )

        from chatbot.test_stream_endings import _CONFIRM_PROMPT

        def echo(content):
            return normalise({
                "command": "new_message",
                "message": {
                    "id": 1, "member": self.user.username, "content": content,
                    "timestamp": "x", "parent_id": None,
                },
            })

        def step(phase, state, message):
            return normalise({
                "command": "orchestration_step",
                "event": {
                    "step_id": "turn_1", "phase": phase, "state": state,
                    "message": message, "timestamp": "x",
                },
            })

        def stream(chunk, is_final=False):
            return {"command": "ai_stream", "chunk": chunk, "is_final": is_final}

        def saved(content):
            return normalise({
                "command": "ai_message_saved",
                "message": {
                    "id": 2, "member": "kazi", "content": content,
                    "timestamp": "x", "parent_id": None,
                },
            })

        cancel = "Cancelled the pending send email."
        expected = [
            echo("@kazi send it"),
            step("planning", "started", "Thinking\u2026"),
            step("thinking", "started", "Reasoning\u2026"),
            stream(_CONFIRM_PROMPT),
            step("validating", "completed", "Waiting for confirmation."),
            step("done", "completed", "Request complete."),
            stream("", is_final=True),
            saved(_CONFIRM_PROMPT),
            echo("@kazi no"),
            stream(cancel),
            step("done", "completed", "Request complete."),
            stream("", is_final=True),
            saved(cancel),
        ]
        frames = self._run(scenario())
        self.assertEqual([normalise(f) for f in frames], expected)
        self.assertFalse(any(f.get("v") == 2 for f in frames))
        self.assertNotIn("approval.resolved", json.dumps(frames))
