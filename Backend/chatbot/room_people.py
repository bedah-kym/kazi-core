"""Who is in a room, and what changes with that. What Kazi does for a person there ends with their place (#608)."""
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from channels.layers import get_channel_layer
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from orchestration.agent_loop import AGENT_LOOP_APPROVAL_KIND, clear_loop_state, loop_state_from_payload
from orchestration.models import Turn
from orchestration.shell import host_grants
from orchestration.shell.autopilot import end_old_window
from orchestration.stream_seq import broadcast_terminal, build_terminal_frame, emit_terminal
from orchestration.turn_leases import request_cancel
from orchestration.turns import TERMINAL_STATES, USER_CANCEL, get_turn_paused_state, transition
from workflows.models import Persona, WorkflowApprovalRecord

from .kazi_messages import KAZI_USERNAME, ORIGIN_PEOPLE, broadcast_kazi_message, persist_kazi_message
from .models import Chatroom, Member
from .room_access import is_here
from .stream_protocol import send_group_sync
from .turn_runner import record_held_calls_not_run

logger = logging.getLogger(__name__)
Seat = Chatroom.participants.through
ADD_TRIES_AN_HOUR = 20


@dataclass
class _Ended:
    running: List[Any] = field(default_factory=list)
    waiting: List[Any] = field(default_factory=list)
    pauses: Dict[Any, Optional[dict]] = field(default_factory=dict)
    approvals: int = 0  # those that still waited
    asking: set = field(default_factory=set)  # the turns that asked, also when their approval ran out

    @property
    def work(self) -> bool:
        # A pause that asks for an approval is that approval; any other pause is work.
        return bool(self.running or self.waiting or set(self.pauses) - self.asking)

    def asked(self, turn_id, expires_at) -> None:
        self.asking.add(turn_id)
        self.approvals += expires_at is None or expires_at > timezone.now()


def people_of(room_id) -> List[Any]:
    """The people who can open the room, without Kazi. Who has been in it longest comes first, and owns it.

    Someone with two seats (old data can hold two) counts once, from the older one.
    """
    seats = (
        Seat.objects.filter(chatroom_id=room_id, member__User__is_active=True)
        .exclude(member__User__username=KAZI_USERNAME)
        .select_related("member__User__profile").order_by("pk")
    )
    return list({seat.member.User_id: seat.member.User for seat in seats}.values())


def owner_of(room_id):
    return next(iter(people_of(room_id)), None)


def may_try_to_add(user_id) -> bool:
    """Count one try. Without a limit, trying names would tell who has an account here.

    Raises when the count cannot be kept: then nobody is added.
    """
    key = f"add_person_tries:{user_id}:{timezone.now():%Y-%m-%d-%H}"
    added = cache.add(key, 1, timeout=3600)
    tries = 1 if added else cache.incr(key)
    if added is None or tries is None:
        raise RuntimeError("the tries to add someone cannot be counted")
    return tries <= ADD_TRIES_AN_HOUR


def find_person(who):
    """The one person with exactly this username or email, whose account is on.

    None does not say why: that would tell a stranger who has an account here.
    """
    found = list(get_user_model().objects.filter(Q(username=who) | Q(email__iexact=who))[:2])
    return found[0] if len(found) == 1 and found[0].is_active else None


def add_person(room, by, person) -> str:
    """Give them a place in the room, for someone who is in it: "added", "here" already, or "refused"."""
    with transaction.atomic():
        hold_rooms([room.pk])
        if not is_here(room.pk, by.pk, hold=True):
            return "refused"
        if Seat.objects.filter(chatroom_id=room.pk, member__User=person).exists():
            return "here"
        room.participants.add(Member.objects.filter(User=person).first() or Member.objects.create(User=person))
        text = f"{by.username} added {person.username}. {person.username} can read everything here."
        line = None
        try:
            with transaction.atomic():
                line = persist_kazi_message(room, content=text, origin=ORIGIN_PEOPLE, broadcast=False)
        except Exception:
            logger.warning("The line about someone new in room %s was not saved", room.pk, exc_info=True)
        _once_saved(_after_adding, room, by, person, line, text)
    return "added"


def _after_adding(room, by, person, line, text) -> None:
    from notifications.services import NotificationService

    if line is not None:
        broadcast_kazi_message(room, line, text, origin=ORIGIN_PEOPLE)
    else:
        _tell_without_a_line(room, person)
    if person.username != KAZI_USERNAME:
        _try(
            NotificationService.notify, person, "system.info", f"{by.username} added you to a room",
            related_room=room, channels={"in_app": True, "email": False, "whatsapp": False},
        )


def _tell_without_a_line(room, person) -> None:
    """Open pages read the people again when someone they do not know, or who is away already, goes offline."""
    send_group_sync(get_channel_layer(), f"chat_{room.pk}", {
        "type": "presence_update", "user": person.username, "status": "offline", "last_seen": None, "kind": "human",
    }, kind="presence", room_id=room.pk)


def work_in(room_id) -> Dict[int, _Ended]:
    """What would stop for each person who goes, by user id. Nothing is ended or locked."""
    found: Dict[int, _Ended] = defaultdict(_Ended)
    turns = Turn.objects.filter(room_id=room_id).exclude(state__in=(*TERMINAL_STATES, "committing"))  # that one is saved
    for turn_id, user_id, state in turns.values_list("pk", "user_id", "state"):
        if state == "paused":
            found[user_id].pauses[turn_id] = None
        else:
            found[user_id].running.append(turn_id)
    asking = WorkflowApprovalRecord.objects.filter(kind=AGENT_LOOP_APPROVAL_KIND, room_id=room_id, status="pending")
    for user_id, turn_id, expires_at in asking.values_list("requested_by_id", "turn_id", "expires_at"):
        found[user_id].asked(turn_id, expires_at)
    return found


def take_out(room, by, user_id) -> str:
    """Someone leaves, or the owner removes them.

    "out", or why not: "refused" (who asks is not in the room), "not owner", "gone" (they are not there), or "last".
    """
    with transaction.atomic():
        hold_rooms([room.pk])
        people = people_of(room.pk)
        if by not in people:
            return "refused"
        if user_id != by.pk and by != people[0]:
            return "not owner"
        person = next((person for person in people if person.pk == user_id), None)
        if person is None:
            return "gone"
        if len(people) == 1:
            return "last"
        room.participants.remove(*Member.objects.filter(User=person))
        ended = getattr(room, "_kazi_ended", {}).get(user_id) or _Ended()  # the signal's: what it really stopped
        text = " ".join(filter(None, (
            f"{person.username} left the room." if person == by else f"{by.username} removed {person.username} from the room.",
            _stopped_words(person.username, ended.work, ended.approvals),
            _alone_words(room.pk),
        )))
        line = None
        try:
            with transaction.atomic():
                line = persist_kazi_message(room, content=text, origin=ORIGIN_PEOPLE, broadcast=False)
        except Exception:
            logger.warning("The line about someone who went from room %s was not saved", room.pk, exc_info=True)
        _once_saved(_after_taking_out, room, by, person, line, text)
    return "out"


def _stopped_words(name, working, approvals) -> str:
    cancelled = f"{approvals} waiting approval{'s were' if approvals > 1 else ' was'} cancelled." if approvals else ""
    if not working:
        return cancelled
    return f"Work Kazi was doing for {name} here has stopped{f', and {cancelled}' if cancelled else '.'}"


def _alone_words(room_id) -> str:
    """Kazi answers every message once a room has one person, so the room says it."""
    names = Seat.objects.filter(chatroom_id=room_id).values_list("member__User_id", "member__User__username")
    left = {user_id: name for user_id, name in names}
    alone = len(left) == 2 and KAZI_USERNAME in left.values()
    return "Only you and Kazi are here now. Kazi answers every message." if alone else ""


def _after_taking_out(room, by, person, line, text) -> None:
    from notifications.services import NotificationService

    if line is not None:
        _try(broadcast_kazi_message, room, line, text, origin=ORIGIN_PEOPLE)
    else:
        _try(_tell_without_a_line, room, person)
    if person != by:  # without the room: they cannot open it any more
        _try(
            NotificationService.notify, person, "system.info", f"{by.username} removed you from a room",
            channels={"in_app": True, "email": False, "whatsapp": False},
        )


def hold_rooms(room_ids) -> None:
    """Lock rooms whose people are about to change, so that such changes come one after the other.

    The order is the same everywhere, or two of them would wait for each other: rooms, seats, turns.
    """
    list(
        Chatroom.objects.select_for_update(no_key=True)
        .filter(pk__in=room_ids).order_by("pk").values_list("pk", flat=True)
    )


def _mark_shared(room_ids) -> None:
    shared = (
        Seat.objects.filter(chatroom_id__in=room_ids).exclude(member__User__username=KAZI_USERNAME)
        .values("chatroom_id").annotate(people=Count("member__User_id", distinct=True))
        .filter(people__gte=2).values("chatroom_id")
    )
    Chatroom.objects.filter(pk__in=shared, has_been_shared=False).update(has_been_shared=True)


def hold_seats(room_ids, user_ids) -> None:
    """Lock every seat these people have in the rooms, before one of them goes.

    A write that needs a seat then comes before what ends, or not at all. Of two
    seats that go at the same moment, the second removal sees that the first is gone.
    """
    hold_rooms(room_ids)
    _mark_shared(room_ids)  # an older version, still running during an update, adds people without it
    list(
        Seat.objects.select_for_update(no_key=True, of=("self",))
        .filter(chatroom_id__in=room_ids, member__User_id__in=user_ids).order_by("pk")
    )


def people_left(room_id, user_ids, member_ids) -> Dict[int, _Ended]:
    """End everything these people had going in the room.

    Runs in the transaction that takes them out, so either both are saved or
    neither is. Someone with a second seat (old data can hold two) is not out.
    Returns what stopped for each person who is out.
    """
    stopped = {}
    for user_id in _without_another_seat(room_id, user_ids, member_ids):
        ended = _stop_turns(room_id, user_id)
        hosts = host_grants.end_all_from(user_id, room_id)
        Persona.objects.filter(room_id=room_id, user_id=user_id).update(room=None)
        _once_saved(_after_leaving, room_id, user_id, ended, hosts)
        stopped[user_id] = ended
    return stopped


def people_joined(room_id, user_ids, member_ids) -> None:
    """Nobody comes back to old work: a run can pause just after its person went."""
    _mark_shared([room_id])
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
        asking = WorkflowApprovalRecord.objects.filter(
            kind=AGENT_LOOP_APPROVAL_KIND, room_id=room_id, requested_by_id=user_id, status="pending",
        )
        # Locked: a "yes" that came first is not counted, and one that comes now finds nothing to agree to.
        for approval in asking.select_for_update(no_key=True).order_by("pk"):
            ended.asked(approval.turn_id, approval.expires_at)
        asking.update(status="cancelled", reviewed_at=timezone.now())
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
