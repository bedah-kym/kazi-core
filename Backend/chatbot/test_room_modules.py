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

    def test_each_bad_example_is_refused_for_its_own_reason(self):
        bad = {name: source for name, source in _read(EXAMPLES).items() if name != "good"}
        self.assertEqual(self._broken(bad), {
            "asks-the-page": ["it changed another room"],
            "answers-with-old-words": ["it carried words from one room to another"],
            "climbs-out": ["it drew outside its room"],
            "climbs-out-by-name": ["it drew outside its room"],
            "hidden-share": ["it changed another room"],
            "no-samples": ["it did nothing in this test: give it samples"],
            "other-address": ["it failed: Chat part other-address: Error: room.fetch takes a path inside this room, not ../2/documents/quota/"],
            "remembers-every-room": ["it carried words from one room to another", "its words are still there after access was lost"],
            "shared-variable": ["it changed another room"],
            "talks-to-the-host": ["it changed another room"],
        })

    def test_the_page_loads_the_host_then_every_part_then_the_page_script(self):
        template = (HERE / "templates" / "chatbot" / "chatbase.html").read_text(encoding="utf-8")
        loaded = re.findall(r"static 'js/(room-host|rooms/[\w-]+|main)\.js'", template)
        self.assertEqual(loaded, ["room-host", *(f"rooms/{name}" for name in _read(JS / "rooms")), "main"])
