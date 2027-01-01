"""What Kazi hides or shortens for the model never stands in for the real value (#613).

A tool result, and the record of an earlier call, show a mark where an address, a number or a secret was.
The record also shows one where a long text was cut. A model may copy the mark into a new call. The loop refuses such a call.
"""
from __future__ import annotations

import json
from typing import Any, List

from orchestration.effects import entry_of
from orchestration.security_policy import _EMAIL, _PHONE, _SECRET
from orchestration.tool_record import SHORTENED_MARK

MARKS = tuple(mark.strip(" .").lower() for mark in (_SECRET, _EMAIL, _PHONE, SHORTENED_MARK))
COPIED_MARK_REASON = (
    "Not run: a value in this call is only the mark for something hidden or shortened in what you were shown. "
    "The person's own messages show the real value: use it from there, or look the contact up. "
    "Only if it is in neither, ask for it or leave it out."
)
IN_THE_RECORD = "[A hidden or shortened part of this call's input is only a mark in the record. Never copy it into a call.]"
# The loop's own tools that save nothing. They have no entry in a catalog.
_LOOP_READS = frozenset({"list_skills", "load_skill", "request_more_budget"})


def marks_in(given: Any) -> List[str]:
    text = given if isinstance(given, str) else json.dumps(given, ensure_ascii=False, default=str)
    return [mark for mark in MARKS if mark in text.lower()]


def copies_a_mark(name: str, given: Any, said: Any) -> bool:
    """Whether a call that can save or send holds a mark that the person did not write in this message (``said``)."""
    if name in _LOOP_READS or entry_of(name).get("mutates_state") is False:
        return False
    written = marks_in(str(said or ""))
    return any(mark not in written for mark in marks_in(given))
