"""The steps of a saved reply, in the fields the live stream uses for them.

They say what ran and how it ended. What a tool was given or gave back is never here, and
neither is the time it took: the record has only a command's own time, not the one the live reply shows.
"""
import logging
from collections import defaultdict

from django.db.models import Exists, OuterRef
from django.utils.functional import SimpleLazyObject

from orchestration.models import TurnToolCall
from orchestration.tool_calls import decrypt_body

from .models import Chatroom
from .stream_protocol import leaves_receipt, tool_kind

logger = logging.getLogger(__name__)


def exit_code(row):
    # From the receipt's own field: what the command printed could claim any code.
    code = ((row.receipt.result if row.receipt else None) or {}).get("exit_code")
    return code if tool_kind(row.name) == "shell" and isinstance(code, int) and not isinstance(code, bool) else None


def no_receipt(row):
    """An action that should leave a receipt and left none: it only asked something back, or its receipt was not saved."""
    return row.status == "ok" and row.receipt is None and row.provenance == "main" and leaves_receipt(row.name)


def stopped_early(room, row):
    """A helper that stopped at a limit. Its row says "error"; only its answer says which. None: it cannot be read."""
    if row.status != "error" or tool_kind(row.name) != "delegate":
        return False
    shown = decrypt_body(room, row.shown_enc, turn_id=row.turn_id, seq=row.seq)
    return shown.startswith('{"status": "partial"') if isinstance(shown, str) and shown else None


def _step(room, row):
    step = {
        "call_id": row.call_id, "name": row.name, "status": row.status,
        "kind": "provider" if row.provenance == "provider" else tool_kind(row.name),
    }
    if row.parent_call_id:
        step["parent_call_id"] = row.parent_call_id
    if exit_code(row) is not None:
        step["exit_code"] = exit_code(row)
    if no_receipt(row):
        step["no_receipt"] = True
    early = stopped_early(room, row)
    if early is not False:
        step["stopped_early"] = early
    return step


def _helpers_calls_below(steps):
    """The record has a helper's own calls before the helper; a person sees them below it, as in the live reply."""
    known = {step["call_id"] for step in steps if not step.get("parent_call_id")}
    below = defaultdict(list)
    for step in steps:
        below[step.get("parent_call_id") if step.get("parent_call_id") in known else None].append(step)
    return [each for step in below.pop(None, ()) for each in (step, *below.pop(step["call_id"], ()))]


def steps_for_messages(room, message_ids):
    """``{message id: [step, ...]}`` for the messages that have steps, in the order they ran."""
    ids = [message_id for message_id in message_ids if message_id is not None]
    steps = defaultdict(list)
    if ids:
        rows = TurnToolCall.objects.filter(message_id__in=ids).select_related("receipt").order_by("message_id", "seq")
        for row in rows.defer("input_enc", "receipt__params", "receipt__undo_params"):
            steps[row.message_id].append(_step(room, row))
    return {message_id: _helpers_calls_below(found) for message_id, found in steps.items()}


def with_steps_flag(messages):
    """The messages' own query also says which of them have steps, so a page without any costs nothing more."""
    return messages.annotate(has_steps=Exists(TurnToolCall.objects.filter(message=OuterRef("pk"))))


def steps_for_history(room_id, messages):
    """The same, for a page read ``with_steps_flag``. A reply without its steps is better than no replies."""
    room = SimpleLazyObject(lambda: Chatroom.objects.get(id=room_id))  # only a stopped helper needs its key
    try:
        return steps_for_messages(room, [message.id for message in messages if message.has_steps])
    except Exception:
        logger.exception("The steps of room %s could not be read", room_id)
        return {}
