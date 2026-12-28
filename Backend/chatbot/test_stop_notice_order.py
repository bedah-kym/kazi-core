"""#468: a stop notice follows the cut reply it stopped, once.

Drives the real consumer, runner, coordinator, Turn rows and in-memory channel
layer through a ``WebsocketCommunicator``. Only the model is faked, at the LLM
client; a stop is held at the saved-reply frame seam so the wait for the cut
reply is real and the notice order is checked in both saved history and frames.
"""
from __future__ import annotations

import asyncio
import threading
import uuid
from types import SimpleNamespace
from unittest.mock import patch

from asgiref.sync import sync_to_async
from channels.layers import get_channel_layer
from django.core.cache import cache
from django.db import connection
from django.db.models import F
from django.db.models.query import QuerySet
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

import chatbot.turn_runner as runner_mod
from chatbot.history import decrypt_stored
from chatbot.kazi_messages import ORIGIN_TURN, persist_kazi_message
from chatbot.models import Message
from chatbot.stream_v2_testkit import (
    TERMINAL_TYPES,
    StreamV2TestCase,
    _response,
    _text,
    _tool,
)
from chatbot.turn_runner import (
    QUEUE_FULL_NOTICE,
    STOP_COMMITTING_NOTICE,
    STOP_ENDED_NOTICE,
    STOP_NOTICE,
    TurnRunner,
)
from orchestration import token_stream, turn_leases
from orchestration import turns as turns_mod
from orchestration.coordinator import (
    STOP_CUT_REPLY_LINE,
    OrchestrationCoordinator,
)
from orchestration.models import Turn
from orchestration.turns import USER_CANCEL, create_turn


def _notice_texts_in_order(test):
    from chatbot.history import decrypt_stored

    rows = []
    for message in test.room.chats.order_by("timestamp", "id"):
        content, payload = decrypt_stored(test.room, message)
        if (payload or {}).get("origin") == "turn_notice":
            rows.append((message, content))
    return rows


def _reply_message(test, turn_id):
    from chatbot.history import decrypt_stored

    for message in test.room.chats.order_by("timestamp", "id"):
        if str(message.turn_id or "") != str(turn_id):
            continue
        content, payload = decrypt_stored(test.room, message)
        if (payload or {}).get("origin") == "turn":
            return message, content
    return None, ""


def _gated_layer(gate, *, reply_text="you stopped this turn"):
    """Patch the in-memory layer so the reply's saved frame waits on ``gate``."""
    layer_type = type(get_channel_layer())
    real_group_send = layer_type.group_send

    async def wrapped(layer, group, message):
        if message.get("type") == "ai_message_saved":
            content = (message.get("message") or {}).get("content") or ""
            if reply_text in content and STOP_NOTICE not in content:
                gate.entered.set()
                await gate.release.wait()
        return await real_group_send(layer, group, message)

    return patch.object(layer_type, "group_send", new=wrapped)


def _provider_gate(test, *, word="capital"):
    gate = SimpleNamespace(reached=asyncio.Event(), go=asyncio.Event())
    written = []

    async def between(_index, event):
        if word in "".join(written):
            gate.reached.set()
            await gate.go.wait()
        written.append(event.get("text") or "")

    test.llm.between = between
    return gate


def _save_gate():
    return SimpleNamespace(entered=asyncio.Event(), release=asyncio.Event())


@override_settings(KAZI_TOKEN_STREAMING=True)
class StopNoticeOrderTests(StreamV2TestCase):
    """#468: both stop paths save the notice after the cut reply."""

    def _queue_long_reply(self):
        self.llm.queue(_response([
            _text("The capital of France is Paris, and more words here."),
        ]))

    async def _running_turn(self, timeout=8.0):
        self.assertTrue(await self._wait_for(
            lambda: Turn.objects.filter(state="running").exists(),
            timeout=timeout,
        ))
        return await sync_to_async(
            lambda: Turn.objects.get(state="running")
        )()

    async def _send_stop(self, comm, path, turn):
        if path == "typed":
            await self._send(comm, "@kazi stop")
        else:
            await comm.send_json_to({
                "type": "turn.cancel", "turn_id": str(turn.pk),
            })

    def _notice_texts(self):
        return [content for _message, content in _notice_texts_in_order(self)]

    def _reset_between_cases(self):
        from orchestration.stream_seq import reset_run_seqs

        Message.objects.all().delete()
        self.room.chats.clear()
        Turn.objects.all().delete()
        cache.clear()
        turn_leases._LIVE_TURNS.clear()
        turn_leases._FENCED_TURNS.clear()
        turn_leases._LAST_RENEWAL.clear()
        turn_leases._CANCELLED_TURNS.clear()
        reset_run_seqs()
        self.llm.calls.clear()
        self.llm.between = None
        self.llm._responses.clear()
        self.runner = TurnRunner()
        runner_mod._DEFAULT_RUNNER = self.runner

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

    def _paused_turn(self):
        return Turn.objects.create(
            room=self.room, user=self.user, state="paused",
            pause_kind="approval", started_at=timezone.now(),
            paused_at=timezone.now(),
        )

    def _queued_turn(self):
        return create_turn(
            room_id=self.room.id, user_id=self.user.id,
            request_message_id=None,
        )

    def _arm_autopilot(self):
        from orchestration.shell import autopilot
        from users.models import UserProfile

        UserProfile.objects.get_or_create(user=self.user)
        with patch("orchestration.shell.autopilot.can_arm", return_value=True):
            self.assertTrue(
                autopilot.arm(
                    self.user.id, self.room.id, armed_by=self.user.id,
                ),
            )

    def _is_autopilot_armed(self):
        from orchestration.shell import autopilot

        return autopilot.is_armed(self.user.id, self.room.id)

    async def _stop_mid_reply_order(self, path, *, reply_gate=None):
        self._queue_long_reply()
        provider = _provider_gate(self)
        gate = reply_gate or _save_gate()
        with _gated_layer(gate):
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi tell me")
            await asyncio.wait_for(provider.reached.wait(), timeout=5)
            self.assertTrue(await self._wait_for_socket(
                comm,
                lambda f: f.get("type") == "text.delta"
                and "The" in (f.get("text") or ""),
            ))
            turn = await self._running_turn()
            await self._send_stop(comm, path, turn)
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    pk=turn.pk, cancel_requested_at__isnull=False,
                ).exists(),
            ))
            try:
                await asyncio.wait_for(gate.entered.wait(), timeout=6)
                self.assertEqual(
                    await sync_to_async(self._notice_texts)(), [],
                    "the notice was saved before the cut reply",
                )
            finally:
                gate.release.set()
                provider.go.set()
            self.assertTrue(await self._wait_for(
                lambda: len(self._notice_texts()) == 1,
                timeout=6,
            ))
            await self.runner.drain(timeout=15)
            frames = await self._drain(
                comm,
                done=lambda seen: any(
                    f.get("type") == "message.created"
                    and STOP_NOTICE in (
                        ((f.get("message") or {}).get("content")) or ""
                    )
                    for f in seen
                ) and any(
                    f.get("type") == "ai_message_saved"
                    and "you stopped this turn" in (
                        ((f.get("message") or {}).get("content")) or ""
                    )
                    for f in seen
                ),
                timeout=6,
            )
        return turn, frames

    def _assert_order(self, turn, frames):
        reply_msg, reply_text = _reply_message(self, turn.pk)
        self.assertIsNotNone(reply_msg, "no saved cut reply")
        self.assertIn(STOP_CUT_REPLY_LINE.strip(), reply_text)
        notices = _notice_texts_in_order(self)
        self.assertEqual(len(notices), 1, notices)
        notice_msg, notice_text = notices[0]
        self.assertEqual(notice_text, STOP_NOTICE)
        ordered = [
            message.pk for message in self.room.chats.order_by("timestamp", "id")
        ]
        self.assertLess(
            ordered.index(reply_msg.pk), ordered.index(notice_msg.pk),
            "saved history has the notice before the cut reply",
        )
        reply_at = next(
            index for index, frame in enumerate(frames)
            if frame.get("type") == "ai_message_saved"
            and "you stopped this turn" in (
                ((frame.get("message") or {}).get("content")) or ""
            )
        )
        notice_at = next(
            index for index, frame in enumerate(frames)
            if (
                frame.get("type") == "message.created"
                and STOP_NOTICE in (
                    ((frame.get("message") or {}).get("content")) or ""
                )
            ) or (
                frame.get("type") == "ai_message_saved"
                and STOP_NOTICE in (
                    ((frame.get("message") or {}).get("content")) or ""
                )
            )
        )
        self.assertLess(
            reply_at, notice_at,
            "the notice frame arrived before the cut reply frame",
        )
        terminals = self._turn_frames(
            frames, turn_id=turn.pk, types=TERMINAL_TYPES,
        )
        self.assertEqual(
            [frame["type"] for frame in terminals], ["turn.cancelled"],
        )

    def test_the_cut_reply_comes_before_the_notice_for_both_paths(self):
        for path in ("typed", "cancel"):
            with self.subTest(path=path):
                self._reset_between_cases()
                turn, frames = self._run(self._stop_mid_reply_order(path))
                self._assert_order(turn, frames)

    def test_the_same_worker_releases_the_notice_without_the_shared_cache(self):
        for path in ("typed", "cancel"):
            with self.subTest(path=path), patch.object(
                runner_mod, "STOP_NOTICE_WAIT_SECONDS", 30,
            ), patch.object(
                runner_mod, "_stop_turn_done", return_value=False,
            ):
                self._reset_between_cases()
                turn, frames = self._run(self._stop_mid_reply_order(path))
                self._assert_order(turn, frames)

    def _bound_case(self, path):
        self._reset_between_cases()
        self._queue_long_reply()
        provider = _provider_gate(self)
        reply_gate = _save_gate()
        release_dependency = threading.Event()
        with patch.object(
            runner_mod, "STOP_NOTICE_WAIT_SECONDS", 0.2,
        ), _gated_layer(reply_gate):
            self._run(self._bound_scenario(
                path, provider, reply_gate, release_dependency,
            ))

    async def _bound_scenario(
        self, path, provider, reply_gate, release_dependency,
    ):
        def never_returns(_turn_id):
            release_dependency.wait(10)
            return False

        with patch.object(runner_mod, "_stop_turn_done", new=never_returns):
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi tell me")
            await asyncio.wait_for(provider.reached.wait(), timeout=5)
            turn = await self._running_turn()
            await self._send_stop(comm, path, turn)
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    pk=turn.pk, cancel_requested_at__isnull=False,
                ).exists(),
            ))
            try:
                await asyncio.wait_for(reply_gate.entered.wait(), timeout=6)
                self.assertTrue(await self._wait_for(
                    lambda: len(self._notice_texts()) == 1,
                    timeout=2,
                ), "the bound did not save the notice while the reply was held")
                self.assertEqual(
                    await sync_to_async(self._notice_texts)(), [STOP_NOTICE],
                )
            finally:
                release_dependency.set()
                reply_gate.release.set()
                provider.go.set()
                # Also after a failure (#591): a turn left running is cancelled with the loop, and its last
                # database call then waits for a thread that takes no more work.
                await self.runner.drain(timeout=15)
            self.assertEqual(
                await sync_to_async(self._notice_texts)(), [STOP_NOTICE],
            )

    def test_the_notice_wait_is_bounded_when_the_reply_never_lands(self):
        for path in ("typed", "cancel"):
            with self.subTest(path=path):
                self._bound_case(path)

    # --- promise 3: once in every case -----------------------------------

    async def _case_committing(self, path):
        turn = await sync_to_async(self._committing_turn)()
        comm, _ = await self._connect(hello=True)
        await self._send_stop(comm, path, turn)
        self.assertTrue(await self._wait_for(
            lambda: len(self._notice_texts()) == 1, timeout=4,
        ))
        await self.runner.drain(timeout=10)
        frames = await self._drain(comm, timeout=3)
        return turn, frames

    async def _case_paused_and_running(self, path):
        self._queue_long_reply()
        provider = _provider_gate(self)
        reply_gate = _save_gate()
        with _gated_layer(reply_gate):
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi tell me")
            await asyncio.wait_for(provider.reached.wait(), timeout=5)
            turn = await self._running_turn()
            paused = await sync_to_async(self._paused_turn)()
            await self._send_stop(comm, path, turn)
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    pk=paused.pk, state="cancelled",
                ).exists(),
                timeout=6,
            ))
            try:
                await asyncio.wait_for(reply_gate.entered.wait(), timeout=6)
            finally:
                reply_gate.release.set()
                provider.go.set()
            self.assertTrue(await self._wait_for(
                lambda: len(self._notice_texts()) == 1, timeout=6,
            ))
            await self.runner.drain(timeout=15)
            frames = await self._drain(comm, timeout=3)
        return turn, paused, frames

    async def _case_only_queued(self):
        for _ in range(3):
            await sync_to_async(self._queued_turn)()
        comm, _ = await self._connect(hello=True)
        await self._send(comm, "@kazi stop")
        self.assertTrue(await self._wait_for(
            lambda: len(self._notice_texts()) == 1, timeout=4,
        ))
        await self.runner.drain(timeout=10)
        frames = await self._drain(comm, timeout=3)
        return frames

    async def _case_finds_nothing(self, path):
        if path == "typed":
            self.llm.queue(_response([_text("nothing to stop")]))
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi stop")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="completed").exists(),
                timeout=8,
            ))
            await self.runner.drain(timeout=15)
            frames = await self._drain(comm, timeout=3)
            return frames
        ended = await sync_to_async(lambda: Turn.objects.create(
            room=self.room, user=self.user, state="completed",
            started_at=timezone.now(), ended_at=timezone.now(),
        ))()
        comm, _ = await self._connect(hello=True)
        await comm.send_json_to({
            "type": "turn.cancel", "turn_id": str(ended.pk),
        })
        frames = await self._drain(
            comm,
            done=lambda seen: any(
                f.get("type") == "error" and f.get("code") == "turn_ended"
                for f in seen
            ),
            timeout=4,
        )
        return frames

    async def _case_two_stops(self, path):
        self._queue_long_reply()
        provider = _provider_gate(self)
        reply_gate = _save_gate()
        # The reply looks for a stop at every new word, when held text is due and
        # every LIVE_CHECK_SECONDS. With these values only a new word is left, so
        # the turn cannot end before both stops are registered (#518).
        with patch.object(token_stream, "LIVE_CHECK_SECONDS", 30), \
                patch.object(token_stream, "STREAM_WINDOW_SECONDS", 0), \
                _gated_layer(reply_gate):
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi tell me")
            await asyncio.wait_for(provider.reached.wait(), timeout=5)
            self.assertTrue(await self._wait_for_socket(
                comm,
                lambda f: f.get("type") == "text.delta"
                and "The" in (f.get("text") or ""),
            ))
            turn = await self._running_turn()
            await self._send_stop(comm, path, turn)
            await self._send_stop(comm, path, turn)
            self.assertTrue(await self._wait_for(
                lambda: len(self.runner._notice_tasks) == 2,
                timeout=8,
            ), "the second stop did not register its notice")
            provider.go.set()
            try:
                await asyncio.wait_for(reply_gate.entered.wait(), timeout=6)
                self.assertEqual(
                    await sync_to_async(self._notice_texts)(), [],
                )
            finally:
                reply_gate.release.set()
            self.assertTrue(await self._wait_for(
                lambda: len(self._notice_texts()) == 2, timeout=6,
            ))
            await self.runner.drain(timeout=15)
            frames = await self._drain(comm, timeout=3)
        return turn, frames

    async def _case_error_ending(self, path):
        self._queue_long_reply()
        provider = _provider_gate(self)
        with patch.object(
            runner_mod, "save_turn_reply",
            side_effect=RuntimeError("reply save failed"),
        ), patch.object(runner_mod, "STOP_NOTICE_WAIT_SECONDS", 30):
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi tell me")
            await asyncio.wait_for(provider.reached.wait(), timeout=5)
            turn = await self._running_turn()
            await self._send_stop(comm, path, turn)
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    pk=turn.pk, cancel_requested_at__isnull=False,
                ).exists(),
            ))
            provider.go.set()
            self.assertTrue(await self._wait_for(
                lambda: len(self._notice_texts()) == 1, timeout=6,
            ))
            await self.runner.drain(timeout=15)
            frames = await self._drain(comm, timeout=3)
        return turn, frames

    async def _case_owner_elsewhere(self, path):
        self._queue_long_reply()
        provider = _provider_gate(self)
        reply_gate = _save_gate()
        with _gated_layer(reply_gate):
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi tell me")
            await asyncio.wait_for(provider.reached.wait(), timeout=5)
            turn = await self._running_turn()
            with patch.object(
                TurnRunner, "_wake_stop_notices",
                lambda self, turn_ids=None: None,
            ), patch.object(runner_mod, "STOP_NOTICE_WAIT_SECONDS", 30):
                await self._send_stop(comm, path, turn)
                self.assertTrue(await self._wait_for(
                    lambda: Turn.objects.filter(
                        pk=turn.pk, cancel_requested_at__isnull=False,
                    ).exists(),
                ))
                try:
                    await asyncio.wait_for(
                        reply_gate.entered.wait(), timeout=6,
                    )
                    self.assertEqual(
                        await sync_to_async(self._notice_texts)(), [],
                    )
                finally:
                    reply_gate.release.set()
                    provider.go.set()
                self.assertTrue(await self._wait_for(
                    lambda: len(self._notice_texts()) == 1, timeout=6,
                ))
            await self.runner.drain(timeout=15)
            frames = await self._drain(comm, timeout=3)
        return turn, frames

    async def _case_shutdown_during_wait(self, path):
        self._queue_long_reply()
        provider = _provider_gate(self)
        reply_gate = _save_gate()
        with _gated_layer(reply_gate):
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi tell me")
            await asyncio.wait_for(provider.reached.wait(), timeout=5)
            turn = await self._running_turn()
            await self._send_stop(comm, path, turn)
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    pk=turn.pk, cancel_requested_at__isnull=False,
                ).exists(),
            ))
            try:
                await asyncio.wait_for(reply_gate.entered.wait(), timeout=6)
                self.assertEqual(
                    await sync_to_async(self._notice_texts)(), [],
                )
                await self.runner.shutdown(grace_seconds=0)
                self.assertEqual(
                    await sync_to_async(self._notice_texts)(), [STOP_NOTICE],
                    "shutdown returned before the waiting notice was saved",
                )
            finally:
                reply_gate.release.set()
                provider.go.set()
        return turn

    def _check_once(self, case, expected, *, terminals=None):
        """Run ``case`` on both stop paths; the saved notices are ``expected``."""
        for path in ("typed", "cancel"):
            with self.subTest(path=path):
                self._reset_between_cases()
                turn, *_rest, frames = self._run(case(path))
                self.assertEqual(self._notice_texts(), expected)
                if terminals is not None:
                    self.assertEqual([
                        frame["type"] for frame in self._turn_frames(
                            frames, turn_id=turn.pk, types=TERMINAL_TYPES,
                        )
                    ], terminals)

    def test_a_committing_turn_gets_one_notice(self):
        self._check_once(self._case_committing, [STOP_COMMITTING_NOTICE])

    def test_a_running_turn_with_a_waiting_pause_gets_one_notice(self):
        for path in ("typed", "cancel"):
            with self.subTest(path=path):
                self._reset_between_cases()
                turn, paused, frames = self._run(
                    self._case_paused_and_running(path),
                )
                self.assertEqual(self._notice_texts(), [STOP_NOTICE])
                for ended in (turn, paused):
                    self.assertEqual([
                        frame["type"] for frame in self._turn_frames(
                            frames, turn_id=ended.pk, types=TERMINAL_TYPES,
                        )
                    ], ["turn.cancelled"])

    def test_two_stops_get_one_notice_each_and_one_terminal(self):
        self._check_once(
            self._case_two_stops, [STOP_NOTICE, STOP_NOTICE],
            terminals=["turn.cancelled"],
        )

    def test_a_stopped_turn_that_errors_while_ending_gets_one_notice(self):
        self._check_once(
            self._case_error_ending, [STOP_NOTICE],
            terminals=["turn.cancelled"],
        )

    def test_a_turn_owned_by_another_worker_keeps_the_order(self):
        self._check_once(
            self._case_owner_elsewhere, [STOP_NOTICE],
            terminals=["turn.cancelled"],
        )

    def test_a_reply_that_finishes_as_the_stop_lands_releases_the_notice(self):
        """#483: the turn ends ``completed`` on another worker, so there is no mark and no wake."""
        turn = self._create_turn("running")
        ref = turns_mod._ref(turn)
        before = self.room.chats.count()
        polls = []
        real_check = runner_mod._stop_turn_done

        def counted(turn_id):
            polls.append(turn_id)
            return real_check(turn_id)

        async def scenario():
            self.runner.defer_stop_notice(self.room.pk, STOP_NOTICE, str(turn.pk))
            self.assertTrue(await self._wait_for(lambda: len(polls) > 1))
            committing = await sync_to_async(turns_mod.advance)(ref, "committing")
            seen = len(polls)
            self.assertTrue(await self._wait_for(lambda: len(polls) > seen + 1))
            self.assertEqual(await sync_to_async(self._notice_texts)(), [], "the notice came before the reply was saved")
            await sync_to_async(finish)(committing)
            self.assertTrue(await self._wait_for(self._notice_texts, timeout=3), "the notice still waits after the reply")
            await self.runner.drain(timeout=15)

        def finish(committing):
            persist_kazi_message(
                self.room, content="the whole reply", origin=ORIGIN_TURN, turn=turn.pk, by=self.user.id, broadcast=False,
            )
            self.assertTrue(turns_mod.finalize_turn(committing.id, committing.version, reply_saved=True))

        with patch.object(runner_mod, "_stop_turn_done", new=counted), patch.object(
            runner_mod, "STOP_NOTICE_WAIT_SECONDS", 30,
        ):
            self._run(scenario())
        saved = [decrypt_stored(self.room, message)[0] for message in self.room.chats.order_by("timestamp", "id")]
        self.assertEqual(saved[before:], ["the whole reply", STOP_NOTICE])

    def test_a_cancelled_row_alone_does_not_release_the_notice(self):
        """The row says ``cancelled`` before the cut reply is saved; the mark comes after it."""
        turn = self._create_turn("running")
        checks = []
        real_check = runner_mod._turn_completed

        def counted(turn_id):
            checks.append(turn_id)
            return real_check(turn_id)

        async def scenario():
            self.runner.defer_stop_notice(self.room.pk, STOP_NOTICE, str(turn.pk))
            self.assertTrue(await sync_to_async(turns_mod.advance)(
                turns_mod._ref(turn), "cancelled", end_reason=USER_CANCEL,
            ))
            seen = len(checks)
            self.assertTrue(await self._wait_for(
                lambda: len(checks) > seen + 1 or self._notice_texts(), timeout=5,
            ))
            self.assertEqual(await sync_to_async(self._notice_texts)(), [])
            await sync_to_async(runner_mod._mark_stop_turns_done)({str(turn.pk)})
            await self.runner.drain(timeout=15)

        with patch.object(runner_mod, "_turn_completed", new=counted), patch.object(
            runner_mod, "STOP_NOTICE_WAIT_SECONDS", 30,
        ):
            self._run(scenario())
        self.assertEqual(self._notice_texts(), [STOP_NOTICE])

    def test_a_shutdown_during_the_wait_still_saves_the_notice_once(self):
        for path in ("typed", "cancel"):
            with self.subTest(path=path):
                self._reset_between_cases()
                self._run(self._case_shutdown_during_wait(path))
                self.assertEqual(self._notice_texts(), [STOP_NOTICE])

    async def _shutdown_with_the_turn_elsewhere(self, path):
        # No task here runs this row, so nothing but shutdown can release it.
        turn = await sync_to_async(self._create_turn)(
            "running", started_at=timezone.now(), attempt=1,
        )
        comm, _ = await self._connect(hello=True)
        await self._send_stop(comm, path, turn)
        self.assertTrue(await self._wait_for(
            lambda: len(self.runner._notice_tasks) == 1, timeout=3,
        ))
        self.assertEqual(await sync_to_async(self._notice_texts)(), [])
        await self.runner.shutdown(grace_seconds=0)
        self.assertEqual(
            await sync_to_async(self._notice_texts)(), [STOP_NOTICE],
            "shutdown returned before the waiting notice was saved",
        )

    def test_a_shutdown_saves_the_notice_for_another_workers_turn(self):
        for path in ("typed", "cancel"):
            with self.subTest(path=path):
                self._reset_between_cases()
                self._run(self._shutdown_with_the_turn_elsewhere(path))
                self.assertEqual(self._notice_texts(), [STOP_NOTICE])

    def test_a_stop_that_finds_nothing_saves_no_notice(self):
        for path in ("typed", "cancel"):
            with self.subTest(path=path):
                self._reset_between_cases()
                frames = self._run(self._case_finds_nothing(path))
                self.assertEqual(self._notice_texts(), [])
                if path == "cancel":
                    self.assertEqual([
                        f["code"] for f in frames if f.get("type") == "error"
                    ], ["turn_ended"])

    def test_a_stop_behind_a_full_queue_keeps_its_one_notice(self):
        self._run(self._case_only_queued())
        self.assertEqual(
            self._notice_texts(), [QUEUE_FULL_NOTICE.format(cap=3)],
        )

    # --- a turn that paused and runs again under the same id --------------

    async def _stop_after_resume(self, path, *, run_dies=False):
        self.llm.queue(_response([_tool("c1", "send_email", {
            "to": "example@example.com", "subject": "Hi", "body": "Hello",
        })], stop_reason="tool_use"))
        real_handle = OrchestrationCoordinator.handle_message

        async def dies_after_pausing(coordinator, **kwargs):
            await real_handle(coordinator, **kwargs)
            raise RuntimeError("died after the pause committed")

        comm, _ = await self._connect(hello=True)
        with patch.object(
            OrchestrationCoordinator, "handle_message",
            new=dies_after_pausing if run_dies else real_handle,
        ):
            await self._send(comm, "@kazi send it")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="paused").exists(),
            ))
            await self.runner.drain(timeout=15)
        self.assertTrue(await sync_to_async(
            Turn.objects.filter(state="paused").exists,
        )())
        self._queue_long_reply()
        provider = _provider_gate(self)
        reply_gate = _save_gate()
        checks = []
        real_check = runner_mod._stop_turn_done

        def counted(turn_id):
            checks.append(turn_id)
            return real_check(turn_id)

        with _gated_layer(reply_gate), patch.object(
            runner_mod, "_stop_turn_done", new=counted,
        ):
            await self._send(comm, "@kazi yes")
            await asyncio.wait_for(provider.reached.wait(), timeout=5)
            turn = await self._running_turn()
            await self._send_stop(comm, path, turn)
            try:
                await asyncio.wait_for(reply_gate.entered.wait(), timeout=6)
                self.assertTrue(await self._wait_for(
                    lambda: self._notice_texts() or len(checks) > 1,
                    timeout=2,
                ))
                self.assertEqual(
                    await sync_to_async(self._notice_texts)(), [],
                    "the earlier pause released the notice before the reply",
                )
            finally:
                reply_gate.release.set()
                provider.go.set()
            await self.runner.drain(timeout=15)
        return turn, await self._drain(comm, timeout=3)

    def test_a_resumed_turn_still_gets_its_notice_after_the_cut_reply(self):
        self._check_once(
            self._stop_after_resume, [STOP_NOTICE],
            terminals=["turn.cancelled"],
        )

    def test_a_run_that_died_after_pausing_leaves_no_mark_either(self):
        self._check_once(
            lambda path: self._stop_after_resume(path, run_dies=True),
            [STOP_NOTICE], terminals=["turn.cancelled"],
        )

    # --- promise 4: the stop is not delayed ------------------------------

    async def _case_stop_not_delayed(self, path):
        self._queue_long_reply()
        provider = _provider_gate(self)
        reply_gate = _save_gate()
        with _gated_layer(reply_gate):
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi tell me")
            await asyncio.wait_for(provider.reached.wait(), timeout=5)
            turn = await self._running_turn()
            await sync_to_async(lambda: [self._queued_turn() for _ in range(2)])()
            await self._send_stop(comm, path, turn)
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    pk=turn.pk, cancel_requested_at__isnull=False,
                ).exists(),
            ))
            self.assertTrue(await self._wait_for(
                # Not the stopped turn: it ends the same way a moment later.
                lambda: Turn.objects.filter(
                    state="cancelled", end_reason=USER_CANCEL,
                ).exclude(pk=turn.pk).count() == 2,
                timeout=5,
            ))
            if path == "typed":
                self.assertTrue(await sync_to_async(
                    lambda: not self._is_autopilot_armed()
                )())
            try:
                await asyncio.wait_for(reply_gate.entered.wait(), timeout=6)
                self.assertEqual(
                    await sync_to_async(self._notice_texts)(), [],
                )
                await comm.send_json_to({
                    "command": "fetch_messages", "chatid": str(self.room.id),
                })
                self.assertTrue(await self._wait_for_socket(
                    comm, lambda f: f.get("type") == "messages", timeout=2,
                ), "the socket stopped handling messages while a notice waited")
                self.assertEqual(
                    await sync_to_async(self._notice_texts)(), [],
                )
            finally:
                reply_gate.release.set()
                provider.go.set()
            self.assertTrue(await self._wait_for(
                lambda: len(self._notice_texts()) == 1, timeout=6,
            ))
            await self.runner.drain(timeout=15)
            frames = await self._drain(comm, timeout=3)
        return turn, frames

    def test_the_stop_is_not_delayed_and_the_socket_keeps_working(self):
        for path in ("typed", "cancel"):
            with self.subTest(path=path):
                self._reset_between_cases()
                if path == "typed":
                    self._arm_autopilot()
                turn, frames = self._run(self._case_stop_not_delayed(path))
                self.assertEqual(
                    len(self._turn_frames(
                        frames, turn_id=turn.pk, types=TERMINAL_TYPES,
                    )), 1,
                )

    # --- promise 5: text unchanged and one terminal ----------------------

    async def _case_already_ended(self, path):
        real_update = QuerySet.update

        def racing_update(queryset, **kwargs):
            if queryset.model is Turn and "cancel_requested_at" in kwargs:
                Turn.objects.filter(state="running").update(
                    state="completed", ended_at=timezone.now(),
                    version=F("version") + 1,
                )
            return real_update(queryset, **kwargs)

        turn = await sync_to_async(lambda: Turn.objects.create(
            room=self.room, user=self.user, state="running",
            started_at=timezone.now(), attempt=1,
        ))()
        comm, _ = await self._connect(hello=True)
        with patch.object(QuerySet, "update", new=racing_update):
            await self._send_stop(comm, path, turn)
            self.assertTrue(await self._wait_for(
                lambda: len(self._notice_texts()) == 1, timeout=4,
            ))
        await self.runner.drain(timeout=10)
        frames = await self._drain(comm, timeout=3)
        return turn, frames

    async def _case_waiting_messages(self, path):
        self._queue_long_reply()
        provider = _provider_gate(self)
        reply_gate = _save_gate()
        with _gated_layer(reply_gate):
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi tell me")
            await asyncio.wait_for(provider.reached.wait(), timeout=5)
            turn = await self._running_turn()
            await sync_to_async(lambda: [self._queued_turn() for _ in range(2)])()
            await self._send_stop(comm, path, turn)
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    pk=turn.pk, cancel_requested_at__isnull=False,
                ).exists(),
            ))
            try:
                await asyncio.wait_for(reply_gate.entered.wait(), timeout=6)
            finally:
                reply_gate.release.set()
                provider.go.set()
            self.assertTrue(await self._wait_for(
                lambda: len(self._notice_texts()) == 1, timeout=6,
            ))
            await self.runner.drain(timeout=15)
            frames = await self._drain(comm, timeout=3)
        return turn, frames

    async def _case_autopilot_off(self):
        self._queue_long_reply()
        provider = _provider_gate(self)
        reply_gate = _save_gate()
        with _gated_layer(reply_gate):
            comm, _ = await self._connect(hello=True)
            await self._send(comm, "@kazi tell me")
            await asyncio.wait_for(provider.reached.wait(), timeout=5)
            turn = await self._running_turn()
            await self._send(comm, "@kazi stop")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(
                    pk=turn.pk, cancel_requested_at__isnull=False,
                ).exists(),
            ))
            try:
                await asyncio.wait_for(reply_gate.entered.wait(), timeout=6)
            finally:
                reply_gate.release.set()
                provider.go.set()
            self.assertTrue(await self._wait_for(
                lambda: len(self._notice_texts()) == 1, timeout=6,
            ))
            await self.runner.drain(timeout=15)
            frames = await self._drain(comm, timeout=3)
        return turn, frames

    def test_the_notice_text_is_unchanged_and_one_terminal_per_turn(self):
        waiting_suffix = (
            " 2 waiting message(s) weren't answered; please send them again."
        )
        autopilot_suffix = " Autopilot is now off for this room."
        for path in ("typed", "cancel"):
            with self.subTest(text="stopped", path=path):
                self._reset_between_cases()
                turn, frames = self._run(self._stop_mid_reply_order(path))
                self.assertEqual(self._notice_texts(), [STOP_NOTICE])
                self.assertEqual(
                    len(self._turn_frames(
                        frames, turn_id=turn.pk, types=TERMINAL_TYPES,
                    )), 1,
                )
            with self.subTest(text="committing", path=path):
                self._reset_between_cases()
                _turn, frames = self._run(self._case_committing(path))
                self.assertEqual(
                    self._notice_texts(), [STOP_COMMITTING_NOTICE],
                )
            with self.subTest(text="already-ended", path=path):
                self._reset_between_cases()
                _turn, frames = self._run(self._case_already_ended(path))
                self.assertEqual(self._notice_texts(), [STOP_ENDED_NOTICE])
            with self.subTest(text="waiting-messages", path=path):
                self._reset_between_cases()
                turn, frames = self._run(self._case_waiting_messages(path))
                self.assertEqual(
                    self._notice_texts(), [STOP_NOTICE + waiting_suffix],
                )
                self.assertEqual(
                    len(self._turn_frames(
                        frames, turn_id=turn.pk, types=TERMINAL_TYPES,
                    )), 1,
                )
        with self.subTest(text="autopilot-off", path="typed"):
            self._reset_between_cases()
            self._arm_autopilot()
            turn, frames = self._run(self._case_autopilot_off())
            self.assertEqual(
                self._notice_texts(), [STOP_NOTICE + autopilot_suffix],
            )
            self.assertEqual(
                len(self._turn_frames(
                    frames, turn_id=turn.pk, types=TERMINAL_TYPES,
                )), 1,
            )


class CompletedReadClosesItsConnectionTests(SimpleTestCase):
    """On Postgres the poll reads the row on a loop executor thread; its connection must not outlive the read."""

    def _read(self, *, sqlite, **exists):
        with patch.object(runner_mod, "_writes_are_thread_sensitive", return_value=sqlite), patch.object(
            QuerySet, "exists", **exists,
        ), patch.object(connection, "close") as close:
            try:
                return runner_mod._turn_completed(str(uuid.uuid4())), close.call_count
            except RuntimeError:
                return "error", close.call_count

    def test_the_connection_is_closed_after_a_result_and_after_an_error(self):
        self.assertEqual(self._read(sqlite=False, return_value=True), (True, 1))
        self.assertEqual(self._read(sqlite=False, side_effect=RuntimeError("down")), ("error", 1))

    def test_the_shared_sqlite_connection_stays_open(self):
        self.assertEqual(self._read(sqlite=True, return_value=False), (False, 0))
