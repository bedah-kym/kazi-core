"""The models behind voice: which one is asked for, and what happens when it is gone (#519)."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import AsyncMock, patch

import httpx
from celery.exceptions import Retry
from django.contrib.auth import get_user_model
from django.core.files.storage import default_storage
from django.test import TestCase
from django.utils import timezone

from chatbot.models import Chatroom, Member, Message
from chatbot.tasks import generate_voice_response, transcribe_voice_note

VOICE = {
    "TTS_PROVIDER": "openai_compatible", "TTS_URL": "http://voice.lan/v1/audio/speech",
    "TTS_MODEL": "kokoro", "TTS_VOICE": "amani", "TTS_API_KEY": "", "OPENAI_API_KEY": "",
}


class VoiceModelTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_user(username="voice-models", password="pw")  # nosec B106 - test fixture
        self.member = Member.objects.get(User=user)
        profile = user.profile
        profile.notification_preferences = {"ai_voice_enabled": True}
        profile.save()
        self.room = Chatroom.objects.create()
        self.room.participants.add(self.member)
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, True)
        self.layer = AsyncMock()
        for context in (
            self.settings(MEDIA_ROOT=self.media, OPENAI_API_KEY="", TTS_API_KEY=""),
            patch("channels.layers.get_channel_layer", return_value=self.layer),
            patch("orchestration.connectors.tts_connector._RETRY_PAUSES", (0, 0)),
        ):
            self.enterContext(context)

    def _message(self, **fields):
        message = Message.objects.create(member=self.member, content="Habari", timestamp=timezone.now(), **fields)
        self.room.chats.add(message)
        return message

    def _speak(self, answer, environment=VOICE):
        """Run the task with the voice service answering ``answer``. Returns message, result and requests."""
        sent = []

        async def post(client, url, headers=None, json=None):
            sent.append((url, json))
            if isinstance(answer, Exception):
                raise answer
            return answer

        message = self._message()
        with patch.dict(os.environ, environment), patch.object(httpx.AsyncClient, "post", new=post):
            result = generate_voice_response(message.id)
        message.refresh_from_db()
        return message, result, sent

    def test_a_spoken_reply_uses_the_voice_service_that_is_set(self):
        message, result, sent = self._speak(httpx.Response(200, content=b"MP3-BYTES"))
        [(url, body)] = sent
        self.assertEqual(url, VOICE["TTS_URL"])
        self.assertEqual(
            body, {"model": "kokoro", "voice": "amani", "input": "Habari", "response_format": "mp3"},
        )
        self.assertTrue(message.has_ai_voice)
        self.assertEqual(result, message.audio_url)
        with open(os.path.join(self.media, message.audio_url), "rb") as audio:
            self.assertEqual(audio.read(), b"MP3-BYTES")
        self.layer.group_send.assert_awaited_once_with(
            f"chat_{self.room.id}",
            {"type": "ai_voice_ready", "message_id": message.id, "audio_url": default_storage.url(message.audio_url)},
        )

    def test_a_spoken_reply_that_cannot_be_saved_leaves_no_file(self):
        save = Message.save

        def broken(message, *args, **kwargs):
            if "audio_url" in (kwargs.get("update_fields") or ()):
                raise OSError("down")
            return save(message, *args, **kwargs)

        with patch.object(Message, "save", new=broken), \
                patch.object(generate_voice_response, "retry", side_effect=Retry()), self.assertRaises(Retry):
            self._speak(httpx.Response(200, content=b"MP3-BYTES"))
        self.assertEqual([names for _folder, _dirs, names in os.walk(self.media) if names], [])

    def test_a_reply_that_cannot_be_spoken_stays_text_and_the_log_says_why(self):
        for answer, environment, reason, words in (
            (httpx.Response(404), VOICE, "model_missing", "TTS_URL"),
            (httpx.Response(429), VOICE, "limit_reached", "limit"),
            (httpx.Response(200, content=b"x"), dict.fromkeys(VOICE, ""), "not_configured", "not configured"),
        ):
            with self.subTest(reason=reason), self.assertLogs("chatbot.tasks", "WARNING") as logs:
                message, result, _sent = self._speak(answer, environment)
                self.assertEqual(result, {"status": "skipped", "reason": reason})
                self.assertIn(words, logs.output[0])
                self.assertFalse(message.has_ai_voice)
                self.assertFalse(message.audio_url)
        self.layer.group_send.assert_not_awaited()

    def test_a_passing_fault_is_tried_again(self):
        for answer, fault in (
            (httpx.Response(503), "The voice provider returned status 503."),
            (httpx.ConnectError("down"), "The voice provider is unreachable."),
        ):
            with self.subTest(answer=answer), \
                    patch.object(generate_voice_response, "retry", side_effect=Retry()) as retry:
                with self.assertRaises(Retry):
                    self._speak(answer)
                [call] = retry.call_args_list
                self.assertEqual(str(call.kwargs["exc"]), fault)

    def test_a_voice_note_is_sent_to_the_model_that_is_set(self):
        """The real OpenAI client sends a real request, to a server in this process."""
        os.makedirs(os.path.join(self.media, "voice_notes"))
        with open(os.path.join(self.media, "voice_notes", "note.webm"), "wb") as note:
            note.write(b"audio-bytes")
        sent = []

        class Answer(BaseHTTPRequestHandler):
            def do_POST(self):
                sent.append((self.path, self.rfile.read(int(self.headers["Content-Length"]))))
                body = b'{"text": "Habari yako", "languages": [{"code": "sw"}]}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Answer)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        environment = {
            "OPENAI_API_KEY": "fake-token", "OPENAI_BASE_URL": "http://127.0.0.1:9/unused", "NO_PROXY": "127.0.0.1",
        }
        endpoint = f"http://127.0.0.1:{server.server_port}/v1/responses"
        for chosen, model in ((None, b"gpt-transcribe"), ("", b"gpt-transcribe"), ("my-model", b"my-model")):
            sent.clear()
            message = self._message(is_voice=True, audio_url="voice_notes/note.webm")
            with self.subTest(chosen=chosen), patch.dict(os.environ, environment), self.settings(OPENAI_BASE_URL=endpoint):
                os.environ.pop("STT_MODEL", None)
                if chosen is not None:
                    os.environ["STT_MODEL"] = chosen
                self.assertEqual(transcribe_voice_note(message.id), "Habari yako")
                [(path, body)] = sent
                self.assertEqual(path, "/v1/audio/transcriptions")
                self.assertIn(b'name="model"\r\n\r\n' + model + b"\r\n", body)
                self.assertIn(b"audio-bytes", body)
                message.refresh_from_db()
                self.assertIn("data", json.loads(message.content))
