"""What a room's context may hold: only what everyone in the room may see."""
from datetime import timedelta
from unittest import mock

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from chatbot.context_manager import ContextManager
from chatbot.kazi_messages import get_kazi_member
from chatbot.models import Chatroom, Contact, DailySummary, Member, RoomContext
from orchestration.contact_tools import execute_lookup_contact


class RoomContextMembersTests(TestCase):
    def setUp(self):
        self.kazi = get_kazi_member()
        self.alice, self.bob, self.carol = (self._person(name) for name in ("alice", "bob", "carol"))
        self.own = self._room("own", self.alice)
        self.team = self._room("team", self.alice, self.bob)

    @staticmethod
    def _person(name):
        user = get_user_model().objects.create_user(name, f"{name}@example.com", "x")
        return Member.objects.get_or_create(User=user)[0]

    def _room(self, name, *people):
        """A room with Kazi, a note, a day's summary and a contact, each named after the room."""
        room = Chatroom.objects.create()
        room.participants.add(self.kazi, *people)
        ContextManager.add_note(room, "decision", f"{name}-note", people[0].User)
        context = RoomContext.objects.get(chatroom=room)
        DailySummary.objects.create(room_context=context, date=timezone.now().date(), summary=f"{name}-summary")
        Contact.objects.create(user=people[0].User, room=room, name=f"{name}-contact", phone="1")
        return room

    def _link(self, room, target, person=None):
        self.client.force_login((person or self.alice).User)
        url = reverse("chatbot:linked-rooms", args=[room.id])
        response = self.client.post(url, {"target_room_id": target.id}, content_type="application/json")
        self.assertEqual(response.status_code, 201)

    def _seen(self, room, reader, *names):
        """Which names the reader gets from the page's own request. Kazi's prompt must hold the same ones."""
        self.client.force_login(reader.User)
        response = self.client.get(reverse("chatbot:room-context", args=[room.id]))
        self.assertEqual(response.status_code, 200)
        prompt = ContextManager.get_context_prompt(room.id)
        page = [name for name in names if name in response.content.decode()]
        self.assertEqual(page, [name for name in names if name in prompt])
        return page

    OWN = ("own-note", "own-summary", "own-contact")
    TEAM = ("team-note", "team-summary", "team-contact")

    def test_the_page_is_told_how_many_notes_the_room_keeps(self):
        for number in range(11):
            ContextManager.add_note(self.team, "written", f"note {number}", self.alice.User)
        notes = RoomContext.objects.get(chatroom=self.team).notes
        notes.filter(content="note 0").update(is_archived=True)
        notes.filter(content="note 1").update(is_completed=True, completed_at=timezone.now() - timedelta(days=2))
        self.client.force_login(self.alice.User)
        page = self.client.get(reverse("chatbot:room-context", args=[self.team.id])).json()
        self.assertEqual((len(page["recent_notes"]), page["notes_total"]), (8, 10))

    def test_a_persons_own_contacts_stay_out_of_a_room_with_others(self):
        Contact.objects.create(user=self.alice.User, name="Mary Private", phone="0700")
        names = ("Mary Private", "team-contact", "own-contact")
        self.assertEqual(self._seen(self.team, self.bob, *names), ["team-contact"])
        self.assertEqual(self._seen(self.own, self.alice, *names), ["Mary Private", "own-contact"])

    def test_a_contact_says_which_room_it_was_saved_in(self):
        Contact.objects.create(user=self.alice.User, name="Mary Private", phone="0700")
        self.client.force_login(self.alice.User)
        contacts = self.client.get(reverse("chatbot:room-context", args=[self.own.id])).json()["contacts"]
        self.assertEqual({c["name"]: c["room_id"] for c in contacts}, {"Mary Private": None, "own-contact": self.own.id})

    def test_a_contact_says_whether_it_is_the_readers_own(self):
        seen = {}
        for person in (self.alice, self.bob):
            self.client.force_login(person.User)
            contact, = self.client.get(reverse("chatbot:room-context", args=[self.team.id])).json()["contacts"]
            seen[person.User.username] = (contact["name"], contact.get("mine"), "user_id" in contact)
        self.assertEqual(seen, {"alice": ("team-contact", True, False), "bob": ("team-contact", False, False)})

    def test_a_link_kept_on_one_side_only_is_still_read_there(self):
        RoomContext.objects.get(chatroom=self.own).related_rooms.add(RoomContext.objects.get(chatroom=self.team))
        self.assertEqual(self._seen(self.own, self.alice, *self.TEAM), list(self.TEAM))
        self.assertEqual(self._seen(self.team, self.bob, *self.OWN), [])

    def test_an_older_list_of_people_brings_nobodys_own_contacts_back(self):
        Contact.objects.create(user=self.bob.User, name="Ben Private", phone="0711")
        before = list(self.team.participants.select_related("User"))
        self.team.participants.remove(self.bob)
        prompt = ContextManager.get_context_prompt(self.team.id, room=self.team, participants=before)
        self.assertEqual([name for name in ("team-contact", "Ben Private") if name in prompt], ["team-contact"])

    def test_kazi_still_finds_the_askers_own_contact_by_name(self):
        Contact.objects.create(user=self.alice.User, name="Mary Private", phone="0700")
        found = {}
        for person in (self.alice, self.bob):
            answer = async_to_sync(execute_lookup_contact)(
                {"name": "Mary"}, {"user_id": person.User_id, "room_id": self.team.id})
            found[person.User.username] = answer["results"]
        self.assertEqual(found, {"alice": [{"name": "Mary Private", "phone": "0700"}], "bob": []})

    def test_someone_in_the_chat_is_found_by_name_only(self):
        answer = async_to_sync(execute_lookup_contact)({"name": "bob"}, {"user_id": self.alice.User_id, "room_id": self.team.id})
        self.assertEqual(answer["results"], [{"name": "bob"}])

    def test_a_link_reads_only_what_everyone_in_the_room_may_open(self):
        self._link(self.own, self.team)
        self.assertEqual(self._seen(self.team, self.bob, *self.OWN, *self.TEAM), list(self.TEAM))
        self.assertEqual(self._seen(self.own, self.alice, *self.OWN, *self.TEAM), [*self.OWN, *self.TEAM])

    def test_two_rooms_of_one_person_read_each_other(self):
        second = self._room("second", self.alice)
        self._link(self.own, second)
        names = (*self.OWN, "second-note", "second-summary", "second-contact")
        self.assertEqual(self._seen(self.own, self.alice, *names), list(names))
        self.assertEqual(self._seen(second, self.alice, *names), list(names))

    def test_a_link_goes_quiet_and_comes_back_with_the_people(self):
        pair = self._room("pair", self.alice, self.bob)
        self._link(pair, self.team)
        self.assertEqual(self._seen(pair, self.bob, "team-note", "team-summary"), ["team-note", "team-summary"])
        pair.participants.add(self.carol)
        self.assertEqual(self._seen(pair, self.bob, "team-note", "team-summary"), [])
        self.team.participants.add(self.carol)
        self.assertEqual(self._seen(pair, self.carol, "team-note", "team-summary"), ["team-note", "team-summary"])

    def test_after_someone_leaves_neither_room_reads_the_other(self):
        self._link(self.own, self.team)
        self.team.participants.remove(self.alice)
        self.assertEqual(self._seen(self.team, self.bob, *self.OWN), [])
        self.assertEqual(self._seen(self.own, self.alice, *self.TEAM), [])

    def test_a_room_without_people_reads_no_link(self):
        self._link(self.own, self.team)
        self.own.participants.remove(self.alice)
        self.assertNotIn("team-", ContextManager.get_context_prompt(self.own.id))

    def test_when_the_people_cannot_be_read_only_the_rooms_own_things_are_there(self):
        Contact.objects.create(user=self.alice.User, name="Mary Private", phone="0700")
        self._link(self.own, self.team)
        with mock.patch("chatbot.room_access.people_in", side_effect=RuntimeError("down")) as asked, \
                self.assertLogs("chatbot.room_access", "ERROR"):
            seen = self._seen(self.own, self.alice, *self.OWN, *self.TEAM, "Mary Private")
        self.assertTrue(asked.called)
        self.assertEqual(seen, list(self.OWN))

    def test_a_link_is_shown_only_to_people_of_both_rooms(self):
        self._link(self.own, self.team)
        listed = {}
        for person in (self.alice, self.bob):
            self.client.force_login(person.User)
            listed[person.User.username] = self.client.get(reverse("chatbot:linked-rooms", args=[self.team.id])).json()["linked"]
        self.assertEqual([room["id"] for room in listed["alice"]], [self.own.id])
        self.assertEqual(listed["bob"], [])

    def test_a_link_is_ended_only_by_someone_in_both_rooms(self):
        self._link(self.own, self.team)
        links = RoomContext.objects.get(chatroom=self.team).related_rooms
        self.client.force_login(self.bob.User)
        refused = [self.client.delete(reverse("chatbot:unlink-room", args=[self.team.id, target])) for target in (self.own.id, 999999)]
        self.assertEqual([answer.status_code for answer in refused], [403, 403])
        self.assertEqual(refused[0].json(), refused[1].json())
        self.assertEqual(links.count(), 1)
        self.client.force_login(self.alice.User)
        self.assertEqual(self.client.delete(reverse("chatbot:unlink-room", args=[self.team.id, self.own.id])).status_code, 200)
        self.assertEqual(links.count(), 0)

    def test_more_links_do_not_ask_for_the_people_more_often(self):
        def asked():
            with CaptureQueriesContext(connection) as queries:
                ContextManager.get_context_for_ai(self.own)
            return len([q for q in queries.captured_queries if "chatroom_participants" in q["sql"] and "chatbot_member" in q["sql"]])

        self._link(self.own, self.team)
        one = asked()
        for name in ("second", "third"):
            self._link(self.own, self._room(name, self.alice))
        self.assertEqual(asked(), one)
