"""Reference client reducer for the v2 turn stream (docs/contracts/turn-stream.md).

``empty_state()`` returns ``{"connected": True, "turns": {}}``. Each turn keyed
by ``turn_id`` holds ``last_seq`` and ``applied_seqs`` (numbered non-terminal
frames applied, in order), ``started``, ``ended``, ``terminal`` (the one
terminal frame), ``parts`` / ``part_order`` (one record per ``part_id``, each
with its own ``channel`` and text so narration and answer never merge),
``part_channels`` (kept across resync), ``final_text`` / ``final_text_source``
(the persisted final text that replaces previews), ``needs_resume`` / ``gap`` /
``incomplete``, plus paused, approvals, tools, notices and queued placement.

Rules kept by :func:`reduce`: a numbered non-terminal frame is applied once,
only at ``last_seq + 1`` (duplicates and stale frames drop); a terminal frame
is applied whatever its ``seq`` and only one terminal state exists per turn; a
gap marks the turn for resume and the frame beyond it is never glued over;
unknown frame types and fields are ignored; resync, replay and persisted text
are applied with :func:`apply_resync`, :func:`apply_replay` and
:func:`apply_persisted_text`; disconnect is not cancel (:func:`on_disconnect`).
"""
from __future__ import annotations

import copy

TURN_FRAME_TYPES = frozenset({
    "turn.started", "turn.resumed", "part.started", "text.delta", "part.ended",
    "notice", "tool.started", "tool.result", "approval.requested",
    "approval.resolved", "turn.paused", "turn.completed", "turn.failed",
    "turn.cancelled", "turn.superseded", "turn.expired",
})
TERMINAL_TYPES = frozenset({
    "turn.completed", "turn.failed", "turn.cancelled", "turn.superseded",
    "turn.expired",
})
FINAL_CHANNELS = frozenset({"narration", "answer"})
CHANNELS = FINAL_CHANNELS | {"pending"}
# Only fields the type defines: any other field is unknown, and the contract
# says to ignore it, so it must never drop a frame (an ending above all).
IDENTITY_FIELDS = {
    "part.started": ("part_id", "channel"),
    "text.delta": ("part_id",),
    "part.ended": ("part_id", "channel"),
    "approval.requested": ("approval_id",),
    "approval.resolved": ("approval_id",),
    "turn.paused": ("approval_id",),
    "error": ("code",),
}
RESUME_ACTIONS = {
    "resume_unavailable": "reload",
    "resume_limited": "wait_and_retry",
}


def empty_state():
    """A fresh client state."""
    return {
        "connected": True, "turns": {},
        "resume_action": None, "resume_error": None,
    }


def _new_turn(turn_id):
    return {
        "turn_id": str(turn_id), "last_seq": -1, "applied_seqs": [],
        "started": False, "ended": False, "terminal": None, "incomplete": False,
        "needs_resume": False, "gap": False, "gap_seq": -1, "parts": {},
        "part_order": [], "part_channels": {}, "notices": [], "tools": {},
        "approvals": {}, "paused": False, "pause_kind": None,
        "approval_id": None, "expires_at": None, "queued": None,
        "final_text": None, "final_text_source": None,
        "final_message_id": None, "resync_state": None,
        "resync_running": False, "resync_ended": False,
        "awaiting_reload": False, "resume_action": None, "resume_error": None,
    }


def _close_part(part, channel=None):
    """End a part; a pending one takes ``channel``, or counts as narration."""
    part["ended"] = True
    if part["channel"] == "pending":
        part["channel"] = channel if channel in FINAL_CHANNELS else "narration"


def _close_parts(turn):
    for part in turn["parts"].values():
        _close_part(part)


def _close_calls_and_approvals(turn):
    for tool in turn["tools"].values():
        if tool.get("status") is None:
            tool["closed"] = True
    for card in turn["approvals"].values():
        if card.get("open"):
            card.update(open=False, closed_by_terminal=True)


def _apply_turn_frame(turn, frame):
    kind = frame["type"]
    if kind == "turn.started":
        turn["started"] = True
        for key in ("request_message_id", "model", "user"):
            turn[key] = frame.get(key)
        turn["persona"] = copy.deepcopy(frame.get("persona"))
    elif kind == "turn.resumed":
        turn.update(
            started=True, paused=False,
            request_message_id=frame.get("request_message_id"),
        )
    elif kind == "part.started":
        part_id, channel = frame.get("part_id"), frame.get("channel")
        if isinstance(part_id, str) and channel in CHANNELS and part_id not in turn["parts"]:
            turn["part_channels"][part_id] = channel
            turn["parts"][part_id] = {"channel": channel, "text": "", "ended": False}
            turn["part_order"].append(part_id)
    elif kind == "text.delta":
        part_id, text = frame.get("part_id"), frame.get("text")
        part = turn["parts"].get(part_id)
        if part is None and part_id in turn["part_channels"]:
            channel = turn["part_channels"][part_id]
            part = {"channel": channel, "text": "", "ended": False}
            turn["parts"][part_id] = part
            turn["part_order"].append(part_id)
        if part is not None and isinstance(text, str):
            part["text"] += text
    elif kind == "part.ended":
        part = turn["parts"].get(frame.get("part_id"))
        if part is not None:
            _close_part(part, frame.get("channel"))
    elif kind == "notice":
        turn["notices"].append(copy.deepcopy(frame))
    elif kind == "tool.started":
        _close_parts(turn)
        call_id = frame.get("call_id")
        if isinstance(call_id, str):
            turn["tools"][call_id] = {
                "name": frame.get("name"), "kind": frame.get("kind"),
                "status": None, "parent_call_id": frame.get("parent_call_id"),
            }
    elif kind == "tool.result":
        _close_parts(turn)
        call_id = frame.get("call_id")
        if isinstance(call_id, str):
            tool = turn["tools"].setdefault(call_id, {
                "name": None, "kind": None, "status": None, "parent_call_id": None,
            })
            tool.update(status=frame.get("status"), duration_ms=frame.get("duration_ms"))
            tool.update({key: frame[key] for key in ("exit_code", "stopped_early", "no_receipt") if key in frame})
            tool.update({key: frame[key] for key in ("receipt_id", "effect", "target") if key in frame})
            for earlier in frame.get("settled") or []:
                if earlier in turn["tools"]:
                    turn["tools"][earlier]["settled"] = True
    elif kind == "approval.requested":
        approval_id = frame.get("approval_id")
        if isinstance(approval_id, str):
            turn["approvals"][approval_id] = {
                "open": True, "decision": None, "by": None,
                "card": copy.deepcopy(frame),
            }
    elif kind == "approval.resolved":
        card = turn["approvals"].get(frame.get("approval_id"))
        if card is not None and card["open"]:
            card.update(open=False, decision=frame.get("decision"), by=frame.get("by"))
    elif kind == "turn.paused":
        _close_parts(turn)
        turn.update(
            paused=True, pause_kind=frame.get("pause_kind"),
            expires_at=frame.get("expires_at"), approval_id=frame.get("approval_id"),
        )


def _apply_terminal(turn, frame, gap=False):
    _close_parts(turn)
    _close_calls_and_approvals(turn)
    turn.update(
        ended=True, paused=False, terminal=copy.deepcopy(frame),
        needs_resume=False, resume_action=None, resume_error=None,
    )
    final_text, final_id = frame.get("final_text"), frame.get("final_message_id")
    if final_id is not None:
        turn["final_message_id"] = final_id
    if isinstance(final_text, str):
        turn["final_text"] = final_text
        turn["final_text_source"] = "terminal"
        turn["incomplete"] = False
        turn["awaiting_reload"] = False
    elif final_id is not None:
        turn["awaiting_reload"] = True
        turn["incomplete"] = bool(gap)
    else:
        intentional_empty = (
            frame.get("type") == "turn.completed" and not gap
        )
        turn["incomplete"] = not intentional_empty
        turn["awaiting_reload"] = False


def _apply_error(state, frame):
    code = frame.get("code")
    action = RESUME_ACTIONS.get(code)
    if action is None:
        return
    turn_id = frame.get("turn_id")
    has_turn = isinstance(turn_id, str) and bool(turn_id)
    if not has_turn:
        if code == "resume_limited":
            state["resume_error"] = code
            state["resume_action"] = action
        return
    turn = state["turns"].get(turn_id)
    if turn is None:
        turn = _new_turn(turn_id)
        state["turns"][turn_id] = turn
    if turn["ended"]:
        return
    turn["resume_error"] = code
    turn["resume_action"] = action


def reduce(state, frame):
    """Apply one frame and return new state; the input state is not mutated."""
    if not isinstance(state, dict):
        state = empty_state()
    new_state = copy.deepcopy(state)
    new_state.setdefault("turns", {})
    if not isinstance(frame, dict) or frame.get("v") != 2:
        return new_state
    kind = frame.get("type")
    if not isinstance(kind, str):
        return new_state
    for field in IDENTITY_FIELDS.get(kind, ()):
        if field in frame and not isinstance(frame[field], str):
            return new_state
    if kind == "turn.resync":
        return apply_resync(new_state, frame)
    if kind == "error":
        _apply_error(new_state, frame)
        return new_state
    if kind == "turn.queued":
        turn_id = frame.get("turn_id")
        if not isinstance(turn_id, str) or not turn_id:
            return new_state
        turn = new_state["turns"].get(turn_id)
        if turn is not None and (turn["started"] or turn["ended"]):
            return new_state
        if turn is None:
            turn = _new_turn(turn_id)
            new_state["turns"][turn_id] = turn
        turn["queued"] = copy.deepcopy(frame)
        return new_state
    turn_id, seq = frame.get("turn_id"), frame.get("seq")
    if (
        not isinstance(turn_id, str) or not turn_id or isinstance(seq, bool)
        or not isinstance(seq, int) or seq < 0
    ):
        return new_state
    turn = new_state["turns"].get(turn_id)
    if turn is None:
        turn = _new_turn(turn_id)
        new_state["turns"][turn_id] = turn
    if turn["terminal"] is not None or turn["resync_ended"]:
        return new_state
    if kind in TERMINAL_TYPES:
        gap = seq > turn["last_seq"] + 1
        if gap:
            turn["gap"] = True
            turn["gap_seq"] = max(turn["gap_seq"], seq)
        turn["last_seq"] = max(turn["last_seq"], seq)
        _apply_terminal(turn, frame, gap=gap)
        new_state.update(resume_action=None, resume_error=None)
        return new_state
    if seq <= turn["last_seq"]:
        return new_state
    if turn["resync_running"]:
        turn["resync_running"] = False
    elif seq != turn["last_seq"] + 1:
        turn["gap"] = True
        turn["needs_resume"] = True
        turn["gap_seq"] = max(turn["gap_seq"], seq)
        return new_state
    turn["applied_seqs"].append(seq)
    turn["last_seq"] = max(turn["last_seq"], seq)
    if turn["needs_resume"] and seq >= turn["gap_seq"]:
        turn.update(needs_resume=False, gap=False)
    if turn.get("resume_action") is not None:
        turn.update(resume_action=None, resume_error=None)
    new_state.update(resume_action=None, resume_error=None)
    if kind in TURN_FRAME_TYPES:
        _apply_turn_frame(turn, frame)
    return new_state


def apply_resync(state, frame, persisted_text=None):
    """Apply a ``turn.resync`` answer, dropping what the client shows.

    ``persisted_text`` is the saved message named by ``final_message_id`` after
    the client reloads the room's messages. A running turn shows live frames
    from the next one it gets.
    """
    if not isinstance(state, dict):
        state = empty_state()
    new_state = copy.deepcopy(state)
    new_state.setdefault("turns", {})
    if (
        not isinstance(frame, dict) or frame.get("v") != 2
        or frame.get("type") != "turn.resync"
    ):
        return new_state
    turn_id, resync_state = frame.get("turn_id"), frame.get("state")
    if (
        not isinstance(turn_id, str) or not turn_id
        or resync_state not in ("running", "paused", "ended")
    ):
        return new_state
    turn = new_state["turns"].get(turn_id)
    if turn is None:
        turn = _new_turn(turn_id)
        new_state["turns"][turn_id] = turn
    if turn["ended"]:
        return new_state
    turn.update(
        parts={}, part_order=[], notices=[], approvals={}, tools={},
        queued=None, paused=resync_state == "paused",
        resync_state=resync_state,
        resync_running=resync_state in ("running", "paused"),
        needs_resume=False, gap=False, gap_seq=-1, incomplete=False,
        awaiting_reload=False, resume_action=None, resume_error=None,
        final_message_id=frame.get("final_message_id"),
    )
    if resync_state == "running" and "active_part" in frame:
        active = frame.get("active_part")
        part_id = active.get("part_id") if isinstance(active, dict) else None
        channel = active.get("channel") if isinstance(active, dict) else None
        if (
            isinstance(part_id, str) and part_id
            and channel in CHANNELS
        ):
            turn["part_channels"] = {part_id: channel}
        else:
            turn["part_channels"] = {}
    elif resync_state != "running" and "active_part" in frame:
        turn["part_channels"] = {}
    new_state.update(resume_action=None, resume_error=None)
    if resync_state == "ended":
        turn.update(ended=True, resync_ended=True, resync_running=False)
        if frame.get("final_message_id") is not None:
            source = "resync" if persisted_text is not None else None
            turn.update(
                final_text=persisted_text, final_text_source=source,
                awaiting_reload=persisted_text is None,
            )
        else:
            turn.update(final_text="", final_text_source="resync")
    else:
        turn.update(final_text=None, final_text_source=None)
    return new_state


def apply_replay(state, frames):
    """Apply a whole replay answer (or any frame sequence) in order."""
    new_state = state
    for frame in frames or []:
        new_state = reduce(new_state, frame)
    return new_state


def apply_persisted_text(state, turn_id, text):
    """Show the saved message named by the terminal's ``final_message_id``."""
    new_state = copy.deepcopy(state)
    turn = new_state.get("turns", {}).get(str(turn_id))
    if turn is not None:
        turn.update(
            final_text=text, final_text_source="message",
            incomplete=False, awaiting_reload=False,
        )
    return new_state


def on_disconnect(state):
    """A socket dropped; turns are untouched because disconnect is not cancel."""
    new_state = copy.deepcopy(state)
    new_state["connected"] = False
    return new_state


def rendered_parts(state, turn_id):
    """Each rendered part on its own: ``{part_id: {channel, text, ended}}``."""
    turn = state.get("turns", {}).get(str(turn_id))
    return copy.deepcopy(turn["parts"]) if turn is not None else {}


def answer_text(state, turn_id):
    """The answer region: final text if persisted, else answer-channel parts."""
    turn = state.get("turns", {}).get(str(turn_id))
    if turn is None:
        return ""
    if turn.get("final_text") is not None:
        return turn["final_text"]
    return "".join(
        turn["parts"][pid]["text"] for pid in turn["part_order"]
        if turn["parts"][pid]["channel"] == "answer"
    )


def pending_text(state, turn_id):
    """Text being written now: shown, but not yet narration or answer."""
    turn = state.get("turns", {}).get(str(turn_id))
    if turn is None:
        return ""
    return "".join(
        turn["parts"][pid]["text"] for pid in turn["part_order"]
        if turn["parts"][pid]["channel"] == "pending"
    )


def narration_text(state, turn_id):
    """The narration region; it never includes answer-channel parts."""
    turn = state.get("turns", {}).get(str(turn_id))
    if turn is None:
        return ""
    return "".join(
        turn["parts"][pid]["text"] for pid in turn["part_order"]
        if turn["parts"][pid]["channel"] == "narration"
    )
