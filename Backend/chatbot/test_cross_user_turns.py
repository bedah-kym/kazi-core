"""Two members of one team room: one member's turn never waits for another's.

The queue is keyed on (room, user). A live two-member check on the lite
profile looked as if the second member's turn waited for the first; this pins
that the code does not serialise them, with the model held open below the seam.
"""
from __future__ import annotations

import asyncio

from asgiref.sync import sync_to_async

from chatbot.stream_v2_testkit import _response, _text
from chatbot.test_stream_v2_message_created import MessageCreatedTestCase
from orchestration.models import Turn


class CrossUserTurnTests(MessageCreatedTestCase):
    def test_a_second_members_turn_runs_while_the_first_members_turn_is_held(self):
        a_entered = asyncio.Event()
        b_entered = asyncio.Event()
        release = asyncio.Event()
        b_release = asyncio.Event()

        async def before(n):
            if n == 1:
                a_entered.set()
                await release.wait()
            else:
                b_entered.set()
                await b_release.wait()

        self.llm.before_call = before
        self.llm.queue(_response([_text("for a")]), _response([_text("for b")]))

        async def scenario():
            team = await sync_to_async(self._team_room)()
            a = await self._open(room=team)
            b = await self._open(user=self.other, room=team)
            await self._send(a, "@kazi question from a")
            await asyncio.wait_for(a_entered.wait(), timeout=5)
            await self._send(b, "@kazi question from b", user=self.other)
            try:
                await asyncio.wait_for(b_entered.wait(), timeout=5)
                overlapped = True
            except asyncio.TimeoutError:
                overlapped = False
            states = await sync_to_async(lambda: sorted(
                (t.user.username, t.state)
                for t in Turn.objects.select_related("user")
            ))()
            b_release.set()
            release.set()
            await self._collect(a, lambda seen: sum(
                f.get("type") == "turn.completed" for f in seen.frames) >= 2)
            return overlapped, states

        overlapped, states = self._run(scenario())
        self.assertTrue(overlapped, states)
        self.assertEqual(
            states, [("v2-other", "running"), ("v2-owner", "running")],
        )
        self.assertEqual(
            sorted(Turn.objects.values_list("state", flat=True)),
            ["completed", "completed"],
        )
