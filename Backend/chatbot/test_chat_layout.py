"""The chat's layout: columns, sheets, a phone's screens, the keyboard and the length of a line (#567).

What a person sees at each width is checked in a real browser by ``e2e/harness/look.js`` and ``scroll.js``.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from django.test import SimpleTestCase

from chatbot.test_room_switch import RoomSwitchTests as RoomPage
from chatbot.test_today_page_v2 import _require_node
from tests.turn_store_node import run_node

STATIC = Path(__file__).resolve().parent / "static"

COLUMN_RUNNER = r"""
const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
class El {
    constructor(id) { Object.assign(this, { id, children: [], inert: false, tabIndex: -1, attrs: {}, names: new Set(), on: {}, dataset: {}, style: {} });
        this.classList = { add: (n) => this.names.add(n), remove: (n) => this.names.delete(n), contains: (n) => this.names.has(n) }; }
    put(...kids) { kids.forEach((kid) => { kid.parentElement = this; this.children.push(kid); }); return this; }
    contains(el) { return el === this || this.children.some((kid) => kid.contains(el)); }
    querySelector(s) { return s === '.context-panel-close' ? ids.x : null; }
    querySelectorAll() { return this.children.filter((el) => el.tabIndex === 0); }
    getClientRects() { return [1]; }
    setAttribute(k, v) { this.attrs[k] = String(v); }
    removeAttribute(k) { delete this.attrs[k]; }
    addEventListener(type, fn) { (this.on[type] = this.on[type] || []).push(fn); }
    click() { (this.on.click || []).forEach((fn) => fn({ target: this })); }
    focus() { document.activeElement = this; }
    matches(s) { return s.split(', ').includes(this.tag); }
}
const ids = {};
['chatApp', 'chat', 'contextPanel', 'contextPanelToggle', 'contextBackdrop', 'x', 'composer', 'contacts', 'contextPanelContent'].forEach((id) => { ids[id] = new El(id); });
ids.x.tabIndex = ids.composer.tabIndex = ids.contextPanelToggle.tabIndex = 0;
ids.contacts.tag = ids.composer.tag = 'input';
ids.contextPanel.put(ids.x, ids.contacts);
ids.chat.put(ids.contextPanelToggle, ids.composer);
const body = new El('body').put(ids.chatApp.put(ids.chat, ids.contextPanel), ids.contextBackdrop);
ids.chatApp.dataset.detailsKey = 'kazi_details_7';
let ready = null;
global.document = { body, activeElement: body, getElementById: (id) => ids[id] || null, querySelector: () => null, querySelectorAll: () => [],
    addEventListener: (type, fn) => { if (type === 'DOMContentLoaded') ready = fn; } };
global.getComputedStyle = () => ({ visibility: 'visible' });
let tick = null;
global.setInterval = (fn) => { tick = fn; return 0; };
const store = Object.assign({}, input.store), saved = [];
global.localStorage = { getItem: (k) => { if (input.blocked) throw new Error('blocked'); return k in store ? store[k] : null; },
    setItem: (k, v) => { if (input.blocked) throw new Error('blocked'); if (k.startsWith('kazi_details')) saved.push(v); store[k] = v; } };
let width = input.width;
const lists = [];
const media = (query) => {
    const [, side, px] = query.match(/(min|max)-width: ([\d.]+)px/);
    const is = () => (side === 'min' ? width >= Number(px) : width <= Number(px));
    const list = { get matches() { return is(); }, was: is(), is, fns: [], addEventListener: (type, fn) => list.fns.push(fn) };
    lists.push(list);
    return list;
};
const resize = (to) => { width = to; lists.filter((list) => list.is() !== list.was).forEach((list) => { list.was = list.is(); list.fns.forEach((fn) => fn(list)); }); };
global.window = { matchMedia: media, addEventListener() {}, localStorage };
new Function(input.early)();
const early = ids.contextPanel.names.has('open');
new Function(`${input.script}; ContextPanel.prototype.loadContext = function () { window.loads = (window.loads || 0) + 1; }; ContextPanel.prototype._setupInputListeners = () => {}; window.ContextPanel = ContextPanel;`)();
window.currentRoomId = '901';
ready();
const isOpen = () => ids.contextPanel.names.has('open');
Promise.resolve(new Function('ids', 'resize', 'isOpen', 'saved', 'early', 'tick', input.scenario)(ids, resize, isOpen, saved, early, tick))
    .then((seen) => process.stdout.write(JSON.stringify(seen)));
"""


def _css(name):
    return re.sub(r"/\*.*?\*/", "", (STATIC / "css" / name).read_text(encoding="utf-8"), flags=re.S)


def _block(css, media):
    """What is inside `@media <media> { ... }`, every such block together."""
    return "\n".join(re.findall(rf"@media {re.escape(media)} \{{\n(.*?)\n\}}", css, re.S))


def _rule(css, selector):
    found = re.findall(rf"(?m)^\s*{re.escape(selector)} \{{([^}}]*)\}}", css)
    return re.sub(r"\s+", " ", " ".join(found)).strip()


class DetailsColumnTests(SimpleTestCase):
    """The details are a column from 1360px, which stays as the person left it."""

    @classmethod
    def setUpClass(cls):
        cls.node = _require_node()
        super().setUpClass()

    def _run(self, scenario, width=1440, store=None, blocked=False):
        template = (STATIC.parent / "templates" / "chatbot" / "chatbase.html").read_text(encoding="utf-8")
        early = re.search(r"</section>\s*<script>(.*?)</script>", template, re.S)[1]
        script = "\n".join((STATIC / "js" / name).read_text(encoding="utf-8") for name in ("overlay.js", "context-panel.js"))
        proc = run_node([self.node, "-e", COLUMN_RUNNER], json.dumps(
            {"early": early, "script": script, "scenario": scenario, "width": width, "store": store or {}, "blocked": blocked}), 60)
        self.assertEqual(proc.returncode, 0, proc.stderr[-1500:])
        return json.loads(proc.stdout)

    LEFT_OPEN = {"kazi_details_7": "open"}

    def test_it_starts_closed_and_the_persons_click_is_remembered(self):
        seen = self._run("""const start = [early, isOpen()]; ids.contextPanelToggle.click(); const opened = isOpen(); ids.x.click();
            return { start, opened, closed: !isOpen(), saved };""")
        self.assertEqual(seen, {"start": [False, False], "opened": True, "closed": True, "saved": ["open", "closed"]})

    def test_left_open_it_is_there_before_the_first_paint_and_takes_no_focus(self):
        seen = self._run("""return { early, open: isOpen(), focus: document.activeElement.id, expanded: ids.contextPanelToggle.attrs['aria-expanded'],
            shut: ids.chat.inert, role: ids.contextPanel.attrs.role || null, saved, loads: window.loads };""", store=self.LEFT_OPEN)
        self.assertEqual(seen, {"early": True, "open": True, "focus": "body", "expanded": "true", "shut": False, "role": None, "saved": [], "loads": 1})

    def test_it_is_remembered_for_one_person_only(self):
        seen = self._run("return [early, isOpen()];", store={"kazi_details_8": "open"})
        self.assertEqual(seen, [False, False])

    def test_going_narrow_and_wide_again_brings_it_back(self):
        seen = self._run("""ids.composer.focus(); resize(1300); const narrow = isOpen(); resize(1440);
            return { narrow, wide: isOpen(), saved, focus: document.activeElement.id };""", store=self.LEFT_OPEN)
        self.assertEqual(seen, {"narrow": False, "wide": True, "saved": [], "focus": "composer"})

    def test_a_sheet_does_not_change_what_was_left(self):
        for store, wide in ((self.LEFT_OPEN, True), ({}, False)):
            with self.subTest(wide=wide):
                seen = self._run("""const start = [early, isOpen()]; ids.contextPanelToggle.click(); const sheet = [isOpen(), ids.chat.inert, document.activeElement.id];
                    ids.x.click(); const closed = [isOpen(), ids.chat.inert]; ids.contextPanelToggle.click(); resize(1440); return { start, sheet, closed, wide: isOpen(), shut: ids.chat.inert, saved };""",
                                 width=1359, store=store)
                self.assertEqual(seen, {"start": [False, False], "sheet": [True, True, "x"], "closed": [False, False], "wide": wide, "shut": False, "saved": []})

    def test_blocked_storage_means_closed_and_the_button_still_works(self):
        seen = self._run("const start = [early, isOpen()]; ids.contextPanelToggle.click(); return [start, isOpen()];", blocked=True)
        self.assertEqual(seen, [[False, False], True])

    def test_it_is_not_drawn_again_while_someone_types_in_it_or_nobody_looks(self):
        seen = self._run("""const loads = () => { const before = window.loads; tick(); return window.loads - before; }; const idle = loads();
            ids.contacts.focus(); const typing = loads(); ids.composer.focus(); const elsewhere = loads(); document.hidden = true; return { idle, typing, elsewhere, hidden: loads() };""",
                         store=self.LEFT_OPEN)
        self.assertEqual(seen, {"idle": 1, "typing": 0, "elsewhere": 1, "hidden": 0})

    def test_a_half_written_note_survives_a_narrow_window(self):
        seen = self._run("""window.contextPanel.isAddingNote = true; resize(1300); resize(1440); const before = window.loads; tick();
            return [isOpen(), window.contextPanel.isAddingNote, window.loads - before];""", store=self.LEFT_OPEN)
        self.assertEqual(seen, [True, True, 0])

    def test_a_failed_refresh_leaves_a_form_alone(self):
        seen = self._run("""const box = ids.contextPanelContent, panel = window.contextPanel;
            const after = (note, contact) => { box.innerHTML = 'the form'; panel.isAddingNote = note; panel.isAddingContact = contact; panel.renderError(); return box.innerHTML; };
            return [after(true, false), after(false, true), after(false, false).includes('Try Again')];""")
        self.assertEqual(seen, ["the form", "the form", True])

    def test_activity_that_arrives_after_a_switch_is_not_shown_in_the_next_room(self):
        seen = self._run("""const panel = window.contextPanel; let drawn = 0, answer; panel.renderActivity = () => { drawn += 1; };
            global.fetch = () => new Promise((done) => { answer = () => done({ ok: true, json: async () => ({ actions: [{ id: 1 }] }) }); });
            const ask = async (leave) => { const wait = panel.loadActivity(); if (leave) panel.updateRoom('902'); answer(); await wait; return [drawn, panel.activity && panel.activity.actions.length]; };
            return (async () => [await ask(false), await ask(true)])();""")
        self.assertEqual(seen, [[1, 1], [1, None]])

    def test_an_older_list_does_not_replace_a_newer_one(self):
        seen = self._run("""const panel = window.contextPanel; const answers = []; panel.renderActivity = () => {};
            global.fetch = () => new Promise((done) => answers.push((id) => done({ ok: true, json: async () => ({ actions: [{ id }] }) })));
            return (async () => { const first = panel.loadActivity(), second = panel.loadActivity();
                answers[1](2); await second; answers[0](1); await first; return panel.activity.actions[0].id; })();""")
        self.assertEqual(seen, 2)

    OPENED = """const panel = window.contextPanel; let answer; const lines = [];
        const body = { input: '<b>in</b>', output: null, cut: true, receipt_id: 3 };
        global.fetch = () => new Promise((done) => { answer = () => done({ ok: true, json: async () => body }); });
        document.createElement = (tag) => ({ tag });
        const box = { appendChild: (el) => lines.push(el), set textContent(text) { lines.length = 0; } };
        const row = { open: true, dataset: { actionId: '7' }, querySelector: () => box };
        ids.contextPanel.querySelector = (s) => (s === '[data-action-id="7"]' ? row : null);
        """

    def test_an_opened_action_is_drawn_as_text(self):
        seen = self._run(self.OPENED + """return (async () => { const wait = panel.actionToggled(row); answer(); await wait;
            return lines.map((el) => [el.textContent, 'innerHTML' in el]); })();""")
        self.assertIn(["<b>in</b>", False], seen)
        self.assertEqual([line for line in seen if line[1]], [])

    def test_an_opened_action_that_arrives_after_a_switch_is_dropped(self):
        seen = self._run(self.OPENED + """return (async () => { const wait = panel.actionToggled(row); panel.roomId = '902';
            answer(); await wait; return Object.keys(panel.actionBodies); })();""")
        self.assertEqual(seen, [])

    def test_a_tab_whose_data_is_missing_does_not_say_there_is_none(self):
        seen = self._run("""const panel = window.contextPanel, box = ids.contextPanelContent; panel.tab = 'notes'; panel.contextData = null;
            panel.renderContext(); const waiting = box.innerHTML; panel.contextFailed = true; panel.renderContext();
            return [waiting.includes('spinner'), waiting.includes('No notes'),
                box.innerHTML.includes('Try Again'), box.innerHTML.includes('No notes')];""")
        self.assertEqual(seen, [True, False, True, False])

    def test_the_contact_list_holds_your_own_and_the_rooms_without_a_double(self):
        seen = self._run("""const panel = window.contextPanel, box = {}, badge = {}; panel.escapeHtml = String;
            panel.panel = { querySelector: (s) => (s === '[data-toggle-section="contacts"] .notes-count' ? badge : null) };
            panel.contextData = { contacts: [{ id: 2, name: 'Team Tom', room_id: 901, mine: true }, { id: 3, name: 'Bobs Ben', room_id: 901, mine: false }, { id: 4, name: 'Own Zoe', room_id: 901, mine: true }] };
            global.fetch = async (url) => { return { ok: true, json: async () => ({ contacts: url.includes('search') ? [] : [{ id: 1, name: 'Own Mary', room_id: null }, { id: 2, name: 'Team Tom', room_id: 901 }] }) }; };
            return (async () => { await panel._loadContactsSection(box);
                return [['Own Mary', 'Team Tom', 'Bobs Ben', 'Own Zoe'].map((name) => box.innerHTML.split(name).length - 1), box.innerHTML.split('fa-globe').length - 1,
                    badge.textContent, badge.hidden, [1, 2, 3, 4].map((id) => box.innerHTML.includes(`data-delete-contact="${id}"`))]; })();""")
        self.assertEqual(seen, [[1, 1, 1, 1], 1, 4, False, [True, True, False, True]])

    MANY = """const panel = window.contextPanel, list = {}, badge = {}; panel.escapeHtml = String; panel.isOpen = false;
        const names = (n, from = 1) => Array.from({ length: n }, (_, at) => ({ id: from + at, name: `Person ${from + at};`, email: `p${from + at}@example.com`, room_id: 901 }));
        const button = { focus: () => { button.focused = true; } };
        panel.panel = { querySelector: (s) => ({ '#contactList': list, '[data-toggle-section="contacts"] .notes-count': badge, '[data-more-contacts]': button }[s] || null) };
        const drawn = () => (list.innerHTML.match(/Person \\d+;/g) || []).length;
        const click = (what) => panel.handlePanelClick({ preventDefault() {}, target: { closest: (s) => (s === `[data-${what}]` ? button : null) } });
        """

    def test_many_contacts_start_with_the_first_few(self):
        seen = self._run(self.MANY + """const at = (n) => { panel.contextData = { contacts: names(n) }; panel.allContacts = false; panel.searchContacts(''); return [drawn(), list.innerHTML.includes('Show all')]; };
            const start = [at(5), at(6), at(30)]; const words = list.innerHTML.includes('>Show all 30<');
            click('more-contacts'); const all = [drawn(), list.innerHTML.includes('>Show fewer<'), button.focused];
            click('more-contacts'); return [start, words, all, drawn()];""")
        self.assertEqual(seen, [[[5, False], [4, True], [4, True]], True, [30, True, True], 4])

    def test_a_contact_that_is_not_yours_is_found_too(self):
        seen = self._run(self.MANY + """panel.contextData = { contacts: names(8) }; const asked = [];
            global.fetch = async (url) => { asked.push(url.split('q=')[1]); return { ok: true, json: async () => ({ contacts: url.includes('Per') ? names(1, 90) : [] }) }; };
            return (async () => { await panel.searchContacts('p7@EXAMPLE'); const one = [drawn(), list.innerHTML.includes('Person 7;')];
                await panel.searchContacts('Per'); const both = [drawn(), list.innerHTML.includes('Person 90;')];
                await panel.searchContacts('nobody'); const none = list.innerHTML; await panel.searchContacts('');
                return [one, both, none.includes('No contact with that name'), none.includes('No contacts yet'), drawn(), asked.length]; })();""")
        self.assertEqual(seen, [[1, True], [9, True], True, False, 4, 3])

    def test_an_older_search_does_not_replace_a_newer_one(self):
        seen = self._run(self.MANY + """panel.contextData = { contacts: [] }; const answers = [];
            global.fetch = () => new Promise((done) => answers.push((id) => done({ ok: true, json: async () => ({ contacts: names(1, id) }) })));
            return (async () => { const first = panel.searchContacts('a'), second = panel.searchContacts('ab');
                answers[1](2); await second; answers[0](1); await first; const now = list.innerHTML.includes('Person 2;');
                const third = panel.searchContacts('b'); panel.searchContacts(''); answers[2](3); await third; return [now, list.innerHTML.includes('No contacts yet')]; })();""")
        self.assertEqual(seen, [True, True])

    def test_the_list_fills_up_again_when_a_contact_is_deleted(self):
        seen = self._run(self.MANY + """panel.contextData = { contacts: names(7) }; panel.getCookie = () => ''; const search = { value: '' }, row = { remove() {} };
            const find = panel.panel.querySelector; panel.panel.querySelector = (s) => (s === '[data-contact-search]' ? search : s.startsWith('[data-contact-id') ? row : find(s));
            global.fetch = async () => ({ ok: true }); return (async () => { await panel.deleteContact(1); return [drawn(), list.innerHTML.includes('Person 1;'), list.innerHTML.includes('Show all 6')]; })();""")
        self.assertEqual(seen, [4, False, True])

    def test_the_next_room_starts_short_again(self):
        seen = self._run("""const panel = window.contextPanel; let ran = 0; panel.allContacts = true; panel.openTexts.add('summary'); panel.contactSearchTimeout = setTimeout(() => { ran += 1; }, 5);
            panel.updateRoom('902'); return new Promise((done) => setTimeout(() => done([panel.allContacts, panel.openTexts.size, ran]), 30));""")
        self.assertEqual(seen, [False, 0, 0])

    def test_the_keyboard_goes_to_the_new_button_after_a_refresh(self):
        seen = self._run("""const panel = window.contextPanel, box = ids.contextPanelContent; panel.escapeHtml = String; panel.tab = 'notes';
            panel.contextData = { recent_notes: [{ id: 7, type: 'written', content: 'a'.repeat(300), priority: 'low' }], notes_total: 1 };
            const old = { dataset: { wholeText: '7' } }, fresh = { focus() { document.activeElement = fresh; } }, asked = [];
            ids.contextPanel.querySelector = (s) => { asked.push(s); return fresh; };
            Object.defineProperty(box, 'innerHTML', { set() { document.activeElement = document.body; } });
            document.activeElement = old; panel.renderContext(); const back = document.activeElement === fresh;
            document.activeElement = ids.composer; panel._giveFocusBack(); return [back, asked, document.activeElement === ids.composer];""")
        self.assertEqual(seen, [True, ['[data-whole-text="7"]'], True])

    def test_fifty_of_your_own_may_not_be_all_of_them(self):
        seen = self._run("""const panel = window.contextPanel; panel.contextData = {}; const count = (n) => { panel.ownContacts = Array.from({ length: n }, (_, id) => ({ id })); return String(panel._contactCount()); };
            return [count(49), count(50)];""")
        self.assertEqual(seen, ["49", "50+"])

    def test_the_notes_say_when_there_are_more(self):
        seen = self._run("""const panel = window.contextPanel, box = {}; panel.escapeHtml = String; const note = { type: 'written', content: 'x', priority: 'low' };
            return [[2, 1], [2, 2], [0, 5], [2, 40]].map(([n, notes_total]) => { panel.contextData = { recent_notes: Array(n).fill(note), notes_total }; panel._loadNotesSection(box);
                return (box.innerHTML.match(/These .* room\\./) || [null])[0]; });""")
        self.assertEqual(seen, [None, None, None, "These 2 matter most now. 40 are kept in this room."])

    def test_a_long_text_starts_with_its_first_lines_and_opens(self):
        seen = self._run("""const panel = window.contextPanel; panel.escapeHtml = (text) => String(text).split('<').join('&lt;');
            const long = [`<b>${'a'.repeat(277)}`, `<b>${'a'.repeat(278)}`, 'a\\n'.repeat(6), 'short'].map((text) => { const html = panel.renderLong('note-content', text, 1);
                return [html.includes('is-long'), html.includes('Show more'), html.includes('<b>')]; });
            const text = { textContent: 'A', classList: { on: true, toggle(name, on) { this.on = on; } } };
            const button = { previousElementSibling: text, dataset: { wholeText: '7' }, attrs: { 'aria-expanded': 'false', 'aria-label': 'Show more: A' }, getAttribute(k) { return this.attrs[k]; }, setAttribute(k, v) { this.attrs[k] = v; } };
            const click = () => { panel.handlePanelClick({ target: { closest: (s) => (s === '[data-whole-text]' ? button : null) } }); return [text.classList.on, button.attrs['aria-label'], button.textContent, panel.renderLong('note-content', 'a'.repeat(300), 7).includes('is-long')]; };
            return [long, click(), click()];""")
        self.assertEqual(seen, [[[False] * 3, [True, True, False], [True, True, False], [False] * 3], [False, "Show less: A", "Show less", False], [True, "Show more: A", "Show more", True]])

    def test_the_contact_count_has_its_place_before_the_list_is_there(self):
        seen = self._run("""const panel = window.contextPanel; const count = (contacts) => { panel.contextData = { contacts }; return panel._getSectionBadge('contacts'); };
            return [count(undefined), count([{}, {}])];""")
        self.assertEqual(seen, ['<span class="notes-count" hidden>0</span>', '<span class="notes-count">2</span>'])

    def test_a_folded_contact_list_keeps_its_count_in_this_room_only(self):
        seen = self._run("""const panel = window.contextPanel; panel.escapeHtml = String; panel.panel = { querySelector: () => null, dataset: {} }; panel.contextData = {};
            global.fetch = async () => ({ ok: true, json: async () => ({ contacts: [{ id: 1, name: 'Own Mary', room_id: null }] }) });
            return (async () => { await panel._loadContactsSection({}); panel.contextData = {}; const folded = panel._getSectionBadge('contacts');
                panel.updateRoom(902); panel.contextData = {}; return [folded, panel._getSectionBadge('contacts')]; })();""")
        self.assertEqual(seen, ['<span class="notes-count">1</span>', '<span class="notes-count" hidden>0</span>'])

    def test_a_late_delete_leaves_another_rooms_count(self):
        seen = self._run("""const panel = window.contextPanel, badge = { textContent: '1' }; let answer;
            panel.panel = { querySelector: (s) => (s.startsWith('[data-toggle') ? badge : null), dataset: {} }; panel.contextData = { contacts: [{ id: 1 }] };
            panel.getCookie = () => ''; global.fetch = () => new Promise((resolve) => { answer = resolve; });
            return (async () => { const late = panel.deleteContact('1'); panel.updateRoom(902); panel.contextData = { contacts: [{ id: 9 }] };
                answer({ ok: true }); await late; return [badge.textContent, !!badge.hidden, panel.contextData.contacts.length]; })();""")
        self.assertEqual(seen, ["1", False, 1])

    def test_a_contact_list_that_does_not_load_says_so(self):
        seen = self._run("""const panel = window.contextPanel, box = {}; panel.escapeHtml = String; panel.panel = { querySelector: () => null }; panel.contextData = {}; console.error = () => {};
            const after = async (answer) => { global.fetch = answer; await panel._loadContactsSection(box); return [box.innerHTML.includes('Could not load'), box.innerHTML.includes('No contacts yet')]; };
            return (async () => [await after(async () => ({ ok: false })), await after(async () => { throw new Error('gone'); })])();""")
        self.assertEqual(seen, [[True, False], [True, False]])

    def test_a_deleted_contact_does_not_come_back(self):
        seen = self._run("""const panel = window.contextPanel; let gone = 0; const badge = { textContent: '2' };
            panel.panel = { querySelector: (s) => (s.startsWith('[data-toggle') ? badge : { remove() { gone += 1; } }) }; panel.contextData = { contacts: [{ id: 1 }, { id: 2 }] };
            panel.getCookie = () => ''; global.fetch = async () => ({ ok: true }); return (async () => { await panel.deleteContact('2');
                return [gone, panel.contextData.contacts.map((c) => c.id), Number(badge.textContent)]; })();""")
        self.assertEqual(seen, [1, [1], 1])

    def test_a_folded_section_loads_again_after_another_tab_was_shown(self):
        seen = self._run("""const panel = window.contextPanel, loaded = [], part = { classList: { contains: () => false, toggle() {} } };
            panel._loadSectionState = panel._saveSectionState = panel._loadNotesSection = () => {}; panel.panel = { querySelector: () => part };
            panel.loadSection = (id) => { loaded.push(id); panel.sectionLoaded[id] = true; };
            panel.contextData = {}; panel.sectionExpanded = { summary: false, contacts: true };
            panel.sectionLoaded = { summary: true, contacts: true };
            panel.tab = 'notes'; panel.renderContext(); panel.tab = 'context'; panel.renderContext(); const shown = loaded.splice(0);
            ['summary', 'contacts'].forEach((id) => panel.toggleSection(id)); return [shown, loaded];""")
        self.assertEqual(seen, [["contacts"], ["summary"]])

    GROUPS = """const panel = window.contextPanel; let id = 100;
        const step = (turn, summary, status = 'success', outcome = 'Done') => ({ id: id--, turn, summary, status, outcome, by_helper: false, created_at: '2026-12-26T09:00:00Z' });
        const FAILED = ['error', 'Failed, exit code 7'], NO = ['cancelled', 'Declined, did not run'];
        const groups = (actions, state = 'completed', steps = 0, partly_done = false) => panel.groupActions({ actions, requests: { a: { asked: 'Clean up', state, steps, partly_done }, b: { asked: '', state: 'completed', steps: 0 } } });
        """

    def test_actions_are_grouped_by_request_with_steps_in_order_and_repeats_together(self):
        seen = self._run(self.GROUPS + """return groups([step('b', 'z'), step('a', 'three'), step('b', 'y'), step('a', 'mv'), step('a', 'mv'),
                step('a', 'mv', ...FAILED), step('a', 'cut…'), step('a', 'cut…')])
            .map((group) => [group.key, group.asked, group.runs.map((run) => [run[0].summary, run.length])]);""")
        self.assertEqual(seen, [["b", "An earlier request", [["y", 1], ["z", 1]]],
                                ["a", "Clean up", [["cut…", 1], ["cut…", 1], ["mv", 1], ["mv", 2], ["three", 1]]]])

    def test_a_folded_request_says_what_failed_and_never_all_done_beside_it(self):
        seen = self._run(self.GROUPS + """return [
            [step('a', 'x'), step('a', 'y')], [step('a', 'x')], [step('a', 'x'), step('a', 'y', ...FAILED), step('a', 'z', ...NO)],
            [step('a', 'y', ...NO)], [step('a', 'y', 'error', 'Stopped by the safety rules')], [step('a', 'x'), step('a', 'y', 'cancelled', 'Undone')],
            [step('a', 'x'), step('a', 'y', 'pending', 'Outcome unknown')],
            [step('a', 'x'), step('a', 'y', 'error', 'Failed or did not run')], [step('a', 'y', 'error', 'Failed or did not run')],
        ].map((actions) => { const [group] = groups(actions); return [group.count, group.bad, group.rest]; });""")
        self.assertEqual(seen, [
            ["2 steps", "", "all done"], ["1 step", "", "done"], ["3 steps", "1 failed", "1 did not run"],
            ["1 step", "", "Declined, did not run"], ["1 step", "1 stopped", ""], ["2 steps", "", "1 undone"],
            ["2 steps", "", "1 unclear"], ["2 steps", "", "1 unclear"], ["1 step", "", "Failed or did not run"]])

    def test_a_partly_done_request_says_so_beside_what_failed(self):
        seen = self._run(self.GROUPS + """const show = (actions, partly) => {
                const [group] = groups(actions, 'failed', 0, partly); return [group.count, group.bad, group.partly || '', group.rest]; };
            return [show([step('a', 'x'), step('a', 'y', ...FAILED)], true), show([step('a', 'x')], true), show([step('a', 'x')], false)];""")
        self.assertEqual(seen, [["2 steps", "1 failed", "partly done", ""], ["1 step", "", "partly done", ""], ["1 step", "", "", "did not finish"]])

    def test_a_request_whose_older_steps_are_not_listed_does_not_claim_that_all_is_done(self):
        seen = self._run(self.GROUPS + """return groups([step('a', 'x'), step('b', 'y')], 'completed', 9).map((group) => [group.count, group.rest]);""")
        self.assertEqual(seen, [["9 steps", ""], ["1 step", "done"]])

    def test_a_request_is_all_done_only_when_it_has_ended_well(self):
        seen = self._run(self.GROUPS + """const say = (state, ...more) => { const [group] = groups([step('a', 'x', ...more), step('a', 'y')], state); return [group.bad, group.rest]; };
            return [say('running'), say('paused'), say('failed'), say('expired'), say('cancelled'), say('running', ...FAILED), say('cancelled', ...NO)];""")
        self.assertEqual(seen, [["", "still working"], ["", "waiting for you"], ["", "did not finish"], ["", "did not finish"],
                                ["", "then stopped"], ["1 failed", "still working"], ["", "1 did not run"]])

    def test_a_repeat_keeps_its_name_when_the_list_loses_its_oldest_steps(self):
        seen = self._run("""const panel = window.contextPanel, run = (...ids) => ids.map((id) => ({ id }));
            return [panel.nameRuns([run(1, 2, 3), run(4)]), panel.nameRuns([run(2, 3, 5), run(4)]), panel.nameRuns([run(3), run(6), run(5)])];""")
        self.assertEqual(seen, [["run:1", "run:4"], ["run:1", "run:4"], ["run:1", "run:6", "run:5"]])

    def test_a_request_that_holds_the_keyboard_is_not_folded_by_a_new_one(self):
        seen = self._run("""const el = (open, holds) => ({ open, contains: () => holds });
            return [[true, true], [true, false], [false, true]].map(([open, holds]) => window.contextPanel.isUnfolded('turn:a', [], false, el(open, holds)));""")
        self.assertEqual(seen, [True, False, False])

    def test_only_the_newest_request_is_open_unless_the_person_chose_or_reads_inside(self):
        seen = self._run("""const panel = window.contextPanel, open = (newest) => panel.isUnfolded('turn:a', [{ id: 5 }], newest);
            const seen = [open(true), open(false)]; panel.openActions.add('5'); seen.push(open(false));
            panel.folds['turn:a'] = false; seen.push(open(true)); panel.folds['turn:a'] = true; panel.openActions.clear(); seen.push(open(false));
            panel.updateRoom('902'); seen.push(open(false)); return seen;""")
        self.assertEqual(seen, [True, False, True, False, True, False])

    def test_the_chosen_tab_is_remembered_and_an_unknown_one_is_not_used(self):
        for stored, tab in (("notes", "notes"), ("memory", "activity"), (None, "activity")):
            with self.subTest(stored=stored):
                store = {"kazi_panel_tab": stored} if stored else {}
                self.assertEqual(self._run("return window.contextPanel.tab;", store=store), tab)
        self.assertEqual(self._run("window.contextPanel.renderContext = () => {}; window.contextPanel.showTab('context'); "
                                   "return localStorage.getItem('kazi_panel_tab');"), "context")
        self.assertEqual(self._run("return window.contextPanel.tab;", blocked=True), "activity")

    def test_an_action_that_ends_refreshes_the_open_activity_of_its_own_room(self):
        seen = self._run("""const panel = window.contextPanel; let asked = 0; panel.loadActivity = () => { asked += 1; };
            global.setTimeout = (fn) => { fn(); return 0; }; const after = (room) => { panel.activityChanged(room); return asked; };
            const closed = after('901'); ids.contextPanelToggle.click(); asked = 0; return { closed, own: after('901'), other: after('902') };""")
        self.assertEqual(seen, {"closed": 0, "own": 1, "other": 1})

    def test_opening_the_panel_asks_for_what_kazi_did_while_it_was_closed(self):
        seen = self._run("""const panel = window.contextPanel; let asked = 0; panel.loadActivity = () => { asked += 1; };
            ids.contextPanel.dataset.loaded = 'true'; ids.contextPanelToggle.click(); const activity = asked;
            ids.x.click(); panel.tab = 'notes'; ids.contextPanelToggle.click(); return { activity, notes: asked - activity };""")
        self.assertEqual(seen, {"activity": 1, "notes": 0})

    def test_opening_the_panel_tells_the_parts_of_the_room(self):
        seen = self._run("""const panel = window.contextPanel, told = []; window.KaziRooms = { hear: (...all) => told.push(all) };
            ids.contextPanel.dataset.loaded = 'true'; return ['people', 'context', 'notes'].map((tab) => {
                panel.tab = tab; ids.contextPanelToggle.click(); ids.x.click(); return told.splice(0); });""")
        self.assertEqual(seen, [[["901", "panel", {}]], [["901", "panel", {}]], []])

    def test_the_column_and_the_sheet_change_over_at_the_same_width(self):
        css = _css("chat.css")
        self.assertIn("position: absolute;", _rule(css, "#chatApp .context-panel"))
        wide = _block(css, "(min-width: 1360px)")
        self.assertRegex(_rule(wide, "#chatApp .context-panel"), "position: static; width: 332px;")
        self.assertEqual(_rule(wide, "#chatApp .context-panel:not(.open)"), "display: none;")
        self.assertIn("'(max-width: 1359.98px)'", (STATIC / "js" / "context-panel.js").read_text(encoding="utf-8"))

    def test_a_closed_sheet_takes_no_focus(self):
        self.assertIn("visibility: hidden;", _rule(_css("chat.css"), "#chatApp .context-panel:not(.open)"))

    def test_one_sheet_describes_the_frame(self):
        frame = re.compile(r"(?m)^\s*([^{}\n]*\.context-panel(?:\.open|:not\(\.open\))?) \{")
        for name in ("context-panel.css", "kazi-theme.css", "chatbase.css"):
            with self.subTest(name):
                self.assertEqual(frame.findall(_css(name)), [])
        self.assertGreaterEqual(len(frame.findall(_css("chat.css"))), 5)


class ChatFrameTests(RoomPage):
    """The page as it is served, and its sheets."""

    def test_the_details_are_inside_the_frame(self):
        frame = self.html.index('<div id="chatApp"')
        panel = self.html.index('id="contextPanel"')
        self.assertRegex(self.html[frame:frame + 200], r'data-details-key="kazi_details_\d+"')
        between = self.html[frame:panel]
        self.assertEqual(len(re.findall(r"<div\b", between)) - between.count("</div>"), 1)

    def test_a_phone_goes_back_to_its_list_of_chats(self):
        button = re.search(r'<button class="icon-btn only-phone" id="menuToggle".*?</button>', self.html, re.S)[0]
        self.assertIn('aria-label="Back to chats"', button)
        self.assertIn("#arrow-left", button)
        phone = _rule(_block(_css("chat.css"), "(max-width: 767.98px)"), "#chatApp .people-list")
        self.assertRegex(phone, r"inset: 0 0 var\(--app-tabbar-height\);")
        self.assertNotIn("width:", phone)

    def test_the_chat_reaches_the_edges_and_clears_them(self):
        self.assertRegex(self.html, r'<meta name="viewport" content="[^"]*viewport-fit=cover, interactive-widget=resizes-content">')
        tokens = _css("tokens.css")
        for name, side in (("sidebar-width", "left"), ("rail-width", "left"), ("tabbar-height", "bottom")):
            with self.subTest(name):
                self.assertRegex(tokens, rf"--app-{name}: calc\(\d+px \+ env\(safe-area-inset-{side}, 0px\)\);")

    def test_the_height_follows_what_can_be_seen(self):
        css = _css("chat.css")
        self.assertRegex(_rule(css, "#chatApp"), r"top: var\(--view-top, 0\);")
        self.assertIn("overflow: clip;", _rule(css, "#chatApp"))  # not `hidden`, which a script can still scroll
        self.assertRegex(_rule(css, "#chatApp"), r"height: calc\(var\(--view-height, 100dvh\) - env\(safe-area-inset-top, 0px\)\);")
        for name in ("chat.css", "context-panel.css"):
            with self.subTest(name):
                self.assertEqual(re.findall(r"\b\d+vh\b", _css(name)), [])

    def test_the_list_and_the_conversation_are_one_wall(self):
        css = _css("chat.css")
        for box in ("people-list", "chat-container"):
            with self.subTest(box):
                self.assertRegex(_rule(css, f"#chatApp .{box}"), r"background: var\(--brick\)[^;]*, var\(--paper\);")

    def test_a_line_of_text_has_a_limit_and_a_table_does_not_keep_to_it(self):
        css = _css("chat.css")
        self.assertRegex(_rule(css, "#chatApp .message"), r"max-width: min\(var\(--line-length\) \+ 34px, 100%\);")
        self.assertEqual(_rule(css, "#chatApp .message:where(:has(table, pre))"), "max-width: min(max(640px, var(--line-length) + 34px), 100%);")
        self.assertEqual(_rule(css, "#chatApp .message :is(p, ul, ol, blockquote)"), "max-width: var(--line-length);")
        self.assertRegex(_rule(css, "#chatApp .my-message"), r"^max-width: min\(440px, 86%\);")

    VIEW = """const root = {}, html = page.run('document.documentElement'); html.clientHeight = 844;
        html.style = { setProperty: (k, v) => { root[k] = v; }, removeProperty: (k) => { delete root[k]; } };
        const see = (height, scale = 1, offsetTop = 0) => { page.run('window').visualViewport = { height, scale, offsetTop }; page.run('fitChatToView()'); return { ...root }; };
    """

    def test_a_keyboard_over_the_page_leaves_the_chat_what_can_be_seen(self):
        seen = self._run(self.VIEW + "return [see(844), see(508), see(508, 1, 120), see(390), see(844)];")
        self.assertEqual(seen, [{}, {"--view-height": "508px", "--view-top": "0px"}, {"--view-height": "508px", "--view-top": "120px"},
                                {"--view-height": "390px", "--view-top": "0px"}, {}])

    def test_two_fingers_are_not_a_keyboard(self):
        seen = self._run(self.VIEW + "return [see(422, 2, 200), see(254, 2, 200)];")
        self.assertEqual(seen, [{}, {"--view-height": "508px", "--view-top": "0px"}])

    SIZE = """const box = page.id('chat-rooms-container'); Object.assign(box, { scrollHeight: 2000, clientHeight: 700, scrollTop: 1300 });
        page.run("window.ResizeObserver = class { constructor(fn) { window.resized = fn; } observe(el) { window.watched = el.id; } }; getChatScrollContainer()._kaziScrollTracking = false; bindChatScrollTracking();");
    """

    def test_a_new_size_keeps_the_newest_message_and_leaves_a_reader_alone(self):
        seen = self._run(self.SIZE + """const at = (following) => { page.run(`chatScroll.setFollowing(${following})`); box.scrollTop = 900; page.run('resized()'); return box.scrollTop; };
            return [page.run('watched'), at(true), at(false)];""")
        self.assertEqual(seen, ["chat-rooms-container", 2000, 900])

    def test_a_growing_message_box_keeps_the_newest_message_and_leaves_a_reader_alone(self):
        seen = self._run(self.SIZE + """page.id('chat-message-input').scrollHeight = 90;
            const type = (following) => { page.run(`chatScroll.setFollowing(${following})`); box.scrollTop = 900; page.run("document.querySelector('#chat-message-input')").dispatchEvent({ type: 'input' }); return box.scrollTop; };
            return [type(true), type(false)];""")
        self.assertEqual(seen, [2000, 900])


# Only its page and its runner are wanted here: the checks it holds run in their own module.
for _name in [name for name in dir(RoomPage) if name.startswith("test_")]:
    setattr(ChatFrameTests, _name, None)
del RoomPage
