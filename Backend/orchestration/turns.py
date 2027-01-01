"""The durable Turn record and its one transition function (#216a).

A transition is a single compare-and-set write on ``(id, version)``. The
``version`` column is the fencing token: a writer whose conditional update
changes zero rows has lost ownership, writes nothing further and learns it
from the ``False`` return. Terminal states have no outgoing edges.

Everything here is sync; callers use the ``a*`` wrappers so the ORM does not
touch the event loop. Telemetry is emitted from inside the same sync function
because ``record_event`` does blocking file I/O.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, Optional, Union

from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.db.models import Exists, F, Q
from django.db.models.functions import Now
from django.utils import timezone

from orchestration.endings import Ending, OwnCalls, reason_left
from orchestration.models import Turn
from orchestration.stream_seq import emit_terminal, get_run_seq
from orchestration.telemetry import record_event
from orchestration.turn_leases import (
    PROCESS_OWNER_ID,
    lease_expiry,
    lease_seconds,
)

logger = logging.getLogger(__name__)

TERMINAL_STATES = frozenset({
    "completed", "failed", "cancelled", "superseded", "expired",
})

# Legacy rows (written before leases) are only taken over once their wall-clock
# guard has certainly expired. The margin absorbs clock skew and a worker that
# is still writing its own terminal state.
STALE_TURN_MARGIN_SECONDS = 60

# to-state -> states it may be entered from. A terminal state is never a key,
# so no transition can leave one.
ALLOWED: Dict[str, frozenset] = {
    "running": frozenset({"queued", "paused"}),
    "paused": frozenset({"running"}),
    "committing": frozenset({"running"}),
    "completed": frozenset({"committing"}),
    "failed": frozenset({"running", "committing"}),
    "cancelled": frozenset({"queued", "running", "paused"}),
    # ``running -> superseded`` is written only by ``continue_pause`` (with
    # ``end_reason="continued_pause"``), never through the generic transition.
    "superseded": frozenset({"paused"}),
    "expired": frozenset({"queued", "paused"}),
}

_UNSET = object()

CLAIMED = "claimed"
BUSY_LIVE = "busy_live"
TOOK_OVER = "took_over"
LOST = "lost"

# The ending a person's exact stop writes. It is never `lease_lost`: the two
# are told apart by the cancel flag, not by the loop's stopped_reason (#216b-3).
USER_CANCEL = "user_cancel"

# Test seam for the deterministic claim race: called after the oldest queued
# row is selected and before the conditional update. Production leaves it None.
_CLAIM_RACE_HOOK = None

# Test seam for the deterministic stop-during-resume race: called after the
# reply clock is read and before the swap's compare-and-set. Production leaves
# it None. It runs on the same connection, so it can commit the stop first.
_CONTINUE_RACE_HOOK = None


@dataclass(frozen=True)
class ClaimResult:
    """What one claim attempt did, never a bare ``False`` (#216b-1, R7)."""

    status: str
    turn: Optional[Turn] = None


@dataclass(frozen=True)
class StopResult:
    """What one exact stop did to a key (#216b-3).

    ``flagged`` means a running Turn really carried the flag; the notice may
    only say "stopping" then. ``committing`` and the absence of both mean the
    turn had already moved on, and the notice must say so instead.
    """

    active: bool = False
    flagged: bool = False
    committing: bool = False
    paused: bool = False
    running_turn_id: Optional[str] = None
    queued_cancelled: int = 0


class PauseContinuationLost(Exception):
    """A pause continuation swap lost a compare-and-set; both rows roll back."""


class PauseContinuationStopped(Exception):
    """A person stopped the turn as it was being resumed; never run a step.

    The stop is newer than the reply that asked to continue, so the resume is
    not consent. The caller ends the placeholder and the pause as the person's
    cancel instead of swapping them (#216b-3 round 2, item 1).
    """


class RequestLinkFailed(Exception):
    """The request message could not be linked, so the Turn was rolled back."""


@dataclass(frozen=True)
class TurnRef:
    """A caller's in-memory view of a Turn; ``version`` is the expected fence."""

    id: str
    version: int
    state: str
    stream_seq: int = 0


def _ref(turn: Turn) -> TurnRef:
    return TurnRef(
        id=str(turn.pk), version=turn.version, state=turn.state,
        stream_seq=int(getattr(turn, "stream_seq", 0) or 0),
    )


def create_turn(
    *,
    room_id: Any,
    user_id: Any,
    request_message_id: Optional[int] = None,
    model: str = "",
    budget: Optional[Dict[str, Any]] = None,
) -> Turn:
    """Create the one row for a routed message and link the request atomically.

    The insert and the message link are one write, so another worker can never
    claim a queued row that has no request message yet (#216b-2 r2, item 3).
    """
    with transaction.atomic():
        turn = Turn.objects.create(
            room_id=room_id,
            user_id=user_id,
            state="queued",
            model=(model or "")[:100],
            budget=budget or {},
        )
        if request_message_id is not None:
            if not link_message(str(turn.pk), request_message_id):
                # No request message means no turn: roll the insert back so a
                # claim can never pick a requestless row (#303 r4, item 5).
                raise RequestLinkFailed(request_message_id)
    record_event("turn_created", {
        "turn_id": str(turn.pk),
        "room_id": room_id,
        "user_id": user_id,
        "state": turn.state,
        "schema_version": turn.schema_version,
    })
    return turn


def _active_turn(room_id: Any, user_id: Any) -> Optional[Turn]:
    return (
        Turn.objects.filter(
            room_id=room_id, user_id=user_id, state__in=("running", "committing"),
        )
        .order_by("started_at")
        .first()
    )


def _is_stale(blocker: Turn) -> bool:
    """Legacy 31-minute rule for rows written before leases existed.

    A row with a lease is judged only by that lease, in the database, by the
    reap routine. The lite "any blocker is stale" shortcut is gone: one worker
    is no longer assumed to own every leftover row (#216b-1).
    """
    if blocker.lease_expires_at is not None:
        return False
    if blocker.started_at is None:
        return False
    from orchestration.agent_loop import HARD_TURN_TIMEOUT_SECONDS

    age = (timezone.now() - blocker.started_at).total_seconds()
    return age > HARD_TURN_TIMEOUT_SECONDS + STALE_TURN_MARGIN_SECONDS


def _insert_running(
    *,
    room_id: Any,
    user_id: Any,
    request_message_id: Optional[int],
    model: str,
    budget: Optional[Dict[str, Any]],
) -> Turn:
    with transaction.atomic():
        turn = Turn.objects.create(
            room_id=room_id,
            user_id=user_id,
            state="running",
            model=(model or "")[:100],
            budget=budget or {},
            started_at=timezone.now(),
            attempt=1,
            owner_id=PROCESS_OWNER_ID,
            lease_expires_at=lease_expiry(),
        )
        turn.refresh_from_db(fields=["lease_expires_at"])
        if request_message_id is not None:
            link_message(str(turn.pk), request_message_id)
    return turn


def claim_turn(
    *,
    room_id: Any,
    user_id: Any,
    request_message_id: Optional[int] = None,
    model: str = "",
    budget: Optional[Dict[str, Any]] = None,
) -> ClaimResult:
    """Create the running Turn in one INSERT, taking over a lapsed lease.

    A refused claim (the partial unique constraint) is only a hard refusal when
    the blocking row can still belong to a live worker (``BUSY_LIVE``). A row
    whose lease lapsed is reaped through the one reap routine and the claim is
    retried once (``TOOK_OVER``). Legacy rows without a lease keep the old
    31-minute rule. Paused rows are never touched: they do not conflict with a
    running insert.
    """
    try:
        turn = _insert_running(
            room_id=room_id,
            user_id=user_id,
            request_message_id=request_message_id,
            model=model,
            budget=budget,
        )
        status = CLAIMED
    except IntegrityError:
        blocker = _active_turn(room_id, user_id)
        if blocker is None:
            return ClaimResult(LOST)
        took_over = reap_turn(blocker, require_lapsed=True)
        if not took_over and blocker.lease_expires_at is None and _is_stale(blocker):
            took_over = transition(
                str(blocker.pk), blocker.version, "failed",
                from_state=blocker.state, end_reason="abandoned",
            )
            if took_over:
                emit_terminal(
                    blocker.pk, blocker.room_id, "turn.failed",
                    reason_code="abandoned", partial=bool(blocker.partial),
                )
                expire_queued_for_key(
                    room_id, user_id, timezone.now(), reason="restart",
                )
        if not took_over:
            live = _active_turn(room_id, user_id)
            if live is not None:
                return ClaimResult(BUSY_LIVE)
            # The blocker ended between the read and the conditional update.
            # Nothing owns the key now, so one more insert is a plain claim.
            try:
                turn = _insert_running(
                    room_id=room_id,
                    user_id=user_id,
                    request_message_id=request_message_id,
                    model=model,
                    budget=budget,
                )
            except IntegrityError:
                return ClaimResult(LOST)
            status = CLAIMED
        else:
            try:
                turn = _insert_running(
                    room_id=room_id,
                    user_id=user_id,
                    request_message_id=request_message_id,
                    model=model,
                    budget=budget,
                )
            except IntegrityError:
                return ClaimResult(LOST)
            status = TOOK_OVER
    record_event("turn_created", {
        "turn_id": str(turn.pk),
        "room_id": room_id,
        "user_id": user_id,
        "state": turn.state,
        "schema_version": turn.schema_version,
    })
    return ClaimResult(status, turn)


def link_message(turn_id: str, message_id: Optional[int]) -> bool:
    """Attach a message to a turn without touching the turn row."""
    if message_id is None:
        return False
    from chatbot.models import Message

    return bool(Message.objects.filter(pk=message_id).update(turn_id=turn_id))


def count_queued(room_id: Any, user_id: Any) -> int:
    """How many messages are waiting for this room/user right now."""
    return Turn.objects.filter(
        room_id=room_id, user_id=user_id, state="queued",
    ).count()


def has_paused(room_id: Any, user_id: Any) -> bool:
    """Cheap paused-only check: does this key have a paused Turn?

    One ``EXISTS`` on ``(room, user, state="paused")``. The coordinator uses
    it to skip the paused-turn read when this key is idle (FU-47 c). It
    deliberately ignores queued rows, as every pending read on main does.
    """
    return Turn.objects.filter(
        room_id=room_id, user_id=user_id, state="paused",
    ).exists()


def _sqlite_lacks_returning() -> bool:
    if connection.vendor != "sqlite":
        return False
    import sqlite3

    return sqlite3.sqlite_version_info < (3, 35, 0)


def _db_param(value: Any) -> Any:
    """Bind a datetime the way the ORM stores it (naive UTC on SQLite)."""
    if isinstance(value, datetime):
        return connection.ops.adapt_datetimefield_value(value)
    return value


def _update_queued_returning(
    where: str, params: list, *, state: str, reason: str,
) -> list:
    """End queued rows in one statement; return ``(id, room_id)`` per row changed.

    ``where`` is a constant SQL fragment, never client input. Only the rows the
    UPDATE itself changed are returned, so a row claimed between a caller's
    read and this write is not counted and no false terminal is emitted.
    RETURNING needs SQLite 3.35. Older SQLite runs the same UPDATE with a
    one-off ``owner_id`` tag, reads back the tagged rows, then clears the tag,
    all in one transaction that holds the write lock. No other row can carry
    that tag, so no earlier call's rows are ever returned.
    """
    table = Turn._meta.db_table
    ended_at = timezone.now()
    owner = None if not _sqlite_lacks_returning() else f"expire:{uuid.uuid4().hex}"
    bound = [
        _db_param(value) for value in (state, reason, ended_at, owner, *params)
    ]
    update = (
        f"UPDATE {table} "  # nosec B608 - table name is model metadata
        "SET state=%s, end_reason=%s, version=version+1, ended_at=%s, "
        "owner_id=%s, lease_expires_at=NULL "
        f"WHERE state='queued' AND {where}"
    )
    if owner is None:
        with connection.cursor() as cursor:
            cursor.execute(update + " RETURNING id, room_id", bound)
            rows = cursor.fetchall()
    else:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(update, bound)
            if cursor.rowcount == 0:
                return []
            cursor.execute(
                f"SELECT id, room_id FROM {table} "  # nosec B608 - model metadata
                "WHERE owner_id=%s",
                [owner],
            )
            rows = cursor.fetchall()
            cursor.execute(
                f"UPDATE {table} SET owner_id=NULL "  # nosec B608 - model metadata
                "WHERE owner_id=%s",
                [owner],
            )
    return [(str(uuid.UUID(str(row[0]))), row[1]) for row in rows]


def request_stop_for_key(room_id: Any, user_id: Any) -> StopResult:
    """Flag a running Turn and drop everything waiting for one key.

    The flag is written beside the state, never as a transition: the owner
    still writes the ``cancelled(user_cancel)`` ending with its own version,
    so this write must not bump ``version`` (#216b-3, item 5). The bulk queued
    cancel is the only other write. A pause that waits alongside the running
    turn is reported, and the caller ends it through the existing cancel path.
    """
    if room_id is None:
        return StopResult()
    with transaction.atomic():
        running = (
            Turn.objects.select_for_update()
            .filter(room_id=room_id, user_id=user_id, state="running")
            .order_by("started_at")
            .first()
        )
        committing = Turn.objects.filter(
            room_id=room_id, user_id=user_id, state="committing",
        ).exists()
        paused = Turn.objects.filter(
            room_id=room_id, user_id=user_id, state="paused",
        ).exists()
        # Only an active turn makes this an exact stop. Queued-only or a pause
        # on its own keeps today's path: the stop becomes a Turn and the
        # coordinator handles the queue or the pause honestly.
        active = bool(running is not None or committing)
        if not active:
            return StopResult(paused=paused)

        flagged = False
        running_id = None
        if running is not None:
            updated = Turn.objects.filter(
                pk=running.pk, state="running",
            ).update(cancel_requested_at=timezone.now())
            if updated == 1:
                flagged = True
                running_id = str(running.pk)
            else:
                # The row moved on between the read and the flag write. The
                # common cause is a pause continuation swap: the placeholder
                # was superseded and the paused row is now running. Flag that
                # row so the resumed work inherits the stop (item 1).
                current = (
                    Turn.objects.select_for_update()
                    .filter(
                        room_id=room_id, user_id=user_id, state="running",
                    )
                    .order_by("started_at")
                    .first()
                )
                if current is not None:
                    again = Turn.objects.filter(
                        pk=current.pk, state="running",
                    ).update(cancel_requested_at=timezone.now())
                    if again == 1:
                        flagged = True
                        running_id = str(current.pk)
                if not flagged and not committing:
                    # Say what it moved to instead of claiming a stop happened.
                    committing = Turn.objects.filter(
                        pk=running.pk, state="committing",
                    ).exists()

        cancelled_ids = [pk for pk, _room in _update_queued_returning(
            "room_id=%s AND user_id=%s",
            [room_id, user_id],
            state="cancelled", reason=USER_CANCEL,
        )]
        cancelled = len(cancelled_ids)
    from orchestration.turn_buffer import buffer_room

    room = buffer_room(room_id) if cancelled_ids else None
    for turn_pk in cancelled_ids:
        # A queued turn never ran, so it has no frames to collide with: its
        # terminal uses seq 0 and costs no write.
        from orchestration.stream_seq import broadcast_terminal, build_terminal_frame

        broadcast_terminal(
            room_id,
            build_terminal_frame(
                turn_pk, "turn.cancelled", 0,
                reason=USER_CANCEL, partial=False,
            ),
            room=room,
        )
    return StopResult(
        active=True,
        flagged=flagged,
        committing=committing,
        paused=paused,
        running_turn_id=running_id,
        queued_cancelled=cancelled,
    )


def last_ran_turn_before(
    room_id: Any, user_id: Any, current_turn_id: Any,
) -> Optional[Turn]:
    """The Turn of this key that ran and ended last, other than the current one.

    Used only to decide whether the next turn's model input carries the one
    "the user stopped the earlier request" harness line (#216b-3, item 8).
    Rows that never started (queued-only, and the queued rows a stop cancels),
    rows still open (a waiting pause) and continuation placeholders never
    decide it. It orders by when a row ended, not when it was created: a
    resumed pause keeps its early ``created_at`` but may end after turns that
    ran while it waited. A row created after the current one cannot have run
    and ended before it starts (one active turn per key, FIFO). The caller then
    checks whether this really was a person's stop (flag set).
    """
    return (
        Turn.objects.filter(
            room_id=room_id,
            user_id=user_id,
            started_at__isnull=False,
            ended_at__isnull=False,
        )
        .exclude(pk=current_turn_id)
        .exclude(end_reason="continued_pause")
        .order_by("-ended_at", "-started_at")
        .first()
    )


def claim_next_queued(room_id: Any, user_id: Any) -> Optional[Turn]:
    """Claim the oldest queued Turn for one key, FIFO enforced in the UPDATE.

    The conditional update requires that no older queued row exists for the
    key, so two drainers can race on the same row but only one wins; the loser
    re-reads and either claims the next row or finds the key busy. A key with
    a live running/committing row is left alone: that owner drains it.
    """
    from django.db.models import OuterRef, Subquery

    from chatbot.models import Message

    def _queued():
        # FIFO is keyed on the request message's autoincrement id: it is
        # monotonic even when two rows share a microsecond of created_at. The
        # live-owner check rides in the same SELECT so a claim costs one read
        # for the row and one for the check, not two reads plus a second
        # existence query.
        return (
            Turn.objects.filter(room_id=room_id, user_id=user_id, state="queued")
            .annotate(
                request_id=Subquery(
                    Message.objects.filter(turn_id=OuterRef("pk"))
                    .order_by("id")
                    .values("id")[:1]
                ),
                active_exists=Exists(
                    Turn.objects.filter(
                        room_id=room_id,
                        user_id=user_id,
                        state__in=("running", "committing"),
                    )
                ),
                # This rides in the claim's own SELECT: the coordinator needs
                # it to skip the idle snapshot on a paused key without paying
                # an extra query.
                paused_exists=Exists(
                    Turn.objects.filter(
                        room_id=room_id,
                        user_id=user_id,
                        state="paused",
                    )
                ),
            )
            .order_by("request_id", "created_at", "pk")
            .filter(request_id__isnull=False)
        )

    for _attempt in range(10):
        oldest = _queued().first()
        if oldest is None:
            return None
        if _CLAIM_RACE_HOOK is not None:
            _CLAIM_RACE_HOOK()
        if oldest.active_exists:
            active = (
                Turn.objects.filter(
                    room_id=room_id,
                    user_id=user_id,
                    state__in=("running", "committing"),
                )
                .order_by("started_at")
                .first()
            )
            if active is not None:
                if active.lease_expires_at is not None:
                    # A lapsed owner is taken over by the same reap routine
                    # the periodic sweep uses; a live owner drains it itself.
                    if not reap_turn(active, require_lapsed=True):
                        return None
                    continue
                if _is_stale(active):
                    moved = transition(
                        str(active.pk), active.version, "failed",
                        from_state=active.state, end_reason="abandoned",
                    )
                    if moved:
                        emit_terminal(
                            active.pk, active.room_id, "turn.failed",
                            reason_code="abandoned",
                            partial=bool(active.partial),
                        )
                    continue
            return None
        older = _queued().filter(request_id__lt=oldest.request_id)
        updated = (
            Turn.objects.filter(
                pk=oldest.pk, state="queued", version=oldest.version,
            )
            .filter(~Exists(older))
            .update(
                state="running",
                version=F("version") + 1,
                started_at=Now(),
                attempt=F("attempt") + 1,
                owner_id=PROCESS_OWNER_ID,
                lease_expires_at=lease_expiry(),
            )
        )
        if updated == 1:
            # We know the CAS result: no extra refresh read.
            oldest.state = "running"
            oldest.version += 1
            return oldest
    return None


def _message_sent_at(message_id: Optional[int]):
    """The reply's timestamp, or ``None`` when it cannot be read."""
    if message_id is None:
        return None
    from chatbot.models import Message

    try:
        return (
            Message.objects.filter(pk=message_id)
            .values_list("timestamp", flat=True)
            .first()
        )
    except (ValueError, TypeError):
        return None


def continue_pause(
    placeholder: Turn,
    paused_turn: Turn,
    *,
    message_id: Optional[int] = None,
) -> Optional[TurnRef]:
    """Swap a running placeholder for the paused Turn in one transaction.

    Both compare-and-sets must win or the whole block raises and rolls back, so
    a concurrently continued pause never half-swaps. The claimed placeholder is
    left running for the runner to end honestly (#216b-2, item 4).
    """
    sent_at = _message_sent_at(message_id)
    if _CONTINUE_RACE_HOOK is not None:
        _CONTINUE_RACE_HOOK()
    # A stop is the person changing their mind. It wins only when it is newer
    # than the reply that asked to continue; an older flag was cleared by the
    # newer consent (#216b-3 round 2, item 1 and the lead's resume rule).
    if sent_at:
        allow_flag = Q(cancel_requested_at__isnull=True) | Q(
            cancel_requested_at__lt=sent_at,
        )
        stop_is_newer = Q(cancel_requested_at__gte=sent_at)
    else:
        # No reply clock (a legacy or test caller): the resume itself is the
        # newer consent, so an earlier stop does not block it.
        allow_flag = Q()
        stop_is_newer = None

    with transaction.atomic():
        superseded = (
            Turn.objects.filter(
                pk=placeholder.pk,
                version=placeholder.version,
                state="running",
            )
            .filter(allow_flag)
            .update(
                state="superseded",
                version=F("version") + 1,
                ended_at=Now(),
                end_reason="continued_pause",
                superseded_by_id=paused_turn.pk,
                owner_id=None,
                lease_expires_at=None,
            )
        )
        if superseded != 1:
            if (
                stop_is_newer is not None
                and Turn.objects.filter(pk=placeholder.pk)
                .filter(stop_is_newer).exists()
            ):
                raise PauseContinuationStopped("placeholder")
            raise PauseContinuationLost("placeholder")
        resumed = (
            Turn.objects.filter(
                pk=paused_turn.pk,
                version=paused_turn.version,
                state="paused",
            )
            .filter(allow_flag)
            .update(
                state="running",
                version=F("version") + 1,
                attempt=F("attempt") + 1,
                owner_id=PROCESS_OWNER_ID,
                lease_expires_at=lease_expiry(),
                pause_kind=None,
                pause_expires_at=None,
                paused_at=None,
                cancel_requested_at=None,
                end_reason=None,
            )
        )
        if resumed != 1:
            if (
                stop_is_newer is not None
                and Turn.objects.filter(pk=paused_turn.pk)
                .filter(stop_is_newer).exists()
            ):
                raise PauseContinuationStopped("paused")
            raise PauseContinuationLost("paused")
        if message_id is not None:
            from chatbot.models import Message

            Message.objects.filter(pk=message_id).update(
                turn_id=str(paused_turn.pk),
            )
    record_event("turn_transition", {
        "turn_id": str(placeholder.pk),
        "from": "running",
        "to": "superseded",
        "end_reason": "continued_pause",
        "version": placeholder.version + 1,
    })
    record_event("turn_transition", {
        "turn_id": str(paused_turn.pk),
        "from": "paused",
        "to": "running",
        "end_reason": "continued_pause",
        "version": paused_turn.version + 1,
    })
    if placeholder.room_id is not None:
        # The placeholder ran in this same task, so its counter is here; the
        # resume path must not pay an extra write to number the terminal.
        from orchestration.stream_seq import (
            broadcast_terminal,
            build_terminal_frame,
            clear_run_seq,
            get_run_seq,
        )

        # A placeholder that never sent a frame is adopted silently: it gets
        # no frames of its own (#358 item 2). One that did announce itself
        # still gets its one terminal, after its last frame.
        last_sent = get_run_seq(placeholder.pk)
        seq = 0 if last_sent is None else int(last_sent) + 1
        if last_sent is not None:
            broadcast_terminal(
                placeholder.room_id,
                build_terminal_frame(
                    placeholder.pk, "turn.superseded", seq,
                    by_turn_id=str(paused_turn.pk),
                ),
            )
        clear_run_seq(placeholder.pk)
    return TurnRef(
        id=str(paused_turn.pk),
        version=paused_turn.version + 1,
        state="running",
        stream_seq=paused_turn.stream_seq,
    )


def get_paused_turn(
    room_id: Any, user_id: Any, *, include_expired: bool = False,
) -> Optional[Turn]:
    """The room/user's paused Turn, expiring a stale one lazily on read."""
    turn = (
        Turn.objects.filter(room_id=room_id, user_id=user_id, state="paused")
        .select_related("user", "room")
        .order_by("-created_at")
        .first()
    )
    if turn is None:
        return None
    if _pause_expired(turn):
        expire_pause(turn)
        return turn if include_expired else None
    return turn


def get_expired_pause(
    room_id: Any, user_id: Any, *, within_seconds: int = 86400,
) -> Optional[Turn]:
    """The most recent pause this room/user let expire, for an honest reply.

    The encrypted state is kept on the row so a late reply can be answered
    with the calls that never ran. It is never executable.
    """
    cutoff = timezone.now() - timedelta(seconds=max(0, int(within_seconds)))
    return (
        Turn.objects.filter(
            room_id=room_id,
            user_id=user_id,
            state="expired",
            pause_kind__isnull=False,
            ended_at__gte=cutoff,
        )
        .order_by("-ended_at")
        .first()
    )


def _pause_expired(turn: Turn) -> bool:
    return bool(turn.pause_expires_at and turn.pause_expires_at <= timezone.now())


def pause_ttl_seconds() -> int:
    """One TTL for every pause kind (D7); junk falls back to ten minutes."""
    default = 600
    try:
        value = int(getattr(settings, "AGENT_PAUSE_TTL_SECONDS", default))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def pause_expiry(ttl: Optional[int] = None):
    return timezone.now() + timedelta(seconds=ttl or pause_ttl_seconds())


def _room_key(room_id: Any) -> Optional[str]:
    from chatbot.models import Chatroom
    from users.encryption import TokenEncryption

    if not room_id:
        return None
    try:
        key = (
            Chatroom.objects.filter(pk=room_id)
            .values_list("encryption_key", flat=True)
            .first()
        )
    except Exception:
        return None
    if key and key.startswith("enc:"):
        key = TokenEncryption.safe_decrypt(key[4:], default=None)
    return key or None


def _room_cipher(room_id: Any):
    return _cipher_for_key(_room_key(room_id))


def _room_key_from_room(room: Any) -> Optional[str]:
    """The room's key from an already-loaded row, so no Chatroom read is paid."""
    from users.encryption import TokenEncryption

    key = getattr(room, "encryption_key", None)
    if key and key.startswith("enc:"):
        key = TokenEncryption.safe_decrypt(key[4:], default=None)
    return key or None


def _cipher_for_key(key: Optional[str]):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if not key:
        return None
    try:
        return AESGCM(base64.b64decode(key.encode("utf-8")))
    except Exception:
        return None


def _encode_b64(data: bytes) -> str:
    return base64.b64encode(data).decode("utf-8")


def _state_aad(turn_id: Any) -> Optional[bytes]:
    """The Turn id is authenticated with the ciphertext, so a blob cannot move."""
    return str(turn_id).encode("utf-8") if turn_id else None


def encrypt_paused_state(
    room_id: Any, payload: Dict[str, Any], *, turn_id: Any = None,
) -> Optional[str]:
    """Encrypt the loop state with the room key, as chat messages are (D5).

    The Turn id is bound as associated data, so a stored blob cannot be copied
    onto another Turn without failing decryption.
    """
    cipher = _room_cipher(room_id)
    if cipher is None:
        return None
    try:
        nonce = os.urandom(12)
        body = json.dumps(payload, default=str).encode("utf-8")
        return json.dumps({
            "v": 1,
            "nonce": _encode_b64(nonce),
            "data": _encode_b64(cipher.encrypt(nonce, body, _state_aad(turn_id))),
        })
    except Exception:
        return None


def decrypt_paused_state(
    room_id: Any, blob: Optional[str], *, turn_id: Any = None,
    room_key: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Decrypt a paused state; unreadable means the caller must fail closed.

    ``room_key`` lets a caller that already loaded the room skip the Chatroom
    read; without it the key is fetched as before.
    """
    cipher = _cipher_for_key(room_key) if room_key else _room_cipher(room_id)
    if cipher is None or not blob:
        return None
    try:
        envelope = json.loads(blob)
        nonce = base64.b64decode(envelope["nonce"].encode("utf-8"))
        data = base64.b64decode(envelope["data"].encode("utf-8"))
        return json.loads(
            cipher.decrypt(nonce, data, _state_aad(turn_id)).decode("utf-8")
        )
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning(
            "paused state decrypt failed: %s", type(exc).__name__,
        )
        return None


def get_turn(turn_id: Any) -> Optional[Turn]:
    if not turn_id:
        return None
    try:
        return Turn.objects.filter(pk=turn_id).first()
    except (ValueError, TypeError):
        return None


def get_turn_paused_state(turn: Optional[Turn]) -> Optional[Dict[str, Any]]:
    if turn is None:
        return None
    return decrypt_paused_state(
        turn.room_id, turn.paused_state_enc, turn_id=turn.pk,
    )


def approval_short_id_for_turn(
    turn: Optional[Turn], *, room_key: Optional[str] = None,
) -> str:
    """The approval pause's short id, read before any exit's CAS.

    A paused->ended CAS clears the encrypted state, so every exit reads this
    while the Turn still carries its pause. A budget or quota pause has none.
    ``room_key`` skips the Chatroom read when the caller already loaded it.
    """
    if turn is None or getattr(turn, "pause_kind", None) != "approval":
        return ""
    if room_key is None:
        state = get_turn_paused_state(turn)
    else:
        state = decrypt_paused_state(
            turn.room_id, turn.paused_state_enc, turn_id=turn.pk,
            room_key=room_key,
        )
    if not state:
        return ""
    return str(state.get("approval_short_id") or "")


def approval_short_id_from_state(state: Any) -> str:
    """The short id from an already-decrypted ``LoopState``, or ``''``."""
    return str(getattr(state, "approval_short_id", "") or "")


def pause_turn(
    turn_id: Any,
    expected_version: int,
    *,
    state_payload: Dict[str, Any],
    pause_kind: str,
    ttl: Optional[int] = None,
    tainted: bool = False,
    budget: Optional[Dict[str, Any]] = None,
    active_seconds: Optional[float] = None,
) -> bool:
    """Persist a pause as the Turn's encrypted resting state.

    The state is encrypted before the compare-and-set, so a failed encryption
    refuses the pause instead of writing plaintext (fail closed).
    """
    turn = get_turn(turn_id)
    if turn is None:
        return False
    encrypted = encrypt_paused_state(
        turn.room_id, state_payload, turn_id=turn.pk,
    )
    if encrypted is None:
        return False
    expires_at = pause_expiry(ttl)
    # Keep every other field already in the Turn's budget snapshot; a pause
    # refreshes the token budget rather than replacing the whole record.
    merged_budget = dict(turn.budget or {})
    if budget is not None:
        merged_budget.update(budget)
    return transition(
        str(turn.pk),
        expected_version,
        "paused",
        from_state="running",
        pause_kind=pause_kind,
        pause_expires_at=expires_at,
        paused_state_enc=encrypted,
        tainted=bool(tainted),
        budget=merged_budget,
        active_seconds=active_seconds if active_seconds is not None else 0.0,
    )


def update_paused_state(
    turn_id: Any, state_payload: Dict[str, Any], *, expected_version: Any = None,
) -> bool:
    """Refresh the resting state without moving the Turn (crash markers).

    ``expected_version`` makes the write a compare-and-set on the Turn's fence,
    so a stale writer cannot overwrite a newer state.
    """
    turn = get_turn(turn_id)
    if turn is None:
        return False
    encrypted = encrypt_paused_state(
        turn.room_id, state_payload, turn_id=turn.pk,
    )
    if encrypted is None:
        return False
    query = Turn.objects.filter(pk=turn.pk, state__in=("paused", "running"))
    if expected_version is not None:
        query = query.filter(version=expected_version)
    return bool(query.update(paused_state_enc=encrypted))


def clear_paused_state(turn_id: Any) -> bool:
    if not turn_id:
        return False
    try:
        return bool(
            Turn.objects.filter(pk=turn_id).update(paused_state_enc=None)
        )
    except (ValueError, TypeError):
        return False


def expire_pause(turn: Turn) -> bool:
    """Move a stale pause to ``expired`` once, keeping its state for a reply."""
    short_id = approval_short_id_for_turn(turn)
    moved = transition(
        str(turn.pk),
        turn.version,
        "expired",
        from_state="paused",
        end_reason="pause_expired",
    )
    if moved:
        before = (
            [{
                "type": "approval.resolved", "approval_id": short_id,
                "decision": "expired", "by": None,
            }]
            if short_id else []
        )
        emit_terminal(
            turn.pk, turn.room_id, "turn.expired", before=before,
            room=getattr(turn, "room", None),
            reason="pause_expired",
        )
    return moved


def supersede_pause(turn: Turn, by_turn_id: Any) -> bool:
    # get_paused_turn loads user and room with the row, so the production path
    # (the loop's own pause write) reads nothing here. The second decrypt is in
    # memory with the loaded key.
    if getattr(turn, "pause_kind", None) == "approval":
        room = getattr(turn, "room", None)
        short_id = (
            approval_short_id_for_turn(
                turn, room_key=_room_key_from_room(room) or "",
            )
            if room is not None else ""
        )
        by = getattr(getattr(turn, "user", None), "username", None)
    else:
        short_id = ""
        by = None
    moved = transition(
        str(turn.pk),
        turn.version,
        "superseded",
        from_state="paused",
        end_reason="superseded",
        superseded_by_id=by_turn_id,
    )
    if moved:
        before = (
            [{
                "type": "approval.resolved", "approval_id": short_id,
                "decision": "superseded", "by": by,
            }]
            if short_id else []
        )
        emit_terminal(
            turn.pk, turn.room_id, "turn.superseded", before=before,
            room=getattr(turn, "room", None),
            by_turn_id=str(by_turn_id) if by_turn_id else None,
        )
    return moved


def transition(
    turn_id: str,
    expected_version: int,
    to_state: str,
    *,
    from_state: Optional[str] = None,
    end_reason: Any = _UNSET,
    pause_kind: Any = _UNSET,
    partial: Any = _UNSET,
    started_at: Any = _UNSET,
    ended_at: Any = _UNSET,
    active_seconds: Any = _UNSET,
    budget: Any = _UNSET,
    tainted: Any = _UNSET,
    model: Any = _UNSET,
    pause_expires_at: Any = _UNSET,
    paused_state_enc: Any = _UNSET,
    paused_at: Any = _UNSET,
    superseded_by_id: Any = _UNSET,
    stream_seq: Any = _UNSET,
) -> bool:
    """Move a turn with one compare-and-set write.

    Returns ``True`` only when this caller won the race. A lost race changes
    nothing in the database and emits no telemetry.
    """
    allowed_from = ALLOWED.get(to_state)
    if not allowed_from:
        return False

    updates: Dict[str, Any] = {
        "state": to_state,
        "version": F("version") + 1,
    }
    if to_state == "running":
        updates["attempt"] = F("attempt") + 1

    optional = {
        "end_reason": end_reason,
        "pause_kind": pause_kind,
        "partial": partial,
        "started_at": started_at,
        "ended_at": ended_at,
        "active_seconds": active_seconds,
        "budget": budget,
        "tainted": tainted,
        "model": model,
        "pause_expires_at": pause_expires_at,
        "paused_state_enc": paused_state_enc,
        "paused_at": paused_at,
        "superseded_by_id": superseded_by_id,
        "stream_seq": stream_seq,
    }
    for field, value in optional.items():
        if value is not _UNSET:
            updates[field] = value

    # The run's in-memory high-water mark rides the commit CAS rather than a
    # second write. A pause is different: its ``turn.paused`` number is only
    # known after the frame is rendered, so the coordinator writes it before
    # sending (one write per pause). A writer outside the run has no counter
    # here and takes its own number with an atomic increment when it emits.
    if "stream_seq" not in updates:
        run_seq = get_run_seq(turn_id)
        if run_seq is not None and to_state in ("committing", "completed"):
            updates["stream_seq"] = int(run_seq)

    # Every pause edge stamps when it happened, and a resume clears the stamp.
    # The stamp is the app host's clock, the same clock as a message timestamp,
    # so a budget/quota "continue" can be checked against it (#216b-3, item 6).
    if to_state == "paused" and "paused_at" not in updates:
        updates["paused_at"] = timezone.now()
    elif to_state == "running" and "paused_at" not in updates:
        updates["paused_at"] = None
    if to_state == "running":
        # A stop that landed just before a pause edge must not end the resumed
        # turn: the resume is consent that postdates the pause, so it is newer.
        updates["cancel_requested_at"] = None

    # Ownership follows the running/committing states. A pause or a terminal
    # edge gives the row back, so no heartbeat and no lease survives it.
    if to_state == "running":
        updates["owner_id"] = PROCESS_OWNER_ID
        updates["lease_expires_at"] = lease_expiry()
    elif to_state == "paused" or to_state in TERMINAL_STATES:
        updates["owner_id"] = None
        updates["lease_expires_at"] = None

    if to_state in TERMINAL_STATES and ended_at is _UNSET:
        updates["ended_at"] = timezone.now()
    # A finished turn keeps no resting state. ``expired`` and ``superseded``
    # keep theirs briefly so a late reply can be answered honestly.
    if (
        to_state in ("completed", "failed", "cancelled")
        and "paused_state_enc" not in updates
    ):
        updates["paused_state_enc"] = None

    try:
        with transaction.atomic():
            updated = (
                Turn.objects.filter(
                    pk=turn_id,
                    version=expected_version,
                    state__in=allowed_from,
                ).update(**updates)
            )
    except (ValueError, TypeError, IntegrityError):
        # A malformed id, an unusable value or a losing insert against the
        # partial unique constraint is a lost write, not a crash.
        return False

    if updated != 1:
        return False

    event = "turn_paused" if to_state == "paused" else "turn_transition"
    payload = {
        "turn_id": str(turn_id),
        "from": from_state,
        "to": to_state,
        "pause_kind": updates.get("pause_kind"),
        "end_reason": updates.get("end_reason"),
        "partial": bool(updates.get("partial")) if "partial" in updates else None,
        "version": expected_version + 1,
    }
    record_event(event, payload)
    return True


def advance(ref: TurnRef, to_state: str, **kwargs) -> Optional[TurnRef]:
    """Transition a ``TurnRef`` and return the new ref, or ``None`` on loss."""
    if not transition(ref.id, ref.version, to_state, from_state=ref.state, **kwargs):
        return None
    return TurnRef(id=ref.id, version=ref.version + 1, state=to_state)


def finalize_turn(
    turn_id: str, expected_version: int, *, reply_saved: bool, own: Optional[OwnCalls] = None,
) -> Union[Ending, bool]:
    """Record the committing turn's true ending after the reply is persisted.

    ``own`` is what the run itself knows of its calls. False: this writer did not end the turn, either because
    another one did, or because the record could not be read. The cleanup then tries again.
    """
    reason = "reply_not_saved"
    if reply_saved:
        try:
            reason = reason_left(turn_id, own)
        except Exception as exc:
            logger.warning("Turn not ended, its calls could not be read: %s", type(exc).__name__)
            return False
    if reason:
        moved = transition(
            turn_id, expected_version, "failed", from_state="committing", end_reason=reason, partial=True,
        )
    else:
        moved = transition(turn_id, expected_version, "completed", from_state="committing")
    return Ending(reason) if moved else False


REAP_NOTICE = (
    "I stopped partway through this because the server restarted. Some steps "
    "may already have run, so check before asking again."
)


def _queued_notice(expired_queued: int) -> str:
    return (
        f"{expired_queued} waiting message(s) weren't answered; please send "
        "them again."
    )


def _notice_text(expired_queued: int, *, completed: bool = False) -> str:
    if completed:
        # The turn's own reply was already saved; only the dropped queued
        # messages need explaining (item 9).
        return _queued_notice(expired_queued)
    if expired_queued:
        return f"{REAP_NOTICE} {_queued_notice(expired_queued)}"
    return REAP_NOTICE


def _saved_reply_message_id(turn_id: Any) -> Optional[int]:
    """The Kazi-authored reply saved *after* the turn's latest human message.

    A ``turn_notice`` may now be linked to a Turn, but only after its
    ``failed(error)`` transition returned True. A reaper that read the row as
    ``committing`` before that write can still count the notice; its
    conditional update then rejects the stale state, so the Turn stays failed.
    A running or committing Turn can otherwise only carry its reply. The
    request message belongs to a human member, so it is never mistaken for the
    reply. The latest linked human message is the one that resumed the turn, so
    the "Please confirm…" reply of a segment that ended paused is never
    counted (M1).
    """
    from chatbot.models import Message

    messages = Message.objects.filter(turn_id=turn_id)
    latest_human = (
        messages.exclude(member__User__username="kazi")
        .order_by("-timestamp")
        .values_list("timestamp", flat=True)
        .first()
    )
    replies = messages.filter(member__User__username="kazi")
    if latest_human is not None:
        replies = replies.filter(timestamp__gt=latest_human)
    return replies.order_by("-timestamp").values_list("pk", flat=True).first()


def expire_queued_for_key(
    room_id: Any, user_id: Any, cutoff, *, reason: str = "restart",
) -> int:
    """Expire one key's queued rows created before ``cutoff`` (one UPDATE)."""
    if room_id is None:
        return 0
    expired_ids = [pk for pk, _room in _update_queued_returning(
        "room_id=%s AND user_id=%s AND created_at < %s",
        [room_id, user_id, cutoff],
        state="expired", reason=reason,
    )]
    from orchestration.turn_buffer import buffer_room

    room = buffer_room(room_id) if expired_ids else None
    for turn_pk in expired_ids:
        from orchestration.stream_seq import broadcast_terminal, build_terminal_frame

        broadcast_terminal(
            room_id,
            build_terminal_frame(turn_pk, "turn.expired", 0, reason=reason),
            room=room,
        )
    return len(expired_ids)


def expire_all_queued_for_key(
    room_id: Any, user_id: Any, *, reason: str = "restart", notify: bool = True,
) -> int:
    """Expire every queued row for one key and optionally save the notice.

    Used when this process stops draining: the rows it leaves behind must end
    with the same honest "N waiting messages" line as a reaped key, not
    silently (#216b-2 r2, item 2). ``notify=False`` lets the shutdown path save
    one notice for the ended turn and its waiting rows together.
    """
    if room_id is None:
        return 0
    queued_ids = [pk for pk, _room in _update_queued_returning(
        "room_id=%s AND user_id=%s",
        [room_id, user_id],
        state="expired", reason=reason,
    )]
    count = len(queued_ids)
    if count == 0:
        return 0
    try:
        representative = get_turn(queued_ids[0])
        if notify and representative is not None:
            _save_reap_notice(representative, count)
    except Exception as exc:
        # The rows are already ended: their terminals go out regardless.
        logger.warning("Queued-expiry notice not saved: %s", type(exc).__name__)
    from orchestration.turn_buffer import buffer_room

    room = buffer_room(room_id)
    for turn_pk in queued_ids:
        from orchestration.stream_seq import broadcast_terminal, build_terminal_frame

        broadcast_terminal(
            room_id,
            build_terminal_frame(turn_pk, "turn.expired", 0, reason=reason),
            room=room,
        )
    return count


def _save_reap_notice(
    turn: Turn, expired_queued: int, *, completed: bool = False,
) -> bool:
    """Save and broadcast one ``turn_notice`` for a reaped key."""
    from chatbot.kazi_messages import (
        KaziMessageError,
        ORIGIN_TURN_NOTICE,
        persist_kazi_message,
    )
    from chatbot.models import Chatroom

    if turn.room_id is None:
        return False
    room = Chatroom.objects.filter(pk=turn.room_id).first()
    if room is None:
        return False
    try:
        persist_kazi_message(
            room,
            content=_notice_text(expired_queued, completed=completed),
            origin=ORIGIN_TURN_NOTICE,
        )
    except KaziMessageError:
        logger.warning("Reap notice not saved: the room key is unavailable")
        return False
    except Exception as exc:
        logger.warning("Reap notice not saved: %s", type(exc).__name__)
        return False
    return True


def _representative_turn(
    room_id: Any, user_id: Any, turn_id: Any = None,
):
    turn = get_turn(turn_id) if turn_id else None
    if turn is None:
        turn = (
            Turn.objects.filter(room_id=room_id, user_id=user_id)
            .order_by("-created_at")
            .first()
        )
    return turn


def save_shutdown_notice(
    room_id: Any, user_id: Any, expired_queued: int, *, turn_id: Any = None,
) -> bool:
    """Save one notice for a turn the shutdown cut off (and its waiting rows).

    The text and the save path are the reaper's (``_save_reap_notice``), so a
    shutdown ending and a later reap can never produce two different stories.
    """
    turn = _representative_turn(room_id, user_id, turn_id)
    if turn is None:
        return False
    return _save_reap_notice(turn, expired_queued)


def save_orphan_notice(
    room_id: Any, user_id: Any, expired_queued: int, *, turn_id: Any = None,
) -> bool:
    """Plain waiting-messages notice for queued rows that never ran.

    An orphaned queued message was never dispatched, so the reaper's "some
    steps may already have run" line would be false. ``completed=True`` is the
    waiting-only form of the same helper/text.
    """
    turn = _representative_turn(room_id, user_id, turn_id)
    if turn is None:
        return False
    return _save_reap_notice(turn, expired_queued, completed=True)


def reap_turn(
    turn: Turn,
    *,
    require_lapsed: bool = True,
    foreign_owner: bool = False,
) -> bool:
    """End one lapsed active Turn with a single conditional UPDATE.

    ``running`` becomes ``failed(lease_lost, partial=True)``. ``committing``
    ends as its calls say when its reply is already saved, otherwise
    ``failed(lease_lost)``. If those calls cannot be read, the row stays as it
    is for the next round. The update re-checks the row's state and (when
    required) its lapsed lease, so a row renewed after the caller's read is
    never reaped. The key's earlier queued rows expire and one notice is saved.
    """
    if turn.state not in ("running", "committing"):
        return False
    reply_id = (
        _saved_reply_message_id(turn.pk)
        if turn.state == "committing" else None
    )
    ending = None
    if turn.state == "committing" and reply_id is not None:
        try:
            ending = Ending(reason_left(turn.pk))
        except Exception as exc:
            logger.warning("Turn not reaped, its calls could not be read: %s", type(exc).__name__)
            return False
        target = "failed" if ending.reason else "completed"
        updates: Dict[str, Any] = {"end_reason": ending.reason, "partial": True} if ending.reason else {}
    else:
        target = "failed"
        updates = {
            "end_reason": "lease_lost",
            "partial": turn.state == "running",
        }

    filters: Dict[str, Any] = {"pk": turn.pk, "state": turn.state}
    if require_lapsed:
        filters["lease_expires_at__isnull"] = False
        filters["lease_expires_at__lt"] = Now()
    query = Turn.objects.filter(**filters)
    if foreign_owner:
        query = query.exclude(owner_id=PROCESS_OWNER_ID)

    updates.update({
        "state": target,
        "version": F("version") + 1,
        "ended_at": Now(),
        "owner_id": None,
        "lease_expires_at": None,
        "paused_state_enc": None,
    })
    try:
        updated = query.update(**updates)
    except (ValueError, TypeError, IntegrityError):
        return False
    if updated != 1:
        return False

    cutoff = turn.lease_expires_at or timezone.now()
    try:
        expired = expire_queued_for_key(
            turn.room_id, turn.user_id, cutoff, reason="restart",
        )
    except Exception as exc:
        # This writer won the reap: its terminal must still go out below.
        logger.warning("Queued expiry after a reap failed: %s", type(exc).__name__)
        expired = 0
    record_event("turn_transition", {
        "turn_id": str(turn.pk),
        "from": turn.state,
        "to": target,
        "end_reason": updates.get("end_reason"),
        "partial": bool(updates.get("partial")),
        "version": turn.version + 1,
        "reaped": True,
    })
    # A turn with its reply saved already gave the user that reply; a notice
    # would be false. It is still needed when queued messages were dropped.
    if ending is None or expired:
        try:
            _save_reap_notice(turn, expired, completed=ending is not None)
        except Exception as exc:
            logger.warning("Reap notice not saved: %s", type(exc).__name__)
    if turn.room_id is not None:
        if ending is not None:
            frame_type, fields = ending.frame(reply_id)
            emit_terminal(turn.pk, turn.room_id, frame_type, **fields)
        else:
            emit_terminal(
                turn.pk, turn.room_id, "turn.failed",
                reason_code=updates.get("end_reason") or "lease_lost",
                partial=bool(updates.get("partial")),
            )
    return True


def reap_lapsed_turns() -> Dict[str, int]:
    """The periodic sweep: lapsed active rows, orphans and room-gone queued."""
    reaped = 0
    candidates = list(
        Turn.objects.filter(
            state__in=("running", "committing"),
            lease_expires_at__isnull=False,
            lease_expires_at__lt=Now(),
        )
    )
    for turn in candidates:
        if reap_turn(turn, require_lapsed=True):
            reaped += 1

    orphaned = 0
    cutoff = Now() - timedelta(seconds=2 * lease_seconds())
    orphans = list(
        Turn.objects.filter(
            state="queued",
            room__isnull=False,
            created_at__lt=cutoff,
        )
    )
    orphan_counts: Dict[tuple, int] = {}
    from orchestration.turn_buffer import buffer_room

    orphan_rooms: Dict[Any, Any] = {}
    for turn in orphans:
        live = Turn.objects.filter(
            Q(lease_expires_at__isnull=True) | Q(lease_expires_at__gt=Now()),
            room_id=turn.room_id,
            user_id=turn.user_id,
            state__in=("running", "committing"),
        ).exists()
        if live:
            continue
        updated = Turn.objects.filter(
            pk=turn.pk, state="queued",
        ).update(
            state="expired",
            end_reason="restart",
            version=F("version") + 1,
            ended_at=Now(),
            owner_id=None,
            lease_expires_at=None,
        )
        if updated:
            orphaned += updated
            from orchestration.stream_seq import (
                broadcast_terminal,
                build_terminal_frame,
            )

            # A queued turn never ran: only its terminal, at seq 0, no write.
            broadcast_terminal(
                turn.room_id,
                build_terminal_frame(
                    turn.pk, "turn.expired", 0, reason="restart",
                ),
                room=buffer_room(turn.room_id, orphan_rooms),
            )
            key = (turn.room_id, turn.user_id)
            orphan_counts[key] = orphan_counts.get(key, 0) + updated
    for (room_id, user_id), count in orphan_counts.items():
        # A queued orphan never ran, so it gets the waiting-only text; one bad
        # notice must not abort the room_gone step below (#303 r5, item 1).
        try:
            save_orphan_notice(room_id, user_id, count)
        except Exception:
            logger.exception(
                "Orphan notice not saved for room %s user %s",
                room_id, user_id,
            )

    room_gone = Turn.objects.filter(
        state="queued", room__isnull=True,
    ).update(
        state="expired",
        end_reason="room_gone",
        version=F("version") + 1,
        ended_at=Now(),
        owner_id=None,
        lease_expires_at=None,
    )
    return {
        "reaped": reaped,
        "orphaned": orphaned,
        "room_gone": room_gone,
    }


def reap_boot_rows() -> Dict[str, int]:
    """Lite boot sweep: end anything a previous boot left behind (#216b-1)."""
    reaped = 0
    candidates = list(
        Turn.objects.filter(
            state__in=("running", "committing"),
        ).exclude(owner_id=PROCESS_OWNER_ID)
    )
    for turn in candidates:
        if reap_turn(turn, require_lapsed=False, foreign_owner=True):
            reaped += 1

    # Room-gone rows must be claimed before the broad queued update, or they
    # would be labelled ``restart`` and the ``room_gone`` count would be zero.
    room_gone = Turn.objects.filter(
        state="queued", room__isnull=True,
    ).update(
        state="expired",
        end_reason="room_gone",
        version=F("version") + 1,
        ended_at=Now(),
        owner_id=None,
        lease_expires_at=None,
    )
    restart_rows = _update_queued_returning(
        "room_id IS NOT NULL AND (owner_id IS NULL OR owner_id != %s)",
        [PROCESS_OWNER_ID],
        state="expired", reason="restart",
    )
    expired = len(restart_rows)
    if restart_rows:
        # Only rows this UPDATE changed get a frame, and the UPDATE returned
        # their rooms, so no follow-up read can lose them.
        from orchestration.stream_seq import (
            broadcast_terminal,
            build_terminal_frame,
        )
        from orchestration.turn_buffer import buffer_room

        boot_rooms: Dict[Any, Any] = {}
        for turn_pk, room_id in restart_rows:
            if room_id is not None:
                broadcast_terminal(
                    room_id,
                    build_terminal_frame(
                        turn_pk, "turn.expired", 0, reason="restart",
                    ),
                    room=buffer_room(room_id, boot_rooms),
                )
    return {"reaped": reaped, "queued": expired, "room_gone": room_gone}


async def acreate_turn(**kwargs) -> Turn:
    return await sync_to_async(create_turn)(**kwargs)


async def aclaim_turn(**kwargs) -> ClaimResult:
    return await sync_to_async(claim_turn)(**kwargs)


async def afinalize_turn(
    turn_id: str, expected_version: int, *, reply_saved: bool, own: Optional[OwnCalls] = None,
) -> Union[Ending, bool]:
    return await sync_to_async(finalize_turn)(
        turn_id, expected_version, reply_saved=reply_saved, own=own,
    )


async def alink_message(turn_id: str, message_id: Optional[int]) -> bool:
    return await sync_to_async(link_message)(turn_id, message_id)


async def aget_paused_turn(
    room_id: Any, user_id: Any, *, include_expired: bool = False,
) -> Optional[Turn]:
    return await sync_to_async(get_paused_turn)(
        room_id, user_id, include_expired=include_expired,
    )


async def atransition(turn_id: str, expected_version: int, to_state: str, **kwargs) -> bool:
    return await sync_to_async(transition)(turn_id, expected_version, to_state, **kwargs)


async def aget_turn(turn_id: Any) -> Optional[Turn]:
    return await sync_to_async(get_turn)(turn_id)


async def aget_turn_paused_state(turn: Optional[Turn]) -> Optional[Dict[str, Any]]:
    return await sync_to_async(get_turn_paused_state)(turn)


async def apause_turn(*args, **kwargs) -> bool:
    return await sync_to_async(pause_turn)(*args, **kwargs)


async def aupdate_paused_state(
    turn_id: Any, state_payload: Dict[str, Any], *, expected_version: Any = None,
) -> bool:
    return await sync_to_async(update_paused_state)(
        turn_id, state_payload, expected_version=expected_version,
    )


async def aclear_paused_state(turn_id: Any) -> bool:
    return await sync_to_async(clear_paused_state)(turn_id)


async def aexpire_pause(turn: Turn) -> bool:
    return await sync_to_async(expire_pause)(turn)


async def asupersede_pause(turn: Turn, by_turn_id: Any) -> bool:
    return await sync_to_async(supersede_pause)(turn, by_turn_id)


async def aget_expired_pause(
    room_id: Any, user_id: Any, *, within_seconds: int = 86400,
) -> Optional[Turn]:
    return await sync_to_async(get_expired_pause)(
        room_id, user_id, within_seconds=within_seconds,
    )


def ref_from_turn(turn: Turn) -> TurnRef:
    return _ref(turn)


def legal_from(to_state: str) -> Iterable[str]:
    return ALLOWED.get(to_state, frozenset())
