"""217a-2b-5d: answer an approval by its id; an adopted reply gets no frames.

#358 item 1: "yes <id>" / "no <id>" answers the waiting approval pause exactly
as the bare reply; a wrong id changes nothing. Item 2: the reply's placeholder
Turn, adopted by the paused turn, sends no v2 frames of its own.

Every test drives the real consumer, runner, sink and Turn/approval rows
through a ``WebsocketCommunicator``. Only the model and the executor are faked,
as the shared kit does.
"""
from __future__ import annotations

from asgiref.sync import sync_to_async
from django.test import override_settings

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
_VOLATILE_IDS = {
    "message_id", "request_message_id", "final_message_id", "by_turn_id",
    "superseded_by_id", "call_id", "part_id", "receipt_id",
}


def _comparable(frame):
    """Normalize one frame across two independent runs."""
    def walk(node):
        if isinstance(node, dict):
            return {
                key: ("<id>" if key in _VOLATILE_IDS and value is not None
                      else walk(value))
                for key, value in node.items()
            }
        if isinstance(node, list):
            return [walk(item) for item in node]
        return node

    return walk(normalise(frame))


class ApprovalIdReplyTests(StreamV2TestCase):
    maxDiff = None

    def _fresh_room(self):
        from chatbot.kazi_messages import get_kazi_member

        room = self.room.__class__.objects.create()
        room.participants.add(self.member, get_kazi_member())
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
