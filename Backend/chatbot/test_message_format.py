"""Each kind of content in a message gets its own look (#487). Runs the shipped script on a small DOM."""
from __future__ import annotations

import json
from pathlib import Path

from django.test import SimpleTestCase

from chatbot.test_today_page_v2 import _require_node
from tests.turn_store_node import run_node

JS = Path(__file__).resolve().parent / "static" / "js"

RUNNER = r"""
const vm = require('vm');
const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
class Node {
    constructor(type, tag) { this.nodeType = type; this.tagName = tag; this.childNodes = []; this.attrs = {}; this.dataset = {}; this.className = ''; this.data = '';
        this.classList = { add: (c) => { this.className = (this.className + ' ' + c).trim(); } }; }
    get firstChild() { return this.childNodes[0] || null; }
    get nextSibling() { const all = this.parentNode.childNodes; return all[all.indexOf(this) + 1] || null; }
    get textContent() { return this.nodeType === 3 ? this.data : this.childNodes.map((n) => n.textContent).join(''); }
    set textContent(v) { if (this.nodeType === 3) { this.data = v; } else { this.childNodes = []; this.appendChild(text(v)); } }
    setAttribute(k, v) { this.attrs[k] = v; }
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
    removeChild(n) { this.childNodes.splice(this.childNodes.indexOf(n), 1); n.parentNode = null; return n; }
    insertBefore(n, ref) { if (n.parentNode) n.parentNode.removeChild(n); const at = ref ? this.childNodes.indexOf(ref) : this.childNodes.length;
        this.childNodes.splice(at, 0, n); n.parentNode = this; return n; }
    appendChild(n) { return this.insertBefore(n, null); }
    replaceChild(n, old) { this.insertBefore(n, old); return this.removeChild(old); }
    getElementsByTagName(tag) { return this.childNodes.flatMap((n) => (n.tagName === tag.toUpperCase() ? [n] : []).concat(n.getElementsByTagName(tag))); }
}
function text(v) { const n = new Node(3); n.data = v; return n; }
function build(spec) {
    if (typeof spec === 'string') return text(spec);
    const [tag, attrs, ...kids] = spec; const n = new Node(1, tag.toUpperCase());
    for (const [k, v] of Object.entries(attrs)) { if (k === 'class') n.className = v; else n.attrs[k] = v; }
    kids.forEach((k) => n.appendChild(build(k))); return n;
}
function show(n) {
    if (n.nodeType === 3) return n.data;
    const extra = { ...(n.className ? { class: n.className } : {}), ...n.attrs, ...n.dataset };
    return [n.tagName.toLowerCase(), extra, ...n.childNodes.map(show)];
}
const document = { createElement: (t) => new Node(1, t.toUpperCase()), createElementNS: (_ns, t) => new Node(1, t.toUpperCase()) };
const sandbox = { document, URL, console: { warn() {} } }; sandbox.window = sandbox;
vm.createContext(sandbox); vm.runInContext(input.script, sandbox);
if (input.render) {
    sandbox.marked = { use() {}, parse: () => '<p>kept</p>' };
    sandbox.DOMPurify = { addHook() {}, sanitize: (html) => html };
    if (input.breaks) sandbox.KaziFormat = { dress() { throw new Error('broken'); } };
    vm.runInContext(input.render, sandbox);
    const box = {}; sandbox.KaziRender.renderInto(box, 'kept'); process.stdout.write(JSON.stringify(box));
} else {
    const root = new Node(1, 'DIV'); input.blocks.forEach((b) => root.appendChild(build(b)));
    sandbox.KaziFormat.dress(root, (href) => href.startsWith('/uploads/')); process.stdout.write(JSON.stringify(root.childNodes.map(show)));
}
"""


class MessageFormatTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.node = _require_node()

    def _node(self, **payload):
        payload["script"] = (JS / "message-format.js").read_text(encoding="utf-8")
        proc = run_node([self.node, "-e", RUNNER], json.dumps(payload), 60)
        self.assertEqual(proc.returncode, 0, proc.stderr[-1500:])
        return json.loads(proc.stdout)

    def _dress(self, *blocks):
        return self._node(blocks=list(blocks))

    def _callouts(self, *blocks):
        """(kind, title, text of the body) of each block that became a callout, None for one that did not."""
        def words(node):
            return node if isinstance(node, str) else "".join(words(kid) for kid in node[2:])
        found = []
        for block in self._dress(*blocks):
            if "callout" not in block[1].get("class", ""):
                found.append(None)
                continue
            title, *rest = block[3][2:]
            found.append((block[1]["class"].split("callout-")[1], words(title), "".join(words(one) for one in rest)))
        return found

    def test_each_kind_of_code_block_is_told_apart(self):
        blocks = [["pre", {}, ["code", {"class": f"language-{name}"}, "x"]]
                  for name in ("python", "bash", "output", "diff", "nim", "constructor")]
        shown = [(b[1].get("kind"), b[1].get("label"), b[2][1]["class"]) for b in self._dress(*blocks)]
        self.assertEqual(shown, [
            ("code", "Python", "language-python"), ("shell", "Terminal", "language-bash"),
            ("output", "Output", "language-plaintext"), ("diff", "Changes", "language-diff"),
            ("code", "nim", "language-nim"), ("code", "constructor", "language-constructor"),
        ])

    def test_a_quoted_tool_input_and_code_with_no_language_are_left_alone(self):
        blocks = [["pre", {}, ["code", {}, "x"]], ["pre", {}, ["code", {"class": "language-text"}, "rm notes.txt"]]]
        self.assertEqual(self._dress(*blocks), blocks)

    def test_a_github_marker_makes_a_callout_and_a_plain_quote_stays_a_quote(self):
        self.assertEqual(self._callouts(
            ["blockquote", {}, ["p", {}, "[!WARNING]", ["br", {}], "Old file is replaced."]],
            ["blockquote", {}, "\n", ["p", {}, "[!TIP]"], ["p", {}, "Use json."]],
            ["blockquote", {}, ["p", {}, "She said [!NOTE] once."]],
        ), [("warn", "Warning", "Old file is replaced."), ("tip", "Tip", "\nUse json."), None])

    def test_a_bold_label_makes_a_callout_only_when_it_labels_its_own_text(self):
        self.assertEqual(self._callouts(
            ["p", {}, ["strong", {}, "Note:"], " cash only"],
            ["p", {}, "\u26a0\ufe0f ", ["strong", {}, "Error"], ": no such file"],
            ["p", {}, ["strong", {}, "Note"], " the date"],
            ["p", {}, ["strong", {}, "Warning:"]],
            ["p", {}, ["strong", {}, "Total:"], " 40"],
            ["p", {}, "Read this. ", ["strong", {}, "Note:"], " later"],
        ), [("note", "Note", "cash only"), ("danger", "Error", "no such file"), None, None, None, None])

    def test_only_columns_of_numbers_line_up_on_the_right(self):
        def row(tag, *cells):
            return ["tr", {}, *[[tag, {}, cell] for cell in cells]]
        table = ["table", {}, ["thead", {}, row("th", "Item", "KES", "Share", "Date", "Note")],
                 ["tbody", {}, row("td", "Search", "1,240.50", "12%", "2026-11-02", ""),
                  row("td", "4", "-310", "3 %", "2026-11-03", "")]]
        shown = self._dress(table)[0]
        numeric = [[cell[1].get("class") == "num" for cell in tr[2:]] for part in shown[2:] for tr in part[2:]]
        self.assertEqual(numeric, [[False, True, True, False, False]] * 3)

    def test_a_checklist_shows_boxes_that_are_named_for_a_screen_reader(self):
        shown = self._dress(["ul", {}, ["li", {}, "\u2611 rent"], ["li", {}, ["p", {}, "\u2610 power"]], ["li", {}, "plain"]])[0]
        done, todo, plain = shown[2:]
        self.assertEqual((done[1]["class"], done[2][1]["aria-label"], done[3]), ("task is-done", "Done", "rent"))
        self.assertEqual((todo[1]["class"], todo[2][2][1]["aria-label"], todo[2][3]), ("task", "To do", "power"))
        self.assertEqual(plain, ["li", {}, "plain"])

    def test_a_file_is_a_chip_and_a_lone_link_names_the_site_it_really_goes_to(self):
        def link(href, words):
            return ["p", {}, ["a", {"href": href}, words]]
        shown = self._dress(
            link("/uploads/documents/a.pdf", "a.pdf"),
            link("https://www.example.com@evil.test/x", "example.com"),
            link("https://docs.example.com/x", "docs.example.com/x"),
            ["p", {}, "See ", ["a", {"href": "https://docs.example.com"}, "the guide"], "."],
        )
        self.assertEqual(shown[0][2][1].get("class"), "file-chip")
        self.assertEqual([block[2][1].get("host") for block in shown[1:3]], ["evil.test", None])
        self.assertIsNone(shown[3][3][1].get("host"))

    def test_only_a_message_that_is_nothing_but_a_few_emoji_is_shown_large(self):
        for words, large in (("\U0001f389\U0001f44d\U0001f3fd", True), ("\u2764\ufe0f", True), ("\U0001f389" * 4, False),
                             ("ok \U0001f44d", False), ("42", False)):
            with self.subTest(words=words):
                self.assertEqual(self._dress(["p", {}, words])[0][1].get("class") == "only-emoji", large)

    def test_a_failure_while_formatting_still_shows_the_message(self):
        render = (JS / "kazi-render.js").read_text(encoding="utf-8")
        self.assertEqual(self._node(render=render, breaks=True), {"innerHTML": "<p>kept</p>"})
