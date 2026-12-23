"""#538: the words of a voice note checked before sending, and another try at a note that failed."""
import asyncio
import io
import os
import re
import threading
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from asgiref.sync import sync_to_async
from django.core.files.storage import default_storage
from django.urls import reverse
from django.utils import timezone

from chatbot import voice_notes
from chatbot.history import decrypt_stored, voice_fields
from chatbot.models import Chatroom, Message, UserModerationStatus
from chatbot.stream_v2_testkit import _response, _text
from chatbot.test_voice_note_reply import AUDIO, VoiceNoteCase
from orchestration.models import Turn


class CheckedWordsTests(VoiceNoteCase):
    """A note that is sent together with the words its sender read and corrected."""

    def _send_checked(self, text):
        async def scenario():
            comm, _ = await self._connect()
            await self._speak(comm, text=text)
            frames = await self._drain(comm, done=lambda frames: bool(frames))
            await self.runner.drain(timeout=15)
            return frames
        return self._run(scenario())

    def test_kazi_gets_the_corrected_words_and_nobody_listens_again(self):
        ear = self._hears("What is the feather in Kisumu?")
        self.llm.queue(_response([_text("Sunny.")]))

        async def scenario():
            comm, _ = await self._connect()
            await self._speak(comm, text="  What is the weather in Kisumu? ")
            [echo] = [f["message"] for f in await self._drain(comm, done=lambda got: any(
                f.get("command") == "new_message" for f in got)) if f.get("command") == "new_message"]
            await self.runner.drain(timeout=15)
            return echo
        echo = self._run(scenario())
        note = self._note()
        self.assertEqual((echo["id"], echo["is_voice"], echo["voice_transcript"]), (note.id, True, "What is the weather in Kisumu?"))
        self.assertEqual(ear.heard, [])
        self.assertEqual(decrypt_stored(self.room, note)[0], "What is the weather in Kisumu?")
        self.assertNotIn("weather", note.content)
        with default_storage.open(re.search(r"voice/.+$", note.audio_url)[0]) as sound:
            self.assertEqual(sound.read(), AUDIO)
        [call] = self.llm.calls
        self.assertIn("What is the weather in Kisumu?", str(call["messages"][-1]))
        self.assertEqual((Turn.objects.get().state, self._saved_by_kazi()), ("completed", ["Sunny."]))

    def test_words_that_a_typed_message_could_not_be_are_refused(self):
        ear = self._hears("never asked")
        for text in ("", "   ", "x" * 5001, 7, ["yes"]):
            with self.subTest(str(text)[:9]):
                self.assertEqual([frame.get("content") for frame in self._send_checked(text)], ["Invalid message content."])
                self.assertEqual((ear.heard, Message.objects.filter(is_voice=True).count(), self.llm.calls), ([], 0, []))

    def test_in_a_room_with_more_people_the_name_still_calls_kazi(self):
        self.room.participants.add(self.other_member)
        self._send_checked("See you at noon.")
        self.assertEqual((Turn.objects.count(), self.llm.calls), (0, []))
        Message.objects.filter(is_voice=True).delete()
        self._send_checked("Hey Kazi, are you there?")
        self.assertEqual(decrypt_stored(self.room, self._note())[0], "@kazi are you there?")
        self.assertEqual(Turn.objects.get().state, "completed")

    def test_a_yes_from_a_recording_approves_nothing_after_it_was_corrected(self):
        for text in ("yes", "Approve", "OK, go ahead", "allow host example.com"):
            with self.subTest(text), patch("orchestration.shell.host_grants.grant") as grant:
                Turn.objects.all().delete()
                self.room.chats.all().delete()

                async def scenario():
                    comm, _ = await self._connect()
                    await self._ask_for_approval(comm)
                    await self._speak(comm, text=text)
                    self.assertTrue(await self._wait_for(
                        lambda: any("a voice note can't approve" in said for said in self._saved_by_kazi())))
                    await self.runner.drain(timeout=15)
                self._run(scenario())
                self.assertEqual((self.execute_tool.await_count, Turn.objects.filter(state="paused").count()), (0, 1))
                grant.assert_not_called()
                self.llm._responses.clear()

    def test_a_checked_note_whose_answer_cannot_start_says_so(self):
        with patch("chatbot.voice_notes.answer_saved_message", side_effect=RuntimeError("down")):
            self._send_checked("What is the weather?")
        [notice] = self._saved_by_kazi()
        self.assertIn("couldn't start on an answer", notice)
        self.assertEqual(decrypt_stored(self.room, self._note())[0], "What is the weather?")

    def test_in_a_room_with_more_people_only_someone_who_called_kazi_is_told(self):
        self.room.participants.add(self.other_member)
        with patch("chatbot.voice_notes.answer_saved_message", side_effect=RuntimeError("down")):
            self._send_checked("See you at noon.")
            self.assertEqual(self._saved_by_kazi(), [])
            self._send_checked("Hey Kazi, what is the weather?")
        [notice] = self._saved_by_kazi()
        self.assertIn("couldn't start on an answer", notice)

    def test_a_restart_before_the_answer_starts_is_told(self):
        async def scenario():
            started = asyncio.Event()

            async def hang(*_args):
                started.set()
                await asyncio.Event().wait()
            with patch("chatbot.voice_notes.answer_saved_message", hang), \
                    patch.object(voice_notes, "get_turn_runner") as runner:
                comm, _ = await self._connect()
                await self._speak(comm, text="What is the weather?")
                self.assertTrue(await self._wait_for(lambda: runner.return_value.run_beside.called))
                task = asyncio.ensure_future(runner.return_value.run_beside.call_args.args[0])
                await asyncio.wait_for(started.wait(), 15)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self._run(scenario())
        [notice] = self._saved_by_kazi()
        self.assertIn("couldn't start on an answer", notice)


class WordsOfRecordingTests(VoiceNoteCase):
    """The words asked for before anything is sent."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        self.url = reverse("chatbot:voice-words", args=[self.room.id])

    def _ask(self, audio=AUDIO, url=None):
        return self.client.post(url or self.url, {"audio": io.BytesIO(audio)})

    def test_the_words_come_back_and_the_chat_gets_nothing(self):
        ear = self._hears(" What is the weather? ")
        answer = self._ask()
        self.assertEqual((answer.status_code, answer.json()), (200, {"text": "What is the weather?"}))
        self.assertEqual([audio for _name, audio in ear.heard], [AUDIO])
        self.assertEqual((self.room.chats.count(), Turn.objects.count(), self.llm.calls), (0, 0, []))
        self.assertEqual(default_storage.listdir(""), ([], []))

    def test_each_failure_says_what_went_wrong(self):
        for said, key, words in (
            (RuntimeError("fake-token refused"), "fake-token", "The speech service did not answer."),
            ("  ", "fake-token", "There were no words in it that Kazi could hear."),
            ("never asked", "", "Kazi can't listen yet: no OpenAI key is set."),
        ):
            with self.subTest(words), patch.dict(os.environ, {"OPENAI_API_KEY": key}):
                self._hears(said)
                answer = self._ask()
                self.assertEqual((answer.status_code, answer.json()), (502, {"error": words}))
                self.assertEqual(voice_notes._listening[self.user.id], 0)

    def test_only_someone_who_may_speak_here_is_listened_to(self):
        ear = self._hears("never asked")
        elsewhere = Chatroom.objects.create()
        self.assertEqual(self._ask(url=reverse("chatbot:voice-words", args=[elsewhere.id])).status_code, 403)
        self.assertEqual(self._ask(url=reverse("chatbot:voice-words", args=[elsewhere.id + 99])).status_code, 403)
        self.assertEqual(self.client.get(self.url).status_code, 405)
        UserModerationStatus.objects.create(user=self.user, room=self.room, is_muted=True)
        self.assertEqual(self._ask().status_code, 403)
        self.client.logout()
        answer = self._ask()
        self.assertEqual((answer.status_code, answer.json()["error"]), (401, "You are signed out. Sign in in another tab, then try again."))
        self.assertEqual(ear.heard, [])

    def test_a_recording_that_was_let_go_counts_until_it_is_paid_for(self):
        ear = self._hears("too late")
        ear.wait = threading.Event()
        self.addCleanup(ear.wait.set)

        async def scenario():
            for n in (1, 2):
                asking = asyncio.ensure_future(voice_notes.write_down(self.user, AUDIO))
                self.assertTrue(await self._wait_for(lambda n=n: len(ear.heard) == n))
                asking.cancel()  # as when the page goes away
                with self.assertRaises(asyncio.CancelledError):
                    await asking
            _words, problem = await voice_notes.write_down(self.user, AUDIO)
            self.assertIn("still listening", problem)
            ear.wait.set()
            self.assertTrue(await self._wait_for(lambda: voice_notes._listening[self.user.id] == 0))
            self.assertEqual(await voice_notes.write_down(self.user, AUDIO), ("too late", ""))
        self._run(scenario())
        self.assertEqual(len(ear.heard), 3)

    def test_the_page_says_where_a_recording_goes_when_there_is_a_key(self):
        self._hears("never asked")
        page = reverse("chatbot:bot-home", args=[self.room.id])
        said = "Voice notes go to OpenAI to be written down."
        self.assertContains(self.client.get(page), said)
        with patch.dict(os.environ, {"OPENAI_API_KEY": ""}):
            self.assertNotContains(self.client.get(page), said)

    def test_too_much_sound_or_too_many_requests_are_not_paid_for(self):
        ear = self._hears("never asked")
        self.assertEqual((self._ask(b"").status_code, self.client.post(self.url).status_code), (400, 400))
        self.assertEqual(self._ask(b"x" * (10 * 1024 * 1024 + 1)).status_code, 400)
        voice_notes._listening[self.user.id] = 2
        self.assertIn("still listening", self._ask().json()["error"])
        self.assertEqual(voice_notes._listening.pop(self.user.id), 2)
        with patch("chatbot.inbound._rate_limit_allows", return_value=False):
            self.assertEqual(self._ask().status_code, 429)
        self.assertEqual(ear.heard, [])


class TryAgainTests(VoiceNoteCase):
    """A sent note that could not be written down."""

    async def _again(self, comm, message_id, user=None, room=None):
        await comm.send_json_to({
            "command": "voice_again", "from": (user or self.user).username,
            "chatid": str((room or self.room).id), "message_id": message_id,
        })

    def _failed(self, ear, said="What is the weather?"):
        """A note that failed once; the next listening hears ``said``."""
        ear.said = RuntimeError("down")
        self._one_note()
        ear.said = said
        ear.heard.clear()
        return self._note()

    def test_the_same_recording_is_written_down_and_answered(self):
        ear = self._hears("")
        note = self._failed(ear)
        self.llm.queue(_response([_text("Sunny.")]))

        async def scenario():
            comm, _ = await self._connect()
            await self._again(comm, note.id)
            self.assertTrue(await self._wait_for(lambda: Turn.objects.filter(state="completed").exists()))
            await self.runner.drain(timeout=15)
            return await self._drain(comm)
        frames = self._run(scenario())
        self.assertEqual(self._transcripts(frames), [(note.id, "Transcribing..."), (note.id, "What is the weather?")])
        self.assertEqual([audio for _name, audio in ear.heard], [AUDIO])
        self.assertEqual(decrypt_stored(self.room, self._note())[0], "What is the weather?")
        self.assertEqual(self._saved_by_kazi()[-1], "Sunny.")

    def test_an_old_note_that_is_tried_again_shows_as_waiting_after_a_reload(self):
        note = self._failed(self._hears(""))
        Message.objects.filter(pk=note.pk).update(timestamp=timezone.now() - timedelta(hours=1))

        def shown():
            note = self._note()
            return voice_fields(note, decrypt_stored(self.room, note)[0]).get("voice_transcript")
        _refusal, sound = voice_notes._claim(self.room.id, self.user, note.id)
        self.assertEqual((sound[1], shown()), (AUDIO, None))
        voice_notes._let_go(note.id)  # as when the claim ends by itself after a restart
        self.assertEqual(shown(), "Transcription failed")
        self.assertEqual(voice_notes._claim(self.room.id, self.user, note.id)[1][1], AUDIO)

    def test_two_taps_are_one_listening_and_a_later_tap_is_another(self):
        ear = self._hears("")
        note = self._failed(ear, said=RuntimeError("still down"))
        ear.wait = threading.Event()
        self.addCleanup(ear.wait.set)

        async def scenario():
            comm, _ = await self._connect()
            second, _ = await self._connect()
            await self._again(comm, note.id)
            self.assertTrue(await self._wait_for(lambda: len(ear.heard) == 1))
            # As after three minutes, when a note that still waits is shown as failed.
            await sync_to_async(Message.objects.filter(pk=note.pk).update)(voice_transcript="Transcription failed")
            await self._again(second, note.id)
            await self._again(comm, note.id)
            await self._drain(second)
            ear.wait.set()
            await self.runner.drain(timeout=15)
            self.assertEqual(len(ear.heard), 1)
            await self._again(comm, note.id)
            self.assertTrue(await self._wait_for(lambda: len(ear.heard) == 2))
            await self.runner.drain(timeout=15)
        self._run(scenario())
        self.assertEqual((self._note().voice_transcript, voice_notes._listening[self.user.id]), ("Transcription failed", 0))

    def test_a_note_that_was_written_down_is_not_paid_for_again(self):
        ear = self._hears("Hello")
        self._one_note()
        note = self._note()
        ear.heard.clear()

        async def scenario():
            comm, _ = await self._connect()
            await self._again(comm, note.id)
            await self._drain(comm)
            await self.runner.drain(timeout=15)
        self._run(scenario())
        self.assertEqual((ear.heard, decrypt_stored(self.room, self._note())[0]), ([], "Hello"))

    def test_a_note_written_down_while_the_tap_arrived_is_not_paid_for_again(self):
        ear = self._hears("")
        note = self._failed(ear)

        def add(*_args, **_kwargs):  # the first try ends between this tap's read and its claim
            voice_notes._keep(self.room.id, note.id, "Hello")
            return True
        with patch("chatbot.voice_notes.cache", SimpleNamespace(add=add, delete=lambda _key: None)):
            self.assertEqual(voice_notes._claim(self.room.id, self.user, note.id), ("", None))
        self.assertEqual(ear.heard, [])

    def test_a_try_counts_before_its_claim_and_not_after_a_refusal(self):
        seen = []

        def claim(*_args):
            seen.append(voice_notes._listening[self.user.id])
            if len(seen) == 2:
                raise RuntimeError("down")
            return "not_authorized", None

        async def scenario():
            with patch("chatbot.voice_notes._claim", claim):
                self.assertEqual(await voice_notes.listen_again(self.room.id, self.user, 1), "not_authorized")
                with self.assertRaises(RuntimeError):
                    await voice_notes.listen_again(self.room.id, self.user, 1)
        self._run(scenario())
        self.assertEqual((seen, voice_notes._listening[self.user.id]), ([1, 1], 0))

    def test_only_its_sender_can_and_only_where_they_may_speak(self):
        self.room.participants.add(self.other_member)
        other = self.other_member.User
        ear = self._hears("")
        note = self._failed(ear)
        elsewhere = Chatroom.objects.create()
        elsewhere.participants.add(self.member)

        async def scenario():
            theirs, _ = await self._connect(user=other)
            await self._again(theirs, note.id, user=other)
            await self._again(theirs, note.id)
            mine, _ = await self._connect()
            away, _ = await self._connect(room=elsewhere)
            await self._again(away, note.id, room=elsewhere)
            await self._again(away, note.id)
            for wrong in (note.id + 99, str(note.id), None):
                await self._again(mine, wrong)
            refused = await self._drain(mine, done=lambda got: len(got) >= 3)
            await sync_to_async(UserModerationStatus.objects.create)(user=self.user, room=self.room, is_muted=True)
            await self._again(mine, note.id)
            frames = [await self._drain(comm, done=lambda got, n=n: len(got) >= n) for comm, n in ((theirs, 2), (away, 2), (mine, 1))]
            frames[2] = refused + frames[2]
            await self.runner.drain(timeout=15)
            return [[f.get("content") for f in got if f.get("member") == "security system"] for got in frames]
        no = "Not authorized for this chat."
        self.assertEqual(self._run(scenario()), [
            [no, "Invalid sender."], [no, "Invalid room."], [no] * 3 + ["You are muted in this room due to multiple flags."]])
        self.assertEqual((ear.heard, self._note().voice_transcript), ([], "Transcription failed"))

    def test_a_person_with_two_notes_being_listened_to_waits(self):
        ear = self._hears("")
        note = self._failed(ear)

        async def scenario():
            comm, _ = await self._connect()
            voice_notes._listening[self.user.id] = 2
            await self._again(comm, note.id)
            frames = await self._drain(comm, done=lambda got: bool(got))
            voice_notes._listening[self.user.id] = 0
            await self._again(comm, note.id)
            self.assertTrue(await self._wait_for(lambda: len(ear.heard) == 1))
            await self.runner.drain(timeout=15)
            return frames
        self.assertIn("Rate limit", str(self._run(scenario())))

    def test_a_recording_that_is_gone_can_be_tried_again_and_stays_failed(self):
        ear = self._hears("")
        note = self._failed(ear)
        default_storage.delete(re.search(r"voice/.+$", note.audio_url)[0])

        async def scenario():
            comm, _ = await self._connect()
            for _ in range(2):  # the second one shows that the claim was given back
                await self._again(comm, note.id)
            return await self._drain(comm, done=lambda got: len(got) >= 2)
        frames = self._run(scenario())
        self.assertEqual(len([f for f in frames if "error" in str(f.get("content"))]), 2, frames)
        self.assertEqual((ear.heard, self._note().voice_transcript), ([], "Transcription failed"))
