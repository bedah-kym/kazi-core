"""The presence service: per connection, self-healing, agent-aware."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from asgiref.sync import async_to_sync
from django.test import SimpleTestCase, override_settings

from chatbot import presence
from chatbot.transcript import BOT_USERNAME

# Forces the module down the Redis path so a fake client is used.
REDIS_CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": "redis://127.0.0.1:1/9",
        "OPTIONS": {
            "CLIENT_CLASS": "django_redis.client.DefaultClient",
            "IGNORE_EXCEPTIONS": True,
            "CONNECTION_POOL_KWARGS": {"socket_connect_timeout": 0.2},
        },
    },
}


def _clock(value):
    return patch.object(presence, "_now", new=lambda: value[0])


def _reset_store():
    presence._local_rooms.clear()
    presence._local_users.clear()
    presence._skip_until = 0.0


class AgentStatusTests(SimpleTestCase):
    @override_settings(
        ANTHROPIC_API_KEY="",
        DEEPSEEK_API_KEY="",
        HF_API_TOKEN="",  # nosec B106 - test fixture: an empty token, not a credential
        OPENAI_API_KEY="",
        LLM_DEFAULT_PROVIDER="",
    )
    def test_offline_when_no_provider_is_configured(self):
        from chatbot.presence import agent_status

        self.assertEqual(agent_status(), "offline")

    @override_settings(
        ANTHROPIC_API_KEY="",
        DEEPSEEK_API_KEY="fake-deepseek-key",  # nosec B105 - test fixture
        HF_API_TOKEN="",  # nosec B106 - test fixture: an empty token, not a credential
        OPENAI_API_KEY="",
        LLM_DEFAULT_PROVIDER="",
    )
    def test_online_when_a_provider_is_configured(self):
        from chatbot.presence import agent_status

        self.assertEqual(agent_status(), "online")

    @override_settings(
        ANTHROPIC_API_KEY="",
        DEEPSEEK_API_KEY="",
        HF_API_TOKEN="",  # nosec B106 - test fixture: an empty token, not a credential
        OPENAI_API_KEY="fake-openai-key",  # nosec B105 - test fixture
        LLM_DEFAULT_PROVIDER="",
    )
    def test_openai_key_alone_is_not_online(self):
        from chatbot.presence import agent_status

        self.assertEqual(agent_status(), "offline")

    @override_settings(
        ANTHROPIC_API_KEY="",
        DEEPSEEK_API_KEY="",
        HF_API_TOKEN="",  # nosec B106 - test fixture: an empty token, not a credential
        OPENAI_API_KEY="fake-openai-key",  # nosec B105 - test fixture
        LLM_DEFAULT_PROVIDER="openai",
    )
    def test_openai_named_as_default_is_online(self):
        from chatbot.presence import agent_status

        self.assertEqual(agent_status(), "online")


class PresenceStoreTests(SimpleTestCase):
    def setUp(self):
        _reset_store()

    def test_two_connections_merge_into_one_user(self):
        first, online = async_to_sync(presence.connect)(10, 1, "a")
        self.assertTrue(first)
        self.assertEqual(online, {1})

        first_again, online_again = async_to_sync(presence.connect)(10, 1, "b")
        self.assertFalse(first_again)
        self.assertEqual(online_again, {1})

        self.assertFalse(async_to_sync(presence.disconnect)(10, 1, "a"))
        self.assertEqual(presence.online_user_ids(10), {1})

        self.assertTrue(async_to_sync(presence.disconnect)(10, 1, "b"))
        self.assertEqual(presence.online_user_ids(10), set())

    def test_without_disconnect_a_user_expires_after_the_window(self):
        clock = [1000.0]
        with _clock(clock):
            async_to_sync(presence.connect)(11, 2, "a")
            self.assertEqual(presence.online_user_ids(11), {2})
            clock[0] += 74
            self.assertEqual(presence.online_user_ids(11), {2})
            clock[0] += 2
            self.assertEqual(presence.online_user_ids(11), set())

    def test_is_user_online_follows_the_window(self):
        clock = [1000.0]
        with _clock(clock):
            async_to_sync(presence.connect)(12, 3, "a")
            self.assertTrue(presence.is_user_online(3))
            clock[0] += 74
            self.assertTrue(presence.is_user_online(3))
            clock[0] += 2
            self.assertFalse(presence.is_user_online(3))

    def test_a_beat_keeps_a_user_online(self):
        clock = [1000.0]
        with _clock(clock):
            async_to_sync(presence.connect)(13, 4, "a")
            clock[0] += 70
            async_to_sync(presence.beat)(13, 4, "a")
            clock[0] += 70
            self.assertTrue(presence.is_user_online(4))
            self.assertEqual(presence.online_user_ids(13), {4})

    def test_two_users_are_both_online(self):
        async_to_sync(presence.connect)(14, 5, "a")
        async_to_sync(presence.connect)(14, 6, "b")
        self.assertEqual(presence.online_user_ids(14), {5, 6})

    def test_leaving_one_room_does_not_take_the_user_offline_elsewhere(self):
        async_to_sync(presence.connect)(15, 8, "a")
        async_to_sync(presence.connect)(16, 8, "b")

        self.assertTrue(async_to_sync(presence.disconnect)(15, 8, "a"))

        self.assertTrue(presence.is_user_online(8))

    @override_settings(PRESENCE_BEAT_SECONDS=30, PRESENCE_WINDOW_SECONDS=10)
    def test_a_window_shorter_than_two_beats_is_widened(self):
        clock = [1000.0]
        with _clock(clock):
            async_to_sync(presence.connect)(17, 9, "a")
            clock[0] += 70
            self.assertEqual(presence.online_user_ids(17), {9})
            clock[0] += 10
            self.assertEqual(presence.online_user_ids(17), set())

    @override_settings(PRESENCE_BEAT_SECONDS=0)
    def test_a_beat_interval_below_one_second_is_raised(self):
        self.assertEqual(presence.beat_interval_seconds(), 1)


class PresenceBackoffTests(SimpleTestCase):
    def setUp(self):
        _reset_store()

    @override_settings(CACHES=REDIS_CACHES)
    def test_a_store_error_is_not_retried_inside_the_backoff(self):
        clock = [1000.0]
        with _clock(clock), patch(
            "chatbot.presence.get_redis_connection",
            side_effect=ConnectionError("down"),
        ) as client:
            self.assertEqual(presence.online_user_ids(20), set())
            self.assertEqual(client.call_count, 1)

            self.assertEqual(presence.online_user_ids(20), set())
            self.assertEqual(client.call_count, 1)

            clock[0] += 31
            self.assertEqual(presence.online_user_ids(20), set())
            self.assertEqual(client.call_count, 2)

    @override_settings(CACHES=REDIS_CACHES)
    def test_connect_accepts_when_the_store_is_down(self):
        with patch("chatbot.presence.get_redis_connection", side_effect=ConnectionError("down")):
            first, online = async_to_sync(presence.connect)(21, 7, "a")
        self.assertFalse(first)
        self.assertEqual(online, set())

    @override_settings(CACHES=REDIS_CACHES)
    def test_a_beat_reports_unknown_when_the_store_is_down(self):
        with patch("chatbot.presence.get_redis_connection", side_effect=ConnectionError("down")):
            self.assertIsNone(async_to_sync(presence.beat)(22, 7, "a"))
            # Inside the back-off the store is not asked, and the answer is still "unknown".
            self.assertIsNone(async_to_sync(presence.beat)(22, 7, "a"))


class RedisPipelineTests(SimpleTestCase):
    """The Redis path is one pipeline per call, with an expiry and a trim."""

    def setUp(self):
        _reset_store()

    def _fake_client(self, zrange_result):
        client = MagicMock()
        pipe = MagicMock()
        client.pipeline.return_value = pipe
        pipe.execute.return_value = [None, None, zrange_result, True, True]
        return client, pipe

    @override_settings(CACHES=REDIS_CACHES)
    def test_connect_is_one_pipeline_that_sets_an_expiry(self):
        client, pipe = self._fake_client([b"1:a"])
        with patch("chatbot.presence.get_redis_connection", return_value=client):
            first, online = async_to_sync(presence.connect)(40, 1, "a")
        client.pipeline.assert_called_once_with(transaction=True)
        pipe.execute.assert_called_once()
        pipe.zremrangebyscore.assert_called_once()
        pipe.expire.assert_called_once()
        self.assertTrue(first)
        self.assertEqual(online, {1})

    @override_settings(CACHES=REDIS_CACHES)
    def test_beat_is_one_pipeline(self):
        client, pipe = self._fake_client([b"2:b"])
        with patch("chatbot.presence.get_redis_connection", return_value=client):
            online = async_to_sync(presence.beat)(41, 2, "b")
        client.pipeline.assert_called_once_with(transaction=True)
        pipe.execute.assert_called_once()
        self.assertEqual(online, {2})

    @override_settings(CACHES=REDIS_CACHES)
    def test_disconnect_is_one_pipeline_without_a_user_key(self):
        client, pipe = self._fake_client([])
        with patch("chatbot.presence.get_redis_connection", return_value=client):
            last = async_to_sync(presence.disconnect)(42, 3, "c")
        client.pipeline.assert_called_once_with(transaction=True)
        pipe.execute.assert_called_once()
        pipe.set.assert_not_called()
        self.assertTrue(last)


class _FakeMember:
    def __init__(self, user_id, username, last_seen=None):
        self.User = SimpleNamespace(id=user_id, username=username)
        self.last_seen = last_seen


class ConsumerPresenceTests(SimpleTestCase):
    def setUp(self):
        _reset_store()
        from chatbot import consumers as consumers_mod

        consumers_mod._reset_last_seen_throttle()
        self.addCleanup(consumers_mod._reset_last_seen_throttle)
        # These unit-level consumers have no real room row; membership is
        # covered by test_room_membership with real sockets and real rooms.
        membership = patch(
            "orchestration.security_policy.user_has_room_access",
            new=AsyncMock(return_value=True),
        )
        membership.start()
        self.addCleanup(membership.stop)

    def _consumer(self, room_id, user_id, username, members):
        from chatbot.consumers import ChatConsumer

        consumer = ChatConsumer()
        consumer.scope = {
            "user": MagicMock(is_authenticated=True, username=username, id=user_id),
            "url_route": {"kwargs": {"room_name": str(room_id)}},
        }
        consumer.channel_layer = MagicMock()
        consumer.channel_layer.group_add = AsyncMock()
        consumer.channel_layer.group_send = AsyncMock()
        consumer.channel_layer.group_discard = AsyncMock()
        consumer.channel_name = "test-channel"
        consumer.accept = AsyncMock()
        consumer.close = AsyncMock()
        consumer.send = AsyncMock()
        consumer.get_chatroom_for_user = AsyncMock(return_value=SimpleNamespace(id=room_id))
        consumer.get_current_chatroom = AsyncMock(return_value=SimpleNamespace(id=room_id))
        consumer.initialize_secure_session = AsyncMock(return_value=True)
        consumer.get_chatroom_participants = AsyncMock(return_value=members)
        consumer._user_is_active = AsyncMock(return_value=True)
        return consumer

    def test_connect_snapshot_has_the_human_online_and_the_agent(self):
        members = [_FakeMember(1, "alice"), _FakeMember(99, BOT_USERNAME)]

        async def run():
            consumer = self._consumer(30, 1, "alice", members)
            with patch("chatbot.consumers.agent_status", return_value="online"):
                await consumer.connect()
            return json.loads(consumer.send.await_args.kwargs["text_data"])

        snapshot = async_to_sync(run)()
        by_user = {entry["user"]: entry for entry in snapshot["presence"]}
        self.assertEqual(by_user["alice"]["status"], "online")
        self.assertEqual(by_user["alice"]["kind"], "human")
        self.assertEqual(by_user[BOT_USERNAME]["status"], "online")
        self.assertEqual(by_user[BOT_USERNAME]["kind"], "agent")
        self.assertIsNone(by_user[BOT_USERNAME]["last_seen"])

    def test_a_tick_reports_an_expired_user_offline(self):
        clock = [1000.0]
        members = [_FakeMember(1, "alice"), _FakeMember(2, "bob")]

        async def run():
            with _clock(clock):
                await presence.connect(31, 1, "alice-conn")
                consumer = self._consumer(31, 2, "bob", members)
                with patch("chatbot.consumers.agent_status", return_value="offline"):
                    await consumer.connect()
                consumer.send.reset_mock()

                clock[0] += 80
                await consumer._presence_tick(31, 2, consumer._presence_connection_id)
                return json.loads(consumer.send.await_args.kwargs["text_data"])

        snapshot = async_to_sync(run)()
        by_user = {entry["user"]: entry for entry in snapshot["presence"]}
        self.assertEqual(by_user["alice"]["status"], "offline")
        self.assertEqual(by_user["bob"]["status"], "online")

    def test_a_tick_sends_nothing_when_nothing_changed(self):
        members = [_FakeMember(2, "bob")]

        async def run():
            consumer = self._consumer(32, 2, "bob", members)
            with patch("chatbot.consumers.agent_status", return_value="offline"):
                await consumer.connect()
            consumer.send.reset_mock()
            await consumer._presence_tick(32, 2, consumer._presence_connection_id)
            consumer.send.assert_not_awaited()

        async_to_sync(run)()

    def test_a_failed_tick_does_not_raise_and_the_next_one_works(self):
        members = [_FakeMember(2, "bob")]

        async def run():
            consumer = self._consumer(33, 2, "bob", members)
            with patch("chatbot.consumers.agent_status", return_value="offline"):
                await consumer.connect()

            with patch(
                "chatbot.presence.beat",
                new=AsyncMock(side_effect=RuntimeError("store down")),
            ):
                await consumer._presence_tick(33, 2, consumer._presence_connection_id)

            consumer.send.reset_mock()
            await consumer._presence_tick(33, 2, consumer._presence_connection_id)

        async_to_sync(run)()

    def test_a_tick_keeps_the_last_state_when_the_store_is_down(self):
        clock = [1000.0]
        members = [_FakeMember(1, "alice"), _FakeMember(2, "bob")]

        async def run():
            with _clock(clock):
                await presence.connect(36, 1, "alice-conn")
                consumer = self._consumer(36, 2, "bob", members)
                with patch("chatbot.consumers.agent_status", return_value="offline"):
                    await consumer.connect()
                consumer.send.reset_mock()

                with override_settings(CACHES=REDIS_CACHES), patch(
                    "chatbot.presence.get_redis_connection",
                    side_effect=ConnectionError("down"),
                ):
                    await consumer._presence_tick(36, 2, consumer._presence_connection_id)
                consumer.send.assert_not_awaited()

                # The store is back and nothing changed meanwhile: still nothing to send.
                clock[0] += 31
                await consumer._presence_tick(36, 2, consumer._presence_connection_id)
                consumer.send.assert_not_awaited()
                self.assertEqual(consumer._presence_ids, {1, 2})

        async_to_sync(run)()

    def test_last_seen_is_written_at_most_once_a_minute(self):
        from datetime import datetime, timezone as dt_timezone

        consumer = self._consumer(38, 2, "bob", [_FakeMember(2, "bob")])
        stamps = iter([1000.0, 1030.0, 1061.0])
        moments = iter([
            datetime(2026, 1, 1, 12, 0, tzinfo=dt_timezone.utc),
            datetime(2026, 1, 1, 12, 0, 30, tzinfo=dt_timezone.utc),
            datetime(2026, 1, 1, 12, 1, 1, tzinfo=dt_timezone.utc),
        ])

        async def run():
            with patch("chatbot.consumers.Member") as member_model, patch(
                "chatbot.consumers.monotonic", side_effect=lambda: next(stamps),
            ), patch(
                "chatbot.consumers.timezone.now", side_effect=lambda: next(moments),
            ):
                first = await consumer._save_member_last_seen(2)
                skipped = await consumer._save_member_last_seen(2)
                third = await consumer._save_member_last_seen(2)
            return member_model, first, skipped, third

        member_model, first, skipped, third = async_to_sync(run)()
        # First and third cross the one-minute window; the middle one is skipped.
        updates = member_model.objects.filter.return_value.update
        self.assertEqual(updates.call_count, 2)
        # Every call reports its own "now", including the skipped one.
        self.assertEqual(first, datetime(2026, 1, 1, 12, 0, tzinfo=dt_timezone.utc))
        self.assertEqual(
            skipped, datetime(2026, 1, 1, 12, 0, 30, tzinfo=dt_timezone.utc),
        )
        self.assertEqual(
            third, datetime(2026, 1, 1, 12, 1, 1, tzinfo=dt_timezone.utc),
        )
        # The stored values are the two writes, not the skipped middle one.
        self.assertEqual(
            [c.kwargs["last_seen"] for c in updates.call_args_list],
            [first, third],
        )

    def test_a_failed_write_is_retried_on_the_next_call(self):
        from datetime import datetime, timezone as dt_timezone

        from chatbot import consumers as consumers_mod

        consumer = self._consumer(39, 2, "bob", [_FakeMember(2, "bob")])
        stamps = iter([1000.0, 1001.0])
        moments = iter([
            datetime(2026, 1, 1, 12, 0, tzinfo=dt_timezone.utc),
            datetime(2026, 1, 1, 12, 0, 1, tzinfo=dt_timezone.utc),
        ])

        async def run():
            with patch("chatbot.consumers.Member") as member_model, patch(
                "chatbot.consumers.monotonic", side_effect=lambda: next(stamps),
            ), patch(
                "chatbot.consumers.timezone.now",
                side_effect=lambda: next(moments),
            ):
                member_model.objects.filter.return_value.update.side_effect = [
                    RuntimeError("database down"), None,
                ]
                await consumer._save_member_last_seen(2)
                stamped_after_failure = 2 in consumers_mod._LAST_SEEN_WRITES
                await consumer._save_member_last_seen(2)
                stamped_after_success = 2 in consumers_mod._LAST_SEEN_WRITES
            return (
                member_model, stamped_after_failure, stamped_after_success,
            )

        member_model, after_failure, after_success = async_to_sync(run)()
        updates = member_model.objects.filter.return_value.update
        self.assertEqual(updates.call_count, 2)
        # The failed write is retried with its own "now", not throttled.
        self.assertEqual(
            updates.call_args_list[0].kwargs["last_seen"],
            datetime(2026, 1, 1, 12, 0, tzinfo=dt_timezone.utc),
        )
        self.assertEqual(
            updates.call_args_list[1].kwargs["last_seen"],
            datetime(2026, 1, 1, 12, 0, 1, tzinfo=dt_timezone.utc),
        )
        # The throttle window opens only after a successful write.
        self.assertFalse(after_failure)
        self.assertTrue(after_success)

    def test_a_final_disconnect_forces_the_write_after_a_throttled_tick(self):
        from datetime import datetime, timezone as dt_timezone

        from chatbot import consumers as consumers_mod

        consumer = self._consumer(40, 2, "bob", [_FakeMember(2, "bob")])
        consumer.room_group_name = "chat_40"
        consumer._presence_room_id = 40
        consumer._presence_user_id = 2
        consumer._presence_connection_id = "conn"
        moments = iter([
            datetime(2026, 1, 1, 12, 0, tzinfo=dt_timezone.utc),
            datetime(2026, 1, 1, 12, 0, 10, tzinfo=dt_timezone.utc),
        ])
        stamps = iter([1000.0, 1001.0])

        async def run():
            with patch("chatbot.consumers.Member") as member_model, patch(
                "chatbot.consumers.monotonic", side_effect=lambda: next(stamps),
            ), patch(
                "chatbot.consumers.timezone.now",
                side_effect=lambda: next(moments),
            ), patch(
                "chatbot.consumers.presence.disconnect",
                new=AsyncMock(return_value=True),
            ):
                # A presence tick writes, then a disconnect inside the window
                # must still write the final value.
                await consumer._save_member_last_seen(2)
                await consumer.disconnect(1000)
            return member_model

        member_model = async_to_sync(run)()
        updates = member_model.objects.filter.return_value.update
        self.assertEqual(updates.call_count, 2)
        stored = updates.call_args_list[-1].kwargs["last_seen"]
        broadcast = consumer.channel_layer.group_send.await_args.args[1]
        self.assertEqual(broadcast["status"], "offline")
        self.assertEqual(broadcast["last_seen"], stored.isoformat())
        self.assertNotIn(2, consumers_mod._LAST_SEEN_WRITES)

    def test_only_the_first_and_last_connection_are_announced(self):
        members = [_FakeMember(2, "bob")]

        async def run():
            first = self._consumer(37, 2, "bob", members)
            second = self._consumer(37, 2, "bob", members)
            with patch("chatbot.consumers.agent_status", return_value="offline"), patch(
                "chatbot.consumers.Member"
            ) as member_model:
                await first.connect()
                await second.connect()

                online = first.channel_layer.group_send.await_args.args[1]
                self.assertEqual(
                    (online["user"], online["status"], online["kind"]), ("bob", "online", "human")
                )
                self.assertTrue(online["last_seen"])
                second.channel_layer.group_send.assert_not_awaited()

                first.channel_layer.group_send.reset_mock()
                await first.disconnect(1000)
                first.channel_layer.group_send.assert_not_awaited()
                member_model.objects.filter.assert_not_called()

                await second.disconnect(1000)

            offline = second.channel_layer.group_send.await_args.args[1]
            self.assertEqual(
                (offline["user"], offline["status"], offline["kind"]), ("bob", "offline", "human")
            )
            member_model.objects.filter.assert_called_once_with(User_id=2)
            saved = member_model.objects.filter.return_value.update.call_args.kwargs["last_seen"]
            self.assertEqual(offline["last_seen"], saved.isoformat())

        async_to_sync(run)()

    def test_disconnect_stops_the_beat(self):
        members = [_FakeMember(2, "bob")]

        async def run():
            consumer = self._consumer(34, 2, "bob", members)
            with patch("chatbot.consumers.agent_status", return_value="offline"):
                await consumer.connect()
            task = consumer._presence_task
            self.assertIsNotNone(task)

            await consumer.disconnect(1000)
            self.assertIsNone(getattr(consumer, "_presence_task", None))
            self.assertTrue(task.cancelled())

        async_to_sync(run)()

    def test_call_cancels_the_beat_without_a_disconnect(self):
        from channels.generic.websocket import AsyncWebsocketConsumer

        members = [_FakeMember(2, "bob")]

        async def run():
            consumer = self._consumer(35, 2, "bob", members)
            with patch("chatbot.consumers.agent_status", return_value="offline"):
                await consumer.connect()
            task = consumer._presence_task
            self.assertFalse(task.done())

            with patch.object(
                AsyncWebsocketConsumer, "__call__",
                new=AsyncMock(return_value=None),
            ):
                await consumer.__call__({}, AsyncMock(), AsyncMock())

            self.assertIsNone(getattr(consumer, "_presence_task", None))
            await asyncio.sleep(0)
            self.assertTrue(task.cancelled())

        async_to_sync(run)()

    @override_settings(CACHES=REDIS_CACHES)
    def test_snapshot_makes_no_store_call_per_participant(self):
        members = [_FakeMember(i, f"user{i}") for i in range(1, 6)]
        fake = MagicMock()
        pipe = MagicMock()
        fake.pipeline.return_value = pipe
        pipe.execute.return_value = [None, None, [b"1:a"], True, True]

        async def run():
            consumer = self._consumer(36, 1, "user1", members)
            with patch(
                "chatbot.presence.get_redis_connection", return_value=fake,
            ), patch(
                "chatbot.consumers.agent_status", return_value="offline",
            ):
                await consumer.connect()

        async_to_sync(run)()
        # One round trip for the whole room, however many participants it has.
        self.assertEqual(fake.pipeline.call_count, 1)

    @override_settings(CACHES=REDIS_CACHES)
    def test_connect_accepts_when_the_store_is_down(self):
        members = [_FakeMember(1, "alice"), _FakeMember(99, BOT_USERNAME)]

        async def run():
            consumer = self._consumer(37, 1, "alice", members)
            with patch(
                "chatbot.presence.get_redis_connection",
                side_effect=ConnectionError("down"),
            ), patch(
                "chatbot.consumers.agent_status", return_value="online",
            ):
                await consumer.connect()
            return consumer, json.loads(consumer.send.await_args.kwargs["text_data"])

        consumer, snapshot = async_to_sync(run)()
        consumer.accept.assert_awaited_once()
        consumer.close.assert_not_awaited()
        by_user = {entry["user"]: entry for entry in snapshot["presence"]}
        self.assertEqual(by_user["alice"]["status"], "online")
        self.assertEqual(by_user[BOT_USERNAME]["status"], "online")
