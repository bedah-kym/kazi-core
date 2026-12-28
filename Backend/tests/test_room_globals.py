"""Page scripts ask less and less which chat is on screen: the list in scripts/room_globals_baseline.json only shrinks."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_room_globals.py"
PAGE = "Backend/chat/static/js/page.js"


def _load():
    spec = importlib.util.spec_from_file_location("check_room_globals", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RoomGlobalsTests(unittest.TestCase):
    def setUp(self):
        self.check = _load()

    def _run(self, files, allowed, *arguments):
        """The exit code, what was said, and the list afterwards, for a made-up checkout."""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name, text in files.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(text, encoding="utf-8")
            (root / "scripts").mkdir()
            (root / self.check.BASELINE).write_text(json.dumps(allowed), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()) as said:
                code = self.check.main(list(arguments), root)
            return code, said.getvalue(), json.loads((root / self.check.BASELINE).read_text(encoding="utf-8"))

    def test_this_checkout_matches_its_list(self):
        with contextlib.redirect_stdout(io.StringIO()) as said:
            code = self.check.main([])
        self.assertEqual((code, said.getvalue()[:22]), (0, "check_room_globals: OK"), said.getvalue())

    def test_a_new_use_fails_in_a_script_and_in_a_page(self):
        for name in (PAGE, "Backend/chat/static/js/rooms/new.js", "Backend/chat/templates/chat/page.html"):
            for use in ("window.currentRoomId", "getCurrentSocket()"):
                with self.subTest(name=name, use=use):
                    code, said, _ = self._run({name: f"send({use});"}, {})
                    self.assertEqual(code, 1)
                    self.assertIn(f"{name}: asks 1 times which chat is on screen, 0 allowed.", said)

    def test_a_count_that_is_too_high_fails_until_it_is_lowered(self):
        files = {PAGE: "currentRoomId"}
        code, said, kept = self._run(files, {PAGE: 3})
        self.assertEqual((code, kept), (1, {PAGE: 3}))
        self.assertIn("asks 1 times, the list says 3", said)
        self.assertEqual(self._run(files, {PAGE: 3}, "--update-baseline")[::2], (0, {PAGE: 1}))
        self.assertEqual(self._run({PAGE: "clean"}, {PAGE: 3}, "--update-baseline")[::2], (0, {}))

    def test_updating_the_list_never_lets_a_new_use_in(self):
        other = "Backend/chat/static/js/other.js"
        code, _, kept = self._run({PAGE: "currentRoomId currentRoomId", other: "currentRoomId"}, {PAGE: 1}, "--update-baseline")
        self.assertEqual((code, kept), (1, {PAGE: 1}))
