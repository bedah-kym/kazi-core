"""Where a text may be cut, so that no part of an email address or a phone number is left (#636).

``ann@example.com`` cut to ``ann@example.co`` still looks real, and nothing in it says that it is not.
"""
from __future__ import annotations

import re
from typing import Callable, Iterator, Tuple

from orchestration.security_policy import _PII_EMAIL_RE, _PII_PHONE_RE

# An address is at most 254 characters, so a longer one is not looked for.
_NEAR = 320
# Numbers that the rule for phone numbers does not know, long plain ones, and the mark of a hidden value.
# More digits than 32 are no number that somebody uses, so they are cut like any text.
_WHOLE = (_PII_EMAIL_RE, _PII_PHONE_RE,
          re.compile(r"\+\d[\d ().-]{4,22}\d|(?<!\d)\d{5,32}(?!\d)|\[REDACTED [A-Z ]+\]"))


def _across(text: str, at: int) -> Iterator[Tuple[int, int]]:
    """Each address or number that a cut at ``at`` would split."""
    base = max(0, at - _NEAR)
    near = text[base:at + _NEAR]
    for pattern in _WHOLE:
        for found in pattern.finditer(near):
            if base + found.start() < at < base + found.end():
                yield base + found.start(), base + found.end()


def end_before(text: str, at: int) -> int:
    """Where to end the first part of ``text``: at ``at``, or before the address or number that stands there."""
    at = cut = max(0, min(at, len(text)))
    nearest = None
    while starts := [start for start, _ in _across(text, at)]:
        at = min(starts)
        nearest = at if nearest is None else nearest
        if cut - at >= _NEAR:  # a long row of numbers, each of which could also begin inside the one before it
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
    hidden = hide(text[:4 * limit])
    if len(text) > 4 * limit:  # what stands at the end of the part that was read may be half a key
        hidden = hidden[:max(0, len(hidden) - limit)]
    return hidden[:end_before(hidden, limit)]


def one_line(text: str, limit: int) -> str:
    """``text`` on one line of at most ``limit`` characters."""
    line = " ".join(text.split())
    return line if len(line) <= limit else line[:end_before(line, limit - 1)] + "…"
