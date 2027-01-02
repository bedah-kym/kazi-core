"""217a-2b-5a: the approval card on v2.

The card rides the same batch as ``turn.paused``, so these tests drive the real
consumer, runner, sink and Turn row through a ``WebsocketCommunicator``. Only
the model, the executor and the dry-run preview are faked, as the kit does.
"""
from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, patch

from asgiref.sync import sync_to_async
from channels.layers import channel_layers
from django.utils import timezone

from chatbot.stream_v2_testkit import (
    GatedLayer,
    TERMINAL_TYPES,
    StreamV2TestCase,
    _response,
    _text,
    _tool,
    normalise,
)
from orchestration import agent_loop
from orchestration.llm_client import TokenQuotaExceeded
from orchestration.models import Turn
from orchestration.turns import USER_CANCEL
from workflows.models import WorkflowApprovalRecord

SEND_EMAIL = {"to": "a@b.c", "body": "hi"}
SEND_EMAIL_TWO = {"to": "c@d.e", "body": "yo"}


class ApprovalCardTests(StreamV2TestCase):
    async def _pause(self, comm, text="@kazi send it", room=None):
        query = Turn.objects.filter(state="paused")
        if room is not None:
            query = query.filter(room=room)

        def paused_turn():
            return query.get()

        self.assertTrue(await self._wait_for(
            lambda: query.exists(),
        ))
        await self.runner.drain(timeout=15)
        paused = await sync_to_async(paused_turn)()
        frames = await self._drain(comm)
        return paused, frames

    @staticmethod
    def _cards(frames):
        return [f for f in frames if f.get("type") == "approval.requested"]

    @staticmethod
    def _row(turn):
        return WorkflowApprovalRecord.objects.get(turn=turn, status="pending")

    def _approval_frames(self, call_id="c1", tool_input=None, room=None):
        self.llm.queue(_response(
            [_tool(call_id, "send_email", dict(tool_input or SEND_EMAIL))],
            stop_reason="tool_use",
        ))

        async def scenario():
            comm, _ = await self._connect(hello=True, room=room)
            await self._send(comm, "@kazi send it")
            return await self._pause(comm, room=room)

        return self._run(scenario())

    def test_an_approval_pause_renders_notice_card_then_paused_with_fields(self):
        turn, frames = self._approval_frames()

        types = [f["type"] for f in frames]
        self.assertIn("approval.requested", types)
        index = types.index("approval.requested")
        self.assertEqual(types[index - 1], "notice")
        self.assertEqual(types[index + 1], "turn.paused")
        notice, card, paused = frames[index - 1:index + 2]
        self.assertEqual(card["turn_id"], str(turn.pk))
        self.assertEqual([card["seq"], paused["seq"]], [
            notice["seq"] + 1, notice["seq"] + 2,
        ])
        self.assertEqual(set(card), {
            "v", "type", "turn_id", "seq", "approval_id", "owner",
            "prompt_text", "calls", "effects", "tier", "expires_at",
        })
        self.assertEqual(card["owner"], self.user.username)
        self.assertIsNone(card["tier"])
        self.assertEqual(card["calls"], [{
            "call_id": "c1",
            "name": "send_email",
            "input": SEND_EMAIL,
            "effects": None,
        }])
        self.assertIsNone(card["effects"])
        row = self._row(turn)
        self.assertEqual(card["approval_id"], row.metadata["short_id"])

    def test_calls_input_matches_the_prompt_calls_with_a_long_value_and_a_restricted_key(self):
        long_body = "L" * 300
        tool_input = {
            "to": "a@b.c", "body": long_body, "password": "hunter2",  # nosec B105 — fake fixture secret
        }
        turn, frames = self._approval_frames(tool_input=tool_input)

        cards = self._cards(frames)
        self.assertEqual(len(cards), 1)
        state = self._run(async_state(turn, self.room.id, self.user.id))
        self.assertIsNotNone(state)
        expected = agent_loop._approval_prompt_calls([
            {"name": call["name"], "input": call["input"]}
            for call in state.pending_tools
        ])
        card = cards[0]
        self.assertEqual(
            [{"name": call["name"], "input": call["input"]} for call in card["calls"]],
            expected,
        )
        self.assertEqual(card["calls"][0]["input"]["body"], long_body)
        self.assertEqual(
            card["calls"][0]["input"]["password"],
            "[secret value, not sent]",
        )

    def _event_prompt(self, turn):
        state = agent_loop.load_pending_state(
            turn.room_id, turn.user_id, turn_id=turn.pk,
        )
        return state

    def test_prompt_text_is_the_rows_prompt_without_the_autopilot_hint(self):
        def fresh_room():
            from chatbot.kazi_messages import get_kazi_member

            room = self.room.__class__.objects.create()
            room.participants.add(self.member, get_kazi_member())
            return room

        turn, frames = self._approval_frames(
            tool_input={"to": "the team", "body": "hi"},
        )
        cards = self._cards(frames)
        self.assertEqual(len(cards), 1)
        row = self._row(turn)
        self.assertEqual(cards[0]["prompt_text"], row.approval_message)
        notice = next(
            f for f in frames
            if f.get("type") == "notice" and f.get("seq") == cards[0]["seq"] - 1
        )
        # The card takes the event's exact message, which is what the notice
        # carries, not the row's redacted display text.
        self.assertEqual(cards[0]["prompt_text"], notice["text"])

        restricted = {
            "to": "the team", "body": "B" * 300, "password": "hunter2",  # nosec B105 — fake fixture secret
        }
        room = sync_to_async(fresh_room)()
        turn2, frames2 = self._approval_frames(
            tool_input=restricted, room=self._run(room),
        )
        cards2 = self._cards(frames2)
        self.assertEqual(len(cards2), 1)
        state2 = self._run(self._event_prompt(turn2))
        short2 = self._row(turn2).metadata["short_id"]
        event_message = agent_loop._approval_prompt_for_calls(
            list(state2.pending_tools), short2,
        )
        self.assertEqual(cards2[0]["prompt_text"], event_message)
        self.assertNotEqual(
            cards2[0]["prompt_text"], self._row(turn2).approval_message,
        )

        def open_profile(room_id=None, preferences=None):
            from orchestration.shell.profiles import PROFILES

            return PROFILES["open"]

        self.llm.queue(_response(
            [_tool("s1", "run_command", {"command": "rm notes.txt"})],
            stop_reason="tool_use",
        ))

        async def shell_scenario():
            room = await sync_to_async(fresh_room)()
            comm, _ = await self._connect(hello=True, room=room)
            with patch(
                "orchestration.shell.profiles.resolve_profile",
                new=open_profile,
            ), patch(
                "orchestration.shell.autopilot.is_armed", return_value=False,
            ), patch(
                "orchestration.coordinator._conversation_tainted",
                return_value=False,
            ):
                await self._send(comm, "@kazi run it")
                return await self._pause(comm, room=room)

        _shell_turn, shell_frames = self._run(shell_scenario())
        shell_cards = self._cards(shell_frames)
        self.assertEqual(len(shell_cards), 1)
        self.assertEqual(shell_cards[0]["tier"], "bounded")
        notice = next(
            f for f in shell_frames
            if f.get("type") == "notice"
            and f.get("seq") == shell_cards[0]["seq"] - 1
        )
        from orchestration.coordinator import _AUTOPILOT_HINT

        hint = _AUTOPILOT_HINT.strip()
        self.assertIn(hint, notice["text"])
        self.assertNotIn(hint, shell_cards[0]["prompt_text"])
        self.assertEqual(shell_cards[0]["tier"], "bounded")

        # The card's prompt is the loop event's exact message, never the row's
        # redacted/truncated display text. A restricted key and a long body
        # make the two sources distinguishable.
        exact_input = {
            "to": "a@b.c", "body": "x" * 300, "password": "hunter2",  # nosec B105 — fake fixture secret
        }
        self.llm.queue(_response(
            [_tool("e3", "send_email", dict(exact_input))],
            stop_reason="tool_use",
        ))

        async def exact_scenario():
            room = await sync_to_async(fresh_room)()
            comm, _ = await self._connect(hello=True, room=room)
            await self._send(comm, "@kazi send it")
            return room, await self._pause(comm, room=room)

        exact_room, (exact_turn, exact_frames) = self._run(exact_scenario())
        exact_card = self._cards(exact_frames)[0]
        exact_row = self._row(exact_turn)

        async def loaded():
            return await agent_loop.load_pending_state(
                exact_room.id, self.user.id, turn_id=exact_turn.pk,
            )

        state = self._run(loaded())
        event_message = agent_loop._approval_prompt_for_calls(
            state.pending_tools, exact_row.metadata["short_id"],
        )
        self.assertEqual(exact_card["prompt_text"], event_message)
        self.assertNotEqual(exact_card["prompt_text"], exact_row.approval_message)
        self.assertIn("x" * 300, exact_card["prompt_text"])

    def test_approval_id_on_the_card_and_on_turn_paused_is_the_rows_short_id(self):
        turn, frames = self._approval_frames()

        cards = self._cards(frames)
        self.assertEqual(len(cards), 1)
        paused = next(f for f in frames if f.get("type") == "turn.paused")
        short_id = self._row(turn).metadata["short_id"]
        self.assertRegex(short_id, r"^[0-9a-f]{8}$")
        self.assertEqual(cards[0]["approval_id"], short_id)
        self.assertEqual(paused["approval_id"], short_id)
        notice = next(
            f for f in frames
            if f.get("type") == "notice" and f.get("seq") == cards[0]["seq"] - 1
        )
        self.assertIn(f"(approval id {short_id})", notice["text"])

    def test_card_paused_and_row_share_one_expires_at(self):
        turn, frames = self._approval_frames()

        cards = self._cards(frames)
        self.assertEqual(len(cards), 1)
        paused = next(f for f in frames if f.get("type") == "turn.paused")
        row = self._row(turn)
        self.assertEqual(cards[0]["expires_at"], paused["expires_at"])
        self.assertEqual(cards[0]["expires_at"], row.expires_at.isoformat())

    def test_owner_is_turn_started_user_and_a_second_member_gets_the_same_card(self):
        def team_room():
            from chatbot.kazi_messages import get_kazi_member

            team = self.room.__class__.objects.create()
            team.participants.add(
                self.member, self.other_member, get_kazi_member(),
            )
            return team

        self.llm.queue(_response(
            [_tool("t1", "send_email", dict(SEND_EMAIL))],
            stop_reason="tool_use",
        ))

        async def scenario():
            team = await sync_to_async(team_room)()
            owner, _ = await self._connect(user=self.user, hello=True, room=team)
            other, _ = await self._connect(user=self.other, hello=True, room=team)
            await self._send(owner, "@kazi send it", user=self.user)
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="paused").exists(),
            ))
            await self.runner.drain(timeout=15)
            return await self._drain(owner), await self._drain(other)

        owner_frames, other_frames = self._run(scenario())
        owner_cards = self._cards(owner_frames)
        other_cards = self._cards(other_frames)
        self.assertEqual(len(owner_cards), 1)
        self.assertEqual(len(other_cards), 1)
        self.assertEqual(owner_cards[0]["approval_id"], other_cards[0]["approval_id"])
        self.assertEqual(owner_cards[0]["owner"], self.user.username)
        self.assertEqual(other_cards[0]["owner"], self.user.username)
        for frame in (
            next(f for f in owner_frames if f.get("type") == "turn.started"),
            next(f for f in other_frames if f.get("type") == "turn.started"),
        ):
            self.assertEqual(frame["user"], owner_cards[0]["owner"])

    def test_a_secret_in_an_effect_line_never_reaches_a_v2_frame(self):
        first_secret = "first1234"  # nosec B105 — fake fixture secret
        second_secret = "second5678"  # nosec B105 — fake fixture secret
        secret = first_secret
        previews = iter([
            [f"API_KEY={first_secret}"],
            [f"password={second_secret}"],
        ])
        agent_loop.preview_tool.side_effect = lambda *args, **kwargs: next(previews)
        self.llm.queue(_response(
            [
                _tool("s1", "send_email", dict(SEND_EMAIL)),
                _tool("s2", "send_email", dict(SEND_EMAIL_TWO)),
            ],
            stop_reason="tool_use",
        ))

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi send both")
            return await self._pause(comm)

        turn, frames = self._run(scenario())
        cards = self._cards(frames)
        self.assertEqual(len(cards), 1)
        row = self._row(turn)
        self.assertEqual(cards[0]["effects"], row.metadata["effects"])
        self.assertEqual(cards[0]["calls"][0]["effects"], row.metadata["effects"])
        self.assertEqual(
            cards[0]["calls"][0]["effects"], ["API_KEY=[REDACTED SECRET]"],
        )
        self.assertEqual(
            cards[0]["calls"][1]["effects"], ["password=[REDACTED SECRET]"],
        )
        self.assertNotIn(first_secret, json.dumps(frames))
        self.assertNotIn(second_secret, json.dumps(frames))
        self.assertNotIn(secret, json.dumps(frames))
        self.assertNotIn(secret, cards[0]["effects"][0])

    def test_the_cards_lines_show_the_address_and_the_row_keeps_it_hidden(self):
        line = "Email to ann@example.com, password=first1234"  # nosec B105 - fake fixture secret
        agent_loop.preview_tool.side_effect = AsyncMock(return_value=[line])
        self.llm.queue(_response([_tool("s1", "send_email", dict(SEND_EMAIL))], stop_reason="tool_use"))

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi send it")
            return await self._pause(comm)

        turn, frames = self._run(scenario())
        [card] = self._cards(frames)
        shown = ["Email to ann@example.com, password=[REDACTED SECRET]"]
        self.assertEqual((card["effects"], card["calls"][0]["effects"]), (shown, shown))
        self.assertEqual(self._row(turn).metadata["effects"], ["Email to [REDACTED EMAIL], password=[REDACTED SECRET]"])

    def test_no_card_when_a_stop_lands_at_either_pause_edge(self):
        async def stop_before_confirmation():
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
                        state="cancelled", end_reason=USER_CANCEL,
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)
                return await self._drain(comm)

        def gate_notice():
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

        async def stop_between_confirmation_and_paused():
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

        for label, scenario in (
            ("before confirmation", stop_before_confirmation),
            ("between confirmation and paused", stop_between_confirmation_and_paused),
        ):
            with self.subTest(site=label):
                frames = self._run(scenario())
                self.assertEqual(self._cards(frames), [])
                self.assertEqual(
                    self._turn_frames(frames, types={"turn.paused"}), [],
                )
                self.assertEqual(
                    [f["type"] for f in self._turn_frames(
                        frames, types=TERMINAL_TYPES,
                    )],
                    ["turn.cancelled"],
                )

    def test_no_card_when_the_pause_write_fails_or_the_pause_is_lost(self):
        from orchestration import coordinator as coordinator_mod
        from orchestration.stream_seq import emit_terminal

        async def failed_write():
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

        async def lost_pause():
            self.llm.queue(_response(
                [_tool("l1", "send_email", dict(SEND_EMAIL))],
                stop_reason="tool_use",
            ))
            comm, _ = await self._connect(hello=True)
            real_atransition = coordinator_mod.atransition
            triggered = {"n": 0}

            async def racing(turn_id, version, to_state, **kwargs):
                if triggered["n"] == 0 and to_state == "paused":
                    current = await coordinator_mod.aget_turn(turn_id)
                    if current is not None and current.state == "paused":
                        triggered["n"] = 1
                        won = await real_atransition(
                            str(current.pk), current.version, "cancelled",
                            from_state="paused", end_reason="user_cancel",
                        )
                        if won:
                            await sync_to_async(emit_terminal)(
                                current.pk, self.room.id, "turn.cancelled",
                                reason="user_cancel", partial=False,
                            )
                return await real_atransition(
                    turn_id, version, to_state, **kwargs,
                )

            with patch.object(coordinator_mod, "atransition", new=racing):
                await self._send(comm, "@kazi send it")
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(
                        self._turn_frames(seen, types=TERMINAL_TYPES)
                    ),
                )
                return frames + await self._drain(comm)

        for label, scenario in (
            ("pause write failed", failed_write),
            ("pause lost", lost_pause),
        ):
            with self.subTest(site=label):
                frames = self._run(scenario())
                self.assertEqual(self._cards(frames), [])
                self.assertEqual(
                    self._turn_frames(frames, types={"turn.paused"}), [],
                )

    def test_a_multi_call_pause_renders_one_card_in_order_and_keeps_the_call_ids(self):
        self.llm.queue(
            _response(
                [
                    _tool("m1", "send_email", dict(SEND_EMAIL)),
                    _tool("m2", "send_email", dict(SEND_EMAIL_TWO)),
                ],
                stop_reason="tool_use",
            ),
            _response([_text("Both sent.")]),
        )

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi send both")
            paused, before = await self._pause(comm)
            await self._send(comm, "@kazi yes")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="completed").exists(),
            ))
            await self.runner.drain(timeout=15)
            return paused, before + await self._drain(comm)

        turn, frames = self._run(scenario())
        cards = self._cards(frames)
        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertEqual(
            [call["call_id"] for call in card["calls"]], ["m1", "m2"],
        )
        self.assertEqual(
            [call["input"] for call in card["calls"]],
            [SEND_EMAIL, SEND_EMAIL_TWO],
        )
        starts = [
            f for f in self._turn_frames(frames, turn_id=turn.pk)
            if f["type"] == "tool.started"
        ]
        self.assertEqual(
            [frame["call_id"] for frame in starts],
            [call["call_id"] for call in card["calls"]],
        )

    def test_a_long_provider_call_id_is_the_same_on_the_card_and_on_tool_started(self):
        long_id = "toolu_" + "x" * 194
        self.llm.queue(
            _response(
                [_tool(long_id, "send_email", dict(SEND_EMAIL))],
                stop_reason="tool_use",
            ),
            _response([_text("Sent.")]),
        )

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi send it")
            paused, before = await self._pause(comm)
            await self._send(comm, "@kazi yes")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="completed").exists(),
            ))
            await self.runner.drain(timeout=15)
            return paused, before + await self._drain(comm)

        turn, frames = self._run(scenario())
        cards = self._cards(frames)
        self.assertEqual(len(cards), 1)
        starts = [
            f for f in self._turn_frames(frames, turn_id=turn.pk)
            if f["type"] == "tool.started"
        ]
        self.assertEqual(len(starts), 1)
        self.assertEqual(cards[0]["calls"][0]["call_id"], starts[0]["call_id"])
        self.assertEqual(cards[0]["calls"][0]["call_id"], long_id[:128])

    def test_budget_and_quota_pauses_render_no_card_and_no_approval_id(self):
        from django.test import override_settings

        def fresh_room():
            from chatbot.kazi_messages import get_kazi_member

            room = self.room.__class__.objects.create()
            room.participants.add(self.member, get_kazi_member())
            return room

        async def budget():
            self.llm.queue(_response(
                [_tool("b1", "request_more_budget", {"reason": "need more"})],
                stop_reason="tool_use",
                usage={"input_tokens": 50, "output_tokens": 50},
            ))
            room = await sync_to_async(fresh_room)()
            comm, _ = await self._connect(hello=True, room=room)
            with override_settings(
                AGENT_TURN_TOKEN_BUDGET=10,
                AGENT_TURN_TOKEN_BUDGET_MAX=100000,
            ):
                await self._send(comm, "@kazi keep going")
                return await self._pause(comm, room=room)

        async def quota():
            async def raised():
                raise TokenQuotaExceeded(3600)

            self.llm.queue(raised)
            room = await sync_to_async(fresh_room)()
            comm, _ = await self._connect(hello=True, room=room)
            await self._send(comm, "@kazi keep going")
            return await self._pause(comm, room=room)

        for label, scenario, kind in (
            ("budget", budget, "budget"),
            ("quota", quota, "quota"),
        ):
            with self.subTest(pause=label):
                _turn, frames = self._run(scenario())
                self.assertEqual(self._cards(frames), [])
                paused = self._turn_frames(frames, types={"turn.paused"})
                self.assertEqual(len(paused), 1)
                self.assertEqual(paused[0]["pause_kind"], kind)
                self.assertNotIn("approval_id", paused[0])

    def test_v1_frames_of_an_approval_pause_are_unchanged(self):
        self.llm.queue(_response(
            [_tool("v1", "send_email", dict(SEND_EMAIL))],
            stop_reason="tool_use",
        ))

        async def scenario():
            comm, _ = await self._connect(hello=False)
            await self._send(comm, "@kazi send it")
            turn, frames = await self._pause(comm)
            return turn, frames

        _turn, frames = self._run(scenario())
        from chatbot.test_stream_endings import _CONFIRM_PROMPT

        self.assertFalse(any(f.get("v") == 2 for f in frames))
        self.assertFalse(any(f.get("type") == "approval.requested" for f in frames))
        self.assertEqual(
            [normalise(frame) for frame in frames],
            [
                normalise({
                    "command": "new_message",
                    "message": {
                        "id": 1, "member": self.user.username,
                        "content": "@kazi send it", "timestamp": "x",
                        "parent_id": None,
                    },
                }),
                normalise({"command": "orchestration_step", "event": {
                    "step_id": "turn_1", "phase": "planning", "state": "started",
                    "message": "Thinking\u2026", "timestamp": "x",
                }}),
                normalise({"command": "orchestration_step", "event": {
                    "step_id": "turn_1", "phase": "thinking", "state": "started",
                    "message": "Reasoning\u2026", "timestamp": "x",
                }}),
                {"command": "ai_stream", "chunk": _CONFIRM_PROMPT, "is_final": False},
                normalise({"command": "orchestration_step", "event": {
                    "step_id": "turn_1", "phase": "validating",
                    "state": "completed", "message": "Waiting for confirmation.",
                    "timestamp": "x",
                }}),
                normalise({"command": "orchestration_step", "event": {
                    "step_id": "turn_1", "phase": "done", "state": "completed",
                    "message": "Request complete.", "timestamp": "x",
                }}),
                {"command": "ai_stream", "chunk": "", "is_final": True},
                normalise({"command": "ai_message_saved", "message": {
                    "id": 2, "member": "kazi", "content": _CONFIRM_PROMPT,
                    "timestamp": "x", "parent_id": None,
                }}),
            ],
        )


async def async_state(turn, room_id, user_id):
    return await agent_loop.load_pending_state(
        room_id, user_id, turn_id=turn.pk,
    )
