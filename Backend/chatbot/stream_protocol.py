"""One internal event sink for a turn's stream.

The coordinator and the turn runner emit typed :class:`TurnEvent` objects. Only
the adapter behind the sink touches the transport, so the v1 frames stay byte
for byte what they were (217a-1b). The v2 adapter (217a-2a) builds on the same
events, which is why they carry facts v1 drops: the text ``channel``, a call's
``call_id`` and ``duration_ms``, ``tool_dispatch`` and the approval ``call_id``
and ``expires_at``.

A sink renders each event once per protocol. When it is built with a
:class:`GroupStreamTransport` it puts both renders in one group message (the
v2 frames ride along under ``v2``), so a mixed room costs one broadcast per
event and each socket reads only its own protocol.
"""
from __future__ import annotations

import asyncio
import contextvars
import copy
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from asgiref.sync import async_to_sync, sync_to_async

from orchestration.contracts import build_step_event
from orchestration.security_policy import redact_sensitive_text
from orchestration.stream_seq import clear_run_seq, set_run_seq
from orchestration.whole_cuts import end_before, one_line

logger = logging.getLogger(__name__)

# Detached terminal sends are kept strongly referenced until they finish, so a
# send that outlived its handler cannot be garbage-collected mid-flight.
_DETACHED_SENDS: set = set()

# A v1 chunk failure is already counted; the same event's v2 send gets one
# suppressed failure record so a split text event is not counted twice.
_SUPPRESS_SEND_FAILURE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "kazi_suppress_send_failure", default=False,
)

SendChunk = Callable[[str, str, bool], Awaitable[None]]
SendStepEvent = Callable[[str, dict], Awaitable[None]]
SendSaved = Callable[["TurnEvent"], Awaitable[None]]

TEXT_CHANNEL_ANSWER = "answer"
TEXT_CHANNEL_NARRATION = "narration"
TEXT_CHANNEL_HARNESS = "harness"
# Streamed text whose step has not ended: only the ending says which it was.
TEXT_CHANNEL_PENDING = "pending"

# v2 sends at most one text.delta per part per this window (217a delta cadence).
# v1 keeps its own chunk timing; only v2 text is paced.
V2_TEXT_WINDOW_SECONDS = 0.08


@dataclass(frozen=True)
class TextSegment:
    """One buffered piece of text, keeping the kind and channel it arrived with."""

    kind: str
    channel: str
    text: str


def _merge_text_segments(segments: List[TextSegment]) -> List[TextSegment]:
    """Join adjacent text of one channel so a held window renders one delta.

    Harness pieces stay separate: each is its own notice, as it was before the
    cadence, and they never share a window with text.
    """
    merged: List[TextSegment] = []
    for segment in segments:
        if (
            merged
            and segment.kind != "harness"
            and merged[-1].kind == segment.kind
            and merged[-1].channel == segment.channel
        ):
            merged[-1] = TextSegment(
                segment.kind, segment.channel, merged[-1].text + segment.text,
            )
        else:
            merged.append(segment)
    return merged


@dataclass
class TurnEvent:
    """Every fact one stream event carries, whether or not v1 renders it."""

    kind: str
    text: str = ""
    channel: str = ""
    is_final: bool = False
    segments: List[TextSegment] = field(default_factory=list)
    name: str = ""
    call_id: Optional[str] = None
    duration_ms: Optional[int] = None
    status: str = ""
    not_run: bool = False
    tool_dispatch: bool = False
    phase: str = ""
    state: str = ""
    message: str = ""
    pause_kind: str = ""
    expires_at: Optional[str] = None
    data: Dict[str, Any] = field(default_factory=dict)


SUMMARY_LIMIT = 120
SUMMARY_MARGIN = 240
VALUE_BUDGET = 240
KEY_BUDGET = 64
SUMMARY_PLACEHOLDER = "\u2026"
NOT_RUN_REASON_LIMIT = 240
PROVIDER_SEARCH_NAME = "web_search"


def _one_line(text: str, limit: int, hide: Callable[[str], str] = redact_sensitive_text) -> str:
    return one_line(hide(" ".join(str(text or "").split())), limit)


def tool_kind(name: str) -> str:
    """The ledger line's kind for a call the harness dispatched."""
    from orchestration.agent_loop import _SHELL_TOOL_NAMES

    name = str(name or "")
    if name.strip().lower() in _SHELL_TOOL_NAMES:
        return "shell"
    if name == "delegate_task":
        return "delegate"
    if name == "handoff_to_workflow":
        return "handoff"
    return "tool"


def _bounded_json(value: Any) -> Optional[str]:
    """The value as JSON, or ``None`` when it does not fit the budget.

    Stops as soon as the encoded text passes the budget, so a huge nested value
    costs no more than the budget plus one chunk to encode.
    """
    import json

    encoder = json.JSONEncoder(ensure_ascii=False, default=str)
    chunks: List[str] = []
    size = 0
    try:
        for chunk in encoder.iterencode(value):
            size += len(chunk)
            if size > VALUE_BUDGET:
                return None
            chunks.append(chunk)
    except (TypeError, ValueError):
        return None
    return "".join(chunks)


def _summary_value(value: Any, hide: Callable[[str], str]) -> str:
    """One value, redacted and bounded, so no value can outgrow the budget.

    A value too large to format within ``VALUE_BUDGET`` is replaced whole by a
    placeholder: it is never cut first, so no unredacted prefix can escape, and
    the redactor and the serializer never see more than the budget.
    """
    if isinstance(value, str):
        if len(value) > VALUE_BUDGET:
            return SUMMARY_PLACEHOLDER
        text = value
    else:
        text = _bounded_json(value)
        if text is None:
            return SUMMARY_PLACEHOLDER
    text = hide(text)
    if len(text) > SUMMARY_MARGIN:
        text = text[:end_before(text, SUMMARY_MARGIN - 1)] + "\u2026"
    return text


def tool_summary(raw_input: Any, hide: Callable[[str], str] = redact_sensitive_text) -> str:
    """One redacted line of a call's input, at most ``SUMMARY_LIMIT`` characters.

    Built from the stored record's input (restricted keys dropped), never the
    raw input. The work stops once the kept text is past the cap plus a margin,
    so a very large input costs no more than the cap. Every value is redacted
    before it is cut, so no secret can straddle a cut. ``hide`` is the turn's own: every screen in the room gets this
    line, so without one it hides addresses too (#636).
    """
    from orchestration.security_policy import sanitize_parameters

    if not isinstance(raw_input, dict):
        return ""
    pieces: List[str] = []
    size = 0
    for key, value in sanitize_parameters(raw_input).items():
        # The key is model-chosen too. One past the budget is replaced whole,
        # like a value: a cut key could keep a secret's unredactable prefix.
        name = str(key)
        if len(name) > KEY_BUDGET:
            name = SUMMARY_PLACEHOLDER
        piece = f"{name}: {_summary_value(value, hide)}"
        pieces.append(piece)
        size += len(piece) + 2
        if size > SUMMARY_LIMIT + SUMMARY_MARGIN:
            break
    return _one_line(", ".join(pieces), SUMMARY_LIMIT, hide)


def _ledger_call_id(value: Any) -> str:
    # The row keeps at most 128 characters of the id; the frame says the same.
    return str(value or "")[:128]


def _started_fields(
    call_id: str, name: str, kind: str, summary: str, parent_call_id: str = "",
) -> Dict[str, Any]:
    fields = {"call_id": call_id, "name": name, "kind": kind, "summary": summary}
    if parent_call_id:
        fields["parent_call_id"] = parent_call_id
    return fields


def _result_fields(
    call_id: str, status: str, duration_ms: Any = None, *,
    receipt_id: Any = None, not_run_reason: str = "",
) -> Dict[str, Any]:
    duration = (
        duration_ms if isinstance(duration_ms, int)
        and not isinstance(duration_ms, bool) else None
    )
    fields = {"call_id": call_id, "status": status, "duration_ms": duration}
    if receipt_id is not None:
        fields["receipt_id"] = receipt_id
    if not_run_reason:
        fields["not_run_reason"] = not_run_reason
    return fields


def provider_search_pair(
    call_id: str, count: int, parent_call_id: str = "",
    name: str = PROVIDER_SEARCH_NAME,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """The started and result fields for one provider-side search."""
    # The row truncates the name to 100 characters; the frame says the same.
    name = str(name or PROVIDER_SEARCH_NAME)[:100]
    # The summary cap holds whatever the name length is; the row keeps the name.
    summary = _one_line(
        f"{int(count)} {name} request(s) on the provider", SUMMARY_LIMIT,
    )
    return (
        _started_fields(
            call_id, name, "provider", summary, parent_call_id,
        ),
        _result_fields(call_id, "ok"),
    )


def not_run_pair(
    call_id: str, name: str, status: str, reason: str, summary: str = "",
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """The pair for a call the turn recorded as not run, under its row's ids."""
    from orchestration.tool_calls import did_not_run_reason

    return (
        _started_fields(call_id, name, tool_kind(name), summary),
        _result_fields(
            call_id, status,
            not_run_reason=_one_line(
                reason or did_not_run_reason(status), NOT_RUN_REASON_LIMIT,
            ),
        ),
    )


def delegated_pairs(
    data: Dict[str, Any],
    rows: Optional[List[Any]] = None,
    hide: Callable[[str], str] = redact_sensitive_text,
) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
    """A delegate's sub-calls, after the fact, with the delegate as parent.

    ``rows`` are the rows the write created for these sub-calls, in order: the
    pair uses each row's own call id (the fallback id included), so the live
    line and a reload agree.
    """
    from orchestration.tool_calls import status_for_result

    parent = _ledger_call_id(data.get("id"))
    calls = data.get("delegated_calls") or []
    pairs = []
    row_index = 0
    for call in calls:
        if not isinstance(call, dict):
            continue
        call_id = _ledger_call_id(call.get("call_id") or call.get("id"))
        if rows is not None:
            row = rows[row_index] if row_index < len(rows) else None
            call_id = _ledger_call_id(getattr(row, "call_id", ""))
        row_index += 1
        if not call_id:
            continue
        name = str(call.get("name") or "")
        result = call.get("result") or {"status": call.get("status"), "effect": call.get("effect")}
        status = status_for_result(result, not_run=call.get("not_run") is True)
        pairs.append((
            _started_fields(
                call_id, name, tool_kind(name),
                tool_summary(call.get("input"), hide), parent,
            ),
            {**_result_fields(call_id, status), **_effect_fields(name, result, call.get("input"), hide)},
        ))
    return pairs


def _effect_fields(name: str, result: Any, given: Any, hide: Callable[[str], str]) -> Dict[str, str]:
    """What the record said about a save, and what it was about. Nothing for any other call."""
    from orchestration.effects import effect_of, target_of

    effect = effect_of(name, result)
    return {"effect": effect, "target": target_of(name, given, hide)} if effect else {}


def leaves_receipt(name: str) -> bool:
    """Whether this action is one that leaves a receipt. A command says how it ended by its exit code."""
    from orchestration.action_catalog import resolve_action_alias
    from orchestration.action_receipts import should_record_receipt

    return tool_kind(name) != "shell" and should_record_receipt(resolve_action_alias(name))


def _ending_fields(name: str, result: Any) -> Dict[str, Any]:
    """How a call that ran ended: a command's exit code, or a helper that stopped early."""
    result = result if isinstance(result, dict) else {}
    kind = tool_kind(name)
    if kind == "delegate" and result.get("status") == "partial":
        return {"stopped_early": True}
    details = result.get("data")
    code = details.get("exit_code") if kind == "shell" and isinstance(details, dict) else None
    return {"exit_code": code} if isinstance(code, int) and not isinstance(code, bool) else {}


def _call_result_fields(
    data: Dict[str, Any], *, dispatched: bool, hide: Callable[[str], str] = redact_sensitive_text,
) -> Dict[str, Any]:
    from orchestration.tool_calls import (
        HARNESS_NOT_RUN_STATUSES,
        did_not_run_reason,
        status_for_result,
    )

    result = data.get("result")
    not_run = data.get("not_run") is True
    status = status_for_result(result, not_run=not_run)
    message = result.get("message") if isinstance(result, dict) else ""
    message = message if isinstance(message, str) and message.strip() else ""
    reason = ""
    if not_run or status in HARNESS_NOT_RUN_STATUSES:
        reason = message or did_not_run_reason(status)
    elif not dispatched and (status == "outcome_unknown" or _is_persona_refusal(message)):
        # It never ran here (an unknown outcome or a refusal), so its message
        # is a reason, not output text.
        reason = message or did_not_run_reason(status)
    reason = _one_line(reason, NOT_RUN_REASON_LIMIT) if reason else ""
    fields = _result_fields(
        _ledger_call_id(data.get("id")), status, data.get("duration_ms"),
        receipt_id=data.get("receipt_id"), not_run_reason=reason,
    )
    if not reason:
        name = str(data.get("name") or "")
        fields.update(_ending_fields(name, result))
        fields.update(_effect_fields(name, result, data.get("input"), hide))
        if data.get("settled"):
            fields["settled"] = [_ledger_call_id(call_id) for call_id in data["settled"]]
        if status == "ok" and data.get("receipt_id") is None and leaves_receipt(name):
            fields["no_receipt"] = True
    return fields


def _is_persona_refusal(message: str) -> bool:
    if not message:
        return False
    from orchestration.agent_loop import PERSONA_LOOKUP_DENIED_REASON

    return message == PERSONA_LOOKUP_DENIED_REASON


def _approval_card_fields(
    data: Dict[str, Any], owner: Optional[str],
) -> Dict[str, Any]:
    """The v2 ``approval.requested`` fields for one held batch (217a-2b-5a).

    The calls are shown exactly as the chat prompt shows them: the loop's
    restricted-key placeholders, never a summary and never truncated. The
    top-level preview and each call's preview lose their secrets only: the input
    beside them shows who it goes to. The approval row hides addresses too.
    """
    from orchestration.agent_loop import _approval_prompt_calls
    from orchestration.reply_addresses import hide_secrets

    def lines(effects):
        return None if effects is None else [hide_secrets(str(effect)) for effect in effects]

    raw_calls = [
        call for call in (data.get("calls") or []) if isinstance(call, dict)
    ]
    prompt_calls = _approval_prompt_calls([
        {"name": call.get("tool_name"), "input": call.get("tool_input")}
        for call in raw_calls
    ])
    calls = [
        {
            "call_id": _ledger_call_id(call.get("call_id")),
            "name": prompt["name"],
            "input": prompt["input"],
            "effects": lines(call.get("effects")),
        }
        for call, prompt in zip(raw_calls, prompt_calls)
    ]
    return {
        "approval_id": data.get("approval_id"),
        "owner": owner,
        "prompt_text": data.get("message") or "",
        "calls": calls,
        "effects": lines(data.get("effects")),
        "tier": data.get("tier"),
        "expires_at": data.get("expires_at"),
    }


def message_created_frame(message: Dict[str, Any], turn_id: Any = None) -> Dict[str, Any]:
    """The v2 ``message.created`` frame: a saved message that no turn's terminal names."""
    return {
        "v": 2,
        "type": "message.created",
        "message": {**message, "turn_id": str(turn_id) if turn_id else None},
    }


def turn_queued_frame(
    turn_id: Any, *, position: int, depth: int,
    request_message_id: Any, user: str,
) -> Dict[str, Any]:
    """The v2 ``turn.queued`` frame. It has no ``seq``: it is not one of the turn's numbered frames."""
    return {
        "v": 2,
        "type": "turn.queued",
        "turn_id": str(turn_id),
        "position": int(position),
        "depth": int(depth),
        "request_message_id": request_message_id,
        "user": user,
    }


async def _broadcast_saved(event: TurnEvent) -> None:
    """The default ``ai_message_saved`` sender for a built sink.

    The runner supplies its own layer-backed sender so a saved message costs no
    extra worker hop; this default is for direct coordinator callers.
    """
    from chatbot.kazi_messages import broadcast_kazi_message

    data = event.data
    room = data.get("room")
    message = data.get("message")
    if room is None or message is None:
        return
    await sync_to_async(broadcast_kazi_message)(
        room,
        message,
        data.get("content", ""),
        turn_continues=bool(data.get("turn_continues", False)),
        in_turn=True,
    )


class V1Adapter:
    """Render a :class:`TurnEvent` as today's v1 frames."""

    def __init__(
        self,
        send_chunk: SendChunk,
        send_step_event: SendStepEvent,
        *,
        step_id: str = "",
        correlation_id: Optional[str] = None,
        send_saved: Optional[SendSaved] = None,
    ) -> None:
        self._send_chunk = send_chunk
        self._send_step_event = send_step_event
        self._step_id = step_id
        self._send_saved = send_saved or _broadcast_saved
        self.correlation_id = correlation_id or uuid.uuid4().hex
        # The last channel v1 actually sent, and how many newlines its text
        # ended with, so a narration flush and the answer that follows it a
        # flush later still get exactly one blank line between them.
        self._last_text_channel = ""
        self._last_text_tail_newlines = 0

    def _render_text(self, event: TurnEvent) -> Tuple[str, str, int]:
        """The v1 chunk text: one blank line after narration, nothing stacked.

        The loop emits each step's text as one block, so a narration segment
        is a whole part: whatever follows it, another narration part included,
        starts after one blank line. Newlines already on either side of the
        boundary count toward it; only the missing ones are added.

        Returns the text plus the boundary state it leaves; the caller keeps
        that state only once the chunk is sent, so a failed send never shapes
        the next separator.
        """
        if not event.segments:
            return (
                event.text or "",
                self._last_text_channel,
                self._last_text_tail_newlines,
            )
        pieces = []
        previous = self._last_text_channel
        tail = self._last_text_tail_newlines
        for segment in event.segments:
            text = segment.text
            if not text:
                continue
            if previous == TEXT_CHANNEL_NARRATION:
                lead = len(text) - len(text.lstrip("\n"))
                text = "\n" * max(0, 2 - tail - lead) + text
            stripped = text.rstrip("\n")
            tail = tail + len(text) if not stripped else len(text) - len(stripped)
            pieces.append(text)
            previous = segment.channel
        return "".join(pieces), previous, tail

    async def _progress(self, phase: str, state: str, message: str) -> Any:
        return await self._send_step_event(
            self.correlation_id,
            build_step_event(
                step_id=self._step_id,
                phase=phase,
                state=state,
                message=message,
            ),
        )

    async def emit(self, event: TurnEvent) -> Optional[bool]:
        """Render one event as v1.

        ``True`` means a frame was rendered and sent, ``False`` means it was
        rendered but the send failed, and ``None`` means v1 does not render
        this kind at all. The text boundary state advances only on ``True``, so
        a dropped chunk never shapes the next separator.
        """
        kind = event.kind
        if kind in ("text", "harness"):
            text, channel, tail = self._render_text(event)
            sent = await self._send_chunk(
                self.correlation_id, text, event.is_final,
            )
            if sent is not False:
                self._last_text_channel = channel
                self._last_text_tail_newlines = tail
            return sent is not False
        if kind == "progress":
            sent = await self._progress(
                event.phase, event.state, event.message,
            )
            return sent is not False
        if kind == "tool_start":
            tool = (event.name or "action").replace("_", " ")
            sent = await self._progress(
                "executing", "started", f"Running {tool}\u2026",
            )
            return sent is not False
        if kind == "tool_result":
            tool = (event.name or "action").replace("_", " ")
            label = f"{tool}: {event.status}"
            if event.not_run:
                sent = await self._progress(
                    "executing", "skipped", f"{label} (not run)",
                )
            else:
                sent = await self._progress(
                    "executing", "completed", label,
                )
            return sent is not False
        if kind == "saved":
            sent = await self._send_saved(event)
            return sent is not False
        if kind == "part_end":
            # v1 has no parts, but the next text needs to know what this was.
            if self._last_text_channel == TEXT_CHANNEL_PENDING:
                self._last_text_channel = event.channel
            return None
        # tool_dispatch, confirmation, done and anything newer are facts the
        # v1 stream does not render. Dropping them here is what keeps the v1
        # frames in their old order.
        return None


class V2Adapter:
    """Render the same :class:`TurnEvent` objects as the v2 contract's frames.

    One turn can change id during a run (the "yes" placeholder is superseded by
    the paused turn it answers), so the adapter keys its state by ``turn_id``
    and the coordinator tells it which turn is current.
    """

    _IDLE = object()

    def __init__(self) -> None:
        self._turns: Dict[str, Dict[str, Any]] = {}
        self._current: str = ""
        self._user: Optional[str] = None
        self._persona: Optional[Dict[str, Any]] = None
        self.hide: Callable[[str], str] = redact_sensitive_text

    def set_owner(self, user: Optional[str], persona: Optional[Dict[str, Any]]) -> None:
        """Who owns every turn this adapter renders (one run serves one owner)."""
        self._user = user
        self._persona = persona

    def _state(self, turn_id: str) -> Dict[str, Any]:
        state = self._turns.get(turn_id)
        if state is None:
            state = {
                "seq": 0,
                "started": False,
                "ended": False,
                "part": None,
                "part_count": 0,
                "expires_at": None,
                "approval": None,
                "request_message_id": None,
                "model": "",
                "open_calls": [],
                "seen_calls": set(),
            }
            self._turns[turn_id] = state
        return state

    def set_turn(
        self,
        turn_id: Any,
        *,
        next_seq: int = 0,
        started: bool = False,
        request_message_id: Any = None,
        model: str = "",
    ) -> None:
        if not turn_id:
            return
        tid = str(turn_id)
        state = self._state(tid)
        state["seq"] = max(int(state["seq"]), int(next_seq))
        state["started"] = bool(state["started"] or started)
        state["ended"] = False
        state["part"] = None
        if started and next_seq > 0:
            # A resumed run must not reuse a part id from before the pause.
            # Part ids only need to be unique, and the seq is already past
            # every pre-pause part, so start the counter there.
            state["part_count"] = max(
                int(state.get("part_count", 0)), int(next_seq),
            )
        if request_message_id is not None:
            state["request_message_id"] = request_message_id
        if model:
            state["model"] = model
        self._current = tid
        if state["seq"] > 0:
            set_run_seq(tid, state["seq"] - 1)
        else:
            # Nothing numbered yet: record no high-water mark, so "sent seq 0"
            # and "sent nothing" never look the same to a reader.
            clear_run_seq(tid)

    def last_seq(self, turn_id: Any = None) -> int:
        tid = str(turn_id or self._current or "")
        state = self._turns.get(tid)
        if state is None:
            return 0
        return max(0, int(state["seq"]) - 1)

    def mark_ended(self, turn_id: Any) -> None:
        """A lost terminal CAS: let nothing more render under this turn.

        ``set_turn`` reopens the turn for a resume.
        """
        if not turn_id:
            return
        state = self._state(str(turn_id))
        state["ended"] = True
        state["part"] = None

    def _frame_for(
        self, state: Dict[str, Any], turn_id: str, frame_type: str, **fields,
    ) -> Dict:
        frame = {
            "v": 2,
            "type": frame_type,
            "turn_id": turn_id,
            "seq": int(state["seq"]),
        }
        state["seq"] += 1
        frame.update(fields)
        set_run_seq(turn_id, state["seq"] - 1)
        return frame

    def _frame(self, state: Dict[str, Any], frame_type: str, **fields) -> Dict:
        return self._frame_for(state, self._current, frame_type, **fields)

    def _ensure_started(self, state: Dict[str, Any]) -> List[Dict]:
        if state["started"] or state["ended"]:
            return []
        state["started"] = True
        return [self._frame(
            state,
            "turn.started",
            request_message_id=state["request_message_id"],
            model=state["model"] or "",
            user=self._user,
            persona=self._persona,
        )]

    def _close_part(
        self, state: Dict[str, Any], turn_id: Optional[str] = None,
        channel: str = "",
    ) -> List[Dict]:
        part = state["part"]
        if part is None:
            return []
        state["part"] = None
        fields = {"part_id": part["id"]}
        if part["channel"] == TEXT_CHANNEL_PENDING:
            # Cut off before its step ended: never the answer.
            fields["channel"] = channel or TEXT_CHANNEL_NARRATION
        return [self._frame_for(
            state, turn_id or self._current, "part.ended", **fields,
        )]

    @staticmethod
    def _segments(event: TurnEvent) -> List[TextSegment]:
        if event.segments:
            return list(event.segments)
        if event.text:
            channel = event.channel or TEXT_CHANNEL_ANSWER
            kind = "harness" if event.kind == "harness" else "text"
            return [TextSegment(kind, channel, event.text)]
        return []

    def _text_frames(self, state: Dict[str, Any], event: TurnEvent) -> List[Dict]:
        frames: List[Dict] = []
        for segment in self._segments(event):
            channel = segment.channel or TEXT_CHANNEL_ANSWER
            if segment.kind == "harness" or channel == TEXT_CHANNEL_HARNESS:
                frames.extend(self._close_part(state))
                frames.append(self._frame(
                    state, "notice", kind="info", text=segment.text,
                ))
                continue
            part = state["part"]
            if part is None or part["channel"] != channel:
                frames.extend(self._close_part(state))
                part = {
                    "id": f"p{state['part_count']}",
                    "channel": channel,
                }
                state["part_count"] += 1
                state["part"] = part
                frames.append(self._frame(
                    state, "part.started",
                    part_id=part["id"], channel=channel,
                ))
            frames.append(self._frame(
                state, "text.delta", part_id=part["id"], text=segment.text,
            ))
        if event.is_final:
            frames.extend(self._close_part(state))
        return frames

    def _terminal(
        self, state: Dict[str, Any], data: Dict[str, Any], turn_id: str,
    ) -> List[Dict]:
        frame_type = data.get("frame") or data.get("type") or ""
        fields = dict(data.get("fields") or {})
        frames = self._close_part(state, turn_id)
        resolved = data.get("approval_resolved")
        if resolved:
            # The exit of an approval pause clears the card directly before the
            # frame it rides, in the same group message and contiguous.
            frames.append(self._frame_for(
                state, turn_id, "approval.resolved", **resolved,
            ))
        state["ended"] = True
        # A terminal closes any call still open; it never gets a made-up result.
        state["open_calls"] = []
        if frame_type:
            state["started"] = True
            frames.append(self._frame_for(state, turn_id, frame_type, **fields))
        clear_run_seq(turn_id)
        return frames

    def render(self, event: TurnEvent) -> List[Dict]:
        data = event.data or {}
        turn_id = str(data.get("turn_id") or self._current or "")
        if not turn_id:
            return []
        state = self._state(turn_id)
        kind = event.kind
        if state["ended"]:
            # Nothing renders under a turn's id after its terminal, not even
            # turn.resumed, until set_turn reopens it for a resume.
            return []
        if kind == "terminal":
            # A terminal for another turn must not re-point the adapter: later
            # events (which carry no turn_id) still belong to the running turn.
            return self._terminal(state, data, turn_id)
        self._current = turn_id
        if kind == "tool_result" and not state["ended"]:
            call_id = _ledger_call_id(data.get("id"))
            if (
                call_id in state["seen_calls"]
                and call_id not in state["open_calls"]
            ):
                # Already answered: a repeated delivery sends nothing at all,
                # not a part change and not the child pairs of the first one.
                return []
        if kind == "started":
            state["started"] = False
            if data.get("request_message_id") is not None:
                state["request_message_id"] = data.get("request_message_id")
            if data.get("model"):
                state["model"] = data.get("model")
            return self._ensure_started(state)
        if kind == "resumed":
            state["started"] = True
            if data.get("request_message_id") is not None:
                state["request_message_id"] = data.get("request_message_id")
            frames: List[Dict] = []
            resolved = data.get("approval_resolved")
            if resolved:
                frames.append(self._frame(
                    state, "approval.resolved", **resolved,
                ))
            frames.append(self._frame(
                state, "turn.resumed",
                request_message_id=state["request_message_id"],
            ))
            return frames
        if kind in ("text", "harness"):
            frames = self._ensure_started(state)
            frames.extend(self._text_frames(state, event))
            return frames
        if kind == "part_end":
            return self._close_part(state, channel=event.channel)
        if kind == "paused":
            frames = self._ensure_started(state)
            frames.extend(self._close_part(state))
            expires_at = event.expires_at or state.get("expires_at")
            pause_kind = event.pause_kind or "approval"
            approval = (
                state.get("approval") if pause_kind == "approval" else None
            )
            paused_fields: Dict[str, Any] = {
                "pause_kind": pause_kind,
                "expires_at": expires_at,
            }
            if approval is not None:
                # The card rides the same batch as turn.paused, so a pause that
                # never took effect never shows one.
                frames.append(self._frame(
                    state, "approval.requested", **approval,
                ))
                state["approval"] = None
                paused_fields["approval_id"] = approval.get("approval_id")
            frames.append(self._frame(state, "turn.paused", **paused_fields))
            clear_run_seq(turn_id)
            return frames
        if kind == "confirmation":
            if event.expires_at:
                state["expires_at"] = event.expires_at
            state["approval"] = _approval_card_fields(data, self._user)
            return []
        if kind == "progress" and event.phase in ("planning", "thinking"):
            # The turn is running and about to call the model: say so now,
            # not with its first text.
            return self._ensure_started(state)
        if kind == "tool_start":
            # A tool call between two text pieces starts a new part (contract).
            return self._close_part(state)
        if kind in ("tool_dispatch", "tool_result", "tool_ledger"):
            # A tool line between two pieces of text ends the part (contract);
            # an ending's line too, so it never sits inside the text it follows.
            frames = self._ensure_started(state)
            frames.extend(self._close_part(state))
            frames.extend(self._tool_frames(state, event))
            return frames
        # done and saved have no v2-core frame.
        return []

    def _pair(self, state: Dict[str, Any], started: Dict, result: Dict) -> List[Dict]:
        return [
            self._frame(state, "tool.started", **started),
            self._frame(state, "tool.result", **result),
        ]

    def _tool_frames(self, state: Dict[str, Any], event: TurnEvent) -> List[Dict]:
        frames: List[Dict] = []
        data = event.data or {}
        open_calls = state["open_calls"]
        seen_calls = state["seen_calls"]
        # A delegate's sub-calls and provider searches, already finished: they
        # ride the event's data so the event shape stays what it was.
        for started, result in data.get("ledger_pairs") or []:
            frames.extend(self._pair(state, started, result))
        if event.kind == "tool_dispatch":
            call_id = _ledger_call_id(data.get("call_id"))
            name = str(data.get("name") or "")
            open_calls.append(call_id)
            seen_calls.add(call_id)
            frames.append(self._frame(
                state, "tool.started", **_started_fields(
                    call_id, name, tool_kind(name),
                    tool_summary(data.get("input"), self.hide),
                ),
            ))
        elif event.kind == "tool_result":
            call_id = _ledger_call_id(data.get("id"))
            dispatched = call_id in open_calls
            result = _call_result_fields(data, dispatched=dispatched, hide=self.hide)
            if dispatched:
                open_calls.remove(call_id)
                frames.append(self._frame(state, "tool.result", **result))
            else:
                # Refused, skipped or expired before dispatch: it still gets
                # its line, as a started and result pair.
                name = str(data.get("name") or "")
                seen_calls.add(call_id)
                frames.extend(self._pair(state, _started_fields(
                    call_id, name, tool_kind(name),
                    tool_summary(data.get("input"), self.hide),
                ), result))
        return frames


# A stalled channel layer must not hold a turn: a send that takes longer is
# dropped, and the sink records it like any other failed send.
TRANSPORT_SEND_SECONDS = 5.0


def _record_send_failed(
    kind: str, exc: BaseException, *, turn_id: str = "",
    room_id: Any = None, user_id: Any = None, is_final: bool = False,
) -> None:
    logger.warning("Stream send failed: %s", exc.__class__.__name__)
    if _SUPPRESS_SEND_FAILURE.get():
        return
    try:
        from orchestration.telemetry import record_event

        record_event("stream_send_failed", {
            "kind": kind,
            "turn_id": turn_id,
            "room_id": room_id,
            "user_id": user_id,
            "error_class": exc.__class__.__name__,
            "is_final": bool(is_final),
        })
    except Exception:  # pragma: no cover - telemetry is best effort
        pass


async def send_group(
    layer: Any, group: str, message: Dict[str, Any], *,
    kind: str = "", room_id: Any = None, user_id: Any = None,
    turn_id: str = "", is_final: bool = False,
) -> bool:
    """The one bounded, fail-soft group send on the turn path.

    A send that outlasts :data:`TRANSPORT_SEND_SECONDS` is dropped and counted;
    it never raises into a turn. A real cancel of this task propagates so a
    shutdown can stop the stream. A ``CancelledError`` the layer raises while
    nothing cancelled this task is a failed send, counted like any other.
    """
    if layer is None:
        return False
    try:
        await asyncio.wait_for(
            layer.group_send(group, message),
            timeout=TRANSPORT_SEND_SECONDS,
        )
        return True
    except asyncio.CancelledError as exc:
        current = asyncio.current_task()
        if current is not None and current.cancelling():
            raise
        _record_send_failed(
            kind or str(message.get("type") or ""), exc,
            turn_id=turn_id or str(message.get("turn_id") or ""),
            room_id=room_id, user_id=user_id, is_final=is_final,
        )
        return False
    except Exception as exc:  # noqa: BLE001 - a lost frame must not end a turn
        _record_send_failed(
            kind or str(message.get("type") or ""), exc,
            turn_id=turn_id or str(message.get("turn_id") or ""),
            room_id=room_id, user_id=user_id, is_final=is_final,
        )
        return False


def send_group_sync(
    layer: Any, group: str, message: Dict[str, Any], *,
    kind: str = "", room_id: Any = None, user_id: Any = None,
    turn_id: str = "", is_final: bool = False,
) -> bool:
    """The sync form of :func:`send_group`, for Celery and thread callers."""
    if layer is None:
        return False
    try:
        return bool(async_to_sync(send_group)(
            layer, group, message,
            kind=kind, room_id=room_id, user_id=user_id,
            turn_id=turn_id, is_final=is_final,
        ))
    except Exception as exc:  # noqa: BLE001 - delivery is best effort
        _record_send_failed(
            kind or str(message.get("type") or ""), exc,
            turn_id=turn_id or str(message.get("turn_id") or ""),
            room_id=room_id, user_id=user_id, is_final=is_final,
        )
        return False


def won_terminal_timeout() -> float:
    """The one bound an out-of-run won terminal gets after a shutdown cancel."""
    from orchestration.turn_leases import shutdown_grace_seconds

    try:
        grace = float(shutdown_grace_seconds())
    except Exception:  # pragma: no cover - fail to a small safe bound
        grace = 5.0
    return min(5.0, max(0.01, grace))


async def send_through_cancel(send: Awaitable[Any], timeout: float) -> Any:
    """Await one won terminal send for at most ``timeout``, then detach it.

    A send that finishes in time is delivered. If the caller is cancelled, the
    send gets only what is left of the same budget; a send still pending after
    it is left with the result callback, and the cancel goes on. A send that
    merely outlasts the budget (no caller cancel) is also detached and logged.
    """
    task = asyncio.ensure_future(send)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.01, timeout)
    cancelled = False
    try:
        _, pending = await asyncio.wait(
            {task}, timeout=max(0.0, deadline - loop.time()),
        )
    except asyncio.CancelledError:
        cancelled = True
        _, pending = set(), {task}
        try:
            _, pending = await asyncio.wait(
                {task}, timeout=max(0.0, deadline - loop.time()),
            )
        except asyncio.CancelledError:
            # A second cancel: the attempt is detached, retained, and reaped
            # when it finishes; the task itself is not cancelled.
            _, pending = set(), {task}
    if pending and not cancelled:
        # The transport's own bound starts microseconds after ours. Give it a
        # moment to finish (and record its one failure) before detaching.
        try:
            _, pending = await asyncio.wait({task}, timeout=0.05)
        except asyncio.CancelledError:
            cancelled = True
            _, pending = set(), {task}
    if pending:
        _retain_detached(task)
        if cancelled:
            logger.warning("Terminal send cut off at shutdown")
        else:
            logger.warning("Terminal send exceeded its bound")
    else:
        _retrieve_send_result(task)
    if cancelled:
        raise asyncio.CancelledError
    if pending:
        return None
    return task.result()


def _retain_detached(task: "asyncio.Future") -> None:
    _DETACHED_SENDS.add(task)

    def _done(done: "asyncio.Future") -> None:
        _DETACHED_SENDS.discard(done)
        _retrieve_send_result(done)

    task.add_done_callback(_done)


def _retrieve_send_result(task: "asyncio.Future") -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.warning("Terminal send failed")


async def finish_won_ending(
    cleanup: Optional[Callable[[], Awaitable[Any]]],
    send: Optional[Callable[[], Awaitable[Any]]],
    *,
    timeout: float,
) -> Any:
    """Run a won ending's cleanup, then its one bounded terminal send.

    ``cleanup`` runs outside the bound, in the caller's task. A cleanup error
    is logged and the terminal still goes out; a cleanup cancel still attempts
    the terminal (bounded by ``timeout``) and then re-raises. ``send`` may be
    ``None`` when the caller lost its CAS and owes no frame. Both arguments are
    zero-arg callables so a coroutine is only created on the path that awaits
    it.
    """
    cancelled = False
    if cleanup is not None:
        try:
            await cleanup()
        except asyncio.CancelledError:
            cancelled = True
        except Exception:  # noqa: BLE001 - the terminal still has to go out
            logger.warning(
                "Ending cleanup failed; still sending its terminal",
                exc_info=True,
            )
    result = None
    if send is not None:
        result = await send_through_cancel(send(), timeout)
    if cancelled:
        raise asyncio.CancelledError
    return result


class GroupStreamTransport:
    """The one place the turn path group-sends, carrying both renders.

    The v1 frame keeps its old group ``type`` (and thus its old consumer
    handler); the v2 frames ride under ``v2``. ``v2_pass`` marks a v1-only
    frame that a v2 socket should receive in its v1 shape (the contract's
    pass-through rule). Every send is bounded by ``TRANSPORT_SEND_SECONDS``.
    """

    def __init__(self, layer, room_group: str) -> None:
        self._layer = layer
        self._room_group = room_group
        self.v2: List[Dict] = []
        self.v2_pass = False
        # The sink sets these per emit, so a failed send is counted under the
        # event's own kind and is_final, not the group message's type, and it
        # keeps the room, user and turn ids the sink knows.
        self.event_kind = ""
        self.event_is_final = False
        self.room_id: Any = None
        self.user_id: Any = None
        self.event_turn_id = ""
        # The sink attaches these when the run has its room: every v2 frame
        # that leaves here is also buffered for ``turn.resume`` (217a-3-1).
        self.buffer: Any = None
        self.buffer_room: Any = None

    async def _remember(self, frames: List[Dict], turn_id: str) -> None:
        """Copy the frames into the turn buffer; a lost buffer never raises."""
        if self.buffer is None or not frames:
            return
        try:
            await self.buffer.append(
                frames, turn_id=turn_id, room=self.buffer_room,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the live frame still goes out
            logger.warning(
                "Turn buffer append failed: %s", exc.__class__.__name__,
            )

    async def _send(self, message_type: str, payload: Dict[str, Any]) -> bool:
        rides = self.v2
        passes = self.v2_pass
        if rides:
            await self._remember(rides, self.event_turn_id)
        if self._layer is None:
            return True
        payload["v2"] = rides
        payload["v2_pass"] = passes
        return await self._group_send(
            {"type": message_type, **payload},
            kind=self.event_kind or message_type,
            is_final=self.event_is_final,
        )

    async def send_chunk(self, correlation_id, chunk_text, is_final) -> bool:
        return await self._send("ai_stream_chunk", {
            "chunk": chunk_text,
            "is_final": is_final,
            "correlation_id": correlation_id,
        })

    async def send_step(self, correlation_id, event_payload) -> bool:
        return await self._send("ai_step_event", {
            "event": event_payload,
            "correlation_id": correlation_id,
        })

    async def send_saved(self, event: TurnEvent) -> bool:
        from chatbot.kazi_messages import _default_frame

        data = event.data
        if "message" not in data:
            return True
        return await self._send("ai_message_saved", {
            "message": _default_frame(
                data["message"],
                data.get("content", ""),
                bool(data.get("turn_continues", False)),
            ),
        })

    async def send_v2(
        self, frames: List[Dict], *, kind: Optional[str] = None,
        is_final: Optional[bool] = None,
        turn_id: Optional[str] = None,
    ) -> bool:
        if self._layer is None or not frames:
            return True
        resolved_turn_id = (
            turn_id
            or self.event_turn_id
            or str((frames[0] or {}).get("turn_id") or "")
        )
        await self._remember(frames, resolved_turn_id)
        return await self._group_send(
            {"type": "stream_v2", "frames": frames},
            kind=kind or self.event_kind or "stream_v2",
            is_final=(
                self.event_is_final if is_final is None else is_final
            ),
            turn_id=resolved_turn_id,
        )

    async def _group_send(
        self, message: Dict[str, Any], *, kind: Optional[str] = None,
        is_final: Optional[bool] = None, turn_id: Optional[str] = None,
    ) -> bool:
        return await send_group(
            self._layer, self._room_group, message,
            kind=kind or self.event_kind or str(message.get("type") or ""),
            room_id=self.room_id, user_id=self.user_id,
            turn_id=turn_id or self.event_turn_id,
            is_final=(
                self.event_is_final if is_final is None else is_final
            ),
        )


class TurnEventSink:
    """The one emit entry point the coordinator and runner use.

    Fail-soft by design: a frame the transport cannot send is counted and
    dropped, never raised into the turn. ``CancelledError`` still propagates so
    a shutdown can stop the stream.
    """

    def __init__(
        self,
        adapter: Optional[V1Adapter],
        *,
        v2: Optional[V2Adapter] = None,
        transport: Optional[GroupStreamTransport] = None,
        room_id: Any = None,
        user_id: Any = None,
    ) -> None:
        self._adapter = adapter
        self._v2 = v2
        self._transport = transport
        self._room_id = room_id
        self._user_id = user_id
        # The approved resume's short id, set just before continue_pause so a
        # shutdown cancel after the swap commits can resolve the card. It is
        # owed only until turn.resumed carries the resolved: emit() clears it
        # once that frame is rendered, so a later shutdown never resolves the
        # same card twice.
        self.resume_approval_id = ""
        # v2 text held inside the current window, the last release time, the
        # timer that releases it and v1 failures already counted (one per turn).
        self._held_text: Dict[str, TurnEvent] = {}
        self._last_text_at: Dict[str, float] = {}
        self._release_timers: Dict[str, asyncio.Task] = {}
        self._v1_failure_owed: Dict[str, int] = {}
        # One lock per sink: every v2 render-and-send is serialized so frames
        # reach the transport in seq order whoever renders them.
        self._v2_lock = asyncio.Lock()

    def hide_in_lines(self, hide: Callable[[str], str]) -> None:
        """What to hide in the lines about the calls. Until it is said, addresses are hidden too."""
        if self._v2 is not None:
            self._v2.hide = hide

    def set_resume_approval(self, approval_id: Any) -> None:
        self.resume_approval_id = str(approval_id or "")

    @property
    def correlation_id(self) -> str:
        return self._adapter.correlation_id if self._adapter else ""

    async def set_turn(self, turn_id: Any, **kwargs: Any) -> None:
        old = self.active_turn_id()
        switching = bool(old) and str(turn_id or "") != old
        try:
            if switching:
                # The old turn's held text must go out under its own id before
                # the adapter is pointed at the new turn.
                await self._flush_text(old)
        finally:
            # Even a cancelled flush switches: the new turn's ending must carry
            # its stored number, never a fresh turn's 0.
            if switching:
                self._last_text_at.pop(old, None)
                self._v1_failure_owed.pop(old, None)
            if self._v2 is not None:
                self._v2.set_turn(turn_id, **kwargs)

    def set_owner(self, user: Optional[str], persona: Optional[Dict[str, Any]]) -> None:
        if self._v2 is not None:
            self._v2.set_owner(user, persona)

    def last_seq(self, turn_id: Any = None) -> int:
        return self._v2.last_seq(turn_id) if self._v2 is not None else 0

    def active_turn_id(self) -> str:
        return self._v2._current if self._v2 is not None else ""

    def mark_turn_ended(self, turn_id: Any) -> None:
        """Mark a turn whose terminal this run lost; it renders nothing more."""
        if turn_id:
            tid = str(turn_id)
            self._cancel_release(tid)
            self._held_text.pop(tid, None)
            self._last_text_at.pop(tid, None)
            self._v1_failure_owed.pop(tid, None)
        if self._v2 is not None:
            self._v2.mark_ended(turn_id)
        try:
            from orchestration.stream_seq import clear_run_seq

            clear_run_seq(turn_id)
        except Exception:  # pragma: no cover - best effort
            pass

    def render_paused(
        self, event: TurnEvent,
    ) -> Tuple[List[Dict], Optional[int], Callable[[], None]]:
        """Render ``turn.paused`` without sending, report its number and a rollback.

        The coordinator flushes held text first (:meth:`flush_held_text`), so
        this synchronous render is the only writer between that flush and
        :meth:`send_v2_frames`; the send itself takes the sink lock. The
        coordinator writes the number before the frame reaches any socket (one
        write per pause); if the write fails, the rollback restores the adapter
        so the fail-closed frames stay contiguous.
        """
        if self._v2 is None:
            return [], None, (lambda: None)
        turn_id = str((event.data or {}).get("turn_id") or self._v2._current or "")
        had_state = turn_id in self._v2._turns
        saved_state = copy.deepcopy(self._v2._turns.get(turn_id))
        frames = self._v2.render(event)
        paused_seq = None
        for frame in frames:
            if frame.get("type") == "turn.paused":
                paused_seq = frame.get("seq")

        def rollback() -> None:
            if had_state:
                self._v2._turns[turn_id] = saved_state
            else:
                self._v2._turns.pop(turn_id, None)
            clear_run_seq(turn_id)

        return frames, paused_seq, rollback

    async def send_v2_frames(self, frames: List[Dict]) -> bool:
        if not frames or self._transport is None:
            return True
        turn_id = str((frames[0] or {}).get("turn_id") or "")
        self._transport.room_id = self._room_id
        self._transport.user_id = self._user_id
        self._transport.event_turn_id = turn_id
        try:
            async with self._v2_lock:
                return bool(await self._transport.send_v2(
                    frames, kind="paused", is_final=False, turn_id=turn_id,
                ))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a lost frame must not end a turn
            logger.warning(
                "Stream frame send failed: %s", exc.__class__.__name__,
            )
            return False

    def _event_turn_id(self, event: TurnEvent) -> str:
        return str((event.data or {}).get("turn_id") or self.active_turn_id() or "")

    def _cancel_release(self, turn_id: str) -> None:
        timer = self._release_timers.pop(turn_id, None)
        if timer is None or timer.done() or timer is asyncio.current_task():
            # The timer is the caller: let its own send finish.
            return
        timer.cancel()

    def _configure(
        self, event: TurnEvent, turn_id: str, *,
        ride: Optional[List[Dict]] = None, passes: bool = False,
    ) -> None:
        """One place for the transport fields every v2 send sets."""
        if self._transport is None:
            return
        self._transport.event_kind = event.kind
        self._transport.event_is_final = bool(event.is_final)
        self._transport.room_id = self._room_id
        self._transport.user_id = self._user_id
        self._transport.event_turn_id = turn_id
        if ride is not None:
            self._transport.v2 = ride
            self._transport.v2_pass = passes

    def _combined_event(
        self, turn_id: str, held: Optional[TurnEvent], event: TurnEvent,
    ) -> TurnEvent:
        """One text event carrying held text plus this event, one delta a part."""
        segments: List[TextSegment] = []
        if held is not None:
            segments.extend(V2Adapter._segments(held))
        segments.extend(V2Adapter._segments(event))
        segments = _merge_text_segments(segments)
        channel = segments[0].channel if segments else (event.channel or TEXT_CHANNEL_ANSWER)
        kind = "harness" if segments and all(seg.kind == "harness" for seg in segments) else "text"
        data = dict(event.data or {})
        data["turn_id"] = turn_id
        return TurnEvent(
            kind=kind,
            text="".join(segment.text for segment in segments),
            channel=channel,
            is_final=event.is_final,
            segments=segments,
            data=data,
        )

    def _take_v1_failure_credit(self, turn_id: str) -> bool:
        owed = self._v1_failure_owed.get(turn_id, 0)
        if owed <= 0:
            return False
        if owed == 1:
            self._v1_failure_owed.pop(turn_id, None)
        else:
            self._v1_failure_owed[turn_id] = owed - 1
        return True

    async def _send_v2_event(self, event: TurnEvent) -> bool:
        """Render and send one v2 event; the caller holds ``_v2_lock``."""
        if self._v2 is None:
            return False
        turn_id = self._event_turn_id(event)
        suppress = self._take_v1_failure_credit(turn_id)
        frames = self._v2.render(event)
        if not frames or self._transport is None:
            return True
        self._configure(event, turn_id)
        token = _SUPPRESS_SEND_FAILURE.set(True) if suppress else None
        try:
            sent = bool(await self._transport.send_v2(frames))
        finally:
            if token is not None:
                _SUPPRESS_SEND_FAILURE.reset(token)
        if sent:
            # A delivered v2 event cannot owe a suppression to a later one.
            self._v1_failure_owed.pop(turn_id, None)
        return sent

    async def flush_held_text(self, event: Optional[TurnEvent] = None) -> bool:
        """Send text the window is holding, before a pause frame goes out."""
        turn_id = (
            self._event_turn_id(event) if event is not None
            else self.active_turn_id()
        )
        async with self._v2_lock:
            return await self._flush_text_locked(turn_id)

    async def _flush_text_locked(self, turn_id: str) -> bool:
        """Send held text now; the caller holds ``_v2_lock``."""
        self._cancel_release(turn_id)
        event = self._held_text.pop(turn_id, None)
        if event is None:
            return True
        self._last_text_at[turn_id] = time.monotonic()
        return await self._send_v2_event(event)

    async def _flush_text(self, turn_id: str) -> bool:
        async with self._v2_lock:
            return await self._flush_text_locked(turn_id)

    async def _release_combined_locked(
        self, turn_id: str, event: TurnEvent,
    ) -> bool:
        self._cancel_release(turn_id)
        held = self._held_text.pop(turn_id, None)
        if held is not None:
            event = self._combined_event(turn_id, held, event)
        self._last_text_at[turn_id] = time.monotonic()
        return await self._send_v2_event(event)

    def _schedule_release(self, turn_id: str) -> None:
        """Release held text when its window ends, even if no token follows."""
        if turn_id in self._release_timers:
            return
        remaining = V2_TEXT_WINDOW_SECONDS - (time.monotonic() - self._last_text_at.get(turn_id, 0.0))
        self._release_timers[turn_id] = asyncio.get_running_loop().create_task(
            self._release_after(turn_id, max(0.0, remaining)),
        )

    async def _release_after(self, turn_id: str, remaining: float) -> None:
        try:
            while self._release_timers.get(turn_id) is asyncio.current_task():
                await asyncio.sleep(max(0.0, remaining))
                remaining = V2_TEXT_WINDOW_SECONDS - (time.monotonic() - self._last_text_at.get(turn_id, 0.0))
                if remaining <= 0:
                    async with self._v2_lock:
                        if self._release_timers.get(turn_id) is asyncio.current_task():
                            await self._flush_text_locked(turn_id)
                    return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a timer must never die silently
            logger.warning(
                "Held text release failed for turn %s: %s",
                turn_id, exc.__class__.__name__,
            )
        finally:
            if self._release_timers.get(turn_id) is asyncio.current_task():
                self._release_timers.pop(turn_id, None)

    async def _pace_text_locked(self, event: TurnEvent, turn_id: str) -> bool:
        """Hold v2 text until its part's window ends; the first text goes now."""
        if not turn_id:
            return True
        segments = V2Adapter._segments(event)
        state = self._v2._state(turn_id)
        part = state.get("part")
        first_of_part = part is None
        switched = part is not None and any(
            segment.channel != part["channel"] for segment in segments
        )
        due = (
            time.monotonic() - self._last_text_at.get(turn_id, 0.0)
        ) >= V2_TEXT_WINDOW_SECONDS
        if event.is_final or first_of_part or switched or due:
            return await self._release_combined_locked(turn_id, event)
        held = self._held_text.get(turn_id)
        combined = self._combined_event(turn_id, held, event)
        self._held_text[turn_id] = combined
        self._schedule_release(turn_id)
        return True

    async def _pace_text(self, event: TurnEvent, turn_id: str) -> bool:
        async with self._v2_lock:
            return await self._pace_text_locked(event, turn_id)

    async def _emit_v1_now(self, event: TurnEvent) -> Optional[bool]:
        """Render this event through v1 alone, leaving its v2 text paced."""
        if self._adapter is None:
            return None
        self._configure(
            event, self._event_turn_id(event), ride=[], passes=False,
        )
        return await self._adapter.emit(event)

    async def _emit_paced_text(self, event: TurnEvent, turn_id: str) -> bool:
        """Send v1's old chunk now and pace v2's text behind the window."""
        rendered = await self._emit_v1_now(event)
        if rendered is False:
            # v1's failure is v1's alone: still deliver v2, and suppress the
            # v2 failure record so the split event is counted once.
            self._v1_failure_owed[turn_id] = (
                self._v1_failure_owed.get(turn_id, 0) + 1
            )
        sent = await self._pace_text(event, turn_id)
        return bool(rendered) if rendered is not None else sent

    @staticmethod
    def _has_harness(event: TurnEvent) -> bool:
        return any(
            segment.kind == "harness"
            or segment.channel == TEXT_CHANNEL_HARNESS
            for segment in V2Adapter._segments(event)
        )

    def _is_paced_text(self, event: TurnEvent) -> bool:
        """Only v2 text parts are paced; a notice or an empty final is not.

        A harness segment in the same event closes the part and is a frame in
        its own right: its text must go before that notice, never after it, so
        that event is sent whole rather than held.
        """
        if self._v2 is None or event.kind not in ("text", "harness"):
            return False
        segments = V2Adapter._segments(event)
        return bool(segments) and all(
            segment.kind != "harness"
            and segment.channel != TEXT_CHANNEL_HARNESS
            for segment in segments
        )

    async def emit(self, event: TurnEvent) -> bool:
        v2_frames: List[Dict] = []
        try:
            turn_id = self._event_turn_id(event)
            if (
                self._v2 is not None
                and event.kind in ("text", "harness")
                and self._has_harness(event)
            ):
                # A notice closes the part and must not wait for the window.
                # Send v1 first, then v2 under the lock, so a failed v1 chunk
                # never drops the notice or the text that precedes it.
                rendered = await self._emit_v1_now(event)
                if rendered is False:
                    self._v1_failure_owed[turn_id] = (
                        self._v1_failure_owed.get(turn_id, 0) + 1
                    )
                async with self._v2_lock:
                    return await self._release_combined_locked(
                        turn_id, event,
                    )
            if self._is_paced_text(event):
                # v1 keeps its old chunk boundary now; only v2 waits for the
                # window. A v1 socket reads the same frames it always did.
                return await self._emit_paced_text(event, turn_id)
            async with self._v2_lock:
                # Held text goes before every other frame, terminal or not;
                # the lock keeps an in-flight timer send ahead of this one.
                await self._flush_text_locked(turn_id)
                if self._v2 is not None:
                    v2_frames = self._v2.render(event)
                if event.kind == "resumed" and (event.data or {}).get(
                    "approval_resolved",
                ):
                    # The resolved has its number now: sent, never re-sent.
                    self.resume_approval_id = ""
                self._configure(
                    event, turn_id, ride=v2_frames,
                    passes=not v2_frames,
                )
                rendered = None
                if self._adapter is not None:
                    rendered = await self._adapter.emit(event)
                if rendered is not None:
                    # v1 rendered this event; any v2 frames rode in that same
                    # group message. A failed send already counted itself once.
                    sent = bool(rendered)
                elif self._transport is not None and v2_frames:
                    sent = bool(await self._transport.send_v2(v2_frames))
                else:
                    sent = True
                if event.kind == "terminal":
                    self._last_text_at.pop(turn_id, None)
                    self._v1_failure_owed.pop(turn_id, None)
                return sent
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a lost frame must not end a turn
            logger.warning(
                "Stream frame send failed: %s", exc.__class__.__name__,
            )
            try:
                from orchestration.telemetry import record_event

                record_event("stream_send_failed", {
                    "kind": event.kind,
                    "turn_id": str((event.data or {}).get("turn_id") or ""),
                    "room_id": self._room_id,
                    "user_id": self._user_id,
                    "error_class": exc.__class__.__name__,
                    "is_final": bool(event.is_final),
                })
            except Exception:  # pragma: no cover - telemetry is best effort
                pass
            return False

    async def emit_v1_only(self, event: TurnEvent) -> bool:
        """Render one event through the v1 adapter and nothing else.

        Used for a text tail that must keep its old final-chunk shape while v2
        already received the same text before its terminal.
        """
        if self._adapter is None:
            return False
        # This v1-only emission carries no v2 render; never let a stale list
        # from the previous emit ride its group message.
        self._configure(
            event, self._event_turn_id(event), ride=[], passes=False,
        )
        try:
            return bool(await self._adapter.emit(event))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a lost frame must not end a turn
            logger.warning(
                "v1-only frame send failed: %s", exc.__class__.__name__,
            )
            return False

    async def emit_v2_only(self, event: TurnEvent) -> bool:
        """Render one event through the v2 adapter and nothing else.

        Used to force text out before a terminal, so it never waits for the
        window: held text goes first, then this event, in that order.
        """
        if self._v2 is None:
            return False
        try:
            turn_id = self._event_turn_id(event)
            async with self._v2_lock:
                if event.kind in ("text", "harness"):
                    return await self._release_combined_locked(turn_id, event)
                await self._flush_text_locked(turn_id)
                frames = self._v2.render(event)
                self._configure(event, turn_id)
                sent = True
                if frames and self._transport is not None:
                    sent = bool(await self._transport.send_v2(frames))
                if event.kind == "terminal":
                    self._last_text_at.pop(turn_id, None)
                    self._v1_failure_owed.pop(turn_id, None)
                return sent
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a lost frame must not end a turn
            logger.warning(
                "v2-only frame send failed: %s", exc.__class__.__name__,
            )
            return False


def build_stream_sink(
    send_chunk: SendChunk,
    send_step_event: SendStepEvent,
    *,
    step_id: str = "",
    correlation_id: Optional[str] = None,
    send_saved: Optional[SendSaved] = None,
    v2_transport: Optional[GroupStreamTransport] = None,
    room_id: Any = None,
    user_id: Any = None,
    room: Any = None,
) -> TurnEventSink:
    """Build the sink the coordinator and runner share for one turn.

    With ``v2_transport`` the sink renders v2 too and sends both protocols in
    that transport's one group message. Without it the sink is v1 only, which
    keeps direct coordinator callers and the existing tests unchanged. ``room``
    is the row the run already holds; when it is present every v2 frame that
    leaves the transport is also buffered, so ``turn.resume`` can replay it.
    """
    adapter = V1Adapter(
        send_chunk,
        send_step_event,
        step_id=step_id,
        correlation_id=correlation_id,
        send_saved=send_saved,
    )
    v2 = V2Adapter() if v2_transport is not None else None
    if v2_transport is not None and room is not None:
        from orchestration.turn_buffer import get_turn_buffer

        v2_transport.buffer = get_turn_buffer()
        v2_transport.buffer_room = room
    return TurnEventSink(
        adapter, v2=v2, transport=v2_transport,
        room_id=room_id, user_id=user_id,
    )
