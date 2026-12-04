"""fetch_messages serves only the room the socket joined."""
import asyncio

from asgiref.sync import async_to_sync
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

import chatbot.routing
from chatbot.models import Chatroom, Member, Message, RoomReadState

OTHER_ROOM_TEXT = "other-room-plain-7731"


class _ForceUser:
    def __init__(self, inner, user):
        self.inner = inner
        self.user = user

    async def __call__(self, scope, receive, send):
        scope = dict(scope)
        scope["user"] = self.user
        return await self.inner(scope, receive, send)


@override_settings(CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}})
class FetchMessagesRoomTests(TransactionTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        User = get_user_model()
        self.user = User.objects.create_user(username="reader", password="pw")  # nosec B106 - fake test credential
        self.member = Member.objects.get(User=self.user)
        self.room = Chatroom.objects.get(participants=self.member)
        other = User.objects.create_user(username="other", password="pw")  # nosec B106 - fake test credential
        other_member = Member.objects.get(User=other)
        self.other_room = Chatroom.objects.get(participants=other_member)
        msg = Message.objects.create(member=other_member, content=OTHER_ROOM_TEXT, timestamp=timezone.now())
        self.other_room.chats.add(msg)
        self.other_msg_id = msg.id

    async def _frames_after(self, chatid):
        app = _ForceUser(URLRouter(chatbot.routing.websocket_urlpatterns), self.user)
        comm = WebsocketCommunicator(app, f"/ws/chat/{self.room.id}/")
        connected, _ = await comm.connect()
        self.assertTrue(connected)
        frames = []
        try:
            await comm.send_json_to({"command": "fetch_messages", "chatid": str(chatid)})
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 3
            while loop.time() < deadline:
                try:
                    frame = await comm.receive_json_from(timeout=max(0.05, deadline - loop.time()))
                except asyncio.TimeoutError:
                    break
                frames.append(frame)
                if frame.get("command") == "messages" or frame.get("member") in {"system", "security system"}:
                    break
        finally:
            await comm.disconnect()
        return frames

    def test_another_rooms_id_returns_none_of_its_messages(self):
        frames = async_to_sync(self._frames_after)(self.other_room.id)
        replies = [f for f in frames if f.get("command") == "messages"]
        self.assertEqual(replies, [], "a fetch for another room's id was answered with a messages frame")
        self.assertNotIn(OTHER_ROOM_TEXT, str(frames))

    def test_another_rooms_id_writes_no_read_state_for_it(self):
        async_to_sync(self._frames_after)(self.other_room.id)
        exists = RoomReadState.objects.filter(user=self.user, room=self.other_room).exists()
        self.assertFalse(exists, "a fetch for another room's id recorded a read state for that room")

    def test_own_room_still_fetches_guard(self):
        mine = Message.objects.create(member=self.member, content="mine", timestamp=timezone.now())
        self.room.chats.add(mine)
        frames = async_to_sync(self._frames_after)(self.room.id)
        replies = [f for f in frames if f.get("command") == "messages"]
        self.assertEqual(len(replies), 1)
        own_ids = set(Message.objects.filter(chatroom__id=self.room.id).values_list("id", flat=True))
        got = [m["id"] for m in replies[0]["messages"]]
        self.assertIn(mine.id, got)
        self.assertEqual(set(got), own_ids)
