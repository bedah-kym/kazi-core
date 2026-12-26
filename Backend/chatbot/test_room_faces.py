"""How rooms are named and drawn in the list and the header."""
from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from chatbot.models import Chatroom, Member

User = get_user_model()


class RoomFaceTests(TestCase):
    def setUp(self):
        self.owner = self.person("owner")
        self.kazi, _ = User.objects.get_or_create(username="kazi", defaults={"email": "kazi@example.com"})
        self.client.force_login(self.owner)

    def person(self, name):
        return User.objects.create_user(
            username=name, email=f"{name}@example.com", password="fake-token",  # nosec B106 - test fixture
        )

    def face(self, *people):
        room = Chatroom.objects.create()
        for person in people:
            room.participants.add(Member.objects.get_or_create(User=person)[0])
        response = self.client.get(reverse("chatbot:bot-home", kwargs={"room_name": room.id}))
        row = next(row for row in response.context["chatrooms"] if row["id"] == room.id)
        self.assertEqual({**response.context["room_face"], "id": room.id, "is_ai": response.context["is_ai_room"]}, row)
        self.assertEqual(response.context["room_member"], row["peer"])
        return response, row

    def test_no_name_is_sent_to_an_avatar_site(self):
        response, row = self.face(self.owner, self.person("amina"))
        self.assertNotContains(response, "ui-avatars.com")
        self.assertEqual((row["name"], row["kind"], row["avatar"], row["initials"]), ("amina", "Direct chat", "", "A"))
        self.assertContains(response, '<span class="avatar">A</span>', html=True)

    def test_a_group_is_named_after_its_people_before_kazi(self):
        _response, row = self.face(self.owner, self.kazi, self.person("amina"), self.person("otieno"))
        self.assertEqual((row["name"], row["kind"], row["initials"]), ("amina, otieno +1", "Group of 4", "AO"))

    def test_a_group_never_shows_one_persons_presence_as_its_own(self):
        response, row = self.face(self.owner, self.person("amina"), self.person("otieno"))
        self.assertEqual((row["peer"], row["is_ai"]), ("", False))
        self.assertContains(response, "window.otherUser = '';")
        self.assertContains(response, '<span id="header-lastseen">Group of 3</span>', html=True)
        _response, direct = self.face(self.owner, self.person("zed"))
        self.assertEqual(direct["peer"], "zed")

    def test_kazi_and_you_is_the_assistant_room(self):
        _response, row = self.face(self.owner, self.kazi)
        self.assertEqual((row["name"], row["kind"], row["peer"], row["is_ai"]),
                         ("General (AI)", "Your assistant", "General (AI)", True))
        self.assertTrue(row["avatar"].endswith("kazi-avatar.svg"))

    def test_a_room_with_only_you_and_a_name_without_letters(self):
        self.assertEqual(self.face(self.owner)[1]["name"], "Private Room (You)")
        self.assertEqual(self.face(self.owner, self.person("..."))[1]["initials"], "?")

    def test_the_header_and_the_page_show_the_same_room(self):
        response, row = self.face(self.owner, self.person("zed-smith"))
        self.assertContains(response, '<h6 role="heading" aria-level="1">zed-smith</h6>', html=True)
        self.assertEqual(row["initials"], "ZS")
        chat = response.content.decode().split('id="chatApp"')[1]  # the navigation before it marks Chats
        self.assertEqual(chat.count('aria-current="page"'), 1)
