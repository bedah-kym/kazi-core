"""#404: a provider error body never reaches an exception, a log or a receipt."""
from __future__ import annotations

import asyncio
import json
import logging
from unittest.mock import patch

import httpx
from django.test import SimpleTestCase, override_settings

from orchestration.llm_client import LLMClient

SECRET_BODY = (
    "sk-ant-fake-planted-0000 and the request had a plain sentence in it."  # nosec B105 - planted test value, not a credential
)
MESSAGES = [{"role": "user", "content": "hi"}]
PROVIDERS = ("anthropic", "openai", "deepseek", "huggingface")
LABELS = {
    "anthropic": "Anthropic",
    "openai": "OpenAI",
    "deepseek": "deepseek",
    "huggingface": "huggingface",
}


def _run(coro):
    return asyncio.run(coro)


def _client(provider):
    client = LLMClient()
    keys = {
        "anthropic": "anthropic_key",
        "openai": "openai_key",
        "deepseek": "deepseek_key",
        "huggingface": "hf_key",
    }
    for name, attr in keys.items():
        setattr(client, attr, f"fake-{name}-key" if name == provider else None)
    return client


def _error_body(
    provider, error_type="invalid_request_error", error_code="bad_request",
):
    if provider == "anthropic":
        return {
            "type": "error",
            "error": {
                "type": error_type,
                "code": error_code,
                "message": SECRET_BODY,
            },
        }
    return {
        "error": {
            "type": error_type,
            "code": error_code,
            "message": SECRET_BODY,
        },
    }


async def _with_transport(transport, factory):
    async with httpx.AsyncClient(transport=transport) as http:
        with patch("orchestration.llm_client._get_http_client", return_value=http):
            return await factory()


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(self.format(record))


class _RaisingReadStream(httpx.AsyncByteStream):
    def __init__(self, message):
        self.message = message

    async def __aiter__(self):
        raise RuntimeError(self.message)
        yield b""

    async def aclose(self):
        pass


class ProviderErrorBodyTests(SimpleTestCase):
    def _handler(self, provider):
        body = _error_body(provider)

        def handler(request):
            return httpx.Response(500, json=body)

        return handler

    def _create(self, client, provider, handler):
        async def call():
            return await client.create_message(
                messages=MESSAGES, system="sys", provider=provider,
            )

        return _run(_with_transport(httpx.MockTransport(handler), call))

    def _stream(self, client, provider, handler):
        async def call():
            events = []
            async for event in client.stream_message(
                messages=MESSAGES, system="sys", provider=provider,
            ):
                events.append(event)
            return events

        return _run(_with_transport(httpx.MockTransport(handler), call))

    def test_each_provider_create_and_stream_hide_the_planted_body(self):
        for provider in PROVIDERS:
            for operation in ("create_message", "stream_message"):
                with self.subTest(provider=provider, operation=operation):
                    expected = (
                        f"{LABELS[provider]} {operation} Error 500: "
                        "invalid_request_error/bad_request"
                    )
                    client = _client(provider)
                    handler = self._handler(provider)
                    capture = _Capture()
                    logger = logging.getLogger("orchestration.llm_client")
                    logger.addHandler(capture)
                    self.addCleanup(logger.removeHandler, capture)
                    try:
                        if operation == "create_message":
                            with self.assertRaises(Exception) as raised:
                                self._create(client, provider, handler)
                        else:
                            with self.assertRaises(Exception) as raised:
                                self._stream(client, provider, handler)
                    finally:
                        logger.removeHandler(capture)
                    message = str(raised.exception)
                    self.assertEqual(message, expected)
                    self.assertNotIn(SECRET_BODY, message)
                    self.assertNotIn("sk-ant-fake-planted-0000", message)
                    self.assertNotIn(
                        SECRET_BODY, "\n".join(capture.lines),
                    )
                    self.assertNotIn(
                        "sk-ant-fake-planted-0000",
                        "\n".join(capture.lines),
                    )

    @override_settings()
    def test_auto_route_logs_hide_the_planted_body_for_each_provider(self):
        for provider in PROVIDERS:
            for operation in ("create_message", "stream_message"):
                with self.subTest(provider=provider, operation=operation):
                    client = _client(provider)
                    handler = self._handler(provider)
                    capture = _Capture()
                    logger = logging.getLogger("orchestration.llm_client")
                    logger.addHandler(capture)
                    try:
                        with override_settings(
                            LLM_DEFAULT_PROVIDER=provider,
                        ), patch.object(
                            LLMClient, "_auto_provider_order",
                            return_value=[provider],
                        ):
                            if operation == "create_message":
                                with self.assertRaises(Exception) as raised:
                                    self._create(client, None, handler)
                            else:
                                with self.assertRaises(Exception) as raised:
                                    self._stream(client, None, handler)
                    finally:
                        logger.removeHandler(capture)
                    expected = (
                        f"{LABELS[provider]} {operation} Error 500: "
                        "invalid_request_error/bad_request"
                    )
                    self.assertEqual(str(raised.exception), expected)
                    logged = "\n".join(capture.lines)
                    self.assertTrue(capture.lines, "the failure was not logged")
                    self.assertNotIn("sk-ant-fake-planted-0000", logged)
                    self.assertNotIn(SECRET_BODY, logged)

    def test_unsafe_type_or_code_never_reaches_exception_or_log(self):
        bad_type = "bad\nForge: " + SECRET_BODY
        bad_code = "sk-ant-fake-planted-0000\n" + SECRET_BODY
        cases = (
            (bad_type, bad_code, "error"),
            (bad_type, "valid_code", "valid_code"),
            ("valid_type", bad_code, "valid_type"),
        )
        for provider in PROVIDERS:
            for operation in ("create_message", "stream_message"):
                for error_type, error_code, label in cases:
                    with self.subTest(
                        provider=provider, operation=operation,
                        error_type=error_type[:8],
                        error_code=error_code[:8],
                    ):
                        client = _client(provider)
                        body = _error_body(
                            provider,
                            error_type=error_type,
                            error_code=error_code,
                        )

                        def handler(request, body=body):
                            return httpx.Response(500, json=body)

                        capture = _Capture()
                        logger = logging.getLogger("orchestration.llm_client")
                        logger.addHandler(capture)
                        try:
                            with patch.object(
                                LLMClient, "_auto_provider_order",
                                return_value=[provider],
                            ):
                                if operation == "create_message":
                                    with self.assertRaises(Exception) as raised:
                                        self._create(client, None, handler)
                                else:
                                    with self.assertRaises(Exception) as raised:
                                        self._stream(client, None, handler)
                        finally:
                            logger.removeHandler(capture)
                        expected = (
                            f"{LABELS[provider]} {operation} Error 500: "
                            f"{label}"
                        )
                        message = str(raised.exception)
                        logged = "\n".join(capture.lines)
                        self.assertEqual(message, expected)
                        self.assertNotIn("sk-ant-fake-planted-0000", message)
                        self.assertNotIn("sk-ant-fake-planted-0000", logged)
                        self.assertNotIn("Forge:", message)
                        self.assertNotIn("Forge:", logged)
                        self.assertNotIn("\n", message)

    def test_legacy_anthropic_create_error_hides_the_planted_body(self):
        client = _client("anthropic")
        handler = self._handler("anthropic")

        async def call():
            return await client._call_claude(
                "sys", "user", 0.3, 100,
            )

        with self.assertRaises(Exception) as raised:
            _run(_with_transport(httpx.MockTransport(handler), call))
        message = str(raised.exception)
        self.assertEqual(
            message,
            "Anthropic create_message Error 500: "
            "invalid_request_error/bad_request",
        )
        self.assertNotIn("sk-ant-fake-planted-0000", message)
        self.assertNotIn(SECRET_BODY, message)

    def test_legacy_anthropic_stream_error_hides_the_planted_body(self):
        client = _client("anthropic")
        handler = self._handler("anthropic")

        async def call():
            return [
                chunk async for chunk in client._call_claude_stream(
                    "sys", "user", 0.3, 100,
                )
            ]

        with self.assertRaises(Exception) as raised:
            _run(_with_transport(httpx.MockTransport(handler), call))
        message = str(raised.exception)
        self.assertEqual(
            message,
            "Anthropic stream_message Error 500: "
            "invalid_request_error/bad_request",
        )
        self.assertNotIn("sk-ant-fake-planted-0000", message)
        self.assertNotIn(SECRET_BODY, message)

    def _raising_handler(self):
        message = SECRET_BODY + "\nForge: leak"
        stream = _RaisingReadStream(message)

        def handler(request):
            return httpx.Response(500, stream=stream)

        return handler, message

    def test_stream_aread_error_openai_hides_secret(self):
        client = _client("openai")
        handler, secret = self._raising_handler()
        capture = _Capture()
        logger = logging.getLogger("orchestration.llm_client")
        logger.addHandler(capture)
        try:
            with patch.object(
                LLMClient, "_auto_provider_order", return_value=["openai"],
            ):
                with self.assertRaises(Exception) as raised:
                    self._stream(client, None, handler)
        finally:
            logger.removeHandler(capture)
        message = str(raised.exception)
        logged = "\n".join(capture.lines)
        self.assertEqual(message, "OpenAI stream_message Error 500: error")
        self.assertNotIn(secret, message)
        self.assertNotIn(secret, logged)
        self.assertNotIn("sk-ant-fake-planted-0000", message)
        self.assertNotIn("sk-ant-fake-planted-0000", logged)
        self.assertTrue(capture.lines)

    def test_stream_aread_error_anthropic_hides_secret(self):
        client = _client("anthropic")
        handler, secret = self._raising_handler()
        capture = _Capture()
        logger = logging.getLogger("orchestration.llm_client")
        logger.addHandler(capture)
        try:
            with patch.object(
                LLMClient, "_auto_provider_order",
                return_value=["anthropic"],
            ):
                with self.assertRaises(Exception) as raised:
                    self._stream(client, None, handler)
        finally:
            logger.removeHandler(capture)
        message = str(raised.exception)
        logged = "\n".join(capture.lines)
        self.assertEqual(
            message, "Anthropic stream_message Error 500: error",
        )
        self.assertNotIn(secret, message)
        self.assertNotIn(secret, logged)
        self.assertNotIn("sk-ant-fake-planted-0000", message)
        self.assertNotIn("sk-ant-fake-planted-0000", logged)
        self.assertTrue(capture.lines)

    def test_stream_aread_error_legacy_anthropic_hides_secret(self):
        client = _client("anthropic")
        handler, secret = self._raising_handler()

        async def call():
            return [
                chunk async for chunk in client._call_claude_stream(
                    "sys", "user", 0.3, 100,
                )
            ]

        with self.assertRaises(Exception) as raised:
            _run(_with_transport(httpx.MockTransport(handler), call))
        message = str(raised.exception)
        self.assertEqual(
            message, "Anthropic stream_message Error 500: error",
        )
        self.assertNotIn(secret, message)
        self.assertNotIn("sk-ant-fake-planted-0000", message)

        capture = _Capture()
        logger = logging.getLogger("orchestration.llm_client")
        logger.addHandler(capture)
        try:
            async def call_text():
                return [
                    chunk async for chunk in client.stream_text(
                        "sys", "user", provider_preference="anthropic",
                    )
                ]

            with self.assertRaises(Exception) as routed:
                _run(_with_transport(httpx.MockTransport(handler), call_text))
        finally:
            logger.removeHandler(capture)
        logged = "\n".join(capture.lines)
        self.assertNotIn(secret, str(routed.exception))
        self.assertNotIn(secret, logged)
        self.assertNotIn("sk-ant-fake-planted-0000", logged)
        self.assertTrue(capture.lines)

    def test_stream_aread_error_openai_shaped_hides_secret(self):
        for provider in ("deepseek", "huggingface"):
            with self.subTest(provider=provider):
                client = _client(provider)
                handler, secret = self._raising_handler()
                capture = _Capture()
                logger = logging.getLogger("orchestration.llm_client")
                logger.addHandler(capture)
                try:
                    with patch.object(
                        LLMClient, "_auto_provider_order",
                        return_value=[provider],
                    ):
                        with self.assertRaises(Exception) as raised:
                            self._stream(client, None, handler)
                finally:
                    logger.removeHandler(capture)
                message = str(raised.exception)
                logged = "\n".join(capture.lines)
                self.assertEqual(
                    message,
                    f"{LABELS[provider]} stream_message Error 500: error",
                )
                self.assertNotIn(secret, message)
                self.assertNotIn(secret, logged)
                self.assertNotIn("sk-ant-fake-planted-0000", message)
                self.assertNotIn("sk-ant-fake-planted-0000", logged)
                self.assertTrue(capture.lines)

    def test_anthropic_in_stream_error_names_only_the_type(self):
        error_event = {
            "type": "error",
            "error": {
                "type": "overloaded_error",
                "message": SECRET_BODY,
            },
        }
        content = (
            "data: "
            + json.dumps(error_event)
            + "\n\n"
        ).encode("utf-8")

        def handler(request):
            return httpx.Response(
                200, content=content,
                headers={"content-type": "text/event-stream"},
            )

        client = _client("anthropic")
        with self.assertRaises(Exception) as raised:
            self._stream(client, "anthropic", handler)
        message = str(raised.exception)
        self.assertEqual(
            message, "Anthropic stream_message Error 200: overloaded_error",
        )
        self.assertNotIn("sk-ant-fake-planted-0000", message)
        self.assertNotIn(SECRET_BODY, message)
