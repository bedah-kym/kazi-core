"""Why a call asks the person first, beyond what the catalog says of its action (#220).

The loop decides what happens. This module only answers, and what it cannot read counts as a yes.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Set

from asgiref.sync import sync_to_async

from orchestration.action_catalog import get_action_definition, resolve_action_alias
from orchestration.security_policy import _PII_EMAIL_RE, _PII_PHONE_RE

logger = logging.getLogger(__name__)

# Set on a held call by the loop, never by the model: a call it writes holds only an id, a name and an input.
REASON = "ask_reason"
AFTER_UNTRUSTED = "Kazi recently read text it cannot vouch for, such as a web page or a command's output."
_NOTE = "This note may include a contact, and {who}."
# The input that puts new words into the room's notes or memory.
_NOTE_TEXT = {"create_note": "content", "update_note": "content", "archive_note": "reason"}
# What a helper's answer says itself. The same words inside its summary have a backslash before each quote.
_TOOLS_USED = re.compile(r'(?<!\\)"tools_used":\s*\[([^\]]*)\]')
_NEVER_STARTED = re.compile(r'(?<!\\)"harness_refusal":\s*true')


def add_reason(call: Dict[str, Any], why: str) -> None:
    said = call.get(REASON) or ""
    if why not in said:
        call[REASON] = f"{said} {why}".strip()


def _action(name: Any) -> str:
    return resolve_action_alias(str(name or "").strip().lower())


def sends_on_telegram(name: Any) -> bool:
    entry = get_action_definition(_action(name)) or {}
    return entry.get("service") == "telegram" and entry.get("mutates_state") is not False


def _showed_a_contact(name: Any, block: Dict[str, Any]) -> bool:
    if block.get("is_error") and not str(block.get("tool_use_id") or "").startswith("hist-"):
        return False  # it did not run; an earlier turn's call that ran and failed keeps its "hist-" id
    if _action(name) == "delegate_task":
        answer = str(block.get("content") or "")
        used = _TOOLS_USED.findall(answer)
        return any("lookup_contact" in names for names in used) if used else not _NEVER_STARTED.search(answer)
    return _action(name) == "lookup_contact"


def contact_looked_up(messages: Optional[List[Dict[str, Any]]]) -> bool:
    """Whether the model has a contact lookup's answer in front of it, from this turn or an earlier one."""
    names: Dict[Any, Any] = {}
    for message in messages or []:
        content = message.get("content")
        for block in content if isinstance(content, list) else ():
            if block.get("type") == "tool_use":
                names[block.get("id")] = block.get("name")
            elif block.get("type") == "tool_result" and _showed_a_contact(names.get(block.get("tool_use_id")), block):
                return True
    return False


def who_else_reads(context: Dict[str, Any]) -> str:
    """Who can read this room besides the asker; empty when nobody can."""
    from chatbot import room_people

    try:
        people = room_people.people_of(context.get("room_id"))
    except Exception as exc:
        logger.error("The people of room %s could not be read: %s", context.get("room_id"), type(exc).__name__)
        people = []
    if not people:
        return "other people may be able to read it"
    others = sum(person.pk != context.get("user_id") for person in people)
    if not others:
        return ""
    return "1 other person can read it" if others == 1 else f"{others} other people can read it"


def what_people_wrote(messages: Optional[List[Dict[str, Any]]]) -> str:
    """The words of the people in the messages the model reads, without what the tools answered."""
    words: List[str] = []
    for message in messages or []:
        if message.get("role") != "user":
            continue
        content = message.get("content")
        blocks = content if isinstance(content, list) else [{"type": "text", "text": content}]
        words += [str(block.get("text") or "") for block in blocks if block.get("type") == "text"]
    return "\n".join(words)


def _addresses(text: Any) -> Set[str]:
    """The addresses and numbers in a text. A number with a country code keeps its plus."""
    text = str(text or "")
    emails = {found.group().rstrip(".").lower() for found in _PII_EMAIL_RE.finditer(text)}
    return emails | {re.sub(r"[^\d+]", "", found.group()) for found in _PII_PHONE_RE.finditer(text)}


def _same(one: str, other: str) -> bool:
    """Whether both are the same address. A number is the same with and without its country code."""
    if one == other or "@" in one + other or one.startswith("+") == other.startswith("+"):
        return one == other
    whole, local = sorted((one, other))  # a plus sorts before every digit
    return whole.endswith(local.lstrip("0"))


def _not_among(held: Set[str], known: Set[str]) -> Set[str]:
    return {one for one in held if not any(_same(one, other) for other in known)}


def _in_notes_and_contacts(room_id: Any) -> str:
    """What everybody in the room can read there already."""
    from chatbot import room_people
    from chatbot.models import Contact, RoomNote

    notes = RoomNote.objects.filter(room_context__chatroom_id=room_id, is_private=False, is_archived=False)
    # As in what Kazi is told of the room: a contact goes with the person who saved it.
    contacts = Contact.objects.filter(room_id=room_id, user__in=room_people.people_of(room_id)).values_list("email", "phone")
    return "\n".join([*notes.values_list("content", flat=True), *(part for contact in contacts for part in contact)])


def _with_a_new_address(notes: List[Dict[str, Any]], wrote: str, context: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The notes that hold an address which not everybody in the room can read yet (#636)."""
    written = _addresses(wrote)
    held = [(tc, _not_among(_addresses(tc["input"][_NOTE_TEXT[_action(tc["name"])]]), written)) for tc in notes]
    if not any(new for _, new in held):
        return []
    try:
        known = _addresses(_in_notes_and_contacts(context.get("room_id")))
    except Exception as exc:
        logger.error("The notes of room %s could not be read: %s", context.get("room_id"), type(exc).__name__)
        known = set()
    return [tc for tc, new in held if _not_among(new, known)]


async def say_why_a_note_asks(
    tool_calls: List[Dict[str, Any]], looked_up: bool, context: Dict[str, Any], wrote: Optional[str] = None,
) -> None:
    """Put the reason on each call that writes a note others can read, once a contact was looked up.

    An earlier record can show the model an address as well, so a note also asks when it holds one that nobody wrote
    in this conversation. ``wrote`` is ``what_people_wrote``.
    """
    notes = [tc for tc in tool_calls if (tc.get("input") or {}).get(_NOTE_TEXT.get(_action(tc["name"])))]
    if notes and not looked_up:
        notes = await sync_to_async(_with_a_new_address)(notes, wrote or "", context)
    who = await sync_to_async(who_else_reads)(context) if notes else ""
    for tc in notes if who else ():
        tc[REASON] = _NOTE.format(who=who)
