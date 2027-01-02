"""Who may read an email address or a phone number in what Kazi writes (#632).

Alone with Kazi, the person who asks reads them. In a room with other people they stay hidden, and Kazi names the person.
Passwords, keys and other secrets are hidden everywhere.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Tuple

from asgiref.sync import sync_to_async

from orchestration.ask_first import who_else_reads
from orchestration.secret_fields import with_real_line_breaks
from orchestration.security_policy import (
    _PII_EMAIL_RE,
    _SECRET,
    _SECRET_RULES,
    _GroupRedactingPattern,
    _redact,
    redact_sensitive_text,
)

_LABEL = re.compile(
    r"(?i)(?<![\w.+-])(?:mailto|e-?mail|mail|to|from|cc|bcc|reply-to|contact|address)[*_]{0,2}:[*_|<(\[\\\"'`]{0,4}\Z"
)
# The next value of JSON written without spaces.
_NEXT_VALUE = re.compile(r"[\"'`][:,]\[?\\*[\"'`]")
# The next column of a table, after one that holds a whole web address and nothing else. Nothing tells such a row from
# ``https://site,token@host``, which no program writes, so that is read as a row too.
_NEXT_COLUMN = re.compile(r"(?i)(?:\A|,)https?://(?:[a-z0-9-]+\.)+[a-z]{2,},")
_KEY = re.compile(r"(?<![\w.-])[\w.-]+=")
_SECRET_KEY = re.compile(r"(?i)pass|pwd|pw=|secret|token|key")
_OPENING = "([{<*_|\"'`"


def _opens_a_login(before: str) -> bool:
    """Whether ``before``, which stands in front of an address in the same word, makes a login of it."""
    if label := _LABEL.search(before[-40:]):
        before = before[:len(before) - len(label.group())]
    ahead, scheme, rest = before.rpartition("://")
    ahead = ahead.replace("://", "")
    if ":" in rest or ":" in ahead or "/" in ahead:
        return True
    if scheme:  # Without a path, or with a first part that is no site, what follows is a token.
        path = re.search(r"[/?#]", rest)
        if not path or "." not in rest[:path.start()]:
            return True
    elif "/" in rest and rest != "/":  # ``name/password@host``
        return True
    # The second: a rule before this one hid a part of it, such as the p of p@ss.
    return any(_SECRET_KEY.search(key.group()) for key in _KEY.finditer(before)) or _SECRET[-7:] in before


class _Logins(_GroupRedactingPattern):
    """Finds ``name:password@host``, ``name/password@host`` and ``https://token@host``.

    Otherwise only the rule for email addresses hides these. This starts from what that rule finds and looks at what
    stands before it in the same word. There is no limit on the length, so a long password is found too.
    """

    def __init__(self) -> None:
        super().__init__(_PII_EMAIL_RE, "")

    def spans(self, text: str) -> List[Tuple[int, int]]:
        # In the JSON of a tool's answer a line break is written out. It ends a word as a real one does. Nothing tells
        # ``\n`` inside a password from that, so there too it ends the word.
        flat = with_real_line_breaks(text)
        return [span for word in re.finditer(r"\S+", flat) if "@" in word.group() for span in self._in_word(flat, *word.span())]

    def _in_word(self, text: str, start: int, stop: int) -> List[Tuple[int, int]]:
        found, at, login = [], start, False
        for address in self._pattern.finditer(text, start, stop):
            between = text[at:address.start()]
            for value in sorted([*_NEXT_VALUE.finditer(between), *_NEXT_COLUMN.finditer(between)], key=lambda found: found.end()):
                start, login = at + value.end(), False
            at = max(start, at)
            login = login or _opens_a_login(text[at:address.start()])
            login = login or "%3a" in text[at:address.start() + 2].lower()  # a colon as links write it
            at = address.end()
            if login and found and found[-1][0] == start:
                found[-1] = (start, at)
            elif login:
                found.append((start, at))
        return [(begin + len(text[begin:end]) - len(text[begin:end].lstrip(_OPENING)), end) for begin, end in found]


_RULES = [*_SECRET_RULES, (_Logins(), _SECRET)]
NAMES_NOTE = (
    "[Harness: other people can read this room. In your reply, and in a voice note, call people by their name and leave "
    "out email addresses and phone numbers: they are hidden there. Without a name, say \"the address you gave\". "
    "A tool that sends still needs the real address.]"
)


def hide_secrets(text: Any) -> str:
    """Hide passwords, keys and logins. Addresses and phone numbers stay."""
    return _redact(text, _RULES)


def how_to_hide_from(viewer_id: Any, room_id: Any) -> Callable[[Any], str]:
    """What hides the lines under Kazi's replies from a person who opens the room. The people are read here."""
    alone = viewer_id and room_id and not who_else_reads({"user_id": viewer_id, "room_id": room_id})
    return hide_secrets if alone else redact_sensitive_text


async def how_to_hide(context: Dict[str, Any]) -> Tuple[Callable[[Any], str], str]:
    """What hides Kazi's words in this room, and the line that tells the model about it (empty when there is none).

    A chat turn has read the room already and says so in ``alone_in_room``. Without that the people are read here,
    and what cannot be read counts as a room with other people.
    """
    if not (context.get("user_id") and context.get("room_id")):
        return redact_sensitive_text, ""
    alone = context.get("alone_in_room")
    if alone is None:
        alone = not await sync_to_async(who_else_reads)(context)
    if not alone:
        return redact_sensitive_text, NAMES_NOTE
    return hide_secrets, ""
