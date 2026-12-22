"""#365: an open socket ends with the login that opened it.

Every test signs in for real, so the socket carries a real session cookie through the production auth stack.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta

from asgiref.sync import sync_to_async
from channels.auth import AuthMiddlewareStack
from channels.layers import get_channel_layer
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.conf import settings
from django.contrib.sessions.models import Session
from django.test import Client, override_settings
from django.utils import timezone

import chatbot.routing
import notifications.routing
from chatbot.stream_v2_testkit import StreamV2TestCase

SOCKETS = AuthMiddlewareStack(URLRouter(
    chatbot.routing.websocket_urlpatterns + notifications.routing.websocket_urlpatterns
))


@override_settings(PRESENCE_BEAT_SECONDS=1)
class SocketLoginTests(StreamV2TestCase):
    def _paths(self):
        return {"chat": f"/ws/chat/{self.room.id}/", "notifications": "/ws/notifications/"}

    def _sign_in(self):
        client = Client()
        client.force_login(self.user)
        return client

    async def _open(self, client, path):
        key = client.cookies[settings.SESSION_COOKIE_NAME].value
        comm = WebsocketCommunicator(SOCKETS, path, headers=[
            (b"cookie", f"{settings.SESSION_COOKIE_NAME}={key}".encode()),
        ])
        connected, _ = await comm.connect()
        self.assertTrue(connected)
        self.communicators.append(comm)
        return comm

    async def _close_code(self, comm, *, timeout):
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

    def _expire(self, client):
        key = client.cookies[settings.SESSION_COOKIE_NAME].value
        Session.objects.filter(session_key=key).update(expire_date=timezone.now() - timedelta(seconds=1))

    def _codes_after(self, end_login):
        codes = {}
        for name, path in self._paths().items():
            async def scenario(path=path):
                client = await sync_to_async(self._sign_in)()
                comm = await self._open(client, path)
                await sync_to_async(end_login)(client)
                return await self._close_code(comm, timeout=5)

            codes[name] = self._run(scenario())
        return codes

    def test_an_expired_login_closes_its_sockets(self):
        self.assertEqual(self._codes_after(self._expire), {"chat": 4001, "notifications": 4001})

    def test_signing_out_closes_the_sockets_of_that_login(self):
        self.assertEqual(
            self._codes_after(lambda client: client.post("/accounts/logout/")), {"chat": 4001, "notifications": 4001},
        )

    def test_a_signed_out_socket_receives_nothing_more(self):
        async def scenario():
            client = await sync_to_async(self._sign_in)()
            comm = await self._open(client, self._paths()["chat"])
            await sync_to_async(client.post)("/accounts/logout/")
            await self._close_code(comm, timeout=5)
            await get_channel_layer().group_send(f"chat_{self.room.id}", {"type": "typing_message", "from": "after-logout"})
            await asyncio.sleep(0.3)
            texts = []
            while not comm.output_queue.empty():
                texts.append((await comm.receive_output(timeout=1)).get("text") or "")
            return [text for text in texts if "after-logout" in text]

        self.assertEqual(self._run(scenario()), [])
