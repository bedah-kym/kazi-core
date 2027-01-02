"""A DeepSeek that answers over HTTP from a script, for tests. It keeps to ``max_tokens``, as the real one does."""
from __future__ import annotations

import json
from unittest.mock import patch

import httpx

from orchestration.llm_client import LLMClient


def reply(text="", *, tool=None, tokens=50, prompt=1000, thinking=None):
    """One scripted answer. ``tool`` is ``(id, name, input)``; ``tokens`` is how long the whole answer is."""
    return {"text": text, "tool": tool, "tokens": tokens, "prompt": prompt, "thinking": thinking}


def _sse(chunks):
    return "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"


class FakeDeepSeek:
    def __init__(self, *script):
        self.script = list(script)
        self.requests = []
        self.client = LLMClient()
        self.client.anthropic_key = self.client.openai_key = self.client.hf_key = None
        self.client.deepseek_key = "fake-token"  # nosec B105 - test fixture
        self.client.deepseek_model = "deepseek-v4-flash"

    def answer(self, request):
        body = json.loads(request.content)
        self.requests.append(body)
        said = self.script.pop(0)
        cut = said["tokens"] > body["max_tokens"]
        text, arguments = said["text"], json.dumps(said["tool"][2]) if said["tool"] else ""
        if cut and arguments:
            arguments = arguments[:len(arguments) // 2]
        elif cut:
            text = text[:len(text) // 2]
        finish = "length" if cut else "tool_calls" if arguments else "stop"
        usage = {"prompt_tokens": said["prompt"], "completion_tokens": min(said["tokens"], body["max_tokens"])}
        if said["thinking"] is not None:
            usage["completion_tokens_details"] = {"reasoning_tokens": said["thinking"]}
        calls = [{
            "index": 0, "id": said["tool"][0], "function": {"name": said["tool"][1], "arguments": arguments},
        }] if arguments else []
        message = {"content": text or None, **({"tool_calls": calls} if calls else {})}
        if not body.get("stream"):
            return httpx.Response(200, json={"choices": [{"message": message, "finish_reason": finish}], "usage": usage})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=_sse([
            {"choices": [{"index": 0, "delta": message}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": finish}], "usage": usage},
        ]))

    def plugged_in(self, test):
        """Every model call of the loop goes to this provider until the test ends."""
        for item in (
            patch("orchestration.agent_loop.get_llm_client", return_value=self.client),
            patch(
                "orchestration.llm_client._get_http_client",
                side_effect=lambda: httpx.AsyncClient(transport=httpx.MockTransport(self.answer)),
            ),
        ):
            item.start()
            test.addCleanup(item.stop)
        return self
