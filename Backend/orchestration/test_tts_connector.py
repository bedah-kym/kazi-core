from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import httpx
from django.test import SimpleTestCase, override_settings

from orchestration.connectors.tts_connector import TTSConnector

_KEY = "fixture-key"  # nosec B105 test fixture, not a credential


def _run(coro):
    return asyncio.run(coro)


class TTSConnectorTests(SimpleTestCase):
    def setUp(self):
        self.connector = TTSConnector()
        names = ("TTS_PROVIDER", "TTS_URL", "TTS_MODEL", "TTS_VOICE", "TTS_API_KEY", "OPENAI_API_KEY")
        environment = patch.dict("os.environ", dict.fromkeys(names, ""))
        pauses = patch("orchestration.connectors.tts_connector._RETRY_PAUSES", (0, 0))
        for patcher in (environment, pauses):
            patcher.start()
            self.addCleanup(patcher.stop)

    @override_settings(OPENAI_API_KEY=_KEY)
    def test_generates_audio(self):
        captured = {}

        async def fake_post(self, url, headers=None, json=None):
            captured["url"] = url
            captured["json"] = json
            return httpx.Response(200, content=b"AUDIO-BYTES")

        with patch.object(httpx.AsyncClient, "post", new=fake_post):
            result = _run(self.connector.execute({"action": "generate_speech", "text": "la la"}, {}))
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["data"]["bytes"], len(b"AUDIO-BYTES"))
        self.assertEqual(captured["json"]["input"], "la la")
        self.assertEqual(captured["json"]["response_format"], "mp3")

    @override_settings(OPENAI_API_KEY="")
    def test_missing_key_is_an_error(self):
        result = _run(self.connector.execute({"action": "generate_speech", "text": "x"}, {}))
        self.assertEqual(result["status"], "error")

    @override_settings(OPENAI_API_KEY=_KEY)
    def test_empty_text_is_an_error(self):
        result = _run(self.connector.execute({"action": "generate_speech", "text": "   "}, {}))
        self.assertEqual(result["status"], "error")

    @override_settings(OPENAI_API_KEY=_KEY)
    def test_provider_error_is_normalized(self):
        async def err_post(self, url, headers=None, json=None):
            return httpx.Response(502, content=b"nope")

        with patch.object(httpx.AsyncClient, "post", new=err_post):
            result = _run(self.connector.execute({"action": "generate_speech", "text": "x"}, {}))
        self.assertEqual(result["status"], "error")

    @override_settings(OPENAI_API_KEY=_KEY)
    def test_a_removed_model_is_named_with_the_setting_to_change(self):
        """OpenAI removes its speech models on 2027-01-06."""
        async def gone(self, url, headers=None, json=None):
            return httpx.Response(404, json={"error": {"code": "model_not_found"}})

        with patch.object(httpx.AsyncClient, "post", new=gone):
            result = _run(self.connector.execute({"action": "generate_speech", "text": "x"}, {}))
        self.assertEqual((result["status"], result["reason"]), ("error", "model_missing"))
        self.assertIn("'gpt-4o-mini-tts'", result["message"])
        for setting in ("TTS_MODEL", "TTS_PROVIDER=openai_compatible", "TTS_URL"):
            self.assertIn(setting, result["message"])

    @override_settings(OPENAI_API_KEY=_KEY)
    def test_a_short_fault_is_tried_again_at_once(self):
        ok = httpx.Response(200, content=b"AUDIO")
        busy, broken, down = httpx.Response(429), httpx.Response(503), httpx.ConnectError("down")
        for answers, status, asked in (
            ([busy, ok], "success", 2), ([broken, down, ok], "success", 3), ([busy] * 4, "error", 3),
            ([down] * 4, "error", 3), ([httpx.Response(400), ok], "error", 1), ([httpx.ReadTimeout("slow"), ok], "error", 1),
        ):
            with self.subTest(answers=answers), patch.object(
                httpx.AsyncClient, "post", new=AsyncMock(side_effect=answers),
            ) as post:
                result = _run(self.connector.execute({"action": "generate_speech", "text": "x"}, {}))
                self.assertEqual((result["status"], post.await_count), (status, asked))

    @override_settings(OPENAI_API_KEY=_KEY)
    def test_provider_unreachable_is_normalized(self):
        async def boom(self, url, headers=None, json=None):
            raise httpx.ConnectError("down")

        with patch.object(httpx.AsyncClient, "post", new=boom):
            result = _run(self.connector.execute({"action": "generate_speech", "text": "x"}, {}))
        self.assertEqual(result["status"], "error")

    @override_settings(
        TTS_PROVIDER="openai_compatible",
        TTS_URL="http://localhost:8000/v1/audio/speech",
        OPENAI_API_KEY="",
    )
    def test_self_hosted_provider_needs_no_key(self):
        captured = {}

        async def fake_post(self, url, headers=None, json=None):
            captured["url"] = url
            captured["headers"] = headers
            return httpx.Response(200, content=b"AUDIO")

        with patch.object(httpx.AsyncClient, "post", new=fake_post):
            result = _run(self.connector.execute({"action": "generate_speech", "text": "hi"}, {}))
        self.assertEqual(result["status"], "success")
        self.assertEqual(captured["url"], "http://localhost:8000/v1/audio/speech")
        self.assertNotIn("authorization", captured["headers"])

    @override_settings(OPENAI_API_KEY=_KEY)
    def test_the_openai_key_never_goes_to_another_address(self):
        sent = []

        async def fake_post(self, url, headers=None, json=None):
            sent.append((url, headers))
            return httpx.Response(200, content=b"AUDIO")

        for provider in ("", "openai", "openai_compatible"):
            for own_key in ("", "voice-key"):
                with self.subTest(provider=provider, own_key=own_key), patch.dict("os.environ", {
                    "TTS_PROVIDER": provider, "TTS_URL": "http://voice.lan:8000/v1/audio/speech", "TTS_API_KEY": own_key,
                }), patch.object(httpx.AsyncClient, "post", new=fake_post):
                    sent.clear()
                    result = _run(self.connector.execute({"action": "generate_speech", "text": "hi"}, {}))
                    self.assertNotIn(_KEY, str(sent))
                    works = bool(own_key) or provider == "openai_compatible"
                    self.assertEqual((result["status"], len(sent)), ("success", 1) if works else ("error", 0))

    @override_settings(OPENAI_API_KEY="")
    def test_the_environment_alone_sets_up_a_self_hosted_server(self):
        """#424: only the key was read from the environment, so a self-hosted server could not be used."""
        sent = {}

        async def fake_post(self, url, headers=None, json=None):
            sent.update(json, url=url)
            return httpx.Response(200, content=b"AUDIO")

        with patch.dict("os.environ", {
            "TTS_PROVIDER": "openai_compatible", "TTS_URL": "http://localhost:8000/v1/audio/speech",
            "TTS_MODEL": "kokoro", "TTS_VOICE": "amani", "TTS_API_KEY": "", "OPENAI_API_KEY": "",
        }), patch.object(httpx.AsyncClient, "post", new=fake_post):
            result = _run(self.connector.execute({"action": "generate_speech", "text": "hi"}, {}))
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(
            (sent["url"], sent["model"], sent["voice"]),
            ("http://localhost:8000/v1/audio/speech", "kokoro", "amani"),
        )

    @override_settings(TTS_PROVIDER="openai", TTS_API_KEY=_KEY, OPENAI_API_KEY="")
    def test_tts_api_key_overrides_provider_key(self):
        async def fake_post(self, url, headers=None, json=None):
            return httpx.Response(200, content=b"AUDIO")

        with patch.object(httpx.AsyncClient, "post", new=fake_post):
            result = _run(self.connector.execute({"action": "generate_speech", "text": "hi"}, {}))
        self.assertEqual(result["status"], "success")

    @override_settings(TTS_PROVIDER="bogus")
    def test_unknown_provider_is_an_error(self):
        result = _run(self.connector.execute({"action": "generate_speech", "text": "hi"}, {}))
        self.assertEqual(result["status"], "error")

    @override_settings(TTS_PROVIDER="openai_compatible", TTS_URL="", OPENAI_API_KEY="")
    def test_compatible_provider_needs_a_url(self):
        result = _run(self.connector.execute({"action": "generate_speech", "text": "hi"}, {}))
        self.assertEqual(result["status"], "error")
