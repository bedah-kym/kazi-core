"""Where a text may be cut, so that no part of an email address or a phone number is left (#636).

``ann@example.com`` cut to ``ann@example.co`` still looks real, and nothing in it says that it is not.
"""
from __future__ import annotations

import re
from typing import Callable, Iterator, Tuple

from orchestration.secret_fields import with_real_line_breaks
from orchestration.security_policy import _PII_EMAIL_RE, _PII_PHONE_RE

# An address is at most 254 characters, so a longer one is not looked for.
_NEAR = 320
_ENDS_A_NUMBER = re.compile(r"[^\d\s().+-]")
# What is kept whole, each with the characters that it cannot hold. First addresses and phone numbers, then numbers that
# the rule for those does not know, long plain ones, and the mark of a hidden value. More digits than 32 are no number
# that somebody uses, so they are cut like any text.
_WHOLE = (
    (_PII_EMAIL_RE, re.compile(r"[^\w.+@-]")),
    (_PII_PHONE_RE, _ENDS_A_NUMBER),
    (re.compile(r"\+\d[\d ().-]{4,22}\d|(?<!\d)\d{5,32}(?!\d)"), _ENDS_A_NUMBER),
    (re.compile(r"\[REDACTED [A-Z ]+\]"), re.compile(r"[^A-Z \[]")),
)
# What a login has and a plain word has not.
_LOGIN_SIGN = re.compile(r"[:/=]|%3a", re.IGNORECASE)


def _behind_the_last(pattern: re.Pattern, text: str, at: int) -> int:
    """Where the last find of ``pattern`` before ``at`` ends, or the start of the text."""
    while at > 0:
        block, last = max(0, at - _NEAR), None
        for last in pattern.finditer(text, block, at):
            pass
        if last:
            return last.end()
        at = block
    return 0


def _across(text: str, at: int) -> Iterator[Tuple[int, int]]:
    """Each address or number that a cut at ``at`` would split."""
    for pattern, not_in_it in _WHOLE:
        # In a list of numbers the search must not begin inside one: it would then take the end of it and the start of
        # the next for a number.
        base = _behind_the_last(not_in_it, text, max(0, at - _NEAR))
        for found in pattern.finditer(text, base, at + _NEAR):
            if found.start() < at < found.end():
                yield found.span()


def end_before(text: str, at: int) -> int:
    """Where to end the first part of ``text``: at ``at``, or before the address or number that stands there."""
    at = cut = max(0, min(at, len(text)))
    nearest = None
    while starts := [start for start, _ in _across(text, at)]:
        at = min(starts)
        nearest = at if nearest is None else nearest
        if cut - at >= _NEAR:  # a long row of addresses and numbers, each of which holds a part of the next
            return nearest
    return at


def start_after(text: str, at: int) -> int:
    """Where to start the last part of ``text``: at ``at``, or behind the address or number that stands there."""
    at = cut = max(0, min(at, len(text)))
    nearest = None
    while ends := [end for _, end in _across(text, at)]:
        at = max(ends)
        nearest = at if nearest is None else nearest
        if at - cut >= _NEAR:
            return nearest
    return at


def hidden_head(text: str, limit: int, hide: Callable[[str], str]) -> str:
    """The first ``limit`` characters of ``text`` after ``hide``, which sees more than is kept.

    A key that the cut would split is hidden as a whole first: its first half alone may not look like a key.
    """
    read = text[:4 * limit]
    whole = _without_half_a_login(read) if len(text) > len(read) else read
    hidden = hide(whole)
    if len(text) > len(read) == len(whole):  # what stands at the end of the part that was read may be half a key
        hidden = hidden[:max(0, len(hidden) - limit)]
    return hidden[:end_before(hidden, limit)]


def _without_half_a_login(read: str) -> str:
    """``read`` without its last word, when that may be a login whose ``@`` comes only behind the end."""
    flat = with_real_line_breaks(read)
    start = max(flat.rfind(mark) for mark in ' \t\n\r"') + 1  # an apostrophe can be part of a password
    return read[:start] if _LOGIN_SIGN.search(flat, start) else read


def one_line(text: str, limit: int) -> str:
    """``text`` on one line of at most ``limit`` characters."""
    line = " ".join(text.split())
    return line if len(line) <= limit else line[:end_before(line, limit - 1)] + "…"
