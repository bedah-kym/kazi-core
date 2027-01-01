"""A picture from another site in a reply is not loaded, so its address cannot carry anything out (#632)."""
from __future__ import annotations

import json
from pathlib import Path

from django.test import SimpleTestCase

from chatbot.test_today_page_v2 import _require_node
from tests.turn_store_node import run_node

SCRIPT = Path(__file__).resolve().parent / "static" / "js" / "kazi-render.js"
RUNNER = r"""
const vm = require('vm');
const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
let hook = null;
const sandbox = { URL, console, location: new URL('https://kazi.test/chat/'), KAZI_MEDIA_URL: 'https://files.test/media/',
    document: { createTextNode: (data) => ({ data }), baseURI: 'https://kazi.test/chat/' },
    marked: { use() {}, parse: () => '' },
    DOMPurify: { addHook(_name, run) { hook = run; }, sanitize: () => '' } };
sandbox.window = sandbox;
vm.createContext(sandbox); vm.runInContext(input.script, sandbox);
sandbox.KaziRender.renderInto({}, 'a reply');
process.stdout.write(JSON.stringify(input.pictures.map((src) => {
    const attrs = { src }; let instead = null;
    const node = { nodeType: 1, tagName: 'IMG', getAttribute: (k) => (k in attrs ? attrs[k] : null), hasAttribute: (k) => k in attrs,
        setAttribute(k, v) { attrs[k] = v; }, removeAttribute(k) { delete attrs[k]; },
        parentNode: { replaceChild(other) { instead = other.data; } } };
    hook(node); return instead;
})));
"""


class ReplyPictureTests(SimpleTestCase):
    def _instead(self, *pictures):
        """The text that the page puts in place of each picture, None for one that it loads."""
        payload = {"script": SCRIPT.read_text(encoding="utf-8"), "pictures": pictures}
        proc = run_node([_require_node(), "-e", RUNNER], json.dumps(payload), 60)
        self.assertEqual(proc.returncode, 0, proc.stderr[-1500:])
        return json.loads(proc.stdout)

    def test_a_picture_from_another_site_is_not_loaded(self):
        self.assertEqual(
            self._instead("https://evil.test/p.png?to=ann@example.com", "//evil.test/ann@example.com.png",
                          "https://ui-avatars.com/api/?name=ann@example.com", "https://kazi.test@evil.test/p.png"),
            ["[image from evil.test not loaded]", "[image from evil.test not loaded]",
             "[image from ui-avatars.com not loaded]", "[image from evil.test not loaded]"])

    def test_a_picture_of_our_own_is(self):
        self.assertEqual(self._instead("/uploads/a.png", "https://files.test/media/a.png", "data:image/png;base64,AA=="), [None] * 3)
