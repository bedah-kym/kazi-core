"""217a-2b-2: ``message.created`` and the room-wide human echo.

Each test drives the real consumer through ``WebsocketCommunicator`` sockets in
one room, with the real sink, runner and rows. Only the model, file storage and
(where a test says so) the channel layer are replaced below the seam.
"""
from __future__ import annotations

import asyncio
import json
import time
from base64 import b64encode
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from asgiref.sync import sync_to_async
from channels.exceptions import ChannelFull
from channels.layers import get_channel_layer
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.utils import timezone

import chatbot.routing
from chatbot import tasks as chatbot_tasks
from chatbot import turn_runner
from chatbot.kazi_messages import (
    ORIGIN_NUDGE,
    ORIGIN_REMINDER,
    ORIGIN_TURN_NOTICE,
    broadcast_kazi_message,
    get_kazi_member,
    persist_kazi_message,
)
from chatbot.models import Chatroom, Message, Reminder, UserModerationStatus
from chatbot.stream_protocol import TurnEvent, _broadcast_saved
from chatbot.stream_v2_testkit import (
    GatedLayer,
    StreamV2TestCase,
    _ForceUser,
    _response,
    _text,
    cancel_while_sending,
)
from chatbot.test_stream_v2_typed_frames import _Seen
from orchestration.models import Turn
from orchestration.turns import _notice_text, _save_reap_notice

SITES = ("text", "file", "voice")
STORED_URL = "/media/x.bin"
MARKER = "echo-flush-marker"


class _RecordedGroupSends:
    """Every ``group_send`` on the real layer, recorded and then forwarded."""

    def __init__(self, layer):
        self.layer = layer
        self.sent = []
        self._real = layer.group_send

    async def _group_send(self, group, message):
        self.sent.append((group, message))
        return await self._real(group, message)

    def __enter__(self):
        self._patch = patch.object(self.layer, "group_send", self._group_send)
        self._patch.start()
        return self

    def __exit__(self, *exc):
        self._patch.stop()

    def of_type(self, kind, room):
        return [
            message for group, message in self.sent
            if group == f"chat_{room.id}" and message.get("type") == kind
        ]


class MessageCreatedTestCase(StreamV2TestCase):
    maxDiff = None

    async def _open(self, *, v2=True, user=None, room=None):
        user = user or self.user
        room = room or self.room
        app = _ForceUser(
            URLRouter(chatbot.routing.websocket_urlpatterns), user,
        )
        comm = WebsocketCommunicator(
            app, f"/ws/chat/{room.id}/",
            subprotocols=["kazi.v2"] if v2 else None,
        )
        connected, _ = await comm.connect()
        self.assertTrue(connected)
        self.communicators.append(comm)
        comm._room_id = room.id
        comm._seen = _Seen()
        await self._collect(
            comm, lambda seen: any(
                (f.get("type") or f.get("command")) == "presence_snapshot"
                for f in seen.frames
            ),
        )
        return comm

    async def _collect(self, comm, done, *, timeout=8.0, settle=0.15):
        seen = comm._seen
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        satisfied = False
        while loop.time() < deadline:
            while not comm.output_queue.empty():
                output = await comm.receive_output(timeout=1)
                if output.get("type") == "websocket.send" and output.get("text"):
                    seen.add(output["text"])
            if satisfied:
                return seen
            if done(seen):
                satisfied = True
                await asyncio.sleep(settle)
                continue
            await asyncio.sleep(0.02)
        return seen

    async def _flush(self, *comms):
        """Everything sent to the room before now has reached these sockets."""
        layer = get_channel_layer()
        for comm in comms:
            await layer.group_send(f"chat_{comm._room_id}", {
                "type": "typing_message", "from": MARKER,
            })
            await self._collect(comm, lambda seen: any(
                f.get("from") == MARKER for f in seen.frames
            ), settle=0)
            comm._seen.frames = [
                f for f in comm._seen.frames if f.get("from") != MARKER
            ]
            comm._seen.texts = [
                t for t in comm._seen.texts if MARKER not in t
            ]
            self.assertTrue(comm.output_queue.empty())

    @staticmethod
    def _of(seen, name):
        return [
            f for f in seen.frames if (f.get("type") or f.get("command")) == name
        ]

    @staticmethod
    def _with_content(frames, needle):
        return [
            f for f in frames
            if needle in str((f.get("message") or {}).get("content", ""))
        ]

    def _team_room(self):
        team = Chatroom.objects.create()
        team.participants.add(self.member, self.other_member, get_kazi_member())
        return team

    def _kazi_row(self, content_needle):
        from chatbot.history import decrypt_stored

        for message in Message.objects.filter(
            member__User__username="kazi",
        ).order_by("-id"):
            for room in Chatroom.objects.filter(chats=message):
                text, _payload = decrypt_stored(room, message)
                if content_needle in text:
                    return message
        self.fail(f"no saved Kazi message contains {content_needle!r}")

    def _echo_payload(self, site, room):
        base = {
            "from": self.user.username, "chatid": str(room.id),
        }
        if site == "text":
            return {"command": "new_message", "message": "hi team", **base}
        data = b64encode(b"hello").decode("ascii")
        if site == "file":
            return {
                "command": "file_message", "file_name": "a.txt",
                "file_data": data, **base,
            }
        return {
            "command": "voice_message", "file_name": "a.webm",
            "file_data": data, **base,
        }

    def _storage(self):
        patcher = patch("chatbot.consumers.default_storage")
        storage = patcher.start()
        self.addCleanup(patcher.stop)
        storage.save.return_value = "chat_uploads/x.bin"
        storage.url.return_value = STORED_URL
        return storage

    def _human_row(self, room):
        return Message.objects.filter(
            chatroom=room, member=self.member,
        ).order_by("-id").first()

    def _expected_v2_echo(self, site, row):
        message = {
            "id": row.id, "member": self.user.username,
            "content": None, "timestamp": str(row.timestamp),
            "parent_id": None, "turn_id": None,
        }
        if site == "voice":
            message["audio_url"] = STORED_URL
            message["is_voice"] = True
        return message

    async def _send_echo(self, sender, site, room, peers=()):
        """Send one message at ``site``; return once every v2 socket has it."""
        v2_sockets = [sender, *peers]
        await sender.send_json_to(self._echo_payload(site, room))
        for comm in v2_sockets:
            if getattr(comm, "_is_v2", False):
                await self._collect(
                    comm, lambda seen: bool(self._of(seen, "message.created")),
                )
        await self._flush(*v2_sockets)


class OutOfTurnTests(MessageCreatedTestCase):
    """Out-of-turn saves: ``message.created`` on v2, v1's bytes unchanged."""

    def test_a_reminder_mid_stream_is_message_created_and_seq_stays_contiguous(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def before(n):
            if n == 1:
                entered.set()
                await release.wait()

        self.llm.before_call = before
        self.llm.queue(_response([_text("the answer")]))

        async def scenario():
            comm = await self._open()
            await self._send(comm, "@kazi hello")
            await asyncio.wait_for(entered.wait(), timeout=5)
            await self._collect(
                comm, lambda seen: bool(self._of(seen, "turn.started")),
            )
            await sync_to_async(persist_kazi_message)(
                self.room, content="a reminder", origin=ORIGIN_REMINDER,
            )
            await self._collect(
                comm, lambda seen: bool(self._with_content(
                    self._of(seen, "message.created"), "a reminder",
                )),
            )
            release.set()
            await self._collect(
                comm, lambda seen: any(
                    f.get("type") in ("turn.completed", "turn.failed")
                    for f in seen.frames
                ),
            )
            return comm._seen

        seen = self._run(scenario())
        reminders = self._with_content(
            self._of(seen, "message.created"), "a reminder",
        )
        self.assertEqual(len(reminders), 1, seen.frames)
        self.assertIsNone(reminders[0]["message"]["turn_id"])
        self.assertEqual(
            self._with_content(self._of(seen, "ai_message_saved"), "a reminder"),
            [], seen.frames,
        )
        turn = Turn.objects.get()
        frames = self._turn_frames(seen.frames, turn_id=turn.pk)
        self.assertEqual(frames[-1]["type"], "turn.completed")
        self._assert_contiguous(self, frames)

    def _kinds(self):
        """The out-of-turn caller kinds: (name, text to find, the real call)."""
        user = self.user.username
        room = str(self.room.id)

        async def reminder(comm):
            row = await sync_to_async(Reminder.objects.create)(
                user=self.user, room=self.room, content="buy milk",
                scheduled_time=timezone.now() + timedelta(hours=1),
            )
            await sync_to_async(chatbot_tasks._deliver_reminder_to_chat)(row)

        async def nudge(comm):
            with patch(
                "chatbot.tasks._proactive_allowed", return_value=True,
            ), patch(
                "chatbot.tasks._build_nudge_message",
                return_value=("Still there? Pick up where you left off.", "idle"),
            ):
                await sync_to_async(chatbot_tasks.send_idle_nudge)(
                    self.room.id, self.user.id, timezone.now().isoformat(),
                )

        async def admin_ack(comm):
            await comm.send_json_to({
                "command": "new_message", "from": user, "chatid": room,
                "message": "@admin please look",
            })

        def running_turn():
            Turn.objects.filter(state="running").update(state="cancelled")
            return self._create_turn("running")

        async def turn_cancel_stop(comm):
            turn = await sync_to_async(running_turn)()
            await comm.send_json_to({
                "type": "turn.cancel", "turn_id": str(turn.pk),
            })

        async def immediate_directive_stop(comm):
            await sync_to_async(running_turn)()
            await comm.send_json_to({
                "command": "new_message", "from": user, "chatid": room,
                "message": "stop",
            })

        async def record_failed(comm):
            with patch(
                "chatbot.inbound.enqueue_turn", side_effect=RuntimeError("x"),
            ):
                await comm.send_json_to({
                    "command": "new_message", "from": user, "chatid": room,
                    "message": "@kazi hello",
                })
                await self._collect(comm, lambda seen: bool(self._with_content(
                    self._of(seen, "message.created"), "couldn't record",
                )))

        async def queue_full(comm):
            with patch("chatbot.inbound.enqueue_turn", return_value=None):
                await comm.send_json_to({
                    "command": "new_message", "from": user, "chatid": room,
                    "message": "@kazi hello",
                })
                await self._collect(comm, lambda seen: bool(self._with_content(
                    self._of(seen, "message.created"), "messages waiting",
                )))

        async def runner_notice(comm):
            await sync_to_async(turn_runner._persist_immediate_notice)(
                self.room.id, "A runner notice",
            )

        reaper_turn = self._create_turn("expired")

        async def reaper_notice(comm):
            await sync_to_async(_save_reap_notice)(reaper_turn, 1)

        return [
            ("reminder", "Reminder: buy milk", reminder),
            ("idle_nudge", "Still there?", nudge),
            ("admin_ack", "Message sent to the admin", admin_ack),
            ("turn_cancel_stop", "a step already running may still finish", turn_cancel_stop),
            ("immediate_directive_stop", "a step already running may still finish",
             immediate_directive_stop),
            ("record_failed", "couldn't record", record_failed),
            ("queue_full", "messages waiting", queue_full),
            ("runner_notice", "A runner notice", runner_notice),
            ("reaper_notice", _notice_text(1), reaper_notice),
        ]

    def test_every_out_of_turn_caller_kind_renders_both_protocols_in_one_group_message(self):
        kinds = self._kinds()
        self.assertEqual(len(kinds), 9)
        for name, needle, fire in kinds:
            with self.subTest(kind=name):
                async def scenario():
                    v2 = await self._open(v2=True)
                    v1 = await self._open(v2=False)
                    with _RecordedGroupSends(get_channel_layer()) as recorded:
                        await fire(v2)
                        for comm in (v2, v1):
                            await self._collect(
                                comm, lambda seen: bool(self._with_content(
                                    self._of(seen, "message.created")
                                    + self._of(seen, "ai_message_saved"),
                                    needle,
                                )),
                            )
                        await self._flush(v2, v1)
                    return v2, v1, recorded

                v2, v1, recorded = self._run(scenario())
                row = self._kazi_row(needle)
                created = self._with_content(
                    self._of(v2._seen, "message.created"), needle,
                )
                self.assertEqual(len(created), 1, v2._seen.frames)
                self.assertEqual(created[0]["v"], 2)
                self.assertNotIn("command", created[0])
                self.assertIsNone(created[0]["message"]["turn_id"])
                self.assertEqual(created[0]["message"]["id"], row.id)
                self.assertEqual(
                    self._with_content(
                        self._of(v2._seen, "ai_message_saved"), needle,
                    ), [], v2._seen.frames,
                )
                content = created[0]["message"]["content"]
                expected_v1 = json.dumps({
                    "command": "ai_message_saved",
                    "message": {
                        "id": row.id, "member": "kazi", "content": content,
                        "timestamp": str(row.timestamp), "parent_id": None,
                    },
                })
                v1_texts = [
                    text for text, frame in zip(v1._seen.texts, v1._seen.frames)
                    if needle in str((frame.get("message") or {}).get("content", ""))
                ]
                self.assertEqual(v1_texts, [expected_v1], v1._seen.texts)
                self.assertEqual(self._of(v1._seen, "message.created"), [])
                saved = [
                    message for message in recorded.of_type(
                        "ai_message_saved", self.room,
                    ) if needle in message["message"]["content"]
                ]
                self.assertEqual(len(saved), 1, recorded.sent)
                self.assertEqual(saved[0]["v2"], [created[0]])
                self.assertIs(saved[0]["v2_pass"], False)

    def test_an_out_of_turn_send_is_bounded_with_a_stalled_layer(self):
        message = persist_kazi_message(
            self.room, content="a reminder", origin=ORIGIN_NUDGE,
            broadcast=False,
        )
        stalled = GatedLayer(get_channel_layer()).gate(
            mode="stall", stall_seconds=4.0,
        )
        with patch("chatbot.stream_protocol.TRANSPORT_SEND_SECONDS", 0.3):
            started = time.monotonic()
            broadcast_kazi_message(
                self.room, message, "a reminder", channel_layer=stalled,
            )
            elapsed = time.monotonic() - started
        self.assertEqual(stalled.matches, 1)
        self.assertLess(elapsed, 2.0)

    def test_an_in_turn_save_is_bounded_with_a_stalled_layer(self):
        message = persist_kazi_message(
            self.room, content="in-turn reply", origin=ORIGIN_TURN_NOTICE,
            broadcast=False,
        )
        stalled = GatedLayer(get_channel_layer()).gate(
            mode="stall", stall_seconds=4.0,
        )
        with patch("chatbot.stream_protocol.TRANSPORT_SEND_SECONDS", 0.3):
            started = time.monotonic()
            broadcast_kazi_message(
                self.room, message, "in-turn reply", channel_layer=stalled,
                in_turn=True,
            )
            elapsed = time.monotonic() - started
        self.assertEqual(stalled.matches, 1)
        self.assertLess(elapsed, 2.0)


class InTurnTests(MessageCreatedTestCase):
    """A turn's own saves keep the interim v2 ``ai_message_saved``."""

    def _result(self, **extra):
        values = dict(
            persist=True, full_response="in-turn reply",
            tool_calls_recorded=False, turn_id=None, model_text="",
            harness="", narration="", tools=None, tool_seq_first=None,
            tool_seq_last=None, read_untrusted=False,
        )
        values.update(extra)
        return SimpleNamespace(**values)

    def _door_without_rows(self):
        return "in-turn reply", lambda: sync_to_async(
            turn_runner.save_turn_reply,
        )(self.room, self._result(), user_id=self.user.id)

    def _door_with_linked_rows(self):
        turn = self._create_turn("running")
        result = self._result(
            tool_calls_recorded=True, turn_id=str(turn.pk),
            tool_seq_first=0, tool_seq_last=0,
        )
        stack = patch(
            "orchestration.tool_calls.link_turn_calls_to_message",
            return_value=1,
        )
        stack.start()
        self.addCleanup(stack.stop)
        return "in-turn reply", lambda: sync_to_async(
            turn_runner.save_turn_reply,
        )(self.room, result, user_id=self.user.id)

    def _sink_fallback(self):
        message = persist_kazi_message(
            self.room, content="in-turn reply", origin=ORIGIN_TURN_NOTICE,
            broadcast=False,
        )
        event = TurnEvent(kind="saved", data={
            "room": self.room, "message": message, "content": "in-turn reply",
        })
        return "in-turn reply", lambda: _broadcast_saved(event)

    def test_a_turns_own_reply_is_never_message_created_at_every_door_caller(self):
        callers = [
            ("save_turn_reply_without_rows", self._door_without_rows),
            ("save_turn_reply_with_linked_rows", self._door_with_linked_rows),
            ("sink_fallback", self._sink_fallback),
        ]
        for name, build in callers:
            with self.subTest(caller=name):
                needle, fire = build()

                async def scenario():
                    v2 = await self._open(v2=True)
                    v1 = await self._open(v2=False)
                    with _RecordedGroupSends(get_channel_layer()) as recorded:
                        await fire()
                        for comm in (v2, v1):
                            await self._collect(
                                comm, lambda seen: bool(self._with_content(
                                    self._of(seen, "ai_message_saved"), needle,
                                )),
                            )
                        await self._flush(v2, v1)
                    return v2, v1, recorded

                v2, v1, recorded = self._run(scenario())
                self.assertEqual(
                    self._of(v2._seen, "message.created"), [], v2._seen.frames,
                )
                saved = self._with_content(
                    self._of(v2._seen, "ai_message_saved"), needle,
                )
                self.assertEqual(len(saved), 1, v2._seen.frames)
                self.assertEqual(saved[0]["command"], "ai_message_saved")
                self.assertEqual(saved[0]["v"], 2)
                self.assertEqual(
                    len(self._with_content(
                        self._of(v1._seen, "ai_message_saved"), needle,
                    )), 1, v1._seen.frames,
                )
                sent = recorded.of_type("ai_message_saved", self.room)
                self.assertEqual(len(sent), 1, recorded.sent)
                self.assertNotIn("v2", sent[0])

    def test_a_real_turns_reply_is_never_message_created_on_v2(self):
        self.llm.queue(_response([_text("the answer")]))

        async def scenario():
            comm = await self._open()
            await self._send(comm, "@kazi hello")
            await self._collect(
                comm, lambda seen: bool(self._with_content(
                    self._of(seen, "ai_message_saved"), "the answer",
                )),
            )
            await self.runner.drain(timeout=15)
            await self._flush(comm)
            return comm._seen

        seen = self._run(scenario())
        created = self._of(seen, "message.created")
        self.assertEqual(
            [f["message"]["member"] for f in created], [self.user.username],
            seen.frames,
        )
        self.assertEqual(created[0]["message"]["content"], "@kazi hello")
        saved = self._with_content(self._of(seen, "ai_message_saved"), "the answer")
        self.assertEqual(len(saved), 1, seen.frames)


class EchoTests(MessageCreatedTestCase):
    """The human echo reaches every v2 socket in the room, once (D23)."""

    async def _room_sockets(self, *, sender_v2, peers):
        team = await sync_to_async(self._team_room)()
        sender = await self._open(v2=sender_v2, room=team)
        sender._is_v2 = sender_v2
        opened = []
        for user, v2 in peers:
            comm = await self._open(v2=v2, user=user, room=team)
            comm._is_v2 = v2
            opened.append(comm)
        return team, sender, opened

    def test_the_echo_reaches_a_second_v2_socket_at_every_site(self):
        self.assertEqual(len(SITES), 3)
        for site in SITES:
            with self.subTest(site=site):
                self._storage()

                async def scenario():
                    team, sender, (peer,) = await self._room_sockets(
                        sender_v2=True, peers=[(self.other, True)],
                    )
                    await self._send_echo(sender, site, team, [peer])
                    return team, peer

                team, peer = self._run(scenario())
                echoes = self._of(peer._seen, "message.created")
                self.assertEqual(len(echoes), 1, peer._seen.frames)
                row = self._human_row(team)
                expected = self._expected_v2_echo(site, row)
                message = echoes[0]["message"]
                expected["content"] = message["content"]
                self.assertEqual(message, expected)
                self.assertEqual(echoes[0]["v"], 2)
                self.assertNotIn("command", echoes[0])
                if site == "text":
                    self.assertEqual(message["content"], "hi team")
                if site == "file":
                    self.assertIn(STORED_URL, message["content"])

    def test_a_v2_sender_gets_its_echo_exactly_once(self):
        for site in SITES:
            with self.subTest(site=site):
                self._storage()

                async def scenario():
                    team, sender, (peer,) = await self._room_sockets(
                        sender_v2=True, peers=[(self.other, True)],
                    )
                    await self._send_echo(sender, site, team, [peer])
                    return sender

                sender = self._run(scenario())
                echoes = self._of(sender._seen, "message.created")
                self.assertEqual(len(echoes), 1, sender._seen.frames)
                self.assertEqual(self._of(sender._seen, "new_message"), [])
                self.assertTrue(all(
                    f.get("v") == 2 for f in sender._seen.frames
                ), sender._seen.frames)

    def test_a_second_v1_socket_gets_no_echo_and_the_v1_senders_echo_is_byte_identical(self):
        for site in SITES:
            with self.subTest(site=site):
                self._storage()

                async def scenario():
                    team, sender, (v1_peer, v2_peer) = await self._room_sockets(
                        sender_v2=False,
                        peers=[(self.other, False), (self.other, True)],
                    )
                    await sender.send_json_to(self._echo_payload(site, team))
                    await self._collect(sender, lambda seen: bool(
                        self._of(seen, "new_message")
                    ))
                    await self._collect(v2_peer, lambda seen: bool(
                        self._of(seen, "message.created")
                    ))
                    await self._flush(sender, v1_peer, v2_peer)
                    return team, sender, v1_peer, v2_peer

                team, sender, v1_peer, v2_peer = self._run(scenario())
                row = self._human_row(team)
                message = {
                    "id": row.id, "member": self.user.username,
                    "content": self._of(sender._seen, "new_message")[0][
                        "message"]["content"],
                    "timestamp": str(row.timestamp), "parent_id": None,
                }
                if site == "voice":
                    message["audio_url"] = STORED_URL
                    message["is_voice"] = True
                echoes = [
                    text for text, frame in zip(
                        sender._seen.texts, sender._seen.frames,
                    ) if frame.get("command") == "new_message"
                ]
                self.assertEqual(
                    echoes,
                    [json.dumps({"command": "new_message", "message": message})],
                )
                self.assertEqual(self._of(sender._seen, "message.created"), [])
                for frames in (v1_peer._seen.frames,):
                    self.assertEqual(
                        [f for f in frames if "message" in f], [], frames,
                    )
                self.assertEqual(
                    len(self._of(v2_peer._seen, "message.created")), 1,
                    v2_peer._seen.frames,
                )

    def test_a_shutdown_cancel_while_sending_the_echo_keeps_the_saved_message_and_sends_none(self):
        for site in SITES:
            with self.subTest(site=site):
                self._storage()

                async def scenario():
                    team, sender, (peer,) = await self._room_sockets(
                        sender_v2=True, peers=[(self.other, True)],
                    )
                    layer = get_channel_layer()
                    real = layer.group_send
                    gated = GatedLayer(SimpleNamespace(group_send=real)).gate(
                        contains_type="message.created",
                    )
                    with patch.object(layer, "group_send", gated.group_send):
                        await sender.send_json_to(self._echo_payload(site, team))
                        await cancel_while_sending(
                            sender.future, gated.started, release=gated.release,
                        )
                    self.assertTrue(sender.future.cancelled())
                    await self._flush(peer)
                    return team, peer

                team, peer = self._run(scenario())
                self.assertIsNotNone(self._human_row(team))
                self.assertEqual(
                    self._of(peer._seen, "message.created"), [], peer._seen.frames,
                )

    def test_a_socket_that_negotiates_v2_with_hello_gets_the_echo(self):
        async def scenario():
            team = await sync_to_async(self._team_room)()
            sender = await self._open(v2=False, room=team)
            peer = await self._open(v2=False, user=self.other, room=team)
            await peer.send_json_to({"type": "hello", "protocols": [2, 1]})
            await self._collect(
                peer, lambda seen: bool(self._of(seen, "session.ready")),
            )
            await sender.send_json_to(self._echo_payload("text", team))
            await self._collect(
                peer, lambda seen: bool(self._of(seen, "message.created")),
            )
            await self._flush(sender, peer)
            return peer

        peer = self._run(scenario())
        echoes = self._of(peer._seen, "message.created")
        self.assertEqual(len(echoes), 1, peer._seen.frames)
        self.assertEqual(echoes[0]["message"]["content"], "hi team")

    def test_a_v1_socket_never_joins_the_v2_group(self):
        async def scenario():
            layer = get_channel_layer()
            group = f"chat_{self.room.id}_v2"
            await self._open(v2=False)
            after_v1 = len(layer.groups.get(group, {}))
            await self._open(v2=True)
            return after_v1, len(layer.groups.get(group, {}))

        self.assertEqual(self._run(scenario()), (0, 1))

    def test_a_v2_sender_that_could_not_join_the_v2_group_still_gets_its_echo(self):
        async def scenario():
            layer = get_channel_layer()
            real = layer.group_add

            async def failing_add(group, channel):
                if group.endswith("_v2"):
                    raise RuntimeError("layer down")
                return await real(group, channel)

            team = await sync_to_async(self._team_room)()
            with patch.object(layer, "group_add", failing_add):
                sender = await self._open(v2=True, room=team)
            await sender.send_json_to(self._echo_payload("text", team))
            await self._collect(
                sender, lambda seen: bool(self._of(seen, "message.created")),
            )
            await self._flush(sender)
            return sender

        sender = self._run(scenario())
        echoes = self._of(sender._seen, "message.created")
        self.assertEqual(len(echoes), 1, sender._seen.frames)
        self.assertEqual(echoes[0]["message"]["content"], "hi team")
        self.assertEqual(self._of(sender._seen, "new_message"), [])

    def test_a_closed_v2_socket_leaves_the_v2_group(self):
        async def scenario():
            layer = get_channel_layer()
            group = f"chat_{self.room.id}_v2"
            comm = await self._open(v2=True)
            joined = len(layer.groups.get(group, {}))
            await comm.disconnect()
            return joined, len(layer.groups.get(group, {}))

        self.assertEqual(self._run(scenario()), (1, 0))

    def test_a_v2_sender_whose_room_send_fails_still_gets_its_echo_once_at_every_site(self):
        for site in SITES:
            with self.subTest(site=site):
                self._storage()

                async def scenario():
                    team = await sync_to_async(self._team_room)()
                    sender = await self._open(v2=True, room=team)
                    layer = get_channel_layer()
                    real = layer.group_send

                    async def failing_send(group, message):
                        if group.endswith("_v2"):
                            raise RuntimeError("layer down")
                        return await real(group, message)

                    with patch.object(layer, "group_send", failing_send):
                        await sender.send_json_to(self._echo_payload(site, team))
                        await self._collect(sender, lambda seen: bool(
                            self._of(seen, "message.created")
                        ))
                        await self._flush(sender)
                    return sender

                sender = self._run(scenario())
                echoes = self._of(sender._seen, "message.created")
                self.assertEqual(len(echoes), 1, sender._seen.frames)
                self.assertEqual(self._of(sender._seen, "new_message"), [])

    def test_a_join_that_landed_before_it_failed_is_discarded_and_echoes_once(self):
        async def scenario():
            layer = get_channel_layer()
            real = layer.group_add
            team = await sync_to_async(self._team_room)()
            group = f"chat_{team.id}_v2"

            async def add_then_time_out(name, channel):
                await real(name, channel)
                if name.endswith("_v2"):
                    raise asyncio.TimeoutError()

            with patch.object(layer, "group_add", add_then_time_out):
                sender = await self._open(v2=True, room=team)
            after_open = len(layer.groups.get(group, {}))
            await sender.send_json_to(self._echo_payload("text", team))
            await self._collect(
                sender, lambda seen: bool(self._of(seen, "message.created")),
            )
            await self._flush(sender)
            return sender, after_open

        sender, after_open = self._run(scenario())
        self.assertEqual(after_open, 0)
        self.assertEqual(
            len(self._of(sender._seen, "message.created")), 1, sender._seen.frames,
        )

    def test_a_v2_sender_whose_own_queue_is_full_still_gets_its_echo_once_at_every_site(self):
        # A full channel drops a group message silently and group_send returns
        # normally (channel layer spec), so a successful room send is no receipt.
        for site in SITES:
            with self.subTest(site=site):
                self._storage()

                async def scenario():
                    layer = get_channel_layer()
                    team = await sync_to_async(self._team_room)()
                    group = f"chat_{team.id}_v2"
                    sender = await self._open(v2=True, room=team)
                    (sender_channel,) = layer.groups[group].keys()
                    peer = await self._open(v2=True, user=self.other, room=team)
                    sender._is_v2 = peer._is_v2 = True
                    real = layer.send

                    async def sender_queue_full(channel, message):
                        if channel == sender_channel and message.get("type") == "stream_v2":
                            raise ChannelFull()
                        return await real(channel, message)

                    with patch.object(layer, "send", sender_queue_full):
                        await self._send_echo(sender, site, team, [peer])
                    return sender, peer

                sender, peer = self._run(scenario())
                echoes = self._of(sender._seen, "message.created")
                self.assertEqual(len(echoes), 1, sender._seen.frames)
                self.assertEqual(self._of(sender._seen, "new_message"), [])
                self.assertEqual(
                    len(self._of(peer._seen, "message.created")), 1, peer._seen.frames,
                )

    def test_a_close_discards_a_join_whose_own_discard_failed(self):
        async def scenario():
            layer = get_channel_layer()
            real_add = layer.group_add
            group = f"chat_{self.room.id}_v2"

            async def add_then_time_out(name, channel):
                await real_add(name, channel)
                if name.endswith("_v2"):
                    raise asyncio.TimeoutError()

            async def failing_discard(name, channel):
                raise RuntimeError("layer down")

            with patch.object(layer, "group_add", add_then_time_out), patch.object(
                layer, "group_discard", failing_discard,
            ):
                comm = await self._open(v2=True)
            after_open = len(layer.groups.get(group, {}))
            await comm.disconnect()
            return after_open, len(layer.groups.get(group, {}))

        self.assertEqual(self._run(scenario()), (1, 0))

    def test_a_refused_message_never_reaches_another_member(self):
        team = self._team_room()
        cases = [
            ("invalid_sender", {"from": "mallory"}, None),
            ("invalid_room", {"chatid": "999999"}, None),
            ("muted", {}, lambda: UserModerationStatus.objects.create(
                user=self.user, room=team, is_muted=True,
            )),
        ]
        for code, override, setup in cases:
            with self.subTest(code=code):
                if setup is not None:
                    setup()

                async def scenario():
                    sender = await self._open(v2=True, room=team)
                    peer = await self._open(v2=True, user=self.other, room=team)
                    payload = {**self._echo_payload("text", team), **override}
                    await sender.send_json_to(payload)
                    await self._collect(
                        sender, lambda seen: any(
                            f.get("type") == "error" for f in seen.frames
                        ),
                    )
                    await self._flush(sender, peer)
                    return sender, peer

                sender, peer = self._run(scenario())
                refusals = [
                    f for f in sender._seen.frames if f.get("type") == "error"
                ]
                self.assertEqual([f["code"] for f in refusals], [code])
                self.assertEqual(
                    self._of(peer._seen, "message.created"), [], peer._seen.frames,
                )
                self.assertEqual(self._of(sender._seen, "message.created"), [])
                self.assertFalse(
                    Message.objects.filter(
                        chatroom=team, member=self.member,
                    ).exists(),
                )
