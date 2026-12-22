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
# Same value in both themes. Any other token needs a dark value of its own.
THEME_NEUTRAL_TOKENS = {
    "app-sidebar-width", "app-topbar-height", "bubble-own-text", "chat-font-size",
    "clay", "clay-glow", "clay-on-clay", "clay-rgb", "clay-strong", "code-fg",
    "font-mono", "font-sans", "radius",
    "text-body", "text-control", "text-eyebrow", "text-heading", "text-hero", "text-meta",
    "text-phone-title", "text-secondary", "text-stat", "text-title",
}


def _rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def _strip_css_comments(text: str) -> str:
    """Drop comments, keep their line breaks, and leave a /* inside quotes alone."""
    quoted_or_comment = r"""("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|/\*.*?(?:\*/|\Z)"""
    return re.sub(
        quoted_or_comment,
        lambda match: match.group(1) or "\n" * match.group(0).count("\n"),
        text,
        flags=re.S,
    )


def _strip_template_comments(text: str) -> str:
    """CSS comments count only inside <style>: accept="image/*" opens none."""
    for pattern in (r"<!--.*?-->", r"{%\s*comment\b.*?%}.*?{%\s*endcomment\s*%}", r"{#.*?#}"):
        text = re.sub(pattern, "", text, flags=re.S)
    return re.sub(
        r"(<style\b[^>]*>)(.*?)(</style>)",
        lambda match: match.group(1) + _strip_css_comments(match.group(2)) + match.group(3),
        text,
        flags=re.S | re.I,
    )


def _source(path: Path) -> str:
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    if path.suffix == ".html":
        return _strip_template_comments(text)
    return _strip_css_comments(text) if path.suffix == ".css" else text


def _first_party(suffix: str) -> list[Path]:
    return sorted(
        path for path in BACKEND.glob(f"**/static/**/*{suffix}")
        if "staticfiles" not in path.parts and "vendor" not in path.parts
    )


def _custom_property_definitions(cleaned: str) -> list[str]:
    return [
        match.group(1)
        for match in re.finditer(
            r"(?<![\w-])--([A-Za-z0-9_-]+)\s*:", cleaned
        )
    ]


def _var_references_without_fallback(cleaned: str) -> list[str]:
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


def _token_blocks() -> dict[str, list[tuple[str, str]]]:
    blocks = {"light": [], "dark": []}
    for prelude, body in _rule_blocks(_source(TOKENS)):
        theme = "light" if prelude == ":root" else "dark"
        blocks[theme] += re.findall(r"--([A-Za-z0-9_-]+)\s*:\s*([^;]*);", body)
    return blocks


def _template_loads_our_stylesheet(text: str) -> bool:
    return bool(
        re.search(r"(?:static\s+['\"]css/|/static/css/)", text)
    )


def _template_name(path: Path) -> str:
    parts = path.parts
    index = parts.index("templates")
    return "/".join(parts[index + 1:])


def _stylesheet_templates() -> list[Path]:
    by_name = {_template_name(path): path for path in TEMPLATES}
    loaded = {
        path for path in TEMPLATES
        if _template_loads_our_stylesheet(path.read_text(encoding="utf-8"))
    }
    changed = True
    while changed:
        changed = False
        for path in TEMPLATES:
            if path in loaded:
                continue
            text = path.read_text(encoding="utf-8")
            for match in re.finditer(
                r"{%\s*extends\s+['\"]([^'\"]+)['\"]\s*%}", text
            ):
                if by_name.get(match.group(1)) in loaded:
                    loaded.add(path)
                    changed = True
                    break
    return sorted(loaded)


def _page_needs_tokens(text: str) -> bool:
    if "<head" not in text.lower() or "{% extends" in text:
        return False
    if _template_loads_our_stylesheet(text):
        return True
    return bool(re.search(r"var\(--", text)) and not re.search(r":root\s*\{", text)


def _stylesheet_links(text: str) -> list[str]:
    links = []
    for tag in re.findall(r"<link\b[^>]*>", text, re.I | re.S):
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
        /* don't */
        .quoted { content: "/*"; }
        .same-line { --first: 1; --second: 2; }
        """
        self.assertEqual(
            _custom_property_definitions(_strip_css_comments(sample)),
            ["inside-media", "first", "second"],
            "the scanner must ignore comments, not quoted /*, and find @media and same-line definitions",
        )
        offenders = []
        token_names = set(_custom_property_definitions(_source(TOKENS)))
        if not token_names:
            offenders.append(f"{_rel(TOKENS)} is missing or defines no custom properties")
        for path in _first_party(".css"):
            if path == TOKENS:
                continue
            for name in _custom_property_definitions(_source(path)):
                offenders.append(f"{_rel(path)} defines --{name}")
        for path in _stylesheet_templates():
            for name in _custom_property_definitions(_source(path)):
                if name in token_names:
                    offenders.append(f"{_rel(path)} redefines --{name}")
        self.assertEqual(
            offenders, [], f"custom properties defined outside tokens.css: {offenders}"
        )

    def test_every_var_without_fallback_is_defined(self):
        sample = '<input accept="image/*"><p style="color: var(--missing)"><style>/* var(--old) */</style>'
        self.assertEqual(
            _var_references_without_fallback(_strip_template_comments(sample)),
            ["missing"],
            "an HTML attribute holding /* must not hide the rest of the page",
        )
        token_names = set(_custom_property_definitions(_source(TOKENS)))
        offenders = []
        for path in _first_party(".css"):
            text = _source(path)
            for name in _var_references_without_fallback(text):
                if name not in token_names:
                    offenders.append(f"{_rel(path)}: --{name}")
        for path in _stylesheet_templates():
            text = _source(path)
            local_names = set(_custom_property_definitions(text))
            for name in _var_references_without_fallback(text):
                if name not in token_names and name not in local_names:
                    offenders.append(f"{_rel(path)}: --{name}")
        self.assertEqual(
            offenders, [], f"undefined CSS custom properties: {offenders}"
        )

    def test_tokens_css_is_first_stylesheet_on_every_stylesheet_page(self):
        self.assertTrue(
            _page_needs_tokens(
                "<head><link href=\"{% static 'css/chatbase.css' %}\"><style>:root { --mine: 1; }</style>"
            ),
            "a page with its own :root still needs tokens.css when it loads our stylesheets",
        )
        pages = [path for path in TEMPLATES if _page_needs_tokens(_source(path))]
        found = {_rel(path) for path in pages}
        missing = sorted(REQUIRED_PAGES - found)
        self.assertEqual(missing, [], f"template scan missed pages: {missing}")
        offenders = []
        for path in pages:
            links = _stylesheet_links(_source(path))
            if not links or "css/tokens.css" not in links[0]:
                first = links[0] if links else "no stylesheet link"
                offenders.append(f"{_rel(path)}: first stylesheet is {first}")
        self.assertEqual(
            offenders, [], f"tokens.css is not the first stylesheet: {offenders}"
        )

    def test_each_dark_token_also_has_a_light_value(self):
        blocks = _token_blocks()
        light, dark = ({name for name, _value in blocks[theme]} for theme in ("light", "dark"))
        self.assertTrue(light, "tokens.css has no light :root tokens")
        self.assertTrue(dark, "tokens.css has no dark tokens")
        self.assertEqual(
            sorted(dark - light), [], "dark tokens without a light value"
        )

    def test_each_light_token_also_has_a_dark_value_unless_theme_neutral(self):
        blocks = _token_blocks()
        light, dark = ({name for name, _value in blocks[theme]} for theme in ("light", "dark"))
        self.assertEqual(sorted(light - dark), sorted(THEME_NEUTRAL_TOKENS))

    def test_tokens_have_one_value_each_and_hsl_tokens_hold_hsl_triples(self):
        used_in_hsl = set()
        for path in _first_party(".css") + TEMPLATES:
            used_in_hsl |= set(re.findall(r"hsla?\(\s*var\(\s*--([A-Za-z0-9_-]+)", _source(path)))
        self.assertIn("border", used_in_hsl)
        offenders = []
        for theme, pairs in _token_blocks().items():
            names = [name for name, _value in pairs]
            offenders += [f"{theme} --{name} defined twice" for name in sorted(set(names)) if names.count(name) > 1]
            offenders += [f"{theme} --{name} is empty" for name, value in pairs if not value.strip()]
            offenders += [
                f"{theme} --{name}: {value}" for name, value in pairs
                if name in used_in_hsl and not re.fullmatch(r"[\d.]+ [\d.]+% [\d.]+%", value.strip())
            ]
        self.assertEqual(offenders, [])

    def test_tokens_css_has_one_light_block_and_one_dark_block(self):
        tokens_text = TOKENS.read_text(encoding="utf-8") if TOKENS.is_file() else ""
        self.assertEqual(
            [" ".join(prelude.split()) for prelude, _body in _rule_blocks(tokens_text)],
            [":root", '[data-theme="dark"], .dark-mode, body.dark-mode'],
        )

    def test_dark_styles_hang_on_the_root_attribute_only(self):
        """The body class does not exist at the first paint, so no rule may wait for it."""
        paths = [path for path in _first_party(".css") if path != TOKENS] + TEMPLATES
        self.assertTrue(any('[data-theme="dark"]' in _source(path) for path in paths))
        offenders = [
            _rel(path) for path in paths if re.search(r"\.dark-mode(?![\w-])", _source(path))
        ]
        self.assertEqual(offenders, [], f"use [data-theme=\"dark\"], not .dark-mode: {offenders}")

    def test_the_theme_script_runs_before_any_stylesheet_and_owns_the_theme(self):
        # Found from the files, so a standalone page that needs the theme is not missed.
        needs = re.compile(r"""js/(?:main|search|app-shell)\.js|id=["']darkModeToggle["']""")
        pages = [path for path in TEMPLATES if needs.search(_source(path))]
        self.assertGreaterEqual({_rel(path) for path in pages}, {
            "Backend/chatbot/templates/chatbot/chatbase.html",
            "Backend/users/templates/users/base_app.html",
            "Backend/users/templates/users/trial_applications_admin.html",
        })
        for path in pages:
            text = _source(path)
            tag = "<script src=\"{% static 'js/theme.js' %}\"></script>"
            self.assertEqual(text.count(tag), 1, _rel(path))
            self.assertLess(text.index(tag), text.index('rel="stylesheet"'), _rel(path))
        setters = [
            _rel(path) for path in _first_party(".js")
            if re.search(r"""setAttribute\(\s*['"]data-theme['"]|classList\.\w+\(\s*['"]dark-mode""", _source(path))
        ]
        self.assertEqual(setters, ["Backend/chatbot/static/js/theme.js"])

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
        offenders = []
        for path in _first_party(".css") + _first_party(".js") + TEMPLATES:
            for match in OLD_BLUE_NAMES.finditer(_source(path)):
                offenders.append(f"{_rel(path)}: {match.group(0)}")
        self.assertEqual(
            offenders, [], f"old blue token names remain: {offenders}"
        )
