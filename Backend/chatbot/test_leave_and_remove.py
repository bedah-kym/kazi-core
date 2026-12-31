"""Leaving a room, and the owner removing someone (#608). The rows, the signal and the addresses are real."""
import threading
from unittest.mock import patch

from django.db import DatabaseError
from django.urls import reverse

from chatbot import people_api, room_people
from chatbot.kazi_messages import get_kazi_member
from chatbot.models import Chatroom, Member
from chatbot.test_people_out import PeopleOutCase, needs_row_locks
from chatbot.test_who_is_here import PeopleCase
from notifications.models import Notification
from orchestration.models import Turn
from workflows.models import WorkflowApprovalRecord

NO_ACCESS = (403, {"error": "You don't have access to this room"})
NOT_CHECKED = (503, {"error": "Could not check this room. Try again."})
OUT = (200, {"status": "out"})
ONLY_YOU = " Only you and Kazi are here now. Kazi answers every message."


class LeaveCase(PeopleCase):
    def _ask(self, method, name, by, *args):
        self.client.force_login(by)
        with self.captureOnCommitCallbacks(execute=True):
            answer = getattr(self.client, method)(reverse(f"chatbot:{name}", args=args))
        return answer.status_code, answer.json()

    def _leave(self, room, by):
        return self._ask("post", "room-leave", by, room.pk)

    def _remove(self, room, by, person):
        return self._ask("delete", "room-person", by, room.pk, getattr(person, "pk", person))

    def _turn(self, room, person, state="queued"):
        turn = Turn.objects.create(room=room, user=person, state=state)
        if state == "paused":
            WorkflowApprovalRecord.objects.create(
                kind=room_people.AGENT_LOOP_APPROVAL_KIND, room_id=room.pk, requested_by=person, status="pending",
            )
        return turn

    def _words(self, room):
        return [text for text, *_ in self._lines(room)]


class WhoMayGoTests(LeaveCase):
    def test_anyone_may_leave_and_the_oldest_place_owns_the_room(self):
        room = self._room(self.amina, self.brian, self.dan)
        self.assertEqual(self._leave(room, self.amina), OUT)
        self.assertEqual(self._names(room), ["brian", "dan"])
        self.assertEqual(self._remove(room, self.brian, self.dan), OUT)
        self.assertEqual(self._names(room), ["brian"])

    def test_only_the_owner_removes_someone(self):
        room = self._room(self.amina, self.brian, self.dan)
        self.assertEqual(self._remove(room, self.brian, self.dan), (403, {"error": "Only the owner can remove someone."}))
        self.assertEqual(self._remove(room, self.brian, self.amina), (403, {"error": "Only the owner can remove someone."}))
        self.assertEqual(self._names(room), ["amina", "brian", "dan"])

    def test_someone_outside_learns_nothing(self):
        room = self._room(self.amina, self.brian)
        for place in (room, Chatroom(pk=999_999)):
            self.assertEqual(self._leave(place, self.dan), NO_ACCESS)
            for person in (self.brian, self.dan, 999_999):
                self.assertEqual(self._remove(place, self.dan, person), NO_ACCESS)
        self.assertEqual((self._names(room), room.chats.count()), (["amina", "brian"], 0))

    def test_kazi_and_people_who_are_not_there_cannot_be_removed(self):
        room = self._room(self.amina, self.brian)
        for person in (get_kazi_member().User, self.dan, 999_999):
            self.assertEqual(self._remove(room, self.amina, person), (404, {"error": "They are not in this room."}))
        self.assertTrue(room.participants.filter(pk=get_kazi_member().pk).exists())

    def test_the_last_person_stays(self):
        self._person("off", is_active=False)
        for others in ((), ("off",)):  # an account that is off cannot open the room again
            room = self._room(self.amina)
            for name in others:
                room.participants.add(self._seat(room_people.get_user_model().objects.get(username=name)))
            for asked in (self._leave(room, self.amina), self._remove(room, self.amina, self.amina)):
                self.assertEqual(asked, (409, {"error": "You are the last person here."}))
            self.assertEqual((self._names(room), room.chats.count()), (["amina"], 0))

    def test_every_place_of_the_person_goes(self):
        room = self._room(self.amina, self.brian)
        room.participants.add(Member.objects.create(User=self.brian))
        self.assertEqual(self._remove(room, self.amina, self.brian), OUT)
        self.assertFalse(room.participants.filter(User=self.brian).exists())


class WhatIsSaidTests(LeaveCase):
    def test_the_line_says_what_stopped_and_nothing_else(self):
        for turns, said in (
            ((), ""),
            (("queued",), " Work Kazi was doing for brian here has stopped."),
            (("running", "queued"), " Work Kazi was doing for brian here has stopped."),
            (("paused",), " 1 waiting approval was cancelled."),
            (("running", "paused"), " Work Kazi was doing for brian here has stopped, and 1 waiting approval was cancelled."),
        ):
            with self.subTest(turns=turns):
                room = self._room(self.amina, self.brian, self.dan)
                for state in turns:
                    self._turn(room, self.brian, state)
                self._turn(room, self.dan)  # someone else's work is not named
                self.assertEqual(self._leave(room, self.brian), OUT)
                self.assertEqual(self._words(room), [f"brian left the room.{said}"])

    def test_the_line_says_who_removed_them_and_that_one_person_is_left(self):
        for kazi, last in ((True, ONLY_YOU), (False, "")):
            room = self._room(self.amina, self.brian, kazi=kazi)
            self.assertEqual(self._remove(room, self.amina, self.brian), OUT)
            self.assertEqual(self._words(room), [f"amina removed brian from the room.{last}"])

    def test_the_line_tells_the_open_pages_that_the_people_changed(self):
        room = self._room(self.amina, self.brian, self.dan)
        with patch.object(room_people, "broadcast_kazi_message") as sent:
            self._leave(room, self.dan)
        [call] = sent.call_args_list
        self.assertEqual((call.args[0], call.args[2], call.kwargs), (room, "dan left the room.", {"origin": "people"}))

    def test_a_removed_person_is_told_once_and_someone_who_leaves_is_not(self):
        room = self._room(self.amina, self.brian, self.dan)
        self._leave(room, self.dan)
        self.assertEqual(Notification.objects.count(), 0)
        self._remove(room, self.amina, self.brian)
        [told] = Notification.objects.all()
        self.assertEqual((told.user, told.title, told.body, told.related_room), (
            self.brian, "amina removed you from a room", "", None,
        ))

    def test_a_line_that_cannot_be_saved_keeps_nobody_in_the_room(self):
        room = self._room(self.amina, self.brian)
        with patch.object(room_people, "persist_kazi_message", side_effect=DatabaseError("down")):
            self.assertEqual(self._remove(room, self.amina, self.brian), OUT)
        self.assertEqual((self._names(room), room.chats.count()), (["amina"], 0))


class WhatStopsTests(LeaveCase):
    def _leaving(self, room, by, person):
        self.client.force_login(by)
        answer = self.client.get(reverse("chatbot:room-people", args=[room.pk]), {"leaving": getattr(person, "pk", person)})
        self.assertEqual(answer.status_code, 200)
        return answer.json()["leaving"]

    def test_the_windows_are_told_only_what_is_true_now(self):
        room = self._room(self.amina, self.brian, self.dan)
        nothing = {"working": False, "approvals": 0, "next_owner": None}
        self.assertEqual(self._leaving(room, self.amina, self.brian), nothing)
        self.assertEqual(self._leaving(room, self.amina, self.amina), {**nothing, "next_owner": "brian"})
        self._turn(room, self.brian, "paused")
        self.assertEqual(self._leaving(room, self.amina, self.brian), {**nothing, "approvals": 1})
        self._turn(room, self.brian, "queued")
        self.assertEqual(self._leaving(room, self.brian, self.brian), {**nothing, "working": True, "approvals": 1})
        self.assertEqual(self._leaving(room, self.dan, self.dan), nothing)

    def test_nobody_else_is_told_what_kazi_does_for_someone(self):
        room = self._room(self.amina, self.brian, self.dan)
        self._turn(room, self.brian)
        for person in (self.brian, self.amina, 999_999, "x"):
            self.assertIsNone(self._leaving(room, self.dan, person))
        self.assertIsNone(self._leaving(self._room(self.amina), self.amina, self.amina))  # the last person stays

    def test_when_it_cannot_be_read_the_people_still_show(self):
        room = self._room(self.amina, self.brian)
        with patch.object(people_api, "work_in", side_effect=DatabaseError("down")):
            self.assertIsNone(self._leaving(room, self.amina, self.brian))

    def test_when_the_work_cannot_be_stopped_nobody_goes_and_nothing_is_sent(self):
        room = self._room(self.amina, self.brian)
        turn = self._turn(room, self.brian)
        with patch.object(room_people, "transition", return_value=False), \
                patch.object(room_people, "broadcast_kazi_message") as sent:
            self.assertEqual(self._remove(room, self.amina, self.brian), NOT_CHECKED)
        turn.refresh_from_db()
        self.assertEqual((self._names(room), turn.state, room.chats.count()), (["amina", "brian"], "queued", 0))
        self.assertEqual((sent.call_count, Notification.objects.count()), (0, 0))

    def test_who_comes_back_owns_nothing_and_has_no_old_work(self):
        room = self._room(self.amina, self.brian)
        turn = self._turn(room, self.amina, "paused")
        self.assertEqual(self._leave(room, self.amina), OUT)
        self.assertEqual(self._add(room, "amina", by=self.brian).status_code, 200)
        turn.refresh_from_db()
        self.assertEqual((self._names(room), turn.state), (["brian", "amina"], "cancelled"))
        self.assertEqual(list(WorkflowApprovalRecord.objects.values_list("status", flat=True)), ["cancelled"])


@needs_row_locks
class AtTheSameMomentTests(PeopleOutCase):
    def test_when_both_leave_at_once_one_stays(self):
        both = threading.Barrier(2, timeout=10)
        real = room_people.hold_rooms
        first = threading.local()

        def together(room_ids):  # both are at the room's row before either has it
            if not getattr(first, "met", False):
                first.met = True
                both.wait()
            return real(room_ids)

        def leave(user):
            return lambda: room_people.take_out(Chatroom.objects.get(pk=self.team.pk), user, user.pk)

        with patch.object(room_people, "hold_rooms", together):
            finish = [self._start(leave(user))[0] for user in (self.user, self.other)]
            results = [end() for end in finish]
        self.assertEqual(sorted(results), ["last", "out"])
        self.assertEqual(len(room_people.people_of(self.team.pk)), 1)
