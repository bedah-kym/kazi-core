"""Who may read an email address or a phone number in what Kazi writes (#632).

Alone with Kazi, the person who asks reads them. In a room with other people they stay hidden, and Kazi names the person.
Passwords, keys and other secrets are hidden everywhere.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Tuple

from asgiref.sync import sync_to_async

from orchestration.ask_first import who_else_reads
from orchestration.security_policy import (
    _PII_EMAIL_RE,
    _SECRET,
    _SECRET_RULES,
    _GroupRedactingPattern,
    _redact,
    redact_sensitive_text,
)

_LABEL = re.compile(
    r"(?i)(?<![\w.+-])(?:mailto|e-?mail|mail|to|from|cc|bcc|reply-to|contact|address):[*_|<(\[\\\"'`]{0,4}\Z"
)
# The next value of JSON written without spaces.
_NEXT_VALUE = re.compile(r"[\"'`][:,]\[?\\*[\"'`]")
_OPENING = "([{<*_|\"'`"


class _Logins(_GroupRedactingPattern):
    """Finds ``name:password@host`` and ``https://token@host``, which only the rule for email addresses hides otherwise.

    It starts from what that rule finds and looks at what stands before it in the same word. A colon there makes it a
    login, unless it ends a label such as ``To:``. There is no limit on the length, so a long password is found too.
    """

    def __init__(self) -> None:
        super().__init__(_PII_EMAIL_RE, "")

    def spans(self, text: str) -> List[Tuple[int, int]]:
        return [span for word in re.finditer(r"\S+", text) if "@" in word.group() for span in self._in_word(text, *word.span())]

    def _in_word(self, text: str, start: int, stop: int) -> List[Tuple[int, int]]:
        found, at, login = [], start, False
        for address in self._pattern.finditer(text, start, stop):
            before = text[at:address.start()]
            for value in _NEXT_VALUE.finditer(before):
                start, login = at + value.end(), False
            before = before[max(start - at, 0):]
            if label := _LABEL.search(before[-40:]):
                before = before[:len(before) - len(label.group())]
            ahead, scheme, rest = before.rpartition("://")
            login = login or ":" in rest or ":" in ahead.replace("://", "") or bool(scheme and not re.search(r"[/?#]", rest))
            login = login or _SECRET[-7:] in before  # a rule before this one hid a part of it, such as the p of p@ss
            login = login or "%3a" in text[max(start, at):address.start() + 2].lower()  # a colon as links write it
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
