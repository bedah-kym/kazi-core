"""The length of a reply follows the model, the turn's budget and the person's hour (#491)."""
from __future__ import annotations

import asyncio
import contextlib
import json
import time
from unittest.mock import AsyncMock, patch

import httpx
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from orchestration.agent_loop import LENGTH_LIMIT_NOTE, _run_sub_agent, reset_circuit_breakers, run_agent_loop
from orchestration.fake_provider import FakeDeepSeek, reply
from orchestration.llm_client import LLMClient, TokenQuotaExceeded, _read_hourly_usage
from orchestration.llm_openai import iter_responses_stream
from orchestration.reply_length import close_code_block, cut_by_us, read_again, reply_ceiling
from orchestration.token_stream import ModelStep

MESSAGES = [{"role": "user", "content": "hi"}]
_run_helper = _run_sub_agent
LIMIT_FIELD = {"openai": "max_output_tokens"}
WEATHER = [{"name": "get_weather", "description": "Weather.", "input_schema": {"type": "object"}}]


def _client(**keys):
    client = LLMClient()
    for provider in ("anthropic", "openai", "deepseek", "hf"):
        setattr(client, f"{provider}_key", keys.get(provider))
    client.deepseek_model = "deepseek-v4-flash"  # not what this machine's settings say
    return client


def _done(provider, stream):
    """A short, whole answer in the provider's own shape."""
    if provider == "anthropic":
        if not stream:
            return httpx.Response(200, json={
                "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                "usage": {"input_tokens": 5, "output_tokens": 2},
            })
        events = [
            {"type": "message_start", "message": {"id": "m", "usage": {"input_tokens": 5}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}},
            {"type": "message_stop"},
        ]
    elif provider == "openai":
        body = {
            "id": "r", "status": "completed", "usage": {"input_tokens": 5, "output_tokens": 2},
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}],
        }
        if not stream:
            return httpx.Response(200, json=body)
        events = [{"type": "response.completed", "response": body}]
    else:
        usage = {"prompt_tokens": 5, "completion_tokens": 2}
        if not stream:
            return httpx.Response(200, json={
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "usage": usage,
            })
        events = [{"choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}], "usage": usage}]
    return httpx.Response(
        200, headers={"content-type": "text/event-stream"},
        text="".join(f"data: {json.dumps(event)}\n\n" for event in events),
    )


def _provider_of(request):
    host = request.url.host
    return next((name for name in ("anthropic", "openai", "deepseek") if name in host), "huggingface")


class _Wire:
    """Answers every provider and keeps the limit of each request that left."""

    def __init__(self, *failing):
        self.failing = failing
        self.asked = []

    def __call__(self, request):
        provider = _provider_of(request)
        body = json.loads(request.content)
        self.asked.append((provider, body[LIMIT_FIELD.get(provider, "max_tokens")]))
        if provider in self.failing:
            return httpx.Response(500, json={"error": {"message": "down"}})
        return _done(provider, bool(body.get("stream")))


def _ask(client, wire, *, stream, **request):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as http:
            with patch("orchestration.llm_client._get_http_client", return_value=http):
                if not stream:
                    return await client.create_message(messages=MESSAGES, **request)
                return [event async for event in client.stream_message(messages=MESSAGES, **request)][-1]
    return asyncio.run(go())


class _Pictures:
    """The pictures of a turn, as far as the client uses them."""
    shown = False
    user_id = None

    async def load(self):
        return ["picture"]

    async def put_in(self, messages, sees, refused=False):
        return messages, False

    def drop(self):
        raise AssertionError("no picture was refused")


class EachModelsOwnLimitTests(SimpleTestCase):
    def _both_ways(self, client, expected, *, failing=(), **request):
        for stream in (False, True):
            with self.subTest(stream=stream, expected=expected):
                wire = _Wire(*failing)
                answer = _ask(client, wire, stream=stream, **request)
                self.assertEqual(wire.asked, expected)
                self.assertEqual(answer["reply_limit"]["tokens"], expected[-1][1])

    def test_a_known_model_gets_its_own_limit(self):
        client = _client(anthropic="fake", openai="fake", deepseek="fake")
        for provider, model, limit in (
            ("deepseek", "deepseek-v4-pro", 384_000),
            ("deepseek", "deepseek-v4-flash", 384_000),
            ("deepseek", "deepseek-v4-flash-vision-exp", 384_000),
            ("anthropic", "claude-sonnet-4-6", 128_000),
            ("anthropic", "claude-haiku-4-5-20251001", 64_000),
            ("openai", "gpt-6.1-sol", 128_000),
            ("openai", "gpt-6.3-astra", 128_000),
            ("openai", "gpt-6.1-terra", 128_000),
        ):
            self._both_ways(client, [(provider, limit)], provider=provider, model=model, max_tokens=1_000_000)

    def test_a_model_that_is_not_in_the_catalog_gets_4096(self):
        client = _client(anthropic="fake", deepseek="fake", hf="fake")
        client.claude_model, client.deepseek_model = "claude-unheard-of", "deepseek-unheard-of"
        for provider in ("anthropic", "deepseek", "huggingface"):
            self._both_ways(client, [(provider, 4096)], provider=provider, max_tokens=32_000)

    def test_a_shorter_reply_than_the_model_allows_stays_as_it_was_asked(self):
        self._both_ways(
            _client(deepseek="fake"), [("deepseek", 700)], provider="deepseek", max_tokens=700,
        )

    @override_settings(LLM_DEFAULT_PROVIDER="anthropic")
    def test_after_a_switch_to_another_provider_the_limit_is_the_new_models(self):
        client = _client(anthropic="fake", deepseek="fake")
        client.claude_model, client.deepseek_model = "claude-haiku-4-5-20251001", "deepseek-v4-pro"
        self._both_ways(
            client, [("anthropic", 64_000), ("deepseek", 100_000)], failing=("anthropic",), max_tokens=100_000,
        )

    @override_settings(LLM_DEFAULT_PROVIDER="anthropic", ANTHROPIC_API_KEY="fake", DEEPSEEK_API_KEY="fake")
    def test_a_model_that_is_picked_because_it_sees_pictures_gets_its_own_limit(self):
        client = _client(anthropic="fake", deepseek="fake")
        client.claude_model = "claude-haiku-4-5-20251001"
        self._both_ways(client, [("deepseek", 100_000)], max_tokens=100_000, pictures=_Pictures())


class HourLimitTests(SimpleTestCase):
    def _hour(self, client, used):
        return patch.object(client, "_get_user_token_budget", new=AsyncMock(
            return_value={"limit": 200_000, "used": used, "exempt": False},
        ))

    @override_settings(LLM_TOKEN_QUOTA_ENABLED=True)
    def test_a_reply_is_no_longer_than_what_is_left_of_the_hour(self):
        client = _client(deepseek="fake")
        for used, limit, by in ((190_000, 10_000, "hour"), (199_000, 4096, "hour"), (0, 32_000, "caller")):
            for stream in (False, True):
                with self.subTest(used=used, stream=stream), self._hour(client, used):
                    wire = _Wire()
                    answer = _ask(client, wire, stream=stream, provider="deepseek", max_tokens=32_000, user_id=7)
                    self.assertEqual(wire.asked, [("deepseek", limit)])
                    self.assertEqual(answer["reply_limit"], {"tokens": limit, "by": by})

    @override_settings(LLM_TOKEN_QUOTA_ENABLED=True)
    def test_nothing_is_asked_while_the_hour_cannot_be_read(self):
        client = _client(deepseek="fake")
        for stream in (False, True):
            wire = _Wire()
            with self.subTest(stream=stream), self._hour(client, None), self.assertRaises(TokenQuotaExceeded):
                _ask(client, wire, stream=stream, provider="deepseek", max_tokens=32_000, user_id=7)
            self.assertEqual(wire.asked, [])


class _LoopCase(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        reset_circuit_breakers()
        self.addCleanup(reset_circuit_breakers)
        self.executor = AsyncMock(return_value={"status": "success", "temperature": 22})
        for item in (
            patch("orchestration.agent_loop._resolve_persona", new=AsyncMock(return_value=None)),
            patch("orchestration.agent_loop._execute_with_timeout", new=self.executor),
            patch("orchestration.agent_loop._record_receipt", new=AsyncMock(return_value=None)),
            patch("orchestration.agent_loop.record_event"),
            patch("orchestration.not_twice._rows", return_value=[]),
        ):
            item.start()
            self.addCleanup(item.stop)

    def _turn(self, provider):
        provider.plugged_in(self)

        async def go():
            return [event async for event in run_agent_loop(
                user_message="write the page",
                context={"user_id": None, "room_id": None, "username": "t", "caps_enforced": True},
            )]
        events = asyncio.run(go())
        return next(event.data for event in events if event.kind == "done"), events

    def _helper(self, **context):
        return asyncio.run(_run_sub_agent(
            {"task": "write the page"}, {"user_id": None, "room_id": None, **context}, None, "system", WEATHER,
        ))


@override_settings(KAZI_TOKEN_STREAMING=True, AGENT_TURN_TOKEN_BUDGET=100_000)
class LoopAsksForLongRepliesTests(_LoopCase):
    def _asked(self, provider):
        return [request["max_tokens"] for request in provider.requests]

    def test_a_turn_asks_for_32000_tokens(self):
        provider = FakeDeepSeek(reply("The whole page.", tokens=20_000))
        done, events = self._turn(provider)
        self.assertEqual(self._asked(provider), [32_000])
        self.assertEqual(done["end_reason"], "finished")
        self.assertEqual("".join(e.data["text"] for e in events if e.kind == "text_delta"), "The whole page.")

    @override_settings(AGENT_REPLY_TOKENS_MAX=4096)
    def test_the_operator_can_go_back_to_short_replies(self):
        provider = FakeDeepSeek(reply("Short."))
        self._turn(provider)
        self.assertEqual(self._asked(provider), [4096])

    @override_settings(KAZI_TOKEN_STREAMING=False)
    def test_without_streaming_a_reply_stays_short(self):
        provider = FakeDeepSeek(reply("Short."), reply("Short."))
        self._turn(provider)
        self._helper()
        self.assertEqual(self._asked(provider), [4096, 4096])

    def test_a_reply_is_no_longer_than_what_is_left_of_the_turn(self):
        provider = FakeDeepSeek(
            reply(tool=("c1", "get_weather", {"city": "Nairobi"}), tokens=6_000, thinking=6_000),
            reply("Done.", prompt=1000),
        )
        with override_settings(AGENT_TURN_TOKEN_BUDGET=16_000):
            self._turn(provider)
        self.assertEqual(self._asked(provider), [16_000, 10_000])

    def test_a_helpers_reply_is_no_longer_than_what_is_left_of_its_share(self):
        provider = FakeDeepSeek(reply("Done.")).plugged_in(self)
        self.assertEqual(self._helper(sub_agent_budget=10_000)["status"], "success")
        self.assertEqual(self._asked(provider), [10_000])

    def test_a_reply_cut_off_by_the_models_own_limit_ends_the_turn_and_runs_nothing(self):
        provider = FakeDeepSeek(reply(tool=("c1", "get_weather", {"city": "Nairobi"}), tokens=9_000))
        provider.client.deepseek_model = "deepseek-unheard-of"
        done, events = self._turn(provider)
        self.assertEqual(done["end_reason"], "length_limit")
        self.assertEqual([e.data["message"] for e in events if e.kind == "error"], [LENGTH_LIMIT_NOTE])
        self.executor.assert_not_awaited()

    def test_an_open_code_block_is_closed_with_its_own_mark(self):
        for text, end in (
            ("no code", ""), ("```\na\n```\n", ""), ("```py\na", "\n```\n\n"), ("```py\na\n", "```\n\n"),
            ("````md\n```\na\n```\n", "````\n\n"), ("~~~\n```\n", "~~~\n\n"), ("```md\n```js\n", "```\n\n"),
            ("- a\n  ```\n  b\n  ```\n", ""), ("```one line``` and on", ""),
            # Written further out, each of these would open a new block around the note.
            ("1. a\n   ```py\n   b", "\n   ```\n\n"), ("- ```py\n  b", "\n  ```\n\n"), ("- ```py\n  b\n  ```\n", ""),
            ("```\n- ```\n", "```\n\n"),
            ("a\n\n    ```py\n    b\n", "    ```\n\n"),
        ):
            with self.subTest(text=text):
                self.assertEqual(close_code_block(text), end)

    def test_what_is_left_counts_as_the_limit_also_when_it_is_exactly_the_longest_reply(self):
        for left, ours in ((31_999, True), (32_000, True), (32_001, False)):
            with self.subTest(left=left):
                self.assertEqual(reply_ceiling(left), (min(left, 32_000), ours))
                by = _client(deepseek="fake")._reply_limit("deepseek", "deepseek-v4-flash", 32_000, left)["by"]
                self.assertEqual(by, "hour" if ours else "caller")

    def test_a_cut_reply_with_the_result_of_a_paused_search_is_not_thinned_out(self):
        call = {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {}}
        found = {"type": "web_search_tool_result", "tool_use_id": "s1", "content": []}
        said = {"type": "text", "text": "So far"}
        for content, limit in (([call, found, said], 9_000), ([found, said], 0)):
            cut = {"content": content, "stop_reason": "max_tokens", "reply_limit": {"tokens": 9_000, "by": "hour"}}
            self.assertEqual(cut_by_us(cut, False), limit)

    def test_a_reply_of_more_than_32000_tokens_ends_the_turn_as_too_long(self):
        provider = FakeDeepSeek(reply("word " * 100, tokens=40_000))
        done, _ = self._turn(provider)
        self.assertEqual(done["end_reason"], "length_limit")


@override_settings(KAZI_TOKEN_STREAMING=True, AGENT_TURN_TOKEN_BUDGET=100_000)
class AReplyIsCountedOnceTests(_LoopCase):
    PAGE = "word " * 4_000  # about 4,000 tokens
    TRUE_WORK = 5_000 + 700 + 10  # the first reply with its thinking, the tool's answer, the second reply
    TWICE = TRUE_WORK + 4_000

    def _script(self, thinking):
        return FakeDeepSeek(
            reply(tool=("c1", "get_weather", {"city": self.PAGE}), tokens=5_000, prompt=1_000, thinking=thinking),
            reply("Done.", tokens=10, prompt=1_000 + 4_000 + 700, thinking=0 if thinking is not None else None),
        )

    def test_it_is_exact_when_the_provider_reports_its_thinking(self):
        done, _ = self._turn(self._script(1_000))
        self.assertEqual(done["budget_used"], self.TRUE_WORK)
        self._script(1_000).plugged_in(self)
        self.assertEqual(self._helper(sub_agent_budget=50_000)["tokens_used"], self.TRUE_WORK)

    def test_it_is_never_too_little_when_the_provider_does_not(self):
        done, _ = self._turn(self._script(None))
        self.assertGreaterEqual(done["budget_used"], self.TRUE_WORK)
        self.assertLess(done["budget_used"], self.TWICE - 2_000)

    def test_openai_reports_its_thinking_too(self):
        usage = {"input_tokens": 9, "output_tokens": 50, "output_tokens_details": {"reasoning_tokens": 30}}
        body = {"id": "r", "status": "completed", "usage": usage, "output": []}
        client = _client(openai="fake")

        def wire(request):
            if json.loads(request.content).get("stream"):
                event = {"type": "response.completed", "response": body}
                return httpx.Response(200, text=f"data: {json.dumps(event)}\n\n")
            return httpx.Response(200, json=body)
        for stream in (False, True):
            with self.subTest(stream=stream):
                answer = _ask(client, wire, stream=stream, provider="openai")
                self.assertEqual(answer["usage"]["thinking_tokens"], 30)


@override_settings(KAZI_TOKEN_STREAMING=True)
class HelperReadsTheStreamTests(_LoopCase):
    """Nobody sees a helper's pieces, but they keep the connection busy and let it be stopped."""

    SILENCE = 0.6  # how long the client waits for data here; the real limit is a minute or more

    def _served(self, handle, **context):
        """Run a helper against a real local server."""
        silence = self.SILENCE
        client = _client(deepseek="fake")

        class Impatient(httpx.AsyncClient):
            def build_request(self, *args, **kwargs):
                return super().build_request(*args, **{**kwargs, "timeout": silence})

        account = ModelStep._account

        def counted(step, event):
            account(step, event)
            self.piece_read.set()

        async def go():
            self.piece_read = asyncio.Event()
            server = await asyncio.start_server(handle, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            client.deepseek_url = f"http://127.0.0.1:{port}/"
            async with Impatient() as http:
                with patch("orchestration.llm_client._get_http_client", return_value=http), patch(
                    "orchestration.agent_loop.get_llm_client", return_value=client,
                ), patch.object(ModelStep, "_account", counted):
                    result = await _run_helper(
                        {"task": "write the page"}, {"user_id": None, "room_id": None, **context},
                        None, "system", WEATHER,
                    )
            server.close()
            return result
        return asyncio.run(asyncio.wait_for(go(), 20))

    @staticmethod
    async def _read_request(reader):
        head = await reader.readuntil(b"\r\n\r\n")
        length = next(int(line.split(b":")[1]) for line in head.split(b"\r\n") if line.lower().startswith(b"content-length"))
        return json.loads(await reader.readexactly(length))

    def test_a_long_reply_does_not_time_out_while_data_comes(self):
        async def slowly(reader, writer):
            stream = (await self._read_request(reader)).get("stream")
            words = [f"part{n} " for n in range(8)]
            usage = {"prompt_tokens": 5, "completion_tokens": 8}
            kind = b"text/event-stream" if stream else b"application/json"
            if stream:
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: " + kind + b"\r\nConnection: close\r\n\r\n")
            for word in words:  # 1.6 seconds in all, well past the client's patience
                await asyncio.sleep(0.2)
                if stream:
                    chunk = {"choices": [{"index": 0, "delta": {"content": word}}]}
                    writer.write(f"data: {json.dumps(chunk)}\n\n".encode())
                    await writer.drain()
            last = {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": usage}
            whole = {"choices": [{"message": {"content": "".join(words)}, "finish_reason": "stop"}], "usage": usage}
            if stream:
                writer.write(f"data: {json.dumps(last)}\n\ndata: [DONE]\n\n".encode())
            else:
                writer.write(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + json.dumps(whole).encode())
            with contextlib.suppress(ConnectionError):
                await writer.drain()
            writer.close()

        result = self._served(slowly)
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(result["summary"].split(), [f"part{n}" for n in range(8)])

    def test_it_can_be_stopped_in_the_middle_of_a_reply(self):
        self.SILENCE = 15
        live = {"turn": True}
        stopped_at = []

        async def one_piece_then_silence(reader, writer):
            await self._read_request(reader)
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n")
            chunk = {"choices": [{"index": 0, "delta": {"content": "x" * 400}}]}
            writer.write(f"data: {json.dumps(chunk)}\n\n".encode())
            await writer.drain()
            await self.piece_read.wait()
            live["turn"] = False
            stopped_at.append(time.monotonic())
            await reader.read()  # until the client hangs up
            writer.close()

        result = self._served(one_piece_then_silence, turn_live=lambda: live["turn"])
        self.assertEqual(result["stopped_reason"], "lease_lost")
        self.assertLess(time.monotonic() - stopped_at[0], 5)
        self.assertEqual(result["tokens_used"], 100)  # what it had written still counts

    def _charged(self, run):
        """What the hour of user 555 was charged while ``run`` ran."""
        with patch.object(
            LLMClient, "_get_user_token_budget", new=AsyncMock(return_value={"used": 0, "limit": 200_000, "exempt": False}),
        ):
            result = run()
        return result, _read_hourly_usage(555)[0]

    @staticmethod
    async def _write_piece(reader, writer, text, field="content"):
        await HelperReadsTheStreamTests._read_request(reader)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n")
        writer.write(f"data: {json.dumps({'choices': [{'index': 0, 'delta': {field: text}}]})}\n\n".encode())
        await writer.drain()

    def test_a_reply_that_breaks_off_is_charged_to_the_turn_and_to_the_hour(self):
        async def half_then_silence(reader, writer):
            await self._write_piece(reader, writer, "x" * 400)
            await reader.read()  # the client loses patience and hangs up
            writer.close()

        result, hour = self._charged(lambda: self._served(half_then_silence, user_id=555))
        self.assertEqual(result["status"], "error", result)
        self.assertEqual((result["tokens_used"], hour), (100, 100))

    def test_thinking_that_breaks_off_is_charged_too(self):
        async def thinks_then_silence(reader, writer):
            await self._write_piece(reader, writer, "x" * 400, field="reasoning_content")
            await reader.read()
            writer.close()

        result, hour = self._charged(lambda: self._served(thinks_then_silence, user_id=555))
        self.assertEqual((result["tokens_used"], hour), (100, 100))

    def _after_openai_broke(self, event, **request):
        """OpenAI sends ``event`` and is gone; DeepSeek answers. Returns who was asked and the counts."""
        client = _client(openai="fake", deepseek="fake")
        asked = []

        def wire(request):
            asked.append(_provider_of(request))
            if asked[-1] == "deepseek":
                return _done("deepseek", True)
            return httpx.Response(200, text=f"data: {json.dumps(event)}\n\n")

        async def go():
            async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as http:
                with patch("orchestration.llm_client._get_http_client", return_value=http):
                    step = ModelStep(client.stream_message(messages=MESSAGES, **request), still_live=lambda: True)
                    async for _piece in step.pieces():
                        pass
                    return step.response
        with override_settings(LLM_DEFAULT_PROVIDER="openai"):
            return asked, asyncio.run(go())["usage"]["output_tokens"]

    def test_half_a_tool_call_from_openai_is_charged_and_nobody_saw_it(self):
        half = {"type": "response.function_call_arguments.delta", "output_index": 0, "delta": "x" * 400}
        for request in ({}, {"unseen": True}):  # the person saw nothing either, so the main turn may move on too
            with self.subTest(request=request):
                self.assertEqual(self._after_openai_broke(half, **request), (["openai", "deepseek"], 102))

    def test_a_whole_tool_call_from_openai_is_counted_once(self):
        item = {"type": "function_call", "id": "f1", "call_id": "c1", "name": "a", "arguments": '{"a": "' + "x" * 391 + '"}'}
        events = [
            {"type": "response.function_call_arguments.delta", "output_index": 0, "delta": item["arguments"]},
            {"type": "response.completed", "response": {"id": "r1", "status": "completed", "output": [item], "usage": {}}},
        ]

        async def go():
            async def lines():
                for event in events:
                    yield f"data: {json.dumps(event)}"
            step = ModelStep(lines(), still_live=lambda: True)
            kinds = []
            async for event in iter_responses_stream(lines(), "gpt-6.1-terra"):
                kinds.append(event["type"])
                if event["type"] != "message_done":  # a stop can come before it is read
                    step._account(event)
            return kinds, step.estimated_tokens
        kinds, tokens = asyncio.run(go())
        self.assertIn("tool_use_input", kinds)
        self.assertEqual(tokens, len(item["arguments"]) // 4)

    def test_a_reply_that_was_reported_is_charged_as_reported_when_it_is_cancelled_after(self):
        async def go():
            async def stream():
                yield {"type": "text", "text": "x" * 400}
                yield {"type": "message_done", "content": [], "stop_reason": "end_turn", "usage": {"output_tokens": 9_000}}
                await asyncio.Event().wait()  # the connection is slow to close
            step = ModelStep(stream(), still_live=lambda: True)

            async def read():
                async for _piece in step.pieces():
                    pass
            reading = asyncio.create_task(read())
            async with asyncio.timeout(10):
                while step.response is None:
                    await asyncio.sleep(0)
            reading.cancel()
            await asyncio.wait({reading})
            return step.estimated_tokens
        self.assertEqual(asyncio.run(go()), 9_000)

    def test_a_reply_that_is_cancelled_is_charged_to_the_hour(self):
        self.SILENCE = 15
        running = {}

        async def half_then_cancel(reader, writer):
            await self._write_piece(reader, writer, "x" * 400)
            await self.piece_read.wait()
            running["helper"].cancel()
            await reader.read()
            writer.close()

        async def helper(*args, **kwargs):
            running["helper"] = asyncio.ensure_future(_run_sub_agent(*args, **kwargs))
            await asyncio.wait({running["helper"]})
            return running["helper"].cancelled()

        def run():
            with patch(f"{__name__}._run_helper", new=helper):
                return self._served(half_then_cancel, user_id=555)
        cancelled, hour = self._charged(run)
        self.assertTrue(cancelled)
        self.assertEqual(hour, 100)

    @override_settings(LLM_DEFAULT_PROVIDER="anthropic")
    def test_it_moves_to_another_provider_when_the_stream_breaks(self):
        client = _client(anthropic="fake", deepseek="fake")
        asked = []

        def wire(request):
            asked.append(_provider_of(request))
            if asked[-1] == "deepseek":
                return _done("deepseek", True)
            events = [
                {"type": "message_start", "message": {"id": "m", "usage": {"input_tokens": 5}}},
                {"type": "content_block_start", "index": 0, "content_block": {
                    "type": "server_tool_use", "id": "s1", "name": "web_search"}},
                {"type": "content_block_delta", "index": 0, "delta": {
                    "type": "input_json_delta", "partial_json": '{"query": "ab"}'}},  # 15 characters
                {"type": "content_block_stop", "index": 0},
                {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
                {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "x" * 385}},
            ]  # and then nothing: the connection is gone
            return httpx.Response(200, text="".join(f"data: {json.dumps(event)}\n\n" for event in events))

        async def go():
            async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as http:
                with patch("orchestration.llm_client._get_http_client", return_value=http), patch(
                    "orchestration.agent_loop.get_llm_client", return_value=client,
                ):
                    return await _run_sub_agent({"task": "t"}, {"user_id": None}, None, "system", WEATHER)
        result = asyncio.run(go())
        self.assertEqual(asked, ["anthropic", "deepseek"])
        self.assertEqual((result["status"], result["summary"]), ("success", "ok"))
        # 100 for the half that was lost and 2 for the whole reply; the search was made, so it counts.
        self.assertEqual((result["tokens_used"], result["_server_tool_uses"]), (102, 1))

    def test_what_the_first_provider_wrote_is_not_taken_off_the_next_call(self):
        async def events():
            yield {"type": "text", "text": "x" * 400}
            yield {"type": "restart"}
            yield {"type": "message_done", "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                   "usage": {"output_tokens": 12, "thinking_tokens": 10}}

        async def go():
            step = ModelStep(events(), still_live=lambda: True)
            async for _piece in step.pieces():
                pass
            return step.response
        response = asyncio.run(go())
        self.assertEqual(response["usage"]["output_tokens"], 112)
        self.assertEqual(read_again(response, response["content"]), 2)

    def test_a_reply_that_somebody_reads_never_starts_again_at_another_provider(self):
        client = _client(anthropic="fake", deepseek="fake")
        asked = []

        def wire(request):
            asked.append(_provider_of(request))
            event = {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "half a "}}
            return httpx.Response(200, text=f"data: {json.dumps(event)}\n\n")
        with override_settings(LLM_DEFAULT_PROVIDER="anthropic"), self.assertRaises(Exception):
            _ask(client, wire, stream=True)
        self.assertEqual(asked, ["anthropic"])
