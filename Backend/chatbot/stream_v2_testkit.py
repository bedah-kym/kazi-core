"""Shared v2 stream test kit (217a-2b-0).

The :class:`StreamV2TestCase` base and its helpers, lifted out of
``test_stream_v2.py`` so later 2b PRs drive the real consumer the same way.
It adds a gated channel layer, a pinned clock, and ``cancel_while`` for the
cancels and stalls a won ending must survive.
"""

from __future__ import annotations

import asyncio
import json
import re
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync, sync_to_async
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TransactionTestCase, override_settings

import chatbot.routing
from chatbot.models import Chatroom, Member, Message
from chatbot.stream_schema import validate_frame
from chatbot.turn_runner import TurnRunner
from orchestration import agent_loop, turn_leases
from orchestration.models import Turn


def _reset_run_seqs():
    """Clear the per-run seq map; a no-op on a tree that does not have it."""
    try:
        from orchestration.stream_seq import reset_run_seqs
    except Exception:
        return
    reset_run_seqs()


TURN_FRAME_TYPES = {
    "turn.started", "turn.resumed", "part.started", "text.delta", "part.ended",
    "notice", "turn.paused", "turn.completed", "turn.failed", "turn.cancelled",
    "turn.superseded", "turn.expired", "tool.started", "tool.result",
    "approval.requested", "approval.resolved",
}
TERMINAL_TYPES = {
    "turn.completed", "turn.failed", "turn.cancelled", "turn.superseded",
    "turn.expired",
}
_DEFAULT_ROOM = object()
_UNRECORDED_PAUSE_NOTICE = (
    "\n\nI couldn't save this turn's pause safely, so I stopped here. Send a "
    "new message to continue."
)
_DECLINED_ALREADY_ANSWERED = (
    "That approval had already ended, so nothing changed."
)

_ID_KEYS = {"id", "parent_id", "turn_id", "step_id", "approval_id", "short_id"}
_ISO = re.compile(r"\d{4}-\d{2}-\d{2}T[0-9:.]+")
_UUID = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
)
_TURN_STEP = re.compile(r"turn_\d+")
_APPROVAL = re.compile(r"\(approval id [0-9a-f]{8}\)")


def normalise(value, key=None):
    """Replace volatile ids and timestamps, keeping order and every key."""
    if key in _ID_KEYS:
        return None if value is None else "<id>"
    if key == "timestamp":
        return "<timestamp>"
    if isinstance(value, dict):
        return {k: normalise(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [normalise(item) for item in value]
    if isinstance(value, str):
        text = _APPROVAL.sub("(approval id <id>)", value)
        text = _TURN_STEP.sub("turn_<id>", text)
        text = _UUID.sub("<uuid>", text)
        text = _ISO.sub("<timestamp>", text)
        return text
    return value


def _is_presence(frame):
    """A presence frame in v1 shape (``command``) or v2 shape (``type``)."""
    names = {"presence", "presence_snapshot"}
    return frame.get("command") in names or frame.get("type") in names


def _text(text):
    return {"type": "text", "text": text}


def _tool(call_id, name, tool_input):
    return {"type": "tool_use", "id": call_id, "name": name, "input": tool_input}


def _response(blocks, stop_reason="end_turn", usage=None):
    return {
        "content": blocks,
        "stop_reason": stop_reason,
        "usage": usage or {"input_tokens": 10, "output_tokens": 5},
    }


def stream_events(response, piece_size=5):
    """The events ``stream_message`` yields for ``response``, its result last."""
    events = []
    for block in response["content"]:
        if block["type"] == "text":
            text = block["text"]
            events.extend(
                {"type": "text", "text": text[at:at + piece_size]}
                for at in range(0, len(text), piece_size)
            )
        elif block["type"] == "tool_use":
            events.append({
                "type": "tool_use_start", "id": block["id"], "name": block["name"],
            })
            events.append({
                "type": "tool_use_input", "id": block["id"],
                "partial_json": json.dumps(block["input"]),
            })
        elif block["type"] == "server_tool_use":
            # The provider runs this one itself, so the client announces no start.
            events.append({
                "type": "tool_use_input", "id": block["id"],
                "partial_json": json.dumps(block["input"]),
            })
    events.append({"id": "msg", **response, "type": "message_done"})
    return events


class _FakeLLM:
    def __init__(self):
        self.calls = []
        self._responses = []
        self.before_call = None
        self.between = None
        self.piece_size = 5

    def queue(self, *responses):
        self._responses.extend(responses)
        return self

    def default_provider(self, *args, **kwargs):
        return "deepseek"

    def record_work_tokens(self, *args, **kwargs):
        return None

    async def check_hourly_quota(self, *args, **kwargs):
        return None

    async def create_message(self, **kwargs):
        snapshot = dict(kwargs)
        snapshot["messages"] = list(kwargs.get("messages") or [])
        self.calls.append(snapshot)
        if self.before_call is not None:
            await self.before_call(len(self.calls))
        response = self._responses.pop(0) if self._responses else _response(
            [_text("ok")],
        )
        return await response() if callable(response) else response

    async def stream_message(self, **kwargs):
        """The same response, written a piece at a time.

        ``between`` runs before each event with its index, so a test can stop,
        stall or break the stream at an exact point.
        """
        response = await self.create_message(**kwargs)
        for index, event in enumerate(stream_events(response, self.piece_size)):
            if self.between is not None:
                await self.between(index, event)
            yield event


class _ForceUser:
    def __init__(self, inner, user):
        self.inner = inner
        self.user = user

    async def __call__(self, scope, receive, send):
        scope = dict(scope)
        scope["user"] = self.user
        return await self.inner(scope, receive, send)


@override_settings(
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
    TURN_QUEUE_MAX=3,
    TURN_CANCEL_POLL_SECONDS=1,
    CONSENT_SKEW_SECONDS=0,
    KAZI_STREAM_V2=True,
)
class StreamV2TestCase(TransactionTestCase):
    validate_v2_frames = False

    def _check_v2_frames(self, frames):
        if not self.validate_v2_frames:
            return
        for frame in frames:
            if frame.get("v") == 2:
                errors = validate_frame(frame)
                if errors:
                    raise AssertionError(
                        "testkit captured a v2 frame that failed its schema: "
                        f"{'; '.join(errors)}: {frame!r}",
                    )

    def setUp(self):
        super().setUp()
        cache.clear()
        turn_leases._LIVE_TURNS.clear()
        turn_leases._FENCED_TURNS.clear()
        turn_leases._LAST_RENEWAL.clear()
        turn_leases._CANCELLED_TURNS.clear()
        agent_loop._circuit_state.clear()
        _reset_run_seqs()
        self.addCleanup(cache.clear)
        self.addCleanup(turn_leases._LIVE_TURNS.clear)
        self.addCleanup(turn_leases._FENCED_TURNS.clear)
        self.addCleanup(turn_leases._LAST_RENEWAL.clear)
        self.addCleanup(turn_leases._CANCELLED_TURNS.clear)
        self.addCleanup(agent_loop._circuit_state.clear)
        self.addCleanup(_reset_run_seqs)

        import chatbot.turn_runner as runner_mod

        self.addCleanup(
            setattr, runner_mod, "_DEFAULT_RUNNER", runner_mod._DEFAULT_RUNNER,
        )
        runner_mod._DEFAULT_RUNNER = TurnRunner()
        self.runner = runner_mod._DEFAULT_RUNNER

        User = get_user_model()
        self.user = User.objects.create_user(
            username="v2-owner", password="pw",  # nosec B106 — fake test credential
        )
        self.other = User.objects.create_user(
            username="v2-other", password="pw",  # nosec B106 — fake test credential
        )
        self.member = Member.objects.select_related("User").get(User=self.user)
        self.other_member = Member.objects.select_related("User").get(
            User=self.other,
        )
        self.room = Chatroom.objects.get(participants=self.member)
        self.communicators = []

        self.llm = _FakeLLM()
        self._patches = [
            patch("orchestration.agent_loop.get_llm_client", return_value=self.llm),
            patch(
                "orchestration.agent_loop._resolve_persona",
                new=AsyncMock(return_value=None),
            ),
            patch("orchestration.agent_loop.enforce_agent_caps", return_value=True),
            patch("orchestration.agent_loop._search_backend_available", return_value=False),
            patch("orchestration.agent_loop.execute_tool", new_callable=AsyncMock),
            patch("orchestration.agent_loop.preview_tool", new_callable=AsyncMock),
            patch(
                "orchestration.shell.environment.get_shell_environment",
                new=AsyncMock(return_value={}),
            ),
        ]
        started = [p.start() for p in self._patches]
        self.addCleanup(lambda: [p.stop() for p in self._patches])
        started[4].return_value = {"status": "success", "data": {"ok": True}}
        started[5].return_value = None
        self.execute_tool = started[4]

    def _run(self, coro):
        async def _await():
            try:
                return await coro
            finally:
                for comm in self.communicators:
                    try:
                        await comm.disconnect()
                    except BaseException:
                        pass
                self.communicators.clear()
                await turn_leases.stop_heartbeat()
                turn_leases._LIVE_TURNS.clear()
                turn_leases._FENCED_TURNS.clear()
                turn_leases._LAST_RENEWAL.clear()
                turn_leases._CANCELLED_TURNS.clear()
                _reset_run_seqs()

        return async_to_sync(_await)()

    async def _connect(self, user=None, *, hello=False, subprotocols=None,
                       room=None):
        user = user or self.user
        room = room or self.room
        app = _ForceUser(
            URLRouter(chatbot.routing.websocket_urlpatterns), user,
        )
        if subprotocols is not None:
            comm = WebsocketCommunicator(
                app, f"/ws/chat/{room.id}/", subprotocols=subprotocols,
            )
        else:
            comm = WebsocketCommunicator(app, f"/ws/chat/{room.id}/")
        connected, chosen = await comm.connect()
        self.assertTrue(connected)
        self.communicators.append(comm)
        if hello:
            await comm.send_json_to({"type": "hello", "protocols": [2, 1]})
        initial = await self._wait_for_ready(comm, want_ready=hello)
        setattr(comm, "_v2_initial", initial)
        setattr(comm, "_room_id", room.id)
        return comm, chosen

    async def _wait_for_ready(self, comm, *, want_ready=False):
        """Read the connect-time frames so later drains start clean.

        ``receive_json_from`` cancels the application task when it times out,
        so this only reads frames already queued, like the ending tests do.
        """
        frames = []
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 3
        while loop.time() < deadline:
            await comm.receive_nothing(timeout=0.05)
            while not comm.output_queue.empty():
                frame = await comm.receive_json_from(timeout=1)
                self._check_v2_frames([frame])
                if _is_presence(frame):
                    if not want_ready:
                        return frames
                    continue
                frames.append(frame)
                if frame.get("type") == "session.ready":
                    return frames
            await asyncio.sleep(0.01)
        return frames

    async def _send(self, comm, text, user=None):
        user = user or self.user
        await comm.send_json_to({
            "command": "new_message",
            "from": user.username,
            "message": text,
            "chatid": str(comm._room_id),
        })

    async def _wait_for(self, predicate, timeout=8.0):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            if await sync_to_async(predicate)():
                return True
            await asyncio.sleep(0.02)
        return False

    async def _drain(self, comm, *, done=None, quiet=0.05, timeout=8.0):
        """Read queued frames until ``done`` holds or the queue settles.

        Tests call this after ``runner.drain``; a writer outside the run can
        land a frame a tick later, so the default waits for the queue to stay
        empty while the optional ``done`` predicate waits on the real
        condition with a timeout.
        """
        frames = []
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            await comm.receive_nothing(timeout=quiet)
            while not comm.output_queue.empty():
                frame = await comm.receive_json_from(timeout=1)
                self._check_v2_frames([frame])
                if _is_presence(frame):
                    continue
                frames.append(frame)
            if done is not None:
                if done(frames):
                    # One settle pass after the condition so a late duplicate
                    # terminal can still fail the "exactly one" assertion.
                    await comm.receive_nothing(timeout=quiet)
                    while not comm.output_queue.empty():
                        frame = await comm.receive_json_from(timeout=1)
                        self._check_v2_frames([frame])
                        if _is_presence(frame):
                            continue
                        frames.append(frame)
                    return frames
            elif comm.output_queue.empty():
                await asyncio.sleep(quiet)
                if comm.output_queue.empty():
                    return frames
        return frames

    async def _wait_for_socket(self, comm, predicate, timeout=3.0):
        """Wait for a queued socket frame matching ``predicate``, unread."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            for item in list(comm.output_queue._queue):
                text = item.get("text") if isinstance(item, dict) else None
                if not text:
                    continue
                try:
                    frame = json.loads(text)
                except (TypeError, ValueError):
                    continue
                if predicate(frame):
                    return True
            await asyncio.sleep(0.01)
        return False

    @staticmethod
    def _turn_frames(frames, *, turn_id=None, types=None):
        selected = []
        for frame in frames:
            if frame.get("type") not in TURN_FRAME_TYPES:
                continue
            if turn_id is not None and frame.get("turn_id") != str(turn_id):
                continue
            if types is not None and frame.get("type") not in types:
                continue
            selected.append(frame)
        return selected

    @staticmethod
    def _assert_contiguous(test, frames):
        seqs = [frame["seq"] for frame in frames]
        test.assertEqual(seqs, list(range(len(seqs))), seqs)

    def _create_turn(self, state, *, user=None, room=_DEFAULT_ROOM, **extra):
        if room is _DEFAULT_ROOM:
            room = self.room
        return Turn.objects.create(
            room=room,
            user=user or self.user,
            state=state,
            **extra,
        )

    def _turn_reply_texts(self, turn_id):
        from chatbot.history import decrypt_stored

        texts = []
        for message in Message.objects.filter(
            turn_id=turn_id, member__User__username="kazi",
        ):
            content, _payload = decrypt_stored(self.room, message)
            texts.append(content)
        return texts

    def _kazi_texts(self):
        from chatbot.history import decrypt_stored

        texts = []
        for message in Message.objects.filter(member__User__username="kazi").order_by("id"):
            content, _payload = decrypt_stored(self.room, message)
            texts.append(content)
        return texts


# --- test kit extensions (217a-2b-0) -------------------------------------


class GatedLayer:
    """Wrap a channel layer so a test can gate one group send.

    ``started`` is set when the gate is reached; it is what :func:`cancel_while`
    awaits. A ``block`` gate waits for ``release``, a ``stall`` gate never
    finishes (so the bounded sender drops it), and a ``raise`` gate raises.
    Gate on the Nth matching send, or on a send whose v2 frames include
    ``contains_type``.
    """

    def __init__(self, inner):
        self.inner = inner
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.mode = "block"
        self.nth = None
        self.contains_type = None
        self.error = RuntimeError("gated send failed")
        self.matches = 0
        self.stall_seconds = 2.0

    def gate(
        self, *, nth=None, contains_type=None, mode="block",
        stall_seconds=2.0,
    ):
        self.nth = nth
        self.contains_type = contains_type
        self.mode = mode
        self.stall_seconds = stall_seconds
        self.matches = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        return self

    @staticmethod
    def _frames(message):
        frames = message.get("frames")
        if frames is None:
            frame = message.get("frame")
            frames = [frame] if frame else []
        return list(frames) + list(message.get("v2") or [])

    def _should_gate(self, message):
        if self.contains_type is not None:
            types = {
                frame.get("type") for frame in self._frames(message) if frame
            }
            if self.contains_type not in types:
                return False
        self.matches += 1
        if self.nth is not None and self.matches != self.nth:
            return False
        return True

    async def group_send(self, group, message):
        if self._should_gate(message):
            self.started.set()
            if self.mode == "stall":
                await asyncio.sleep(self.stall_seconds)
            elif self.mode == "raise":
                raise self.error
            else:
                await self.release.wait()
        return await self.inner.group_send(group, message)

    def __getattr__(self, name):
        return getattr(self.inner, name)


class PinnedClock:
    """A clock a test can hold still and step, for code that buffers on time."""

    def __init__(self, start=0.0):
        self.now = float(start)

    def time(self):
        return self.now

    def monotonic(self):
        return self.now

    def advance(self, seconds):
        self.now += float(seconds)
        return self.now

    def patcher(self, module):
        from unittest.mock import patch

        return patch.object(module, "time", self)


async def cancel_while(task, gate, release=None, *, timeout=10.0):
    """Cancel ``task`` the moment ``gate`` fires, then let it finish.

    ``gate`` is an ``asyncio.Event`` (or anything with ``await``). After the
    cancel, ``release`` (an Event) is set when given, so a send blocked at the
    gate can finish; the task is then awaited so the caller can assert what
    reached the socket. Every wait is bounded and fails loudly; a task that
    crashes for another reason is re-raised so the test fails.
    """
    try:
        await asyncio.wait_for(gate.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        raise AssertionError(
            f"cancel_while: gate not reached within {timeout}s",
        ) from None
    if not task.done():
        task.cancel()
    if release is not None:
        release.set()
    _, pending = await asyncio.wait({task}, timeout=timeout)
    if pending:
        raise AssertionError(
            f"cancel_while: task did not finish within {timeout}s",
        )
    if not task.cancelled():
        task.result()


cancel_while_sending = cancel_while
