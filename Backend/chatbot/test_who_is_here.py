"""Who is in a room, who owns it, and what happens when someone is added (#608)."""
import json
import threading
from datetime import datetime, timezone as dt_timezone
from unittest import skipUnless
from unittest.mock import AsyncMock, Mock, patch

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import DatabaseError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.models.query import QuerySet
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.urls import reverse

from chatbot import room_people, tasks, views
from chatbot.consumers import ChatConsumer
from chatbot.history import decrypt_stored
from chatbot.kazi_messages import KaziMessageError, get_kazi_member, persist_kazi_message
from chatbot.models import Chatroom, Member, Message
from chatbot.stream_schema import validate_frame
from chatbot.test_people_out import PeopleOutCase, needs_row_locks
from chatbot.test_room_modules import HERE, JS
from chatbot.test_today_page_v2 import _require_node
from notifications.models import Notification
from tests.turn_store_node import run_node

User = get_user_model()
NOBODY = {"status": "error", "message": "No one can be added with that name or email."}


class PeopleCase(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.amina, self.brian, self.dan = (self._person(name) for name in ("amina", "brian", "dan"))

    def _person(self, name, **fields):
        return User.objects.create_user(name, fields.pop("email", f"{name}@example.com"), "fake-pass", **fields)

    def _seat(self, person):
        return Member.objects.filter(User=person).first() or Member.objects.create(User=person)

    def _room(self, *people, kazi=True):
        room = Chatroom.objects.create()
        for person in people:
            room.participants.add(self._seat(person))
        if kazi:
            room.participants.add(get_kazi_member())
        return room

    def _add(self, room, who, by=None):
        self.client.force_login(by or self.amina)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse("chatbot:invite_user"), {"room_id": room.pk, "email": who})

    def _names(self, room):
        return [person.username for person in room_people.people_of(room.pk)]

    def _stored(self, room):
        return list(Message.objects.filter(chatroom=room).select_related("member__User").order_by("pk"))

    def _lines(self, room):
        return [decrypt_stored(room, line) for line in room.chats.order_by("pk")]


class OwnerTests(PeopleCase):
    def _owner(self, room):
        owner = room_people.owner_of(room.pk)
        return owner and owner.username

    def test_who_has_been_in_the_room_longest_owns_it(self):
        room = Chatroom.objects.create()
        room.participants.add(get_kazi_member())
        self.assertIsNone(self._owner(room))
        for person in (self.brian, self.amina, self.dan):  # not the order the accounts were made in
            room.participants.add(self._seat(person))
        self.assertEqual(self._owner(room), "brian")
        room.participants.remove(self._seat(self.brian))
        self.assertEqual(self._owner(room), "amina")
        room.participants.add(self._seat(self.brian))
        self.assertEqual((self._owner(room), self._names(room)), ("amina", ["amina", "dan", "brian"]))

    def test_an_account_that_is_off_owns_nothing_until_it_is_on_again(self):
        room = self._room(self.amina, self.brian)
        for active, names in ((False, ["brian"]), (True, ["amina", "brian"])):
            self.amina.is_active = active
            self.amina.save()
            self.assertEqual(self._names(room), names)

    def test_two_places_of_one_person_count_once_from_the_older_one(self):
        room = self._room(self.amina, self.brian)
        second = Member.objects.create(User=self.amina)
        room.participants.add(second)
        self.assertEqual(self._names(room), ["amina", "brian"])
        room.participants.remove(self._seat(self.amina))
        self.assertEqual(self._names(room), ["brian", "amina"])


class WhoCanBeAddedTests(PeopleCase):
    def test_a_name_or_an_email_adds_that_person(self):
        for who in ("dan", "dan@example.com", " DAN@Example.com "):
            room = self._room(self.amina, self.brian)
            answer = self._add(room, who)
            self.assertEqual((answer.status_code, answer.json()), (200, {"status": "success", "message": "Added dan"}))
            self.assertEqual(self._names(room), ["amina", "brian", "dan"])

    def test_everyone_who_cannot_be_added_gets_the_same_answer(self):
        self._person("gone", is_active=False)
        self._person("one", email="same@example.com")
        self._person("two", email="Same@example.com", is_active=False)
        self._person("dan@example.com", email="other@example.com")
        room = self._room(self.amina, self.brian)
        for who in ("nobody", "nobody@example.com", "gone", "gone@example.com", "same@example.com", "dan@example.com", "da"):
            with self.subTest(who=who):
                answer = self._add(room, who)
                self.assertEqual((answer.status_code, answer.json()), (404, NOBODY))
        self.assertEqual(self._names(room), ["amina", "brian"])

    def test_someone_who_is_there_is_not_added_again(self):
        room = self._room(self.amina, self.brian)
        for who, name in (("brian", "brian"), ("amina@example.com", "amina")):
            self.assertEqual(self._add(room, who).json(), {"status": "info", "message": f"{name} is already here."})
        self.assertEqual((room.chats.count(), Notification.objects.count()), (0, 0))

    def test_the_tries_of_one_person_are_limited(self):
        room = self._room(self.amina, self.brian)
        codes = [self._add(room, "nobody").status_code for _ in range(room_people.ADD_TRIES_AN_HOUR + 1)]
        self.assertEqual(codes, [404] * room_people.ADD_TRIES_AN_HOUR + [429])
        self.assertEqual(self._add(room, "dan").status_code, 429)
        self.assertEqual(self._names(room), ["amina", "brian"])
        self.assertEqual(self._add(room, "dan", by=self.brian).status_code, 200)

    def test_nobody_is_added_when_the_tries_cannot_be_counted(self):
        room = self._room(self.amina, self.brian)
        ways = {
            "the cache raises": {"add": {"side_effect": ConnectionError}},
            "the cache answers nothing": {"add": {"return_value": None}, "incr": {"return_value": None}},
            "the count is gone": {"add": {"return_value": False}, "incr": {"return_value": None}},
        }
        for name, broken in ways.items():
            with self.subTest(name), patch.multiple(
                room_people.cache, **{method: Mock(**how) for method, how in broken.items()},
            ):
                answer = self._add(room, "dan")
            self.assertEqual((answer.status_code, answer.json()["message"]), (500, "Could not check this room. Try again."))
        self.assertEqual(self._names(room), ["amina", "brian"])


class WhichRoomsTests(PeopleCase):
    def test_a_private_chat_with_kazi_stays_closed(self):
        room = self._room(self.amina)
        self.assertEqual(self._add(room, "dan").json()["message"], "Invites are disabled in AI-only rooms")
        self.assertEqual((self._names(room), Chatroom.objects.get(pk=room.pk).has_been_shared), (["amina"], False))

    def test_a_room_that_had_other_people_can_get_people_again(self):
        room = self._room(self.amina, self.brian)
        room.participants.remove(self._seat(self.brian))
        self.assertEqual(self._names(room), ["amina"])
        self.assertEqual(self._add(room, "dan").status_code, 200)
        self.assertEqual(self._names(room), ["amina", "dan"])

    def test_a_room_filled_by_an_older_version_counts_when_someone_goes(self):
        for go in (lambda room: room.participants.remove(self._seat(self.brian)), lambda room: self._seat(self.brian).delete()):
            room = self._room(self.amina, self.brian)
            Chatroom.objects.filter(pk=room.pk).update(has_been_shared=False)
            go(room)
            self.assertTrue(Chatroom.objects.get(pk=room.pk).has_been_shared)

    def test_a_room_an_older_version_is_filling_shows_its_people(self):
        room = self._room(self.amina, self.brian)
        Chatroom.objects.filter(pk=room.pk).update(has_been_shared=False)
        self.client.force_login(self.amina)
        address = reverse("chatbot:room-people", args=[room.pk])
        self.assertTrue(self.client.get(address).json()["room"]["shared"])
        alone = self._room(self.amina)
        alone.participants.through.objects.create(chatroom=alone, member=Member.objects.create(User=self.amina))
        self.assertFalse(self.client.get(reverse("chatbot:room-people", args=[alone.pk])).json()["room"]["shared"])

    def test_a_room_without_a_key_stays_shared_after_an_add(self):
        room = self._room(self.amina, self.brian)
        Chatroom.objects.filter(pk=room.pk).update(has_been_shared=False, encryption_key="")
        room = Chatroom.objects.get(pk=room.pk)
        self.assertEqual(room_people.add_person(room, self.amina, self.dan), "added")
        saved = Chatroom.objects.get(pk=room.pk)
        self.assertEqual((saved.has_been_shared, [line[0] for line in self._lines(saved)]),
                         (True, ["amina added dan. dan can read everything here."]))

    def test_two_places_of_one_person_do_not_make_a_shared_room(self):
        room = self._room(self.amina)
        room.participants.add(Member.objects.create(User=self.amina))
        self.assertFalse(Chatroom.objects.get(pk=room.pk).has_been_shared)

    def test_kazi_does_not_join_a_room_people_had_without_it(self):
        get_kazi_member()
        Chatroom.objects.all().delete()  # the first room everyone gets with their account
        room = self._room(self.amina, self.brian, kazi=False)
        room.participants.remove(self._seat(self.brian))
        self.assertEqual(views._ensure_default_room(self.amina), room)
        self.assertEqual([member.User.username for member in room.participants.all()], ["amina"])
        alone = self._room(self.dan, kazi=False)
        views._ensure_default_room(self.dan)
        self.assertTrue(alone.participants.filter(User__username="kazi").exists())

    def test_only_someone_in_the_room_adds(self):
        room = self._room(self.amina, self.brian)
        self.assertEqual(self._add(room, "dan", by=self.dan).status_code, 403)
        self.assertEqual(self._names(room), ["amina", "brian"])

    def test_someone_taken_out_at_that_moment_adds_nobody(self):
        room = self._room(self.amina, self.brian)
        find = room_people.find_person

        def taken_out_meanwhile(who):
            room.participants.remove(self._seat(self.amina))
            return find(who)

        with patch.object(room_people, "find_person", taken_out_meanwhile):
            self.assertEqual(self._add(room, "dan").status_code, 403)
        self.assertEqual((self._names(room), room.chats.count()), (["brian"], 0))


class AfterAnAddTests(PeopleCase):
    def test_a_line_says_who_added_whom_and_the_person_is_told(self):
        room = self._room(self.amina, self.brian)
        sent = []
        with patch("chatbot.kazi_messages.send_group_sync", lambda layer, group, event, **_: sent.append((group, event))):
            self._add(room, "dan")
        line = "amina added dan. dan can read everything here."
        (content, payload), = self._lines(room)
        self.assertEqual((content, payload["origin"]), (line, "people"))
        self.assertEqual([(group, event["v2"][0]["message"]["content"]) for group, event in sent], [(f"chat_{room.pk}", line)])
        told = Notification.objects.get()
        self.assertEqual((told.user, told.title, told.body, told.related_room), (self.dan, "amina added you to a room", "", room))

    def test_the_line_says_what_it_is_about_live_and_after_a_reload(self):
        room = self._room(self.amina, self.brian)
        layer = Mock(group_send=AsyncMock())
        with patch("chatbot.kazi_messages.get_channel_layer", return_value=layer):
            self._add(room, "dan")
            persist_kazi_message(room, content="Time to call", origin="reminder")
        live = [frame["message"] for call in layer.group_send.await_args_list for frame in call.args[1].get("v2", [])]
        self.assertEqual([(told["content"], told.get("about")) for told in live],
                         [("amina added dan. dan can read everything here.", "people"), ("Time to call", None)])
        consumer = ChatConsumer()
        consumer.decrypt_message = AsyncMock(side_effect=[decrypt_stored(room, line)[1] for line in self._stored(room)])
        again = [async_to_sync(consumer.message_to_json)(line) for line in self._stored(room)]
        self.assertEqual([told.get("about") for told in again], ["people", None])
        self.assertEqual([validate_frame(frame) for call in layer.group_send.await_args_list for frame in call.args[1].get("v2", [])],
                         [[], []])

    def test_someone_is_added_also_when_the_line_cannot_be_saved(self):
        room = self._room(self.amina, self.brian)
        with patch.object(room_people, "persist_kazi_message", side_effect=KaziMessageError):
            self.assertEqual(self._add(room, "dan").status_code, 200)
        self.assertEqual((self._names(room), room.chats.count(), Notification.objects.count()), (["amina", "brian", "dan"], 0, 1))

    def test_open_pages_learn_of_someone_new_also_without_a_line(self):
        room = self._room(self.amina, self.brian)
        layer = Mock(group_send=AsyncMock())
        with patch.object(room_people, "persist_kazi_message", side_effect=KaziMessageError), \
                patch("chatbot.room_people.get_channel_layer", return_value=layer):
            self._add(room, "dan")
        self.assertEqual([call.args for call in layer.group_send.await_args_list], [(f"chat_{room.pk}", {
            "type": "presence_update", "user": "dan", "status": "offline", "last_seen": None, "kind": "human",
        })])

    def test_nobody_is_told_of_an_add_that_was_not_saved(self):
        room = self._room(self.amina, self.brian)
        with patch.object(room_people, "_mark_shared", side_effect=DatabaseError):
            self.assertEqual(self._add(room, "dan").status_code, 500)
        self.assertEqual((self._names(room), room.chats.count(), Notification.objects.count()), (["amina", "brian"], 0, 0))


class PeopleAddressTests(PeopleCase):
    def _ask(self, room, person=None, **query):
        self.client.force_login(person or self.amina)
        return self.client.get(reverse("chatbot:room-people", args=[room.pk]), query)

    def test_it_lists_the_people_and_how_the_room_shows(self):
        room = self._room(self.brian, self.amina, self.dan)
        answer = self._ask(room).json()
        self.assertEqual(
            [(one["name"], one["initials"], one["owner"], one["you"]) for one in answer["people"]],
            [("brian", "B", True, False), ("amina", "A", False, True), ("dan", "D", False, False)],
        )
        shown = answer["room"]
        self.assertEqual((shown["name"], shown["kind"], shown["shared"], shown["is_ai"]), ("brian, dan +1", "Group of 4", True, False))
        self.assertNotIn("earlier", answer)

    def test_someone_who_is_not_there_learns_nothing(self):
        room = self._room(self.amina, self.brian)
        for person, active in ((self.dan, True), (self.brian, False)):
            User.objects.filter(pk=person.pk).update(is_active=active)
            answer = self._ask(room, person)
            self.assertIn(answer.status_code, (401, 403))
            self.assertNotIn("amina", answer.content.decode())

    def test_it_counts_what_someone_new_could_read(self):
        room = self._room(self.amina, self.brian)
        self.assertEqual(self._ask(room, earlier=1).json()["earlier"], {"messages": 0, "since": None})
        first = datetime(2026, 11, 3, 9, 0, tzinfo=dt_timezone.utc)
        for day in (0, 1, 2):
            line = persist_kazi_message(room, content="hello", origin="reminder", broadcast=False)
            Message.objects.filter(pk=line.pk).update(timestamp=first.replace(day=3 + day))
        self.assertEqual(self._ask(room, earlier=1).json()["earlier"], {"messages": 3, "since": first.isoformat()})

    def test_a_count_that_fails_does_not_hide_the_people(self):
        room = self._room(self.amina, self.brian)
        with patch.object(QuerySet, "aggregate", side_effect=DatabaseError):
            answer = self._ask(room, earlier=1)
        self.assertEqual((answer.status_code, answer.json()["earlier"], len(answer.json()["people"])), (200, None, 2))

    def test_people_who_cannot_be_read_are_not_guessed(self):
        room = self._room(self.amina, self.brian)
        with patch("chatbot.people_api.people_of", side_effect=DatabaseError):
            answer = self._ask(room)
        self.assertEqual((answer.status_code, answer.json()), (503, {"error": "Could not check this room. Try again."}))

    def test_a_bigger_room_costs_no_more_queries(self):
        few, many = self._room(self.amina, self.brian), self._room(self.amina, self.brian)
        for number in range(20):
            many.participants.add(self._seat(self._person(f"person{number}")))
        costs = []
        for room in (few, many):
            self._ask(room)
            with self.assertNumQueries(6):
                costs.append(len(self._ask_again(room)["people"]))
        self.assertEqual(costs, [2, 22])

    def _ask_again(self, room):
        return self.client.get(reverse("chatbot:room-people", args=[room.pk])).json()


class PeoplePartTests(SimpleTestCase):
    """The shipped js/rooms/people.js in the shipped room host."""

    START = """
        const person = (name, more) => ({ name, initials: name[0], avatar: '', owner: false, you: false, ...more });
        const both = [person('amina', { owner: true }), person('brian', { you: true })];
        const tab = page.host.aside('1');
        const buttons = () => tab.querySelectorAll('button').filter((one) => !one.hidden);
        const shown = () => tab.querySelectorAll('li').map((row) => row.kids.map((kid) => kid.textContent).join('|'));
        const answer = async (json, at = 0) => { page.asked.splice(at, 1)[0].answer(json); await settle(); };
        const says = (user, status) => page.host.hear('1', 'presence', { user, status });
        page.show('1');
        const said = () => tab.querySelector('.people-said');
        const mounted = [said()?.textContent, buttons().length, page.asked.map(({ url }) => url)];
        while (page.asked.length) await answer({ people: [], room: { name: 'first' } });
        page.sent.length = 0;
        page.host.hear('1', 'presence_snapshot', { presence: [{ user: 'amina', status: 'online' }, { user: 'brian', status: 'online' }] });
        await settle();
    """

    def _run(self, scenario):
        payload = {
            "host": (JS / "room-host.js").read_text(encoding="utf-8"),
            "parts": {"people": (JS / "rooms" / "people.js").read_text(encoding="utf-8")},
            "scenario": self.START + scenario,
        }
        proc = run_node([_require_node(), str(HERE / "room_contract.js")], json.dumps(payload), 60)
        self.assertEqual(proc.returncode, 0, proc.stderr[-1500:])
        return json.loads(proc.stdout)["people"]

    def test_it_shows_who_is_there_who_owns_the_room_and_who_is_online(self):
        before, drawn, away, button, face = self._run("""
            const before = shown();
            await answer({ people: both, room: { name: 'amina' } });
            const drawn = shown(); says('amina', 'offline');
            const [add] = buttons();
            return [before, drawn, shown(), [add.textContent, add.attrs['aria-label'], add.attrs['data-dialog']], page.sent];""")
        self.assertEqual(before, [])
        self.assertEqual(drawn, ["a|amina|Owner|Online", "b|You"])
        self.assertEqual(away, ["a|amina|Owner|Away", "b|You"])
        self.assertEqual(button, ["Add", "Add someone", "inviteUserModal"])
        self.assertEqual(face, [{"through": "1", "chatid": "1", "shown": {"name": "amina"}}])

    def test_a_line_about_people_reads_them_again_and_other_lines_do_not(self):
        asked, urls, now = self._run("""
            await answer({ people: both, room: {} });
            page.host.hear('1', 'message.created', { message: { content: 'hello' } });
            const quiet = page.asked.length;
            page.host.hear('1', 'message.created', { message: { about: 'people' } });
            const asked = [quiet, page.asked.length], urls = page.asked.map(({ url }) => url);
            await answer({ people: [...both, person('dan')], room: {} });
            return [asked, urls, shown()];""")
        self.assertEqual((asked, urls), ([0, 1], ["http://test/chatbot/api/rooms/1/people/"]))
        self.assertEqual(now, ["a|amina|Owner|Online", "b|You", "d|dan|Away"])

    def test_the_older_stream_tells_of_new_people_too(self):
        self.assertEqual(self._run("""
            await answer({ people: both, room: {} });
            page.host.hear('1', 'ai_message_saved', { message: { content: 'hello' } });
            const quiet = page.asked.length;
            page.host.hear('1', 'ai_message_saved', { message: { about: 'people' } });
            return [quiet, page.asked.length];"""), [0, 1])

    def test_news_of_someone_who_is_not_on_the_list_reads_it_again(self):
        self.assertEqual(self._run("""
            await answer({ people: both, room: {} });
            says('amina', 'offline');
            const quiet = page.asked.length;
            says('dan', 'offline');
            const asked = page.asked.length;
            if (asked) await answer({ people: [...both, person('dan')], room: {} });
            says('dan', 'online');
            return [quiet, asked, page.asked.length, shown()[2]];"""), [0, 1, 0, "d|dan|Online"])

    def test_news_that_comes_before_the_first_answer_is_not_lost(self):
        self.assertEqual(self._run("""
            page.host.open('3', { view: page.views[1], name: () => 'Room 3', send: () => true, face() {} });
            const rows = () => page.host.aside('3').querySelectorAll('li').length;
            page.host.hear('3', 'presence', { user: 'dan', status: 'offline' });
            const asked = page.asked.filter(({ url }) => url.includes('/rooms/3/'));
            if (asked[1]) asked[1].answer({ people: [...both, person('dan')], room: {} });
            await settle();
            asked[0].answer({ people: both, room: {} });
            await settle();
            return [asked.length, rows()];"""), [2, 3])

    def test_an_older_answer_does_not_replace_a_newer_one(self):
        self.assertEqual(self._run("""
            page.host.hear('1', 'message.created', { message: { about: 'people' } });
            await answer({ people: [person('new')], room: {} }, 1);
            await answer({ people: both, room: {} });
            return shown();"""), ["n|new|Away"])

    def test_a_list_that_cannot_be_read_says_so_and_can_be_asked_again(self):
        self.assertEqual(self._run("""
            await answer({ people: both, room: {} });
            page.host.hear('1', 'message.created', { message: { about: 'people' } });
            await answer(null);
            const failed = [said()?.textContent, shown()];
            const again = buttons().map((one) => one.textContent);
            buttons()[0].fire('click');
            await answer({ people: both, room: {} });
            return [failed, again, said()?.attrs.role, said()?.textContent, buttons()[0].textContent, shown().length];"""),
                         [["Could not check this room.", []], ["Try again"], "status", "", "Add", 2])

    def test_the_people_are_read_also_when_the_live_line_does_not_open(self):
        self.assertEqual(self._run("return mounted;"), ["Checking who is here...", 0, [f"http://test/chatbot/api/rooms/{room}/people/" for room in (1, 2)]])

    TEAM = """
        const team = ['zed', 'eve', 'dan', 'cat', 'bob', 'ann'].map((name, at) => ({ id: 20 + at, ...person(name) }));
        const crowd = [...team, { id: 2, ...person('brian', { you: true }) }, { id: 1, ...person('amina', { owner: true }) }];
        const seen = () => tab.querySelectorAll('li').filter((row) => row.className === 'person-row' && !row.hidden).map((row) => row.querySelector('.person-name').textContent);
        const more = () => tab.querySelector('.list-more');
        const answerAll = () => answer({ people: crowd, room: {} });
        says('zed', 'online');
        while (page.asked.length) await answerAll();
        """

    def test_a_big_team_starts_with_the_owner_you_and_who_is_online(self):
        few, words, everyone, fewer = self._run(self.TEAM + """
            const few = seen(), words = [tab.querySelector('h3').textContent, more().textContent]; more().fire('click');
            const everyone = seen(); more().fire('click'); return [few, words, everyone, seen()];""")
        self.assertEqual(few, ["amina", "You", "zed", "ann"])
        self.assertEqual(words, ["People 8", "Show all 8 2 online"])
        self.assertEqual(everyone, ["amina", "You", "zed", "ann", "bob", "cat", "dan", "eve"])
        self.assertEqual(fewer, few)

    def test_who_came_online_moves_up_when_the_panel_is_shown(self):
        seen = self._run(self.TEAM + """
            says('dan', 'online'); const before = [seen(), more().textContent]; page.host.hear('1', 'panel', {}); await settle();
            return [before, seen()];""")
        self.assertEqual(seen, [[["amina", "You", "zed", "ann"], "Show all 8 3 online"], ["amina", "You", "dan", "zed"]])

    def test_someone_in_a_big_team_is_found_by_name(self):
        self.assertEqual(self._run(self.TEAM + """
            const find = tab.querySelector('.search-field'), none = tab.querySelector('.list-none'), hidden = find.hidden; more().fire('click');
            const look = (words) => { const input = find.querySelector('input'); input.value = words; input.heard.input.forEach((fn) => fn({})); return [seen(), none.hidden]; };
            return [hidden, find.hidden, look(' CA'), look('nobody'), look('')[0].length];"""), [True, False, [["cat"], True], [[], False], 8])

    def test_nobody_moves_while_someone_is_in_the_list(self):
        seen = self._run(self.TEAM + """
            more().fire('click'); const [, , , ann] = tab.querySelectorAll('.person-row'); ann.focus();
            page.host.hear('1', 'message.created', { message: { about: 'people' } }); says('eve', 'online');
            await answerAll(); const stay = seen(); tab.querySelector('.pill-btn').focus();
            page.host.hear('1', 'message.created', { message: { about: 'people' } }); await answerAll(); return [stay, seen()];""")
        self.assertEqual(seen, [["amina", "You", "zed", "ann", "bob", "cat", "dan", "eve"], ["amina", "You", "eve", "zed", "ann", "bob", "cat", "dan"]])

    def test_two_people_have_no_long_list(self):
        self.assertEqual(self._run("""await answer({ people: both, room: {} });
            return [tab.querySelector('h3').textContent, tab.querySelector('.list-more').hidden, tab.querySelector('.search-field').hidden, shown().length];"""), ["People 2", True, True, 2])

    def test_the_button_stays_where_it_is_when_someone_comes_online(self):
        self.assertEqual(self._run("""
            await answer({ people: both, room: {} });
            const [add] = buttons(); says('amina', 'offline');
            page.host.hear('1', 'message.created', { message: { about: 'people' } });
            await answer({ people: [...both, person('dan')], room: {} });
            return [buttons()[0] === add, add.parentElement?.parentElement?.parentElement === tab, shown().length];"""), [True, True, 3])


@skipUnless(connection.vendor == "postgresql", "needs Postgres row locks")
class TwoAtOnceTests(TransactionTestCase):
    def test_two_people_who_add_the_same_person_make_one_line(self):
        amina, brian, dan = (User.objects.create_user(name, f"{name}@example.com", "fake-pass") for name in ("amina", "brian", "dan"))
        room = Chatroom.objects.create()
        room.participants.add(*(Member.objects.create(User=person) for person in (amina, brian)))
        Member.objects.create(User=dan)
        get_kazi_member()
        both, got = threading.Barrier(2, timeout=15), []
        hold = room_people.hold_rooms

        def together(room_ids):
            if not getattr(own, "held", False):
                own.held = True
                both.wait()
            hold(room_ids)

        def add(by):
            try:
                got.append(room_people.add_person(Chatroom.objects.get(pk=room.pk), by, dan))
            finally:
                connection.close()

        own = threading.local()
        with patch.object(room_people, "hold_rooms", together):
            threads = [threading.Thread(target=add, args=(by,)) for by in (amina, brian)]
            [thread.start() for thread in threads]
            [thread.join(30) for thread in threads]
        self.assertEqual((sorted(got), room.chats.count()), (["added", "here"], 1))


@needs_row_locks
class AddsAndRemovalsTests(PeopleOutCase):
    """A removal and an add at the same moment, each on its own connection."""

    def setUp(self):
        super().setUp()
        self.dan = User.objects.create_user("dan", "dan@example.com", "fake-pass")

    def _add(self, by):
        return room_people.add_person(Chatroom.objects.get(pk=self.team.pk), by, self.dan)

    def test_a_removal_waits_for_an_add_that_is_being_saved(self):
        self.assertEqual(self._removal_during(room_people, "is_here", lambda: self._add(self.other_member.User)), "added")
        self.assertEqual([person.pk for person in room_people.people_of(self.team.pk)], [self.other_member.User_id, self.dan.pk])

    def test_a_reminder_and_an_add_by_the_same_person_do_not_stop_each_other(self):
        Chatroom.objects.filter(pk=self.team.pk).update(encryption_key="")  # both have a key to save
        room, real, reminders = Chatroom.objects.get(pk=self.team.pk), room_people.is_here, []

        def with_a_reminder(*args, **kwargs):  # the add has the room, and asks for the seat next
            finish, done = self._start(lambda: tasks._post_while_here(room, self.user.pk, "Time to call", "reminder"))
            self._wait_until_blocked(done)
            reminders.append(finish)
            return real(*args, **kwargs)

        with patch.object(room_people, "is_here", with_a_reminder):
            added = self._add(self.user)
        self.assertEqual((added, [finish() for finish in reminders]), ("added", [True]))
        saved = Chatroom.objects.get(pk=self.team.pk)
        self.assertEqual([decrypt_stored(saved, line)[0] for line in saved.chats.order_by("pk")],
                         [f"{self.user.username} added dan. dan can read everything here.", "Time to call"])

    def test_someone_who_is_being_taken_out_adds_nobody(self):
        self.assertEqual(self._during_a_removal(lambda: self._add(self.user)), "refused")
        self.assertEqual([person.pk for person in room_people.people_of(self.team.pk)], [self.other_member.User_id])
        self.assertEqual(self.team.chats.count(), 0)

    def test_two_people_put_in_an_empty_room_at_once_make_it_shared(self):
        room = Chatroom.objects.create()
        with transaction.atomic():
            room.participants.add(self.member)
            finish, done = self._start(lambda: Chatroom.objects.get(pk=room.pk).participants.add(self.other_member))
            self._wait_until_blocked(done)
        finish()
        self.assertTrue(Chatroom.objects.get(pk=room.pk).has_been_shared)


class SharedRoomsMigrationTests(TransactionTestCase):
    """On Postgres in CI too: the rooms that were shared before the field, forward and back."""

    BEFORE, AFTER = [("chatbot", "0021_reminder_status_missed")], [("chatbot", "0022_chatroom_has_been_shared")]

    def _migrate(self, targets):
        executor = MigrationExecutor(connection)
        executor.migrate(targets)
        return MigrationExecutor(connection).loader.project_state(targets).apps

    def _latest(self):
        self._migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())

    def _columns(self):
        with connection.cursor() as cursor:
            return {column.name for column in connection.introspection.get_table_description(cursor, "chatbot_chatroom")}

    def test_a_person_with_the_name_kazi_had_before_counts(self):
        self.addCleanup(self._latest)
        User.objects.bulk_create([User(username="amina"), User(username="mathia", last_login=datetime.now(dt_timezone.utc))])
        old = self._migrate(self.BEFORE)
        OldRoom, OldMember = (old.get_model("chatbot", name) for name in ("Chatroom", "Member"))
        room = OldRoom.objects.create()
        room.participants.add(*(OldMember.objects.create(User_id=pk) for pk in User.objects.values_list("pk", flat=True)))
        self._migrate(self.AFTER)
        self.assertTrue(Chatroom.objects.get(pk=room.pk).has_been_shared)

    def test_it_marks_the_rooms_that_had_two_people_and_can_be_undone(self):
        self.addCleanup(self._latest)
        User.objects.bulk_create(User(username=name) for name in ("amina", "brian", "kazi", "mathia", "mathia-legacy-9"))  # without the room each gets
        old = self._migrate(self.BEFORE)
        self.assertNotIn("has_been_shared", self._columns())
        OldRoom, OldMember, OldMessage = (old.get_model("chatbot", name) for name in ("Chatroom", "Member", "Message"))
        people = {
            name: OldMember.objects.create(User_id=User.objects.get(username=name).pk)
            for name in ("amina", "brian", "kazi", "mathia", "mathia-legacy-9")
        }
        people["amina again"] = OldMember.objects.create(User_id=people["amina"].User_id)

        def room(here, wrote=()):
            made = OldRoom.objects.create()
            made.participants.add(*(people[name] for name in here))
            made.chats.add(*(
                OldMessage.objects.create(member=people[name], content="x", timestamp=datetime.now(dt_timezone.utc))
                for name in wrote
            ))
            return made.pk

        expected = {
            room([]): False,
            room(["amina"]): False,
            room(["amina", "kazi"], ["amina", "kazi", "amina"]): False,
            room(["amina", "amina again", "kazi"], ["amina", "amina again"]): False,
            room(["amina", "brian"]): True,
            room(["amina", "brian", "kazi"], ["amina"]): True,
            room(["amina", "kazi"], ["amina", "brian"]): True,
            room(["amina", "kazi"], ["brian", "kazi"]): False,
            room(["amina", "kazi"], ["amina", "mathia-legacy-9", "kazi"]): False,  # Kazi's account from before its new name
            room(["amina", "mathia"], ["amina", "mathia"]): False,  # an update from before that name
            room(["amina", "kazi"], ["amina", "brian", "mathia-legacy-9"]): True,
        }
        self._migrate(self.AFTER)
        self.assertEqual(dict(Chatroom.objects.values_list("pk", "has_been_shared")), expected)

        made_by_the_old_version = OldRoom.objects.create().pk
        self.assertFalse(Chatroom.objects.get(pk=made_by_the_old_version).has_been_shared)

        self._migrate(self.BEFORE)
        self.assertNotIn("has_been_shared", self._columns())
        self.assertEqual(set(OldRoom.objects.values_list("pk", flat=True)), {*expected, made_by_the_old_version})
        self.assertEqual(OldRoom.participants.through.objects.count(), 21)
