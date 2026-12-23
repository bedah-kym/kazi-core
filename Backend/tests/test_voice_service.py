"""#519: the voice service in docker-compose.yml, and the settings in .env.example that use it."""
from __future__ import annotations

import os
import re
from pathlib import Path
from unittest.mock import patch

import httpx
import yaml
from asgiref.sync import async_to_sync
from django.test import SimpleTestCase

from orchestration.connectors import tts_connector

REPO_ROOT = Path(__file__).resolve().parents[2]


def _voice_service():
    return yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"]["voice"]


def _example_settings():
    """The commented block a person uncomments."""
    text = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    block = text.split("Optional: Kazi's voice", 1)[1].split("# ───", 1)[0]
    return dict(re.findall(r"^# ([A-Z_]+)=(\S+)$", block, re.MULTILINE))


class VoiceServiceTests(SimpleTestCase):
    def test_it_starts_only_when_asked_and_gets_no_keys_or_open_port(self):
        service = _voice_service()
        self.assertEqual(set(service), {"image", "profiles", "restart"})
        self.assertEqual(service["profiles"], [_example_settings()["COMPOSE_PROFILES"]])

    def test_the_image_cannot_change_under_the_same_name(self):
        self.assertRegex(_voice_service()["image"], r"^ghcr\.io/remsky/kokoro-fastapi-cpu:v[\d.]+@sha256:[0-9a-f]{64}$")

    def test_the_example_settings_send_a_reply_to_that_service_without_the_openai_key(self):
        sent = []

        def answer(request):
            sent.append(request)
            return httpx.Response(200, content=b"sound")

        real_client = httpx.AsyncClient
        settings = {name: value for name, value in _example_settings().items() if name.startswith("TTS_")}
        with patch.dict(os.environ, {**settings, "TTS_API_KEY": "", "OPENAI_API_KEY": "fake-openai-key"}), \
                patch.object(tts_connector.httpx, "AsyncClient",
                             lambda **options: real_client(transport=httpx.MockTransport(answer), **options)):
            said = async_to_sync(tts_connector.TTSConnector().execute)({"text": "Hello"}, {})

        self.assertEqual(said["status"], "success", said)
        [request] = sent
        self.assertEqual(str(request.url), "http://voice:8880/v1/audio/speech")
        self.assertNotIn("authorization", request.headers)
        self.assertEqual(request.read(), httpx.Request("POST", "http://x", json={
            "model": "kokoro", "input": "Hello", "voice": "af_heart", "response_format": "mp3"}).read())
