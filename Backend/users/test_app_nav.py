"""One navigation for the chat and the app pages, and one Inbox in it (#565).

What a person sees at each width is checked in a real browser by ``e2e/harness/look.js``.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import unittest
from datetime import timedelta
from pathlib import Path

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from chatbot.models import Chatroom, Member, Reminder, RoomReadState
from notifications.models import Notification
from tests.turn_store_node import run_node
from users.models import Workspace
from workflows.models import UserWorkflow, WorkflowApprovalRecord, WorkflowExecution

STATIC = Path(__file__).resolve().parent.parent / "chatbot" / "static"
NAV = re.compile(r'<nav class="app-nav".*?</nav>', re.S)


class NavPages(TestCase):
    def setUp(self):
        self.user = self._person("nav-user")
        self.room = Chatroom.objects.create()
        self.room.participants.add(Member.objects.get_or_create(User=self.user)[0])
        self.client.force_login(self.user)

    def _person(self, name):
        user = get_user_model().objects.create_user(name, "example@example.com", "secret")  # nosec B106 - test fixture
        Workspace.objects.get_or_create(user=user, defaults={"onboarding_completed": True})
        return user

    def _approval(self, user):
        workflow = UserWorkflow.objects.create(user=user, name="Weekly", description="", definition={}, status="active")
        execution = WorkflowExecution.objects.create(
            workflow=workflow, temporal_workflow_id=f"wf-{user.pk}", trigger_type="manual", trigger_data={}, status="waiting")
        Notification.objects.create(user=user, event_type="workflow.approval", title="Approve")
        return WorkflowApprovalRecord.objects.create(
            workflow=workflow, execution=execution, requested_by=user, kind="workflow", step_id="s", service="gmail",
            action="send_email", status="pending", metadata={})

    def _alert(self, user, **fields):
        return Notification.objects.create(user=user, event_type="system.info", title="Hello", **fields)

    def _page(self, name, *args):
        response = self.client.get(reverse(name, args=args))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def _nav(self, name, *args):
        return NAV.search(self._page(name, *args))[0]

    def _current(self, name, *args):
        return re.findall(r'data-nav="(\w+)"[^>]*aria-current="page"', self._nav(name, *args))


class OneNavigationTests(NavPages):
    def _plain(self, html):
        html = re.sub(r'<input type="hidden" name="csrfmiddlewaretoken"[^>]*>| aria-current="\w+"', "", html)
        return " ".join(html.split())

    def test_the_chat_and_the_dashboard_have_the_same_markup(self):
        chat = self._plain(self._nav("chatbot:bot-home", self.room.pk))
        self.assertIn('data-nav="inbox"', chat)
        self.assertEqual(chat, self._plain(self._nav("users:dashboard")))

    def test_the_old_side_menu_is_gone(self):
        page = self._page("users:dashboard")
        for name in ("app-sidebar", "appBurger", "appBackdrop", "topbarUnreadBadge"):
            self.assertNotIn(name, page)
        self.assertNotIn(".app-sidebar", (STATIC / "css" / "kazi-theme.css").read_text(encoding="utf-8"))

    def test_the_item_of_the_page_is_marked(self):
        for name, args, key in (
            ("users:dashboard", [], "dashboard"), ("chatbot:bot-home", [self.room.pk], "chats"),
            ("workflows:workflows_list", [], "workflows"), ("workflows:operations_inbox", [], "inbox"),
            ("notifications:notification-center", [], "inbox"), ("users:settings", [], "settings"),
        ):
            with self.subTest(name):
                self.assertEqual(self._current(name, *args), [key])

    def test_more_is_marked_for_a_page_that_is_in_it(self):
        more = r'<button class="nav-item nav-more"[^>]*aria-current="true"'
        self.assertRegex(self._nav("users:reminders"), more)
        self.assertNotRegex(self._nav("users:dashboard"), more)

    def test_the_sheet_holds_what_the_bar_leaves_out(self):
        nav = self._nav("users:dashboard")
        behind = re.findall(r'class="nav-item is-more" data-nav="\w+" title="(\w+)"\s+href="([^"]+)"', nav)
        sheet = nav[nav.index("<dialog"):]
        self.assertGreaterEqual(len(behind), 3)
        for label, url in behind:
            self.assertRegex(sheet, rf'<a class="menu-item" href="{re.escape(url)}"[^>]*>\s*<svg.*?</svg>{label}')
        self.assertIn("data-theme-toggle", sheet)
        self.assertIn(f'action="{reverse("users:logout")}"', sheet)

    def test_the_wallet_follows_the_payments_switch_in_both_places(self):
        for on, times in ((True, 2), (False, 0)):
            with self.subTest(on), override_settings(PAYMENTS_ENABLED=on):
                self.assertEqual(self._nav("users:dashboard").count(f'href="{reverse("payments:wallet_dashboard")}"'), times)

    def test_the_icon_row_under_the_chats_is_as_it_was(self):
        page = self._page("chatbot:bot-home", self.room.pk)
        row = re.search(r'<div class="listbottom">.*?</div>', page, re.S)[0]
        self.assertEqual(re.findall(r'title="([^"]+)"', row), ["My calendar", "Quick settings", "Guided tour", "Usage quotas", "Theme", "Log out"])

    def test_the_chat_list_stands_on_the_conversations_wall(self):
        css = (STATIC / "css" / "chat.css").read_text(encoding="utf-8")
        for box in ("people-list", "chat-container"):
            with self.subTest(box):
                self.assertRegex(css, rf"\n#chatApp \.{box} \{{[^}}]*background: var\(--brick\)")

    def test_the_file_picker_is_hidden_without_bootstrap(self):
        self.assertRegex(self._page("chatbot:bot-home", self.room.pk), r'<input type="file" id="fileInput" hidden ')

    def test_the_theme_button_has_one_id_on_the_chat(self):
        self.assertEqual(self._page("chatbot:bot-home", self.room.pk).count('id="darkModeToggle"'), 1)


class InboxTests(NavPages):
    def _badge(self, key, nav):
        return re.search(rf'<span class="count-badge( is-hidden)?" data-count="{key}">([^<]*)</span>', nav).groups()

    def test_an_approval_and_its_alert_count_once(self):
        self._approval(self.user)
        self._alert(self.user)
        self.assertEqual(self._badge("inbox", self._nav("users:dashboard")), (None, "2"))
        for counts in (self.client.get(reverse("notifications:notification-counts")).json(),
                       self.client.get(reverse("botApi:dashboard_overview")).json()["stats"]):
            self.assertEqual((counts["inbox"], counts["inbox_approvals"]), (2, 1))

    def test_what_is_read_dismissed_decided_or_someone_elses_is_not_counted(self):
        other = self._person("nav-other")
        self._approval(other)
        self._alert(other)
        self._alert(self.user, is_read=True)
        self._alert(self.user, is_dismissed=True)
        approval = self._approval(self.user)
        approval.status = "approved"
        approval.save()
        self.assertEqual(self._badge("inbox", self._nav("users:dashboard")), (" is-hidden", "0"))

    def test_the_item_opens_the_half_that_waits(self):
        link = r'data-nav="inbox" title="Inbox"\s+href="([^"]+)"'
        self._alert(self.user)
        self.assertEqual(re.findall(link, self._nav("users:dashboard")), [reverse("notifications:notification-center")])
        self._approval(self.user)
        self.assertEqual(re.findall(link, self._nav("users:dashboard")), [reverse("workflows:operations_inbox")])

    def test_each_half_leads_to_the_other_and_says_how_much_waits_there(self):
        self._approval(self.user)
        for _ in range(3):
            self._alert(self.user)
        halves = ["workflows:operations_inbox", "notifications:notification-center"]
        for here in halves:
            tabs = re.search(r'<nav class="tabs inbox-tabs".*?</nav>', self._page(here), re.S)[0]
            links = re.findall(r'<a class="tab" href="([^"]+)"( aria-current="page")?>(.*?)</a>', tabs, re.S)
            self.assertEqual([url for url, _, _ in links], [reverse(name) for name in halves])
            self.assertEqual([url for url, current, _ in links if current], [reverse(here)])
            self.assertEqual([re.search(r"\d+", text)[0] for _, _, text in links], ["1", "3"])

    def test_the_other_counts_are_in_the_navigation_too(self):
        nav = self._nav("users:dashboard")
        self.assertEqual(self._badge("chats", nav), (None, "1"))  # a new account's first room greets it
        self.assertEqual(self._badge("reminders", nav), (" is-hidden", "0"))
        for room in Chatroom.objects.filter(participants__User=self.user):
            RoomReadState.objects.update_or_create(user=self.user, room=room, defaults={"last_read_at": timezone.now()})
        Reminder.objects.create(user=self.user, content="Call", scheduled_time=timezone.now() + timedelta(hours=1), status="pending")
        nav = self._nav("users:dashboard")
        self.assertEqual(self._badge("chats", nav), (" is-hidden", "0"))
        self.assertEqual(self._badge("reminders", nav), (None, "1"))


SCRIPT_RUNNER = r"""
const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const on = {};
const listen = (type, fn) => { (on[type] = on[type] || []).push(fn); };
class El {
    constructor(id, kids = []) { Object.assign(this, { id, children: kids, inert: false, tabIndex: -1, attrs: {}, names: new Set(), on: {}, dataset: {}, isConnected: true });
        kids.forEach((kid) => { kid.parentElement = this; });
        this.classList = { add: (n) => this.names.add(n), remove: (n) => this.names.delete(n), contains: (n) => this.names.has(n), toggle: (n, want) => (want ? this.names.add(n) : this.names.delete(n)) }; }
    get all() { return this.children.flatMap((kid) => [kid, ...kid.all]); }
    contains(el) { return el === this || this.all.includes(el); }
    querySelectorAll(s) { return this.all.filter((el) => (s === 'dialog[open]' ? el.open : el.tabIndex === 0)); }
    dispatchEvent() {} remove() {}
    showModal() { this.open = true; }
    close() { this.open = false; }
    getClientRects() { return [1]; }
    setAttribute(k, v) { this.attrs[k] = String(v); }
    getAttribute(k) { return this.attrs[k] || null; }
    removeAttribute(k) { delete this.attrs[k]; }
    addEventListener(type, fn) { this.on[type] = fn; }
    focus() { document.activeElement = this; }
}
const stop = (id) => Object.assign(new El(id), { tabIndex: 0 });
const badges = Object.entries(input.badges || {}).map(([key, text]) => Object.assign(new El(key), { dataset: { count: key }, textContent: text }));
const parts = { bar: new El('bar', [stop('home'), stop('more')]), list: new El('list', [stop('search'), stop('room')]), chat: new El('chat', [stop('button')]), notifList: new El('notifList') };
const inboxLink = Object.assign(new El('inboxLink'), { href: '/alerts', dataset: { approvals: '/approvals', alerts: '/alerts' } });
const body = new El('body', [parts.bar, new El('app', [parts.list, parts.chat])]);
global.document = { body, activeElement: body, addEventListener: listen, querySelector: (s) => (s === '[data-nav="inbox"]' ? inboxLink : null), querySelectorAll: (s) => (s === '[data-count]' ? badges : []),
    getElementById: (id) => (id === 'startTour' ? Object.assign(new El(id), { addEventListener: (type, fn) => { on.tour = [fn]; } }) : id === 'notifList' ? parts.notifList : null) };
const asked = [];
global.fetch = (url) => { asked.push(url); return Promise.resolve({ ok: true, json: async () => input.answer }); };
global.setInterval = () => 0;
global.CustomEvent = class {};
global.getComputedStyle = () => ({ visibility: 'visible' });
global.localStorage = { getItem: () => 'true', setItem() {} };
const drives = [];
const media = { matches: input.phone, addEventListener: (type, fn) => listen('media', fn) };
global.window = { matchMedia: () => media, addEventListener: listen,
    driver: { js: { driver: (options) => ({ drive: (at) => drives.push(Object.assign(options, { at })), isActive: () => true, getActiveIndex: () => 4, destroy: () => options.onDestroyed() }) } } };
new Function(input.script)();
const send = (type, event) => (on[type] || []).forEach((fn) => fn(event));
const settle = () => new Promise((done) => { setImmediate(done); }); // runs once every promise that is ready has
Promise.resolve(new Function('parts', 'send', 'badges', 'drives', 'asked', 'settle', 'inboxLink', 'media', input.scenario)(parts, send, badges, drives, asked, settle, inboxLink, media))
    .then((seen) => process.stdout.write(JSON.stringify(seen)));
"""


class NavScriptTests(SimpleTestCase):
    def _run(self, name, scenario, **given):
        node = shutil.which("node")
        if node is None:
            if os.environ.get("CI"):
                self.fail("node is required in CI")
            raise unittest.SkipTest("node is not installed")
        script = "\n".join((STATIC / "js" / one).read_text(encoding="utf-8") for one in name.split())
        proc = run_node([node, "-e", SCRIPT_RUNNER], json.dumps({"script": script, "scenario": scenario, **given}), 60)
        self.assertEqual(proc.returncode, 0, proc.stderr[-1500:])
        return json.loads(proc.stdout)

    def test_a_count_shows_goes_and_stops_at_99(self):
        seen = self._run("nav.js", """const at = () => badges.map((b) => [b.textContent, b.names.has('is-hidden')]);
            window.KaziNav.show({ inbox: 120, chats: 0 }); return at();""", badges={"inbox": "1", "chats": "4", "reminders": "2"})
        self.assertEqual(seen, [["99+", False], ["0", True], ["2", False]])

    ANSWER = {"unread_rooms": 1, "pending_reminders": 2, "inbox": 3, "inbox_alerts": 0}

    def test_reading_or_dismissing_an_alert_counts_again(self):
        for action in ("read", "dismiss"):
            with self.subTest(action):
                steps = """const item = Object.assign(parts.chat, { querySelector: () => null });
                    const button = { dataset: { action: '%s', id: 7 }, closest: () => item, remove() {} }; parts.notifList.querySelector = () => item;
                    parts.notifList.on.click({ target: { closest: () => button } });
                    return settle().then(() => [asked, badges.map((b) => [b.textContent, b.names.has('is-hidden')])]);""" % action
                seen = self._run("nav.js page-notifications.js", steps, badges={"inbox": "9", "alerts": "6"}, answer=self.ANSWER)
                self.assertEqual(seen, [[f"/notifications/api/7/{action}/", "/notifications/api/counts/"], [["3", False], ["0", True]]])

    def test_a_late_answer_does_not_replace_a_newer_one(self):
        seen = self._run("nav.js", """const answers = []; global.fetch = () => new Promise((done) => { answers.push((inbox) => done({ ok: true, json: async () => ({ inbox }) })); });
            window.KaziNav.refresh(); window.KaziNav.refresh(); answers[1](0);
            return settle().then(() => { answers[0](1); return settle(); }).then(() => badges.map((b) => b.textContent));""", badges={"inbox": "2"})
        self.assertEqual(seen, ["0"])

    def test_the_link_follows_what_waits_and_stays_when_the_answer_does_not_say(self):
        seen = self._run("nav.js", """return [{ approvals: 1 }, { inbox: 5 }, { approvals: 0 }, { inbox: undefined }].map((counts) => {
            window.KaziNav.show(counts); return [inboxLink.href, badges[0].textContent]; });""", badges={"inbox": "2"})
        self.assertEqual(seen, [["/approvals", "2"], ["/approvals", "5"], ["/alerts", "5"], ["/alerts", "5"]])

    def test_the_dashboard_keeps_the_counts_up_to_date(self):
        stats = {"unread_rooms": 1, "pending_reminders": 2, "inbox": 3}
        seen = self._run("nav.js dashboard.js", "return settle().then(() => badges.map((b) => b.textContent));",
                         badges={"chats": "0", "reminders": "0", "inbox": "0"}, answer={"stats": stats})
        self.assertEqual(seen, ["1", "2", "3"])

    DRAWER = """const drawer = window.KaziOverlay.drawer(parts.list, { button: parts.chat.children[0], beside: parts.bar, over: 'phone' });
        const tab = (shiftKey = false) => { send('keydown', { key: 'Tab', shiftKey, preventDefault() {} }); return document.activeElement.id; };
        const inert = () => Object.values(parts).filter((part) => part.inert).map((part) => part.id);
    """

    def test_the_bar_stays_in_reach_next_to_the_open_list(self):
        seen = self._run("overlay.js", self.DRAWER + """drawer.open(); const first = document.activeElement.id;
            const away = inert(); const modal = parts.list.attrs['aria-modal'] || null; const on = [tab(), tab(), tab(), tab()]; const back = tab(true);
            drawer.close(); return { first, away, modal, on, back, home: document.activeElement.id, left: inert() };""", phone=True)
        self.assertEqual(seen, {
            "first": "search", "away": ["chat"], "modal": None, "on": ["room", "home", "more", "search"], "back": "more",
            "home": "button", "left": [],
        })

    def test_more_opens_over_the_list_and_goes_when_the_list_does(self):
        seen = self._run("overlay.js", self.DRAWER + """const sheet = Object.assign(parts.bar.children[1], { open: false });
            drawer.open(); window.KaziOverlay.open(sheet); const both = [drawer.isOpen, sheet.open]; drawer.close(); return [both, sheet.open];""", phone=True)
        self.assertEqual(seen, [[True, True], False])

    def test_the_tour_opens_the_list_and_leaves_the_page_and_the_focus_alone(self):
        seen = self._run("overlay.js", self.DRAWER + """drawer.open({ plain: true });
            return [parts.list.names.has('open'), inert(), document.activeElement.id];""", phone=True)
        self.assertEqual(seen, [True, [], "body"])

    TOUR = """const log = []; window.kaziChatList = { open: (how) => log.push(how && how.plain ? 'open' : 'modal'), close: () => log.push('shut') };
        send('DOMContentLoaded'); send('tour', { preventDefault() {} }); const [tour] = drives;
        const inList = (s) => /people-list|rooms-head|btn-calendar|nav/.test(s);
        const states = tour.steps.map(({ element }) => { log.length = 0; tour.onHighlightStarted(element && { closest: () => (inList(element) ? {} : null) }); return log.join(' '); });
        log.length = 0; tour.onDestroyed(); return { targets: tour.steps.map((step) => step.element || null), states, end: log.join(' ') };"""

    def test_on_a_phone_the_tour_opens_the_list_for_what_is_in_it_and_shuts_it_for_the_rest(self):
        seen = self._run("onboarding.js", self.TOUR, phone=True)
        self.assertEqual(seen["targets"][3:6], ['[data-nav="dashboard"]', ".nav-more", ".nav-more"])
        self.assertEqual(seen["states"], ["shut"] + ["shut open"] * 5 + ["shut", "shut open", "shut", "shut"])
        self.assertEqual(seen["end"], "shut")

    def test_a_phone_that_is_turned_gets_the_same_step_in_the_other_navigation(self):
        seen = self._run("onboarding.js", """send('DOMContentLoaded'); send('tour', { preventDefault() {} }); media.matches = false; send('media');
            return new Promise((done) => { setTimeout(done); }).then(() => drives.map((tour) => [tour.at, tour.steps[4].element]));""", phone=True)
        self.assertEqual(seen, [[0, ".nav-more"], [4, '[data-nav="reminders"]']])

    def test_on_a_wide_screen_the_tour_points_at_the_items_and_moves_nothing(self):
        seen = self._run("onboarding.js", self.TOUR, phone=False)
        self.assertEqual(seen["targets"][3:6], ['[data-nav="dashboard"]', '[data-nav="reminders"]', '[data-nav="settings"]'])
        self.assertEqual(set(seen["states"]), {""})
