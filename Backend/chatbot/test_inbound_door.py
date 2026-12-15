"""TB-1 (#368): one inbound door, ``chatbot.inbound.submit_user_message``."""
from __future__ import annotations

import json
from contextlib import nullcontext
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync, sync_to_async
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import transaction
from django.test import override_settings

from chatbot.history import decrypt_stored, get_history_rows, message_to_dict
from chatbot.kazi_messages import encrypt_for_room
from chatbot.models import Chatroom, Member, Message
from chatbot.stream_v2_testkit import StreamV2TestCase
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
        with patch("chatbot.inbound.cache.set", return_value=False):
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
