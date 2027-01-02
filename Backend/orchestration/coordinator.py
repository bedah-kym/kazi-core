"""OrchestrationCoordinator — the chat routing facade.

`ChatConsumer.new_message` validates the WebSocket input surface (sender,
room, mute, rate-limit, encryption) and then delegates every decision
*after* `@Kazi` routing to this class. The coordinator owns the routing
pipeline (directives, pending confirmations, agent loop) and talks back to the
consumer through a small set of injected async callbacks so it has no Channels
dependency of its own.
"""
import asyncio
import contextlib
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple, Union

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.cache import cache

from orchestration.endings import Ending, OwnCalls, settled_by
from orchestration.telemetry import record_event
from orchestration.turns import (
    BUSY_LIVE,
    PauseContinuationLost,
    PauseContinuationStopped,
    TERMINAL_STATES,
    USER_CANCEL,
    TurnRef,
    aclaim_turn,
    afinalize_turn,
    aget_paused_turn,
    aget_turn,
    alink_message,
    approval_short_id_for_turn,
    approval_short_id_from_state,
    atransition,
    has_paused,
    last_ran_turn_before,
    pause_ttl_seconds,
    ref_from_turn,
)
from orchestration.turn_leases import (
    cancel_requested,
    register_live_turn,
    request_cancel,
    shutdown_grace_seconds,
    turn_fenced,
    turn_live,
    unregister_live_turn,
)
from chatbot.stream_protocol import (
    TEXT_CHANNEL_ANSWER,
    TEXT_CHANNEL_HARNESS,
    TEXT_CHANNEL_NARRATION,
    TEXT_CHANNEL_PENDING,
    TextSegment,
    TurnEvent,
    TurnEventSink,
    build_stream_sink,
    delegated_pairs,
    finish_won_ending,
    not_run_pair,
    provider_search_pair,
    tool_summary,
    won_terminal_timeout,
)
from orchestration.user_preferences import conservative_default_preferences, get_user_preferences
from orchestration.action_receipts import (
    fetch_recent_receipts,
    undo_last_action,
    format_receipt_list,
)
from orchestration.adaptive_task import (
    clear_task_state,
    clear_result_sets,
    is_cancel_request,
)
from orchestration.memory_state import (
    clear_memory,
    load_memory_summary,
    load_memory_summary_sync,
)
from orchestration.tool_calls import (
    did_not_run_reason,
    record_from_event,
    record_tool_calls,
)
from orchestration.reply_addresses import hide_secrets
from orchestration.reply_length import close_code_block
from orchestration.security_policy import redact_sensitive_text
from orchestration.tool_record import tool_record_input
from orchestration.whole_cuts import end_before
from orchestration.shell.chat_intents import (
    approval_reply_with_id,
    is_approval_reply,
    is_autopilot_request,
    is_budget_extend_reply,
    is_decline_reply,
    is_cancel_command,
    is_dismiss_suggestions_command,
    is_receipts_command,
    is_reset_command,
    is_undo_command,
)
from orchestration.agent_loop import (
    AGENT_LOOP_APPROVAL_KIND,
    LEASE_LOST_NOTE,
    run_agent_loop,
    has_pending_agent_state,
    has_pending_budget_state,
    pending_resume_kind,
    resume_after_confirmation,
    resume_with_more_budget,
    resume_after_quota,
    resume_after_expiry,
    decline_after_expiry,
    has_expired_pause,
    pending_approval_prompt,
    load_pending_state,
    _state_key,
    _pending_approval_record,
    cancel_pending_action,
    clear_loop_state,
    dismiss_pending_confirmation,
    _resolve_pending_approval,
    _untrusted_source,
    _conversation_tainted,
)
from orchestration.llm_client import TokenQuotaExceeded, _humanize_seconds, get_llm_client

logger = logging.getLogger(__name__)

MAX_TOOL_RECORDS = 10
_SHOWN_LIMIT = 2000
BUSY_TURN_NOTICE = (
    "Another reply is still being written for you in this room; send this "
    "again when it finishes."
)
UNEXPECTED_ERROR_NOTICE = (
    "Something went wrong on my side. Nothing further was run."
)
# Same wording the loop uses when it cannot record a pause safely.
UNRECORDED_PAUSE_NOTICE = (
    "\n\nI couldn't save this turn's pause safely, so I stopped here. Send a "
    "new message to continue."
)
DECLINED_ALREADY_ANSWERED_NOTICE = (
    "That approval had already ended, so nothing changed."
)
APPROVAL_ID_NO_LONGER_WAITING_NOTICE = (
    "That approval is no longer waiting, so nothing changed."
)
# #358 round 2: with no pause waiting, an id reply is an ordinary answer. The
# model gets the fact; no notice frame is sent and nothing is approved.
APPROVAL_ID_NO_PAUSE_FACT = (
    "[Harness: no approval is waiting; nothing was run or approved by this "
    "reply. Answer the user's message.]"
)
# How long the v2 text flush before a terminal may take; the terminal is
# attempted either way.
PRE_TERMINAL_FLUSH_SECONDS = 5.0
# End reasons only the agent loop's own fail-closed writer records on a
# ``failed`` row. That write belongs to this run, so the run sends its terminal.
LOOP_FAIL_REASONS = frozenset({
    "pause_not_recorded",
    "approval_not_recorded",
    "approval_not_confirmed",
    "approval_state_lost",
    "approval_no_held_call",
    "approval_consume_failed",
})


def _quota_resume_blocked_note(exc: TokenQuotaExceeded) -> str:
    """The honest line when a resume finds the hourly limit still reached.

    A resume must never claim the limit freed unless it was checked (T-F3b): say
    the limit is still reached, roughly when it frees, and that the paused turn
    is kept so a later ``continue`` picks up from where it stopped.
    """
    if getattr(exc, "reason", "limit") == "unreadable":
        return (
            "I still can't check this hour's token limit, so I've kept your paused "
            "turn rather than risk overrunning it. Please try again shortly.\n\n"
        )
    when = _humanize_seconds(getattr(exc, "retry_after_seconds", 0))
    return (
        f"The hourly token limit is still reached; it frees up in {when}. "
        "Your paused turn is kept — reply **continue** then and I'll pick up from "
        "where it stopped.\n\n"
    )


async def _quota_resume_still_blocked(user_id: int) -> Optional[TokenQuotaExceeded]:
    """The quota block still stopping this resume, or ``None`` if the hour has room.

    The hourly limit is checked with a zero-work call before the harness says it
    freed (T-F3b); the check fails closed, so a dead cache reads as blocked.
    """
    return await get_llm_client().check_hourly_quota(user_id)


async def _consent_postdates_prompt(
    room_id: Any, user_id: int, message_id: Optional[int],
) -> bool:
    """Whether the reply was sent after the pending prompt existed.

    A reply that waited on the room's turn lock, or came from a second tab,
    must never approve a prompt created after it was sent. Any missing piece
    (no request message, no approval row, an unreadable clock) denies consent,
    and so does a voice note: Kazi can mishear.
    """
    if message_id is None:
        return False

    def _check() -> bool:
        from django.utils import timezone

        from chatbot.models import Message
        from workflows.models import WorkflowApprovalRecord

        try:
            sent_at = (
                Message.objects.filter(pk=message_id, is_voice=False)
                .values_list("timestamp", flat=True)
                .first()
            )
            if sent_at is None:
                return False
            record = (
                WorkflowApprovalRecord.objects.filter(
                    kind=AGENT_LOOP_APPROVAL_KIND,
                    room_id=room_id,
                    requested_by_id=user_id,
                    status="pending",
                )
                .order_by("-created_at")
                .only("created_at", "expires_at")
                .first()
            )
            if record is None:
                return False
            now = timezone.now()
            if record.expires_at is not None and record.expires_at <= now:
                return False
            skew = int(getattr(settings, "CONSENT_SKEW_SECONDS", 2))
            return sent_at > record.created_at + timedelta(seconds=skew)
        except Exception as exc:
            logger.warning("Consent timestamp check failed: %s", exc)
            return False

    return await sync_to_async(_check)()


async def _consent_postdates_pause(
    paused_turn: Optional[Any], message_id: Optional[int],
) -> bool:
    """Whether a budget/quota reply was sent after the pause existed.

    The same rule as an approval reply (#216b-0): a "continue" that waited on
    the lock, or came from a second tab, must not resume work it never saw.
    A missing stamp, a missing message, an unreadable clock or a voice note
    denies consent.
    """
    if paused_turn is None or message_id is None:
        return False
    paused_at = getattr(paused_turn, "paused_at", None)
    if paused_at is None:
        # Pauses written before migration 0005 have no stamp. Derive one from
        # the expiry and the TTL. The quota TTL can be longer than the setting,
        # so this derived time is at or after the real pause: strictly safe.
        expires_at = getattr(paused_turn, "pause_expires_at", None)
        if expires_at is not None:
            paused_at = expires_at - timedelta(seconds=pause_ttl_seconds())
    if paused_at is None:
        return False

    def _check() -> bool:
        from chatbot.models import Message

        try:
            sent_at = (
                Message.objects.filter(pk=message_id, is_voice=False)
                .values_list("timestamp", flat=True)
                .first()
            )
            if sent_at is None:
                return False
            skew = int(getattr(settings, "CONSENT_SKEW_SECONDS", 2))
            return sent_at > paused_at + timedelta(seconds=skew)
        except Exception as exc:
            logger.warning("Pause consent timestamp check failed: %s", exc)
            return False

    return await sync_to_async(_check)()


SPOKEN_CONSENT_NOTICE = (
    "I heard you, but a voice note can't approve or allow anything, because I "
    "could mishear it. Please type your answer."
)


async def _is_voice_note(message_id: Optional[int]) -> bool:
    """A message that is gone counts as one: nobody can tell that it was typed."""
    if message_id is None:
        return False

    def _check() -> bool:
        from chatbot.models import Message

        return not Message.objects.filter(pk=message_id, is_voice=False).exists()

    return await sync_to_async(_check)()


STOPPED_TURN_NOTE = (
    "[Harness: the previous request was stopped partway through. Do not "
    "redo or resume it unless the user asks again.]"
)
STOP_ENDED_REPLY_LINE = (
    "\n\n[Harness: you stopped this turn. The step that was already running "
    "finished, and nothing after it ran.]"
)
# The stop landed while the model was writing, so that step did not finish.
STOP_CUT_REPLY_LINE = (
    "\n\n[Harness: you stopped this turn while the reply was being written. "
    "Nothing after that ran.]"
)
# Said to the others in the room when the person who asked is no longer in it.
STOP_LEFT_REPLY_LINE = "\n\n[Harness: this turn was stopped. Nothing after that ran.]"


async def _flag_after_message(flag_at: Any, message_id: Optional[int]) -> bool:
    """Whether a stop flag is at least as new as the reply being handled.

    On an unreadable clock the stop wins (fail closed): a resume must not run
    a step when the person's stop may be the newer instruction.
    """
    if message_id is None:
        return True

    def _check() -> bool:
        from chatbot.models import Message

        try:
            sent_at = (
                Message.objects.filter(pk=message_id)
                .values_list("timestamp", flat=True)
                .first()
            )
        except Exception:
            return True
        if sent_at is None:
            return True
        return flag_at >= sent_at

    return await sync_to_async(_check)()


async def _stopped_turn_note(
    room_id: Any, user_id: int, current_turn_id: Optional[str],
) -> str:
    """One line for the turn right after a person's stop (#216b-3, item 8).

    It is built from the Turn record, never from message text, so typing the
    same words as a user message gives them no harness standing. Only the last
    Turn of this key that actually ran before the current one decides it; a
    continuation placeholder, a queued row or a later row never does. The stop
    must carry the flag (`cancel_requested_at`), which is what separates a real
    stop from the queued rows a stop bulk-cancels (round 2, item 2).
    """
    turn = await sync_to_async(last_ran_turn_before)(
        room_id, user_id, current_turn_id,
    )
    if (
        turn is not None
        and turn.state == "cancelled"
        and turn.end_reason == USER_CANCEL
        and turn.cancel_requested_at is not None
    ):
        return STOPPED_TURN_NOTE
    return ""


async def _user_cancel_ending(ref: TurnRef) -> bool:
    """Whether a loop that stopped should end as a person's cancel, not a fence.

    A fence and a stop that both hold resolve as the fence: the row is no
    longer this owner's to write, so ``failed(lease_lost)`` wins. The DB flag
    is authoritative; the in-memory check keeps normal endings query-free.
    """
    if not cancel_requested(ref.id):
        return False
    if turn_fenced(ref.id):
        return False
    row = await aget_turn(ref.id)
    return bool(row is not None and row.cancel_requested_at is not None)


def _send_task_is_cancelling() -> bool:
    """Whether this task has a pending cancellation (Python 3.11+)."""
    task = asyncio.current_task()
    return bool(task is not None and task.cancelling())


async def _bounded_write(write, deadline: float) -> None:
    """Await ``write`` shielded; a cancel retry gets only the time left."""
    loop = asyncio.get_running_loop()
    try:
        await asyncio.wait_for(
            asyncio.shield(write), timeout=max(0.0, deadline - loop.time()),
        )
    except asyncio.CancelledError:
        try:
            await asyncio.wait_for(
                asyncio.shield(write), timeout=max(0.0, deadline - loop.time()),
            )
        except (Exception, asyncio.TimeoutError):
            pass
        raise


async def _flush_buffered_text(sink, stream_state: Dict) -> None:
    """Send buffered text to v2 before a terminal.

    The v1 tail is deliberately left in the buffer: it still rides the final
    chunk, so v1 frames stay byte-identical. Only the v2 socket needs the text
    before its terminal.
    """
    segments = list(stream_state.get("buffer") or [])
    start = int(stream_state.get("v2_tail_count", 0))
    new_segments = segments[start:]
    if not new_segments or sink is None:
        return
    joined_text = "".join(segment.text for segment in new_segments)
    flush_kind = (
        "harness"
        if all(segment.kind == "harness" for segment in new_segments)
        else "text"
    )
    emit_v2 = getattr(sink, "emit_v2_only", None)
    try:
        if callable(emit_v2):
            await emit_v2(TurnEvent(
                kind=flush_kind,
                text=joined_text,
                is_final=False,
                channel=new_segments[0].channel,
                segments=new_segments,
            ))
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning("Buffered text not flushed before the terminal")
    finally:
        stream_state["v2_tail_count"] = len(segments)


def _is_loop_failure(row) -> bool:
    """A ``failed`` row whose reason only the agent loop's writer records."""
    return bool(
        row is not None
        and row.state == "failed"
        and row.end_reason in LOOP_FAIL_REASONS
    )


async def _loop_failure_terminal(
    turn_box: Dict, ref, stream_state: Dict, *, sink=None, room_id=None,
    deadline: float,
) -> bool:
    """After a lost ending CAS, send the terminal the loop's own write owes.

    The loop's fail-closed writer ends this run's turn and sends no frame. Any
    ending this run then attempts loses to it, so the run sends that
    ``turn.failed`` itself, once (``loop_failure_sent`` is shared with the
    in-run check). Bounded by ``deadline``; a failed read sends nothing.
    """
    if turn_box.get("loop_failure_sent"):
        return True
    loop = asyncio.get_running_loop()
    try:
        row = await asyncio.wait_for(
            aget_turn(ref.id), timeout=max(0.01, deadline - loop.time()),
        )
    except (asyncio.TimeoutError, Exception):
        return False
    if not _is_loop_failure(row):
        return False
    turn_box["loop_failure_sent"] = True
    turn_box["settled"] = True
    fields = {"reason_code": row.end_reason, "partial": bool(row.partial)}
    try:
        await asyncio.wait_for(
            _flush_buffered_text(sink, stream_state),
            timeout=max(0.01, deadline - loop.time()),
        )
    except asyncio.CancelledError:
        logger.warning("Loop-failure flush cancelled; sending the terminal")
    except (asyncio.TimeoutError, Exception):
        logger.warning("Loop-failure flush failed; sending the terminal")
    try:
        if sink is not None:
            await asyncio.wait_for(
                sink.emit(TurnEvent(kind="terminal", data={
                    "turn_id": ref.id,
                    "frame": "turn.failed",
                    "fields": fields,
                })),
                timeout=max(0.01, deadline - loop.time()),
            )
        elif room_id is not None:
            from orchestration.stream_seq import emit_terminal

            await asyncio.wait_for(
                sync_to_async(emit_terminal)(
                    ref.id, room_id, "turn.failed", **fields,
                ),
                timeout=max(0.01, deadline - loop.time()),
            )
    except asyncio.CancelledError:
        raise
    except (asyncio.TimeoutError, Exception):
        logger.warning("Loop-failure terminal not sent within its bound")
    return True


async def _end_unexpected_turn(
    turn_box: Dict, stream_state: Dict, outcome: str, room_id=None, sink=None,
) -> bool:
    """Write the honest terminal state for an exception after the claim.

    ``CancelledError`` now means only the runner's shutdown cut this turn off:
    a closed tab does not cancel a turn, and a person's cancel arrives as
    ``cancel_requested_at`` (216b-3), not as task cancellation. A shutdown
    ending is ``failed("shutdown")`` with ``partial=True``: a tool may already
    have been dispatched without a visible ``tool_start`` event (E10), so
    "nothing ran" is never a safe guess. The write is shielded so it still
    lands; the caller re-raises the original exception either way.

    For an ``error`` outcome it returns True only when the ``failed(error)``
    transition really landed. The caller then saves the linked notice *after*
    the stream end, and this function marks the Turn settled so a second call
    does nothing.
    """
    ref = turn_box.get("ref")
    if ref is None or turn_box.get("settled"):
        return False
    unregister_live_turn(ref.id)
    from orchestration.stream_seq import clear_run_seq

    clear_run_seq(ref.id)
    saved_reply_id = None
    if outcome == "cancelled":
        # The server cut the turn off. It is not the user's cancel, and the
        # dispatch state is unknown until P3-5's per-call rows exist.
        if ref.state == "committing":
            # A reply already saved still completes; otherwise this is a
            # shutdown ending, not reply_not_saved (#303 r4, item 4).
            from orchestration.turns import _saved_reply_message_id

            try:
                saved_reply_id = await asyncio.wait_for(
                    asyncio.shield(
                        sync_to_async(_saved_reply_message_id)(ref.id),
                    ),
                    timeout=float(shutdown_grace_seconds()),
                )
            except (asyncio.TimeoutError, Exception):
                saved_reply_id = None
        updates: Dict = {
            "from_state": ref.state,
            "end_reason": "shutdown",
            "partial": True,
        }
    else:
        updates = {
            "from_state": ref.state,
            "end_reason": "error",
            "partial": bool(stream_state.get("tools") or stream_state.get("model")),
            "active_seconds": float(stream_state.get("elapsed") or 0),
        }
    task = asyncio.ensure_future(
        atransition(ref.id, ref.version, "failed", **updates) if saved_reply_id is None
        else afinalize_turn(ref.id, ref.version, reply_saved=True, own=stream_state.get("own_calls")),
    )
    if outcome != "cancelled":
        moved = False
        try:
            moved = bool(await task)
        except Exception:
            logger.warning("Could not record the turn's unexpected ending.")
        if not moved:
            # The loop's own failure write may be what this CAS lost to; then
            # this run owes its terminal.
            try:
                lost_grace = float(shutdown_grace_seconds())
            except Exception:
                lost_grace = 20.0
            await _loop_failure_terminal(
                turn_box, ref, stream_state, sink=sink, room_id=room_id,
                deadline=asyncio.get_running_loop().time() + lost_grace,
            )
            # The row already ended (or the write was lost). A notice linked
            # here would make a terminal Turn look answered; save none. Another
            # writer's terminal is final, so render nothing more under it.
            marker = getattr(sink, "mark_turn_ended", None)
            if callable(marker):
                marker(ref.id)
            return False
        turn_box["settled"] = True
        loop = asyncio.get_running_loop()
        try:
            error_grace = float(shutdown_grace_seconds())
        except Exception:
            error_grace = 20.0
        deadline = loop.time() + error_grace
        try:
            await asyncio.wait_for(
                _flush_buffered_text(sink, stream_state),
                timeout=max(0.01, deadline - loop.time()),
            )
        except asyncio.CancelledError:
            logger.warning(
                "Error-branch flush cancelled; sending the terminal",
            )
        except (asyncio.TimeoutError, Exception):
            logger.warning(
                "Error-branch flush failed; sending the terminal",
            )
        if sink is not None:
            try:
                await asyncio.wait_for(
                    sink.emit(TurnEvent(kind="terminal", data={
                        "turn_id": ref.id,
                        "frame": "turn.failed",
                        "fields": {
                            "reason_code": updates.get("end_reason") or "error",
                            "partial": bool(updates.get("partial")),
                        },
                    })),
                    timeout=max(0.01, deadline - loop.time()),
                )
            except asyncio.CancelledError:
                logger.warning(
                    "Error-branch terminal emit cancelled; row already ended",
                )
            except (asyncio.TimeoutError, Exception):
                logger.warning(
                    "Error-branch terminal emit failed; row already ended",
                )
        # The caller saves the notice after the stream end, so the browser's
        # is_final comes first.
        stream_state["deferred_notice_turn"] = ref.id
        return True
    # A shutdown ending is bounded like every other shutdown write: if the
    # database is stalled, the reaper (or the lite boot sweep) ends the row.
    grace = float(shutdown_grace_seconds())
    deadline = asyncio.get_running_loop().time() + grace
    try:
        await _bounded_write(task, deadline)
    except asyncio.TimeoutError:
        logger.warning("Shutdown ending write timed out; the reaper will end the turn.")
    # The write may have landed; then this writer owns the one terminal. The
    # emit is bounded by the grace left, like the write it follows.
    if task.done() and not task.cancelled():
        try:
            won = task.result()
        except Exception:
            won = False
        if won:
            loop = asyncio.get_running_loop()
            if isinstance(won, Ending):
                # The id that justified the ending: a second read could
                # fail and send null, which means "saved nothing on purpose".
                frame_type, fields = won.frame(saved_reply_id)
            else:
                frame_type = "turn.failed"
                fields = {
                    "reason_code": updates.get("end_reason") or "shutdown",
                    "partial": bool(updates.get("partial")),
                }
            try:
                await asyncio.wait_for(
                    _flush_buffered_text(sink, stream_state),
                    timeout=max(0.01, deadline - loop.time()),
                )
            except asyncio.CancelledError:
                logger.warning(
                    "Shutdown flush cancelled; sending the terminal",
                )
            except (asyncio.TimeoutError, Exception):
                logger.warning(
                    "Shutdown flush timed out; sending the terminal",
                )
            if sink is not None:
                try:
                    await asyncio.wait_for(
                        sink.emit(TurnEvent(kind="terminal", data={
                            "turn_id": ref.id,
                            "frame": frame_type,
                            "fields": fields,
                        })),
                        timeout=max(
                            0.01, deadline - asyncio.get_running_loop().time(),
                        ),
                    )
                except asyncio.CancelledError:
                    raise
                except (asyncio.TimeoutError, Exception):
                    logger.warning(
                        "Shutdown terminal frame not sent within the grace",
                    )
            elif room_id is not None:
                from orchestration.stream_seq import emit_terminal

                try:
                    await asyncio.wait_for(
                        sync_to_async(emit_terminal)(
                            ref.id, room_id, frame_type, **fields,
                        ),
                        timeout=max(
                            0.01, deadline - asyncio.get_running_loop().time(),
                        ),
                    )
                except asyncio.CancelledError:
                    raise
                except (asyncio.TimeoutError, Exception):
                    logger.warning(
                        "Shutdown terminal frame not sent within the grace",
                    )
        else:
            await _loop_failure_terminal(
                turn_box, ref, stream_state, sink=sink, room_id=room_id,
                deadline=deadline,
            )
    return False


def _tool_record(data: Dict) -> Dict:
    """One tool call of the turn, for a reply whose rows could not be saved: without addresses, unlike the rows."""
    result = data.get("result")
    result = result if isinstance(result, dict) else {}
    raw_input = data.get("input")
    raw_input = raw_input if isinstance(raw_input, dict) else {}
    shown = redact_sensitive_text(str(data.get("shown") or ""))
    return {
        "name": data.get("name") or "",
        "input": tool_record_input(raw_input),
        "status": result.get("status") or "",
        "shown": shown[:end_before(shown, _SHOWN_LIMIT)],
    }


def _cap_tool_records(records: List[Dict]) -> List[Dict]:
    if len(records) <= MAX_TOOL_RECORDS:
        return records
    dropped = len(records) - MAX_TOOL_RECORDS
    capped = [dict(record) for record in records[:MAX_TOOL_RECORDS]]
    capped[-1]["note"] = f"{dropped} more tool calls were not recorded."
    return capped


_AUTOPILOT_ARMED_REPLY = (
    "Autopilot armed for this room. Shell commands, including root and "
    "network ones, now run on this unsandboxed host without asking until "
    "the window expires or you say **autopilot off**. Commands on the "
    "destructive list still ask."
)
_AUTOPILOT_TAINT_NOTE = (
    " Because this room recently read untrusted content, commands that reach "
    "the network will still ask while the room holds it. That lifts on its "
    "own, though I can't tell you exactly when."
)
_AUTOPILOT_ARMED_TAINTED_REPLY = (
    "Autopilot armed for this room. Shell commands, including root ones, "
    "now run on this unsandboxed host without asking until the window "
    "expires or you say **autopilot off**. Commands on the destructive "
    "list still ask." + _AUTOPILOT_TAINT_NOTE
)
_AUTOPILOT_HINT = (
    "\n\nThis room's shell is unsandboxed, so I ask before commands like this. "
    "Reply **autopilot** to stop asking for a limited window; destructive "
    "commands will still ask."
)
_AUTOPILOT_HINT_TAINTED = (
    _AUTOPILOT_HINT
    + " While this room holds untrusted content, commands that reach the "
    "network will still ask."
)
_AUTOPILOT_NOT_ARMED_NO_PENDING_REPLY = (
    "Autopilot was not armed for this room. Nothing is waiting for approval; "
    "autopilot is armed by replying **autopilot** to a shell command's "
    "approval prompt."
)
_AUTOPILOT_ALREADY_ARMED_REPLY = (
    "Autopilot is already armed for this room. I won't extend the window; it "
    "will expire on its own. Commands on the destructive list still ask."
)
_AUTOPILOT_ALREADY_ARMED_TAINTED_REPLY = (
    _AUTOPILOT_ALREADY_ARMED_REPLY + _AUTOPILOT_TAINT_NOTE
)
_AUTOPILOT_NOT_APPLICABLE_REPLY = (
    "Autopilot doesn't apply to this room because its shell is sandboxed. "
    "There is nothing to arm here."
)
_AUTOPILOT_STATE_UNREADABLE_REPLY = (
    "I couldn't read whether autopilot is armed for this room. It is off for "
    "this turn; the harness will still ask before commands that need approval."
)
_AUTOPILOT_ARMED_RESUME_NOTE = (
    '[Harness: the user replied "autopilot" to the approval prompt. That '
    "approved the held command and armed autopilot for this room.]"
)


def _room_exists(room_id) -> bool:
    from chatbot.models import Chatroom

    return Chatroom.objects.filter(pk=room_id).exists()


def _terminal_is_out_of_run(turn_id, active_id, run_id) -> bool:
    """Whether a terminal needs the recorded next number from the DB."""
    return (
        str(turn_id) != str(active_id or "")
        and str(turn_id) != str(run_id or "")
    )


@dataclass(frozen=True)
class _SavedNotice:
    """A turn notice that was persisted, ready to announce through the sink."""

    room: Any
    message: Any
    content: str
    turn_continues: bool = False


def _saved_notice_event(notice: _SavedNotice) -> TurnEvent:
    return TurnEvent(
        kind="saved",
        data={
            "room": notice.room,
            "message": notice.message,
            "content": notice.content,
            "turn_continues": notice.turn_continues,
        },
    )


def _persist_turn_notice(
    room_id, text: str, *, turn_continues: bool = False, turn_id=None,
) -> Optional[_SavedNotice]:
    """Save one harness note without broadcasting it.

    The caller announces it through the turn's sink, so the saved frame and the
    persistence are not two separate decisions. Returning the row (rather than
    a bool) is what lets the sink carry the real message id.
    """
    from chatbot.kazi_messages import (
        KaziMessageError,
        ORIGIN_TURN_NOTICE,
        persist_kazi_message,
    )
    from chatbot.models import Chatroom

    room = Chatroom.objects.filter(pk=room_id).first()
    if room is None:
        return None
    try:
        message = persist_kazi_message(
            room, content=text, origin=ORIGIN_TURN_NOTICE,
            turn_continues=turn_continues, turn=turn_id, broadcast=False,
        )
    except KaziMessageError:
        logger.warning("Turn notice not saved: the room key is unavailable")
        return None
    except Exception as exc:
        logger.warning("Turn notice not saved: %s", type(exc).__name__)
        return None
    return _SavedNotice(
        room=room, message=message, content=text,
        turn_continues=turn_continues,
    )


def _history_replays_untrusted(history_msgs: Optional[List[dict]]) -> bool:
    """Whether the built history carries a replayed result from an untrusted tool."""
    for message in history_msgs or []:
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_use"
                and not str(block.get("id") or "").startswith("noexec-")
                and _untrusted_source(block.get("name"))
            ):
                return True
    return False


@dataclass(frozen=True)
class TurnContext:
    """The stable per-turn reads the coordinator needs before it routes.

    Loaded in one sync hop (FU-47 b). Everything here is read again on the
    next turn, so a preference change is never served from an earlier turn's
    snapshot. Pending state is reduced to a cheap existence snapshot: an empty
    one lets the runner path skip the full reads, and any doubt (or an actual
    pause/approval) takes the full, fresh path. Persona stays lazy in
    ``_with_persona_identity``, as on main.
    """

    user_preferences: Dict[str, Any]
    resolved_profile: Any
    # True only when the paused-only check saw no pause, no approval and no
    # legacy loop state. The runner path then skips the four pending reads;
    # any doubt leaves it False and takes the full, fresh path.
    nothing_pending: bool
    memory_summary: Optional[str]


def _load_turn_context_sync(
    user_id: int, room_id: Any, adaptive_context: Dict[str, Any], *,
    fast_path: bool, known_pending: bool = False,
) -> TurnContext:
    """Read the stable per-turn state in one worker hop.

    The fallback rules are the ones the coordinator used inline: a profile
    failure still lets the preferences path try, and learned overrides only
    apply when the user's own preferences loaded. Persona is lazy (the caller
    resolves it where main did), and the pending snapshot and memory summary
    are read only on the runner path that uses them.
    """
    profile_obj = None
    profile_loaded = False
    try:
        from orchestration.shell.profile_store import profile as load_profile

        profile_obj = load_profile(user_id)
        profile_loaded = True
    except Exception as e:
        logger.debug("Profile load skipped: %s", e)

    user_preferences = {}
    preferences_loaded = True
    if not profile_loaded:
        try:
            user_preferences = get_user_preferences(user_id)
        except Exception as e:
            logger.warning(f"User preferences load failed: {e}")
            user_preferences = conservative_default_preferences()
            preferences_loaded = False
    else:
        try:
            user_preferences = get_user_preferences(
                user_id, profile_obj=profile_obj,
            )
        except Exception as e:
            logger.warning(f"User preferences load failed: {e}")
            user_preferences = conservative_default_preferences()
            preferences_loaded = False

    if preferences_loaded:
        try:
            from orchestration.preference_mining import merge_learned_overrides

            user_preferences = merge_learned_overrides(
                user_preferences, user_id, room_id,
            )
        except Exception as e:
            logger.debug("Learned override merge skipped: %s", e)

    resolved_profile = None
    try:
        from orchestration.shell.profiles import resolve_profile

        resolved_profile = resolve_profile(room_id, user_preferences)
        user_preferences["shell_profile"] = resolved_profile.name
    except Exception as e:
        logger.debug("Shell profile resolution skipped: %s", e)

    user_preferences.pop("_shell_tainted", None)
    try:
        from orchestration.shell.autopilot import is_armed

        user_preferences["_shell_autopilot"] = bool(
            is_armed(user_id, room_id, profile_obj=profile_obj)
        )
        user_preferences["_shell_autopilot_known"] = True
    except Exception as e:
        # The gate stays closed. Keep "could not read" separate from a real
        # "not armed" so the reply and the prompt can say which one it is.
        logger.debug("Shell autopilot lookup skipped: %s", e)
        user_preferences["_shell_autopilot"] = False
        user_preferences["_shell_autopilot_known"] = False

    nothing_pending = False
    memory_summary = None
    if fast_path:
        if not known_pending:
            try:
                if not has_paused(room_id, user_id):
                    if _pending_approval_record(room_id, user_id) is None:
                        nothing_pending = not cache.get(
                            _state_key(room_id, user_id),
                        )
            except Exception:
                # Any doubt: take the full pending path (fail closed).
                nothing_pending = False
        memory_summary = load_memory_summary_sync(adaptive_context)

    return TurnContext(
        user_preferences=user_preferences,
        resolved_profile=resolved_profile,
        nothing_pending=nothing_pending,
        memory_summary=memory_summary,
    )


@dataclass
class OrchestrationResult:
    """What the consumer needs after the routing pipeline finishes."""

    full_response: str = ""
    persist: bool = True
    tools: List[Dict] = field(default_factory=list)
    # The reply in three parts: the answer the model wrote, what the harness
    # wrote, and narration the model wrote before a tool step. Only the answer
    # is replayed; narration is kept encrypted but never replayed.
    model_text: str = ""
    harness: str = ""
    narration: str = ""
    # True when the Turn's typed rows hold this turn's calls, so the reply
    # payload must not also carry the legacy ``tools`` list (D11).
    tool_calls_recorded: bool = False
    # The seq range this segment wrote. The reply links only rows in this
    # range, never an earlier segment's rows or a later writer's rows.
    tool_seq_first: Optional[int] = None
    tool_seq_last: Optional[int] = None
    # The durable turn this message belongs to; the consumer links the saved
    # reply to it. Empty only when no turn could be recorded.
    turn_id: str = ""
    # The fence and state of the turn when this result was produced. A turn in
    # ``committing`` is completed by ``finalize_turn`` only after the consumer
    # has saved the reply.
    turn_version: int = 0
    turn_state: str = ""
    # The saves and sends of this run, which decide how the turn ends.
    own_calls: Optional[OwnCalls] = field(default=None, repr=False)
    # This run read untrusted text, so the reply may repeat it (#636).
    read_untrusted: bool = False
    # The runner saves with broadcast off and emits the saved frame through the
    # sink. Direct callers keep the old save-and-broadcast behaviour.
    broadcast_saved: bool = True


class OrchestrationCoordinator:
    """Routes a single AI message through the full orchestration pipeline."""

    async def handle_message(
        self,
        *,
        query: str,
        user_id: int,
        room_id: str,
        username: str,
        message_id: Optional[int],
        send_chunk: Callable[[str, str, bool], Awaitable[None]],
        send_step_event: Callable[[str, dict], Awaitable[None]],
        get_context_prompt: Callable[[], Awaitable[str]],
        bump_signals: Callable[[List[Optional[str]]], None],
        history_messages: Optional[List[dict]] = None,
        history_untrusted: bool = False,
        claimed_turn: Optional[Any] = None,
        continue_pause: Optional[Callable[..., Awaitable[Any]]] = None,
        sink: Optional[TurnEventSink] = None,
        spoken: bool = False,
        picture_message_ids: Optional[List[int]] = None,
        alone_in_room: Optional[bool] = None,
    ) -> OrchestrationResult:
        """Route a chat turn, stream its response, and update room/user task state.

        Pending confirmations are handled before new requests and may execute
        actions; plain approval replies must match the whole message.
        ``send_chunk`` receives (correlation_id, text, is_final), while
        ``send_step_event`` receives (correlation_id, event_payload).
        ``get_context_prompt`` supplies extra agent context; ``bump_signals``
        receives action names after successful intent or workflow execution.
        ``history_untrusted`` says that an answer among ``history_messages``
        read untrusted text, also when its calls are not replayed.
        ``alone_in_room`` says that nobody but the asker can read the room;
        None when the caller does not know.

        Return the accumulated response with ``persist=False`` for a reset,
        otherwise ``True``. The caller saves it. The final ``done`` step and
        the ``is_final`` chunk are sent from one ``finally`` on every exit,
        including a reset, so the browser's stream always ends.

        Context-prompt and progress-frame failures are ignored. A failure from
        a fresh agent run ends the turn with one error message and nothing
        further runs; errors during confirmation resume propagate.
        """
        stream_state = {
            "buffer": [], "last_send": 0, "first_token_sent": False,
            "full_response": [], "model": [], "harness": [], "tools": [],
            "answers": [], "narrations": [],
            # Streamed text of the step still being written, and whether a step
            # was cut off: that text is shown, but never saved as the answer.
            "open_part": [], "cut": False, "after_cut": False,
            "chunks": 0, "chars": 0, "tool_calls_recorded": False,
            "tool_seq_first": None, "tool_seq_last": None, "own_calls": OwnCalls(),
            "read_untrusted": False,
            "done_message": "Request complete.", "ended": False,
            "cancelled": False,
        }  # nosec B105 — state keys, not a credential
        turn_box = {
            "ref": None, "settled": False, "hold": False, "agent_ran": False,
            "claim_status": "",
        }
        if sink is None:
            sink = build_stream_sink(
                send_chunk, send_step_event, step_id=f"turn_{message_id}",
                room_id=room_id, user_id=user_id,
            )

        async def _save_deferred_notice(*, shielded: bool = False) -> None:
            """Save the linked error notice once, best-effort.

            A late shutdown must not lose it after the ``failed(error)`` write
            landed, but it must not outlive the shutdown grace either: the
            shielded path bounds the save with the validated grace.
            """
            notice_turn = stream_state.get("deferred_notice_turn")
            if not (stream_state.get("deferred_notice") and notice_turn):
                return

            async def _persist_and_announce():
                notice = await sync_to_async(_persist_turn_notice)(
                    room_id, UNEXPECTED_ERROR_NOTICE, turn_id=notice_turn,
                )
                if isinstance(notice, _SavedNotice):
                    await sink.emit(_saved_notice_event(notice))
                return notice

            write = asyncio.ensure_future(_persist_and_announce())
            deadline = (
                asyncio.get_running_loop().time()
                + float(shutdown_grace_seconds())
            )
            try:
                await _bounded_write(write, deadline)
            except asyncio.CancelledError:
                raise
            except (Exception, asyncio.TimeoutError):
                logger.warning(
                    "Unexpected-error notice not saved (shielded=%s)",
                    shielded, exc_info=True,
                )

        try:
            return await self._handle_message_body(
                stream_state=stream_state,
                turn_box=turn_box,
                query=query,
                user_id=user_id,
                room_id=room_id,
                username=username,
                message_id=message_id,
                send_chunk=send_chunk,
                send_step_event=send_step_event,
                get_context_prompt=get_context_prompt,
                bump_signals=bump_signals,
                history_messages=history_messages,
                history_untrusted=history_untrusted,
                claimed_turn=claimed_turn,
                continue_pause=continue_pause,
                sink=sink,
                spoken=spoken,
                picture_message_ids=picture_message_ids,
                alone_in_room=alone_in_room,
            )
        except asyncio.CancelledError:
            # Shutdown cut this turn off. Do not let the stream-end sends
            # outlive the shutdown grace: skip them and let the runner write
            # the honest failed(shutdown) ending.
            stream_state["cancelled"] = True
            await _end_unexpected_turn(
                turn_box, stream_state, "cancelled", room_id=room_id,
                sink=sink,
            )
            raise
        except Exception:
            stream_state["deferred_notice"] = await _end_unexpected_turn(
                turn_box, stream_state, "error", room_id=room_id, sink=sink,
            )
            raise
        finally:
            current = asyncio.current_task()
            cancelling = bool(current is not None and current.cancelling())
            end_stream = stream_state.get("end_stream")
            if (
                end_stream is not None
                and not stream_state.get("cancelled")
                and not cancelling
            ):
                try:
                    await end_stream()
                except asyncio.CancelledError:
                    # Shutdown cut the turn off while its stream end was being
                    # sent. Keep the notice the failed(error) write earned,
                    # bounded by the grace, then let the cancellation continue.
                    await _save_deferred_notice(shielded=True)
                    await _end_unexpected_turn(
                        turn_box, stream_state, "cancelled", room_id=room_id,
                        sink=sink,
                    )
                    raise
                except Exception:
                    logger.warning("Stream end send failed", exc_info=True)
                    await _save_deferred_notice()
                else:
                    # After the stream end, so the browser never leaves an
                    # empty reply bubble for the saved notice to replace.
                    await _save_deferred_notice()

    async def _handle_message_body(
        self,
        *,
        stream_state: Dict,
        turn_box: Dict,
        query: str,
        user_id: int,
        room_id: str,
        username: str,
        message_id: Optional[int],
        send_chunk: Callable[[str, str, bool], Awaitable[None]],
        send_step_event: Callable[[str, dict], Awaitable[None]],
        get_context_prompt: Callable[[], Awaitable[str]],
        bump_signals: Callable[[List[Optional[str]]], None],
        history_messages: Optional[List[dict]] = None,
        history_untrusted: bool = False,
        claimed_turn: Optional[Any] = None,
        continue_pause: Optional[Callable[..., Awaitable[Any]]] = None,
        sink: Optional[TurnEventSink] = None,
        spoken: bool = False,
        picture_message_ids: Optional[List[int]] = None,
        alone_in_room: Optional[bool] = None,
    ) -> OrchestrationResult:
        if sink is None:
            sink = build_stream_sink(
                send_chunk, send_step_event, step_id=f"turn_{message_id}",
                room_id=room_id, user_id=user_id,
            )
        # The lines about the calls go to every screen in the room, like the reply.
        hide_in_lines = hide_secrets if alone_in_room else redact_sensitive_text
        if setter := getattr(sink, "hide_in_lines", None):
            setter(hide_in_lines)

        def _turn_id() -> str:
            ref = turn_box.get("ref")
            return ref.id if ref else ""

        def _register_turn(turn_id: str) -> None:
            """Register without losing a stop that landed just before this."""
            stopped = cancel_requested(turn_id)
            register_live_turn(turn_id)
            if stopped:
                request_cancel(turn_id)

        async def _start_turn() -> Optional[TurnRef]:
            claim = await aclaim_turn(
                room_id=room_id,
                user_id=user_id,
                request_message_id=message_id,
            )
            turn_box["claim_status"] = claim.status
            turn = claim.turn
            if turn is None:
                return None
            ref = ref_from_turn(turn)
            turn_box["ref"] = ref
            _register_turn(ref.id)
            return ref

        async def _sync_sink_turn(
            ref: Optional[TurnRef], *, resumed: bool = False,
            request_message_id: Any = None,
        ) -> None:
            """Point the v2 adapter at the turn this run is now emitting for.

            A paused turn keeps its id and its stored high-water mark, so its
            first frame after resume is the next number. The placeholder turn
            the "yes" created is superseded and never borrows that number.
            """
            stream_state["own_calls"].resumed = stream_state["own_calls"].resumed or resumed
            setter = getattr(sink, "set_turn", None)
            if setter is None or ref is None:
                return
            base = int(getattr(ref, "stream_seq", 0) or 0)
            if resumed:
                await setter(
                    ref.id, next_seq=base + 1, started=True,
                    request_message_id=request_message_id,
                )
            else:
                await setter(
                    ref.id, next_seq=0, started=False,
                    request_message_id=request_message_id,
                )

        def _approval_resolved(
            approval_id: Any, decision: str,
        ) -> Optional[Dict[str, Any]]:
            """The ``approval.resolved`` fields, or None for a non-approval exit."""
            if not approval_id:
                return None
            return {
                "approval_id": approval_id, "decision": decision, "by": username,
            }

        async def _emit_resumed(
            request_message_id: Any = None, approval_id: Any = "",
        ) -> None:
            tid = _turn_id()
            if not tid or sink is None:
                return
            data: Dict[str, Any] = {
                "turn_id": tid,
                "request_message_id": request_message_id,
            }
            resolved = _approval_resolved(approval_id, "approved")
            if resolved is not None:
                data["approval_resolved"] = resolved
            await sink.emit(TurnEvent(kind="resumed", data=data))

        async def _emit_terminal(
            frame_type: str, *, approval: Optional[Dict[str, Any]] = None,
            **fields: Any,
        ) -> None:
            tid = _turn_id()
            if not tid or sink is None:
                return
            from orchestration.stream_seq import clear_run_seq

            data: Dict[str, Any] = {
                "turn_id": tid,
                "frame": frame_type,
                "fields": fields,
            }
            if approval is not None:
                data["approval_resolved"] = approval
            try:
                await sink.emit(TurnEvent(kind="terminal", data=data))
            finally:
                clear_run_seq(tid)

        async def _send_won_terminal(
            send, *, stop_line: bool = False, cleanup=None,
        ) -> None:
            """Run a won ending's cleanup, stop line and flush, then its terminal.

            Cleanup, the stop line and the flush run in this task, outside the
            send bound. A cleanup *error* still runs both text stages. Once a
            real task cancel is seen, the stop line and flush are skipped and
            only the terminal is attempted, bounded by ``min(5, grace)``; the
            cancel then goes on. A ``CancelledError`` the channel layer raises
            itself is not a task cancel: it is logged and the ending continues.
            ``send`` is a zero-arg factory for the not-yet-started terminal.
            """
            cancelled = False
            if cleanup is not None:
                try:
                    await cleanup()
                except asyncio.CancelledError:
                    if _send_task_is_cancelling():
                        cancelled = True
                    else:
                        logger.warning(
                            "Layer raised CancelledError during ending "
                            "cleanup; continuing",
                        )
                except Exception:
                    logger.warning(
                        "Ending cleanup failed; still sending its terminal",
                        exc_info=True,
                    )
            if not cancelled and stop_line:
                try:
                    await _add_stopped_reply_line()
                except asyncio.CancelledError:
                    if _send_task_is_cancelling():
                        cancelled = True
                    else:
                        logger.warning(
                            "Layer raised CancelledError at the stop line; "
                            "continuing",
                        )
                except Exception:
                    logger.warning(
                        "Stop line not sent", exc_info=True,
                    )
            if not cancelled:
                try:
                    await flush_text_buffer()
                except asyncio.CancelledError:
                    if _send_task_is_cancelling():
                        cancelled = True
                    else:
                        logger.warning(
                            "Layer raised CancelledError at the flush; "
                            "continuing",
                        )
                except Exception:
                    logger.warning(
                        "Text before the terminal not sent", exc_info=True,
                    )
            await finish_won_ending(
                None, send, timeout=_after_cancel_timeout(),
            )
            if cancelled:
                raise asyncio.CancelledError

        async def _emit_terminal_for(
            turn_id: Any, frame_type: str, *,
            approval: Optional[Dict[str, Any]] = None, **fields: Any,
        ) -> None:
            if not turn_id or sink is None:
                return
            active = getattr(sink, "active_turn_id", None)
            active_id = active() if callable(active) else ""
            if _terminal_is_out_of_run(turn_id, active_id, _turn_id()):
                # A turn this run has never rendered needs the recorded next
                # number, not a fresh adapter state at seq 0. The run's own
                # turn never takes that path (even a v1-only sink has no
                # active v2 id). The caller owns the one bound.
                from orchestration.stream_seq import emit_terminal

                before = (
                    [{"type": "approval.resolved", **approval}]
                    if approval is not None else []
                )
                await sync_to_async(emit_terminal)(
                    turn_id, room_id, frame_type, before=before, **fields,
                )
                return
            from orchestration.stream_seq import clear_run_seq

            data: Dict[str, Any] = {
                "turn_id": str(turn_id),
                "frame": frame_type,
                "fields": fields,
            }
            if approval is not None:
                data["approval_resolved"] = approval
            try:
                await sink.emit(TurnEvent(kind="terminal", data=data))
            finally:
                clear_run_seq(turn_id)

        def _mark_sink_ended(turn_id: Any) -> None:
            """A lost terminal CAS: stop the v2 adapter rendering this turn."""
            marker = getattr(sink, "mark_turn_ended", None)
            if callable(marker) and turn_id:
                marker(turn_id)

        def _after_cancel_timeout() -> float:
            # A real cancel skips the stop line and flush, so the terminal send
            # gets only min(5, grace). The runner's own drain waits until the
            # shutdown deadline (grace plus min(5, max(1, grace)));
            # this terminal must finish inside that window.
            return won_terminal_timeout()

        def ledger_line_timeout() -> float:
            """The optional ledger line's own small budget before a terminal.

            Well under the terminal's window, so a stalled ledger send costs
            the terminal at most this much and never its whole bound.
            """
            return min(1.0, max(0.05, won_terminal_timeout() / 4))

        def _adopt_timeout() -> float:
            try:
                return max(0.01, float(shutdown_grace_seconds()))
            except Exception:
                return 5.0

        async def _adopt_paused_turn() -> bool:
            """Swap the runner's placeholder for the paused Turn (an ending path).

            The runner keeps the placeholder as its claimed Turn until the pause
            really resumes or really ends. On a hold the paused Turn is left
            untouched with its state and approval row.
            """
            paused = turn_box.get("paused_turn")
            if paused is None:
                return True
            try:
                new_ref = await continue_pause(paused, message_id)
            except PauseContinuationLost:
                # The other writer won; the caller shows the honest line.
                return False
            if new_ref is None:
                return False
            turn_box["ref"] = new_ref
            turn_box["paused_turn"] = None
            await _sync_sink_turn(new_ref, resumed=True)
            return True

        async def _resume_turn(ref: TurnRef) -> bool:
            paused = turn_box.get("paused_turn")
            # The paused turn's state was already decrypted for this message;
            # read its approval id before continue_pause clears the pause. A
            # budget or quota pause sends no resolved, whatever the state holds.
            approval_id = (
                approval_short_id_from_state(loop_state)
                if getattr(paused, "pause_kind", None) == "approval" else ""
            )
            if paused is not None and continue_pause is not None:
                # Deferred handoff: the swap happens only now, when the pause
                # really resumes, not when the message is first read. Record
                # the id so a shutdown cancel after the swap commits can still
                # resolve the card from the runner's recovery terminal.
                setter = getattr(sink, "set_resume_approval", None)
                if callable(setter):
                    setter(approval_id)
                try:
                    new_ref = await continue_pause(paused, message_id)
                except PauseContinuationStopped:
                    # The person's stop is newer than this reply: nothing
                    # resumed runs a step (#216b-3 round 2, item 1).
                    await _end_resume_stopped(approval_id)
                    return False
                except PauseContinuationLost:
                    # The other writer won; the caller shows the honest line.
                    return False
                if new_ref is None:
                    return False
                turn_box["ref"] = new_ref
                turn_box["paused_turn"] = None
                await _sync_sink_turn(
                    new_ref, resumed=True, request_message_id=message_id,
                )
                await _emit_resumed(message_id, approval_id)
                return True
            if ref.state == "running":
                # A paused Turn was missing (an older turn or a test double);
                # the new record is already running, so only link the reply.
                await alink_message(ref.id, message_id)
                _register_turn(ref.id)
                return True
            row = await aget_turn(ref.id)
            if (
                not approval_id
                and row is not None
                and getattr(row, "pause_kind", None) == "approval"
            ):
                approval_id = approval_short_id_from_state(loop_state)
            if (
                row is not None
                and row.cancel_requested_at is not None
                and await _flag_after_message(row.cancel_requested_at, message_id)
            ):
                await _end_resume_stopped(approval_id)
                return False
            moved = await atransition(
                ref.id, ref.version, "running",
                from_state="paused", pause_kind=None, pause_expires_at=None,
                end_reason=None,
            )
            if not moved:
                return False
            ref = TurnRef(id=ref.id, version=ref.version + 1, state="running")
            turn_box["ref"] = ref
            _register_turn(ref.id)
            await alink_message(ref.id, message_id)
            await _sync_sink_turn(
                ref, resumed=True,
                request_message_id=message_id,
            )
            await _emit_resumed(message_id, approval_id)
            return True

        async def _advance_turn(
            to_state: str, *, allow_adopt: bool = True, **kwargs,
        ) -> bool:
            if turn_box["settled"]:
                return False
            ref = turn_box.get("ref")
            if ref is None:
                return False
            moved = await atransition(
                ref.id, ref.version, to_state, from_state=ref.state, **kwargs,
            )
            if not moved:
                # A pause may already have been written by the loop itself
                # (the Turn is the source of truth). Adopt it rather than
                # writing a second transition. A terminal emitter must not
                # adopt: only the writer that won its CAS may send the frame.
                if allow_adopt and to_state in ("paused", "cancelled", "expired"):
                    current = await aget_turn(ref.id)
                    if current is not None and current.state == to_state:
                        turn_box["ref"] = ref_from_turn(current)
                        turn_box["settled"] = True
                        unregister_live_turn(ref.id)
                        if to_state in ("cancelled", "expired"):
                            _mark_sink_ended(ref.id)
                        return True
                if to_state in TERMINAL_STATES and await _send_loop_failure(ref):
                    return False
                # The write was lost: another writer owns or ended this row, so
                # this process must stop renewing it and renders nothing more.
                if to_state in TERMINAL_STATES or to_state == "paused":
                    _mark_sink_ended(ref.id)
                unregister_live_turn(ref.id)
                return False
            turn_box["ref"] = TurnRef(
                id=ref.id, version=ref.version + 1, state=to_state,
            )
            if to_state in TERMINAL_STATES or to_state == "paused":
                turn_box["settled"] = True
                unregister_live_turn(ref.id)
            return True

        async def _send_loop_failure(ref: TurnRef) -> bool:
            """Send the terminal for a failure the agent loop itself wrote.

            The loop's fail-closed writer (``_fail_turn_now``) ends this run's
            own turn but sends no frame, so the coordinator's later CAS loses
            to it. Only that writer records these reasons on a ``failed`` row,
            so the win is taken as this run's and its terminal is sent once.
            ``_fail_turn_now`` is not fenced by version (agent_loop.py), so a
            stale loop in another process could in theory fail a row this
            process resumed; that cross-process window is a listed gap.
            Any other ending is another writer's, and its terminal is theirs.
            """
            if turn_box.get("loop_failure_sent"):
                return True
            try:
                current = await aget_turn(ref.id)
            except Exception:
                return False
            if not _is_loop_failure(current):
                return False
            turn_box["loop_failure_sent"] = True
            turn_box["ref"] = ref_from_turn(current)
            turn_box["settled"] = True
            unregister_live_turn(ref.id)
            fields = {
                "reason_code": current.end_reason,
                "partial": bool(current.partial),
            }
            await _send_won_terminal(
                lambda: _emit_terminal("turn.failed", **fields),
            )
            return True

        async def _add_stopped_reply_line() -> None:
            """End the saved reply with the one honest stop line, once."""
            if turn_box.get("stopped_reply_added"):
                return
            turn_box["stopped_reply_added"] = True
            from chatbot.room_access import is_here

            if not await sync_to_async(is_here)(room_id, user_id):
                await emit_text(STOP_LEFT_REPLY_LINE, harness=True)
                return
            await emit_text(
                STOP_CUT_REPLY_LINE if stream_state["cut"]
                else STOP_ENDED_REPLY_LINE,
                harness=True,
            )

        async def _stop_pause_edge() -> bool:
            """End a flagged Turn at a pause edge instead of showing a prompt."""
            turn_id = _turn_id()
            if not turn_id or turn_box.get("settled"):
                return False
            if turn_fenced(turn_id):
                # A fence wins over a stop: the row is no longer this owner's
                # to end as the person's cancel (same rule as the loop ending).
                return False
            if not cancel_requested(turn_id):
                row = await aget_turn(turn_id)
                if row is None or row.cancel_requested_at is None:
                    return False
                request_cancel(turn_id)
            else:
                row = await aget_turn(turn_id)
            if (
                row is None
                or row.cancel_requested_at is None
                or row.state not in ("running", "paused")
            ):
                return False
            # Read the held calls while the Turn still carries its pause state;
            # cancelling clears it.
            held_state = await load_pending_state(
                room_id, user_id, turn_id=str(row.pk),
            )
            held = list(
                getattr(held_state, "pending_tools", None)
                or ([held_state.pending_tool] if held_state and held_state.pending_tool else [])
            )
            partial = bool(stream_state["tools"] or stream_state["model"])
            moved = await atransition(
                str(row.pk), row.version, "cancelled",
                from_state=row.state, end_reason=USER_CANCEL, partial=partial,
            )
            if moved:
                turn_box["ref"] = TurnRef(
                    id=str(row.pk), version=row.version + 1, state="cancelled",
                )
            else:
                _mark_sink_ended(str(row.pk))
            turn_box["settled"] = True
            unregister_live_turn(str(row.pk))

            async def _cleanup() -> None:
                try:
                    try:
                        await _resolve_pending_approval(
                            room_id, user_id, "cancelled",
                            comment="The user stopped this turn.",
                            turn_id=str(row.pk),
                        )
                    except Exception:
                        logger.warning(
                            "Stopped pause approval row not resolved",
                            exc_info=True,
                        )
                    if not turn_box.get("stop_rows_written"):
                        turn_box["stop_rows_written"] = True
                        ledger_pairs.extend(await _record_not_run(
                            held, "skipped", "you stopped the turn",
                            int(getattr(held_state, "iteration", 0) or 0),
                            turn_id=str(row.pk), announce=False,
                        ))
                        await _refresh_turn_memory(str(row.pk))
                finally:
                    # An error from a row write must not leave the pause
                    # resumable: the turn is already cancelled.
                    clear_loop_state(room_id, user_id)

            ledger_pairs: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []

            async def _speak_stop() -> None:
                if ledger_pairs and not _send_task_is_cancelling():
                    # The line is optional; the terminal is not. Give the line
                    # its own small budget so a stalled send can never eat the
                    # won terminal's window; a real shutdown cancel skips it.
                    try:
                        await asyncio.wait_for(
                            sink.emit(TurnEvent(
                                kind="tool_ledger",
                                data={
                                    "turn_id": str(row.pk),
                                    "ledger_pairs": ledger_pairs,
                                },
                            )),
                            timeout=ledger_line_timeout(),
                        )
                    except asyncio.CancelledError:
                        if _send_task_is_cancelling():
                            raise
                        logger.warning("Stopped turn's ledger line skipped")
                    except Exception:  # noqa: BLE001 - the terminal still goes out
                        logger.warning(
                            "Stopped turn's ledger line skipped",
                        )
                await _emit_terminal_for(
                    str(row.pk), "turn.cancelled",
                    reason=USER_CANCEL, partial=partial,
                )

            if moved:
                # Only a cancel this owner really wrote earns the stop line; a
                # lost write means another writer (the reaper) ended the row.
                await _send_won_terminal(
                    _speak_stop,
                    stop_line=True,
                    cleanup=_cleanup,
                )
            else:
                await finish_won_ending(
                    _cleanup, None, timeout=_after_cancel_timeout(),
                )
            return True

        async def _end_resume_stopped(approval_id: Any = "") -> None:
            """A stop beat the resume swap: end the pause and the placeholder.

            ``approval_id`` carries the pause's short id on the non-runner path
            where the ref is the paused row itself; the paused-turn branches
            read it from their own held state.
            """
            turn_box["stopped"] = True
            ref = turn_box.get("ref")
            paused = turn_box.get("paused_turn")
            # The paused branch below resolves the card. The ref branch must not
            # repeat that id: the placeholder is a different turn and, on a lost
            # pause CAS, this writer owes it nothing. Only the non-runner path
            # (no separate paused turn) carries the id on the ref.
            placeholder_approval_id = approval_id if paused is None else ""
            stopped_partial = bool(stream_state["tools"] or stream_state["model"])
            if paused is not None:
                held_state = await load_pending_state(
                    room_id, user_id, turn_id=str(paused.pk),
                )
                paused_approval_id = ""
                if getattr(paused, "pause_kind", None) == "approval":
                    paused_approval_id = approval_short_id_from_state(
                        held_state,
                    )
                    if not paused_approval_id:
                        # The deadline passed after this row was captured, so
                        # the loader returned None while the row is still
                        # paused and this CAS can win. Read the captured row.
                        paused_approval_id = await sync_to_async(
                            approval_short_id_for_turn,
                        )(paused)
                moved_pause = await atransition(
                    str(paused.pk), paused.version, "cancelled",
                    from_state="paused", end_reason=USER_CANCEL,
                )
                if moved_pause:
                    # Only the winner may resolve the approval, clear the loop
                    # state or record the held calls; a "yes" may own them now.
                    async def _cleanup_pause() -> None:
                        try:
                            await cancel_pending_action(room_id, user_id)
                        except Exception:
                            logger.warning(
                                "Stopped resume pause not cancelled",
                                exc_info=True,
                            )
                        held = list(
                            getattr(held_state, "pending_tools", None)
                            or ([held_state.pending_tool] if held_state and held_state.pending_tool else [])
                        )
                        await _record_not_run(
                            held, "skipped", "you stopped the turn",
                            int(getattr(held_state, "iteration", 0) or 0),
                            turn_id=str(paused.pk),
                        )
                        await _refresh_turn_memory(str(paused.pk))

                    await _send_won_terminal(
                        lambda: _emit_terminal_for(
                            str(paused.pk), "turn.cancelled",
                            approval=_approval_resolved(
                                paused_approval_id, "cancelled",
                            ),
                            reason=USER_CANCEL, partial=False,
                        ),
                        cleanup=_cleanup_pause,
                    )
                else:
                    _mark_sink_ended(str(paused.pk))
                turn_box["paused_turn"] = None
            if ref is not None and ref.state in ("running", "paused"):
                moved = await _advance_turn(
                    "cancelled", end_reason=USER_CANCEL,
                    partial=stopped_partial, allow_adopt=False,
                )
                if moved:
                    # A loser must not speak the stop line.
                    await _send_won_terminal(
                        lambda: _emit_terminal(
                            "turn.cancelled",
                            approval=_approval_resolved(
                                placeholder_approval_id, "cancelled",
                            ),
                            reason=USER_CANCEL,
                            partial=stopped_partial,
                        ),
                        stop_line=True,
                    )
            else:
                # The ref is gone or already terminal, but a pause may still
                # wait. End it with its own CAS and terminal, not silently.
                waiting = await aget_paused_turn(room_id, user_id)
                if waiting is None:
                    try:
                        await cancel_pending_action(room_id, user_id)
                    except Exception:
                        logger.warning(
                            "Stopped resume pause not cancelled", exc_info=True,
                        )
                else:
                    waiting_state = await load_pending_state(
                        room_id, user_id, turn_id=str(waiting.pk),
                    )
                    waiting_approval_id = ""
                    if getattr(waiting, "pause_kind", None) == "approval":
                        waiting_approval_id = approval_short_id_from_state(
                            waiting_state,
                        )
                        if not waiting_approval_id:
                            # Same deadline race as the paused branch above.
                            waiting_approval_id = await sync_to_async(
                                approval_short_id_for_turn,
                            )(waiting)
                    moved_waiting = await atransition(
                        str(waiting.pk), waiting.version, "cancelled",
                        from_state="paused", end_reason=USER_CANCEL,
                    )
                    if moved_waiting:
                        async def _cleanup_waiting() -> None:
                            try:
                                await cancel_pending_action(room_id, user_id)
                            except Exception:
                                logger.warning(
                                    "Stopped waiting pause cleanup failed",
                                    exc_info=True,
                                )
                            waiting_held = list(
                                getattr(waiting_state, "pending_tools", None)
                                or (
                                    [waiting_state.pending_tool]
                                    if waiting_state and waiting_state.pending_tool
                                    else []
                                )
                            )
                            await _record_not_run(
                                waiting_held, "skipped", "you stopped the turn",
                                int(getattr(
                                    waiting_state, "iteration", 0,
                                ) or 0),
                                turn_id=str(waiting.pk),
                            )
                            await _refresh_turn_memory(str(waiting.pk))

                        await _send_won_terminal(
                            lambda: _emit_terminal_for(
                                str(waiting.pk), "turn.cancelled",
                                approval=_approval_resolved(
                                    waiting_approval_id, "cancelled",
                                ),
                                reason=USER_CANCEL, partial=False,
                            ),
                            cleanup=_cleanup_waiting,
                        )

        async def _resume_lost() -> None:
            """The 'elsewhere' line, unless the person's stop was the reason."""
            if turn_box.get("stopped"):
                return
            await emit_text(
                "This turn was already resumed elsewhere. Nothing further was run.",
                harness=True,
            )

        async def _cancel_other_turn(turn, reason: str) -> None:
            approval_id = await sync_to_async(approval_short_id_for_turn)(turn)
            moved = await atransition(
                str(turn.pk), turn.version, "cancelled",
                from_state=turn.state, end_reason=reason,
            )
            if moved:
                await _send_won_terminal(
                    lambda: _emit_terminal_for(
                        str(turn.pk), "turn.cancelled",
                        approval=_approval_resolved(approval_id, "cancelled"),
                        reason=reason, partial=bool(turn.partial),
                    ),
                )
            else:
                _mark_sink_ended(str(turn.pk))

        async def _finish_turn(reason: str) -> None:
            """Record the loop's ending honestly (mapping table in #216a)."""
            if turn_box["settled"]:
                return
            # On the runner path the ref is the placeholder while the paused
            # Turn is separate; a hold keeps the pause, not the placeholder.
            if turn_box["hold"] and turn_box.get("paused_turn") is None:
                return
            ref = turn_box.get("ref")
            if ref is None:
                return
            if reason == "lease_lost" and await _user_cancel_ending(ref):
                # The loop stops before its next step on either a fence or a
                # person's stop; the flag tells them apart (#216b-3, G5). Keep
                # results and receipts; end honestly as the person's cancel.
                partial = bool(stream_state["tools"] or stream_state["model"])
                moved = await _advance_turn(
                    "cancelled", end_reason=USER_CANCEL, partial=partial,
                    allow_adopt=False,
                )
                if moved:
                    # Only the writer that won its CAS speaks the stop line.
                    await _send_won_terminal(
                        lambda: _emit_terminal(
                            "turn.cancelled", reason=USER_CANCEL,
                            partial=partial,
                        ),
                        stop_line=True,
                    )
                return
            if reason in ("budget", "asked_for_more"):
                # At the configured ceiling the loop keeps no state to resume,
                # so a pause here would strand the turn. End it for good.
                if reason == "budget" and not await has_pending_budget_state(room_id, user_id):
                    partial = bool(stream_state["tools"] or stream_state["model"])
                    moved = await _advance_turn(
                        "failed", end_reason="budget", partial=partial,
                        active_seconds=float(stream_state.get("active_seconds") or 0),
                    )
                    if moved:
                        await _send_won_terminal(
                            lambda: _emit_terminal(
                                "turn.failed", reason_code="budget",
                                partial=partial,
                            ),
                        )
                    return
                await _advance_turn(
                    "paused", pause_kind="budget", end_reason=reason,
                    active_seconds=float(stream_state.get("active_seconds") or 0),
                )
                return
            if reason == "quota":
                await _advance_turn(
                    "paused", pause_kind="quota", end_reason="quota",
                )
                return
            if not await sync_to_async(_room_exists)(room_id):
                reason = "room_gone"
            if reason in ("finished", "refusal"):
                if ref.state == "running":
                    # ``completed`` waits for the consumer to save the reply;
                    # finalize_turn() is the only writer of that edge.
                    moved = await _advance_turn("committing", end_reason=reason)
                    if not moved:
                        return
                return
            # Every other ending is a failure; partial says whether anything
            # the user can see had already happened.
            partial = bool(stream_state["tools"] or stream_state["model"])
            moved = await _advance_turn(
                "failed", end_reason=reason, partial=partial,
                active_seconds=float(stream_state.get("active_seconds") or 0),
            )
            if moved and reason != "room_gone":
                await _send_won_terminal(
                    lambda: _emit_terminal(
                        "turn.failed", reason_code=reason, partial=partial,
                    ),
                )

        def file_open_part(channel, *, cut=False):
            """File the streamed step's text now that its channel is known."""
            stream_state["cut"] = stream_state["cut"] or cut
            text = "".join(stream_state["open_part"])
            stream_state["open_part"] = []
            if not text:
                return
            if channel == TEXT_CHANNEL_NARRATION:
                stream_state["narrations"].append(text)
            else:
                stream_state["answers"].append(text)
            if cut:
                # What the person already read stays in the saved message, on
                # its own paragraph before the line that says why it stopped.
                text = text.rstrip() + "\n\n"
                stream_state["after_cut"] = True
            if cut or channel != TEXT_CHANNEL_NARRATION:
                stream_state["full_response"].append(text)

        async def end_text_part(channel, *, cut=False):
            file_open_part(channel, cut=cut)
            await sink.emit(TurnEvent(kind="part_end", channel=channel))

        async def emit_text(chunk_text, is_final=False, harness=False, channel=""):
            text_kind = "harness" if harness else "text"
            text_channel = (
                TEXT_CHANNEL_HARNESS if harness
                else (channel or TEXT_CHANNEL_ANSWER)
            )
            # The saved reply is the answer plus harness notices; narration is
            # kept aside. ``model`` stays every non-harness part so ``partial``
            # keeps its meaning (narration plus answer).
            if chunk_text:
                stream_state["harness" if harness else "model"].append(chunk_text)
                if harness:
                    if stream_state["open_part"]:
                        # The step died without an ending of its own.
                        file_open_part(TEXT_CHANNEL_NARRATION, cut=True)
                    stream_state["full_response"] += [
                        close_code_block("".join(stream_state["full_response"])),
                        chunk_text.lstrip("\n") if stream_state["after_cut"] else chunk_text,
                    ]
                    stream_state["after_cut"] = False
                elif text_channel == TEXT_CHANNEL_PENDING:
                    stream_state["open_part"].append(chunk_text)
                elif text_channel == TEXT_CHANNEL_NARRATION:
                    stream_state["narrations"].append(chunk_text)
                else:
                    stream_state["answers"].append(chunk_text)
                    stream_state["full_response"].append(chunk_text)

            # Filter leading whitespace if first token hasn't been sent
            if not stream_state["first_token_sent"] and not is_final:
                if not chunk_text.strip():
                    return  # Ignore pure whitespace at start
                chunk_text = chunk_text.lstrip()  # Trim leading space of first word
                stream_state["first_token_sent"] = True

            if chunk_text:
                stream_state["buffer"].append(TextSegment(
                    kind=text_kind, channel=text_channel, text=chunk_text,
                ))

            current_time = time.time()
            segments = list(stream_state["buffer"])
            joined_text = "".join(segment.text for segment in segments)

            # Send if buffer > 6 chars OR > 0.08s passed OR is_final
            # Streamed text is already paced where it is read.
            if (
                len(joined_text) > 6
                or (current_time - stream_state["last_send"]) > 0.08
                or is_final
                or text_channel == TEXT_CHANNEL_PENDING
            ):
                if joined_text or is_final:
                    # The flush keeps every fragment's own kind and channel;
                    # the event-level values are the first fragment's (or this
                    # call's for the empty final frame).
                    flush_kind = (
                        "harness"
                        if segments and all(
                            segment.kind == "harness" for segment in segments
                        )
                        else text_kind
                    )
                    flush_channel = (
                        segments[0].channel if segments else text_channel
                    )
                    full_event = TurnEvent(
                        kind=flush_kind,
                        text=joined_text,
                        is_final=is_final,
                        channel=flush_channel,
                        segments=segments,
                    )
                    v2_start = int(stream_state.get("v2_tail_count", 0))
                    emit_v1 = getattr(sink, "emit_v1_only", None)
                    emit_v2 = getattr(sink, "emit_v2_only", None)
                    if v2_start and not segments[v2_start:] and not is_final:
                        # The v2 tail already went out; keep the rest for the
                        # v1 final chunk rather than sending it twice.
                        stream_state["last_send"] = current_time
                        return
                    if joined_text:
                        # Count the tail once, not on the no-op re-flush above.
                        stream_state["chunks"] += 1
                        stream_state["chars"] += len(joined_text)
                    if v2_start and callable(emit_v1):
                        # The v2 socket already got the first ``v2_start``
                        # segments; v1 still gets the whole tail in its old
                        # final chunk, and v2 gets only what is new.
                        await emit_v1(full_event)
                        new_segments = segments[v2_start:]
                        if (new_segments or is_final) and callable(emit_v2):
                            await emit_v2(TurnEvent(
                                kind=(
                                    "harness"
                                    if new_segments and all(
                                        segment.kind == "harness"
                                        for segment in new_segments
                                    )
                                    else flush_kind
                                ),
                                text="".join(
                                    segment.text for segment in new_segments
                                ),
                                is_final=is_final,
                                channel=(
                                    new_segments[0].channel
                                    if new_segments else flush_channel
                                ),
                                segments=new_segments,
                            ))
                        stream_state["v2_tail_count"] = 0
                    else:
                        # The sink is the one place that records a lost frame,
                        # so a text failure is counted once, not twice.
                        await sink.emit(full_event)
                    if is_final:
                        record_event(
                            "progress_event",
                            {
                                "phase": "stream",
                                "state": "completed",
                                "chunks": stream_state["chunks"],
                                "chars": stream_state["chars"],
                                "room_id": room_id,
                                "user_id": user_id,
                                "turn_id": _turn_id(),
                            },
                        )
                    stream_state["buffer"] = []
                    stream_state["last_send"] = current_time

        async def flush_text_buffer():
            """Send buffered text to v2 before a terminal.

            The v1 tail stays in the buffer and still rides the final chunk, so
            the v1 stream is unchanged; only v2 needs the text before the
            terminal.
            """
            segments = list(stream_state["buffer"])
            start = int(stream_state.get("v2_tail_count", 0))
            new_segments = segments[start:]
            if not new_segments:
                return
            joined_text = "".join(segment.text for segment in new_segments)
            flush_kind = (
                "harness"
                if all(segment.kind == "harness" for segment in new_segments)
                else "text"
            )
            flush_channel = new_segments[0].channel
            emit_v2 = getattr(sink, "emit_v2_only", None)
            try:
                if callable(emit_v2):
                    # A stalled send must not hold back the terminal that
                    # follows: the flush gets a short budget of its own.
                    await asyncio.wait_for(emit_v2(TurnEvent(
                        kind=flush_kind,
                        text=joined_text,
                        is_final=False,
                        channel=flush_channel,
                        segments=new_segments,
                    )), timeout=PRE_TERMINAL_FLUSH_SECONDS)
            except asyncio.TimeoutError:
                logger.warning("Buffered text not flushed before the terminal")
            finally:
                stream_state["v2_tail_count"] = len(segments)

        async def emit_progress(phase, state, message_text=""):
            send_ok = await sink.emit(TurnEvent(
                kind="progress",
                phase=phase,
                state=state,
                message=message_text,
            ))
            record_event(
                "progress_event",
                {
                    "phase": phase,
                    "state": state,
                    "room_id": room_id,
                    "user_id": user_id,
                    "turn_id": _turn_id(),
                    "sent": send_ok,
                },
            )

        async def announce_saved(notice) -> None:
            """Announce a notice that was saved with broadcast off."""
            if isinstance(notice, _SavedNotice):
                await sink.emit(_saved_notice_event(notice))

        async def announce_already_answered() -> None:
            """A lost decline still answers the person, as a saved message."""
            notice = await sync_to_async(_persist_turn_notice)(
                room_id, DECLINED_ALREADY_ANSWERED_NOTICE,
            )
            await announce_saved(notice)

        async def _end_stream():
            """Send the one ``done`` step and the one ``is_final`` chunk.

            The sends run in their own task and are awaited for at most the
            shutdown grace. A channel layer that never returns therefore cannot
            keep the turn open: cancellation or the timeout releases the turn,
            and the cancelled send is best-effort.
            """
            if stream_state.get("ended"):
                return
            stream_state["ended"] = True

            async def _send_end():
                try:
                    await emit_progress(
                        "done", "completed", stream_state.get("done_message"),
                    )
                except asyncio.CancelledError:
                    if _send_task_is_cancelling():
                        raise
                    # The channel layer raised it on the done step, not a
                    # shutdown of this send: still try the final chunk.
                    logger.warning(
                        "Stream end done step was cancelled by the channel layer",
                    )
                await emit_text("", is_final=True)

            def _discard(task):
                if not task.cancelled():
                    task.exception()

            send = asyncio.ensure_future(_send_end())
            grace = float(shutdown_grace_seconds())
            try:
                done, pending = await asyncio.wait({send}, timeout=grace)
            except asyncio.CancelledError:
                send.cancel()
                send.add_done_callback(_discard)
                raise
            if pending:
                logger.warning(
                    "Stream end send outlived the shutdown grace; ending anyway.",
                )
                for task in pending:
                    task.cancel()
                    task.add_done_callback(_discard)
            for task in done:
                if task.cancelled():
                    if _send_task_is_cancelling():
                        raise asyncio.CancelledError()
                    # The channel layer raised CancelledError inside the send,
                    # not a shutdown of this task: log it and end normally.
                    logger.warning(
                        "Stream end send was cancelled by the channel layer",
                    )
                    continue
                if task.exception() is not None:
                    logger.warning(
                        "Stream end send failed: %s",
                        task.exception().__class__.__name__,
                    )

        stream_state["end_stream"] = _end_stream

        adaptive_context = {
            "user_id": user_id,
            "room_id": room_id,
            "username": username,
        }
        # On the runner path this is one hop for preferences and the memory
        # summary. With no claimed turn the summary is its own hop, as on
        # main. Each turn reads them again, so nothing stale survives.
        known_pending = bool(
            getattr(claimed_turn, "paused_exists", False)
        ) if claimed_turn is not None else False
        turn_context = await sync_to_async(_load_turn_context_sync)(
            user_id, room_id, adaptive_context,
            fast_path=claimed_turn is not None,
            known_pending=known_pending,
        )
        memory_summary = (
            turn_context.memory_summary
            if claimed_turn is not None
            else await load_memory_summary(adaptive_context)
        )
        user_preferences = turn_context.user_preferences
        resolved_profile = turn_context.resolved_profile
        # One read per turn: the reset and pause checks below share this state.
        loop_state = None

        def _log_telemetry(event_type, payload=None):
            try:
                record_event(event_type, payload or {})
            except Exception:
                return

        async def _with_persona_identity(room_id, user_id, ctx_prompt: str) -> str:
            """Prepend the room persona's identity + skills to the loop context."""
            try:
                from orchestration.personas import (
                    persona_identity_prompt,
                    resolve_room_persona,
                )

                persona = await sync_to_async(resolve_room_persona)(
                    room_id, user_id,
                )
                if persona:
                    identity = persona_identity_prompt(persona, user_capabilities=user_preferences)
                    return "\n\n".join([identity, ctx_prompt or ""]).strip()
            except Exception as exc:
                logger.debug("Persona identity injection skipped: %s", exc)
            return ctx_prompt

        async def _environment_block() -> str:
            """Where commands run, from the shell layer rather than a guess.

            Returned separately so it can be its own prompt section and ride
            only with the shell tool (T-F2)."""
            if resolved_profile is None:
                return ""
            try:
                from orchestration.agent_prompts import build_environment_block
                from orchestration.shell.environment import get_shell_environment

                facts = await get_shell_environment(resolved_profile)
                if facts.get("profile") == "open":
                    # The turn already holds the value read at load; no extra
                    # read. None means the read failed, not "not armed".
                    if user_preferences.get("_shell_autopilot_known") is False:
                        facts["autopilot_armed"] = None
                    else:
                        facts["autopilot_armed"] = bool(
                            user_preferences.get("_shell_autopilot")
                        )
                return build_environment_block(facts)
            except Exception as exc:
                logger.debug("Environment block skipped: %s", exc)
                return ""

        # Set when this turn's message is a stop word: the window stays off for
        # the whole turn even if the store write failed.
        autopilot_turn = {"forced_off": False}

        async def _refresh_shell_autonomy(prefs):
            """Re-read the armed window so a mid-run disarm/expiry takes effect."""
            from orchestration.shell import autopilot as autopilot_mod

            refreshed = dict(prefs) if isinstance(prefs, dict) else {}
            if autopilot_turn["forced_off"]:
                refreshed["_shell_autopilot"] = False
                refreshed["_shell_autopilot_known"] = True
                return refreshed
            try:
                refreshed["_shell_autopilot"] = bool(
                    await sync_to_async(autopilot_mod.is_armed)(user_id, room_id)
                )
                refreshed["_shell_autopilot_known"] = True
            except Exception as exc:
                logger.debug("Autopilot refresh skipped: %s", exc)
                refreshed["_shell_autopilot"] = False
                refreshed["_shell_autopilot_known"] = False
            return refreshed

        async def _has_pending_confirmation() -> bool:
            """An approval pause on the Turn (or a legacy durable row)."""
            return await has_pending_agent_state(room_id, user_id)

        async def _pending_armable_shell() -> bool:
            """True only when EVERY held call is a shell command the window covers.

            The turn's pre-loop state may no longer be the pending one (a new
            turn can pause after a directive clears the old state), so read the
            current state at confirmation time. A batch with one non-shell call
            is never confirmable by "autopilot".
            """
            state = await load_pending_state(room_id, user_id)
            if not state:
                return False
            held = list(
                getattr(state, "pending_tools", None)
                or ([getattr(state, "pending_tool", None)] if getattr(state, "pending_tool", None) else [])
            )
            tiers = list(getattr(state, "pending_tiers", None) or [])
            if not held:
                return False
            for index, pending in enumerate(held):
                if not isinstance(pending, dict):
                    return False
                if str(pending.get("name") or "") not in {"run_command", "run_shell", "shell_command"}:
                    return False
                tier = tiers[index] if index < len(tiers) else getattr(state, "pending_tier", None)
                if tier not in ("safe", "bounded"):
                    return False
            return True

        async def _room_is_tainted() -> bool:
            """Whether the turn starts tainted. Unreadable means yes.

            The loop starts tainted for the room window or an untrusted
            history, and a turn with pictures taints the room, so the wording must use
            the same decision (C4).
            """
            if picture_message_ids or history_untrusted or _history_replays_untrusted(history_messages):
                return True
            try:
                return bool(await sync_to_async(_conversation_tainted)(room_id))
            except Exception as exc:
                logger.debug("Room taint read skipped: %s", exc)
                return True

        async def _autopilot_hint() -> str:
            """Offer the window only where it applies: an unsandboxed room, a coverable command."""
            if user_preferences.get("shell_profile") != "open" or user_preferences.get("_shell_autopilot"):
                return ""
            try:
                if not await _pending_armable_shell():
                    return ""
            except Exception:
                return ""
            return _AUTOPILOT_HINT_TAINTED if await _room_is_tainted() else _AUTOPILOT_HINT

        async def _record_room():
            """The room once, for encrypting the Turn's tool-call bodies."""
            room = turn_box.get("record_room")
            if room is not None:
                return room
            from chatbot.models import Chatroom

            try:
                room = await sync_to_async(Chatroom.objects.filter(pk=room_id).first)()
            except Exception:
                room = None
            turn_box["record_room"] = room
            return room

        def _note_tool_seqs(rows) -> None:
            seqs = [
                row.seq for row in rows or []
                if getattr(row, "seq", None) is not None
            ]
            if not seqs:
                return
            first, last = min(seqs), max(seqs)
            current_first = stream_state.get("tool_seq_first")
            current_last = stream_state.get("tool_seq_last")
            stream_state["tool_seq_first"] = (
                first if current_first is None else min(current_first, first)
            )
            stream_state["tool_seq_last"] = (
                last if current_last is None else max(current_last, last)
            )

        async def _persist_tool_event(data: Dict) -> List[Any]:
            """Append one tool_result event to the Turn's typed record.

            Returns the rows written, in record order (a delegate's sub-calls
            first, then its own call), so the live pairs can use their ids.
            """
            turn_id = _turn_id()
            if not turn_id:
                return []
            room = await _record_room()
            if room is None:
                return []
            try:
                created = await sync_to_async(record_from_event)(turn_id, room, data)
            except Exception as exc:
                logger.warning(
                    "Tool call record not saved: %s", exc.__class__.__name__,
                )
                return []
            _note_tool_seqs(created)
            stream_state["tool_calls_recorded"] = True
            return created

        async def _made_up_for(data: Dict, rows: List[Any]) -> List[str]:
            """Note the event's saves and sends, and say which earlier ones they make up for."""
            own = stream_state["own_calls"]
            try:
                new = own.add(turn_box.get("record_room"), data, rows)
            except Exception as exc:
                logger.warning("Call not noted for the ending: %s", exc.__class__.__name__)
                own.leave_it_to_the_record()
                return []
            try:
                return await sync_to_async(settled_by)(_turn_id(), own, new) if new else []
            except Exception as exc:
                logger.warning("Earlier calls not compared: %s", exc.__class__.__name__)
                return []

        async def _record_not_run(
            held: List[Dict], status: str, reason: str, iteration: int,
            *, turn_id: Optional[str] = None, announce: bool = True,
        ) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
            """Write the rows of held calls that resolved without running.

            Returns the ledger pairs it wrote, so a caller that must speak
            after its own flush can send them itself.
            """
            turn_id = turn_id or _turn_id()
            if not turn_id or not held:
                return []
            room = await _record_room()
            if room is None:
                return []
            records = [
                {
                    "call_id": call.get("id"),
                    "name": call.get("name"),
                    "input": call.get("input") or {},
                    "result": {"status": status, "message": reason},
                    "shown": did_not_run_reason(status),
                    "iteration": iteration,
                    "provenance": "main",
                    "not_run": True,
                }
                for call in held if isinstance(call, dict)
            ]
            try:
                created = await sync_to_async(record_tool_calls)(
                    turn_id, room, records,
                )
            except Exception as exc:
                logger.warning(
                    "Tool call record not saved: %s", exc.__class__.__name__,
                )
                return []
            _note_tool_seqs(created)
            stream_state["tool_calls_recorded"] = True
            calls = [call for call in held if isinstance(call, dict)]
            active = ""
            getter = getattr(sink, "active_turn_id", None)
            if callable(getter):
                active = getter()
            if str(active) != str(turn_id):
                # This run never rendered that turn's stream (a race another
                # writer owns): the rows are the record; invent nothing.
                return []
            try:
                pairs = [
                    not_run_pair(
                        row.call_id, row.name, row.status, reason,
                        tool_summary(call.get("input"), hide_in_lines),
                    )
                    for row, call in zip(created, calls)
                ]
                if pairs and announce:
                    # The live line for a call that never ran; the rows above
                    # are what a reload shows, and both use the row's call_id.
                    await sink.emit(TurnEvent(
                        kind="tool_ledger",
                        data={
                            "turn_id": str(turn_id),
                            "ledger_pairs": pairs,
                        },
                    ))
            except Exception as exc:  # noqa: BLE001 - the ending still has to go out
                logger.warning(
                    "Not-run ledger line skipped: %s", exc.__class__.__name__,
                )
                return []
            return pairs

        async def _refresh_turn_memory(turn_id: str) -> None:
            """Let last_actions follow the Turn's rows after a pause resolves."""
            if not turn_id:
                return
            from orchestration.memory_state import update_memory_state_batch

            try:
                await update_memory_state_batch(
                    {"user_id": user_id, "room_id": room_id, "turn_id": turn_id},
                    [],
                )
            except Exception as exc:
                logger.debug("Turn memory refresh skipped: %s", exc)

        async def _bump_server_tool_uses(turn_id: str, count: int) -> None:
            from django.db.models import F

            from orchestration.models import Turn

            try:
                await sync_to_async(Turn.objects.filter(pk=turn_id).update)(
                    server_tool_uses=F("server_tool_uses") + count,
                )
            except Exception as exc:
                logger.debug("server_tool_uses not recorded: %s", exc)

        async def _record_provider_search(
            count: int, *, name: str = "web_search", iteration: Any = None,
            parent_call_id: str = "",
        ) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
            """Record a provider-side search for Phase 4; it is never replayed.

            Returns the search's ledger line under the stored row's call id, or
            nothing when the row could not be written: the frame and the row
            must agree.
            """
            turn_id = _turn_id()
            if count <= 0 or not turn_id:
                return []
            call_id = f"server-{uuid.uuid4().hex[:12]}"
            line = [provider_search_pair(
                call_id, count, parent_call_id, name=name,
            )]
            await _bump_server_tool_uses(turn_id, count)
            room = await _record_room()
            if room is None:
                return []
            try:
                created = await sync_to_async(record_tool_calls)(turn_id, room, [{
                    "call_id": call_id,
                    "name": name,
                    "input": {},
                    "result": {"status": "ok"},
                    "shown": (
                        f"{name} ran on the provider ({count} request(s)); "
                        "its results are part of the assistant's reply."
                    ),
                    "iteration": iteration,
                    "provenance": "provider",
                    "retrieval": True,
                    "parent_call_id": parent_call_id,
                    "not_run": False,
                }])
            except Exception as exc:
                logger.warning(
                    "Provider search not recorded: %s", exc.__class__.__name__,
                )
                return []
            _note_tool_seqs(created)
            stream_state["tool_calls_recorded"] = True
            return line

        async def emit_tool_event(turn_event, state):
            """Emit one tool fact; v1 renders its progress frame in the adapter.

            Telemetry stays here so a failed progress frame is still counted, as
            it was when the coordinator built the frame itself.
            """
            send_ok = await sink.emit(turn_event)
            record_event(
                "progress_event",
                {
                    "phase": "executing",
                    "state": state,
                    "room_id": room_id,
                    "user_id": user_id,
                    "turn_id": _turn_id(),
                    "sent": send_ok,
                },
            )

        async def _relay_agent_events(events):
            """Relay a run's events, and end the run if the relay is cancelled.

            Without the close, a turn cancelled in the middle of a send leaves
            the model's stream open with nobody reading it.
            """
            async with contextlib.aclosing(events):
                await _relay_events(events)

        async def _relay_events(events):
            """Map AgentEvents to typed stream events, shared by every agent run."""
            async for event in events:
                if event.kind == "text":
                    await emit_text(
                        event.data.get("text", ""),
                        channel=event.data.get("channel") or TEXT_CHANNEL_ANSWER,
                    )
                elif event.kind == "text_delta":
                    await emit_text(
                        event.data.get("text", ""),
                        channel=event.data.get("channel") or TEXT_CHANNEL_ANSWER,
                    )
                elif event.kind == "text_end":
                    await end_text_part(
                        event.data.get("channel") or TEXT_CHANNEL_NARRATION,
                        cut=bool(event.data.get("cut")),
                    )
                elif event.kind == "harness":
                    text = event.data.get("text", "")
                    turn_id = _turn_id()
                    if (
                        text == LEASE_LOST_NOTE
                        and cancel_requested(turn_id)
                        and not turn_fenced(turn_id)
                    ):
                        # A person's stop is not a lost lease. The saved stop
                        # notice already says what happened; never print the
                        # fence line for it (#216b-3, item 5).
                        continue
                    await emit_text(text, harness=True)
                elif event.kind == "thinking":
                    await emit_progress("thinking", "started", "Reasoning…")
                elif event.kind == "tool_dispatch":
                    # v1 ignores it; the typed stream keeps the call's id and
                    # name before the fence check (217a-2a builds on this).
                    await sink.emit(TurnEvent(
                        kind="tool_dispatch",
                        name=event.data.get("name") or "action",
                        call_id=str(event.data.get("call_id") or ""),
                        tool_dispatch=True,
                        data=event.data,
                    ))
                elif event.kind == "tool_start":
                    # ``tool_start`` carries no id. v2 maps ``tool_dispatch``
                    # for the call id, so do not pretend this one has it.
                    await emit_tool_event(
                        TurnEvent(
                            kind="tool_start",
                            name=event.data.get("name") or "action",
                            call_id=None,
                            data=event.data,
                        ),
                        "started",
                    )
                elif event.kind == "tool_result":
                    not_run = bool(event.data.get("not_run"))
                    if not not_run:
                        # A call that did not run is not work done: never make
                        # the turn partial or the payload's legacy record.
                        stream_state["tools"].append(_tool_record(event.data))
                        if _untrusted_source(event.data.get("name")):
                            stream_state["read_untrusted"] = True
                    rows = await _persist_tool_event(event.data)
                    made_up_for = await _made_up_for(event.data, rows)
                    searches = await _record_provider_search(
                        int(event.data.get("server_tool_uses") or 0),
                        iteration=event.data.get("iteration"),
                        parent_call_id=str(event.data.get("id") or ""),
                    )
                    result = event.data.get("result", {})
                    delegated = []
                    if rows:
                        # Only rows that were written may speak: the pair uses
                        # the row's own (fallback) id, and a failed write sends
                        # no sub-call line at all.
                        try:
                            delegated = delegated_pairs(event.data, rows[:-1], hide_in_lines)
                        except Exception as exc:  # noqa: BLE001 - the turn still has to end well
                            logger.warning(
                                "Delegated call ledger line skipped: %s",
                                exc.__class__.__name__,
                            )
                            delegated = []
                    ledger_pairs = delegated + searches
                    await emit_tool_event(
                        TurnEvent(
                            kind="tool_result",
                            name=event.data.get("name") or "action",
                            call_id=str(event.data.get("id") or ""),
                            duration_ms=event.data.get("duration_ms"),
                            status=result.get("status", ""),
                            not_run=not_run,
                            data={
                                **event.data,
                                "ledger_pairs": ledger_pairs,
                                "settled": made_up_for,
                            },
                        ),
                        "skipped" if not_run else "completed",
                    )
                elif event.kind == "pictures_read":
                    stream_state["read_untrusted"] = True
                elif event.kind == "server_tool_use":
                    stream_state["read_untrusted"] = True
                    searches = await _record_provider_search(
                        int(event.data.get("count") or 0),
                        name=event.data.get("name") or "web_search",
                        iteration=event.data.get("iteration"),
                    )
                    if searches:
                        # v1 never showed a provider search; v2's ledger does.
                        await sink.emit(TurnEvent(
                            kind="tool_ledger",
                            data={"ledger_pairs": searches},
                        ))
                elif event.kind == "paused":
                    if turn_box.get("settled"):
                        continue
                    if await _stop_pause_edge():
                        continue
                    pause_kind = event.data.get("pause_kind") or "approval"
                    paused_event = TurnEvent(
                        kind="paused",
                        pause_kind=pause_kind,
                        expires_at=event.data.get("expires_at"),
                        data=event.data,
                    )
                    pause_updates = {
                        "pause_kind": pause_kind,
                        "end_reason": (
                            "awaiting_approval" if pause_kind == "approval"
                            else pause_kind
                        ),
                        "active_seconds": float(
                            event.data.get("active_seconds") or 0,
                        ),
                    }
                    render_paused = getattr(sink, "render_paused", None)
                    if callable(render_paused):
                        # Held text is a frame of this turn and must precede
                        # the pause (and its card) before the pause is numbered.
                        flusher = getattr(sink, "flush_held_text", None)
                        if callable(flusher):
                            await flusher(paused_event)
                        # Render first: the paused frame's number is whatever
                        # the frames between the loop's pause and it turned out
                        # to be. Store it before any socket sees the frame, then
                        # send (one write per pause).
                        frames, paused_seq, rollback = render_paused(paused_event)
                        if paused_seq is None:
                            # A v1-only sink has no v2 paused frame to number.
                            await sink.emit(paused_event)
                            await _advance_turn("paused", **pause_updates)
                        else:
                            from orchestration.stream_seq import persist_run_seq

                            try:
                                stored = bool(await sync_to_async(
                                    persist_run_seq,
                                )(_turn_id(), paused_seq))
                            except Exception:
                                stored = False
                            if not stored:
                                # Fail closed: never pause with a number a
                                # resume could repeat. Roll back the dry render
                                # so the honest line and terminal are
                                # contiguous, then tell the person plainly.
                                rollback()
                                pause_partial = bool(
                                    stream_state["tools"]
                                    or stream_state["model"]
                                )
                                ref = turn_box.get("ref")
                                try:
                                    held_state = await load_pending_state(
                                        room_id, user_id, turn_id=ref.id,
                                    )
                                except Exception:
                                    # A failed store usually means the DB is in
                                    # trouble; treat it as no held calls and
                                    # keep the one fail-closed path.
                                    logger.warning(
                                        "Fail-closed pause held read failed",
                                        exc_info=True,
                                    )
                                    held_state = None
                                moved = False
                                next_version = ref.version + 2
                                first_raised = False
                                # The loop's own pause is the writer: its
                                # version is this run's plus one. Retry a raised
                                # direct CAS once; never adopt-read after it
                                # raised.
                                try:
                                    moved = await atransition(
                                        ref.id, ref.version + 1, "cancelled",
                                        from_state="paused",
                                        end_reason="pause_not_recorded",
                                        partial=pause_partial,
                                    )
                                except Exception:
                                    first_raised = True
                                    logger.warning(
                                        "Fail-closed pause CAS raised; retrying",
                                        exc_info=True,
                                    )
                                    try:
                                        moved = await atransition(
                                            ref.id, ref.version + 1,
                                            "cancelled",
                                            from_state="paused",
                                            end_reason="pause_not_recorded",
                                            partial=pause_partial,
                                        )
                                    except Exception:
                                        logger.warning(
                                            "Fail-closed pause CAS raised twice",
                                            exc_info=True,
                                        )
                                        moved = False
                                if first_raised and not moved:
                                    # The first attempt may have committed and
                                    # then raised. Re-read, and treat as won
                                    # only the exact fail-closed write at the
                                    # version this CAS would have produced; a
                                    # different reason or version is another
                                    # writer's ending, never adopted here.
                                    try:
                                        current = await asyncio.wait_for(
                                            aget_turn(ref.id),
                                            timeout=_adopt_timeout(),
                                        )
                                    except Exception:
                                        current = None
                                    if (
                                        current is not None
                                        and current.state == "cancelled"
                                        and getattr(
                                            current, "end_reason", None,
                                        ) == "pause_not_recorded"
                                        and int(current.version) == int(
                                            ref.version,
                                        ) + 2
                                    ):
                                        moved = True
                                        next_version = int(current.version)
                                    elif (
                                        current is not None
                                        and current.state in TERMINAL_STATES
                                    ):
                                        _mark_sink_ended(ref.id)
                                if not moved and not first_raised:
                                    # The direct CAS returned False (lost, e.g.
                                    # this run wrote the pause itself): adopt
                                    # with a time-limited read, then CAS.
                                    try:
                                        adopted = await asyncio.wait_for(
                                            _advance_turn(
                                                "paused", **pause_updates,
                                            ),
                                            timeout=_adopt_timeout(),
                                        )
                                    except (asyncio.TimeoutError, Exception):
                                        logger.warning(
                                            "Fail-closed pause adopt read failed",
                                            exc_info=True,
                                        )
                                        adopted = False
                                    if adopted:
                                        ref = turn_box.get("ref")
                                        next_version = ref.version + 1
                                        try:
                                            moved = await atransition(
                                                ref.id, ref.version,
                                                "cancelled",
                                                from_state=ref.state,
                                                end_reason="pause_not_recorded",
                                                partial=pause_partial,
                                            )
                                        except Exception:
                                            logger.warning(
                                                "Fail-closed pause CAS failed",
                                                exc_info=True,
                                            )
                                            moved = False
                                if moved:
                                    turn_box["ref"] = TurnRef(
                                        id=ref.id, version=next_version,
                                        state="cancelled",
                                    )
                                    turn_box["settled"] = True
                                    unregister_live_turn(ref.id)

                                    async def _cleanup_unrecorded() -> None:
                                        try:
                                            # Nobody answered this card.
                                            await dismiss_pending_confirmation(
                                                room_id, user_id,
                                            )
                                        except Exception:
                                            logger.warning(
                                                "Unrecorded pause cleanup failed",
                                                exc_info=True,
                                            )
                                        held = list(
                                            getattr(
                                                held_state, "pending_tools",
                                                None,
                                            )
                                            or (
                                                [held_state.pending_tool]
                                                if held_state
                                                and held_state.pending_tool
                                                else []
                                            )
                                        )
                                        try:
                                            await _record_not_run(
                                                held, "skipped",
                                                "the pause could not be recorded",
                                                int(getattr(
                                                    held_state, "iteration", 0,
                                                ) or 0),
                                                turn_id=ref.id,
                                            )
                                            await _refresh_turn_memory(ref.id)
                                        except Exception:
                                            logger.warning(
                                                "Unrecorded pause rows not saved",
                                                exc_info=True,
                                            )
                                        # Save and show the honest line before
                                        # the terminal; the runner saves the
                                        # reply's harness text.
                                        await emit_text(
                                            UNRECORDED_PAUSE_NOTICE, harness=True,
                                        )

                                    await _send_won_terminal(
                                        lambda: _emit_terminal_for(
                                            ref.id, "turn.cancelled",
                                            reason="pause_not_recorded",
                                            partial=pause_partial,
                                        ),
                                        cleanup=_cleanup_unrecorded,
                                    )
                                continue
                            moved = await _advance_turn(
                                "paused", **pause_updates,
                            )
                            if moved:
                                # Only this run's pause sends the frame; a
                                # concurrent cancel already sent its terminal.
                                await sink.send_v2_frames(frames)
                    else:
                        await sink.emit(paused_event)
                        await _advance_turn("paused", **pause_updates)
                elif event.kind == "confirmation":
                    if await _stop_pause_edge():
                        continue
                    turn_box["new_pause_shown"] = True
                    await emit_text(event.data.get("message", "Please confirm.") + await _autopilot_hint(), harness=True)
                    calls = event.data.get("calls") or []
                    await sink.emit(TurnEvent(
                        kind="confirmation",
                        channel=TEXT_CHANNEL_HARNESS,
                        call_id=(
                            str(calls[0].get("call_id") or "")
                            if calls and isinstance(calls[0], dict) else ""
                        ),
                        expires_at=event.data.get("expires_at"),
                        data=event.data,
                    ))
                    await emit_progress("validating", "completed", "Waiting for confirmation.")
                elif event.kind == "budget_request":
                    if await _stop_pause_edge():
                        continue
                    await emit_text(
                        "\n\nI've paused this turn because it needs more budget than it "
                        "has left. Reply **more budget** and I'll continue from where I "
                        "stopped.",
                        harness=True,
                    )
                    await emit_progress("validating", "completed", "Waiting for more budget.")
                elif event.kind == "error":
                    message = event.data.get("message", "Something went wrong.")
                    if event.data.get("end_reason") == "length_limit":
                        # A cut-off response can stop mid-word, so start the
                        # note on its own paragraph. With no visible text the
                        # reply must not begin with blank lines.
                        if "".join(stream_state["model"]).strip():
                            message = "\n\n" + message
                        label = "Response cut short by the length limit."
                    else:
                        label = "Error encountered."
                    await emit_text(message, harness=True)
                    await emit_progress("executing", "completed", label)
                elif event.kind == "done":
                    stream_state["elapsed"] = event.data.get("elapsed")
                    stream_state["active_seconds"] = event.data.get("active_seconds")
                    turn_box["end_reason"] = event.data.get("end_reason") or "finished"
                    await _finish_turn(turn_box["end_reason"])
                    await sink.emit(TurnEvent(kind="done", data=event.data))

        def _agent_context(extra=None):
            context = {
                "user_id": user_id,
                "room_id": room_id,
                "alone_in_room": alone_in_room,
                "username": username,
                "preferences": user_preferences,
                "refresh_shell_autonomy": _refresh_shell_autonomy,
                "turn_id": _turn_id(),
                "turn_live": lambda: turn_live(_turn_id()) if _turn_id() else True,
            }
            if extra:
                context.update(extra)
            return context

        async def _handle_agent_loop(query_text: str, history_msgs, ctx_prompt: str, mem_summary: str, env_block: str = ""):
            """Run the agentic loop and map AgentEvents to WebSocket frames."""
            turn_box["agent_ran"] = True
            pending_note = "\n".join(
                note for note in (
                    turn_box.get("pending_note", ""),
                    turn_box.get("stop_note", ""),
                ) if note
            )
            await emit_progress("planning", "started", "Thinking…")
            await _relay_agent_events(run_agent_loop(
                user_message=query_text,
                context=_agent_context({
                    "raw_query": query_text, "user_message": query_text,
                    "voice_note_id": message_id if spoken else None,
                    "picture_message_ids": picture_message_ids,
                }),
                preferences=user_preferences,
                context_prompt=ctx_prompt,
                memory_summary=mem_summary,
                environment_block=env_block,
                history=history_msgs or None,
                history_tainted=history_untrusted or _history_replays_untrusted(history_msgs),
                pending_note=pending_note,
                nothing_pending=bool(turn_box.get("nothing_pending")),
            ))

        async def _handle_agent_resume(ctx_prompt: str, mem_summary: str, env_block: str = ""):
            """Resume a paused agent loop after user confirms."""
            turn_box["agent_ran"] = True
            await _relay_agent_events(resume_after_confirmation(
                context=_agent_context(),
                preferences=user_preferences,
                context_prompt=ctx_prompt,
                memory_summary=mem_summary,
                environment_block=env_block,
            ))

        async def _handle_agent_budget_resume(ctx_prompt: str, mem_summary: str, env_block: str = ""):
            """Continue a turn after the user granted it more budget (T-F3)."""
            turn_box["agent_ran"] = True
            await _relay_agent_events(resume_with_more_budget(
                context=_agent_context(),
                preferences=user_preferences,
                context_prompt=ctx_prompt,
                memory_summary=mem_summary,
                environment_block=env_block,
            ))

        async def _handle_agent_quota_resume(ctx_prompt: str, mem_summary: str, env_block: str = ""):
            """Continue a turn the hourly limit stopped, without more budget (T-F3b)."""
            turn_box["agent_ran"] = True
            await _relay_agent_events(resume_after_quota(
                context=_agent_context(),
                preferences=user_preferences,
                context_prompt=ctx_prompt,
                memory_summary=mem_summary,
                environment_block=env_block,
            ))

        async def _arm_autopilot_from_chat() -> bool:
            """Arm the window from an exact chat reply. Returns whether it armed."""
            from orchestration.shell import autopilot as autopilot_mod

            try:
                armed = await sync_to_async(autopilot_mod.arm)(user_id, room_id, armed_by=user_id)
            except Exception as exc:
                logger.warning("Autopilot arm failed: %s", exc)
                armed = False
            if armed:
                user_preferences["_shell_autopilot"] = True
                user_preferences["_shell_autopilot_known"] = True
                reply = (
                    _AUTOPILOT_ARMED_TAINTED_REPLY
                    if await _room_is_tainted()
                    else _AUTOPILOT_ARMED_REPLY
                )
                # Save the confirmation now, where it happened. A stop later in
                # the resumed run must read as newer, not older, after a reload.
                # The saved message is also the live delivery: streaming it too
                # would blink out when the turn's saved reply replaces the
                # stream pane. If it cannot be saved, keep the old delivery and
                # let the reply ride on the turn.
                saved = False
                try:
                    saved = await sync_to_async(_persist_turn_notice)(
                        room_id, reply, turn_continues=True,
                    )
                except Exception as exc:
                    logger.warning(
                        "Autopilot arm notice not saved: %s",
                        type(exc).__name__,
                    )
                if saved:
                    await announce_saved(saved)
                else:
                    await emit_text(reply, harness=True)
            else:
                await emit_text(
                    "I couldn't arm autopilot, so nothing has changed. It needs a room on "
                    "the unsandboxed shell profile. Reply yes or no to the pending command.",
                    harness=True,
                )
            return armed

        # Autopilot kill switch. Evaluated before every other handler and
        # whatever the loaded flag says, so no branch below can swallow a stop.
        # While an action is pending the broad, in-sentence match still applies
        # (it fails safe); with nothing pending only a whole-message stop
        # disarms the window, so "why did it stop?" reaches the model.
        from orchestration.shell.chat_intents import is_autopilot_disarm_request
        explicit_disarm = is_autopilot_disarm_request(query)
        if claimed_turn is not None and turn_context.nothing_pending:
            # The runner already holds this turn and the paused-only snapshot
            # says nothing is paused, awaiting approval or kept in the legacy
            # cache: skip the four pending reads (FU-47 b/c).
            loop_state = None
            pending_confirmation = False
            pending_budget = False
            pending_pause = ""
        else:
            loop_state = await load_pending_state(room_id, user_id)
            pending_confirmation = await _has_pending_confirmation()
            pending_budget = await has_pending_budget_state(room_id, user_id, state=loop_state)
            # A quota pause also keeps the turn with awaiting_budget set, but it
            # must resume without inflating the budget (T-F3b).
            pending_pause = await pending_resume_kind(room_id, user_id, state=loop_state) if pending_budget else ""
        cancel_request = is_cancel_request(query) if pending_confirmation else is_cancel_command(query)
        # "autopilot" is consent to a prompt the user has just seen. With
        # nothing pending it must not reach the model, which would otherwise
        # claim a window that was never armed (#315). Arming stays consent to a
        # prompt; this only tells the truth about the current state.
        autopilot_request_nothing_pending = bool(
            is_autopilot_request(query)
            and not pending_confirmation
            and not pending_budget
        )
        if explicit_disarm or cancel_request:
            was_armed = bool(user_preferences.get("_shell_autopilot"))
            autopilot_turn["forced_off"] = True
            user_preferences["_shell_autopilot"] = False
            disarmed = None
            try:
                from orchestration.shell import autopilot as autopilot_mod
                disarmed = await sync_to_async(autopilot_mod.disarm)(user_id, room_id, reason="chat")
            except Exception as exc:
                logger.warning("Autopilot disarm failed: %s", exc)
            user_preferences["_shell_autopilot_known"] = disarmed is not None
            if disarmed:
                await emit_text("Autopilot disarmed for this room.\n\n", harness=True)
            elif disarmed is None and (was_armed or explicit_disarm):
                await emit_text(
                    "I couldn't confirm autopilot was disarmed. It is off for this message; "
                    "disarm it from the operations inbox to be sure.",
                    harness=True,
                )
            elif explicit_disarm:
                await emit_text("Autopilot was not armed for this room.", harness=True)

        deferred_directive = None
        immediate_directive = bool(explicit_disarm)
        if autopilot_request_nothing_pending:
            # Say what is true for this room, from the state the turn already
            # loaded. Never re-arm or extend an open window: arming stays
            # consent to a prompt the user has just seen.
            if user_preferences.get("shell_profile") != "open":
                reply = _AUTOPILOT_NOT_APPLICABLE_REPLY
            elif user_preferences.get("_shell_autopilot_known") is False:
                reply = _AUTOPILOT_STATE_UNREADABLE_REPLY
            elif user_preferences.get("_shell_autopilot"):
                reply = (
                    _AUTOPILOT_ALREADY_ARMED_TAINTED_REPLY
                    if await _room_is_tainted()
                    else _AUTOPILOT_ALREADY_ARMED_REPLY
                )
            else:
                reply = _AUTOPILOT_NOT_ARMED_NO_PENDING_REPLY
            await emit_text(reply, harness=True)
            immediate_directive = True

        # Host grants for the sandboxed shell's egress proxy: exact replies only.
        # Revoking a host only reduces permission, so it runs now. Allowing one
        # acts, so it waits for a successful claim (#216b-1, R1).
        from orchestration.shell.chat_intents import host_grant_request
        host_request = host_grant_request(query)
        if host_request:
            verb, raw_host = host_request
            if verb == "allow" and await _is_voice_note(message_id):
                await emit_text(SPOKEN_CONSENT_NOTICE, harness=True)
                immediate_directive = True
            elif verb == "allow":
                deferred_directive = ("allow_host", raw_host)
            else:
                from orchestration.shell import host_grants as host_grants_mod

                try:
                    revoked = await sync_to_async(host_grants_mod.revoke)(
                        user_id, room_id, raw_host,
                    )
                    reply = (
                        "Host approval revoked."
                        if revoked else "That host was not approved for this room."
                    )
                except Exception as exc:
                    logger.warning("Host revoke request failed: %s", exc)
                    reply = (
                        "I couldn't change the host approvals just now. "
                        "Nothing was changed."
                    )
                await emit_text(reply, harness=True)
                immediate_directive = True

        handled_directive = immediate_directive or bool(host_request)
        if not handled_directive and is_reset_command(query):
            # Reset clears memory, so it is an acting directive: it waits for
            # ownership and never runs on BUSY_LIVE (#216b-1, item 8).
            deferred_directive = ("reset", None)
            handled_directive = True
        if not handled_directive and is_dismiss_suggestions_command(query):
            deferred_directive = ("dismiss", None)
            handled_directive = True
        if not handled_directive and is_receipts_command(query):
            deferred_directive = ("receipts", None)
            handled_directive = True
        if not handled_directive and is_undo_command(query):
            deferred_directive = ("undo", None)
            handled_directive = True

        async def _run_deferred_directive() -> bool:
            nonlocal deferred_directive
            action = deferred_directive
            deferred_directive = None
            if action is None:
                return False
            kind, value = action
            if kind == "reset":
                paused = await aget_paused_turn(room_id, user_id)
                if paused is not None:
                    await _cancel_other_turn(paused, "reset")
                await clear_task_state(adaptive_context)
                await clear_result_sets(adaptive_context)
                await clear_memory(adaptive_context)
                # A reset is not consent: nothing pending may survive it for a
                # later "yes".
                await dismiss_pending_confirmation(room_id, user_id)
                record_event(
                    "context_reset",
                    {
                        "user_id": user_id,
                        "room_id": room_id,
                        "turn_id": _turn_id(),
                    },
                )
                await emit_text(
                    "Okay, starting fresh. What would you like to do?",
                    harness=True,
                )
                return True
            if kind == "allow_host":
                from orchestration.shell import host_grants as host_grants_mod
                from orchestration.shell.egress import proxy_enabled

                try:
                    granted = await sync_to_async(host_grants_mod.grant)(
                        user_id, room_id, value,
                    )
                    if granted:
                        reply = (
                            f"Approved `{granted}` for this room's sandboxed shell. "
                            f"It expires on its own; reply **revoke host {granted}** "
                            "to remove it sooner."
                        )
                        if not proxy_enabled():
                            reply += (
                                " The egress proxy is off on this install, so it "
                                "has no effect yet."
                            )
                    else:
                        why = await sync_to_async(host_grants_mod.denial_reason)(
                            user_id, room_id, value,
                        )
                        reply = "I couldn't approve that host. " + (
                            why or "Nothing was changed."
                        )
                except Exception as exc:
                    logger.warning("Host grant request failed: %s", exc)
                    reply = (
                        "I couldn't change the host approvals just now. "
                        "Nothing was changed."
                    )
                await emit_text(reply, harness=True)
            elif kind == "dismiss":
                last_reason_key = f"proactive:last_reason:{room_id}:{user_id}"
                dismissed_key = f"proactive:dismissed:{room_id}:{user_id}"
                last_reason = cache.get(last_reason_key)
                if last_reason:
                    dismissed = cache.get(dismissed_key) or []
                    if last_reason not in dismissed:
                        dismissed.append(last_reason)
                        cache.set(dismissed_key, dismissed, timeout=60 * 60 * 24 * 14)
                await emit_text(
                    "Got it. I will stop showing that kind of suggestion here.",
                    harness=True,
                )
            elif kind == "receipts":
                receipts = await fetch_recent_receipts(
                    user_id=user_id,
                    room_id=room_id,
                    limit=3,
                )
                await emit_text(format_receipt_list(receipts), harness=True)
            elif kind == "undo":
                undo_result = await undo_last_action(
                    user_id=user_id,
                    room_id=room_id,
                )
                await emit_text(
                    undo_result.get("message") or "Okay.", harness=True,
                )
            return False

        pending_handled = immediate_directive
        directive_handled = immediate_directive

        # Check an expired pause BEFORE claiming a new Turn: has_expired_pause
        # requires the expired Turn to still be the newest for this room.
        late_reply = bool(
            not pending_handled and not pending_confirmation and not pending_budget
            and (
                is_approval_reply(query) or is_decline_reply(query)
                or is_budget_extend_reply(query) or is_cancel_command(query)
            )
        )
        expired_pause = await has_expired_pause(room_id, user_id) if late_reply else False

        # One logical turn keeps one id. A reply that resolves a pause continues
        # that Turn; anything else (a question, another request) keeps the pause
        # armed and starts a new record (D8).
        # An idle key skips the paused-turn read (FU-47 c). The snapshot is
        # skipped on the non-runner and known-pending paths, so read the row
        # directly here; a paused row is always fresh in this same turn.
        if claimed_turn is not None and turn_context.nothing_pending:
            paused_turn = None
        else:
            paused_turn = await aget_paused_turn(room_id, user_id)
        # #358 item 1: "yes <id>" / "no <id>" answers the waiting approval
        # pause exactly as the bare reply. Only the pause's full short id
        # counts; a budget/quota pause has no id to answer.
        id_reply = approval_reply_with_id(query)
        waiting_approval_id = ""
        if id_reply is not None and not pending_budget and (
            paused_turn is None
            or getattr(paused_turn, "pause_kind", None) == "approval"
        ):
            if loop_state is not None:
                waiting_approval_id = approval_short_id_from_state(loop_state)
            if not waiting_approval_id and paused_turn is not None:
                waiting_approval_id = await sync_to_async(
                    approval_short_id_for_turn,
                )(paused_turn)
        id_matches = bool(
            id_reply is not None
            and waiting_approval_id
            and id_reply[1] == waiting_approval_id.lower()
        )
        id_mismatch = bool(id_reply is not None and not id_matches)
        consent_query = id_reply[0] if id_matches else query
        consent_reply = bool(
            pending_confirmation
            and (is_autopilot_request(query) or is_approval_reply(consent_query))
        )
        consent_postdates_prompt = bool(
            consent_reply
            and await _consent_postdates_prompt(room_id, user_id, message_id)
        )
        autopilot_request = bool(
            consent_postdates_prompt and is_autopilot_request(query)
        )
        armable_shell = bool(autopilot_request and await _pending_armable_shell())
        approval_continues = bool(
            pending_confirmation and (
                is_cancel_request(query) or is_decline_reply(consent_query)
                or autopilot_request
                or (is_approval_reply(consent_query) and consent_postdates_prompt)
            )
        )
        budget_yes = bool(
            is_budget_extend_reply(query) or is_approval_reply(consent_query)
        )
        # A budget/quota "continue" is consent only if it postdates the pause
        # (#216b-3, item 6). A late no or cancel still cancels whichever stamp
        # it carries, because that fails safe.
        budget_consent = bool(
            pending_budget and budget_yes
            and await _consent_postdates_pause(paused_turn, message_id)
        )
        budget_continues = bool(
            pending_budget and (
                budget_consent or is_decline_reply(consent_query)
                or is_cancel_command(query)
            )
        )
        continues_paused = approval_continues or budget_continues
        spoken_consent = bool(
            not continues_paused
            and (consent_reply or (pending_budget and budget_yes))
            and await _is_voice_note(message_id)
        )
        if continues_paused and paused_turn is not None:
            if claimed_turn is not None and continue_pause is not None:
                # Keep the placeholder. The swap happens only in _resume_turn
                # (really resumes) or _adopt_paused_turn (really ends), so a
                # hold path leaves the paused Turn paused (#303 r4, item 1).
                turn_box["ref"] = ref_from_turn(claimed_turn)
                turn_box["paused_turn"] = paused_turn
            else:
                turn_box["ref"] = ref_from_turn(paused_turn)
            await alink_message(turn_box["ref"].id, message_id)
        elif claimed_turn is not None:
            # The drainer claimed this Turn before handing it over, so the
            # coordinator must not claim a second one (#216b-2, item 3).
            turn_box["ref"] = ref_from_turn(claimed_turn)
        else:
            await _start_turn()
        if turn_box["ref"] is not None:
            await _sync_sink_turn(
                turn_box["ref"], request_message_id=message_id,
            )
        if turn_box["ref"] is None and (
            deferred_directive is not None or not pending_handled
        ):
            # A refused claim really ran nothing. A live owner gets a saved
            # notice; any other refusal keeps the fail-closed line. Acting
            # directives never run without ownership (#216b-1, items 8-9).
            if turn_box.get("claim_status") == BUSY_LIVE:
                busy_notice = await sync_to_async(_persist_turn_notice)(
                    room_id, BUSY_TURN_NOTICE,
                )
                await announce_saved(busy_notice)
            else:
                await emit_text(
                    "This turn could not be recorded, so nothing was run. "
                    "Please try again.",
                    harness=True,
                )
            stream_state["done_message"] = "Turn not recorded."
            return OrchestrationResult(
                full_response="".join(stream_state["full_response"]),
                persist=False,
                turn_id="",
            )

        if deferred_directive is not None:
            reset_ran = await _run_deferred_directive()
            pending_handled = True
            directive_handled = True
            if reset_ran:
                stream_state["done_message"] = "Context reset."
                await _finish_turn("finished")
                return OrchestrationResult(
                    full_response="".join(stream_state["full_response"]),
                    persist=False,
                    turn_id=_turn_id(),
                    turn_version=(
                        turn_box["ref"].version if turn_box.get("ref") else 0
                    ),
                    turn_state=(
                        turn_box["ref"].state if turn_box.get("ref") else ""
                    ),
                    own_calls=stream_state["own_calls"],
                )

        def _paused_still_held() -> bool:
            return (
                turn_box.get("paused_turn") is not None
                or (
                    turn_box.get("ref") is not None
                    and turn_box["ref"].state == "paused"
                )
            )

        pending_left = False

        # A well-formed id that does not answer the waiting approval pause
        # changes nothing (#358 item 1): the pause keeps its card and state,
        # and no model call is made. With no pause of any kind waiting, the
        # reply is an ordinary answer: the model gets the fact and decides
        # what to say (round 2).
        if id_mismatch and not pending_handled:
            if (
                paused_turn is None
                and not pending_confirmation
                and not pending_budget
            ):
                turn_box["pending_note"] = APPROVAL_ID_NO_PAUSE_FACT
            else:
                await emit_text(
                    APPROVAL_ID_NO_LONGER_WAITING_NOTICE, harness=True,
                )
                pending_handled = True

        # A late reply to a pause that already expired is answered honestly,
        # never treated as consent. A late yes/continue resumes with is_error
        # results for the calls that never ran; a late no/cancel closes the
        # pause and runs nothing.
        if late_reply and expired_pause:
            turn_box["agent_ran"] = True
            if is_decline_reply(query) or is_cancel_command(query):
                # A late no/cancel closes the expired pause; it is never consent
                # and must not restart the old task.
                await _relay_agent_events(decline_after_expiry(
                    context=_agent_context(),
                ))
                turn_box["end_reason"] = "finished"
            elif await _is_voice_note(message_id):
                await emit_text(SPOKEN_CONSENT_NOTICE, harness=True)
                turn_box["end_reason"] = "finished"
            else:
                ctx_prompt = ""
                try:
                    ctx_prompt = await get_context_prompt() or ""
                except Exception:
                    pass
                ctx_prompt = await _with_persona_identity(room_id, user_id, ctx_prompt)
                env_block = await _environment_block()
                mem_sum = await load_memory_summary(adaptive_context) or ""
                await _relay_agent_events(resume_after_expiry(
                    context=_agent_context(),
                    preferences=user_preferences,
                    context_prompt=ctx_prompt,
                    memory_summary=mem_sum,
                    environment_block=env_block,
                ))
            pending_handled = True

        # --- Agent loop confirmation resume ---
        if not pending_handled:
            if pending_confirmation:
                async def _resume_confirmed(*, armed_by_autopilot: bool = False):
                    ctx_prompt = ""
                    try:
                        ctx_prompt = await get_context_prompt() or ""
                    except Exception:
                        pass
                    ctx_prompt = await _with_persona_identity(room_id, user_id, ctx_prompt)
                    if armed_by_autopilot:
                        # The resumed loop starts from the pause's saved state;
                        # it never sees the user's "autopilot" reply. Tell it
                        # what that reply did, as a harness fact.
                        ctx_prompt = "\n\n".join(
                            part for part in (
                                ctx_prompt, _AUTOPILOT_ARMED_RESUME_NOTE,
                            ) if part
                        )
                    env_block = await _environment_block()
                    mem_sum = await load_memory_summary(adaptive_context) or ""
                    await _handle_agent_resume(ctx_prompt, mem_sum, env_block)

                # Cancel is checked first: a refusal must never be read as consent.
                if is_cancel_request(query) or is_decline_reply(consent_query):
                    # Read the held calls before the swap moves the Turn to
                    # running and it no longer looks like a pause.
                    held_state = await load_pending_state(
                        room_id, user_id,
                        turn_id=str(paused_turn.pk) if paused_turn is not None else None,
                    )
                    held = list(
                        getattr(held_state, "pending_tools", None)
                        or ([held_state.pending_tool] if held_state and held_state.pending_tool else [])
                    )
                    iteration = int(getattr(held_state, "iteration", 0) or 0)
                    partial = bool(
                        stream_state["tools"] or stream_state["model"]
                    )
                    # Read the approval id before the swap clears the pause.
                    # A typed stop is cancelled; a "no" is declined (Q12). Only
                    # an approval pause sends one: an orphan approval row can
                    # make pending_confirmation true for a budget/quota pause.
                    approval_id = (
                        approval_short_id_from_state(held_state)
                        if paused_turn is not None
                        and getattr(paused_turn, "pause_kind", None)
                        == "approval"
                        else ""
                    )
                    decision = (
                        "cancelled" if is_cancel_request(query) else "declined"
                    )
                    if not await _adopt_paused_turn():
                        # The run never adopted the pause: keep main's wording
                        # under our own (not ended) turn.
                        await emit_text(
                            "This turn was already resumed elsewhere. "
                            "Nothing further was run.",
                            harness=True,
                        )
                    else:
                        ref = turn_box.get("ref")
                        was_paused = bool(
                            ref is not None and ref.state == "paused"
                        )
                        cancel_msg = None
                        if was_paused:
                            # This decline owns the pause -> cancelled write; its
                            # win, not a later cleanup, decides the frame.
                            won = await atransition(
                                ref.id, ref.version, "cancelled",
                                from_state="paused", end_reason="cancelled",
                            )
                            target_id = ref.id
                            if won:
                                turn_box["ref"] = TurnRef(
                                    id=ref.id, version=ref.version + 1,
                                    state="cancelled",
                                )
                                turn_box["settled"] = True
                                unregister_live_turn(ref.id)
                        else:
                            # The swap already made it running; its own CAS
                            # must decide before any cleanup runs.
                            won = await _advance_turn(
                                "cancelled", end_reason="cancelled",
                                allow_adopt=False,
                            )
                            target_id = _turn_id()
                        if won:
                            async def _cleanup_declined() -> None:
                                nonlocal cancel_msg
                                try:
                                    cancel_msg = await cancel_pending_action(
                                        room_id, user_id,
                                    )
                                except Exception:
                                    logger.warning(
                                        "Declined pause cleanup failed",
                                        exc_info=True,
                                    )
                                try:
                                    await _record_not_run(
                                        held, "declined", "you declined",
                                        iteration, turn_id=target_id,
                                    )
                                    await _refresh_turn_memory(target_id)
                                except Exception:
                                    logger.warning(
                                        "Declined call rows not recorded",
                                        exc_info=True,
                                    )
                                # Only a win speaks; a loser's terminal already
                                # came from the writer that won.
                                await emit_text(
                                    cancel_msg or "Okay, cancelled.",
                                    harness=True,
                                )

                            # A won CAS always earns its terminal, even if the
                            # cleanup above failed or was cancelled.
                            await _send_won_terminal(
                                lambda: _emit_terminal_for(
                                    target_id, "turn.cancelled",
                                    approval=_approval_resolved(
                                        approval_id, decision,
                                    ),
                                    reason="cancelled", partial=partial,
                                ),
                                cleanup=_cleanup_declined,
                            )
                        else:
                            # The pause this decline would end is already
                            # another writer's: render nothing more and settle.
                            _mark_sink_ended(ref.id)
                            turn_box["settled"] = True
                            await announce_already_answered()
                    pending_handled = True
                elif autopilot_request:
                    if armable_shell:
                        # Arming confirms only when every held call is a shell
                        # command the window covers, and only if it armed.
                        if await _arm_autopilot_from_chat():
                            if await _resume_turn(turn_box["ref"]):
                                await _resume_confirmed(armed_by_autopilot=True)
                            else:
                                await _resume_lost()
                            pending_handled = True
                        else:
                            if _paused_still_held():
                                turn_box["hold"] = True
                            pending_left = True
                            pending_handled = True
                    else:
                        # A mixed batch is never confirmed by "autopilot". Arm
                        # the window if eligible and keep the batch pending.
                        await _arm_autopilot_from_chat()
                        if _paused_still_held():
                            turn_box["hold"] = True
                        pending_left = True
                        pending_handled = True
                elif is_approval_reply(consent_query) and consent_postdates_prompt:
                    if await _resume_turn(turn_box["ref"]):
                        await _resume_confirmed()
                    else:
                        await _resume_lost()
                    pending_handled = True
                elif spoken_consent:
                    await emit_text(SPOKEN_CONSENT_NOTICE, harness=True)
                    pending_left = True
                    pending_handled = True
                else:
                    # D8: a question or another request is not consent. The
                    # action stays pending; this message runs as a new Turn that
                    # sees a harness note, and the prompt is shown again last.
                    info = await pending_approval_prompt(room_id, user_id)
                    prompt = info.get("message") or ""
                    if prompt:
                        short = info.get("short_id") or ""
                        turn_box["pending_note"] = (
                            "[Harness: an action is waiting for your approval: "
                            f"{prompt}" + (f" (approval id {short})" if short and short not in prompt else "") + "]"
                        )
                        pending_left = True
                    else:
                        # No approval row backs this paused Turn, so it cannot
                        # be confirmed. Do not tell the user an action waits.
                        held_state = await load_pending_state(room_id, user_id)
                        current_id = _turn_id()
                        paused_row = paused_turn
                        no_record_approval_id = (
                            approval_short_id_from_state(held_state)
                            if paused_row is not None
                            and getattr(paused_row, "pause_kind", None)
                            == "approval"
                            else ""
                        )
                        won = False
                        if paused_row is not None:
                            # This writer's own CAS decides; never a re-read.
                            won = await atransition(
                                str(paused_row.pk), paused_row.version,
                                "cancelled", from_state="paused",
                                end_reason="cancelled",
                            )
                        else:
                            # A legacy cache-only pause has no Turn row to win.
                            won = True
                        if won:
                            async def _cleanup_no_record() -> None:
                                try:
                                    # Nobody answered this card.
                                    await dismiss_pending_confirmation(
                                        room_id, user_id,
                                    )
                                except Exception:
                                    logger.warning(
                                        "No-record pause cleanup failed",
                                        exc_info=True,
                                    )
                                held = list(
                                    getattr(held_state, "pending_tools", None)
                                    or ([held_state.pending_tool] if held_state and held_state.pending_tool else [])
                                )
                                # Record on the current Turn, like the expiry
                                # paths: the old paused Turn has no later reply
                                # to link to, so rows there would never replay.
                                try:
                                    await _record_not_run(
                                        held, "skipped",
                                        "no approval record could be loaded",
                                        int(getattr(
                                            held_state, "iteration", 0,
                                        ) or 0),
                                        turn_id=current_id,
                                    )
                                    await _refresh_turn_memory(current_id)
                                except Exception:
                                    logger.warning(
                                        "No-record skipped rows not saved",
                                        exc_info=True,
                                    )

                            if paused_row is not None:
                                await _send_won_terminal(
                                    lambda: _emit_terminal_for(
                                        str(paused_row.pk), "turn.cancelled",
                                        approval=_approval_resolved(
                                            no_record_approval_id, "cancelled",
                                        ),
                                        reason="cancelled", partial=False,
                                    ),
                                    cleanup=_cleanup_no_record,
                                )
                            else:
                                await finish_won_ending(
                                    _cleanup_no_record, None,
                                    timeout=_after_cancel_timeout(),
                                )
                            turn_box["pending_note"] = (
                                "[Harness: the earlier approval record could not be "
                                "loaded, so nothing is waiting and nothing ran.]"
                            )
                        pending_left = False

        # --- Agent loop budget / quota resume (T-F3, T-F3b) ---
        if not pending_handled and pending_budget:
            if budget_yes and budget_consent:
                ctx_prompt = ""
                try:
                    ctx_prompt = await get_context_prompt() or ""
                except Exception:
                    pass
                ctx_prompt = await _with_persona_identity(room_id, user_id, ctx_prompt)
                env_block = await _environment_block()
                mem_sum = await load_memory_summary(adaptive_context) or ""
                if pending_pause == "quota":
                    still_blocked = await _quota_resume_still_blocked(user_id)
                    if still_blocked is not None:
                        if _paused_still_held():
                            turn_box["hold"] = True
                        await emit_text(
                            _quota_resume_blocked_note(still_blocked),
                            harness=True,
                        )
                    elif await _resume_turn(turn_box["ref"]):
                        await emit_text(
                            "The hourly token limit has freed up. Continuing from where it stopped.\n\n",
                            harness=True,
                        )
                        await _handle_agent_quota_resume(ctx_prompt, mem_sum, env_block)
                    else:
                        await _resume_lost()
                elif await _resume_turn(turn_box["ref"]):
                    await emit_text("Continuing with more budget.\n\n", harness=True)
                    await _handle_agent_budget_resume(ctx_prompt, mem_sum, env_block)
                else:
                    await _resume_lost()
                pending_handled = True
            elif is_decline_reply(consent_query) or is_cancel_command(query):
                # A whole-message no/stop ends the paused turn for good.
                if not await _adopt_paused_turn():
                    await emit_text(
                        "This turn was already resumed elsewhere. "
                        "Nothing further was run.",
                        harness=True,
                    )
                else:
                    # This decline's own CAS decides before any cleanup.
                    moved = await _advance_turn(
                        "cancelled", end_reason="cancelled",
                        allow_adopt=False,
                    )
                    if moved:
                        async def _cleanup_budget_decline() -> None:
                            try:
                                clear_loop_state(room_id, user_id)
                            except Exception:
                                logger.warning(
                                    "Declined budget pause state not cleared",
                                    exc_info=True,
                                )
                            try:
                                await _refresh_turn_memory(_turn_id())
                            except Exception:
                                logger.warning(
                                    "Declined budget turn memory not refreshed",
                                    exc_info=True,
                                )
                            # Only a win speaks; a concurrent cancel already
                            # sent this turn's terminal.
                            await emit_text(
                                "Okay, I've stopped there and dropped the "
                                "paused work.\n\n",
                                harness=True,
                            )

                        await _send_won_terminal(
                            lambda: _emit_terminal(
                                "turn.cancelled", reason="cancelled",
                                partial=bool(
                                    stream_state["tools"]
                                    or stream_state["model"]
                                ),
                            ),
                            cleanup=_cleanup_budget_decline,
                        )
                    else:
                        await announce_already_answered()
                pending_handled = True
            elif spoken_consent:
                await emit_text(SPOKEN_CONSENT_NOTICE, harness=True)
                pending_left = True
                pending_handled = True
            else:
                # D8 also applies to a budget/quota pause: the work stays paused
                # and the offer is shown again after this new turn.
                turn_box["pending_note"] = (
                    "[Harness: a turn is paused waiting for more budget. It was "
                    "not dropped. If the user wants it to continue, they can "
                    "reply continue or grant more budget.]"
                )
                pending_left = True

        if directive_handled and (pending_confirmation or pending_budget):
            pending_left = True

        if not pending_handled and not pending_confirmation and not pending_budget:
            if is_approval_reply(consent_query) or is_decline_reply(consent_query):
                turn_box["nothing_pending"] = True

        if not pending_handled:
            # --- Agentic loop path ---
            _log_telemetry("agent_loop_start", {
                "user_id": user_id,
                "room_id": room_id,
            })
            ctx_prompt = ""
            try:
                ctx_prompt = await get_context_prompt() or ""
            except Exception:
                pass
            ctx_prompt = await _with_persona_identity(room_id, user_id, ctx_prompt)
            env_block = await _environment_block()
            mem_sum = memory_summary or ""
            ref = turn_box.get("ref")
            if ref is not None:
                turn_box["stop_note"] = await _stopped_turn_note(
                    room_id, user_id, ref.id,
                )
            try:
                await _handle_agent_loop(
                    query,
                    history_messages,
                    ctx_prompt,
                    mem_sum,
                    env_block,
                )
            except Exception as agent_exc:
                logger.warning("Agent loop failed: %s", agent_exc.__class__.__name__)
                record_event(
                    "agent_loop_failed",
                    {
                        "user_id": user_id,
                        "room_id": room_id,
                        "turn_id": _turn_id(),
                        "error_class": agent_exc.__class__.__name__,
                    },
                )
                await emit_text(UNEXPECTED_ERROR_NOTICE, harness=True)
                await _finish_turn("error")

        # The harness shows a still-pending prompt last, so a bare yes answers
        # the shown action rather than the model's own question (D8).
        if pending_left and not turn_box.get("new_pause_shown"):
            info = await pending_approval_prompt(room_id, user_id)
            if info.get("message"):
                message = str(info["message"])
                short = str(info.get("short_id") or "")
                if short and short not in message:
                    message += f" (approval id {short})"
                await emit_text("\n\n" + message, harness=True)
            elif pending_budget:
                await emit_text(
                    "\n\nThis turn is still paused waiting for more budget. "
                    "Reply **continue** (or grant more budget) to pick up where it "
                    "stopped, or **no** to drop it.",
                    harness=True,
                )

        await _finish_turn(turn_box.get("end_reason") or ("error" if turn_box["agent_ran"] else "finished"))

        if stream_state["open_part"]:
            file_open_part(TEXT_CHANNEL_NARRATION, cut=True)
        answers_text = "".join(stream_state["answers"])
        harness_text = "".join(stream_state["harness"])
        narration_text = "".join(stream_state["narrations"])
        content_text = "".join(stream_state["full_response"])
        if (
            not answers_text.strip()
            and not harness_text.strip()
            and stream_state["narrations"]
            and not stream_state["cut"]
        ):
            # Nothing else would be saved, so the last narration part becomes
            # the answer. An approval pause already has its harness prompt.
            content_text = stream_state["narrations"][-1]
            answers_text = content_text

        return OrchestrationResult(
            full_response=content_text,
            tools=_cap_tool_records(stream_state["tools"]),
            model_text=answers_text,
            harness=harness_text,
            narration=narration_text,
            tool_calls_recorded=bool(stream_state.get("tool_calls_recorded")),
            tool_seq_first=stream_state.get("tool_seq_first"),
            tool_seq_last=stream_state.get("tool_seq_last"),
            turn_id=_turn_id(),
            turn_version=turn_box["ref"].version if turn_box.get("ref") else 0,
            turn_state=turn_box["ref"].state if turn_box.get("ref") else "",
            own_calls=stream_state["own_calls"],
            # A step that was cut off did not get to say that the model saw the pictures.
            read_untrusted=stream_state["read_untrusted"] or bool(stream_state["cut"] and picture_message_ids),
        )

    async def finalize_turn(
        self, result: OrchestrationResult, *, reply_saved: bool,
    ) -> Union[Ending, bool]:
        """Record how the ``committing`` turn ended, as its calls and its saved reply say.

        The consumer calls this only after it has tried to persist the reply,
        so ``completed`` can no longer be written before the reply exists.
        """
        if not result.turn_id or result.turn_state != "committing":
            return False
        try:
            return await afinalize_turn(
                result.turn_id, result.turn_version, reply_saved=reply_saved, own=result.own_calls,
            )
        finally:
            unregister_live_turn(result.turn_id)
