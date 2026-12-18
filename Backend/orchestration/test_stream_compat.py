"""#217b-1b: DeepSeek and Hugging Face stream_message match create_message."""
from __future__ import annotations

import asyncio
import contextlib
import json
from unittest.mock import patch

import httpx
from django.test import SimpleTestCase, override_settings

from orchestration.llm_client import LLMClient

MESSAGES = [{"role": "user", "content": "hi"}]
TOOL = {
    "name": "get_weather",
    "description": "Get the weather.",
    "input_schema": {
        "type": "object",
        "properties": {"city": {"type": "string"}},
        "required": ["city"],
    },
}


def _run(coro):
    return asyncio.run(coro)


def _client(**keys):
    client = LLMClient()
    client.anthropic_key = keys.get("anthropic")
    client.openai_key = keys.get("openai")
    client.deepseek_key = keys.get("deepseek")
    client.hf_key = keys.get("hf") or keys.get("huggingface")
    return client


async def _with_transport(transport, factory):
    async with httpx.AsyncClient(transport=transport) as http:
        with patch("orchestration.llm_client._get_http_client", return_value=http):
            return await factory()


def _sse_chunks(chunks, *, done=True, extra=b""):
    parts = [f"data: {json.dumps(chunk)}\n\n" for chunk in chunks]
    if done:
        parts.append("data: [DONE]\n\n")
    return "".join(parts).encode("utf-8") + extra


def _sse_response(chunks, *, done=True, extra=b""):
    return httpx.Response(
        200,
        content=_sse_chunks(chunks, done=done, extra=extra),
        headers={"content-type": "text/event-stream"},
    )


def _deepseek_fixtures():
    return [
        {
            "name": "text_stop",
            "chunks": [
                {
                    "id": "chatcmpl_text",
                    "choices": [{
                        "index": 0,
                        "delta": {"role": "assistant", "content": "Hello"},
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_text",
                    "choices": [{
                        "index": 0,
                        "delta": {"content": " world"},
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_text",
                    "choices": [{
                        "index": 0,
                        "delta": {},
                        "finish_reason": "stop",
                    }],
                },
                {
                    "id": "chatcmpl_text",
                    "choices": [],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 9},
                },
            ],
            "body": {
                "id": "chatcmpl_text",
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": "Hello world"},
                    "finish_reason": "stop",
                }],
                "usage": {"prompt_tokens": 20, "completion_tokens": 9},
            },
        },
        {
            "name": "one_tool_call",
            "chunks": [
                {
                    "id": "chatcmpl_tool",
                    "choices": [{
                        "index": 0,
                        "delta": {"role": "assistant", "content": None},
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_tool",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_weather",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Nairobi"}',
                                },
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_tool",
                    "choices": [{
                        "index": 0,
                        "delta": {},
                        "finish_reason": "tool_calls",
                    }],
                },
                {
                    "id": "chatcmpl_tool",
                    "choices": [],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 14},
                },
            ],
            "body": {
                "id": "chatcmpl_tool",
                "choices": [{
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{
                            "id": "call_weather",
                            "type": "function",
                            "function": {
                                "name": "get_weather",
                                "arguments": '{"city":"Nairobi"}',
                            },
                        }],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {"prompt_tokens": 20, "completion_tokens": 14},
            },
        },
        {
            "name": "parallel_tool_calls",
            "chunks": [
                {
                    "id": "chatcmpl_parallel",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Nairobi"}',
                                },
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_parallel",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 1,
                                "id": "call_2",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Mombasa"}',
                                },
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_parallel",
                    "choices": [{
                        "index": 0,
                        "delta": {},
                        "finish_reason": "tool_calls",
                    }],
                },
                {
                    "id": "chatcmpl_parallel",
                    "choices": [],
                    "usage": {"prompt_tokens": 30, "completion_tokens": 18},
                },
            ],
            "body": {
                "id": "chatcmpl_parallel",
                "choices": [{
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Nairobi"}',
                                },
                            },
                            {
                                "id": "call_2",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Mombasa"}',
                                },
                            },
                        ],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {"prompt_tokens": 30, "completion_tokens": 18},
            },
        },
        {
            "name": "split_arguments",
            "chunks": [
                {
                    "id": "chatcmpl_split",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_split",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"ci',
                                },
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_split",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "function": {"arguments": 'ty":'},
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_split",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "function": {"arguments": '"Nai'},
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_split",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "function": {"arguments": 'robi"}'},
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_split",
                    "choices": [{
                        "index": 0,
                        "delta": {},
                        "finish_reason": "tool_calls",
                    }],
                },
                {
                    "id": "chatcmpl_split",
                    "choices": [],
                    "usage": {"prompt_tokens": 25, "completion_tokens": 12},
                },
            ],
            "body": {
                "id": "chatcmpl_split",
                "choices": [{
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{
                            "id": "call_split",
                            "type": "function",
                            "function": {
                                "name": "get_weather",
                                "arguments": '{"city":"Nairobi"}',
                            },
                        }],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {"prompt_tokens": 25, "completion_tokens": 12},
            },
        },
        {
            "name": "length_cutoff",
            "chunks": [
                {
                    "id": "chatcmpl_length",
                    "choices": [{
                        "index": 0,
                        "delta": {"content": "Once upon a"},
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_length",
                    "choices": [{
                        "index": 0,
                        "delta": {},
                        "finish_reason": "length",
                    }],
                },
                {
                    "id": "chatcmpl_length",
                    "choices": [],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 4},
                },
            ],
            "body": {
                "id": "chatcmpl_length",
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": "Once upon a"},
                    "finish_reason": "length",
                }],
                "usage": {"prompt_tokens": 12, "completion_tokens": 4},
            },
        },
        {
            "name": "length_with_tool_call",
            "chunks": [
                {
                    "id": "chatcmpl_length_tool",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_len",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Nairobi"}',
                                },
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_length_tool",
                    "choices": [{
                        "index": 0,
                        "delta": {},
                        "finish_reason": "length",
                    }],
                },
                {
                    "id": "chatcmpl_length_tool",
                    "choices": [],
                    "usage": {"prompt_tokens": 18, "completion_tokens": 6},
                },
            ],
            "body": {
                "id": "chatcmpl_length_tool",
                "choices": [{
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{
                            "id": "call_len",
                            "type": "function",
                            "function": {
                                "name": "get_weather",
                                "arguments": '{"city":"Nairobi"}',
                            },
                        }],
                    },
                    "finish_reason": "length",
                }],
                "usage": {"prompt_tokens": 18, "completion_tokens": 6},
            },
        },
    ]


def _deepseek_fixture(name):
    return next(item for item in _deepseek_fixtures() if item["name"] == name)


class DeepSeekParityTests(SimpleTestCase):
    def test_stream_message_matches_create_message_for_every_fixture(self):
        for fixture in _deepseek_fixtures():
            with self.subTest(case=fixture["name"]):
                def handler(request, fixture=fixture):
                    body = json.loads(request.content)
                    if body.get("stream"):
                        return _sse_response(fixture["chunks"])
                    return httpx.Response(200, json=fixture["body"])

                client = _client(deepseek="fake-deepseek-key")  # nosec B106 - test fixture

                async def scenario():
                    created = await client.create_message(
                        messages=MESSAGES,
                        system="sys",
                        tools=[TOOL],
                        temperature=0.3,
                        max_tokens=128,
                        provider="deepseek",
                    )
                    events = [
                        event
                        async for event in client.stream_message(
                            messages=MESSAGES,
                            system="sys",
                            tools=[TOOL],
                            temperature=0.3,
                            max_tokens=128,
                            provider="deepseek",
                        )
                    ]
                    return created, events

                created, events = _run(_with_transport(httpx.MockTransport(handler), scenario))
                done = events[-1]
                self.assertEqual(done["type"], "message_done")
                self.assertEqual(done.get("id"), created.get("id"))
                self.assertEqual(done.get("content"), created["content"])
                self.assertEqual(done.get("stop_reason"), created["stop_reason"])
                self.assertEqual(done.get("usage"), created["usage"])
                visible_text = "".join(
                    block["text"] for block in created["content"]
                    if block.get("type") == "text"
                )
                streamed_text = "".join(
                    event["text"] for event in events if event["type"] == "text"
                )
                self.assertEqual(streamed_text, visible_text)

    def test_tool_call_event_types_are_emitted_and_fragments_reassembled(self):
        fixture = _deepseek_fixture("split_arguments")

        def handler(request):
            return _sse_response(fixture["chunks"])

        client = _client(deepseek="fake-deepseek-key")  # nosec B106 - test fixture

        async def scenario():
            return [
                event
                async for event in client.stream_message(
                    messages=MESSAGES,
                    system="sys",
                    tools=[TOOL],
                    provider="deepseek",
                )
            ]

        events = _run(_with_transport(httpx.MockTransport(handler), scenario))
        self.assertEqual(
            [event["type"] for event in events],
            [
                "tool_use_start",
                "tool_use_input",
                "tool_use_input",
                "tool_use_input",
                "tool_use_input",
                "tool_use_end",
                "message_done",
            ],
        )
        self.assertEqual(
            events[0],
            {"type": "tool_use_start", "id": "call_split", "name": "get_weather"},
        )
        self.assertEqual(
            "".join(event["partial_json"] for event in events if event["type"] == "tool_use_input"),
            '{"city":"Nairobi"}',
        )
        self.assertEqual(events[-2]["input"], {"city": "Nairobi"})

    @patch("orchestration.llm_client._inject_current_datetime", side_effect=lambda system: system)
    def test_stream_request_drops_thinking_blocks_and_matches_create_request(self, _mock_datetime):
        history = [
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "SECRET_THOUGHT", "signature": "SECRET_SIGNATURE"},
                    {"type": "text", "text": "Checking."},
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "get_weather",
                        "input": {"city": "Nairobi"},
                    },
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_1", "content": "sunny"},
                    {"type": "text", "text": "thanks"},
                ],
            },
        ]
        fixture = _deepseek_fixture("text_stop")
        captured = []

        def handler(request):
            body = json.loads(request.content)
            captured.append(body)
            if body.get("stream"):
                return _sse_response(fixture["chunks"])
            return httpx.Response(200, json=fixture["body"])

        client = _client(deepseek="fake-deepseek-key")  # nosec B106 - test fixture

        async def scenario():
            await client.create_message(
                messages=history,
                system="sys",
                tools=[TOOL],
                temperature=0.3,
                max_tokens=128,
                provider="deepseek",
            )
            return [
                event
                async for event in client.stream_message(
                    messages=history,
                    system="sys",
                    tools=[TOOL],
                    temperature=0.3,
                    max_tokens=128,
                    provider="deepseek",
                )
            ]

        _run(_with_transport(httpx.MockTransport(handler), scenario))
        create_body = next(body for body in captured if not body.get("stream"))
        stream_body = next(body for body in captured if body.get("stream"))
        without_stream_keys = dict(stream_body)
        self.assertIs(without_stream_keys.pop("stream", None), True)
        self.assertEqual(
            without_stream_keys.pop("stream_options", None),
            {"include_usage": True},
        )
        self.assertEqual(without_stream_keys, create_body)
        serialized = json.dumps(stream_body)
        self.assertNotIn("thinking", serialized)
        self.assertNotIn("SECRET_THOUGHT", serialized)
        self.assertNotIn("signature", serialized)
        self.assertNotIn("SECRET_SIGNATURE", serialized)
        self.assertIn("tools", stream_body)


class HuggingFaceParityTests(SimpleTestCase):
    @patch("orchestration.llm_client._inject_current_datetime", side_effect=lambda system: system)
    def test_hf_stream_matches_create_message_and_keeps_tool_note(self, _mock_datetime):
        chunks = [
            {
                "id": "chatcmpl_hf",
                "choices": [{
                    "index": 0,
                    "delta": {"role": "assistant", "content": "  Hello"},
                    "finish_reason": None,
                }],
            },
            {
                "id": "chatcmpl_hf",
                "choices": [{
                    "index": 0,
                    "delta": {"content": " world  "},
                    "finish_reason": None,
                }],
            },
            {
                "id": "chatcmpl_hf",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            },
        ]
        body = {
            "id": "chatcmpl_hf",
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": "  Hello world  "},
                "finish_reason": "stop",
            }],
        }
        captured = []

        def handler(request):
            request_body = json.loads(request.content)
            captured.append(request_body)
            if request_body.get("stream"):
                return _sse_response(chunks)
            return httpx.Response(200, json=body)

        client = _client(hf="fake-hf-key")  # nosec B106 - test fixture

        async def scenario():
            created = await client.create_message(
                messages=MESSAGES,
                system="sys",
                tools=[TOOL],
                temperature=0.3,
                max_tokens=128,
                provider="huggingface",
            )
            events = [
                event
                async for event in client.stream_message(
                    messages=MESSAGES,
                    system="sys",
                    tools=[TOOL],
                    temperature=0.3,
                    max_tokens=128,
                    provider="huggingface",
                )
            ]
            return created, events

        created, events = _run(_with_transport(httpx.MockTransport(handler), scenario))
        done = events[-1]
        self.assertEqual(done["type"], "message_done")
        self.assertEqual(done.get("id"), created["id"])
        self.assertEqual(done.get("content"), created["content"])
        self.assertEqual(done.get("stop_reason"), created["stop_reason"])
        self.assertEqual(done.get("usage"), created["usage"])
        self.assertEqual(done["content"], [{"type": "text", "text": "Hello world"}])
        create_body = next(b for b in captured if not b.get("stream"))
        stream_body = dict(next(b for b in captured if b.get("stream")))
        self.assertIs(stream_body.pop("stream", None), True)
        self.assertEqual(stream_body, create_body)
        self.assertIn(
            "Tool execution is currently unavailable in this mode.",
            json.dumps(stream_body),
        )


class StreamEndingTests(SimpleTestCase):
    def test_stream_without_terminal_marker_raises_for_both_providers(self):
        chunks = [{
            "id": "chatcmpl_cut",
            "choices": [{
                "index": 0,
                "delta": {"content": "Partial"},
                "finish_reason": None,
            }],
        }]
        for provider in ("deepseek", "huggingface"):
            with self.subTest(provider=provider):
                def handler(request, chunks=chunks):
                    return _sse_response(chunks, done=False)

                client = _client(**{provider: "fake-key"})  # nosec B106 - test fixture
                emitted = []

                async def collect():
                    async for event in client.stream_message(
                        messages=MESSAGES,
                        system="sys",
                        provider=provider,
                    ):
                        emitted.append(event)

                with self.assertRaises(Exception) as raised:
                    _run(_with_transport(httpx.MockTransport(handler), collect))
                self.assertNotIn("message_done", [event["type"] for event in emitted])
                self.assertIn(provider, str(raised.exception))

    def test_stream_http_error_names_provider_and_status_without_body(self):
        secret = "SECRET_STREAM_ERROR_BODY"  # nosec B105 - test fixture
        for provider in ("deepseek", "huggingface"):
            with self.subTest(provider=provider):
                def handler(request, secret=secret):
                    return httpx.Response(
                        429,
                        json={"error": {"message": secret}},
                        headers={"content-type": "application/json"},
                    )

                client = _client(**{provider: "fake-key"})  # nosec B106 - test fixture

                async def collect():
                    return [
                        event
                        async for event in client.stream_message(
                            messages=MESSAGES,
                            system="sys",
                            provider=provider,
                        )
                    ]

                with self.assertRaises(Exception) as raised:
                    _run(_with_transport(httpx.MockTransport(handler), collect))
                message = str(raised.exception)
                self.assertIn(provider, message)
                self.assertIn("429", message)
                self.assertNotIn(secret, message)


class _FailingBodyStream(httpx.AsyncByteStream):
    def __init__(self, first_chunk, failure_type):
        self._first_chunk = first_chunk
        self._failure_type = failure_type

    async def __aiter__(self):
        yield self._first_chunk
        raise self._failure_type("read failed")

    async def aclose(self):
        pass


class TransportFailureTests(SimpleTestCase):
    def test_read_errors_and_timeouts_raise_create_class_without_body_or_done(self):
        secret = "SECRET_MID_BODY"  # nosec B105 - test fixture
        first_chunk = _sse_chunks(
            [{
                "id": "chatcmpl_mid",
                "choices": [{
                    "index": 0,
                    "delta": {"content": "Partial"},
                    "finish_reason": None,
                }],
            }],
            done=False,
            extra=f": {secret}\n\n".encode("utf-8"),
        )
        for provider in ("deepseek", "huggingface"):
            for failure_type in (httpx.ReadError, httpx.ReadTimeout):
                with self.subTest(provider=provider, failure=failure_type.__name__):
                    def handler(request, failure_type=failure_type):
                        return httpx.Response(
                            200,
                            headers={"content-type": "text/event-stream"},
                            stream=_FailingBodyStream(first_chunk, failure_type),
                        )

                    client = _client(**{provider: "fake-key"})  # nosec B106 - test fixture

                    async def create_failure():
                        try:
                            await client.create_message(
                                messages=MESSAGES,
                                system="sys",
                                provider=provider,
                            )
                        except Exception as exc:
                            return exc
                        return None

                    async def stream_failure():
                        emitted = []
                        try:
                            async for event in client.stream_message(
                                messages=MESSAGES,
                                system="sys",
                                provider=provider,
                            ):
                                emitted.append(event)
                        except Exception as exc:
                            return exc, emitted
                        return None, emitted

                    create_exc = _run(_with_transport(
                        httpx.MockTransport(handler), create_failure,
                    ))
                    stream_exc, emitted = _run(_with_transport(
                        httpx.MockTransport(handler), stream_failure,
                    ))
                    self.assertIsNotNone(create_exc)
                    self.assertIsNotNone(stream_exc)
                    self.assertIs(type(stream_exc), type(create_exc))
                    self.assertNotIn("message_done", [event["type"] for event in emitted])
                    self.assertIn("text", [event["type"] for event in emitted])
                    self.assertNotIn(secret, str(stream_exc))
                    self.assertIn(provider, str(stream_exc))
                    self.assertIn("200", str(stream_exc))


class _TrackedStream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self._chunks = chunks
        self.closed = False

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self):
        self.closed = True


class EarlyCloseTests(SimpleTestCase):
    def _check(self, provider, sse_bytes, style):
        client = _client(**{provider: "fake-key"})  # nosec B106 - test fixture
        streams = []

        def handler(request):
            tracked = _TrackedStream([sse_bytes])
            streams.append(tracked)
            return httpx.Response(
                200,
                stream=tracked,
                headers={"content-type": "text/event-stream"},
            )

        async def scenario():
            if style == "aclose":
                generator = client.stream_message(
                    messages=MESSAGES,
                    system="sys",
                    provider=provider,
                )
                async for event in generator:
                    if event.get("type") == "text":
                        break
                await generator.aclose()
            else:
                async with contextlib.aclosing(client.stream_message(
                    messages=MESSAGES,
                    system="sys",
                    provider=provider,
                )) as generator:
                    async for event in generator:
                        if event.get("type") == "text":
                            break
            return streams[0].closed

        closed = _run(_with_transport(httpx.MockTransport(handler), scenario))
        self.assertTrue(closed)

    def test_early_close_releases_the_http_response_for_both_providers(self):
        sse_bytes = _sse_chunks([
            {
                "id": "chatcmpl_close",
                "choices": [{
                    "index": 0,
                    "delta": {"content": "Partial"},
                    "finish_reason": None,
                }],
            },
        ])
        for style in ("aclose", "aclosing_break"):
            for provider in ("deepseek", "huggingface"):
                with self.subTest(provider=provider, style=style):
                    self._check(provider, sse_bytes, style)


class FallbackTests(SimpleTestCase):
    @override_settings(LLM_DEFAULT_PROVIDER="deepseek")
    def test_auto_routed_deepseek_does_not_fall_back_after_an_event(self):
        client = _client(
            deepseek="fake-deepseek-key",  # nosec B106 - test fixture
            hf="fake-hf-key",  # nosec B106 - test fixture
        )
        hf_calls = []
        first_chunk = _sse_chunks(
            [{
                "id": "chatcmpl_cut",
                "choices": [{
                    "index": 0,
                    "delta": {"content": "partial"},
                    "finish_reason": None,
                }],
            }],
            done=False,
        )

        def handler(request):
            if "deepseek" in request.url.host:
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    stream=_FailingBodyStream(first_chunk, httpx.ReadError),
                )
            hf_calls.append(request)
            return _sse_response([{
                "id": "chatcmpl_hf",
                "choices": [{
                    "index": 0,
                    "delta": {"content": "duplicate"},
                    "finish_reason": "stop",
                }],
            }])

        emitted = []

        async def collect():
            async for event in client.stream_message(
                messages=MESSAGES,
                system="sys",
            ):
                emitted.append(event)

        with self.assertRaises(Exception) as raised:
            _run(_with_transport(httpx.MockTransport(handler), collect))
        self.assertIn("deepseek", str(raised.exception))
        self.assertIn("200", str(raised.exception))
        self.assertEqual(hf_calls, [])
        self.assertEqual(emitted, [{"type": "text", "text": "partial"}])

    @override_settings(LLM_DEFAULT_PROVIDER="deepseek")
    def test_auto_routed_deepseek_sends_tools_not_text_fallback(self):
        fixture = _deepseek_fixture("one_tool_call")
        client = _client(
            deepseek="fake-deepseek-key",  # nosec B106 - test fixture
            hf="fake-hf-key",  # nosec B106 - test fixture
        )
        captured = []
        hf_calls = []

        def handler(request):
            body = json.loads(request.content)
            if "deepseek" in request.url.host:
                captured.append(body)
                return _sse_response(fixture["chunks"])
            hf_calls.append(body)
            return _sse_response([{
                "id": "chatcmpl_hf",
                "choices": [{
                    "index": 0,
                    "delta": {"content": "downgraded"},
                    "finish_reason": "stop",
                }],
            }])

        async def scenario():
            return [
                event
                async for event in client.stream_message(
                    messages=MESSAGES,
                    system="sys",
                    tools=[TOOL],
                )
            ]

        events = _run(_with_transport(httpx.MockTransport(handler), scenario))
        self.assertEqual(hf_calls, [])
        self.assertEqual(len(captured), 1)
        stream_body = captured[0]
        self.assertIn("tools", stream_body)
        self.assertNotIn(
            "Tool execution is currently unavailable",
            json.dumps(stream_body),
        )
        self.assertEqual(events[-1]["type"], "message_done")
        self.assertEqual(events[-1]["stop_reason"], "tool_use")
        self.assertEqual(events[-1]["content"][0]["type"], "tool_use")

    @override_settings(LLM_DEFAULT_PROVIDER="deepseek")
    @patch("orchestration.llm_client._inject_current_datetime", side_effect=lambda system: system)
    def test_auto_routed_deepseek_falls_back_to_hf_with_its_tools_note(self, _mock_datetime):
        hf_chunks = [{
            "id": "chatcmpl_hf",
            "choices": [{
                "index": 0,
                "delta": {"content": "fallback text"},
                "finish_reason": "stop",
            }],
        }]
        hf_body = {
            "id": "chatcmpl_hf",
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": "fallback text"},
                "finish_reason": "stop",
            }],
        }
        client = _client(
            deepseek="fake-deepseek-key",  # nosec B106 - test fixture
            hf="fake-hf-key",  # nosec B106 - test fixture
        )
        hf_requests = []

        def handler(request):
            body = json.loads(request.content)
            if "deepseek" in request.url.host:
                return httpx.Response(503, json={"error": {"message": "down"}})
            hf_requests.append(body)
            if body.get("stream"):
                return _sse_response(hf_chunks)
            return httpx.Response(200, json=hf_body)

        async def scenario():
            created = await client.create_message(
                messages=MESSAGES,
                system="sys",
                tools=[TOOL],
                provider="huggingface",
            )
            events = [
                event
                async for event in client.stream_message(
                    messages=MESSAGES,
                    system="sys",
                    tools=[TOOL],
                )
            ]
            return created, events

        try:
            created, events = _run(_with_transport(httpx.MockTransport(handler), scenario))
        except Exception as exc:
            self.fail(f"auto-routed stream did not fall back: {exc}")
        self.assertEqual(events[0], {"type": "text", "text": "fallback text"})
        done = events[-1]
        self.assertEqual(done["type"], "message_done")
        self.assertEqual(done.get("content"), created["content"])
        self.assertEqual(done.get("id"), created["id"])
        create_body = next(body for body in hf_requests if not body.get("stream"))
        stream_body = dict(next(body for body in hf_requests if body.get("stream")))
        self.assertIs(stream_body.pop("stream", None), True)
        self.assertEqual(stream_body, create_body)
        self.assertIn(
            "Tool execution is currently unavailable in this mode.",
            json.dumps(stream_body),
        )
