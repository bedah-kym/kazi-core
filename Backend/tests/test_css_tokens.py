"""Static guards for FE-4: one CSS token file."""
from __future__ import annotations

import re
from pathlib import Path

from django.test import SimpleTestCase

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parent
ROOT = BACKEND.parent
CSS_DIR = BACKEND / "chatbot" / "static" / "css"
TOKENS = CSS_DIR / "tokens.css"
JS_DIR = BACKEND / "chatbot" / "static" / "js"
TEMPLATES = sorted(BACKEND.glob("**/templates/**/*.html"))

OLD_BLUE_NAMES = re.compile(
    r"--(?:primary-color|secondary-color|bg-light|chat-bg|text-color|border-color|input-bg)\b"
)
REQUIRED_PAGES = {
    "Backend/chatbot/templates/chatbot/chatbase.html",
    "Backend/users/templates/users/base_app.html",
    "Backend/users/templates/users/onboarding.html",
    "Backend/users/templates/users/trial_applications_admin.html",
}


def _rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def _strip_css_comments(text: str) -> str:
    out = []
    i = 0
    n = len(text)
    while i < n:
        if text[i:i + 2] == "/*":
            end = text.find("*/", i + 2)
            if end == -1:
                end = n - 2
            out.append("\n" * text[i:end + 2].count("\n"))
            i = end + 2
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def _custom_property_definitions(text: str) -> list[str]:
    cleaned = _strip_css_comments(text)
    return [
        match.group(1)
        for match in re.finditer(
            r"(?<![\w-])--([A-Za-z0-9_-]+)\s*:", cleaned
        )
    ]


def _var_references_without_fallback(text: str) -> list[str]:
    cleaned = _strip_css_comments(text)
    refs = []
    for match in re.finditer(r"(?<![A-Za-z0-9_-])var\(", cleaned):
        token_match = re.match(r"\s*--([A-Za-z0-9_-]+)", cleaned[match.end():])
        if not token_match:
            continue
        depth = 1
        i = match.end()
        while i < len(cleaned) and depth:
            if cleaned[i] == "(":
                depth += 1
            elif cleaned[i] == ")":
                depth -= 1
            i += 1
        close = i - 1
        rest_start = match.end() + token_match.end()
        nested = 0
        has_fallback = False
        for char in cleaned[rest_start:close]:
            if char == "(":
                nested += 1
            elif char == ")":
                nested -= 1
            elif char == "," and nested == 0:
                has_fallback = True
                break
        if not has_fallback:
            refs.append(token_match.group(1))
    return refs


def _rule_blocks(text: str) -> list[tuple[str, str]]:
    cleaned = _strip_css_comments(text)
    blocks = []
    i = 0
    n = len(cleaned)
    while i < n:
        brace = cleaned.find("{", i)
        if brace == -1:
            break
        prelude = cleaned[i:brace].strip()
        depth = 1
        j = brace + 1
        quote = None
        while j < n and depth:
            char = cleaned[j]
            if quote:
                if char == "\\":
                    j += 1
                elif char == quote:
                    quote = None
            elif char in ('"', "'"):
                quote = char
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
            j += 1
        blocks.append((prelude, cleaned[brace + 1:j - 1]))
        i = j
    return blocks


def _template_loads_our_stylesheet(text: str) -> bool:
    return bool(
        re.search(r"(?:static\s+['\"]css/|/static/css/)", text)
    )


def _stylesheet_templates() -> list[Path]:
    return [
        path for path in TEMPLATES
        if _template_loads_our_stylesheet(path.read_text(encoding="utf-8"))
    ]


def _pages_requiring_tokens() -> list[Path]:
    pages = []
    for path in TEMPLATES:
        text = path.read_text(encoding="utf-8")
        if "<head" not in text.lower():
            continue
        if "{% extends" in text:
            continue
        if re.search(r":root\s*\{", text):
            continue
        if _template_loads_our_stylesheet(text) or re.search(r"var\(--", text):
            pages.append(path)
    return pages


def _stylesheet_links(text: str) -> list[str]:
    without_comments = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    links = []
    for tag in re.findall(r"<link\b[^>]*>", without_comments, re.I | re.S):
        rel = re.search(r"\brel\s*=\s*(['\"])(.*?)\1", tag, re.I)
        if not rel or "stylesheet" not in rel.group(2).lower():
            continue
        href = re.search(r"\bhref\s*=\s*(['\"])(.*?)\1", tag, re.I)
        if href:
            links.append(href.group(2))
    return links


class CssTokenGuardTests(SimpleTestCase):
    def test_each_custom_property_in_static_css_is_defined_in_tokens_only(self):
        sample = """
        /* --commented-out: 1; */
        @media (max-width: 600px) {
            .inside { --inside-media: 1; }
        }
        .same-line { --first: 1; --second: 2; }
        """
        self.assertEqual(
            _custom_property_definitions(sample),
            ["inside-media", "first", "second"],
            "the scanner must ignore comments and find @media and same-line definitions",
        )
        offenders = []
        tokens_text = TOKENS.read_text(encoding="utf-8") if TOKENS.is_file() else ""
        if not _custom_property_definitions(tokens_text):
            offenders.append(f"{_rel(TOKENS)} is missing or defines no custom properties")
        for path in sorted(CSS_DIR.glob("*.css")):
            if path == TOKENS:
                continue
            for name in _custom_property_definitions(path.read_text(encoding="utf-8")):
                offenders.append(f"{_rel(path)} defines --{name}")
        self.assertEqual(
            offenders, [], f"custom properties defined outside tokens.css: {offenders}"
        )

    def test_every_var_without_fallback_is_defined(self):
        tokens_text = TOKENS.read_text(encoding="utf-8") if TOKENS.is_file() else ""
        token_names = set(_custom_property_definitions(tokens_text))
        offenders = []
        for path in sorted(CSS_DIR.glob("*.css")):
            text = path.read_text(encoding="utf-8")
            for name in _var_references_without_fallback(text):
                if name not in token_names:
                    offenders.append(f"{_rel(path)}: --{name}")
        for path in _stylesheet_templates():
            text = path.read_text(encoding="utf-8")
            local_names = set(_custom_property_definitions(text))
            for name in _var_references_without_fallback(text):
                if name not in token_names and name not in local_names:
                    offenders.append(f"{_rel(path)}: --{name}")
        self.assertEqual(
            offenders, [], f"undefined CSS custom properties: {offenders}"
        )

    def test_tokens_css_is_first_stylesheet_on_every_stylesheet_page(self):
        pages = _pages_requiring_tokens()
        found = {_rel(path) for path in pages}
        missing = sorted(REQUIRED_PAGES - found)
        self.assertEqual(missing, [], f"template scan missed pages: {missing}")
        offenders = []
        for path in pages:
            links = _stylesheet_links(path.read_text(encoding="utf-8"))
            if not links or "css/tokens.css" not in links[0]:
                first = links[0] if links else "no stylesheet link"
                offenders.append(f"{_rel(path)}: first stylesheet is {first}")
        self.assertEqual(
            offenders, [], f"tokens.css is not the first stylesheet: {offenders}"
        )

    def test_each_dark_token_also_has_a_light_value(self):
        tokens_text = TOKENS.read_text(encoding="utf-8") if TOKENS.is_file() else ""
        light = set()
        dark = set()
        for prelude, body in _rule_blocks(tokens_text):
            names = set(_custom_property_definitions(body))
            if prelude.strip() == ":root":
                light |= names
            elif '[data-theme="dark"]' in prelude or ".dark-mode" in prelude:
                dark |= names
        self.assertTrue(light, "tokens.css has no light :root tokens")
        self.assertTrue(dark, "tokens.css has no dark tokens")
        self.assertEqual(
            sorted(dark - light), [], "dark tokens without a light value"
        )

    def test_chat_font_size_token_is_in_tokens_and_read_by_search(self):
        tokens_text = TOKENS.read_text(encoding="utf-8") if TOKENS.is_file() else ""
        self.assertRegex(
            tokens_text,
            r"(?m)^\s*--chat-font-size\s*:\s*14px\s*;",
            "tokens.css must define --chat-font-size: 14px",
        )
        search_js = (JS_DIR / "search.js").read_text(encoding="utf-8")
        self.assertIn("getPropertyValue('--chat-font-size')", search_js)
        self.assertIn("setProperty('--chat-font-size'", search_js)

    def test_old_blue_token_names_appear_nowhere(self):
        js_paths = [
            path for path in BACKEND.glob("**/static/js/**/*.js")
            if "staticfiles" not in path.parts
        ]
        paths = sorted(CSS_DIR.glob("*.css")) + sorted(js_paths) + TEMPLATES
        offenders = []
        for path in paths:
            text = path.read_text(encoding="utf-8")
            if path.suffix != ".js":
                text = _strip_css_comments(text)
            for match in OLD_BLUE_NAMES.finditer(text):
                offenders.append(f"{_rel(path)}: {match.group(0)}")
        self.assertEqual(
            offenders, [], f"old blue token names remain: {offenders}"
        )
