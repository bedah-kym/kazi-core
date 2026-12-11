"""Per-turn v2 stream ``seq`` counters (217a-2a).

A run numbers its own frames in memory, so a plain turn writes nothing here.
The high-water mark reaches the database inside the run's existing pause or
commit compare-and-set (``turns.transition`` reads ``get_run_seq``). A writer
outside the run takes its number with one atomic increment, then broadcasts its
terminal frame through the channel layer.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from django.db import transaction
from django.db.models import F

from orchestration.models import Turn

logger = logging.getLogger(__name__)

_RUN_SEQ: Dict[str, int] = {}

TERMINAL_TYPES = frozenset({
    "turn.completed", "turn.failed", "turn.cancelled",
    "turn.superseded", "turn.expired",
})


def set_run_seq(turn_id: Any, seq: int) -> None:
    """Record the highest ``seq`` the running task has used for ``turn_id``."""
    if not turn_id:
        return
    _RUN_SEQ[str(turn_id)] = int(seq)


def get_run_seq(turn_id: Any) -> Optional[int]:
    if not turn_id:
        return None
    return _RUN_SEQ.get(str(turn_id))


def clear_run_seq(turn_id: Any) -> None:
    if turn_id:
        _RUN_SEQ.pop(str(turn_id), None)


def persist_run_seq(turn_id: Any, seq: int) -> bool:
    """Save the exact number of a pause's ``turn.paused`` frame.

    A pause is rare, so it gets this one write; plain and tool turns never call
    it. The coordinator writes it before the frame reaches any socket, so a
    fast resume reads the real number instead of guessing.
    """
    if not turn_id:
        return False
    try:
        return bool(
            Turn.objects.filter(pk=turn_id).update(stream_seq=int(seq))
        )
    except (ValueError, TypeError):
        return False


def reset_run_seqs() -> None:
    """Test helper: drop every in-memory counter."""
    _RUN_SEQ.clear()


def next_out_of_run_seq(turn_id: Any, count: int = 1) -> Optional[int]:
    """Take the turn's next ``seq`` block with one atomic increment.

    The UPDATE and the read share a transaction, so a concurrent writer either
    waits for it to commit (Postgres row lock) or is serialised by SQLite. The
    row's own ``stream_seq`` is the source of truth, never the process map.
    ``count`` numbers a whole group message at once; the return is its highest
    number, so a one-frame caller sees the same value as before.
    """
    if not turn_id:
        return None
    count = max(1, int(count))
    with transaction.atomic():
        updated = (
            Turn.objects.filter(pk=turn_id)
            .update(stream_seq=F("stream_seq") + count)
        )
        if updated != 1:
            return None
        return (
            Turn.objects.filter(pk=turn_id)
            .values_list("stream_seq", flat=True)
            .first()
        )


def build_terminal_frame(
    turn_id: Any, frame_type: str, seq: int, **fields: Any,
) -> Dict[str, Any]:
    frame = {
        "v": 2,
        "type": frame_type,
        "turn_id": str(turn_id),
        "seq": int(seq),
    }
    frame.update(fields)
    return frame


def _buffer_before_broadcast(
    room_id: Any, frames: List[Dict[str, Any]], room: Any = None,
) -> None:
    """Copy an out-of-run writer's frames into the turn buffer.

    A caller that already holds the room passes it, so an in-run path pays no
    extra query; otherwise ``append_out_of_run`` makes the one key read.
    """
    try:
        from orchestration.turn_buffer import append_out_of_run

        append_out_of_run(room_id, frames, room=room)
    except Exception as exc:  # noqa: BLE001 - a won CAS still owes its frame
        logger.warning(
            "Turn buffer append skipped: %s", exc.__class__.__name__,
        )


def broadcast_terminal(
    room_id: Any, frame: Dict[str, Any], *, room: Any = None,
) -> bool:
    """Send one already-built v2 terminal frame to the room's sockets.

    Best effort: a writer outside the run has already won its CAS and must
    never be killed by a failed broadcast.
    """
    if room_id is None or not frame:
        return False
    from channels.layers import get_channel_layer

    from chatbot.stream_protocol import send_group_sync

    layer = get_channel_layer()
    if layer is None:
        return False
    _buffer_before_broadcast(room_id, [frame], room=room)
    return send_group_sync(
        layer,
        f"chat_{room_id}",
        {"type": "stream_v2", "frame": frame},
        kind=str(frame.get("type") or ""),
        room_id=room_id,
        turn_id=str(frame.get("turn_id") or ""),
        is_final=True,
    )


def broadcast_frames(
    room_id: Any, frames: List[Dict[str, Any]], *, room: Any = None,
) -> bool:
    """Send one already-built group of v2 frames in one group message.

    Used by a writer outside the run that rides a frame directly before its
    terminal (``approval.resolved`` in 217a-2b-5b). Best effort: the caller has
    already won its CAS.
    """
    if room_id is None or not frames:
        return False
    from channels.layers import get_channel_layer

    from chatbot.stream_protocol import send_group_sync

    layer = get_channel_layer()
    if layer is None:
        return False
    _buffer_before_broadcast(room_id, list(frames), room=room)
    return send_group_sync(
        layer,
        f"chat_{room_id}",
        {"type": "stream_v2", "frames": list(frames)},
        kind=str((frames[-1] or {}).get("type") or ""),
        room_id=room_id,
        turn_id=str((frames[-1] or {}).get("turn_id") or ""),
        is_final=True,
    )


def emit_terminal(
    turn_id: Any, room_id: Any, frame_type: str, *,
    before: Optional[List[Dict[str, Any]]] = None, room: Any = None,
    **fields: Any,
) -> Optional[int]:
    """Allocate the next out-of-run ``seq`` block and broadcast one group message.

    ``before`` is the frames that ride directly in front of the terminal (for
    example ``approval.resolved``). All their numbers are taken in the same one
    atomic increment, so they are contiguous and one group message carries
    both. The caller has already won its CAS, so nothing here may raise: a
    failed allocation or send is logged and counted, never propagated into the
    sweep or the read path. A turn whose room is gone gets no frame.
    """
    try:
        if room_id is None:
            return None
        leading = list(before or [])
        count = 1 + len(leading)
        seq = next_out_of_run_seq(turn_id, count)
        if seq is None:
            return None
        start = int(seq) - count + 1
        frames: List[Dict[str, Any]] = []
        for offset, extra in enumerate(leading):
            extra = dict(extra or {})
            leading_type = str(extra.pop("type") or "")
            extra.pop("v", None)
            extra.pop("turn_id", None)
            extra.pop("seq", None)
            frames.append(build_terminal_frame(
                turn_id, leading_type, start + offset, **extra,
            ))
        frames.append(build_terminal_frame(turn_id, frame_type, seq, **fields))
        broadcast_frames(room_id, frames, room=room)
        return seq
    except Exception as exc:  # noqa: BLE001 - a won CAS must never be undone
        logger.warning(
            "v2 terminal frame not allocated: %s", type(exc).__name__,
        )
        try:
            from orchestration.telemetry import record_event

            record_event("stream_send_failed", {
                "kind": frame_type,
                "turn_id": str(turn_id),
                "error_class": exc.__class__.__name__,
            })
        except Exception:  # pragma: no cover - telemetry is best effort
            pass
        return None
    finally:
        clear_run_seq(turn_id)
