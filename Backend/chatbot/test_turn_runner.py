"""The turn runner's must-fail tests, driven through the real socket (#216b-2).

These are the repo's first ``WebsocketCommunicator`` tests: the real consumer,
the real runner, real Turn rows and the in-memory channel layer. Only the model
is faked, at ``orchestration.agent_loop.get_llm_client``.
"""
from __future__ import annotations

import asyncio
import json
import threading
from datetime import timedelta
from unittest import skipIf
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync, sync_to_async
from channels.testing import WebsocketCommunicator
from channels.routing import URLRouter
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.utils import timezone

import chatbot.routing
from chatbot.kazi_messages import (
    ORIGIN_TURN,
    encrypt_for_room,
    persist_kazi_message,
)
from chatbot.models import Chatroom, Member, Message
from chatbot.turn_runner import (
    DISARM_FAILED_NOTICE,
    RECORD_FAILED_NOTICE,
    STOP_NOTICE,
    TurnRunner,
    _request_stop_in_thread,
)
from orchestration import turn_leases
from orchestration import turns as turns_mod
from orchestration.llm_client import TokenQuotaExceeded
from orchestration.shell.profiles import PROFILES
from orchestration.models import Turn
from orchestration.turns import REAP_NOTICE, create_turn


def _closing(fn):
    """Wrap a worker-thread read so it closes that thread's DB connection.

    Django never closes connections opened on asgiref worker threads; left
    open, Postgres refuses to drop the test database at teardown.
    """
    def run():
        try:
            return fn()
        finally:
            connection.close()
    return run


def _text(text):
    return {"type": "text", "text": text}


def _tool(call_id, name, tool_input):
    return {"type": "tool_use", "id": call_id, "name": name, "input": tool_input}


def _response(blocks, stop_reason="end_turn"):
    return {
        "content": blocks,
        "stop_reason": stop_reason,
        "usage": {"input_tokens": 10, "output_tokens": 5},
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
)
class TurnRunnerWebsocketTests(TransactionTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        turn_leases._LIVE_TURNS.clear()
        turn_leases._FENCED_TURNS.clear()
        turn_leases._LAST_RENEWAL.clear()
        from orchestration import agent_loop

        agent_loop._circuit_state.clear()
        self.addCleanup(agent_loop._circuit_state.clear)
        import chatbot.turn_runner as runner_mod

        runner_mod._DEFAULT_RUNNER = TurnRunner()
        self.runner = runner_mod._DEFAULT_RUNNER

        User = get_user_model()
        self.user = User.objects.create_user(username="runner", password="pw")  # nosec B106 — fake test credential
        self.member = Member.objects.select_related("User").get(User=self.user)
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

    def tearDown(self):
        super().tearDown()

    def _run(self, coro):
        async def _await():
            try:
                return await coro
            finally:
                for comm in self.communicators:
                    try:
                        await comm.disconnect()
                    except Exception:
                        pass
                self.communicators.clear()
                await turn_leases.stop_heartbeat()
                turn_leases._LIVE_TURNS.clear()
                turn_leases._FENCED_TURNS.clear()
                turn_leases._LAST_RENEWAL.clear()

        return async_to_sync(_await)()

    async def _connect(self, user=None):
        user = user or self.user
        app = _ForceUser(
            URLRouter(chatbot.routing.websocket_urlpatterns), user,
        )
        comm = WebsocketCommunicator(app, f"/ws/chat/{self.room.id}/")
        connected, _ = await comm.connect()
        self.assertTrue(connected)
        await comm.receive_json_from(timeout=2)  # presence snapshot
        self.communicators.append(comm)
        return comm

    async def _send(self, comm, text):
        await comm.send_json_to({
            "command": "new_message",
            "from": self.user.username,
            "message": text,
            "chatid": str(self.room.id),
        })

    async def _collect(self, comm, predicate, timeout=8.0):
        frames = []
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            try:
                frame = await comm.receive_json_from(
                    timeout=max(0.05, deadline - loop.time()),
                )
            except asyncio.TimeoutError:
                break
            frames.append(frame)
            if predicate(frame):
                return frame, frames
        return None, frames

    async def _wait_for(self, predicate, timeout=8.0):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            if await self._maybe_true(predicate):
                return True
            await asyncio.sleep(0.02)
        return False

    async def _maybe_true(self, predicate):
        from asgiref.sync import sync_to_async

        return await sync_to_async(predicate)()

    def _queued_request(self, text):
        content = encrypt_for_room(self.room, {"content": text})
        message = Message.objects.create(
            member=self.member,
            content=json.dumps(content),
            timestamp=timezone.now(),
        )
        self.room.chats.add(message)
        return create_turn(
            room_id=self.room.id,
            user_id=self.user.id,
            request_message_id=message.id,
        )

    # --- must-fail tests -------------------------------------------------

    def test_the_sender_gets_a_stream_frame_before_the_turn_completes(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def before(n):
            if n == 1:
                entered.set()
                await release.wait()

        self.llm.before_call = before
        self.llm.queue(_response([_text("live answer")]))

        async def scenario():
            comm = await self._connect()
            await self._send(comm, "@kazi hello")
            await asyncio.wait_for(entered.wait(), timeout=5)
            # The turn is still inside its model call. A free socket can read
            # the planning frame; the old in-handler turn could not.
            frame, _frames = await self._collect(
                comm,
                lambda f: f.get("command") == "orchestration_step",
                timeout=1.0,
            )
            self.assertIsNotNone(frame, "no frame arrived while the turn ran")
            release.set()
            saved, _ = await self._collect(
                comm, lambda f: f.get("command") == "ai_message_saved",
                timeout=8.0,
            )
            self.assertIsNotNone(saved)

        self._run(scenario())

    def test_a_second_message_during_a_turn_gets_a_queued_frame(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def before(n):
            if n == 1:
                entered.set()
                await release.wait()

        self.llm.before_call = before
        self.llm.queue(_response([_text("first answer")]), _response([_text("second answer")]))

        async def scenario():
            comm = await self._connect()
            await self._send(comm, "@kazi first")
            await asyncio.wait_for(entered.wait(), timeout=5)
            await self._send(comm, "@kazi second")
            queued, _ = await self._collect(
                comm,
                lambda f: f.get("command") == "ai_stream"
                and "queued (position" in (f.get("chunk") or ""),
                timeout=2.0,
            )
            self.assertIsNotNone(queued, "second message got no queued frame")
            release.set()
            await self.runner.drain(timeout=15)
            from asgiref.sync import sync_to_async

            completed = await sync_to_async(
                lambda: Turn.objects.filter(state="completed").count()
            )()
            self.assertEqual(completed, 2)

        self._run(scenario())

    def _arm_autopilot(self):
        from orchestration.shell import autopilot
        from users.models import UserProfile

        UserProfile.objects.get_or_create(user=self.user)
        with patch("orchestration.shell.autopilot.can_arm", return_value=True):
            self.assertTrue(
                autopilot.arm(self.user.id, self.room.id, armed_by=self.user.id),
            )

    def _is_autopilot_armed(self):
        from orchestration.shell import autopilot

        return autopilot.is_armed(self.user.id, self.room.id)

    def test_a_stop_during_a_running_autopilot_turn_disarms_before_it_ends(self):
        self._arm_autopilot()
        entered = asyncio.Event()
        release = asyncio.Event()

        async def before(n):
            if n == 1:
                entered.set()
                await release.wait()

        self.llm.before_call = before
        self.llm.queue(_response([_text("working")]), _response([_text("ok")]))

        async def scenario():
            comm = await self._connect()
            await self._send(comm, "@kazi do the long thing")
            await asyncio.wait_for(entered.wait(), timeout=5)
            self.assertTrue(await self._maybe_true(self._is_autopilot_armed))
            await self._send(comm, "@kazi stop")
            # The running turn is still gated; the stop's side effect must have
            # landed already, not when the queued turn eventually runs.
            self.assertTrue(await self._wait_for(
                lambda: not self._is_autopilot_armed(),
            ))
            release.set()
            await self.runner.drain(timeout=15)

        self._run(scenario())

    def test_a_stop_at_the_cap_still_disarms(self):
        self._arm_autopilot()
        for text in ("one", "two", "three"):
            self._queued_request(f"@kazi {text}")
        self.assertTrue(self._is_autopilot_armed())

        async def scenario():
            comm = await self._connect()
            self.assertTrue(await self._maybe_true(self._is_autopilot_armed))
            await self._send(comm, "@kazi stop")
            self.assertTrue(await self._wait_for(
                lambda: not self._is_autopilot_armed(),
            ))
            from asgiref.sync import sync_to_async

            counts = await sync_to_async(lambda: {
                "turns": Turn.objects.count(),
                "queued": Turn.objects.filter(state="queued").count(),
            })()
            self.assertEqual(counts["turns"], 3)
            self.assertEqual(counts["queued"], 3)

        self._run(scenario())

    def test_a_failed_disarm_never_claims_autopilot_was_off(self):
        from chatbot.turn_runner import run_immediate_directives

        with patch(
            "orchestration.shell.autopilot.disarm",
            side_effect=RuntimeError("store down"),
        ):
            reply = async_to_sync(run_immediate_directives)(
                query="autopilot off", user_id=self.user.id, room_id=self.room.id,
            )
        self.assertIn("couldn't confirm", reply)
        self.assertNotIn("not armed", reply)

    def test_two_submissions_at_the_cap_create_only_one_turn(self):
        import threading

        from django.db import close_old_connections

        from chatbot.turn_runner import enqueue_turn

        for text in ("one", "two"):
            self._queued_request(f"@kazi {text}")
        extra = []
        for text in ("three", "four"):
            content = encrypt_for_room(self.room, {"content": f"@kazi {text}"})
            message = Message.objects.create(
                member=self.member,
                content=json.dumps(content),
                timestamp=timezone.now(),
            )
            self.room.chats.add(message)
            extra.append(message)

        barrier = threading.Barrier(2)
        results = []

        def worker(message):
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                results.append(enqueue_turn(
                    room_id=self.room.id,
                    user_id=self.user.id,
                    request_message_id=message.id,
                    cap=3,
                ))
            finally:
                # close_old_connections() keeps a healthy connection
                # younger than CONN_MAX_AGE; this thread's must close.
                connection.close()

        threads = [
            threading.Thread(target=worker, args=(message,))
            for message in extra
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        self.assertEqual(sum(1 for result in results if result is not None), 1)
        self.assertEqual(sum(1 for result in results if result is None), 1)
        self.assertEqual(Turn.objects.filter(state="queued").count(), 3)

    def test_a_queued_turns_history_has_the_previous_reply_and_not_the_queued_message(self):
        now = timezone.now()
        for index in range(10):
            content = encrypt_for_room(
                self.room, {"content": f"older message {index}"},
            )
            message = Message.objects.create(
                member=self.member,
                content=json.dumps(content),
                timestamp=now - timedelta(minutes=20 - index),
            )
            self.room.chats.add(message)

        entered = asyncio.Event()
        release = asyncio.Event()

        async def before(n):
            if n == 1:
                entered.set()
                await release.wait()

        self.llm.before_call = before
        self.llm.queue(
            _response([_text("reply to first")]),
            _response([_text("reply to second")]),
            _response([_text("reply to third")]),
        )

        async def scenario():
            comm = await self._connect()
            await self._send(comm, "@kazi first")
            await asyncio.wait_for(entered.wait(), timeout=5)
            await self._send(comm, "@kazi second question three")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="queued").count() == 1,
            ))
            await self._send(comm, "@kazi third message behind")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="queued").count() == 2,
            ))
            # A newer harness notice about a later message must not leak in.
            from chatbot.kazi_messages import ORIGIN_TURN_NOTICE, persist_kazi_message

            await sync_to_async(persist_kazi_message)(
                self.room,
                content="3 messages waiting; this one won't be answered.",
                origin=ORIGIN_TURN_NOTICE,
            )
            release.set()
            await self.runner.drain(timeout=20)

        from asgiref.sync import sync_to_async

        self._run(scenario())

        self.assertEqual(Turn.objects.filter(state="completed").count(), 3)
        self.assertGreater(
            self.room.chats.filter(member__User=self.user).count(), 8,
        )
        second_call = self.llm.calls[1]
        history = json.dumps(second_call["messages"], default=str)
        self.assertIn("reply to first", history)
        # The current query is the last user message the loop adds itself; it
        # must not also appear from the queued-message history.
        self.assertEqual(history.count("second question three"), 1)
        self.assertNotIn("third message behind", history)
        self.assertNotIn("3 messages waiting", history)

    @override_settings(
        CHANNEL_LAYERS={
            "default": {
                "BACKEND": "channels.layers.InMemoryChannelLayer",
                "CONFIG": {"expiry": 2},
            },
        },
    )
    def test_a_slow_turn_still_delivers_the_saved_reply(self):
        async def slow():
            await asyncio.sleep(4.0)
            return _response([_text("slow answer")])

        self.llm.queue(slow)

        async def scenario():
            comm = await self._connect()
            await self._send(comm, "@kazi slow")
            saved, frames = await self._collect(
                comm, lambda f: f.get("command") == "ai_message_saved",
                timeout=10.0,
            )
            self.assertIsNotNone(saved, f"saved reply not delivered: {frames}")
            self.assertIn("slow answer", saved["message"]["content"])

        self._run(scenario())

    def test_a_submit_that_sees_the_owner_finishing_does_not_lose_a_wakeup(self):
        """The queued row is the handoff: either the submitter or the owner claims it."""
        self._queued_request("@kazi first")
        self._queued_request("@kazi second")
        entered = asyncio.Event()
        release = asyncio.Event()

        async def before(n):
            if n == 1:
                entered.set()
                await release.wait()

        self.llm.before_call = before
        self.llm.queue(_response([_text("first")]), _response([_text("second")]))

        async def scenario():
            owner = TurnRunner()
            await owner.submit(self.room.id, self.user.id)
            await asyncio.wait_for(entered.wait(), timeout=5)
            # The late submitter checks while the owner is still finishing.
            late = TurnRunner()
            await late.submit(self.room.id, self.user.id)
            await late.drain(timeout=10)
            self.assertFalse(late._tasks)
            self.assertEqual(len(self.llm.calls), 1)
            release.set()
            await owner.drain(timeout=15)
            await late.drain(timeout=15)

        self._run(scenario())

        self.assertEqual(Turn.objects.filter(state="completed").count(), 2)
        self.assertEqual(len(self.llm.calls), 2)

    @skipIf(
        connection.vendor == "sqlite",
        "The room-row SELECT ... FOR UPDATE is the Postgres guarantee; "
        "SQLite serialises writers and the lite profile is one worker.",
    )
    def test_two_process_locks_compete_for_the_last_slot(self):
        import threading

        from django.db import close_old_connections

        from chatbot.turn_runner import enqueue_turn

        for text in ("one", "two"):
            self._queued_request(f"@kazi {text}")
        extra = []
        for text in ("three", "four"):
            content = encrypt_for_room(self.room, {"content": f"@kazi {text}"})
            message = Message.objects.create(
                member=self.member,
                content=json.dumps(content),
                timestamp=timezone.now(),
            )
            self.room.chats.add(message)
            extra.append(message)

        barrier = threading.Barrier(2)
        locks = [threading.Lock(), threading.Lock()]
        results = []

        def worker(message, lock):
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                results.append(enqueue_turn(
                    room_id=self.room.id,
                    user_id=self.user.id,
                    request_message_id=message.id,
                    cap=3,
                    lock=lock,
                ))
            finally:
                # close_old_connections() keeps a healthy connection
                # younger than CONN_MAX_AGE; this thread's must close.
                connection.close()

        threads = [
            threading.Thread(target=worker, args=(message, locks[index]))
            for index, message in enumerate(extra)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        self.assertEqual(sum(1 for result in results if result is not None), 1)
        self.assertEqual(sum(1 for result in results if result is None), 1)
        self.assertEqual(Turn.objects.filter(state="queued").count(), 3)

    def test_two_runners_drain_three_queued_rows_fifo_exactly_once(self):
        for text in ("one", "two", "three"):
            self._queued_request(f"@kazi {text}")
        self.llm.queue(
            _response([_text("a")]),
            _response([_text("b")]),
            _response([_text("c")]),
        )

        async def scenario():
            first = TurnRunner()
            second = TurnRunner()
            await asyncio.gather(
                first.submit(self.room.id, self.user.id),
                second.submit(self.room.id, self.user.id),
            )
            await first.drain(timeout=15)
            await second.drain(timeout=15)

        self._run(scenario())

        from chatbot.history import decrypt_stored
        from chatbot.transcript import strip_wake_word

        def _claimed_queries():
            texts = []
            for turn in Turn.objects.order_by("started_at"):
                message = Message.objects.filter(
                    turn_id=turn.pk,
                    member__User__username=self.user.username,
                ).order_by("timestamp").first()
                if message is None:
                    continue
                content, _payload = decrypt_stored(self.room, message)
                texts.append(strip_wake_word(content))
            return texts

        self.assertEqual(_claimed_queries(), ["one", "two", "three"])
        self.assertEqual(len(self.llm.calls), 3)
        self.assertEqual(Turn.objects.filter(state="completed").count(), 3)

    @override_settings(CONSENT_SKEW_SECONDS=0)
    def test_a_queued_yes_cannot_approve_a_prompt_it_never_saw(self):
        tool_call = {"id": "c1", "name": "send_email", "input": {"to": "a@b.c", "body": "hi"}}
        entered = asyncio.Event()
        release = asyncio.Event()

        async def before(n):
            if n == 1:
                entered.set()
                await release.wait()

        self.llm.before_call = before
        self.llm.queue(
            _response([_tool("c1", "send_email", tool_call["input"])], stop_reason="tool_use"),
            _response([_text("I still need your approval.")]),
            _response([_text("Sent.")]),
        )

        async def scenario():
            comm = await self._connect()
            await self._send(comm, "@kazi send it")
            await asyncio.wait_for(entered.wait(), timeout=5)
            # The "yes" is saved before the approval prompt exists.
            await self._send(comm, "@kazi yes")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="queued").count() == 1,
            ))
            release.set()
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="paused").exists(),
            ))
            await self.runner.drain(timeout=15)

            from asgiref.sync import sync_to_async

            paused = await sync_to_async(lambda: Turn.objects.get(state="paused"))()
            paused_id = paused.pk
            self.assertEqual(self.execute_tool.await_count, 0)

            # A yes sent after the prompt continues the pause. Wait for the
            # paused row itself to leave paused, not for any completed turn.
            await self._send(comm, "@kazi yes")
            self.assertTrue(await self._wait_for(
                lambda: not Turn.objects.filter(pk=paused_id, state="paused").exists(),
            ))
            await self.runner.drain(timeout=15)

            await sync_to_async(paused.refresh_from_db)()
            self.assertEqual(paused.state, "completed")
            self.assertEqual(self.execute_tool.await_count, 1)
            superseded = await sync_to_async(
                lambda: Turn.objects.filter(state="superseded").count()
            )()
            self.assertEqual(superseded, 1)

        self._run(scenario())

    def test_a_disconnect_mid_turn_still_saves_the_reply(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def before(n):
            if n == 1:
                entered.set()
                await release.wait()

        self.llm.before_call = before
        self.llm.queue(_response([_text("saved after disconnect")]))

        async def scenario():
            comm = await self._connect()
            await self._send(comm, "@kazi hello")
            await asyncio.wait_for(entered.wait(), timeout=5)
            await comm.disconnect()
            self.communicators.remove(comm)
            release.set()
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="completed").exists(),
            ))
            await self.runner.drain(timeout=10)

            reader = await self._connect()
            await reader.send_json_to({
                "command": "fetch_messages", "chatid": str(self.room.id),
            })
            frame, _frames = await self._collect(
                reader, lambda f: f.get("command") == "messages",
            )
            self.assertIsNotNone(frame)
            contents = [m.get("content") for m in frame["messages"]]
            self.assertIn("saved after disconnect", contents)

        self._run(scenario())

    def test_five_rapid_messages_cap_at_three_queued_and_refuse_the_fifth(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def before(n):
            if n == 1:
                entered.set()
                await release.wait()

        self.llm.before_call = before
        self.llm.queue(_response([_text("one")]), _response([_text("two")]),
                       _response([_text("three")]), _response([_text("four")]))

        async def scenario():
            comm = await self._connect()
            await self._send(comm, "@kazi first")
            await asyncio.wait_for(entered.wait(), timeout=5)
            for text in ("second", "third", "fourth", "fifth"):
                await self._send(comm, f"@kazi {text}")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="queued").count() == 3,
            ))
            from asgiref.sync import sync_to_async

            counts = await sync_to_async(lambda: {
                "running": Turn.objects.filter(state="running").count(),
                "queued": Turn.objects.filter(state="queued").count(),
                "total": Turn.objects.count(),
            })()
            self.assertEqual(counts["running"], 1)
            self.assertEqual(counts["queued"], 3)
            self.assertEqual(counts["total"], 4)
            from chatbot.history import decrypt_stored

            def _notices():
                texts = []
                for message in Message.objects.filter(member__User__username="kazi"):
                    content, _payload = decrypt_stored(self.room, message)
                    texts.append(content)
                return texts

            self.assertTrue(await self._wait_for(
                lambda: any("3 messages waiting" in n for n in _notices()),
            ))
            notices = await sync_to_async(_notices)()
            self.assertTrue(any("3 messages waiting" in n for n in notices))
            release.set()
            await self.runner.drain(timeout=20)
            remaining = await sync_to_async(lambda: Turn.objects.exclude(
                state__in=("completed", "failed", "cancelled", "superseded", "expired"),
            ).count())()
            self.assertEqual(remaining, 0)

        self._run(scenario())

    async def _pause_for_blocks(self, blocks, *, text="@kazi do it"):
        """Drive one turn to a real approval pause and return the paused Turn."""
        self.llm.queue(_response(blocks, stop_reason="tool_use"))
        comm = await self._connect()
        await self._send(comm, text)
        self.assertTrue(await self._wait_for(
            lambda: Turn.objects.filter(state="paused").exists(),
        ))
        return comm, await sync_to_async(
            lambda: Turn.objects.get(state="paused")
        )()

    async def _assert_still_paused(self, paused):
        await sync_to_async(paused.refresh_from_db)()
        self.assertEqual(paused.state, "paused")
        self.assertIsNotNone(paused.paused_state_enc)
        state = await sync_to_async(turns_mod.get_turn_paused_state)(paused)
        self.assertIsNotNone(state)

    def _open_profile(self):
        return patch(
            "orchestration.shell.profiles.resolve_profile",
            return_value=PROFILES["open"],
        )

    def _saved_texts(self):
        from chatbot.history import decrypt_stored

        return [
            decrypt_stored(self.room, message)[0]
            for message in Message.objects.order_by("timestamp", "id")
        ]

    @override_settings(CONSENT_SKEW_SECONDS=0)
    def test_autopilot_arm_failure_keeps_the_pause(self):
        tool = _tool("c1", "run_command", {"command": "rm scratch.txt"})

        async def scenario():
            with self._open_profile(), patch(
                "orchestration.shell.autopilot.arm", return_value=False,
            ):
                comm, paused = await self._pause_for_blocks([tool])
                await self._send(comm, "@kazi autopilot")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="completed").count() >= 1,
                ))
                await self.runner.drain(timeout=15)
                await self._assert_still_paused(paused)

                # A real yes still resumes the held action once.
                self.llm.queue(_response([_text("Done.")]))
                await self._send(comm, "@kazi yes")
                self.assertTrue(await self._wait_for(
                    lambda: not Turn.objects.filter(
                        pk=paused.pk, state="paused",
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)
                await sync_to_async(paused.refresh_from_db)()
                self.assertEqual(paused.state, "completed")
                self.assertEqual(self.execute_tool.await_count, 1)

        self._run(scenario())

    @override_settings(CONSENT_SKEW_SECONDS=0)
    def test_autopilot_on_a_mixed_batch_keeps_the_pause(self):
        shell = _tool(
            "c1", "run_command", {"command": "rm scratch.txt"},
        )
        email = _tool("c2", "send_email", {"to": "a@b.c", "body": "hi"})

        async def scenario():
            with self._open_profile(), patch(
                "orchestration.shell.autopilot.arm", return_value=True,
            ):
                comm, paused = await self._pause_for_blocks([shell, email])
                await self._send(comm, "@kazi autopilot")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="completed").count() >= 1,
                ))
                await self.runner.drain(timeout=15)
                await self._assert_still_paused(paused)

                self.llm.queue(_response([_text("Done.")]))
                await self._send(comm, "@kazi yes")
                self.assertTrue(await self._wait_for(
                    lambda: not Turn.objects.filter(
                        pk=paused.pk, state="paused",
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)
                await sync_to_async(paused.refresh_from_db)()
                self.assertEqual(paused.state, "completed")
                self.assertEqual(self.execute_tool.await_count, 2)

        self._run(scenario())

    def test_a_bare_autopilot_with_nothing_pending_is_answered_truthfully(self):
        async def scenario():
            with self._open_profile():
                comm = await self._connect()
                await self._send(comm, "@kazi autopilot")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="completed").exists(),
                ))
                await self.runner.drain(timeout=15)

        self._run(scenario())

        self.assertEqual(self.llm.calls, [])
        self.assertFalse(self._is_autopilot_armed())
        replies = [
            text for text in self._saved_texts() if "Autopilot" in text
        ]
        self.assertTrue(replies)
        self.assertIn("Autopilot was not armed", replies[-1])
        self.assertIn("approval prompt", replies[-1])

    def test_a_bare_autopilot_when_already_armed_says_so_and_keeps_the_window(self):
        from orchestration.shell import autopilot

        self._arm_autopilot()
        before = autopilot.status(self.user.id, self.room.id)["expires_at"]

        async def scenario():
            with self._open_profile():
                comm = await self._connect()
                await self._send(comm, "@kazi autopilot")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="completed").exists(),
                ))
                await self.runner.drain(timeout=15)

        self._run(scenario())

        self.assertEqual(self.llm.calls, [])
        self.assertTrue(self._is_autopilot_armed())
        self.assertEqual(
            autopilot.status(self.user.id, self.room.id)["expires_at"], before,
        )
        replies = [
            text for text in self._saved_texts() if "Autopilot" in text
        ]
        self.assertTrue(replies)
        self.assertIn("already armed", replies[-1])
        self.assertNotIn("was not armed", replies[-1])

    def test_a_bare_autopilot_in_a_sandboxed_room_says_it_does_not_apply(self):
        async def scenario():
            comm = await self._connect()
            await self._send(comm, "@kazi autopilot")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="completed").exists(),
            ))
            await self.runner.drain(timeout=15)

        self._run(scenario())

        self.assertEqual(self.llm.calls, [])
        self.assertFalse(self._is_autopilot_armed())
        replies = [
            text for text in self._saved_texts() if "Autopilot" in text
        ]
        self.assertTrue(replies)
        self.assertIn("doesn't apply", replies[-1])
        self.assertIn("sandboxed", replies[-1])
        self.assertNotIn("approval prompt", replies[-1])

    def test_a_bare_autopilot_when_already_armed_in_a_tainted_room_warns_about_network(self):
        self._arm_autopilot()

        async def scenario():
            with self._open_profile(), patch(
                "orchestration.coordinator._conversation_tainted",
                return_value=True,
            ):
                comm = await self._connect()
                await self._send(comm, "@kazi autopilot")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="completed").exists(),
                ))
                await self.runner.drain(timeout=15)

        self._run(scenario())

        self.assertEqual(self.llm.calls, [])
        self.assertTrue(self._is_autopilot_armed())
        replies = [
            text for text in self._saved_texts() if "Autopilot" in text
        ]
        self.assertTrue(replies)
        self.assertIn("already armed", replies[-1])
        self.assertIn(
            "commands that reach the network will still ask", replies[-1],
        )

    def test_a_bare_autopilot_with_an_unreadable_state_says_so(self):
        async def scenario():
            with self._open_profile(), patch(
                "orchestration.shell.autopilot.is_armed",
                side_effect=RuntimeError("autopilot store down"),
            ):
                comm = await self._connect()
                await self._send(comm, "@kazi autopilot")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="completed").exists(),
                ))
                await self.runner.drain(timeout=15)

        self._run(scenario())

        self.assertEqual(self.llm.calls, [])
        self.assertFalse(self._is_autopilot_armed())
        replies = [
            text for text in self._saved_texts() if "autopilot" in text.lower()
        ]
        self.assertTrue(replies)
        self.assertIn("couldn't read", replies[-1])
        self.assertNotIn("Autopilot was not armed", replies[-1])

    @override_settings(CONSENT_SKEW_SECONDS=0)
    def test_the_arm_confirmation_reaches_the_socket_as_a_saved_message(self):
        tool = _tool("c1", "run_command", {"command": "rm scratch.txt"})

        async def scenario():
            with self._open_profile():
                comm, _paused = await self._pause_for_blocks([tool])
                self.llm.queue(_response([_text("done")]))
                await self._send(comm, "@kazi autopilot")
                frames = []
                while True:
                    frame = await comm.receive_json_from(timeout=8)
                    frames.append(frame)
                    if frame.get("command") == "ai_message_saved":
                        content = (frame.get("message") or {}).get("content") or ""
                        if "done" in content:
                            break
                await self.runner.drain(timeout=15)
                return frames

        frames = self._run(scenario())

        saved = [
            (index, frame.get("message") or {})
            for index, frame in enumerate(frames)
            if frame.get("command") == "ai_message_saved"
        ]
        arm = [
            (index, message) for index, message in saved
            if "Autopilot armed" in (message.get("content") or "")
        ]
        turn = [
            (index, message) for index, message in saved
            if "done" in (message.get("content") or "")
        ]
        self.assertEqual(len(arm), 1, "the arm confirmation was not saved once")
        self.assertEqual(len(turn), 1, "the resumed turn's reply was not saved once")
        self.assertLess(arm[0][0], turn[0][0])
        self.assertIs(arm[0][1].get("turn_continues"), True)
        self.assertNotIn("turn_continues", turn[0][1])
        self.assertNotIn(
            "Autopilot armed", turn[0][1].get("content") or "",
            "the turn's saved reply also carried the arm confirmation",
        )
        streamed = [
            frame.get("chunk") or ""
            for frame in frames
            if frame.get("command") == "ai_stream"
        ]
        self.assertFalse(
            any("Autopilot armed" in chunk for chunk in streamed),
            "the arm confirmation was streamed instead of saved",
        )

    def test_a_disarm_notice_frame_does_not_say_the_turn_continues(self):
        self._arm_autopilot()

        def _is_disarm_frame(frame):
            content = (frame.get("message") or {}).get("content") or ""
            return (
                frame.get("command") == "ai_message_saved"
                and "Autopilot disarmed" in content
            )

        async def scenario():
            comm = await self._connect()
            await self._send(comm, "@kazi autopilot off")
            frame, _frames = await self._collect(comm, _is_disarm_frame)
            self.assertIsNotNone(frame)
            return frame

        frame = self._run(scenario())
        self.assertNotIn("turn_continues", frame.get("message") or {})

    def test_a_stop_notice_frame_does_not_say_the_turn_continues(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def before(n):
            if n == 1:
                entered.set()
                await release.wait()

        self.llm.before_call = before
        self.llm.queue(_response([_text("working")]))

        def _is_stop_frame(frame):
            content = (frame.get("message") or {}).get("content") or ""
            return (
                frame.get("command") == "ai_message_saved"
                and STOP_NOTICE in content
            )

        async def scenario():
            comm = await self._connect()
            await self._send(comm, "@kazi long thing")
            await asyncio.wait_for(entered.wait(), timeout=5)
            await self._send(comm, "@kazi stop")
            frame, _frames = await self._collect(comm, _is_stop_frame)
            self.assertIsNotNone(frame)
            release.set()
            await self.runner.drain(timeout=15)
            return frame

        frame = self._run(scenario())
        self.assertNotIn("turn_continues", frame.get("message") or {})

    @override_settings(CONSENT_SKEW_SECONDS=0)
    def test_the_model_sees_the_autopilot_state_before_and_after_arming(self):
        from orchestration.tool_schemas import get_tool_definitions as real_tools

        tool = _tool("c1", "run_command", {"command": "rm scratch.txt"})
        not_armed = "Autopilot was not armed for this room when this step began"
        armed = "Autopilot was armed for this room when this step began"
        open_env = {
            "profile": "open", "sandboxed": False, "platform": "Linux",
            "shell": "bash", "taint_minutes": 15,
        }

        def tools_with_shell(**kwargs):
            # The test process has no SHELL_EXEC_TOKEN, so the connector would
            # not otherwise be offered; the shell section rides with it.
            return real_tools(available_actions={"run_command"}, **kwargs)

        async def scenario():
            with self._open_profile(), patch(
                "orchestration.shell.environment.get_shell_environment",
                new=AsyncMock(return_value=open_env),
            ), patch(
                "orchestration.agent_loop.get_tool_definitions",
                new=tools_with_shell,
            ):
                comm = await self._connect()
                # The live sequence: a bare autopilot is answered by the
                # harness, then a shell command pauses for approval, then the
                # approval reply arms the window and resumes the run.
                await self._send(comm, "@kazi autopilot")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="completed").exists(),
                ))
                await self.runner.drain(timeout=15)
                self.assertEqual(self.llm.calls, [])

                self.llm.queue(_response([tool], stop_reason="tool_use"))
                await self._send(comm, "@kazi rm scratch.txt")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="paused").exists(),
                ))
                self.assertEqual(len(self.llm.calls), 1)

                self.llm.queue(_response([_text("done")]))
                await self._send(comm, "@kazi autopilot")
                self.assertTrue(await self._wait_for(
                    lambda: len(self.llm.calls) >= 2,
                ))
                await self.runner.drain(timeout=15)

        self._run(scenario())

        before = self.llm.calls[0]["system"]
        after = self.llm.calls[1]["system"]
        self.assertIn(not_armed, before)
        self.assertNotIn(armed, before)
        self.assertIn(armed, after)
        self.assertNotIn(not_armed, after)
        self.assertNotIn("right now", before)
        self.assertNotIn("right now", after)

    @override_settings(CONSENT_SKEW_SECONDS=0)
    def test_the_resumed_run_is_told_the_reply_armed_autopilot(self):
        from orchestration.tool_schemas import get_tool_definitions as real_tools

        tool = _tool("c1", "run_command", {"command": "rm scratch.txt"})
        fact = '[Harness: the user replied "autopilot" to the approval prompt.'
        open_env = {
            "profile": "open", "sandboxed": False, "platform": "Linux",
            "shell": "bash", "taint_minutes": 15,
        }

        def tools_with_shell(**kwargs):
            return real_tools(available_actions={"run_command"}, **kwargs)

        async def scenario():
            with self._open_profile(), patch(
                "orchestration.shell.environment.get_shell_environment",
                new=AsyncMock(return_value=open_env),
            ), patch(
                "orchestration.agent_loop.get_tool_definitions",
                new=tools_with_shell,
            ):
                comm = await self._connect()
                await self._send(comm, "@kazi autopilot off")
                self.assertTrue(await self._wait_for(
                    lambda: any(
                        "Autopilot was not armed" in text
                        for text in self._saved_texts()
                    ),
                ))

                self.llm.queue(_response([tool], stop_reason="tool_use"))
                await self._send(comm, "@kazi rm scratch.txt")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="paused").exists(),
                ))
                self.assertEqual(len(self.llm.calls), 1)

                self.llm.queue(_response([_text("done")]))
                await self._send(comm, "@kazi autopilot")
                self.assertTrue(await self._wait_for(
                    lambda: len(self.llm.calls) >= 2,
                ))
                await self.runner.drain(timeout=15)

        self._run(scenario())

        before = self.llm.calls[0]["system"]
        after = self.llm.calls[1]["system"]
        self.assertNotIn(fact, before)
        self.assertIn(fact, after)
        self.assertIn(
            "approved the held command and armed autopilot for this room",
            after,
        )

    @override_settings(CONSENT_SKEW_SECONDS=0)
    def test_a_plain_yes_resume_does_not_get_the_autopilot_fact(self):
        from orchestration.tool_schemas import get_tool_definitions as real_tools

        tool = _tool("c1", "run_command", {"command": "rm scratch.txt"})
        fact = '[Harness: the user replied "autopilot" to the approval prompt.'
        open_env = {
            "profile": "open", "sandboxed": False, "platform": "Linux",
            "shell": "bash", "taint_minutes": 15,
        }

        def tools_with_shell(**kwargs):
            return real_tools(available_actions={"run_command"}, **kwargs)

        async def scenario():
            with self._open_profile(), patch(
                "orchestration.shell.environment.get_shell_environment",
                new=AsyncMock(return_value=open_env),
            ), patch(
                "orchestration.agent_loop.get_tool_definitions",
                new=tools_with_shell,
            ):
                comm = await self._connect()
                self.llm.queue(_response([tool], stop_reason="tool_use"))
                await self._send(comm, "@kazi rm scratch.txt")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="paused").exists(),
                ))
                self.assertEqual(len(self.llm.calls), 1)

                self.llm.queue(_response([_text("done")]))
                await self._send(comm, "@kazi yes")
                self.assertTrue(await self._wait_for(
                    lambda: len(self.llm.calls) >= 2,
                ))
                await self.runner.drain(timeout=15)

        self._run(scenario())

        self.assertNotIn(fact, self.llm.calls[1]["system"])

    @override_settings(CONSENT_SKEW_SECONDS=0)
    def test_a_mid_turn_disarm_leaves_no_right_now_claim_and_the_next_batch_asks(self):
        from orchestration.tool_schemas import get_tool_definitions as real_tools

        tool = _tool("c1", "run_command", {"command": "rm scratch.txt"})
        open_env = {
            "profile": "open", "sandboxed": False, "platform": "Linux",
            "shell": "bash", "taint_minutes": 15,
        }

        def tools_with_shell(**kwargs):
            return real_tools(available_actions={"run_command"}, **kwargs)

        entered = asyncio.Event()
        release = asyncio.Event()

        async def before(n):
            if n == 2:
                entered.set()
                await release.wait()

        self._arm_autopilot()

        async def scenario():
            self.llm.before_call = before
            with self._open_profile(), patch(
                "orchestration.shell.environment.get_shell_environment",
                new=AsyncMock(return_value=open_env),
            ), patch(
                "orchestration.agent_loop.get_tool_definitions",
                new=tools_with_shell,
            ):
                comm = await self._connect()
                self.llm.queue(
                    _response([tool], stop_reason="tool_use"),
                    _response([tool], stop_reason="tool_use"),
                )
                await self._send(comm, "@kazi rm scratch.txt")
                await asyncio.wait_for(entered.wait(), timeout=8)
                self.assertTrue(await self._maybe_true(self._is_autopilot_armed))
                await self._send(comm, "@kazi autopilot off")
                self.assertTrue(await self._wait_for(
                    lambda: not self._is_autopilot_armed(),
                ))
                release.set()
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        state="paused", pause_kind="approval",
                    ).exists(),
                ))
                await self._send(comm, "@kazi no")
                self.assertTrue(await self._wait_for(
                    lambda: not Turn.objects.filter(state="paused").exists(),
                ))
                await self.runner.drain(timeout=15)

        self._run(scenario())

        self.assertEqual(len(self.llm.calls), 2)
        for call in self.llm.calls:
            system = call.get("system") or ""
            self.assertIn(
                "Autopilot was armed for this room when this step began",
                system,
            )
            self.assertNotIn("right now", system)

    @override_settings(CONSENT_SKEW_SECONDS=0)
    def test_a_stop_after_arming_saves_armed_before_off(self):
        tool = _tool("c1", "run_command", {"command": "rm scratch.txt"})
        entered = asyncio.Event()
        release = asyncio.Event()

        async def before(n):
            if n == 2:
                entered.set()
                await release.wait()

        async def scenario():
            self.llm.before_call = before
            with self._open_profile():
                comm, _paused = await self._pause_for_blocks([tool])
                self.llm.queue(_response([_text("done")]))
                await self._send(comm, "@kazi autopilot")
                await asyncio.wait_for(entered.wait(), timeout=8)
                self.assertTrue(await self._maybe_true(self._is_autopilot_armed))
                await self._send(comm, "@kazi stop")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        cancel_requested_at__isnull=False,
                    ).exists(),
                    timeout=5,
                ))
                release.set()
                self.assertTrue(await self._wait_for(
                    lambda: not Turn.objects.filter(
                        state__in=("running", "committing", "paused"),
                    ).exists(),
                    timeout=10,
                ))
                await self.runner.drain(timeout=15)

        self._run(scenario())

        self.assertFalse(self._is_autopilot_armed())
        texts = self._saved_texts()
        armed = [
            index for index, text in enumerate(texts)
            if "Autopilot armed" in text
        ]
        off = [
            index for index, text in enumerate(texts)
            if "Autopilot is now off" in text
        ]
        self.assertEqual(len(armed), 1, "the arm confirmation was not saved once")
        self.assertEqual(len(off), 1, "the stop notice was not saved once")
        self.assertLess(armed[0], off[0])
        turn_reply = [text for text in texts if "done" in text]
        self.assertTrue(turn_reply, "the resumed turn's saved reply is missing")
        self.assertNotIn("Autopilot armed", turn_reply[-1])

    @override_settings(CONSENT_SKEW_SECONDS=0)
    def test_a_failed_arm_notice_streams_once_and_the_turn_still_resumes(self):
        from chatbot.kazi_messages import (
            KaziMessageError,
            persist_kazi_message as real_persist,
        )

        tool = _tool("c1", "run_command", {"command": "rm scratch.txt"})

        def fail_arm_notice(room, **kwargs):
            if "Autopilot armed" in (kwargs.get("content") or ""):
                raise KaziMessageError("room key down")
            return real_persist(room, **kwargs)

        async def scenario():
            with self._open_profile(), patch(
                "chatbot.kazi_messages.persist_kazi_message",
                side_effect=fail_arm_notice,
            ):
                comm, paused = await self._pause_for_blocks([tool])
                self.llm.queue(_response([_text("done")]))
                await self._send(comm, "@kazi autopilot")
                frames = []
                while True:
                    frame = await comm.receive_json_from(timeout=8)
                    frames.append(frame)
                    if frame.get("command") == "ai_message_saved":
                        content = (frame.get("message") or {}).get("content") or ""
                        if "done" in content:
                            break
                await self.runner.drain(timeout=15)
                return frames, paused.pk

        frames, paused_id = self._run(scenario())

        streamed = [
            frame.get("chunk") or ""
            for frame in frames
            if frame.get("command") == "ai_stream"
        ]
        self.assertEqual(
            sum("Autopilot armed" in chunk for chunk in streamed), 1,
            "the fallback should stream the confirmation exactly once",
        )
        saved = [
            frame.get("message") or {}
            for frame in frames
            if frame.get("command") == "ai_message_saved"
        ]
        arm_saved = [
            message for message in saved
            if "Autopilot armed" in (message.get("content") or "")
        ]
        self.assertEqual(len(arm_saved), 1)
        self.assertEqual(
            (arm_saved[0].get("content") or "").count("Autopilot armed"), 1,
        )
        self.assertIn("done", arm_saved[0].get("content") or "")
        self.assertTrue(self._is_autopilot_armed())
        self.assertEqual(self.execute_tool.await_count, 1)
        self.assertEqual(Turn.objects.get(pk=paused_id).state, "completed")

    @override_settings(CONSENT_SKEW_SECONDS=0)
    def test_quota_still_blocked_keeps_the_pause(self):
        pause_payload = {
            "messages": [],
            "awaiting_budget": True,
            "awaiting_quota": True,
            "end_reason": "quota",
            "token_budget": 100000,  # nosec B105 — a token count, not a credential
            "active_seconds": 0.0,
            "wall_started_at": timezone.now().timestamp(),
        }
        paused = Turn.objects.create(
            room=self.room, user=self.user, state="running",
            started_at=timezone.now(), attempt=1,
        )
        self.assertTrue(turns_mod.pause_turn(
            str(paused.pk), paused.version,
            state_payload=pause_payload, pause_kind="quota",
        ))
        paused.refresh_from_db()
        self.llm.queue(_response([_text("Continued.")]))

        async def scenario():
            comm = await self._connect()
            with patch(
                "orchestration.coordinator._quota_resume_still_blocked",
                new=AsyncMock(return_value=TokenQuotaExceeded(3600)),
            ):
                await self._send(comm, "@kazi continue")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="completed").count() >= 1,
                ))
                await self.runner.drain(timeout=15)
                await self._assert_still_paused(paused)

            with patch(
                "orchestration.coordinator._quota_resume_still_blocked",
                new=AsyncMock(return_value=None),
            ):
                await self._send(comm, "@kazi continue")
                self.assertTrue(await self._wait_for(
                    lambda: not Turn.objects.filter(
                        pk=paused.pk, state="paused",
                    ).exists(),
                ))
                await self.runner.drain(timeout=15)

            await sync_to_async(paused.refresh_from_db)()
            self.assertEqual(paused.state, "completed")

        self._run(scenario())

    def _committing_turn(self):
        turn = Turn.objects.create(
            room=self.room, user=self.user, state="running",
            started_at=timezone.now(), attempt=1,
        )
        moved = turns_mod.transition(
            str(turn.pk), turn.version, "committing",
            from_state="running", end_reason="finished",
        )
        self.assertTrue(moved)
        turn.refresh_from_db()
        return turn

    def _notice_texts(self):
        return self._turn_notices()

    def test_a_failed_disarm_on_a_bare_stop_saves_a_notice(self):
        self.llm.queue(_response([_text("ok")]))

        async def scenario():
            comm = await self._connect()
            with patch(
                "orchestration.shell.autopilot.disarm",
                side_effect=RuntimeError("write down"),
            ):
                await self._send(comm, "@kazi stop")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="completed").exists(),
                ))
                await self.runner.drain(timeout=10)

        self._run(scenario())
        self.assertIn(DISARM_FAILED_NOTICE, self._notice_texts())

    def test_a_failed_disarm_on_a_bare_stop_at_the_cap_saves_a_notice(self):
        for text in ("one", "two", "three"):
            self._queued_request(f"@kazi {text}")

        async def scenario():
            comm = await self._connect()
            with patch(
                "orchestration.shell.autopilot.disarm",
                side_effect=RuntimeError("write down"),
            ):
                await self._send(comm, "@kazi stop")
                self.assertTrue(await self._wait_for(
                    lambda: any("3 messages waiting" in text
                                for text in self._notice_texts()),
                ))

        self._run(scenario())
        texts = self._notice_texts()
        self.assertIn(DISARM_FAILED_NOTICE, texts)
        self.assertEqual(Turn.objects.count(), 3)

    def test_a_disarm_notice_failure_does_not_derail_the_message(self):
        self.llm.queue(_response([_text("ok")]))

        async def scenario():
            comm = await self._connect()
            with patch(
                "orchestration.shell.autopilot.disarm",
                side_effect=RuntimeError("write down"),
            ), patch(
                "chatbot.turn_runner._persist_immediate_notice",
                side_effect=RuntimeError("notice down"),
            ):
                await self._send(comm, "@kazi stop")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="completed").exists(),
                ))
                await self.runner.drain(timeout=10)

        self._run(scenario())

    def test_a_claim_error_recovers_and_answers(self):
        self.llm.queue(_response([_text("answered")]))
        self._queued_request("@kazi hello")
        real_claim = turns_mod.claim_next_queued
        calls = {"n": 0}

        def flaky(room_id, user_id):
            calls["n"] += 1
            if calls["n"] <= 3:
                raise RuntimeError("db down")
            return real_claim(room_id, user_id)

        async def scenario():
            with patch(
                "chatbot.turn_runner.claim_next_queued", side_effect=flaky,
            ), patch("chatbot.turn_runner.CLAIM_RETRY_BASE_SECONDS", 0.01):
                await self.runner.submit(self.room.id, self.user.id)
                await self.runner.drain(timeout=15)

        self._run(scenario())
        self.assertGreaterEqual(calls["n"], 4)
        self.assertEqual(Turn.objects.filter(state="completed").count(), 1)

    def test_one_retrying_drainer_per_key(self):
        async def scenario():
            with patch(
                "chatbot.turn_runner.claim_next_queued",
                side_effect=RuntimeError("db down"),
            ), patch("chatbot.turn_runner.CLAIM_RETRY_BASE_SECONDS", 0.05):
                await self.runner.submit(self.room.id, self.user.id)
                for _ in range(100):
                    if self.runner._retry_tasks:
                        break
                    await asyncio.sleep(0.01)
                self.assertEqual(len(self.runner._retry_tasks), 1)
                for _ in range(4):
                    returned = await self.runner.submit(
                        self.room.id, self.user.id,
                    )
                    self.assertIn(returned, self.runner._tasks)
                self.assertEqual(len(self.runner._tasks), 1)

        self._run(scenario())

    def test_a_non_shutdown_committing_error_is_reply_not_saved(self):
        turn = self._committing_turn()

        async def scenario():
            ref = turns_mod.TurnRef(
                str(turn.pk), turn.version, "committing",
            )
            await self.runner._end_still_running(ref)

        self._run(scenario())
        turn.refresh_from_db()
        self.assertEqual(turn.state, "failed")
        self.assertEqual(turn.end_reason, "reply_not_saved")
        self.assertIs(turn.partial, True)

    def test_shutdown_committing_without_a_reply_gets_one_notice(self):
        turn = self._committing_turn()

        async def scenario():
            ref = turns_mod.TurnRef(
                str(turn.pk), turn.version, "committing",
            )
            self.assertTrue(await self.runner._end_still_running(
                ref, end_reason="shutdown", partial=True,
            ))
            self.runner._shutdown_turns[str(turn.pk)] = (
                self.room.id, self.user.id,
            )
            await self.runner.shutdown(grace_seconds=1)

        self._run(scenario())
        turn.refresh_from_db()
        self.assertEqual(turn.state, "failed")
        self.assertEqual(turn.end_reason, "shutdown")
        self.assertIs(turn.partial, True)
        self.assertEqual(self._notice_texts().count(REAP_NOTICE), 1)

    def test_shutdown_committing_with_a_saved_reply_completes(self):
        turn = self._committing_turn()
        persist_kazi_message(
            self.room, content="done", origin=ORIGIN_TURN, turn=turn.pk,
        )

        async def scenario():
            ref = turns_mod.TurnRef(
                str(turn.pk), turn.version, "committing",
            )
            self.assertTrue(await self.runner._end_still_running(
                ref, end_reason="shutdown", partial=True,
            ))
            self.runner._shutdown_turns[str(turn.pk)] = (
                self.room.id, self.user.id,
            )
            await self.runner.shutdown(grace_seconds=1)

        self._run(scenario())
        turn.refresh_from_db()
        self.assertEqual(turn.state, "completed")
        self.assertFalse(any(
            text == REAP_NOTICE for text in self._notice_texts()
        ))

    def test_link_failure_rolls_back_and_saves_a_notice(self):
        async def scenario():
            comm = await self._connect()
            with patch("orchestration.turns.link_message", return_value=False):
                await self._send(comm, "@kazi hello")
                self.assertTrue(await self._wait_for(
                    lambda: any(RECORD_FAILED_NOTICE in text
                                for text in self._notice_texts()),
                ))
            self.assertEqual(
                await sync_to_async(lambda: Turn.objects.count())(), 0,
            )

        self._run(scenario())

    @override_settings(CONSENT_SKEW_SECONDS=0)
    def test_a_lost_pause_swap_shows_the_already_resumed_line(self):
        tool = _tool("c1", "send_email", {"to": "a@b.c", "body": "hi"})

        async def scenario():
            comm, paused = await self._pause_for_blocks([tool])
            with patch(
                "chatbot.turn_runner.continue_pause_turn",
                side_effect=turns_mod.PauseContinuationLost("lost"),
            ):
                await self._send(comm, "@kazi yes")
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(state="completed").exists(),
                ))
                await self.runner.drain(timeout=10)
            await self._assert_still_paused(paused)
            placeholder = await sync_to_async(
                lambda: Turn.objects.filter(state="completed").get()
            )()
            reply = await sync_to_async(
                lambda: Message.objects.filter(
                    turn_id=placeholder.pk, member__User__username="kazi",
                ).first()
            )()
            self.assertIsNotNone(reply)
            from chatbot.history import decrypt_stored

            content, _payload = decrypt_stored(self.room, reply)
            self.assertIn("already resumed elsewhere", content)

        self._run(scenario())

    @override_settings(TURN_SHUTDOWN_GRACE_SECONDS=1)
    def test_a_stalled_claim_does_not_hold_shutdown(self):
        self.llm.queue(_response([_text("never")]))
        release = threading.Event()

        def blocking_claim(*args, **kwargs):
            release.wait(10)
            return None

        async def scenario():
            try:
                with patch(
                    "chatbot.turn_runner.claim_next_queued",
                    side_effect=blocking_claim,
                ):
                    comm = await self._connect()
                    await self._send(comm, "@kazi hello")
                    await asyncio.sleep(0.1)
                    start = asyncio.get_running_loop().time()
                    await self._lifespan_shutdown(None, at_complete={})
                    elapsed = asyncio.get_running_loop().time() - start
                    self.assertLess(elapsed, 4.0)
            finally:
                release.set()

        self._run(scenario())

    @override_settings(CONSENT_SKEW_SECONDS=0, TURN_SHUTDOWN_GRACE_SECONDS=1)
    def test_a_stalled_swap_does_not_hold_shutdown(self):
        tool = _tool("c1", "send_email", {"to": "a@b.c", "body": "hi"})
        real_continue = turns_mod.continue_pause
        entered = threading.Event()
        release = threading.Event()

        def blocking_swap(placeholder, paused, *, message_id=None):
            ref = real_continue(placeholder, paused, message_id=message_id)
            entered.set()
            release.wait(10)
            return ref

        async def scenario():
            try:
                comm, _paused = await self._pause_for_blocks([tool])
                with patch(
                    "chatbot.turn_runner.continue_pause_turn",
                    side_effect=blocking_swap,
                ):
                    await self._send(comm, "@kazi yes")
                    entered_ok = await asyncio.wait_for(
                        asyncio.get_running_loop().run_in_executor(
                            None, entered.wait, 5,
                        ),
                        timeout=6,
                    )
                    self.assertTrue(entered_ok, "the pause swap never ran")
                    start = asyncio.get_running_loop().time()
                    await self._lifespan_shutdown(None, at_complete={})
                    elapsed = asyncio.get_running_loop().time() - start
                    self.assertLess(elapsed, 4.0)
                    # Shutdown's own deadline returns on time even if the
                    # drainer hangs, so also prove the drainer's swap wait is
                    # bounded: no runner task may still be stuck.
                    self.assertEqual(await self._stuck_runner_tasks(), [])
            finally:
                release.set()

        self._run(scenario())

    async def _stuck_runner_tasks(self, within=3.0):
        """Runner tasks still pending ``within`` seconds after shutdown.

        Shutdown's outer deadline can return while a drainer is still in its
        own bounded cleanup. A bounded wait finishes within its budget; an
        unbounded one stays stuck until the test releases the stalled call.
        """
        pending = [
            task for task in (self.runner._tasks | self.runner._ending_tasks)
            if not task.done()
        ]
        if pending:
            await asyncio.wait(pending, timeout=within)
        return [task for task in pending if not task.done()]

    @override_settings(TURN_SHUTDOWN_GRACE_SECONDS=1)
    def test_a_stalled_ending_does_not_hold_shutdown(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def before(n):
            if n == 1:
                entered.set()
                await asyncio.Event().wait()

        async def blocking_transition(*args, **kwargs):
            await release.wait()
            return True

        self.llm.before_call = before
        self.llm.queue(_response([_text("never")]))

        async def scenario():
            try:
                with patch(
                    "orchestration.turns.atransition",
                    new=blocking_transition,
                ):
                    comm = await self._connect()
                    await self._send(comm, "@kazi hello")
                    await asyncio.wait_for(entered.wait(), timeout=5)
                    start = asyncio.get_running_loop().time()
                    await asyncio.wait_for(
                        self._lifespan_shutdown(None, at_complete={}),
                        timeout=8,
                    )
                    elapsed = asyncio.get_running_loop().time() - start
                    self.assertLess(elapsed, 4.0)
                    # The ending write itself must be bounded, not only
                    # shutdown's outer wait: no runner task may still be stuck.
                    self.assertEqual(await self._stuck_runner_tasks(), [])
            finally:
                release.set()

        self._run(scenario())

    @override_settings(CONSENT_SKEW_SECONDS=0, TURN_SHUTDOWN_GRACE_SECONDS=1)
    def test_cancellation_during_the_pause_swap_ends_the_resumed_turn(self):
        tool = _tool("c1", "send_email", {"to": "a@b.c", "body": "hi"})
        real_continue = turns_mod.continue_pause
        entered = threading.Event()
        release = threading.Event()

        def blocking_swap(placeholder, paused, *, message_id=None):
            ref = real_continue(placeholder, paused, message_id=message_id)
            entered.set()
            release.wait(10)
            return ref

        async def scenario():
            try:
                comm, paused = await self._pause_for_blocks([tool])
                # Patch below _continue_in_thread so its connection close still
                # runs; a worker-thread connection left open blocks the Postgres
                # test-database drop at teardown.
                with patch(
                    "chatbot.turn_runner.continue_pause_turn",
                    side_effect=blocking_swap,
                ):
                    await self._send(comm, "@kazi yes")
                    entered_ok = await asyncio.get_running_loop().run_in_executor(
                        None, entered.wait, 5,
                    )
                    self.assertTrue(entered_ok, "the pause swap never ran")
                    shutdown = asyncio.create_task(
                        self.runner.shutdown(grace_seconds=1),
                    )
                    # Wait until shutdown has cancelled the drain and the
                    # cancellation handler is waiting on the in-flight swap.
                    deadline = asyncio.get_running_loop().time() + 3
                    while asyncio.get_running_loop().time() < deadline:
                        if any(
                            task.cancelling() for task in self.runner._tasks
                        ):
                            break
                        await asyncio.sleep(0.02)
                    release.set()
                    await asyncio.wait_for(shutdown, timeout=8)
                await sync_to_async(paused.refresh_from_db)()
                self.assertIn(paused.state, {"failed", "cancelled"})
                self.assertTrue(await sync_to_async(
                    lambda: Turn.objects.filter(state="superseded").exists()
                )())
            finally:
                release.set()

        self._run(scenario())

    @override_settings(TURN_SHUTDOWN_GRACE_SECONDS=1)
    def test_the_lifespan_outer_bound_still_stops_the_heartbeat(self):
        from Backend.asgi import lifespan

        stopped = []

        async def stalled_shutdown(self, grace_seconds=None):
            await asyncio.sleep(30)

        async def fake_stop():
            stopped.append(True)

        async def scenario():
            sent = []

            async def receive():
                return {"type": "lifespan.shutdown"}

            async def send(message):
                sent.append(message)

            start = asyncio.get_running_loop().time()
            with patch.object(
                TurnRunner, "shutdown", new=stalled_shutdown,
            ), patch(
                "orchestration.turn_leases.stop_heartbeat", new=fake_stop,
            ):
                await asyncio.wait_for(
                    lifespan({"type": "lifespan"}, receive, send),
                    timeout=12,
                )
            elapsed = asyncio.get_running_loop().time() - start
            self.assertLess(elapsed, 10.0)
            self.assertEqual(sent[-1]["type"], "lifespan.shutdown.complete")
            self.assertEqual(stopped, [True])

        self._run(scenario())

    @override_settings(TURN_SHUTDOWN_GRACE_SECONDS=1)
    def test_a_stalled_active_read_does_not_expire_another_workers_queue(self):
        queued = self._queued_request("@kazi queued")
        release = threading.Event()

        def blocking_active(*args, **kwargs):
            release.wait(10)
            return False  # would mean "not active" if it ever returned

        async def scenario():
            self.runner._keys[f"{self.room.id}:{self.user.id}"] = (
                self.room.id, self.user.id,
            )
            try:
                with patch(
                    "chatbot.turn_runner._active_turn_exists",
                    side_effect=blocking_active,
                ):
                    await self.runner.shutdown(grace_seconds=1)
            finally:
                release.set()
            await sync_to_async(queued.refresh_from_db)()
            self.assertEqual(queued.state, "queued")

        self._run(scenario())

    def _turn_notices(self):
        from chatbot.history import decrypt_stored

        texts = []
        for message in Message.objects.filter(member__User__username="kazi"):
            content, payload = decrypt_stored(self.room, message)
            if (payload or {}).get("origin") == "turn_notice":
                texts.append(content)
        return texts

    async def _lifespan_shutdown(self, turn_id, *, at_complete):
        from Backend.asgi import lifespan

        sent = []

        async def receive():
            return {"type": "lifespan.shutdown"}

        async def send(message):
            sent.append(message)
            if message.get("type") == "lifespan.shutdown.complete":
                # A worker-thread read: a test may have the shared ORM thread
                # deliberately blocked to prove the shutdown bound.
                at_complete["turns"] = await sync_to_async(_closing(lambda: {
                    str(pk): (state, reason, partial)
                    for pk, state, reason, partial in Turn.objects.values_list(
                        "id", "state", "end_reason", "partial",
                    )
                }), thread_sensitive=False)()
                at_complete["notices"] = await sync_to_async(
                    _closing(self._turn_notices), thread_sensitive=False,
                )()

        await lifespan({"type": "lifespan"}, receive, send)
        self.assertEqual(sent[-1]["type"], "lifespan.shutdown.complete")
        self.assertEqual(len(sent), 1)

    @override_settings(CONSENT_SKEW_SECONDS=0, TURN_SHUTDOWN_GRACE_SECONDS=1)
    def test_a_resumed_turn_cancelled_at_shutdown_gets_an_ending(self):
        """A resumed turn cancelled mid-tool ends failed(shutdown), one notice."""
        tool_call = {"id": "c1", "name": "send_email", "input": {"to": "a@b.c", "body": "hi"}}
        tool_entered = asyncio.Event()

        async def blocking_tool(*args, **kwargs):
            tool_entered.set()
            await asyncio.Event().wait()

        self.execute_tool.side_effect = blocking_tool
        self.llm.queue(
            _response([_tool("c1", "send_email", tool_call["input"])], stop_reason="tool_use"),
            _response([_text("Sent.")]),
        )

        async def scenario():
            comm = await self._connect()
            await self._send(comm, "@kazi send it")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="paused").exists(),
            ))
            paused = await sync_to_async(lambda: Turn.objects.get(state="paused"))()
            await self._send(comm, "@kazi yes")
            await asyncio.wait_for(tool_entered.wait(), timeout=5)
            # The tool is dispatched and running; no receipt exists yet (E10).
            self.assertEqual(self.execute_tool.await_count, 1)

            at_complete = {}
            await self._lifespan_shutdown(paused.pk, at_complete=at_complete)

            state, reason, partial = at_complete["turns"][str(paused.pk)]
            self.assertEqual(state, "failed")
            self.assertEqual(reason, "shutdown")
            self.assertIs(partial, True)
            self.assertEqual(at_complete["notices"].count(REAP_NOTICE), 1)
            self.assertEqual(self.execute_tool.await_count, 1)

            await sync_to_async(paused.refresh_from_db)()
            self.assertEqual(paused.state, "failed")
            self.assertEqual(paused.end_reason, "shutdown")
            self.assertIs(paused.partial, True)
            self.assertEqual(
                [n for n in await sync_to_async(self._turn_notices)() if n == REAP_NOTICE],
                [REAP_NOTICE],
            )

        self._run(scenario())

    @override_settings(TURN_SHUTDOWN_GRACE_SECONDS=1)
    def test_a_fresh_turn_cancelled_at_shutdown_gets_an_ending(self):
        """A fresh turn cancelled mid-tool gets the same honest ending."""
        tool_entered = asyncio.Event()

        async def blocking_tool(*args, **kwargs):
            tool_entered.set()
            await asyncio.Event().wait()

        self.execute_tool.side_effect = blocking_tool
        self.llm.queue(_response(
            [_tool("c1", "get_weather", {"city": "Paris"})],
            stop_reason="tool_use",
        ))

        async def scenario():
            comm = await self._connect()
            await self._send(comm, "@kazi weather")
            await asyncio.wait_for(tool_entered.wait(), timeout=5)
            turn = await sync_to_async(
                lambda: Turn.objects.get(state="running")
            )()
            self.assertEqual(self.execute_tool.await_count, 1)

            at_complete = {}
            await self._lifespan_shutdown(turn.pk, at_complete=at_complete)

            state, reason, partial = at_complete["turns"][str(turn.pk)]
            self.assertEqual(state, "failed")
            self.assertEqual(reason, "shutdown")
            self.assertIs(partial, True)
            self.assertEqual(at_complete["notices"].count(REAP_NOTICE), 1)
            self.assertEqual(self.execute_tool.await_count, 1)

        self._run(scenario())


class StopLookupClosesItsConnectionTests(SimpleTestCase):
    """On Postgres the stop lookup runs on a loop executor thread; its connection must not outlive it."""

    def test_the_stop_lookup_closes_its_connection_after_a_result(self):
        result = object()
        with patch(
            "orchestration.turns.request_stop_for_key", return_value=result,
        ) as lookup, patch.object(connection, "close") as close:
            self.assertIs(_request_stop_in_thread(7, 9), result)

        lookup.assert_called_once_with(7, 9)
        close.assert_called_once_with()

    def test_the_stop_lookup_closes_its_connection_after_an_error(self):
        with patch(
            "orchestration.turns.request_stop_for_key",
            side_effect=RuntimeError("lookup failed"),
        ), patch.object(connection, "close") as close:
            with self.assertRaisesRegex(RuntimeError, "lookup failed"):
                _request_stop_in_thread(7, 9)

        close.assert_called_once_with()
