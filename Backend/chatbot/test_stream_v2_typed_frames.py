"""217a-2b-1: every frame a v2 socket gets is typed; v1 stays byte for byte.

Each test drives the real ``ChatConsumer`` through a ``WebsocketCommunicator``
with the real sink, runner and rows. Only the model, storage and (for one
test) the channel layer are replaced below the consumer.
"""
from __future__ import annotations

import asyncio
import json
from base64 import b64encode
from contextlib import ExitStack
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from asgiref.sync import sync_to_async
from channels.layers import channel_layers, get_channel_layer
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.core.cache import cache
from django.db import connection
from django.db.backends.utils import CursorWrapper
from django.test import override_settings
from django.utils import timezone

import chatbot.routing
from chatbot.kazi_messages import (
    ORIGIN_REMINDER,
    ORIGIN_TURN_NOTICE,
    get_kazi_member,
    persist_kazi_message,
)
from chatbot.models import Chatroom, Message, Member, RoomReadState, UserModerationStatus
from chatbot.stream_v2_testkit import (
    _is_presence,
    GatedLayer,
    StreamV2TestCase,
    _ForceUser,
    normalise,
)
from orchestration.models import Turn

WELCOME = (
    "Hello! I'm Kazi, your AI assistant. This is your General room where you "
    "can ask me anything."
)
FETCH_QUERIES_SQLITE = 7  # measured: one fetch_messages, v1 and v2 alike
SECRET = "SECRET-7731"  # nosec B105 — a marker the test looks for, not a credential
SYSTEM_MEMBERS = {"system", "security system"}

# The fixed text each code carries on the wire (contract text, 2b-1).
ERROR_TEXT = {
    "server_error": "Something went wrong on our side. Please try again.",
    "unknown_command": "That command is not supported.",
    "fetch_failed": "Messages could not be loaded.",
    "invalid_sender": "The sender does not match this connection.",
    "user_not_found": "Your account could not be found.",
    "invalid_room": "That room does not match this connection.",
    "room_not_found": "This room could not be found.",
    "muted": "You are muted in this room.",
    "rate_limited": "Too many requests. Please wait a moment.",
    "not_member": "You are not a member of this room.",
    "not_authorized": "You are not authorized for this chat.",
    "invalid_content": "The message is empty or too long.",
    "encryption_failed": "The message could not be secured, so it was not sent.",
    "invalid_file": "The file could not be read.",
    "unsupported_file_type": "That file type is not supported.",
    "file_too_large": "That file is too large. The limit is 5 MB.",
    "invalid_audio": "The audio could not be read.",
    "audio_too_large": "That audio is too large. The limit is 10 MB.",
}


def _b64(data: bytes) -> str:
    return b64encode(data).decode("ascii")


class _Seen:
    """Raw frames (text and parsed) read from one socket."""

    def __init__(self):
        self.texts = []
        self.frames = []

    def add(self, text):
        self.texts.append(text)
        self.frames.append(json.loads(text))

    @staticmethod
    def view(seen, since):
        part = _Seen()
        part.texts = seen.texts[since:]
        part.frames = seen.frames[since:]
        return part


@override_settings(PRESENCE_BEAT_SECONDS=1)
class TypedFrameTests(StreamV2TestCase):
    maxDiff = None

    def setUp(self):
        super().setUp()
        self.addCleanup(
            setattr, self.user, "id", self.user.pk,
        )

    # --- raw socket helpers -------------------------------------------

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
        """Read raw frames until ``done(seen)`` holds, then one settle pass."""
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

    @staticmethod
    def _of(seen, name):
        return [
            f for f in seen.frames if (f.get("type") or f.get("command")) == name
        ]

    @classmethod
    def _arrived(cls, seen, name, since):
        return bool(cls._of(_Seen.view(seen, since), name))

    @staticmethod
    def _is_refusal(frame):
        return frame.get("type") == "error" or frame.get("member") in SYSTEM_MEMBERS

    def _new_message(self, text, **extra):
        return {
            "command": "new_message", "from": self.user.username,
            "message": text, "chatid": str(self.room.id), **extra,
        }

    def _file(self, name="a.txt", data=None, **extra):
        return {
            "command": "file_message", "from": self.user.username,
            "chatid": str(self.room.id), "file_name": name,
            "file_data": _b64(b"hello") if data is None else data, **extra,
        }

    def _voice(self, name="a.webm", data=None, **extra):
        return {
            "command": "voice_message", "from": self.user.username,
            "chatid": str(self.room.id), "file_name": name,
            "file_data": _b64(b"hello") if data is None else data, **extra,
        }

    def _team_room(self):
        team = Chatroom.objects.create()
        team.participants.add(self.member, self.other_member, get_kazi_member())
        return team

    def _exchange(self, payload, *, setup=None, patches=(), v2=True):
        """Send ``payload`` after ``setup``; return the frames it caused."""
        async def scenario():
            comm = await self._open(v2=v2)
            if setup is not None:
                await sync_to_async(setup)()
            before = len(comm._seen.frames)
            with ExitStack() as stack:
                for patcher in patches:
                    stack.enter_context(patcher)
                await comm.send_json_to(payload)
                seen = await self._collect(
                    comm, lambda s: any(
                        self._is_refusal(f) for f in s.frames[before:]
                    ),
                )
            return seen.frames[before:], seen.texts[before:]

        return self._run(scenario())

    def _expect_error(self, code, payload, **kwargs):
        frames, texts = self._exchange(payload, **kwargs)
        refusals = [f for f in frames if self._is_refusal(f)]
        self.assertEqual(
            refusals,
            [{"v": 2, "type": "error", "code": code, "message": ERROR_TEXT[code]}],
            frames,
        )
        self.assertTrue(all(f.get("v") == 2 for f in frames), frames)
        return frames

    # --- T1 typing ----------------------------------------------------

    def test_t1_typing_arrives_typed_on_v2(self):
        async def scenario():
            comm = await self._open()
            await comm.send_json_to({"command": "typing", "from": "v2-owner"})
            return await self._collect(
                comm, lambda s: bool(self._of(s, "typing")),
            )

        seen = self._run(scenario())
        self.assertEqual(
            self._of(seen, "typing"),
            [{"v": 2, "type": "typing", "from": "v2-owner"}],
        )

    # --- T2 presence --------------------------------------------------

    def test_t2a_the_connect_snapshot_is_typed_on_v2(self):
        async def scenario():
            comm = await self._open()
            return comm._seen

        seen = self._run(scenario())
        snapshots = self._of(seen, "presence_snapshot")
        self.assertEqual(len(snapshots), 1, seen.frames)
        self.assertEqual(snapshots[0].get("v"), 2)
        self.assertEqual(snapshots[0].get("type"), "presence_snapshot")
        self.assertNotIn("command", snapshots[0])
        self.assertIn("v2-owner", {e["user"] for e in snapshots[0]["presence"]})

    def test_t2b_a_tick_snapshot_is_typed_on_v2(self):
        async def scenario():
            team = await sync_to_async(self._team_room)()
            owner = await self._open(room=team)
            await self._open(user=self.other, room=team)

            def both_online(seen):
                for frame in self._of(seen, "presence_snapshot"):
                    online = {
                        e["user"] for e in frame["presence"]
                        if e["status"] == "online"
                    }
                    if {"v2-owner", "v2-other"} <= online:
                        return True
                return False

            return await self._collect(owner, both_online)

        seen = self._run(scenario())
        ticks = [
            f for f in self._of(seen, "presence_snapshot")
            if {"v2-owner", "v2-other"} <= {
                e["user"] for e in f["presence"] if e["status"] == "online"
            }
        ]
        self.assertTrue(ticks, seen.frames)
        for frame in ticks:
            self.assertEqual(frame.get("v"), 2, frame)
            self.assertEqual(frame.get("type"), "presence_snapshot", frame)
            self.assertNotIn("command", frame)

    def test_t2c_a_presence_update_is_typed_on_v2(self):
        async def scenario():
            team = await sync_to_async(self._team_room)()
            owner = await self._open(room=team)
            await self._open(user=self.other, room=team)
            return await self._collect(
                owner, lambda s: any(
                    f.get("user") == "v2-other" for f in self._of(s, "presence")
                ),
            )

        seen = self._run(scenario())
        updates = [
            f for f in self._of(seen, "presence") if f.get("user") == "v2-other"
        ]
        self.assertEqual(len(updates), 1, seen.frames)
        frame = updates[0]
        self.assertEqual(frame.get("v"), 2)
        self.assertEqual(frame.get("type"), "presence")
        self.assertNotIn("command", frame)
        self.assertEqual(
            {k: frame[k] for k in ("user", "status", "kind")},
            {"user": "v2-other", "status": "online", "kind": "human"},
        )

    # --- T3 quotas and voice ------------------------------------------

    def test_t3a_user_quotas_arrive_typed_on_v2(self):
        async def scenario():
            comm = await self._open()
            await comm.send_json_to({"command": "get_quotas"})
            return await self._collect(
                comm, lambda s: bool(self._of(s, "user_quotas")),
            )

        seen = self._run(scenario())
        frames = self._of(seen, "user_quotas")
        self.assertEqual(len(frames), 1, seen.frames)
        self.assertEqual(set(frames[0]), {"v", "type", "quotas"})
        self.assertEqual(frames[0].get("v"), 2)
        self.assertEqual(frames[0].get("type"), "user_quotas")

    def _group_event(self, event, name):
        async def scenario():
            comm = await self._open()
            await get_channel_layer().group_send(f"chat_{self.room.id}", event)
            return await self._collect(
                comm, lambda s: bool(self._of(s, name)),
            )

        return self._of(self._run(scenario()), name)

    def test_t3b_ai_voice_ready_arrives_typed_on_v2(self):
        frames = self._group_event({
            "type": "ai_voice_ready", "message_id": 7, "audio_url": "/media/a.mp3",
        }, "ai_voice_ready")
        self.assertEqual(frames, [{
            "v": 2, "type": "ai_voice_ready", "message_id": 7,
            "audio_url": "/media/a.mp3",
        }])

    def test_t3c_voice_transcription_ready_arrives_typed_on_v2(self):
        frames = self._group_event({
            "type": "voice_transcription_ready", "message_id": 8,
            "transcript": "hello there",
        }, "voice_transcription_ready")
        self.assertEqual(frames, [{
            "v": 2, "type": "voice_transcription_ready", "message_id": 8,
            "transcript": "hello there",
        }])

    # --- T4 reload ----------------------------------------------------

    def _reload(self, *, v2):
        """Run a turn, add a turn notice and a no-turn reminder, then reload."""
        self.llm.queue({
            "content": [{"type": "text", "text": "Hi there."}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 10, "output_tokens": 5},
        })

        async def scenario():
            comm = await self._open(v2=v2)
            await self._send(comm, "@kazi hello")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="completed").exists(),
            ))
            await self.runner.drain(timeout=15)
            turn = await sync_to_async(lambda: Turn.objects.get())()

            def add_rows():
                persist_kazi_message(
                    self.room, content="turn notice", origin=ORIGIN_TURN_NOTICE,
                    turn=turn, broadcast=False,
                )
                persist_kazi_message(
                    self.room, content="a reminder", origin=ORIGIN_REMINDER,
                    broadcast=False,
                )

            await sync_to_async(add_rows)()
            before = len(comm._seen.frames)
            await comm.send_json_to({
                "command": "fetch_messages", "chatid": str(self.room.id),
            })
            seen = await self._collect(
                comm, lambda s: self._arrived(s, "messages", before),
            )
            return turn, seen.frames[before:]

        turn, frames = self._run(scenario())
        replies = [f for f in frames if (f.get("type") or f.get("command")) == "messages"]
        self.assertEqual(len(replies), 1, frames)
        return turn, replies[0]

    def test_t4a_a_messages_reply_is_typed_on_v2(self):
        _turn, reply = self._reload(v2=True)
        self.assertEqual(reply.get("v"), 2)
        self.assertEqual(reply.get("type"), "messages")
        self.assertNotIn("command", reply)
        self.assertEqual(
            set(reply), {"v", "type", "messages", "has_more", "oldest_id"},
        )

    def test_t4b_each_reloaded_message_carries_its_turns_id_on_v2(self):
        turn, reply = self._reload(v2=True)
        by_content = {m["content"]: m.get("turn_id", "<missing>") for m in reply["messages"]}
        self.assertEqual(by_content, {
            "@kazi hello": str(turn.pk),
            "Hi there.": str(turn.pk),
            "turn notice": str(turn.pk),
            "a reminder": None,
            WELCOME: None,
        })

    def test_t4c_a_v1_reload_keeps_exactly_the_v1_message_keys(self):
        _turn, reply = self._reload(v2=False)
        self.assertEqual(reply["command"], "messages")
        self.assertNotIn("v", reply)
        for message in reply["messages"]:
            self.assertEqual(
                list(message),
                ["id", "member", "content", "timestamp", "parent_id"],
            )

    # --- T5, T6: receive ------------------------------------------------

    def test_t5_an_unexpected_receive_error_is_server_error_without_its_text(self):
        async def scenario():
            inner = channel_layers["default"]
            gated = GatedLayer(inner).gate(mode="raise")
            gated.error = RuntimeError(SECRET)
            previous = channel_layers.set("default", gated)

            def restore():
                if previous is None:
                    channel_layers.backends.pop("default", None)
                else:
                    channel_layers.set("default", previous)

            self.addCleanup(restore)
            comm = await self._open()
            before = len(comm._seen.frames)
            await comm.send_json_to({"command": "typing", "from": "v2-owner"})
            seen = await self._collect(
                comm, lambda s: any(
                    self._is_refusal(f) for f in s.frames[before:]
                ),
            )
            return seen.texts[before:], seen.frames[before:]

        texts, frames = self._run(scenario())
        self.assertEqual(frames, [{
            "v": 2, "type": "error", "code": "server_error",
            "message": ERROR_TEXT["server_error"],
        }])
        self.assertFalse(any(SECRET in text for text in texts), texts)

    def test_t6_an_unknown_command_is_unknown_command_without_the_clients_text(self):
        frames, texts = self._exchange({"command": "SECRET-CMD-5521"})
        self.assertEqual(frames, [{
            "v": 2, "type": "error", "code": "unknown_command",
            "message": ERROR_TEXT["unknown_command"],
        }])
        self.assertFalse(any("SECRET-CMD-5521" in text for text in texts), texts)

    def test_t7_fetch_failed(self):
        self._expect_error("fetch_failed", {"command": "fetch_messages"})

    def test_t7_fetch_messages_invalid_room(self):
        frames = self._expect_error(
            "invalid_room", {"command": "fetch_messages", "chatid": "999999"},
        )
        self.assertEqual([f for f in frames if f.get("type") == "messages"], [], frames)

    # --- T7: refusal sites, one test each ---------------------------------

    def _drop_user(self):
        from django.contrib.auth import get_user_model

        get_user_model().objects.filter(pk=self.user.pk).delete()

    def _drop_user_and_id(self):
        pk = self.user.pk
        self._drop_user()
        self.user.id = None
        self.addCleanup(setattr, self.user, "id", pk)

    def _drop_member(self):
        Member.objects.filter(User_id=self.user.pk).delete()

    def _leave_room(self):
        self.room.participants.remove(self.member)

    def _drop_room(self):
        Chatroom.objects.filter(pk=self.room.pk).delete()

    def _mute(self):
        UserModerationStatus.objects.create(
            user=self.user, room=self.room, is_muted=True,
        )

    def _exhaust_rate_limit(self):
        now = timezone.now()
        for offset in (0, 60):
            stamp = (now + timedelta(seconds=offset)).strftime(
                "%Y-%m-%d-%H-%M",
            )
            cache.set(f"rate_limit:{self.user.pk}:{stamp}", 30, 120)

    @staticmethod
    def _encrypt_fails():
        return patch(
            "chatbot.consumers.AESGCM.encrypt", side_effect=ValueError("boom"),
        )

    def _with_storage(self, *extra, save_error=None):
        patcher = patch("chatbot.consumers.default_storage")

        class _Entered:
            def __enter__(inner):
                storage = patcher.start()
                if save_error is not None:
                    storage.save.side_effect = save_error
                else:
                    storage.save.return_value = "chat_uploads/x.bin"
                storage.url.return_value = "/media/x.bin"
                return storage

            def __exit__(inner, *exc):
                patcher.stop()

        return [_Entered(), *extra]

    # new_message
    def test_t7_new_message_invalid_sender(self):
        self._expect_error(
            "invalid_sender", self._new_message("hi", **{"from": "mallory"}),
        )

    def test_t7_new_message_user_not_found(self):
        self._expect_error(
            "user_not_found", self._new_message("hi"),
            setup=self._drop_user_and_id,
        )

    def test_t7_new_message_invalid_room(self):
        self._expect_error(
            "invalid_room", self._new_message("hi", chatid="999999"),
        )

    def test_t7_new_message_muted(self):
        self._expect_error("muted", self._new_message("hi"), setup=self._mute)

    def test_t7_new_message_rate_limited(self):
        self._expect_error(
            "rate_limited", self._new_message("hi"),
            setup=self._exhaust_rate_limit,
        )

    def test_t7_new_message_not_member(self):
        self._expect_error(
            "not_member", self._new_message("hi"), setup=self._drop_member,
        )

    def test_t7_new_message_invalid_content(self):
        self._expect_error("invalid_content", self._new_message("   "))

    def test_t7_new_message_encryption_failed(self):
        self._expect_error(
            "encryption_failed", self._new_message("hi"),
            patches=[self._encrypt_fails()],
        )

    def test_t7_new_message_room_not_found(self):
        self._expect_error(
            "room_not_found", self._new_message("hi"), setup=self._drop_room,
        )

    def test_t7_new_message_not_authorized(self):
        self._expect_error(
            "not_authorized", self._new_message("hi"), setup=self._leave_room,
        )

    def test_t7_new_message_server_error(self):
        frames = self._expect_error(
            "server_error", self._new_message("hi"),
            patches=[patch.object(
                UserModerationStatus.objects, "get",
                side_effect=RuntimeError(SECRET),
            )],
        )
        self.assertNotIn(SECRET, json.dumps(frames))

    # file_message
    def test_t7_file_message_invalid_sender(self):
        self._expect_error(
            "invalid_sender", self._file(**{"from": "mallory"}),
        )

    def test_t7_file_message_user_not_found(self):
        self._expect_error(
            "user_not_found", self._file(), setup=self._drop_user,
        )

    def test_t7_file_message_invalid_room(self):
        self._expect_error("invalid_room", self._file(chatid="999999"))

    def test_t7_file_message_rate_limited(self):
        self._expect_error(
            "rate_limited", self._file(), setup=self._exhaust_rate_limit,
        )

    def test_t7_file_message_invalid_file_data(self):
        self._expect_error("invalid_file", self._file(data=""))

    def test_t7_file_message_invalid_file_encoding(self):
        self._expect_error("invalid_file", self._file(data="A"))

    def test_t7_file_message_unsupported_file_type(self):
        self._expect_error("unsupported_file_type", self._file(name="a.exe"))

    def test_t7_file_message_file_too_large(self):
        self._expect_error(
            "file_too_large",
            self._file(data=_b64(b"0" * (5 * 1024 * 1024 + 1))),
        )

    def test_t7_file_message_not_member(self):
        self._expect_error(
            "not_member", self._file(), setup=self._drop_member,
        )

    def test_t7_file_message_not_authorized(self):
        self._expect_error(
            "not_authorized", self._file(), setup=self._leave_room,
        )

    def test_t7_file_message_encryption_failed(self):
        self._expect_error(
            "encryption_failed", self._file(),
            patches=self._with_storage(self._encrypt_fails()),
        )

    def test_t7_file_message_server_error(self):
        frames = self._expect_error(
            "server_error", self._file(),
            patches=self._with_storage(save_error=RuntimeError(SECRET)),
        )
        self.assertNotIn(SECRET, json.dumps(frames))

    # voice_message
    def test_t7_voice_message_invalid_sender(self):
        self._expect_error(
            "invalid_sender", self._voice(**{"from": "mallory"}),
        )

    def test_t7_voice_message_invalid_room(self):
        self._expect_error("invalid_room", self._voice(chatid="999999"))

    def test_t7_voice_message_rate_limited(self):
        self._expect_error(
            "rate_limited", self._voice(), setup=self._exhaust_rate_limit,
        )

    def test_t7_voice_message_invalid_audio_format(self):
        self._expect_error("invalid_audio", self._voice(name="a.txt"))

    def test_t7_voice_message_invalid_audio_encoding(self):
        self._expect_error("invalid_audio", self._voice(data="A"))

    def test_t7_voice_message_audio_too_large(self):
        self._expect_error(
            "audio_too_large",
            self._voice(data=_b64(b"0" * (10 * 1024 * 1024 + 1))),
        )

    def test_t7_voice_message_not_authorized(self):
        self._expect_error(
            "not_authorized", self._voice(), setup=self._leave_room,
        )

    def test_t7_voice_message_encryption_failed(self):
        self._expect_error(
            "encryption_failed", self._voice(),
            patches=self._with_storage(self._encrypt_fails()),
        )

    def test_t7_voice_message_server_error(self):
        frames = self._expect_error(
            "server_error", self._voice(),
            patches=self._with_storage(save_error=RuntimeError(SECRET)),
        )
        self.assertNotIn(SECRET, json.dumps(frames))

    # --- interim frames 2b-2 replaces ---------------------------------------

    def test_the_senders_own_echo_is_one_message_created_on_v2(self):
        async def scenario():
            team = await sync_to_async(self._team_room)()
            comm = await self._open(room=team)
            await comm.send_json_to({
                "command": "new_message", "from": self.user.username,
                "message": "hi team", "chatid": str(team.id),
            })
            return await self._collect(
                comm, lambda s: bool(self._of(s, "message.created")),
            )

        seen = self._run(scenario())
        echoes = self._of(seen, "message.created")
        self.assertEqual(len(echoes), 1, seen.frames)
        self.assertEqual(echoes[0].get("v"), 2)
        self.assertEqual(echoes[0].get("type"), "message.created")
        self.assertNotIn("command", echoes[0])
        self.assertEqual(echoes[0]["message"]["content"], "hi team")
        self.assertEqual(self._of(seen, "new_message"), [], seen.frames)

    def test_a_saved_kazi_message_is_typed_on_v2(self):
        # A v1-only saved event (an in-turn door caller's shape) still passes through typed.
        async def scenario():
            comm = await self._open()
            await get_channel_layer().group_send(f"chat_{self.room.id}", {
                "type": "ai_message_saved",
                "message": {
                    "id": 1, "member": "kazi", "content": "a reminder",
                    "timestamp": "2026-12-04T00:00:00+00:00", "parent_id": None,
                },
            })
            return await self._collect(
                comm, lambda s: bool(self._of(s, "ai_message_saved")),
            )

        seen = self._run(scenario())
        saved = self._of(seen, "ai_message_saved")
        self.assertEqual(len(saved), 1, seen.frames)
        self.assertEqual(saved[0].get("v"), 2)
        self.assertEqual(saved[0].get("type"), "ai_message_saved")
        self.assertEqual(saved[0]["message"]["content"], "a reminder")

    def test_a_reminder_is_message_created_on_v2(self):
        async def scenario():
            comm = await self._open()
            await sync_to_async(persist_kazi_message)(
                self.room, content="a reminder", origin=ORIGIN_REMINDER,
            )
            return await self._collect(
                comm, lambda s: bool(self._of(s, "message.created")),
            )

        seen = self._run(scenario())
        created = self._of(seen, "message.created")
        self.assertEqual(len(created), 1, seen.frames)
        self.assertEqual(created[0].get("v"), 2)
        self.assertNotIn("command", created[0])
        self.assertEqual(created[0]["message"]["content"], "a reminder")
        self.assertIsNone(created[0]["message"]["turn_id"])
        self.assertEqual(self._of(seen, "ai_message_saved"), [], seen.frames)

    # --- T8, T9: one scripted session ---------------------------------------

    def _script(self, *, v2):
        """connect, typing, quotas, fetch, unknown, refusal, turn, reminder, echo."""
        async def scenario():
            comm = await self._open(v2=v2)
            seen = comm._seen
            room = str(self.room.id)

            async def step(payload, name):
                before = len(seen.frames)
                await comm.send_json_to(payload)
                await self._collect(
                    comm, lambda s: any(
                        (f.get("type") or f.get("command")) == name
                        for f in s.frames[before:]
                    ),
                )

            await step({"command": "typing", "from": self.user.username}, "typing")
            await step({"command": "get_quotas"}, "user_quotas")
            await step({"command": "fetch_messages", "chatid": room}, "messages")
            await step({"command": "bogus"}, "error" if v2 else None)
            await step(
                self._new_message("x", **{"from": "mallory"}),
                "error" if v2 else None,
            )
            echo_name = "message.created" if v2 else "new_message"
            await step(self._new_message("@kazi hello"), echo_name)
            self.assertTrue(any(
                (f.get("type") or f.get("command")) == echo_name
                and f["message"]["content"] == "@kazi hello"
                for f in seen.frames
            ), seen.frames)
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="completed").exists(),
            ))
            await self.runner.drain(timeout=15)
            await sync_to_async(persist_kazi_message)(
                self.room, content="a reminder", origin=ORIGIN_REMINDER,
            )
            await self._collect(
                comm, lambda s: any(
                    isinstance(f.get("message"), dict)
                    and f["message"].get("content") == "a reminder"
                    for f in s.frames
                ),
            )
            return seen

        return self._run(scenario())

    def test_t8_no_v2_frame_in_a_whole_session_lacks_v(self):
        seen = self._script(v2=True)
        untyped = [f for f in seen.frames if f.get("v") != 2]
        self.assertEqual(untyped, [])
        kinds = {f.get("type") for f in seen.frames}
        self.assertGreaterEqual(kinds, {
            "session.ready", "presence_snapshot", "typing", "user_quotas",
            "messages", "error", "message.created", "turn.started",
            "turn.completed", "ai_message_saved",
        })
        self.assertNotIn("new_message", kinds)
        self.assertEqual(
            sorted(f["code"] for f in seen.frames if f.get("type") == "error"),
            ["invalid_sender", "unknown_command"],
        )

    @staticmethod
    def _shape(frame):
        """Volatile values replaced; key order and every other byte kept."""
        shaped = normalise(frame)
        if "oldest_id" in shaped:
            shaped["oldest_id"] = "<id>"
        if shaped.get("command") == "user_quotas":
            shaped["quotas"] = "<quotas>"
        return json.dumps(shaped)

    def test_t9_a_v1_session_is_byte_identical(self):
        with patch("chatbot.consumers.agent_status", return_value="offline"):
            seen = self._script(v2=False)
        self.assertFalse(any('"v": 2' in text for text in seen.texts))
        self.assertEqual(
            [self._shape(f) for f in seen.frames],
            [json.dumps(f) for f in self._expected_v1_session()],
        )

    def test_the_online_list_is_by_id_whatever_order_the_rows_are_stored_in(self):
        self.assertLess(self.member.id, self.other_member.id)
        self.room.participants.clear()
        for member in (self.other_member, self.member):
            self.room.participants.add(member)
        self.member.save()  # Postgres stores a changed row behind the others
        # Without an order the database may pick any; have it pick the one that is not by id.
        other_way, back = {
            "sqlite": (["PRAGMA reverse_unordered_selects = ON"], ["PRAGMA reverse_unordered_selects = OFF"]),
            "postgresql": (["SET enable_indexscan = off", "SET enable_indexonlyscan = off"],
                           ["RESET enable_indexscan", "RESET enable_indexonlyscan"]),
        }[connection.vendor]

        def tell(statements):
            with connection.cursor() as cursor:
                for statement in statements:
                    cursor.execute(statement)
        self.addCleanup(tell, back)
        tell(other_way)

        seen = []
        with patch("chatbot.stream_v2_testkit._is_presence", side_effect=lambda frame: seen.append(frame) or _is_presence(frame)):
            self._run(self._connect())
        [snapshot] = [frame for frame in seen if frame.get("command") == "presence_snapshot"]
        self.assertEqual([entry["user"] for entry in snapshot["presence"]],
                         [self.member.User.username, self.other_member.User.username])

    def _expected_v1_session(self):
        user = self.user.username

        def step(phase, state, message):
            return {"command": "orchestration_step", "event": {
                "step_id": "<id>", "phase": phase, "state": state,
                "message": message, "timestamp": "<timestamp>",
            }}

        def saved(content):
            return {"command": "ai_message_saved", "message": {
                "id": "<id>", "member": "kazi", "content": content,
                "timestamp": "<timestamp>", "parent_id": None,
            }}

        return [
            {"command": "presence_snapshot", "presence": [
                {"user": user, "status": "online", "last_seen": None, "kind": "human"},
                {"user": "kazi", "status": "offline", "last_seen": None, "kind": "agent"},
            ]},
            {"command": "presence", "user": user, "status": "online",
             "kind": "human", "last_seen": "<timestamp>+00:00"},
            {"command": "typing", "from": user},
            {"command": "user_quotas", "quotas": "<quotas>"},
            {"command": "messages", "messages": [{
                "id": "<id>", "member": "kazi",
                "content": WELCOME,
                "timestamp": "<timestamp>", "parent_id": None,
            }], "has_more": False, "oldest_id": "<id>"},
            {"member": "system", "content": "Unknown command: bogus",
             "timestamp": "<timestamp>"},
            {"member": "security system", "content": "Invalid sender.",
             "timestamp": "<timestamp>"},
            {"command": "new_message", "message": {
                "id": "<id>", "member": user, "content": "@kazi hello",
                "timestamp": "<timestamp>", "parent_id": None,
            }},
            step("planning", "started", "Thinking\u2026"),
            step("thinking", "started", "Reasoning\u2026"),
            {"command": "ai_stream", "chunk": "ok", "is_final": False},
            step("done", "completed", "Request complete."),
            {"command": "ai_stream", "chunk": "", "is_final": True},
            saved("ok"),
            saved("a reminder"),
        ]

    # --- T10: queries -----------------------------------------------------

    def _fetch_query_count(self, *, v2):
        counted = {"n": 0, "on": False}
        real = CursorWrapper.execute

        def counting(this, sql, params=None):
            if counted["on"]:
                counted["n"] += 1
            return real(this, sql, params)

        async def scenario():
            comm = await self._open(v2=v2)
            await self._send(comm, "@kazi hi")
            self.assertTrue(await self._wait_for(
                lambda: Turn.objects.filter(state="completed").exists(),
            ))
            await self.runner.drain(timeout=15)
            await self._collect(
                comm, lambda s: bool(self._of(s, "ai_message_saved")),
            )
            before = len(comm._seen.frames)
            counted["on"] = True
            await comm.send_json_to({
                "command": "fetch_messages", "chatid": str(self.room.id),
            })
            seen = await self._collect(
                comm, lambda s: any(
                    (f.get("type") or f.get("command")) == "messages"
                    for f in s.frames[before:]
                ),
            )
            self.assertTrue(await self._wait_for(
                lambda: RoomReadState.objects.filter(user=self.user).exists(),
            ))
            counted["on"] = False
            return [
                f for f in seen.frames[before:]
                if (f.get("type") or f.get("command")) == "messages"
            ][0]

        with patch.object(CursorWrapper, "execute", counting):
            reply = self._run(scenario())
        return counted["n"], reply

    def test_t10_a_v2_reload_costs_the_same_queries_as_v1(self):
        # No presence task: a beat's cold membership check cannot enter the window.
        with patch(
            "chatbot.consumers.ChatConsumer._presence_loop",
            new=AsyncMock(return_value=None),
        ):
            v1_count, _v1_reply = self._fetch_query_count(v2=False)
            Message.objects.all().delete()
            Turn.objects.all().delete()
            RoomReadState.objects.all().delete()
            cache.clear()
            v2_count, v2_reply = self._fetch_query_count(v2=True)
        self.assertTrue(
            all("turn_id" in m for m in v2_reply["messages"]), v2_reply,
        )
        self.assertEqual(v2_count, v1_count)
        if connection.vendor == "sqlite":
            self.assertEqual(v2_count, FETCH_QUERIES_SQLITE)

    # --- the one wrap fails closed ------------------------------------------

    def _bare_consumer(self):
        from unittest.mock import AsyncMock

        from chatbot.consumers import ChatConsumer

        consumer = ChatConsumer()
        consumer.stream_protocol = 2
        consumer.send = AsyncMock()
        return consumer

    def test_an_untyped_frame_on_v2_fails_closed_as_server_error(self):
        consumer = self._bare_consumer()
        self._run(consumer.send_message({"member": "system", "content": SECRET}))
        text = consumer.send.await_args.kwargs["text_data"]
        self.assertEqual(json.loads(text), {
            "v": 2, "type": "error", "code": "server_error",
            "message": ERROR_TEXT["server_error"],
        })
        self.assertNotIn(SECRET, text)

    def test_an_unknown_error_code_is_server_error_with_fixed_text(self):
        consumer = self._bare_consumer()
        self._run(consumer._send_v2_error("SECRET-CODE-1", "turn-1"))
        text = consumer.send.await_args.kwargs["text_data"]
        self.assertEqual(json.loads(text), {
            "v": 2, "type": "error", "code": "server_error",
            "message": ERROR_TEXT["server_error"], "turn_id": "turn-1",
        })

    def test_an_unknown_error_code_is_logged_without_client_input(self):
        consumer = self._bare_consumer()
        with self.assertLogs("chatbot.consumers", level="WARNING") as logs:
            self._run(consumer._send_v2_error("SECRET-CODE-1", "client-turn-SECRET-7"))
        self.assertIn("SECRET-CODE-1", "\n".join(logs.output))
        self.assertNotIn("client-turn-SECRET-7", "\n".join(logs.output))

    def test_a_refused_cancel_carries_its_fixed_text_on_v2(self):
        async def scenario():
            comm = await self._open()
            before = len(comm._seen.frames)
            await comm.send_json_to({"type": "turn.cancel", "turn_id": "x"})
            seen = await self._collect(
                comm, lambda s: self._arrived(s, "error", before),
            )
            return seen.frames[before:]

        self.assertEqual(self._run(scenario()), [{
            "v": 2, "type": "error", "code": "cancel_denied",
            "message": "That turn cannot be cancelled.",
        }])

    def test_a_cancel_of_an_ended_turn_carries_its_fixed_text_on_v2(self):
        turn = self._create_turn("completed")

        async def scenario():
            comm = await self._open()
            before = len(comm._seen.frames)
            await comm.send_json_to({"type": "turn.cancel", "turn_id": str(turn.pk)})
            seen = await self._collect(
                comm, lambda s: self._arrived(s, "error", before),
            )
            return seen.frames[before:]

        self.assertEqual(self._run(scenario()), [{
            "v": 2, "type": "error", "code": "turn_ended",
            "message": "That turn has already ended.", "turn_id": str(turn.pk),
        }])

    # --- the test kit skips v2 presence like v1 presence --------------------

    def test_the_kit_skips_typed_presence_when_it_waits_for_ready(self):
        async def connected():
            comm, _ = await self._connect(subprotocols=["kazi.v2"])
            return comm._v2_initial

        initial = self._run(connected())
        self.assertEqual([f.get("type") for f in initial], ["session.ready"])

        class _Comm:
            """Frames queued as a socket would, presence ahead of the ready frame."""

            def __init__(self):
                self.output_queue = asyncio.Queue()
                for frame in (
                    {"v": 2, "type": "presence_snapshot", "presence": []},
                    {"v": 2, "type": "session.ready", "protocol": 2},
                ):
                    self.output_queue.put_nowait(frame)

            async def receive_nothing(self, timeout=0):
                await asyncio.sleep(0)

            async def receive_json_from(self, timeout=1):
                return await self.output_queue.get()

        async def stubbed():
            before_ready = await self._wait_for_ready(_Comm(), want_ready=False)
            through_ready = await self._wait_for_ready(_Comm(), want_ready=True)
            return before_ready, through_ready

        before_ready, through_ready = self._run(stubbed())
        self.assertEqual(before_ready, [])
        self.assertEqual(
            [f.get("type") for f in through_ready], ["session.ready"],
        )

    def test_the_kit_skips_typed_presence_when_it_drains(self):
        async def scenario():
            comm, _ = await self._connect(subprotocols=["kazi.v2"])
            await get_channel_layer().group_send(f"chat_{self.room.id}", {
                "type": "presence_update", "user": "x", "status": "online",
                "kind": "human",
            })
            return await self._drain(comm)

        self.assertEqual(self._run(scenario()), [])

    def test_the_kit_skips_typed_presence_in_the_settle_pass(self):
        async def scenario():
            comm, _ = await self._connect(subprotocols=["kazi.v2"])
            layer = get_channel_layer()

            def done(frames):
                asyncio.ensure_future(layer.group_send(
                    f"chat_{self.room.id}", {
                        "type": "presence_update", "user": "x",
                        "status": "online", "kind": "human",
                    },
                ))
                return True

            return await self._drain(comm, done=done, quiet=0.2)

        self.assertEqual(self._run(scenario()), [])
