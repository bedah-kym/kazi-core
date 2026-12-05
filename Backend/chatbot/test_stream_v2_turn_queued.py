"""217a-2b-3: ``turn.queued``, and ``turn.started`` names the owner and persona.

Each test drives the real consumer through ``WebsocketCommunicator`` sockets in
a team room, with the real sink, runner and Turn rows. Only the model (and,
where a test says so, the channel layer or the persona lookup) is replaced
below the seam.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

from asgiref.sync import sync_to_async
from channels.layers import get_channel_layer

from chatbot.models import Message
from chatbot.stream_v2_testkit import (
    TERMINAL_TYPES,
    GatedLayer,
    _response,
    _text,
    cancel_while_sending,
)
from chatbot.test_stream_v2_message_created import MessageCreatedTestCase
from orchestration.models import Turn

V1_QUEUED = json.dumps({
    "command": "ai_stream",
    "chunk": "[Harness: queued (position 1).]\n\n",
    "is_final": False,
})


class TurnQueuedTestCase(MessageCreatedTestCase):
    async def _room_sockets(self, *, sender_v2, peers):
        team = await sync_to_async(self._team_room)()
        sender = await self._open(v2=sender_v2, room=team)
        opened = [
            await self._open(v2=v2, user=user, room=team) for user, v2 in peers
        ]
        return team, sender, opened

    def _hold_first_call(self):
        """Hold the first model call open; return (entered, release)."""
        entered = asyncio.Event()
        release = asyncio.Event()

        async def before(n):
            if n == 1:
                entered.set()
                await release.wait()

        self.llm.before_call = before
        self.llm.queue(_response([_text("first answer")]))
        self.llm.queue(_response([_text("second answer")]))
        return entered, release

    def _requests(self, team, user=None):
        member = self.member if user is None else self.other_member
        return list(
            Message.objects.filter(chatroom=team, member=member).order_by("id")
        )

    def _turn_for(self, message):
        return Turn.objects.get(pk=message.turn_id)

    @staticmethod
    def _ended(turn_ids):
        wanted = {str(t) for t in turn_ids}

        def done(seen):
            ended = {
                f.get("turn_id") for f in seen.frames
                if f.get("type") in TERMINAL_TYPES
            }
            return wanted <= ended

        return done

    async def _queue_behind_a_running_turn(self, *, peer_v2=True, owner_v1=False):
        """The owner's first turn runs (held); the owner's second one waits."""
        entered, release = self._hold_first_call()
        team, owner, (peer,) = await self._room_sockets(
            sender_v2=True, peers=[(self.other, peer_v2)],
        )
        v1 = None
        if owner_v1:
            v1 = await self._open(v2=False, room=team)
        await self._send(owner, "@kazi first")
        await asyncio.wait_for(entered.wait(), timeout=5)
        await self._send(owner, "@kazi second")
        await self._wait_for(lambda: len(self._requests(team)) == 2 and all(
            m.turn_id for m in self._requests(team)
        ))
        return team, owner, peer, v1, release


class TurnQueuedTests(TurnQueuedTestCase):
    def test_a_queued_turn_is_announced_once_to_every_v2_socket_with_its_owner(self):
        async def scenario():
            team, owner, peer, _v1, release = (
                await self._queue_behind_a_running_turn()
            )
            for comm in (owner, peer):
                await self._collect(
                    comm, lambda seen: bool(self._of(seen, "turn.queued")),
                )
            release.set()
            first, second = await sync_to_async(self._requests)(team)
            ids = [first.turn_id, second.turn_id]
            for comm in (owner, peer):
                await self._collect(comm, self._ended(ids))
            return team, owner, peer

        team, owner, peer = self._run(scenario())
        first, second = self._requests(team)
        expected = {
            "v": 2, "type": "turn.queued", "turn_id": str(second.turn_id),
            "position": 1, "depth": 1,
            "request_message_id": second.id, "user": self.user.username,
        }
        for comm in (owner, peer):
            self.assertEqual(
                self._of(comm._seen, "turn.queued"), [expected], comm._seen.frames,
            )

    def test_a_queued_turn_never_writes_into_another_turns_stream_on_v2(self):
        async def scenario():
            team, owner, peer, _v1, release = (
                await self._queue_behind_a_running_turn()
            )
            await self._collect(
                peer, lambda seen: bool(self._of(seen, "turn.queued")),
            )
            release.set()
            first, second = await sync_to_async(self._requests)(team)
            await self._collect(peer, self._ended([first.turn_id, second.turn_id]))
            return team, peer

        team, peer = self._run(scenario())
        first, second = self._requests(team)
        queued = self._of(peer._seen, "turn.queued")
        self.assertEqual(len(queued), 1, peer._seen.frames)
        self.assertEqual(queued[0]["turn_id"], str(second.turn_id))
        self.assertFalse(
            [t for t in peer._seen.texts if "Harness: queued" in t],
            peer._seen.texts,
        )
        running = self._turn_frames(peer._seen.frames, turn_id=first.turn_id)
        self.assertEqual(running[0]["type"], "turn.started")
        self.assertEqual(running[-1]["type"], "turn.completed")
        self._assert_contiguous(self, running)
        own = self._turn_frames(peer._seen.frames, turn_id=second.turn_id)
        self.assertEqual(own[0]["type"], "turn.started")
        self._assert_contiguous(self, own)
        order = [
            f.get("type") for f in peer._seen.frames
            if f.get("turn_id") == str(second.turn_id)
        ]
        self.assertEqual(order[0], "turn.queued", order)

    def test_depth_counts_the_owners_turns_ahead_with_none_running(self):
        """Two older waiting rows and none running: position 3, depth 2."""

        async def scenario():
            team, owner, (peer,) = await self._room_sockets(
                sender_v2=True, peers=[(self.other, True)],
            )
            for _ in range(2):
                await sync_to_async(self._create_turn)("queued", room=team)
            await self._send(owner, "@kazi third")
            await self._collect(
                peer, lambda seen: bool(self._of(seen, "turn.queued")),
            )
            return team, peer

        team, peer = self._run(scenario())
        (request,) = self._requests(team)
        queued = self._of(peer._seen, "turn.queued")
        self.assertEqual(
            [(f["position"], f["depth"], f["request_message_id"]) for f in queued],
            [(3, 2, request.id)], peer._seen.frames,
        )

    def test_a_v1_socket_still_gets_the_queued_chunk_byte_for_byte(self):
        async def scenario():
            team, owner, peer, v1, release = (
                await self._queue_behind_a_running_turn(owner_v1=True)
            )
            await self._collect(v1, lambda seen: V1_QUEUED in seen.texts)
            release.set()
            first, second = await sync_to_async(self._requests)(team)
            await self._collect(
                peer, self._ended([first.turn_id, second.turn_id]),
            )
            await self._flush(v1)
            return v1

        v1 = self._run(scenario())
        self.assertEqual(
            [t for t in v1._seen.texts if "Harness: queued" in t], [V1_QUEUED],
        )
        self.assertEqual(
            [f for f in v1._seen.frames if f.get("type") == "turn.queued"], [],
        )

    def test_the_queued_turn_id_cancels_the_waiting_turn(self):
        async def scenario():
            team, owner, peer, _v1, release = (
                await self._queue_behind_a_running_turn()
            )
            await self._collect(
                owner, lambda seen: bool(self._of(seen, "turn.queued")),
            )
            queued = self._of(owner._seen, "turn.queued")
            if not queued:
                release.set()
            self.assertEqual(len(queued), 1, owner._seen.frames)
            queued_id = queued[0]["turn_id"]
            await owner.send_json_to({"type": "turn.cancel", "turn_id": queued_id})
            await self._collect(owner, self._ended([queued_id]))
            release.set()
            first, _second = await sync_to_async(self._requests)(team)
            await self._collect(owner, self._ended([first.turn_id]))
            return team, owner, queued_id

        team, owner, queued_id = self._run(scenario())
        first, second = self._requests(team)
        self.assertEqual(queued_id, str(second.turn_id))
        self.assertEqual(self._turn_for(second).state, "cancelled")
        ending = self._turn_frames(owner._seen.frames, turn_id=second.turn_id)
        self.assertEqual(
            [(f["type"], f["seq"]) for f in ending], [("turn.cancelled", 0)],
        )
        self.assertEqual(self._turn_for(first).state, "completed")

    def test_a_turn_that_starts_before_its_queued_frame_lands_keeps_one_turn_id(self):
        """A running drainer may claim the row before the consumer's send lands."""
        # The held send must outlive both turns, never be dropped by the bound.
        bound = patch("chatbot.stream_protocol.TRANSPORT_SEND_SECONDS", 60.0)
        bound.start()
        self.addCleanup(bound.stop)

        async def scenario():
            entered, release = self._hold_first_call()
            team, owner, (peer,) = await self._room_sockets(
                sender_v2=True, peers=[(self.other, True)],
            )
            await self._send(owner, "@kazi first")
            await asyncio.wait_for(entered.wait(), timeout=5)
            layer = get_channel_layer()
            gated = GatedLayer(
                SimpleNamespace(group_send=layer.group_send),
            ).gate(contains_type="turn.queued")
            with patch.object(layer, "group_send", gated.group_send):
                await self._send(owner, "@kazi second")
                try:
                    await asyncio.wait_for(gated.started.wait(), timeout=5)
                except asyncio.TimeoutError:
                    release.set()
                    self.fail("no group send carried a turn.queued frame")
                release.set()
                first, second = await sync_to_async(self._requests)(team)
                await self._collect(
                    peer, self._ended([first.turn_id, second.turn_id]),
                )
                gated.release.set()
                await self._collect(
                    peer, lambda seen: bool(self._of(seen, "turn.queued")),
                )
            return team, peer

        team, peer = self._run(scenario())
        _first, second = self._requests(team)
        order = [
            f.get("type") for f in peer._seen.frames
            if f.get("turn_id") == str(second.turn_id)
        ]
        self.assertEqual(order[0], "turn.started", order)
        self.assertEqual(order[-1], "turn.queued", order)
        self.assertEqual(order.count("turn.queued"), 1, order)

    def test_a_shutdown_cancel_while_sending_the_queued_frame_leaves_the_row_queued(self):
        async def scenario():
            entered, release = self._hold_first_call()
            team, owner, (peer,) = await self._room_sockets(
                sender_v2=True, peers=[(self.other, True)],
            )
            await self._send(owner, "@kazi first")
            await asyncio.wait_for(entered.wait(), timeout=5)
            layer = get_channel_layer()
            gated = GatedLayer(
                SimpleNamespace(group_send=layer.group_send),
            ).gate(contains_type="turn.queued")
            with patch.object(layer, "group_send", gated.group_send):
                await self._send(owner, "@kazi second")
                await cancel_while_sending(
                    owner.future, gated.started, release=gated.release,
                )
            self.assertTrue(owner.future.cancelled())
            first, second = await sync_to_async(self._requests)(team)
            state = await sync_to_async(lambda: self._turn_for(second).state)()
            await self._flush(peer)
            release.set()
            await self._collect(
                peer, self._ended([first.turn_id, second.turn_id]),
            )
            return team, peer, state

        team, peer, state_after_cancel = self._run(scenario())
        _first, second = self._requests(team)
        self.assertEqual(state_after_cancel, "queued")
        self.assertEqual(self._of(peer._seen, "turn.queued"), [], peer._seen.frames)
        self.assertEqual(self._turn_for(second).state, "completed")


class TurnStartedOwnerTests(TurnQueuedTestCase):
    def _started(self, seen, turn_id):
        started = [
            f for f in self._turn_frames(seen.frames, turn_id=turn_id)
            if f["type"] == "turn.started"
        ]
        self.assertEqual(len(started), 1, seen.frames)
        self.assertIn("user", started[0])
        self.assertIn("persona", started[0])
        return started[0]

    async def _one_turn(self):
        team, owner, (peer,) = await self._room_sockets(
            sender_v2=True, peers=[(self.other, True)],
        )
        await self._send(owner, "@kazi hello")
        await self._wait_for(lambda: Turn.objects.exists())
        turn_id = await sync_to_async(lambda: Turn.objects.get().pk)()
        for comm in (owner, peer):
            await self._collect(comm, self._ended([turn_id]))
        return team, owner, peer, turn_id

    def _persona(self, team, user):
        from workflows.models import Persona

        return Persona.objects.create(
            name="Ops", user=user, room=team, status="active",
        )

    def test_turn_started_names_the_owner_and_a_null_persona(self):
        team, owner, peer, turn_id = self._run(self._one_turn())
        for comm in (owner, peer):
            started = self._started(comm._seen, turn_id)
            self.assertEqual(started["user"], self.user.username)
            self.assertIsNone(started["persona"])
            self.assertEqual(started["seq"], 0)

    def test_a_turn_that_starts_at_once_gets_no_turn_queued(self):
        team, owner, peer, turn_id = self._run(self._one_turn())
        for comm in (owner, peer):
            self.assertEqual(
                self._of(comm._seen, "turn.queued"), [], comm._seen.frames,
            )
            self.assertTrue(self._turn_frames(comm._seen.frames, turn_id=turn_id))

    def test_turn_started_names_the_owners_active_persona(self):
        async def scenario():
            team, owner, (peer,) = await self._room_sockets(
                sender_v2=True, peers=[(self.other, True)],
            )
            await sync_to_async(self._persona)(team, self.user)
            await self._send(owner, "@kazi hello")
            await self._wait_for(lambda: Turn.objects.exists())
            turn_id = await sync_to_async(lambda: Turn.objects.get().pk)()
            await self._collect(peer, self._ended([turn_id]))
            return peer, turn_id

        peer, turn_id = self._run(scenario())
        started = self._started(peer._seen, turn_id)
        self.assertEqual(started["user"], self.user.username)
        self.assertEqual(started["persona"], {"name": "Ops"})

    def test_another_members_turn_names_that_member_and_not_the_rooms_persona_owner(self):
        async def scenario():
            team, owner, (peer,) = await self._room_sockets(
                sender_v2=True, peers=[(self.other, True)],
            )
            await sync_to_async(self._persona)(team, self.user)
            await self._send(peer, "@kazi hello", user=self.other)
            await self._wait_for(lambda: Turn.objects.exists())
            turn_id = await sync_to_async(lambda: Turn.objects.get().pk)()
            await self._collect(owner, self._ended([turn_id]))
            return owner, turn_id

        owner, turn_id = self._run(scenario())
        started = self._started(owner._seen, turn_id)
        self.assertEqual(started["user"], self.other.username)
        self.assertIsNone(started["persona"])

    def test_an_inactive_persona_is_never_named(self):
        async def scenario():
            team, owner, (peer,) = await self._room_sockets(
                sender_v2=True, peers=[(self.other, True)],
            )
            persona = await sync_to_async(self._persona)(team, self.user)
            persona.status = "draft"
            await sync_to_async(persona.save)()
            await self._send(owner, "@kazi hello")
            await self._wait_for(lambda: Turn.objects.exists())
            turn_id = await sync_to_async(lambda: Turn.objects.get().pk)()
            await self._collect(peer, self._ended([turn_id]))
            return peer, turn_id

        peer, turn_id = self._run(scenario())
        started = self._started(peer._seen, turn_id)
        self.assertEqual(started["user"], self.user.username)
        self.assertIsNone(started["persona"])

    def test_turn_started_model_is_empty_when_no_model_is_chosen_before_it(self):
        team, owner, peer, turn_id = self._run(self._one_turn())
        started = [
            f for f in self._turn_frames(peer._seen.frames, turn_id=turn_id)
            if f["type"] == "turn.started"
        ]
        self.assertEqual([f["model"] for f in started], [""])
