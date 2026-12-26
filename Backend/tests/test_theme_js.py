"""The theme script's rules, run under plain Node. e2e/harness/theme.js checks the same in a real browser."""
from __future__ import annotations

import json
import os
import shutil
import unittest
from pathlib import Path

from tests.turn_store_node import run_node

THEME_JS = Path(__file__).resolve().parents[1] / "chatbot" / "static" / "js" / "theme.js"
RUNNER = r"""
const fs = require('fs');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const store = {...input.stored};
const attrs = {};
const on = {};
const bar = {setAttribute: (k, v) => { bar[k] = v; }};
const colours = {light: ' #fcfbf8', dark: ' #30302d'};
let surfaces = input.stylesLate ? {light: '', dark: ''} : colours;
global.getComputedStyle = () => ({getPropertyValue: (name) => (name === '--surface' ? surfaces[attrs['data-theme']] : '')});
const picker = {setAttribute: (k, v) => { picker[k] = v; }};
const choice = (theme) => ({
    getAttribute: () => theme, classList: {toggle() {}}, setAttribute: (name, value) => { if (name === 'aria-pressed') choices[theme] = value === 'true'; },
});
const choices = {};
const media = {matches: input.systemDark, addEventListener: (type, fn) => { on.system = fn; }};
global.localStorage = {
    getItem: (k) => { if (input.storageBroken) throw new Error('denied'); return k in store ? store[k] : null; },
    setItem: (k, v) => { if (input.storageBroken) throw new Error('denied'); store[k] = v; },
};
global.document = {
    documentElement: {setAttribute: (k, v) => { attrs[k] = v; }, getAttribute: (k) => attrs[k] || null},
    querySelector: (s) => ({'em-emoji-picker': picker, 'meta[name="theme-color"]': bar}[s] || null),
    querySelectorAll: () => [choice('light'), choice('dark')],
    addEventListener: (type, fn) => { on[type] = fn; },
};
global.window = {matchMedia: () => media, addEventListener: (type, fn) => { on[type] = fn; }};
new Function(fs.readFileSync(input.file, 'utf8'))();
const seen = [attrs['data-theme']];
const steps = {
    toggle: () => on.click({target: {closest: (s) => s === '#darkModeToggle'}}),
    navToggle: () => on.click({target: {closest: (s) => s === '[data-theme-toggle]'}}),
    systemDark: () => { media.matches = true; on.system(); },
    ready: () => on.DOMContentLoaded(),
    loaded: () => { surfaces = colours; on.load(); },
    otherTabLight: () => { store['kazi-theme'] = 'light'; on.storage({key: 'kazi-theme'}); },
};
input.steps.forEach((name) => { steps[name](); seen.push(attrs['data-theme']); });
process.stdout.write(JSON.stringify({seen, store, picker: picker.theme, choices, bar: bar.content, bootstrap: attrs['data-bs-theme']}));
"""


class ThemeScriptTests(unittest.TestCase):
    def _run(self, *steps, system_dark=False, storage_broken=False, styles_late=False, **stored):
        node = shutil.which("node")
        if node is None:
            if os.environ.get("CI"):
                self.fail("node is required in CI")
            self.skipTest("node is not installed")
        done = run_node([node, "-e", RUNNER], json.dumps({
            "file": str(THEME_JS), "steps": steps, "systemDark": system_dark, "storageBroken": storage_broken, "stylesLate": styles_late,
            "stored": {key.replace("_", "-"): value for key, value in stored.items()},
        }), 20)
        self.assertEqual(done.returncode, 0, done.stderr)
        out = self.out = json.loads(done.stdout)
        return out["seen"], out["store"]

    def test_a_saved_choice_beats_the_system(self):
        self.assertEqual(self._run(kazi_theme="dark")[0], ["dark"])
        self.assertEqual(self._run(kazi_theme="light", system_dark=True)[0], ["light"])

    def test_with_no_choice_the_page_follows_the_system_and_saves_nothing(self):
        self.assertEqual(self._run("systemDark"), (["light", "dark"], {}))
        self.assertEqual(self._run(system_dark=True), (["dark"], {}))

    def test_only_an_old_saved_dark_counts_as_a_choice(self):
        self.assertEqual(self._run(theme="dark")[0], ["dark"])
        self.assertEqual(self._run(theme="light", system_dark=True)[0], ["dark"])

    def test_the_button_saves_the_choice_and_the_system_no_longer_decides(self):
        seen, store = self._run("toggle", "toggle", "systemDark")
        self.assertEqual(seen, ["light", "dark", "light", "light"])
        self.assertEqual(store, {"kazi-theme": "light"})

    def test_the_button_in_the_navigation_switches_it_too(self):
        self.assertEqual(self._run("navToggle"), (["light", "dark"], {"kazi-theme": "dark"}))

    def test_the_emoji_picker_and_quick_settings_show_the_theme_in_use(self):
        self._run("toggle")
        self.assertEqual(self.out["picker"], "dark")
        self.assertEqual(self.out["choices"], {"light": False, "dark": True})

    def test_quick_settings_left_open_follow_a_theme_changed_from_elsewhere(self):
        self._run("systemDark")
        self.assertEqual(self.out["choices"], {"light": False, "dark": True})
        self._run("otherTabLight", system_dark=True)
        self.assertEqual(self.out["choices"], {"light": True, "dark": False})

    def test_bootstrap_and_the_browsers_bar_follow_the_theme(self):
        self._run()
        self.assertEqual((self.out["bootstrap"], self.out["bar"]), ("light", "#fcfbf8"))
        self._run("toggle")
        self.assertEqual((self.out["bootstrap"], self.out["bar"]), ("dark", "#30302d"))

    def test_the_browsers_bar_is_coloured_when_the_stylesheet_arrives_after_the_page_is_ready(self):
        self._run("ready", system_dark=True, styles_late=True)
        self.assertNotIn("bar", self.out)
        self._run("ready", "loaded", system_dark=True, styles_late=True)
        self.assertEqual(self.out["bar"], "#30302d")

    def test_a_choice_in_another_tab_shows_here(self):
        self.assertEqual(self._run("otherTabLight", system_dark=True)[0], ["dark", "light"])

    def test_blocked_storage_still_themes_the_page_and_the_button_works(self):
        seen, _store = self._run("toggle", system_dark=True, storage_broken=True)
        self.assertEqual(seen, ["dark", "light"])
