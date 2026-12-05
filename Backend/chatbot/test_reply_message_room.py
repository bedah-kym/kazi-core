"""The reply endpoint serves only a message in the room named in its URL."""
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from chatbot.models import Chatroom, Member, Message


class ReplyMessageRoomTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        User = get_user_model()
        self.user = User.objects.create_user(username="replier", password="pw")  # nosec B106 - fake test credential
        member = Member.objects.get(User=self.user)
        self.room = Chatroom.objects.get(participants=member)
        own = Message.objects.create(member=member, content="x", timestamp=timezone.now())
        self.room.chats.add(own)
        self.own_id = own.id
        other = User.objects.create_user(username="elsewhere_author", password="pw")  # nosec B106 - fake test credential
        other_member = Member.objects.get(User=other)
        other_room = Chatroom.objects.get(participants=other_member)
        theirs = Message.objects.create(member=other_member, content="y", timestamp=timezone.now())
        other_room.chats.add(theirs)
        self.other_id = theirs.id
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def _reply(self, message_id):
        url = reverse("chatbot:reply-message", args=[self.room.id, message_id])
        return self.client.post(url, {"message_content": "hello"}, format="json")

    def test_a_message_from_another_room_is_not_found(self):
        response = self._reply(self.other_id)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"error": "Message not found"})

    def test_a_message_in_the_room_gets_its_reply_prefix(self):
        response = self._reply(self.own_id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["reply_prefix"], 'Replying to replier: "hello..."\n\n')
