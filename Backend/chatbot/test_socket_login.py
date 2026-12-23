"""#365: an open socket ends with the login that opened it.

Every test signs in for real, so the socket carries a real session cookie through the production auth stack.
"""
from __future__ import annotations

import asyncio
import threading
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from asgiref.sync import async_to_sync, sync_to_async
from channels.auth import AuthMiddleware, get_user
from channels.layers import get_channel_layer
from channels.testing import WebsocketCommunicator
from django.conf import settings
from django.contrib.sessions.backends.db import SessionStore
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.db import OperationalError, connection
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from Backend.asgi import application
from chatbot.consumers import ChatConsumer
from chatbot.models import Message
from chatbot.stream_v2_testkit import StreamV2TestCase
from users import socket_login

# The production stack, inside the origin check.
SOCKETS = application.application_mapping["websocket"].application
STAYS_OPEN = 2.5  # two beats and more


def short_cache():
    """The cached answer lasts one second, so a login that ends unannounced shows on a near beat."""
    return patch("users.socket_login.CACHE_SECONDS", 1)


def broken_cache(error):
    """Redis down: every call raises ``error``, or returns None as django_redis does in production."""
    down = MagicMock()
    for name in ("get", "add", "set"):
        setattr(down, name, MagicMock(side_effect=error, return_value=None))
    return patch("users.socket_login.cache", down)


@override_settings(PRESENCE_BEAT_SECONDS=1)
class SocketLoginTests(StreamV2TestCase):
    def _paths(self):
        return {"chat": f"/ws/chat/{self.room.id}/", "notifications": "/ws/notifications/"}

    def _sign_in(self):
        client = Client()
        client.force_login(self.user)
        return client

    def _key(self, client):
        return client.cookies[settings.SESSION_COOKIE_NAME].value

    async def _open(self, client, path, **kwargs):
        comm = WebsocketCommunicator(SOCKETS, path, headers=[
            (b"cookie", f"{settings.SESSION_COOKIE_NAME}={self._key(client)}".encode()),
        ], **kwargs)
        connected, comm.chosen = await comm.connect()
        self.assertTrue(connected)
        self.communicators.append(comm)
        return comm

    async def _close_code(self, comm, *, timeout=5):
        """The code the server closed with, or None when the socket is still open after ``timeout``."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            while not comm.output_queue.empty():
                output = await comm.receive_output(timeout=1)
                if output["type"] == "websocket.close":
                    return output.get("code")
            await asyncio.sleep(0.02)
        return None

    async def _hears(self, comm, words, *, timeout):
        """Whether a frame with ``words`` arrives within ``timeout``."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            while not comm.output_queue.empty():
                if words in ((await comm.receive_output(timeout=1)).get("text") or ""):
                    return True
            await asyncio.sleep(0.02)
        return False

    def _expire(self, client):
        Session.objects.filter(session_key=self._key(client)).update(expire_date=timezone.now() - timedelta(seconds=1))

    def _sign_out(self, client):
        self.assertLess(client.post("/accounts/logout/").status_code, 400)

    def _codes_after(self, end_login, *, timeout=5):
        codes = {}
        for name, path in self._paths().items():
            async def scenario(path=path):
                client = await sync_to_async(self._sign_in)()
                comm = await self._open(client, path)
                await sync_to_async(end_login)(client)
                return await self._close_code(comm, timeout=timeout)

            codes[name] = self._run(scenario())
        return codes

    # --- the ways a login ends ---------------------------------------------

    def test_an_expired_login_closes_its_sockets(self):
        with short_cache():
            self.assertEqual(self._codes_after(self._expire), {"chat": 4001, "notifications": 4001})

    def test_signing_out_closes_the_sockets_of_that_login(self):
        self.assertEqual(self._codes_after(self._sign_out), {"chat": 4001, "notifications": 4001})

    def test_a_changed_password_closes_the_sockets(self):
        def change(client):
            self.user.set_password("another")  # nosec B106 — fake test credential
            self.user.save()

        with short_cache():
            self.assertEqual(self._codes_after(change), {"chat": 4001, "notifications": 4001})

    def test_an_account_switched_off_closes_the_sockets(self):
        def switch_off(client):
            type(self.user).objects.filter(pk=self.user.pk).update(is_active=False)

        async def scenario():
            client = await sync_to_async(self._sign_in)()
            comms = [await self._open(client, path) for path in self._paths().values()]
            await sync_to_async(switch_off)(client)
            return [await self._close_code(comm) for comm in comms]

        with short_cache():
            self.assertEqual(self._run(scenario()), [4001, 4001])

    def test_a_live_login_stays_open(self):
        self.assertEqual(
            self._codes_after(lambda client: None, timeout=STAYS_OPEN), {"chat": None, "notifications": None},
        )

    def test_an_active_person_stays_connected_past_the_first_hour(self):
        """The hour is nearly over for both sockets; only one person does something."""
        async def scenario(path):
            busy, away = await sync_to_async(self._sign_in)(), await sync_to_async(self._sign_in)()
            # A login's first request saves its session, which alone would renew it.
            await sync_to_async(busy.get)("/accounts/dashboard/")
            comms = [await self._open(client, path) for client in (busy, away)]
            soon = timezone.now() + timedelta(seconds=1.5)
            await sync_to_async(Session.objects.update)(expire_date=soon)
            self.assertEqual((await sync_to_async(busy.post)("/accounts/active/")).status_code, 204)
            codes = [await self._close_code(comms[1]), await self._close_code(comms[0], timeout=STAYS_OPEN)]
            return codes

        for name, path in self._paths().items():
            with self.subTest(name), short_cache():
                self.assertEqual(self._run(scenario(path)), [4001, None])

    # --- whose sockets ------------------------------------------------------

    def test_both_tabs_of_a_login_close_and_another_login_stays(self):
        async def scenario(path):
            laptop = await sync_to_async(self._sign_in)()
            phone = await sync_to_async(self._sign_in)()
            tabs = [await self._open(laptop, path), await self._open(laptop, path)]
            other = await self._open(phone, path)
            await sync_to_async(self._sign_out)(laptop)
            codes = [await self._close_code(tab) for tab in tabs]
            return codes, await self._close_code(other, timeout=STAYS_OPEN)

        for name, path in self._paths().items():
            with self.subTest(name):
                self.assertEqual(self._run(scenario(path)), ([4001, 4001], None))

    # --- after the close ----------------------------------------------------

    def test_a_signed_out_socket_receives_nothing_more(self):
        events = {
            "chat": (f"chat_{self.room.id}", {"type": "typing_message", "from": "after-logout"}),
            "notifications": (
                f"notifications_{self.user.id}",
                {"type": "notification_push", "notification": {"title": "after-logout"}},
            ),
        }

        async def scenario(path, group, event):
            client = await sync_to_async(self._sign_in)()
            comm = await self._open(client, path)
            await get_channel_layer().group_send(group, event)
            before = await self._hears(comm, "after-logout", timeout=5)
            await sync_to_async(self._sign_out)(client)
            code = await self._close_code(comm)
            await get_channel_layer().group_send(group, event)
            return [before, await self._hears(comm, "after-logout", timeout=0.5)], code

        for name, path in self._paths().items():
            with self.subTest(name):
                self.assertEqual(self._run(scenario(path, *events[name])), ([True, False], 4001))

    def test_a_socket_whose_groups_cannot_be_left_still_closes(self):
        for name, target in {
            "chat": "chatbot.consumers.ChatConsumer.leave_groups",
            "notifications": "notifications.consumers.NotificationConsumer.leave_groups",
        }.items():
            async def scenario(path=self._paths()[name], target=target):
                client = await sync_to_async(self._sign_in)()
                comm = await self._open(client, path)
                with patch(target, side_effect=asyncio.CancelledError) as leave:
                    await sync_to_async(self._sign_out)(client)
                    code = await self._close_code(comm)
                    await asyncio.sleep(1.5)  # a further beat would close it again
                    return code, leave.await_count

            with self.subTest(name):
                self.assertEqual(self._run(scenario()), (4001, 1))

    def test_a_removal_during_the_close_does_not_close_twice(self):
        async def scenario():
            consumer = ChatConsumer()
            consumer.scope = {"user": self.user}
            consumer._login_over = True
            consumer.leave_groups = consumer._leave_room_groups = AsyncMock()
            consumer.close = AsyncMock()
            await consumer.membership_revoked({"user_ids": [self.user.id]})
            return consumer.close.await_count

        self.assertEqual(async_to_sync(scenario)(), 0)

    def test_the_notifications_beat_ends_with_its_socket(self):
        def beats():
            return [t for t in asyncio.all_tasks() if t.get_coro().__name__ == "_login_loop"]

        async def scenario():
            client = await sync_to_async(self._sign_in)()
            comm = await self._open(client, "/ws/notifications/")
            await comm.receive_output(timeout=1)
            running = len(beats())
            await comm.disconnect()
            await asyncio.sleep(0)
            return running, len(beats())

        self.assertEqual(self._run(scenario()), (1, 0))

    # --- the check itself fails ---------------------------------------------

    def test_a_check_that_errors_closes_1011_and_logs_no_key(self):
        async def scenario(path):
            client = await sync_to_async(self._sign_in)()
            comm = await self._open(client, path)
            error = OperationalError(f"no connection while reading {self._key(client)}")
            with patch.object(SessionStore, "load", side_effect=error), self.assertLogs("users.socket_login") as logs:
                code = await self._close_code(comm)
            return code, self._key(client) in "\n".join(logs.output)

        for name, path in self._paths().items():
            with self.subTest(name), short_cache():
                self.assertEqual(self._run(scenario(path)), (1011, False))

    def test_a_check_cancelled_by_nobody_closes_1011(self):
        async def scenario(path):
            client = await sync_to_async(self._sign_in)()
            comm = await self._open(client, path)
            with patch("users.socket_login.login_is_live", side_effect=asyncio.CancelledError):
                return await self._close_code(comm)

        for name, path in self._paths().items():
            with self.subTest(name):
                self.assertEqual(self._run(scenario(path)), 1011)

    def test_a_cancel_from_the_channel_layer_does_not_end_the_chat_beat(self):
        async def scenario():
            client = await sync_to_async(self._sign_in)()
            comm = await self._open(client, self._paths()["chat"])
            cancelled = asyncio.Event()

            async def layer_cancels(consumer):
                cancelled.set()
                raise asyncio.CancelledError

            with patch.object(ChatConsumer, "_rejoin_room_groups", layer_cancels):
                await asyncio.wait_for(cancelled.wait(), 5)
            await sync_to_async(self._sign_out)(client)
            return await self._close_code(comm)

        self.assertEqual(self._run(scenario()), 4001)

    def test_a_check_that_hangs_closes_1011(self):
        async def scenario(target):
            release = threading.Event()

            def stall(*args):
                release.wait(8)
                return {}

            client = await sync_to_async(self._sign_in)()
            comm = await self._open(client, "/ws/notifications/")
            with patch(target, stall):
                try:
                    return await self._close_code(comm)
                finally:
                    release.set()

        # The session's row, and both calls to the cache.
        load = "django.contrib.sessions.backends.db.SessionStore.load"
        for target in (load, "users.socket_login._read", "users.socket_login._remember_live"):
            with self.subTest(target), short_cache(), patch("users.socket_login.CHECK_TIMEOUT_SECONDS", 0.3):
                self.assertEqual(self._run(scenario(target)), 1011)

    def test_without_a_cache_the_database_decides(self):
        for error in (ConnectionError("redis down"), None):
            with self.subTest(error), broken_cache(error):
                self.assertEqual(
                    self._codes_after(lambda client: None, timeout=STAYS_OPEN), {"chat": None, "notifications": None},
                )
                self.assertEqual(self._codes_after(self._sign_out), {"chat": 4001, "notifications": 4001})

    # --- the cached answer --------------------------------------------------

    def _scope(self, client):
        return {"session": SessionStore(self._key(client))}

    def test_a_second_check_runs_no_query(self):
        scope = self._scope(self._sign_in())
        self.assertTrue(async_to_sync(socket_login.login_is_live)(scope))
        with CaptureQueriesContext(connection) as captured:
            self.assertTrue(async_to_sync(socket_login.login_is_live)(scope))
        self.assertEqual(list(captured), [])

    def test_signing_out_overrides_the_cached_answer_at_once(self):
        client = self._sign_in()
        scope = self._scope(client)
        self.assertTrue(async_to_sync(socket_login.login_is_live)(scope))
        self._sign_out(client)
        self.assertFalse(async_to_sync(socket_login.login_is_live)(scope))

    def test_a_sign_out_during_the_check_wins(self):
        client = self._sign_in()

        async def signed_out_meanwhile(scope):
            user = await get_user(scope)
            socket_login.mark_ended(self._key(client))
            return user

        with patch("users.socket_login.get_user", signed_out_meanwhile):
            self.assertFalse(async_to_sync(socket_login.login_is_live)(self._scope(client)))

    def test_the_session_key_is_never_a_cache_key(self):
        client = self._sign_in()
        with patch("users.socket_login.cache", wraps=cache) as spy:
            async_to_sync(socket_login.login_is_live)(self._scope(client))
            socket_login.mark_ended(self._key(client))
        used = [str(call) for call in spy.mock_calls]
        self.assertEqual(len(used), 3)
        self.assertEqual([call for call in used if self._key(client) in call], [])

    # --- no login at the handshake ------------------------------------------

    def test_a_reconnect_after_the_login_ended_is_told_so_and_nothing_else(self):
        commands = {
            "chat": {"command": "new_message", "from": self.user.username, "message": "hi", "chatid": str(self.room.id)},
            "notifications": {"action": "mark_all_read"},
        }

        async def scenario(path, command):
            client = await sync_to_async(self._sign_in)()
            await sync_to_async(self._sign_out)(client)
            comm = await self._open(client, path, subprotocols=["other", "kazi.v2", "kazi.v1"])
            first = await comm.receive_output(timeout=1)
            await comm.send_json_to(command)
            return comm.chosen, first["type"], first.get("code"), await self._hears(comm, "", timeout=0.5)

        messages = Message.objects.count()
        for name, path in self._paths().items():
            with self.subTest(name):
                self.assertEqual(
                    self._run(scenario(path, commands[name])), ("kazi.v2", "websocket.close", 4001, False),
                )
        self.assertEqual(Message.objects.count(), messages)

    def test_a_socket_without_a_session_never_reaches_a_consumer(self):
        """``login_is_live`` has nothing to end there, so the stack must refuse it first."""
        reached = []

        async def consumer(scope, receive, send):
            reached.append(scope)

        with self.assertRaisesMessage(ValueError, "cannot find session in scope"):
            async_to_sync(AuthMiddleware(consumer))({"type": "websocket"}, None, None)
        self.assertEqual(reached, [])
