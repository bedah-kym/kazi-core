"""After a room switch, every room control acts on the room on screen (#485).

Runs the inline script of the served page with the shipped ``main.js``, ``calendar.js``,
``search.js``, ``context-panel.js``, ``message-actions.js``, ``voice-assistant.js`` and ``voice-check.js`` on a small DOM. The network's answers are held until a
scenario gives them. The same promises are checked in a real browser by ``e2e/harness/rooms.js``.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from chatbot.models import Chatroom, Member
from chatbot.test_today_page_v2 import _require_node
from tests.turn_store_node import run_node

JS = Path(__file__).resolve().parent / "static" / "js"

RUNNER = r"""
const vm = require('vm');
const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
class El {
    constructor(id) { Object.assign(this, { id: id || '', dataset: {}, style: {}, attrs: {}, childNodes: [], files: [], on: {}, value: '', innerHTML: '', textContent: '', parts: {}, names: new Set() });
        const names = this.names;
        this.classList = { add: (...n) => n.forEach((x) => names.add(x)), remove: (...n) => n.forEach((x) => names.delete(x)), contains: (n) => names.has(n),
            toggle: (n, want) => { if (want === undefined ? !names.has(n) : want) names.add(n); else names.delete(n); } }; }
    addEventListener(type, fn) { (this.on[type] = this.on[type] || []).push(fn); }
    dispatchEvent(event) { event.target = event.target || this; event.preventDefault = event.preventDefault || (() => {}); event.composedPath = event.composedPath || (() => [event.target]); (this.on[event.type] || []).forEach((fn) => fn(event)); }
    setAttribute(k, v) { this.attrs[k] = String(v); }
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
    removeAttribute(k) { delete this.attrs[k]; }
    querySelector(s) { return (this.parts[s] = this.parts[s] || new El()); }
    querySelectorAll() { return []; }
    get content() { return { firstElementChild: { cloneNode: () => new El() } }; } // of a <template>
    replaceChildren(...els) { this.childNodes = els; } remove() { this.gone = true; } focus() { document.activeElement = this; } appendChild(el) { return el; } append() {} prepend() {} scrollIntoView() {}
    contains(el) { return el === this; } closest() { return null; } matches() { return false; } hidePopover() {} showPopover() {} open = false;
    showModal() { this.open = true; dialogs.add(this); } close() { this.open = false; dialogs.delete(this); log.closed += 1; }
}
const dialogs = new Set(); // the ones on screen, as the browser keeps them
const document = new El('document');
const byId = {}, lists = {};
Object.assign(document, {
    body: new El('body'), documentElement: new El('html'), cookie: '',
    getElementById: (id) => (byId[id] = byId[id] || new El(id)),
    querySelector: (s) => (s === '.menu:popover-open' ? null : s === 'dialog[open]' ? [...dialogs][0] || null : /^#[\w-]+$/.test(s) ? document.getElementById(s.slice(1)) : El.prototype.querySelector.call(document, s)),
    querySelectorAll: (s) => (s === 'dialog[open]' ? [...dialogs] : lists[s] || []),
    createElement: () => new El(), createElementNS: () => new El(), createTextNode: () => new El(),
    createTreeWalker: () => ({ nextNode: () => null }),
});
const asked = [], timers = [], onWindow = new El(), log = { alerts: [], opened: [], closed: 0, pushed: [], reloads: 0 };
const sandbox = {
    document, console: { log() {}, warn() {}, error() {} }, alert: (m) => log.alerts.push(m), WebSocket: class { static OPEN = 1; constructor() { sandbox.socket = this; } },
    FormData: class { constructor() { this.sent = []; } append(name, value) { this.sent.push([name, value]); } }, AbortController, setTimeout: (fn) => timers.push(fn), encodeURIComponent, clearTimeout: (id) => { if (id) timers[id - 1] = () => {}; }, setInterval: () => 0, clearInterval() {}, requestAnimationFrame() {},
    localStorage: { getItem: () => null, setItem() {} }, history: { pushState: (state, title, url) => { log.pushed.push(url); sandbox.location.pathname = url; } },
    location: { host: 'test', protocol: 'http:', pathname: '', reload: () => { log.reloads += 1; } }, NodeFilter: {},
    CustomEvent: class { constructor(type, init) { this.type = type; Object.assign(this, init); } },
    matchMedia: () => ({ matches: input.phone, addEventListener() {} }), Calendly: { initInlineWidget: (o) => log.opened.push(o.url) }, open: (url) => log.opened.push(url),
    fetch: (url, options) => new Promise((resolve, reject) => asked.push({ url, method: (options && options.method) || 'GET', body: options && options.body, resolve, reject })),
    addEventListener: (type, fn) => onWindow.addEventListener(type, fn), ReconnectingWebSocket: class { constructor() { this.readyState = 1; } send() {} },
};
sandbox.window = sandbox;
vm.createContext(sandbox);
const run = (code) => vm.runInContext(code, sandbox);
const settle = () => new Promise((r) => setImmediate(() => setImmediate(r)));
// Answers the oldest open request whose url holds `part`.
const answer = async (part, json, status = 200) => {
    const at = asked.findIndex((r) => !r.done && r.url.includes(part));
    if (at < 0) throw new Error(`nothing asked for ${part}: ${asked.map((r) => r.url)}`);
    asked[at].done = true;
    asked[at].resolve({ ok: status < 400, status, json: async () => json });
    await settle();
};
const labels = [new El()], menus = [new El()];
lists['.model-selector-label'] = labels; lists['.model-selector-menu'] = menus;
const page = {
    id: (id) => document.getElementById(id), sandbox, run, settle, answer, asked, log, lists, timers, El,
    // `#room-li-<id>` as the page draws it, then the click on it.
    go: async (id, peer = '') => {
        const row = page.id(`room-li-${id}`);
        Object.assign(row.dataset, { peer, ai: 'false' });
        run(`switchRoom({ preventDefault() {} }, '${id}', 'Room ${id}')`);
        await settle();
    },
    // The browser's Back or Forward: the address changes first, then the page is told.
    back: async (id, state = null) => { sandbox.location.pathname = `/chatbot/home/${id}/`; onWindow.dispatchEvent({ type: 'popstate', state }); await settle(); },
    load: () => onWindow.dispatchEvent({ type: 'load' }),
    model: () => labels[0].textContent,
    pick: (id) => { const option = new El(); option.setAttribute('data-model', id); menus[0].dispatchEvent({ type: 'click', target: { closest: () => option } }); },
    meeting: () => page.id('profileScheduleBtn').style.display !== 'none',
};
(async () => {
    page.id('profileScheduleBtn').style.display = 'none';
    input.scripts.forEach(run);
    run('initRoom = () => {}; loadOlderMessages = () => {};'); // the socket is not under test
    const booting = (document.on.DOMContentLoaded || []).filter((fn) => input.boot.some((word) => String(fn).includes(word)));
    booting.forEach((fn) => fn({}));
    await settle();
    const result = await new (Object.getPrototypeOf(async () => {}).constructor)('page', input.scenario)(page);
    process.stdout.write(JSON.stringify(result));
})().catch((err) => { console.error(err); process.exit(1); });
"""

FIRST = 901  # the room the page opens in; the scenarios switch to rooms 2, 3 and 4
MODELS = """const models = [['openai/one', 'Model One'], ['deepseek/two', 'Model Two']]
    .map(([id, label]) => ({ id, label, provider: id.split('/')[0], tier: 'fast' }));
const says = (selected) => ({ models, selected });
"""


class RoomSwitchTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.node = _require_node()  # first: a skip after super() would leave its transaction open
        super().setUpClass()

    def setUp(self):
        user = get_user_model().objects.create_user("room-switch", "room-switch@example.com", "fake-pass")
        member, _ = Member.objects.get_or_create(User=user)
        # The new user's own first room takes the next free number, and late in a full run that can be FIRST.
        Chatroom.objects.filter(pk=FIRST).delete()
        self.room = Chatroom.objects.create(pk=FIRST)
        self.room.participants.add(member)
        self.client.force_login(user)
        self.html = self.client.get(reverse("chatbot:bot-home", args=[self.room.id])).content.decode()

    def _run(self, scenario, boot=(), peer="", extra=(), phone=False):
        """Opens the page in room FIRST, runs the DOMContentLoaded handlers named in `boot`, then the scenario."""
        scripts = re.findall(r"<script\b[^>]*>(.*?)</script\b[^>]*>", self.html, re.I | re.S)
        inline = [s for s in scripts if "handleInviteUser" in s or "model-selector-menu" in s]
        self.assertEqual(len(inline), 2)
        first = f"var roomName = {FIRST}; window.currentRoomId = roomName; window.otherUser = {json.dumps(peer)};"
        shipped = [(JS / name).read_text(encoding="utf-8") for name in ("overlay.js", "main.js", "calendar.js", "search.js", "context-panel.js", "message-actions.js", "voice-assistant.js", "voice-check.js", *extra)]
        payload = {"scripts": [inline[0], first, inline[1], *shipped], "scenario": scenario, "boot": list(boot), "phone": phone}
        proc = run_node([self.node, "-e", RUNNER], json.dumps(payload), 60)
        self.assertEqual(proc.returncode, 0, proc.stderr[-1500:])
        return json.loads(proc.stdout)

    def _models(self, scenario, **kwargs):
        return self._run(MODELS + scenario, boot=["model-selector-menu"], **kwargs)

    def test_the_export_link_follows_the_room(self):
        export = reverse("chatbot:export-chat", args=[self.room.id])
        self.assertIn(f'id="exportChatLink" href="{export}"', self.html)
        href = self._run("await page.go('2'); return page.id('exportChatLink').getAttribute('href');")
        self.assertEqual(href, reverse("chatbot:export-chat", args=[2]))

    def test_back_and_forward_show_the_room_in_the_address(self):
        seen = self._run("""const said = [];
            page.run('document').addEventListener('kazi:room-changed', () => said.push(page.run('currentRoomId')));
            page.run("document.querySelector('#room-li-901 .room-name').textContent = 'Room 901'");
            const at = () => [page.run('currentRoomId'), page.run("document.querySelector('.chat-header h6').textContent"), page.id('exportChatLink').getAttribute('href')];
            await page.go('2'); await page.back('901'); const back = at();
            page.run("document.querySelector('#room-li-2 .room-name').textContent = 'Room 2'"); await page.back('2');
            return [back, at(), said, page.log.pushed, page.log.reloads];""")
        export = [reverse("chatbot:export-chat", args=[room]) for room in (FIRST, 2)]
        self.assertEqual(seen, [["901", "Room 901", export[0]], ["2", "Room 2", export[1]], ["2", "901", "2"],
                                [reverse("chatbot:bot-home", args=[2])], 0])

    def test_back_closes_a_dialog_so_it_cannot_act_on_the_next_room(self):
        seen = self._run("""const overlay = page.run('KaziOverlay'), all = [page.id('inviteUserModal'), overlay.make('actionForm', 'Sample').dialog, page.run('messageActions.uploadModal')];
            await page.go('2'); all.forEach((dialog) => overlay.open(dialog)); const before = all.map((dialog) => dialog.open);
            await page.back('901'); return [page.run('currentRoomId'), before, all.map((dialog) => dialog.open)];""", boot=["new MessageActions"])
        self.assertEqual(seen, ["901", [True] * 3, [False] * 3])

    def test_back_closes_a_dialog_that_is_still_sliding_in(self):
        # The browser shows a <dialog> at once and only then moves it, so there is no wait: closed by Back, and opened again it stays.
        seen = self._run("""const invite = page.id('inviteUserModal'), open = () => page.run('KaziOverlay').open(invite), seen = [];
            await page.go('2'); open(); const back = page.back('901'); seen.push(invite.open); await back; open(); seen.push(invite.open); return seen;""")
        self.assertEqual(seen, [False, True])

    def test_a_dialog_gives_the_focus_back_to_a_button_that_is_still_there(self):
        # The menu it was picked from is gone by then, and so is the drawer a phone shows the chats in.
        seen = self._run("""const doc = page.run('document'), overlay = page.run('KaziOverlay'), more = Object.assign(new page.El('more'), { isConnected: true }), menu = new page.El('moreMenu'), item = new page.El();
            menu.closest = (s) => (s === '.menu' ? menu : null); item.closest = menu.closest;
            const find = doc.querySelector; doc.querySelector = (s) => (s === '[popovertarget="moreMenu"]' ? more : find(s));
            const back = (from) => { const dialog = new page.El(); overlay.open(dialog, from); dialog.close(); doc.activeElement = doc.body; doc.dispatchEvent({ type: 'close', target: dialog }); return doc.activeElement.id; };
            const list = new page.El('list'), chats = Object.assign(new page.El('chats'), { isConnected: true }), row = new page.El(); list.contains = (el) => el === row; list.parentElement = doc.body; doc.body.children = [list];
            const fromMenu = back(item); overlay.drawer(list, { button: chats, over: 'small' }).open(); const open = list.classList.contains('open');
            return [fromMenu, open, back(row), list.classList.contains('open')];""", phone=True)
        self.assertEqual(seen, ["more", True, "chats", False])

    def test_a_pick_closes_the_menu_though_the_list_was_drawn_again(self):
        # Picking a model redraws the list first: the button that was clicked is then outside the page.
        seen = self._run("""let shut = 0; const menu = new page.El('modelMenu'), picked = new page.El();
            menu.matches = (s) => s === '.menu'; menu.hidePopover = () => { shut += 1; }; picked.matches = (s) => s.split(', ').includes('button');
            const click = (...path) => page.run('document').dispatchEvent({ type: 'click', target: path[0], composedPath: () => path });
            click(menu); const beside = shut; click(picked, menu); return [beside, shut];""")
        self.assertEqual(seen, [0, 1])

    def test_tab_stays_in_the_dialog_on_top_though_another_comes_later_on_the_page(self):
        # The booking window can open over Usage when its answer comes late; on the page Usage is the last one.
        seen = self._run("""const doc = page.run('document'), overlay = page.run('KaziOverlay'); page.run('window').getComputedStyle = () => ({ visibility: 'visible' });
            const box = (id) => { const dialog = new page.El(id), stop = new page.El(`${id}-stop`); Object.assign(stop, { tabIndex: 0, getClientRects: () => [1] }); dialog.querySelectorAll = () => [stop]; return dialog; };
            const booking = box('booking'), usage = box('usage'); doc.querySelectorAll = (s) => (s === 'dialog[open]' ? [booking, usage].filter((d) => d.open) : []);
            const tab = () => { doc.activeElement = doc.body; doc.dispatchEvent({ type: 'keydown', key: 'Tab' }); return doc.activeElement.id; };
            overlay.open(usage); const alone = tab(); overlay.open(booking); const both = tab(); booking.close(); return [alone, both, tab()];""")
        self.assertEqual(seen, ["usage-stop", "booking-stop", "usage-stop"])

    def test_the_models_arriving_leave_the_focus_on_the_same_option(self):
        seen = self._models("""const doc = page.run('document'), list = page.lists['.model-selector-menu'][0], option = (id, model) => { const el = new page.El(id); el.setAttribute('data-model', model); return el; };
            const old = option('old', 'openai/one'); list.contains = (el) => el === old; list.querySelectorAll = () => [option('auto', ''), option('two', 'deepseek/two'), option('one', 'openai/one')];
            const after = async (room, el) => { if (room !== 901) await page.go(String(room)); doc.activeElement = el; await page.answer(`rooms/${room}/model`, says(null)); return doc.activeElement.id; };
            const same = await after(901, old), outside = await after(2, new page.El('message')); old.setAttribute('data-model', 'gone/three'); return [same, outside, await after(3, old)];""")
        self.assertEqual(seen, ["one", "message", "auto"])

    def test_an_upload_window_still_waiting_does_not_open_after_back(self):
        seen = self._run("""const shown = () => page.run('messageActions.uploadModal').open, ask = () => page.run('messageActions.openUploadModal()');
            await page.go('2'); ask(); await page.back('901'); await page.back('2'); await page.answer('rooms/2/documents/quota', {}, 500); const late = shown();
            ask(); await page.answer('rooms/2/documents/quota', {}, 500); return [late, shown()];""", boot=["new MessageActions"])
        self.assertEqual(seen, [False, True])

    def test_back_to_a_room_that_is_not_in_the_list_loads_its_page(self):
        seen = self._run("""page.run(`const find = document.querySelector; document.querySelector = (s) => (s.startsWith('#room-li-77 ') ? null : find(s));`);
            await page.go('2'); await page.back('77'); return [page.run('currentRoomId'), page.log.reloads];""")
        self.assertEqual(seen, ["2", 1])

    def test_a_jump_inside_the_page_does_not_reload_or_switch(self):
        seen = self._run("""await page.go('2'); await page.back('2', { roomId: '2' }); return [page.run('currentRoomId'), page.log.pushed.length, page.log.reloads];""")
        self.assertEqual(seen, ["2", 1, 0])

    def test_the_menu_of_a_reply_that_ended_in_a_hidden_room_opens_there(self):
        # The page's parts are drawn as text here, so the button and the menu are read back from it.
        seen = self._run("""const bubble = new page.El(); let html = ''; bubble.querySelector = () => null; bubble.appendChild = (el) => { html = el.innerHTML; };
            const reply = new page.El(); reply.querySelector = () => bubble;
            page.run('window').state = { turns: { t1: { ended: true, final_text: 'Done.', terminal: { type: 'turn.completed', final_message_id: 91 } } } };
            page.run('window').reply = reply;
            page.run(`activeRooms['901'] = { id: '901', turnView: { update() {}, getTurnElement: () => reply }, turnSession: { feed() {}, getState: () => state } };`);
            await page.go('2'); page.run("handleV2Frame({ v: 2, type: 'turn.completed', turn_id: 't1' }, '901')"); await page.go('901');
            const [, menu, menuId] = html.match(/ id="([^"]*)" data-menu-id="([^"]*)" popover>/), [, opens, roomId] = html.match(/message-actions-btn" popovertarget="([^"]*)"[^>]*data-room-id="([^"]*)"/);
            return [roomId, menuId, opens === menu];""", boot=["new MessageActions"])
        self.assertEqual(seen, ["901", "901-91", True])

    def _bell(self, steps):
        """The bell while rooms change. `counts(room, n)` answers the question that leaves out `room`; `open()` lists what waits for an answer."""
        return self._run("""const bell = () => Number(page.id('unreadRoomsBadge').textContent), sounds = () => page.run('sounds');
            const counts = (room, unread) => page.answer(`exclude_room_id=${room}`, { unread_rooms: unread, pending_reminders: 0, unread_notifications: 0 });
            const open = () => page.asked.filter((r) => !r.done && /\\/read\\/|counts/.test(r.url)).map((r) => `${r.method} ${r.url}`);
            page.run("window.sounds = 0; window.AudioContext = class { constructor() { sounds += 1; } }; initRoom = activateRoomUI; activateRoomUI('901');");
            await counts(901, 2); page.run('sounds = 0'); %s""" % steps, extra=["notifications.js"])

    def test_the_bell_counts_again_after_a_switch_once_the_room_left_is_read(self):
        seen = self._bell("""const at = [bell()]; await page.go('2'); at.push(open()); await page.answer('rooms/901/read', {});
            at.push(open()); await counts(2, 1); at.push(bell()); return at;""")
        read, counts = reverse("chatbot:mark-room-read", args=[FIRST]), reverse("notifications:notification-counts")
        self.assertEqual(seen, [2, [f"POST {read}"], [f"GET {counts}?exclude_room_id=2"], 1])

    def test_a_late_count_for_the_last_room_is_not_shown(self):
        seen = self._bell("""await page.go('2'); await page.answer('rooms/901/read', {}); await page.go('3'); await page.answer('rooms/2/read', {});
            await counts(3, 0); await counts(2, 5); return bell();""")
        self.assertEqual(seen, 0)

    def test_the_bell_is_silent_when_a_switch_finds_something_new(self):
        seen = self._bell("""await page.go('2'); await page.answer('rooms/901/read', {}); await counts(2, 3); const at = [bell(), sounds()];
            page.run('notificationCenter.refresh()'); await counts(2, 4); return [...at, bell(), sounds()];""")
        self.assertEqual(seen, [3, 0, 4, 1])

    def test_a_count_does_not_overwrite_an_alert_that_came_in_meanwhile(self):
        seen = self._bell("""const alerts = () => Number(page.id('unreadNotificationsBadge').textContent), hears = (frame) => page.run('socket').onmessage({ data: JSON.stringify(frame) });
            page.run('socket').readyState = 1; hears({ type: 'init', unread_count: 3 });
            await page.go('2'); await page.answer('rooms/901/read', {}); hears({ type: 'notification', id: 1, title: 'New' });
            await counts(2, 1); return [bell(), alerts(), Number(page.id('notificationTotalBadge').textContent)];""")
        self.assertEqual(seen, [1, 4, 5])

    def test_the_navigation_hears_of_an_alert_at_once_and_counts_again_after_one_is_read(self):
        seen = self._bell("""const nav = {}, hears = (frame) => page.run('socket').onmessage({ data: JSON.stringify(frame) }); page.run('window').KaziNav = { show: (counts) => Object.assign(nav, counts), refresh: () => { again += 1; } }; let again = 0;
            page.run('notificationCenter.refresh()'); await page.answer('exclude_room_id=', { unread_rooms: 2, pending_reminders: 1, unread_notifications: 0, inbox: 4, inbox_approvals: 3 });
            const at = [{ ...nav }, again];
            hears({ type: 'notification', id: 1, title: 'New' }); at.push(again);
            hears({ type: 'ack', action: 'mark_read', unread_count: 0 }); return [...at, again];""")
        self.assertEqual(seen, [{"chats": 2, "reminders": 1, "inbox": 4, "approvals": 3}, 0, 1, 2])

    def _inbox(self, steps):
        return self._bell("""const nav = {}, hears = (frame) => page.run('socket').onmessage({ data: JSON.stringify(frame) }); page.run('window').KaziNav = { show: (counts) => Object.assign(nav, counts), refresh: () => { again += 1; } }; let again = 0;
            const inbox = (n) => page.answer('exclude_room_id=', { unread_rooms: 0, pending_reminders: 0, unread_notifications: 0, inbox: n }); """ + steps)

    def test_an_answer_that_missed_an_alert_does_not_set_the_inbox(self):
        self.assertEqual(self._inbox("""page.run('notificationCenter.refresh()'); hears({ type: 'notification', id: 1, title: 'New' }); nav.inbox = 4;
            await inbox(3); return [again, nav.inbox, open().length];"""), [1, 4, 0])

    def test_the_inbox_counts_again_each_time_the_connection_opens(self):
        self.assertEqual(self._inbox("""hears({ type: 'init', unread_count: 0 }); const first = again;
            hears({ type: 'init', unread_count: 1 }); return [first, again];"""), [1, 2])

    def _chats(self, before=""):
        return self._run("""const place = page.run('location'), cleared = []; Object.assign(place, { hash: '#chats', search: '' }); page.run('history').replaceState = (state, title, url) => cleared.push(url);
            place.pathname = '/chatbot/home/901/'; const list = page.run("document.querySelector('.people-list')"), body = page.run('document.body'); list.parentElement = body; body.children = [list]; %s page.load(); return [page.run("document.querySelector('.people-list')").classList.contains('open'), cleared];""" % before, phone=True)

    def test_chats_in_a_phones_bar_opens_the_list_and_not_under_the_tour(self):
        self.assertEqual(self._chats(), [True, ["/chatbot/home/901/"]])
        self.assertEqual(self._chats("page.run('document.body').classList.add('driver-active');"), [False, ["/chatbot/home/901/"]])

    def test_chats_on_the_chat_page_does_not_leave_the_conversation(self):
        seen = self._run("""page.load(); const kept = []; const item = page.run("document.querySelector('[data-nav=\\"chats\\"]')");
            for (const ctrlKey of [false, true]) { let stopped = false; item.dispatchEvent({ type: 'click', ctrlKey, preventDefault() { stopped = true; } }); kept.push(stopped); } return kept;""")
        self.assertEqual(seen, [True, False])

    def test_a_count_shows_alerts_that_were_read_in_another_tab(self):
        seen = self._bell("""page.run('socket').readyState = 1; page.run('socket').onmessage({ data: JSON.stringify({ type: 'init', unread_count: 3 }) });
            const at = [Number(page.id('unreadNotificationsBadge').textContent)]; await page.go('2'); await page.answer('rooms/901/read', {});
            await counts(2, 1); return [...at, Number(page.id('unreadNotificationsBadge').textContent), Number(page.id('notificationTotalBadge').textContent)];""")
        self.assertEqual(seen, [3, 0, 1])

    def test_the_picker_asks_for_and_shows_each_rooms_own_model(self):
        seen = self._models("""await page.answer('rooms/901/model', says('openai/one'));
            const first = page.model(); await page.go('2'); const between = page.model();
            await page.answer('rooms/2/model', says('deepseek/two'));
            const second = page.model(); await page.go('901');
            return [first, between, second, page.model(), page.asked.map((r) => r.url)];""")
        self.assertEqual(seen, ["Model One", "Auto", "Model Two", "Model One",
                                [reverse("chatbot:room-model", args=[room]) for room in (FIRST, 2)]])

    def test_a_picked_model_is_saved_for_the_room_on_screen(self):
        seen = self._models("""await page.answer('rooms/901/model', says('openai/one')); await page.go('2');
            await page.answer('rooms/2/model', says(null)); page.pick('deepseek/two');
            const saved = page.asked.filter((r) => r.method === 'POST').map((r) => [r.url, JSON.parse(r.body).model]);
            const shown = page.model(); await page.go('901'); return [saved, shown, page.model()];""")
        self.assertEqual(seen, [[[reverse("chatbot:room-model", args=[2]), "deepseek/two"]], "Model Two", "Model One"])

    def test_a_late_model_answer_for_the_old_room_changes_nothing_on_screen(self):
        seen = self._models("""await page.go('2'); await page.answer('rooms/2/model', says('deepseek/two'));
            await page.answer('rooms/901/model', says('openai/one'));
            const shown = page.model(); await page.go('901'); return [shown, page.model()];""")
        self.assertEqual(seen, ["Model Two", "Model One"])

    def test_a_model_picked_before_the_rooms_answer_is_kept(self):
        seen = self._models("""await page.answer('rooms/901/model', says('openai/one')); await page.go('2');
            page.pick('openai/one'); await page.answer('rooms/2/model', says('deepseek/two')); return page.model();""")
        self.assertEqual(seen, "Model One")

    def test_a_refused_model_answer_is_not_taken_as_the_rooms_choice(self):
        seen = self._models("""await page.answer('rooms/901/model', says('openai/one')); await page.go('2');
            await page.answer('rooms/2/model', { error: 'no access' }, 403);
            await page.go('901'); const back = page.model(); await page.go('2');
            await page.answer('rooms/2/model', says('deepseek/two')); return [back, page.model()];""")
        self.assertEqual(seen, ["Model One", "Model Two"])

    def test_a_model_the_server_did_not_save_is_not_kept(self):
        scenario = """await page.answer('rooms/901/model', says('openai/one')); await page.go('2');
            await page.answer('rooms/2/model', says('openai/one')); page.pick('deepseek/two'); const picked = page.model(); %s
            await page.answer('rooms/2/model', says('openai/one')); return [picked, page.model()];"""
        refused = "await page.answer('rooms/2/model', { error: 'unknown model' }, 400);"
        offline = "const save = page.asked.find((r) => r.method === 'POST'); save.done = true; save.reject(new Error('offline')); await page.settle();"
        for name, failure in (("refused", refused), ("offline", offline), ("refused, then left and back", refused + "await page.go('901'); await page.go('2');")):
            with self.subTest(name):
                self.assertEqual(self._models(scenario % failure), ["Model Two", "Model One"])

    def test_a_refused_save_does_not_undo_a_newer_pick(self):
        seen = self._models("""await page.answer('rooms/901/model', says(null)); page.pick('openai/one'); page.pick('deepseek/two');
            await page.answer('rooms/901/model', { error: 'unknown model' }, 400); return page.model();""")
        self.assertEqual(seen, "Model Two")

    def test_a_reply_is_labelled_with_its_own_rooms_model(self):
        seen = self._models("""await page.answer('rooms/901/model', says('openai/one')); await page.go('2');
            await page.answer('rooms/2/model', says('deepseek/two'));
            const badge = (id) => page.run(`window.kaziBadgeHtml(${id})`).match(/<span>(.*?)</)[1]; return [badge(901), badge(2)];""")
        self.assertEqual(seen, ["Model One", "Model Two"])

    def test_the_meeting_button_follows_the_person_on_screen(self):
        seen = self._run("""const at = [page.meeting()]; await page.go('2', 'amina');
            at.push(page.meeting()); await page.answer('amina/booking-link', { isConnected: true }); at.push(page.meeting());
            await page.go('3', 'otieno'); at.push(page.meeting());
            await page.answer('otieno/booking-link', { isConnected: false }); at.push(page.meeting());
            await page.go('4'); at.push(page.meeting()); return at;""")
        self.assertEqual(seen, [False, False, True, False, False, False])

    def test_a_late_answer_about_the_old_person_does_not_show_the_meeting_button(self):
        seen = self._run("""await page.go('2', 'otieno'); await page.answer('otieno/booking-link', { isConnected: false });
            await page.answer('amina/booking-link', { isConnected: true }); return page.meeting();""", peer="amina")
        self.assertIs(seen, False)

    def test_a_late_failure_about_the_old_person_does_not_hide_the_meeting_button(self):
        seen = self._run("""await page.go('2', 'amina'); await page.answer('amina/booking-link', { isConnected: true });
            await page.answer('otieno/booking-link', {}, 500); return page.meeting();""", peer="otieno")
        self.assertIs(seen, True)

    def test_a_calendar_that_comes_after_the_switch_stays_closed(self):
        scenario = """await page.answer('booking-link', { isConnected: true });
            page.id('profileScheduleBtn').dispatchEvent({ type: 'click' }); await page.settle();
            %s await page.answer('booking-link', { isConnected: true, bookingLink: 'https://calendly.test/amina' });
            return page.log;"""
        stayed = self._run(scenario % "", peer="amina")
        self.assertEqual((stayed["opened"], stayed["alerts"]), (["https://calendly.test/amina"], []))
        left = self._run(scenario % "await page.go('2');", peer="amina")
        self.assertEqual((left["opened"], left["alerts"]), ([], []))

    def test_a_failed_calendar_says_nothing_after_the_switch(self):
        scenario = """await page.answer('booking-link', { isConnected: true });
            page.id('profileScheduleBtn').dispatchEvent({ type: 'click' }); await page.settle();
            %s page.asked.filter((r) => r.url.includes('booking-link')).pop().reject(new Error('offline')); await page.settle(); return page.log.alerts;"""
        self.assertEqual(self._run(scenario % "", peer="amina"), ["Failed to load calendar"])
        self.assertEqual(self._run(scenario % "await page.go('2');", peer="amina"), [])

    def test_the_invite_button_is_in_the_page_whatever_room_it_opened_in(self):
        kazi, _ = get_user_model().objects.get_or_create(username="kazi", defaults={"email": "kazi@example.com"})
        self.room.participants.add(Member.objects.get_or_create(User=kazi)[0])
        html = self.client.get(reverse("chatbot:bot-home", args=[self.room.id])).content.decode()
        self.assertIn('<body class="chat-page ai-only-room">', html)  # ai-assistant.css hides the button here
        self.assertIn('id="contextTab-people" data-tab="people" aria-controls="contextPanelContent" aria-selected="false" tabindex="-1" hidden>', html)
        Chatroom.objects.filter(pk=self.room.pk).update(has_been_shared=True)
        again = self.client.get(reverse("chatbot:bot-home", args=[self.room.id])).content.decode()
        self.assertIn('<body class="chat-page ai-only-room had-people">', again)  # and shows it where others have been
        self.assertIn('aria-selected="false" tabindex="-1">Who\'s here</button>', again)
        self.assertEqual(html.count("invite-user-action"), 1)

    def test_a_search_ends_when_the_room_changes(self):
        seen = self._run("""const message = new page.El(); page.lists['#messages-room-901 li'] = page.lists['.room-view li'] = [message];
            page.id('searchToggle').dispatchEvent({ type: 'click' });
            page.id('messageSearchInput').value = 'rent'; page.id('searchDateFrom').dispatchEvent({ type: 'change' });
            const before = [message.style.display, page.id('searchPanel').classList.contains('active')];
            await page.go('2');
            return [before, [message.style.display, page.id('searchPanel').classList.contains('active')], page.id('messageSearchInput').value];""",
                         boot=["initializeSearch"])
        self.assertEqual(seen, [["none", True], ["", False], ""])

    def test_the_memory_panel_opened_after_a_switch_loads_the_room_on_screen(self):
        seen = self._run("""await page.answer('rooms/901/context', {}, 200); const loaded = page.id('contextPanel').dataset.loaded;
            page.run("contextPanel.updateRoom('2')"); page.id('contextPanelToggle').dispatchEvent({ type: 'click' });
            return [loaded, page.asked.filter((r) => r.url.includes('/context/')).map((r) => r.url)];""", boot=["new ContextPanel"])
        self.assertEqual(seen, ["true", ["/chatbot/api/rooms/901/context/", "/chatbot/api/rooms/2/context/"]])

    def test_an_attached_file_goes_to_the_room_it_was_attached_in(self):
        seen = self._run("""page.run(`for (const id of ['901', '2']) activeRooms[id] = { socket: { readyState: 1, send: (frame) => window.frames.push([id, JSON.parse(frame)]) } };
                window.frames = []; initFileHandlers(); replyToMessageId = 77;`);
            page.id('fileInput').files = [{ name: 'a.txt', type: 'text/plain' }]; page.id('fileInput').dispatchEvent({ type: 'change' });
            await page.go('2'); page.run('replyToMessageId = 88');
            await page.answer('/uploads/', { content: 'the file' });
            return [page.run('frames').map(([id, f]) => [id, String(f.chatid), f.message, f.reply_to]), page.run('replyToMessageId')];""")
        self.assertEqual(seen, [[["901", "901", "the file", 77]], 88])

    def _record(self, steps, phone=False):
        """[socket's room, room named in the frame] of each voice note sent, then whatever the steps note down.

        The recorder is a browser's: it hands over the audio only after stop() has returned."""
        return self._run("""page.run(`window.frames = []; window.notes = []; window.recorders = 0; window.asks = []; window.refusals = [];
                for (const id of ['901', '2']) activeRooms[id] = { socket: { readyState: 1, send: (frame) => frames.push([id, String(JSON.parse(frame).chatid)]) } };
                window.navigator = { mediaDevices: { getUserMedia: () => new Promise((yes, no) => { asks.push(yes); refusals.push(no); }) } };
                window.MediaRecorder = class { constructor(stream) { this.stream = stream; recorders += 1; window.recorder = this; } start() {}
                    stop() { Promise.resolve().then(() => { this.ondataavailable({ data: 'sound' }); this.onstop(); }); } };
                window.Blob = class { constructor(parts) { this.parts = parts; } async arrayBuffer() { return new Uint8Array(this.parts.length).buffer; } };
                window.btoa = (text) => text;
                document.querySelector('.chat-header h6').textContent = 'Room one';`);
            const press = async (id) => { page.id(id).dispatchEvent({ type: 'click' }); await page.settle(); };
            const allow = async () => { page.run('asks.splice(0).forEach((yes) => yes({ getTracks: () => [] }))'); await page.settle(); };
            // Unplugged, or the permission taken back: the recorder ends without being asked to.
            const micStops = async () => { page.run("recorder.ondataavailable({ data: 'sound' }); recorder.onstop();"); await page.settle(); };
            const record = async () => { await press('voice-record-btn'); await allow(); };
            const stop = () => press('voice-record-btn'), cancel = () => press('cancel-recording');
            const label = () => ['.recording-room', '.recording-state'].map((part) => page.id('voice-recording-overlay').querySelector(part).textContent).filter(Boolean).join('. ');
            const online = (id, yes) => page.run(`activeRooms['${id}'].socket.readyState = ${yes ? 1 : 3};`);
            %s return [page.run('frames'), ...page.run('notes')];""" % steps, boot=["new VoiceAssistant", "new VoiceCheck"], phone=phone)

    def test_a_cancelled_voice_note_is_never_sent(self):
        self.assertEqual(self._record("await record(); await cancel();"), [[]])
        self.assertEqual(self._record("await record(); await cancel(); await record(); await stop();"), [[["901", "901"]]])

    def test_a_voice_note_goes_to_the_room_it_was_started_in(self):
        self.assertEqual(self._record("await record(); await page.go('2'); await stop();"), [[["901", "901"]]])
        self.assertEqual(self._record("await page.go('2'); await record(); await stop();"), [[["2", "2"]]])

    def test_a_switch_while_the_microphone_is_asked_for_does_not_move_the_note(self):
        steps = "await press('voice-record-btn'); await page.go('2'); await allow(); await stop();"
        self.assertEqual(self._record(steps), [[["901", "901"]]])

    def test_recording_says_which_room_it_is_for_only_in_another_room(self):
        steps = """const saw = []; await record(); saw.push(label()); await page.go('2'); saw.push(label());
            await page.go('901'); saw.push(label()); await cancel(); await page.go('2'); await record(); saw.push(label()); page.run('notes').push(saw);"""
        self.assertEqual(self._record(steps), [[], ["", "For Room one", "", ""]])

    def test_a_second_press_while_the_microphone_is_asked_for_starts_nothing_more(self):
        steps = "await press('voice-record-btn'); await press('voice-record-btn'); await allow(); page.run('notes.push(recorders)');"
        self.assertEqual(self._record(steps), [[], 1])

    def test_an_ignored_microphone_question_does_not_block_the_next_press(self):
        steps = "await press('voice-record-btn'); page.run('asks.length = 0'); await page.go('2'); await record(); await stop();"
        self.assertEqual(self._record(steps), [[["2", "2"]]])

    def test_a_refused_microphone_says_so_and_can_be_asked_for_again(self):
        steps = """await press('voice-record-btn'); page.run("refusals[0](new Error('refused'))"); await page.settle();
            page.run('notes').push(page.log.alerts); page.run('asks.length = 0'); await record(); await stop();"""
        self.assertEqual(self._record(steps), [[["901", "901"]], ["Please allow microphone access to record voice notes."]])

    def test_why_no_recording_started_is_said_in_the_page(self):
        steps = """const card = page.id('mic-blocked'); card.isConnected = true; card.hidden = true;
            const look = () => page.run('notes').push([card.hidden, card.querySelector('p').textContent, card.querySelector('details').hidden, page.log.alerts.length]);
            const refuse = async (name) => { await press('voice-record-btn'); page.run(`refusals.pop()(Object.assign(new Error('no'), { name: '${name}' }))`); await page.settle(); look(); };
            await refuse('NotAllowedError'); await refuse('NotFoundError'); page.run('asks.length = 0');
            await record(); look(); await cancel();
            page.run('navigator.mediaDevices = undefined'); await press('voice-record-btn'); look();"""
        blocked = "Kazi can't hear you. Allow the microphone for this site in your browser's settings, then tap the mic again."
        missing = "Kazi can't find a microphone that works. Check that one is connected, then tap the mic again."
        self.assertEqual(self._record(steps)[1:], [
            [False, blocked, False, 0], [False, missing, True, 0], [True, missing, True, 0],
            [False, "Voice notes need a secure address, one that starts with https.", True, 0]])
        self.assertIn('id="mic-blocked"', self.html)

    def test_a_note_whose_microphone_stops_waits_for_stop_or_cancel(self):
        said = "page.run('notes').push([page.run('frames').length, label()]);"
        self.assertEqual(self._record(f"await record(); await micStops(); {said} await cancel();"), [[], [0, "Mic stopped"]])
        self.assertEqual(self._record(f"await record(); await page.go('2'); await micStops(); {said} await stop();"),
                         [[["901", "901"]], [0, "For Room one. Mic stopped"]])

    def test_the_recording_bar_has_a_place_that_is_read_out(self):
        bar = self.html.split('id="voice-recording-overlay"')[1].split('id="voice-record-btn"')[0]
        self.assertIn('<span class="recording-room" role="status"></span>', bar)
        self.assertIn('<span class="recording-state" role="status"></span>', bar)

    def test_a_note_whose_room_is_offline_is_kept_and_stop_tries_again(self):
        said = "page.run('notes').push([page.run('frames').length, label(), page.id('voice-recording-overlay').style.display]);"
        self.assertEqual(
            self._record(f"await record(); online('901', false); await stop(); {said} await stop(); {said} online('901', true); await stop(); {said}"),
            [[["901", "901"]], [0, "Not sent, try again", "flex"], [0, "Not sent, try again", "flex"], [1, "Not sent, try again", "none"]])
        self.assertEqual(
            self._record(f"await record(); await page.go('2'); online('901', false); await stop(); {said} online('901', true); await stop();"),
            [[["901", "901"]], [0, "For Room one. Not sent, try again", "flex"]])

    def test_an_unsent_note_can_be_cancelled_and_the_next_one_starts_clean(self):
        steps = """const bar = () => page.run('notes').push([label(), page.id('voice-recording-overlay').style.display]);
            await record(); online('901', false); await stop(); bar(); await cancel(); bar(); online('901', true); await record();
            page.run('notes').push(label()); await stop();"""
        self.assertEqual(self._record(steps), [[["901", "901"]], ["Not sent, try again", "flex"], ["Not sent, try again", "none"], ""])

    def test_an_unsent_note_shows_send_in_place_of_stop_until_it_is_gone(self):
        steps = """const look = () => page.run('notes').push(['voice-recording-overlay', 'voice-record-btn'].map((id) => page.id(id).classList.contains('unsent')));
            await record(); look(); online('901', false); await stop(); look(); await cancel(); await record(); look();"""
        self.assertEqual(self._record(steps), [[], [False, False], [True, True], [False, False]])
        self.assertIn('class="when-unsent"', self.html.split('id="voice-record-btn"')[1].split("</button>")[0])

    def test_a_connection_lost_while_the_audio_is_read_keeps_the_note(self):
        steps = """await record(); page.run(`const read = Blob.prototype.arrayBuffer;
                Blob.prototype.arrayBuffer = async function () { activeRooms['901'].socket.readyState = 3; return read.call(this); };`);
            await stop(); page.run('notes').push(label());"""
        self.assertEqual(self._record(steps), [[], "Not sent, try again"])

    def test_a_connection_that_is_closing_does_not_swallow_the_note(self):
        # The browser drops what is sent on a closing connection without an error, and the page's socket still says open.
        wrapper = (JS / "reconnecting-websocket.js").read_text(encoding="utf-8")
        steps = """page.El.prototype.removeEventListener = () => {};
            page.run(`window.native = [];
                WebSocket = class { constructor() { this.readyState = 1; native.push(this); }
                    send(frame) { if (this.readyState === 1) frames.push(['901', String(JSON.parse(frame).chatid)]); } };
                Object.assign(WebSocket, { CONNECTING: 0, OPEN: 1, CLOSING: 2, CLOSED: 3 });
                document.createEvent = () => ({ initCustomEvent(type) { this.type = type; } });`);
            page.run(%s);
            page.run(`activeRooms['901'].socket = new ReconnectingWebSocket('ws://test'); native[0].onopen({});`);
            const said = () => page.run('notes').push([page.run("activeRooms['901'].socket.readyState"), page.run('frames').length, label(), page.id('voice-recording-overlay').style.display]);
            await record(); page.run('native[0].readyState = 2'); await stop(); said();
            page.run('native[0].readyState = 1'); await stop(); said();""" % json.dumps(wrapper)
        self.assertEqual(self._record(steps), [[["901", "901"]], [1, 0, "Not sent, try again", "flex"], [1, 1, "Not sent, try again", "none"]])

    def test_the_button_is_named_send_only_while_a_note_is_unsent(self):
        name = re.search(r'id="voice-record-btn"[^>]*aria-label="([^"]*)"', self.html).group(1)
        steps = """const button = page.id('voice-record-btn'), named = () => page.run('notes').push(button.getAttribute('aria-label'));
            button.setAttribute('aria-label', %s); await record(); named(); online('901', false); await stop(); named(); await cancel(); named();
            await record(); await stop(); named(); online('901', true); await stop(); named();""" % json.dumps(name)
        self.assertEqual(self._record(steps), [[["901", "901"]], name, "Send voice message", name, "Send voice message", name])

    def test_a_cancelled_note_leaves_no_audio_in_the_page(self):
        held = "page.run('notes').push(page.run('[voiceAssistant.note, voiceAssistant.mediaRecorder]'));"
        self.assertEqual(self._record(f"await record(); await cancel(); {held}"), [[], [None, None]])
        self.assertEqual(self._record(f"await record(); online('901', false); await stop(); await cancel(); {held}"), [[], [None, None]])

    def test_record_pressed_while_a_note_is_leaving_starts_nothing_and_loses_nothing(self):
        steps = """await record(); online('901', false);
            page.run(`const read = Blob.prototype.arrayBuffer; window.reads = [];
                Blob.prototype.arrayBuffer = function () { return new Promise((yes) => reads.push(() => yes(read.call(this)))); };`);
            const finish = async () => { page.run('reads.splice(0).forEach((go) => go())'); await page.settle(); };
            await stop(); await record(); page.run('notes.push(recorders)'); await finish(); page.run('notes').push(label());
            online('901', true); await stop(); await finish(); await record(); page.run('notes.push(recorders)');"""
        self.assertEqual(self._record(steps), [[["901", "901"]], 1, "Not sent, try again", 2])

    def test_a_note_whose_audio_cannot_be_read_is_kept(self):
        steps = """await record(); page.run(`const read = Blob.prototype.arrayBuffer;
                Blob.prototype.arrayBuffer = async function () { Blob.prototype.arrayBuffer = read; throw new Error('unreadable'); };`);
            await stop(); page.run('notes').push([page.run('frames').length, label()]); await stop();"""
        self.assertEqual(self._record(steps), [[["901", "901"]], [0, "Not sent, try again"]])

    def test_ctrl_m_records_enter_sends_and_escape_cancels(self):
        steps = """const key = async (init, inside = false) => {
                let used = false;
                page.run('document').dispatchEvent(Object.assign({ type: 'keydown', target: { closest: () => (inside ? {} : null) }, preventDefault: () => { used = true; } }, init));
                await page.settle(); return used; };
            const look = (used) => page.run('notes').push([used, page.run('voiceAssistant.isRecording'), page.run('frames').length, page.id('recording-announce').textContent]);
            look(await key({ key: 'Enter' })); look(await key({ key: 'm' }));
            look(await key({ key: 'm', ctrlKey: true })); await allow(); look(true);
            look(await key({ key: 'Escape' }));
            await key({ key: 'M', ctrlKey: true }); await allow(); look(await key({ key: 'Enter' }));"""
        self.assertEqual(self._record(steps)[1:], [
            [False, False, 0, ""], [False, False, 0, ""], [True, False, 0, ""], [True, True, 0, "Recording"],
            [True, False, 0, "Recording cancelled"], [True, False, 1, "Sending the voice note"]])

    def test_a_button_or_a_dialog_keeps_its_own_keys_while_recording(self):
        steps = """await record();
            for (const [key, within, isComposing] of [['Enter', 'button'], ['Enter', '.modal'], ['Escape', '[role="dialog"]'], ['Escape', 'input'], ['Escape', '', true], ['Escape', 'people']]) {
                page.run('document.body').classList.toggle('people-open', within === 'people');
                page.run('document').dispatchEvent({ type: 'keydown', key, isComposing, target: { closest: (parts) => parts.split(', ').includes(within) || null } });
                await page.settle(); page.run('notes').push(page.run('voiceAssistant.isRecording'));
            }"""
        self.assertEqual(self._record(steps), [[], *[True] * 6])

    def test_escape_that_closes_what_is_over_the_page_leaves_the_recording(self):
        steps = """await record(); const doc = page.run('document'), overlay = page.run('KaziOverlay'), list = new page.El('list'); list.parentElement = doc.body; doc.body.children = [list];
            const drawer = overlay.drawer(list, { button: new page.El('chats'), over: 'small' }), dialog = new page.El();
            const escape = async () => { doc.dispatchEvent({ type: 'keydown', key: 'Escape', target: new page.El(), preventDefault() { this.defaultPrevented = true; } }); await page.settle(); };
            const look = () => page.run('notes').push([drawer.isOpen, page.run('voiceAssistant.isRecording')]);
            drawer.open(); look(); await escape(); look(); overlay.open(dialog); await escape(); look(); dialog.close(); await escape(); look();"""
        self.assertEqual(self._record(steps, phone=True), [[], [True, True], [False, True], [False, True], [False, False]])

    def test_escape_on_a_button_of_the_search_panel_leaves_the_recording(self):
        steps = """await record();
            for (const within of ['#searchPanel', '#voice-recording-overlay']) {
                page.run('document').dispatchEvent({ type: 'keydown', key: 'Escape', target: { closest: (parts) => parts.split(', ').includes(within) || null }, preventDefault() {} });
                await page.settle(); page.run('notes').push(page.run('voiceAssistant.isRecording'));
            }"""
        self.assertEqual(self._record(steps), [[], True, False])

    def test_the_focus_follows_the_recording(self):
        steps = """const doc = page.run('document'), look = () => page.run('notes').push(doc.activeElement.id);
            const box = page.id('chat-message-input'), mic = page.id('voice-record-btn'), search = page.id('messageSearchInput');
            [box, mic, search].forEach((el) => { el.focus = () => { doc.activeElement = el; }; });
            box.focus(); await record(); look(); page.run('notes').push(mic.ariaLabel); await cancel(); look();
            mic.focus(); await record(); await stop(); look();
            box.focus(); await record(); search.focus(); await cancel(); look();"""
        self.assertEqual(self._record(steps)[1:], [
            "voice-record-btn", "Send voice message", "chat-message-input", "voice-record-btn", "messageSearchInput"])

    def test_a_recorder_that_does_not_start_lets_the_microphone_go(self):
        steps = """page.run('stopped = 0; MediaRecorder = class { constructor() { throw new Error("no recorder"); } };');
            await press('voice-record-btn'); page.run('asks.pop()({ getTracks: () => [{ stop() { stopped += 1; } }] })'); await page.settle();
            page.run('notes').push(page.run('stopped'), page.run('voiceAssistant.isRecording'));"""
        self.assertEqual(self._record(steps), [[], 1, False])

    def test_the_level_ends_when_the_microphone_stops_by_itself(self):
        steps = """await record(); page.run('ends = 0; voiceAssistant.stopWaveform = () => { ends += 1; };');
            await micStops(); page.run('notes').push(page.run('ends')); await cancel();"""
        self.assertEqual(self._record(steps), [[], 1])

    def test_the_sound_of_a_note_is_fetched_when_it_comes_near_the_screen(self):
        seen = self._run("""page.run(`made = 0; watchers = []; WaveSurfer = { create: () => { made += 1; return { on() {} }; } };
                getComputedStyle = () => ({ getPropertyValue: () => '' });
                IntersectionObserver = class { constructor(fn) { this.fn = fn; watchers.push(this); } observe() {} disconnect() { this.off = true; } };
                renderVoiceBubble(document.createElement('li'), { id: 5, audio_url: '/uploads/voice/2/a.webm' });`);
            page.timers.pop()(); const seen = [page.run('made')];
            for (const near of [false, true]) { page.run(`watchers[0].fn([{ isIntersecting: ${near} }], watchers[0])`); seen.push(page.run('made')); }
            return [...seen, page.run('watchers[0].off')];""")
        self.assertEqual(seen, [0, 0, 1, True])

    def test_a_note_that_was_not_written_down_says_so_in_plain_words(self):
        seen = self._run("""const text = page.id('message-5').querySelector('.voice-transcript');
            const look = () => [text.textContent, text.classList.contains('is-waiting'), text.classList.contains('is-failed')];
            const seen = [];
            for (const said of ['Transcribing...', 'Transcription failed', 'What is the weather?']) {
                page.run(`applyVoiceTranscript({ message_id: 5, transcript: '${said}' })`); seen.push(look());
            }
            return seen;""")
        self.assertEqual(seen, [["Transcribing...", True, False], ["Couldn't turn this into text", False, True], ["What is the weather?", False, False]])

    # --- the words checked before sending (#538) ----------------------
    CHECK = """const card = page.id('voice-check'), words = page.id('voice-check-words'), part = (name) => page.id(`voice-check-${name}`);
        page.run(`window.sentWith = []; for (const id of ['901', '2']) activeRooms[id].socket.send = (frame) => {
            const f = JSON.parse(frame); frames.push([id, String(f.chatid)]); sentWith.push([f.command, f.text === undefined ? null : f.text]); };`);
        const check = () => press('check-recording'), tap = (name) => press(`voice-check-${name}`);
        const type = (text) => { words.value = text; words.dispatchEvent({ type: 'input' }); };
        const note = (...what) => page.run('notes').push(what.length === 1 ? what[0] : what);
        const look = () => note(card.hidden ? 'closed' : card.dataset.state, page.run('frames').length);
        const asks = () => page.asked.filter((r) => r.url.includes('voice/words'));
        // The server's answers to a note, through the page's own handlers.
        const saved = (room = 901, more = {}) => { page.run(`createMessage = () => {}; window.usernameGlobal = 'me'; handleMessageCreated(${JSON.stringify({ message: { member: 'me', is_voice: true, ...more } })}, '${room}', false)`); };
        const refuses = (message, room = 901, more = {}) => { page.run(`activeRooms['${room}'].turnSession = { feed() {}, getState: () => ({}) }; handleV2Frame(${JSON.stringify({ v: 2, type: 'error', code: 'muted', message, ...more })}, '${room}')`); };
        """

    def _check(self, steps):
        return self._record(self.CHECK + steps)[1:]

    def test_checked_words_are_shown_first_and_the_corrected_ones_are_sent(self):
        seen = self._check("""await record(); await check(); look();
            note(asks().map((r) => [r.url, r.method, r.body.sent.map(([name]) => name)]));
            await page.answer('voice/words', { text: 'What is the feather?' }); look(); note(words.value);
            type(' What is the weather? '); await tap('send'); saved(); look(); note(page.run('sentWith'));""")
        self.assertEqual(seen, [["listening", 0], [[reverse("chatbot:voice-words", args=[FIRST]), "POST", ["audio"]]],
                                ["ready", 0], "What is the feather?", ["closed", 1], [["voice_message", "What is the weather?"]]])

    def test_a_note_that_is_not_checked_goes_without_words(self):
        self.assertEqual(self._check("await record(); await stop(); note(page.run('sentWith'), asks().length);"), [[[["voice_message", None]], 0]])

    def test_a_discarded_recording_leaves_the_page_and_is_never_sent(self):
        gone = "note(page.run('[voiceCheck.note, voiceCheck.asking, voiceCheck.player, voiceAssistant.note, voiceAssistant.mediaRecorder]'), words.value);"
        for when in ("", "await page.answer('voice/words', { text: 'Hello' });", "await page.answer('voice/words', { error: 'No.' }, 502);"):
            with self.subTest(when):
                seen = self._check(f"await record(); await check(); {when} await tap('discard'); look(); {gone}")
                self.assertEqual(seen, [["closed", 0], [[None] * 5, ""]])

    def test_words_that_come_after_the_discard_are_dropped(self):
        seen = self._check("""await record(); await check(); await tap('discard'); await record(); await check();
            await page.answer('voice/words', { text: 'The first one' }); look(); note(words.value);
            await page.answer('voice/words', { text: 'The second one' }); look(); note(words.value);""")
        self.assertEqual(seen, [["listening", 0], "", ["ready", 0], "The second one"])

    def test_a_recording_that_is_not_understood_can_be_tried_again_without_recording(self):
        seen = self._check("""await record(); await check(); await page.answer('voice/words', { error: 'The speech service did not answer.' }, 502);
            look(); note(part('problem').textContent); await tap('again'); await tap('again'); look(); note(asks().length, page.run('recorders'));
            await page.answer('voice/words', { text: 'Hello' }); look(); note(words.value);""")
        self.assertEqual(seen, [["failed", 0], "The speech service did not answer. Your recording is safe.",
                                ["listening", 0], [2, 1], ["ready", 0], "Hello"])

    def test_no_answer_at_all_is_a_failure_that_keeps_the_recording(self):
        seen = self._check("""await record(); await check(); asks()[0].reject(new Error('offline')); await page.settle(); look();
            await tap('as-is'); saved(); look(); note(page.run('sentWith'));""")
        self.assertEqual(seen, [["failed", 0], ["closed", 1], [["voice_message", None]]])

    def test_typing_instead_lets_the_recording_go_and_opens_the_text_box(self):
        seen = self._check("""const doc = page.run('document'); for (const id of ['chat-message-input', 'voice-record-btn']) page.id(id).focus = () => { doc.activeElement = page.id(id); };
            await record(); await check(); await page.answer('voice/words', { error: 'No.' }, 502); await tap('type');
            look(); note(doc.activeElement.id); note(page.run('voiceCheck.note'));""")
        self.assertEqual(seen, [["closed", 0], "chat-message-input", None])

    def test_typing_instead_goes_to_the_room_the_recording_was_for(self):
        seen = self._check("""await record(); await page.go('2'); await check(); await page.answer('voice/words', { error: 'No.' }, 502); await tap('type');
            look(); note(String(page.run('currentRoomId')));""")
        self.assertEqual(seen, [["closed", 0], "901"])

    def test_the_card_stays_until_the_note_is_in_the_chat(self):
        seen = self._check("""await record(); await check(); await page.answer('voice/words', { text: 'Hello' }); type('Hello you'); await tap('send');
            const now = () => note(card.hidden, words.value, part('hint').textContent);
            now(); saved(2); saved(901, { is_voice: false }); saved(901, { member: 'you' }); refuses('Other room.', 2); refuses('A turn.', 901, { turn_id: 't' }); refuses('Old.', 901, { code: 'fetch_failed' }); now();
            refuses('You are muted.'); now(); await tap('send'); saved(); look(); note(page.run('sentWith').length);""")
        self.assertEqual(seen, [[False, "Hello you", "Sending…"]] * 2 + [[False, "Hello you", "Not sent. You are muted."], ["closed", 2], 2])

    def test_a_note_that_nobody_answers_can_be_sent_again(self):
        seen = self._check("""await record(); await check(); await page.answer('voice/words', { text: 'Hello' }); await tap('send');
            page.timers.pop()(); look(); note(part('hint').textContent); await tap('send'); saved(); look();""")
        self.assertEqual(seen, [["ready", 1], "No answer came back. Look in the chat before you send it again.", ["closed", 2]])

    def test_an_older_connection_refuses_in_the_chat_and_the_card_stays(self):
        seen = self._check("""await record(); await check(); await page.answer('voice/words', { text: 'Hello' }); await tap('send');
            saved(901, { member: 'security system', is_voice: false, content: 'You are muted.' }); look(); note(part('hint').textContent);""")
        self.assertEqual(seen, [["ready", 1], "Not sent. You are muted."])

    def test_the_card_says_how_long_the_recording_is_and_proves_who_asks(self):
        seen = self._check("""page.run("document.cookie = 'csrftoken=abc'; fetch = ((real) => (url, options) => { window.headers = options && options.headers; return real(url, options); })(fetch)");
            await record(); page.run("voiceAssistant.timerDisplay.textContent = '0:07'"); await check(); note(part('said').textContent, page.run('headers'));""")
        self.assertEqual(seen, [["You said 0:07", {"X-CSRFToken": "abc"}]])

    def test_a_checked_note_goes_to_the_room_it_was_started_in(self):
        seen = self._check("""await record(); await page.go('2'); await check(); await page.answer('voice/words', { text: 'Hello' });
            note(part('said').textContent.includes('for Room one')); await tap('send'); note(asks()[0].url, page.run('frames'));""")
        self.assertEqual(seen, [True, [reverse("chatbot:voice-words", args=[FIRST]), [["901", "901"]]]])

    def test_checked_words_stay_when_the_room_has_no_connection(self):
        seen = self._check("""await record(); await check(); await page.answer('voice/words', { text: 'Hello' }); type('Hello you');
            online('901', false); await tap('send'); look(); note(words.value, part('hint').textContent);
            online('901', true); await tap('send'); saved(); look(); note(page.run('sentWith'));""")
        self.assertEqual(seen, [["ready", 0], ["Hello you", "Not sent. Check your connection, then try again."],
                                ["closed", 1], [["voice_message", "Hello you"]]])

    def test_two_taps_on_send_are_one_note(self):
        seen = self._check("""await record(); await check(); await page.answer('voice/words', { text: 'Hello' });
            const send = page.id('voice-check-send'); send.dispatchEvent({ type: 'click' }); send.dispatchEvent({ type: 'click' });
            page.id('voice-check-discard').dispatchEvent({ type: 'click' }); await page.settle(); saved(); look();""")
        self.assertEqual(seen, [["closed", 1]])

    def test_words_that_cannot_be_sent_keep_the_send_button_off(self):
        seen = self._check("""await record(); await check(); await page.answer('voice/words', { text: 'Hello' }); const off = () => note(part('send').disabled, part('hint').textContent);
            off(); type('   '); off(); type('x'.repeat(5003)); off(); type('x'.repeat(4999) + '😀'); off(); look();""")
        self.assertEqual(seen, [[False, ""], [True, ""], [True, "Too long by 3 characters"], [False, ""], ["ready", 0]])

    def test_nothing_records_over_a_recording_that_is_being_checked(self):
        seen = self._check("""await record(); await check(); await stop(); note(page.run('asks').length, page.run('voiceAssistant.isRecording'));
            await tap('discard'); await record(); note(page.run('voiceAssistant.isRecording'));""")
        self.assertEqual(seen, [[0, False], True])

    def test_only_the_senders_own_note_offers_another_try_and_it_names_the_note(self):
        made = """page.run(`window.usernameGlobal = 'me'; const boxes = []; WaveSurfer = { create: () => ({ on() {} }) };
                for (const member of ['me', 'you']) { const box = document.createElement('li'); box.kids = []; box.appendChild = (el) => box.kids.push(el);
                    const make = document.createElement; document.createElement = () => { const el = make(); el.kids = []; el.appendChild = (kid) => el.kids.push(kid); return el; };
                    renderVoiceBubble(box, { id: 7, member, audio_url: '/uploads/voice/2/a.webm', voice_transcript: 'Transcription failed' }); document.createElement = make; boxes.push(box); }
                window.retries = boxes.map((box) => box.kids.filter((el) => el.className === 'voice-retry'));`);"""
        seen = self._check(made + """note(page.run('retries.map((found) => found.length)')); await page.go('2'); page.run('usernameGlobal = "me"');
            const again = page.run('retries[0][0].kids[0]');
            page.run(`sentAgain = []; activeRooms['2'].socket.send = (frame) => { sentAgain.push(JSON.parse(frame)); };`);
            online('2', false); again.onclick(); note(again.textContent, page.run('sentAgain').length);
            online('2', true); again.onclick(); note(again.textContent, page.run('sentAgain'));
            refuses('Rate limit exceeded.', 901); note(again.textContent); refuses('Rate limit exceeded.', 2); note(again.textContent);""")
        self.assertEqual(seen, [[1, 0], ["No connection, try again", 0],
                                ["Try again", [{"command": "voice_again", "from": "me", "chatid": "2", "message_id": 7}]],
                                "Try again", "Not possible now, try again later"])

    def test_an_upload_names_the_room_it_was_attached_in(self):
        seen = self._run("""page.run('initFileHandlers()'); await page.go('2');
            page.id('fileInput').files = [{ name: 'a.txt', type: 'text/plain' }]; page.id('fileInput').dispatchEvent({ type: 'change' });
            return page.asked.find((r) => r.url === '/uploads/').body.sent.map(([name, value]) => [name, value.name || String(value)]);""")
        self.assertEqual(seen, [["room_id", "2"], ["file", "a.txt"]])

    def _picture(self, steps):
        """What went out, as [room, words and picture, message it answers], then whatever the steps note down."""
        return self._run("""page.run(`window.frames = []; window.notes = []; window.toasts = []; messageActions = { showToast: (text) => toasts.push(text) };
                window.FileReader = class { readAsDataURL(file) { this.onload({ target: { result: 'data:' + file.name } }); } };
                for (const id of ['901', '2']) activeRooms[id] = { socket: { readyState: 1, send: (frame) => { const f = JSON.parse(frame); if (f.command === 'new_message') frames.push([id, String(f.chatid), f.message, f.reply_to]); } } };
                initFileHandlers();`);
            const box = page.id('chat-message-input'), card = page.run("document.querySelector('.file-preview')"), at = (part) => card.querySelector(part);
            const file = (name, type = 'image/png') => ({ name, type });
            const pick = (name, type) => { page.id('fileInput').files = [file(name, type)]; page.id('fileInput').dispatchEvent({ type: 'change' }); };
            const send = async (words) => { if (words !== undefined) box.value = words; page.id('chat-message-submit').dispatchEvent({ type: 'click' }); await page.settle(); };
            const uploads = () => page.asked.filter((r) => r.url === '/uploads/'), remove = () => page.run("document.querySelector('.close-preview')").dispatchEvent({ type: 'click' });
            const card_ = () => [card.style.display !== 'none' && card.classList.contains('is-picture'), at('.file-name').textContent, at('.picture-status').textContent];
            const note = (...seen) => page.run('notes').push(...seen);
            const rows = () => page.run("document.querySelector('.files-on-their-way')").childNodes, cancel = (at) => rows()[at].querySelector('.cancel-file').dispatchEvent({ type: 'click' });
            const files = () => rows().map((row) => [row.querySelector('.file-name').textContent, row.querySelector('.file-status').textContent]);
            %s return [page.run('frames'), ...page.run('notes')];""" % steps)

    def test_a_picture_waits_and_goes_out_with_the_words_as_one_message(self):
        # The words come first: in a group chat Kazi answers only when @kazi opens the message.
        seen = self._picture("""page.run('replyToMessageId = 77'); pick('rice.png'); note(uploads().length, card_());
            await send('@kazi who makes this?'); note(uploads()[0].body.sent.map(([k, v]) => [k, v.name || String(v)]), box.value, card_()[2]);
            await page.answer('/uploads/', { content: '![rice]' }); note(card_()[0], page.run('replyToMessageId')); await send('next');""")
        self.assertEqual(seen, [[["901", "901", "@kazi who makes this?\n\n![rice]", 77], ["901", "901", "next", None]],
                                0, [True, "rice.png", ""], [["room_id", "901"], ["file", "rice.png"]], "", "Sending…", False, None])

    def test_a_picture_can_go_without_words(self):
        self.assertEqual(self._picture("pick('a.png'); await send(''); await page.answer('/uploads/', { content: '![a]' });"),
                         [[["901", "901", "![a]", None]]])

    def test_a_removed_picture_is_never_sent_and_the_words_stay(self):
        seen = self._picture("""pick('a.png'); box.value = 'my words'; remove(); note(card_()[0], box.value, uploads().length);
            pick('b.png'); await send(); remove(); note(card_()[0], box.value); await page.answer('/uploads/', { content: '![b]' }); note(box.value);""")
        self.assertEqual(seen, [[], False, "my words", 0, False, "my words", "my words"])

    def test_a_picture_that_could_not_be_sent_stays_with_its_words(self):
        seen = self._picture("""pick('a.png'); await send('look'); await page.answer('/uploads/', { error: 'File too large.' }, 413); note(card_(), box.value);
            await send(); uploads()[1].done = true; uploads()[1].reject(new Error('offline')); await page.settle(); note(card_()[2], box.value);
            page.run("activeRooms['901'].socket.readyState = 3"); await send(); await page.answer('/uploads/', { content: '![a]' }); note(card_()[2], box.value);
            page.run("activeRooms['901'].socket.readyState = 1"); await send(); note(uploads().length, card_()[0], box.value);""")
        self.assertEqual(seen, [[["901", "901", "look\n\n![a]", None]], [True, "a.png", "File too large."], "look",
                                "Couldn't send the picture. Try again.", "look", "No connection. Try again.", "look", 3, False, ""])

    def test_a_picture_the_closing_connection_dropped_is_kept(self):
        # The socket still says it is open while it closes; its send() then answers false and nothing arrives.
        seen = self._picture("""pick('a.png'); page.run("sendNow = activeRooms['901'].socket.send; activeRooms['901'].socket.send = () => false");
            await send('look'); await page.answer('/uploads/', { content: '![a]' }); note(card_(), box.value);
            page.run("activeRooms['901'].socket.send = sendNow"); await send();""")
        self.assertEqual(seen, [[["901", "901", "look\n\n![a]", None]], [True, "a.png", "No connection. Try again."], "look"])

    def test_a_removed_picture_leaves_the_reply_and_the_text_box_ready(self):
        seen = self._picture("""page.run('replyToMessageId = 77'); pick('a.png'); await send('look'); page.run('document.activeElement = null'); remove();
            note(page.run('document.activeElement') === box); await send();""")
        self.assertEqual(seen, [[["901", "901", "look", 77]], True])

    def test_a_removed_file_is_never_sent(self):
        seen = self._picture("""pick('a.pdf', 'application/pdf'); cancel(0); note(files()); await page.answer('/uploads/', { content: 'the file' });
            pick('b.pdf', 'application/pdf'); await page.answer('/uploads/', { content: 'the next' }); note(files());""")
        self.assertEqual(seen, [[["901", "901", "the next", None]], [], []])

    def test_a_file_can_be_cancelled_while_a_picture_waits(self):
        seen = self._picture("""pick('a.png'); pick('b.pdf', 'application/pdf'); note(files()); cancel(0); note(files(), card_());
            await page.answer('/uploads/', { content: 'the file' }); await send('look'); await page.answer('/uploads/', { content: '![a]' });""")
        self.assertEqual(seen, [[["901", "901", "look\n\n![a]", None]], [["b.pdf", "Sending…"]], [], [True, "a.png", ""]])

    def test_a_file_can_be_cancelled_for_as_long_as_it_is_on_its_way(self):
        seen = self._picture("""pick('slow.pdf', 'application/pdf'); page.timers.forEach((fn) => fn()); await page.settle(); note(files());
            cancel(0); await page.answer('/uploads/', { content: 'the file' });""")
        self.assertEqual(seen, [[], [["slow.pdf", "Sending…"]]])

    def test_each_of_two_files_has_its_own_cancel(self):
        seen = self._picture("""pick('a.pdf', 'application/pdf'); pick('b.pdf', 'application/pdf'); cancel(0); note(files());
            await page.answer('/uploads/', { content: 'file a' }); await page.answer('/uploads/', { content: 'file b' }); note(files());""")
        self.assertEqual(seen, [[["901", "901", "file b", None]], [["b.pdf", "Sending…"]], []])

    def test_a_file_on_its_way_is_shown_in_its_own_room(self):
        seen = self._picture("""pick('a.pdf', 'application/pdf'); await page.go('2'); note(files()); await page.go('901'); note(files());
            cancel(0); await page.answer('/uploads/', { content: 'the file' });""")
        self.assertEqual(seen, [[], [], [["a.pdf", "Sending…"]]])

    def test_a_file_that_could_not_be_sent_says_why(self):
        seen = self._picture("""pick('a.pdf', 'application/pdf'); await page.answer('/uploads/', { error: 'File too large.' }, 413); note(files()); cancel(0); note(files());
            pick('b.pdf', 'application/pdf'); uploads()[1].done = true; uploads()[1].reject(new Error('offline')); await page.settle(); note(files()); cancel(0);
            page.run("activeRooms['901'].socket.send = () => false"); pick('c.pdf', 'application/pdf'); await page.answer('/uploads/', { content: 'the file' }); note(files());""")
        self.assertEqual(seen, [[], [["a.pdf", "Not sent: File too large."]], [], [["b.pdf", "Not sent: the upload failed. Choose the file again."]],
                                [["c.pdf", "Not sent: no connection. Choose the file again."]]])

    def test_a_files_card_does_not_show_what_was_said_about_a_picture(self):
        seen = self._picture("""pick('a.png'); await send(); await page.answer('/uploads/', { error: 'File too large.' }, 413); remove();
            pick('b.pdf', 'application/pdf'); note(card_()[0], files());""")
        self.assertEqual(seen, [[], False, [["b.pdf", "Sending…"]]])

    def test_words_too_long_beside_a_picture_are_kept(self):
        seen = self._picture("""pick('a.png'); await send('x'.repeat(4995)); await page.answer('/uploads/', { content: '![a]' });
            note(card_()[2], box.value.length); await send('x'.repeat(4994));""")
        self.assertEqual(seen[1:], ["Too long to send with a picture. Shorten your message.", 4995])
        self.assertEqual([len(frame[2]) for frame in seen[0]], [5000])

    def test_the_limit_counts_an_emoji_as_one_as_the_server_does(self):
        seen = self._picture("""pick('a.png'); await send('\\u{1F35A}'.repeat(4000)); await page.answer('/uploads/', { content: '![a]' }); note(card_()[0]);""")
        self.assertEqual([[len(frame[2]) for frame in seen[0]], seen[1]], [[4006], False])

    def test_another_file_does_not_hide_a_waiting_picture(self):
        seen = self._picture("""pick('a.png'); pick('b.pdf', 'application/pdf'); note(card_()); await page.answer('/uploads/', { content: 'the file' });
            note(card_()); remove(); note(card_()[0]); await send('words');""")
        self.assertEqual(seen, [[["901", "901", "the file", None], ["901", "901", "words", None]],
                                [True, "a.png", ""], [True, "a.png", ""], False])

    def test_a_waiting_picture_stays_in_its_room(self):
        seen = self._picture("""pick('a.png'); await page.go('2'); note(card_()[0]); await send('hello'); await page.go('901'); note(card_()[0]);
            await send('what is it?'); await page.go('2'); box.value = 'other'; await page.answer('/uploads/', { error: 'No.' }, 400); note(card_()[0], box.value);
            box.value = ''; await page.go('901'); note(card_()[2], box.value); await send(); await page.go('2'); await page.answer('/uploads/', { content: '![a]' });""")
        self.assertEqual(seen, [[["2", "2", "hello", None], ["901", "901", "what is it?\n\n![a]", None]],
                                False, True, False, "other", "No.", "what is it?"])

    def test_send_twice_sends_a_picture_once(self):
        seen = self._picture("""pick('a.png'); await send('one'); await send('two'); note(uploads().length, box.value);
            pick('late.png'); note(card_()[1]); await page.answer('/uploads/', { content: '![a]' });""")
        self.assertEqual(seen, [[["901", "901", "one\n\n![a]", None]], 1, "two", "a.png"])

    def test_a_pasted_or_dropped_picture_waits_too(self):
        seen = self._picture("""let stopped = 0; const preventDefault = () => { stopped += 1; }, main = page.run("document.querySelector('.chat-container')");
            const paste = (files, text) => box.dispatchEvent({ type: 'paste', preventDefault, clipboardData: { files, getData: () => text } });
            const drop = (files) => main.dispatchEvent({ type: 'drop', preventDefault, dataTransfer: { types: ['Files'], files } });
            paste([file('cells.png')], 'A1 B1'); note(card_()[0], stopped); paste([file('shot.png')], ''); note(card_()[1], stopped);
            drop([file('new.png')]); note(card_()[1], stopped); drop([file('a.pdf', 'application/pdf')]); note(card_()[1], stopped, page.run('toasts'), uploads().length);""")
        self.assertEqual(seen, [[], False, 0, "shot.png", 1, "new.png", 2, "new.png", 3,
                                ["Only pictures can be dropped here. Use the paperclip for other files."], 0])

    def _refused(self, steps, protocol=2):
        """Real sockets and frames: what went out as [room, words, message it answers], then whatever the steps note down."""
        return self._run("""page.run(`window.frames = []; window.notes = []; window.toasts = []; window.reloads = []; messageActions = { showToast: (text) => toasts.push(text) };
                window.FileReader = class { readAsDataURL(file) { this.onload({ target: { result: 'data:' + file.name } }); } }; usernameGlobal = 'me'; createMessage = () => {};
                ReconnectingWebSocket = class { constructor(url) { this.readyState = 1; this.room = url.split('/').at(-2); } send(frame) { const f = JSON.parse(frame); if (f.command === 'new_message') frames.push(f); } };
                for (const id of ['901', '2']) { connectToChat(id); activeRooms[id].socket.onopen(); }
                reloadRoomMessages = (id) => reloads.push(id); initFileHandlers();`);
            const box = page.id('chat-message-input'), card = page.run("document.querySelector('.file-preview')"), frames = page.run('frames');
            const pick = (name, type = 'image/png') => { page.id('fileInput').files = [{ name, type }]; page.id('fileInput').dispatchEvent({ type: 'change' }); };
            const send = async (words) => { if (words !== undefined) box.value = words; page.id('chat-message-submit').dispatchEvent({ type: 'click' }); await page.settle(); };
            const hear = (room, frame) => { page.sandbox.heard = JSON.stringify({ v: 2, ...frame }); page.run(`activeRooms['${room}'].socket.onmessage({ data: heard })`); };
            const refuse = (at, more = {}) => hear(frames[at].chatid, { type: 'error', code: 'rate_limited', message: 'Too many.', client_id: frames[at].client_id, saved: false, ...more });
            const saved = (at, id) => hear(frames[at].chatid, { type: 'message.created', message: { id, member: 'me', content: frames[at].message }, client_id: frames[at].client_id });
            const messages = (room, list, more = false) => hear(room, { type: 'messages', messages: list, has_more: more, oldest_id: list.length ? list[0].id : null });
            const ready = (room) => hear(room, { type: 'session.ready', protocol: %d, resumable: false }); ready('901'); ready('2');
            const reconnect = (room) => { page.run(`activeRooms['${room}'].socket.onclose({ code: 1006 }); activeRooms['${room}'].socket.onopen()`); ready(room); };
            const files = () => page.run("document.querySelector('.files-on-their-way')").childNodes.map((row) => [row.querySelector('.file-name').textContent, row.querySelector('.file-status').textContent]);
            const shown = () => [card.style.display !== 'none' && card.classList.contains('is-picture'), card.querySelector('.picture-status').textContent], reply = () => page.run('replyToMessageId');
            const note = (...seen) => page.run('notes').push(...seen);
            %s return [frames.map((f) => [f.chatid, f.message, f.reply_to]), ...page.run('notes')];""" % (protocol, steps), extra=("turn-store.js", "turn-view.js"))

    def test_a_refused_message_comes_back_with_its_reply_and_the_reason(self):
        seen = self._refused("""page.run('replyToMessageId = 77'); await send('my words'); note(box.value, reply()); box.value = 'more'; refuse(0);
            note(box.value, reply(), page.run('toasts')); await send(); saved(1, 5); refuse(1); note(box.value);""")
        self.assertEqual(seen, [[["901", "my words", 77], ["901", "my words\nmore", 77]], "", None, "my words\nmore", 77,
                                ["Not sent. Too many. Your message is back in the text box."], ""])

    def test_a_refused_message_waits_for_its_own_room(self):
        seen = self._refused("""await send('for 901'); await page.go('2'); box.value = 'for 2'; refuse(0); note(box.value, page.run('toasts')); box.value = '';
            await page.go('901'); note(box.value); await page.go('2'); await page.go('901'); note(box.value);""")
        self.assertEqual(seen, [[["901", "for 901", None]], "for 2", ["Not sent. Too many. Your message is waiting in the chat you wrote it in."],
                                "for 901", "for 901"])

    def test_words_that_came_back_are_not_carried_into_another_room(self):
        seen = self._refused("""page.run('replyToMessageId = 77'); await send('for 901'); refuse(0); box.value += ', and more';
            await page.go('2'); note(box.value, reply()); await send('for 2'); await page.go('901'); note(box.value, reply());""")
        self.assertEqual(seen, [[["901", "for 901", 77], ["2", "for 2", None]], "", None, "for 901, and more", 77])

    def test_each_room_keeps_its_own_draft_and_the_message_it_answers(self):
        seen = self._refused("""page.run('replyToMessageId = 77'); box.value = 'for 901'; await page.go('2'); note(box.value, reply());
            await send('for 2'); box.value = 'more for 2'; await page.go('901'); note(box.value, reply());
            await page.go('2'); note(box.value, reply()); await page.go('901'); await send(); await page.go('2'); await page.go('901'); note(box.value, reply());""")
        self.assertEqual(seen, [[["2", "for 2", None], ["901", "for 901", 77]], "", None, "for 901", 77, "more for 2", None, "", None])

    def test_a_refused_message_goes_above_the_draft_its_room_kept(self):
        seen = self._refused("""await send('first'); await send('second'); refuse(0); box.value += '\\ntyped since'; await page.go('2'); box.value = 'for 2'; refuse(1);
            note(box.value); await page.go('901'); note(box.value); await page.go('2'); note(box.value);""")
        self.assertEqual(seen[1:], ["for 2", "first\nsecond\ntyped since", "for 2"])

    def test_words_that_were_sent_again_leave_no_trace_in_the_box(self):
        for again in ("await send();", "pick('a.png'); await send(); await page.answer('/uploads/', { content: '![a]' });"):
            with self.subTest(again=again):
                seen = self._refused("await send('hello'); refuse(0);" + again + "saved(1, 5); await send('second'); box.value = 'hello again'; refuse(2); note(box.value);")
                self.assertEqual(seen[1:], ["second\nhello again"])
        seen = self._refused("""await send('hello'); await send('second'); refuse(0); box.value = ''; box.dispatchEvent({ type: 'input' });
            box.value = 'hello again'; refuse(1); note(box.value);""")
        self.assertEqual(seen[1:], ["second\nhello again"])

    def test_refused_messages_come_back_in_the_order_they_were_written(self):
        for lost in ("refuse(0); refuse(1);", "reconnect('901'); messages('901', []);", "await page.go('2'); refuse(0); refuse(1); await page.go('901');"):
            with self.subTest(lost=lost):
                self.assertEqual(self._refused("await send('first'); await send('second'); box.value = 'typed since'; %s note(box.value);" % lost)[1:], ["first\nsecond\ntyped since"])

    def test_a_refused_picture_comes_back_with_its_words_and_reply(self):
        seen = self._refused("""page.run('replyToMessageId = 77'); pick('a.png'); await send('look'); await page.answer('/uploads/', { content: '![a]' }); note(shown()); refuse(0);
            note(shown(), box.value); await send(); note(page.asked.filter((r) => r.url === '/uploads/').length, shown()[0], box.value);""")
        self.assertEqual(seen, [[["901", "look\n\n![a]", 77]] * 2, [False, "Sending…"], [True, "Not sent. Too many."], "look", 1, False, ""])

    def test_a_refused_picture_does_not_take_the_place_of_the_next_one(self):
        seen = self._refused("""pick('a.png'); await send('look'); await page.answer('/uploads/', { content: '![a]' }); pick('b.png'); refuse(0);
            const name = () => card.querySelector('.file-name').textContent;
            note(name(), box.value, page.run('toasts')); page.run('removeWaitingPicture()'); note(name(), shown(), box.value); await send(); note(shown()[0]);""")
        self.assertEqual(seen, [[["901", "look\n\n![a]", None]] * 2, "b.png", "", ["Not sent. Too many. Your picture comes back after the one that waits now."],
                                "a.png", [True, "Not sent. Too many."], "look", False])

    def test_a_refused_picture_waits_for_its_own_room(self):
        seen = self._refused("""pick('a.png'); await send('look'); await page.answer('/uploads/', { content: '![a]' }); await page.go('2'); refuse(0);
            note(shown()[0], box.value, page.run('toasts')); await page.go('901'); note(shown(), box.value);""")
        self.assertEqual(seen[1:], [False, "", ["Not sent. Too many. Your picture is waiting in the chat you sent it to."], [True, "Not sent. Too many."], "look"])

    def test_a_refused_file_says_so(self):
        seen = self._refused("""page.run('replyToMessageId = 77'); pick('a.pdf', 'application/pdf'); await page.answer('/uploads/', { content: 'the file' }); note(files(), reply());
            refuse(0); note(files(), reply(), box.value);""")
        self.assertEqual(seen, [[["901", "the file", 77]], [], None, [["a.pdf", "Not sent. Too many. Choose the file again."]], 77, ""])

    def test_a_message_that_was_saved_is_not_offered_again(self):
        seen = self._refused("""await send('one'); refuse(0, { code: 'server_error', saved: true }); note(box.value, page.run('reloads'), page.run('toasts'));""")
        self.assertEqual(seen[1:], ["", ["901"], []])

    def test_after_a_lost_connection_only_what_was_not_saved_comes_back(self):
        # 'again' was said before (4), and is said twice more: one of these was saved (6).
        seen = self._refused("""messages('901', [{ id: 4, member: 'me', content: 'again' }]); await send('again'); await send('again'); await send('kept'); reconnect('901');
            note(box.value); messages('901', [{ id: 4, member: 'me', content: 'again' }, { id: 5, member: 'kazi', content: 'again' }, { id: 6, member: 'me', content: 'again' }, { id: 7, member: 'me', content: 'kept' }]);
            note(box.value, page.run('toasts')); messages('901', []); note(box.value);""")
        self.assertEqual(seen[1:], ["", "again", ["Not sent. The connection was lost. Your message is back in the text box."], "again"])

    def test_the_same_words_to_another_message_do_not_hide_a_lost_reply(self):
        lost = """page.run('replyToMessageId = 77'); await send('yes'); reconnect('901');
            messages('901', [{ id: 9, member: 'me', content: 'yes', parent_id: %d }]); note(box.value, reply());"""
        self.assertEqual(self._refused(lost % 88)[1:], ["yes", 77])
        self.assertEqual(self._refused(lost % 77)[1:], ["", None])

    def test_a_saved_message_is_known_by_the_words_the_server_keeps(self):
        blank = "".join(char for char in map(chr, range(sys.maxunicode + 1)) if char.isspace())
        self.assertEqual((blank + "hello" + blank).strip(), "hello")  # what chatbot/inbound.py does before it saves
        seen = self._refused("""page.run('sendMessageTo')('901', %s, null, (why) => note(why)); reconnect('901');
            messages('901', [{ id: 9, member: 'me', content: 'hello', parent_id: null }]); note('end');""" % json.dumps(blank + "hello" + blank))
        self.assertEqual(seen[1:], ["end"])

    def test_the_same_words_that_were_saved_before_do_not_hide_a_lost_message(self):
        for before in ("await send('ok'); await send('ok'); saved(0, 201);", "await send('ok'); messages('901', [{ id: 201, member: 'me', content: 'ok' }]);"):
            with self.subTest(before=before):
                self.assertEqual(self._refused(before + "reconnect('901'); messages('901', [{ id: 201, member: 'me', content: 'ok' }]); note(box.value);")[1:], ["ok"])

    def test_a_message_that_may_be_further_up_comes_back_with_a_warning(self):
        page = "messages('901', Array.from({ length: 20 }, (_, i) => ({ id: %d + i, member: 'ann', content: 'news' })), true);"
        seen = self._refused(page % 10 + "await send('mine'); reconnect('901');" + page % 40 + "note(box.value, page.run('toasts'));")
        self.assertEqual(seen[1:], ["mine", ["The connection was lost. Look further up in the chat before you send this again: it may be there. Your message is back in the text box."]])
        seen = self._refused(page % 10 + "await send('mine'); reconnect('901');" + page % 29 + "note(box.value, page.run('toasts'));")
        self.assertEqual(seen[1:], ["mine", ["Not sent. The connection was lost. Your message is back in the text box."]])

    def test_a_message_refused_after_an_edit_goes_under_the_edited_line(self):
        seen = self._refused("""await send('hello'); await send('second'); refuse(0); box.value = 'hello world'; refuse(1); note(box.value);
            box.value = 'hello world\\nsecond\\nmore'; await page.go('2'); await page.go('901'); note(box.value);""")
        self.assertEqual(seen[1:], ["hello world\nsecond", "hello world\nsecond\nmore"])
        for edited in ("hell", "oh hello", "goodbye"):
            with self.subTest(edited=edited):
                seen = self._refused("await send('hello'); await send('second'); refuse(0); box.value = '%s\\nmore'; refuse(1); note(box.value);" % edited)
                self.assertEqual(seen[1:], [f"{edited}\nsecond\nmore"])

    def test_clearing_the_box_lets_go_of_the_message_it_answered(self):
        seen = self._refused("""page.run('replyToMessageId = 77'); box.value = 'no'; box.dispatchEvent({ type: 'input' }); note(reply());
            box.value = ''; box.dispatchEvent({ type: 'input' }); note(reply()); await send('something else');""")
        self.assertEqual(seen, [[["901", "something else", None]], 77, None])

    def test_a_box_that_lost_its_quote_lets_go_of_the_message_it_answered(self):
        typed = "box.value = %s; box.dispatchEvent({ type: 'input' }); at();"
        seen = self._reply_to("ask(77); await answered(77); " + typed % "'@kazi ' + box.value + 'yes'" + "ask(78); await answered(78); at();" + typed % "'something else'")
        self.assertEqual(seen, ["@kazi Replying to 77\n\nyes", 77, "@kazi Replying to 78\n\nyes", 78, "something else", None])

    def test_clearing_the_box_beside_a_refused_picture_lets_go_of_the_message_it_answered(self):
        seen = self._refused("""page.run('replyToMessageId = 77'); pick('a.png'); await send('look'); await page.answer('/uploads/', { error: 'Too large.' }, 413);
            note(box.value, reply()); box.value = ''; box.dispatchEvent({ type: 'input' }); await page.go('2'); await page.go('901'); await send('new words'); await page.answer('/uploads/', { content: '![a]' });""")
        self.assertEqual(seen, [[["901", "new words\n\n![a]", None]], "look", 77])

    def test_a_refused_file_chosen_again_after_a_switch_answers_the_same_message(self):
        seen = self._refused("""page.run('replyToMessageId = 77'); pick('a.pdf', 'application/pdf'); await page.answer('/uploads/', { content: 'the file' }); refuse(0);
            await page.go('2'); note(reply()); await page.go('901'); note(reply(), box.value);
            pick('a.pdf', 'application/pdf'); await page.answer('/uploads/', { content: 'the file' });""")
        self.assertEqual(seen, [[["901", "the file", 77]] * 2, None, 77, ""])

    def _reply_to(self, steps):
        """What the box holds and which message it answers, after `steps`. `ask(id)` picks Reply on a message, `answered(id)` is the server's answer."""
        return self._refused("""const at = () => note(box.value, reply());
            const ask = (id) => { page.run(`MessageActions.prototype.replyToMessage.call(messageActions, ${id}, 'text')`); };
            const answered = (id) => page.answer(`messages/${id}/reply`, { reply_prefix: `Replying to ${id}\\n\\n` });""" + steps)[1:]

    def test_reply_puts_the_quoted_words_above_the_draft(self):
        self.assertEqual(self._reply_to("box.value = 'my words'; ask(77); await answered(77); at();"), ["Replying to 77\n\nmy words", 77])

    def test_a_second_reply_takes_the_place_of_the_first(self):
        seen = self._reply_to("box.value = 'my words'; ask(77); await answered(77); await page.go('2'); await page.go('901'); ask(78); await answered(78); at();")
        self.assertEqual(seen, ["Replying to 78\n\nmy words", 78])

    def test_reply_after_a_refusal_takes_the_place_of_the_quote_that_came_back(self):
        for back in ("await send(); refuse(0);", "pick('a.png'); await send(); await page.answer('/uploads/', { content: '![a]' }); refuse(0);"):
            with self.subTest(back=back):
                seen = self._reply_to("box.value = 'my words'; ask(77); await answered(77);" + back + "at(); ask(78); await answered(78); at();")
                self.assertEqual(seen, ["Replying to 77\n\nmy words", 77, "Replying to 78\n\nmy words", 78])

    def test_a_refusal_after_reply_goes_under_the_quote_and_what_came_back_before(self):
        seen = self._reply_to("""await send('hello'); await send('second'); await send('third'); refuse(0); ask(77); await answered(77); box.value += '\\ntyped'; refuse(1); at();
            ask(78); await page.go('2'); await answered(78); await page.go('901'); refuse(2); at();""")
        self.assertEqual(seen, ["Replying to 77\n\nhello\nsecond\ntyped", 77, "Replying to 78\n\nhello\nsecond\nthird\ntyped", 78])
        seen = self._reply_to("await send('hello'); ask(77); await answered(77); box.value += 'typed'; refuse(0); at();")
        self.assertEqual(seen, ["Replying to 77\n\nhello\ntyped", 77])

    def test_refused_replies_say_once_what_they_answer_and_never_change_what_the_box_answers(self):
        reply = "ask(%d); await answered(%d); box.value += '%s'; await send();"
        both = reply % (77, 77, "one") + reply % (77, 77, "two") + "refuse(0); refuse(1); at();"
        self.assertEqual(self._reply_to(both), ["Replying to 77\n\none\ntwo", 77])
        other = reply % (77, 77, "one") + "ask(78); await answered(78); box.value += 'two'; refuse(0); at();"
        self.assertEqual(self._reply_to(other), ["Replying to 78\n\nReplying to 77\n\none\ntwo", 78])

    def test_only_the_last_reply_that_was_picked_in_a_room_counts(self):
        asked = "box.value = 'my words'; ask(77); ask(78);"
        for late in ("await answered(78); await answered(77); at();", "await answered(77); await answered(78); at();",
                     "await answered(78); await page.go('2'); await answered(77); await page.go('901'); at();"):
            with self.subTest(late=late):
                self.assertEqual(self._reply_to(asked + late), ["Replying to 78\n\nmy words", 78])
        seen = self._reply_to("ask(77); await page.go('2'); ask(88); await answered(77); await answered(88); at(); await page.go('901'); at();")
        self.assertEqual(seen, ["Replying to 88\n\n", 88, "Replying to 77\n\n", 77])  # each room has its own last one

    def test_a_quote_with_other_line_ends_is_still_known(self):
        seen = self._reply_to("""box.value = 'my words'; ask(77); await page.answer('messages/77/reply', { reply_prefix: 'Replying to "a\\r\\nb"\\n\\n' }); at(); ask(78); await answered(78); at();""")
        self.assertEqual(seen, ['Replying to "a\nb"\n\nmy words', 77, "Replying to 78\n\nmy words", 78])

    def test_a_late_reply_answer_goes_to_the_draft_of_its_own_room(self):
        seen = self._reply_to("""box.value = 'for 901'; ask(77); await page.go('2'); box.value = 'for 2'; await answered(77); at(); await page.go('901'); at();
            ask(78); await page.go('2'); await page.go('901'); await answered(78); at();""")
        self.assertEqual(seen, ["for 2", None, "Replying to 77\n\nfor 901", 77, "Replying to 78\n\nfor 901", 78])

    def test_the_typing_sign_stays_until_three_seconds_after_the_last_key(self):
        seen = self._run("""const made = [], create = page.run('document').createElement; page.run('document').createElement = (tag) => { made.push(create(tag)); return made.at(-1); };
            page.run("KaziRooms.open('2', { view: new (document.body.constructor)() })"); const sign = made.find((el) => el.className === 'typing-indicator'), first = page.timers.length;
            const types = () => page.run("KaziRooms.hear('2', 'typing', { from: 'sam' })"), shown = [sign.style.display]; types(); types();
            for (const at of [first, first + 1]) { page.timers[at](); shown.push(sign.style.display); } return shown;""", extra=("room-host.js", "rooms/typing-sign.js"))
        self.assertEqual(seen, ["none", "flex", "none"])

    def test_a_room_that_closed_for_you_does_not_offer_to_leave_it(self):
        seen = self._run("""await page.go('2'); const row = page.id('room-li-2'), item = page.id('leaveRoomItem'), at = () => [row.dataset.leave, item.hidden]; row.dataset.leave = 'true'; item.hidden = false;
            const ends = (code) => page.run(`connectToChat('2'); activeRooms['2'].socket.onclose({ code: ${code} })`); ends(1006); const down = at(); ends(4003); return [down, at()];""",
                         extra=("room-host.js", "access-close.js"))
        self.assertEqual(seen, [["true", False], ["false", True]])

    def test_leaving_moves_the_page_on_only_when_that_room_is_on_screen(self):
        seen = self._run("""page.run("location.assign = (url) => { window.went = url; }; KaziRooms = { open: (id, lent) => { window.lent = lent; } }; connectToChat('2')");
            const row = page.id('room-li-2'), at = () => [Boolean(row.gone), page.run('window.went') || null]; page.run('lent.left(false)'); const beside = at(); row.gone = false; page.run('lent.left(true)'); return [beside, at()];""")
        self.assertEqual(seen, [[True, None], [False, "/chatbot/redirect/#chats"]])

    def test_the_at_popup_and_the_quick_actions_go_when_the_room_changes(self):
        seen = self._run("""const popup = page.run("document.querySelector('.kazi-autocomplete')"), panel = page.run("document.querySelector('.kazi-quick-prompts')");
            page.run("new KaziAssistant('me')"); panel.classList.add('active'); const before = [!!popup.gone, panel.classList.contains('active')];
            await page.go('2'); return [before, [!!popup.gone, panel.classList.contains('active')]];""", extra=("ai-assistant.js",))
        self.assertEqual(seen, [[False, True], [True, False]])

    def test_an_upload_window_still_waiting_does_not_open_over_the_next_room(self):
        seen = self._run("""const shown = () => page.run('messageActions.uploadModal').open;
            await page.answer('rooms/901/documents/quota', {}, 500); page.run('messageActions.openUploadModal()'); await page.go('2');
            await page.answer('rooms/901/documents/quota', {}, 500); return shown();""", boot=["new MessageActions"])
        self.assertIs(seen, False)

    def test_on_a_v1_socket_nothing_is_offered_again(self):
        self.assertEqual(self._refused("await send('one'); reconnect('901'); messages('901', []); note(box.value, page.run('toasts'), page.run('notSavedYet.size'));", protocol=1)[1:], ["", [], 0])

    def test_a_refused_message_says_nothing_about_a_voice_note(self):
        seen = self._refused("""page.run("window.said = []; window.voiceCheck = { refused: (room, why) => said.push(why), answered() {} }"); await send('one'); refuse(0);
            hear('901', { type: 'error', code: 'muted', message: 'Muted.' }); note(page.run('said'));""")
        self.assertEqual(seen[1:], [["Muted."]])

    def test_a_voice_note_is_played_from_the_uploads_address(self):
        seen = self._run("""page.run(`played = []; WaveSurfer = { create: (o) => { played.push(o.url); return { on() {} }; } };
                getComputedStyle = () => ({ getPropertyValue: () => '' }); KAZI_MEDIA_URL = 'https://files.example/';`);
            for (const url of ['/uploads/voice/2/a.webm', 'https://files.example/a.webm', 'ai_speech/2/a.mp3']) {
                page.run(`renderVoiceBubble(document.createElement('li'), { id: 5, audio_url: '${url}' })`); page.timers.pop()();
            }
            return page.run('played');""")
        self.assertEqual(seen, ["/uploads/voice/2/a.webm", "https://files.example/a.webm", "/uploads/ai_speech/2/a.mp3"])

    def test_a_late_upload_leaves_the_reader_where_they_are(self):
        scenario = """page.run("connectToChat('901'); initFileHandlers();");
            page.id('fileInput').files = [{ name: 'a.txt', type: 'text/plain' }]; page.id('fileInput').dispatchEvent({ type: 'change' });
            %s page.run('setChatFollowing(false)'); await page.answer('/uploads/', { content: 'the file' });
            return page.run('isChatFollowing()');"""
        self.assertIs(self._run(scenario % ""), True)
        self.assertIs(self._run(scenario % "await page.go('2');"), False)

    def test_a_reply_target_does_not_follow_to_another_room(self):
        self.assertIsNone(self._run("page.run('replyToMessageId = 77'); await page.go('2'); return page.run('replyToMessageId');"))

    def test_a_late_reply_answer_leaves_another_rooms_message_box_alone(self):
        scenario = """page.run("MessageActions.prototype.replyToMessage.call({ closeDropdown() {}, showToast() {} }, 77, 'text')");
            const box = page.id('chat-message-input'); box.value = 'my words'; %s
            await page.answer('rooms/901/messages/77/reply', { reply_prefix: '> text' }); return [box.value, page.run('replyToMessageId')];"""
        self.assertEqual(self._run(scenario % ""), ["> textmy words", 77])
        self.assertEqual(self._run(scenario % "await page.go('2'); box.value = 'my words';"), ["my words", None])

    def test_the_room_already_on_screen_is_not_switched_to(self):
        seen = self._run("""page.run("window.switches = 0; document.addEventListener('kazi:room-changed', () => { switches += 1; })");
            await page.go('901'); const own = page.run('switches'); await page.go('2'); return [own, page.run('switches')];""")
        self.assertEqual(seen, [0, 1])

    def test_an_invite_answer_stays_out_of_another_rooms_form(self):
        scenario = """const email = page.id('inviteEmail'); email.value = 'first@example.com'; page.run("KaziOverlay.open(document.getElementById('inviteUserModal'))"); page.run('handleInviteUser({ preventDefault() {} })');
            %s await page.answer('invite', { status: 'success', message: 'Done' }); %s
            page.timers.forEach((fn) => fn()); return [email.value, page.log.closed, page.asked.find((r) => r.url.includes('invite')).body];"""
        body = f"room_id={FIRST}&email=first%40example.com"
        switch = "await page.go('2'); email.value = 'second@example.com';"
        self.assertEqual(self._run(scenario % ("", "")), ["", 1, body])
        self.assertEqual(self._run(scenario % (switch, "")), ["second@example.com", 0, body])
        self.assertEqual(self._run(scenario % ("", switch)), ["second@example.com", 0, body])

    def test_an_invite_message_goes_when_the_room_changes(self):
        seen = self._run("page.id('inviteMessage').textContent = 'No such user'; await page.go('2'); return page.id('inviteMessage').textContent;")
        self.assertEqual(seen, "")

    def test_an_invite_address_goes_when_the_room_changes(self):
        seen = self._run("page.id('inviteEmail').value = 'first@example.com'; await page.go('2'); return page.id('inviteEmail').value;")
        self.assertEqual(seen, "")

    ADDING = """const [note, add, who] = ['inviteNote', 'inviteAdd', 'inviteEmail'].map(page.id), open = () => page.run("KaziOverlay.open(document.getElementById('inviteUserModal'))");
        let said = []; note.appendChild = (el) => said.push(el.textContent); page.run('document').createTextNode = (words) => ({ textContent: words });
        const state = () => [Boolean(add.disabled), said.splice(0).join(''), add.textContent];
        const type = (words) => { who.value = words; who.dispatchEvent({ type: 'input' }); }; const year = new Date().getFullYear();
    """

    def test_what_someone_new_can_read_is_said_before_the_button_works(self):
        seen = self._run(self.ADDING + """open(); type('dan'); const waiting = [...state(), note.textContent, page.asked.pop().url];
            page.asked.push({ url: 'x' }); page.id('inviteUserModal').close(); open();
            await page.answer('people', { earlier: { messages: 1214, since: `${year}-11-03T09:00:00Z` } }); const ready = state();
            type(''); return [waiting, ready, state()];""")
        self.assertEqual(seen, [
            [True, "", "Add", "Checking what they will be able to read...", "/chatbot/api/rooms/901/people/?earlier=1"],
            [False, "dan will be able to read all earlier messages here. That is 1,214 messages since 3 November, with their files.", "Add dan"],
            [False, "They will be able to read all earlier messages here. That is 1,214 messages since 3 November, with their files.", "Add"],
        ])

    def test_the_words_fit_the_number_of_messages(self):
        read = "They will be able to read all earlier messages here."
        for earlier, status, words in (
            ("{ messages: 1, since: `${year}-11-03T09:00:00Z` }", 200, " That is 1 message from 3 November, with its files."),
            ("{ messages: 2, since: '2019-11-03T09:00:00Z' }", 200, " That is 2 messages since 3 November 2019, with their files."),
            ("{ messages: 0, since: null }", 200, " There are none yet."),
            ("null", 200, " That includes the files."),
            ("{ messages: 5, since: '2019-11-03T09:00:00Z' }", 503, " That includes the files."),
        ):
            with self.subTest(earlier=earlier, status=status):
                seen = self._run(self.ADDING + f"open(); await page.answer('people', {{ earlier: {earlier} }}, {status}); return state();")
                self.assertEqual(seen, [False, read + words, "Add"])

    def test_the_button_works_without_a_number_when_no_answer_comes(self):
        seen = self._run(self.ADDING + "open(); page.timers.forEach((fn) => fn()); return state();")
        self.assertEqual(seen, [False, "They will be able to read all earlier messages here. That includes the files.", "Add"])

    def test_what_someone_new_can_read_is_said_aloud_once(self):
        seen = self._run(self.ADDING + """const aloud = page.id('inviteAloud'); open(); const waiting = aloud.textContent;
            await page.answer('people', { earlier: { messages: 0, since: null } }); const ready = aloud.textContent; type('dan'); const typed = aloud.textContent;
            page.id('inviteUserModal').close(); open(); return [waiting, ready, typed === ready, aloud.textContent];""")
        self.assertEqual(seen, ["", "They will be able to read all earlier messages here. There are none yet.", True, ""])
        page = (JS.parents[1] / "templates" / "chatbot" / "chatbase.html").read_text(encoding="utf-8")
        self.assertIn('<span id="inviteAloud" class="visually-hidden" role="status"></span>', page)
        self.assertRegex(page, r'<button type="submit"[^>]* id="inviteAdd" aria-describedby="inviteNote"')

    def test_what_one_room_holds_is_not_said_in_another(self):
        seen = self._run(self.ADDING + """open(); await page.go('2'); page.id('inviteUserModal').close(); open();
            await page.answer('rooms/901/people', { earlier: { messages: 9, since: `${year}-11-03T09:00:00Z` } }); const before = state();
            await page.answer('rooms/2/people', { earlier: { messages: 0, since: null } }); return [before, state()];""")
        self.assertEqual(seen, [[True, "", "Add"], [False, "They will be able to read all earlier messages here. There are none yet.", "Add"]])

    def test_a_line_about_people_leaves_a_reply_that_is_being_written_alone(self):
        self.assertEqual(self._run("""const hidden = []; page.sandbox.kaziAssistant = { hideAIThinking: () => hidden.push(1), checkForTrigger() {} }; page.run('createMessage = () => {}');
            const told = (more) => { page.run(`handleMessageCreated(${JSON.stringify({ message: { id: 9, member: 'kazi', content: 'x', ...more } })}, '901', false)`); return hidden.length; };
            return [told({ about: 'people' }), told({})];"""), [0, 1])

    def test_a_room_shows_its_new_people_and_the_header_only_when_it_is_on_screen(self):
        seen = self._run("""await page.go('2'); page.id('room-li-2').classList.add('active');
            const header = () => [page.run("document.querySelector('.chat-header h6').textContent"), page.run('document.body').classList.contains('had-people'), page.run('otherUser')];
            const face = (id, name) => page.run(`roomFaceChanged('${id}', { name: '${name}', kind: 'Group of 3', initials: 'X', avatar: '', peer: '', is_ai: false, shared: true })`);
            const before = header(); face('3', 'amina, dan'); const other = header(); face('2', 'brian, dan');
            const row = page.id('room-li-3'); return [before, other, header(), [row.querySelector('.room-name').textContent, row.querySelector('.room-kind').textContent, row.dataset.shared]];""")
        self.assertEqual(seen, [["Room 2", False, ""], ["Room 2", False, ""], ["brian, dan", True, ""], ["amina, dan", "Group of 3", "true"]])

    def test_a_new_picture_is_shown_also_when_nothing_else_changed(self):
        seen = self._run("""const picture = () => page.id('room-li-3').querySelector('.avatar').childNodes.map((one) => one.getAttribute?.('src') || one.src || one), seen = [];
            const face = (avatar, initials) => { page.run(`roomFaceChanged('3', { name: 'brian', kind: 'Direct', initials: '${initials}', avatar: '${avatar}', peer: 'brian', is_ai: false, shared: true })`); seen.push(picture()); };
            face('/one.png', 'B'); face('/two.png', 'B'); face('', 'B'); face('', 'BK'); return seen;""")
        self.assertEqual(seen, [["/one.png"], ["/two.png"], ["B"], ["BK"]])

    def test_on_the_older_stream_a_line_about_people_stays_in_its_room_and_out_of_the_reply(self):
        seen = self._run("""const drawn = [], reply = []; page.sandbox.drawn = drawn;
            page.sandbox.kaziAssistant = { handleMessage: (data) => reply.push(data.message.id), hideAIThinking: () => reply.push('hidden'), checkForTrigger() {} };
            page.run("createMessage = (message, roomId) => drawn.push([message.id, roomId]); connectToChat('901')"); await page.go('2');
            const hear = (message) => page.run(`activeRooms['901'].socket.onmessage({ data: ${JSON.stringify(JSON.stringify({ command: 'ai_message_saved', message }))} })`);
            hear({ id: 7, member: 'kazi', content: 'amina added dan.', about: 'people' }); const line = [[...drawn], [...reply]];
            hear({ id: 8, member: 'kazi', content: 'a reply' }); return [line, reply];""")
        self.assertEqual(seen, [[[[7, "901"]], []], [8]])

    def test_a_direct_chat_that_becomes_a_group_is_not_online_as_one_person(self):
        seen = self._run("""const dot = page.id('room-li-3').querySelector('.sidebar-dot'); dot.classList.add('online');
            const face = (kind, peer) => page.run(`roomFaceChanged('3', { name: 'brian', kind: '${kind}', initials: 'B', avatar: '', peer: '${peer}', is_ai: false, shared: true })`);
            const online = () => [dot.classList.contains('online'), dot.classList.contains('offline')];
            face('Group of 3', ''); const group = online(); page.run("userPresenceMap.set('brian', { status: 'online' })"); face('Direct', 'brian'); return [group, online()];""")
        self.assertEqual(seen, [[False, True], [True, False]])

    def test_a_room_that_is_opened_again_tells_its_parts(self):
        seen = self._run("""const told = []; page.sandbox.KaziRooms = { show: (id) => told.push(['show', String(id)]), hear: (id, type) => told.push([type, String(id)]) };
            page.run("activateRoomUI('2')"); return told;""")
        self.assertEqual(seen, [["show", "2"], ["shown", "2"]])

    def test_the_list_of_people_is_a_tab_only_where_there_have_been_others(self):
        seen = self._run("""const tab = new page.El(); tab.dataset.tab = 'people'; page.id('contextPanelTabs').querySelectorAll = () => [tab];
            page.sandbox.KaziRooms = { aside: (id) => `people of ${id}`, hear() {} }; page.id('room-li-3').dataset.shared = 'true';
            const at = () => [page.run('contextPanel.tab'), tab.hidden, page.id('contextPanelContent').childNodes], seen = [];
            page.run("contextPanel.updateRoom('3'); contextPanel.showTab('people')"); seen.push(at());
            page.run("contextPanel.updateRoom('2')"); seen.push(at().slice(0, 2)); page.run("contextPanel.updateRoom('3'); contextPanel.renderContext()"); seen.push(at());
            page.id('room-li-3').dataset.shared = 'false'; page.run("contextPanel.peopleChanged('2')"); seen.push(tab.hidden); page.run("contextPanel.peopleChanged('3')"); seen.push(tab.hidden);
            return seen;""", boot=["new ContextPanel"])
        self.assertEqual(seen, [["people", False, ["people of 3"]], ["activity", True], ["people", False, ["people of 3"]], False, True])

    def _late_save(self, method, field, flag, url):
        return self._run("""page.id('%s').value = 'text'; page.run("contextPanel.%s = true; contextPanel.%s(new (document.body.constructor)())");
            page.run("contextPanel.updateRoom('2'); contextPanel.%s = true;"); await page.answer('%s', {});
            return [page.run('contextPanel.%s'), page.asked.filter((r) => r.url.includes('/context/')).length];"""
                         % (field, flag, method, flag, url, flag), boot=["new ContextPanel"])

    def test_a_late_note_save_leaves_another_rooms_form_open(self):
        self.assertEqual(self._late_save("submitNote", "noteContent", "isAddingNote", "rooms/901/notes"), [True, 1])

    def test_a_late_contact_save_leaves_another_rooms_form_open(self):
        self.assertEqual(self._late_save("submitContact", "contactName", "isAddingContact", "api/contacts/"), [True, 1])


class InviteGuardTests(TestCase):
    """The page shows or hides the invite button by CSS; the server is what refuses."""

    def setUp(self):
        users = get_user_model().objects
        self.owner = users.create_user("invite-owner", "invite-owner@example.com", "fake-pass")
        self.guest = users.create_user("invite-guest", "invite-guest@example.com", "fake-pass")
        self.kazi, _ = users.get_or_create(username="kazi", defaults={"email": "kazi@example.com"})

    def _invite(self, *people):
        room = Chatroom.objects.create()
        room.participants.add(*(Member.objects.get_or_create(User=person)[0] for person in people))
        self.client.force_login(self.owner)
        response = self.client.post(reverse("chatbot:invite_user"), {"room_id": room.id, "email": self.guest.email})
        return response.json()["status"], room.participants.filter(User=self.guest).exists()

    def test_a_room_with_people_takes_an_invite(self):
        self.assertEqual(self._invite(self.owner), ("success", True))

    def test_an_ai_only_room_refuses_an_invite(self):
        self.assertEqual(self._invite(self.owner, self.kazi), ("error", False))

    def test_a_room_you_are_not_in_refuses_an_invite(self):
        self.assertEqual(self._invite(self.kazi), ("error", False))
