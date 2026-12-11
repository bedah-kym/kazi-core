"""217a-3-0: an open socket loses the room when its member does.

Every test drives the real consumer through ``WebsocketCommunicator`` sockets
against the real routing. Membership state, the signal and the channel layer
are real; only a failing layer or a raising check is patched below the seam.
"""
from __future__ import annotations

import asyncio
import json
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

from asgiref.sync import sync_to_async
from channels.layers import get_channel_layer
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.db import transaction
from django.test import override_settings

import chatbot.routing
from chatbot import presence
from chatbot.models import Chatroom
from chatbot.stream_v2_testkit import StreamV2TestCase, _ForceUser

MARKER = "membership-marker"
MEMBERSHIP_EVENTS = {"membership_revoked", "membership_recheck"}


class _Seen:
    def __init__(self):
        self.texts = []
        self.frames = []

    def add(self, text):
        self.texts.append(text)
        self.frames.append(json.loads(text))


@override_settings(PRESENCE_BEAT_SECONDS=1)
class RoomMembershipTests(StreamV2TestCase):
    maxDiff = None

    async def _open(self, *, v2, user=None, room=None):
        user = user or self.user
        room = room or self.room
        app = _ForceUser(
            URLRouter(chatbot.routing.websocket_urlpatterns), user,
        )
        comm = WebsocketCommunicator(
            app, f"/ws/chat/{room.id}/",
            subprotocols=["kazi.v2"] if v2 else None,
        )
        connected, _ = await comm.connect()
        self.assertTrue(connected)
        self.communicators.append(comm)
        comm._room_id = room.id
        comm._seen = _Seen()
        await self._collect(
            comm, lambda seen: any(
                (f.get("type") or f.get("command")) == "presence_snapshot"
                for f in seen.frames
            ),
        )
        return comm

    async def _collect(self, comm, done, *, timeout=6.0, settle=0.1):
        seen = comm._seen
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        satisfied = False
        while loop.time() < deadline:
            while not comm.output_queue.empty():
                output = await comm.receive_output(timeout=1)
                if output.get("type") == "websocket.send" and output.get("text"):
                    seen.add(output["text"])
            if satisfied:
                return seen
            if done(seen):
                satisfied = True
                await asyncio.sleep(settle)
                continue
            await asyncio.sleep(0.02)
        return seen

    async def _wait_for_close(self, comm, *, timeout=6.0):
        """Read outputs until the socket closes; return its close code."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            while not comm.output_queue.empty():
                output = await comm.receive_output(timeout=1)
                if output.get("type") == "websocket.close":
                    return output.get("code")
                if output.get("type") == "websocket.send" and output.get("text"):
                    comm._seen.add(output["text"])
            await asyncio.sleep(0.02)
        return None

    async def _room_frame(self, room, comm, *, v2_group=False):
        layer = get_channel_layer()
        if v2_group:
            await layer.group_send(f"chat_{room.id}_v2", {
                "type": "stream_v2",
                "frames": [{"v": 2, "type": "typing", "from": MARKER}],
            })
            return await self._collect(
                comm, lambda seen: any(
                    f.get("from") == MARKER for f in seen.frames
                ),
            )
        await layer.group_send(f"chat_{room.id}", {
            "type": "typing_message", "from": MARKER,
        })
        return await self._collect(
            comm, lambda seen: any(f.get("from") == MARKER for f in seen.frames),
        )

    def _remove(self, room, member):
        room.participants.remove(member)

    def _remove_and_rollback(self, room, member):
        with transaction.atomic():
            room.participants.remove(member)
            raise RuntimeError("roll back")

    def _clear_then_readd(self, room, member):
        with transaction.atomic():
            room.participants.clear()
            room.participants.add(member)

    def _team_room(self):
        from chatbot.kazi_messages import get_kazi_member

        team = Chatroom.objects.create()
        team.participants.add(self.member, self.other_member, get_kazi_member())
        return team

    def _two_team_rooms(self):
        return [self._team_room(), self._team_room()]

    def _set_active(self, active):
        self.user.refresh_from_db(fields=["is_active"])
        self.user.is_active = active
        self.user.save(update_fields=["is_active"])

    def _deactivate_and_rollback(self):
        with transaction.atomic():
            user = type(self.user).objects.get(pk=self.user.pk)
            user.is_active = False
            user.save(update_fields=["is_active"])
            raise RuntimeError("roll back")

    def _rename_user(self):
        self.user.refresh_from_db(fields=["username"])
        self.user.username = f"{self.user.username}-kept"
        self.user.save(update_fields=["username"])

    # --- deliverable 2: the kick on post_remove -------------------------

    @override_settings(PRESENCE_BEAT_SECONDS=3600)
    def test_a_removed_member_is_kicked_at_once_and_others_keep_frames(self):
        for v2 in (False, True):
            with self.subTest(v2=v2):
                async def scenario():
                    team = await sync_to_async(self._team_room)()
                    removed = await self._open(v2=v2, user=self.user, room=team)
                    stays = await self._open(v2=v2, user=self.other, room=team)
                    layer = get_channel_layer()
                    group = f"chat_{team.id}"
                    before = set(layer.groups.get(group, set()))
                    await sync_to_async(self._remove)(team, self.member)
                    code = await self._wait_for_close(removed)
                    seen = await self._room_frame(team, stays)
                    after = set(layer.groups.get(group, set()))
                    return code, seen, before, after

                code, stays_seen, before, after = self._run(scenario())
                self.assertEqual(code, 4003)
                self.assertTrue(
                    any(f.get("from") == MARKER for f in stays_seen.frames),
                    stays_seen.frames,
                )
                # Exactly the kicked socket left the room group, so a later
                # room frame cannot reach it while the other member still can.
                self.assertEqual(len(before), 2)
                self.assertEqual(len(after), 1)
                self.assertTrue(after.issubset(before))

    @override_settings(PRESENCE_BEAT_SECONDS=3600)
    def test_a_removal_inside_a_rolled_back_transaction_closes_nothing(self):
        for v2 in (False, True):
            with self.subTest(v2=v2):
                async def scenario():
                    team = await sync_to_async(self._team_room)()
                    comm = await self._open(v2=v2, user=self.user, room=team)
                    layer = get_channel_layer()
                    real_send = layer.group_send
                    events = []

                    async def record(group, message):
                        if message.get("type") in MEMBERSHIP_EVENTS:
                            events.append((group, message))
                        return await real_send(group, message)

                    with patch.object(layer, "group_send", record):
                        try:
                            await sync_to_async(self._remove_and_rollback)(
                                team, self.member,
                            )
                        except RuntimeError:
                            pass
                    seen = await self._room_frame(team, comm)
                    # A committed removal is the positive control: it must close.
                    await sync_to_async(self._remove)(team, self.member)
                    code = await self._wait_for_close(comm)
                    return events, seen, code

                events, seen, code = self._run(scenario())
                self.assertEqual(events, [])
                self.assertEqual(code, 4003)
                self.assertTrue(
                    any(f.get("from") == MARKER for f in seen.frames),
                    seen.frames,
                )

    # --- G19: a deactivated user loses every socket ---------------------

    @override_settings(PRESENCE_BEAT_SECONDS=3600)
    def test_deactivating_a_user_closes_their_sockets_in_every_room(self):
        for v2 in (False, True):
            with self.subTest(v2=v2):
                async def scenario():
                    await sync_to_async(self._set_active)(True)
                    rooms = await sync_to_async(self._two_team_rooms)()
                    mine = [
                        await self._open(v2=v2, user=self.user, room=room)
                        for room in rooms
                    ]
                    peers = [
                        await self._open(v2=v2, user=self.other, room=room)
                        for room in rooms
                    ]
                    await sync_to_async(self._set_active)(False)
                    codes = [await self._wait_for_close(comm) for comm in mine]
                    seen = [
                        await self._room_frame(room, peer)
                        for room, peer in zip(rooms, peers)
                    ]
                    return codes, seen

                codes, seen = self._run(scenario())
                self.assertEqual(codes, [4003, 4003])
                for frames in seen:
                    self.assertTrue(
                        any(f.get("from") == MARKER for f in frames.frames),
                        frames.frames,
                    )

    @override_settings(PRESENCE_BEAT_SECONDS=3600)
    def test_a_deactivation_rolled_back_closes_nothing(self):
        async def scenario():
            await sync_to_async(self._set_active)(True)
            team = await sync_to_async(self._team_room)()
            comm = await self._open(v2=True, user=self.user, room=team)
            try:
                await sync_to_async(self._deactivate_and_rollback)()
            except RuntimeError:
                pass
            seen = await self._room_frame(team, comm)
            # The positive control: a committed deactivation must close.
            await sync_to_async(self._set_active)(False)
            code = await self._wait_for_close(comm)
            return seen, code

        seen, code = self._run(scenario())
        self.assertTrue(
            any(f.get("from") == MARKER for f in seen.frames), seen.frames,
        )
        self.assertEqual(code, 4003)

    @override_settings(PRESENCE_BEAT_SECONDS=3600)
    def test_saving_an_active_user_closes_nothing(self):
        async def scenario():
            await sync_to_async(self._set_active)(True)
            team = await sync_to_async(self._team_room)()
            comm = await self._open(v2=True, user=self.user, room=team)
            layer = get_channel_layer()
            group = f"chat_{team.id}"
            before = set(layer.groups.get(group, set()))
            await sync_to_async(self._rename_user)()
            seen = await self._room_frame(team, comm)
            after = set(layer.groups.get(group, set()))
            # Positive control: a committed deactivation must close.
            await sync_to_async(self._set_active)(False)
            code = await self._wait_for_close(comm)
            return before, after, seen, code

        before, after, seen, code = self._run(scenario())
        self.assertEqual(after, before)
        self.assertTrue(
            any(f.get("from") == MARKER for f in seen.frames), seen.frames,
        )
        self.assertEqual(code, 4003)

    def test_an_inactive_user_whose_kick_was_lost_is_closed_by_the_next_beat(self):
        for v2 in (False, True):
            with self.subTest(v2=v2):
                async def scenario():
                    await sync_to_async(self._set_active)(True)
                    team = await sync_to_async(self._team_room)()
                    comm = await self._open(v2=v2, user=self.user, room=team)
                    with patch(
                        "chatbot.signals._send_event",
                        create=True, side_effect=RuntimeError("send down"),
                    ):
                        await sync_to_async(self._set_active)(False)
                    return await self._wait_for_close(comm, timeout=8)

                self.assertEqual(self._run(scenario()), 4003)

    def test_a_raising_active_cache_read_closes_the_socket(self):
        async def scenario():
            await sync_to_async(self._set_active)(True)
            team = await sync_to_async(self._team_room)()
            comm = await self._open(v2=True, user=self.user, room=team)
            with patch(
                "chatbot.access_cache.read_active",
                side_effect=RuntimeError("cache down"),
            ):
                return await self._wait_for_close(comm, timeout=8)

        self.assertEqual(self._run(scenario()), 4003)

    def test_a_raising_active_cache_write_closes_the_socket(self):
        from django.core.cache import cache

        async def scenario():
            await sync_to_async(self._set_active)(True)
            team = await sync_to_async(self._team_room)()
            comm = await self._open(v2=True, user=self.user, room=team)
            from chatbot.access_cache import active_key

            cache.delete(active_key(self.user.id))
            with patch(
                "chatbot.access_cache.remember_active", create=True,
                side_effect=RuntimeError("cache write down"),
            ), patch(
                "chatbot.access_cache.remember_active_if_absent", create=True,
                side_effect=RuntimeError("cache write down"),
            ):
                return await self._wait_for_close(comm, timeout=8)

        self.assertEqual(self._run(scenario()), 4003)

    def test_a_raising_cache_read_on_a_recheck_closes_the_socket(self):
        async def scenario():
            await sync_to_async(self._set_active)(True)
            team = await sync_to_async(self._team_room)()
            comm = await self._open(v2=True, user=self.user, room=team)
            with patch(
                "chatbot.access_cache.read_active",
                side_effect=RuntimeError("cache down"),
            ):
                await get_channel_layer().group_send(
                    f"chat_{team.id}", {"type": "membership_recheck"},
                )
                return await self._wait_for_close(comm, timeout=8)

        self.assertEqual(self._run(scenario()), 4003)

    @override_settings(PRESENCE_BEAT_SECONDS=3600)
    def test_a_raising_inactive_marker_write_still_kicks(self):
        async def scenario():
            await sync_to_async(self._set_active)(True)
            team = await sync_to_async(self._team_room)()
            comm = await self._open(v2=True, user=self.user, room=team)
            with patch(
                "chatbot.access_cache.remember_inactive",
                side_effect=RuntimeError("cache down"),
            ):
                await sync_to_async(self._set_active)(False)
            return await self._wait_for_close(comm)

        self.assertEqual(self._run(scenario()), 4003)

    def test_a_cold_active_store_cannot_overwrite_a_deactivation(self):
        from django.core.cache import cache

        async def scenario():
            await sync_to_async(self._set_active)(True)
            team = await sync_to_async(self._team_room)()
            comm = await self._open(v2=True, user=self.user, room=team)
            from chatbot.access_cache import active_key

            cache.delete(active_key(self.user.id))
            import chatbot.access_cache as access_cache

            real_if_absent = getattr(
                access_cache, "remember_active_if_absent", None,
            )
            real_remember = getattr(access_cache, "remember_active", None)

            def racing_if_absent(user_id):
                access_cache.remember_inactive(user_id)
                return real_if_absent(user_id) if real_if_absent else False

            def racing_remember(user_id):
                access_cache.remember_inactive(user_id)
                if real_remember is not None:
                    return real_remember(user_id)
                return None

            with patch(
                "chatbot.access_cache.remember_active_if_absent",
                create=True, new=racing_if_absent,
            ), patch(
                "chatbot.access_cache.remember_active",
                create=True, new=racing_remember,
            ):
                return await self._wait_for_close(comm, timeout=8)

        self.assertEqual(self._run(scenario()), 4003)

    def _cold_active_check(self, store_first=None, cache_backend=None, active=True):
        """One cold-cache active check, as a beat runs it.

        ``store_first`` writes a marker just before the check's own store, the
        way a concurrent signal would after the check's DB read.
        """
        import chatbot.access_cache as access_cache
        from chatbot.consumers import ChatConsumer

        self._set_active(active)
        access_cache.forget_active(self.user.id)
        real_if_absent = access_cache.remember_active_if_absent

        def racing_if_absent(user_id):
            if store_first is not None:
                store_first(user_id)
            return real_if_absent(user_id)

        with ExitStack() as stack:
            stack.enter_context(patch(
                "chatbot.access_cache.remember_active_if_absent",
                new=racing_if_absent,
            ))
            if cache_backend is not None:
                stack.enter_context(
                    patch("chatbot.access_cache.cache", new=cache_backend),
                )
            return self._run(ChatConsumer()._user_is_active(self.user.id))

    def test_a_cold_check_that_loses_to_a_deactivation_denies_at_once(self):
        import chatbot.access_cache as access_cache

        # A 0 stored after the DB read must deny in this check, not one beat later.
        self.assertIs(self._cold_active_check(access_cache.remember_inactive), False)

    def test_a_cold_check_that_loses_to_an_active_marker_keeps_access(self):
        import chatbot.access_cache as access_cache

        self.assertIs(self._cold_active_check(access_cache.remember_active), True)

    def test_a_cache_outage_falls_back_to_the_db_answer(self):
        from django_redis.cache import RedisCache

        # The production cache config: django-redis swallowing a refused
        # connection. Every cache call returns nothing; the DB says active.
        down = RedisCache("redis://127.0.0.1:1/0", {"OPTIONS": {
            "IGNORE_EXCEPTIONS": True,
            "SOCKET_CONNECT_TIMEOUT": 0.5,
            "SOCKET_TIMEOUT": 0.5,
        }})
        with self.assertLogs("django_redis", level="ERROR"):
            self.assertIs(self._cold_active_check(cache_backend=down), True)
        with self.assertLogs("django_redis", level="ERROR"):
            self.assertIs(
                self._cold_active_check(cache_backend=down, active=False), False,
            )

    def test_a_stale_update_fields_save_cannot_keep_a_deactivated_socket(self):
        async def scenario():
            await sync_to_async(self._set_active)(True)
            team = await sync_to_async(self._team_room)()
            comm = await self._open(v2=True, user=self.user, room=team)

            def deactivate_without_signal():
                type(self.user).objects.filter(pk=self.user.pk).update(
                    is_active=False,
                )

            await sync_to_async(deactivate_without_signal)()
            await sync_to_async(self._rename_user)()
            return await self._wait_for_close(comm, timeout=8)

        self.assertEqual(self._run(scenario()), 4003)

    @override_settings(PRESENCE_BEAT_SECONDS=3600)
    def test_post_clear_rechecks_every_socket_and_keeps_the_readded_member(self):
        for v2 in (False, True):
            with self.subTest(v2=v2):
                async def scenario():
                    team = await sync_to_async(self._team_room)()
                    stays = await self._open(v2=v2, user=self.user, room=team)
                    removed = await self._open(v2=v2, user=self.other, room=team)
                    await sync_to_async(self._clear_then_readd)(team, self.member)
                    code = await self._wait_for_close(removed)
                    seen = await self._room_frame(team, stays)
                    return code, seen

                code, seen = self._run(scenario())
                self.assertEqual(code, 4003)
                self.assertTrue(
                    any(f.get("from") == MARKER for f in seen.frames),
                    seen.frames,
                )

    @override_settings(PRESENCE_BEAT_SECONDS=3600)
    def test_a_cache_entry_cached_before_commit_cannot_survive_the_removal(self):
        from asgiref.sync import async_to_sync

        from django.core.cache import cache

        from orchestration.security_policy import (
            _room_access_cache_key,
            user_has_room_access,
        )

        team = self._team_room()
        with transaction.atomic():
            team.participants.clear()
            # A concurrent beat read the pre-clear rows and cached "allowed"
            # under the epoch the in-transaction bump had already created.
            cache.set(
                _room_access_cache_key(self.user.id, team.id), 1, 300,
            )
        self.assertFalse(
            async_to_sync(user_has_room_access)(self.user.id, team.id),
        )

    @override_settings(PRESENCE_BEAT_SECONDS=3600)
    def test_a_cache_entry_cached_before_a_participant_removal_cannot_survive_commit(self):
        from asgiref.sync import async_to_sync

        from django.core.cache import cache

        from orchestration.security_policy import (
            _room_access_cache_key,
            user_has_room_access,
        )

        team = self._team_room()
        with transaction.atomic():
            team.participants.remove(self.member)
            # A concurrent beat read the pre-remove rows and cached "allowed"
            # after the in-transaction bump.
            cache.set(
                _room_access_cache_key(self.user.id, team.id), 1, 300,
            )
        self.assertFalse(
            async_to_sync(user_has_room_access)(self.user.id, team.id),
        )

    @override_settings(PRESENCE_BEAT_SECONDS=3600)
    def test_a_cache_error_on_commit_does_not_lose_the_kick(self):
        from orchestration import security_policy

        real = security_policy.bump_room_access_epoch
        calls = []

        def flaky():
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError("cache down")
            return real()

        async def scenario():
            team = await sync_to_async(self._team_room)()
            comm = await self._open(v2=False, user=self.user, room=team)
            with patch(
                "orchestration.security_policy.bump_room_access_epoch",
                new=flaky,
            ):
                await sync_to_async(self._remove)(team, self.member)
            return await self._wait_for_close(comm)

        self.assertEqual(self._run(scenario()), 4003)

    @override_settings(PRESENCE_BEAT_SECONDS=3600)
    def test_deleting_the_room_rechecks_and_closes_its_sockets(self):
        for v2 in (False, True):
            with self.subTest(v2=v2):
                async def scenario():
                    team = await sync_to_async(self._team_room)()
                    comm = await self._open(v2=v2, user=self.user, room=team)
                    await sync_to_async(team.delete)()
                    return await self._wait_for_close(comm)

                self.assertEqual(self._run(scenario()), 4003)

    # --- deliverable 1: the beat re-check and its fail-closed errors ----

    def test_a_membership_lost_without_a_kick_is_closed_by_the_next_beat(self):
        for v2 in (False, True):
            with self.subTest(v2=v2):
                async def scenario():
                    team = await sync_to_async(self._team_room)()
                    comm = await self._open(v2=v2, user=self.user, room=team)
                    with patch(
                        "chatbot.stream_protocol.send_group_sync",
                        return_value=False,
                    ):
                        await sync_to_async(self._remove)(team, self.member)
                    return await self._wait_for_close(comm, timeout=8)

                self.assertEqual(self._run(scenario()), 4003)

    def test_a_membership_check_error_during_a_beat_closes_the_socket(self):
        for v2 in (False, True):
            with self.subTest(v2=v2):
                async def scenario():
                    team = await sync_to_async(self._team_room)()
                    comm = await self._open(v2=v2, user=self.user, room=team)
                    with patch(
                        "orchestration.security_policy.user_has_room_access",
                        side_effect=RuntimeError("membership store down"),
                    ):
                        return await self._wait_for_close(comm, timeout=8)

                self.assertEqual(self._run(scenario()), 4003)

    def test_a_steady_state_beat_with_a_warm_cache_runs_no_query(self):
        from asgiref.sync import async_to_sync

        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from chatbot.consumers import ChatConsumer

        team = self._team_room()
        from orchestration.security_policy import user_has_room_access

        self.assertTrue(async_to_sync(user_has_room_access)(self.user.id, team.id))
        consumer = ChatConsumer()
        consumer.scope = {
            "user": self.user,
            "url_route": {"kwargs": {"room_name": str(team.id)}},
        }
        consumer.room_name = str(team.id)
        consumer.room_group_name = f"chat_{team.id}"
        consumer.channel_layer = get_channel_layer()
        consumer.channel_name = "warm-cache-channel"
        consumer.stream_protocol = 1
        consumer.close = AsyncMock()
        consumer._presence_ids = {self.user.id}

        calls = []

        async def counted(user_id, room_id):
            calls.append((user_id, room_id))
            return await user_has_room_access(user_id, room_id)

        with patch(
            "orchestration.security_policy.user_has_room_access", new=counted,
        ):
            with CaptureQueriesContext(connection) as captured:
                async_to_sync(consumer._presence_tick)(
                    team.id, self.user.id, "warm-cache-conn",
                )
        self.assertEqual(list(captured), [])
        self.assertEqual(calls, [(self.user.id, team.id)])
        consumer.close.assert_not_awaited()

    # --- deliverable 3: the beat heals the group join -------------------

    def _healed_join(self, *, v2):
        async def scenario():
            team = await sync_to_async(self._team_room)()
            layer = get_channel_layer()
            real_add = layer.group_add
            failing = {"on": True}
            healed = asyncio.Event()
            real_beat = presence.beat

            async def flaky_add(group, channel):
                if failing["on"]:
                    raise RuntimeError("layer down")
                return await real_add(group, channel)

            async def noted(*args, **kwargs):
                result = await real_beat(*args, **kwargs)
                if not failing["on"]:
                    healed.set()
                return result

            with patch("chatbot.consumers.presence.beat", noted), \
                    patch.object(layer, "group_add", flaky_add):
                comm = await self._open(v2=v2, user=self.user, room=team)
                failing["on"] = False
                await asyncio.wait_for(healed.wait(), timeout=8)
            return await self._room_frame(team, comm, v2_group=v2)

        return self._run(scenario())

    def test_a_failed_room_group_join_is_healed_by_one_beat(self):
        seen = self._healed_join(v2=False)
        self.assertTrue(
            any(f.get("from") == MARKER for f in seen.frames),
            seen.frames,
        )

    def test_a_failed_v2_group_join_is_healed_by_one_beat(self):
        seen = self._healed_join(v2=True)
        self.assertTrue(
            any(f.get("from") == MARKER for f in seen.frames),
            seen.frames,
        )
