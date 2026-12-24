"""The tab refused for access stops reconnecting and says why (217a-3-0 r2)."""
import json
from pathlib import Path

from django.test import SimpleTestCase
from django.urls import reverse

from chatbot.test_today_page_v2 import _require_node
from tests.turn_store_node import run_node

ROOT = Path(__file__).resolve().parent
CHATBASE = ROOT / "templates" / "chatbot" / "chatbase.html"
MAIN = ROOT / "static" / "js" / "main.js"
RECONNECTING = ROOT / "static" / "js" / "reconnecting-websocket.js"
ACCESS_CLOSE = ROOT / "static" / "js" / "access-close.js"
NOTIFICATIONS = ROOT / "static" / "js" / "notifications.js"


class ClientAccessCloseTests(SimpleTestCase):
    def _source(self, path):
        self.assertTrue(path.exists(), f"{path.name} is missing")
        return path.read_text(encoding="utf-8")

    def test_the_live_page_loads_the_handler_and_our_wrapper(self):
        source = self._source(CHATBASE)
        self.assertIn("js/access-close.js", source)
        self.assertIn("js/reconnecting-websocket.js", source)
        self.assertIn("js/main.js", source)
        self.assertNotIn("reconnecting-websocket.min.js", source)

    def test_the_main_client_stops_reconnecting_on_4003(self):
        source = self._source(MAIN)
        self.assertIn("window.KaziAccessClose.handleClose(e.code", source)
        self.assertIn(
            "if (window.KaziAccessClose && window.KaziAccessClose.handleClose(e.code",
            source,
        )

    def test_the_shared_handler_stops_only_on_4003(self):
        source = self._source(ACCESS_CLOSE)
        self.assertIn("const CLOSE_CODE = 4003;", source)
        self.assertIn("You no longer have access to this room.", source)
        self.assertIn("if (code !== CLOSE_CODE) return false;", source)

    def test_a_1006_close_still_reconnects(self):
        source = self._source(ACCESS_CLOSE)
        self.assertIn("if (code !== CLOSE_CODE) return false;", source)
        self.assertNotIn("if (code === 1006) return true;", source)

    def test_the_reconnecting_wrapper_passes_the_code_and_honours_a_forced_close(self):
        source = self._source(RECONNECTING)
        self.assertIn("if (forcedClose) return;", source)
        self.assertIn("closed.code = event.code;", source)
        self.assertIn("closeEvent.code = event.code;", source)


# The page around the two scripts: just enough DOM, one fake WebSocket, and timers run by hand.
PAGE = r"""
const fs = require('fs'), vm = require('vm');
const [mode, code, file, room] = process.argv.slice(1);
const element = () => ({
    childNodes: [], attrs: {}, dataset: {}, textContent: '', classList: { add() {}, remove() {} },
    setAttribute(k, v) { this.attrs[k] = v; }, addEventListener() {}, querySelectorAll: () => [],
    append(...nodes) { this.childNodes.push(...nodes); }, appendChild(n) { this.childNodes.push(n); },
    querySelector() { return this.childNodes.find((n) => n.attrs && n.attrs['data-access-lost'] === '1') || null; },
    scrollIntoView() { out.scrolled += 1; },
});
const out = { sockets: 0, closed: 0, fetches: 0, scrolled: 0 };
const document = { createElement: element, getElementById: element };
if (mode === 'line') {
    globalThis.hideRoomLoader = (id) => { out.uncovered = id; };
    globalThis.chatScroll = { isFollowing: () => room !== '6' };
    const { handleClose } = require(file);
    const container = Object.assign(element(), { id: `messages-room-${room}` });
    const socket = { close() { out.closed += 1; } };
    out.final = code.split(',').map((one) => handleClose(Number(one), { socket, container, document }));
    out.lines = container.childNodes.map((line) => ({
        text: line.textContent + line.childNodes.map((n) => (typeof n === 'string' ? n : n.textContent)).join(''),
        links: line.childNodes.filter((n) => n.href).map((n) => [n.textContent, n.href]),
    }));
} else {
    const timers = [], polls = [], clicks = [];
    const button = () => Object.assign(element(), { addEventListener: (name, fn) => name === 'click' && clicks.push(fn) });
    document.getElementById = button;
    let last;
    class WebSocket { constructor() { out.sockets += 1; last = this; } }
    WebSocket.OPEN = 1;
    const window = { location: { protocol: 'https:', host: 'kazi.test' } };
    vm.runInNewContext(fs.readFileSync(file, 'utf8'), {
        window, document, WebSocket, clearTimeout() {}, setTimeout: (fn) => timers.push(fn), setInterval: (fn) => polls.push(fn),
        fetch: () => { out.fetches += 1; return new Promise(() => {}); },
    });
    out.fetches = 0;
    last.onclose({ code: Number(code) });
    timers.concat(polls).forEach((fn) => fn());
    const background = out.fetches;
    clicks.forEach((fn) => fn());
    window.notificationCenter.markAllRead();
    out.clicked = out.fetches - background;
    const before = timers.length;
    ['1', '2'].forEach((id) => window.notificationCenter.markRoomRead(id));
    window.notificationCenter.refresh();
    timers.slice(before).forEach((fn) => fn());
    out.rooms = out.fetches - background - out.clicked;
    out.fetches = background;
}
console.log(JSON.stringify(out));
"""


class SignedOutClientTests(SimpleTestCase):
    """#365: 4001 is final, the page says so once, and the bell goes quiet."""

    def _page(self, mode, code, file, room="5"):
        proc = run_node([_require_node(), "-e", PAGE, mode, str(code), str(file), room], "", 30)
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        return json.loads(proc.stdout)

    def test_4001_stops_the_chat_and_says_so_once_with_a_link_back_to_the_room(self):
        page = self._page("line", "4001,4001", ACCESS_CLOSE)
        self.assertEqual((page["final"], page["closed"]), ([True, True], 2))
        room = reverse("chatbot:bot-home", args=[5])
        self.assertEqual(page["lines"], [
            {"text": "You are signed out. Sign in to keep chatting.", "links": [["Sign in", room]]},
        ])
        self.assertRedirects(
            self.client.get(room), f"{reverse('users:login')}?next={room}", fetch_redirect_response=False,
        )

    def test_a_final_close_takes_the_loading_cover_off_the_room(self):
        for code in (4001, 4003):
            self.assertEqual(self._page("line", code, ACCESS_CLOSE)["uncovered"], "5")
        self.assertNotIn("uncovered", self._page("line", 1011, ACCESS_CLOSE))

    def test_the_line_scrolls_into_view_only_for_a_reader_at_the_end(self):
        self.assertEqual(self._page("line", 4001, ACCESS_CLOSE)["scrolled"], 1)
        self.assertEqual(self._page("line", 4001, ACCESS_CLOSE, room="6")["scrolled"], 0)

    def test_4003_keeps_its_own_line(self):
        self.assertEqual(
            self._page("line", 4003, ACCESS_CLOSE)["lines"],
            [{"text": "You no longer have access to this room.", "links": []}],
        )

    def test_signing_out_later_replaces_the_line_about_access(self):
        self.assertEqual([line["text"] for line in self._page("line", "4003,4001,4001", ACCESS_CLOSE)["lines"]], [
            "You are signed out. Sign in to keep chatting.",
        ])

    def test_a_signed_out_bell_does_nothing_for_whoever_signed_in_next(self):
        self.assertEqual(self._page("bell", 4001, NOTIFICATIONS)["clicked"], 0)
        self.assertEqual(self._page("bell", 1011, NOTIFICATIONS)["clicked"], 2)  # the list, and "mark all read"
        self.assertEqual(self._page("bell", 4001, NOTIFICATIONS)["rooms"], 0)
        # Room 1 is left for room 2, both timers run by hand, and the counts are asked for.
        self.assertEqual(self._page("bell", 1011, NOTIFICATIONS)["rooms"], 4)

    def test_a_check_that_failed_keeps_the_chat_reconnecting(self):
        page = self._page("line", "1011,1011", ACCESS_CLOSE)
        self.assertEqual((page["final"], page["closed"], page["lines"]), ([False, False], 0, []))

    def test_the_bell_stops_on_4001_and_reconnects_on_anything_else(self):
        stopped = self._page("bell", 4001, NOTIFICATIONS)
        self.assertEqual((stopped["sockets"], stopped["fetches"]), (1, 0))
        dropped = self._page("bell", 1011, NOTIFICATIONS)
        self.assertEqual((dropped["sockets"], dropped["fetches"]), (2, 1))
