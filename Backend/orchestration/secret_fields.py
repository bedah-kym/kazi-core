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
# things, so it needs a value that looks random. "pass" is a plain word as well: see ``_follows_pass``.
_FIELD_RE = re.compile(
    rf"(?:(?<![A-Za-z0-9])(?i:(?:{NAMES})|(?P<token>token)|(?P<word>pass))"
    rf"|(?<=[a-z0-9])(?:(?:{_CAMEL})|(?P<camel_token>Token)|(?P<camel_word>Pass)))"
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
    r"|\\*\[REDACTED\b"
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
# low_pass, first-pass, tests_pass: no login. Every other name before "pass" makes one: DB_PASS, smtp-pass.
_NAME_BEFORE_RE = re.compile(r"[A-Za-z0-9_-]{1,40}\Z")
_NO_LOGIN_RE = re.compile(
    r"(?i)(?:\A|[_-]|(?-i:(?<=[a-z0-9])(?=[A-Z])))(?:low|high|band|all|by|day|boarding|first|second|third|last|next|final|one|two"
    r"|multi|single|tests?|num|n|no|total|count|is|has|render|shadow|depth|smoke|visitor|bus|ski|hall|gate|season|travel)[_-]?\Z"
)
_CURRENCY = r"(?:[$\u20ac\u00a3]|(?:ksh|kes|usd|eur|gbp)\.?)?"
_UNIT = r"(?:%|ms|s|secs?|mins?|m|hrs?|h|days?|x|k|km|cm|mm|m?c?g|kg|m?l|[kmgt]b|am|pm|st|nd|rd|th|k?hz|db)?"
# A count, a time, a price, a dose, a version or a result: "pass: 12/14", "pass: 95%", "pass: yes". The next field may follow
# in the same word: "pass=12,fail=3".
_COUNT_OR_RESULT_RE = re.compile(
    rf"(?i)(?:(?P<amount>[~<>]{{0,2}}v?{_CURRENCY}[0-9]{{1,5}}{_UNIT}(?:[.,:/\u2013\u2014-]{_CURRENCY}[0-9]+{_UNIT})*)"
    r"(?:/(?:person|head|seat|adult|child|dose|visit|night|day|week|month|year|hour|min|kg|km|h|d|s))?"
    r"|yes|no|ok|okay|all|none|pass(?:ed)?|fail(?:ed)?|skip(?:ped)?|pending|n/a)"
    r"(?:[,;&][\"']?[a-z_][\w-]*[\"']?[=:].*|[.,;:!?)]*)\Z"
)
# "PASS: tests/test_login.py::test_a1", as a test run prints it.
_TEST_NAME_RE = re.compile(r"(?:[Tt]est|Fuzz|Benchmark|Example)(?:_|[A-Z])|\S*(?:::|[Tt]ests?/|/\S*\.[a-z]{1,5}\b)")
# Code: "Pass::run()", "Pass => Color::Green", "pass = new Login()".
_CODE_WORD_RE = re.compile(r"(?:new|await|async|not|function|lambda)\Z")
_CODE_PATH_RE = re.compile(r"[A-Za-z_]\w*::[A-Za-z_]")
_LOOKS_RANDOM_RE = re.compile(r"(?=\S*(?:[0-9]|[@#$%^&!+=]\S))\S{6,}\Z")
# An address, a phone number, a ticket, a file, two names or a term like SARS-CoV-2 is known by its own shape.
_KNOWN_SHAPE_RE = re.compile(
    r"https?:|[\w.+-]+@[\w-]+\.[\w.-]+\Z|[+0][0-9]{8,13}\Z|[A-Z]+-[0-9]+\Z"
    r"|[A-Z]{2,}-[A-Za-z]+-[0-9]\Z|[A-Z][a-z]+&[A-Z][a-z]+\Z"
    r"|[\w./-]+\.(?:py|jsx?|tsx?|rs|go|java|rb|c|h|cpp|cs|md|txt|json|ya?ml|toml|html?|css|sh|sql|pdf|docx?|xlsx?|csv|png|jpe?g|log)"
    r"(?::[0-9]+){0,2}\Z"
)
# What stands before a colon and is no login name: "mailto:ann@...", "npm:react@latest".
_LABELS = r"(?i:mailto|e-?mail|mail|to|from|cc|bcc|reply-to|contact|address|sips?|xmpp|acct|npm|pkg|yarn)"
_PACKAGE = r"workspace:[\w.-]{1,100}@\*|patch:[\w.-]{1,100}@npm:"
_NAME_AND_PASSWORD = rf"(?:(?<![\w.+@%/:-])|(?<=//))(?!{_LABELS}:|{_PACKAGE})[A-Za-z_][\w.+-]{{0,99}}:(?P<value>[^\s@/?#\"'`<>\\]{{3,200}})@"
# A value after an ``open`` quote goes on to the quote that closes it; the rule only finds its start.
_LINE_RULES = tuple(re.compile(rule) for rule in (
    r"(?i)\bauthorization\\*[\"']?[ \t]*[:=][ \t]*\\*[\"']?"
    r"(?P<value>(?:basic|bearer|token|apikey|negotiate)[ \t]+(?![$<{])[^\s\"'\\]+|digest[ \t]+[^\n]+)",
    # Not after a flag without quotes: the last rule knows where that header ends.
    r"(?i)(?:(?<![\w-])(?P<flag>-H|--header)[ \t=]*(?=cookie:[ \t]*[^\s=:;\"'\\]{1,100}=)|\b)"
    r"cookie\\*[\"']?[ \t]*:[ \t]*\\*[\"']?(?P<value>(?(flag)|[^\s=:;\"'\\]{1,100}=[^\"'\n\\]*))",
    rf"(?i)<(?:{NAMES}|token|(?P<word>pass))>(?P<value>[^<\n]+)</",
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
    # "pass" has rules of its own here: what follows it can be the next name, which the rules above have to see.
    r"(?i)(?<![\w-])--(?:[a-z]+-)*(?P<word>pass)[ \t]+(?P<open>\\*[\"'])(?P<value>[^\n])",
    r"(?i)(?<![\w-])--(?:[a-z]+-)*(?P<word>pass)[ \t]+(?P<value>(?!-)(?=\S*(?-i:[0-9A-Z]))[^\s\"'\\]+)",
    r"(?i)(?<![A-Za-z0-9])(?P<said>pass)(?:\*{1,2}:|:\*{1,2})[ \t]*[\"'`]?(?P<value>[^\s\"'`\\]+)",
    # "User: kim, pass: letmein", on one line or two: the name before it makes a login of any word.
    r"(?i)(?<![A-Za-z0-9])(?:user(?:[ _-]?name)?|login)\*{0,2}[ \t]*[:=]\*{0,2}[ \t]*[^\s,;]{1,100}[\s,;/|*-]{1,8}(?:and[ \t]+)?"
    r"(?P<word>pass)\*{0,2}[ \t]*:\*{0,2}[ \t]+[\"'`]?(?P<value>[^\s\"'`\\]*[^\s\"'`\\.,;:!?)*])",
    # "name:password@" without a full host. With one it reads as an address, and ``reply_addresses`` knows that login.
    _NAME_AND_PASSWORD
    + r"(?=\.{2}|\u2026|[\"'`)\]}<\[{*$]|localhost\b|(?!sha[0-9]+:)[A-Za-z][\w-]*(?::[0-9]|/))",
    # Then "Lunch:noon@Java" looks the same, so the password has to look like one.
    rf"(?P<said>){_NAME_AND_PASSWORD}(?!sha[0-9]+:|v?[0-9]|[\w-]+\.\w)",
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
            if start < end and not _NO_VALUE_RE.match(flat, start, end) and _fits_line(match, flat[start:end]):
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
        match.end() == len(field) and (isinstance(value, str) and not _ends_in_pass(match) or _fits_name(match, text))
        for match in _FIELD_RE.finditer(field)
    )


def _ends_in_pass(field: re.Match) -> bool:
    return bool(field["word"] or field["camel_word"])


def _looks_random(value: str) -> bool:
    value = value.strip("\"'`*").rstrip(".,;:!?)")
    return bool(_LOOKS_RANDOM_RE.match(value)) and not (_COUNT_OR_RESULT_RE.match(value) or _KNOWN_SHAPE_RE.match(value))


def _is_count(value: str, login: bool = False) -> bool:
    """Whether ``value`` is a count or a result. Where a ``login`` is certain, a longer number is the password: 1234, 12-34-56."""
    found = _COUNT_OR_RESULT_RE.match(value)
    if not found or not login:
        return bool(found)
    amount = found["amount"] or ""
    in_parts = re.search(r"[.,:/\u2013\u2014-]", amount)
    return sum(map(str.isdigit, amount)) < (6 if in_parts else 4)


def _follows_pass(field: re.Match, value: str) -> bool:
    """Whether ``value`` is a password, and not what follows the plain word "pass".

    After ``pass: `` only a value that looks random counts: nothing tells "Boarding pass: attached" from a password
    that is a plain word. Only what stands in the same word as the name is used, because a reply that is still being
    written has shown the words before it already.
    """
    name = _NAME_BEFORE_RE.search(field.string, max(0, field.start() - 40), field.start())
    longer = bool(name and name[0].strip("_-"))
    assigned = "=" in field[0]
    sure = longer and not _NO_LOGIN_RE.search(name[0])
    # DB_PASS=..., as an env file writes it.
    in_env = longer and assigned and field["word"] == "PASS" and name[0].isupper()
    if sure and in_env:
        return True
    if not field["open"] and (_CODE_WORD_RE.match(value) or field[0][-1] + value[:1] == "::"):
        return False
    if sure or in_env:
        return not _is_count(value, login=True)
    if not field["open"] and _CODE_PATH_RE.match(value):
        return False
    if _is_count(value) or field["word"] == "PASS" and not assigned and _TEST_NAME_RE.match(value):
        return False
    if longer:
        return _looks_random(value)
    return assigned or bool(field["key_quote"] or field["open"]) or not field[0][-1].isspace() or _looks_random(value)


def _fits_line(found: re.Match, value: str) -> bool:
    groups = found.groupdict()
    if groups.get("said") is not None:
        return _looks_random(value)
    if not groups.get("word"):
        return True
    at = found.start("word")
    return not _is_count(value, login=not _NO_LOGIN_RE.search(found.string, max(0, at - 40), at))


def _fits_name(field: re.Match, value: str) -> bool:
    if _ends_in_pass(field):
        return _follows_pass(field, value)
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
            # "pass:one,password:two" is one word: the field after it is read for itself.
            at = start if _ends_in_pass(field) else end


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
