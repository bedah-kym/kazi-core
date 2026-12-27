"""Find secrets by the name of their field, on top of the fixed key formats (#579).

``find_secrets`` returns places in the text and changes nothing, so its finds can
be joined with those of ``security_policy``. A new rule that can match a space
needs an entry in ``stream_redaction``; the split tests fail without one.
"""
from __future__ import annotations

import re
from typing import Iterator, List, Tuple

Span = Tuple[int, int]

NAMES = (
    r"pass(?:word|wd|phrase)|pwd|pgpassword|(?:client[_-]?)?secret(?:[_-]?(?:access[_-]?)?key(?:[_-]?base)?)?"
    r"|(?:api|private|access|encryption|signing)[ _-]?key|(?:access|auth|refresh)[_-]?token"
)
_CAMEL = (
    r"Pass(?:word|wd|phrase)|(?:Client)?Secret(?:Key)?|(?:Api|API|Private|Access|Encryption|Signing)Key"
    r"|(?:Access|Auth|Refresh)Token"
)
# "The password for the router is ...": the words between the name and the value.
SAID_NAMES = r"pass(?:word|wd|phrase|code)|pwd|(?:api|secret|access)[ _-]?key|token"
_SAID_FOR = r"[ \t]+(?:for|to|on|of)(?:[ \t]+[\w.'\u2019-]{1,30})"
# What a password is like, not what it is.
_SAID_ABOUT = (
    r"(?:https?:|(?:[0-9]+-(?:bit|byte|char|character|digit|letter|word|day|hour|minute|month)s?"
    r"|sha-?[0-9]+|base(?:32|64)[\w-]*)(?![^\s\"'`\\.,;:?)*]))"
)
_SAID_IS = r"[ \t]+(?:is|was)(?:[ \t]+now)?:?"
# ``:-`` and ``:?`` are the default of a shell variable, not a field.
_SEPARATOR = r"[ \t]*(?:=>|:=|=|:(?![-+?]))[ \t]*"
# The end of a longer name counts too: DB_PASSWORD, dbPassword. "token" alone also counts
# things, so it needs a value that looks random.
_FIELD_RE = re.compile(
    rf"(?:(?<![A-Za-z0-9])(?i:(?:{NAMES})|(?P<token>token))|(?<=[a-z0-9])(?:(?:{_CAMEL})|(?P<camel_token>Token)))"
    rf"(?P<key_quote>\\*[\"'])?{_SEPARATOR}(?:(?i:[bfru]{{1,2}}(?=[\"']))?(?P<open>\\*[\"']))?"
)
_BARE_RE = re.compile(r"[^\s\"']+(?:[\"'](?![\s,;:}\])]|\\|\Z)[^\s\"']*)*")
# After a quoted name a value without quotes is a number or code; only the first can be a secret.
_NUMBER_RE = re.compile(r"(?=[^\s,}\]\"']*[0-9])[^\s,}\]\"']+")
# A line break or a tab written out, as it is in packed JSON.
_ESCAPE_RE = re.compile(r"(?<!\\)\\++[nrt]")
_QUOTE_OR_LINE_END = {quote: re.compile(rf"(?<!\\)(\\*+)([{quote}n\n])") for quote in "\"'"}
# All of the value is a place it comes from, or nothing. "$2b$12$..." only starts like a variable.
_NO_VALUE = (
    r"(?:null|none|true|false|undefined|\$\w+|\$\{[^{}]*\}|\$\([^()]*\)|%\w+%|\{[^{}]*\}|<[^<>]*>|[\W_]*)\Z"
    r"|\[REDACTED\b"
)
_NO_VALUE_RE = re.compile(rf"(?i){_NO_VALUE}")
# Without quotes it can also be code.
_NO_BARE_VALUE_RE = re.compile(
    rf"(?i){_NO_VALUE}|(?:null|none|true|false|undefined)\b|\$[({{]|[{{\[<]"
    r"|(?:self|cls|settings|config|os|args|kwargs|request|process|env|secrets)[.\[]|[a-z_][\w.]*\("
)
# Fields that hold a secret only when they are unpacked; in text their line rule finds it.
_HEADER_RE = re.compile(r"(?i)(?:authorization|cookie)\Z")
# "token" is judged by the start of its value, so a long text of them costs little.
_TOKEN_LOOK = 200
# A value after an ``open`` quote goes on to the quote that closes it; the rule only finds its start.
_LINE_RULES = tuple(re.compile(rule) for rule in (
    r"(?i)\bauthorization\\*[\"']?[ \t]*[:=][ \t]*\\*[\"']?"
    r"(?P<value>(?:basic|bearer|token|apikey|negotiate)[ \t]+(?![$<{])[^\s\"'\\]+|digest[ \t]+[^\n]+)",
    # Not after a flag without quotes: the last rule knows where that header ends.
    r"(?i)(?:(?<![\w-])(?P<flag>-H|--header)[ \t=]*(?=cookie:[ \t]*[^\s=:;\"'\\]{1,100}=)|\b)"
    r"cookie\\*[\"']?[ \t]*:[ \t]*\\*[\"']?(?P<value>(?(flag)|[^\s=:;\"'\\]{1,100}=[^\"'\n\\]*))",
    rf"(?i)<(?:{NAMES}|token)>(?P<value>[^<\n]+)</",
    rf"(?i)(?<![\w-])--(?:[a-z]+-)*(?:{NAMES}|token)[ \t]+(?P<open>\\*[\"'])(?P<value>[^\n])",
    rf"(?i)(?<![\w-])--(?:[a-z]+-)*(?:{NAMES}|token)[ \t]+(?P<value>(?!-)(?=\S*(?-i:[0-9A-Z]))[^\s\"'\\]+)",
    # ``-u 1000:1000`` and ``-u root:root`` are a user and a group, ``-u web:/srv`` is a place.
    r"(?<![\w-])(?:-u|--user)[ \t=]*(?P<open>\\*[\"'])?\\*(?P<user>[\w.@+-]{1,100}):(?P<value>(?!/|(?:[0-9]+|(?P=user))"
    r"(?(open)(?P=open)|(?![^\s\"'\\])))(?(open)[^\n]|[^\s\"'\\]+))",
    r"(?i)[?&](?:token|key|sig|signature|x-amz-signature|x-goog-signature)="
    r"(?P<value>(?=[^\s&?\"']*[0-9])[^\s&?\"'<>\\]{10,})",
    # In a sentence only a word with a digit or a sign inside: "the password is wrong" stays.
    rf"(?i)(?<![A-Za-z0-9_])(?:{SAID_NAMES})(?:{_SAID_FOR}{{1,4}}?)?{_SAID_IS}[ \t]+[\"'`*]{{0,3}}(?!{_SAID_ABOUT})"
    r"(?P<value>(?=[^\s\"'`\\]*(?:[0-9]|[@#$%^&!+=][^\s\"'`\\]))[^\s\"'`\\]{5,}[^\s\"'`\\.,;:?)*])",
    rf"(?i)(?<![A-Za-z0-9])(?:{NAMES})(?:\*{{1,2}}:|:\*{{1,2}})[ \t]*[\"'`]?(?P<value>[^\s\"'`\\]+)",
    # Without quotes the shell ends the header, and the rest of the command stays.
    r"(?i)(?<![\w-])(?:-H|--header)[ \t=]*cookie:[ \t]*(?P<value>[^\s=:;\"'\\]{1,100}=[^\s;\"'\\]*)",
))


def with_real_line_breaks(text: str) -> str:
    """``text`` with each written-out line break or tab as a real one. Every other character keeps its place."""
    return _ESCAPE_RE.sub(lambda m: " " * (len(m[0]) - 1) + ("\t" if m[0][-1] == "t" else "\n"), text)


def find_secrets(text: str, flat: str) -> List[Span]:
    """Where the values of secret fields are. ``flat`` is ``with_real_line_breaks(text)``."""
    found = list(_field_values(text, flat))
    for rule in _LINE_RULES:
        for match in rule.finditer(flat):
            start, end = match.span("value")
            if "open" in rule.groupindex and match["open"]:
                end = _quoted_end(text, start, match["open"])
            if start < end and not _NO_VALUE_RE.match(flat, start, end):
                found.append((start, end))
    return found


def is_secret_field(name: str, value: object) -> bool:
    """Whether a field that is already unpacked holds a secret.

    There is no code in it, so any text counts. A number under ``token`` is mostly a count.
    """
    text = str(value)
    if not text:
        return False
    field = f"{name}="
    return bool(_HEADER_RE.search(name)) or any(
        match.end() == len(field) and (isinstance(value, str) or _fits_name(match, text))
        for match in _FIELD_RE.finditer(field)
    )


def _fits_name(field: re.Match, value: str) -> bool:
    if field["token"] or field["camel_token"]:
        start = value[:_TOKEN_LOOK]
        return len(value) >= 10 and bool(re.search(r"\d", start)) and not re.search(r"\s", start)
    return True


def _field_values(text: str, flat: str) -> Iterator[Span]:
    at = bare_end = 0
    while field := _FIELD_RE.search(flat, at):
        start = at = field.end()
        if field["open"]:
            end = _quoted_end(text, start, field["open"])
        elif field["key_quote"]:
            number = _NUMBER_RE.match(flat, start)
            end = number.end() if number else start
        else:
            # A field inside a value that was refused ends where that value does: never read it twice.
            if start >= bare_end:
                bare_end = _bare_end(flat, start)
            end = bare_end
        no_value = (_NO_VALUE_RE if field["open"] else _NO_BARE_VALUE_RE).match(text, start, end)
        if start < end and not no_value and _fits_name(field, text[start:min(end, start + _TOKEN_LOOK)]):
            yield start, end
            at = end


def _bare_end(flat: str, start: int) -> int:
    bare = _BARE_RE.match(flat, start)
    return start + len(bare[0].rstrip(",;)")) if bare else start


def _quoted_end(text: str, at: int, quote: str) -> int:
    """Where a quoted value ends: at its own quote, or with its line if that never comes."""
    depth = len(quote) - 1
    while found := _QUOTE_OR_LINE_END[quote[-1]].search(text, at):
        slashes, mark = len(found[1]), found[2]
        if mark == "\n" or mark == "n" and 0 < slashes <= (depth + 1) // 2:
            return found.start()
        # A quote with fewer backslashes closes a text around this one.
        if mark == quote[-1] and slashes <= depth:
            return found.start()
        at = found.end()
    return len(text)
