"""#217b-1: stream_message matches create_message for Anthropic and OpenAI."""
from __future__ import annotations

import asyncio
import contextlib
import json
from unittest.mock import MagicMock, patch

import httpx
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from orchestration.agent_loop import _work_tokens
from orchestration.llm_client import LLMClient, TokenQuotaExceeded
from orchestration.llm_openai import OpenAIAPIError, OpenAIResponsesError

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
    client.hf_key = keys.get("hf")
    return client


async def _with_transport(transport, factory):
    async with httpx.AsyncClient(transport=transport) as http:
        with patch("orchestration.llm_client._get_http_client", return_value=http):
            return await factory()


def _sse(events, *, named=False):
    parts = []
    for event in events:
        if named and isinstance(event.get("type"), str):
            parts.append(f"event: {event['type']}\n")
        parts.append(f"data: {json.dumps(event)}\n\n")
    return "".join(parts).encode("utf-8")


def _sse_response(events, *, named=False):
    return httpx.Response(
        200,
        content=_sse(events, named=named),
        headers={"content-type": "text/event-stream"},
    )


def _anthropic_fixtures():
    citation = {
        "type": "web_search_result_location",
        "url": "https://example.com/weather",
        "title": "Nairobi weather",
        "cited_text": "Nairobi is sunny",
    }
    return [
        {
            "name": "text_end_turn",
            "events": [
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_text",
                        "type": "message",
                        "role": "assistant",
                        "content": [],
                        "model": "claude-sonnet-4-6",
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {
                            "input_tokens": 12,
                            "cache_creation_input_tokens": 3,
                            "cache_read_input_tokens": 5,
                            "output_tokens": 1,
                        },
                    },
                },
                {"type": "ping"},
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "Hello"},
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": " world"},
                },
                {"type": "content_block_stop", "index": 0},
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"output_tokens": 9},
                },
                {"type": "message_stop"},
            ],
            "body": {
                "id": "msg_text",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [{"type": "text", "text": "Hello world"}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {
                    "input_tokens": 12,
                    "cache_creation_input_tokens": 3,
                    "cache_read_input_tokens": 5,
                    "output_tokens": 9,
                },
            },
        },
        {
            "name": "text_then_tool_use",
            "events": [
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_tool",
                        "type": "message",
                        "role": "assistant",
                        "content": [],
                        "model": "claude-sonnet-4-6",
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {
                            "input_tokens": 20,
                            "cache_creation_input_tokens": 0,
                            "cache_read_input_tokens": 8,
                            "output_tokens": 1,
                        },
                    },
                },
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "Let me check."},
                },
                {"type": "content_block_stop", "index": 0},
                {
                    "type": "content_block_start",
                    "index": 1,
                    "content_block": {
                        "type": "tool_use",
                        "id": "toolu_01",
                        "name": "get_weather",
                        "input": {},
                    },
                },
                {
                    "type": "content_block_delta",
                    "index": 1,
                    "delta": {"type": "input_json_delta", "partial_json": '{"city":'},
                },
                {
                    "type": "content_block_delta",
                    "index": 1,
                    "delta": {"type": "input_json_delta", "partial_json": '"Nairobi"}'},
                },
                {"type": "content_block_stop", "index": 1},
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                    "usage": {"output_tokens": 14},
                },
                {"type": "message_stop"},
            ],
            "body": {
                "id": "msg_tool",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [
                    {"type": "text", "text": "Let me check."},
                    {
                        "type": "tool_use",
                        "id": "toolu_01",
                        "name": "get_weather",
                        "input": {"city": "Nairobi"},
                    },
                ],
                "stop_reason": "tool_use",
                "stop_sequence": None,
                "usage": {
                    "input_tokens": 20,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 8,
                    "output_tokens": 14,
                },
            },
        },
        {
            "name": "web_search_citations",
            "events": [
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_search",
                        "type": "message",
                        "role": "assistant",
                        "content": [],
                        "model": "claude-sonnet-4-6",
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {
                            "input_tokens": 30,
                            "cache_creation_input_tokens": 1,
                            "cache_read_input_tokens": 4,
                            "output_tokens": 2,
                        },
                    },
                },
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {
                        "type": "server_tool_use",
                        "id": "srvtoolu_01",
                        "name": "web_search",
                        "input": {},
                    },
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "input_json_delta", "partial_json": '{"query":'},
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "input_json_delta", "partial_json": '"weather in Nairobi"}'},
                },
                {"type": "content_block_stop", "index": 0},
                {
                    "type": "content_block_start",
                    "index": 1,
                    "content_block": {
                        "type": "web_search_tool_result",
                        "tool_use_id": "srvtoolu_01",
                        "content": [{
                            "type": "web_search_result",
                            "title": "Nairobi weather",
                            "url": "https://example.com/weather",
                            "encrypted_content": "enc-1",
                            "page_age": "2026-12-17",
                        }],
                    },
                },
                {"type": "content_block_stop", "index": 1},
                {
                    "type": "content_block_start",
                    "index": 2,
                    "content_block": {"type": "text", "text": "", "citations": None},
                },
                {
                    "type": "content_block_delta",
                    "index": 2,
                    "delta": {"type": "text_delta", "text": "Nairobi is sunny"},
                },
                {
                    "type": "content_block_delta",
                    "index": 2,
                    "delta": {"type": "citations_delta", "citation": citation},
                },
                {
                    "type": "content_block_delta",
                    "index": 2,
                    "delta": {"type": "text_delta", "text": "."},
                },
                {"type": "content_block_stop", "index": 2},
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {
                        "input_tokens": 32,
                        "output_tokens": 22,
                        "server_tool_use": {"web_search_requests": 1},
                    },
                },
                {"type": "message_stop"},
            ],
            "body": {
                "id": "msg_search",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [
                    {
                        "type": "server_tool_use",
                        "id": "srvtoolu_01",
                        "name": "web_search",
                        "input": {"query": "weather in Nairobi"},
                    },
                    {
                        "type": "web_search_tool_result",
                        "tool_use_id": "srvtoolu_01",
                        "content": [{
                            "type": "web_search_result",
                            "title": "Nairobi weather",
                            "url": "https://example.com/weather",
                            "encrypted_content": "enc-1",
                            "page_age": "2026-12-17",
                        }],
                    },
                    {
                        "type": "text",
                        "text": "Nairobi is sunny.",
                        "citations": [citation],
                    },
                ],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {
                    "input_tokens": 32,
                    "cache_creation_input_tokens": 1,
                    "cache_read_input_tokens": 4,
                    "output_tokens": 22,
                    "server_tool_use": {"web_search_requests": 1},
                },
            },
        },
        {
            "name": "pause_turn",
            "events": [
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_pause",
                        "type": "message",
                        "role": "assistant",
                        "content": [],
                        "model": "claude-sonnet-4-6",
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {
                            "input_tokens": 15,
                            "cache_creation_input_tokens": 0,
                            "cache_read_input_tokens": 0,
                            "output_tokens": 2,
                        },
                    },
                },
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "Searching the web"},
                },
                {"type": "content_block_stop", "index": 0},
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "pause_turn", "stop_sequence": None},
                    "usage": {"output_tokens": 8},
                },
                {"type": "message_stop"},
            ],
            "body": {
                "id": "msg_pause",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [{"type": "text", "text": "Searching the web"}],
                "stop_reason": "pause_turn",
                "stop_sequence": None,
                "usage": {
                    "input_tokens": 15,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0,
                    "output_tokens": 8,
                },
            },
        },
        {
            "name": "max_tokens",
            "events": [
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_max",
                        "type": "message",
                        "role": "assistant",
                        "content": [],
                        "model": "claude-sonnet-4-6",
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {
                            "input_tokens": 25,
                            "cache_creation_input_tokens": 0,
                            "cache_read_input_tokens": 0,
                            "output_tokens": 1,
                        },
                    },
                },
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "Once upon a"},
                },
                {"type": "content_block_stop", "index": 0},
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "max_tokens", "stop_sequence": None},
                    "usage": {"output_tokens": 4},
                },
                {"type": "message_stop"},
            ],
            "body": {
                "id": "msg_max",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [{"type": "text", "text": "Once upon a"}],
                "stop_reason": "max_tokens",
                "stop_sequence": None,
                "usage": {
                    "input_tokens": 25,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0,
                    "output_tokens": 4,
                },
            },
        },
        {
            "name": "thinking_then_text",
            "events": [
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_think",
                        "type": "message",
                        "role": "assistant",
                        "content": [],
                        "model": "claude-sonnet-4-6",
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {
                            "input_tokens": 18,
                            "cache_creation_input_tokens": 2,
                            "cache_read_input_tokens": 6,
                            "output_tokens": 1,
                        },
                    },
                },
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "thinking", "thinking": ""},
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "thinking_delta", "thinking": "Let me think."},
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "signature_delta", "signature": "sig-abc"},
                },
                {"type": "content_block_stop", "index": 0},
                {
                    "type": "content_block_start",
                    "index": 1,
                    "content_block": {"type": "text", "text": ""},
                },
                {
                    "type": "content_block_delta",
                    "index": 1,
                    "delta": {"type": "text_delta", "text": "42"},
                },
                {"type": "content_block_stop", "index": 1},
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"output_tokens": 11},
                },
                {"type": "message_stop"},
            ],
            "body": {
                "id": "msg_think",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [
                    {
                        "type": "thinking",
                        "thinking": "Let me think.",
                        "signature": "sig-abc",
                    },
                    {"type": "text", "text": "42"},
                ],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {
                    "input_tokens": 18,
                    "cache_creation_input_tokens": 2,
                    "cache_read_input_tokens": 6,
                    "output_tokens": 11,
                },
            },
        },
        {
            "name": "null_usage_fields",
            "events": [
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_null",
                        "type": "message",
                        "role": "assistant",
                        "content": [],
                        "model": "claude-sonnet-4-6",
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {
                            "input_tokens": 12,
                            "cache_creation_input_tokens": 3,
                            "cache_read_input_tokens": 5,
                            "output_tokens": 1,
                        },
                    },
                },
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "Hello"},
                },
                {"type": "content_block_stop", "index": 0},
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {
                        "input_tokens": None,
                        "server_tool_use": None,
                        "output_tokens": 9,
                    },
                },
                {"type": "message_stop"},
            ],
            "body": {
                "id": "msg_null",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [{"type": "text", "text": "Hello"}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {
                    "input_tokens": 12,
                    "cache_creation_input_tokens": 3,
                    "cache_read_input_tokens": 5,
                    "output_tokens": 9,
                },
            },
        },
        {
            "name": "tool_use_empty_json_delta",
            "events": [
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_tool_empty",
                        "type": "message",
                        "role": "assistant",
                        "content": [],
                        "model": "claude-sonnet-4-6",
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {
                            "input_tokens": 9,
                            "cache_creation_input_tokens": 0,
                            "cache_read_input_tokens": 0,
                            "output_tokens": 1,
                        },
                    },
                },
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {
                        "type": "tool_use",
                        "id": "toolu_empty",
                        "name": "get_weather",
                        "input": {},
                    },
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "input_json_delta", "partial_json": ""},
                },
                {"type": "content_block_stop", "index": 0},
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                    "usage": {"output_tokens": 3},
                },
                {"type": "message_stop"},
            ],
            "body": {
                "id": "msg_tool_empty",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [{
                    "type": "tool_use",
                    "id": "toolu_empty",
                    "name": "get_weather",
                    "input": {},
                }],
                "stop_reason": "tool_use",
                "stop_sequence": None,
                "usage": {
                    "input_tokens": 9,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0,
                    "output_tokens": 3,
                },
            },
        },
        {
            "name": "tool_use_no_json_delta",
            "events": [
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_tool_nodelta",
                        "type": "message",
                        "role": "assistant",
                        "content": [],
                        "model": "claude-sonnet-4-6",
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {
                            "input_tokens": 9,
                            "cache_creation_input_tokens": 0,
                            "cache_read_input_tokens": 0,
                            "output_tokens": 1,
                        },
                    },
                },
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {
                        "type": "tool_use",
                        "id": "toolu_nodelta",
                        "name": "get_weather",
                        "input": {},
                    },
                },
                {"type": "content_block_stop", "index": 0},
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                    "usage": {"output_tokens": 2},
                },
                {"type": "message_stop"},
            ],
            "body": {
                "id": "msg_tool_nodelta",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [{
                    "type": "tool_use",
                    "id": "toolu_nodelta",
                    "name": "get_weather",
                    "input": {},
                }],
                "stop_reason": "tool_use",
                "stop_sequence": None,
                "usage": {
                    "input_tokens": 9,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0,
                    "output_tokens": 2,
                },
            },
        },
        {
            "name": "text_existing_citations",
            "events": [
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_existing_citations",
                        "type": "message",
                        "role": "assistant",
                        "content": [],
                        "model": "claude-sonnet-4-6",
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {
                            "input_tokens": 10,
                            "cache_creation_input_tokens": 0,
                            "cache_read_input_tokens": 0,
                            "output_tokens": 1,
                        },
                    },
                },
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {
                        "type": "text",
                        "text": "",
                        "citations": [{
                            "type": "web_search_result_location",
                            "url": "https://example.com/a",
                            "title": "First",
                            "cited_text": "Nairobi",
                        }],
                    },
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "Nairobi is sunny."},
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {
                        "type": "citations_delta",
                        "citation": {
                            "type": "web_search_result_location",
                            "url": "https://example.com/b",
                            "title": "Second",
                            "cited_text": "sunny",
                        },
                    },
                },
                {"type": "content_block_stop", "index": 0},
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"output_tokens": 5},
                },
                {"type": "message_stop"},
            ],
            "body": {
                "id": "msg_existing_citations",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [{
                    "type": "text",
                    "text": "Nairobi is sunny.",
                    "citations": [
                        {
                            "type": "web_search_result_location",
                            "url": "https://example.com/a",
                            "title": "First",
                            "cited_text": "Nairobi",
                        },
                        {
                            "type": "web_search_result_location",
                            "url": "https://example.com/b",
                            "title": "Second",
                            "cited_text": "sunny",
                        },
                    ],
                }],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {
                    "input_tokens": 10,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0,
                    "output_tokens": 5,
                },
            },
        },
    ]


def _anthropic_fixture(name):
    return next(item for item in _anthropic_fixtures() if item["name"] == name)


class AnthropicParityTests(SimpleTestCase):
    def test_every_fixture_stream_matches_create_message(self):
        for fixture in _anthropic_fixtures():
            with self.subTest(case=fixture["name"]):
                def handler(request, fixture=fixture):
                    body = json.loads(request.content)
                    if body.get("stream"):
                        return _sse_response(fixture["events"], named=True)
                    return httpx.Response(200, json=fixture["body"])

                client = _client(anthropic="fake-anthropic-key")  # nosec B106 - test fixture

                async def scenario():
                    created = await client.create_message(
                        messages=MESSAGES,
                        system="sys",
                        tools=[TOOL],
                        temperature=0.3,
                        max_tokens=128,
                        provider="anthropic",
                    )
                    events = [
                        event
                        async for event in client.stream_message(
                            messages=MESSAGES,
                            system="sys",
                            tools=[TOOL],
                            temperature=0.3,
                            max_tokens=128,
                            provider="anthropic",
                        )
                    ]
                    return created, events

                created, events = _run(_with_transport(httpx.MockTransport(handler), scenario))
                done = events[-1]
                self.assertEqual(done["type"], "message_done")
                self.assertEqual(done.get("content"), created["content"])
                self.assertEqual(done.get("stop_reason"), created["stop_reason"])
                self.assertEqual(done.get("usage"), created["usage"])
                self.assertEqual(done.get("id"), created.get("id"))
                for previous in (0, 7):
                    self.assertEqual(
                        _work_tokens(done, previous),
                        _work_tokens(created, previous),
                    )
                visible_text = "".join(
                    block["text"] for block in created["content"]
                    if block.get("type") == "text"
                )
                streamed_text = "".join(
                    event["text"] for event in events if event["type"] == "text"
                )
                self.assertEqual(streamed_text, visible_text)

    def test_tool_event_types_are_kept(self):
        fixture = _anthropic_fixture("text_then_tool_use")

        def handler(request):
            return _sse_response(fixture["events"], named=True)

        client = _client(anthropic="fake-anthropic-key")  # nosec B106 - test fixture

        async def scenario():
            return [
                event
                async for event in client.stream_message(
                    messages=MESSAGES,
                    system="sys",
                    tools=[TOOL],
                    provider="anthropic",
                )
            ]

        events = _run(_with_transport(httpx.MockTransport(handler), scenario))
        self.assertEqual(
            [event["type"] for event in events],
            [
                "text",
                "tool_use_start",
                "tool_use_input",
                "tool_use_input",
                "tool_use_end",
                "message_done",
            ],
        )
        self.assertEqual(events[4]["input"], {"city": "Nairobi"})

    def test_null_usage_fields_do_not_overwrite_real_values(self):
        fixture = _anthropic_fixture("null_usage_fields")

        def handler(request):
            body = json.loads(request.content)
            if body.get("stream"):
                return _sse_response(fixture["events"], named=True)
            return httpx.Response(200, json=fixture["body"])

        client = _client(anthropic="fake-anthropic-key")  # nosec B106 - test fixture

        async def scenario():
            created = await client.create_message(
                messages=MESSAGES, system="sys", provider="anthropic",
            )
            events = [
                event
                async for event in client.stream_message(
                    messages=MESSAGES, system="sys", provider="anthropic",
                )
            ]
            return created, events

        created, events = _run(_with_transport(httpx.MockTransport(handler), scenario))
        done = events[-1]
        self.assertEqual(done["usage"], created["usage"])
        self.assertEqual(done["usage"]["input_tokens"], 12)
        self.assertNotIn("server_tool_use", done["usage"])
        for previous in (0, 5):
            self.assertEqual(
                _work_tokens(done, previous),
                _work_tokens(created, previous),
            )

    def test_tool_use_empty_and_missing_json_deltas_give_empty_input(self):
        for name in ("tool_use_empty_json_delta", "tool_use_no_json_delta"):
            with self.subTest(case=name):
                fixture = _anthropic_fixture(name)

                def handler(request, fixture=fixture):
                    body = json.loads(request.content)
                    if body.get("stream"):
                        return _sse_response(fixture["events"], named=True)
                    return httpx.Response(200, json=fixture["body"])

                client = _client(anthropic="fake-anthropic-key")  # nosec B106 - test fixture

                async def scenario():
                    created = await client.create_message(
                        messages=MESSAGES,
                        system="sys",
                        tools=[TOOL],
                        provider="anthropic",
                    )
                    events = [
                        event
                        async for event in client.stream_message(
                            messages=MESSAGES,
                            system="sys",
                            tools=[TOOL],
                            provider="anthropic",
                        )
                    ]
                    return created, events

                created, events = _run(_with_transport(httpx.MockTransport(handler), scenario))
                ended = next(event for event in events if event["type"] == "tool_use_end")
                self.assertEqual(ended["input"], {})
                self.assertEqual(events[-1]["content"], created["content"])
                self.assertEqual(events[-1]["content"][0]["input"], {})

    def test_null_and_existing_citations_are_preserved(self):
        for name in ("web_search_citations", "text_existing_citations"):
            with self.subTest(case=name):
                fixture = _anthropic_fixture(name)

                def handler(request, fixture=fixture):
                    return _sse_response(fixture["events"], named=True)

                client = _client(anthropic="fake-anthropic-key")  # nosec B106 - test fixture

                async def scenario():
                    return [
                        event
                        async for event in client.stream_message(
                            messages=MESSAGES,
                            system="sys",
                            provider="anthropic",
                        )
                    ]

                try:
                    events = _run(_with_transport(httpx.MockTransport(handler), scenario))
                except Exception as exc:
                    self.fail(f"{name} stream raised: {exc}")
                self.assertEqual(events[-1]["content"], fixture["body"]["content"])


class UncitedTextTests(SimpleTestCase):
    def test_uncited_text_block_keeps_null_citations(self):
        body = {
            "id": "msg_uncited",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "Hello.", "citations": None}],
            "model": "claude-sonnet-4-6",
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 5, "output_tokens": 2},
        }
        events = [
            {"type": "message_start", "message": dict(body, content=[], stop_reason=None,
                                                      usage={"input_tokens": 5, "output_tokens": 1})},
            {"type": "content_block_start", "index": 0,
             "content_block": {"type": "text", "text": "", "citations": None}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hello."}},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
             "usage": {"output_tokens": 2}},
            {"type": "message_stop"},
        ]
        client = _client(anthropic="fake-anthropic-key")  # nosec B106 - test fixture

        async def created():
            return await client.create_message(messages=MESSAGES, system="sys", provider="anthropic")

        async def streamed():
            return [
                event
                async for event in client.stream_message(
                    messages=MESSAGES, system="sys", provider="anthropic",
                )
            ]

        create_result = _run(_with_transport(
            httpx.MockTransport(lambda request: httpx.Response(200, json=body)), created,
        ))
        stream_events = _run(_with_transport(
            httpx.MockTransport(lambda request: _sse_response(events, named=True)), streamed,
        ))
        self.assertEqual(stream_events[-1]["content"], create_result["content"])
        self.assertIsNone(stream_events[-1]["content"][0]["citations"])


class AnthropicErrorTests(SimpleTestCase):
    def test_in_stream_error_raises_the_create_message_exception(self):
        error_body = {
            "type": "error",
            "error": {"type": "overloaded_error", "message": "Overloaded"},
        }
        events = [
            {
                "type": "message_start",
                "message": {
                    "id": "msg_err",
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": "claude-sonnet-4-6",
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 5, "output_tokens": 1},
                },
            },
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "Half"},
            },
            {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}},
        ]

        def handler(request):
            body = json.loads(request.content)
            if body.get("stream"):
                return _sse_response(events, named=True)
            return httpx.Response(529, json=error_body)

        client = _client(anthropic="fake-anthropic-key")  # nosec B106 - test fixture

        async def create_failure():
            try:
                await client.create_message(
                    messages=MESSAGES, system="sys", provider="anthropic",
                )
            except Exception as exc:
                return exc
            return None

        create_exc = _run(_with_transport(httpx.MockTransport(handler), create_failure))
        self.assertIsNotNone(create_exc)

        emitted = []

        async def collect():
            async for event in client.stream_message(
                messages=MESSAGES, system="sys", provider="anthropic",
            ):
                emitted.append(event)

        with self.assertRaises(Exception) as raised:
            _run(_with_transport(httpx.MockTransport(handler), collect))
        self.assertIs(type(raised.exception), type(create_exc))
        self.assertEqual(str(raised.exception), "Anthropic stream_message Error 200: overloaded_error")
        self.assertNotIn("message_done", [event["type"] for event in emitted])

    def test_stream_cut_before_message_stop_raises(self):
        fixture = _anthropic_fixture("text_end_turn")
        events = [
            event for event in fixture["events"]
            if event["type"] != "message_stop"
        ]

        def handler(request):
            return _sse_response(events, named=True)

        client = _client(anthropic="fake-anthropic-key")  # nosec B106 - test fixture
        emitted = []

        async def collect():
            async for event in client.stream_message(
                messages=MESSAGES, system="sys", provider="anthropic",
            ):
                emitted.append(event)

        with self.assertRaises(Exception) as raised:
            _run(_with_transport(httpx.MockTransport(handler), collect))
        self.assertIn("message_stop", str(raised.exception))
        self.assertNotIn("message_done", [event["type"] for event in emitted])


class GuardTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    @override_settings(LLM_TOKEN_LIMIT_PER_USER_PER_HOUR=10, LLM_TOKEN_QUOTA_ENABLED=True)
    def test_stream_message_refuses_a_user_over_quota(self):
        client = _client(anthropic="fake-anthropic-key")  # nosec B106 - test fixture
        called = []
        fixture = _anthropic_fixture("text_end_turn")

        def handler(request):
            called.append(request.url)
            return _sse_response(fixture["events"], named=True)

        with patch("orchestration.llm_client.time.time", return_value=1_700_000_000.0):
            client.record_work_tokens(50, 4242)

            async def collect():
                return [
                    event
                    async for event in client.stream_message(
                        messages=MESSAGES,
                        system="sys",
                        provider="anthropic",
                        user_id=4242,
                    )
                ]

            with self.assertRaises(TokenQuotaExceeded):
                _run(_with_transport(httpx.MockTransport(handler), collect))
            with self.assertRaises(TokenQuotaExceeded) as raised:
                _run(_with_transport(httpx.MockTransport(handler), collect))
            self.assertEqual(raised.exception.reason, "limit")
        self.assertEqual(called, [])

    def test_stream_message_injects_the_date_like_create_message(self):
        anthropic = _anthropic_fixture("text_end_turn")
        openai = _openai_fixtures()[0]

        def anthropic_handler(request):
            body = json.loads(request.content)
            if body.get("stream"):
                return _sse_response(anthropic["events"], named=True)
            return httpx.Response(200, json=anthropic["body"])

        def openai_handler(request):
            body = json.loads(request.content)
            if body.get("stream"):
                return _sse_response(openai["events"])
            return httpx.Response(200, json=openai["body"])

        for provider, handler, field in (
            ("anthropic", anthropic_handler, "system"),
            ("openai", openai_handler, "instructions"),
        ):
            with self.subTest(provider=provider):
                captured = []

                def capture(request, handler=handler):
                    body = json.loads(request.content)
                    captured.append(body)
                    return handler(request)

                client = _client(**{provider: "fake-key"})  # nosec B106 - test fixture

                async def scenario():
                    await client.create_message(
                        messages=MESSAGES,
                        system="STATIC SYSTEM TEXT",
                        provider=provider,
                    )
                    return [
                        event
                        async for event in client.stream_message(
                            messages=MESSAGES,
                            system="STATIC SYSTEM TEXT",
                            provider=provider,
                        )
                    ]

                _run(_with_transport(httpx.MockTransport(capture), scenario))
                create_body = next(body for body in captured if not body.get("stream"))
                stream_body = next(body for body in captured if body.get("stream"))
                self.assertIn(
                    "Current date and time:", json.dumps(create_body[field]),
                )
                self.assertIn(
                    "Current date and time:", json.dumps(stream_body[field]),
                )

    def test_stream_message_resolves_the_default_model_like_create_message(self):
        anthropic = _anthropic_fixture("text_end_turn")
        openai = _openai_fixtures()[0]

        def anthropic_handler(request):
            body = json.loads(request.content)
            if body.get("stream"):
                return _sse_response(anthropic["events"], named=True)
            return httpx.Response(200, json=anthropic["body"])

        def openai_handler(request):
            body = json.loads(request.content)
            if body.get("stream"):
                return _sse_response(openai["events"])
            return httpx.Response(200, json=openai["body"])

        for provider, handler, expected in (
            ("anthropic", anthropic_handler, "claude-sonnet-4-6"),
            ("openai", openai_handler, "gpt-6.1-sol"),
        ):
            with self.subTest(provider=provider):
                captured = []

                def capture(request, handler=handler):
                    body = json.loads(request.content)
                    captured.append(body)
                    return handler(request)

                client = _client(**{provider: "fake-key"})  # nosec B106 - test fixture

                async def scenario():
                    await client.create_message(
                        messages=MESSAGES,
                        system="sys",
                        provider=provider,
                        model="not-in-the-catalog",
                    )
                    return [
                        event
                        async for event in client.stream_message(
                            messages=MESSAGES,
                            system="sys",
                            provider=provider,
                            model="not-in-the-catalog",
                        )
                    ]

                _run(_with_transport(httpx.MockTransport(capture), scenario))
                create_model = next(
                    body["model"] for body in captured if not body.get("stream")
                )
                stream_model = next(
                    body["model"] for body in captured if body.get("stream")
                )
                self.assertEqual(create_model, expected)
                self.assertEqual(stream_model, create_model)


class FallbackUsageTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    @override_settings(LLM_DEFAULT_PROVIDER="")
    def test_fallback_usage_is_charged_once_by_the_caller(self):
        client = _client(
            anthropic="fake-anthropic-key",  # nosec B106 - test fixture
            hf="fake-hf-key",  # nosec B106 - test fixture
        )

        def handler(request):
            if "anthropic" in request.url.host:
                return httpx.Response(
                    529,
                    json={"type": "error", "error": {
                        "type": "overloaded_error", "message": "busy",
                    }},
                )
            return httpx.Response(
                200,
                content=(
                    b'data: {"choices":[{"delta":{"content":"fallback text"}}]}\n\n'
                    b"data: [DONE]\n\n"
                ),
                headers={"content-type": "text/event-stream"},
            )

        client._record_token_usage = MagicMock()

        async def scenario():
            return [
                event
                async for event in client.stream_message(
                    messages=MESSAGES,
                    system="sys",
                    user_id=77,
                )
            ]

        events = _run(_with_transport(httpx.MockTransport(handler), scenario))
        self.assertEqual(events[0], {"type": "text", "text": "fallback text"})
        done = events[-1]
        self.assertEqual(done["type"], "message_done")
        self.assertEqual(client._record_token_usage.call_count, 0)

        work, _ = _work_tokens(done, 0)
        self.assertGreater(work, 0)
        client.record_work_tokens(work, 77)
        client._record_token_usage.assert_called_once_with(work, 77)

    @override_settings(LLM_DEFAULT_PROVIDER="")
    def test_fallback_before_first_text_returns_the_next_provider_reply(self):
        client = _client(
            anthropic="fake-anthropic-key",  # nosec B106 - test fixture
            hf="fake-hf-key",  # nosec B106 - test fixture
        )

        def handler(request):
            if "anthropic" in request.url.host:
                return httpx.Response(
                    529,
                    json={"type": "error", "error": {
                        "type": "overloaded_error", "message": "busy",
                    }},
                )
            return httpx.Response(
                200,
                content=(
                    b'data: {"choices":[{"delta":{"content":"from fallback"}}]}\n\n'
                    b"data: [DONE]\n\n"
                ),
                headers={"content-type": "text/event-stream"},
            )

        async def scenario():
            return [
                event
                async for event in client.stream_message(
                    messages=MESSAGES,
                    system="sys",
                )
            ]

        try:
            events = _run(_with_transport(httpx.MockTransport(handler), scenario))
        except Exception as exc:
            self.fail(f"fallback did not run: {exc}")
        self.assertEqual(events[0], {"type": "text", "text": "from fallback"})
        self.assertEqual(events[-1]["type"], "message_done")

    @override_settings(LLM_DEFAULT_PROVIDER="")
    def test_fallback_only_before_first_text(self):
        client = _client(
            anthropic="fake-anthropic-key",  # nosec B106 - test fixture
            hf="fake-hf-key",  # nosec B106 - test fixture
        )
        hf_calls = []

        def handler(request):
            if "anthropic" in request.url.host:
                return _sse_response([
                    {
                        "type": "message_start",
                        "message": {
                            "id": "msg_mid",
                            "type": "message",
                            "role": "assistant",
                            "content": [],
                            "model": "claude-sonnet-4-6",
                            "stop_reason": None,
                            "stop_sequence": None,
                            "usage": {"input_tokens": 5, "output_tokens": 1},
                        },
                    },
                    {
                        "type": "content_block_start",
                        "index": 0,
                        "content_block": {"type": "text", "text": ""},
                    },
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": "partial"},
                    },
                    {
                        "type": "error",
                        "error": {"type": "overloaded_error", "message": "busy"},
                    },
                ], named=True)
            hf_calls.append(request)
            return httpx.Response(
                200,
                content=(
                    b'data: {"choices":[{"delta":{"content":"duplicate"}}]}\n\n'
                    b"data: [DONE]\n\n"
                ),
                headers={"content-type": "text/event-stream"},
            )

        emitted = []

        async def collect():
            async for event in client.stream_message(
                messages=MESSAGES,
                system="sys",
            ):
                emitted.append(event)

        with self.assertRaises(Exception) as raised:
            _run(_with_transport(httpx.MockTransport(handler), collect))
        self.assertIn("overloaded_error", str(raised.exception))
        self.assertEqual(hf_calls, [])
        self.assertEqual(emitted, [{"type": "text", "text": "partial"}])

    @override_settings(LLM_DEFAULT_PROVIDER="")
    def test_no_fallback_after_tool_use_start_event(self):
        client = _client(
            anthropic="fake-anthropic-key",  # nosec B106 - test fixture
            hf="fake-hf-key",  # nosec B106 - test fixture
        )
        hf_calls = []

        def handler(request):
            if "anthropic" in request.url.host:
                return _sse_response([
                    {
                        "type": "message_start",
                        "message": {
                            "id": "msg_tool_start",
                            "type": "message",
                            "role": "assistant",
                            "content": [],
                            "model": "claude-sonnet-4-6",
                            "stop_reason": None,
                            "stop_sequence": None,
                            "usage": {"input_tokens": 5, "output_tokens": 1},
                        },
                    },
                    {
                        "type": "content_block_start",
                        "index": 0,
                        "content_block": {
                            "type": "tool_use",
                            "id": "toolu_1",
                            "name": "get_weather",
                            "input": {},
                        },
                    },
                    {
                        "type": "error",
                        "error": {"type": "overloaded_error", "message": "busy"},
                    },
                ], named=True)
            hf_calls.append(request)
            return httpx.Response(
                200,
                content=(
                    b'data: {"choices":[{"delta":{"content":"duplicate"}}]}\n\n'
                    b"data: [DONE]\n\n"
                ),
                headers={"content-type": "text/event-stream"},
            )

        emitted = []

        async def collect():
            async for event in client.stream_message(
                messages=MESSAGES,
                system="sys",
            ):
                emitted.append(event)

        with self.assertRaises(Exception) as raised:
            _run(_with_transport(httpx.MockTransport(handler), collect))
        self.assertIn("overloaded_error", str(raised.exception))
        self.assertEqual(hf_calls, [])
        self.assertEqual(emitted[0]["type"], "tool_use_start")
        self.assertEqual(emitted[-1]["type"], "tool_use_start")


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

    def test_early_close_releases_the_http_connection(self):
        anthropic_events = _anthropic_fixture("text_end_turn")["events"]
        openai_events = _openai_fixtures()[0]["events"]
        for style in ("aclose", "aclosing_break"):
            with self.subTest(provider="anthropic", style=style):
                self._check("anthropic", _sse(anthropic_events, named=True), style)
            with self.subTest(provider="openai", style=style):
                self._check("openai", _sse(openai_events), style)


def _openai_fixtures():
    def response(output, *, status="completed", incomplete=None, usage=None):
        return {
            "id": "resp_1",
            "object": "response",
            "status": status,
            "incomplete_details": {"reason": incomplete} if incomplete else None,
            "model": "gpt-6.1-sol",
            "output": output,
            "usage": usage or {
                "input_tokens": 20,
                "input_tokens_details": {
                    "cached_tokens": 5,
                    "cache_write_tokens": 2,
                },
                "output_tokens": 9,
            },
        }

    reasoning = {
        "type": "reasoning",
        "id": "rs_1",
        "summary": [],
        "content": [],
        "encrypted_content": "enc-rs_1",
    }
    tool = {
        "type": "function_call",
        "id": "fc_1",
        "call_id": "call_1",
        "name": "get_weather",
        "arguments": '{"city":"Nairobi"}',
        "status": "completed",
    }

    def text_message(text):
        return {
            "type": "message",
            "id": "msg_1",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        }

    text_body = response([text_message("Hello world")])
    tool_body = response([text_message("Let me check."), tool])
    max_body = response(
        [text_message("Once upon a")],
        status="incomplete",
        incomplete="max_output_tokens",
    )
    reasoning_body = response([reasoning, text_message("42")])
    web_search_body = response([
        {
            "type": "web_search_call",
            "id": "ws_1",
            "status": "completed",
            "action": {"type": "search", "query": "weather in Nairobi"},
        },
        {
            "type": "message",
            "id": "msg_search",
            "role": "assistant",
            "status": "completed",
            "content": [{
                "type": "output_text",
                "text": "Nairobi is sunny.",
                "annotations": [{
                    "type": "url_citation",
                    "url": "https://example.com/weather",
                    "title": "Nairobi weather",
                    "start_index": 0,
                    "end_index": 17,
                }],
            }],
        },
    ])

    return [
        {
            "name": "text_end_turn",
            "body": text_body,
            "events": [
                {"type": "response.output_text.delta", "output_index": 0, "delta": "Hello"},
                {"type": "response.output_text.delta", "output_index": 0, "delta": " world"},
                {"type": "response.completed", "response": text_body},
            ],
        },
        {
            "name": "text_then_tool_use",
            "body": tool_body,
            "events": [
                {"type": "response.output_text.delta", "output_index": 0, "delta": "Let me check."},
                {"type": "response.function_call_arguments.delta", "output_index": 1, "delta": '{"city":'},
                {"type": "response.function_call_arguments.delta", "output_index": 1, "delta": '"Nairobi"}'},
                {"type": "response.completed", "response": tool_body},
            ],
        },
        {
            "name": "max_tokens",
            "body": max_body,
            "events": [
                {"type": "response.output_text.delta", "output_index": 0, "delta": "Once upon a"},
                {"type": "response.incomplete", "response": max_body},
            ],
        },
        {
            "name": "reasoning_then_text",
            "body": reasoning_body,
            "events": [
                {"type": "response.output_text.delta", "output_index": 1, "delta": "4"},
                {"type": "response.output_text.delta", "output_index": 1, "delta": "2"},
                {"type": "response.completed", "response": reasoning_body},
            ],
        },
        {
            "name": "web_search_citations",
            "body": web_search_body,
            "events": [
                {
                    "type": "response.output_text.delta",
                    "output_index": 1,
                    "delta": "Nairobi is sunny.",
                },
                {"type": "response.completed", "response": web_search_body},
            ],
        },
    ]


class OpenAIParityTests(SimpleTestCase):
    def test_every_fixture_stream_matches_create_message(self):
        for fixture in _openai_fixtures():
            with self.subTest(case=fixture["name"]):
                def handler(request, fixture=fixture):
                    body = json.loads(request.content)
                    if body.get("stream"):
                        return _sse_response(fixture["events"])
                    return httpx.Response(200, json=fixture["body"])

                client = _client(openai="fake-openai-key")  # nosec B106 - test fixture

                async def scenario():
                    created = await client.create_message(
                        messages=MESSAGES,
                        system="sys",
                        tools=[TOOL],
                        temperature=0.3,
                        max_tokens=128,
                        provider="openai",
                    )
                    events = [
                        event
                        async for event in client.stream_message(
                            messages=MESSAGES,
                            system="sys",
                            tools=[TOOL],
                            temperature=0.3,
                            max_tokens=128,
                            provider="openai",
                        )
                    ]
                    return created, events

                created, events = _run(_with_transport(httpx.MockTransport(handler), scenario))
                done = events[-1]
                self.assertEqual(done["type"], "message_done")
                self.assertEqual(done.get("content"), created["content"])
                self.assertEqual(done.get("stop_reason"), created["stop_reason"])
                self.assertEqual(done.get("usage"), created["usage"])
                self.assertEqual(done.get("id"), created.get("id"))
                for previous in (0, 7):
                    self.assertEqual(
                        _work_tokens(done, previous),
                        _work_tokens(created, previous),
                    )

    def test_in_stream_error_raises_the_create_message_class(self):
        error_body = {
            "error": {
                "type": "rate_limit_error",
                "code": "rate_limit_exceeded",
                "message": "secret",
            },
        }
        events = [{
            "type": "error",
            "code": "rate_limit_exceeded",
            "message": "org-secret",
            "param": None,
        }]

        def handler(request):
            body = json.loads(request.content)
            if body.get("stream"):
                return _sse_response(events)
            return httpx.Response(429, json=error_body)

        client = _client(openai="fake-openai-key")  # nosec B106 - test fixture

        async def create_failure():
            try:
                await client.create_message(
                    messages=MESSAGES, system="sys", provider="openai",
                )
            except Exception as exc:
                return exc
            return None

        create_exc = _run(_with_transport(httpx.MockTransport(handler), create_failure))
        self.assertIsInstance(create_exc, OpenAIAPIError)
        emitted = []

        async def collect():
            async for event in client.stream_message(
                messages=MESSAGES, system="sys", provider="openai",
            ):
                emitted.append(event)

        with self.assertRaises(OpenAIResponsesError) as raised:
            _run(_with_transport(httpx.MockTransport(handler), collect))
        self.assertIs(type(raised.exception), type(create_exc))
        self.assertIsInstance(raised.exception, OpenAIAPIError)
        self.assertEqual(
            str(raised.exception), "OpenAI stream error: rate_limit_exceeded.",
        )
        self.assertNotIn("org-secret", str(raised.exception))
        self.assertNotIn("message_done", [event["type"] for event in emitted])

    def test_nested_error_shape_is_still_supported(self):
        events = [{
            "type": "error",
            "error": {
                "type": "server_error",
                "code": "boom",
                "message": "org-secret",
            },
        }]

        def handler(request):
            return _sse_response(events)

        client = _client(openai="fake-openai-key")  # nosec B106 - test fixture

        async def collect():
            return [
                event
                async for event in client.stream_message(
                    messages=MESSAGES, system="sys", provider="openai",
                )
            ]

        with self.assertRaises(OpenAIResponsesError) as raised:
            _run(_with_transport(httpx.MockTransport(handler), collect))
        self.assertEqual(
            str(raised.exception), "OpenAI stream error: server_error/boom.",
        )
        self.assertNotIn("org-secret", str(raised.exception))

    def test_stream_cut_before_terminal_raises(self):
        fixture = _openai_fixtures()[0]
        events = [
            event for event in fixture["events"]
            if event["type"] != "response.completed"
        ]

        def handler(request):
            return _sse_response(events)

        client = _client(openai="fake-openai-key")  # nosec B106 - test fixture
        emitted = []

        async def collect():
            async for event in client.stream_message(
                messages=MESSAGES, system="sys", provider="openai",
            ):
                emitted.append(event)

        with self.assertRaises(OpenAIResponsesError):
            _run(_with_transport(httpx.MockTransport(handler), collect))
        self.assertNotIn("message_done", [event["type"] for event in emitted])


_MID_STREAM_FIRST_CHUNK = {
    "anthropic": _sse([
        {"type": "message_start", "message": {
            "id": "msg_cut", "type": "message", "role": "assistant", "content": [],
            "model": "claude-sonnet-4-6", "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 5, "output_tokens": 1},
        }},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Partial"}},
    ], named=True),
    "openai": _sse([
        {"type": "response.output_text.delta", "output_index": 0, "delta": "Partial"},
    ]),
}


class _FailingBodyStream(httpx.AsyncByteStream):
    """A response body that sends one chunk, then fails as the connection would mid-read."""

    def __init__(self, first_chunk, failure_type):
        self._first_chunk = first_chunk
        self._failure_type = failure_type

    async def __aiter__(self):
        yield self._first_chunk
        raise self._failure_type("read failed")

    async def aclose(self):
        pass


class TransportErrorTests(SimpleTestCase):
    def test_read_errors_and_timeouts_raise_the_create_message_class(self):
        for provider in ("anthropic", "openai"):
            for failure_type in (httpx.ReadError, httpx.ReadTimeout):
                with self.subTest(provider=provider, failure=failure_type.__name__):
                    def handler(request, failure_type=failure_type, provider=provider):
                        return httpx.Response(
                            200,
                            headers={"content-type": "text/event-stream"},
                            stream=_FailingBodyStream(_MID_STREAM_FIRST_CHUNK[provider], failure_type),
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
                    self.assertNotIn(
                        "message_done", [event["type"] for event in emitted],
                    )
                    self.assertIn("text", [event["type"] for event in emitted])
