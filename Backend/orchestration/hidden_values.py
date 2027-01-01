"""What Kazi hides or shortens for the model never stands in for the real value (#613).

What the model reads has a mark where an address, a number or a secret was, and where a long text was cut.
A model may copy the mark into a new call. The loop refuses such a call.
"""
from __future__ import annotations

import json
from typing import Any, Iterator, List, Tuple

from orchestration.effects import entry_of
from orchestration.security_policy import _EMAIL, _PHONE, _SECRET

TRIMMED_MESSAGE = "[... middle of this message trimmed for length ...]"
# A long input and a long result are cut with different words, but both start like this.
_SHORTENED = "[record shortened:"
MARKS = tuple(mark.lower() for mark in (_SECRET, _EMAIL, _PHONE, _SHORTENED, TRIMMED_MESSAGE))
# Where something goes, or who it is about. A mark there is never what the person meant.
_ADDRESSES = frozenset({"to", "cc", "bcc", "from", "reply_to", "recipient", "recipients", "email", "payer_email",
                        "phone", "phone_number", "chat_id"})
COPIED_MARK_REASON = (
    "Not run: a value in this call is only the mark for something hidden or shortened in what you were shown. "
    "The person's own messages show the real value: use it from there, or look the contact up. "
    "Get a shortened text again from where it came. If that does not work, ask for it or leave it out."
)
IN_THE_RECORD = "[A hidden or shortened part of this call's input is only a mark in the record. Never copy it into a call.]"
# The loop's own tools that save nothing. They have no entry in a catalog.
_LOOP_READS = frozenset({"list_skills", "load_skill", "request_more_budget"})


def marks_in(given: Any) -> List[str]:
    text = given if isinstance(given, str) else json.dumps(given, ensure_ascii=False, default=str)
    return [mark for mark in MARKS if mark in text.lower()]


def _places(given: Any, key: str = "") -> Iterator[Tuple[str, bool]]:
    """Each mark in an input, and whether it stands in for an address there and not inside a text."""
    if isinstance(given, dict):
        for name, value in given.items():
            yield from ((mark, False) for mark in marks_in(str(name)))
            yield from _places(value, str(name).lower())
    elif isinstance(given, (list, tuple)):
        for value in given:
            yield from _places(value, key)
    else:
        text = str(given)
        for mark in marks_in(text):
            yield mark, key in _ADDRESSES or text.lower().strip(" <>") == mark


def copies_a_mark(name: str, given: Any, said: Any) -> bool:
    """Whether a call that can save or send holds a mark as if it were the value.

    A text may hold one that the person wrote in this message (``said``). An address never may.
    """
    if name in _LOOP_READS or entry_of(name).get("mutates_state") is False:
        return False
    written = marks_in(str(said or ""))
    return any(addressed or mark not in written for mark, addressed in _places(given))
