"""Whether a send already happened, or may have, before the same one runs again (#220).

The loop decides what happens. This module only answers, and what it cannot read counts as "may have".
Only sends whose service gives a receipt are looked up: the ones whose ``postcondition`` kind is ``accepted``.
"""
from __future__ import annotations

import json
import logging
from datetime import timedelta
from typing import Any, Callable, Collection, Dict, Iterable, List, Optional, Tuple

from asgiref.sync import sync_to_async
from django.db.models import Q
from django.utils import timezone

from orchestration.action_catalog import get_action_definition, resolve_action_alias
from orchestration.ask_first import add_reason
from orchestration.call_fingerprint import fingerprint, one_form
from orchestration.effects import _postcondition
from orchestration.tool_record import may_stand_for_more, stored_input, tool_record_input

logger = logging.getLogger(__name__)

MAY_HAVE_GONE = "The last try may already have gone out."
LIKE_THIS = "A message like this one may already have gone out."
NOT_READ = "Kazi could not check whether this already went out."
SAME_STEP = "This exact call was made twice in one step. It ran once, and this is its result."
IN_THIS_TURN = "This exact send already went out in this turn, so it was not sent again. A new message can send it again."
REMEMBERED = timedelta(hours=24)
SENDS, SINCE = "sends_of_this_run", "this_run_since"  # in the run's context, so its helpers see them too


def _is_send(name: str) -> bool:
    return (_postcondition(name) or {}).get("kind") == "accepted"


def _text(given: Any) -> str:
    return json.dumps(given, sort_keys=True, default=str)


def _word(result: Any) -> str:
    if not isinstance(result, dict) or result.get("repeated"):
        return ""
    return "unknown" if result.get("outcome_unknown") else "sent" if result.get("effect") == "accepted" else ""


def start_run(context: Dict[str, Any]) -> None:
    context[SENDS], context[SINCE] = [], timezone.now()


def note_send(context: Dict[str, Any], name: str, given: Any) -> Dict[str, Any]:
    """Note a send as it leaves, where the whole run sees it. Until its ``output`` is set, nobody knows how it ended."""
    entry = {"name": name, "input": given, "output": {"outcome_unknown": True}}
    if SENDS in context and _is_send(resolve_action_alias(name)):
        context[SENDS].append(entry)
    return entry


def _rows(action: str, context: Dict[str, Any], which: Q) -> List[Any]:
    from orchestration.models import TurnToolCall
    from orchestration.tool_calls import RAN_STATUSES

    names = {action, *((get_action_definition(action) or {}).get("aliases") or [])}
    return list(TurnToolCall.objects.filter(
        which, turn__room_id=context.get("room_id"), turn__user_id=context.get("user_id"), name__in=names,
        status__in=RAN_STATUSES, created_at__gte=timezone.now() - REMEMBERED,
    ).select_related("turn__room").order_by("-id"))


def _stored(row: Any) -> Any:
    from orchestration.tool_calls import decrypt_body

    return decrypt_body(row.turn.room, row.input_enc, turn_id=row.turn_id, seq=row.seq)


def _from_record(action: str, given: Any, context: Dict[str, Any], logged: bool) -> str:
    """The fingerprint says whether two sends are the same. A row without one has only its record, which shortens
    long texts, and in older rows hides addresses: a match on such an input only says "like". So does an input with
    a hidden or shortened part in it: the model may have taken that from the record, and mean the earlier send."""
    recorded = stored_input(given)
    wanted = _text(recorded)
    hidden = _text(tool_record_input(given))  # as the record was before #636
    exact = wanted == _text(given) and not may_stand_for_more(recorded)
    copied = may_stand_for_more(given)  # the model may have read a part of it in its own record
    this_turn = Q(turn_id=context.get("turn_id"))

    def alike(row: Any) -> str:
        stored = _stored(row)
        if stored is None:  # also after the room got another key, when no fingerprint fits any more
            return "unread"
        made = row.call_fingerprint and fingerprint(row.turn.room, action, given)
        if made and (made == row.call_fingerprint or not copied):
            return "same" if made == row.call_fingerprint else ""
        if _text(stored) == wanted:
            return "same" if exact else "like"
        # An older row hides addresses, and a copy of one can come back when the row itself has them.
        return "like" if hidden == _text(tool_record_input(stored) if copied else stored) else ""

    for row in _rows(action, context, Q(effect="unknown") | this_turn & Q(effect="accepted")):
        ours = str(row.turn_id) == str(context.get("turn_id"))
        in_this_run = SINCE in context and row.created_at >= context[SINCE]
        if ours and (in_this_run or logged and row.provenance == "main"):
            continue  # the run's list or its log has it, in full
        match = alike(row)
        if match == "unread":
            return "unknown" if row.effect == "unknown" else "like"
        if not match:
            continue
        if match == "like":
            return "like"
        if row.effect == "accepted":
            return "sent"
        since = _rows(action, context, Q(effect="accepted", id__gt=row.id))
        return "" if any(alike(later) == "same" for later in since) else "unknown"
    return ""


async def look_back(
    calls: Iterable[Dict[str, Any]], log: Iterable[Dict[str, Any]], context: Dict[str, Any],
) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
    """Put a reason on each send whose earlier try may have gone, and give back those that went out in this turn.

    The latest try with a known or a lost answer decides; a plain failure in between changes nothing.
    """
    done, log = [], list(log)
    for tc in calls:
        action = resolve_action_alias(tc["name"])
        if not _is_send(action):
            continue
        wanted = one_form(tc.get("input"))

        def latest() -> Optional[Dict[str, Any]]:
            tries = (entry["output"] for entry in reversed([*log, *context.get(SENDS, ())])
                     if resolve_action_alias(entry["name"]) == action and one_form(entry["input"]) == wanted)
            return next((output for output in tries if _word(output)), None)

        earlier = latest()
        word = _word(earlier)
        if not word:
            try:
                word = await sync_to_async(_from_record)(action, tc.get("input"), context, bool(log))
            except Exception as exc:
                logger.error("Earlier sends could not be read: %s", type(exc).__name__)
                add_reason(tc, NOT_READ)
                continue
            if not word:  # another helper may have sent it meanwhile
                earlier = latest()
                word = _word(earlier)
        if word in ("unknown", "like"):
            add_reason(tc, MAY_HAVE_GONE if word == "unknown" else LIKE_THIS)
        elif word == "sent":
            done.append((tc, {**(earlier or {"status": "success"}), "repeated": True, "note": IN_THIS_TURN}))
    return done


def once_each(
    calls: List[Dict[str, Any]], key_of: Callable[[str, Any], str], always_run: Collection[str],
) -> Tuple[List[Dict[str, Any]], Callable[[List[Any]], List[Any]]]:
    """The calls of one step without their repeats, and how to answer the repeats from the first one's outcome."""
    first: List[Dict[str, Any]] = []
    place: Dict[str, int] = {}
    order: List[Tuple[Dict[str, Any], int, bool]] = []
    for tc in calls:
        key = key_of(tc["name"], tc["input"])
        again = key in place and tc["name"] not in always_run
        if not again:
            place[key] = len(first)
            first.append(tc)
        order.append((tc, place[key], again))

    def answer(outcomes: List[Any]) -> List[Any]:
        answered = []
        for tc, at, again in order:
            outcome = outcomes[at]
            if again and not isinstance(outcome, BaseException):
                # A helper's private log and search count belong to the call that ran.
                shown = {key: value for key, value in outcome[1].items() if not key.startswith("_")}
                ran = {"repeated": True, "note": SAME_STEP} if outcome[3] else {}
                outcome = (tc, {**shown, **ran}, None, False)
            answered.append(outcome)
        return answered

    return first, answer
