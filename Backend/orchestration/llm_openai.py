"""Native OpenAI Responses adapter.

OpenAI's current reasoning models need the Responses API for tool calling
(F4). This module speaks that API in Kazi's Anthropic-shaped message contract
so the agent loop is unchanged: text and ``tool_use`` blocks come back, plus
one opaque ``provider_state`` block holding the reasoning items the next call
must send back.

Nothing here is an OpenAI-style Chat Completions path. Those live in
``llm_client`` for DeepSeek and Hugging Face and must stay separate.
"""
from __future__ import annotations

import json
from typing import Any, AsyncIterator, Callable, Dict, List, Optional

from orchestration.tool_arguments import parse_tool_arguments

PROVIDER_STATE_TYPE = "provider_state"
VOICE_NOTE_TYPE = "voice_note"  # stands in a turn for the recording of a voice note (#534)
PICTURES_TYPE = "pictures"  # stands in a turn for the pictures people sent (#575)
OPENAI_PROVIDER = "openai"
# A reasoning model can think for minutes before a long reply; seen live, a
# 4096-token answer outlasted the 120 s the other providers use.
OPENAI_READ_TIMEOUT_SECONDS = 300.0
OPENAI_CONNECT_TIMEOUT_SECONDS = 15.0


class OpenAIResponsesError(Exception):
    """A Responses body or stream ended in a way the loop must not call done."""


class OpenAIAPIError(OpenAIResponsesError):
    """An HTTP error carrying only the status and OpenAI's error type/code.

    The raw body can name the organisation or a masked key tail, so it never
    travels in the exception text.
    """

    def __init__(self, status: Any, code: str, message: Optional[str] = None):
        self.status = status
        self.code = code
        super().__init__(message if message is not None else f"OpenAI Error {status}: {code}")


class OpenAITimeoutError(OpenAIResponsesError):
    """OpenAI did not answer in time. httpx timeouts carry no text, so the user
    would otherwise see a bare "LLM error:"."""

    def __init__(self) -> None:
        super().__init__(
            f"OpenAI did not answer within {OPENAI_READ_TIMEOUT_SECONDS:g} seconds."
        )


def refuses_input(exc: OpenAIAPIError) -> bool:
    """OpenAI said no to what was sent, and not to the key, the limit or the moment."""
    if exc.status is None:  # an error in a stream that had begun with HTTP 200
        return "invalid" in exc.code
    return exc.status in (400, 413, 415, 422)


def error_from_body(status: Any, body: Any) -> OpenAIAPIError:
    """Build a safe HTTP error from an OpenAI error body."""
    text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else str(body or "")
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        data = {}
    error = data.get("error") if isinstance(data, dict) else {}
    if not isinstance(error, dict):
        error = {}
    parts = [str(part) for part in (error.get("type"), error.get("code")) if part]
    return OpenAIAPIError(status, "/".join(parts) or "error")


def _is_provider_state(block: Any) -> bool:
    return isinstance(block, dict) and block.get("type") == PROVIDER_STATE_TYPE


def _is_voice_note(block: Any) -> bool:
    return isinstance(block, dict) and block.get("type") == VOICE_NOTE_TYPE


def _is_pictures(block: Any) -> bool:
    return isinstance(block, dict) and block.get("type") == PICTURES_TYPE


def strip_provider_state_blocks(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Drop what no other provider may see: OpenAI's ``provider_state``, and the markers of a voice note and of pictures.

    The state carries encrypted reasoning that only OpenAI accepts. A switch
    away from OpenAI loses the reasoning, which is the documented trade-off;
    the rest of the message is kept.
    """
    cleaned: List[Dict[str, Any]] = []
    for message in messages or []:
        content = message.get("content")
        if not isinstance(content, list):
            cleaned.append(message)
            continue
        kept = [block for block in content if not (_is_provider_state(block) or _is_pictures(block) or _is_voice_note(block))]
        if not kept:
            continue
        if len(kept) == len(content):
            cleaned.append(message)
            continue
        replacement = dict(message)
        replacement["content"] = kept
        cleaned.append(replacement)
    return cleaned


def _as_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    try:
        return json.dumps(value, default=str)
    except (TypeError, ValueError):
        return str(value)


def _content_type(role: str) -> str:
    return "output_text" if role == "assistant" else "input_text"


def _strict_schema(schema: Any) -> bool:
    """True only for a schema OpenAI's strict tool mode accepts, at every level."""
    if not isinstance(schema, dict):
        return False
    schema_type = schema.get("type")
    if schema_type == "object":
        if schema.get("additionalProperties") is not False:
            return False
        properties = schema.get("properties")
        required = schema.get("required")
        if not isinstance(properties, dict) or not isinstance(required, list):
            return False
        if set(required) != set(properties):
            return False
        return all(_strict_schema(value) for value in properties.values())
    if schema_type == "array":
        return _strict_schema(schema.get("items"))
    return schema_type in {"string", "number", "integer", "boolean", "null"}


def tools_to_responses(tools: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for tool in tools or []:
        if not isinstance(tool, dict) or "input_schema" not in tool:
            continue
        schema = tool.get("input_schema") or {"type": "object", "properties": {}}
        out.append({
            "type": "function",
            "name": tool.get("name"),
            "description": tool.get("description", ""),
            "parameters": schema,
            "strict": _strict_schema(schema),
        })
    return out


def _drop_dangling_reasoning(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Drop trailing reasoning items; the API rejects reasoning with nothing after it."""
    end = len(items)
    while end > 0 and items[end - 1].get("type") == "reasoning":
        end -= 1
    return items[:end]


def _assistant_items(
    content: List[Any], target_model: Optional[str],
) -> List[Dict[str, Any]]:
    state = next(
        (block for block in content if isinstance(block, dict) and _is_provider_state(block)),
        None,
    )
    raw_items = state.get("items") if isinstance(state, dict) else None
    if (
        isinstance(raw_items, list)
        and target_model
        and state.get("model") == target_model
    ):
        return _drop_dangling_reasoning(
            [item for item in raw_items if isinstance(item, dict)]
        )

    items: List[Dict[str, Any]] = []
    pending_text: List[str] = []

    def flush_text() -> None:
        text = "".join(pending_text)
        pending_text.clear()
        if text:
            items.append({
                "role": "assistant",
                "content": [{"type": "output_text", "text": text}],
            })

    for block in content:
        if not isinstance(block, dict):
            pending_text.append(str(block))
            continue
        block_type = block.get("type")
        if block_type == "text":
            pending_text.append(str(block.get("text", "")))
        elif block_type == "tool_use":
            flush_text()
            items.append({
                "type": "function_call",
                "call_id": str(block.get("id") or ""),
                "name": block.get("name"),
                "arguments": json.dumps(block.get("input", {}), default=str),
            })
        elif _is_provider_state(block):
            continue
    flush_text()
    return items


def picture_url(block: Dict[str, Any]) -> str:
    """The data address of a picture in Anthropic's shape, which is how a turn hands it on."""
    source = block["source"]
    return f"data:{source['media_type']};base64,{source['data']}"


def _sound_item(sound: str) -> Dict[str, Any]:
    return {
        "role": "user",
        "content": [
            {"type": "input_audio", "audio_url": sound},
            {"type": "input_text", "text": (
                "[Harness: this recording is the user's next message as they said it. The words below were "
                "written down from it and can be wrong.]"
            )},
        ],
    }


def _user_items(content: List[Any], sound: Optional[str] = None) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    pending_text: List[str] = []

    def flush_text() -> None:
        text = "".join(pending_text)
        pending_text.clear()
        if text:
            items.append({
                "role": "user",
                "content": [{"type": "input_text", "text": text}],
            })

    for block in content:
        if not isinstance(block, dict):
            pending_text.append(str(block))
            continue
        block_type = block.get("type")
        if block_type == "text":
            pending_text.append(str(block.get("text", "")))
        elif block_type == "tool_result":
            flush_text()
            items.append({
                "type": "function_call_output",
                "call_id": str(block.get("tool_use_id") or ""),
                "output": _as_text(block.get("content")),
            })
        elif _is_voice_note(block) and sound:
            flush_text()
            items.append(_sound_item(sound))
        elif block_type == "image":
            flush_text()
            items.append({"role": "user", "content": [{"type": "input_image", "image_url": picture_url(block)}]})
    flush_text()
    return items


def messages_to_input_items(
    messages: List[Dict[str, Any]], target_model: Optional[str] = None, sound: Optional[str] = None,
) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    for message in messages or []:
        role = str(message.get("role") or "user")
        content = message.get("content")
        if isinstance(content, str):
            if content:
                items.append({
                    "role": role,
                    "content": [{"type": _content_type(role), "text": content}],
                })
            continue
        if not isinstance(content, list):
            text = _as_text(content)
            if text:
                items.append({
                    "role": role,
                    "content": [{"type": _content_type(role), "text": text}],
                })
            continue
        if role == "assistant":
            items.extend(_assistant_items(content, target_model))
        elif role == "user":
            items.extend(_user_items(content, sound))
        else:
            text = "".join(
                str(block.get("text", ""))
                for block in content
                if isinstance(block, dict) and block.get("type") == "text"
            )
            if text:
                items.append({
                    "role": role,
                    "content": [{"type": _content_type(role), "text": text}],
                })
    return items


def build_responses_request(
    *,
    model: str,
    instructions: str,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]],
    temperature: float,
    max_tokens: int,
    reasoning_effort: str = "low",
    sound: Optional[str] = None,
) -> Dict[str, Any]:
    """Build one Responses API request body from Kazi's message contract.

    ``sound`` is the recording that a voice note's marker stands for. Without it the marker is left out.
    """
    effort = str(reasoning_effort or "low").strip().lower() or "low"
    body: Dict[str, Any] = {
        "model": model,
        "input": messages_to_input_items(messages, target_model=model, sound=sound),
        "store": False,
        "include": ["reasoning.encrypted_content"],
        "max_output_tokens": max_tokens,
        "reasoning": {"effort": effort},
    }
    if instructions:
        body["instructions"] = instructions
    if effort == "none":
        body["temperature"] = temperature
    tool_defs = tools_to_responses(tools)
    if tool_defs:
        body["tools"] = tool_defs
    return body


def _normalise_usage(usage: Any) -> Dict[str, int]:
    """OpenAI's counts in Anthropic's names. What is not a number of tokens becomes 0, which means missing."""
    def count(source: Any, name: str) -> int:
        value = source.get(name) if isinstance(source, dict) else None
        return value if type(value) is int and value > 0 else 0

    total_input = count(usage, "input_tokens")
    details = usage.get("input_tokens_details") if isinstance(usage, dict) else None
    cached = count(details, "cached_tokens")
    written = count(details, "cache_write_tokens")
    thinking = usage.get("output_tokens_details") if isinstance(usage, dict) else None
    thinking = thinking.get("reasoning_tokens") if isinstance(thinking, dict) else None
    return {
        **({"thinking_tokens": thinking} if type(thinking) is int and thinking >= 0 else {}),
        "input_tokens": max(0, total_input - cached - written),
        "output_tokens": count(usage, "output_tokens"),
        "cache_read_input_tokens": cached,
        "cache_creation_input_tokens": written,
    }


def _stop_reason(status: Any, incomplete_reason: Any, refusal: bool, has_tool_calls: bool) -> str:
    if status == "incomplete":
        if incomplete_reason == "max_output_tokens":
            return "max_tokens"
        if incomplete_reason == "content_filter":
            return "refusal"
        raise OpenAIResponsesError(
            f"OpenAI response ended incomplete ({incomplete_reason or 'unknown reason'})."
        )
    if status != "completed":
        raise OpenAIResponsesError(
            f"OpenAI response ended with status {status!r}."
        )
    if refusal:
        return "refusal"
    if has_tool_calls:
        return "tool_use"
    return "end_turn"


def parse_responses_body(
    data: Dict[str, Any], requested_model: Optional[str] = None,
) -> Dict[str, Any]:
    """Turn one Responses body into Kazi's Anthropic-shaped reply.

    The block records the model the request named, not the body's ``model``:
    OpenAI answers an alias with its dated snapshot, and replay compares
    against the next request's model.
    """
    if not isinstance(data, dict):
        raise OpenAIResponsesError("OpenAI returned a non-object response.")

    status = data.get("status")
    output = data.get("output") or []
    output_items = [item for item in output if isinstance(item, dict)]
    blocks: List[Dict[str, Any]] = []
    refusal = False
    has_tool_calls = False

    for item in output_items:
        item_type = item.get("type")
        if item_type == "reasoning":
            continue
        if item_type == "message":
            for part in item.get("content") or []:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "output_text":
                    blocks.append({"type": "text", "text": part.get("text", "")})
                elif part.get("type") == "refusal":
                    refusal = True
        elif item_type == "function_call":
            has_tool_calls = True
            blocks.append({
                "type": "tool_use",
                "id": str(item.get("call_id") or item.get("id") or ""),
                "name": item.get("name"),
                "input": parse_tool_arguments(item.get("arguments")),
            })
        elif item_type == "refusal":
            refusal = True

    stop_reason = _stop_reason(
        status, (data.get("incomplete_details") or {}).get("reason"),
        refusal, has_tool_calls,
    )

    if output_items:
        blocks.insert(0, {
            "type": PROVIDER_STATE_TYPE,
            "provider": OPENAI_PROVIDER,
            "model": requested_model or data.get("model"),
            "items": output_items,
        })
    if not blocks:
        blocks = [{"type": "text", "text": ""}]

    return {
        "id": data.get("id", "openai-response"),
        "type": "message",
        "role": "assistant",
        "content": blocks,
        "stop_reason": stop_reason,
        "usage": _normalise_usage(data.get("usage")),
    }


async def iter_responses_stream(
    lines: AsyncIterator[Any], requested_model: Optional[str] = None,
    finish: Callable[[Dict[str, Any]], Any] = lambda reply: None,
) -> AsyncIterator[Dict[str, Any]]:
    """Parse a Responses SSE stream into Kazi's event dicts.

    Text arrives as it streams. Tool events are buffered and yielded only after
    the terminal body proves the ending is ``tool_use``, so a cut-off or failed
    turn never exposes a partial tool call. The terminal event may appear at any
    position; it is evaluated after the stream ends, and a stream without one is
    an error, never a normal ``done``.
    """
    terminal: Optional[Dict[str, Any]] = None
    inputs: Dict[int, List[str]] = {}
    saw_text = False

    async for raw in lines:
        line = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
        if not line.startswith("data: "):
            continue
        payload = line[6:].strip()
        if payload == "[DONE]":
            break
        try:
            event = json.loads(payload)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(event, dict):
            continue
        event_type = event.get("type")

        if event_type == "response.output_text.delta":
            text = event.get("delta") or ""
            if text:
                saw_text = True
                yield {"type": "text", "text": text}

        elif event_type == "response.refusal.delta":
            text = event.get("delta") or ""
            if text:
                saw_text = True
                yield {"type": "text", "text": text}

        elif event_type == "response.function_call_arguments.delta":
            delta = event.get("delta") or ""
            if delta:
                index = int(event.get("output_index") or 0)
                inputs.setdefault(index, []).append(delta)
                yield {"type": "written", "chars": len(delta)}

        elif event_type in ("response.completed", "response.incomplete", "response.failed"):
            response = event.get("response")
            terminal = response if isinstance(response, dict) else {"status": event_type.rsplit(".", 1)[-1]}

        elif event_type == "error":
            nested = event.get("error")
            if not isinstance(nested, dict):
                nested = {}
            top_type = event.get("type")
            error_type = top_type if top_type and top_type != "error" else nested.get("type")
            error_code = event.get("code") or nested.get("code")
            parts = [str(part) for part in (error_type, error_code) if part]
            code = "/".join(parts) or "unknown error"
            status = event.get("status") or nested.get("status")
            raise OpenAIAPIError(
                status, code, message=f"OpenAI stream error: {code}.",
            )

    if terminal is None:
        raise OpenAIResponsesError(
            "OpenAI stream ended without a terminal response event."
        )

    parsed = parse_responses_body(terminal, requested_model)
    finish(parsed)

    if not saw_text:
        text = "".join(
            block.get("text", "")
            for block in parsed["content"]
            if isinstance(block, dict) and block.get("type") == "text"
        )
        if text:
            yield {"type": "text", "text": text}

    if parsed["stop_reason"] == "tool_use":
        for index, item in enumerate(terminal.get("output") or []):
            if not isinstance(item, dict):
                continue
            if item.get("type") != "function_call":
                continue
            call_id = str(item.get("call_id") or item.get("id") or "")
            name = item.get("name") or ""
            yield {"type": "tool_use_start", "id": call_id, "name": name}
            for partial in inputs.get(index) or []:
                yield {"type": "tool_use_input", "id": call_id, "partial_json": partial, "counted": True}
            yield {
                "type": "tool_use_end",
                "id": call_id,
                "name": name,
                "input": parse_tool_arguments(item.get("arguments")),
            }

    provider_state = next(
        (block for block in parsed["content"] if _is_provider_state(block)),
        None,
    )
    yield {
        "type": "message_done",
        "id": parsed.get("id"),
        "content": parsed["content"],
        "stop_reason": parsed["stop_reason"],
        "usage": parsed["usage"],
        "provider_state": provider_state,
    }


def text_from_result(result: Dict[str, Any]) -> str:
    """The visible text from one Anthropic-shaped reply (provider_state skipped)."""
    return "".join(
        str(block.get("text", ""))
        for block in result.get("content") or []
        if isinstance(block, dict) and block.get("type") == "text"
    )
