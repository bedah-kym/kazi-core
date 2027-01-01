"""Leaving a room, and the owner removing someone (#608). The rows, the signal and the addresses are real."""
import threading
from datetime import timedelta
from unittest.mock import AsyncMock, Mock, patch

from django.contrib.auth import get_user_model
from django.db import DatabaseError
from django.test import SimpleTestCase
from django.urls import reverse
from django.utils import timezone

from chatbot import people_api, room_people
from chatbot.kazi_messages import get_kazi_member
from chatbot.models import Chatroom, Member
from chatbot.test_people_out import PeopleOutCase, needs_row_locks
from chatbot.test_who_is_here import PeopleCase, PeoplePartTests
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

    def _turn(self, room, person, state="queued", approval=True):
        turn = Turn.objects.create(room=room, user=person, state=state)
        if state == "paused" and approval:
            WorkflowApprovalRecord.objects.create(
                kind=room_people.AGENT_LOOP_APPROVAL_KIND, room_id=room.pk, requested_by=person, status="pending", turn=turn,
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

    def test_the_line_leaves_out_what_was_settled_a_moment_before(self):
        real = room_people.hold_seats
        for state, settle, said in (
            # A "yes" that was given just before: the approval is used, so it was not cancelled.
            ("running", lambda turn: WorkflowApprovalRecord.objects.update(status="approved"),
             " Work Kazi was doing for brian here has stopped."),
            # An answer that is being saved: it is not stopped.
            ("running", lambda turn: (WorkflowApprovalRecord.objects.update(status="approved"),
                                      Turn.objects.filter(pk=turn.pk).update(state="committing")), ""),
        ):
            with self.subTest(said=said):
                room = self._room(self.amina, self.brian, self.dan)
                WorkflowApprovalRecord.objects.all().delete()
                self._turn(room, self.brian, "paused")
                turn = Turn.objects.get(room=room)
                Turn.objects.filter(pk=turn.pk).update(state=state)

                def settled_first(*args):
                    real(*args)
                    settle(turn)

                with patch.object(room_people, "hold_seats", settled_first):
                    self.assertEqual(self._remove(room, self.amina, self.brian), OUT)
                self.assertEqual(self._words(room), [f"amina removed brian from the room.{said}"])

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

    def test_open_pages_learn_that_someone_went_also_without_a_line(self):
        room = self._room(self.amina, self.brian, self.dan)
        for name, go in (
            ("brian", lambda: self._remove(room, self.amina, self.brian)), ("dan", lambda: self._leave(room, self.dan)),
        ):
            layer = Mock(group_send=AsyncMock())
            with patch.object(room_people, "persist_kazi_message", side_effect=DatabaseError("down")), \
                    patch("chatbot.room_people.get_channel_layer", return_value=layer):
                self.assertEqual(go(), OUT)
            self.assertIn((f"chat_{room.pk}", {
                "type": "presence_update", "user": name, "status": "offline", "last_seen": None, "kind": "human",
            }), [call.args for call in layer.group_send.await_args_list])


class WhatStopsTests(LeaveCase):
    def test_leaving_is_offered_while_someone_else_can_open_the_room(self):
        off = self._person("off", is_active=False)
        for people, offered in (((self.amina,), False), ((self.amina, off), False), ((self.amina, self.brian), True)):
            room = self._room(*people)
            self.client.force_login(self.amina)
            answer = self.client.get(reverse("chatbot:room-people", args=[room.pk])).json()
            page = self.client.get(reverse("chatbot:bot-home", args=[room.pk])).content.decode()
            item = page[page.index('id="leaveRoomItem"'):].split(">")[0]
            self.assertEqual((answer["room"]["can_leave"], "hidden" not in item), (offered, offered))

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

    def test_an_approval_that_ran_out_does_not_wait_and_is_not_work(self):
        room = self._room(self.amina, self.brian, self.dan)
        self._turn(room, self.brian, "paused")
        WorkflowApprovalRecord.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(self._leaving(room, self.brian, self.brian), {"working": False, "approvals": 0, "next_owner": None})
        self.assertEqual(self._leave(room, self.brian), OUT)
        self.assertEqual(self._words(room), ["brian left the room."])
        self.assertEqual(list(WorkflowApprovalRecord.objects.values_list("status", flat=True)), ["cancelled"])

    def test_a_pause_that_asks_for_nothing_is_work(self):
        room = self._room(self.amina, self.brian, self.dan)
        self._turn(room, self.brian, "paused", approval=False)
        self.assertEqual(self._leaving(room, self.brian, self.brian), {"working": True, "approvals": 0, "next_owner": None})
        self.assertEqual(self._leave(room, self.brian), OUT)
        self.assertEqual(self._words(room), ["brian left the room. Work Kazi was doing for brian here has stopped."])

    def test_an_old_approval_does_not_hide_a_later_pause(self):
        room = self._room(self.amina, self.brian, self.dan)
        old = self._turn(room, self.brian, "paused")
        Turn.objects.filter(pk=old.pk).update(state="expired")
        WorkflowApprovalRecord.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
        self._turn(room, self.brian, "paused", approval=False)
        self.assertEqual(self._leaving(room, self.brian, self.brian), {"working": True, "approvals": 0, "next_owner": None})
        self.assertEqual(self._leave(room, self.brian), OUT)
        self.assertEqual(self._words(room), ["brian left the room. Work Kazi was doing for brian here has stopped."])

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


class WindowTests(SimpleTestCase):
    """The two windows of the shipped js/rooms/people.js."""

    SETUP = """
        const window_ = (name) => page.views[1].all().find((one) => one.id === `${name}-1`);
        const button = (box, words) => box.querySelectorAll('button').find((one) => one.textContent === words);
        const team = (...more) => ({ people: more, room: { can_leave: more.length > 1 } });
        const amina = person('amina', { id: 1, owner: true, you: true }), brian = person('brian', { id: 2 });
        const says_ = (box) => [box.querySelector('h2').textContent, ...box.querySelectorAll('li').map((one) => one.textContent), box.querySelector('.what-stops-after').textContent];
        const removeButtons = () => tab.querySelectorAll('button').filter((one) => one.textContent === 'Remove from room');
        const leaveButton = () => button(tab, 'Leave room');
        const openWindow = async (name, leaving) => {
            window_(name).showModal();
            await settle();
            const waits = window_(name).querySelectorAll('button').find((one) => one.className.includes('is-danger')).disabled;
            const url = page.asked[0].url;
            await answer({ leaving });
            return [waits, url.split('/rooms/1/')[1]];
        };
    """

    def _run(self, scenario):
        return PeoplePartTests._run(self, self.SETUP + scenario)

    START = PeoplePartTests.START

    def test_the_leave_window_lists_what_is_true_now(self):
        quiet, busy, asked = self._run("""
            await answer(team(amina, brian));
            const nothing = { working: false, approvals: 0, next_owner: null };
            const asked = await openWindow('leave', nothing);
            const quiet = says_(window_('leave'));
            await openWindow('leave', { working: true, approvals: 2, next_owner: 'brian' });
            const busy = says_(window_('leave'));
            const again = await openWindow('leave', nothing);
            return [quiet, busy, [asked, again]];""")
        stay = "Your messages and shared notes stay, with your name."
        back = "To come back, someone in the room has to add you."
        self.assertEqual(asked, [[True, "people/?leaving=1"]] * 2)
        self.assertEqual(quiet, ["Leave this room?", stay, back])
        self.assertEqual(busy, [
            "Leave this room?", "Work Kazi is doing for you here stops.", "Your 2 waiting approvals here are cancelled.",
            stay, "brian becomes the owner.", back,
        ])

    def test_the_remove_window_is_about_the_person_that_was_chosen(self):
        asked, said, sent = self._run("""
            await answer(team(amina, brian, person('dan', { id: 3 })));
            tab.querySelectorAll('button').filter((one) => one.textContent === 'Remove from room')[1].fire('click');
            const asked = await openWindow('remove', { working: true, approvals: 1, next_owner: null });
            const words = says_(window_('remove'));
            button(window_('remove'), 'Remove dan').fire('click');
            await settle();
            return [asked, words, page.asked.map(({ url }) => url.split('/rooms/1/')[1])];""")
        self.assertEqual(asked, [True, "people/?leaving=3"])
        self.assertEqual(said, [
            "Remove dan?", "dan can no longer open this room.",
            "Work Kazi is doing for dan here stops, and 1 waiting approval is cancelled.",
            "dan's messages and shared notes stay, with dan's name.", "Everyone in the room sees that you removed dan.",
        ])
        self.assertEqual(sent, ["people/3/"])

    def test_only_the_owner_has_a_menu_on_the_others(self):
        self.assertEqual(self._run("""
            const menus = () => tab.querySelectorAll('.person-more').map((one) => one.attrs['aria-label']);
            await answer(team(amina, brian));
            const owner = menus();
            page.host.hear('1', 'message.created', { message: { about: 'people' } });
            await answer(team({ ...amina, you: false }, { ...brian, you: true }));
            return [owner, menus()];"""), [["More about brian"], []])

    def test_leave_is_offered_only_when_someone_else_stays(self):
        self.assertEqual(self._run("""
            const before = leaveButton().hidden;
            await answer(team(amina, brian));
            const two = leaveButton().hidden;
            page.host.hear('1', 'message.created', { message: { about: 'people' } });
            await answer(team(amina));
            return [before, two, leaveButton().hidden];"""), [True, False, True])

    def test_an_open_menu_stays_when_someone_comes_online(self):
        self.assertEqual(self._run("""
            await answer(team(amina, brian));
            const [menu] = tab.querySelectorAll('.menu');
            says('brian', 'offline');
            page.host.hear('1', 'message.created', { message: { about: 'people' } });
            await answer(team(amina, brian, person('dan', { id: 3 })));
            return [tab.querySelectorAll('.menu')[0] === menu, menu.parentElement.parentElement?.className, tab.querySelectorAll('.person-row').length];"""),
                         [True, "people-rows", 3])

    def test_after_leaving_the_page_goes_on_whatever_comes_first(self):
        for first in ("answer", "close"):
            with self.subTest(first=first):
                self.assertEqual(self._run("""
                    await answer(team(amina, brian));
                    await openWindow('leave', null);
                    button(window_('leave'), 'Leave room').fire('click');
                    await settle();
                    if (%s) await answer({ status: 'out' });
                    page.host.close('1');
                    await settle();
                    return [page.left, page.errors];""" % ("true" if first == "answer" else "false")), [["1"], []])

    def test_a_second_try_that_fails_does_not_keep_the_page_there(self):
        self.assertEqual(self._run("""
            await answer(team(amina, brian));
            await openWindow('leave', null);
            const box = window_('leave'), sure = button(box, 'Leave room');
            sure.fire('click'); // its answer is still to come
            await settle();
            box.close(); box.showModal();
            await settle();
            await answer({ leaving: null }, 1);
            sure.fire('click');
            await settle();
            page.asked.splice(1, 1)[0].refuse({ error: "You don't have access to this room" });
            await settle();
            page.host.close('1');
            await settle();
            return page.left;"""), ["1"])

    def test_the_list_is_read_again_when_someone_who_is_away_goes_offline_once_more(self):
        self.assertEqual(self._run("""
            await answer(team(amina, brian));
            says('brian', 'offline');
            const first = page.asked.length;
            says('brian', 'offline'); // how the server tells of someone who went, when no line could be saved
            return [first, page.asked.length];"""), [0, 1])

    def test_the_list_is_read_again_also_when_who_went_was_online(self):
        self.assertEqual(self._run("""
            await answer(team(amina, brian));
            says('brian', 'online');
            page.host.hear('1', 'presence', { user: 'brian', status: 'offline', last_seen: '2026-12-31T10:00:00Z' });
            const closed = page.asked.length;
            says('brian', 'online');
            page.host.hear('1', 'presence', { user: 'brian', status: 'offline', last_seen: null });
            return [closed, page.asked.length];"""), [0, 1])

    def test_being_removed_does_not_send_the_page_away(self):
        self.assertEqual(self._run("""
            await answer(team(amina, brian));
            page.host.close('1');
            await settle();
            return page.left;"""), [])

    def test_a_refusal_is_said_in_the_window_and_the_button_works_again(self):
        self.assertEqual(self._run("""
            await answer(team(amina, brian));
            await openWindow('leave', null);
            const sure = button(window_('leave'), 'Leave room');
            sure.fire('click');
            const off = sure.disabled;
            await settle();
            page.asked.splice(0, 1)[0].refuse({ error: 'You are the last person here.' });
            await settle();
            const why = window_('leave').querySelector('.what-stops-problem').textContent;
            page.host.close('1');
            return [off, why, sure.disabled, page.left];"""), [True, "You are the last person here.", False, []])

    def test_what_stops_for_one_person_is_not_shown_for_the_next(self):
        self.assertEqual(self._run("""
            await answer(team(amina, brian, person('dan', { id: 3 })));
            const box = window_('remove');
            removeButtons()[0].fire('click'); box.showModal(); await settle(); box.close();
            removeButtons()[1].fire('click'); box.showModal(); await settle();
            await answer({ leaving: { working: true, approvals: 0, next_owner: null } }, 0); // brian's, late
            const late = [says_(box)[1], button(box, 'Remove dan').disabled];
            await answer({ leaving: { working: false, approvals: 1, next_owner: null } });
            return [late, says_(box).slice(0, 3), button(box, 'Remove dan').disabled];"""),
                         [["Checking what stops...", True],
                          ["Remove dan?", "dan can no longer open this room.", "For dan, 1 waiting approval is cancelled."], False])

    def test_after_a_removal_the_keyboard_is_on_add_someone(self):
        self.assertEqual(self._run("""
            await answer(team(amina, brian, person('dan', { id: 3 })));
            removeButtons()[0].fire('click');
            await openWindow('remove', null);
            button(window_('remove'), 'Remove brian').fire('click');
            await settle();
            await answer({ status: 'out' });
            return [window_('remove').open, page.focused()?.attrs['aria-label'], page.notices];"""), [False, "Add someone", []])

    def test_a_window_that_was_closed_meanwhile_leaves_the_keyboard_alone_and_a_refusal_is_still_said(self):
        done, refused = self._run("""
            await answer(team(amina, brian, person('dan', { id: 3 })));
            const send = async () => {
                removeButtons()[0].fire('click');
                await openWindow('remove', null);
                button(window_('remove'), 'Remove brian').fire('click');
                window_('remove').close();
                await settle();
            };
            await send();
            await answer({ status: 'out' });
            while (page.asked.length) await answer(team(amina, brian, person('dan', { id: 3 })));
            const done = [page.focused()?.textContent ?? null, page.notices.map(({ text }) => text)];
            await send();
            page.asked.splice(0, 1)[0].refuse({ error: 'Only the owner can remove someone.' });
            await settle();
            return [done, [page.focused()?.textContent ?? null, page.notices.map(({ text }) => text)]];""")
        self.assertEqual(done, [None, []])
        self.assertEqual(refused, [None, ["Only the owner can remove someone."]])

    def test_stay_cannot_be_chosen_once_the_person_is_leaving(self):
        self.assertEqual(self._run("""
            await answer(team(amina, brian));
            await openWindow('leave', null);
            const stay = button(window_('leave'), 'Stay'), seen = [stay.disabled];
            button(window_('leave'), 'Leave room').fire('click');
            await settle();
            seen.push(stay.disabled);
            page.asked.splice(0, 1)[0].refuse({ error: 'You are the last person here.' });
            await settle();
            return [...seen, stay.disabled];"""), [False, True, False])

    def test_a_window_that_is_open_when_the_room_closes_is_closed_first(self):
        self.assertEqual(self._run("""
            await answer(team(amina, brian));
            await openWindow('leave', null);
            const box = window_('leave'), before = box.open;
            page.host.close('1');
            return [before, box.open, box.closedOnPage];"""), [True, False, True])

    def test_what_stops_is_a_list_inside_the_place_that_is_read_out(self):
        self.assertEqual(self._run("""
            await answer(team(amina, brian));
            await openWindow('leave', null);
            const list = window_('leave').querySelector('.what-stops');
            return [list.tag, list.attrs.role ?? null, list.parentElement.attrs.role ?? null];"""), ["ul", None, "status"])


@needs_row_locks
class AtTheSameMomentTests(PeopleOutCase):
    def _all_leave(self, people):
        everyone = threading.Barrier(len(people), timeout=10)
        real = room_people.hold_rooms
        first = threading.local()

        def together(room_ids):  # all are at the room's row before any of them has it
            if not getattr(first, "met", False):
                first.met = True
                everyone.wait()
            return real(room_ids)

        def leave(user):
            return lambda: room_people.take_out(Chatroom.objects.get(pk=self.team.pk), user, user.pk)

        with patch.object(room_people, "hold_rooms", together):
            finish = [self._start(leave(user))[0] for user in people]
            return sorted(end() for end in finish)

    def test_when_both_leave_at_once_one_stays(self):
        self.assertEqual(self._all_leave([self.user, self.other]), ["last", "out"])
        self.assertEqual(len(room_people.people_of(self.team.pk)), 1)

    def test_when_twenty_leave_at_once_one_stays(self):
        more = [get_user_model().objects.create_user(f"guest-{n}") for n in range(18)]
        self.team.participants.add(*(Member.objects.get_or_create(User=user)[0] for user in more))
        self.assertEqual(self._all_leave([self.user, self.other, *more]), ["last"] + ["out"] * 19)
        self.assertEqual(len(room_people.people_of(self.team.pk)), 1)
