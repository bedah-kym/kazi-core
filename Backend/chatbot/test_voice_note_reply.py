"""#475: a voice note recorded in the chat is written down once, and answered like typed text."""
import base64
import os
import shutil
import tempfile
import threading
from types import SimpleNamespace
from unittest.mock import patch

from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model

from chatbot.history import decrypt_stored
from chatbot.kazi_messages import KAZI_USERNAME
from chatbot.models import Member, Message, UserModerationStatus
from chatbot.stream_v2_testkit import StreamV2TestCase, _response, _text, _tool
from orchestration.models import Turn

AUDIO = b"\x1aE\xdf\xa3 audio"


class _OpenAI:
    """Stands in for the openai module; ``said`` is the text it hears, or the error it raises."""

    def __init__(self, said):
        self.said, self.heard, self.wait = said, [], None

    def OpenAI(self, **_options):
        return SimpleNamespace(audio=SimpleNamespace(transcriptions=SimpleNamespace(create=self._create)))

    def _create(self, *, model, file):
        self.heard.append(file)
        if self.wait:
            self.wait.wait(20)
        if isinstance(self.said, Exception):
            raise self.said
        return SimpleNamespace(text=self.said)


class VoiceNoteReplyTests(StreamV2TestCase):
    def setUp(self):
        super().setUp()
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, True)
        self.enterContext(self.settings(MEDIA_ROOT=media))
        self.enterContext(patch.dict(os.environ, {"OPENAI_API_KEY": "fake-token"}))
        kazi, _ = get_user_model().objects.get_or_create(username=KAZI_USERNAME)
        self.room.participants.add(Member.objects.get_or_create(User=kazi)[0])
        self.room.chats.all().delete()  # the welcome message

    def _hears(self, said):
        ear = _OpenAI(said)
        self.enterContext(patch("chatbot.tasks._get_openai_module", return_value=ear))
        return ear

    async def _speak(self, comm, audio=AUDIO, name="voice_1.webm"):
        await comm.send_json_to({
            "command": "voice_message", "from": self.user.username, "chatid": str(self.room.id),
            "file_name": name, "file_data": base64.b64encode(audio).decode(),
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
        self._run(scenario())
        self.assertEqual(self._note().voice_transcript, "Transcription failed")
        self.assertIn("I couldn't turn your voice note into text", self._saved_by_kazi()[-1])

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

    def _after_an_approval_card(self, said, then=None):
        """Kazi waits for approval, a voice note says ``said``, then ``then`` is typed. Returns runs after each."""
        self.llm.queue(
            _response([_tool("c1", "send_email", {"to": "a@b.c", "body": "hi"})], stop_reason="tool_use"),
            _response([_text("Sent.")]),
        )
        self._hears(said)

        async def scenario():
            comm, _ = await self._connect()
            await self._send(comm, "send it")
            self.assertTrue(await self._wait_for(lambda: Turn.objects.filter(state="paused").exists()))
            await self.runner.drain(timeout=15)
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
        self.llm.queue(_response([_text("never")]))
        self._hears("continue")
        turn = Turn.objects.create(room=self.room, user=self.user, state="running", attempt=1)
        from orchestration import turns

        turns.pause_turn(
            str(turn.pk), turn.version, pause_kind="budget", tainted=False, budget=None,
            state_payload={"awaiting_budget": True, "token_budget": 10, "active_seconds": 0.0, "messages": []},  # nosec B105 - not a credential
        )
        self._one_note()
        turn.refresh_from_db()
        self.assertEqual((turn.state, self.llm.calls), ("paused", []))
        self.assertIn("a voice note can't approve", "\n".join(self._saved_by_kazi()))
