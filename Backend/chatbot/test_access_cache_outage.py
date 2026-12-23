"""#362: a room-access check can tell a dead cache from an empty one, and denies.

The cache here is the real django-redis client with the production options,
pointed at a port nobody answers on.
"""
from __future__ import annotations

import asyncio
import socket
import threading
import time
from unittest.mock import patch

from asgiref.sync import async_to_sync, sync_to_async
from django.contrib.auth import get_user_model
from django.core.cache import caches
from django.test import TestCase, override_settings
from redis.exceptions import ConnectionError as RedisConnectionError

from Backend.settings import _access_cache
from chatbot import test_room_membership as rooms
from chatbot.models import Chatroom, Member
from chatbot.stream_v2_testkit import StreamV2TestCase
from orchestration.security_policy import room_access_is_unknown, user_has_room_access

LOCMEM = {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "kazi-tests"}


def _caches(address):
    return {"default": LOCMEM, "access": _access_cache(address)}


def redis_is_down():
    return override_settings(CACHES=_caches("redis://127.0.0.1:1/0"))


async def _ask(user_id, room_id):
    return await user_has_room_access(user_id, room_id), room_access_is_unknown()


class RoomAccessDuringAnOutageTests(TestCase):
    def setUp(self):
        caches["default"].clear()
        self.addCleanup(caches["default"].clear)
        self.user = get_user_model().objects.create_user(username="outage", password="fake-token")  # nosec B106
        self.member, _ = Member.objects.get_or_create(User=self.user)
        self.room = Chatroom.objects.create()
        self.room.participants.add(self.member)

    def _ask(self, room=None):
        return async_to_sync(_ask)(self.user.id, (room or self.room).id)

    def test_a_member_is_denied_while_the_cache_is_down_and_let_in_after(self):
        with redis_is_down(), self.assertLogs("orchestration.security_policy", "WARNING"):
            self.assertEqual(self._ask(), (False, True))
        self.assertEqual(self._ask(), (True, False))

    def test_a_real_no_is_not_called_unknown(self):
        self.assertEqual(self._ask(Chatroom.objects.create()), (False, False))

    def test_members_can_be_added_and_removed_while_the_cache_is_down(self):
        with redis_is_down(), self.assertLogs("orchestration.security_policy", "WARNING"), \
                self.captureOnCommitCallbacks(execute=True):
            self.room.participants.remove(self.member)
            self.assertFalse(self.room.participants.exists())
            self.room.participants.add(self.member)
        self.assertEqual(list(self.room.participants.all()), [self.member])

    def test_a_cached_yes_lives_a_minute_at_most(self):
        """A removal during an outage cannot clear it, so its age is the limit."""
        self.assertEqual(self._ask(), (True, False))
        store = caches["default"]
        ages = [end - time.time() for key, end in store._expire_info.items() if ":room_access:" in key]
        self.assertEqual(len(ages), 1)
        self.assertTrue(50 < ages[0] <= 60, ages)

    def test_a_stalled_redis_denies_in_time_and_holds_up_nobody_else(self):
        """It takes the connection and never answers, as behind a broken network."""
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)
        beats = []

        async def scenario():
            async def others():
                while True:
                    beats.append(1)
                    await asyncio.sleep(0.05)

            other = asyncio.create_task(others())
            started = time.monotonic()
            try:
                return await asyncio.wait_for(_ask(self.user.id, self.room.id), 15), time.monotonic() - started
            finally:
                other.cancel()

        address = f"redis://127.0.0.1:{server.getsockname()[1]}/0"
        default = {"BACKEND": "django_redis.cache.RedisCache", "LOCATION": address}
        with override_settings(CACHES={**_caches(address), "default": default}):
            caches["default"].client.get_client()  # in a web process the default cache connects first
            answer, took = async_to_sync(scenario)()
        self.assertEqual(answer, (False, True))
        self.assertLess(took, 4)
        self.assertGreater(len(beats), 10)

    def test_a_tool_call_in_the_room_is_refused(self):
        from orchestration.tool_router import MCPRouter

        intent = {"action": "get_weather", "parameters": {"city": "Nairobi"}, "raw_query": "weather"}
        context = {"user_id": self.user.id, "room_id": self.room.id}
        router = MCPRouter()
        self.assertTrue(async_to_sync(router._validate_request)(intent, context)["valid"])
        with redis_is_down():
            self.assertEqual(
                async_to_sync(router._validate_request)(intent, context),
                {"valid": False, "reason": "Room access check failed for this request."},
            )


@override_settings(PRESENCE_BEAT_SECONDS=1)
class OpenSocketsDuringAnOutageTests(StreamV2TestCase):
    _open = rooms.RoomMembershipTests._open
    _collect = rooms.RoomMembershipTests._collect
    _wait_for_close = rooms.RoomMembershipTests._wait_for_close
    _team_room = rooms.RoomMembershipTests._team_room

    def test_an_outage_closes_with_1011_so_the_page_reconnects(self):
        for v2 in (False, True):
            with self.subTest(v2=v2):
                async def scenario():
                    team = await sync_to_async(self._team_room)()
                    comm = await self._open(v2=v2, user=self.user, room=team)
                    with redis_is_down():
                        return await self._wait_for_close(comm, timeout=10)

                self.assertEqual(self._run(scenario()), 1011)

    @override_settings(PRESENCE_BEAT_SECONDS=3600)
    def test_a_removal_during_an_outage_is_still_final(self):
        async def scenario():
            team = await sync_to_async(self._team_room)()
            comm = await self._open(v2=True, user=self.user, room=team)
            with redis_is_down():
                await sync_to_async(team.participants.remove)(self.member)
                return await self._wait_for_close(comm)

        self.assertEqual(self._run(scenario()), 4003)

    def test_a_slow_answer_to_the_second_check_holds_up_nobody_else(self):
        from chatbot import access_cache

        real, asked, answer, answered = access_cache.read_active, threading.Event(), threading.Event(), []

        def slow(user_id):
            asked.set()
            answered.append(answer.wait(5))  # only the event loop lets it go on
            return real(user_id)

        async def scenario():
            team = await sync_to_async(self._team_room)()
            await self._open(v2=True, user=self.user, room=team)
            with patch("chatbot.access_cache.read_active", slow):
                async with asyncio.timeout(20):
                    while not asked.is_set():
                        await asyncio.sleep(0.02)
                    answer.set()
                    while not answered:
                        await asyncio.sleep(0.02)

        self._run(scenario())
        self.assertIs(answered[0], True)

    def test_the_cache_going_down_between_the_two_checks_also_closes_with_1011(self):
        async def scenario():
            team = await sync_to_async(self._team_room)()
            comm = await self._open(v2=True, user=self.user, room=team)
            with patch("chatbot.access_cache.read_active", side_effect=RedisConnectionError("down")):
                return await self._wait_for_close(comm, timeout=8)

        self.assertEqual(self._run(scenario()), 1011)
