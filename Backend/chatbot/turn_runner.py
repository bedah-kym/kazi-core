"""The turn runner: a claimed Turn leaves the socket's dispatch loop (#216b-2).

``ChatConsumer`` validates the frame, saves the message and a ``queued`` Turn,
then submits the key here and returns. A per-key drainer claims the oldest
queued row FIFO, rebuilds the turn from the database and hands it to the
coordinator with ownership already taken. The socket is free to read frames
while that runs, and a second worker can never run the same message.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import weakref
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, Tuple

from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from channels.layers import get_channel_layer

from orchestration.endings import REASONS, Ending, OwnCalls
from orchestration.models import Turn
from orchestration.turns import (
    PauseContinuationLost,
    TurnRef,
    claim_next_queued,
    continue_pause as continue_pause_turn,
    count_queued,
    create_turn,
    expire_all_queued_for_key,
    transition,
)
from orchestration.turn_leases import (
    cancel_requested,
    register_live_turn,
    request_cancel,
    shutdown_grace_seconds,
    unregister_live_turn,
)

from .history import DECRYPT_FAILED, decrypt_stored, get_history_rows
from .kazi_messages import (
    KAZI_USERNAME,
    ORIGIN_TURN,
    ORIGIN_TURN_NOTICE,
    KaziMessageError,
    broadcast_kazi_message,
    persist_kazi_message,
)
from .models import Chatroom, Message
from .pictures import recent_pictures
from .stream_protocol import (
    TRANSPORT_SEND_SECONDS,
    GroupStreamTransport,
    TurnEvent,
    build_stream_sink,
    send_through_cancel,
)
from .transcript import build_history_messages, has_several_speakers, strip_wake_word

logger = logging.getLogger(__name__)

QUEUED_NOTICE = "[Harness: queued (position {position}).]"
QUEUE_FULL_NOTICE = (
    "You already have {cap} messages waiting; this one won't be answered. "
    "Send it again after the current reply."
)
DISARM_FAILED_NOTICE = (
    "I couldn't confirm autopilot was disarmed. Disarm it from the operations "
    "inbox to be sure."
)
RECORD_FAILED_NOTICE = (
    "I couldn't record this message, so nothing was run. Please try again."
)
# The exact-stop notice (#216b-3). A step already running may still finish,
# and nothing after it starts. A committing or ended turn says that instead.
STOP_NOTICE = (
    "Stopped: nothing after this will start, and a step already running "
    "may still finish."
)
STOP_COMMITTING_NOTICE = (
    "That reply is already being saved, so it will finish."
)
STOP_ENDED_NOTICE = "That request had already finished."
STOP_FAILED_NOTICE = (
    "I couldn't confirm the stop, so the current reply may still finish."
)
# A stop's notice follows the reply it cut, but never waits longer than this.
# Another worker reads the stop flag every 2 s and may take 1 s to close its
# model stream, so 4 s leaves time to save the reply. A tool step that is still
# running may take longer; then the user gets the notice first.
STOP_NOTICE_WAIT_SECONDS = 4.0
# How often to look for a turn that another worker runs; this one is woken.
STOP_NOTICE_POLL_SECONDS = 0.25
STOP_TURN_DONE_KEY = "kazi:stop-turn-done:{turn_id}"


def _frame_of(
    written: Any, frame_type: str, fields: Dict[str, Any],
) -> Tuple[str, Dict[str, Any]]:
    """The frame for an ending that was written: one that read the calls says itself which it is."""
    if isinstance(written, Ending) and not frame_type:
        return written.frame(fields["final_message_id"])
    return frame_type, fields


class StopNotice(str):
    """A stop's notice text, and the running turn whose reply it must follow."""

    wait_turn_id: Optional[str] = None


def _mark_stop_turns_done(turn_ids: Set[str]) -> None:
    from django.core.cache import cache

    cache.set_many(
        {STOP_TURN_DONE_KEY.format(turn_id=tid): 1 for tid in turn_ids},
        timeout=60,
    )


def _stop_turn_done(turn_id: str) -> bool:
    from django.core.cache import cache

    return bool(cache.get(STOP_TURN_DONE_KEY.format(turn_id=turn_id)))


def _turn_completed(turn_id: str) -> bool:
    """Whether one turn ended with its reply saved. Closes the connection: on Postgres this runs on a worker thread."""
    from django.db import connection

    try:
        return Turn.objects.filter(Q(state="completed") | Q(end_reason__in=REASONS), pk=turn_id).exists()
    finally:
        if not _writes_are_thread_sensitive():
            connection.close()


async def _poll_stop_turn_done(turn_id: str) -> None:
    while True:
        try:
            if await sync_to_async(
                _stop_turn_done, thread_sensitive=False,
            )(turn_id):
                return
            # A reply that finished as the stop landed leaves no mark. Its row turns ``completed``, or partly
            # done, after the reply is saved; ``cancelled`` is written before that, so it must not count here.
            if await sync_to_async(
                _turn_completed, thread_sensitive=_writes_are_thread_sensitive(),
            )(turn_id):
                return
        except Exception as exc:
            logger.warning("Stopped-turn check failed: %s", type(exc).__name__)
        await asyncio.sleep(STOP_NOTICE_POLL_SECONDS)


async def deliver_stop_notice(room_id: Any, notice: str) -> None:
    """Save a directive's notice now, or after the reply its stop cut."""
    turn_id = getattr(notice, "wait_turn_id", None)
    if turn_id:
        get_turn_runner().defer_stop_notice(room_id, str(notice), turn_id)
        return
    await sync_to_async(_persist_immediate_notice)(room_id, str(notice))


# A claim that keeps failing retries the same drainer with this backoff.
CLAIM_RETRY_BASE_SECONDS = 2
CLAIM_RETRY_MAX_SECONDS = 60


async def _read_untrusted_before(room, turn_id, history_rows) -> bool:
    """Whether this turn read untrusted text before it waited for a yes: the answer after the yes may repeat it (#636).

    A call leaves a row that says so. A picture leaves only the sign on the message that asked, which is mostly still
    among the messages that were read for this run.
    """
    asked = [extra for *_row, extra in history_rows if extra and str(extra.get("turn_id")) == str(turn_id)]
    if asked:
        return any(extra.get("untrusted") for extra in asked)

    def stored() -> bool:
        parts = [decrypt_stored(room, message) for message in Message.objects.filter(turn_id=turn_id)]
        return any(content == DECRYPT_FAILED or payload.get("untrusted") for content, payload in parts)

    try:
        return await sync_to_async(stored)()
    except Exception as exc:
        logger.warning("The earlier messages of a turn could not be read: %s", type(exc).__name__)
        return True


def save_turn_reply(room, result, *, user_id):
    """Persist the reply and attach the Turn's rows to this message segment.

    This is the one save path: the runner and the tests both call it, so a test
    cannot re-implement the arguments and miss a change to them. The runner sets
    ``result.broadcast_saved = False`` and announces the saved message through
    the turn's stream sink instead.
    """
    if not (result.persist and (result.full_response or "").strip()):
        return None
    broadcast = bool(getattr(result, "broadcast_saved", True))
    recorded = result.tool_calls_recorded
    has_range = (
        result.tool_seq_first is not None and result.tool_seq_last is not None
    )
    if not recorded or not result.turn_id or not has_range:
        # No typed rows to link (or no range): keep the legacy payload only when
        # there is nothing typed to replay.
        try:
            return persist_kazi_message(
                room,
                content=result.full_response,
                origin=ORIGIN_TURN,
                turn=result.turn_id or None,
                model_text=result.model_text,
                harness_text=result.harness,
                narration_text=result.narration,
                tools=result.tools,
                by=user_id,
                untrusted=result.read_untrusted,
                broadcast=broadcast,
            )
        except KaziMessageError:
            logger.warning("AI reply not saved: room key unavailable")
            return None

    # One transaction: either the reply and its segment's rows are linked, or
    # neither is saved. A failed link falls back to the legacy tools payload so
    # the segment still replays something.
    from orchestration.tool_calls import link_turn_calls_to_message

    class _LinkFailed(Exception):
        pass

    try:
        with transaction.atomic():
            message = persist_kazi_message(
                room,
                content=result.full_response,
                origin=ORIGIN_TURN,
                turn=result.turn_id,
                model_text=result.model_text,
                harness_text=result.harness,
                narration_text=result.narration,
                tools=None,
                by=user_id,
                untrusted=result.read_untrusted,
                broadcast=False,
            )
            linked = link_turn_calls_to_message(
                result.turn_id, message.id,
                first_seq=result.tool_seq_first, last_seq=result.tool_seq_last,
            )
            if linked <= 0:
                raise _LinkFailed("no rows linked")
    except KaziMessageError:
        logger.warning("AI reply not saved: room key unavailable")
        return None
    except Exception:
        logger.warning(
            "Tool-call rows not linked to the saved reply; using the legacy "
            "record instead",
            exc_info=True,
        )
        try:
            return persist_kazi_message(
                room,
                content=result.full_response,
                origin=ORIGIN_TURN,
                turn=result.turn_id,
                model_text=result.model_text,
                harness_text=result.harness,
                narration_text=result.narration,
                tools=result.tools,
                by=user_id,
                untrusted=result.read_untrusted,
                broadcast=broadcast,
            )
        except KaziMessageError:
            logger.warning("AI reply not saved: room key unavailable")
            return None
    if broadcast:
        broadcast_kazi_message(room, message, result.full_response, in_turn=True)
    return message


# One process-wide lock per key so two tabs in one worker cannot both pass the
# cap check together. Cross-worker serialisation is the room row's
# SELECT ... FOR UPDATE inside enqueue_turn (#216b-2 r2, item 4).
_CAP_LOCKS: "weakref.WeakValueDictionary[str, threading.Lock]" = (
    weakref.WeakValueDictionary()
)
_CAP_LOCKS_GUARD = threading.Lock()


def queue_cap() -> int:
    try:
        value = int(getattr(settings, "TURN_QUEUE_MAX", 3))
    except (TypeError, ValueError):
        return 3
    return value if value > 0 else 3


def _request_message(turn: Turn) -> Optional[Message]:
    return (
        Message.objects.filter(turn_id=turn.pk)
        .select_related("member__User")
        .order_by("-timestamp")
        .first()
    )


def _fail_turn(turn: Turn, reason: str) -> bool:
    return transition(
        str(turn.pk), turn.version, "failed",
        from_state=turn.state, end_reason=reason,
    )


def _stop_notice(
    result, *, autopilot_off: bool = False,
) -> str:
    """The one notice for a stop, including what else changed."""
    if result.flagged:
        notice = STOP_NOTICE
    elif result.committing:
        notice = STOP_COMMITTING_NOTICE
    else:
        notice = STOP_ENDED_NOTICE
    if result.queued_cancelled:
        notice += (
            f" {result.queued_cancelled} waiting message(s) weren't answered; "
            "please send them again."
        )
    if autopilot_off:
        notice += " Autopilot is now off for this room."
    return notice


def _owner_username(turn: Any) -> Optional[str]:
    return getattr(getattr(turn, "user", None), "username", None)


async def _stop_active_turn(
    room_id: Any, user_id: int, *, autopilot_off: bool = False,
    username: Optional[str] = None,
) -> Optional[str]:
    """Stop the key's running turn before its next step (#216b-3, item 2).

    Returns the one notice to save, or ``None`` when the key has no active
    Turn, which keeps today's "stop runs as its own turn" behaviour. The flag
    write is beside the state, so the owner still writes the honest
    ``cancelled(user_cancel)`` ending with its own version.
    """
    from orchestration.turn_leases import request_cancel

    try:
        result = await sync_to_async(
            _request_stop_in_thread,
            thread_sensitive=_writes_are_thread_sensitive(),
        )(room_id, user_id)
    except Exception as exc:
        logger.warning(
            "Stop lookup failed; leaving the message to normal handling: %s",
            type(exc).__name__,
        )
        notice = STOP_FAILED_NOTICE
        if autopilot_off:
            notice += " Autopilot is now off for this room."
        try:
            await sync_to_async(_persist_immediate_notice)(room_id, notice)
        except Exception:
            logger.warning("Stop-failure notice not saved", exc_info=True)
        return None
    if not result.active:
        return None
    if result.running_turn_id:
        # Same process: the loop's next turn_live() call sees this with no wait.
        request_cancel(result.running_turn_id)
    if result.paused:
        await _end_waiting_pause_on_stop(room_id, user_id, username=username)
    notice = StopNotice(_stop_notice(result, autopilot_off=autopilot_off))
    if result.flagged and result.running_turn_id:
        notice.wait_turn_id = str(result.running_turn_id)
    return notice


def record_held_calls_not_run(turn_id: Any, room_id: Any, held_state: Any, why: str) -> None:
    """Record the calls an ended pause held as skipped."""
    from orchestration.tool_calls import did_not_run_reason, record_tool_calls

    held = list(
        getattr(held_state, "pending_tools", None)
        or (
            [held_state.pending_tool]
            if held_state and held_state.pending_tool else []
        )
    )
    records = [
        {
            "call_id": call.get("id"),
            "name": call.get("name"),
            "input": call.get("input") or {},
            "result": {"status": "skipped", "message": why},
            "shown": did_not_run_reason("skipped"),
            "iteration": int(getattr(held_state, "iteration", 0) or 0),
            "provenance": "main",
            "not_run": True,
        }
        for call in held if isinstance(call, dict)
    ]
    room = Chatroom.objects.filter(pk=room_id).first() if records else None
    if room is not None:
        record_tool_calls(str(turn_id), room, records)


async def _end_waiting_pause_on_stop(
    room_id: Any, user_id: int, *, username: Optional[str] = None,
) -> None:
    """End a pause waiting beside a stopped turn, with its own terminal.

    The paused->cancelled CAS is this writer's; only a win resolves the
    approval, records the held calls and emits the frame. A lost CAS means a
    "yes" (or the reaper) owns the pause, so this writer changes nothing.
    """
    from orchestration.agent_loop import cancel_pending_action, load_pending_state
    from orchestration.memory_state import update_memory_state_batch
    from orchestration.stream_seq import emit_terminal
    from orchestration.turns import (
        USER_CANCEL,
        approval_short_id_for_turn,
        approval_short_id_from_state,
        atransition,
        get_paused_turn,
    )

    try:
        paused = await sync_to_async(get_paused_turn)(room_id, user_id)
        if paused is None:
            # A legacy cache-only pause has no Turn row to win.
            try:
                await cancel_pending_action(room_id, user_id)
            except Exception as exc:
                logger.warning(
                    "Waiting pause not ended after a stop: %s",
                    type(exc).__name__,
                )
            return
        held_state = await load_pending_state(
            room_id, user_id, turn_id=str(paused.pk),
        )
        # Read the approval id before the paused->cancelled CAS clears it. The
        # waiting-pause stop is an approval pause only when it has one.
        approval_id = ""
        if getattr(paused, "pause_kind", None) == "approval":
            approval_id = approval_short_id_from_state(held_state)
            if not approval_id:
                # The deadline passed after the row was captured, so the
                # loader returned None while the row is still paused and this
                # CAS can win. Read the captured row.
                approval_id = await sync_to_async(
                    approval_short_id_for_turn,
                )(paused)
        before = []
        if approval_id:
            by = username
            if by is None:
                # Direct callers have only the user id; the paused row's owner
                # is the acting user. Read it on a worker thread, not the loop,
                # and fail soft: a bad read must never leave the pause un-ended.
                try:
                    by = await sync_to_async(_owner_username)(paused)
                except Exception as exc:
                    logger.warning(
                        "Stopped pause owner not read (%s); using by=null",
                        type(exc).__name__,
                    )
                    by = None
            before = [{
                "type": "approval.resolved",
                "approval_id": approval_id,
                "decision": "cancelled",
                "by": by,
            }]
        won = await atransition(
            str(paused.pk), paused.version, "cancelled",
            from_state="paused", end_reason=USER_CANCEL,
        )
        if not won:
            return
        try:
            await cancel_pending_action(room_id, user_id)
        except Exception:
            logger.warning("Stopped pause cleanup failed", exc_info=True)
        try:
            await sync_to_async(record_held_calls_not_run)(
                paused.pk, room_id, held_state, "you stopped the turn",
            )
        except Exception:
            logger.warning("Stopped pause rows not recorded", exc_info=True)
        # Keep the turn's memory in step, as the coordinator's stop paths do.
        try:
            await update_memory_state_batch(
                {"user_id": user_id, "room_id": room_id, "turn_id": str(paused.pk)},
                [],
            )
        except Exception:
            logger.debug("Stopped pause memory refresh skipped")
        await sync_to_async(emit_terminal)(
            paused.pk, room_id, "turn.cancelled", before=before,
            reason=USER_CANCEL, partial=False,
        )
    except Exception:
        # The stop already flagged the running turn; an error here must not
        # escape and lose the stop's own notice. The pause is left alone if the
        # failure was before its CAS.
        logger.warning("Waiting pause stop failed", exc_info=True)


async def run_immediate_directives(
    *, query: str, user_id: int, room_id: Any,
    username: Optional[str] = None,
) -> Optional[str]:
    """Run a permission-reducing directive now, before any Turn is saved.

    A kill switch must never wait behind a running turn, and it must still
    work when the queue is at its cap. The matchers are the coordinator's own,
    so there is one copy of the rules. Returning a line means the message was
    fully handled and must not become a Turn; returning ``None`` means the
    side effect ran and the message continues to its normal handling.
    """
    from orchestration.adaptive_task import is_cancel_request
    from orchestration.shell import autopilot as autopilot_mod
    from orchestration.shell import host_grants as host_grants_mod
    from orchestration.shell.chat_intents import (
        host_grant_request,
        is_autopilot_disarm_request,
        is_cancel_command,
    )

    async def _disarm() -> Optional[bool]:
        """True if it was armed, False if it was not, None if the write failed."""
        try:
            return bool(await sync_to_async(autopilot_mod.disarm)(
                user_id, room_id, reason="chat",
            ))
        except Exception as exc:
            logger.warning("Autopilot disarm failed: %s", type(exc).__name__)
            return None

    if is_autopilot_disarm_request(query):
        disarmed = await _disarm()
        if disarmed is None:
            return (
                "I couldn't confirm autopilot was disarmed. Disarm it from the "
                "operations inbox to be sure."
            )
        # Disarming is not a stop (#216b-3, Q1: the stop set is
        # is_cancel_command): the running turn keeps going and asks as usual.
        if disarmed:
            return "Autopilot disarmed for this room."
        return "Autopilot was not armed for this room."

    request = host_grant_request(query)
    if request:
        verb, raw_host = request
        if verb == "revoke":
            try:
                revoked = await sync_to_async(host_grants_mod.revoke)(
                    user_id, room_id, raw_host,
                )
            except Exception as exc:
                logger.warning("Host revoke request failed: %s", exc)
                return "I couldn't change the host approvals just now. Nothing was changed."
            return (
                "Host approval revoked." if revoked
                else "That host was not approved for this room."
            )

    # A bare stop/cancel reduces permission too. It is not terminal: the
    # message still runs through its normal handling (which may cancel a
    # pending action). Disarm now so a live turn's mid-run re-read sees it.
    strict_cancel = is_cancel_command(query)
    cancel = strict_cancel
    if not cancel and is_cancel_request(query):
        from orchestration.agent_loop import has_pending_agent_state

        try:
            cancel = bool(await has_pending_agent_state(room_id, user_id))
        except Exception as exc:
            logger.warning("Pending-confirmation read failed; disarming: %s", exc)
            cancel = True
    if cancel:
        disarmed = await _disarm()
        if disarmed is None:
            # The message continues to its normal handling, but the user must
            # know the window may still be armed (#303 r4, item 2). A notice
            # failure must never derail the message (#303 r5, item 5).
            try:
                await sync_to_async(_persist_immediate_notice)(
                    room_id, DISARM_FAILED_NOTICE,
                )
            except Exception as exc:
                logger.warning(
                    "Disarm-failure notice not saved: %s", type(exc).__name__,
                )
    if strict_cancel:
        stop_notice = await _stop_active_turn(
            room_id, user_id, autopilot_off=bool(disarmed),
            username=username,
        )
        if stop_notice is not None:
            return stop_notice
    return None


@dataclass(frozen=True)
class _TurnSetup:
    """The reads a turn needs before it enters the coordinator (FU-47 b).

    Collected in one shared-thread hop: the room, the request message, its
    decrypted content and the participants. History stays its own hop, as on
    main, so its read cannot overlap the next message's write.
    """

    room: Any
    request: Any
    content: str
    participants: List[Any]
    persona: Optional[Dict[str, Any]] = None


def _owner_persona(room: Any, user_id: Any) -> Optional[Dict[str, Any]]:
    """The owner's active room persona as ``turn.started`` names it, or None.

    Read from the room row's own join, so it costs no query. Same rule as
    ``lookup_room_persona``: active and owned by the turn's owner.
    """
    persona = getattr(room, "persona", None)
    if persona is None or persona.status != "active" or persona.user_id != user_id:
        return None
    return {"name": persona.name}


def _load_turn_setup(turn: Turn) -> _TurnSetup:
    room = (
        Chatroom.objects.select_related("persona").filter(pk=turn.room_id).first()
    )
    if room is None:
        return _TurnSetup(None, None, "", [])
    request = _request_message(turn)
    if request is None:
        return _TurnSetup(room, None, "", [])
    content, _payload = decrypt_stored(room, request)
    if content == DECRYPT_FAILED:
        return _TurnSetup(room, request, content, [])
    participants = list(room.participants.select_related("User"))
    persona = _owner_persona(room, turn.user_id)
    return _TurnSetup(room, request, content, participants, persona)


def _active_turn_exists(room_id: Any, user_id: Any) -> bool:
    return Turn.objects.filter(
        room_id=room_id, user_id=user_id,
        state__in=("running", "committing"),
    ).exists()


def _writes_are_thread_sensitive() -> bool:
    """SQLite writes must run on the one shared ORM thread.

    A non-thread-sensitive claim/swap runs on a worker connection while the
    consumer is writing on the shared one, and SQLite fails with "database
    table is locked". Postgres keeps the worker thread so a stalled DB call
    cannot block the shared thread and the shutdown bound holds.
    """
    try:
        from django.db import connection

        return connection.vendor == "sqlite"
    except Exception:
        return True


def _active_read_in_thread(room_id: Any, user_id: Any) -> bool:
    """Read the active-turn flag on a worker thread; a read may overlap writes."""
    try:
        return _active_turn_exists(room_id, user_id)
    finally:
        try:
            from django.db import connection

            connection.close()
        except Exception:
            pass


def _request_stop_in_thread(room_id: Any, user_id: Any):
    """Run one stop lookup on a worker thread and close its DB connection."""
    from orchestration.turns import request_stop_for_key

    try:
        return request_stop_for_key(room_id, user_id)
    finally:
        try:
            from django.db import connection

            connection.close()
        except Exception:
            pass


def _claim_in_thread(room_id: Any, user_id: Any):
    """Run one claim on a worker thread and close its DB connection."""
    try:
        return claim_next_queued(room_id, user_id)
    finally:
        try:
            from django.db import connection

            connection.close()
        except Exception:
            pass


def _continue_in_thread(placeholder, paused, message_id):
    """Run one pause swap on a worker thread and close its DB connection."""
    try:
        return continue_pause_turn(
            placeholder, paused, message_id=message_id,
        )
    finally:
        try:
            from django.db import connection

            connection.close()
        except Exception:
            pass


def _persist_immediate_notice(room_id: Any, text: str) -> None:
    from .models import Chatroom

    try:
        room = Chatroom.objects.filter(pk=room_id).first()
        if room is not None:
            persist_turn_notice(room, text)
    except Exception as exc:
        logger.warning("Immediate notice not saved: %s", type(exc).__name__)


def _register_resumed_turn(turn_id: Any) -> None:
    """Register a resumed Turn without dropping a stop set during the swap.

    ``register_live_turn`` clears a stale cancel flag for a fresh segment. A
    stop that lands while the swap is in flight belongs to this new segment,
    so it is re-applied after registration (#216b-3 round 2, item 1).
    """
    stopped = cancel_requested(turn_id)
    register_live_turn(turn_id)
    if stopped:
        request_cancel(turn_id)


def _mark_sink_turn_ended(sink, turn_id: Any) -> None:
    marker = getattr(sink, "mark_turn_ended", None) if sink is not None else None
    if callable(marker):
        marker(turn_id)


class TurnRunner:
    """Claims and runs queued Turns for one key at a time, in FIFO order."""

    def __init__(self) -> None:
        self._tasks: Set[asyncio.Task] = set()
        self._active: Dict[asyncio.Task, Dict[str, Any]] = {}
        self._ending_tasks: Set[asyncio.Task] = set()
        self._notice_tasks: Set[asyncio.Task] = set()
        self._notice_waiters: Dict[asyncio.Event, str] = {}
        self._keys: Dict[str, tuple] = {}
        self._key_refs: Dict[str, int] = {}
        self._retry_tasks: Dict[str, asyncio.Task] = {}
        self._shutdown_turns: Dict[str, tuple] = {}
        self._shutdown_deadline: Optional[float] = None
        self._stopping = False
        self._stopped = False

    def _remaining_timeout(self, fallback: Optional[float] = None) -> float:
        """Seconds left in the one shutdown deadline, or the setting outside it."""
        deadline = self._shutdown_deadline
        if deadline is None:
            return float(
                fallback
                if fallback is not None
                else getattr(settings, "TURN_SHUTDOWN_GRACE_SECONDS", 20)
            )
        try:
            return max(0.0, deadline - asyncio.get_running_loop().time())
        except RuntimeError:
            return 0.0

    async def submit(self, room_id: Any, user_id: Any) -> asyncio.Task:
        key = f"{room_id}:{user_id}"
        self._keys[key] = (room_id, user_id)
        retrying = self._retry_tasks.get(key)
        if retrying is not None and not retrying.done():
            # The retrying drainer will see the new queued row; do not pile up
            # another one (#303 r5, item 6).
            return retrying
        self._key_refs[key] = self._key_refs.get(key, 0) + 1
        task = asyncio.create_task(
            self._drain_key(room_id, user_id), name="kazi-turn-drain",
        )
        self._tasks.add(task)
        task.add_done_callback(self._on_done)
        return task

    def run_beside(self, coro) -> None:
        """Run work that may end in a turn, so a restart and ``drain`` wait for it too."""
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._on_done)

    def _on_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        box = self._active.pop(task, None)
        if task.cancelled():
            logger.warning("Turn runner task was cancelled")
        else:
            exc = task.exception()
            if exc is not None:
                logger.error("Turn runner task failed: %s", exc, exc_info=exc)
        if box is not None:
            # The coroutine's own finally normally ends the row; this is the
            # last-resort path if it never got there (#216b-2, item 7).
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            ending = loop.create_task(self._end_still_running(box["ref"]))
            self._ending_tasks.add(ending)
            ending.add_done_callback(self._ending_tasks.discard)

    async def drain(self, *, timeout: float = 60.0) -> None:
        """Await every submitted drain and any follow-up they schedule."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while (
            self._tasks or self._ending_tasks or self._notice_tasks
        ) and loop.time() < deadline:
            pending = [
                task for task in list(
                    self._tasks | self._ending_tasks | self._notice_tasks
                )
                if not task.done()
            ]
            if not pending:
                break
            await asyncio.wait(pending, timeout=max(0.0, deadline - loop.time()))

    def defer_stop_notice(self, room_id: Any, text: str, turn_id: str) -> None:
        """Save a stop's notice after ``turn_id``'s run ends, or at the bound."""
        ended = asyncio.Event()
        self._notice_waiters[ended] = turn_id

        async def _save_after_reply() -> None:
            waits = [
                asyncio.ensure_future(ended.wait()),
                asyncio.ensure_future(_poll_stop_turn_done(turn_id)),
            ]
            try:
                await asyncio.wait(
                    waits, timeout=STOP_NOTICE_WAIT_SECONDS,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                for wait in waits:
                    wait.cancel()
                self._notice_waiters.pop(ended, None)
            await sync_to_async(_persist_immediate_notice)(room_id, text)

        task = asyncio.get_running_loop().create_task(
            _save_after_reply(), name="kazi-stop-notice",
        )
        self._notice_tasks.add(task)
        task.add_done_callback(self._notice_tasks.discard)

    def _wake_stop_notices(self, turn_ids: Optional[Set[str]] = None) -> None:
        """Release the notices waiting on these turns, or all of them."""
        for ended, turn_id in list(self._notice_waiters.items()):
            if turn_ids is None or turn_id in turn_ids:
                ended.set()

    async def _release_stop_notices(self, turn: Turn, ref: TurnRef) -> None:
        """Tell every worker this run is over, so a stop's notice can follow."""
        turn_ids = {str(turn.pk), str(ref.id)}
        self._wake_stop_notices(turn_ids)
        if ref.state != "cancelled":
            # Only a stopped run is waited on, so no other pays for the mark. A
            # paused id runs again after the answer: a mark left behind would
            # put a later stop's notice above the reply it cuts.
            return
        try:
            await asyncio.wait_for(
                sync_to_async(
                    _mark_stop_turns_done, thread_sensitive=False,
                )(turn_ids),
                timeout=min(1.0, max(0.01, self._remaining_timeout())),
            )
        except Exception as exc:
            logger.warning("Run end not marked: %s", type(exc).__name__)

    async def _drain_key(self, room_id: Any, user_id: Any) -> None:
        key = f"{room_id}:{user_id}"
        failures = 0
        task = asyncio.current_task()
        try:
            while not self._stopping:
                turn = None
                claim_failed = False
                for attempt in range(3):
                    claim = asyncio.ensure_future(
                        sync_to_async(
                            _claim_in_thread,
                            thread_sensitive=_writes_are_thread_sensitive(),
                        )(room_id, user_id)
                    )
                    try:
                        turn = await asyncio.shield(claim)
                        break
                    except asyncio.CancelledError:
                        # The claim may have committed before the cancel: keep
                        # its result so the row is ended, not abandoned. Bound
                        # the wait so a stalled DB cannot hold shutdown
                        # (#303 r4 item 6, #303 r5 item 2).
                        try:
                            turn = await asyncio.wait_for(
                                asyncio.shield(claim),
                                timeout=max(0.01, self._remaining_timeout()),
                            )
                        except Exception:
                            turn = None
                        if turn is not None:
                            await self._run_claimed(
                                turn, stop_before_execute=True,
                            )
                        raise
                    except Exception:
                        claim_failed = True
                        logger.exception(
                            "Turn claim failed for %s/%s (attempt %s)",
                            room_id, user_id, attempt + 1,
                        )
                        await asyncio.sleep(0.05)
                if turn is None:
                    if claim_failed and not self._stopping:
                        failures += 1
                        delay = min(
                            CLAIM_RETRY_MAX_SECONDS,
                            CLAIM_RETRY_BASE_SECONDS ** min(failures, 6),
                        )
                        logger.warning(
                            "Turn claim keeps failing for %s/%s; retrying in %ss",
                            room_id, user_id, delay,
                        )
                        if task is not None:
                            self._retry_tasks[key] = task
                        try:
                            await asyncio.sleep(delay)
                        finally:
                            if self._retry_tasks.get(key) is task:
                                self._retry_tasks.pop(key, None)
                        continue
                    return
                failures = 0
                if self._stopping:
                    # The claim won the race with shutdown; end it without
                    # dispatching anything (item 2).
                    await self._run_claimed(turn, stop_before_execute=True)
                    return
                await self._run_claimed(turn)
        finally:
            if self._retry_tasks.get(key) is task:
                self._retry_tasks.pop(key, None)
            if not self._stopping:
                try:
                    await asyncio.wait_for(
                        asyncio.shield(self._release_key(room_id, user_id)),
                        timeout=max(0.01, self._remaining_timeout()),
                    )
                except (asyncio.CancelledError, Exception):
                    pass

    async def _release_key(self, room_id: Any, user_id: Any) -> None:
        """Drop the key once no submitter references it and no work remains."""
        key = f"{room_id}:{user_id}"
        refs = self._key_refs.get(key, 0) - 1
        if refs > 0:
            self._key_refs[key] = refs
            return
        self._key_refs.pop(key, None)
        try:
            busy = await sync_to_async(
                lambda: Turn.objects.filter(
                    room_id=room_id, user_id=user_id,
                    state__in=("queued", "running", "committing"),
                ).exists()
            )()
        except Exception:
            return
        if not busy:
            self._keys.pop(key, None)

    async def shutdown(self, grace_seconds: Optional[int] = None) -> None:
        """Stop claiming, drain within the grace, then cancel and write endings.

        Called from ``lifespan.shutdown`` before the heartbeat stops and before
        ``shutdown.complete``. Queued rows this process leaves behind end with
        the same saved waiting notice as a reaped key (#216b-2 r2, item 2).
        """
        self._stopping = True
        grace = shutdown_grace_seconds() if grace_seconds is None else grace_seconds
        loop = asyncio.get_running_loop()
        grace = max(0, int(grace))
        # The live-turn drain gets the grace; the ending/notice writes then
        # share one extra bounded budget (capped at 5 s). Every later step uses
        # the one deadline, never a fresh full grace (#303 r5, item 2).
        ending_budget = min(5, max(1, grace))
        self._shutdown_deadline = loop.time() + grace + ending_budget
        live_deadline = loop.time() + grace
        while self._tasks and loop.time() < live_deadline:
            await asyncio.sleep(0.05)
        remaining = [task for task in list(self._tasks) if not task.done()]
        for task in remaining:
            task.cancel()
        if remaining:
            await asyncio.wait(
                remaining,
                timeout=max(0.0, self._shutdown_deadline - loop.time()),
            )
        ending = [
            task for task in list(self._ending_tasks) if not task.done()
        ]
        if ending:
            await asyncio.wait(
                ending,
                timeout=max(0.0, self._shutdown_deadline - loop.time()),
            )
        while self._notice_tasks and loop.time() < self._shutdown_deadline:
            self._wake_stop_notices()
            await asyncio.wait(
                list(self._notice_tasks),
                timeout=max(0.0, self._shutdown_deadline - loop.time()),
            )
        processed = set()
        for turn_id, (room_id, user_id) in list(self._shutdown_turns.items()):
            try:
                row = await self._bounded_read(
                    lambda turn_id=turn_id: Turn.objects.filter(pk=turn_id)
                    .values_list("state", "end_reason").first()
                )
                if not row or row[0] != "failed" or row[1] != "shutdown":
                    # The bounded ending did not land; the reaper's notice is
                    # the backstop and must be the only one.
                    continue
                count = await self._bounded_read(
                    lambda room_id=room_id, user_id=user_id:
                    expire_all_queued_for_key(
                        room_id, user_id, reason="restart", notify=False,
                    )
                )
                await self._save_shutdown_notice(
                    room_id, user_id, turn_id, count,
                )
                processed.add(f"{room_id}:{user_id}")
            except Exception:
                logger.exception("Could not end the shutdown turn's queue")
        for key, (room_id, user_id) in list(self._keys.items()):
            if key in processed:
                continue
            try:
                # A timed-out or failed read means "active": never expire a
                # queue another worker might still own (#303 r6, item 2).
                if await self._key_has_active(room_id, user_id):
                    # Another worker still owns this key; leave its queue.
                    continue
                count = await self._bounded_read(
                    lambda room_id=room_id, user_id=user_id:
                    expire_all_queued_for_key(
                        room_id, user_id, reason="restart", notify=False,
                    )
                )
                if count:
                    await self._save_shutdown_notice(
                        room_id, user_id, None, count,
                    )
            except Exception:
                logger.exception(
                    "Could not expire the queue left by this shutdown",
                )
        self._stopped = True

    async def _key_has_active(self, room_id: Any, user_id: Any) -> bool:
        """Whether a turn is still active for the key; fail closed on any doubt."""
        remaining = max(0.01, self._remaining_timeout())
        read = asyncio.ensure_future(sync_to_async(
            _active_read_in_thread, thread_sensitive=False,
        )(room_id, user_id))
        try:
            return bool(await asyncio.wait_for(read, timeout=remaining))
        except asyncio.TimeoutError:
            logger.warning(
                "Active-turn read timed out; treating the key as active",
            )
            return True
        except Exception:
            logger.warning(
                "Active-turn read failed; treating the key as active",
            )
            return True

    async def _bounded_read(self, fn, default=None):
        """Run one sync read with the remaining shutdown time.

        A timeout cancels the await; the worker call may still finish, but its
        result is ignored. Callers bind their loop variables as defaults.
        """
        remaining = max(0.01, self._remaining_timeout())
        read = asyncio.ensure_future(sync_to_async(fn)())
        try:
            return await asyncio.wait_for(read, timeout=remaining)
        except asyncio.TimeoutError:
            logger.warning("Shutdown read timed out; continuing")
            return default

    async def _save_shutdown_notice(
        self, room_id: Any, user_id: Any, turn_id: Optional[str], count: int,
    ) -> None:
        """Save one notice, bounded by the same grace as the ending write."""
        from orchestration.turns import save_shutdown_notice

        timeout = max(0.01, self._remaining_timeout())
        write = asyncio.ensure_future(
            sync_to_async(save_shutdown_notice)(
                room_id, user_id, count, turn_id=turn_id,
            )
        )
        try:
            await asyncio.wait_for(asyncio.shield(write), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning(
                "Shutdown notice write timed out; the reaper is the backstop",
            )
        except asyncio.CancelledError:
            try:
                await asyncio.wait_for(write, timeout=timeout)
            except (Exception, asyncio.TimeoutError):
                logger.warning("Shutdown notice write after cancellation failed")
            raise
        except Exception:
            logger.warning("Shutdown notice write failed; the reaper is the backstop")

    async def _run_claimed(
        self, turn: Turn, *, stop_before_execute: bool = False,
    ) -> None:
        ref = TurnRef(id=str(turn.pk), version=turn.version, state="running")
        box: Dict[str, Any] = {"ref": ref, "result": None}
        task = asyncio.current_task()
        if task is not None:
            self._active[task] = box
        register_live_turn(ref.id)
        if stop_before_execute:
            self._shutdown_turns[ref.id] = (turn.room_id, turn.user_id)
            await self._end_still_running(
                ref, end_reason="shutdown", partial=False,
                room_id=turn.room_id,
            )
            unregister_live_turn(ref.id)
            if task is not None:
                self._active.pop(task, None)
            return
        try:
            box["result"] = await self._execute(turn, box)
        except asyncio.CancelledError:
            self._shutdown_turns[box["ref"].id] = (turn.room_id, turn.user_id)
            await self._end_still_running(
                box["ref"], end_reason="shutdown", partial=True,
                sink=box.get("sink"), room_id=box.get("room_id", turn.room_id),
                approval=box.get("resume_approval"), own=box.get("own_calls"),
            )
            raise
        except PauseContinuationLost:
            # The other writer won; both of our writes rolled back. The
            # placeholder is still running and is ended below.
            logger.info("Pause continuation lost for turn %s", turn.pk)
            await self._end_still_running(
                box["ref"], sink=box.get("sink"),
                room_id=box.get("room_id", turn.room_id),
            )
        except Exception:
            logger.exception("Turn runner failed for %s", turn.pk)
            await self._end_still_running(
                box["ref"], sink=box.get("sink"),
                room_id=box.get("room_id", turn.room_id), own=box.get("own_calls"),
            )
        finally:
            unregister_live_turn(box["ref"].id)
            if task is not None:
                self._active.pop(task, None)
            await self._release_stop_notices(turn, box["ref"])
            await self._schedule_summary(box)

    async def _schedule_summary(self, box: Dict[str, Any]) -> None:
        """Refresh the room summary after this turn's ending has gone out.

        It must never delay a recovery ending, so it runs here, not in
        ``_execute``.
        """
        summary = box.get("summary")
        if not summary:
            return
        current = asyncio.current_task()
        if current is not None and current.cancelling():
            return
        room_id, message_id = summary
        try:
            from .context_summary import schedule_context_summary

            await sync_to_async(schedule_context_summary)(room_id, message_id)
        except Exception as exc:
            logger.warning("Context summary refresh skipped: %s", exc)

    async def _end_still_running(
        self, ref: TurnRef, *, end_reason: str = "error",
        partial: Optional[bool] = None, sink=None, room_id=None,
        approval: Optional[Dict[str, Any]] = None, own: Optional[OwnCalls] = None,
    ) -> bool:
        if approval and sink is not None and not getattr(
            sink, "resume_approval_id", "",
        ):
            # turn.resumed already carried this card's resolved; a card is
            # resolved once, so this shutdown ending sends only its terminal.
            approval = None
        from orchestration.turns import (
            _saved_reply_message_id,
            afinalize_turn,
            atransition,
        )

        timeout = max(0.01, self._remaining_timeout())
        reply_id = None
        if ref.state == "committing":
            try:
                reply_id = await asyncio.wait_for(
                    asyncio.shield(
                        sync_to_async(_saved_reply_message_id)(ref.id),
                    ),
                    timeout=timeout,
                )
            except (asyncio.TimeoutError, Exception):
                reply_id = None
            if reply_id is not None:
                # The write reads how the turn ended, so its answer says which frame goes out.
                frame_type, fields = "", {"final_message_id": reply_id}
                write = asyncio.ensure_future(
                    afinalize_turn(ref.id, ref.version, reply_saved=True, own=own)
                )
            else:
                # Shutdown cut the committing turn off before its reply was
                # saved: it is a shutdown ending, not reply_not_saved, and it
                # still earns one notice (#303 r4, item 4).
                reason = (
                    "shutdown" if end_reason == "shutdown"
                    else "reply_not_saved"
                )
                frame_type = "turn.failed"
                fields = {"reason_code": reason, "partial": True}
                write = asyncio.ensure_future(
                    atransition(
                        ref.id, ref.version, "failed",
                        from_state="committing",
                        end_reason=reason, partial=True,
                    )
                )
        else:
            updates: Dict[str, Any] = {
                "from_state": "running",
                "end_reason": end_reason,
            }
            if partial is not None:
                updates["partial"] = partial
            frame_type = "turn.failed"
            fields = {
                "reason_code": end_reason,
                "partial": bool(partial),
            }
            write = asyncio.ensure_future(
                atransition(ref.id, ref.version, "failed", **updates)
            )
        try:
            result = await asyncio.wait_for(asyncio.shield(write), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning("Turn ending write timed out; the reaper will end it")
            self._send_terminal_if_write_lands_later(
                write, ref, frame_type, fields, sink=sink, room_id=room_id,
                approval=approval,
            )
            return False
        except asyncio.CancelledError:
            landed = None
            try:
                landed = await asyncio.wait_for(
                    asyncio.shield(write), timeout=timeout,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "Turn ending write after cancellation timed out",
                )
                self._send_terminal_if_write_lands_later(
                    write, ref, frame_type, fields,
                    sink=sink, room_id=room_id, approval=approval,
                )
            except asyncio.CancelledError:
                self._send_terminal_if_write_lands_later(
                    write, ref, frame_type, fields,
                    sink=sink, room_id=room_id, approval=approval,
                )
                raise
            except Exception:
                logger.warning("Turn ending write after cancellation failed")
            # A write that landed despite the cancel still owes the one
            # terminal: the row is ended, so nobody else can send it.
            if landed:
                await self._send_ending_terminal(
                    ref, *_frame_of(landed, frame_type, fields), sink=sink, room_id=room_id,
                    approval=approval,
                )
            elif landed is not None:
                _mark_sink_turn_ended(sink, ref.id)
            raise
        except Exception:
            logger.warning("Turn ending write failed; the reaper will end it")
            return False
        if not result:
            # Another writer ended the row; its terminal is final, so this sink
            # renders nothing more under it.
            _mark_sink_turn_ended(sink, ref.id)
            return False
        await self._send_ending_terminal(
            ref, *_frame_of(result, frame_type, fields), sink=sink, room_id=room_id,
            approval=approval,
        )
        return True

    def _send_terminal_if_write_lands_later(
        self, write, ref: TurnRef, frame_type: str, fields: Dict[str, Any],
        *, sink=None, room_id=None,
        approval: Optional[Dict[str, Any]] = None,
    ) -> None:
        """An ending write that lands after its timeout still owes a terminal.

        The caller already returned ``False`` because the shielded write timed
        out. If that same write really lands, the row is ended and the reaper
        will not touch it, so nothing else could send the frame. A write that
        loses or never lands sends none.
        """
        def _after(task: "asyncio.Future") -> None:
            if task.cancelled():
                return
            try:
                landed = task.result()
            except Exception:  # noqa: BLE001 - a failed write sends nothing
                return
            if not landed:
                _mark_sink_turn_ended(sink, ref.id)
                return
            if self._stopped:
                logger.warning(
                    "Late ending write landed after shutdown; terminal not sent",
                )
                return
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:  # pragma: no cover - loop already closed
                return
            if self._stopping:
                bound = {"deadline": self._shutdown_deadline}
            else:
                bound = {"timeout": TRANSPORT_SEND_SECONDS}
            sending = loop.create_task(self._send_ending_terminal(
                ref, *_frame_of(landed, frame_type, fields), sink=sink, room_id=room_id,
                approval=approval, **bound,
            ))
            self._ending_tasks.add(sending)
            sending.add_done_callback(self._ending_tasks.discard)

        write.add_done_callback(_after)

    async def _send_ending_terminal(
        self, ref: TurnRef, frame_type: str, fields: Dict[str, Any], *,
        sink=None, room_id=None, timeout: Optional[float] = None,
        deadline: Optional[float] = None,
        approval: Optional[Dict[str, Any]] = None,
    ) -> None:
        # A shutdown ending must stay inside its grace: a hung group_send is
        # given only the time that is left, never the right to extend shutdown.
        # The ending already committed, so a cancel mid-send must not drop its
        # one terminal: the send keeps that same bound to finish.
        if deadline is not None:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                logger.warning(
                    "Late ending write landed past the shutdown grace; "
                    "terminal not sent",
                )
                return
            emit_timeout = min(TRANSPORT_SEND_SECONDS, max(0.01, remaining))
        elif timeout is not None:
            emit_timeout = max(0.01, timeout)
        else:
            emit_timeout = max(0.01, self._remaining_timeout())
        try:
            if sink is not None:
                data = {
                    "turn_id": ref.id,
                    "frame": frame_type,
                    "fields": fields,
                }
                if approval is not None:
                    data["approval_resolved"] = approval
                send = sink.emit(TurnEvent(kind="terminal", data=data))
            elif room_id is not None:
                from orchestration.stream_seq import emit_terminal

                before = (
                    [{"type": "approval.resolved", **approval}]
                    if approval is not None else []
                )
                send = sync_to_async(emit_terminal)(
                    ref.id, room_id, frame_type, before=before, **fields,
                )
            else:
                return
            await send_through_cancel(
                asyncio.wait_for(send, timeout=emit_timeout), emit_timeout,
            )
        except asyncio.CancelledError:
            raise
        except (asyncio.TimeoutError, Exception):
            logger.warning("Terminal frame not delivered within the ending bound")

    async def _execute(self, turn: Turn, box: Dict[str, Any]) -> Any:
        from orchestration import coordinator as coordinator_mod

        setup = await sync_to_async(_load_turn_setup)(turn)
        room = setup.room
        if room is None:
            await sync_to_async(_fail_turn)(turn, "room_gone")
            return None

        async def _fail_early(reason: str) -> bool:
            won = await sync_to_async(_fail_turn)(turn, reason)
            if won:
                from orchestration.stream_seq import emit_terminal

                await sync_to_async(emit_terminal)(
                    turn.pk, room.id, "turn.failed",
                    reason_code=reason, partial=False,
                )
            return won

        request = setup.request
        if request is None:
            await _fail_early("request_missing")
            return None
        content = setup.content
        if content == DECRYPT_FAILED:
            await _fail_early("decrypt_failed")
            return None

        participants = setup.participants
        if not any(m.User_id == turn.user_id and m.User.is_active for m in participants):
            await _fail_early("not_in_room")
            return None
        kazi_member = next(
            (m for m in participants if m.User.username == KAZI_USERNAME), None,
        )
        human_members = [
            m for m in participants if m.User.username != KAZI_USERNAME
        ]
        is_ai_room = bool(kazi_member) and len(human_members) == 1
        readers = {m.User_id for m in human_members if m.User.is_active}
        addressed = strip_wake_word(content)
        ai_query = addressed if addressed is not None else (
            content.strip() if is_ai_room else None
        )
        if not ai_query:
            await _fail_early("empty_query")
            return None

        history_rows = await sync_to_async(get_history_rows)(
            room,
            limit=8,
            request_message_id=request.id,
            exclude_message_id=request.id,
        )
        multi_user = len(human_members) > 1 or has_several_speakers(history_rows)
        history_messages = build_history_messages(
            history_rows,
            exclude_message_id=request.id,
            multi_user=multi_user,
            max_chars=int(getattr(settings, "HISTORY_MAX_CHARS", 60000)),
            viewer_user_id=turn.user_id,
        )
        speaker_note = ""
        if multi_user:
            speaker_note = (
                "Several people share this room. Earlier user turns are prefixed "
                f"with the speaker's name. The message you are answering is from "
                f"{request.member.User.username}."
            )

        layer = get_channel_layer()
        room_group = f"chat_{room.id}"

        transport = GroupStreamTransport(layer, room_group)
        sink = build_stream_sink(
            transport.send_chunk,
            transport.send_step,
            step_id=f"turn_{request.id}",
            send_saved=transport.send_saved,
            v2_transport=transport,
            room_id=room.id,
            user_id=turn.user_id,
            room=room,
        )
        # The claimed turn is the one this run answers with. A paused turn it
        # later adopts switches the sink to that turn and its stored seq.
        await sink.set_turn(
            str(turn.pk),
            next_seq=0,
            started=False,
            request_message_id=request.id,
        )
        sink.set_owner(request.member.User.username, setup.persona)
        box["sink"] = sink
        box["room_id"] = room.id

        async def get_context_prompt():
            from .context_manager import ContextManager

            base = await sync_to_async(ContextManager.get_context_prompt)(
                room.id, room=room, participants=participants,
            ) or ""
            return "\n\n".join(part for part in (speaker_note, base) if part)

        def bump_signals(actions):
            from .tasks import update_proactive_signals

            for action in actions:
                update_proactive_signals(room.id, turn.user_id, action)

        def _record_resume_approval(box: Dict[str, Any]) -> None:
            """Remember the approved card for a post-swap shutdown terminal."""
            approval_id = getattr(box.get("sink"), "resume_approval_id", "")
            if approval_id:
                box["resume_approval"] = {
                    "approval_id": approval_id,
                    "decision": "approved",
                    "by": request.member.User.username,
                }

        async def continue_pause_cb(paused_turn, message_id):
            swap = asyncio.ensure_future(sync_to_async(
                _continue_in_thread,
                thread_sensitive=_writes_are_thread_sensitive(),
            )(turn, paused_turn, message_id))
            try:
                ref = await asyncio.shield(swap)
            except asyncio.CancelledError:
                # The swap may already have committed; keep its result so
                # cleanup ends the resumed Turn, not the superseded placeholder
                # (#303 r4, item 6).
                try:
                    ref = await asyncio.wait_for(
                        asyncio.shield(swap),
                        timeout=max(0.01, self._remaining_timeout()),
                    )
                except Exception:
                    # If the swap timed out, cleanup ends the placeholder;
                    # a swap that commits after that timeout is left to the
                    # reaper (the resumed row still has a lease).
                    ref = None
                if ref is not None:
                    unregister_live_turn(box["ref"].id)
                    _register_resumed_turn(ref.id)
                    box["ref"] = ref
                    _record_resume_approval(box)
                    # Cleanup ends the resumed turn in this run, so its
                    # terminal continues the turn's stored numbering, as an
                    # ordinary resume does, never from 0.
                    setter = getattr(box.get("sink"), "set_turn", None)
                    if callable(setter):
                        await setter(
                            ref.id,
                            next_seq=int(getattr(ref, "stream_seq", 0) or 0) + 1,
                            started=True,
                        )
                raise
            if ref is None:
                raise PauseContinuationLost("paused")
            unregister_live_turn(box["ref"].id)
            _register_resumed_turn(ref.id)
            box["ref"] = ref
            _record_resume_approval(box)
            return ref

        coordinator = coordinator_mod.OrchestrationCoordinator()
        result = await coordinator.handle_message(
            query=ai_query,
            user_id=turn.user_id,
            room_id=room.id,
            username=request.member.User.username,
            message_id=request.id,
            send_chunk=transport.send_chunk,
            send_step_event=transport.send_step,
            get_context_prompt=get_context_prompt,
            bump_signals=bump_signals,
            history_messages=history_messages,
            history_untrusted=any((extra or {}).get("untrusted") for *_row, extra in history_rows),
            claimed_turn=turn,
            continue_pause=continue_pause_cb,
            sink=sink,
            spoken=request.is_voice,
            alone_in_room=readers == {turn.user_id},
            picture_message_ids=recent_pictures(
                room.id, [*history_rows, (request.id, request.member.User.username, content)],
            ),
        )
        box["own_calls"] = result.own_calls
        if result.turn_id:
            # Track the turn the coordinator actually ended up holding; a
            # continuation swapped the placeholder out, and cancellation must
            # end the resumed row (#216b-2, addition A).
            box["ref"] = TurnRef(
                id=result.turn_id,
                version=result.turn_version,
                state=result.turn_state or box["ref"].state,
            )
            if str(result.turn_id) != str(turn.id) and not result.read_untrusted:
                result.read_untrusted = await _read_untrusted_before(room, result.turn_id, history_rows)

        reply_saved = not (result.persist and result.full_response.strip())
        result.broadcast_saved = False
        ai_message = await sync_to_async(save_turn_reply)(
            room, result, user_id=turn.user_id,
        )
        if ai_message is not None:
            reply_saved = True
            await sink.emit(TurnEvent(
                kind="saved",
                data={
                    "room": room,
                    "message": ai_message,
                    "content": result.full_response,
                },
            ))
            await self._maybe_voice(ai_message, turn.user_id)
            # The summary refresh runs after this turn's ending, in
            # _run_claimed, so a recovery ending never waits on it.
            box["summary"] = (room.id, ai_message.id)

        if result.turn_state == "committing":
            ending = await coordinator.finalize_turn(
                result, reply_saved=reply_saved,
            )
            if ending:
                # The finalize committed: a shutdown cancel during this send
                # must not drop the one terminal, since the row is now ended.
                ended = TurnRef(
                    id=result.turn_id, version=result.turn_version,
                    state="failed" if ending.reason else "completed",
                )
                await self._send_ending_terminal(
                    ended, *ending.frame(
                        getattr(ai_message, "id", None),
                        result.full_response if reply_saved else None,
                    ), sink=sink,
                )
        elif result.turn_state == "running":
            await self._end_still_running(
                TurnRef(
                    id=result.turn_id,
                    version=result.turn_version,
                    state=result.turn_state,
                ),
                sink=sink,
            )
        from orchestration.stream_seq import clear_run_seq

        clear_run_seq(turn.pk)
        clear_run_seq(result.turn_id)
        return result

    async def _maybe_voice(self, ai_message, user_id: int) -> None:
        try:
            from orchestration.user_preferences import get_user_preferences
            from .dispatch import dispatch_task
            from .tasks import generate_voice_response

            prefs = await sync_to_async(get_user_preferences)(user_id)
            if bool(prefs.get("ai_voice_enabled", False)):
                dispatch_task(generate_voice_response, ai_message.id)
        except Exception as exc:
            logger.debug("Voice preference check skipped: %s", exc)


_DEFAULT_RUNNER: Optional[TurnRunner] = None


def get_turn_runner() -> TurnRunner:
    global _DEFAULT_RUNNER
    if _DEFAULT_RUNNER is None:
        _DEFAULT_RUNNER = TurnRunner()
    return _DEFAULT_RUNNER


async def drain(*, timeout: float = 60.0) -> None:
    """Test helper: wait for the default runner to finish its submissions."""
    await get_turn_runner().drain(timeout=timeout)


def _cap_lock(room_id: Any, user_id: Any) -> threading.Lock:
    key = f"{room_id}:{user_id}"
    with _CAP_LOCKS_GUARD:
        lock = _CAP_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _CAP_LOCKS[key] = lock
        return lock


def enqueue_turn(
    *, room_id: Any, user_id: Any, request_message_id: int, cap: int,
    lock: Optional[threading.Lock] = None,
) -> Optional[tuple]:
    """Create the queued Turn and enforce the cap as one serialised check.

    The process lock covers tabs in one worker; ``SELECT ... FOR UPDATE`` on the
    room row covers two workers on Postgres (SQLite serialises writers and the
    lite profile is one worker). Returns ``(turn, position, active)`` or
    ``None`` when the key is already at the cap (#216b-2 r2, item 4).
    """
    from django.db import connection
    from django.db.models import Count

    if lock is None:
        lock = _cap_lock(room_id, user_id)
    with lock:
        with transaction.atomic():
            if connection.vendor != "sqlite":
                # One row lock per room serialises two workers. SQLite writes
                # are serialised already, so it never needs this read.
                from .models import Chatroom

                Chatroom.objects.select_for_update().filter(pk=room_id).first()
            counts = dict(
                Turn.objects.filter(
                    room_id=room_id,
                    user_id=user_id,
                    state__in=("queued", "running", "committing"),
                )
                .values_list("state")
                .annotate(n=Count("id"))
            )
            waiting = counts.get("queued", 0)
            active = bool(counts.get("running", 0) or counts.get("committing", 0))
            if waiting >= cap:
                return None
            turn = create_turn(
                room_id=room_id,
                user_id=user_id,
                request_message_id=request_message_id,
            )
            return turn, waiting + 1, active


def queued_count(room_id: Any, user_id: Any) -> int:
    return count_queued(room_id, user_id)


def persist_turn_notice(room: Chatroom, text: str) -> Optional[Message]:
    try:
        return persist_kazi_message(room, content=text, origin=ORIGIN_TURN_NOTICE)
    except KaziMessageError:
        logger.warning("Turn notice not saved: the room key is unavailable")
        return None
    except Exception as exc:
        logger.warning("Turn notice not saved: %s", type(exc).__name__)
        return None
