"""217a-2a: the v2 turn stream, driven through the real consumer.

Every test opens a ``WebsocketCommunicator`` against the real routing, consumer,
runner, coordinator and Turn rows; only the model and the side-effect seams are
faked. A v2 socket negotiates first (hello or the kazi.v2 subprotocol) and then
reads typed frames with a turn id and a contiguous seq.
"""
from __future__ import annotations

import asyncio
import json
import re
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync, sync_to_async
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

import chatbot.routing
from chatbot.models import Chatroom, Member, Message
from chatbot.turn_runner import TurnRunner
from orchestration import agent_loop, turn_leases
from orchestration.models import Turn
from orchestration.turns import expire_all_queued_for_key, reap_turn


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
    "turn.superseded", "turn.expired",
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


class _FakeLLM:
    def __init__(self):
        self.calls = []
        self._responses = []
        self.before_call = None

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
                if frame.get("command") in {"presence", "presence_snapshot"}:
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
                if frame.get("command") in {"presence", "presence_snapshot"}:
                    continue
                frames.append(frame)
            if done is not None:
                if done(frames):
                    # One settle pass after the condition so a late duplicate
                    # terminal can still fail the "exactly one" assertion.
                    await comm.receive_nothing(timeout=quiet)
                    while not comm.output_queue.empty():
                        frame = await comm.receive_json_from(timeout=1)
                        if frame.get("command") in {
                            "presence", "presence_snapshot",
                        }:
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
        for message in Message.objects.filter(member__User__username="kazi"):
            content, _payload = decrypt_stored(self.room, message)
            texts.append(content)
        return texts

    # --- negotiation -----------------------------------------------------

    def test_hello_chooses_v2_and_answers_session_ready(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            return getattr(comm, "_v2_initial", []) + await self._drain(comm)

        frames = self._run(scenario())
        ready = [f for f in frames if f.get("type") == "session.ready"]
        self.assertEqual(len(ready), 1)
        self.assertEqual(ready[0]["protocol"], 2)
        self.assertFalse(ready[0]["resumable"])

    def test_a_subprotocol_offer_is_answered_with_kazi_v2(self):
        async def scenario():
            comm, chosen = await self._connect(
                subprotocols=["kazi.v2", "kazi.v1"],
            )
            return chosen, getattr(comm, "_v2_initial", []) + await self._drain(comm)

        chosen, frames = self._run(scenario())
        self.assertEqual(chosen, "kazi.v2")
        ready = [f for f in frames if f.get("type") == "session.ready"]
        self.assertEqual([f["protocol"] for f in ready], [2])

    @override_settings(KAZI_STREAM_V2=False)
    def test_the_kill_switch_off_forces_v1_for_hello_and_subprotocol(self):
        async def scenario():
            comm, chosen = await self._connect(
                subprotocols=["kazi.v2", "kazi.v1"],
            )
            offered = getattr(comm, "_v2_initial", [])
            await comm.send_json_to({"type": "hello", "protocols": [2, 1]})
            frames = await self._drain(comm)
            return chosen, offered + frames

        chosen, frames = self._run(scenario())
        self.assertEqual(chosen, "kazi.v1")
        ready = [f for f in frames if f.get("type") == "session.ready"]
        self.assertEqual([f["protocol"] for f in ready], [1])
        self.assertFalse(any(f.get("v") == 2 and f.get("turn_id") for f in frames))

    # --- seq -------------------------------------------------------------

    def test_a_plain_turn_has_a_turn_id_and_contiguous_seq(self):
        self.llm.queue(_response([_text("Hi there.")]))

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi hello")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="completed").exists(),
            ))
            await self.runner.drain(timeout=15)
            return await self._drain(comm)

        frames = self._run(scenario())
        turn = Turn.objects.get(state="completed")
        turn_frames = self._turn_frames(frames, turn_id=turn.pk)
        self.assertTrue(turn_frames, "no v2 turn frames")
        self.assertEqual(turn_frames[0]["type"], "turn.started")
        self.assertEqual(turn_frames[0]["seq"], 0)
        self._assert_contiguous(self, turn_frames)
        terminals = [f for f in turn_frames if f["type"] in TERMINAL_TYPES]
        self.assertEqual([f["type"] for f in terminals], ["turn.completed"])
        self.assertEqual(turn_frames[-1]["type"], "turn.completed")
        saved = Message.objects.filter(
            turn_id=turn.pk, member__User__username="kazi",
        ).order_by("-timestamp").first()
        self.assertIsNotNone(saved)
        self.assertEqual(terminals[0]["final_message_id"], saved.id)

    def test_seq_and_turn_id_continue_across_an_approval_pause_and_yes(self):
        self.llm.queue(
            _response(
                [
                    _text("Let me send that email now."),
                    _tool("c1", "send_email", {"to": "a@b.c", "body": "hi"}),
                ],
                stop_reason="tool_use",
            ),
            _response([_text("Sent.")]),
        )

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi send it")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="paused").exists(),
            ))
            await self.runner.drain(timeout=15)
            paused = await sync_to_async(
                lambda: Turn.objects.get(state="paused")
            )()
            before = await self._drain(comm)
            await self._send(comm, "@kazi yes")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    pk=paused.pk, state="completed",
                ).exists(),
            ))
            await self.runner.drain(timeout=15)
            after = await self._drain(comm)
            return paused, before + after

        paused, frames = self._run(scenario())
        turn_frames = self._turn_frames(frames, turn_id=paused.pk)
        self.assertTrue(turn_frames, "no v2 turn frames")
        self.assertEqual(turn_frames[0]["type"], "turn.started")
        self._assert_contiguous(self, turn_frames)
        paused_frame = [f for f in turn_frames if f["type"] == "turn.paused"]
        self.assertEqual(len(paused_frame), 1)
        resumed = [f for f in turn_frames if f["type"] == "turn.resumed"]
        self.assertEqual(len(resumed), 1)
        self.assertEqual(resumed[0]["seq"], paused_frame[0]["seq"] + 1)
        self.assertEqual(paused.stream_seq, paused_frame[0]["seq"])
        terminals = [f for f in turn_frames if f["type"] in TERMINAL_TYPES]
        self.assertEqual([f["type"] for f in terminals], ["turn.completed"])
        # The "yes" placeholder is superseded exactly once. It never sent a
        # frame, so its only frame is its terminal at seq 0 (contract, seq
        # rules); a 1 would read as a lost frame 0.
        superseded = self._turn_frames(frames, types={"turn.superseded"})
        self.assertEqual(len(superseded), 1)
        self.assertEqual(superseded[0]["by_turn_id"], str(paused.pk))
        self.assertEqual(superseded[0]["seq"], 0)
        self.assertEqual(
            self._turn_frames(frames, turn_id=superseded[0]["turn_id"]),
            superseded,
        )
        part_ids = [
            f["part_id"] for f in turn_frames if f["type"] == "part.started"
        ]
        self.assertEqual(len(part_ids), len(set(part_ids)), part_ids)

    # --- terminal writers ------------------------------------------------

    def test_the_runner_completes_a_turn_with_one_terminal_frame(self):
        self.llm.queue(_response([_text("Done.")]))

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi hello")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="completed").exists(),
            ))
            await self.runner.drain(timeout=15)
            return await self._drain(comm)

        frames = self._run(scenario())
        terminals = self._turn_frames(frames, types=TERMINAL_TYPES)
        self.assertEqual([f["type"] for f in terminals], ["turn.completed"])

    def test_a_loop_error_ends_failed_with_one_terminal_frame(self):
        async def failing_loop(**kwargs):
            raise RuntimeError("boom")
            yield  # noqa: unreachable — keeps this an async generator

        async def scenario():
            comm, _ = await self._connect(hello=True)
            with patch(
                "orchestration.coordinator.run_agent_loop", new=failing_loop,
            ):
                await self._send(comm, "@kazi hello")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="failed").exists(),
                ))
                await self.runner.drain(timeout=15)
            return await self._drain(comm)

        frames = self._run(scenario())
        terminals = self._turn_frames(frames, types=TERMINAL_TYPES)
        self.assertEqual([f["type"] for f in terminals], ["turn.failed"])
        turn = Turn.objects.get(state="failed")
        turn_frames = self._turn_frames(frames, turn_id=turn.pk)
        self._assert_contiguous(self, turn_frames)

    def test_a_stop_ends_cancelled_with_one_terminal_frame(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def before(n):
            if n == 1:
                entered.set()
                await release.wait()

        self.llm.before_call = before
        self.llm.queue(_response(
            [_tool("s1", "get_weather", {"city": "Paris"})],
            stop_reason="tool_use",
        ))

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi hello")
            await asyncio.wait_for(entered.wait(), timeout=5)
            turn = await sync_to_async(lambda: Turn.objects.get(state="running"))()
            await self._send(comm, "@kazi stop")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    pk=turn.pk, cancel_requested_at__isnull=False,
                ).exists(),
            ))
            release.set()
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    pk=turn.pk, state="cancelled",
                ).exists(),
            ))
            await self.runner.drain(timeout=15)
            return turn, await self._drain(comm)

        turn, frames = self._run(scenario())
        cancelled = self._turn_frames(
            frames, turn_id=turn.pk, types={"turn.cancelled"},
        )
        self.assertEqual(len(cancelled), 1)

    def test_the_reaper_ends_a_turn_with_one_terminal_frame(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            stale = await sync_to_async(self._create_turn)(
                "running",
                lease_expires_at=timezone.now() - timedelta(seconds=5),
                owner_id="dead:1:boot",
                version=1,
            )
            await sync_to_async(reap_turn)(stale, require_lapsed=True)
            frames = await self._drain(comm)
            return stale, frames

        stale, frames = self._run(scenario())
        failed = self._turn_frames(
            frames, turn_id=stale.pk, types={"turn.failed"},
        )
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["reason_code"], "lease_lost")

    def test_a_queued_turn_expiry_emits_one_terminal_frame(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            queued = await sync_to_async(self._create_turn)("queued")
            await sync_to_async(expire_all_queued_for_key)(
                self.room.id, self.user.id, reason="restart",
            )
            frames = await self._drain(comm)
            return queued, frames

        queued, frames = self._run(scenario())
        expired = self._turn_frames(
            frames, turn_id=queued.pk, types={"turn.expired"},
        )
        self.assertEqual(len(expired), 1)
        self.assertEqual(expired[0]["reason"], "restart")

    def test_reset_cancelling_a_pause_emits_one_terminal_frame(self):
        self.llm.queue(
            _response(
                [_tool("r1", "send_email", {"to": "a@b.c", "body": "hi"})],
                stop_reason="tool_use",
            ),
        )

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi send it")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="paused").exists(),
            ))
            await self.runner.drain(timeout=15)
            paused = await sync_to_async(
                lambda: Turn.objects.get(state="paused")
            )()
            await self._drain(comm)
            await self._send(comm, "@kazi reset")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    pk=paused.pk, state="cancelled",
                ).exists(),
            ))
            await self.runner.drain(timeout=15)
            return paused, await self._drain(comm)

        paused, frames = self._run(scenario())
        cancelled = self._turn_frames(
            frames, turn_id=paused.pk, types={"turn.cancelled"},
        )
        self.assertEqual(len(cancelled), 1)
        self.assertEqual(cancelled[0]["reason"], "reset")

    def test_a_forced_group_send_failure_never_hangs_the_turn(self):
        from channels.layers import get_channel_layer

        layer = get_channel_layer()

        async def failing_group_send(channel, message):
            raise RuntimeError("stream down")

        self.llm.queue(_response([_text("Still saved.")]))

        async def scenario():
            comm, _ = await self._connect(hello=True)
            # Only the frames fail; the loop and the turn do not.
            with patch.object(layer, "group_send", new=failing_group_send):
                await self._send(comm, "@kazi hello")
                ended = await self._wait_for(
                    lambda: Turn.objects.filter(
                        state__in=("completed", "failed", "cancelled"),
                    ).exists()
                    and not Turn.objects.filter(
                        state__in=("running", "committing"),
                    ).exists(),
                )
            return ended, await sync_to_async(
                lambda: Turn.objects.order_by("created_at").last()
            )()

        ended, turn = self._run(scenario())
        self.assertTrue(ended)
        self.assertEqual(turn.state, "completed")
        self.assertEqual(self._turn_reply_texts(turn.pk), ["Still saved."])

    # --- turn.cancel -----------------------------------------------------

    def test_turn_cancel_is_refused_for_another_rooms_turn(self):
        other_room = Chatroom.objects.create()
        other_room.participants.add(self.member)

        async def scenario():
            comm, _ = await self._connect(hello=True)
            foreign = await sync_to_async(self._create_turn)(
                "queued", room=other_room,
            )
            await comm.send_json_to({
                "type": "turn.cancel", "turn_id": str(foreign.pk),
            })
            return foreign, await self._drain(comm)

        foreign, frames = self._run(scenario())
        errors = [f for f in frames if f.get("type") == "error"]
        self.assertTrue(errors, "no refusal frame")
        self.assertEqual(errors[0]["code"], "cancel_denied")
        self.assertEqual(errors[0]["message"], "That turn cannot be cancelled.")
        self.assertEqual(errors[0]["turn_id"], str(foreign.pk))
        self.assertTrue(Turn.objects.filter(state="queued").exists())

    def test_turn_cancel_is_refused_for_a_non_owner(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            foreign = await sync_to_async(self._create_turn)(
                "queued", user=self.other,
            )
            await comm.send_json_to({
                "type": "turn.cancel", "turn_id": str(foreign.pk),
            })
            return foreign, await self._drain(comm)

        foreign, frames = self._run(scenario())
        errors = [f for f in frames if f.get("type") == "error"]
        self.assertTrue(errors, "no refusal frame")
        self.assertEqual(errors[0]["code"], "cancel_denied")
        self.assertEqual(errors[0]["message"], "That turn cannot be cancelled.")
        self.assertEqual(errors[0]["turn_id"], str(foreign.pk))
        self.assertTrue(Turn.objects.filter(state="queued").exists())

    def test_a_missing_turn_is_denied_exactly_like_a_foreign_one(self):
        other_room = Chatroom.objects.create()
        other_room.participants.add(self.member)

        async def scenario():
            comm, _ = await self._connect(hello=True)
            foreign = await sync_to_async(self._create_turn)(
                "queued", room=other_room,
            )
            await comm.send_json_to({
                "type": "turn.cancel", "turn_id": str(foreign.pk),
            })
            foreign_frame = (await self._drain(comm))[0]
            missing_id = "00000000-0000-4000-8000-000000000000"
            await comm.send_json_to({
                "type": "turn.cancel", "turn_id": missing_id,
            })
            missing_frame = (await self._drain(comm))[0]
            return foreign_frame, missing_frame

        foreign_frame, missing_frame = self._run(scenario())
        self.assertEqual(foreign_frame["code"], missing_frame["code"])
        self.assertEqual(foreign_frame["message"], missing_frame["message"])
        self.assertEqual(
            set(foreign_frame) - {"turn_id"},
            set(missing_frame) - {"turn_id"},
        )

    def test_turn_cancel_is_refused_when_the_check_errors(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            # An unparseable id makes the lookup itself raise; the contract
            # says that denies and changes nothing.
            await comm.send_json_to({
                "type": "turn.cancel", "turn_id": "not-a-turn-id",
            })
            return await self._drain(comm)

        frames = self._run(scenario())
        errors = [f for f in frames if f.get("type") == "error"]
        self.assertTrue(errors, "no refusal frame")
        self.assertEqual(errors[0]["code"], "cancel_denied")
        self.assertEqual(errors[0]["message"], "That turn cannot be cancelled.")
        self.assertNotIn("turn_id", errors[0])

    def test_turn_cancel_cancels_a_paused_turn(self):
        self.llm.queue(
            _response(
                [_tool("p1", "send_email", {"to": "a@b.c", "body": "hi"})],
                stop_reason="tool_use",
            ),
        )

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi send it")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="paused").exists(),
            ))
            await self.runner.drain(timeout=15)
            paused = await sync_to_async(
                lambda: Turn.objects.get(state="paused")
            )()
            await self._drain(comm)
            await comm.send_json_to({
                "type": "turn.cancel", "turn_id": str(paused.pk),
            })
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    pk=paused.pk, state="cancelled",
                ).exists(),
            ))
            await self.runner.drain(timeout=15)
            return paused, await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=paused.pk, types={"turn.cancelled"},
                )),
            )

        paused, frames = self._run(scenario())
        cancelled = self._turn_frames(
            frames, turn_id=paused.pk, types={"turn.cancelled"},
        )
        self.assertEqual(len(cancelled), 1)
        from orchestration.models import TurnToolCall

        self.assertTrue(TurnToolCall.objects.filter(
            turn_id=paused.pk, status="declined",
        ).exists())

    def test_turn_cancel_cancels_a_queued_turn(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            queued = await sync_to_async(self._create_turn)("queued")
            await comm.send_json_to({
                "type": "turn.cancel", "turn_id": str(queued.pk),
            })
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    pk=queued.pk, state="cancelled",
                ).exists(),
            ))
            return queued, await self._drain(comm)

        queued, frames = self._run(scenario())
        cancelled = self._turn_frames(
            frames, turn_id=queued.pk, types={"turn.cancelled"},
        )
        self.assertEqual(len(cancelled), 1)

    def test_turn_cancel_stops_a_running_turn(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def before(n):
            if n == 1:
                entered.set()
                await release.wait()

        self.llm.before_call = before
        self.llm.queue(_response(
            [_tool("s2", "get_weather", {"city": "Paris"})],
            stop_reason="tool_use",
        ))

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi hello")
            await asyncio.wait_for(entered.wait(), timeout=5)
            turn = await sync_to_async(lambda: Turn.objects.get(state="running"))()
            await comm.send_json_to({
                "type": "turn.cancel", "turn_id": str(turn.pk),
            })
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    pk=turn.pk, cancel_requested_at__isnull=False,
                ).exists(),
            ))
            release.set()
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    pk=turn.pk, state="cancelled",
                ).exists(),
            ))
            await self.runner.drain(timeout=15)
            return turn, await self._drain(comm)

        turn, frames = self._run(scenario())
        cancelled = self._turn_frames(
            frames, turn_id=turn.pk, types={"turn.cancelled"},
        )
        self.assertEqual(len(cancelled), 1)
        from chatbot.turn_runner import STOP_NOTICE

        self.assertTrue(
            any(STOP_NOTICE in text for text in self._kazi_texts()),
            "turn.cancel on a running turn did not keep the stop notice",
        )

    # --- mixed room and guard -------------------------------------------

    def _expected_v1_plain(self, username, request_text, reply_text):
        return [
            normalise({
                "command": "new_message",
                "message": {
                    "id": 1, "member": username, "content": request_text,
                    "timestamp": "x", "parent_id": None,
                },
            }),
            normalise({"command": "orchestration_step", "event": {
                "step_id": "turn_1", "phase": "planning", "state": "started",
                "message": "Thinking\u2026", "timestamp": "x",
            }}),
            normalise({"command": "orchestration_step", "event": {
                "step_id": "turn_1", "phase": "thinking", "state": "started",
                "message": "Reasoning\u2026", "timestamp": "x",
            }}),
            {"command": "ai_stream", "chunk": reply_text, "is_final": False},
            normalise({"command": "orchestration_step", "event": {
                "step_id": "turn_1", "phase": "done", "state": "completed",
                "message": "Request complete.", "timestamp": "x",
            }}),
            {"command": "ai_stream", "chunk": "", "is_final": True},
            normalise({"command": "ai_message_saved", "message": {
                "id": 2, "member": "kazi", "content": reply_text,
                "timestamp": "x", "parent_id": None,
            }}),
        ]

    def test_a_v1_only_room_is_unchanged_guard(self):
        """Guard: a v1 socket keeps today's frames (passes on main by design)."""
        self.llm.queue(_response([_text("Hi there.")]))

        async def scenario():
            comm, _ = await self._connect(hello=False)
            await self._send(comm, "@kazi hello")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="completed").exists(),
            ))
            await self.runner.drain(timeout=15)
            return await self._drain(comm)

        frames = self._run(scenario())
        self.assertFalse(any(f.get("v") == 2 for f in frames))
        self.assertEqual(
            [normalise(frame) for frame in frames],
            self._expected_v1_plain(self.user.username, "@kazi hello", "Hi there."),
        )

    def _team_room(self):
        from chatbot.kazi_messages import get_kazi_member

        team = Chatroom.objects.create()
        team.participants.add(self.member, self.other_member, get_kazi_member())
        return team

    def test_mixed_team_room_each_socket_gets_its_own_protocol_once(self):
        self.llm.queue(_response([_text("Same.")]), _response([_text("Same.")]))

        async def scenario():
            # A v1-only room is the reference for the v1 socket's frames.
            alone, _ = await self._connect(hello=False)
            await self._send(alone, "@kazi hello", user=self.user)
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="completed").count() == 1,
            ))
            await self.runner.drain(timeout=15)
            alone_frames = await self._drain(alone)
            await alone.disconnect()
            self.communicators.remove(alone)

            team = await sync_to_async(self._team_room)()
            v1, _ = await self._connect(user=self.user, hello=False, room=team)
            v2, _ = await self._connect(user=self.other, hello=True, room=team)
            await self._send(v1, "@kazi hello", user=self.user)
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="completed").count() == 2,
            ))
            await self.runner.drain(timeout=15)
            team_turn = await sync_to_async(
                lambda: Turn.objects.filter(state="completed").order_by(
                    "-created_at",
                ).first()
            )()
            return (
                alone_frames, await self._drain(v1), await self._drain(v2),
                team_turn,
            )

        alone_frames, v1_frames, v2_frames, turn = self._run(scenario())

        # The v1 socket in a mixed room is byte-for-byte the v1-only room.
        self.assertFalse(any(f.get("v") == 2 for f in v1_frames))
        self.assertEqual(
            [normalise(frame) for frame in v1_frames],
            [normalise(frame) for frame in alone_frames],
        )

        # The v2 socket gets only typed frames for the turn, once, contiguous.
        commands = {f.get("command") for f in v2_frames if f.get("command")}
        self.assertFalse(commands & {"ai_stream", "orchestration_step"})
        turn_frames = self._turn_frames(v2_frames, turn_id=turn.pk)
        self._assert_contiguous(self, turn_frames)
        self.assertEqual(
            [f["type"] for f in turn_frames if f["type"] in TERMINAL_TYPES],
            ["turn.completed"],
        )
        self.assertEqual(
            [f["type"] for f in turn_frames if f["type"] == "turn.started"],
            ["turn.started"],
        )
        seen = [(f["type"], f["seq"]) for f in turn_frames]
        self.assertEqual(len(seen), len(set(seen)), "duplicate v2 frame")

    def test_a_turn_with_a_deleted_room_gets_no_terminal_frame(self):
        """Guard: a room-less turn gets no frame, and the writer still ends it."""
        async def scenario():
            comm, _ = await self._connect(hello=True)
            orphan = await sync_to_async(self._create_turn)(
                "running",
                room=None,
                lease_expires_at=timezone.now() - timedelta(seconds=5),
                owner_id="dead:1:boot",
                version=1,
            )
            await sync_to_async(reap_turn)(orphan, require_lapsed=True)
            return orphan, await self._drain(comm)

        orphan, frames = self._run(scenario())
        self.assertEqual(
            self._turn_frames(frames, turn_id=orphan.pk), [],
        )
        orphan.refresh_from_db()
        self.assertEqual(orphan.state, "failed")

    # --- round 2: the missing writers -----------------------------------

    def test_the_shutdown_stop_before_execute_emits_one_terminal(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            turn = await sync_to_async(self._create_turn)("running")
            await self.runner._run_claimed(turn, stop_before_execute=True)
            return turn, await self._drain(comm)

        turn, frames = self._run(scenario())
        failed = self._turn_frames(
            frames, turn_id=turn.pk, types={"turn.failed"},
        )
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["reason_code"], "shutdown")

    def test_the_shutdown_303_path_emits_one_terminal(self):
        from orchestration.turns import TurnRef

        async def scenario():
            comm, _ = await self._connect(hello=True)
            turn = await sync_to_async(self._create_turn)("running")
            ref = TurnRef(
                id=str(turn.pk), version=turn.version, state="running",
            )
            await self.runner._end_still_running(
                ref, end_reason="shutdown", partial=True,
                room_id=turn.room_id,
            )
            return turn, await self._drain(comm)

        turn, frames = self._run(scenario())
        failed = self._turn_frames(
            frames, turn_id=turn.pk, types={"turn.failed"},
        )
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["reason_code"], "shutdown")

    def _linked_message(self, turn, text):
        from chatbot.kazi_messages import encrypt_for_room

        content = encrypt_for_room(self.room, {"content": text})
        message = Message.objects.create(
            member=self.member,
            content=__import__("json").dumps(content),
            timestamp=timezone.now(),
        )
        self.room.chats.add(message)
        Message.objects.filter(pk=message.pk).update(turn_id=str(turn.pk))
        return message

    def test_early_fail_request_missing_emits_one_terminal(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            turn = await sync_to_async(self._create_turn)("running")
            box = {"ref": None}
            await self.runner._execute(turn, box)
            return turn, await self._drain(comm)

        turn, frames = self._run(scenario())
        failed = self._turn_frames(
            frames, turn_id=turn.pk, types={"turn.failed"},
        )
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["reason_code"], "request_missing")

    def test_early_fail_decrypt_failed_emits_one_terminal(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            turn = await sync_to_async(self._create_turn)("running")
            message = await sync_to_async(Message.objects.create)(
                member=self.member,
                content='{"data": "AAAA", "nonce": "AAAA"}',
                timestamp=timezone.now(),
            )
            await sync_to_async(
                Message.objects.filter(pk=message.pk).update
            )(turn_id=str(turn.pk))
            await self.runner._execute(turn, {"ref": None})
            return turn, await self._drain(comm)

        turn, frames = self._run(scenario())
        failed = self._turn_frames(
            frames, turn_id=turn.pk, types={"turn.failed"},
        )
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["reason_code"], "decrypt_failed")

    def test_early_fail_empty_query_emits_one_terminal(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            turn = await sync_to_async(self._create_turn)("running")
            await sync_to_async(self._linked_message)(turn, "")
            await self.runner._execute(turn, {"ref": None})
            return turn, await self._drain(comm)

        turn, frames = self._run(scenario())
        failed = self._turn_frames(
            frames, turn_id=turn.pk, types={"turn.failed"},
        )
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["reason_code"], "empty_query")

    def test_supersede_pause_emits_one_terminal(self):
        from orchestration.turns import supersede_pause

        async def scenario():
            comm, _ = await self._connect(hello=True)
            paused = await sync_to_async(self._create_turn)(
                "paused", pause_kind="approval",
            )
            other = await sync_to_async(self._create_turn)("queued")
            await sync_to_async(supersede_pause)(paused, other.pk)
            return paused, other, await self._drain(comm)

        paused, other, frames = self._run(scenario())
        superseded = self._turn_frames(
            frames, turn_id=paused.pk, types={"turn.superseded"},
        )
        self.assertEqual(len(superseded), 1)
        self.assertEqual(superseded[0]["by_turn_id"], str(other.pk))

    def test_pause_expiry_emits_one_terminal(self):
        from orchestration.turns import get_paused_turn

        async def scenario():
            comm, _ = await self._connect(hello=True)
            paused = await sync_to_async(self._create_turn)(
                "paused", pause_kind="approval",
                pause_expires_at=timezone.now() - timedelta(seconds=5),
            )
            await sync_to_async(get_paused_turn)(self.room.id, self.user.id)
            return paused, await self._drain(comm)

        paused, frames = self._run(scenario())
        expired = self._turn_frames(
            frames, turn_id=paused.pk, types={"turn.expired"},
        )
        self.assertEqual(len(expired), 1)
        self.assertEqual(expired[0]["reason"], "pause_expired")

    def test_a_typed_decline_emits_one_terminal_and_records_the_call(self):
        from orchestration.models import TurnToolCall

        self.llm.queue(_response(
            [_tool("d1", "send_email", {"to": "a@b.c", "body": "hi"})],
            stop_reason="tool_use",
        ))

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi send it")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="paused").exists(),
            ))
            await self.runner.drain(timeout=15)
            paused = await sync_to_async(
                lambda: Turn.objects.get(state="paused")
            )()
            await self._drain(comm)
            await self._send(comm, "@kazi no")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    pk=paused.pk, state="cancelled",
                ).exists(),
            ))
            await self.runner.drain(timeout=15)
            return paused, await self._drain(comm)

        paused, frames = self._run(scenario())
        cancelled = self._turn_frames(
            frames, turn_id=paused.pk, types={"turn.cancelled"},
        )
        self.assertEqual(len(cancelled), 1)
        self.assertEqual(cancelled[0]["reason"], "cancelled")
        self.assertTrue(TurnToolCall.objects.filter(
            turn_id=paused.pk, status="declined",
        ).exists())

    def test_reap_of_a_saved_committing_turn_carries_final_message_id(self):
        from chatbot.kazi_messages import get_kazi_member

        async def scenario():
            comm, _ = await self._connect(hello=True)
            turn = await sync_to_async(self._create_turn)(
                "committing",
                lease_expires_at=timezone.now() - timedelta(seconds=5),
                owner_id="dead:1:boot",
            )
            kazi = await sync_to_async(get_kazi_member)()
            reply = await sync_to_async(Message.objects.create)(
                member=kazi, content="saved reply",
                timestamp=timezone.now(),
            )
            await sync_to_async(Message.objects.filter(pk=reply.pk).update)(
                turn_id=str(turn.pk),
            )
            try:
                await sync_to_async(reap_turn)(turn, require_lapsed=True)
            except Exception as exc:
                self.fail(
                    f"{type(exc).__name__} escaped reap_turn: {exc}"
                )
            return turn, reply, await self._drain(comm)

        turn, reply, frames = self._run(scenario())
        completed = self._turn_frames(
            frames, turn_id=turn.pk, types={"turn.completed"},
        )
        self.assertTrue(completed, "no completed frame")
        self.assertIn("final_message_id", completed[0])
        self.assertEqual(completed[0]["final_message_id"], reply.id)

    def test_a_real_lost_race_sends_only_the_winners_terminal(self):
        """Guard: another writer wins between the consumer's read and CAS."""
        from orchestration import turns as turns_mod
        from orchestration.stream_seq import emit_terminal

        async def scenario():
            comm, _ = await self._connect(hello=True)
            paused = await sync_to_async(self._create_turn)(
                "paused", pause_kind="approval",
            )
            real_atransition = turns_mod.atransition
            triggered = {"n": 0}

            async def racing(turn_id, version, to_state, **kwargs):
                if (
                    triggered["n"] == 0
                    and str(turn_id) == str(paused.pk)
                    and to_state == "cancelled"
                ):
                    triggered["n"] += 1
                    won = await real_atransition(
                        str(paused.pk), version, "cancelled",
                        from_state="paused", end_reason="lease_lost",
                    )
                    if won:
                        await sync_to_async(emit_terminal)(
                            paused.pk, self.room.id, "turn.cancelled",
                            reason="lease_lost", partial=False,
                        )
                return await real_atransition(
                    turn_id, version, to_state, **kwargs,
                )

            with patch.object(turns_mod, "atransition", new=racing):
                await comm.send_json_to({
                    "type": "turn.cancel", "turn_id": str(paused.pk),
                })
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(self._turn_frames(
                        seen, turn_id=paused.pk, types=TERMINAL_TYPES,
                    )),
                )
            return paused, frames

        paused, frames = self._run(scenario())
        terminals = self._turn_frames(
            frames, turn_id=paused.pk, types=TERMINAL_TYPES,
        )
        self.assertEqual(
            [f["type"] for f in terminals], ["turn.cancelled"],
        )
        self.assertEqual(terminals[0]["reason"], "lease_lost")

    def test_emit_terminal_is_fail_soft(self):
        from orchestration import stream_seq

        async def scenario():
            comm, _ = await self._connect(hello=True)
            turn = await sync_to_async(self._create_turn)("running")
            with patch.object(
                stream_seq, "next_out_of_run_seq",
                side_effect=RuntimeError("db down"),
            ), patch("orchestration.telemetry.record_event") as record:
                try:
                    result = await sync_to_async(stream_seq.emit_terminal)(
                        turn.pk, self.room.id, "turn.failed",
                        reason_code="error", partial=False,
                    )
                except Exception as exc:
                    self.fail(
                        f"{type(exc).__name__} escaped emit_terminal: {exc}"
                    )
            events = [c.args[0] for c in record.call_args_list if c.args]
            return result, events

        result, events = self._run(scenario())
        self.assertIsNone(result)
        self.assertIn("stream_send_failed", events)

    def test_run_seqs_are_empty_after_every_kind_of_turn(self):
        from orchestration.stream_seq import _RUN_SEQ

        self.llm.queue(
            _response([_text("plain.")]),
            _response(
                [_tool("z1", "get_weather", {"city": "Paris"})],
                stop_reason="tool_use",
            ),
            _response([_text("tool done.")]),
            _response(
                [_tool("p1", "send_email", {"to": "a@b.c", "body": "hi"})],
                stop_reason="tool_use",
            ),
            _response([_text("sent.")]),
        )

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi hello")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="completed").count() == 1,
            ))
            await self.runner.drain(timeout=15)
            await self._send(comm, "@kazi weather")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="completed").count() == 2,
            ))
            await self.runner.drain(timeout=15)
            await self._send(comm, "@kazi send it")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="paused").exists(),
            ))
            await self.runner.drain(timeout=15)
            await self._send(comm, "@kazi yes")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="completed").count() == 3,
            ))
            await self.runner.drain(timeout=15)
            await self._drain(comm)
            return dict(_RUN_SEQ)

        remaining = self._run(scenario())
        self.assertEqual(remaining, {})

    # --- finding 8 input checks -----------------------------------------

    def test_hello_with_malformed_protocols_is_v1_not_a_crash(self):
        async def scenario():
            results = []
            for offer in ("2", 2, {"protocol": 2}):
                comm, _ = await self._connect(hello=False)
                await comm.send_json_to({
                    "type": "hello", "protocols": offer,
                })
                frames = await self._drain(comm)
                ready = [f for f in frames if f.get("type") == "session.ready"]
                results.append(
                    ready[0]["protocol"] if ready else None
                )
            return results

        results = self._run(scenario())
        self.assertEqual(results, [1, 1, 1])

    def test_turn_cancel_from_a_v1_socket_is_ignored(self):
        async def scenario():
            comm, _ = await self._connect(hello=False)
            queued = await sync_to_async(self._create_turn)("queued")
            await comm.send_json_to({
                "type": "turn.cancel", "turn_id": str(queued.pk),
            })
            return queued, await self._drain(comm)

        queued, frames = self._run(scenario())
        self.assertEqual(
            [f for f in frames if f.get("type") == "error"], [],
        )
        queued.refresh_from_db()
        self.assertEqual(queued.state, "queued")

    # --- round 2: races and bounds --------------------------------------

    def test_a_stop_emits_only_for_queued_rows_it_changed(self):
        from orchestration.turns import request_stop_for_key

        async def scenario():
            comm, _ = await self._connect(hello=True)
            # One queued row is already claimed (as if it won the claim just
            # before the stop); the stop must not end it or emit for it.
            claimed = await sync_to_async(self._create_turn)("queued")
            await sync_to_async(
                Turn.objects.filter(pk=claimed.pk).update
            )(state="running", owner_id="live", version=1)
            waiting = await sync_to_async(self._create_turn)("queued")
            result = await sync_to_async(request_stop_for_key)(
                self.room.id, self.user.id,
            )
            self.assertEqual(result.queued_cancelled, 1)
            return claimed, waiting, await self._drain(comm)

        claimed, waiting, frames = self._run(scenario())
        self.assertEqual(
            self._turn_frames(frames, turn_id=claimed.pk, types=TERMINAL_TYPES),
            [],
        )
        cancelled = self._turn_frames(
            frames, turn_id=waiting.pk, types={"turn.cancelled"},
        )
        self.assertEqual(len(cancelled), 1)
        self.assertEqual(cancelled[0]["reason"], "user_cancel")

    def test_the_shutdown_303_path_carries_final_message_id(self):
        from chatbot.kazi_messages import get_kazi_member
        from orchestration.turns import TurnRef

        async def scenario():
            comm, _ = await self._connect(hello=True)
            turn = await sync_to_async(self._create_turn)("committing")
            kazi = await sync_to_async(get_kazi_member)()
            reply = await sync_to_async(Message.objects.create)(
                member=kazi, content="saved reply",
                timestamp=timezone.now(),
            )
            await sync_to_async(Message.objects.filter(pk=reply.pk).update)(
                turn_id=str(turn.pk),
            )
            ref = TurnRef(
                id=str(turn.pk), version=turn.version, state="committing",
            )
            try:
                await self.runner._end_still_running(
                    ref, end_reason="shutdown", partial=True,
                    room_id=turn.room_id,
                )
            except Exception as exc:
                self.fail(
                    f"{type(exc).__name__} escaped _end_still_running: {exc}"
                )
            return turn, reply, await self._drain(comm)

        turn, reply, frames = self._run(scenario())
        completed = self._turn_frames(
            frames, turn_id=turn.pk, types={"turn.completed"},
        )
        self.assertTrue(completed, "no completed frame")
        self.assertIn("final_message_id", completed[0])
        self.assertEqual(completed[0]["final_message_id"], reply.id)

    @override_settings(TURN_SHUTDOWN_GRACE_SECONDS=1)
    def test_the_shutdown_terminal_emit_is_bounded(self):
        from orchestration.turns import TurnRef

        class _HangingSink:
            async def emit(self, event):
                await asyncio.sleep(30)
                return True

        async def scenario():
            turn = await sync_to_async(self._create_turn)("running")
            ref = TurnRef(
                id=str(turn.pk), version=turn.version, state="running",
            )
            loop = asyncio.get_running_loop()
            started = loop.time()
            try:
                await asyncio.wait_for(
                    self.runner._end_still_running(
                        ref, end_reason="shutdown", partial=True,
                        sink=_HangingSink(), room_id=turn.room_id,
                    ),
                    timeout=5,
                )
            except BaseException as exc:
                self.fail(
                    "terminal emit was not bounded: "
                    f"{type(exc).__name__}"
                )
            return loop.time() - started, turn

        elapsed, turn = self._run(scenario())
        self.assertLess(elapsed, 3.0)
        turn.refresh_from_db()
        self.assertEqual(turn.state, "failed")

    # --- round 3: every pause shape stores its real frame number ---------

    def _paused_and_resumed(self, frames, paused):
        turn_frames = self._turn_frames(frames, turn_id=paused.pk)
        self.assertTrue(turn_frames, "no v2 turn frames")
        self._assert_contiguous(self, turn_frames)
        paused_frame = [f for f in turn_frames if f["type"] == "turn.paused"]
        self.assertEqual(len(paused_frame), 1)
        self.assertEqual(paused.stream_seq, paused_frame[0]["seq"])
        resumed = [f for f in turn_frames if f["type"] == "turn.resumed"]
        self.assertEqual(len(resumed), 1)
        self.assertGreaterEqual(resumed[0]["seq"], paused_frame[0]["seq"])
        self.assertEqual(resumed[0]["seq"], paused_frame[0]["seq"] + 1)

    def test_an_approval_pause_with_no_text_stores_the_real_paused_seq(self):
        self.llm.queue(
            _response(
                [_tool("c2", "send_email", {"to": "a@b.c", "body": "hi"})],
                stop_reason="tool_use",
            ),
            _response([_text("Sent.")]),
        )

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi send it")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="paused").exists(),
            ))
            await self.runner.drain(timeout=15)
            paused = await sync_to_async(
                lambda: Turn.objects.get(state="paused")
            )()
            before = await self._drain(comm)
            await self._send(comm, "@kazi yes")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    pk=paused.pk, state="completed",
                ).exists(),
            ))
            await self.runner.drain(timeout=15)
            return paused, before + await self._drain(comm)

        paused, frames = self._run(scenario())
        self._paused_and_resumed(frames, paused)

    def test_a_multi_call_approval_pause_stores_the_real_paused_seq(self):
        self.llm.queue(
            _response(
                [
                    _tool("m1", "send_email", {"to": "a@b.c", "body": "hi"}),
                    _tool("m2", "send_email", {"to": "c@d.e", "body": "yo"}),
                ],
                stop_reason="tool_use",
            ),
            _response([_text("Both sent.")]),
        )

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi send both")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="paused").exists(),
            ))
            await self.runner.drain(timeout=15)
            paused = await sync_to_async(
                lambda: Turn.objects.get(state="paused")
            )()
            before = await self._drain(comm)
            await self._send(comm, "@kazi yes")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    pk=paused.pk, state="completed",
                ).exists(),
            ))
            await self.runner.drain(timeout=15)
            return paused, before + await self._drain(comm)

        paused, frames = self._run(scenario())
        self._paused_and_resumed(frames, paused)

    def _budget_pause(self, blocks):
        self.llm.queue(
            _response(blocks, stop_reason="tool_use", usage={
                "input_tokens": 50, "output_tokens": 50,
            }),
            _response([_text("Continued.")]),
        )

        async def scenario():
            comm, _ = await self._connect(hello=True)
            with override_settings(
                AGENT_TURN_TOKEN_BUDGET=10,
                AGENT_TURN_TOKEN_BUDGET_MAX=100000,
            ):
                await self._send(comm, "@kazi keep going")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="paused").exists(),
                ))
                await self.runner.drain(timeout=15)
                paused = await sync_to_async(
                    lambda: Turn.objects.get(state="paused")
                )()
                before = await self._drain(comm)
                await self._send(comm, "@kazi more budget")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        pk=paused.pk, state="completed",
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)
                return paused, before + await self._drain(comm)

        paused, frames = self._run(scenario())
        self._paused_and_resumed(frames, paused)

    def test_a_budget_pause_with_text_stores_the_real_paused_seq(self):
        self._budget_pause([
            _text("I need more room to finish this."),
            _tool("b1", "request_more_budget", {"reason": "need more"}),
        ])

    def test_a_budget_pause_with_no_text_stores_the_real_paused_seq(self):
        self._budget_pause([
            _tool("b2", "request_more_budget", {"reason": "need more"}),
        ])

    # --- round 3: a loser must not touch the pause -----------------------

    def test_a_yes_winning_leaves_the_pause_to_the_resumed_run(self):
        from orchestration import turns as turns_mod
        from orchestration.models import TurnToolCall
        from workflows.models import WorkflowApprovalRecord

        self.llm.queue(_response(
            [_tool("y1", "send_email", {"to": "a@b.c", "body": "hi"})],
            stop_reason="tool_use",
        ))

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi send it")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="paused").exists(),
            ))
            await self.runner.drain(timeout=15)
            paused = await sync_to_async(
                lambda: Turn.objects.get(state="paused")
            )()
            placeholder = await sync_to_async(self._create_turn)("running")
            await self._drain(comm)

            real_atransition = turns_mod.atransition
            triggered = {"n": 0}

            async def racing(turn_id, version, to_state, **kwargs):
                # At the production seam between the consumer's read and CAS,
                # a "yes" wins and resumes the paused turn.
                if (
                    triggered["n"] == 0
                    and str(turn_id) == str(paused.pk)
                    and to_state == "cancelled"
                ):
                    triggered["n"] += 1
                    await sync_to_async(turns_mod.continue_pause)(
                        placeholder, paused, message_id=None,
                    )
                return await real_atransition(
                    turn_id, version, to_state, **kwargs,
                )

            with patch.object(turns_mod, "atransition", new=racing):
                await comm.send_json_to({
                    "type": "turn.cancel", "turn_id": str(paused.pk),
                })
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        pk=paused.pk, state="running",
                    ).exists(),
                ))
                frames = await self._drain(comm)
            return paused, frames

        paused, frames = self._run(scenario())
        paused.refresh_from_db()
        self.assertEqual(paused.state, "running")
        self.assertEqual(
            self._turn_frames(
                frames, turn_id=paused.pk, types={"turn.cancelled"},
            ),
            [],
        )
        self.assertFalse(TurnToolCall.objects.filter(
            turn_id=paused.pk, status__in=("declined", "skipped"),
        ).exists())
        self.assertFalse(WorkflowApprovalRecord.objects.filter(
            room_id=self.room.id, status="cancelled",
        ).exists())

    def test_a_losing_d8_path_does_not_send_a_second_terminal(self):
        from orchestration import coordinator as coordinator_mod
        from orchestration.models import TurnToolCall
        from orchestration.stream_seq import emit_terminal

        self.llm.queue(_response(
            [_tool("q1", "send_email", {"to": "a@b.c", "body": "hi"})],
            stop_reason="tool_use",
        ))

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi send it")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="paused").exists(),
            ))
            await self.runner.drain(timeout=15)
            paused = await sync_to_async(
                lambda: Turn.objects.get(state="paused")
            )()
            await self._drain(comm)

            real_atransition = coordinator_mod.atransition
            real_cancel = coordinator_mod.cancel_pending_action
            triggered = {"n": 0}

            async def winner():
                if triggered["n"]:
                    return
                triggered["n"] = 1
                # Another tab's "no" wins the pause first and emits its frame.
                won = await real_atransition(
                    str(paused.pk), paused.version, "cancelled",
                    from_state="paused", end_reason="cancelled",
                )
                if won:
                    await sync_to_async(emit_terminal)(
                        paused.pk, self.room.id, "turn.cancelled",
                        reason="cancelled", partial=False,
                    )

            async def racing(turn_id, version, to_state, **kwargs):
                if (
                    str(turn_id) == str(paused.pk)
                    and to_state == "cancelled"
                ):
                    await winner()
                return await real_atransition(
                    turn_id, version, to_state, **kwargs,
                )

            async def racing_cancel(room_id, user_id):
                # The round-2 D8 path reaches the pause only through this call.
                await winner()
                return await real_cancel(room_id, user_id)

            with patch.object(
                coordinator_mod, "atransition", new=racing,
            ), patch.object(
                coordinator_mod, "cancel_pending_action", new=racing_cancel,
            ), patch(
                "orchestration.coordinator.pending_approval_prompt",
                new=AsyncMock(return_value={}),
            ):
                await self._send(comm, "@kazi what is happening")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        pk=paused.pk, state="cancelled",
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)
                frames = await self._drain(comm)
            return paused, frames

        paused, frames = self._run(scenario())
        terminals = self._turn_frames(
            frames, turn_id=paused.pk, types=TERMINAL_TYPES,
        )
        self.assertEqual(
            [f["type"] for f in terminals], ["turn.cancelled"],
        )
        # The loser records nothing, on any turn (the D8 branch records on the
        # current turn, never on the paused one).
        self.assertFalse(TurnToolCall.objects.filter(
            status__in=("declined", "skipped"),
        ).exists())

    # --- round 4: every ending, every turn id ---------------------------

    def test_stop_ends_a_waiting_pause_with_one_terminal(self):
        from chatbot.turn_runner import _stop_active_turn

        async def scenario():
            comm, _ = await self._connect(hello=True)
            paused = await sync_to_async(self._create_turn)(
                "paused", pause_kind="approval",
            )
            running = await sync_to_async(self._create_turn)(
                "running", started_at=timezone.now(),
            )
            await _stop_active_turn(self.room.id, self.user.id)
            frames = await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=paused.pk, types={"turn.cancelled"},
                )),
            )
            return paused, running, frames

        paused, running, frames = self._run(scenario())
        paused.refresh_from_db()
        running.refresh_from_db()
        self.assertEqual(paused.state, "cancelled")
        cancelled = self._turn_frames(
            frames, turn_id=paused.pk, types={"turn.cancelled"},
        )
        self.assertEqual(len(cancelled), 1)
        self.assertEqual(cancelled[0]["reason"], "user_cancel")
        self.assertIsNotNone(running.cancel_requested_at)

    def test_a_yes_winning_while_a_stop_is_between_read_and_cas_changes_nothing(self):
        from orchestration import turns as turns_mod
        from orchestration.models import TurnToolCall
        from workflows.models import WorkflowApprovalRecord

        async def scenario():
            comm, _ = await self._connect(hello=True)
            paused = await sync_to_async(self._create_turn)(
                "paused", pause_kind="approval",
            )
            await sync_to_async(WorkflowApprovalRecord.objects.create)(
                requested_by=self.user, kind="agent_loop",
                room_id=self.room.id, step_id="step", action="send_email",
                approval_message="Approve?", status="pending", turn=paused,
                expires_at=timezone.now() + timedelta(minutes=5),
            )
            placeholder = await sync_to_async(self._create_turn)(
                "running", started_at=timezone.now(),
            )

            real_atransition = turns_mod.atransition
            triggered = {"n": 0}

            async def racing(turn_id, version, to_state, **kwargs):
                # A "yes" resumes the pause between the stop's read and CAS.
                if (
                    triggered["n"] == 0
                    and str(turn_id) == str(paused.pk)
                    and to_state == "cancelled"
                ):
                    triggered["n"] += 1
                    await sync_to_async(turns_mod.continue_pause)(
                        placeholder, paused, message_id=None,
                    )
                return await real_atransition(
                    turn_id, version, to_state, **kwargs,
                )

            with patch.object(turns_mod, "atransition", new=racing):
                from chatbot.turn_runner import _stop_active_turn

                await _stop_active_turn(self.room.id, self.user.id)
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        pk=paused.pk, state="running",
                    ).exists(),
                ))
                frames = await self._drain(comm)
            return paused, frames

        paused, frames = self._run(scenario())
        paused.refresh_from_db()
        self.assertEqual(paused.state, "running")
        self.assertEqual(
            self._turn_frames(
                frames, turn_id=paused.pk, types=TERMINAL_TYPES,
            ),
            [],
        )
        self.assertFalse(TurnToolCall.objects.filter(
            turn_id=paused.pk, status__in=("declined", "skipped"),
        ).exists())
        self.assertEqual(
            WorkflowApprovalRecord.objects.get(turn=paused).status,
            "pending",
        )

    def test_a_terminal_for_another_turn_does_not_retarget_later_frames(self):
        from chatbot.stream_protocol import TurnEvent, V2Adapter
        from orchestration.stream_seq import _RUN_SEQ, get_run_seq

        adapter = V2Adapter()
        adapter.set_turn("placeholder", next_seq=0, started=False)
        adapter.render(TurnEvent(kind="text", text="hi", segments=[]))
        adapter.render(TurnEvent(kind="terminal", data={
            "turn_id": "paused",
            "frame": "turn.cancelled",
            "fields": {"reason": "user_cancel", "partial": False},
        }))
        frames = adapter.render(TurnEvent(kind="harness", text="after"))
        self.assertTrue(frames)
        self.assertTrue(all(f["turn_id"] == "placeholder" for f in frames))
        self.assertIsNone(get_run_seq("paused"))
        self.assertNotIn("paused", _RUN_SEQ)
        _RUN_SEQ.clear()

    def test_a_lost_pause_does_not_send_turn_paused(self):
        from orchestration import coordinator as coordinator_mod
        from orchestration.stream_seq import emit_terminal

        self.llm.queue(_response(
            [_tool("lp1", "send_email", {"to": "a@b.c", "body": "hi"})],
            stop_reason="tool_use",
        ))

        async def scenario():
            comm, _ = await self._connect(hello=True)
            real_atransition = coordinator_mod.atransition
            triggered = {"n": 0}

            async def racing(turn_id, version, to_state, **kwargs):
                # At the coordinator's pause seam, another writer cancels the
                # row first; this run's pause CAS then loses.
                if triggered["n"] == 0 and to_state == "paused":
                    current = await coordinator_mod.aget_turn(turn_id)
                    if current is not None and current.state == "paused":
                        triggered["n"] = 1
                        won = await real_atransition(
                            str(current.pk), current.version, "cancelled",
                            from_state="paused", end_reason="user_cancel",
                        )
                        if won:
                            await sync_to_async(emit_terminal)(
                                current.pk, self.room.id, "turn.cancelled",
                                reason="user_cancel", partial=False,
                            )
                return await real_atransition(
                    turn_id, version, to_state, **kwargs,
                )

            with patch.object(coordinator_mod, "atransition", new=racing):
                await self._send(comm, "@kazi send it")
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(
                        self._turn_frames(seen, types=TERMINAL_TYPES)
                    ),
                )
                # Pick up anything a lost pause sent after the terminal.
                frames += await self._drain(comm)
            return frames

        frames = self._run(scenario())
        self.assertEqual(
            self._turn_frames(frames, types={"turn.paused"}), [],
        )
        terminals = self._turn_frames(frames, types=TERMINAL_TYPES)
        self.assertEqual(
            [f["type"] for f in terminals], ["turn.cancelled"],
        )

    def test_cleanup_failure_after_a_won_cas_still_sends_the_terminal(self):
        self.llm.queue(
            _response(
                [_tool("cf1", "send_email", {"to": "a@b.c", "body": "hi"})],
                stop_reason="tool_use",
            ),
        )

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi send it")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="paused").exists(),
            ))
            await self.runner.drain(timeout=15)
            paused = await sync_to_async(
                lambda: Turn.objects.get(state="paused")
            )()
            await self._drain(comm)
            with patch(
                "orchestration.coordinator.cancel_pending_action",
                new=AsyncMock(side_effect=RuntimeError("cleanup down")),
            ):
                await self._send(comm, "@kazi no")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        pk=paused.pk, state="cancelled",
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(self._turn_frames(
                        seen, turn_id=paused.pk, types={"turn.cancelled"},
                    )),
                )
            return paused, frames

        paused, frames = self._run(scenario())
        cancelled = self._turn_frames(
            frames, turn_id=paused.pk, types={"turn.cancelled"},
        )
        self.assertEqual(len(cancelled), 1)

    def test_the_d8_winner_streams_the_new_turn_under_its_own_id(self):
        from orchestration.models import TurnToolCall
        from orchestration.stream_seq import _RUN_SEQ

        self.llm.queue(
            _response(
                [_tool("d8", "send_email", {"to": "a@b.c", "body": "hi"})],
                stop_reason="tool_use",
            ),
            _response([_text("Here is the answer.")]),
        )

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi send it")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="paused").exists(),
            ))
            await self.runner.drain(timeout=15)
            paused = await sync_to_async(
                lambda: Turn.objects.get(state="paused")
            )()
            await self._drain(comm)
            with patch(
                "orchestration.coordinator.pending_approval_prompt",
                new=AsyncMock(return_value={}),
            ):
                await self._send(comm, "@kazi what is happening")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        pk=paused.pk, state="cancelled",
                    ).exists()
                    and Turn.objects.filter(state="completed").exists(),
                ))
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(self._turn_frames(
                        seen, turn_id=paused.pk, types=TERMINAL_TYPES,
                    )),
                )
            return paused, frames

        paused, frames = self._run(scenario())
        old_terminals = self._turn_frames(
            frames, turn_id=paused.pk, types=TERMINAL_TYPES,
        )
        self.assertEqual(
            [f["type"] for f in old_terminals], ["turn.cancelled"],
        )
        self.assertEqual(
            old_terminals[0]["seq"], paused.stream_seq + 1,
        )
        new_turn = Turn.objects.filter(state="completed").order_by(
            "-created_at",
        ).first()
        self.assertIsNotNone(new_turn)
        self.assertNotEqual(str(new_turn.pk), str(paused.pk))
        new_frames = self._turn_frames(frames, turn_id=new_turn.pk)
        self.assertTrue(new_frames, "new turn had no frames")
        self.assertEqual(new_frames[0]["type"], "turn.started")
        self._assert_contiguous(self, new_frames)
        self.assertEqual(new_frames[-1]["type"], "turn.completed")
        self.assertTrue(TurnToolCall.objects.filter(
            turn_id=new_turn.pk, status="skipped",
        ).exists())
        self.assertTrue(any(
            "approval record could not be loaded" in str(call.get("messages"))
            for call in self.llm.calls
        ))
        self.assertEqual(dict(_RUN_SEQ), {})

    def test_the_abandoned_claim_emits_one_failed_terminal(self):
        from orchestration.turns import claim_turn

        async def scenario():
            comm, _ = await self._connect(hello=True)
            stale = await sync_to_async(self._create_turn)(
                "running",
                started_at=timezone.now() - timedelta(hours=2),
                created_at=timezone.now() - timedelta(hours=2),
                lease_expires_at=None,
            )
            await sync_to_async(claim_turn)(
                room_id=self.room.id,
                user_id=self.user.id,
                request_message_id=None,
            )
            return stale, await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=stale.pk, types=TERMINAL_TYPES,
                )),
            )

        stale, frames = self._run(scenario())
        failed = self._turn_frames(
            frames, turn_id=stale.pk, types={"turn.failed"},
        )
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["reason_code"], "abandoned")

    def test_the_orphan_sweep_emits_expired_for_restart(self):
        from orchestration.turns import reap_lapsed_turns

        async def scenario():
            comm, _ = await self._connect(hello=True)
            orphan = await sync_to_async(self._create_turn)("queued")
            await sync_to_async(Turn.objects.filter(pk=orphan.pk).update)(
                created_at=timezone.now() - timedelta(hours=2),
            )
            await sync_to_async(reap_lapsed_turns)()
            return orphan, await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=orphan.pk, types=TERMINAL_TYPES,
                )),
            )

        orphan, frames = self._run(scenario())
        expired = self._turn_frames(
            frames, turn_id=orphan.pk, types={"turn.expired"},
        )
        self.assertEqual(len(expired), 1)
        self.assertEqual(expired[0]["reason"], "restart")

    def test_the_boot_sweep_emits_expired_for_restart_rows(self):
        from orchestration.turns import reap_boot_rows

        async def scenario():
            comm, _ = await self._connect(hello=True)
            row = await sync_to_async(self._create_turn)("queued")
            await sync_to_async(reap_boot_rows)()
            return row, await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=row.pk, types=TERMINAL_TYPES,
                )),
            )

        row, frames = self._run(scenario())
        expired = self._turn_frames(
            frames, turn_id=row.pk, types={"turn.expired"},
        )
        self.assertEqual(len(expired), 1)
        self.assertEqual(expired[0]["reason"], "restart")

    def test_a_budget_decline_emits_one_cancelled_terminal(self):
        self.llm.queue(_response(
            [_tool("bd", "request_more_budget", {"reason": "need more"})],
            stop_reason="tool_use",
        ))

        async def scenario():
            comm, _ = await self._connect(hello=True)
            with override_settings(
                AGENT_TURN_TOKEN_BUDGET=10,
                AGENT_TURN_TOKEN_BUDGET_MAX=100000,
            ):
                await self._send(comm, "@kazi keep going")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="paused").exists(),
                ))
                await self.runner.drain(timeout=15)
                paused = await sync_to_async(
                    lambda: Turn.objects.get(state="paused")
                )()
                await self._drain(comm)
                await self._send(comm, "@kazi no")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        pk=paused.pk, state="cancelled",
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(self._turn_frames(
                        seen, turn_id=paused.pk, types={"turn.cancelled"},
                    )),
                )
            return paused, frames

        paused, frames = self._run(scenario())
        cancelled = self._turn_frames(
            frames, turn_id=paused.pk, types={"turn.cancelled"},
        )
        self.assertEqual(len(cancelled), 1)
        self.assertEqual(cancelled[0]["reason"], "cancelled")

    def test_the_shutdown_unexpected_branch_emits_one_failed_terminal(self):
        from orchestration.coordinator import _end_unexpected_turn
        from orchestration.turns import TurnRef

        async def scenario():
            comm, _ = await self._connect(hello=True)
            turn = await sync_to_async(self._create_turn)("running")
            ref = TurnRef(
                id=str(turn.pk), version=turn.version, state="running",
            )
            await _end_unexpected_turn(
                {"ref": ref, "settled": False}, {}, "cancelled",
                room_id=self.room.id,
            )
            return turn, await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=turn.pk, types={"turn.failed"},
                )),
            )

        turn, frames = self._run(scenario())
        failed = self._turn_frames(
            frames, turn_id=turn.pk, types={"turn.failed"},
        )
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["reason_code"], "shutdown")

    def test_a_queued_turn_cancel_uses_seq_zero(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            queued = await sync_to_async(self._create_turn)("queued")
            await comm.send_json_to({
                "type": "turn.cancel", "turn_id": str(queued.pk),
            })
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    pk=queued.pk, state="cancelled",
                ).exists(),
            ))
            frames = await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=queued.pk, types={"turn.cancelled"},
                )),
            )
            return queued, frames

        queued, frames = self._run(scenario())
        cancelled = self._turn_frames(
            frames, turn_id=queued.pk, types={"turn.cancelled"},
        )
        self.assertEqual(len(cancelled), 1)
        self.assertEqual(cancelled[0]["seq"], 0)
        queued.refresh_from_db()
        self.assertEqual(queued.stream_seq, 0)

    def test_part_ids_are_unique_across_a_resume_and_a_tool(self):
        from chatbot.stream_protocol import (
            TextSegment,
            TurnEvent,
            V2Adapter,
        )

        adapter = V2Adapter()
        adapter.set_turn("t", next_seq=0, started=False)
        adapter.render(TurnEvent(
            kind="text", text="before",
            segments=[TextSegment("text", "narration", "before")],
        ))
        adapter.render(TurnEvent(kind="tool_dispatch", data={}))
        after = adapter.render(TurnEvent(
            kind="text", text="after",
            segments=[TextSegment("text", "narration", "after")],
        ))
        started = [f for f in after if f["type"] == "part.started"]
        self.assertEqual(len(started), 1)
        self.assertNotEqual(started[0]["part_id"], "p0")

        resumed = V2Adapter()
        resumed.set_turn("t2", next_seq=7, started=True)
        frames = resumed.render(TurnEvent(
            kind="text", text="back",
            segments=[TextSegment("text", "answer", "back")],
        ))
        started = [f for f in frames if f["type"] == "part.started"]
        self.assertEqual(started[0]["part_id"], "p7")

    def test_a_failed_pause_write_fails_closed(self):
        self.llm.queue(_response(
            [_tool("fp", "send_email", {"to": "a@b.c", "body": "hi"})],
            stop_reason="tool_use",
        ))

        async def scenario():
            comm, _ = await self._connect(hello=True)
            with patch(
                "orchestration.stream_seq.persist_run_seq",
                new=lambda *args, **kwargs: False,
            ):
                await self._send(comm, "@kazi send it")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        state__in=("cancelled", "failed"),
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(
                        self._turn_frames(seen, types=TERMINAL_TYPES)
                    ),
                )
            return frames

        frames = self._run(scenario())
        paused = self._turn_frames(frames, types={"turn.paused"})
        self.assertEqual(paused, [])
        terminals = self._turn_frames(frames, types=TERMINAL_TYPES)
        self.assertEqual(
            [f["type"] for f in terminals], ["turn.cancelled"],
        )
        self.assertEqual(terminals[0]["reason"], "pause_not_recorded")

    def test_hello_keeps_the_client_preference_order(self):
        async def scenario():
            results = []
            for offer in ([1, 2], [2, 1]):
                comm, _ = await self._connect(hello=False)
                await comm.send_json_to({
                    "type": "hello", "protocols": offer,
                })
                frames = await self._drain(comm)
                ready = [f for f in frames if f.get("type") == "session.ready"]
                results.append(ready[0]["protocol"] if ready else None)
            return results

        results = self._run(scenario())
        self.assertEqual(results, [1, 2])

    @override_settings(KAZI_STREAM_V2=False)
    def test_v2_off_hello_on_a_fresh_socket_answers_v1(self):
        async def scenario():
            comm, _ = await self._connect(hello=False)
            await comm.send_json_to({"type": "hello", "protocols": [2, 1]})
            frames = await self._drain(comm)
            ready = [f for f in frames if f.get("type") == "session.ready"]
            return ready

        ready = self._run(scenario())
        self.assertEqual([f["protocol"] for f in ready], [1])

    @override_settings(KAZI_STREAM_V2=False)
    def test_v2_off_refuses_an_offer_with_no_supported_subprotocol(self):
        async def scenario():
            app = _ForceUser(
                URLRouter(chatbot.routing.websocket_urlpatterns), self.user,
            )
            comm = WebsocketCommunicator(
                app, f"/ws/chat/{self.room.id}/",
                subprotocols=["kazi.v2"],
            )
            with patch("orchestration.telemetry.record_event") as record:
                connected, chosen = await comm.connect()
                quiet = await comm.receive_nothing(timeout=0.2)
            events = [c.args[0] for c in record.call_args_list if c.args]
            try:
                await comm.disconnect()
            except BaseException:
                pass
            return connected, chosen, quiet, events

        connected, chosen, quiet, events = self._run(scenario())
        self.assertFalse(connected)
        self.assertEqual(chosen, 4004)
        self.assertTrue(quiet, "a refused handshake must send no frame")
        self.assertIn("stream_subprotocol_refused", events)

    @override_settings(KAZI_STREAM_V2=False)
    def test_v2_off_still_accepts_an_offered_kazi_v1(self):
        async def scenario():
            comm, chosen = await self._connect(
                subprotocols=["kazi.v2", "kazi.v1"],
            )
            frames = getattr(comm, "_v2_initial", []) + await self._drain(comm)
            return chosen, frames

        chosen, frames = self._run(scenario())
        self.assertEqual(chosen, "kazi.v1")
        ready = [f for f in frames if f.get("type") == "session.ready"]
        self.assertEqual([f["protocol"] for f in ready], [1])

    def test_turn_cancel_with_a_valid_uuid_and_injected_lookup_error_is_refused(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            turn = await sync_to_async(self._create_turn)("queued")
            # The lookup itself fails; the contract says that denies.
            with patch(
                "chatbot.consumers.sync_to_async",
                side_effect=RuntimeError("db down"),
            ):
                await comm.send_json_to({
                    "type": "turn.cancel", "turn_id": str(turn.pk),
                })
                self.assertTrue(await self._wait_for_socket(
                    comm, lambda frame: frame.get("type") == "error",
                ))
            return turn, await self._drain(comm)

        turn, frames = self._run(scenario())
        errors = [f for f in frames if f.get("type") == "error"]
        self.assertTrue(errors, "no refusal frame")
        self.assertEqual(errors[0]["code"], "cancel_denied")
        self.assertEqual(
            errors[0]["message"], "That turn cannot be cancelled.",
        )
        turn.refresh_from_db()
        self.assertEqual(turn.state, "queued")

    # --- round 5: honest fail-closed pause, recorded seq, no late frames ---

    def _fail_pause_write(self):
        return patch(
            "orchestration.stream_seq.persist_run_seq",
            new=lambda *args, **kwargs: False,
        )

    def test_a_failed_pause_write_is_honest_in_a_v2_room(self):
        # Guard: the later "yes" is delivered and runs nothing; the fail-closed
        # direct CAS already wins before any adopt read.
        from orchestration.models import TurnToolCall
        from workflows.models import WorkflowApprovalRecord

        self.llm.queue(_response(
            [_tool("p5", "send_email", {"to": "a@b.c", "body": "hi"})],
            stop_reason="tool_use",
        ))

        async def run():
            comm, _ = await self._connect(hello=True)
            with self._fail_pause_write():
                await self._send(comm, "@kazi send it")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        state="cancelled",
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(self._turn_frames(
                        seen, types={"turn.cancelled"},
                    )),
                )
                frames += await self._drain(comm)
                before = await sync_to_async(
                    Message.objects.filter(member=self.member).count
                )()
                await self._send(comm, "@kazi yes")
                delivered = await self._wait_for(
                    lambda: Message.objects.filter(
                        member=self.member,
                    ).count() > before
                    and Turn.objects.filter(state="completed").exists()
                )
                await self.runner.drain(timeout=15)
                frames += await self._drain(comm)
            return comm, frames, delivered

        comm, frames, delivered = self._run(run())
        turn = Turn.objects.get(state="cancelled")
        turn_frames = self._turn_frames(frames, turn_id=turn.pk)
        self._assert_contiguous(self, turn_frames)
        self.assertEqual(
            self._turn_frames(
                frames, turn_id=turn.pk, types={"turn.paused"},
            ),
            [],
        )
        terminals = [f for f in turn_frames if f["type"] in TERMINAL_TYPES]
        self.assertEqual(
            [f["type"] for f in terminals], ["turn.cancelled"],
        )
        self.assertEqual(terminals[0]["reason"], "pause_not_recorded")
        notices = [
            f for f in turn_frames
            if f["type"] == "notice"
            and f.get("text") == _UNRECORDED_PAUSE_NOTICE
        ]
        self.assertEqual(len(notices), 1)
        self.assertLess(
            turn_frames.index(notices[0]), turn_frames.index(terminals[0]),
        )
        from chatbot.test_stream_endings import _CONFIRM_PROMPT

        reply = self._turn_reply_texts(turn.pk)[-1]
        self.assertEqual(
            normalise(reply),
            normalise(_CONFIRM_PROMPT + _UNRECORDED_PAUSE_NOTICE),
        )
        self.assertEqual(
            WorkflowApprovalRecord.objects.get(turn=turn).status,
            "cancelled",
        )
        self.assertTrue(TurnToolCall.objects.filter(
            turn=turn, status="skipped",
        ).exists())
        self.assertEqual(self.execute_tool.await_count, 0)
        self.assertTrue(delivered, "the later yes was never delivered")
        self.assertEqual(self.execute_tool.await_count, 0)

    def test_a_failed_pause_write_is_honest_in_a_v1_room(self):
        # Guard: the later "yes" is delivered and runs nothing; the fail-closed
        # direct CAS already wins before any adopt read.
        from orchestration.models import TurnToolCall
        from workflows.models import WorkflowApprovalRecord

        self.llm.queue(_response(
            [_tool("p5", "send_email", {"to": "a@b.c", "body": "hi"})],
            stop_reason="tool_use",
        ))

        async def run():
            comm, _ = await self._connect(hello=False)
            with self._fail_pause_write():
                await self._send(comm, "@kazi send it")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="cancelled").exists(),
                ))
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm, done=self._v1_frames_done,
                )
                frames += await self._drain(comm)
                before = await sync_to_async(
                    Message.objects.filter(member=self.member).count
                )()
                await self._send(comm, "@kazi yes")
                delivered = await self._wait_for(
                    lambda: Message.objects.filter(
                        member=self.member,
                    ).count() > before
                    and Turn.objects.filter(state="completed").exists()
                )
                await self.runner.drain(timeout=15)
                frames += await self._drain(comm)
            return comm, frames, delivered

        comm, frames, delivered = self._run(run())
        turn = Turn.objects.get(state="cancelled")
        chunks = [
            f.get("chunk") or "" for f in frames
            if f.get("command") == "ai_stream"
        ]
        self.assertIn(_UNRECORDED_PAUSE_NOTICE, chunks)
        from chatbot.test_stream_endings import _CONFIRM_PROMPT

        reply = self._turn_reply_texts(turn.pk)[-1]
        self.assertEqual(
            normalise(reply),
            normalise(_CONFIRM_PROMPT + _UNRECORDED_PAUSE_NOTICE),
        )
        self.assertEqual(
            WorkflowApprovalRecord.objects.get(turn=turn).status,
            "cancelled",
        )
        self.assertTrue(TurnToolCall.objects.filter(
            turn=turn, status="skipped",
        ).exists())
        self.assertFalse(any(f.get("v") == 2 for f in frames))
        self.assertTrue(delivered, "the later yes was never delivered")
        self.assertEqual(self.execute_tool.await_count, 0)

    def test_claim_next_queued_abandoned_emits_one_terminal(self):
        from orchestration.turns import claim_next_queued

        async def scenario():
            comm, _ = await self._connect(hello=True)
            stale = await sync_to_async(self._create_turn)(
                "running",
                started_at=timezone.now() - timedelta(hours=2),
                created_at=timezone.now() - timedelta(hours=2),
                lease_expires_at=None,
            )
            queued = await sync_to_async(self._create_turn)("queued")
            request = await sync_to_async(Message.objects.create)(
                member=self.member, content="@kazi hi",
                timestamp=timezone.now(),
            )
            await sync_to_async(Message.objects.filter(pk=request.pk).update)(
                turn_id=str(queued.pk),
            )
            await sync_to_async(claim_next_queued)(
                self.room.id, self.user.id,
            )
            return stale, await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=stale.pk, types=TERMINAL_TYPES,
                )),
            )

        stale, frames = self._run(scenario())
        failed = self._turn_frames(
            frames, turn_id=stale.pk, types={"turn.failed"},
        )
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["reason_code"], "abandoned")

    def test_a_stop_beating_the_resume_swap_uses_the_recorded_seq(self):
        from orchestration.turns import PauseContinuationStopped

        self.llm.queue(_response(
            [_tool("r5", "send_email", {"to": "a@b.c", "body": "hi"})],
            stop_reason="tool_use",
        ))

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi send it")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="paused").exists(),
            ))
            await self.runner.drain(timeout=15)
            paused = await sync_to_async(
                lambda: Turn.objects.get(state="paused")
            )()
            await self._drain(comm)
            with patch(
                "chatbot.turn_runner.continue_pause_turn",
                side_effect=PauseContinuationStopped("paused"),
            ):
                await self._send(comm, "@kazi yes")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        pk=paused.pk, state="cancelled",
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(self._turn_frames(
                        seen, turn_id=paused.pk, types={"turn.cancelled"},
                    )),
                )
                frames += await self._drain(comm)
            return paused, frames

        paused, frames = self._run(scenario())
        cancelled = self._turn_frames(
            frames, turn_id=paused.pk, types={"turn.cancelled"},
        )
        self.assertEqual(len(cancelled), 1)
        self.assertEqual(cancelled[0]["reason"], "user_cancel")
        self.assertEqual(cancelled[0]["seq"], paused.stream_seq + 1)

    def test_a_terminal_blocks_later_frames_on_the_same_turn(self):
        from chatbot.stream_protocol import TurnEvent, V2Adapter
        from orchestration.stream_seq import _RUN_SEQ

        adapter = V2Adapter()
        adapter.set_turn("t", next_seq=0, started=False)
        adapter.render(TurnEvent(
            kind="text", text="hi", segments=[],
        ))
        adapter.render(TurnEvent(kind="terminal", data={
            "turn_id": "t", "frame": "turn.failed",
            "fields": {"reason_code": "error", "partial": False},
        }))
        after = adapter.render(TurnEvent(kind="text", text="late", segments=[]))
        self.assertEqual(after, [])
        self.assertNotIn("t", _RUN_SEQ)
        _RUN_SEQ.clear()

    def test_the_final_flush_arrives_before_the_terminal(self):
        from orchestration.agent_loop import AgentEvent

        async def loop_events(**_kwargs):
            # The first flush sets the buffer window; the short tail is still
            # buffered when the failed terminal is sent.
            yield AgentEvent(
                "text_delta",
                {"text": "Let me check the files. ", "channel": "answer"},
            )
            yield AgentEvent("text_delta", {"text": "Hi", "channel": "answer"})
            yield AgentEvent("done", {"end_reason": "error"})

        async def scenario():
            comm, _ = await self._connect(hello=True)
            with patch(
                "orchestration.coordinator.run_agent_loop",
                new=loop_events,
            ):
                await self._send(comm, "@kazi hi")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="failed").exists(),
                ))
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(self._turn_frames(
                        seen, types={"turn.failed"},
                    )),
                )
                frames += await self._drain(comm)
            return frames

        frames = self._run(scenario())
        turn = Turn.objects.get(state="failed")
        turn_frames = self._turn_frames(frames, turn_id=turn.pk)
        self._assert_contiguous(self, turn_frames)
        hi = [
            f for f in turn_frames
            if f["type"] == "text.delta" and "Hi" in (f.get("text") or "")
        ]
        failed = [f for f in turn_frames if f["type"] == "turn.failed"]
        self.assertEqual(len(hi), 1)
        self.assertEqual(len(failed), 1)
        self.assertLess(turn_frames.index(hi[0]), turn_frames.index(failed[0]))
        self.assertTrue(any(
            "Hi" in text for text in self._kazi_texts()
        ))

    def test_a_lost_decline_sends_no_text_after_the_terminal(self):
        from orchestration import coordinator as coordinator_mod
        from orchestration.stream_seq import emit_terminal

        self.llm.queue(_response(
            [_tool("ld", "send_email", {"to": "a@b.c", "body": "hi"})],
            stop_reason="tool_use",
        ))

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi send it")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="paused").exists(),
            ))
            await self.runner.drain(timeout=15)
            paused = await sync_to_async(
                lambda: Turn.objects.get(state="paused")
            )()
            await self._drain(comm)
            real_atransition = coordinator_mod.atransition
            triggered = {"n": 0}

            async def racing(turn_id, version, to_state, **kwargs):
                if (
                    triggered["n"] == 0
                    and str(turn_id) == str(paused.pk)
                    and to_state == "cancelled"
                ):
                    triggered["n"] = 1
                    current = await coordinator_mod.aget_turn(turn_id)
                    if current is not None:
                        won = await real_atransition(
                            str(current.pk), current.version, "cancelled",
                            from_state=current.state, end_reason="user_cancel",
                        )
                        if won:
                            await sync_to_async(emit_terminal)(
                                current.pk, self.room.id, "turn.cancelled",
                                reason="user_cancel", partial=False,
                            )
                return await real_atransition(
                    turn_id, version, to_state, **kwargs,
                )

            with patch.object(coordinator_mod, "atransition", new=racing):
                await self._send(comm, "@kazi no")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        pk=paused.pk, state="cancelled",
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(self._turn_frames(
                        seen, turn_id=paused.pk, types=TERMINAL_TYPES,
                    )),
                )
                frames += await self._drain(comm)
            return paused, frames

        paused, frames = self._run(scenario())
        turn_frames = self._turn_frames(frames, turn_id=paused.pk)
        terminal_at = next(
            i for i, f in enumerate(turn_frames)
            if f["type"] in TERMINAL_TYPES
        )
        after = [
            f for f in turn_frames[terminal_at + 1:]
            if f["type"] in {"text.delta", "notice", "part.started"}
        ]
        self.assertEqual(after, [])

    def test_a_stop_survives_a_paused_lookup_error(self):
        from chatbot.turn_runner import STOP_NOTICE, run_immediate_directives
        from workflows.models import WorkflowApprovalRecord

        async def scenario():
            running = await sync_to_async(self._create_turn)(
                "running", started_at=timezone.now(),
            )
            paused = await sync_to_async(self._create_turn)(
                "paused", pause_kind="approval",
            )
            record = await sync_to_async(
                WorkflowApprovalRecord.objects.create
            )(
                requested_by=self.user, kind="agent_loop",
                room_id=self.room.id, step_id="step", action="send_email",
                approval_message="Approve?", status="pending", turn=paused,
                expires_at=timezone.now() + timedelta(minutes=5),
            )
            with patch(
                "orchestration.turns.get_paused_turn",
                side_effect=RuntimeError("db down"),
            ):
                try:
                    notice = await run_immediate_directives(
                        query="stop", user_id=self.user.id,
                        room_id=self.room.id,
                    )
                except Exception as exc:
                    self.fail(
                        f"{type(exc).__name__} escaped the stop: {exc}"
                    )
            return running, paused, record, notice

        running, paused, record, notice = self._run(scenario())
        self.assertEqual(notice, STOP_NOTICE)
        running.refresh_from_db()
        paused.refresh_from_db()
        record.refresh_from_db()
        self.assertIsNotNone(running.cancel_requested_at)
        self.assertEqual(paused.state, "paused")
        self.assertEqual(record.status, "pending")

    def test_the_boot_sweep_emits_only_rows_its_update_changed(self):
        from django.db import connection
        from django.db.backends.utils import CursorWrapper
        from orchestration import turns as turns_mod

        async def scenario():
            comm, _ = await self._connect(hello=True)
            claimed = await sync_to_async(self._create_turn)("queued")
            other = await sync_to_async(self._create_turn)("queued")
            table = turns_mod.Turn._meta.db_table
            claimed_id = (
                claimed.pk.hex if connection.vendor == "sqlite"
                else str(claimed.pk)
            )
            real_execute = CursorWrapper.execute
            state = {"claimed": False}

            def hook(cursor, sql, params=None):
                # At the production seam, a concurrent claim moves one row
                # before the sweep's restart UPDATE runs.
                values = [str(p) for p in (params or [])]
                if (
                    not state["claimed"]
                    and "UPDATE" in sql.upper()
                    and "restart" in values
                    and "expired" in values
                ):
                    state["claimed"] = True
                    with connection.cursor() as inner:
                        inner.execute(
                            f"UPDATE {table} SET state='running', "  # nosec B608 - table is model metadata
                            "version=version+1, started_at=CURRENT_TIMESTAMP "
                            "WHERE id=%s",
                            [claimed_id],
                        )
                return real_execute(cursor, sql, params)

            with patch.object(CursorWrapper, "execute", new=hook):
                await sync_to_async(turns_mod.reap_boot_rows)()
            frames = await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=other.pk, types={"turn.expired"},
                )),
            )
            frames += await self._drain(comm)
            return claimed, other, frames

        claimed, other, frames = self._run(scenario())
        self.assertEqual(
            len(self._turn_frames(
                frames, turn_id=other.pk, types={"turn.expired"},
            )),
            1,
        )
        self.assertEqual(
            self._turn_frames(
                frames, turn_id=claimed.pk, types=TERMINAL_TYPES,
            ),
            [],
        )

    def test_the_shutdown_sink_branch_emits_one_terminal(self):
        from channels.layers import get_channel_layer
        from chatbot.stream_protocol import (
            GroupStreamTransport,
            build_stream_sink,
        )
        from orchestration.coordinator import _end_unexpected_turn
        from orchestration.turns import TurnRef

        async def scenario():
            comm, _ = await self._connect(hello=True)
            turn = await sync_to_async(self._create_turn)("running")
            ref = TurnRef(
                id=str(turn.pk), version=turn.version, state="running",
            )
            transport = GroupStreamTransport(
                get_channel_layer(), f"chat_{self.room.id}",
            )
            sink = build_stream_sink(
                AsyncMock(), AsyncMock(), v2_transport=transport,
                room_id=self.room.id, user_id=self.user.id,
            )
            await _end_unexpected_turn(
                {"ref": ref, "settled": False}, {}, "cancelled",
                room_id=self.room.id, sink=sink,
            )
            return turn, await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=turn.pk, types={"turn.failed"},
                )),
            )

        turn, frames = self._run(scenario())
        failed = self._turn_frames(
            frames, turn_id=turn.pk, types={"turn.failed"},
        )
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["reason_code"], "shutdown")

    def test_the_d8_winner_still_ends_when_cleanup_raises(self):
        self.llm.queue(
            _response(
                [_tool("d8c", "send_email", {"to": "a@b.c", "body": "hi"})],
                stop_reason="tool_use",
            ),
            _response([_text("Answer.")]),
        )

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi send it")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="paused").exists(),
            ))
            await self.runner.drain(timeout=15)
            paused = await sync_to_async(
                lambda: Turn.objects.get(state="paused")
            )()
            await self._drain(comm)
            with patch(
                "orchestration.coordinator.pending_approval_prompt",
                new=AsyncMock(return_value={}),
            ), patch(
                "orchestration.coordinator.cancel_pending_action",
                new=AsyncMock(side_effect=RuntimeError("cleanup down")),
            ):
                await self._send(comm, "@kazi what is happening")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        pk=paused.pk, state="cancelled",
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(self._turn_frames(
                        seen, turn_id=paused.pk, types={"turn.cancelled"},
                    )),
                )
                frames += await self._drain(comm)
            return paused, frames

        paused, frames = self._run(scenario())
        self.assertEqual(
            len(self._turn_frames(
                frames, turn_id=paused.pk, types={"turn.cancelled"},
            )),
            1,
        )

    def test_the_consumer_still_ends_when_declined_rows_fail(self):
        self.llm.queue(_response(
            [_tool("cr", "send_email", {"to": "a@b.c", "body": "hi"})],
            stop_reason="tool_use",
        ))

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi send it")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="paused").exists(),
            ))
            await self.runner.drain(timeout=15)
            paused = await sync_to_async(
                lambda: Turn.objects.get(state="paused")
            )()
            await self._drain(comm)
            with patch(
                "orchestration.tool_calls.record_tool_calls",
                side_effect=RuntimeError("rows down"),
            ) as recorder:
                await comm.send_json_to({
                    "type": "turn.cancel", "turn_id": str(paused.pk),
                })
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        pk=paused.pk, state="cancelled",
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(self._turn_frames(
                        seen, turn_id=paused.pk, types={"turn.cancelled"},
                    )),
                )
                frames += await self._drain(comm)
            return paused, frames, recorder

        paused, frames, recorder = self._run(scenario())
        # The audit write was attempted for this pause and failed, so the
        # terminal below is recovery from that failure, not a skipped write.
        self.assertEqual(
            [str(call.args[0]) for call in recorder.call_args_list],
            [str(paused.pk)],
        )
        self.assertEqual(
            len(self._turn_frames(
                frames, turn_id=paused.pk, types={"turn.cancelled"},
            )),
            1,
        )

    def test_a_losing_won_swap_decline_leaves_the_approval_untouched(self):
        from orchestration import coordinator as coordinator_mod
        from orchestration.stream_seq import emit_terminal
        from workflows.models import WorkflowApprovalRecord

        self.llm.queue(_response(
            [_tool("wd", "send_email", {"to": "a@b.c", "body": "hi"})],
            stop_reason="tool_use",
        ))

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi send it")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="paused").exists(),
            ))
            await self.runner.drain(timeout=15)
            paused = await sync_to_async(
                lambda: Turn.objects.get(state="paused")
            )()
            record = await sync_to_async(WorkflowApprovalRecord.objects.get)(
                turn=paused,
            )
            await self._drain(comm)
            real_atransition = coordinator_mod.atransition
            triggered = {"n": 0}

            async def racing(turn_id, version, to_state, **kwargs):
                if (
                    triggered["n"] == 0
                    and str(turn_id) == str(paused.pk)
                    and to_state == "cancelled"
                ):
                    triggered["n"] = 1
                    current = await coordinator_mod.aget_turn(turn_id)
                    if current is not None:
                        won = await real_atransition(
                            str(current.pk), current.version, "cancelled",
                            from_state=current.state, end_reason="user_cancel",
                        )
                        if won:
                            await sync_to_async(emit_terminal)(
                                current.pk, self.room.id, "turn.cancelled",
                                reason="user_cancel", partial=False,
                            )
                return await real_atransition(
                    turn_id, version, to_state, **kwargs,
                )

            with patch.object(coordinator_mod, "atransition", new=racing):
                await self._send(comm, "@kazi no")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        pk=paused.pk, state="cancelled",
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)
                await self._drain(comm)
            return record

        record = self._run(scenario())
        record.refresh_from_db()
        self.assertEqual(record.status, "pending")

    # --- round 6: fail-closed reads, v1 parity, honest losers -----------

    def test_a_failed_pause_read_does_not_fail_open(self):
        # Guard: the later "yes" is delivered and runs nothing; the fail-closed
        # direct CAS already wins before any adopt read.
        from orchestration.models import TurnToolCall
        from workflows.models import WorkflowApprovalRecord

        self.llm.queue(_response(
            [_tool("fr", "send_email", {"to": "a@b.c", "body": "hi"})],
            stop_reason="tool_use",
        ))

        async def scenario():
            comm, _ = await self._connect(hello=True)
            with self._fail_pause_write(), patch(
                "orchestration.coordinator.load_pending_state",
                side_effect=RuntimeError("read down"),
            ):
                await self._send(comm, "@kazi send it")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="cancelled").exists(),
                ))
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(self._turn_frames(
                        seen, types={"turn.cancelled"},
                    )),
                )
                frames += await self._drain(comm)
                before = await sync_to_async(
                    Message.objects.filter(member=self.member).count
                )()
                await self._send(comm, "@kazi yes")
                delivered = await self._wait_for(
                    lambda: Message.objects.filter(
                        member=self.member,
                    ).count() > before
                    and Turn.objects.filter(state="completed").exists()
                )
                await self.runner.drain(timeout=15)
                frames += await self._drain(comm)
            return comm, frames, delivered

        comm, frames, delivered = self._run(scenario())
        turn = Turn.objects.get(state="cancelled")
        turn_frames = self._turn_frames(frames, turn_id=turn.pk)
        self._assert_contiguous(self, turn_frames)
        terminals = [f for f in turn_frames if f["type"] in TERMINAL_TYPES]
        self.assertEqual(
            [f["type"] for f in terminals], ["turn.cancelled"],
        )
        self.assertEqual(terminals[0]["reason"], "pause_not_recorded")
        self.assertEqual(
            WorkflowApprovalRecord.objects.get(turn=turn).status,
            "cancelled",
        )
        self.assertFalse(TurnToolCall.objects.filter(
            turn=turn, status="skipped",
        ).exists())
        self.assertTrue(delivered, "the later yes was never delivered")
        self.assertEqual(self.execute_tool.await_count, 0)

    def _v1_chunks(self, frames):
        return [
            (f.get("chunk"), f.get("is_final", False))
            for f in frames if f.get("command") == "ai_stream"
        ]

    @staticmethod
    def _v1_frames_done(seen):
        # The saved frame is the list's last member; waiting for it (not the
        # final chunk) keeps the whole-list comparison off a quiet window.
        return any(
            f.get("command") == "ai_message_saved"
            for f in seen
        )

    @staticmethod
    def _saved_line_done(seen, line):
        return any(
            f.get("command") == "ai_message_saved"
            and (f.get("message") or {}).get("content") == line
            for f in seen
        )

    def _v1_echo(self):
        return {
            "command": "new_message",
            "message": {
                "id": "<id>", "member": self.user.username,
                "content": "@kazi hi", "timestamp": "<timestamp>",
                "parent_id": None,
            },
        }

    def _v1_planning(self):
        return {
            "command": "orchestration_step",
            "event": {
                "step_id": "<id>", "phase": "planning", "state": "started",
                "message": "Thinking…", "timestamp": "<timestamp>",
            },
        }

    def _v1_done(self):
        return {
            "command": "orchestration_step",
            "event": {
                "step_id": "<id>", "phase": "done", "state": "completed",
                "message": "Request complete.", "timestamp": "<timestamp>",
            },
        }

    def _v1_saved(self, content):
        return {
            "command": "ai_message_saved",
            "message": {
                "id": "<id>", "member": "kazi", "content": content,
                "timestamp": "<timestamp>", "parent_id": None,
            },
        }

    def _plain_v1_expected(self):
        return [
            self._v1_echo(),
            self._v1_planning(),
            {"command": "ai_stream", "chunk": "Let me check the files. ",
             "is_final": False},
            self._v1_done(),
            {"command": "ai_stream", "chunk": "Hi", "is_final": True},
            self._v1_saved("Let me check the files. Hi"),
        ]

    def _stop_v1_expected(self):
        stop = (
            "Hi\n\n[Harness: you stopped this turn. The step that was "
            "already running finished, and nothing after it ran.]"
        )
        return [
            self._v1_echo(),
            self._v1_planning(),
            {"command": "ai_stream", "chunk": "Let me check the files. ",
             "is_final": False},
            {"command": "ai_stream", "chunk": stop, "is_final": False},
            self._v1_done(),
            {"command": "ai_stream", "chunk": "", "is_final": True},
            self._v1_saved(
                "Let me check the files. "
                + stop
            ),
        ]

    def _text_loop(self, reason):
        from orchestration.agent_loop import AgentEvent

        async def loop_events(**_kwargs):
            yield AgentEvent(
                "text_delta",
                {"text": "Let me check the files. ", "channel": "answer"},
            )
            yield AgentEvent("text_delta", {"text": "Hi", "channel": "answer"})
            yield AgentEvent("done", {"end_reason": reason})

        return loop_events

    def test_v1_stays_byte_identical_on_a_budget_failure(self):
        events = []

        def record(name, payload=None):
            events.append((name, payload))

        async def scenario():
            comm, _ = await self._connect(hello=False)
            with patch(
                "orchestration.coordinator.run_agent_loop",
                new=self._text_loop("budget"),
            ), patch(
                "orchestration.coordinator.has_pending_budget_state",
                new=AsyncMock(return_value=False),
            ), patch(
                "orchestration.coordinator.record_event", new=record,
            ):
                await self._send(comm, "@kazi hi")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="failed").exists(),
                ))
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm, done=self._v1_frames_done,
                )
                frames += await self._drain(comm)
                return frames

        frames = self._run(scenario())
        self.assertEqual(
            [normalise(f) for f in frames], self._plain_v1_expected(),
        )
        stream = [
            payload for name, payload in events
            if name == "progress_event" and (payload or {}).get("phase") == "stream"
        ]
        self.assertEqual(stream[-1]["chunks"], 2)
        self.assertEqual(
            stream[-1]["chars"],
            len("Let me check the files. ") + len("Hi"),
        )

    def test_v1_stays_byte_identical_on_a_normal_short_tail(self):
        async def scenario():
            comm, _ = await self._connect(hello=False)
            with patch(
                "orchestration.coordinator.run_agent_loop",
                new=self._text_loop("finished"),
            ):
                await self._send(comm, "@kazi hi")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="completed").exists(),
                ))
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm, done=self._v1_frames_done,
                )
                frames += await self._drain(comm)
                return frames

        frames = self._run(scenario())
        self.assertEqual(
            [normalise(f) for f in frames], self._plain_v1_expected(),
        )

    def test_v1_stays_byte_identical_on_a_stop(self):
        async def scenario():
            comm, _ = await self._connect(hello=False)
            with patch(
                "orchestration.coordinator.run_agent_loop",
                new=self._text_loop("lease_lost"),
            ), patch(
                "orchestration.coordinator._user_cancel_ending",
                new=AsyncMock(return_value=True),
            ):
                await self._send(comm, "@kazi hi")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="cancelled").exists(),
                ))
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm, done=self._v1_frames_done,
                )
                frames += await self._drain(comm)
                return frames

        frames = self._run(scenario())
        self.assertEqual(
            [normalise(f) for f in frames], self._stop_v1_expected(),
        )

    @override_settings(TURN_SHUTDOWN_GRACE_SECONDS=1)
    def test_the_shutdown_flush_is_bounded(self):
        from orchestration.coordinator import _end_unexpected_turn
        from orchestration.turns import TurnRef
        from chatbot.stream_protocol import TextSegment

        class _FlushHangingSink:
            def __init__(self):
                self.terminals = []

            async def emit(self, event):
                if event.kind == "terminal":
                    self.terminals.append(event)
                    return True
                await asyncio.sleep(30)
                return True

            async def emit_v2_only(self, event):
                await asyncio.sleep(30)
                return True

        async def scenario():
            turn = await sync_to_async(self._create_turn)("running")
            ref = TurnRef(
                id=str(turn.pk), version=turn.version, state="running",
            )
            sink = _FlushHangingSink()
            loop = asyncio.get_running_loop()
            started = loop.time()
            try:
                await asyncio.wait_for(
                    _end_unexpected_turn(
                        {"ref": ref, "settled": False},
                        {"buffer": [TextSegment("text", "answer", "Hi")]},
                        "cancelled", room_id=self.room.id, sink=sink,
                    ),
                    timeout=5,
                )
            except BaseException as exc:
                self.fail(
                    "shutdown flush was not bounded: "
                    f"{type(exc).__name__}"
                )
            return loop.time() - started, sink

        elapsed, sink = self._run(scenario())
        self.assertLess(elapsed, 3.0)
        self.assertEqual(len(sink.terminals), 1)

    def test_a_lost_decline_saves_and_announces_the_short_line(self):
        from orchestration import coordinator as coordinator_mod
        from orchestration.stream_seq import emit_terminal

        self.llm.queue(_response(
            [_tool("ld2", "send_email", {"to": "a@b.c", "body": "hi"})],
            stop_reason="tool_use",
        ))

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi send it")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="paused").exists(),
            ))
            await self.runner.drain(timeout=15)
            paused = await sync_to_async(
                lambda: Turn.objects.get(state="paused")
            )()
            await self._drain(comm)
            real_atransition = coordinator_mod.atransition
            triggered = {"n": 0}

            async def racing(turn_id, version, to_state, **kwargs):
                if (
                    triggered["n"] == 0
                    and str(turn_id) == str(paused.pk)
                    and to_state == "cancelled"
                ):
                    triggered["n"] = 1
                    current = await coordinator_mod.aget_turn(turn_id)
                    if current is not None:
                        won = await real_atransition(
                            str(current.pk), current.version, "cancelled",
                            from_state=current.state, end_reason="user_cancel",
                        )
                        if won:
                            await sync_to_async(emit_terminal)(
                                current.pk, self.room.id, "turn.cancelled",
                                reason="user_cancel", partial=False,
                            )
                return await real_atransition(
                    turn_id, version, to_state, **kwargs,
                )

            with patch.object(coordinator_mod, "atransition", new=racing):
                await self._send(comm, "@kazi no")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        pk=paused.pk, state="cancelled",
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)
                # Wait for both frames asserted below: the winner's terminal
                # and the loser's saved line, which lands after it.
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(self._turn_frames(
                        seen, turn_id=paused.pk, types=TERMINAL_TYPES,
                    )) and self._saved_line_done(
                        seen, _DECLINED_ALREADY_ANSWERED,
                    ),
                )
                frames += await self._drain(comm)
            return paused, frames

        paused, frames = self._run(scenario())
        saved = [
            text for text in self._kazi_texts()
            if _DECLINED_ALREADY_ANSWERED in text
        ]
        self.assertEqual(saved, [_DECLINED_ALREADY_ANSWERED])
        announced = [
            f for f in frames
            if f.get("command") == "ai_message_saved"
            and (f.get("message") or {}).get("content")
            == _DECLINED_ALREADY_ANSWERED
        ]
        self.assertEqual(len(announced), 1)
        turn_frames = self._turn_frames(frames, turn_id=paused.pk)
        terminal_at = next(
            i for i, f in enumerate(turn_frames)
            if f["type"] in TERMINAL_TYPES
        )
        self.assertEqual(turn_frames[terminal_at + 1:], [])

    @override_settings(KAZI_STREAM_V2=False)
    def test_a_refused_handshake_joins_nothing(self):
        from channels.layers import get_channel_layer

        from chatbot.consumers import ChatConsumer

        real_disconnect = ChatConsumer.disconnect
        disconnects = []

        async def tracked_disconnect(consumer, code):
            disconnects.append(code)
            return await real_disconnect(consumer, code)

        async def scenario():
            app = _ForceUser(
                URLRouter(chatbot.routing.websocket_urlpatterns), self.user,
            )
            comm = WebsocketCommunicator(
                app, f"/ws/chat/{self.room.id}/",
                subprotocols=["kazi.v2"],
            )
            layer = get_channel_layer()
            # Connect and disconnect on the same loop, so the consumer's own
            # disconnect handler is the one that runs.
            with patch.object(
                layer, "group_add", new=AsyncMock(),
            ) as group_add, patch(
                "chatbot.presence.connect",
                new=AsyncMock(return_value=(False, set())),
            ) as presence_connect, patch(
                "chatbot.presence.disconnect", new=AsyncMock(),
            ) as presence_disconnect, patch.object(
                ChatConsumer, "_broadcast_presence", new=AsyncMock(),
            ) as broadcast, patch.object(
                ChatConsumer, "disconnect", new=tracked_disconnect,
            ):
                connected, chosen = await comm.connect(timeout=5)
                await comm.disconnect()
            return (
                connected, chosen, group_add, presence_connect,
                presence_disconnect, broadcast,
            )

        (
            connected, chosen, group_add, presence_connect,
            presence_disconnect, broadcast,
        ) = self._run(scenario())
        self.assertFalse(connected)
        self.assertEqual(chosen, 4004)
        self.assertEqual(group_add.await_count, 0)
        self.assertEqual(presence_connect.await_count, 0)
        self.assertEqual(len(disconnects), 1)
        self.assertEqual(presence_disconnect.await_count, 0)
        self.assertEqual(broadcast.await_count, 0)

    def test_a_failed_pause_store_ends_without_another_read(self):
        # Every coordinator read after the failed store fails here. The
        # fail-closed path must not need one: the direct CAS against the loop's
        # own pause write ends the turn. (The adopt fallback is reached only
        # when that CAS lost to another writer, which then owns the terminal.)
        from workflows.models import WorkflowApprovalRecord

        self.llm.queue(_response(
            [_tool("fa", "send_email", {"to": "a@b.c", "body": "hi"})],
            stop_reason="tool_use",
        ))
        reads = {"n": 0}
        store = {"failed": False}

        async def scenario():
            comm, _ = await self._connect(hello=True)
            from orchestration import coordinator as coordinator_mod

            real_aget = coordinator_mod.aget_turn

            def failing_store(*args, **kwargs):
                store["failed"] = True
                return False

            async def reads_down_after_the_store(turn_id):
                # Reads before the pause (the stop checks at the pause edge)
                # work; every read after the failed store fails.
                if not store["failed"]:
                    return await real_aget(turn_id)
                reads["n"] += 1
                raise RuntimeError("coordinator read down")

            with patch(
                "orchestration.stream_seq.persist_run_seq", new=failing_store,
            ), patch.object(
                coordinator_mod, "aget_turn", new=reads_down_after_the_store,
            ):
                await self._send(comm, "@kazi send it")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="cancelled").exists(),
                ))
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(self._turn_frames(
                        seen, types={"turn.cancelled"},
                    )),
                )
                frames += await self._drain(comm)
            reads_by_the_first_turn = reads["n"]
            with self._fail_pause_write():
                before = await sync_to_async(
                    Message.objects.filter(member=self.member).count
                )()
                await self._send(comm, "@kazi yes")
                delivered = await self._wait_for(
                    lambda: Message.objects.filter(
                        member=self.member,
                    ).count() > before
                    and Turn.objects.filter(state="completed").exists()
                )
                await self.runner.drain(timeout=15)
                frames += await self._drain(comm)
            return frames, delivered, reads_by_the_first_turn

        frames, delivered, reads_by_the_first_turn = self._run(scenario())
        turn = Turn.objects.get(state="cancelled")
        turn_frames = self._turn_frames(frames, turn_id=turn.pk)
        self._assert_contiguous(self, turn_frames)
        terminals = [f for f in turn_frames if f["type"] in TERMINAL_TYPES]
        self.assertEqual(
            [(f["type"], f.get("reason")) for f in terminals],
            [("turn.cancelled", "pause_not_recorded")],
        )
        # The ending above needed no read after the store: none was attempted.
        self.assertEqual(reads_by_the_first_turn, 0)
        self.assertEqual(
            WorkflowApprovalRecord.objects.get(turn=turn).status,
            "cancelled",
        )
        self.assertTrue(delivered, "the later yes was never delivered")
        self.assertEqual(self.execute_tool.await_count, 0)

    def test_the_stop_line_race_has_one_terminal(self):
        from orchestration import coordinator as coordinator_mod
        from orchestration.coordinator import STOP_ENDED_REPLY_LINE
        from orchestration.stream_seq import emit_terminal

        async def scenario():
            comm, _ = await self._connect(hello=True)
            real_atransition = coordinator_mod.atransition
            triggered = {"n": 0}

            async def racing(turn_id, version, to_state, **kwargs):
                # A concurrent writer ends the row between the stop being seen
                # and this writer's CAS; the winner emits the one terminal.
                if triggered["n"] == 0 and to_state == "cancelled":
                    triggered["n"] = 1
                    current = await coordinator_mod.aget_turn(turn_id)
                    if current is not None:
                        won = await real_atransition(
                            str(current.pk), current.version, "cancelled",
                            from_state=current.state, end_reason="user_cancel",
                        )
                        if won:
                            await sync_to_async(emit_terminal)(
                                current.pk, self.room.id, "turn.cancelled",
                                reason="user_cancel", partial=False,
                            )
                return await real_atransition(
                    turn_id, version, to_state, **kwargs,
                )

            with patch(
                "orchestration.coordinator.run_agent_loop",
                new=self._text_loop("lease_lost"),
            ), patch(
                "orchestration.coordinator._user_cancel_ending",
                new=AsyncMock(return_value=True),
            ), patch.object(coordinator_mod, "atransition", new=racing):
                await self._send(comm, "@kazi hi")
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(
                        self._turn_frames(seen, types=TERMINAL_TYPES)
                    ),
                )
                frames += await self._drain(comm)
            return frames

        frames = self._run(scenario())
        turn = Turn.objects.order_by("created_at").first()
        terminals = self._turn_frames(
            frames, turn_id=turn.pk, types=TERMINAL_TYPES,
        )
        self.assertEqual(
            [f["type"] for f in terminals], ["turn.cancelled"],
        )
        texts = [
            f.get("chunk") or "" for f in frames
            if f.get("command") == "ai_stream"
        ]
        self.assertFalse(any(
            STOP_ENDED_REPLY_LINE.lstrip() in text for text in texts
        ))
        # This socket is v2, so the line would come as a typed notice or a
        # text delta, before or after the terminal: neither may carry it.
        turn_frames = self._turn_frames(frames, turn_id=turn.pk)
        self.assertFalse(any(
            STOP_ENDED_REPLY_LINE.strip() in (f.get("text") or "")
            for f in turn_frames
        ))
        # Nothing renders under the losing turn after the winner's terminal.
        terminal_at = next(
            i for i, f in enumerate(turn_frames)
            if f["type"] in TERMINAL_TYPES
        )
        self.assertEqual(turn_frames[terminal_at + 1:], [])
        # The loser also saves no stop line in the reply.
        self.assertFalse(any(
            STOP_ENDED_REPLY_LINE.lstrip() in text
            for text in self._turn_reply_texts(turn.pk)
        ))

    def test_the_end_resume_stopped_race_has_one_terminal(self):
        from orchestration import coordinator as coordinator_mod
        from orchestration.stream_seq import emit_terminal
        from orchestration.turns import PauseContinuationStopped

        self.llm.queue(_response(
            [_tool("ers", "send_email", {"to": "a@b.c", "body": "hi"})],
            stop_reason="tool_use",
        ))

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi send it")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="paused").exists(),
            ))
            await self.runner.drain(timeout=15)
            paused = await sync_to_async(
                lambda: Turn.objects.get(state="paused")
            )()
            await self._drain(comm)
            real_atransition = coordinator_mod.atransition
            triggered = {"n": 0}

            async def racing(turn_id, version, to_state, **kwargs):
                # The placeholder (the "yes" turn) loses to a concurrent
                # writer; the paused turn still ends through this writer.
                if (
                    triggered["n"] == 0
                    and to_state == "cancelled"
                    and str(turn_id) != str(paused.pk)
                ):
                    triggered["n"] = 1
                    current = await coordinator_mod.aget_turn(turn_id)
                    if current is not None:
                        won = await real_atransition(
                            str(current.pk), current.version, "cancelled",
                            from_state=current.state, end_reason="user_cancel",
                        )
                        if won:
                            await sync_to_async(emit_terminal)(
                                current.pk, self.room.id, "turn.cancelled",
                                reason="user_cancel", partial=False,
                            )
                return await real_atransition(
                    turn_id, version, to_state, **kwargs,
                )

            with patch(
                "chatbot.turn_runner.continue_pause_turn",
                side_effect=PauseContinuationStopped("paused"),
            ), patch.object(coordinator_mod, "atransition", new=racing):
                await self._send(comm, "@kazi yes")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        pk=paused.pk, state="cancelled",
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(self._turn_frames(
                        seen, turn_id=paused.pk, types={"turn.cancelled"},
                    )),
                )
                frames += await self._drain(comm)
            return paused, frames

        paused, frames = self._run(scenario())
        paused_terminals = self._turn_frames(
            frames, turn_id=paused.pk, types=TERMINAL_TYPES,
        )
        self.assertEqual(
            [f["type"] for f in paused_terminals], ["turn.cancelled"],
        )
        texts = [
            f.get("chunk") or "" for f in frames
            if f.get("command") == "ai_stream"
        ]
        self.assertFalse(any(
            "you stopped this turn" in text for text in texts
        ))
        # Every turn gets at most one terminal, and the losing placeholder
        # still gets exactly the winner's one.
        all_turns = list(Turn.objects.all())
        for turn in all_turns:
            terminals = self._turn_frames(
                frames, turn_id=turn.pk, types=TERMINAL_TYPES,
            )
            self.assertLessEqual(len(terminals), 1, str(turn.pk))
        placeholder = next(
            turn for turn in all_turns if str(turn.pk) != str(paused.pk)
        )
        self.assertEqual(
            len(self._turn_frames(
                frames, turn_id=placeholder.pk, types=TERMINAL_TYPES,
            )),
            1,
        )
        for turn in (paused, placeholder):
            turn_frames = self._turn_frames(frames, turn_id=turn.pk)
            terminal_at = next(
                i for i, f in enumerate(turn_frames)
                if f["type"] in TERMINAL_TYPES
            )
            self.assertEqual(turn_frames[terminal_at + 1:], [])

    def test_the_end_resume_loser_emits_no_terminal_event(self):
        from chatbot import turn_runner as runner_mod
        from orchestration import coordinator as coordinator_mod
        from orchestration.stream_seq import emit_terminal
        from orchestration.turns import PauseContinuationStopped

        self.llm.queue(_response(
            [_tool("ers2", "send_email", {"to": "a@b.c", "body": "hi"})],
            stop_reason="tool_use",
        ))
        recorded = []

        async def scenario():
            real_build = runner_mod.build_stream_sink

            def build_recording(*args, **kwargs):
                sink = real_build(*args, **kwargs)
                real_emit = sink.emit

                async def emit(event):
                    if getattr(event, "kind", None) == "terminal":
                        recorded.append(str(
                            (event.data or {}).get("turn_id") or ""
                        ))
                    return await real_emit(event)

                sink.emit = emit
                return sink

            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi send it")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="paused").exists(),
            ))
            await self.runner.drain(timeout=15)
            paused = await sync_to_async(
                lambda: Turn.objects.get(state="paused")
            )()
            await self._drain(comm)
            real_atransition = coordinator_mod.atransition
            triggered = {"n": 0}

            async def racing(turn_id, version, to_state, **kwargs):
                # The placeholder loses to a concurrent writer; the paused turn
                # still ends through this writer.
                if (
                    triggered["n"] == 0
                    and to_state == "cancelled"
                    and str(turn_id) != str(paused.pk)
                ):
                    triggered["n"] = 1
                    current = await coordinator_mod.aget_turn(turn_id)
                    if current is not None:
                        won = await real_atransition(
                            str(current.pk), current.version, "cancelled",
                            from_state=current.state, end_reason="user_cancel",
                        )
                        if won:
                            await sync_to_async(emit_terminal)(
                                current.pk, self.room.id, "turn.cancelled",
                                reason="user_cancel", partial=False,
                            )
                return await real_atransition(
                    turn_id, version, to_state, **kwargs,
                )

            with patch.object(
                runner_mod, "build_stream_sink", new=build_recording,
            ), patch(
                "chatbot.turn_runner.continue_pause_turn",
                side_effect=PauseContinuationStopped("paused"),
            ), patch.object(coordinator_mod, "atransition", new=racing):
                await self._send(comm, "@kazi yes")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        pk=paused.pk, state="cancelled",
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(self._turn_frames(
                        seen, turn_id=paused.pk, types={"turn.cancelled"},
                    )),
                )
                frames += await self._drain(comm)
            return paused, frames

        paused, frames = self._run(scenario())
        # The loser (the placeholder) must reach no terminal into the sink, even
        # though the adapter would otherwise drop it.
        self.assertEqual(recorded, [])
        paused_terminals = self._turn_frames(
            frames, turn_id=paused.pk, types=TERMINAL_TYPES,
        )
        self.assertEqual(
            [f["type"] for f in paused_terminals], ["turn.cancelled"],
        )

    def _budget_decline_loser(self, *, hello):
        from orchestration import coordinator as coordinator_mod
        from orchestration.stream_seq import emit_terminal

        self.llm.queue(_response(
            [_tool("bdl", "request_more_budget", {"reason": "need more"})],
            stop_reason="tool_use",
        ))

        async def scenario():
            comm, _ = await self._connect(hello=hello)
            with override_settings(
                AGENT_TURN_TOKEN_BUDGET=10,
                AGENT_TURN_TOKEN_BUDGET_MAX=100000,
            ):
                await self._send(comm, "@kazi keep going")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="paused").exists(),
            ))
            await self.runner.drain(timeout=15)
            paused = await sync_to_async(
                lambda: Turn.objects.get(state="paused")
            )()
            await self._drain(comm)
            real_atransition = coordinator_mod.atransition
            triggered = {"n": 0}

            async def racing(turn_id, version, to_state, **kwargs):
                if (
                    triggered["n"] == 0
                    and str(turn_id) == str(paused.pk)
                    and to_state == "cancelled"
                ):
                    triggered["n"] = 1
                    current = await coordinator_mod.aget_turn(turn_id)
                    if current is not None:
                        won = await real_atransition(
                            str(current.pk), current.version, "cancelled",
                            from_state=current.state, end_reason="user_cancel",
                        )
                        if won:
                            await sync_to_async(emit_terminal)(
                                current.pk, self.room.id, "turn.cancelled",
                                reason="user_cancel", partial=False,
                            )
                return await real_atransition(
                    turn_id, version, to_state, **kwargs,
                )

            with patch.object(coordinator_mod, "atransition", new=racing):
                await self._send(comm, "@kazi no")
                self.assertTrue(await self._wait_for(
                    lambda: any(
                        _DECLINED_ALREADY_ANSWERED in text
                        for text in self._kazi_texts()
                    ),
                ))
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm,
                    done=lambda seen: self._saved_line_done(
                        seen, _DECLINED_ALREADY_ANSWERED,
                    ),
                )
                frames += await self._drain(comm)
            return frames

        return scenario

    def test_the_budget_decline_loser_saves_the_line_in_a_v2_room(self):
        frames = self._run(self._budget_decline_loser(hello=True)())
        saved = [
            text for text in self._kazi_texts()
            if _DECLINED_ALREADY_ANSWERED in text
        ]
        self.assertEqual(saved, [_DECLINED_ALREADY_ANSWERED])
        self.assertTrue(any(
            f.get("command") == "ai_message_saved"
            and (f.get("message") or {}).get("content")
            == _DECLINED_ALREADY_ANSWERED
            for f in frames
        ))

    def test_the_budget_decline_loser_saves_the_line_in_a_v1_room(self):
        frames = self._run(self._budget_decline_loser(hello=False)())
        saved = [
            text for text in self._kazi_texts()
            if _DECLINED_ALREADY_ANSWERED in text
        ]
        self.assertEqual(saved, [_DECLINED_ALREADY_ANSWERED])
        self.assertTrue(any(
            f.get("command") == "ai_message_saved"
            and (f.get("message") or {}).get("content")
            == _DECLINED_ALREADY_ANSWERED
            for f in frames
        ))
        self.assertFalse(any(f.get("v") == 2 for f in frames))

    def test_the_adopt_lost_decline_keeps_main_wording(self):
        from orchestration.turns import PauseContinuationLost

        self.llm.queue(_response(
            [_tool("al", "send_email", {"to": "a@b.c", "body": "hi"})],
            stop_reason="tool_use",
        ))

        async def scenario():
            comm, _ = await self._connect(hello=False)
            await self._send(comm, "@kazi send it")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="paused").exists(),
            ))
            await self.runner.drain(timeout=15)
            await self._drain(comm)
            with patch(
                "chatbot.turn_runner.continue_pause_turn",
                side_effect=PauseContinuationLost("paused"),
            ):
                await self._send(comm, "@kazi no")
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm,
                    done=lambda seen: any(
                        f.get("command") == "ai_message_saved"
                        or (
                            f.get("command") == "ai_stream"
                            and f.get("is_final")
                        )
                        for f in seen
                    ),
                )
                frames += await self._drain(comm)
                return frames

        frames = self._run(scenario())
        line = (
            "This turn was already resumed elsewhere. Nothing further was run."
        )
        self.assertEqual([normalise(f) for f in frames], [
            {
                "command": "new_message",
                "message": {
                    "id": "<id>", "member": self.user.username,
                    "content": "@kazi no", "timestamp": "<timestamp>",
                    "parent_id": None,
                },
            },
            {"command": "ai_stream", "chunk": line, "is_final": False},
            self._v1_done(),
            {"command": "ai_stream", "chunk": "", "is_final": True},
            self._v1_saved(line),
        ])
        self.assertFalse(any(
            _DECLINED_ALREADY_ANSWERED in text for text in self._kazi_texts()
        ))

    def test_the_error_branch_flush_cancel_still_sends_the_terminal(self):
        from chatbot.stream_protocol import TextSegment
        from orchestration.coordinator import _end_unexpected_turn
        from orchestration.turns import TurnRef

        class _CancellingSink:
            def __init__(self):
                self.terminals = []

            async def emit(self, event):
                if event.kind == "terminal":
                    self.terminals.append(event)
                return True

            async def emit_v2_only(self, event):
                raise asyncio.CancelledError()

        async def scenario():
            turn = await sync_to_async(self._create_turn)("running")
            ref = TurnRef(
                id=str(turn.pk), version=turn.version, state="running",
            )
            sink = _CancellingSink()
            try:
                await _end_unexpected_turn(
                    {"ref": ref, "settled": False},
                    {"buffer": [TextSegment("text", "answer", "Hi")]},
                    "error", room_id=self.room.id, sink=sink,
                )
            except BaseException as exc:
                self.fail(
                    f"{type(exc).__name__} escaped the error branch"
                )
            return sink

        sink = self._run(scenario())
        self.assertEqual(len(sink.terminals), 1)

    def test_emit_v1_only_carries_no_stale_v2_frames(self):
        from chatbot.stream_protocol import (
            GroupStreamTransport,
            TextSegment,
            TurnEvent,
            build_stream_sink,
        )

        class _Layer:
            def __init__(self):
                self.messages = []

            async def group_send(self, group, message):
                self.messages.append(message)

        async def scenario():
            layer = _Layer()
            transport = GroupStreamTransport(layer, "chat_test")
            sink = build_stream_sink(
                transport.send_chunk, transport.send_step,
                v2_transport=transport,
            )
            transport.v2 = [{
                "v": 2, "type": "turn.failed", "turn_id": "gone", "seq": 4,
            }]
            await sink.emit_v1_only(TurnEvent(
                kind="text", text="Hi",
                segments=[TextSegment("text", "answer", "Hi")],
            ))
            return layer.messages

        messages = self._run(scenario())
        chunks = [m for m in messages if m.get("type") == "ai_stream_chunk"]
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0].get("v2"), [])

    def _direct_cas_raises_once(self):
        from orchestration import coordinator as coordinator_mod

        real_atransition = coordinator_mod.atransition
        calls = {"n": 0}

        async def flaky(turn_id, version, to_state, **kwargs):
            if to_state == "cancelled" and calls["n"] == 0:
                calls["n"] = 1
                raise RuntimeError("cas blip")
            return await real_atransition(
                turn_id, version, to_state, **kwargs,
            )

        return flaky

    def test_a_direct_cas_error_retries_and_fails_closed(self):
        from workflows.models import WorkflowApprovalRecord

        self.llm.queue(_response(
            [_tool("cr", "send_email", {"to": "a@b.c", "body": "hi"})],
            stop_reason="tool_use",
        ))

        async def scenario():
            comm, _ = await self._connect(hello=True)
            with self._fail_pause_write(), patch(
                "orchestration.coordinator.atransition",
                new=self._direct_cas_raises_once(),
            ):
                await self._send(comm, "@kazi send it")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="cancelled").exists(),
                ))
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(self._turn_frames(
                        seen, types={"turn.cancelled"},
                    )),
                )
                frames += await self._drain(comm)
                before = await sync_to_async(
                    Message.objects.filter(member=self.member).count
                )()
                await self._send(comm, "@kazi yes")
                delivered = await self._wait_for(
                    lambda: Message.objects.filter(
                        member=self.member,
                    ).count() > before
                    and Turn.objects.filter(state="completed").exists()
                )
                await self.runner.drain(timeout=15)
                frames += await self._drain(comm)
            return frames, delivered

        frames, delivered = self._run(scenario())
        turn = Turn.objects.get(state="cancelled")
        turn_frames = self._turn_frames(frames, turn_id=turn.pk)
        self._assert_contiguous(self, turn_frames)
        terminals = [f for f in turn_frames if f["type"] in TERMINAL_TYPES]
        self.assertEqual(
            [f["type"] for f in terminals], ["turn.cancelled"],
        )
        self.assertEqual(
            WorkflowApprovalRecord.objects.get(turn=turn).status,
            "cancelled",
        )
        self.assertTrue(delivered, "the later yes was never delivered")
        self.assertEqual(self.execute_tool.await_count, 0)

    def test_a_direct_cas_error_plus_adopt_read_error_still_cancels(self):
        from orchestration import coordinator as coordinator_mod
        from workflows.models import WorkflowApprovalRecord

        self.llm.queue(_response(
            [_tool("cr2", "send_email", {"to": "a@b.c", "body": "hi"})],
            stop_reason="tool_use",
        ))

        async def scenario():
            comm, _ = await self._connect(hello=True)
            real_aget = coordinator_mod.aget_turn
            calls = {"n": 0}

            async def flaky_aget(turn_id):
                calls["n"] += 1
                if calls["n"] >= 3:
                    raise RuntimeError("adopt read down")
                return await real_aget(turn_id)

            with self._fail_pause_write(), patch.object(
                coordinator_mod, "atransition",
                new=self._direct_cas_raises_once(),
            ), patch.object(coordinator_mod, "aget_turn", new=flaky_aget):
                await self._send(comm, "@kazi send it")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="cancelled").exists(),
                ))
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(self._turn_frames(
                        seen, types={"turn.cancelled"},
                    )),
                )
                frames += await self._drain(comm)
                before = await sync_to_async(
                    Message.objects.filter(member=self.member).count
                )()
                await self._send(comm, "@kazi yes")
                delivered = await self._wait_for(
                    lambda: Message.objects.filter(
                        member=self.member,
                    ).count() > before
                    and Turn.objects.filter(state="completed").exists()
                )
                await self.runner.drain(timeout=15)
                frames += await self._drain(comm)
            return frames, delivered

        frames, delivered = self._run(scenario())
        turn = Turn.objects.get(state="cancelled")
        turn_frames = self._turn_frames(frames, turn_id=turn.pk)
        self._assert_contiguous(self, turn_frames)
        terminals = [f for f in turn_frames if f["type"] in TERMINAL_TYPES]
        self.assertEqual(
            [f["type"] for f in terminals], ["turn.cancelled"],
        )
        self.assertEqual(
            WorkflowApprovalRecord.objects.get(turn=turn).status,
            "cancelled",
        )
        self.assertTrue(delivered, "the later yes was never delivered")
        self.assertEqual(self.execute_tool.await_count, 0)

    @override_settings(TURN_SHUTDOWN_GRACE_SECONDS=1)
    def test_the_error_branch_terminal_emit_is_bounded(self):
        from chatbot.stream_protocol import TextSegment
        from orchestration.coordinator import _end_unexpected_turn
        from orchestration.turns import TurnRef

        class _HangingTerminalSink:
            async def emit(self, event):
                await asyncio.sleep(30)
                return True

            async def emit_v2_only(self, event):
                return True

        async def scenario():
            turn = await sync_to_async(self._create_turn)("running")
            ref = TurnRef(
                id=str(turn.pk), version=turn.version, state="running",
            )
            loop = asyncio.get_running_loop()
            started = loop.time()
            try:
                await asyncio.wait_for(
                    _end_unexpected_turn(
                        {"ref": ref, "settled": False},
                        {"buffer": [TextSegment("text", "answer", "Hi")]},
                        "error", room_id=self.room.id,
                        sink=_HangingTerminalSink(),
                    ),
                    timeout=5,
                )
            except BaseException as exc:
                self.fail(
                    "error terminal emit was not bounded: "
                    f"{type(exc).__name__}"
                )
            return loop.time() - started

        elapsed = self._run(scenario())
        self.assertLess(elapsed, 3.0)

    def _direct_cas_commits_then_raises(self, first_result):
        from orchestration import coordinator as coordinator_mod

        real_atransition = coordinator_mod.atransition
        calls = {"n": 0}

        async def flaky(turn_id, version, to_state, **kwargs):
            if to_state == "cancelled" and calls["n"] == 0:
                calls["n"] = 1
                # Recorded for the test to assert outside this handler: the
                # write must really commit before the error is raised.
                first_result.append(await real_atransition(
                    turn_id, version, to_state, **kwargs,
                ))
                raise RuntimeError("connection dropped after the commit")
            return await real_atransition(
                turn_id, version, to_state, **kwargs,
            )

        return flaky

    def test_a_committed_then_raised_pause_cas_still_ends_once(self):
        from chatbot.test_stream_endings import _CONFIRM_PROMPT
        from workflows.models import WorkflowApprovalRecord

        self.llm.queue(_response(
            [_tool("crc", "send_email", {"to": "a@b.c", "body": "hi"})],
            stop_reason="tool_use",
        ))

        first_result = []

        async def scenario():
            comm, _ = await self._connect(hello=True)
            with self._fail_pause_write(), patch(
                "orchestration.coordinator.atransition",
                new=self._direct_cas_commits_then_raises(first_result),
            ):
                await self._send(comm, "@kazi send it")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="cancelled").exists(),
                ))
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(self._turn_frames(
                        seen, types={"turn.cancelled"},
                    )),
                )
                frames += await self._drain(comm)
                before = await sync_to_async(
                    Message.objects.filter(member=self.member).count
                )()
                await self._send(comm, "@kazi yes")
                delivered = await self._wait_for(
                    lambda: Message.objects.filter(
                        member=self.member,
                    ).count() > before
                    and Turn.objects.filter(state="completed").exists()
                )
                await self.runner.drain(timeout=15)
                frames += await self._drain(comm)
            return frames, delivered

        frames, delivered = self._run(scenario())
        # The first CAS committed, then raised: this is recovery from a write
        # that landed, not a retry after a write that lost.
        self.assertEqual(first_result, [True])
        turn = Turn.objects.get(state="cancelled")
        turn_frames = self._turn_frames(frames, turn_id=turn.pk)
        self._assert_contiguous(self, turn_frames)
        terminals = [f for f in turn_frames if f["type"] in TERMINAL_TYPES]
        self.assertEqual(
            [f["type"] for f in terminals], ["turn.cancelled"],
        )
        self.assertEqual(terminals[0]["reason"], "pause_not_recorded")
        notices = [
            f for f in turn_frames
            if f["type"] == "notice"
            and f.get("text") == _UNRECORDED_PAUSE_NOTICE
        ]
        self.assertEqual(len(notices), 1)
        self.assertLess(
            turn_frames.index(notices[0]), turn_frames.index(terminals[0]),
        )
        reply = self._turn_reply_texts(turn.pk)[-1]
        self.assertEqual(
            normalise(reply),
            normalise(_CONFIRM_PROMPT + _UNRECORDED_PAUSE_NOTICE),
        )
        self.assertEqual(
            WorkflowApprovalRecord.objects.get(turn=turn).status,
            "cancelled",
        )
        self.assertTrue(delivered, "the later yes was never delivered")
        self.assertEqual(self.execute_tool.await_count, 0)

    def test_a_raised_pause_cas_never_adopts_another_writers_ending(self):
        # The fail-closed CAS raises before its own commit while a concurrent
        # writer ends the row as the person's cancel. The re-read must see that
        # ending as someone else's: no honest-pause notice, no second terminal,
        # and the loser leaves the approval for the winner.
        from orchestration import coordinator as coordinator_mod
        from orchestration.stream_seq import emit_terminal
        from workflows.models import WorkflowApprovalRecord

        self.llm.queue(_response(
            [_tool("ow", "send_email", {"to": "a@b.c", "body": "hi"})],
            stop_reason="tool_use",
        ))
        real_atransition = coordinator_mod.atransition
        calls = {"n": 0}

        async def other_writer_wins_then_raise(
            turn_id, version, to_state, **kwargs,
        ):
            if to_state == "cancelled" and calls["n"] == 0:
                calls["n"] = 1
                current = await coordinator_mod.aget_turn(turn_id)
                won = await real_atransition(
                    str(current.pk), current.version, "cancelled",
                    from_state=current.state, end_reason="user_cancel",
                )
                if won:
                    await sync_to_async(emit_terminal)(
                        current.pk, self.room.id, "turn.cancelled",
                        reason="user_cancel", partial=False,
                    )
                raise RuntimeError("raised before its own commit")
            return await real_atransition(
                turn_id, version, to_state, **kwargs,
            )

        async def scenario():
            comm, _ = await self._connect(hello=True)
            with self._fail_pause_write(), patch(
                "orchestration.coordinator.atransition",
                new=other_writer_wins_then_raise,
            ):
                await self._send(comm, "@kazi send it")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="cancelled").exists(),
                ))
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(self._turn_frames(
                        seen, types={"turn.cancelled"},
                    )),
                )
                frames += await self._drain(comm)
            return frames

        frames = self._run(scenario())
        self.assertEqual(calls["n"], 1)
        turn = Turn.objects.get(state="cancelled")
        self.assertEqual(turn.end_reason, "user_cancel")
        turn_frames = self._turn_frames(frames, turn_id=turn.pk)
        terminals = [f for f in turn_frames if f["type"] in TERMINAL_TYPES]
        self.assertEqual(
            [(f["type"], f.get("reason")) for f in terminals],
            [("turn.cancelled", "user_cancel")],
        )
        terminal_at = turn_frames.index(terminals[0])
        self.assertEqual(turn_frames[terminal_at + 1:], [])
        self.assertFalse(any(
            f["type"] == "notice" and f.get("text") == _UNRECORDED_PAUSE_NOTICE
            for f in turn_frames
        ))
        self.assertFalse(any(
            _UNRECORDED_PAUSE_NOTICE.strip() in text
            for text in self._kazi_texts()
        ))
        self.assertEqual(
            WorkflowApprovalRecord.objects.get(turn=turn).status, "pending",
        )

    # --- CodeRabbit review 2 -------------------------------------------------

    def test_an_ended_turn_renders_no_resumed_frame_until_reopened(self):
        from chatbot.stream_protocol import TurnEvent, V2Adapter

        self.addCleanup(_reset_run_seqs)
        adapter = V2Adapter()
        adapter.set_turn("t3", next_seq=0, started=False)
        adapter.render(TurnEvent(kind="terminal", data={
            "turn_id": "t3", "frame": "turn.failed",
            "fields": {"reason_code": "error", "partial": False},
        }))
        self.assertEqual(
            adapter.render(TurnEvent(kind="resumed", data={"turn_id": "t3"})),
            [],
        )
        self.assertEqual(
            adapter.render(TurnEvent(
                kind="text", text="late", segments=[], data={"turn_id": "t3"},
            )),
            [],
        )
        # A real resume reopens the turn through set_turn first.
        adapter.set_turn("t3", next_seq=5, started=True)
        frames = adapter.render(
            TurnEvent(kind="resumed", data={"turn_id": "t3"}),
        )
        self.assertEqual(
            [(f["type"], f["seq"]) for f in frames], [("turn.resumed", 5)],
        )

    def test_a_failure_the_loop_wrote_itself_still_gets_its_terminal(self):
        from orchestration import turns as turns_mod
        from orchestration.agent_loop import AgentEvent

        async def loop_events(**kwargs):
            # The first chunk opens the send window; the short tail after it
            # is still buffered when the failure lands.
            yield AgentEvent(
                "text_delta",
                {"text": "Let me check the files. ", "channel": "answer"},
            )
            yield AgentEvent("text_delta", {"text": "Hi", "channel": "answer"})
            # The loop's own fail-closed writer (_fail_turn_now) ends the turn
            # and sends no frame, as when an approval row cannot be saved.
            turn = await turns_mod.aget_turn(kwargs["context"]["turn_id"])
            await turns_mod.atransition(
                str(turn.pk), turn.version, "failed",
                from_state=turn.state, end_reason="approval_not_recorded",
            )
            yield AgentEvent("error", {
                "message": (
                    "I could not record that approval safely, so I did "
                    "not run it. Please try again."
                ),
            })

        async def scenario():
            comm, _ = await self._connect(hello=True)
            with patch(
                "orchestration.coordinator.run_agent_loop", new=loop_events,
            ):
                await self._send(comm, "@kazi hi")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="failed").exists(),
                ))
                await self.runner.drain(timeout=15)
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(
                        self._turn_frames(seen, types=TERMINAL_TYPES)
                    ),
                )
                frames += await self._drain(comm)
            return frames

        frames = self._run(scenario())
        turn = Turn.objects.get(state="failed")
        self.assertEqual(turn.end_reason, "approval_not_recorded")
        turn_frames = self._turn_frames(frames, turn_id=turn.pk)
        self._assert_contiguous(self, turn_frames)
        terminals = [f for f in turn_frames if f["type"] in TERMINAL_TYPES]
        self.assertEqual(
            [(f["type"], f.get("reason_code")) for f in terminals],
            [("turn.failed", "approval_not_recorded")],
        )
        self.assertEqual(turn_frames[-1]["type"], "turn.failed")
        # What the person sees: the buffered text and the loop's notice, both
        # before the terminal.
        terminal_at = turn_frames.index(terminals[0])
        before = turn_frames[:terminal_at]
        self.assertEqual(
            "".join(f["text"] for f in before if f["type"] == "text.delta"),
            "Let me check the files. Hi",
        )
        self.assertTrue(any(
            f["type"] == "notice"
            and "could not record that approval safely" in (f.get("text") or "")
            for f in before
        ))

    def test_a_stalled_pre_terminal_flush_still_sends_the_terminal(self):
        from chatbot.stream_protocol import TurnEventSink
        from orchestration import coordinator as coordinator_mod

        async def scenario():
            gate = asyncio.Event()
            stalled_entered = asyncio.Event()
            real_emit_v2 = TurnEventSink.emit_v2_only

            async def stalled(sink, event):
                if event.kind in ("text", "harness"):
                    stalled_entered.set()
                    await gate.wait()
                    return False
                return await real_emit_v2(sink, event)

            comm, _ = await self._connect(hello=True)
            try:
                with patch.object(
                    TurnEventSink, "emit_v2_only", new=stalled,
                ), patch.object(
                    coordinator_mod, "PRE_TERMINAL_FLUSH_SECONDS", 0.2,
                ), patch.object(
                    # A fixed clock keeps the short tail "Hi" buffered, so it
                    # reaches the pre-terminal flush however slow a send is.
                    coordinator_mod, "time", SimpleNamespace(time=lambda: 1000.0),
                ), patch(
                    "orchestration.coordinator.run_agent_loop",
                    new=self._text_loop("budget"),
                ):
                    await self._send(comm, "@kazi hi")
                    frames = await self._drain(
                        comm,
                        done=lambda seen: bool(self._turn_frames(
                            seen, types={"turn.failed"},
                        )),
                        timeout=6,
                    )
                    # The terminal counts only if the flush really stalled.
                    flush_stalled = stalled_entered.is_set()
            finally:
                # Released only after the read above: the terminal must have
                # arrived while the flush was still stalled.
                gate.set()
            await self.runner.drain(timeout=15)
            later = await self._drain(comm)
            return frames, later, flush_stalled

        frames, later, flush_stalled = self._run(scenario())
        self.assertTrue(flush_stalled, "the pre-terminal flush never ran")
        failed = self._turn_frames(frames, types={"turn.failed"})
        self.assertEqual(len(failed), 1)
        self.assertEqual(self._turn_frames(later, types=TERMINAL_TYPES), [])

    @override_settings(CONSENT_SKEW_SECONDS=0, TURN_SHUTDOWN_GRACE_SECONDS=1)
    def test_a_shutdown_during_the_yes_swap_continues_the_turns_seq(self):
        import threading

        from orchestration import turns as turns_mod

        real_continue = turns_mod.continue_pause
        entered = threading.Event()
        release = threading.Event()

        def blocking_swap(placeholder, paused, message_id):
            ref = real_continue(placeholder, paused, message_id=message_id)
            entered.set()
            release.wait(10)
            return ref

        self.llm.queue(_response(
            [_tool("sw", "send_email", {"to": "a@b.c", "body": "hi"})],
            stop_reason="tool_use",
        ))

        async def scenario():
            loop = asyncio.get_running_loop()
            comm, _ = await self._connect(hello=True)
            try:
                await self._send(comm, "@kazi send it")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="paused").exists(),
                ))
                await self.runner.drain(timeout=15)
                paused = await sync_to_async(
                    lambda: Turn.objects.get(state="paused")
                )()
                await self._drain(comm)
                with patch(
                    "chatbot.turn_runner._continue_in_thread",
                    side_effect=blocking_swap,
                ):
                    await self._send(comm, "@kazi yes")
                    entered_ok = await loop.run_in_executor(
                        None, entered.wait, 5,
                    )
                    self.assertTrue(entered_ok, "the pause swap never ran")
                    shutdown = asyncio.create_task(
                        self.runner.shutdown(grace_seconds=1),
                    )
                    # Release the committed swap only once shutdown has
                    # cancelled the runner task that is waiting on it.
                    deadline = loop.time() + 3
                    waiter_cancelled = False
                    while loop.time() < deadline:
                        if any(
                            task.cancelling() for task in self.runner._tasks
                        ):
                            waiter_cancelled = True
                            break
                        await asyncio.sleep(0.02)
                    self.assertTrue(
                        waiter_cancelled,
                        "shutdown never cancelled the task waiting on the swap",
                    )
                    release.set()
                    await asyncio.wait_for(shutdown, timeout=8)
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(self._turn_frames(
                        seen, turn_id=paused.pk, types=TERMINAL_TYPES,
                    )),
                )
                frames += await self._drain(comm)
            finally:
                release.set()
            return paused, frames

        paused, frames = self._run(scenario())
        terminals = self._turn_frames(
            frames, turn_id=paused.pk, types=TERMINAL_TYPES,
        )
        self.assertEqual(len(terminals), 1)
        # The resumed turn already sent up to its paused frame; its in-run
        # terminal continues from there, never from 0.
        self.assertEqual(terminals[0]["seq"], paused.stream_seq + 1)

    def test_a_queued_row_at_the_cutoff_is_not_expired(self):
        from orchestration.turns import expire_queued_for_key

        at_cutoff = self._create_turn("queued")
        earlier = self._create_turn("queued")
        at_cutoff.refresh_from_db()
        cutoff = at_cutoff.created_at
        Turn.objects.filter(pk=earlier.pk).update(
            created_at=cutoff - timedelta(microseconds=1),
        )
        expired = expire_queued_for_key(self.room.id, self.user.id, cutoff)
        at_cutoff.refresh_from_db()
        earlier.refresh_from_db()
        # Strictly before the cutoff, as the ORM filter means it.
        self.assertEqual(
            (expired, at_cutoff.state, earlier.state),
            (1, "queued", "expired"),
        )

    def test_the_queued_update_works_without_sqlite_returning(self):
        # Guard for the fallback path: SQLite before 3.35 has no RETURNING.
        # This machine's SQLite has it, so the path is forced; the old code
        # had no fallback and would raise on such a SQLite.
        from orchestration import turns as turns_mod

        if turns_mod.connection.vendor != "sqlite":
            self.skipTest("the fallback is SQLite-only")
        mine = self._create_turn("queued")
        other_user = get_user_model().objects.create_user(
            username="cr2_other", password="x",  # nosec B106 - test fixture
        )
        theirs = self._create_turn("queued", user=other_user)
        with patch.object(
            turns_mod, "_sqlite_lacks_returning", return_value=True,
        ):
            rows = turns_mod._update_queued_returning(
                "room_id=%s AND user_id=%s", [self.room.id, self.user.id],
                state="expired", reason="restart",
            )
        mine.refresh_from_db()
        theirs.refresh_from_db()
        self.assertEqual(rows, [(str(mine.pk), self.room.id)])
        self.assertEqual((mine.state, mine.end_reason), ("expired", "restart"))
        self.assertEqual(theirs.state, "queued")

    def test_the_sqlite_fallback_returns_only_its_own_rows(self):
        # Two keys expired back to back can write the same ended_at (the clock
        # ticks in about 1 ms here). Each call must return only the rows its
        # own UPDATE changed, never the other key's.
        from types import SimpleNamespace

        from orchestration import turns as turns_mod

        if turns_mod.connection.vendor != "sqlite":
            self.skipTest("the fallback is SQLite-only")
        other_user = get_user_model().objects.create_user(
            username="cr2_tick", password="x",  # nosec B106 - test fixture
        )
        theirs = self._create_turn("queued", user=other_user)
        mine = self._create_turn("queued")
        fixed = timezone.now()
        with patch.object(
            turns_mod, "_sqlite_lacks_returning", return_value=True,
        ), patch.object(turns_mod, "timezone", SimpleNamespace(now=lambda: fixed)):
            first = turns_mod._update_queued_returning(
                "room_id=%s AND user_id=%s", [self.room.id, other_user.id],
                state="expired", reason="restart",
            )
            second = turns_mod._update_queued_returning(
                "room_id=%s AND user_id=%s", [self.room.id, self.user.id],
                state="expired", reason="restart",
            )
        self.assertEqual(first, [(str(theirs.pk), self.room.id)])
        self.assertEqual(second, [(str(mine.pk), self.room.id)])

    def test_the_sqlite_fallback_never_returns_an_earlier_calls_rows(self):
        # Same key, same reason, same ended_at: the second call must return
        # only the row queued after the first call, never the one it ended.
        from types import SimpleNamespace

        from orchestration import turns as turns_mod

        if turns_mod.connection.vendor != "sqlite":
            self.skipTest("the fallback is SQLite-only")
        first_row = self._create_turn("queued")
        fixed = timezone.now()
        scope = "room_id=%s AND user_id=%s"
        with patch.object(
            turns_mod, "_sqlite_lacks_returning", return_value=True,
        ), patch.object(turns_mod, "timezone", SimpleNamespace(now=lambda: fixed)):
            first = turns_mod._update_queued_returning(
                scope, [self.room.id, self.user.id],
                state="expired", reason="restart",
            )
            second_row = self._create_turn("queued")
            second = turns_mod._update_queued_returning(
                scope, [self.room.id, self.user.id],
                state="expired", reason="restart",
            )
        first_row.refresh_from_db()
        second_row.refresh_from_db()
        self.assertEqual(first, [(str(first_row.pk), self.room.id)])
        self.assertEqual(second, [(str(second_row.pk), self.room.id)])
        # The tag is cleared: an ended row has no owner, as on RETURNING.
        self.assertEqual((first_row.owner_id, second_row.owner_id), (None, None))

    @override_settings(TURN_SHUTDOWN_GRACE_SECONDS=2)
    def test_an_ending_write_that_lands_after_a_cancel_still_sends_its_terminal(self):
        from orchestration import turns as turns_mod
        from orchestration.turns import TurnRef

        real_transition = turns_mod.atransition

        async def scenario():
            comm, _ = await self._connect(hello=True)
            turn = await sync_to_async(self._create_turn)("running")
            stale = await sync_to_async(self._create_turn)(
                "running", user=await sync_to_async(
                    get_user_model().objects.create_user
                )(username="cr3_stale", password="x"),  # nosec B106 - test fixture
            )
            started = asyncio.Event()
            release = asyncio.Event()

            async def slow_write(*args, **kwargs):
                # Held until the cancel has been requested.
                started.set()
                await asyncio.wait_for(release.wait(), timeout=5)
                return await real_transition(*args, **kwargs)

            class _RecordingSink:
                def __init__(self):
                    self.emitted = []
                    self.marked = []

                async def emit(self, event):
                    self.emitted.append(event)
                    return True

                def mark_turn_ended(self, turn_id):
                    self.marked.append(turn_id)

            stale_sink = _RecordingSink()
            outcomes = []
            for ref, sink in (
                (
                    TurnRef(id=str(turn.pk), version=turn.version, state="running"),
                    None,
                ),
                # A stale version: the write is rejected, so this run sends
                # nothing and its sink renders nothing more under that turn.
                (
                    TurnRef(
                        id=str(stale.pk), version=stale.version + 5,
                        state="running",
                    ),
                    stale_sink,
                ),
            ):
                started.clear()
                release.clear()
                with patch.object(turns_mod, "atransition", new=slow_write):
                    ending = asyncio.create_task(self.runner._end_still_running(
                        ref, end_reason="shutdown", partial=True,
                        sink=sink, room_id=self.room.id,
                    ))
                    try:
                        await asyncio.wait_for(started.wait(), timeout=5)
                        ending.cancel()
                        release.set()
                        try:
                            await ending
                            outcomes.append("returned")
                        except asyncio.CancelledError:
                            outcomes.append("cancelled")
                    finally:
                        release.set()
            frames = await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=turn.pk, types=TERMINAL_TYPES,
                )),
            )
            frames += await self._drain(comm)
            return turn, stale, outcomes, frames, stale_sink

        turn, stale, outcomes, frames, stale_sink = self._run(scenario())
        self.assertEqual(outcomes, ["cancelled", "cancelled"])
        self.assertEqual(
            (stale_sink.emitted, stale_sink.marked), ([], [str(stale.pk)]),
        )
        turn.refresh_from_db()
        self.assertEqual((turn.state, turn.end_reason), ("failed", "shutdown"))
        terminals = self._turn_frames(frames, turn_id=turn.pk, types=TERMINAL_TYPES)
        self.assertEqual(
            [(f["type"], f.get("reason_code")) for f in terminals],
            [("turn.failed", "shutdown")],
        )
        self.assertEqual(self._turn_frames(frames, turn_id=stale.pk), [])

    def test_a_shutdown_completion_keeps_the_reply_id_it_read(self):
        from chatbot.kazi_messages import get_kazi_member
        from orchestration import turns as turns_mod
        from orchestration.coordinator import _end_unexpected_turn
        from orchestration.turns import TurnRef

        real_reply_id = turns_mod._saved_reply_message_id
        calls = []

        def reply_id_once(turn_id):
            # The first read sees the reply; any later read fails.
            calls.append(turn_id)
            if len(calls) > 1:
                raise RuntimeError("database gone")
            return real_reply_id(turn_id)

        async def scenario():
            comm, _ = await self._connect(hello=True)
            turn = await sync_to_async(self._create_turn)("committing")
            kazi = await sync_to_async(get_kazi_member)()
            reply = await sync_to_async(Message.objects.create)(
                member=kazi, content="saved reply", timestamp=timezone.now(),
            )
            await sync_to_async(Message.objects.filter(pk=reply.pk).update)(
                turn_id=str(turn.pk),
            )
            ref = TurnRef(
                id=str(turn.pk), version=turn.version, state="committing",
            )
            with patch.object(
                turns_mod, "_saved_reply_message_id", new=reply_id_once,
            ):
                await _end_unexpected_turn(
                    {"ref": ref, "settled": False}, {}, "cancelled",
                    room_id=self.room.id,
                )
            frames = await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=turn.pk, types=TERMINAL_TYPES,
                )),
            )
            return turn, reply, frames

        turn, reply, frames = self._run(scenario())
        completed = self._turn_frames(
            frames, turn_id=turn.pk, types=TERMINAL_TYPES,
        )
        self.assertEqual(
            [(f["type"], f.get("final_message_id")) for f in completed],
            [("turn.completed", reply.id)],
        )

    @override_settings(TURN_SHUTDOWN_GRACE_SECONDS=1)
    def test_a_shutdown_during_the_loop_failure_flush_still_sends_the_terminal(self):
        from chatbot.stream_protocol import TurnEventSink
        from orchestration import coordinator as coordinator_mod
        from orchestration import turns as turns_mod
        from orchestration.agent_loop import AgentEvent

        async def loop_events(**kwargs):
            yield AgentEvent(
                "text_delta",
                {"text": "Let me check the files. ", "channel": "answer"},
            )
            yield AgentEvent("text_delta", {"text": "Hi", "channel": "answer"})
            # The loop's own writer ends the turn; the budget ending that
            # follows loses its CAS to it, and its flush of "Hi" stalls.
            turn = await turns_mod.aget_turn(kwargs["context"]["turn_id"])
            await turns_mod.atransition(
                str(turn.pk), turn.version, "failed",
                from_state=turn.state, end_reason="approval_not_recorded",
            )
            yield AgentEvent("done", {"end_reason": "budget"})

        async def scenario():
            gate = asyncio.Event()
            stalled_entered = asyncio.Event()
            real_emit_v2 = TurnEventSink.emit_v2_only

            async def stalled(sink, event):
                if event.kind in ("text", "harness"):
                    stalled_entered.set()
                    await gate.wait()
                    return False
                return await real_emit_v2(sink, event)

            comm, _ = await self._connect(hello=True)
            try:
                with patch.object(
                    TurnEventSink, "emit_v2_only", new=stalled,
                ), patch.object(
                    coordinator_mod, "PRE_TERMINAL_FLUSH_SECONDS", 30,
                ), patch.object(
                    # A fixed clock keeps the short tail "Hi" buffered, so it
                    # reaches the pre-terminal flush however slow a send is.
                    coordinator_mod, "time", SimpleNamespace(time=lambda: 1000.0),
                ), patch(
                    "orchestration.coordinator.has_pending_budget_state",
                    new=AsyncMock(return_value=False),
                ), patch(
                    "orchestration.coordinator.run_agent_loop", new=loop_events,
                ):
                    await self._send(comm, "@kazi hi")
                    await asyncio.wait_for(stalled_entered.wait(), timeout=6)
                    await asyncio.wait_for(
                        self.runner.shutdown(grace_seconds=1), timeout=8,
                    )
                    frames = await self._drain(
                        comm,
                        done=lambda seen: bool(self._turn_frames(
                            seen, types=TERMINAL_TYPES,
                        )),
                    )
                    frames += await self._drain(comm)
            finally:
                gate.set()
            return frames

        frames = self._run(scenario())
        turn = Turn.objects.get(state="failed")
        self.assertEqual(turn.end_reason, "approval_not_recorded")
        terminals = self._turn_frames(
            frames, turn_id=turn.pk, types=TERMINAL_TYPES,
        )
        self.assertEqual(
            [(f["type"], f.get("reason_code")) for f in terminals],
            [("turn.failed", "approval_not_recorded")],
        )

    @override_settings(TURN_SHUTDOWN_GRACE_SECONDS=2)
    def test_a_cancel_during_the_runners_terminal_send_still_delivers_it(self):
        from orchestration.turns import TurnRef

        async def scenario():
            turn = await sync_to_async(self._create_turn)("running")
            entered = asyncio.Event()
            gate = asyncio.Event()

            class _GatedSink:
                def __init__(self):
                    self.delivered = []

                async def emit(self, event):
                    entered.set()
                    await asyncio.wait_for(gate.wait(), timeout=5)
                    self.delivered.append(event.data["frame"])
                    return True

                def mark_turn_ended(self, turn_id):
                    pass

            sink = _GatedSink()
            ref = TurnRef(id=str(turn.pk), version=turn.version, state="running")
            ending = asyncio.create_task(self.runner._end_still_running(
                ref, end_reason="shutdown", partial=True, sink=sink,
            ))
            outcome = None
            try:
                # The ending write has committed once the send has started.
                await asyncio.wait_for(entered.wait(), timeout=5)
                ending.cancel()
                gate.set()
                try:
                    await ending
                    outcome = "returned"
                except asyncio.CancelledError:
                    outcome = "cancelled"
            finally:
                gate.set()
            return turn, sink, outcome

        turn, sink, outcome = self._run(scenario())
        turn.refresh_from_db()
        self.assertEqual((turn.state, turn.end_reason), ("failed", "shutdown"))
        self.assertEqual((outcome, sink.delivered), ("cancelled", ["turn.failed"]))

    def test_a_shutdown_during_a_won_terminal_send_still_delivers_it(self):
        from chatbot.stream_protocol import TurnEventSink

        async def scenario():
            loop = asyncio.get_running_loop()
            entered = asyncio.Event()
            gate = asyncio.Event()
            real_emit = TurnEventSink.emit

            async def gated(sink, event):
                if event.kind == "terminal":
                    entered.set()
                    await asyncio.wait_for(gate.wait(), timeout=5)
                return await real_emit(sink, event)

            comm, _ = await self._connect(hello=True)
            try:
                with patch.object(TurnEventSink, "emit", new=gated), patch(
                    "orchestration.coordinator.has_pending_budget_state",
                    new=AsyncMock(return_value=False),
                ), patch(
                    "orchestration.coordinator.run_agent_loop",
                    new=self._text_loop("budget"),
                ):
                    await self._send(comm, "@kazi hi")
                    # The budget ending has won its CAS; its terminal is
                    # being sent when the shutdown arrives.
                    await asyncio.wait_for(entered.wait(), timeout=6)
                    shutdown = asyncio.create_task(
                        self.runner.shutdown(grace_seconds=2),
                    )
                    deadline = loop.time() + 3
                    cancelled = False
                    while loop.time() < deadline:
                        if any(task.cancelling() for task in self.runner._tasks):
                            cancelled = True
                            break
                        await asyncio.sleep(0.02)
                    self.assertTrue(cancelled, "shutdown never cancelled the turn")
                    gate.set()
                    await asyncio.wait_for(shutdown, timeout=8)
                    frames = await self._drain(
                        comm,
                        done=lambda seen: bool(self._turn_frames(
                            seen, types=TERMINAL_TYPES,
                        )),
                    )
                    frames += await self._drain(comm)
            finally:
                gate.set()
            return frames

        frames = self._run(scenario())
        turn = Turn.objects.get(state="failed")
        self.assertEqual(turn.end_reason, "budget")
        terminals = self._turn_frames(frames, turn_id=turn.pk, types=TERMINAL_TYPES)
        self.assertEqual(
            [(f["type"], f.get("reason_code")) for f in terminals],
            [("turn.failed", "budget")],
        )

    def test_a_flush_that_raises_still_lets_the_won_terminal_out(self):
        from chatbot.stream_protocol import TurnEventSink
        from orchestration import coordinator as coordinator_mod

        flushed = []

        async def raising(sink, event):
            if event.kind in ("text", "harness"):
                flushed.append((event.text, bool(event.is_final)))
                raise RuntimeError("send failed")
            return True

        async def scenario():
            comm, _ = await self._connect(hello=True)
            with patch.object(TurnEventSink, "emit_v2_only", new=raising), patch.object(
                # Keeps the short tail "Hi" buffered for the pre-terminal flush.
                coordinator_mod, "time", SimpleNamespace(time=lambda: 1000.0),
            ), patch(
                "orchestration.coordinator.has_pending_budget_state",
                new=AsyncMock(return_value=False),
            ), patch(
                "orchestration.coordinator.run_agent_loop",
                new=self._text_loop("budget"),
            ):
                await self._send(comm, "@kazi hi")
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(self._turn_frames(
                        seen, types=TERMINAL_TYPES,
                    )),
                    timeout=6,
                )
                await self.runner.drain(timeout=15)
                frames += await self._drain(comm)
            return frames

        frames = self._run(scenario())
        # The pre-terminal flush (not the final frame) ran on the buffered
        # tail and raised; an empty final frame may follow it.
        self.assertEqual(flushed[:1], [("Hi", False)])
        turn = Turn.objects.get(state="failed")
        self.assertEqual(turn.end_reason, "budget")
        terminals = self._turn_frames(frames, turn_id=turn.pk, types=TERMINAL_TYPES)
        self.assertEqual(
            [(f["type"], f.get("reason_code")) for f in terminals],
            [("turn.failed", "budget")],
        )

    def test_a_shutdown_during_the_completion_terminal_still_delivers_it(self):
        from chatbot.stream_protocol import TurnEventSink

        async def scenario():
            loop = asyncio.get_running_loop()
            entered = asyncio.Event()
            gate = asyncio.Event()
            real_emit = TurnEventSink.emit

            async def gated(sink, event):
                if event.kind == "terminal":
                    entered.set()
                    await asyncio.wait_for(gate.wait(), timeout=5)
                return await real_emit(sink, event)

            comm, _ = await self._connect(hello=True)
            try:
                with patch.object(TurnEventSink, "emit", new=gated), patch(
                    "orchestration.coordinator.run_agent_loop",
                    new=self._text_loop("finished"),
                ):
                    await self._send(comm, "@kazi hi")
                    # finalize_turn has committed; turn.completed is being
                    # sent when the shutdown arrives.
                    await asyncio.wait_for(entered.wait(), timeout=6)
                    shutdown = asyncio.create_task(
                        self.runner.shutdown(grace_seconds=2),
                    )
                    deadline = loop.time() + 3
                    cancelled = False
                    while loop.time() < deadline:
                        if any(task.cancelling() for task in self.runner._tasks):
                            cancelled = True
                            break
                        await asyncio.sleep(0.02)
                    self.assertTrue(cancelled, "shutdown never cancelled the turn")
                    gate.set()
                    await asyncio.wait_for(shutdown, timeout=8)
                    frames = await self._drain(
                        comm,
                        done=lambda seen: bool(self._turn_frames(
                            seen, types=TERMINAL_TYPES,
                        )),
                    )
                    frames += await self._drain(comm)
            finally:
                gate.set()
            return frames

        frames = self._run(scenario())
        turn = Turn.objects.get(state="completed")
        terminals = self._turn_frames(frames, turn_id=turn.pk, types=TERMINAL_TYPES)
        self.assertEqual([f["type"] for f in terminals], ["turn.completed"])

    def test_a_stalled_stop_line_send_still_lets_the_cancel_terminal_out(self):
        from channels.layers import get_channel_layer

        from chatbot import stream_protocol
        from orchestration.coordinator import STOP_ENDED_REPLY_LINE

        entered = asyncio.Event()
        release = asyncio.Event()

        async def before(n):
            if n == 1:
                entered.set()
                await release.wait()

        self.llm.before_call = before
        self.llm.queue(_response(
            [_tool("s5", "get_weather", {"city": "Paris"})],
            stop_reason="tool_use",
        ))
        layer_type = type(get_channel_layer())
        real_group_send = layer_type.group_send
        stalled = []

        async def stalling(layer, group, message):
            # Only the stop line's send hangs, as a stalled layer would.
            if STOP_ENDED_REPLY_LINE.strip() in json.dumps(message, default=str):
                stalled.append(message.get("type"))
                await asyncio.sleep(30)
            return await real_group_send(layer, group, message)

        async def scenario():
            comm, _ = await self._connect(hello=True)
            with patch.object(layer_type, "group_send", new=stalling), patch.object(
                stream_protocol, "TRANSPORT_SEND_SECONDS", 0.3,
            ):
                await self._send(comm, "@kazi hello")
                await asyncio.wait_for(entered.wait(), timeout=5)
                turn = await sync_to_async(
                    lambda: Turn.objects.get(state="running")
                )()
                await comm.send_json_to({
                    "type": "turn.cancel", "turn_id": str(turn.pk),
                })
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        pk=turn.pk, cancel_requested_at__isnull=False,
                    ).exists(),
                ))
                release.set()
                frames = await self._drain(
                    comm,
                    done=lambda seen: bool(self._turn_frames(
                        seen, turn_id=turn.pk, types=TERMINAL_TYPES,
                    )),
                    timeout=6,
                )
                await self.runner.drain(timeout=6)
                frames += await self._drain(comm)
            return turn, frames

        turn, frames = self._run(scenario())
        self.assertTrue(stalled, "the stop line was never sent")
        terminals = self._turn_frames(frames, turn_id=turn.pk, types=TERMINAL_TYPES)
        self.assertEqual(
            [(f["type"], f.get("reason")) for f in terminals],
            [("turn.cancelled", "user_cancel")],
        )
        # The stalled line still ends the saved reply.
        self.assertTrue(any(
            STOP_ENDED_REPLY_LINE.strip() in text for text in self._kazi_texts()
        ))

    def test_a_reap_whose_notice_fails_still_sends_its_terminal(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            stale = await sync_to_async(self._create_turn)(
                "running",
                lease_expires_at=timezone.now() - timedelta(seconds=5),
                owner_id="dead:1:boot",
                version=1,
            )
            raised = None
            with patch(
                "orchestration.turns._save_reap_notice",
                side_effect=RuntimeError("room read down"),
            ):
                try:
                    await sync_to_async(reap_turn)(stale, require_lapsed=True)
                except RuntimeError as exc:
                    raised = exc
            frames = await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=stale.pk, types={"turn.failed"},
                )),
            )
            frames += await self._drain(comm)
            return stale, frames, raised

        stale, frames, raised = self._run(scenario())
        failed = self._turn_frames(
            frames, turn_id=stale.pk, types={"turn.failed"},
        )
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["reason_code"], "lease_lost")
        self.assertIsNone(raised)

    def test_the_boot_sweep_needs_no_second_read_for_its_frames(self):
        from django.db import DatabaseError
        from orchestration import turns as turns_mod

        real_filter = turns_mod.Turn.objects.filter

        def no_bulk_read(*args, **kwargs):
            # A read of the swept rows after the UPDATE fails here.
            if "pk__in" in kwargs:
                raise DatabaseError("read after the sweep failed")
            return real_filter(*args, **kwargs)

        async def scenario():
            comm, _ = await self._connect(hello=True)
            queued = await sync_to_async(self._create_turn)("queued")
            raised = None
            with patch.object(
                turns_mod.Turn.objects, "filter", side_effect=no_bulk_read,
            ):
                try:
                    await sync_to_async(turns_mod.reap_boot_rows)()
                except DatabaseError as exc:
                    raised = exc
            frames = await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=queued.pk, types={"turn.expired"},
                )),
            )
            frames += await self._drain(comm)
            return queued, frames, raised

        queued, frames, raised = self._run(scenario())
        expired = self._turn_frames(
            frames, turn_id=queued.pk, types={"turn.expired"},
        )
        self.assertEqual(
            [(f["seq"], f["reason"]) for f in expired], [(0, "restart")],
        )
        self.assertIsNone(raised)

    def test_an_unexpected_ending_after_the_loop_failed_sends_that_terminal(self):
        from orchestration.coordinator import _end_unexpected_turn
        from orchestration.turns import TurnRef, atransition

        class _RecordingSink:
            def __init__(self):
                self.terminals = []

            async def emit(self, event):
                if event.kind == "terminal":
                    self.terminals.append(
                        (event.data["frame"], event.data["fields"].get("reason_code")),
                    )
                return True

            async def emit_v2_only(self, event):
                return True

        results = {}

        async def scenario():
            cases = [
                ("error", "approval_not_recorded"),
                ("cancelled", "approval_not_recorded"),
                # Another writer's ending is theirs: nothing is sent here.
                ("error", "lease_lost"),
            ]
            for outcome, reason in cases:
                turn = await sync_to_async(self._create_turn)("running")
                ref = TurnRef(
                    id=str(turn.pk), version=turn.version, state="running",
                )
                self.assertTrue(await atransition(
                    ref.id, ref.version, "failed", from_state="running",
                    end_reason=reason,
                ))
                sink = _RecordingSink()
                await _end_unexpected_turn(
                    {"ref": ref, "settled": False}, {"buffer": []}, outcome,
                    room_id=self.room.id, sink=sink,
                )
                results[(outcome, reason)] = sink.terminals

        self._run(scenario())
        self.assertEqual(results, {
            ("error", "approval_not_recorded"): [
                ("turn.failed", "approval_not_recorded"),
            ],
            ("cancelled", "approval_not_recorded"): [
                ("turn.failed", "approval_not_recorded"),
            ],
            ("error", "lease_lost"): [],
        })

    def test_a_queued_expiry_whose_notice_fails_still_sends_its_terminals(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            queued = await sync_to_async(self._create_turn)("queued")
            raised = None
            with patch(
                "orchestration.turns._save_reap_notice",
                side_effect=RuntimeError("room read down"),
            ):
                try:
                    await sync_to_async(expire_all_queued_for_key)(
                        self.room.id, self.user.id, reason="restart",
                    )
                except RuntimeError as exc:
                    raised = exc
            frames = await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=queued.pk, types={"turn.expired"},
                )),
            )
            frames += await self._drain(comm)
            return queued, frames, raised

        queued, frames, raised = self._run(scenario())
        self.assertEqual(
            len(self._turn_frames(
                frames, turn_id=queued.pk, types={"turn.expired"},
            )),
            1,
        )
        self.assertIsNone(raised)

    def test_a_reap_whose_queued_expiry_fails_still_sends_its_terminal(self):
        async def scenario():
            comm, _ = await self._connect(hello=True)
            stale = await sync_to_async(self._create_turn)(
                "running",
                lease_expires_at=timezone.now() - timedelta(seconds=5),
                owner_id="dead:1:boot",
                version=1,
            )
            raised = None
            with patch(
                "orchestration.turns.expire_queued_for_key",
                side_effect=RuntimeError("queued expiry down"),
            ):
                try:
                    await sync_to_async(reap_turn)(stale, require_lapsed=True)
                except RuntimeError as exc:
                    raised = exc
            frames = await self._drain(
                comm,
                done=lambda seen: bool(self._turn_frames(
                    seen, turn_id=stale.pk, types={"turn.failed"},
                )),
            )
            frames += await self._drain(comm)
            return stale, frames, raised

        stale, frames, raised = self._run(scenario())
        self.assertEqual(
            len(self._turn_frames(
                frames, turn_id=stale.pk, types={"turn.failed"},
            )),
            1,
        )
        self.assertIsNone(raised)
