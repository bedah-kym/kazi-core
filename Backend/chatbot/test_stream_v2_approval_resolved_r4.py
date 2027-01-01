"""217a-2b-5b round 4: the approved card survives a post-swap shutdown.

The race is real: the pause swap commits in a worker thread, then the runner
task is cancelled by shutdown. The recovery terminal must carry the resolved.
"""
from __future__ import annotations

import asyncio
import threading
from unittest.mock import AsyncMock, patch

from asgiref.sync import sync_to_async
from django.db import connection
from django.db.backends.utils import CursorWrapper

from chatbot.stream_v2_testkit import (
    TERMINAL_TYPES,
    StreamV2TestCase,
    _response,
    _tool,
)
from orchestration import turns as turns_mod
from orchestration.models import Turn
from orchestration.turns import PauseContinuationStopped

SEND_EMAIL = {"to": "a@b.c", "body": "hi"}


class ShutdownResolvedTests(StreamV2TestCase):
    def _team_room(self):
        from chatbot.kazi_messages import get_kazi_member

        room = self.room.__class__.objects.create()
        room.participants.add(
            self.member, self.other_member, get_kazi_member(),
        )
        return room

    def _queue_pause(self):
        self.llm.queue(_response(
            [_tool("sw", "send_email", dict(SEND_EMAIL))],
            stop_reason="tool_use",
        ))

    async def _pause(self, owner, other, room):
        await self._send(owner, "@kazi send it", user=self.user)
        self.assertTrue(await self._wait_for(
            lambda: Turn.objects.filter(room=room, state="paused").exists(),
        ))
        await self.runner.drain(timeout=15)
        paused = await sync_to_async(
            lambda: Turn.objects.get(room=room, state="paused"),
        )()
        before = await self._drain(owner)
        card = next(
            f for f in before if f.get("type") == "approval.requested"
        )
        await self._drain(other)
        return paused, card

    async def _shutdown_after_entered(self, owner, entered, release):
        loop = asyncio.get_running_loop()
        await self._send(owner, "@kazi yes", user=self.user)
        self.assertTrue(
            await loop.run_in_executor(None, entered.wait, 5),
            "the pause swap never ran",
        )
        shutdown = asyncio.create_task(
            self.runner.shutdown(grace_seconds=1),
        )
        deadline = loop.time() + 3
        while loop.time() < deadline:
            if any(task.cancelling() for task in self.runner._tasks):
                break
            await asyncio.sleep(0.02)
        release.set()
        await asyncio.wait_for(shutdown, timeout=8)

    def _assert_resolved_before_failed(self, frames, paused, card):
        resolved = [
            f for f in frames
            if f.get("type") == "approval.resolved"
            and str(f.get("turn_id")) == str(paused.pk)
        ]
        self.assertEqual(len(resolved), 1, frames)
        self.assertEqual(resolved[0]["decision"], "approved")
        self.assertEqual(resolved[0]["by"], self.user.username)
        self.assertEqual(resolved[0]["approval_id"], card["approval_id"])
        failed = self._turn_frames(
            frames, turn_id=paused.pk, types={"turn.failed"},
        )
        self.assertEqual(len(failed), 1, frames)
        self.assertEqual(resolved[0]["seq"] + 1, failed[0]["seq"])
        self.assertEqual(
            frames[frames.index(resolved[0]) + 1]["type"], "turn.failed",
        )

    def test_a_shutdown_after_the_swap_commits_resolves_the_card(self):
        real_continue = turns_mod.continue_pause
        entered = threading.Event()
        release = threading.Event()

        def blocking_swap(placeholder, paused, *, message_id=None):
            ref = real_continue(
                placeholder, paused, message_id=message_id,
            )
            entered.set()
            release.wait(10)
            return ref

        self._queue_pause()

        async def scenario():
            room = await sync_to_async(self._team_room)()
            owner, _ = await self._connect(user=self.user, hello=True, room=room)
            other, _ = await self._connect(
                user=self.other, hello=True, room=room,
            )
            paused, card = await self._pause(owner, other, room)
            try:
                with patch(
                    "chatbot.turn_runner.continue_pause_turn",
                    side_effect=blocking_swap,
                ):
                    await self._shutdown_after_entered(
                        owner, entered, release,
                    )
            finally:
                release.set()
            owner_frames = await self._drain(
                owner,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=paused.pk, types={"turn.failed"},
                )),
            )
            other_frames = await self._drain(
                other,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=paused.pk, types={"turn.failed"},
                )),
            )
            later = await self._drain(owner)
            return paused, card, owner_frames, other_frames, later

        paused, card, owner_frames, other_frames, later = self._run(scenario())
        paused.refresh_from_db()
        self.assertEqual(paused.state, "failed")
        self._assert_resolved_before_failed(owner_frames, paused, card)
        self._assert_resolved_before_failed(other_frames, paused, card)
        self.assertEqual(
            self._turn_frames(later, turn_id=paused.pk, types={
                "approval.resolved", "turn.failed", "turn.cancelled",
            }),
            [],
        )

    def test_a_shutdown_later_in_the_resumed_turn_resolves_the_card_once(self):
        """turn.resumed already carried the resolved; shutdown adds none.

        CodeRabbit pass 2 (comment 4843256581): the runner kept the approval
        for recovery after the normal resume sent it, so a shutdown that
        cancels the runner after the loop returned (here, while the reply is
        being saved) resolved the same card a second time before its terminal.
        A cancel inside the loop is ended by the loop itself, so the seam is
        the runner's own save, after handle_message returned.
        """
        self._queue_pause()
        entered = threading.Event()
        release = threading.Event()

        def blocking_save(room, result, *, user_id):
            entered.set()
            release.wait(10)
            return None

        async def scenario():
            loop = asyncio.get_running_loop()
            room = await sync_to_async(self._team_room)()
            owner, _ = await self._connect(user=self.user, hello=True, room=room)
            other, _ = await self._connect(
                user=self.other, hello=True, room=room,
            )
            paused, card = await self._pause(owner, other, room)
            try:
                with patch(
                    "chatbot.turn_runner.save_turn_reply",
                    side_effect=blocking_save,
                ):
                    await self._send(owner, "@kazi yes", user=self.user)
                    self.assertTrue(
                        await loop.run_in_executor(None, entered.wait, 10),
                        "the resumed turn never reached its reply save",
                    )
                    self.assertEqual(self.execute_tool.await_count, 1)
                    await asyncio.wait_for(
                        self.runner.shutdown(grace_seconds=1), timeout=8,
                    )
            finally:
                release.set()
            done = lambda seen: bool(self._turn_frames(  # noqa: E731
                seen, turn_id=paused.pk, types=TERMINAL_TYPES,
            ))
            owner_frames = await self._drain(owner, done=done)
            other_frames = await self._drain(other, done=done)
            return paused, card, owner_frames, other_frames

        paused, card, owner_frames, other_frames = self._run(scenario())
        paused.refresh_from_db()
        self.assertEqual(paused.state, "failed")
        for frames in (owner_frames, other_frames):
            turn = self._turn_frames(frames, turn_id=paused.pk)
            resolved = [f for f in turn if f["type"] == "approval.resolved"]
            self.assertEqual(len(resolved), 1, turn)
            self.assertEqual(resolved[0]["approval_id"], card["approval_id"])
            self.assertEqual(resolved[0]["decision"], "approved")
            resumed = [f for f in turn if f["type"] == "turn.resumed"]
            self.assertEqual(len(resumed), 1, turn)
            self.assertEqual(resolved[0]["seq"] + 1, resumed[0]["seq"])
            self.assertIn(turn[-1]["type"], TERMINAL_TYPES, turn)
            self.assertEqual(
                [f for f in turn if f["type"] in TERMINAL_TYPES], [turn[-1]],
            )

    def test_a_cancel_before_the_swap_commits_keeps_the_pause_waiting(self):
        entered = threading.Event()
        release = threading.Event()

        def blocked_then_stopped(placeholder, paused, *, message_id=None):
            entered.set()
            release.wait(10)
            raise PauseContinuationStopped("paused")

        self._queue_pause()

        async def scenario():
            room = await sync_to_async(self._team_room)()
            owner, _ = await self._connect(user=self.user, hello=True, room=room)
            other, _ = await self._connect(
                user=self.other, hello=True, room=room,
            )
            paused, _card = await self._pause(owner, other, room)
            try:
                with patch(
                    "chatbot.turn_runner.continue_pause_turn",
                    side_effect=blocked_then_stopped,
                ):
                    await self._shutdown_after_entered(
                        owner, entered, release,
                    )
            finally:
                release.set()
            frames = await self._drain(
                owner,
                done=lambda seen: bool(self._turn_frames(
                    seen, types={"turn.failed"},
                )),
            )
            return paused, frames

        paused, frames = self._run(scenario())
        paused.refresh_from_db()
        self.assertEqual(paused.state, "paused")
        self.assertFalse(any(
            f.get("type") == "approval.resolved"
            and str(f.get("turn_id")) == str(paused.pk)
            for f in frames
        ), frames)


class TurnCancelFallbackTests(StreamV2TestCase):
    """turn.cancel keeps the resolved when the state loader loses the deadline."""

    def _queue_pause(self):
        self.llm.queue(_response(
            [_tool("tc", "send_email", dict(SEND_EMAIL))],
            stop_reason="tool_use",
        ))

    async def _pause(self, comm):
        self.assertTrue(await self._wait_for(
            lambda: Turn.objects.filter(state="paused").exists(),
        ))
        await self.runner.drain(timeout=15)
        paused = await sync_to_async(
            lambda: Turn.objects.get(state="paused"),
        )()
        before = await self._drain(comm)
        card = next(
            f for f in before if f.get("type") == "approval.requested"
        )
        return paused, card

    def test_a_deadline_race_still_sends_the_resolved(self):
        self._queue_pause()

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi send it")
            paused, card = await self._pause(comm)
            self.assertEqual(paused.pause_kind, "approval")
            with patch(
                "orchestration.agent_loop.load_pending_state",
                new=AsyncMock(return_value=None),
            ):
                await comm.send_json_to({
                    "type": "turn.cancel", "turn_id": str(paused.pk),
                })
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        pk=paused.pk, state="cancelled",
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(self._turn_frames(
                        seen, turn_id=paused.pk,
                        types={"turn.cancelled"},
                    )),
                )
            return paused, card, frames

        paused, card, frames = self._run(scenario())
        resolved = [
            f for f in frames
            if f.get("type") == "approval.resolved"
            and str(f.get("turn_id")) == str(paused.pk)
        ]
        self.assertEqual(len(resolved), 1, frames)
        self.assertEqual(resolved[0]["decision"], "cancelled")
        self.assertEqual(resolved[0]["by"], self.user.username)
        self.assertEqual(resolved[0]["approval_id"], card["approval_id"])
        cancelled = self._turn_frames(
            frames, turn_id=paused.pk, types={"turn.cancelled"},
        )
        self.assertEqual(len(cancelled), 1)
        self.assertEqual(resolved[0]["seq"] + 1, cancelled[0]["seq"])

    def test_a_normal_turn_cancel_query_count(self):
        self._queue_pause()

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi send it")
            paused, _card = await self._pause(comm)
            counts = {"queries": 0}
            real_execute = CursorWrapper.execute

            def counting_execute(cursor, sql, params=None):
                counts["queries"] += 1
                return real_execute(cursor, sql, params)

            with patch.object(
                CursorWrapper, "execute", new=counting_execute,
            ):
                await comm.send_json_to({
                    "type": "turn.cancel", "turn_id": str(paused.pk),
                })
                # Wait on the socket only: a DB poll would count its own query.
                await self._drain(
                    comm,
                    done=lambda seen: bool(self._turn_frames(
                        seen, turn_id=paused.pk,
                        types={"turn.cancelled"},
                    )),
                )
            return counts["queries"]

        # 19 and 16 on 0503dc6; the fallback is race-only. The person's "no" now also ends what Kazi learned
        # about this action: the user, the profile under a lock, its save, and on SQLite the BEGIN (#637).
        expected = 23 if connection.vendor == "sqlite" else 19
        with patch(
            "chatbot.consumers.ChatConsumer._presence_loop",
            new=AsyncMock(return_value=None),
        ):
            self.assertEqual(self._run(scenario()), expected)
