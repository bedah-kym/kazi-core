"""Bounded, encrypted frame buffers for ``turn.resume`` (217a-3-1).

Numbered v2 frames are appended at the sink and at an out-of-run terminal
writer. The full profile keeps one Redis list per turn so every worker can
answer a replay; lite keeps the same per-turn caps in this process and bounds
how many turns' buffers stay live. Both store only frames encrypted with the
room key and bound to ``turn_id:seq``.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple

from django.conf import settings

from orchestration.stream_seq import TERMINAL_TYPES

logger = logging.getLogger(__name__)

# The one place each limit is named.
MAX_FRAMES = 500
BUFFER_TTL_SECONDS = 600
MAX_LIVE_BUFFERS = 200
MAX_BROKEN_TURNS = 256
MAX_ACTIVE_PARTS = 1000
BUFFER_APPEND_TIMEOUT_SECONDS = 0.5
BROKEN_RETRY_SECONDS = 0.05
BROKEN_RETRY_MAX_SECONDS = 2.0
KEY_PREFIX = "turnbuf:"
ACTIVE_KEY_PREFIX = "turnactive:"
_BROKEN_ENTRY = {"broken": True}
_ACTIVE_CHANNELS = frozenset({"narration", "answer", "pending"})
_ACTIVE_FRAME_TYPES = frozenset({
    "part.started", "part.ended", "turn.paused",
}) | TERMINAL_TYPES


def _full_profile() -> bool:
    backend = str(
        (getattr(settings, "CACHES", {}) or {}).get("default", {}).get(
            "BACKEND", "",
        )
    )
    return "redis" in backend.lower()


def _load_room(room_id: Any) -> Any:
    """The one room read an out-of-run writer or a resume may pay."""
    from chatbot.models import Chatroom

    if room_id is None:
        return None
    try:
        return (
            Chatroom.objects.filter(pk=room_id)
            .only("id", "encryption_key")
            .first()
        )
    except Exception:
        logger.warning("Turn buffer room lookup failed", exc_info=True)
        return None


def buffer_room(room_id: Any, cache: Optional[dict] = None) -> Any:
    """One room row per room id; a sweep passes a dict so a room is read once."""
    if room_id is None:
        return None
    if cache is None:
        return _load_room(room_id)
    if room_id not in cache:
        cache[room_id] = _load_room(room_id)
    return cache[room_id]


class _LiteTurn:
    __slots__ = ("entries", "broken", "expires_at")

    def __init__(self) -> None:
        self.entries: List[Tuple[int, str]] = []
        self.broken = False
        self.expires_at = 0.0


class TurnBuffer:
    """The bounded buffer; the constructor limits exist so a test can shrink them."""

    def __init__(
        self,
        *,
        lite: Optional[bool] = None,
        max_frames: int = MAX_FRAMES,
        ttl_seconds: float = BUFFER_TTL_SECONDS,
        max_live_buffers: int = MAX_LIVE_BUFFERS,
        max_broken_turns: int = MAX_BROKEN_TURNS,
    ) -> None:
        self._lite = (not _full_profile()) if lite is None else bool(lite)
        self._max_frames = int(max_frames)
        self._ttl = float(ttl_seconds)
        self._max_live = int(max_live_buffers)
        self._max_broken = max(1, int(max_broken_turns))
        self._max_active = max(MAX_ACTIVE_PARTS, self._max_live * 10)
        self._memory: "OrderedDict[str, _LiteTurn]" = OrderedDict()
        self._active: "OrderedDict[str, Tuple[Dict[str, str], float]]" = (
            OrderedDict()
        )
        # Active-part frames that arrived while an earlier update of the same turn is still being written.
        self._active_waiting: Dict[str, List[Dict[str, Any]]] = {}
        self._lock = threading.Lock()
        self._broken: "OrderedDict[str, float]" = OrderedDict()
        self._pending_marks: "OrderedDict[str, float]" = OrderedDict()
        self._overflow_marks: "OrderedDict[str, float]" = OrderedDict()
        self._retry_event = threading.Event()
        self._retry_thread: Optional[threading.Thread] = None

    async def append(
        self, frames: List[Dict[str, Any]], *, turn_id: Any,
        room: Any = None, room_id: Any = None,
    ) -> bool:
        tid = str(turn_id or "")
        if self._lite:
            self._update_active_part(tid, frames)
            return self._append(
                frames, turn_id=turn_id, room=room, room_id=room_id,
            )
        # The Redis client is synchronous; keep it off the event loop, and
        # never make a live frame wait on a slow Redis (G11). Both writes share
        # one deadline, with half reserved for the buffer append if the
        # active-part update stalls.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + BUFFER_APPEND_TIMEOUT_SECONDS
        if self._has_active_change(tid, frames):
            remaining = max(0.0, deadline - loop.time())
            active_timeout = min(
                remaining, BUFFER_APPEND_TIMEOUT_SECONDS / 2,
            )
            await self._update_active_part_async(
                tid, frames, active_timeout,
            )
        remaining = max(0.0, deadline - loop.time())
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(
                    self._append, frames, turn_id=turn_id, room=room,
                    room_id=room_id,
                ),
                timeout=remaining,
            )
        except asyncio.TimeoutError:
            self._record_broken(tid)
            mark_timeout = max(0.0, deadline - loop.time())
            if mark_timeout <= 0:
                self._queue_pending_mark(tid)
                logger.warning("Turn buffer broken mark timed out")
                return False
            try:
                await asyncio.wait_for(
                    asyncio.to_thread(self._mark_broken, tid),
                    timeout=mark_timeout,
                )
            except (asyncio.TimeoutError, Exception):  # noqa: BLE001
                self._queue_pending_mark(tid)
                logger.warning("Turn buffer broken mark timed out")
            return False

    async def _update_active_part_async(
        self, turn_id: str, frames: List[Dict[str, Any]],
        timeout: float,
    ) -> None:
        if not self._has_active_change(turn_id, frames):
            return
        if timeout <= 0:
            logger.warning("Turn active part update timed out for %s", turn_id)
            return
        try:
            await asyncio.wait_for(
                asyncio.to_thread(
                    self._update_active_part, turn_id, frames,
                ),
                timeout,
            )
        except asyncio.TimeoutError:
            logger.warning("Turn active part update timed out for %s", turn_id)

    def append_sync(
        self, frames: List[Dict[str, Any]], *, turn_id: Any,
        room: Any = None, room_id: Any = None,
    ) -> bool:
        self._update_active_part(str(turn_id or ""), frames)
        return self._append(
            frames, turn_id=turn_id, room=room, room_id=room_id,
        )

    @staticmethod
    def _has_active_change(
        turn_id: str, frames: List[Dict[str, Any]],
    ) -> bool:
        for frame in frames or []:
            if (
                TurnBuffer._is_numbered(frame, turn_id)
                and frame.get("type") in _ACTIVE_FRAME_TYPES
            ):
                return True
        return False

    @staticmethod
    def _apply_active_frames(
        active: Optional[Dict[str, str]], frames: List[Dict[str, Any]],
        turn_id: str,
    ) -> Optional[Dict[str, str]]:
        for frame in frames or []:
            if not TurnBuffer._is_numbered(frame, turn_id):
                continue
            frame_type = frame.get("type")
            if frame_type == "part.started":
                part_id = frame.get("part_id")
                channel = frame.get("channel")
                if (
                    isinstance(part_id, str) and part_id
                    and channel in _ACTIVE_CHANNELS
                ):
                    active = {"part_id": part_id, "channel": channel}
            elif frame_type == "part.ended":
                if (
                    active is not None
                    and active.get("part_id") == frame.get("part_id")
                ):
                    active = None
            elif frame_type in TERMINAL_TYPES or frame_type == "turn.paused":
                active = None
        return active

    @staticmethod
    def _active_key(turn_id: str) -> str:
        return f"{ACTIVE_KEY_PREFIX}{turn_id}"

    @staticmethod
    def _decode_active(raw: Any) -> Optional[Dict[str, str]]:
        if raw is None:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict):
            return None
        part_id = data.get("part_id")
        channel = data.get("channel")
        if (
            isinstance(part_id, str) and part_id
            and channel in _ACTIVE_CHANNELS
        ):
            return {"part_id": part_id, "channel": channel}
        return None

    def _prune_active_locked(self, now: float) -> None:
        for key in [
            k for k, (_value, expires) in self._active.items()
            if expires <= now
        ]:
            self._active.pop(key, None)

    def _update_active_part(
        self, turn_id: str, frames: List[Dict[str, Any]],
    ) -> None:
        if not turn_id or not self._has_active_change(turn_id, frames):
            return
        if self._lite:
            self._write_active_part(turn_id, frames)
            return
        # An update that timed out keeps running in its thread. A newer one hands its frames to that
        # thread instead of writing beside it, so an older write never lands last.
        with self._lock:
            waiting = self._active_waiting.get(turn_id)
            if waiting is not None:
                waiting.extend(frames)
                return
            waiting = self._active_waiting[turn_id] = []
        try:
            while frames:
                self._write_active_part(turn_id, frames)
                with self._lock:
                    frames = list(waiting)
                    waiting.clear()
                    if not frames:
                        del self._active_waiting[turn_id]
        except BaseException:
            # A task killed mid-write must not leave later updates waiting for nobody.
            with self._lock:
                if self._active_waiting.get(turn_id) is waiting:
                    del self._active_waiting[turn_id]
            raise

    def _write_active_part(
        self, turn_id: str, frames: List[Dict[str, Any]],
    ) -> None:
        try:
            if self._lite:
                with self._lock:
                    now = time.monotonic()
                    self._prune_active_locked(now)
                    current = self._active.get(turn_id)
                    active = current[0] if current is not None else None
                    active = self._apply_active_frames(
                        active, frames, turn_id,
                    )
                    if active is None:
                        self._active.pop(turn_id, None)
                        return
                    self._active[turn_id] = (active, now + self._ttl)
                    self._active.move_to_end(turn_id)
                    while len(self._active) > self._max_active:
                        self._active.popitem(last=False)
                return
            client = self._client()
            key = self._active_key(turn_id)
            active = self._decode_active(client.get(key))
            active = self._apply_active_frames(active, frames, turn_id)
            if active is None:
                client.delete(key)
            else:
                client.setex(key, max(1, int(self._ttl)), json.dumps(active))
        except Exception as exc:  # noqa: BLE001 - active part is best effort
            logger.warning(
                "Turn active part update failed for %s: %s",
                turn_id, exc.__class__.__name__,
            )

    def read_active_part(self, turn_id: Any) -> Optional[Dict[str, str]]:
        tid = str(turn_id or "")
        if not tid:
            return None
        try:
            if self._lite:
                with self._lock:
                    now = time.monotonic()
                    self._prune_active_locked(now)
                    current = self._active.get(tid)
                    if current is None:
                        return None
                    return dict(current[0])
            raw = self._client().get(self._active_key(tid))
            return self._decode_active(raw)
        except Exception as exc:  # noqa: BLE001 - a read failure answers null
            logger.warning(
                "Turn active part read failed for %s: %s",
                tid, exc.__class__.__name__,
            )
            return None

    def _append(
        self, frames: List[Dict[str, Any]], *, turn_id: Any,
        room: Any = None, room_id: Any = None,
    ) -> bool:
        from orchestration.tool_calls import encrypt_body

        tid = str(turn_id or "")
        if tid and self._is_broken(tid):
            return False
        wanted = [
            frame for frame in (frames or [])
            if self._is_numbered(frame, tid)
        ]
        if not tid or not wanted:
            # turn.queued has no seq; a frame with no turn_id is not ours.
            return True
        try:
            room_obj = room if room is not None else _load_room(room_id)
            blobs: List[Tuple[int, str]] = []
            for frame in wanted:
                seq = int(frame["seq"])
                blob = encrypt_body(room_obj, frame, turn_id=tid, seq=seq)
                if blob is None:
                    # A room with no usable key stores nothing (fail closed).
                    self._mark_broken(tid)
                    return False
                blobs.append((seq, blob))
            self._store(tid, blobs)
            return True
        except Exception as exc:  # noqa: BLE001 - a lost buffer never ends a turn
            logger.warning(
                "Turn buffer append failed for %s: %s",
                tid, exc.__class__.__name__,
            )
            self._mark_broken(tid)
            return False

    @staticmethod
    def _is_numbered(frame: Any, turn_id: str) -> bool:
        if not isinstance(frame, dict):
            return False
        seq = frame.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
            return False
        return str(frame.get("turn_id") or "") == turn_id

    async def read(
        self, turn_id: Any, last_seq: int, *,
        room: Any = None, room_id: Any = None,
    ) -> Optional[List[Dict[str, Any]]]:
        """The whole replay, or ``None`` (missing, expired, broken, gap, bad frame)."""
        if self._lite:
            return self._read(turn_id, last_seq, room=room, room_id=room_id)
        return await asyncio.to_thread(
            self._read, turn_id, last_seq, room=room, room_id=room_id,
        )

    def _read(
        self, turn_id: Any, last_seq: int, *,
        room: Any = None, room_id: Any = None,
    ) -> Optional[List[Dict[str, Any]]]:
        from orchestration.tool_calls import decrypt_body

        tid = str(turn_id or "")
        if not tid:
            return None
        try:
            entries = self._load(tid)
            if entries is None:
                return None
            entries.sort(key=lambda entry: entry[0])
            if entries and int(last_seq) + 1 < entries[0][0]:
                # The requested range starts before the oldest kept frame.
                return None
            room_obj = room if room is not None else _load_room(room_id)
            frames: List[Dict[str, Any]] = []
            for seq, blob in entries:
                frame = decrypt_body(
                    room_obj, blob, turn_id=tid, seq=seq,
                )
                if not isinstance(frame, dict):
                    return None
                frames.append(frame)
            return self._replay(frames, int(last_seq))
        except Exception as exc:  # noqa: BLE001 - never a partial replay
            logger.warning(
                "Turn buffer read failed for %s: %s",
                tid, exc.__class__.__name__,
            )
            return None

    @staticmethod
    def _replay(
        frames: List[Dict[str, Any]], last_seq: int,
    ) -> Optional[List[Dict[str, Any]]]:
        after = [
            frame for frame in frames
            if frame.get("type") not in TERMINAL_TYPES
            and int(frame.get("seq", -1)) > last_seq
        ]
        after.sort(key=lambda frame: int(frame["seq"]))
        expected = list(range(last_seq + 1, last_seq + 1 + len(after)))
        if [int(frame["seq"]) for frame in after] != expected:
            return None
        terminal = next(
            (
                frame for frame in reversed(frames)
                if frame.get("type") in TERMINAL_TYPES
            ),
            None,
        )
        if terminal is not None:
            after.append(terminal)
        return after

    def stored_blobs(self, turn_id: Any) -> List[str]:
        entries = self._load(str(turn_id or "")) or []
        return [blob for _seq, blob in entries]

    def reset(self) -> None:
        """Drop every in-process buffer (tests only; Redis is never cleared)."""
        with self._lock:
            self._memory.clear()
            self._active.clear()
            self._broken.clear()
            self._pending_marks.clear()
            self._overflow_marks.clear()
            thread = self._retry_thread
            self._retry_thread = None
        self._retry_event.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=0.2)

    def _prune_tracking_locked(self, now: float) -> None:
        for mapping in (
            self._broken, self._pending_marks, self._overflow_marks,
        ):
            while mapping and next(iter(mapping.values())) <= now:
                mapping.popitem(last=False)

    def _record_broken(self, turn_id: str) -> None:
        now = time.monotonic()
        with self._lock:
            self._prune_tracking_locked(now)
            self._broken[turn_id] = now + self._ttl
            self._broken.move_to_end(turn_id)
            while len(self._broken) > self._max_broken:
                self._broken.popitem(last=False)

    def _is_broken(self, turn_id: str) -> bool:
        now = time.monotonic()
        with self._lock:
            self._prune_tracking_locked(now)
            return (
                turn_id in self._broken
                or turn_id in self._pending_marks
                or turn_id in self._overflow_marks
            )

    def _live_state_locked(
        self, turn_id: str, create: bool,
    ) -> Optional[_LiteTurn]:
        now = time.monotonic()
        for key in [k for k, v in self._memory.items() if v.expires_at <= now]:
            self._memory.pop(key, None)
        state = self._memory.get(turn_id)
        if state is None and create:
            while len(self._memory) >= max(1, self._max_live):
                # Oldest (least recently appended) first.
                self._memory.popitem(last=False)
            state = _LiteTurn()
            self._memory[turn_id] = state
        if state is not None:
            self._memory.move_to_end(turn_id)
        return state

    def _write_broken_mark(self, turn_id: str) -> None:
        key = self._key(turn_id)
        pipe = self._client().pipeline()
        # Delete the list and leave a sentinel in its place, in the same
        # transaction: a later append can never turn a hole into a replay.
        pipe.delete(key)
        pipe.rpush(key, json.dumps(_BROKEN_ENTRY))
        pipe.expire(key, int(self._ttl))
        pipe.execute()

    def _queue_pending_mark(self, turn_id: str) -> None:
        now = time.monotonic()
        with self._lock:
            self._prune_tracking_locked(now)
            self._pending_marks[turn_id] = now + self._ttl
            self._pending_marks.move_to_end(turn_id)
            while len(self._pending_marks) > self._max_broken:
                _tid, expires = self._pending_marks.popitem(last=False)
                self._overflow_marks[_tid] = expires
            thread = self._retry_thread
            if thread is None or not thread.is_alive():
                self._retry_thread = threading.Thread(
                    target=self._retry_marks, name="turnbuf-retry", daemon=True,
                )
                self._retry_thread.start()

    def _retry_marks(self) -> None:
        delay = BROKEN_RETRY_SECONDS
        while True:
            with self._lock:
                self._prune_tracking_locked(time.monotonic())
                pending = (
                    list(self._pending_marks)
                    + list(self._overflow_marks)
                )
            if not pending:
                with self._lock:
                    if not self._pending_marks and not self._overflow_marks:
                        if self._retry_thread is threading.current_thread():
                            self._retry_thread = None
                        return
                continue
            landed = False
            for tid in pending:
                try:
                    self._write_broken_mark(tid)
                except Exception:  # noqa: BLE001 - retry off the live path
                    pass
                else:
                    landed = True
                    with self._lock:
                        self._pending_marks.pop(tid, None)
                        self._overflow_marks.pop(tid, None)
            delay = (
                BROKEN_RETRY_SECONDS if landed
                else min(delay * 2, BROKEN_RETRY_MAX_SECONDS)
            )
            self._retry_event.wait(timeout=delay)
            self._retry_event.clear()

    def _mark_broken(self, turn_id: str) -> None:
        self._record_broken(turn_id)
        if self._lite:
            with self._lock:
                state = self._live_state_locked(turn_id, create=True)
                if state is not None:
                    state.broken = True
                    state.expires_at = time.monotonic() + self._ttl
            return
        try:
            self._write_broken_mark(turn_id)
        except Exception:  # noqa: BLE001 - the read still fails closed
            logger.warning("Turn buffer broken mark failed", exc_info=True)
            self._queue_pending_mark(turn_id)

    def _store(self, turn_id: str, blobs: List[Tuple[int, str]]) -> None:
        if self._lite:
            with self._lock:
                state = self._live_state_locked(turn_id, create=True)
                if state is None or state.broken:
                    return
                state.entries.extend(blobs)
                if len(state.entries) > self._max_frames:
                    drop = len(state.entries) - self._max_frames
                    del state.entries[:drop]
                state.expires_at = time.monotonic() + self._ttl
                active = self._active.get(turn_id)
                if active is not None:
                    self._active[turn_id] = (
                        active[0], state.expires_at,
                    )
                    self._active.move_to_end(turn_id)
            return
        client = self._client()
        key = self._key(turn_id)
        pipe = client.pipeline()
        for seq, blob in blobs:
            pipe.rpush(key, json.dumps({"seq": seq, "blob": blob}))
        pipe.ltrim(key, -self._max_frames, -1)
        pipe.expire(key, int(self._ttl))
        pipe.expire(self._active_key(turn_id), int(self._ttl))
        pipe.execute()

    def _load(self, turn_id: str) -> Optional[List[Tuple[int, str]]]:
        if not turn_id or self._is_broken(turn_id):
            return None
        if self._lite:
            with self._lock:
                state = self._live_state_locked(turn_id, create=False)
                if state is None or state.broken:
                    return None
                return list(state.entries)
        try:
            raw = self._client().lrange(self._key(turn_id), 0, -1)
        except Exception:  # noqa: BLE001 - a read error denies the replay
            logger.warning("Turn buffer read failed", exc_info=True)
            return None
        if not raw:
            # A missing or expired key is not an empty replay.
            return None
        entries: List[Tuple[int, str]] = []
        for item in raw:
            try:
                stored = json.loads(_text(item))
                if stored.get("broken"):
                    return None
                entries.append((int(stored["seq"]), stored["blob"]))
            except (TypeError, ValueError, KeyError):
                return None
        return entries

    def _client(self) -> Any:
        from django.core.cache import cache

        return cache.client.get_client(write=True)

    @staticmethod
    def _key(turn_id: str) -> str:
        return f"{KEY_PREFIX}{turn_id}"


def _text(value: Any) -> str:
    return value.decode("utf-8") if isinstance(value, bytes) else str(value)


_DEFAULT: Optional[TurnBuffer] = None


def get_turn_buffer() -> TurnBuffer:
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = TurnBuffer()
    return _DEFAULT


def reset_turn_buffers() -> None:
    """Test helper: forget the singleton and every in-process buffer."""
    global _DEFAULT
    if _DEFAULT is not None:
        _DEFAULT.reset()
    _DEFAULT = None


def get_active_part(turn_id: Any) -> Optional[Dict[str, str]]:
    """The part open for ``turn_id`` now, or ``None`` when unknown/unreadable."""
    return get_turn_buffer().read_active_part(turn_id)


def append_out_of_run(
    room_id: Any, frames: List[Dict[str, Any]], room: Any = None,
) -> bool:
    """Buffer an out-of-run writer's frames; one key read only when needed."""
    if room_id is None or not frames:
        return False
    buffer = get_turn_buffer()
    room = room if room is not None else _load_room(room_id)
    ok = True
    for frame in frames:
        turn_id = str((frame or {}).get("turn_id") or "")
        if not turn_id:
            continue
        ok = buffer.append_sync([frame], turn_id=turn_id, room=room) and ok
    return ok
