"""How a turn ends when one of its saves or sends did not land (#221).

The record decides, never Kazi's words. A call counts while its effect is ``missing``, ``failed`` or ``unknown``
and no later call of the same turn made up for it. Reading, commands and calls that never ran have no effect word.
"""
from __future__ import annotations

from functools import partial
from typing import Any, Callable, Collection, Dict, Iterable, List, NamedTuple, Optional, Set, Tuple

from orchestration.action_catalog import resolve_action_alias
from orchestration.call_fingerprint import fingerprint
from orchestration.effects import effect_of, target_of
from orchestration.tool_record import may_stand_for_more, tool_record_input

WORST_FIRST = ("missing", "unknown", "failed")
REASONS = frozenset(f"effect_{word}" for word in WORST_FIRST)
LANDED = frozenset({"verified", "accepted"})
# For these the same target means the same save again. Two reminders can have the same words and other times.
SAME_BY_TARGET = frozenset({"create_note", "complete_note", "archive_note", "save_skill"})
# The tool refuses the call when all of these are blank. What is not here may have been about something, whatever it
# says: a reminder without words is still one, and removing takes names that its description does not offer.
_NEEDS_ONE_OF = {
    "send_email": ("to",), "create_note": ("content",), "complete_note": ("note_id",), "archive_note": ("note_id",),
    "save_contact": ("name",), "save_skill": ("name",), "generate_speech": ("text",), "create_itinerary": ("title",),
    "add_to_itinerary": ("title",), "remove_from_itinerary": ("item_id", "id", "title", "name"),
}


class Call(NamedTuple):
    """One call that has an effect. ``stored`` gives its input as the record has it, or None when nobody can read it."""

    row_id: Any
    call_id: str
    action: str
    effect: str
    fingerprint: str
    stored: Callable[[], Any]


class Ending(NamedTuple):
    """How a turn whose reply is saved ended. Always true, so a caller can tell it from a lost write."""

    reason: str = ""

    def frame(self, message_id: Optional[int], final_text: Optional[str] = None) -> Tuple[str, Dict[str, Any]]:
        text = {} if final_text is None else {"final_text": final_text}
        if not self.reason:
            return "turn.completed", {"final_message_id": message_id, **text, "end_reason": "finished"}
        reply = {} if message_id is None else {"final_message_id": message_id}
        return "turn.failed", {"reason_code": self.reason, "partial": True, **reply, **text}


class OwnCalls:
    """The calls that one run made itself. It knows them also when their rows could not be written."""

    def __init__(self) -> None:
        self.calls: List[Call] = []
        self.first_seq: Optional[int] = None
        self.resumed = False  # the turn has calls from before its pause, and only the record knows those

    def leave_it_to_the_record(self) -> None:
        """Something could not be noted. What is known only in part must not say that all went well."""
        self.calls, self.first_seq, self.resumed = [], None, True

    def add(self, room: Any, event_data: Dict[str, Any], rows: List[Any]) -> List[Call]:
        """Note the calls of one ``tool_result`` event, and give back those with an effect."""
        from orchestration.tool_calls import records_of_event

        new = []
        for at, record in enumerate(records_of_event(event_data)):
            name = str(record.get("name") or "")
            effect = effect_of(name, record.get("result"))
            if effect:
                call_id = rows[at].call_id if at < len(rows) else str(record.get("call_id") or "")
                new.append(Call(
                    None, call_id, resolve_action_alias(name), effect, fingerprint(room, name, record.get("input")),
                    partial(tool_record_input, record.get("input")),
                ))
        if rows and self.first_seq is None:
            self.first_seq = rows[0].seq
        self.calls.extend(new)
        return new


def _from_rows(turn_ids: Iterable[Any], before: Optional[int] = None) -> Dict[Any, List[Call]]:
    from orchestration.models import TurnToolCall
    from orchestration.tool_calls import decrypt_body

    rows = TurnToolCall.objects.filter(turn_id__in=list(turn_ids)).exclude(effect="").select_related("turn__room")
    if before is not None:
        rows = rows.filter(seq__lt=before)
    found: Dict[Any, List[Call]] = {}
    for row in rows.order_by("turn_id", "seq"):
        found.setdefault(row.turn_id, []).append(Call(
            row.pk, row.call_id, resolve_action_alias(row.name), row.effect, row.call_fingerprint,
            partial(decrypt_body, row.turn.room, row.input_enc, turn_id=row.turn_id, seq=row.seq),
        ))
    return found


def _calls_of(turn_id: Any, own: Optional[OwnCalls]) -> List[Call]:
    """The turn's calls, the oldest first. A run that was never paused knows all of them without the database."""
    if own is not None and not own.resumed:
        return own.calls
    rows = _from_rows([turn_id], own.first_seq if own is not None else None)
    return [*(call for calls in rows.values() for call in calls), *(own.calls if own is not None else ())]


def _never_left(call: Call, stored: Any) -> bool:
    """An email without a recipient, or a note without words: nothing was lost, and a later one is its retry."""
    needs = _NEEDS_ONE_OF.get(call.action)
    return bool(needs) and isinstance(stored, dict) and not any(str(stored.get(key) or "").strip() for key in needs)


def _same_target(call: Call, later: Call, stored: Any) -> bool:
    if not isinstance(stored, dict):
        return False
    target = target_of(call.action, stored)
    whole = not target.endswith("…") and not may_stand_for_more(target)  # not cut, and nothing hidden in it
    other = later.stored()
    return bool(target) and whole and isinstance(other, dict) and target_of(later.action, other) == target


def _made_up_for(call: Call, later: Call) -> bool:
    """Only the same full input settles any call. What may have happened is never settled by less."""
    if call.action != later.action:
        return False
    landed = later.effect in LANDED
    if landed and call.fingerprint and call.fingerprint == later.fingerprint:
        return True
    if call.effect == "unknown":
        return False
    stored = call.stored()
    return landed and _never_left(call, stored) or call.action in SAME_BY_TARGET and _same_target(call, later, stored)


def _settled(calls: List[Call]) -> List[Call]:
    return [call for at, call in enumerate(calls)
            if call.effect not in LANDED and any(_made_up_for(call, later) for later in calls[at + 1:])]


def reason_left(turn_id: Any, own: Optional[OwnCalls] = None) -> str:
    """Why the turn is only partly done, the worst first. Empty: nothing is left. Raises when the record cannot be read."""
    calls = _calls_of(turn_id, own)
    settled = {id(call) for call in _settled(calls)}
    left = {call.effect for call in calls if id(call) not in settled}
    return next((f"effect_{word}" for word in WORST_FIRST if word in left), "")


def settled_by(turn_id: Any, own: OwnCalls, new: List[Call]) -> List[str]:
    """The ids of the earlier calls that these new ones make up for, for the live page."""
    calls = _calls_of(turn_id, own) if new else []
    return [call.call_id for call in _settled(calls) if call.call_id and any(
        _made_up_for(call, later) for later in new if later is not call)]


def settled_rows(turn_ids: Collection[Any]) -> Set[Any]:
    """The rows of these turns that a later call made up for. One query, and none without turns."""
    if not turn_ids:
        return set()
    return {call.row_id for calls in _from_rows(turn_ids).values() for call in _settled(calls)}
