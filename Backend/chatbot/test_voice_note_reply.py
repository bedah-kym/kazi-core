"""#475: a voice note recorded in the chat is written down once, and answered like typed text."""
import asyncio
import base64
import json
import os
import re
import shutil
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import channels.layers
from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.utils import timezone

from chatbot import voice_notes
from chatbot.consumers import ChatConsumer
from chatbot.history import decrypt_stored
from chatbot.kazi_messages import KAZI_USERNAME
from chatbot.kazi_messages import encrypt_content_for_room
from chatbot.models import Member, Message, UserModerationStatus
from chatbot.stream_v2_testkit import StreamV2TestCase, _response, _text, _tool
from orchestration import coordinator, turns
from orchestration.models import Turn

AUDIO = b"\x1aE\xdf\xa3 audio"


class _OpenAI:
    """Stands in for the openai module; ``said`` is the text it hears, or the error it raises."""

    def __init__(self, said):
        self.said, self.heard, self.wait = said, [], None

    def OpenAI(self, **_options):
        return SimpleNamespace(audio=SimpleNamespace(transcriptions=SimpleNamespace(create=self._create)))

    def _create(self, *, model, file, prompt):
        self.heard.append(file)
        self.prompt = prompt
        if self.wait:
            self.wait.wait(20)
        if isinstance(self.said, Exception):
            raise self.said
        return SimpleNamespace(text=self.said)


class VoiceNoteCase(StreamV2TestCase):
    """A chat with Kazi, a recording to send in it, and an ear that hears what the test says."""
    def setUp(self):
        super().setUp()
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, True)
        self.enterContext(self.settings(MEDIA_ROOT=media))
        self.enterContext(patch.dict(os.environ, {"OPENAI_API_KEY": "fake-token"}))
        kazi, _ = get_user_model().objects.get_or_create(username=KAZI_USERNAME)
        self.room.participants.add(Member.objects.get_or_create(User=kazi)[0])
        self.room.chats.all().delete()  # the welcome message
        voice_notes._listening.clear()
        self.addCleanup(voice_notes._listening.clear)

    def _hears(self, said):
        ear = _OpenAI(said)
        self.enterContext(patch("chatbot.tasks._get_openai_module", return_value=ear))
        return ear

    async def _speak(self, comm, audio=AUDIO, name="voice_1.webm", user=None, **checked):
        await comm.send_json_to({
            "command": "voice_message", "from": (user or self.user).username, "chatid": str(self.room.id),
            "file_name": name, "file_data": base64.b64encode(audio).decode(), **checked,
        })

    async def _settle(self, comm, command="voice_transcription_ready"):
        """Everything the page got, up to the frame that says what became of the note, and the turn after it."""
        self.assertTrue(await self._wait_for_socket(comm, lambda frame: frame.get("command") == command))
        await self.runner.drain(timeout=15)
        return await self._drain(comm)

    def _note(self):
        return Message.objects.get(is_voice=True)

    def _saved_by_kazi(self):
        rows = self.room.chats.filter(member__User__username=KAZI_USERNAME).order_by("id")
        return [decrypt_stored(self.room, row)[0] for row in rows]

    def _one_note(self, **speak):
        async def scenario():
            comm, _ = await self._connect()
            await self._speak(comm, **speak)
            return await self._settle(comm)
        return self._run(scenario())

    def _transcripts(self, frames):
        return [(f["message_id"], f["transcript"]) for f in frames if f.get("command") == "voice_transcription_ready"]

    async def _ask_for_approval(self, comm, text="send it"):
        """An email waits for this person's approval. Returns the id on its card."""
        self.llm.queue(
            _response([_tool("c1", "send_email", {"to": "a@b.c", "body": "hi"})], stop_reason="tool_use"),
            _response([_text("Sent.")]),
        )
        await self._send(comm, text)
        self.assertTrue(await self._wait_for(lambda: Turn.objects.filter(state="paused").exists()))
        await self.runner.drain(timeout=15)
        card = "\n".join(await sync_to_async(self._saved_by_kazi)())
        return re.search(r"approval id (\w{8})", card)[1]


class VoiceNoteReplyTests(VoiceNoteCase):
    def test_a_voice_note_is_written_down_once_and_answered(self):
        ear = self._hears(" What is the weather? ")
        self.llm.queue(_response([_text("Sunny.")]))
        frames = self._one_note()
        note = self._note()
        self.assertEqual(ear.heard, [("voice_1.webm", AUDIO)])
        self.assertEqual(self._transcripts(frames), [(note.id, "What is the weather?")])
        self.assertEqual(decrypt_stored(self.room, note)[0], "What is the weather?")
        self.assertNotIn("weather", note.content)
        turn = Turn.objects.get()
        self.assertEqual((turn.state, turn.user, note.turn_id), ("completed", self.user, turn.id))
        self.assertEqual(self._saved_by_kazi(), ["Sunny."])
        [call] = self.llm.calls
        self.assertIn("What is the weather?", str(call["messages"][-1]))

    def test_in_a_room_with_more_people_kazi_answers_only_when_called(self):
        self.room.participants.add(self.other_member)
        for said in ("See you at noon.", "Kazi nyingi leo.", "Ask Kazi, he knows."):
            with self.subTest(said):
                self._hears(said)
                frames = self._one_note()
                self.assertEqual([text for _id, text in self._transcripts(frames)], [said])
                self.assertEqual((Turn.objects.count(), self.llm.calls), (0, []))
        for said in ("Kazi, are you there?", "Hey Kazi, are you there?", "ok kazi are you there?"):
            with self.subTest(said):
                Turn.objects.all().delete()
                self._hears(said)
                frames = self._one_note()
                self.assertEqual([text for _id, text in self._transcripts(frames)], ["@kazi are you there?"])
                self.assertEqual(Turn.objects.get().state, "completed")

    def test_a_note_that_cannot_be_written_down_says_so_and_runs_nothing(self):
        for said, words in (
            (RuntimeError("fake-token refused"), "I couldn't turn your voice note into text"),
            ("  ", "I couldn't hear any words"),
        ):
            with self.subTest(words):
                self.room.chats.all().delete()
                self._hears(said)
                frames = self._one_note()
                self.assertEqual(self._transcripts(frames), [(self._note().id, "Transcription failed")])
                [notice] = self._saved_by_kazi()
                self.assertIn(words, notice)
                self.assertNotIn("fake-token", str(frames))
                self.assertEqual(self._note().voice_transcript, "Transcription failed")
                self.assertEqual((Turn.objects.count(), self.llm.calls), (0, []))

    def test_without_a_key_kazi_says_it_cannot_listen(self):
        ear = self._hears("never asked")
        with patch.dict(os.environ, {"OPENAI_API_KEY": ""}):
            frames = self._one_note()
        self.assertEqual(ear.heard, [])
        self.assertEqual(self._transcripts(frames), [(self._note().id, "Transcription failed")])
        [notice] = self._saved_by_kazi()
        self.assertIn("OpenAI key", notice)

    def test_people_talking_to_each_other_get_no_notice_from_kazi(self):
        self.room.participants.add(self.other_member)
        self._hears(RuntimeError("down"))
        frames = self._one_note()
        self.assertEqual([text for _id, text in self._transcripts(frames)], ["Transcription failed"])
        self.assertEqual(self._saved_by_kazi(), [])

    def test_a_note_longer_than_a_typed_message_keeps_its_text_and_is_not_answered(self):
        self._hears("a" * 5001)
        frames = self._one_note()
        self.assertEqual([len(text) for _id, text in self._transcripts(frames)], [5001])
        [notice] = self._saved_by_kazi()
        self.assertIn("too long", notice)
        self.assertEqual(Turn.objects.count(), 0)

    def test_the_text_of_a_note_too_long_to_answer_is_moderated(self):
        self._hears("a" * 5001)
        with patch("chatbot.voice_notes._buffer_message_for_moderation", new_callable=AsyncMock) as moderate:
            self._one_note()
        moderate.assert_awaited_once_with(self.room, self.room.id, self._note().id)

    def test_openai_is_told_how_the_name_is_spelled(self):
        ear = self._hears("Hello")
        self.llm.queue(_response([_text("Hi.")]))
        self._one_note()
        self.assertEqual(ear.prompt, "Kazi")

    def test_a_person_muted_while_kazi_listens_gets_no_answer(self):
        ear = self._hears("What is the weather?")
        ear.wait = threading.Event()
        self.addCleanup(ear.wait.set)

        async def scenario():
            comm, _ = await self._connect()
            await self._speak(comm)
            self.assertTrue(await self._wait_for(lambda: ear.heard))
            await sync_to_async(UserModerationStatus.objects.create)(user=self.user, room=self.room, is_muted=True)
            ear.wait.set()
            await self.runner.drain(timeout=15)
        self._run(scenario())
        self.assertEqual((Turn.objects.count(), self.llm.calls), (0, []))

    def test_a_text_that_was_saved_stays_when_the_answer_cannot_start(self):
        self._hears("What is the weather?")
        with patch("chatbot.inbound.run_immediate_directives", side_effect=RuntimeError("down")):
            frames = self._one_note()
        self.assertEqual([text for _id, text in self._transcripts(frames)], ["What is the weather?"])
        [notice] = self._saved_by_kazi()
        self.assertIn("couldn't start on an answer", notice)

    def test_a_person_removed_while_kazi_listens_gets_no_answer(self):
        ear = self._hears("Kazi, what is the weather?")
        ear.wait = threading.Event()
        self.addCleanup(ear.wait.set)

        async def scenario():
            comm, _ = await self._connect()
            await self._speak(comm)
            self.assertTrue(await self._wait_for(lambda: ear.heard))
            await sync_to_async(self.room.participants.remove)(self.member)
            ear.wait.set()
            await self.runner.drain(timeout=15)
        self._run(scenario())
        self.assertEqual(decrypt_stored(self.room, self._note())[0], "@kazi what is the weather?")
        self.assertEqual((Turn.objects.count(), self.llm.calls), (0, []))

    def test_the_socket_is_free_and_a_restart_waits_while_kazi_listens(self):
        ear = self._hears("What is the weather?")
        ear.wait = threading.Event()
        self.addCleanup(ear.wait.set)

        async def scenario():
            comm, _ = await self._connect()
            await self._speak(comm)
            self.assertTrue(await self._wait_for(lambda: ear.heard))
            await self._send(comm, "typed meanwhile")
            self.assertTrue(await self._wait_for(lambda: Turn.objects.filter(state="completed").exists()))
            await self.runner.shutdown(grace_seconds=1)
            # Asked here: closing the test's loop would end a forgotten note too.
            note = await sync_to_async(self._note)()
            self.assertEqual(note.voice_transcript, "Transcription failed")
        self._run(scenario())
        self.assertIn("I couldn't turn your voice note into text", self._saved_by_kazi()[-1])

    def test_a_note_deleted_while_kazi_listens_is_not_mentioned_again(self):
        ear = self._hears("What is the weather?")
        ear.wait = threading.Event()
        self.addCleanup(ear.wait.set)

        async def scenario():
            comm, _ = await self._connect()
            await self._speak(comm)
            self.assertTrue(await self._wait_for(lambda: ear.heard))
            await sync_to_async(lambda: self._note().delete())()
            ear.wait.set()
            await self.runner.drain(timeout=15)
        self._run(scenario())
        self.assertEqual((Turn.objects.count(), self._saved_by_kazi()), (0, []))

    def test_slow_notes_leave_the_shared_threads_free(self):
        """Running turns keep their place, and a stop gets through, on those threads."""
        ear = self._hears("What is the weather?")
        ear.wait = threading.Event()
        self.addCleanup(ear.wait.set)

        async def scenario():
            asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
            comm, _ = await self._connect()
            await self._speak(comm)
            self.assertTrue(await self._wait_for(lambda: ear.heard))
            free = await asyncio.wait_for(asyncio.to_thread(lambda: "free"), timeout=3)
            ear.wait.set()
            await self.runner.drain(timeout=15)
            return free
        self.assertEqual(self._run(scenario()), "free")

    def test_one_person_cannot_send_a_pile_of_notes_to_be_paid_for(self):
        ear = self._hears("What is the weather?")
        ear.wait = threading.Event()
        self.addCleanup(ear.wait.set)

        async def scenario():
            comm, _ = await self._connect()
            for _ in range(3):
                await self._speak(comm)
            self.assertTrue(await self._wait_for(lambda: self._saved_by_kazi() and len(ear.heard) == 2))
            ear.wait.set()
            await self.runner.drain(timeout=15)
            await self._speak(comm)
            self.assertTrue(await self._wait_for(lambda: len(ear.heard) == 3))
            await self.runner.drain(timeout=15)
        self._run(scenario())
        self.assertEqual(sum("still listening" in said for said in self._saved_by_kazi()), 1)
        self.assertEqual(Message.objects.filter(is_voice=True, voice_transcript="Transcription failed").count(), 1)

    def test_text_stays_and_is_answered_when_the_page_cannot_be_told(self):
        self._hears("What is the weather?")
        self.llm.queue(_response([_text("Sunny.")]))

        async def scenario():
            comm, _ = await self._connect()
            real = channels.layers.InMemoryChannelLayer.group_send

            async def group_send(layer, group, message):
                if message["type"] == "voice_transcription_ready":
                    raise ConnectionError("redis down")
                await real(layer, group, message)
            with patch.object(channels.layers.InMemoryChannelLayer, "group_send", group_send):
                await self._speak(comm)
                self.assertTrue(await self._wait_for(lambda: Turn.objects.filter(state="completed").exists()))
                await self.runner.drain(timeout=15)
        self._run(scenario())
        self.assertEqual(decrypt_stored(self.room, self._note())[0], "What is the weather?")
        self.assertEqual((self._note().voice_transcript, self._saved_by_kazi()), ("Transcribing...", ["Sunny."]))

    def test_a_redis_that_hangs_holds_up_neither_the_answer_nor_the_database(self):
        self._hears("What is the weather?")
        self.llm.queue(_response([_text("Sunny.")]))

        async def scenario():
            comm, _ = await self._connect()
            real, let_go, asked = channels.layers.InMemoryChannelLayer.group_send, asyncio.Event(), []

            async def group_send(layer, group, message):
                if message["type"] == "voice_transcription_ready":
                    asked.append(message["transcript"])
                    # Without a limit this holds the thread the test needs too, so it ends by itself to fail there.
                    asyncio.get_running_loop().call_later(6, let_go.set)
                    await let_go.wait()
                await real(layer, group, message)
            with patch.object(channels.layers.InMemoryChannelLayer, "group_send", group_send), \
                    patch("chatbot.stream_protocol.TRANSPORT_SEND_SECONDS", 0.3):
                await self._speak(comm)
                answered = await self._wait_for(lambda: Turn.objects.filter(state="completed").exists(), timeout=15)
                held = not let_go.is_set()
                let_go.set()
                await self.runner.drain(timeout=15)
            return asked, answered, held
        self.assertEqual(self._run(scenario()), (["What is the weather?"], True, True))
        self.assertEqual(decrypt_stored(self.room, self._note())[0], "What is the weather?")
        self.assertEqual(self._saved_by_kazi(), ["Sunny."])

    def test_a_note_whose_sender_leaves_during_the_echo_is_still_answered(self):
        self._hears("What is the weather?")
        real = ChatConsumer.send
        for hello, checked in ((False, {}), (True, {}), (False, {"text": "What is the weather?"})):
            with self.subTest(v2=hello, **checked):
                self.room.chats.all().delete()
                self.llm.queue(_response([_text("Sunny.")]))
                refused = []

                async def send(consumer, text_data=None, **more):
                    if (json.loads(text_data).get("message") or {}).get("is_voice"):
                        refused.append(text_data)
                        raise OSError("client disconnected")  # as uvicorn does
                    await real(consumer, text_data=text_data, **more)

                async def scenario():
                    comm, _ = await self._connect(hello=hello)
                    with patch.object(ChatConsumer, "send", send):
                        await self._speak(comm, **checked)
                        self.assertTrue(await self._wait_for(lambda: "Sunny." in self._saved_by_kazi()))
                        await self.runner.drain(timeout=15)
                self._run(scenario())
                self.assertEqual(len(refused), 1)
                self.assertEqual(decrypt_stored(self.room, self._note())[0], "What is the weather?")

    def test_in_a_chat_with_kazi_the_words_stay_as_they_were_said(self):
        self._hears("Hey Kazi.")
        frames = self._one_note()
        self.assertEqual([text for _id, text in self._transcripts(frames)], ["Hey Kazi."])
        self.assertEqual(Turn.objects.get().state, "completed")

    def test_the_page_of_today_gets_the_text_as_a_typed_frame(self):
        self._hears("Hello")

        async def scenario():
            comm, _ = await self._connect(hello=True)
            await self._speak(comm)
            self.assertTrue(await self._wait_for_socket(comm, lambda f: f.get("type") == "turn.completed"))
            return await self._drain(comm)
        [frame] = [f for f in self._run(scenario()) if f.get("type") == "voice_transcription_ready"]
        self.assertEqual((frame["v"], frame["message_id"], frame["transcript"]), (2, self._note().id, "Hello"))

    def test_a_voice_note_is_the_same_after_a_reload(self):
        """#418: the page's history says it is a voice note, where its sound is and what was said."""
        self._hears("What is the weather?")
        self.llm.queue(_response([_text("Sunny.")]))
        self._one_note()
        note, spoken_reply = self._note(), self.room.chats.get(member__User__username=KAZI_USERNAME)
        Message.objects.filter(pk=spoken_reply.pk).update(has_ai_voice=True, audio_url="ai_speech/1/a.mp3")

        async def reload():
            comm, _ = await self._connect()
            await comm.send_json_to({"command": "fetch_messages", "chatid": str(self.room.id)})
            frames = await self._drain(comm, done=lambda got: any(f.get("command") == "messages" for f in got))
            return {m["id"]: m for f in frames if f.get("command") == "messages" for m in f["messages"]}

        def voice(message):
            return {key: message[key] for key in ("is_voice", "audio_url", "voice_transcript") if key in message}
        rows = self._run(reload())
        self.assertRegex(note.audio_url, rf"/voice/{self.room.id}/.+\.webm$")
        self.assertEqual(voice(rows[note.id]), {"is_voice": True, "audio_url": note.audio_url, "voice_transcript": "What is the weather?"})
        self.assertEqual((rows[spoken_reply.id]["content"], voice(rows[spoken_reply.id])), ("Sunny.", {}))
        encrypted = json.dumps(encrypt_content_for_room(self.room, "[Voice Message]"))
        for marker, minutes, want in (
            ("Transcribing...", 1, None), ("Transcribing...", 4, "Transcription failed"),
            ("Transcription failed", 1, "Transcription failed"),
        ):
            with self.subTest(marker=marker, minutes=minutes):
                Message.objects.filter(pk=note.pk).update(
                    content=encrypted, voice_transcript=marker, timestamp=timezone.now() - timedelta(minutes=minutes))
                self.assertEqual(voice(self._run(reload())[note.id]).get("voice_transcript"), want)

    def test_a_muted_person_cannot_send_one(self):
        ear = self._hears("Hello")
        UserModerationStatus.objects.create(user=self.user, room=self.room, is_muted=True)

        async def scenario():
            comm, _ = await self._connect()
            await self._speak(comm)
            return await self._drain(comm, done=lambda frames: any("muted" in str(f) for f in frames))
        self.assertIn("muted", str(self._run(scenario())))
        self.assertEqual((ear.heard, Message.objects.filter(is_voice=True).count()), ([], 0))

    def test_an_iphone_recording_is_named_for_what_it_is(self):
        """Safari records MP4, and the page calls every note .webm; OpenAI goes by the name."""
        ear = self._hears("Hello")
        self._one_note(audio=b"\x00\x00\x00\x1cftypiso5 audio")
        self.assertEqual([name for name, _audio in ear.heard], ["voice_1.mp4"])

    # --- a spoken yes is not consent ---------------------------------

    def _after_an_approval_card(self, said, then=None, by_id=False):
        """Kazi waits for approval, a voice note says ``said``, then ``then`` is typed. Returns runs after each."""
        ear = self._hears(said)

        async def scenario():
            comm, _ = await self._connect()
            short_id = await self._ask_for_approval(comm)
            if by_id:
                ear.said = f"Yes {short_id}"
            await self._speak(comm)
            await self._settle(comm)
            runs = [self.execute_tool.await_count]
            states = await sync_to_async(lambda: sorted(Turn.objects.values_list("state", flat=True)))()
            if then:
                await self._send(comm, then)
                await self._wait_for(lambda: not Turn.objects.filter(state="paused").exists())
                await self.runner.drain(timeout=15)
                runs.append(self.execute_tool.await_count)
            return runs, states
        return self._run(scenario())

    def test_a_spoken_yes_approves_nothing_and_a_typed_one_still_does(self):
        runs, states = self._after_an_approval_card("Yes.", then="yes")
        self.assertEqual((runs, states), ([0, 1], ["completed", "paused"]))
        said = "\n".join(self._saved_by_kazi())
        self.assertIn("a voice note can't approve", said)
        self.assertEqual(len(self.llm.calls), 2)

    def test_a_spoken_yes_with_the_right_id_approves_nothing(self):
        runs, states = self._after_an_approval_card("", by_id=True)
        self.assertEqual((runs, states), ([0], ["completed", "paused"]))
        self.assertIn("a voice note can't approve", "\n".join(self._saved_by_kazi()))

    def test_no_spoken_way_of_agreeing_approves(self):
        for said in ("Approve.", "OK, go ahead.", "Do it please", "Allow.", "Allow host example.com", "Yes, allow it."):
            with self.subTest(said), patch("orchestration.shell.host_grants.grant") as grant:
                Turn.objects.all().delete()
                self.room.chats.all().delete()
                runs, states = self._after_an_approval_card(said)
                self.assertEqual((runs, states.count("paused")), ([0], 1))
                grant.assert_not_called()
                self.llm._responses.clear()

    def test_a_yes_written_down_after_the_approval_ended_cannot_restart_it(self):
        """The approval was read while it waited; it ended while Kazi listened. Handing it over is refused."""
        for ending in ("expired", "completed", "cancelled"):
            with self.subTest(ending):
                Turn.objects.all().delete()

                async def scenario():
                    comm, _ = await self._connect()
                    await self._ask_for_approval(comm)
                self._run(scenario())
                self.llm._responses.clear()
                waiting = Turn.objects.get(state="paused")
                note = Message.objects.create(member=self.member, content="x", is_voice=True, timestamp=timezone.now())
                Turn.objects.filter(pk=waiting.pk).update(state=ending, version=waiting.version + 1)
                claimed = turns.claim_turn(room_id=self.room.id, user_id=self.user.id).turn
                with self.assertRaises(turns.PauseContinuationLost):
                    turns.continue_pause(claimed, waiting, message_id=note.id)
                self.assertEqual(Turn.objects.get(pk=waiting.pk).state, ending)
                self.assertEqual(self.execute_tool.await_count, 0)

    def test_another_member_cannot_answer_an_approval_by_voice(self):
        self.room.participants.add(self.other_member)
        other = self.other_member.User
        ear = self._hears("")

        async def scenario():
            comm, _ = await self._connect()
            short_id = await self._ask_for_approval(comm, "@kazi send it")
            self.assertIsNone(await turns.aget_paused_turn(self.room.id, other.id))
            theirs, _ = await self._connect(user=other)
            for said in ("Yes.", "Kazi, yes.", f"Kazi, yes {short_id}", "Kazi, allow host example.com"):
                ear.said = said
                await self._speak(theirs, user=other)
                await self._settle(theirs)
            before = (self.execute_tool.await_count, await sync_to_async(
                lambda: list(Turn.objects.filter(state="paused").values_list("user__username", flat=True)))(),
                [text for text in await sync_to_async(self._saved_by_kazi)() if "can't approve" in text])
            await self._send(comm, "@kazi yes")
            await self._wait_for(lambda: not Turn.objects.filter(state="paused").exists())
            await self.runner.drain(timeout=15)
            return before
        with patch("orchestration.shell.host_grants.grant") as grant:
            runs, waiting, told = self._run(scenario())
        # Only "allow host" gets the notice: a yes finds no approval of theirs to talk about.
        self.assertEqual((runs, waiting, len(told)), (0, [self.user.username], 1), told)
        grant.assert_not_called()
        self.assertEqual(self.execute_tool.await_count, 1)

    def test_a_message_that_is_gone_is_not_taken_for_a_typed_one(self):
        typed = Message.objects.create(member=self.member, content="x", timestamp=timezone.now())
        spoken = Message.objects.create(member=self.member, content="x", is_voice=True, timestamp=timezone.now())
        gone = spoken.id + 1000
        self.assertEqual([self._run(coordinator._is_voice_note(pk)) for pk in (typed.id, spoken.id, gone, None)],
                         [False, True, True, False])

    def test_a_spoken_autopilot_arms_nothing(self):
        with patch("orchestration.shell.autopilot.arm") as arm:
            runs, states = self._after_an_approval_card("autopilot")
        arm.assert_not_called()
        self.assertEqual((runs, states), ([0], ["completed", "paused"]))

    def test_a_spoken_no_still_cancels(self):
        runs, states = self._after_an_approval_card("No.")
        self.assertEqual(runs, [0])
        self.assertNotIn("paused", states)

    def test_a_spoken_host_approval_opens_nothing(self):
        self._hears("Allow host example.com")
        with patch("orchestration.shell.host_grants.grant") as grant:
            self._one_note()
        grant.assert_not_called()
        [said] = self._saved_by_kazi()
        self.assertIn("a voice note can't approve", said)
        self.assertEqual(self.llm.calls, [])

    def test_a_spoken_continue_does_not_spend_more_budget(self):
        for expired in (False, True):
            with self.subTest(expired=expired):
                Turn.objects.all().delete()
                self.room.chats.all().delete()
                self._continue_after_a_budget_pause(expired)

    def _continue_after_a_budget_pause(self, expired):
        self._hears("continue")
        turn = Turn.objects.create(room=self.room, user=self.user, state="running", attempt=1)
        turns.pause_turn(
            str(turn.pk), turn.version, pause_kind="budget", tainted=False, budget=None,
            state_payload={"awaiting_budget": True, "token_budget": 10, "active_seconds": 0.0, "messages": []},  # nosec B105 - not a credential
        )
        turn.refresh_from_db()
        if expired:
            turns.transition(str(turn.pk), turn.version, "expired", from_state="paused", end_reason="pause_expired")
        # The runner's own new turn hides an expired pause today (#457); this holds once it no longer does.
        with patch("orchestration.coordinator.has_expired_pause", AsyncMock(return_value=expired)):
            self._one_note()
        turn.refresh_from_db()
        self.assertEqual((turn.state, self.llm.calls), ("expired" if expired else "paused", []))
        self.assertIn("a voice note can't approve", "\n".join(self._saved_by_kazi()))
