"""Every part of a chat keeps to its own room. A new file in ``static/js/rooms/`` is found and checked here by itself.

The checks are in ``room_contract.js``. They run the shipped ``room-host.js``; the bad examples they must refuse are in
``e2e/harness/fixtures/rooms`` and are also what ``e2e/harness/lint-rooms.js`` tests itself on.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from django.test import SimpleTestCase

from chatbot.test_today_page_v2 import _require_node
from tests.turn_store_node import run_node

HERE = Path(__file__).resolve().parent
JS = HERE / "static" / "js"
NOTHING = "it did nothing in this test: give it samples, and name in `fixed` the fields that choose what it does"
EXAMPLES = HERE.parents[1] / "e2e" / "harness" / "fixtures" / "rooms"


def _read(folder):
    return {path.stem: path.read_text(encoding="utf-8") for path in sorted(folder.glob("*.js"))}


class RoomModuleTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.node = _require_node()

    def _broken(self, parts):
        host = (JS / "room-host.js").read_text(encoding="utf-8")
        proc = run_node([self.node, str(HERE / "room_contract.js")], json.dumps({"host": host, "parts": parts}), 60)
        self.assertEqual(proc.returncode, 0, proc.stderr[-1500:])
        return json.loads(proc.stdout)

    def test_every_part_keeps_to_its_own_room(self):
        parts = _read(JS / "rooms")
        self.assertIn("typing-sign", parts)
        self.assertEqual(self._broken(parts), {name: [] for name in parts})

    def test_a_part_that_uses_everything_a_room_gives_keeps_to_it(self):
        self.assertEqual(self._broken({"good": _read(EXAMPLES)["good"]}), {"good": []})

    def test_ordinary_ways_to_work_are_not_refused(self):
        part = "KaziRooms.module({ name: '%s', samples: { made: { status: 'ready', text: 'hello' } }, %s mount(room) { room.on('made', async ({ status, text }) => { %s }); } });"
        draw = "room.root.append(room.el('p', '', text));"
        ways = {
            "chooses-by-a-field": ("fixed: ['status'],", "if (status === 'ready') " + draw),
            "draws-a-moment-later": ("", "await Promise.resolve(); " + draw),
            "draws-after-a-while": ("", "room.after(1, () => { " + draw + " });"),
            "shows-and-hides": ("", "await Promise.resolve(); room.root.hidden = true; room.after(1, () => { room.root.hidden = false; });"),
            "speaks-at-once": ("", "room.say(text);"),
            "speaks-later": ("", "room.after(1, () => room.say(text));"),
        }
        self.assertEqual(self._broken({name: part % (name, *way) for name, way in ways.items()}), {name: [] for name in ways})

    def test_a_field_that_chooses_and_is_not_named_is_told(self):
        part = "KaziRooms.module({ name: 'silent', samples: { made: { status: 'ready' } }, mount(room) { room.on('made', ({ status }) => { if (status === 'ready') room.root.append('x'); }); } });"
        self.assertEqual(self._broken({"silent": part}), {"silent": [NOTHING]})

    def test_each_bad_example_is_refused_for_its_own_reason(self):
        bad = {name: source for name, source in _read(EXAMPLES).items() if name != "good"}
        self.assertEqual(self._broken(bad), {
            "asks-the-page": ["it changed another room"],
            "answers-with-old-words": ["it carried words from one room to another"],
            "climbs-out": ["it drew outside its room"],
            "climbs-out-by-name": ["it drew outside its room"],
            "hidden-share": ["it changed another room"],
            "late-first-read": ["it changed another room"],
            "no-samples": [NOTHING],
            "other-address": ["it failed: Chat part other-address: Error: room.fetch takes a path inside this room, not ../2/documents/quota/"],
            "remembers-every-room": ["it carried words from one room to another", "its words are still there after access was lost"],
            "shared-variable": ["it changed another room"],
            "talks-to-the-host": ["it changed another room"],
        })

    def test_the_page_loads_the_host_then_every_part_then_the_page_script(self):
        template = (HERE / "templates" / "chatbot" / "chatbase.html").read_text(encoding="utf-8")
        loaded = re.findall(r"static 'js/(room-host|rooms/[\w-]+|main)\.js'", template)
        self.assertEqual(loaded, ["room-host", *(f"rooms/{name}" for name in _read(JS / "rooms")), "main"])
