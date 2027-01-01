"""217a-2b-5d: answer an approval by its id; an adopted reply gets no frames.

#358 item 1: "yes <id>" / "no <id>" answers the waiting approval pause exactly
as the bare reply; a wrong id changes nothing. Item 2: the reply's placeholder
Turn, adopted by the paused turn, sends no v2 frames of its own.

Every test drives the real consumer, runner, sink and Turn/approval rows
through a ``WebsocketCommunicator``. Only the model and the executor are faked,
as the shared kit does.
"""
from __future__ import annotations

import json

from asgiref.sync import sync_to_async
from django.test import SimpleTestCase, override_settings

from chatbot.stream_v2_testkit import (
    StreamV2TestCase,
    _response,
    _text,
    _tool,
    normalise,
)
from orchestration.models import Turn
from workflows.models import WorkflowApprovalRecord

SEND_EMAIL = {"to": "a@b.c", "body": "hi"}
APPROVAL_ID_NO_LONGER_WAITING_NOTICE = (
    "That approval is no longer waiting, so nothing changed."
)
APPROVAL_ID_NO_PAUSE_FACT = (
    "[Harness: no approval is waiting; nothing was run or approved by this "
    "reply. Answer the user's message.]"
)
_VOLATILE_IDS = {
    "message_id", "request_message_id", "final_message_id", "by_turn_id",
    "superseded_by_id", "call_id", "part_id", "receipt_id",
}


def _comparable(frame):
    """Normalize one frame across two independent runs."""
    def field(key, value):
        if key in _VOLATILE_IDS and value is not None:
            return "<id>"
        # How long a call took differs between two runs. That it has a time, and of what type, does not.
        return f"<{type(value).__name__}>" if key == "duration_ms" else walk(value)

    def walk(node):
        if isinstance(node, dict):
            return {key: field(key, value) for key, value in node.items()}
        if isinstance(node, list):
            return [walk(item) for item in node]
        return node

    return walk(normalise(frame))


class ComparableTests(SimpleTestCase):
    """What the comparison of two runs may overlook, and what it may not (#624)."""

    def _result(self, **fields):
        return _comparable({"v": 2, "type": "tool.result", "turn_id": "t", "seq": 4, "call_id": "c", "status": "ok", **fields})

    def test_two_run_times_are_the_same(self):
        self.assertEqual(self._result(duration_ms=0), self._result(duration_ms=1))

    def test_a_run_time_that_is_empty_missing_or_no_number_is_a_difference(self):
        timed = self._result(duration_ms=0)
        for other in (self._result(duration_ms=None), self._result(), self._result(duration_ms="0")):
            self.assertNotEqual(timed, other)

    def test_another_outcome_is_a_difference(self):
        self.assertNotEqual(self._result(duration_ms=0), self._result(duration_ms=0, status="error"))


class ApprovalIdReplyTests(StreamV2TestCase):
    maxDiff = None

    def _fresh_room(self):
        from chatbot.kazi_messages import get_kazi_member

        room = self.room.__class__.objects.create()
        room.participants.add(self.member, get_kazi_member())
        return room

    def _team_room(self):
        from chatbot.kazi_messages import get_kazi_member

        room = self.room.__class__.objects.create()
        room.participants.add(
            self.member, self.other_member, get_kazi_member(),
        )
        return room

    def _queue_pause(self):
        self.llm.queue(_response(
            [_tool("c1", "send_email", dict(SEND_EMAIL))],
            stop_reason="tool_use",
        ))

    @staticmethod
    def _card(frames):
        cards = [f for f in frames if f.get("type") == "approval.requested"]
        assert len(cards) == 1, cards
        return cards[0]

    @staticmethod
    def _row(turn):
        return WorkflowApprovalRecord.objects.filter(turn=turn).first()

    @staticmethod
    def _placeholder(paused):
        return Turn.objects.get(superseded_by_id=paused.pk, state="superseded")

    async def _pause(self, comm, room):
        self.assertTrue(await self._wait_for(
            lambda: Turn.objects.filter(room=room, state="paused").exists(),
        ))
        await self.runner.drain(timeout=15)
        paused = await sync_to_async(
            lambda: Turn.objects.get(room=room, state="paused"),
        )()
        return paused, await self._drain(comm)

    async def _reply_turn(self, room, paused):
        self.assertTrue(await self._wait_for(
            lambda: Turn.objects.filter(
                room=room, state="completed",
            ).exclude(pk=paused.pk).exists(),
        ))
        await self.runner.drain(timeout=15)
        return await sync_to_async(
            lambda: Turn.objects.filter(
                room=room, state="completed",
            ).exclude(pk=paused.pk).get(),
        )()

    def _resumed_frames(self, reply, extra=""):
        """Run one pause + reply; return the paused turn's whole frame list."""

        async def scenario():
            room = await sync_to_async(self._fresh_room)()
            comm, _ = await self._connect(hello=True, room=room)
            self._queue_pause()
            self.llm.queue(_response([_text("Sent.")]))
            await self._send(comm, "@kazi send it")
            paused, before = await self._pause(comm, room)
            card = self._card(before)
            runs_before = self.execute_tool.await_count
            await self._send(comm, reply(card) + extra)
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    pk=paused.pk, state="completed",
                ).exists(),
            ))
            await self.runner.drain(timeout=15)
            return (
                paused, before + await self._drain(comm),
                self.execute_tool.await_count - runs_before,
            )

        return self._run(scenario())

    # --- item 1: the id answers the matching pause ----------------------

    def test_yes_with_the_card_id_resumes_like_a_bare_yes(self):
        bare_paused, bare_frames, bare_runs = self._resumed_frames(
            lambda card: "@kazi yes",
        )
        id_paused, id_frames, id_runs = self._resumed_frames(
            lambda card: f"@kazi yes {card['approval_id']}",
        )

        self.assertEqual(bare_runs, 1)
        self.assertEqual(id_runs, 1)
        card = self._card(id_frames)
        resolved = [
            f for f in self._turn_frames(id_frames, turn_id=id_paused.pk)
            if f["type"] == "approval.resolved"
        ]
        self.assertEqual(len(resolved), 1)
        self.assertEqual(resolved[0]["approval_id"], card["approval_id"])
        self.assertEqual(resolved[0]["decision"], "approved")
        self.assertEqual(
            [_comparable(f) for f in self._turn_frames(
                id_frames, turn_id=id_paused.pk,
            )],
            [_comparable(f) for f in self._turn_frames(
                bare_frames, turn_id=bare_paused.pk,
            )],
        )

    def test_no_with_the_card_id_declines_like_a_bare_no(self):
        def scenario(reply):
            async def run():
                room = await sync_to_async(self._fresh_room)()
                comm, _ = await self._connect(hello=True, room=room)
                self._queue_pause()
                await self._send(comm, "@kazi send it")
                paused, before = await self._pause(comm, room)
                card = self._card(before)
                calls_before = len(self.llm.calls)
                await self._send(comm, reply(card))
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        pk=paused.pk, state="cancelled",
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)
                self.assertEqual(len(self.llm.calls), calls_before)
                self.assertEqual(self.execute_tool.await_count, 0)
                return paused, before + await self._drain(comm)

            return run()

        bare_paused, bare_frames = self._run(scenario(lambda card: "@kazi no"))
        id_paused, id_frames = self._run(
            scenario(lambda card: f"@kazi no {card['approval_id']}"),
        )
        self.assertEqual(
            [_comparable(f) for f in self._turn_frames(
                id_frames, turn_id=id_paused.pk,
            )],
            [_comparable(f) for f in self._turn_frames(
                bare_frames, turn_id=bare_paused.pk,
            )],
        )
        resolved = [
            f for f in self._turn_frames(id_frames, turn_id=id_paused.pk)
            if f["type"] == "approval.resolved"
        ]
        self.assertEqual(len(resolved), 1)
        self.assertEqual(resolved[0]["decision"], "declined")

    def test_a_wrong_id_changes_nothing(self):
        async def scenario():
            room = await sync_to_async(self._fresh_room)()
            comm, _ = await self._connect(hello=True, room=room)
            self._queue_pause()
            await self._send(comm, "@kazi send it")
            paused, before = await self._pause(comm, room)
            card = self._card(before)
            row = await sync_to_async(self._row)(paused)
            version = paused.version
            calls_before = len(self.llm.calls)
            wrong = "00000000" if card["approval_id"] != "00000000" else "11111111"
            await self._send(comm, f"@kazi yes {wrong}")
            reply_turn = await self._reply_turn(room, paused)
            return (
                paused, version, row, calls_before, reply_turn,
                await self._drain(comm),
            )

        paused, version, row, calls_before, reply_turn, frames = self._run(
            scenario(),
        )
        paused.refresh_from_db()
        self.assertEqual(paused.state, "paused")
        self.assertEqual(paused.version, version)
        row_now = self._row(paused)
        self.assertIsNotNone(row_now)
        self.assertEqual(row_now.pk, row.pk)
        self.assertEqual(row_now.status, "pending")
        self.assertEqual(row_now.metadata, row.metadata)
        self.assertEqual(len(self.llm.calls), calls_before)
        self.assertEqual(
            [
                f.get("text") for f in frames
                if str(f.get("turn_id")) == str(reply_turn.pk)
                and f.get("type") == "notice"
            ],
            [APPROVAL_ID_NO_LONGER_WAITING_NOTICE],
        )
        self.assertFalse(any(
            f.get("type") == "approval.requested" for f in frames
        ), frames)
        # Nothing for the waiting pause arrives after the wrong-id reply.
        self.assertEqual(
            self._turn_frames(frames, turn_id=paused.pk), [], frames,
        )

    def test_an_id_while_a_budget_pause_waits_changes_nothing(self):
        async def scenario():
            room = await sync_to_async(self._fresh_room)()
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
                paused, before = await self._pause(comm, room)
                version = paused.version
                calls_before = len(self.llm.calls)
                await self._send(comm, "@kazi yes 2926a107")
                reply_turn = await self._reply_turn(room, paused)
            return (
                paused, version, calls_before, reply_turn,
                await self._drain(comm),
            )

        paused, version, calls_before, reply_turn, frames = self._run(
            scenario(),
        )
        paused.refresh_from_db()
        self.assertEqual(paused.state, "paused")
        self.assertEqual(paused.version, version)
        self.assertEqual(paused.pause_kind, "budget")
        self.assertFalse(WorkflowApprovalRecord.objects.filter(
            turn=paused,
        ).exists())
        self.assertEqual(len(self.llm.calls), calls_before)
        self.assertEqual(
            [
                f.get("text") for f in frames
                if str(f.get("turn_id")) == str(reply_turn.pk)
                and f.get("type") == "notice"
            ],
            [APPROVAL_ID_NO_LONGER_WAITING_NOTICE],
        )

    def test_an_id_reply_with_no_pause_reaches_the_model(self):
        async def scenario():
            room = await sync_to_async(self._fresh_room)()
            comm, _ = await self._connect(hello=True, room=room)
            self.llm.queue(_response([_text("Yes, that is your account.")]))
            calls_before = len(self.llm.calls)
            runs_before = self.execute_tool.await_count
            await self._send(comm, "@kazi yes 52345678")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    room=room, state="completed",
                ).exists(),
            ))
            await self.runner.drain(timeout=15)
            frames = await self._drain(comm, done=lambda seen: bool(
                self._turn_frames(seen, types={"turn.completed"}),
            ))
            return (
                len(self.llm.calls) - calls_before,
                self.execute_tool.await_count - runs_before,
                frames,
                self.llm.calls[-1] if self.llm.calls else None,
            )

        calls, runs, frames, last_call = self._run(scenario())
        self.assertEqual(calls, 1)
        self.assertEqual(runs, 0)
        self.assertIn(
            APPROVAL_ID_NO_PAUSE_FACT, json.dumps(last_call["messages"]),
        )
        self.assertNotIn(
            "waiting for your approval", json.dumps(last_call["messages"]),
        )
        self.assertFalse(any(
            f.get("type") == "notice" for f in frames
        ), frames)
        self.assertEqual(
            "".join(
                f.get("text") or "" for f in frames
                if f.get("type") == "text.delta"
            ),
            "Yes, that is your account.",
        )

    def test_another_members_id_reply_does_not_approve(self):
        async def scenario():
            room = await sync_to_async(self._team_room)()
            owner, _ = await self._connect(
                user=self.user, hello=True, room=room,
            )
            other, _ = await self._connect(
                user=self.other, hello=True, room=room,
            )
            self._queue_pause()
            await self._send(owner, "@kazi send it")
            paused, before = await self._pause(owner, room)
            card = self._card(before)
            version = paused.version
            await self._drain(other)
            runs_before = self.execute_tool.await_count
            calls_before = len(self.llm.calls)
            self.llm.queue(_response([_text("Noted.")]))
            await self._send(
                other, f"@kazi yes {card['approval_id']}", user=self.other,
            )
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    room=room, state="completed",
                ).exists(),
            ))
            await self.runner.drain(timeout=15)
            owner_frames = await self._drain(owner)
            other_frames = await self._drain(other)
            return (
                paused, card, version, runs_before, calls_before,
                owner_frames, other_frames, self.llm.calls[-1],
            )

        (
            paused, card, version, runs_before, calls_before,
            owner_frames, other_frames, last_call,
        ) = self._run(scenario())
        paused.refresh_from_db()
        self.assertEqual(paused.state, "paused")
        self.assertEqual(paused.version, version)
        row = self._row(paused)
        self.assertIsNotNone(row)
        self.assertEqual(row.status, "pending")
        self.assertEqual(row.metadata["short_id"], card["approval_id"])
        self.assertEqual(self.execute_tool.await_count, runs_before)
        self.assertEqual(len(self.llm.calls), calls_before + 1)
        self.assertEqual(
            self._turn_frames(owner_frames, turn_id=paused.pk), [],
        )
        self.assertFalse(any(
            f.get("type") == "approval.resolved"
            and str(f.get("turn_id")) == str(paused.pk)
            for f in owner_frames + other_frames
        ))
        # The other member has no pause of their own: their reply is an
        # ordinary answer, never the owner's approval prompt.
        self.assertIn(
            APPROVAL_ID_NO_PAUSE_FACT, json.dumps(last_call["messages"]),
        )
        self.assertNotIn(
            "waiting for your approval", json.dumps(last_call["messages"]),
        )

    # --- item 1 guards: these forms stay a new request -------------------

    def _not_consent(self, form):
        async def scenario():
            room = await sync_to_async(self._fresh_room)()
            comm, _ = await self._connect(hello=True, room=room)
            self._queue_pause()
            self.llm.queue(_response([_text("Sure.")]))
            await self._send(comm, "@kazi send it")
            paused, before = await self._pause(comm, room)
            card = self._card(before)
            calls_before = len(self.llm.calls)
            await self._send(comm, f"@kazi {form(card)}")
            await self._reply_turn(room, paused)
            return paused, calls_before, before + await self._drain(comm)

        paused, calls_before, frames = self._run(scenario())
        paused.refresh_from_db()
        # Today's behaviour: a new request runs and the pause stays armed.
        self.assertEqual(len(self.llm.calls), calls_before + 1)
        self.assertEqual(paused.state, "paused")
        self.assertEqual(
            [
                f for f in self._turn_frames(frames, turn_id=paused.pk)
                if f["type"] == "turn.resumed"
            ],
            [],
        )

    def test_extra_words_are_not_consent(self):
        self._not_consent(
            lambda card: f"yes {card['approval_id']} but use /data",
        )

    def test_a_prefix_or_a_longer_id_is_not_a_match(self):
        for form in (
            lambda card: f"yes {card['approval_id'][:7]}",
            lambda card: f"yes {card['approval_id']}7",
        ):
            with self.subTest(form=form):
                self._not_consent(form)

    # --- item 2: an adopted placeholder has no frames of its own --------

    def test_an_adopted_yes_sends_no_frames_for_the_placeholder(self):
        async def scenario():
            room = await sync_to_async(self._fresh_room)()
            comm, _ = await self._connect(hello=True, room=room)
            self._queue_pause()
            self.llm.queue(_response([_text("Sent.")]))
            await self._send(comm, "@kazi send it")
            paused, before = await self._pause(comm, room)
            await self._send(comm, "@kazi yes")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    pk=paused.pk, state="completed",
                ).exists(),
            ))
            await self.runner.drain(timeout=15)
            placeholder = await sync_to_async(self._placeholder)(paused)
            return paused, placeholder, before + await self._drain(comm)

        paused, placeholder, frames = self._run(scenario())
        self.assertNotEqual(placeholder.pk, paused.pk)
        self.assertEqual(
            self._turn_frames(frames, turn_id=placeholder.pk), [],
        )
        self.assertEqual(
            len([
                f for f in self._turn_frames(frames, turn_id=paused.pk)
                if f["type"] == "turn.resumed"
            ]),
            1,
        )

    def test_v1_frames_of_an_adopted_yes_are_unchanged(self):
        self.llm.queue(
            _response(
                [
                    _text("Let me send that email now."),
                    _tool("v1", "send_email", dict(SEND_EMAIL)),
                ],
                stop_reason="tool_use",
            ),
            _response([_text("Sent.")]),
        )

        async def scenario():
            comm, _ = await self._connect(hello=False)
            await self._send(comm, "@kazi send it")
            paused, before = await self._pause(comm, self.room)
            await self._send(comm, "@kazi yes")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    pk=paused.pk, state="completed",
                ).exists(),
            ))
            await self.runner.drain(timeout=15)
            return paused, before + await self._drain(
                comm,
                done=lambda seen: any(
                    f.get("command") == "ai_message_saved"
                    and f.get("message", {}).get("content") == "Sent."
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
            return {
                "command": "ai_stream", "chunk": chunk, "is_final": is_final,
            }

        def saved(content):
            return normalise({
                "command": "ai_message_saved",
                "message": {
                    "id": 2, "member": "kazi", "content": content,
                    "timestamp": "x", "parent_id": None,
                },
            })

        expected = [
            echo("@kazi send it"),
            step("planning", "started", "Thinking\u2026"),
            step("thinking", "started", "Reasoning\u2026"),
            stream("Let me send that email now."),
            stream("\n\n" + _CONFIRM_PROMPT),
            step("validating", "completed", "Waiting for confirmation."),
            step("done", "completed", "Request complete."),
            stream("", is_final=True),
            saved(_CONFIRM_PROMPT),
            echo("@kazi yes"),
            step("executing", "completed", "send email: success"),
            step("thinking", "started", "Reasoning\u2026"),
            stream("Sent."),
            step("done", "completed", "Request complete."),
            stream("", is_final=True),
            saved("Sent."),
        ]
        paused, frames = self._run(scenario())
        self.assertFalse(any(f.get("v") == 2 for f in frames))
        self.assertEqual([normalise(f) for f in frames], expected)


class ContinuePauseAnnouncedPlaceholderTests(StreamV2TestCase):
    """The kept branch: an announced placeholder still gets its one terminal."""

    def test_an_announced_placeholder_gets_its_superseded_terminal(self):
        from orchestration.stream_seq import set_run_seq
        from orchestration.turns import continue_pause

        async def scenario():
            comm, _ = await self._connect(hello=True)
            paused = await sync_to_async(self._create_turn)(
                "paused", pause_kind="approval",
            )
            placeholder = await sync_to_async(self._create_turn)("running")
            await sync_to_async(set_run_seq)(placeholder.pk, 3)
            ref = await sync_to_async(continue_pause)(placeholder, paused)
            return paused, placeholder, ref, await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=placeholder.pk,
                    types={"turn.superseded"},
                )),
            )

        paused, placeholder, ref, frames = self._run(scenario())
        self.assertEqual(ref.id, str(paused.pk))
        self.assertEqual(ref.state, "running")
        terminal = self._turn_frames(
            frames, turn_id=placeholder.pk, types={"turn.superseded"},
        )
        self.assertEqual(len(terminal), 1, frames)
        self.assertEqual(terminal[0]["seq"], 4)
        self.assertEqual(terminal[0]["by_turn_id"], str(paused.pk))
        self.assertEqual(
            [f["type"] for f in self._turn_frames(
                frames, turn_id=placeholder.pk,
            )],
            ["turn.superseded"],
        )
