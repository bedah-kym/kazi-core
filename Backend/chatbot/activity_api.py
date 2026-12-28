"""What Kazi did for one person in one room, for the Activity tab of the details panel."""
import json
import logging
import re

from django.db.models import Count
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from chatbot.history import DECRYPT_FAILED, decrypt_stored
from chatbot.models import Chatroom, Message
from orchestration.action_catalog import resolve_action_alias
from orchestration.action_receipts import mark_undone, should_record_receipt
from orchestration.models import Turn, TurnToolCall
from orchestration.security_policy import redact_sensitive_text
from orchestration.tool_calls import decrypt_body, shorten_for_record

logger = logging.getLogger(__name__)

MAX_ACTIONS = 50
MAX_BODY = 4000

# status -> (how it looks, what it says). "ok" only means that the call came back: see _outcome.
_OUTCOMES = {
    "error": ("error", "Failed"),
    "denied": ("cancelled", "Not allowed, did not run"),
    "skipped": ("cancelled", "Did not run"),
    "declined": ("cancelled", "You said no, did not run"),
    "expired": ("cancelled", "Waited too long, did not run"),
    "superseded": ("cancelled", "Replaced by a newer request, did not run"),
    "budget_skipped": ("cancelled", "Did not run: the turn's budget was used up"),
    "policy_stopped": ("error", "Stopped by the safety rules"),
    "outcome_unknown": ("pending", "Outcome unknown"),
}


def _is_command(name):
    return resolve_action_alias(name) == "run_command"  # the record keeps the name the model used


def _exit_code(row):
    # From the receipt's own field: what the command printed could claim any code.
    code = ((row.receipt.result if row.receipt else None) or {}).get("exit_code")
    return code if isinstance(code, int) and not isinstance(code, bool) else None


def _outcome(row):
    if row.provenance == "delegated" and row.receipt is None:
        # A helper's call is recorded without its receipt, and one refused before it ran looks like one that failed.
        if row.status == "error":
            return "error", "Failed or did not run"
        if row.status == "ok" and _is_command(row.name):
            return "pending", "Ran, open it for the result"
    if row.status == "error" and row.name == "delegate_task":
        return "error", "Failed or stopped early"
    code = _exit_code(row) if _is_command(row.name) else None
    if row.status == "error" and code:
        return "error", f"Failed, exit code {code}"
    if row.status != "ok":
        return _OUTCOMES.get(row.status, ("pending", "Outcome unknown"))
    if row.receipt is not None and getattr(row.receipt, "undone", False):
        return "cancelled", "Undone"
    if _is_command(row.name):
        if code is None:
            return "pending", "Ran, result not recorded"
        if code != 0:
            return "error", f"Failed, exit code {code}"
    elif row.receipt is None and row.provenance == "main" and should_record_receipt(resolve_action_alias(row.name)):
        # It only asked something back, showed an earlier result, or its receipt could not be saved.
        return "pending", "Ran, no receipt"
    return "success", "Done"


def _duration_ms(row):
    value = ((row.receipt.result if row.receipt else None) or {}).get("duration_ms")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _one_line(text):
    line = " ".join(redact_sensitive_text(text).split())  # redact, then cut
    return line if len(line) <= 120 else line[:119] + "…"


def _requests(user, room, turn_ids):
    """Each turn's state, how many steps it has, and what the person wrote to start it.

    A later "yes" belongs to the same turn, so the first message counts.
    """
    turns = Turn.objects.filter(id__in=turn_ids, user=user).annotate(steps=Count("tool_calls"))
    requests = {str(turn.id): {"asked": "", "state": turn.state, "steps": turn.steps} for turn in turns}
    named = set()
    for message in Message.objects.filter(turn_id__in=turn_ids, member__User=user).order_by("id"):
        if message.turn_id not in named:
            named.add(message.turn_id)
            text, _ = decrypt_stored(room, message)
            requests[str(message.turn_id)]["asked"] = "" if text == DECRYPT_FAILED else _one_line(str(text or ""))
    return requests


def _target(value):
    """The one value that says what the action was about."""
    if not isinstance(value, dict):
        return ""
    for key in ("command", "path", "url", "query", "to", "title", "content", "task", "name", "location"):
        if isinstance(value.get(key), str) and value[key].strip():
            return _one_line(value[key])
    return ""


def _lines(value):
    if not isinstance(value, dict):
        return json.dumps(value, indent=2, ensure_ascii=False)
    texts = {key: item if isinstance(item, str) else json.dumps(item, ensure_ascii=False) for key, item in value.items()}
    if len(texts) == 1:
        return next(iter(texts.values()))
    return "\n".join(f"{key}: {text}" for key, text in texts.items())


def _cut_command_output(shown):
    """The words inside a command's result that was cut, and so is no longer JSON."""
    head, found, words = shown.partition('"stdout": "')
    if not found:
        return shown
    message = re.search(r'"message": "((?:[^"\\]|\\.)*)"', head)
    words = re.sub(r'", "exit_code": .*$', "", words, flags=re.S).replace('", "stderr": "', "\n")
    escapes = {"n": "\n", "t": "\t", "r": "", '"': '"', "\\": "\\", "/": "/"}
    words = re.sub(r"\\(.)", lambda found: escapes.get(found[1], found[0]), words)
    return f"{message[1]}\n{words}" if message else words


def _output_text(name, shown):
    """What the tool gave back, for a person: a command's own words, not the wrapper around them."""
    try:
        result = json.loads(shown)
    except ValueError:  # plain text, or cut in the middle
        shown = re.sub(r'\.\.\."\}$', "…", shown)  # the mark left when it was cut for the model
        return _cut_command_output(shown) if _is_command(name) else shown
    data = result.get("data") if isinstance(result, dict) else None
    if not _is_command(name) or not isinstance(data, dict) or "exit_code" not in data:
        return json.dumps(result, indent=2, ensure_ascii=False)
    parts = [str(result.get("message") or ""), str(data.get("stdout") or ""), str(data.get("stderr") or "")]
    return "\n".join(part.rstrip("\n") for part in parts if part)


def _own_calls(user, room_id):
    return TurnToolCall.objects.filter(turn__room_id=room_id, turn__user=user).select_related("receipt")


def _room_for(user, room_id):
    return Chatroom.objects.filter(id=room_id, participants__User=user).first()


def _denied():
    return Response({"error": "You don't have access to this room"}, status=status.HTTP_403_FORBIDDEN)


def _failed():
    logger.exception("Activity request failed")
    return Response(
        {"error": "An unexpected error occurred. Please try again."},
        status=status.HTTP_500_INTERNAL_SERVER_ERROR,
    )


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def list_activity(request, room_id):
    """GET /chatbot/api/rooms/<room_id>/activity/ : the newest actions, one line each."""
    try:
        room = _room_for(request.user, room_id)
        if room is None:
            return _denied()
        rows = list(_own_calls(request.user, room_id).order_by("-created_at", "-id")[:MAX_ACTIONS + 1])
        more = len(rows) > MAX_ACTIONS
        rows = rows[:MAX_ACTIONS]
        mark_undone(request.user.id, [row.receipt for row in rows if row.receipt])
        actions = []
        for row in rows:
            look, outcome = _outcome(row)
            target = _target(decrypt_body(room, row.input_enc, turn_id=row.turn_id, seq=row.seq))
            verb = row.name.replace("_", " ")
            actions.append({
                "id": row.id,
                "turn": str(row.turn_id),
                "summary": f"{verb}: {target}" if target else verb,
                "status": look,
                "outcome": outcome,
                "duration_ms": _duration_ms(row),
                "by_helper": row.provenance == "delegated",
                "reversible": bool(row.receipt and row.receipt.reversible and not row.receipt.undone),
                "created_at": row.created_at.isoformat(),
            })
        waiting = Turn.objects.filter(
            room_id=room_id, user=request.user, state="paused", pause_kind="approval",
        ).exists()
        requests = _requests(request.user, room, {row.turn_id for row in rows})
        return Response({"actions": actions, "requests": requests, "more": more, "waiting": waiting})
    except Exception:
        return _failed()


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def get_activity(request, room_id, action_id):
    """GET /chatbot/api/rooms/<room_id>/activity/<action_id>/ : what went in and what came out."""
    try:
        room = _room_for(request.user, room_id)
        if room is None:
            return _denied()
        row = _own_calls(request.user, room_id).filter(id=action_id).first()
        if row is None:
            return Response({"error": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        given = decrypt_body(room, row.input_enc, turn_id=row.turn_id, seq=row.seq)
        shown = decrypt_body(room, row.shown_enc, turn_id=row.turn_id, seq=row.seq)
        body = {"id": row.id, "receipt_id": row.receipt_id, "cut": bool(row.truncated)}
        for key, text in (
            ("input", None if given is None else _lines(given)),
            ("output", None if shown is None else _output_text(row.name, shown)),
        ):
            if text is None:
                body[key] = None
                continue
            body[key], cut = shorten_for_record(redact_sensitive_text(text), MAX_BODY)
            body["cut"] = body["cut"] or cut
        return Response(body)
    except Exception:
        return _failed()
