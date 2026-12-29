"""What Kazi does for a person in a room ends with their place in it (#608)."""
import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from django.db import transaction
from django.utils import timezone

from orchestration.agent_loop import AGENT_LOOP_APPROVAL_KIND, clear_loop_state, loop_state_from_payload
from orchestration.models import Turn
from orchestration.shell import host_grants
from orchestration.shell.autopilot import end_old_window
from orchestration.stream_seq import broadcast_terminal, build_terminal_frame, emit_terminal
from orchestration.turn_leases import request_cancel
from orchestration.turns import USER_CANCEL, get_turn_paused_state, transition
from workflows.models import Persona, WorkflowApprovalRecord

from .models import Chatroom
from .turn_runner import record_held_calls_not_run

logger = logging.getLogger(__name__)
Seat = Chatroom.participants.through


@dataclass
class _Ended:
    running: List[Any] = field(default_factory=list)
    waiting: List[Any] = field(default_factory=list)
    pauses: Dict[Any, Optional[dict]] = field(default_factory=dict)


def hold_seats(room_ids, user_ids) -> None:
    """Lock every seat these people have in the rooms, before one of them goes.

    A write that needs a seat then comes before what ends, or not at all. Of two
    seats that go at the same moment, the second removal sees that the first is gone.
    """
    list(
        Seat.objects.select_for_update(no_key=True, of=("self",))
        .filter(chatroom_id__in=room_ids, member__User_id__in=user_ids).order_by("pk")
    )


def people_left(room_id, user_ids, member_ids) -> None:
    """End everything these people had going in the room.

    Runs in the transaction that takes them out, so either both are saved or
    neither is. Someone with a second seat (old data can hold two) is not out.
    """
    for user_id in _without_another_seat(room_id, user_ids, member_ids):
        ended = _stop_turns(room_id, user_id)
        hosts = host_grants.end_all_from(user_id, room_id)
        Persona.objects.filter(room_id=room_id, user_id=user_id).update(room=None)
        _once_saved(_after_leaving, room_id, user_id, ended, hosts)


def people_joined(room_id, user_ids, member_ids) -> None:
    """Nobody comes back to old work: a run can pause just after its person went."""
    for user_id in _without_another_seat(room_id, user_ids, member_ids):
        _once_saved(_after_leaving, room_id, user_id, _stop_turns(room_id, user_id), [])


def person_deleted(member) -> List[Any]:
    """Deleting a Member takes its seats without telling anyone, so ask first.

    Returns the rooms where the person has another seat. That one may be going in
    the same delete, so ask ``people_left`` again once the rows are gone.
    """
    still_seated = []
    room_ids = list(Seat.objects.filter(member=member).order_by("pk").values_list("chatroom_id", flat=True))
    hold_seats(room_ids, [member.User_id])
    for room_id in room_ids:
        if _without_another_seat(room_id, [member.User_id], [member.pk]):
            people_left(room_id, [member.User_id], [member.pk])
        else:
            still_seated.append(room_id)
    return still_seated


def _once_saved(step, *args) -> None:
    # A lambda, not a partial: Django's error log reads the hook's __qualname__.
    transaction.on_commit(lambda: step(*args), robust=True)


def _without_another_seat(room_id, user_ids, member_ids):
    seated = set(
        Seat.objects.filter(chatroom_id=room_id, member__User_id__in=user_ids)
        .exclude(member_id__in=member_ids).values_list("member__User_id", flat=True)
    )
    return [user_id for user_id in dict.fromkeys(user_ids) if user_id not in seated]


def _stop_turns(room_id, user_id) -> _Ended:
    ended = _Ended()
    with transaction.atomic():
        # Running before paused: a "yes" locks them in this order too.
        turns = list(
            Turn.objects.select_for_update(no_key=True)
            .filter(room_id=room_id, user_id=user_id, state__in=("running", "queued", "paused"))
            .order_by("-state", "pk")
        )
        for turn in turns:
            if turn.state == "running":
                Turn.objects.filter(pk=turn.pk).update(cancel_requested_at=timezone.now())
                ended.running.append(turn.pk)
                continue
            if turn.state == "paused":
                ended.pauses[turn.pk] = get_turn_paused_state(turn)
            else:
                ended.waiting.append(turn.pk)
            if not transition(
                str(turn.pk), turn.version, "cancelled", from_state=turn.state, end_reason=USER_CANCEL,
            ):
                raise RuntimeError("a turn moved while its person was leaving the room")
            if ended.pauses.get(turn.pk):
                _try(_record_not_run, turn.pk, room_id, ended.pauses[turn.pk])
        WorkflowApprovalRecord.objects.filter(
            kind=AGENT_LOOP_APPROVAL_KIND, room_id=room_id, requested_by_id=user_id, status="pending",
        ).update(status="cancelled", reviewed_at=timezone.now())
    return ended


def _after_leaving(room_id, user_id, ended, hosts) -> None:
    _tell(room_id, user_id, ended)
    _try(end_old_window, user_id, room_id)
    _try(host_grants.record_ended, user_id, room_id, hosts)


def _tell(room_id, user_id, ended) -> None:
    """Wake the running task and show the endings. The change stands if any of it fails."""
    for turn_id in ended.running:
        _try(request_cancel, turn_id)
    for turn_id in ended.waiting:
        # It never ran, so it has no frames: its ending is number 0.
        _try(broadcast_terminal, room_id, build_terminal_frame(
            turn_id, "turn.cancelled", 0, reason=USER_CANCEL, partial=False,
        ))
    for turn_id, state in ended.pauses.items():
        approval_id = str((state or {}).get("approval_short_id") or "")
        _try(
            emit_terminal, turn_id, room_id, "turn.cancelled", reason=USER_CANCEL, partial=False,
            before=[{
                "type": "approval.resolved", "approval_id": approval_id, "decision": "cancelled", "by": None,
            }] if approval_id else [],
        )
    _try(clear_loop_state, room_id, user_id)


def _record_not_run(turn_id, room_id, state) -> None:
    """Saved with the cancel, which drops the saved calls: nothing could write this later.

    In its own savepoint, because calls that cannot be read must not keep someone in the room.
    """
    with transaction.atomic():
        record_held_calls_not_run(turn_id, room_id, loop_state_from_payload(state), "the person left the room")


def _try(step, *args, **kwargs) -> None:
    try:
        step(*args, **kwargs)
    except Exception:
        logger.warning("%s failed after someone left room", getattr(step, "__name__", "A step"), exc_info=True)
