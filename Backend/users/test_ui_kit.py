"""The shared parts: one stylesheet, one page that shows them all, and the chat built on them."""
from __future__ import annotations

import re
from pathlib import Path

from django.template.loader import render_to_string
from django.test import SimpleTestCase, override_settings
from django.urls import reverse

BACKEND = Path(__file__).resolve().parent.parent
CSS = BACKEND / "chatbot" / "static" / "css"
PARTS = {
    "avatar", "chip", "count-badge", "dialog", "dialog-head", "empty-state", "field", "icon", "icon-btn", "menu", "menu-item", "panel-card", "pill-btn", "search-field",
    "section-label", "segment", "segmented", "skeleton", "state-pill", "tab", "tabs", "text-btn",
}


def _selectors(name: str) -> list[str]:
    css = re.sub(r"/\*.*?\*/", "", (CSS / name).read_text(encoding="utf-8"), flags=re.S)
    return [part.strip() for prelude in re.findall(r"([^{};]+)\{", css) if "@" not in prelude for part in prelude.split(",")]


@override_settings(DEBUG=True)
class ReferencePageTests(SimpleTestCase):
    def test_it_is_not_there_outside_development(self):
        self.assertEqual(self.client.get(reverse("users:ui_kit")).status_code, 200)
        with override_settings(DEBUG=False):
            self.assertEqual(self.client.get(reverse("users:ui_kit")).status_code, 404)

    def test_it_shows_every_part_in_every_state(self):
        page = self.client.get(reverse("users:ui_kit")).content.decode()
        shown = {name for value in re.findall(r'class="([^"]*)"', page) for name in value.split()}
        styled = {name for selector in _selectors("kit.css") for name in re.findall(r"\.([a-z][\w-]*)", selector)}
        self.assertLessEqual(PARTS, styled)
        self.assertEqual(sorted(styled - shown), [])


class IncludeTests(SimpleTestCase):
    def test_a_field_ties_its_label_hint_and_error_to_the_input(self):
        html = render_to_string("kit/field.html", {"id": "to", "label": "To", "error": "Not <complete>", "hint": "One address", "required": True})
        self.assertInHTML('<label for="to">To</label>', html)
        self.assertInHTML(
            '<input id="to" type="text" value="" name="to" required aria-invalid="true" aria-describedby="to-error to-hint">', html)
        self.assertInHTML('<p class="field-error" id="to-error">Not &lt;complete&gt;</p>', html)
        self.assertInHTML('<p class="field-hint" id="to-hint">One address</p>', html)

    def test_a_field_with_nothing_to_say_points_at_nothing(self):
        html = render_to_string("kit/field.html", {"id": "note", "label": "Note", "rows": 3, "value": "<b>"})
        self.assertInHTML('<textarea id="note" rows="3" name="note">&lt;b&gt;</textarea>', html)
        self.assertNotIn("aria-", html)


class ChatUsesTheKitTests(SimpleTestCase):
    page = (BACKEND / "chatbot" / "templates" / "chatbot" / "chatbase.html").read_text(encoding="utf-8")

    def test_the_chat_runs_no_bootstrap_script(self):
        scripts = "".join(path.read_text(encoding="utf-8") for path in (BACKEND / "chatbot" / "static" / "js").glob("*.js"))
        self.assertIn("window.KaziOverlay = ", scripts)
        self.assertNotRegex(self.page + scripts, r"bootstrap\.(?:bundle|Modal|Dropdown)|data-bs-(?!theme)|\.bs\.(?:modal|dropdown)")

    def test_every_button_that_opens_something_names_what_is_there(self):
        for attribute, target in (("data-dialog", "<dialog class"), ("popovertarget", ' popover>'), ("data-fold", " hidden>")):
            names = set(re.findall(rf'{attribute}="(\w+)"', self.page))
            self.assertTrue(names, attribute)
            for name in names:
                tag = re.search(rf'<\w+ [^>]*\bid="{name}"[^>]*>', self.page)
                self.assertTrue(tag and target in tag[0], f'{attribute}="{name}": {tag and tag[0]}')

    def test_every_dialog_has_a_name_and_a_way_out(self):
        dialogs = re.findall(r'<dialog class="[^"]*" id="(\w+)" aria-labelledby="(\w+)-title">\s*\{% include "kit/dialog_head.html" with id="(\w+)"', self.page)
        self.assertEqual(len(dialogs), self.page.count("<dialog"))
        self.assertEqual([d for d in dialogs if len(set(d)) != 1], [])
        head = render_to_string("kit/dialog_head.html", {"id": "x", "title": "Usage <now>"})
        self.assertInHTML('<h2 class="dialog-title" id="x-title">Usage &lt;now&gt;</h2>', head)
        self.assertRegex(head, r'<button type="button" class="icon-btn" data-close aria-label="Close">')

    def test_every_drawer_has_a_name(self):
        # Over the page a drawer is a dialog, and a screen reader says its name.
        scripts = "".join(path.read_text(encoding="utf-8") for path in (BACKEND / "chatbot" / "static" / "js").glob("*.js"))
        self.assertEqual(scripts.count("KaziOverlay.drawer("), 2)
        self.assertRegex(self.page, r'<aside class="people-list" aria-label="Chats">')
        self.assertRegex(self.page, r'<section class="context-panel" id="contextPanel" aria-labelledby="contextPanel-title">')
        self.assertRegex(self.page, r'<h2 class="context-panel-title" id="contextPanel-title">[^"]*<i class="fas fa-brain"></i>\s*AI Memory\s*</h2>')

    def test_the_chat_loads_the_parts_after_the_older_sheets_and_before_its_own(self):
        self.assertEqual(re.findall(r"\{% static 'css/([\w-]+\.css)'", self.page)[-2:], ["kit.css", "chat.css"])
        self.assertLess(self.page.index("driver.css"), self.page.index("css/kit.css"))

    def test_the_chat_does_not_draw_a_part_again(self):
        again = [s for s in _selectors("chat.css") if (m := re.fullmatch(r"#chatApp \.([\w-]+)(\.is-[\w-]+)?(:hover)?", s)) and m[1] in PARTS]
        self.assertEqual(again, [])
