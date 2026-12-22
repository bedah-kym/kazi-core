"""Static guards for FE-4: one CSS token file."""
from __future__ import annotations

import colorsys
import re
from pathlib import Path

from django.test import SimpleTestCase

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parent
ROOT = BACKEND.parent
CSS_DIR = BACKEND / "chatbot" / "static" / "css"
TOKENS = CSS_DIR / "tokens.css"
BOOTSTRAP_THEME = CSS_DIR / "bootstrap-theme.css"
JS_DIR = BACKEND / "chatbot" / "static" / "js"
TEMPLATES = sorted(BACKEND.glob("**/templates/**/*.html"))

OLD_BLUE_NAMES = re.compile(
    r"--(?:primary-color|secondary-color|bg-light|chat-bg|text-color|border-color|input-bg)\b"
)
REQUIRED_PAGES = {
    "Backend/chatbot/templates/chatbot/chatbase.html",
    "Backend/users/templates/users/base_app.html",
    "Backend/users/templates/users/base_page.html",
    "Backend/users/templates/users/login.html",
    "Backend/users/templates/users/trial_applications_admin.html",
}
# Same value in both themes. Any other token needs a dark value of its own.
THEME_NEUTRAL_TOKENS = {
    "app-sidebar-width", "app-topbar-height", "bubble-own-text", "chat-font-size",
    "clay", "clay-glow", "clay-on-clay", "clay-rgb", "clay-strong", "code-fg", "danger-fill",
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
    if not re.search(r"<head[\s>]", text, re.I) or "{% extends" in text:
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


def _rgb(value: str) -> tuple[float, float, float, float]:
    """A token's colour as red, green, blue (0-255) and alpha."""
    value = re.sub(r"var\(--clay-rgb\)", "168, 60, 30", value.strip())
    if value.startswith("#"):
        return (*(int(value[i:i + 2], 16) for i in (1, 3, 5)), 1.0)
    if hsl := re.fullmatch(r"([\d.]+) ([\d.]+)% ([\d.]+)%", value):
        hue, saturation, light = (float(part) for part in hsl.groups())
        return (*(255 * part for part in colorsys.hls_to_rgb(hue / 360, light / 100, saturation / 100)), 1.0)
    red, green, blue, alpha = (float(part) for part in re.findall(r"[\d.]+", value))
    return red, green, blue, alpha


def _over(top, under):
    return tuple(top[i] * top[3] + under[i] * (1 - top[3]) for i in range(3)) + (1.0,)


def _contrast(one, two) -> float:
    def luminance(colour):
        parts = [part / 255 for part in colour[:3]]
        parts = [part / 12.92 if part <= 0.03928 else ((part + 0.055) / 1.055) ** 2.4 for part in parts]
        return 0.2126 * parts[0] + 0.7152 * parts[1] + 0.0722 * parts[2]
    low, high = sorted((luminance(one), luminance(two)))
    return (high + 0.05) / (low + 0.05)


class CssThemeColourTests(SimpleTestCase):
    """Dark mode is a theme of its own: readable text and visible controls, by the WCAG formula."""

    def _themes(self):
        blocks = {theme: dict(pairs) for theme, pairs in _token_blocks().items()}
        return {"light": blocks["light"], "dark": {**blocks["light"], **blocks["dark"]}}

    def test_text_is_readable_on_every_surface_and_on_its_own_tint(self):
        plain = ("ink", "ink-2", "ink-soft", "muted-foreground", "clay-fg", "clay-fg-strong", "success-text", "warn-text", "danger-text", "note-text")
        tinted = {"success-text": "success-soft", "warn-text": "warning-soft", "danger-text": "danger-soft", "clay-fg-strong": "clay-tint"}
        weak = []
        for theme, tokens in self._themes().items():
            for surface in ("paper", "surface", "raised"):
                under = _rgb(tokens[surface])
                pairs = [(name, under, surface) for name in plain]
                pairs += [(name, _over(_rgb(tokens[tint]), under), f"{tint} on {surface}") for name, tint in tinted.items()]
                pairs += [("muted-foreground", _rgb(tokens["muted"]), "muted"), ("ink", _rgb(tokens["fill-1"]), "fill-1"),
                          ("ink", _rgb(tokens["fill-2"]), "fill-2"), ("note-text", _rgb(tokens["note-bg"]), "note-bg")]
                weak += [f"{theme} --{name} on {where}: {_contrast(_rgb(tokens[name]), back):.2f}"
                         for name, back, where in pairs if _contrast(_rgb(tokens[name]), back) < 4.5]
            for fill in ("clay", "clay-strong", "danger-fill"):
                if _contrast((255, 255, 255, 1), _rgb(tokens[fill])) < 4.5:
                    weak.append(f"{theme} white on --{fill}")
        self.assertEqual(sorted(set(weak)), [])

    def test_the_outline_of_a_control_is_visible_in_dark(self):
        tokens = self._themes()["dark"]
        line = _rgb(tokens["line-strong"])
        self.assertEqual([s for s in ("paper", "surface", "raised") if _contrast(line, _rgb(tokens[s])) < 3], [])
        field = re.compile(r"(?:^|[\s>(])(?:input|select|textarea)\b[^\s>]*$|\.(?:form-(?:control|select|input|check-input)|input-group-text"
                           r"|comment-input|contact-search|linked-room-select)$|^:where\(\.app-main\) :where\(input")
        outlined, faint = set(), []
        for path in _first_party(".css"):
            for prelude, body in _rule_blocks(_source(path)):
                prelude = re.sub(r":has\([^)]*\)", "", prelude)  # what an element holds is not what it is
                selectors = [" ".join(part.split()) for part in re.split(r",(?![^(]*\))", prelude)]
                borders = re.findall(r"border(?:-color)?:\s*([^;]+);", body)
                for selector in selectors:
                    if not field.search(selector) or not borders:
                        continue
                    outlined.add(selector)
                    if not re.search(r"var\(--line-strong\)|^(?:0|none|0 !important)$", borders[-1]):
                        faint.append(f"{path.name}: {selector}: {borders[-1]}")
        self.assertLessEqual({".form-control", ".form-select", ".input-group-text", ".form-check-input", ".form-input", ".comment-input",
                              ".contact-search", ".linked-room-select", ".run-payload textarea", ".page .field input", ".page .field select",
                              ':where(.app-main) :where(input:not([type="checkbox"], [type="radio"], [type="range"], [type="file"], '
                              '[type="hidden"]), select, textarea)'}, outlined)
        self.assertEqual(faint, [])

    def test_the_browser_draws_its_own_controls_in_the_theme(self):
        schemes = [re.findall(r"color-scheme:\s*(\w+);", body) for _prelude, body in _rule_blocks(_source(TOKENS))]
        self.assertEqual(schemes, [["light"], ["dark"]])

    def test_bootstrap_follows_the_theme_on_every_themed_page(self):
        pages = [path for path in TEMPLATES if "js/theme.js" in _source(path) and "bootstrap.min.css" in _source(path)]
        self.assertGreaterEqual(len(pages), 3)
        for path in pages:
            links = _stylesheet_links(_source(path))
            at = next(i for i, link in enumerate(links) if "bootstrap.min.css" in link)
            self.assertIn("css/bootstrap-theme.css", links[at + 1], f"{_rel(path)}: must follow Bootstrap directly")
        rules = {}
        for prelude, body in _rule_blocks(_source(BOOTSTRAP_THEME)):
            rules.setdefault(prelude.strip(), {}).update(re.findall(r"([\w-]+):\s*([^;]+);", body))
        for selector, name, value in (
                (":root", "--bs-body-bg", "var(--paper)"), (":root", "--bs-body-color", "var(--ink)"), (":root", "--bs-link-color", "var(--clay-fg)"),
                (":root", "--bs-secondary-color", "var(--ink-soft)"), (":root", "--bs-border-color", "var(--line)"),
                (".modal", "--bs-modal-bg", "var(--raised)"), (".dropdown-menu", "--bs-dropdown-bg", "var(--raised)"),
                (".table", "--bs-table-bg", "transparent"), (".btn-light", "--bs-btn-bg", "var(--fill-1)"),
                (".bg-light", "background-color", "var(--fill-1) !important"), (".text-dark", "color", "var(--ink) !important"),
                (".text-secondary", "color", "var(--ink-soft) !important"), (".text-success", "color", "var(--success-text) !important"),
                (".text-warning", "color", "var(--warn-text) !important"), (".text-danger", "color", "var(--danger-text) !important"),
                (".btn-outline-primary:is(:hover, :focus-visible, :active) .text-muted", "color", "inherit !important")):
            self.assertEqual(rules.get(selector, {}).get(name), value, f"{selector} {name}")

    def test_these_stylesheets_take_every_colour_from_the_tokens(self):
        """The rest join as they are rebuilt. Only white on a filled colour and the black veil over a photo stay raw."""
        names = ["ai-assistant", "bootstrap-theme", "message-actions", *sorted(path.stem for path in CSS_DIR.glob("page*.css"))]
        self.assertGreaterEqual(len(names), 10)
        raw = {}
        for name in names:
            found = re.findall(r"#[0-9a-fA-F]{3,8}\b|(?:rgb|hsl)a?\(\s*[\d.][^)]*\)|(?<=[\s:])(?:white|black)(?=[;\s])", _source(CSS_DIR / f"{name}.css"))
            if left := sorted(set(found) - {"#fff", "white"}):
                raw[name] = left
        self.assertEqual(raw, {"page-settings": ["rgba(0, 0, 0, 0.4)"]})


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
                if path == BOOTSTRAP_THEME and name.startswith("bs-"):
                    continue  # Bootstrap's own variables, pointed at our tokens there and nowhere else
                offenders.append(f"{_rel(path)} defines --{name}")
        for path in _stylesheet_templates():
            for name in _custom_property_definitions(_source(path)):
                if name in token_names or name.startswith("bs-"):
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
        needing = {path for path in TEMPLATES if needs.search(_source(path))}
        # A part that needs the theme makes every page that includes it need the theme.
        parts = {path for path in needing if not re.search(r"<head[\s>]", _source(path))}
        for part in parts:
            users = {path for path in TEMPLATES if f'include "{_template_name(part)}"' in _source(path)}
            self.assertTrue(users, f"{_rel(part)} is on no page")
            needing |= users
        pages = sorted(needing - parts)
        self.assertGreaterEqual({_rel(path) for path in pages}, {
            "Backend/users/templates/users/base_page.html",
            "Backend/users/templates/users/login.html",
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
