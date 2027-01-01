"""What the page shows of linked rooms: the saved line, the cards and the line at the top (#620)."""
import json
from unittest.mock import patch

from asgiref.sync import async_to_sync, sync_to_async
from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from chatbot import room_links
from chatbot.history import decrypt_stored, get_history_rows
from chatbot.kazi_messages import KaziMessageError, get_kazi_member
from chatbot.models import Chatroom, RoomContext, RoomNote
from chatbot.stream_schema import validate_frame
from chatbot.test_linked_text import LinkedRoomsCase
from chatbot.test_room_modules import HERE, JS
from chatbot.test_stream_v2_message_created import MessageCreatedTestCase
from chatbot.test_today_page_v2 import _require_node
from chatbot.transcript import build_history_messages
from orchestration.agent_prompts import build_system_prompt
from tests.turn_store_node import run_node

FAR = 987654321  # the number of a linked room, easy to find in anything that is sent
NEUTRAL = "alice linked another room."
ONLY_WHILE = "Kazi reads it only while everyone here is in it."


class LinkCase(LinkedRoomsCase):
    def setUp(self):
        super().setUp()
        sending = patch("chatbot.kazi_messages.send_group_sync")
        sending.start()
        self.addCleanup(sending.stop)

    def _post(self, room, other, by=None):
        self.client.force_login((by or self.alice).User)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                reverse("chatbot:linked-rooms", args=[room.id]), {"target_room_id": other.id}, content_type="application/json",
            )

    @staticmethod
    def _lines(room):
        return [decrypt_stored(room, line) for line in room.chats.order_by("pk")]

    def _words(self, room):
        return [text for text, _ in self._lines(room)]


class WhereALinkIsToldTests(LinkCase):
    def test_a_room_with_others_is_told_when_the_link_is_made_there(self):
        mine = self._room(self.alice)
        self.assertEqual(self._post(self.team, mine).status_code, 201)
        self.assertEqual((self._words(self.team), self._words(mine)), ([NEUTRAL], []))

    def test_a_team_is_not_told_that_someone_reads_it_in_their_own_room(self):
        mine = self._room(self.alice)
        self._post(mine, self.team)
        self.assertEqual((self._words(self.team), self._words(mine)), ([], []))

    def test_the_other_room_is_told_when_kazi_reads_this_one_there(self):
        wide = self._room(self.alice, self.bob, self.carol)
        self._post(wide, self.team)  # everyone in the team is in the wide room, not the other way round
        self.assertEqual((self._words(wide), self._words(self.team)), ([NEUTRAL], [NEUTRAL]))
        apart = self._room(self.alice, self.carol)
        self._post(apart, self.team)
        self.assertEqual((self._words(apart), len(self._words(self.team))), ([NEUTRAL], 1))

    def test_a_link_that_is_there_already_is_not_told_again(self):
        pair = self._room(self.alice, self.bob)
        for _ in range(2):
            self.assertEqual(self._post(self.team, pair).status_code, 201)
        self.assertEqual((len(self._words(self.team)), len(self._words(pair))), (1, 1))

    def test_the_link_stands_when_its_line_cannot_be_saved(self):
        mine = self._room(self.alice)
        with patch.object(room_links, "persist_kazi_message", side_effect=KaziMessageError):
            self.assertEqual(self._post(self.team, mine).status_code, 201)
        self.assertEqual(self._words(self.team), [])
        self.assertIn(mine.id, self._cards(self.team, self.alice))

    def test_someone_who_went_at_that_moment_links_nothing(self):
        mine = self._room(self.alice)

        def went(room_ids):
            self.team.participants.remove(self.alice)

        with patch.object(room_links, "hold_rooms", went):
            self.assertEqual(self._post(self.team, mine).status_code, 403)
        self.assertFalse(RoomContext.objects.filter(chatroom=mine, related_rooms__isnull=False).exists())
        self.assertFalse(RoomContext.objects.filter(chatroom=self.team, related_rooms__chatroom=mine).exists())
        self.assertEqual((self._words(self.team), self._words(mine)), ([], []))


class WhoReadsTheNameTests(LinkCase):
    def setUp(self):
        super().setUp()
        self.brand = self._room(self.alice, self.carol)
        self._post(self.team, self.brand)

    def _told(self, reader):
        links = [room_links.link_of(payload) for _, payload in self._lines(self.team)]
        return room_links.words_for(reader.User, self.team.id, links)

    def test_only_who_is_in_the_other_room_now_gets_its_name(self):
        self.assertEqual((self._told(self.alice), self._told(self.bob)), ([f"alice linked carol, kazi. {ONLY_WHILE}"], [None]))
        self.brand.participants.remove(self.alice)
        self.assertEqual(self._told(self.alice), [None])

    def test_an_account_that_is_off_gets_no_name(self):
        self.alice.User.is_active = False
        self.alice.User.save()
        self.assertEqual(self._told(self.alice), [None])

    def test_when_the_rooms_cannot_be_read_the_saved_words_stay(self):
        with patch.object(room_links, "names_of", side_effect=RuntimeError("down")), self.assertLogs("chatbot", "ERROR"):
            self.assertEqual(self._told(self.alice), [None])

    def test_everything_that_reads_saved_messages_gets_the_neutral_words(self):
        self.assertEqual(self._words(self.team), [NEUTRAL])
        self.assertEqual([row[2] for row in get_history_rows(self.team)], [NEUTRAL])
        self.client.force_login(self.alice.User)
        exported = self.client.post(reverse("chatbot:export-chat", args=[self.team.id]), {"range": "all"})
        self.assertContains(exported, NEUTRAL)
        self.assertNotContains(exported, "linked carol")

    def test_the_number_of_the_other_room_is_not_exported_or_told_to_the_model(self):
        far = Chatroom.objects.create(pk=FAR)
        far.participants.add(self.kazi, self.alice)
        self._post(self.team, far)
        self.assertEqual(room_links.link_of(self._lines(self.team)[-1][1])["room"], FAR)
        self.client.force_login(self.alice.User)
        exported = self.client.post(reverse("chatbot:export-chat", args=[self.team.id]), {"range": "all"})
        told = json.dumps([get_history_rows(self.team), build_history_messages(get_history_rows(self.team), viewer_user_id=self.alice.User_id)], default=str)
        for words in (b"".join(exported.streaming_content).decode(), told, self._prompt(self.team)):
            self.assertNotIn(str(FAR), words)
        self.assertEqual(told.count(NEUTRAL), 4)

    def test_more_lines_cost_no_more_queries(self):
        link = room_links.link_of(self._lines(self.team)[0][1])
        spent = []
        for lines in (1, 5):
            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(len(room_links.words_for(self.alice.User, self.team.id, [link] * lines)), lines)
            spent.append(len(queries))
        self.assertEqual(spent[0], spent[1])


class TheLineLiveTests(MessageCreatedTestCase):
    """Two real sockets in one room: one reader is in the other room, one is not."""

    async def _said(self, comm):
        await self._flush(comm)
        lines = [frame for name in ("message.created", "ai_message_saved") for frame in self._of(comm._seen, name)]
        self.assertEqual([validate_frame(frame) for frame in lines if frame.get("v") == 2], [[]] * sum(f.get("v") == 2 for f in lines))
        return [(frame["message"]["content"], frame["message"]["about"]) for frame in lines]

    async def _reloaded(self, comm, room):
        await comm.send_json_to({"command": "fetch_messages", "chatid": str(room.id)})
        await self._collect(comm, lambda seen: self._of(seen, "messages"))
        [page] = self._of(comm._seen, "messages")
        return [(entry["content"], entry.get("about")) for entry in page["messages"]]

    def test_each_reader_gets_their_own_words_live_and_after_a_reload(self):
        async_to_sync(self._each_reader)()

    async def _each_reader(self):
        team = await sync_to_async(self._team_room)()
        far = await Chatroom.objects.acreate(pk=FAR)
        await far.participants.aadd(self.member, await sync_to_async(get_kazi_member)())
        readers = [await self._open(v2=v2, user=user, room=team) for user in (self.user, self.other) for v2 in (True, False)]
        self.assertTrue(await sync_to_async(room_links.link_rooms)(team.id, FAR, self.user))
        names = await sync_to_async(room_links.words_for)(self.user, team.id, [{"room": FAR, "by": "v2-owner"}])
        neutral = "v2-owner linked another room."
        self.assertTrue(names[0].endswith(ONLY_WHILE) and "another room" not in names[0], names)
        self.assertEqual([await self._said(comm) for comm in readers],
                         [[(text, "links")] for text in (names[0], names[0], neutral, neutral)])
        self.assertEqual([await self._reloaded(comm, team) for comm in readers],
                         [[(text, "links")] for text in (names[0], names[0], neutral, neutral)])
        self.assertEqual([text for comm in readers for text in comm._seen.texts if str(FAR) in text], [])


class WhatKaziIsToldOfTimeTests(LinkCase):
    def test_a_linked_note_says_the_day_it_was_saved(self):
        self._note(self.team, "today", self.bob)
        self._note(self.team, "long ago", self.bob, age=400 * 24 * 60)
        for note in RoomNote.objects.all():
            day = timezone.localtime(note.created_at)
            words = f"{day.day} {day:%B}" + (f" {day.year}" if note.content == "long ago" else "")
            self.assertIn(f"saved by bob on {words}: {note.content}", self._block(self.own))

    def test_the_day_is_the_one_on_the_clock_here(self):
        note = self._note(self.team, "late", self.bob)
        with timezone.override("Africa/Nairobi"):
            after_midnight = timezone.localtime().replace(month=1, day=2, hour=0, minute=30)  # still 1 January in UTC
            RoomNote.objects.filter(pk=note.pk).update(created_at=after_midnight)
            self.assertIn("on 2 January: late", self._block(self.own))

    def test_a_room_with_a_quiet_link_gives_the_same_prompt_as_without_one(self):
        self._note(self.own, "Mine", self.alice)
        self._note(self.team, "Theirs", self.bob)
        self.own.participants.add(self.carol)
        quiet = build_system_prompt(context_prompt=self._prompt(self.own))
        self.own.context.related_rooms.clear()
        self.assertEqual(quiet, build_system_prompt(context_prompt=self._prompt(self.own)))
        for prompt in (quiet, build_system_prompt(), build_system_prompt(tool_names=[])):
            self.assertEqual(prompt.count("What you said earlier may come from text that you could read then and cannot read now."), 1)


class CardAnswerTests(LinkCase):
    def test_the_page_is_told_if_the_room_is_a_persons_own_and_who_is_in_the_other(self):
        alone = self._room(self.alice)
        self._link(self.own, alone)
        cards = self._cards(self.own, self.alice)
        self.assertEqual([cards[room.id]["only_you"] for room in (alone, self.team)], [True, False])
        self.assertIs(self._get(self.own, self.alice).json()["own"], True)
        self.assertIs(self._get(self.team, self.alice).json()["own"], False)
        self.assertIs(self._cards(self.team, self.alice)[self.own.id]["only_you"], False)


class LinksPartTests(SimpleTestCase):
    """The shipped js/rooms/links.js in the shipped room host."""

    START = """
        const link = (more) => ({ id: 8, name: 'Brand', state: 'reading', why: null, notes: 0, summary_date: null, contacts: 0, cannot_see: [], only_you: false, reads_this: false, ...more });
        const now = new Date(), two = (n) => String(n).padStart(2, '0');
        const today = `${now.getFullYear()}-${two(now.getMonth() + 1)}-${two(now.getDate())}`;
        const tab = page.host.aside('1', 'links'), view = page.views[1];
        const shown = (el) => !el.hidden && (el === tab || !el.parentElement || shown(el.parentElement));
        const heads = () => tab.querySelectorAll('.link-head').filter(shown);
        const rows = () => heads().map((one) => one.textContent);
        const buttons = () => tab.querySelectorAll('button').filter((one) => shown(one) && one.className !== 'link-head');
        const more = () => buttons().find((one) => one.className.includes('list-more'));
        const many = (names, ...quiet) => names.map((name, id) => link({ id, name, ...(quiet.includes(name) && { state: 'quiet', why: 'not everyone' }) }));
        const cards = () => tab.querySelectorAll('.link-words').map((one) => one.textContent);
        const said = () => tab.querySelector('.links-said').textContent;
        const top = () => { const line = view.querySelector('.also-reads'); return line.hidden ? null : line.textContent; };
        const answer = async (json, at = 0) => { page.asked.splice(at, 1)[0].answer(json); await settle(); };
        const lists = async (linked, more) => answer({ own: true, linked, linkable: [], ...more });
        page.show('1');
        const mounted = [said(), buttons().length, top(), page.asked.map(({ url }) => url)];
        while (page.asked.length) await lists([]);
        const again = async (linked, more) => { page.host.hear('1', 'panel', {}); await lists(linked, more); };
    """

    def _run(self, scenario):
        payload = {
            "host": (JS / "room-host.js").read_text(encoding="utf-8"),
            "parts": {"links": (JS / "rooms" / "links.js").read_text(encoding="utf-8")},
            "scenario": self.START + scenario,
        }
        proc = run_node([_require_node(), str(HERE / "room_contract.js")], json.dumps(payload), 60)
        self.assertEqual(proc.returncode, 0, proc.stderr[-1500:])
        return json.loads(proc.stdout)["links"]

    def test_it_says_nothing_before_the_first_answer(self):
        self.assertEqual(self._run("return mounted;"), [
            "Checking which rooms Kazi reads...", 0, None, [f"http://test/chatbot/api/rooms/{room}/linked/" for room in (1, 2)],
        ])

    def test_a_card_says_how_much_is_read(self):
        self.assertEqual(self._run("""
            await again([
                link({ id: 1, notes: 5, summary_date: today, cannot_see: ['amina', 'brian'] }), link({ id: 2, summary_date: today, only_you: true }),
                link({ id: 3, notes: 1, contacts: 2, summary_date: '2020-12-31', cannot_see: ['amina'], reads_this: true }), link({ id: 4 }),
            ]);
            return [cards(), rows(), said()];"""), [[
            "5 notes and today's summary. amina and brian cannot see this room.",
            "Today's summary. Only you are in that room.",
            "1 note, 2 contacts and the summary of 31 December 2020. amina cannot see this room. In that room Kazi reads this one too.",
            "Nothing to read there yet.",
        ], ["Brand 5 notes", "Brand Summary", "Brand 1 note", "Brand Nothing yet"], ""])

    def test_a_room_is_one_line_and_opens_with_a_tap(self):
        seen = self._run("""
            const three = many(['A', 'B', 'C']); await again(three);
            const at = () => [heads().map((one) => one.attrs['aria-expanded']), buttons().map((one) => one.textContent)], told = [at()];
            heads()[1].fire('click'); told.push(at()); await again(three); told.push(at());
            heads()[1].fire('click'); told.push(at());
            return [told, heads()[1].attrs['aria-controls'] === tab.querySelectorAll('.link-more')[1].id];""")
        self.assertEqual(seen, [[[["false"] * 3, ["Add"]], [["false", "true", "false"], ["Add", "Stop reading"]], [["false", "true", "false"], ["Add", "Stop reading"]], [["false"] * 3, ["Add"]]], True])

    def test_one_or_two_rooms_are_open_from_the_start_and_stay_so(self):
        self.assertEqual(self._run("""
            const open = () => heads().map((one) => one.attrs['aria-expanded']);
            await again(many(['A', 'B'])); const before = open(); await again(many(['A', 'B', 'C'])); return [before, open()];"""),
                         [["true", "true"], ["true", "true", "false"]])

    def test_a_long_list_shows_four_and_the_rest_when_asked(self):
        seen = self._run("""
            const names = () => heads().map((one) => one.querySelector('.link-name').textContent).join(' ');
            await again(many(['e', 'B', 'x', 'd', 'A'], 'B')); const five = [names(), more() === undefined];
            await again(many(['e', 'B', 'x', 'd', 'A', 'c', 'f'], 'B', 'x')); const told = [];
            const at = () => told.push([names(), more().textContent, more().attrs['aria-expanded'], shown(tab.querySelector('input'))]);
            at(); more().fire('click'); at(); await again(many(['e', 'B', 'x', 'd', 'A', 'c', 'f'], 'B', 'x')); at(); more().fire('click'); at();
            return [five, told];""")
        self.assertEqual(seen, [["A d e x B", True], [["A c d e", "Show all 7 2 quiet", "false", False], ["A c d e f B x", "Show fewer", "true", True], ["A c d e f B x", "Show fewer", "true", True], ["A c d e", "Show all 7 2 quiet", "false", False]]])

    def test_the_number_counts_only_rooms_that_are_read(self):
        self.assertEqual(self._run("""
            const title = () => tab.querySelector('h3').textContent, told = [title()];
            await again(many(['A', 'B', 'C'], 'B')); told.push(title()); await again(many(['A'], 'A')); told.push(title());
            await again(many(['A'])); page.host.hear('1', 'panel', {}); page.asked.shift().refuse({ error: 'no' }); await settle(); told.push(title());
            return told;"""), ["Kazi also reads", "Kazi also reads 2", "Kazi also reads", "Kazi also reads"])

    def test_a_room_is_found_by_its_name(self):
        seen = self._run("""
            const all = ['Trip', 'Work', 'Road trip', 'Home', 'Books', 'Team'], find = tab.querySelector('input'), none = () => shown(tab.querySelector('.list-none'));
            await again(many(all)); more().fire('click'); const told = [];
            const type = (words) => { find.value = words; find.fire('input'); told.push([rows().length, rows()[0] || null, none()]); };
            type(' TRIP '); type('zebra'); type(''); type('trip');
            await again(many(all)); told.push([rows().length]); more().fire('click'); told.push([rows().length, find.value]);
            more().fire('click'); find.value = 'zebra'; find.fire('input'); await again(many(['Trip', 'Work'])); told.push([rows().length, none()]);
            return told;""")
        self.assertEqual(seen, [[2, "Road trip Nothing yet", False], [0, None, True], [6, "Books Nothing yet", False], [2, "Road trip Nothing yet", False], [2], [4, ""], [2, False]])

    def test_a_row_with_the_keyboard_on_it_is_not_put_away(self):
        self.assertEqual(self._run("""
            await again(many(['B', 'C', 'D', 'E', 'F', 'G'])); const last = heads()[3]; last.focus();
            await again(many(['B', 'C', 'D', 'E', 'F', 'G', 'A']));
            return [rows().length, page.focused() === last, shown(last)];"""), [4, True, True])

    def test_the_window_finds_a_room_when_there_are_many(self):
        seen = self._run("""
            const dialog = view.querySelector('dialog'), find = dialog.querySelector('input'), told = [];
            const at = () => told.push([!dialog.querySelector('.search-field').hidden, [...dialog.querySelectorAll('li'), ...dialog.querySelectorAll('.list-none')].filter((one) => !one.hidden).map((one) => one.textContent).join(' ')]);
            const rooms = (names) => ({ linkable: names.map((name, id) => ({ id, name })) });
            await again([], rooms(['A', 'B', 'C', 'D', 'E'])); at();
            const six = rooms(['A', 'B', 'C', 'D', 'E', 'Bee']); await again([], six); dialog.showModal(); at();
            find.value = 'b'; find.fire('input'); at(); await again([], rooms(['A', 'B', 'C', 'D', 'E', 'Bee', 'Bo'])); at();
            find.value = 'zebra'; find.fire('input'); at(); dialog.close(); dialog.showModal(); at();
            return told;""")
        self.assertEqual(seen, [[False, "A B C D E"], [True, "A B C D E Bee"], [True, "B Bee"], [True, "B Bee Bo"], [True, "No room with that name."], [True, "A B C D E Bee Bo"]])

    def test_a_quiet_card_says_why(self):
        self.assertEqual(self._run("""
            await again([link({ state: 'quiet', why: 'not everyone' }), link({ id: 9, state: 'quiet', why: 'no space' })]);
            return [cards(), tab.querySelectorAll('.state-pill').map((one) => one.textContent), buttons().map((one) => [one.textContent, one.attrs['aria-label']]), top()];"""), [[
            "Quiet: not everyone here is in Brand. It works again when they are.",
            "Quiet: Kazi has no space left for it. This chat and its other linked rooms fill it.",
        ], ["Quiet", "Quiet"], [["Add", "Add: read another room"]] + [["Unlink", "Unlink: Brand"]] * 2, None])

    def test_the_line_at_the_top_names_only_what_is_read_and_only_in_your_own_room(self):
        self.assertEqual(self._run("""
            const seen = [], rooms = ['A', 'B', 'C', 'D', 'E'].map((name, id) => link({ id, name }));
            for (const many of [1, 2, 3, 4, 5]) { await again(rooms.slice(0, many)); seen.push(top()); }
            await again([rooms[0], link({ id: 7, name: 'Hidden', state: 'quiet', why: 'not everyone' })]); seen.push(top());
            await again(rooms, { own: false }); seen.push(top());
            await again([]); seen.push(top(), said());
            return [seen, view.kids[0].className];"""), [[
            "Kazi also reads A", "Kazi also reads A and B", "Kazi also reads A, B and C", "Kazi also reads A, B and 2 more",
            "Kazi also reads A, B and 3 more", "Kazi also reads A", None, None, "No other room. Kazi reads only this chat.",
        ], "room-part part-links"])

    def test_it_asks_again_when_people_or_links_change_and_when_the_line_is_back(self):
        self.assertEqual(self._run("""
            const counts = [];
            for (const type of ['message.created', 'ai_message_saved']) for (const about of [undefined, 'people', 'links']) {
                page.host.hear('1', type, { message: { about } }); counts.push(page.asked.length);
            }
            for (const type of ['shown', 'panel', 'presence_snapshot']) {
                while (page.asked.length) await lists([]);
                page.host.hear('1', type, { presence: [] }); counts.push(page.asked.length);
            }
            return [counts, page.asked.every(({ url }) => url.endsWith('/rooms/1/linked/'))];"""), [[0, 1, 2, 2, 3, 4, 1, 1, 1], True])

    def test_a_chat_that_opens_asks_once_and_a_connection_that_is_back_asks_again(self):
        self.assertEqual(self._run("""
            page.host.open('3', { view: page.views[1], name: () => 'Room 3', send: () => true, face() {} });
            const asked = () => page.asked.filter(({ url }) => url.includes('/rooms/3/')).length, counts = [asked()];
            for (const type of ['presence_snapshot', 'panel', 'shown', 'presence_snapshot']) { page.host.hear('3', type, { presence: [] }); counts.push(asked()); }
            page.host.hear('3', 'message.created', { message: { about: 'people' } }); counts.push(asked());
            return counts;"""), [1, 1, 1, 1, 2, 3])

    def test_an_older_answer_does_not_replace_a_newer_one(self):
        self.assertEqual(self._run("""
            const news = { message: { about: 'links' } };
            page.host.hear('1', 'message.created', news); page.host.hear('1', 'message.created', news);
            await answer({ own: true, linked: [link({ notes: 2 })], linkable: [] }, 1); await lists([]);
            return cards();"""), ["2 notes."])

    def test_when_it_cannot_be_checked_no_card_stays_and_it_can_be_asked_again(self):
        self.assertEqual(self._run("""
            await again([link()]); page.host.hear('1', 'panel', {}); page.asked.shift().refuse({ error: 'no' }); await settle();
            const failed = [cards(), top(), said(), buttons().map((one) => one.textContent)];
            buttons()[0].fire('click'); await lists([link({ notes: 1 })]);
            return [failed, cards(), said()];"""), [
            [[], None, "Could not check which rooms Kazi reads.", ["Try again"]], ["1 note."], "",
        ])

    def test_the_keyboard_stays_on_a_card_when_the_list_changes(self):
        self.assertEqual(self._run("""
            await again([link({ id: 1, name: 'One' }), link({ id: 2, name: 'Two' })]); const [, , second] = buttons(); second.focus();
            await again([link({ id: 3, name: 'New' }), link({ id: 1, name: 'One' }), link({ id: 2, name: 'Two', notes: 3 })]);
            const grown = [page.focused() === second, cards()];
            await again([link({ id: 2, name: 'Zwei', state: 'quiet', why: 'not everyone' })]);
            return [grown, page.focused() === second, second.textContent, second.attrs['aria-label'], cards().length, tab.querySelector('li').className,
                    tab.querySelectorAll('.link-head').map((one) => one.textContent)];"""),
                         [[True, ["Nothing to read there yet.", "3 notes.", "Nothing to read there yet."]], True, "Unlink", "Unlink: Zwei", 1,
                          "link-card is-quiet", ["Zwei Quiet"]])

    def test_a_row_with_the_keyboard_on_it_does_not_move(self):
        seen = self._run("""
            const names = () => heads().map((one) => one.querySelector('.link-name').textContent).join(' ');
            await again(many(['A', 'B', 'C'], 'A', 'C')); const last = heads()[2], told = [names()]; last.focus();
            await again(many(['A', 'B', 'C'], 'A')); told.push([names(), page.focused() === last]);
            buttons()[0].focus(); await again(many(['A', 'B', 'C'], 'A')); return [...told, names()];""")
        self.assertEqual(seen, ["B A C", ["B A C", True], "B C A"])

    def test_an_opened_room_is_open_again_after_a_check_that_failed(self):
        seen = self._run("""
            const three = many(['A', 'B', 'C']), open = () => heads().map((one) => one.attrs['aria-expanded']);
            await again(three); heads()[1].fire('click'); page.host.hear('1', 'panel', {}); page.asked.shift().refuse({}); await settle();
            const failed = heads().length; await again(three); return [failed, open()];""")
        self.assertEqual(seen, [0, ["false", "true", "false"]])

    def test_the_room_that_was_added_is_in_sight_in_a_long_list(self):
        seen = self._run("""
            const six = ['A', 'B', 'C', 'D', 'E', 'F'], dialog = view.querySelector('dialog');
            await again(many(six), { linkable: [{ id: 6, name: 'Zebra' }] }); dialog.showModal();
            dialog.querySelector('.link-choice').fire('click'); await settle(); await answer({}); await lists(many([...six, 'Zebra']));
            return rows().map((one) => one.split(' ')[0]);""")
        self.assertEqual(seen, ["A", "B", "C", "D", "Zebra"])

    def test_the_line_and_the_button_say_their_words_apart(self):
        seen = self._run("""
            await again(many(['A', 'B', 'C', 'D', 'E', 'Team 1'], 'E')); const few = [more().textContent, more().attrs['aria-label']]; more().fire('click');
            return [...few, more().attrs['aria-label'], rows()[4]];""")
        self.assertEqual(seen, ["Show all 6 1 quiet", "Show all 6, 1 quiet", "Show fewer", "Team 1 Nothing yet"])

    def test_stop_reading_asks_the_server_and_moves_on_to_what_is_left(self):
        self.assertEqual(self._run("""
            await again([link()]); buttons()[1].fire('click'); await settle();
            const held = buttons()[1].disabled, url = page.asked[0].url;
            await answer({}); await lists([]);
            return [held, url, cards(), page.focused() === buttons()[0], buttons()[0].textContent, page.notices];"""),
                         [True, "http://test/chatbot/api/rooms/1/linked/8/", [], True, "Add", []])

    def test_a_stop_that_ends_later_does_not_take_the_keyboard_from_the_message_box(self):
        self.assertEqual(self._run("""
            await again([link()]); buttons()[1].focus(); buttons()[1].fire('click'); await settle();
            const box = view.querySelector('dialog'); box.focus();
            await answer({}); await lists([]);
            return [cards(), page.focused() === box];"""), [[], True])

    def test_a_stop_that_fails_says_so_and_the_card_stays(self):
        self.assertEqual(self._run("""
            await again([link()]); buttons()[1].fire('click'); page.asked.shift().refuse({ error: 'Access denied' }); await settle();
            return [cards().length, buttons()[1].disabled, page.notices.map(({ text }) => text), page.asked.length];"""),
                         [1, False, ["Access denied"], 0])

    WINDOW = """
        await again([], { linkable: [{ id: 5, name: 'Trip' }, { id: 6, name: 'Work' }] });
        const dialog = view.querySelector('dialog'), choices = () => dialog.querySelectorAll('.link-choice');
        const problem = () => dialog.querySelector('.links-problem').textContent;
        dialog.showModal(); const opened = [buttons()[0].attrs['data-dialog'] === dialog.id, choices().map((one) => one.textContent)];
        choices()[1].fire('click'); await settle();
    """

    def test_a_room_is_chosen_in_the_window(self):
        self.assertEqual(self._run(self.WINDOW + """
            const { url } = page.asked[0]; await answer({ success: true }); const open = dialog.open;
            await lists([link({ id: 6, name: 'Work' })], { linkable: [{ id: 5, name: 'Trip' }] });
            return [opened, url, open, top(), choices().map((one) => one.textContent)];"""), [
            [True, ["Trip", "Work"]], "http://test/chatbot/api/rooms/1/linked/", False, "Kazi also reads Work", ["Trip"],
        ])

    def test_a_choice_that_fails_says_so_in_the_window_and_later_as_a_notice(self):
        self.assertEqual(self._run(self.WINDOW + """
            page.asked.shift().refuse({ error: 'You left it' }); await settle();
            const seen = [dialog.open, problem(), page.notices.length]; choices()[1].fire('click'); await settle(); dialog.close();
            page.asked.shift().refuse({ error: 'You left it' }); await settle();
            return [seen, page.notices.map(({ text }) => text)];"""), [[True, "You left it", 0], ["You left it"]])

    def test_an_earlier_choice_does_not_close_or_speak_in_a_window_that_was_opened_again(self):
        again = self.WINDOW + "dialog.close(); dialog.showModal(); choices()[0].fire('click'); await settle(); const [first, second] = page.asked.splice(0);"
        self.assertEqual(self._run(again + """
            first.answer({ success: true }); await settle(); const open = dialog.open, read = page.asked.map(({ url }) => url); await lists([link({ id: 6, name: 'Work' })]);
            second.answer({ success: true }); await settle(); return [open, read, cards().length, dialog.open];"""),
                         [True, ["http://test/chatbot/api/rooms/1/linked/"], 1, False])
        self.assertEqual(self._run(again + """
            first.refuse({ error: 'You left it' }); await settle(); return [dialog.open, problem(), page.notices.map(({ text }) => text)];"""),
                         [True, "", ["You left it"]])

    def test_a_failed_check_leaves_the_choices_of_an_open_window(self):
        self.assertEqual(self._run("""
            await again([], { linkable: [{ id: 5, name: 'Trip' }] }); view.querySelector('dialog').showModal();
            page.host.hear('1', 'panel', {}); page.asked.shift().refuse({ error: 'no' }); await settle();
            return [said(), view.querySelector('dialog').querySelector('ul').textContent];"""), ["Could not check which rooms Kazi reads.", "Trip"])

    def test_the_window_says_when_there_is_no_other_room(self):
        self.assertEqual(self._run("return view.querySelector('dialog').querySelector('.list-none').textContent;"),
                         "You have no other room that is not linked yet.")

    def test_its_place_moves_to_a_second_tab_and_back(self):
        self.assertEqual(self._run("""
            const box = view.kids[0]; box.append(tab); const away = page.host.aside('1', 'links') === tab && tab.parentElement === box;
            const whole = page.host.aside('1');
            return [away, tab.parentElement === whole, page.host.aside('1', 'nothing'), page.host.aside('7', 'links')];"""), [True, True, None, None])
