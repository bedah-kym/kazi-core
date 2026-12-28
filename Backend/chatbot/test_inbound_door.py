"""TB-1 (#368): one inbound door, ``chatbot.inbound.submit_user_message``."""
from __future__ import annotations

import base64
import json
import threading
from contextlib import nullcontext
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync, sync_to_async
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import DatabaseError, transaction
from django.test import override_settings
from django.utils import timezone

import chatbot.routing
from chatbot.history import decrypt_stored, get_history_rows, message_to_dict
from chatbot.kazi_messages import encrypt_for_room
from chatbot.models import Chatroom, Member, Message
from chatbot.stream_v2_testkit import StreamV2TestCase, _ForceUser
from chatbot.test_turn_runner import _FakeLLM, _response, _text, _tool
from chatbot.turn_runner import TurnRunner
from orchestration import agent_loop, turn_leases
from orchestration.models import ActionReceipt, Turn
from orchestration.test_durable_pauses import _PauseHarness


def _door():
    from chatbot import inbound

    return inbound


@override_settings(
    CONSENT_SKEW_SECONDS=0,
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
)
class InboundDoorTests(_PauseHarness):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        turn_leases._LIVE_TURNS.clear()
        turn_leases._FENCED_TURNS.clear()
        turn_leases._LAST_RENEWAL.clear()
        self.addCleanup(turn_leases._LIVE_TURNS.clear)
        self.addCleanup(turn_leases._FENCED_TURNS.clear)
        self.addCleanup(turn_leases._LAST_RENEWAL.clear)
        agent_loop._circuit_state.clear()
        self.addCleanup(agent_loop._circuit_state.clear)

        import chatbot.turn_runner as runner_mod

        self.addCleanup(
            setattr, runner_mod, "_DEFAULT_RUNNER", runner_mod._DEFAULT_RUNNER,
        )
        runner_mod._DEFAULT_RUNNER = TurnRunner()
        self.runner = runner_mod._DEFAULT_RUNNER
        self.member = Member.objects.select_related("User").filter(
            User=self.user,
        ).order_by("id").first()
        Member.objects.filter(User=self.user).exclude(pk=self.member.pk).delete()
        self.room.participants.add(self.member)

        self.llm = _FakeLLM()
        self.llm_client.return_value = self.llm
        extra = [
            patch(
                "orchestration.agent_loop._search_backend_available",
                return_value=False,
            ),
            patch(
                "orchestration.shell.environment.get_shell_environment",
                new=AsyncMock(return_value={}),
            ),
        ]
        for patcher in extra:
            patcher.start()
        self.addCleanup(lambda: [p.stop() for p in extra])

    def tearDown(self):
        async def _cleanup():
            try:
                await self.runner.drain(timeout=2)
            except Exception:
                pass
            await turn_leases.stop_heartbeat()

        try:
            async_to_sync(_cleanup)()
        finally:
            super().tearDown()

    def test_socket_free_submit_runs_a_turn_and_saves_the_reply(self):
        inbound = _door()
        self.llm.queue(_response([_text("hello back")]))

        async def scenario():
            result = await inbound.submit_user_message(
                self.room, self.user, "@kazi hello", via="telegram",
            )
            await self.runner.drain(timeout=15)
            return result

        result = async_to_sync(scenario)()

        self.assertEqual(result.code, "success")
        self.assertTrue(result.turn_queued)
        self.assertIsNotNone(result.message)
        self.assertEqual(result.position, 1)
        self.assertIs(result.active, False)
        turn = Turn.objects.get()
        self.assertEqual(turn.state, "completed")
        replies = list(
            self.room.chats.filter(member__User__username="kazi")
            .order_by("timestamp", "id")
        )
        self.assertTrue(replies)
        self.assertIn(
            "hello back",
            [decrypt_stored(self.room, message)[0] for message in replies],
        )

    def test_yes_through_the_door_resumes_a_paused_turn_with_a_human_receipt(self):
        inbound = _door()
        self.llm.queue(
            _response(
                [_tool("c1", "send_email", {"to": "a@b.c"})],
                stop_reason="tool_use",
            ),
            _response([_text("Sent.")]),
        )

        async def scenario():
            first = await inbound.submit_user_message(
                self.room, self.user, "@kazi send it", via="telegram",
            )
            await self.runner.drain(timeout=15)
            paused_state = await sync_to_async(
                lambda: Turn.objects.get().state
            )()
            tools_before_yes = self.execute_tool.await_count
            second = await inbound.submit_user_message(
                self.room, self.user, "@kazi yes", via="telegram",
            )
            await self.runner.drain(timeout=15)
            return first, second, paused_state, tools_before_yes

        first, second, paused_state, tools_before_yes = async_to_sync(scenario)()
        self.assertEqual(first.code, "success")
        self.assertEqual(paused_state, "paused")
        self.assertEqual(tools_before_yes, 0)
        self.assertEqual(second.code, "success")
        completed = Turn.objects.get(state="completed")
        self.assertEqual(completed.state, "completed")
        self.assertEqual(
            Turn.objects.filter(state="superseded").count(), 1,
        )
        self.assertEqual(self.execute_tool.await_count, 1)
        receipt = ActionReceipt.objects.get(action="send_email")
        self.assertEqual(receipt.result.get("approval_basis"), "human")

    def test_within_txn_raising_rolls_back_message_link_and_turn(self):
        inbound = _door()
        boom = RuntimeError("duplicate update")

        def fail():
            Turn.objects.create(room=self.room, user=self.user, state="queued")
            raise boom

        with self.assertRaises(RuntimeError) as raised:
            async_to_sync(inbound.submit_user_message)(
                self.room,
                self.user,
                "@kazi hello",
                via="telegram",
                within_txn=fail,
            )

        self.assertIs(raised.exception, boom)
        self.assertEqual(Turn.objects.count(), 0)
        self.assertEqual(Message.objects.filter(member=self.member).count(), 0)
        self.assertEqual(self.room.chats.count(), 0)

    def test_missing_room_refusal_leaves_no_message_row(self):
        inbound = _door()
        result = async_to_sync(inbound.submit_user_message)(
            self.room.id + 999999, self.user, "hi", via="telegram",
        )
        self.assertEqual(result.code, "room_not_found")
        self.assertEqual(Message.objects.filter(member=self.member).count(), 0)

    def test_mute_lookup_error_refuses_and_writes_no_row(self):
        inbound = _door()
        with patch(
            "chatbot.inbound._user_is_muted",
            side_effect=RuntimeError("mute store down"),
        ):
            result = async_to_sync(inbound.submit_user_message)(
                self.room, self.user, "hi", via="telegram",
            )
        self.assertEqual(result.code, "server_error")
        self.assertEqual(Message.objects.filter(member=self.member).count(), 0)

    def test_rate_limit_cache_failure_refuses_and_writes_no_row(self):
        inbound = _door()
        with patch("chatbot.inbound.cache.add", return_value=None):
            result = async_to_sync(inbound.submit_user_message)(
                self.room, self.user, "hi", via="telegram",
            )
        self.assertEqual(result.code, "server_error")
        self.assertEqual(Message.objects.filter(member=self.member).count(), 0)

    def test_rate_limit_cache_get_none_refuses_and_writes_no_row(self):
        inbound = _door()
        with patch("chatbot.inbound.cache.get", return_value=None):
            result = async_to_sync(inbound.submit_user_message)(
                self.room, self.user, "hi", via="telegram",
            )
        self.assertEqual(result.code, "server_error")
        self.assertEqual(Message.objects.filter(member=self.member).count(), 0)

    def test_submit_inside_a_callers_open_transaction_is_refused(self):
        inbound = _door()
        with patch.object(
            Message.objects, "create", wraps=Message.objects.create,
        ) as create, patch("chatbot.inbound.enqueue_turn") as enqueue:
            with self.assertRaises(RuntimeError) as raised:
                with transaction.atomic():
                    async_to_sync(inbound.submit_user_message)(
                        self.room, self.user, "hi", via="telegram",
                    )
        self.assertIn("open transaction", str(raised.exception))
        create.assert_not_called()
        enqueue.assert_not_called()
        self.assertEqual(Message.objects.filter(member=self.member).count(), 0)
        self.assertEqual(Turn.objects.count(), 0)

    def test_an_inactive_user_is_refused_without_a_row_or_turn(self):
        inbound = _door()
        User = get_user_model()
        inactive = User.objects.create_user(
            username="inactive-door", password="pw", is_active=False,  # nosec B106 — fake test credential
        )
        inactive_member = Member.objects.select_related("User").get(User=inactive)
        self.room.participants.add(inactive_member)
        result = async_to_sync(inbound.submit_user_message)(
            self.room, inactive, "@kazi hi", via="telegram",
        )
        self.assertEqual(result.code, "not_authorized")
        self.assertIsNone(result.message)
        self.assertEqual(Message.objects.filter(member=inactive_member).count(), 0)
        self.assertEqual(Turn.objects.count(), 0)

    def test_a_user_deactivated_after_loading_the_object_is_refused(self):
        inbound = _door()
        User = get_user_model()
        stale = self.user
        self.assertTrue(stale.is_active)
        User.objects.filter(pk=stale.pk).update(is_active=False)
        self.addCleanup(
            User.objects.filter(pk=stale.pk).update, is_active=True,
        )
        result = async_to_sync(inbound.submit_user_message)(
            self.room, stale, "@kazi hi", via="telegram",
        )
        self.assertEqual(result.code, "not_authorized")
        self.assertIsNone(result.message)
        self.assertEqual(Message.objects.filter(member=self.member).count(), 0)
        self.assertEqual(Turn.objects.count(), 0)

    def test_rate_limit_suppressed_backend_fails_closed_and_locmem_accepts(self):
        inbound = _door()

        class _SuppressedCache:
            def __init__(self, *, current=None, has_current=False,
                         add_result=None, incr_result=None):
                self.current = current
                self.has_current = has_current
                self.add_result = add_result
                self.incr_result = incr_result

            def get(self, key, default=None, version=None):
                return self.current if self.has_current else default

            def add(self, key, value, timeout=None, version=None):
                return self.add_result

            def set(self, key, value, timeout=None, version=None):
                return None

            def incr(self, key, delta=1, version=None):
                return self.incr_result

        cases = (
            ("read suppressed with key present", _SuppressedCache(add_result=False)),
            ("add suppressed", _SuppressedCache(add_result=None)),
            ("increment suppressed", _SuppressedCache(
                current=1, has_current=True, incr_result=None,
            )),
        )
        for name, fake in cases:
            with self.subTest(case=name):
                with patch("chatbot.inbound.cache", fake):
                    result = async_to_sync(inbound.submit_user_message)(
                        self.room, self.user, f"hi {name}", via="telegram",
                    )
                self.assertEqual(result.code, "server_error")
                self.assertIsNone(result.message)
                self.assertFalse(result.committed)
                self.assertEqual(
                    Message.objects.filter(member=self.member).count(), 0,
                )

        accepted = async_to_sync(inbound.submit_user_message)(
            self.room, self.user, "hi locmem", via="telegram",
        )
        self.assertEqual(accepted.code, "success")
        self.assertTrue(accepted.committed)
        self.assertTrue(
            Message.objects.filter(pk=accepted.message.pk).exists()
        )

    def test_two_concurrent_first_messages_are_both_accepted(self):
        from datetime import datetime, timezone

        from django.core.cache.backends.locmem import LocMemCache

        inbound = _door()
        barrier = threading.Barrier(2, timeout=5)
        real_get = LocMemCache.get
        fixed_now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)

        def gated_get(cache_self, key, default=None, version=None):
            value = real_get(cache_self, key, default, version)
            barrier.wait()
            return value

        results = {}

        def worker(index):
            try:
                results[index] = async_to_sync(inbound._rate_limit_allows)(
                    self.user.id,
                )
            except Exception as exc:
                results[index] = exc

        with patch.object(LocMemCache, "get", gated_get), patch(
            "chatbot.inbound.timezone.now", return_value=fixed_now,
        ):
            threads = [
                threading.Thread(target=worker, args=(index,))
                for index in range(2)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)

        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(results, {0: True, 1: True})

        class _SuppressedAdd:
            def get(self, key, default=None, version=None):
                return default

            def add(self, key, value, timeout=None, version=None):
                return None

        with patch("chatbot.inbound.cache", _SuppressedAdd()):
            with self.assertRaises(RuntimeError):
                async_to_sync(inbound._rate_limit_allows)(self.user.id)

    def test_submit_inside_a_callers_manual_transaction_is_refused(self):
        inbound = _door()
        with patch.object(
            Message.objects, "create", wraps=Message.objects.create,
        ) as create, patch("chatbot.inbound.enqueue_turn") as enqueue:
            transaction.set_autocommit(False)
            try:
                with self.assertRaises(RuntimeError) as raised:
                    async_to_sync(inbound.submit_user_message)(
                        self.room, self.user, "hi", via="telegram",
                    )
            finally:
                transaction.set_autocommit(True)
        self.assertIn("open transaction", str(raised.exception))
        create.assert_not_called()
        enqueue.assert_not_called()
        self.assertEqual(Message.objects.filter(member=self.member).count(), 0)
        self.assertEqual(Turn.objects.count(), 0)

    def test_within_txn_marking_rollback_does_not_report_success_or_emit(self):
        inbound = _door()

        def mark_rollback():
            transaction.set_rollback(True)

        with patch("chatbot.inbound.send_group", new=AsyncMock()) as send_group:
            with self.assertRaises(RuntimeError) as raised:
                async_to_sync(inbound.submit_user_message)(
                    self.room, self.user, "@kazi hello", via="telegram",
                    within_txn=mark_rollback,
                )
        self.assertIn("rollback", str(raised.exception))
        send_group.assert_not_called()
        self.assertEqual(Message.objects.filter(member=self.member).count(), 0)
        self.assertEqual(self.room.chats.count(), 0)
        self.assertEqual(Turn.objects.count(), 0)

    def test_a_follow_up_failure_reports_the_saved_message(self):
        inbound = _door()
        cases = (
            (
                "moderation",
                "hi moderation",
                patch(
                    "chatbot.inbound._buffer_message_for_moderation",
                    new=AsyncMock(side_effect=RuntimeError("mod down")),
                ),
            ),
            (
                "echo",
                "hi echo",
                patch(
                    "chatbot.inbound.send_group",
                    new=AsyncMock(side_effect=RuntimeError("echo down")),
                ),
            ),
            (
                "routing",
                "@kazi route",
                patch(
                    "chatbot.inbound.run_immediate_directives",
                    new=AsyncMock(side_effect=RuntimeError("route down")),
                ),
            ),
        )
        for name, text, patcher in cases:
            with self.subTest(stage=name):
                with patcher:
                    result = async_to_sync(inbound.submit_user_message)(
                        self.room, self.user, text, via="telegram",
                    )
                self.assertEqual(result.code, "server_error")
                self.assertTrue(result.committed)
                self.assertIsNotNone(result.message)
                self.assertTrue(
                    Message.objects.filter(pk=result.message.pk).exists()
                )

    def test_queue_full_on_socket_free_submit_reports_it_and_saves_message(self):
        inbound = _door()
        with patch("chatbot.inbound.queue_cap", return_value=0), patch(
            "chatbot.inbound.get_turn_runner",
        ) as runner:
            result = async_to_sync(inbound.submit_user_message)(
                self.room, self.user, "@kazi hi", via="telegram",
            )
        self.assertEqual(result.code, "success")
        self.assertTrue(result.committed)
        self.assertTrue(result.queue_full)
        self.assertFalse(result.turn_queued)
        self.assertIsNotNone(result.message)
        self.assertTrue(Message.objects.filter(pk=result.message.pk).exists())
        self.assertEqual(Turn.objects.count(), 0)
        runner.assert_not_called()

    def test_runner_submit_failure_keeps_turn_queued_on_result(self):
        inbound = _door()
        failing_runner = AsyncMock()
        failing_runner.submit.side_effect = RuntimeError("submit down")
        with patch(
            "chatbot.inbound.get_turn_runner", return_value=failing_runner,
        ):
            result = async_to_sync(inbound.submit_user_message)(
                self.room, self.user, "@kazi hello", via="telegram",
            )
        self.assertEqual(result.code, "server_error")
        self.assertTrue(result.committed)
        self.assertTrue(result.turn_queued)
        self.assertIsNotNone(result.turn)
        self.assertTrue(
            Turn.objects.filter(pk=result.turn.pk, state="queued").exists()
        )
        self.assertTrue(
            Message.objects.filter(pk=result.message.pk).exists()
        )

    def test_moderation_buffer_uses_canonical_room_id_for_padded_room(self):
        inbound = _door()
        padded_room = f"0{self.room.id}"
        with patch(
            "chatbot.inbound._buffer_message_for_moderation",
            new=AsyncMock(return_value=False),
        ) as buffer:
            result = async_to_sync(inbound.submit_user_message)(
                padded_room, self.user, "hi", via="telegram",
            )
        self.assertEqual(result.code, "success")
        self.assertEqual(buffer.await_count, 1)
        self.assertEqual(buffer.await_args.args[0].id, self.room.id)
        self.assertEqual(buffer.await_args.args[1], self.room.id)
        self.assertIsInstance(buffer.await_args.args[1], int)

    def test_design_contract_places_queue_admission_after_commit(self):
        from pathlib import Path

        full_doc = (
            Path(__file__).resolve().parents[2]
            / "docs/design/telegram-bridge.md"
        ).read_text(encoding="utf-8")
        legacy = (
            "the whole transaction rolls back, the card stays open, "
            "and the user is\n"
        )
        self.assertIn(legacy, full_doc)
        self.assertEqual(
            full_doc.count("the whole transaction rolls back"), 1,
        )
        self.assertIn(
            "Queue admission is after commit. Before TB-11, reconcile P1, "
            "§4.2 steps 2 and 7",
            full_doc,
        )
        doc = full_doc.replace(legacy, "")
        self.assertIn(
            "queue admission (`enqueue_turn`) and `runner.submit` happen "
            "after commit",
            doc,
        )
        self.assertIn("queue admission after commit,", doc)
        self.assertIn("queue_full=True", doc)
        self.assertNotIn("queued Turn + within_txn", doc)
        self.assertNotIn("the whole transaction rolls back", doc)

    def test_a_message_saved_with_via_replays_like_one_saved_without_it(self):
        inbound = _door()
        result = async_to_sync(inbound.submit_user_message)(
            self.room, self.user, "same text", via="telegram",
        )
        saved = result.message
        self.assertIsNotNone(saved)
        content, payload = decrypt_stored(self.room, saved)
        self.assertEqual(content, "same text")
        self.assertEqual(payload.get("via"), "telegram")

        legacy_content = encrypt_for_room(
            self.room, {"content": "same text", "timestamp": str(saved.timestamp)},
        )
        legacy = Message.objects.create(
            member=self.member,
            content=json.dumps(legacy_content),
            timestamp=saved.timestamp,
        )
        self.room.chats.add(legacy)

        rows = {row[0]: row for row in get_history_rows(self.room)}
        self.assertEqual(rows[saved.id][1:], rows[legacy.id][1:])
        saved_json = message_to_dict(self.room, saved)
        legacy_json = message_to_dict(self.room, legacy)
        saved_json.pop("id")
        legacy_json.pop("id")
        self.assertEqual(saved_json, legacy_json)


class InboundDoorWebsocketTests(StreamV2TestCase):
    # The first presence beat re-checks membership and would close the socket if it
    # landed between setup and "hi" (#480), so it is held off.
    @patch("chatbot.consumers.random.uniform", new=lambda *_: 3600)
    async def _refusal_codes(self, setup=None, ctx=None, timeout=2.0):
        comm, _chosen = await self._connect(hello=True)
        if setup is not None:
            await setup()
        with ctx if ctx is not None else nullcontext():
            await self._send(comm, "hi")
            frames = await self._drain(
                comm,
                done=lambda seen: any(f.get("type") == "error" for f in seen),
                timeout=timeout,
            )
        return [f.get("code") for f in frames if f.get("type") == "error"]

    def test_a_non_member_refusal_leaves_no_message_row(self):
        async def leave():
            await sync_to_async(
                Chatroom.participants.through.objects.filter(
                    chatroom_id=self.room.id, member_id=self.member.id,
                ).delete
            )()

        codes = self._run(self._refusal_codes(setup=leave))
        self.assertEqual(codes, ["not_authorized"])
        self.assertEqual(Message.objects.filter(member=self.member).count(), 0)

    def test_a_membership_lookup_error_refuses_and_writes_no_row(self):
        manager = Chatroom.participants.related_manager_cls
        ctx = patch.object(
            manager, "get_queryset", side_effect=RuntimeError("lookup down"),
        )
        codes = self._run(self._refusal_codes(ctx=ctx))
        self.assertEqual(codes, ["not_authorized"])
        self.assertEqual(Message.objects.filter(member=self.member).count(), 0)

    def test_the_web_path_still_sends_not_member_without_a_row(self):
        async def drop_member():
            await sync_to_async(Member.objects.filter(User=self.user).delete)()

        codes = self._run(self._refusal_codes(setup=drop_member))
        self.assertEqual(codes, ["not_member"])
        self.assertEqual(Message.objects.filter(member=self.member).count(), 0)

    def test_an_error_escaping_the_door_is_server_error_without_its_text(self):
        secret = "SECRET-r2-door-escape"  # nosec B105 — a marker the test looks for, not a credential

        async def scenario():
            comm, _chosen = await self._connect(hello=True)
            with patch.object(
                Message.objects, "create", side_effect=RuntimeError(secret),
            ):
                with self.assertLogs("chatbot.consumers", level="ERROR") as logs:
                    await self._send(comm, "hi")
                    frames = await self._drain(
                        comm,
                        done=lambda seen: any(
                            f.get("type") == "error" for f in seen
                        ),
                        timeout=2.0,
                    )
            return frames, logs.output

        frames, log_output = self._run(scenario())
        errors = [f for f in frames if f.get("type") == "error"]
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].get("code"), "server_error")
        self.assertNotIn(secret, json.dumps(frames))
        self.assertNotIn(secret, "\n".join(log_output))

    def _answers(self, text="hi", client_id="m1", ctx=None):
        """What the sender's socket is told about one message that names itself, and all that another one of theirs gets."""
        async def scenario():
            comm, _chosen = await self._connect(hello=True)
            other, _chosen = await self._connect(hello=True)
            with ctx if ctx is not None else nullcontext():
                await comm.send_json_to({
                    "command": "new_message", "from": self.user.username, "message": text,
                    "chatid": str(self.room.id), "client_id": client_id,
                })
                own = await self._drain(comm, done=lambda seen: any(f.get("type") in ("error", "message.created") for f in seen))
                own += await self._drain(comm)
            await self.runner.drain(timeout=10)
            return own, await self._drain(other)

        own, other = self._run(scenario())
        return [{key: f[key] for key in ("type", "code", "client_id", "saved") if key in f}
                for f in own if f.get("type") in ("error", "message.created")], other

    def test_a_refusal_names_the_message_and_says_it_was_not_saved(self):
        refused = {"type": "error", "client_id": "m1", "saved": False}
        self.assertEqual(self._answers(text="   ")[0], [{**refused, "code": "invalid_content"}])
        broken = patch.object(Message.objects, "create", side_effect=RuntimeError("down"))
        self.assertEqual(self._answers(ctx=broken)[0], [{**refused, "code": "server_error"}])
        self.assertEqual(Message.objects.filter(member=self.member).count(), 0)

    def test_an_error_after_the_message_was_saved_says_so(self):
        broken = patch("chatbot.inbound._buffer_message_for_moderation", side_effect=RuntimeError("down"))
        self.assertEqual(self._answers(ctx=broken)[0], [{"type": "error", "code": "server_error", "client_id": "m1", "saved": True}])
        self.assertEqual(Message.objects.filter(member=self.member).count(), 1)

    def test_only_the_socket_that_sent_a_message_is_told_its_id(self):
        self.llm.queue(_response([_text("Hello.")]))
        own, other = self._answers()
        self.assertEqual(own[0], {"type": "message.created", "client_id": "m1"})
        self.assertIn(("message.created", "hi"), [(f.get("type"), (f.get("message") or {}).get("content")) for f in other])
        self.assertNotIn("client_id", json.dumps(other))

    def test_a_v1_socket_is_never_told_an_id(self):
        async def scenario():
            comm, _chosen = await self._connect(hello=False)
            for text in ("hi", "   "):
                await comm.send_json_to({"command": "new_message", "from": self.user.username, "message": text,
                                         "chatid": str(self.room.id), "client_id": "m1"})
            seen = await self._drain(comm, done=lambda frames: any("Invalid message content" in json.dumps(f) for f in frames))
            await self.runner.drain(timeout=10)
            return seen

        self.llm.queue(_response([_text("Hello.")]))
        seen = json.dumps(self._run(scenario()))
        self.assertIn('"command": "new_message"', seen)
        self.assertIn("Invalid message content", seen)
        self.assertNotIn("client_id", seen)
        self.assertNotIn('"saved"', seen)
        self.assertEqual(self._answers(text="   ")[0][0]["client_id"], "m1")  # a v2 socket is told

    def test_an_id_that_is_not_one_is_left_out(self):
        for good in ("a" * 64, "A-b_9"):
            with self.subTest(good=good):
                self.assertEqual(self._answers(text="   ", client_id=good)[0][0]["client_id"], good)
        for strange in ("a" * 65, "<b>", "m1\n", 7, ["m1"], ""):
            with self.subTest(strange=strange):
                self.assertEqual(self._answers(text="   ", client_id=strange)[0], [{"type": "error", "code": "invalid_content"}])

    def _answering(self, target_room, ids):
        """Text, a file and a voice note that answer a message of ``target_room``: the frames, the rows and the stored files."""
        data = base64.b64encode(b"some bytes").decode()
        kinds = {"new_message": {"message": "hi"}, "file_message": {"file_name": "a.txt", "file_data": data},
                 "voice_message": {"file_name": "a.webm", "file_data": data}}

        def _earlier():
            message = Message.objects.create(member=self.member, content=encrypt_for_room(target_room, "earlier"), timestamp=timezone.now())
            target_room.chats.add(message)
            return message.id

        async def scenario():
            earlier = await sync_to_async(_earlier)()
            seen = []
            for reply_to in ids(earlier):
                for command, more in kinds.items():
                    comm, _chosen = await self._connect(hello=True)
                    await comm.send_json_to({"command": command, "from": self.user.username, "chatid": str(self.room.id),
                                             "reply_to": reply_to, **more})
                    frames = await self._drain(comm, done=lambda got: any(f.get("type") in ("error", "message.created") for f in got))
                    seen.append((command, [f.get("code") or (f["message"]["parent_id"] == earlier)
                                           for f in frames if f.get("type") in ("error", "message.created")][:1]))
            await self.runner.drain(timeout=10)
            return seen

        self.llm.queue(_response([_text("Hello.")]))
        with patch("chatbot.consumers.default_storage.save", return_value="stored") as stored, patch("chatbot.voice_notes.listen"):
            seen = self._run(scenario())
        return seen, Message.objects.filter(member=self.member).count() - 1, stored.call_count

    def test_a_message_never_answers_one_from_another_room(self):
        elsewhere = Chatroom.objects.create()
        elsewhere.participants.add(self.member)  # the sender may read both rooms, and still the link stays out
        with patch("chatbot.consumers.ChatConsumer.check_rate_limit", AsyncMock(return_value=True)):
            seen, rows, stored = self._answering(elsewhere, lambda earlier: (earlier, earlier + 1000))
        self.assertEqual(seen, [(kind, ["server_error"]) for kind in ("new_message", "file_message", "voice_message")] * 2)
        self.assertEqual((rows, stored), (0, 0))

    def test_a_message_is_refused_when_the_one_it_answers_cannot_be_looked_up(self):
        real = Message.objects.filter

        def broken(*args, **kwargs):
            if set(kwargs) == {"id", "chatroom__id"}:
                raise DatabaseError("lookup down")
            return real(*args, **kwargs)

        with patch.object(Message.objects, "filter", side_effect=broken) as asked:
            seen, rows, stored = self._answering(self.room, lambda earlier: (earlier,))
        self.assertEqual(sum(set(call.kwargs) == {"id", "chatroom__id"} for call in asked.call_args_list), 3)
        self.assertEqual(seen, [(kind, ["server_error"]) for kind in ("new_message", "file_message", "voice_message")])
        self.assertEqual((rows, stored), (0, 0))

    def test_a_message_answers_one_from_its_own_room(self):
        seen, rows, stored = self._answering(self.room, lambda earlier: (earlier,))
        self.assertEqual(seen, [(kind, [True]) for kind in ("new_message", "file_message", "voice_message")])
        self.assertEqual((rows, stored), (3, 2))

    def test_sockets_on_7_and_007_receive_room_7_events(self):
        async def scenario():
            def _open(user, path):
                app = _ForceUser(
                    URLRouter(chatbot.routing.websocket_urlpatterns), user,
                )
                return WebsocketCommunicator(
                    app, path, subprotocols=["kazi.v2"],
                )

            room = await sync_to_async(Chatroom.objects.create)()
            await sync_to_async(room.participants.add)(
                self.member, self.other_member,
            )
            padded = f"0{room.id}"
            comm_canonical = _open(self.user, f"/ws/chat/{room.id}/")
            comm_padded = _open(self.other, f"/ws/chat/{padded}/")
            for comm in (comm_canonical, comm_padded):
                connected, _ = await comm.connect()
                self.assertTrue(connected)
                self.communicators.append(comm)
                await self._wait_for_ready(comm, want_ready=True)
            await comm_canonical.send_json_to({
                "command": "new_message",
                "from": self.user.username,
                "message": "hi from seven",
                "chatid": str(room.id),
            })

            def done(seen):
                return any(
                    f.get("type") == "message.created" for f in seen
                )

            frames_canonical = await self._drain(
                comm_canonical, done=done, timeout=3.0,
            )
            frames_padded = await self._drain(
                comm_padded, done=done, timeout=3.0,
            )
            return frames_canonical, frames_padded

        frames_canonical, frames_padded = self._run(scenario())
        for frames in (frames_canonical, frames_padded):
            created = [
                f["message"]["content"]
                for f in frames if f.get("type") == "message.created"
            ]
            self.assertEqual(created, ["hi from seven"])
