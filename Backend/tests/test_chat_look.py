"""Static guards for F-11: our own font and icons, one type scale, one chat sheet."""
from __future__ import annotations

import re

from django.test import SimpleTestCase

from tests.test_css_tokens import BACKEND, CSS_DIR, TEMPLATES, _rel, _rule_blocks, _source, _token_blocks

CHAT_CSS = CSS_DIR / "chat.css"
SPRITE = BACKEND / "chatbot" / "static" / "img" / "icons.svg"
FONT_SIZE = re.compile(
    r"var\(--text-[a-z-]+\)|inherit|0\.9em|calc\(var\(--chat-font-size\) \+ 0\.0625rem\)"
)
# Text on background, as the chat screen pairs them.
TEXT_PAIRS = [
    (text, back)
    for text in ("ink", "ink-2", "ink-soft", "clay-fg", "clay-fg-strong", "danger-text")
    for back in ("paper", "surface", "raised", "fill-1")
] + [
    ("ink-2", "fill-2"), ("success-text", "surface"), ("success-text", "fill-1"),
    ("code-fg", "code-bg"), ("code-dim", "code-bg"), ("code-add", "code-bg"), ("code-del", "code-bg"),
    ("note-text", "note-bg"), ("success-text", "tip-bg"), ("warn-text", "warn-bg"), ("danger-text", "danger-bg"),
] + [("ink", back) for back in ("note-bg", "tip-bg", "warn-bg", "danger-bg")]


def _luminance(colour: str) -> float:
    channels = [int(colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast(one: str, two: str) -> float:
    high, low = sorted((_luminance(one), _luminance(two)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def _rules(blocks):
    for prelude, body in blocks:
        if prelude.startswith("@media"):
            yield from _rules(_rule_blocks(body))
        elif not prelude.startswith("@"):
            yield prelude, body


class ChatLookTests(SimpleTestCase):
    def test_no_page_asks_google_for_a_font(self):
        paths = TEMPLATES + sorted(CSS_DIR.glob("*.css"))
        offenders = [_rel(path) for path in paths if re.search(r"fonts\.(?:googleapis|gstatic)\.com", _source(path))]
        self.assertEqual(offenders, [])

    def test_every_page_that_names_inter_loads_our_copy(self):
        include = '{% include "brand/fonts.html" %}'
        pages = [
            path for path in TEMPLATES
            if "<head" in _source(path) and re.search(r"css/tokens\.css|\bInter\b", _source(path))
        ]
        self.assertGreaterEqual(len(pages), 14)  # sign up and setup share base_page.html
        self.assertEqual([_rel(path) for path in pages if _source(path).count(include) != 1], [])

    def test_every_icon_a_template_names_is_in_the_sprite(self):
        have = set(re.findall(r'<symbol id="([a-z-]+)"', SPRITE.read_text(encoding="utf-8")))
        used = {
            (name, _rel(path)) for path in TEMPLATES
            for name in re.findall(r'include "brand/icon\.html" with name="([^"]+)"', _source(path))
        }
        self.assertGreater(len(used), 20)
        self.assertEqual(sorted(pair for pair in used if pair[0] not in have), [])

    def test_every_style_sheet_closes_what_it_opens(self):
        # An unclosed @media silently limits every later rule to one screen size.
        for path in sorted(CSS_DIR.glob("*.css")):
            with self.subTest(sheet=path.name):
                bare = re.sub(r"\"[^\"\n]*\"|'[^'\n]*'", "", _source(path))
                depth = 0
                for char in bare:
                    depth += {"{": 1, "}": -1}.get(char, 0)
                    self.assertGreaterEqual(depth, 0)
                self.assertEqual(depth, 0)

    def test_chat_sheet_takes_every_text_size_from_the_scale(self):
        sizes = re.findall(r"font-size:\s*([^;]+);", _source(CHAT_CSS))
        self.assertGreater(len(sizes), 30)
        self.assertEqual([size for size in sizes if not FONT_SIZE.fullmatch(size.strip())], [])

    def test_chat_sheet_takes_every_colour_from_the_tokens(self):
        colours = re.findall(r"#[0-9a-fA-F]{3,8}\b(?=[^{}]*;)|rgba?\([^)]*\)|hsla?\([^)]*\)", _source(CHAT_CSS))
        self.assertEqual(sorted(set(colours)), ["#fff", "rgba(255, 255, 255, 0.14)"])

    def test_a_long_word_cannot_make_a_notice_or_the_approval_box_too_wide(self):
        # Measured in a real browser by "approval" and "notice" in e2e/harness/look.js.
        # Only rules outside @media count: it must hold at every width.
        sheet = {part.strip(): body.strip() for prelude, body in _rule_blocks(_source(CHAT_CSS))
                 for part in prelude.split(",")}
        for rows in ("#chatApp .turn-notices > *", "#chatApp .turn-approval-card > *", "#chatApp .turn-approval-card > * > *"):
            with self.subTest(rows=rows):
                self.assertEqual(sheet.get(rows), "min-width: 0;")

    def test_chat_sheet_only_reaches_the_chat_page(self):
        selectors = [
            part.strip() for prelude, _body in _rules(_rule_blocks(_source(CHAT_CSS)))
            for part in re.split(r",(?![^(]*\))", prelude)
        ]
        self.assertGreater(len(selectors), 200)
        self.assertEqual([one for one in selectors if "#chatApp" not in one and not one.startswith(".chat-page ")], [])

    def test_chat_sheet_is_the_last_stylesheet_on_the_chat_page(self):
        page = _source(BACKEND / "chatbot" / "templates" / "chatbot" / "chatbase.html")
        after = page[page.index("css/chat.css"):]
        self.assertNotRegex(after, r"rel=\"stylesheet\"[^>]*href|<style\b")

    def test_text_colours_read_at_4_5_to_1_in_both_themes(self):
        blocks = _token_blocks()
        light = dict(blocks["light"])
        for theme, values in (("light", light), ("dark", {**light, **dict(blocks["dark"])})):
            for text, back in TEXT_PAIRS:
                with self.subTest(theme=theme, text=text, back=back):
                    self.assertGreaterEqual(round(_contrast(values[text], values[back]), 2), 4.5)

    def test_code_and_table_heads_in_your_own_bubble_read_at_4_5_to_1(self):
        blocks = _token_blocks()
        light = dict(blocks["light"])
        for theme, values in (("light", light), ("dark", {**light, **dict(blocks["dark"])})):
            *tint, alpha = [float(part) for part in re.findall(r"[\d.]+", values["bubble-own-inset"])]
            stops = re.findall(r"#[0-9a-f]{6}", values["bubble-own"])
            self.assertEqual(len(stops), 2)
            for stop in stops:
                mixed = "#" + "".join(
                    f"{round(over * alpha + int(stop[at:at + 2], 16) * (1 - alpha)):02x}"
                    for over, at in zip(tint, (1, 3, 5))
                )
                with self.subTest(theme=theme, stop=stop):
                    self.assertGreaterEqual(round(_contrast(values["bubble-own-text"], mixed), 2), 4.5)
        sheet = {part.strip(): body for prelude, body in _rules(_rule_blocks(_source(CHAT_CSS)))
                 for part in prelude.split(",")}
        for selector in ("#chatApp .my-message th", "#chatApp .my-message code"):
            self.assertIn("background: var(--bubble-own-inset)", sheet[selector])
