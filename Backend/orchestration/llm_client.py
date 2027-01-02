"""
LLM Client for Kazi Orchestration
Handles communication with LLM providers (Anthropic, DeepSeek, Hugging Face)
with fallback logic. Includes rate limiting and token budget enforcement.
"""
import os
import copy
import json
import re
import time
import asyncio
import threading
import uuid
import contextlib
import logging
import weakref
import httpx
import hashlib
from typing import Dict, List, Optional, Any
from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from orchestration.llm_openai import (
    OPENAI_CONNECT_TIMEOUT_SECONDS,
    OPENAI_READ_TIMEOUT_SECONDS,
    OpenAITimeoutError,
    OpenAIAPIError,
    build_responses_request,
    iter_responses_stream,
    parse_responses_body,
    picture_url,
    refuses_input,
    strip_provider_state_blocks,
    text_from_result,
)
from orchestration.model_catalog import DEFAULT_MAX_OUTPUT, available_models, find_model, max_output
from orchestration.tool_arguments import UNREADABLE_ARGUMENTS, parse_tool_arguments

logger = logging.getLogger(__name__)

_OPENAI_TIMEOUT = httpx.Timeout(
    OPENAI_READ_TIMEOUT_SECONDS, connect=OPENAI_CONNECT_TIMEOUT_SECONDS,
)

_DATE_MARKER = "Current date and time:"

# Which providers this client can speak to, and the settings attribute that
# holds each one's key. Order is the documented fallback order.
PROVIDER_ORDER = ("anthropic", "deepseek", "huggingface")
_PROVIDER_KEY_ATTR = {
    "anthropic": "anthropic_key",
    "deepseek": "deepseek_key",
    "huggingface": "hf_key",
    "openai": "openai_key",
}

# OpenAI answers only when named: a room model choice or
# LLM_DEFAULT_PROVIDER=openai. The same key also turns on voice transcription,
# so having it alone must never make OpenAI a chat fallback (F2, open question 1).


class _ErrorText(str):
    """The message of a provider's HTTP error, which also knows its status."""

    status: Any = None


def _with_status(message):
    def told(provider: str, operation: str, status: Any, body: Any) -> _ErrorText:
        text = _ErrorText(message(provider, operation, status, body))
        text.status = status
        return text
    return told


def _refuses_pictures(exc: Exception) -> bool:
    """The provider said no to what was sent, and not to the key, the limit or the moment."""
    if isinstance(exc, OpenAIAPIError):
        return refuses_input(exc)
    text = exc.args[0] if exc.args else ""
    return isinstance(text, _ErrorText) and text.status in (400, 413, 415, 422)


_ERROR_TOKEN_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


def _provider_error_label(body: Any) -> str:
    """Only the provider's error type/code from a response body, never text."""
    data: Any = body
    if isinstance(body, bytes):
        try:
            data = json.loads(body.decode("utf-8", errors="replace"))
        except (json.JSONDecodeError, TypeError):
            data = {}
    elif not isinstance(body, dict):
        try:
            data = json.loads(str(body or ""))
        except (json.JSONDecodeError, TypeError):
            data = {}
    if not isinstance(data, dict):
        return "error"
    nested = data.get("error")
    if isinstance(nested, dict):
        type_value = nested.get("type")
        code_value = nested.get("code") or data.get("code")
    else:
        type_value = data.get("type")
        code_value = data.get("code")
    if type_value == "error":
        type_value = None
    parts = [
        value for value in (type_value, code_value)
        if isinstance(value, str) and _ERROR_TOKEN_RE.fullmatch(value)
    ]
    return "/".join(parts) or "error"


@_with_status
def _provider_error(
    provider: str, operation: str, status: Any, body: Any,
) -> str:
    """One safe provider error message: no response body ever reaches it."""
    return (
        f"{provider} {operation} Error {status}: "
        f"{_provider_error_label(body)}"
    )


def _inject_current_datetime(system_prompt: str, now=None) -> str:
    """Prepend the server's current local date/time to a system prompt.

    Models have no clock: without this, date math like "next Friday" is
    guessed from training data and lands in the wrong year. Guarded so
    retries and cached prompts never get the line twice.
    """
    if not system_prompt or _DATE_MARKER in system_prompt:
        return system_prompt
    now = now or timezone.localtime()
    stamp = f"{_DATE_MARKER} {now.strftime('%Y-%m-%d %H:%M %A %Z')}."
    return f"{stamp}\n{system_prompt}"


# --------------------------------------------------------------------------- #
#  Hourly work-token quota (T-F3b)                                            #
# --------------------------------------------------------------------------- #
#
# The quota counts *work tokens* — what the model generates plus the input it
# newly reads — not the whole prompt resent on every call. The agent loop
# measures its own work (agent_loop._work_tokens) and records it here; a
# single-shot call has nothing resent, so it records what it sent and received.
#
# Usage lives in fixed 5-minute buckets. A read sums the buckets that still
# overlap the last hour, so usage ages out even while a user keeps calling — a
# single counter with a refreshed TTL never expired for an active user.
QUOTA_WINDOW_SECONDS = 3600
QUOTA_BUCKET_SECONDS = 300


def _humanize_seconds(seconds: Any) -> str:
    """A rough, human duration for the stop message ("about 42 minutes")."""
    try:
        seconds = max(0, int(seconds))
    except (TypeError, ValueError):
        seconds = 0
    if seconds < 60:
        return "less than a minute"
    minutes = seconds // 60
    if minutes < 60:
        return f"about {minutes} minute{'s' if minutes != 1 else ''}"
    hours = minutes / 60
    if hours < 2:
        return "about an hour"
    return f"about {int(round(hours))} hours"


def _quota_message(retry_after_seconds: int, reason: str) -> str:
    """The refusal text a caller sees when the hourly quota blocks a call."""
    if reason == "unreadable":
        return (
            "The hourly token limit could not be checked just now, so this call "
            "was refused rather than risk overrunning it. Please try again shortly."
        )
    when = _humanize_seconds(retry_after_seconds)
    return (
        f"You've reached this hour's token limit. It frees up in {when}; "
        "please try again then."
    )


class TokenQuotaExceeded(Exception):
    """A call broke the hourly work-token quota (T-F3b).

    ``reason`` is ``"limit"`` when the hour's usage is known and full, or
    ``"unreadable"`` when usage could not be read (fail closed: a cache
    failure must never silently lift the limit). ``retry_after_seconds`` is a
    rough wait before enough of the hour rolls out for another call.
    """

    def __init__(self, retry_after_seconds: int = 0, *, reason: str = "limit", user_id=None):
        try:
            self.retry_after_seconds = max(0, int(retry_after_seconds or 0))
        except (TypeError, ValueError):
            self.retry_after_seconds = QUOTA_WINDOW_SECONDS
        self.reason = reason
        self.user_id = user_id
        super().__init__(_quota_message(self.retry_after_seconds, reason))


def _quota_bucket_key(user_id: int, bucket: int) -> str:
    return f"llm_tokens:{user_id}:{bucket}"


def _quota_buckets_for_window(user_id: int, now: float) -> List[Any]:
    """The ``(bucket_start_seconds, cache_key)`` buckets that overlap the last hour."""
    now = int(now)
    window_start = now - QUOTA_WINDOW_SECONDS
    first = window_start // QUOTA_BUCKET_SECONDS
    last = now // QUOTA_BUCKET_SECONDS
    buckets = []
    for bucket in range(first, last + 1):
        start = bucket * QUOTA_BUCKET_SECONDS
        # A bucket counts until its end leaves the window.
        if start + QUOTA_BUCKET_SECONDS > window_start:
            buckets.append((start, _quota_bucket_key(user_id, bucket)))
    return buckets


def _read_cache_many(keys: List[str]) -> Dict[str, Any]:
    """Read many cache keys, surfacing a dead cache even when the backend is
    configured to ignore exceptions.

    Production runs django-redis with ``IGNORE_EXCEPTIONS`` on, so an outage
    makes the wrapped ``RedisCache.get_many`` return ``{}`` — which a quota read
    would take for an empty hour and fail open. Reading through the underlying
    client raises instead. Backends with no such client (LocMem in dev and
    tests) already raise on their own, so they use the normal path (T-F3b).
    """
    client = getattr(cache, "client", None)
    if client is not None and hasattr(client, "get_many"):
        return client.get_many(keys)
    return cache.get_many(keys)


def _read_hourly_usage(user_id: int, now: Optional[float] = None):
    """The user's work tokens in the last rolling hour, and the buckets behind it.

    Returns ``(used, buckets)`` where ``buckets`` is a list of
    ``(start_seconds, tokens)`` sorted oldest first. Raises if the cache cannot
    be read, so a caller can fail closed rather than treat the hour as empty.
    """
    now = time.time() if now is None else float(now)
    window = _quota_buckets_for_window(user_id, now)
    keys = [key for _, key in window]
    values = _read_cache_many(keys) if keys else {}
    buckets = [
        (start, int(values.get(key) or 0))
        for start, key in window
    ]
    buckets.sort()
    return sum(tokens for _, tokens in buckets), buckets


def _seconds_until_under(limit: int, buckets: List[Any], now: float) -> int:
    """Rough seconds until enough of the hour rolls out to fit under ``limit``.

    Buckets are dropped oldest first. A bucket leaves the window one hour after
    it ends, the same boundary ``_quota_buckets_for_window`` reads; the first
    drop that puts the hour under the limit is when a new call can start.
    """
    now = float(now)
    total = sum(tokens for _, tokens in buckets)
    if total < limit:
        return 0
    remaining = total
    for start, tokens in sorted(buckets):
        remaining -= tokens
        if remaining < limit:
            return max(0, int(round(start + QUOTA_BUCKET_SECONDS + QUOTA_WINDOW_SECONDS - now)))
    return QUOTA_WINDOW_SECONDS


def _static_first(system: Optional[str]) -> str:
    """Move the volatile date stamp after the static system text.

    `_inject_current_datetime` puts the stamp first. Anthropic gets an explicit
    `cache_control` breakpoint around the static part (see
    `_call_anthropic_create`); OpenAI-style endpoints match a cached prefix
    automatically, so there the stamp must come last or the static prefix
    changes every minute and prompt caching never hits.
    """
    if system and system.startswith(_DATE_MARKER):
        stamp, _, static = system.partition("\n")
        return f"{static}\n{stamp}"
    return system or ""


def _merge_usage(target: Dict[str, Any], incoming: Any) -> None:
    """Merge a streamed usage dict, skipping null fields so real values survive."""
    if not isinstance(incoming, dict):
        return
    for key, value in incoming.items():
        if value is not None:
            target[key] = value


def _anthropic_system(system: str, use_prompt_cache: bool):
    """The Anthropic ``system`` field with the static text ahead of the date stamp.

    With prompt caching, the breakpoint sits on the static text and the stamp
    follows it as its own block, so the cached prefix does not change every
    minute. Used by the create and the streaming paths alike.
    """
    if not use_prompt_cache:
        return _static_first(system)
    if system.startswith(_DATE_MARKER):
        stamp, _, static = system.partition("\n")
        return [
            {"type": "text", "text": static, "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": stamp},
        ]
    return [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]


# --------------------------------------------------------------------------- #
#  Shared HTTP client                                                          #
#  One httpx.AsyncClient per running event loop, reused across calls. A client  #
#  is bound to the loop that created its transport, so keying by loop keeps      #
#  tests (each with its own loop) and the ASGI server (one long-lived loop)     #
#  both correct. Timeouts are passed per request.                               #
# --------------------------------------------------------------------------- #
_http_clients: "weakref.WeakKeyDictionary[Any, httpx.AsyncClient]" = weakref.WeakKeyDictionary()
_http_clients_lock = threading.Lock()


def _get_http_client() -> httpx.AsyncClient:
    """Return the shared AsyncClient for the running loop, creating it lazily."""
    loop = asyncio.get_running_loop()
    client = _http_clients.get(loop)
    if client is None or getattr(client, "is_closed", False):
        with _http_clients_lock:
            # A pooled connection holds its loop, so the weak key alone never
            # frees a client made on a short-lived loop (async_to_sync in a
            # Celery task, asyncio.run). Drop the ones whose loop has closed.
            for old_loop in [key for key in list(_http_clients.keys()) if key.is_closed()]:
                _http_clients.pop(old_loop, None)
            client = _http_clients.get(loop)
            if client is None or getattr(client, "is_closed", False):
                client = httpx.AsyncClient(timeout=120.0)
                _http_clients[loop] = client
    return client


async def aclose_llm_clients() -> None:
    """Close every shared HTTP client. Called on ASGI shutdown."""
    with _http_clients_lock:
        clients = list(_http_clients.values())
        _http_clients.clear()
    for client in clients:
        close = getattr(client, "aclose", None)
        if close is None:
            continue
        try:
            await close()
        except Exception:  # nosec B110 - best-effort close at shutdown
            pass


class LLMClient:
    """
    Unified client for LLM interactions.
    Prioritizes Anthropic (Claude) if available, then DeepSeek, then Hugging Face.
    """

    def __init__(self):
        self.anthropic_key = getattr(settings, 'ANTHROPIC_API_KEY', os.environ.get('ANTHROPIC_API_KEY'))
        self.hf_key = getattr(settings, 'HF_API_TOKEN', os.environ.get('HF_API_TOKEN'))
        self.deepseek_key = getattr(settings, 'DEEPSEEK_API_KEY', os.environ.get('DEEPSEEK_API_KEY'))
        self.openai_key = getattr(settings, 'OPENAI_API_KEY', os.environ.get('OPENAI_API_KEY'))
        self._agent_name = getattr(settings, 'KAZI_AGENT_NAME', 'Kazi')

        # Models
        self.claude_model = "claude-sonnet-4-6"
        self.hf_model = "meta-llama/Llama-3.1-8B-Instruct"  # router-friendly chat model
        self.deepseek_model = getattr(
            settings, 'DEEPSEEK_MODEL',
            os.environ.get('DEEPSEEK_MODEL', 'deepseek-v4-flash'),
        )
        self.openai_model = getattr(
            settings, 'OPENAI_MODEL',
            os.environ.get('OPENAI_MODEL', 'gpt-6.1-sol'),
        )

        # Endpoints
        self.anthropic_url = "https://api.anthropic.com/v1/messages"
        self.hf_url = "https://router.huggingface.co/v1/chat/completions"
        # DeepSeek is OpenAI-compatible, so it reuses the OpenAI-style call paths.
        self.deepseek_url = getattr(
            settings, 'DEEPSEEK_BASE_URL',
            os.environ.get('DEEPSEEK_BASE_URL', 'https://api.deepseek.com/v1/chat/completions'),
        )
        # OpenAI's Responses API, not the Chat Completions path DeepSeek/HF use.
        self.openai_url = getattr(
            settings, 'OPENAI_BASE_URL',
            os.environ.get('OPENAI_BASE_URL', 'https://api.openai.com/v1/responses'),
        )
        self.openai_reasoning_effort = getattr(
            settings, 'OPENAI_REASONING_EFFORT',
            os.environ.get('OPENAI_REASONING_EFFORT', 'low'),
        )

    def _openai_config(self, provider: str, model_name: Optional[str] = None):
        """Endpoint URL, API key, and model for an OpenAI-compatible provider."""
        if provider == "deepseek":
            return self.deepseek_url, self.deepseek_key, (model_name or self.deepseek_model)
        return self.hf_url, self.hf_key, (model_name or self.hf_model)

    def _configured_providers(self) -> List[str]:
        """Providers whose API key is set, in the documented fallback order."""
        return [p for p in PROVIDER_ORDER if getattr(self, _PROVIDER_KEY_ATTR[p], None)]

    def default_provider(self) -> Optional[str]:
        """The provider that answers a chat turn when the room states no preference.

        ``LLM_DEFAULT_PROVIDER`` names it. If that setting is unset (or names a
        provider with no key), the first configured provider in the documented
        order (anthropic, deepseek, huggingface) is used. Returns None when no
        provider key is configured.
        """
        configured = self._configured_providers()
        preferred = str(getattr(settings, "LLM_DEFAULT_PROVIDER", "") or "").strip().lower()
        if preferred == "openai":
            if self.openai_key:
                return "openai"
            logger.warning(
                "LLM_DEFAULT_PROVIDER='openai' has no configured API key; using %r instead.",
                configured[0] if configured else None,
            )
            return configured[0] if configured else None
        if preferred:
            if preferred in configured:
                return preferred
            logger.warning(
                "LLM_DEFAULT_PROVIDER=%r has no configured API key; using %r instead.",
                preferred, configured[0] if configured else None,
            )
        return configured[0] if configured else None

    def _auto_provider_order(self) -> List[str]:
        """Default provider first, then the other configured providers.

        Only the caller-visible behavior of ``create_message``/``stream_message``
        with no explicit provider: the operator's default answers, the rest are
        fallbacks if it errors.
        """
        default = self.default_provider()
        order = [default] if default else []
        for provider in self._configured_providers():
            if provider not in order:
                order.append(provider)
        return order

    def _provider_order(self, model_role: str, provider_preference: Optional[str]) -> List[str]:
        role = (model_role or "default").lower()
        preference = (provider_preference or "").lower().strip()
        if preference:
            primary = preference
            ordered = [preference, "deepseek", "anthropic", "huggingface", "openai"]
        elif role == "planner":
            primary = getattr(settings, "LLM_PLANNER_PROVIDER", "anthropic").lower()
            ordered = [primary, "deepseek", "anthropic", "huggingface"]
        elif role == "executor":
            primary = getattr(settings, "LLM_EXECUTOR_PROVIDER", "huggingface").lower()
            ordered = [primary, "deepseek", "huggingface", "anthropic"]
        elif role == "reviewer":
            primary = getattr(settings, "LLM_REVIEWER_PROVIDER", "anthropic").lower()
            ordered = [primary, "deepseek", "anthropic", "huggingface"]
        else:
            primary = self.default_provider()
            ordered = (
                [primary, "anthropic", "deepseek", "huggingface"]
                if primary else ["anthropic", "deepseek", "huggingface"]
            )
        # OpenAI is only a candidate when this call named it (preference, role
        # setting, or the operator's default), never a silent trailing fallback.
        allowed = {"deepseek", "anthropic", "huggingface"}
        if primary == "openai":
            allowed.add("openai")
        seen = set()
        result: List[str] = []
        for item in ordered:
            if item in allowed and item not in seen:
                result.append(item)
                seen.add(item)
        return result

    def _model_for(self, provider: str, model_role: str) -> str:
        role = (model_role or "default").lower()
        if provider == "anthropic":
            if role == "planner":
                return getattr(settings, "LLM_PLANNER_MODEL", self.claude_model)
            if role == "executor":
                return getattr(settings, "LLM_EXECUTOR_MODEL", self.claude_model)
            if role == "reviewer":
                return getattr(settings, "LLM_REVIEWER_MODEL", self.claude_model)
            return self.claude_model
        if provider == "deepseek":
            if role == "planner":
                return getattr(settings, "LLM_PLANNER_MODEL", self.deepseek_model)
            if role == "executor":
                return getattr(settings, "LLM_EXECUTOR_MODEL", self.deepseek_model)
            if role == "reviewer":
                return getattr(settings, "LLM_REVIEWER_MODEL", self.deepseek_model)
            return self.deepseek_model
        if provider == "openai":
            if role == "planner":
                return getattr(settings, "LLM_PLANNER_MODEL", self.openai_model)
            if role == "executor":
                return getattr(settings, "LLM_EXECUTOR_MODEL", self.openai_model)
            if role == "reviewer":
                return getattr(settings, "LLM_REVIEWER_MODEL", self.openai_model)
            return self.openai_model
        if role == "planner":
            return getattr(settings, "LLM_PLANNER_MODEL", self.hf_model)
        if role == "executor":
            return getattr(settings, "LLM_EXECUTOR_MODEL", self.hf_model)
        if role == "reviewer":
            return getattr(settings, "LLM_REVIEWER_MODEL", self.hf_model)
        return self.hf_model

    def _estimate_tokens(self, text: Optional[str]) -> int:
        """Rough token estimation: ~4 chars per token."""
        if not text:
            return 0
        return max(1, len(text) // 4)

    def _message_content_to_text(self, content: Any) -> str:
        """Flatten Anthropic-style message content blocks into plain text."""
        if isinstance(content, str):
            return content
        if not isinstance(content, list):
            return str(content or "")

        parts = []
        for block in content:
            if not isinstance(block, dict):
                parts.append(str(block))
                continue
            block_type = block.get("type")
            if block_type == "text":
                parts.append(str(block.get("text", "")))
            elif block_type == "tool_result":
                payload = block.get("content", "")
                if not isinstance(payload, str):
                    payload = json.dumps(payload, default=str)
                parts.append(f"[tool_result] {payload}")
            elif block_type == "tool_use":
                name = block.get("name", "tool")
                tool_input = block.get("input", {})
                parts.append(
                    f"[tool_use request] {name} {json.dumps(tool_input, default=str)}"
                )
            elif block_type == "provider_state":
                continue
            else:
                parts.append(str(block))
        return "\n".join(part for part in parts if part)

    def _messages_to_plain_text(self, messages: List[Dict[str, Any]]) -> str:
        """Convert structured chat history to a plain transcript for fallback models."""
        lines = []
        for msg in strip_provider_state_blocks(messages):
            role = str(msg.get("role", "user")).upper()
            text = self._message_content_to_text(msg.get("content", ""))
            if text:
                lines.append(f"{role}: {text}")
        return "\n\n".join(lines)

    async def _create_hf_fallback_message(
        self,
        *,
        messages: List[Dict[str, Any]],
        system: str,
        temperature: float,
        max_tokens: int,
        user_id: Optional[int],
        model: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        provider: str = "huggingface",
    ) -> Dict[str, Any]:
        """Fallback for create_message via an OpenAI-compatible provider (HF or DeepSeek)."""
        prompt = self._messages_to_plain_text(messages)
        _agent = getattr(self, "_agent_name", "Kazi")
        fallback_system = system or f"You are {_agent}, a helpful AI assistant."
        if tools:
            fallback_system += (
                "\n\nTool execution is currently unavailable in this mode. "
                "Answer directly, and briefly mention any missing external actions."
            )

        response_text = await self._call_huggingface(
            fallback_system,
            prompt,
            temperature,
            max_tokens,
            False,
            model_name=model or self._model_for(provider, "executor"),
            provider=provider,
        )

        input_tokens = self._estimate_tokens(fallback_system) + self._estimate_tokens(prompt)
        output_tokens = self._estimate_tokens(response_text)

        return {
            "id": f"{provider}-fallback-message",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": response_text}],
            "stop_reason": "end_turn",
            "usage": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
            },
        }

    # ------------------------------------------------------------------ #
    #  OpenAI-compatible tool-calling adapter (DeepSeek)                   #
    #  Translates the Anthropic Messages contract (content blocks +       #
    #  tool_use / tool_result, stop_reason) to/from OpenAI chat tools so  #
    #  the agent loop keeps working unchanged on a non-Anthropic model.   #
    # ------------------------------------------------------------------ #
    def _anthropic_to_openai_messages(self, system: str, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        messages = strip_provider_state_blocks(messages)
        out: List[Dict[str, Any]] = []
        if system:
            content = system if isinstance(system, str) else self._message_content_to_text(system)
            out.append({"role": "system", "content": _static_first(content)})
        for m in messages:
            role = m.get("role")
            content = m.get("content")
            if isinstance(content, str):
                out.append({"role": role, "content": content})
                continue
            if not isinstance(content, list):
                out.append({"role": role, "content": str(content or "")})
                continue
            if role == "assistant":
                text_parts: List[str] = []
                tool_calls: List[Dict[str, Any]] = []
                for b in content:
                    if not isinstance(b, dict):
                        text_parts.append(str(b))
                    elif b.get("type") == "text":
                        text_parts.append(b.get("text", ""))
                    elif b.get("type") == "tool_use":
                        tool_calls.append({
                            "id": b.get("id"),
                            "type": "function",
                            "function": {
                                "name": b.get("name"),
                                "arguments": json.dumps(b.get("input", {}), default=str),
                            },
                        })
                msg: Dict[str, Any] = {
                    "role": "assistant",
                    "content": "\n".join(p for p in text_parts if p) or None,
                }
                if tool_calls:
                    msg["tool_calls"] = tool_calls
                out.append(msg)
            elif role == "user":
                tool_results = [
                    b for b in content
                    if isinstance(b, dict) and b.get("type") == "tool_result"
                ]
                if tool_results:
                    for b in tool_results:
                        payload = b.get("content")
                        if not isinstance(payload, str):
                            payload = self._message_content_to_text(payload)
                        out.append({
                            "role": "tool",
                            "tool_call_id": b.get("tool_use_id"),
                            "content": payload,
                        })
                    leftover = self._message_content_to_text([
                        b for b in content
                        if isinstance(b, dict) and b.get("type") == "text"
                    ])
                    if leftover.strip():
                        out.append({"role": "user", "content": leftover})
                else:
                    pictures = [b for b in content if isinstance(b, dict) and b.get("type") == "image"]
                    text = self._message_content_to_text([b for b in content if b not in pictures])
                    out.append({"role": "user", "content": [
                        *({"type": "image_url", "image_url": {"url": picture_url(b)}} for b in pictures),
                        {"type": "text", "text": text},
                    ] if pictures else text})
            else:
                out.append({"role": role, "content": self._message_content_to_text(content)})
        return out

    def _anthropic_tools_to_openai(self, tools: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for t in tools or []:
            if not isinstance(t, dict) or "input_schema" not in t:
                continue
            out.append({
                "type": "function",
                "function": {
                    "name": t.get("name"),
                    "description": t.get("description", ""),
                    "parameters": t.get("input_schema") or {"type": "object", "properties": {}},
                },
            })
        return out

    @staticmethod
    def _call_ids(body: Dict[str, Any]) -> set:
        """The ids of the tool calls this request already holds, from earlier steps."""
        return {
            call.get("id") for message in body.get("messages") or [] for call in message.get("tool_calls") or []
        }

    @staticmethod
    def _unused_call_id(call_id: str, used: set) -> str:
        """``call_id``, or a new one when an earlier call has it.

        The loop takes a second call with the same id for one that already ran.
        """
        if call_id in used:
            call_id = f"call_{uuid.uuid4().hex}"
        used.add(call_id)
        return call_id

    def _openai_response_to_anthropic(
        self, data: Dict[str, Any], used_call_ids: Optional[set] = None,
    ) -> Dict[str, Any]:
        choice = (data.get("choices") or [{}])[0]
        message = choice.get("message", {}) or {}
        finish = choice.get("finish_reason")
        blocks: List[Dict[str, Any]] = []
        text = message.get("content")
        if isinstance(text, list):
            # Some compatible servers send the content in pieces, as they accept it.
            text = "".join(
                part["text"] for part in text if isinstance(part, dict) and isinstance(part.get("text"), str)
            )
        if text:
            blocks.append({"type": "text", "text": text})
        tool_calls = message.get("tool_calls") or []
        used_call_ids = set() if used_call_ids is None else used_call_ids
        for idx, tc in enumerate(tool_calls):
            fn = tc.get("function", {}) or {}
            blocks.append({
                "type": "tool_use",
                "id": self._unused_call_id(tc.get("id") or f"call_{idx}", used_call_ids),
                "name": fn.get("name"),
                "input": parse_tool_arguments(fn.get("arguments")),
            })
        if finish == "length":
            # A cut-off response is a length stop even if it carries tool
            # calls: the calls may be incomplete and must not be dispatched.
            stop_reason = "max_tokens"
        elif tool_calls:
            stop_reason = "tool_use"
        else:
            stop_reason = "end_turn"
        if not blocks:
            blocks = [{"type": "text", "text": ""}]
        usage = data.get("usage", {}) or {}
        return {
            "id": data.get("id", "openai-message"),
            "type": "message",
            "role": "assistant",
            "content": blocks,
            "stop_reason": stop_reason,
            "usage": {
                "input_tokens": usage.get("prompt_tokens", 0),
                "output_tokens": usage.get("completion_tokens", 0),
            },
        }

    def _openai_chat_body(
        self,
        *,
        model_name: Optional[str],
        messages: List[Dict[str, Any]],
        system: str,
        tools: Optional[List[Dict[str, Any]]],
        temperature: float,
        max_tokens: int,
    ) -> Dict[str, Any]:
        """The chat-completions body shared by create_message and stream_message."""
        body: Dict[str, Any] = {
            "model": model_name,
            "messages": self._anthropic_to_openai_messages(system, messages),
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        oai_tools = self._anthropic_tools_to_openai(tools)
        if oai_tools:
            body["tools"] = oai_tools
        return body

    async def _create_openai_message(
        self,
        *,
        provider: str,
        messages: List[Dict[str, Any]],
        system: str,
        tools: Optional[List[Dict[str, Any]]],
        temperature: float,
        max_tokens: int,
        user_id: Optional[int],
        model: Optional[str] = None,
    ) -> Dict[str, Any]:
        """create_message via an OpenAI-compatible endpoint, with tool calling."""
        url, key, model_name = self._openai_config(provider, model)
        body = self._openai_chat_body(
            model_name=model_name,
            messages=messages,
            system=system,
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens,
        )

        client = _get_http_client()
        response = await client.post(
            url,
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json=body,
            timeout=120.0,
        )
        if response.status_code != 200:
            raise Exception(_provider_error(
                provider, "create_message", response.status_code,
                response.text,
            ))
        data = response.json()

        usage = self._real_token_counts(data.get("usage"))
        if len(usage) < 2:
            message = (data.get("choices") or [{}])[0].get("message") or {}
            usage = self._estimate_missing_usage(usage, body, message)
        result = self._openai_response_to_anthropic({**data, "usage": usage}, self._call_ids(body))
        result["usage"].update(self._thinking_count(data.get("usage")))
        if usage.get("estimated"):
            result["usage"]["estimated"] = True
        return result

    @staticmethod
    def _real_token_counts(usage: Any) -> Dict[str, Any]:
        """The provider's counts. A 0, or anything that is no number of tokens, is a missing count."""
        counts = usage if isinstance(usage, dict) else {}
        return {
            name: counts[name] for name in ("prompt_tokens", "completion_tokens")
            if type(counts.get(name)) is int and counts[name] > 0
        }

    @staticmethod
    def _thinking_count(usage: Any) -> Dict[str, int]:
        """How much of the output was thinking, if the provider says so. Thinking is not sent back with the next call."""
        details = usage.get("completion_tokens_details") if isinstance(usage, dict) else None
        count = details.get("reasoning_tokens") if isinstance(details, dict) else None
        return {"thinking_tokens": count} if type(count) is int and count >= 0 else {}

    def _estimate_missing_usage(
        self, usage: Dict[str, Any], body: Dict[str, Any], message: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Without a count the reply would be free: the hourly limit would never see it."""
        # The tools are part of what a provider counts. Left out, the next real count would bill them as new work.
        asked = [self._without_ciphertext(body.get("messages") or []), *([body["tools"]] if body.get("tools") else [])]
        replied = [message.get("content"), message.get("reasoning_content")]
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            replied += [function.get("name"), function.get("arguments")]
        for name, parts in (("prompt_tokens", asked), ("completion_tokens", replied)):
            if name not in usage:
                usage = {**usage, name: self._estimate_parts(parts), "estimated": True}
        return usage

    @staticmethod
    def _estimate_parts(parts: List[Any]) -> int:
        """A quarter of the bytes: about 1 token for 4 English letters, 2 Arabic letters or 1.3 Chinese characters."""
        text = "".join(
            part if isinstance(part, str) else json.dumps(part, default=str, ensure_ascii=False) for part in parts if part
        )
        return max(1, len(text.encode("utf-8", "replace")) // 4) if text else 0

    @classmethod
    def _without_ciphertext(cls, part: Any) -> Any:
        """A copy without encrypted thinking, sound and pictures: their length says nothing about tokens."""
        if isinstance(part, list):
            return [cls._without_ciphertext(item) for item in part]
        if not isinstance(part, dict):
            return part
        hidden = {"reasoning": "encrypted_content", "thinking": "signature", "redacted_thinking": "data", "input_audio": "audio_url"}
        hidden.update({"image": "source", "input_image": "image_url", "image_url": "image_url"})
        secret = hidden.get(str(part.get("type")))
        return {name: cls._without_ciphertext(value) for name, value in part.items() if name != secret}

    def _charge_missing_counts(self, reply: Dict[str, Any], body: Dict[str, Any]) -> Dict[str, Any]:
        """``_estimate_missing_usage`` for a reply in Anthropic's shape: Anthropic's own and OpenAI Responses."""
        usage = {
            name: value for name, value in (reply["usage"] if isinstance(reply.get("usage"), dict) else {}).items()
            if not name.endswith("_tokens") or (type(value) is int and value >= 0)
        }
        missing = {}
        if not any(usage.get(f"{kind}input_tokens") for kind in ("", "cache_read_", "cache_creation_")):
            asked = ("system", "instructions", "messages", "input", "tools")
            missing["input_tokens"] = self._estimate_parts([self._without_ciphertext(body.get(part)) for part in asked])
        if not usage.get("output_tokens"):
            content = reply.get("content") or []
            replied = []
            for block in content if isinstance(content, list) else [content]:
                kinds = ("text", "thinking", "name", "input")
                replied += [block.get(part) for part in kinds] if isinstance(block, dict) else [block]
            # A reply cut off by its limit used all of it, also when the thinking that filled it is not shown.
            limit = body.get("max_tokens") or body.get("max_output_tokens")
            cut = reply.get("stop_reason") == "max_tokens" and limit
            missing["output_tokens"] = limit if cut else self._estimate_parts(replied)
        if any(missing.values()):
            reply["usage"] = {**usage, **missing, "estimated": True}
        return reply

    async def _create_openai_responses(
        self,
        *,
        messages: List[Dict[str, Any]],
        system: str,
        tools: Optional[List[Dict[str, Any]]],
        temperature: float,
        max_tokens: int,
        model: Optional[str] = None,
        capture: Optional[Dict[str, Any]] = None,
        sound: Optional[str] = None,
    ) -> Dict[str, Any]:
        """create_message via OpenAI's native Responses API."""
        if not self.openai_key:
            raise Exception("OpenAI API key is not configured.")
        body = build_responses_request(
            model=model or self._model_for("openai", "default"),
            instructions=_static_first(system),
            messages=messages,
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens,
            reasoning_effort=self.openai_reasoning_effort,
            sound=sound,
        )
        if capture is not None:
            capture["request"] = body
        client = _get_http_client()
        try:
            response = await client.post(
                self.openai_url,
                headers={
                    "Authorization": f"Bearer {self.openai_key}",
                    "Content-Type": "application/json",
                },
                json=body,
                timeout=_OPENAI_TIMEOUT,
            )
        except httpx.TimeoutException:
            raise OpenAITimeoutError() from None
        if response.status_code != 200:
            raise OpenAIAPIError(
                response.status_code,
                _provider_error_label(response.text),
                message=_provider_error(
                    "OpenAI", "create_message", response.status_code,
                    response.text,
                ),
            )
        data = response.json()
        if capture is not None:
            capture["body"] = data
        return self._charge_missing_counts(parse_responses_body(data, body["model"]), body)

    async def _stream_openai_responses(
        self,
        *,
        messages: List[Dict[str, Any]],
        system: str,
        tools: Optional[List[Dict[str, Any]]],
        temperature: float,
        max_tokens: int,
        model: Optional[str] = None,
        sound: Optional[str] = None,
    ):
        """stream_message via OpenAI's native Responses API."""
        if not self.openai_key:
            raise Exception("OpenAI API key is not configured.")
        body = build_responses_request(
            model=model or self._model_for("openai", "default"),
            instructions=_static_first(system),
            messages=messages,
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens,
            reasoning_effort=self.openai_reasoning_effort,
            sound=sound,
        )
        body["stream"] = True
        client = _get_http_client()
        try:
            async with client.stream(
                "POST",
                self.openai_url,
                headers={
                    "Authorization": f"Bearer {self.openai_key}",
                    "Content-Type": "application/json",
                },
                json=body,
                timeout=_OPENAI_TIMEOUT,
            ) as response:
                if response.status_code != 200:
                    try:
                        error_body = await response.aread()
                    except Exception:
                        error_body = None
                    raise OpenAIAPIError(
                        response.status_code,
                        _provider_error_label(error_body),
                        message=_provider_error(
                            "OpenAI", "stream_message",
                            response.status_code, error_body,
                        ),
                    )
                async with contextlib.aclosing(
                    iter_responses_stream(
                        response.aiter_lines(), body["model"],
                        finish=lambda reply: self._charge_missing_counts(reply, body),
                    )
                ) as events:
                    async for event in events:
                        yield event
        except httpx.TimeoutException:
            raise OpenAITimeoutError() from None

    async def _get_user_token_budget(
        self, user_id: Optional[int], now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Get the hourly work-token limit and the user's usage in the last hour.

        Staff/superuser accounts are exempt. ``used`` is None when usage could
        not be read, so the caller can fail closed instead of treating the hour
        as empty. Returns {"limit": N, "used": M | None, "exempt": bool}.
        """
        if not user_id:
            return {"limit": 999999, "used": 0, "exempt": False}

        limit = int(getattr(settings, "LLM_TOKEN_LIMIT_PER_USER_PER_HOUR", 200000))

        # Staff / superusers are exempt from the token quota (owner debugging, support).
        # Must run via sync_to_async: a sync ORM query inside the async agent
        # loop raises SynchronousOnlyOperation, and the bare except used to
        # swallow it — silently dropping the exemption for every staff user.
        try:
            from django.contrib.auth import get_user_model
            User = get_user_model()
            user = await sync_to_async(
                lambda: User.objects.filter(pk=user_id).only('is_staff', 'is_superuser').first()
            )()
            if user and (user.is_staff or user.is_superuser):
                return {"limit": 10_000_000, "used": 0, "exempt": True}
        except Exception:
            pass

        try:
            used, _ = _read_hourly_usage(user_id, now)
        except Exception:
            used = None
        return {"limit": limit, "used": used, "exempt": False}

    async def _check_token_quota(
        self, estimated_new_tokens: int, user_id: Optional[int],
    ) -> Optional[int]:
        """Refuse a call that breaks the hourly work-token quota (T-F3b).

        ``estimated_new_tokens`` is the work about to be done: an estimate for a
        single-shot call, or 0 for an agent-loop call (whose work is only known
        after it runs and is recorded separately). Raises ``TokenQuotaExceeded``
        when the hour is already full or this call would overrun it. Fails
        closed: if usage cannot be read, the call is refused. Returns what is
        left of the hour, or None when no limit applies.
        """
        if not user_id:
            return None  # No tracking for anonymous

        if not getattr(settings, "LLM_TOKEN_QUOTA_ENABLED", True):
            return None  # Quota disabled (dev) — don't starve batch jobs

        budget = await self._get_user_token_budget(user_id)
        if budget.get("exempt"):
            return None

        used = budget.get("used")
        limit = int(budget.get("limit") or 0)
        if used is None:
            logger.warning("Token quota unreadable for user %s; failing closed", user_id)
            raise TokenQuotaExceeded(
                QUOTA_WINDOW_SECONDS, reason="unreadable", user_id=user_id,
            )

        try:
            estimated_new_tokens = max(0, int(estimated_new_tokens or 0))
        except (TypeError, ValueError):
            estimated_new_tokens = 0

        if used >= limit or used + estimated_new_tokens > limit:
            now = time.time()
            try:
                _, buckets = _read_hourly_usage(user_id, now)
                retry = _seconds_until_under(limit, buckets, now)
            except Exception:
                retry = QUOTA_WINDOW_SECONDS
            logger.warning(
                "Token quota exceeded for user %s: used %s + %s >= limit %s",
                user_id, used, estimated_new_tokens, limit,
            )
            raise TokenQuotaExceeded(retry, reason="limit", user_id=user_id)
        return limit - used

    async def check_hourly_quota(self, user_id: Optional[int]) -> Optional["TokenQuotaExceeded"]:
        """Whether a quota-bound call would be refused right now (T-F3b).

        Returns the ``TokenQuotaExceeded`` a zero-work call would raise — the
        hour is still full, or usage could not be read — or ``None`` when the
        hour has room. Used before telling a user their limit has freed, so the
        harness never claims a resume it has not checked.
        """
        try:
            await self._check_token_quota(0, user_id)
        except TokenQuotaExceeded as exc:
            return exc
        return None

    def _record_token_usage(self, tokens: int, user_id: Optional[int], now: Optional[float] = None) -> None:
        """Add work tokens to the user's rolling-hour quota.

        The add/incr pair is atomic on the backend, so concurrent recordings
        (two rooms, parallel delegations, several worker processes) never lose
        an increment the way a read-modify-write would. ``add`` creates the
        bucket with its TTL when it is absent; every bucket therefore has a
        bounded TTL and usage ages out of the rolling hour even while the user
        keeps calling. A fresh ``incr`` on some backends creates a key WITHOUT
        a TTL, so a ``touch`` after the increment re-arms it; a counter is never
        left immortal.
        """
        if not user_id or tokens <= 0:
            return

        now = time.time() if now is None else float(now)
        bucket = int(now) // QUOTA_BUCKET_SECONDS
        cache_key = _quota_bucket_key(user_id, bucket)
        ttl = QUOTA_WINDOW_SECONDS + QUOTA_BUCKET_SECONDS
        try:
            if cache.add(cache_key, tokens, ttl):
                return
            try:
                cache.incr(cache_key, tokens)
            except ValueError:
                # The bucket expired between add() and incr(); recreate it, and
                # with it the TTL that keeps the counter from living forever.
                if cache.add(cache_key, tokens, ttl):
                    return
                cache.incr(cache_key, tokens)
        except Exception:
            logger.warning("Could not record token usage for user %s", user_id)
            return
        try:
            cache.touch(cache_key, ttl)
        except Exception:
            pass

    def record_work_tokens(self, tokens: int, user_id: Optional[int]) -> None:
        """Record work tokens for a user against the hourly quota (T-F3b).

        The agent loop measures its own work (generated + newly-read input) and
        calls this after each model call, so the resent prompt prefix is never
        charged.
        """
        self._record_token_usage(tokens, user_id)

    async def generate_text(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.7,
        max_tokens: int = 600,
        json_mode: bool = False,
        user_id: Optional[int] = None,
        room_id: Optional[int] = None,
        model_role: str = "default",
        provider_preference: Optional[str] = None,
    ) -> str:
        """
        Generate text using available LLM provider.

        Args:
            system_prompt: System context for the LLM
            user_prompt: User input
            temperature: Sampling temperature (0.0-1.0)
            max_tokens: Max tokens in response
            json_mode: If True, request JSON output
            user_id: User ID for cache isolation (prevent cache poisoning)
            room_id: Room ID for cache isolation

        Raises:
            Exception: If token quota exceeded or all LLM providers fail
        """
        max_tokens = min(max_tokens, getattr(settings, 'LLM_MAX_TOKENS', 700))
        user_prompt = self._truncate(user_prompt)
        system_prompt = self._truncate(system_prompt, is_system=True)
        # A single-shot call has nothing resent, so the whole prompt is new
        # work: estimate what is actually sent and refuse if it would overrun.
        estimated_tokens = self._estimate_tokens(system_prompt) + self._estimate_tokens(user_prompt)
        await self._check_token_quota(estimated_tokens, user_id)
        cache_key = None
        if self._should_cache(json_mode=json_mode, temperature=temperature):
            # Key from the timestamp-free prompt: the date line changes every
            # minute and would otherwise defeat the response cache for
            # otherwise-identical calls in adjacent minutes.
            cache_key = self._cache_key(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                temperature=temperature,
                max_tokens=max_tokens,
                json_mode=json_mode,
                user_id=user_id,
                room_id=room_id,
                model_role=model_role,
                provider_preference=provider_preference,
            )
            cached = cache.get(cache_key)
            if cached:
                return cached
        system_prompt = _inject_current_datetime(system_prompt)
        provider_order = self._provider_order(model_role, provider_preference)
        last_error: Optional[Exception] = None
        for provider in provider_order:
            if provider == "deepseek" and self.deepseek_key:
                try:
                    model_name = self._model_for("deepseek", model_role)
                    response = await self._call_huggingface(
                        system_prompt, user_prompt, temperature, max_tokens,
                        json_mode, model_name, provider="deepseek",
                    )
                    self._record_token_usage(estimated_tokens + self._estimate_tokens(response), user_id)
                    self._store_cache(cache_key, response)
                    return response
                except Exception as e:
                    last_error = e
                    logger.error(f"DeepSeek API failed: {e}. Falling back.")
            if provider == "anthropic" and self.anthropic_key:
                try:
                    model_name = self._model_for("anthropic", model_role)
                    response = await self._call_claude(system_prompt, user_prompt, temperature, max_tokens, model_name)
                    self._record_token_usage(estimated_tokens + self._estimate_tokens(response), user_id)
                    self._store_cache(cache_key, response)
                    return response
                except Exception as e:
                    last_error = e
                    logger.warning(f"Claude API failed: {e}. Falling back.")
            if provider == "openai" and self.openai_key:
                try:
                    user_content = user_prompt
                    if json_mode:
                        user_content += "\n\nRespond with valid JSON only."
                    result = await self._create_openai_responses(
                        messages=[{"role": "user", "content": user_content}],
                        system=system_prompt,
                        tools=None,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        model=self._model_for("openai", model_role),
                    )
                    response = text_from_result(result)
                    usage = result.get("usage", {}) or {}
                    used = (
                        int(usage.get("input_tokens", 0) or 0)
                        + int(usage.get("cache_read_input_tokens", 0) or 0)
                        + int(usage.get("cache_creation_input_tokens", 0) or 0)
                        + int(usage.get("output_tokens", 0) or 0)
                    )
                    # Charge what OpenAI billed even when the reply is rejected below.
                    self._record_token_usage(used, user_id)
                    stop_reason = result.get("stop_reason")
                    if stop_reason == "max_tokens":
                        raise Exception("OpenAI reply was cut off by the output limit.")
                    if stop_reason == "refusal" and not response.strip():
                        raise Exception("OpenAI declined to answer.")
                    self._store_cache(cache_key, response)
                    return response
                except Exception as e:
                    last_error = e
                    logger.error(f"OpenAI API failed: {e}. Falling back.")
            if provider == "huggingface" and self.hf_key:
                try:
                    model_name = self._model_for("huggingface", model_role)
                    response = await self._call_huggingface(system_prompt, user_prompt, temperature, max_tokens, json_mode, model_name)
                    self._record_token_usage(estimated_tokens + self._estimate_tokens(response), user_id)
                    self._store_cache(cache_key, response)
                    return response
                except Exception as e:
                    last_error = e
                    logger.error(f"Hugging Face API failed: {e}")

        if last_error:
            raise Exception(f"All LLM providers failed. Last error: {last_error}")

        raise Exception("No valid API keys configured for Anthropic or Hugging Face.")

    async def generate_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        required_fields: Optional[List[str]] = None,
        temperature: float = 0.2,
        max_tokens: int = 600,
        user_id: Optional[int] = None,
        model_role: str = "default",
        provider_preference: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Generate a JSON object, retrying once with the validation error
        if the first attempt is malformed or missing required fields.

        This turns the old silent ``{}``-on-bad-JSON behavior into a
        one-shot self-repair loop, then degrades gracefully.
        """
        required_fields = required_fields or []

        def _ok(parsed: Any) -> bool:
            if not isinstance(parsed, dict):
                return False
            return all(parsed.get(f) not in (None, "", [], {}) for f in required_fields)

        response_text = await self.generate_text(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            temperature=temperature,
            max_tokens=max_tokens,
            json_mode=True,
            user_id=user_id,
            model_role=model_role,
            provider_preference=provider_preference,
        )
        parsed = self.extract_json(response_text)
        if _ok(parsed):
            return parsed

        if not isinstance(parsed, dict):
            problems = "the response was not valid JSON"
        else:
            missing = [f for f in required_fields if parsed.get(f) in (None, "", [], {})]
            problems = "missing required fields: " + ", ".join(missing)

        repair_prompt = (
            user_prompt
            + f"\n\nYour previous response was invalid: {problems}. "
            + "Respond with a single valid JSON object only."
        )
        response_text = await self.generate_text(
            system_prompt=system_prompt,
            user_prompt=repair_prompt,
            temperature=temperature,
            max_tokens=max_tokens,
            json_mode=True,
            user_id=user_id,
            model_role=model_role,
            provider_preference=provider_preference,
        )
        repaired = self.extract_json(response_text)
        return repaired if _ok(repaired) else parsed

    async def stream_text(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.7,
        max_tokens: int = 600,
        model_role: str = "default",
        provider_preference: Optional[str] = None,
    ):
        """
        Stream text generation. Yields chunks of text.
        """
        max_tokens = min(max_tokens, getattr(settings, 'LLM_MAX_TOKENS', 700))
        system_prompt = _inject_current_datetime(system_prompt)
        user_prompt = self._truncate(user_prompt)
        system_prompt = self._truncate(system_prompt, is_system=True)

        provider_order = self._provider_order(model_role, provider_preference)
        last_error: Optional[Exception] = None
        for provider in provider_order:
            if provider == "openai" and self.openai_key:
                emitted = False
                try:
                    model_name = self._model_for("openai", model_role)
                    async for event in self._stream_openai_responses(
                        messages=[{"role": "user", "content": user_prompt}],
                        system=system_prompt,
                        tools=None,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        model=model_name,
                    ):
                        if event.get("type") == "text" and event.get("text"):
                            emitted = True
                            yield event["text"]
                        elif event.get("type") == "message_done":
                            stop_reason = event.get("stop_reason")
                            if stop_reason == "max_tokens":
                                raise Exception("OpenAI reply was cut off by the output limit.")
                            if stop_reason == "refusal" and not emitted:
                                raise Exception("OpenAI declined to answer.")
                    return
                except Exception as e:
                    if emitted:
                        raise
                    last_error = e
                    logger.error(f"OpenAI API failed: {e}. Falling back.")
            if provider == "deepseek" and self.deepseek_key:
                emitted = False
                try:
                    model_name = self._model_for("deepseek", model_role)
                    async for chunk in self._stream_huggingface(
                        system_prompt, user_prompt, temperature, max_tokens,
                        model_name, provider="deepseek",
                    ):
                        emitted = True
                        yield chunk
                    return
                except Exception as e:
                    # After the first delta reached the consumer, restarting on
                    # another provider would duplicate the partial answer.
                    if emitted:
                        raise
                    last_error = e
                    logger.error(f"DeepSeek API failed: {e}. Falling back.")
            if provider == "anthropic" and self.anthropic_key:
                emitted = False
                try:
                    model_name = self._model_for("anthropic", model_role)
                    async for chunk in self._call_claude_stream(system_prompt, user_prompt, temperature, max_tokens, model_name):
                        if chunk:
                            emitted = True
                            yield chunk
                    return
                except Exception as e:
                    if emitted:
                        raise
                    last_error = e
                    logger.warning(f"Claude API failed: {e}. Falling back.")
            if provider == "huggingface" and self.hf_key:
                emitted = False
                try:
                    model_name = self._model_for("huggingface", model_role)
                    async for chunk in self._stream_huggingface(system_prompt, user_prompt, temperature, max_tokens, model_name):
                        emitted = True
                        yield chunk
                    return
                except Exception as e:
                    if emitted:
                        raise
                    last_error = e
                    logger.error(f"Hugging Face API failed: {e}")

        if last_error:
            raise Exception(f"All LLM providers failed. Last error: {last_error}")

        raise Exception("No valid API keys configured for Anthropic or Hugging Face.")

    # ------------------------------------------------------------------ #
    #  Agent loop methods — full Messages API with tool_use support       #
    # ------------------------------------------------------------------ #

    async def _call_anthropic_create(
        self,
        *,
        messages: List[Dict[str, Any]],
        system: str,
        tools: Optional[List[Dict[str, Any]]],
        temperature: float,
        max_tokens: int,
        user_id: Optional[int],
        model: str,
        use_prompt_cache: bool,
    ) -> Dict[str, Any]:
        """POST a single turn to the Anthropic Messages API and return the body."""
        messages = strip_provider_state_blocks(messages)
        body: Dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "messages": messages,
        }
        if system:
            body["system"] = _anthropic_system(system, use_prompt_cache)
        if tools:
            if use_prompt_cache and tools:
                # Mark the last tool with cache_control so the entire
                # system prompt + tool definitions block is cached together.
                cached_tools = [dict(t) for t in tools]
                last = cached_tools[-1]
                # Only add cache_control to regular tool defs (not server tools)
                if "input_schema" in last:
                    last["cache_control"] = {"type": "ephemeral"}
                body["tools"] = cached_tools
            else:
                body["tools"] = tools

        client = _get_http_client()
        response = await client.post(
            self.anthropic_url,
            headers={
                "x-api-key": self.anthropic_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json=body,
            timeout=120.0,
        )
        if response.status_code != 200:
            raise Exception(_provider_error(
                "Anthropic", "create_message", response.status_code,
                response.text,
            ))

        return self._charge_missing_counts(response.json(), body)

    async def create_message(
        self,
        *,
        messages: List[Dict[str, Any]],
        system: str = "",
        tools: Optional[List[Dict[str, Any]]] = None,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        user_id: Optional[int] = None,
        model: Optional[str] = None,
        use_prompt_cache: bool = False,
        provider: Optional[str] = None,
        sound: Optional[Any] = None,
        pictures: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Call the Anthropic Messages API with full tool_use support.

        Args:
            model: Override model (a catalog model for `provider`). A name that
                does not belong to the provider it is sent to is dropped and the
                provider's own default model is used instead.
            provider: If set ("anthropic" | "deepseek" | "huggingface"), route
                directly to that provider using `model`; when None, the operator's
                default provider answers, with the others as fallbacks.
            sound: The recording of this turn's voice note (chatbot.voice_sound.TurnSound). It is
                loaded only when the model that is really called can hear it.
            pictures: The pictures of this turn (chatbot.pictures.TurnPictures), for a model that can see.
                Without a chosen provider, one that can see goes first when the default cannot.
            use_prompt_cache: If True, wraps the system prompt with cache_control
                for Anthropic prompt caching (~90% cost reduction on cached tokens).

        Returns the raw response dict with keys:
            content: List of content blocks (text and/or tool_use)
            stop_reason: "end_turn" | "tool_use" | "max_tokens"
            usage: {input_tokens, output_tokens, cache_creation_input_tokens, cache_read_input_tokens}, and
                thinking_tokens when the provider says how much of the output was thinking
            reply_limit: {tokens, by}, the limit this reply was asked with (see ``_reply_limit``)
        """
        if not self.anthropic_key and not self.hf_key and not self.deepseek_key and not self.openai_key:
            raise Exception("No valid API keys configured for DeepSeek, Anthropic, Hugging Face, or OpenAI.")

        system = _inject_current_datetime(system)

        # An agent-loop call's work is generated + newly-read input, which the
        # loop measures after the call and records through record_work_tokens.
        # The whole prompt is resent every call, so charging it here would bill
        # the cached prefix over and over (T-F3b). Just refuse a call that
        # starts once the hour is already spent.
        hour_left = await self._check_token_quota(0, user_id)

        if provider:
            if provider == "anthropic" and not self.anthropic_key:
                raise Exception("Anthropic API key is not configured.")
            if provider == "openai" and not self.openai_key:
                raise Exception("OpenAI API key is not configured.")
            return await self._create_limited(
                provider,
                hour_left=hour_left,
                pictures=pictures,
                model=self._model_for_provider(provider, model),
                messages=messages,
                system=system,
                tools=tools,
                temperature=temperature,
                max_tokens=max_tokens,
                user_id=user_id,
                use_prompt_cache=use_prompt_cache,
                sound=sound,
            )

        # Auto routing: the operator's default provider answers first; the other
        # configured providers are fallbacks only if it errors. A caller-supplied
        # model is forwarded only when it belongs to the provider that answers,
        # so a Claude model name never reaches DeepSeek/Hugging Face.
        order = self._auto_provider_order()
        if not order:
            raise Exception("No valid API keys configured for DeepSeek, Anthropic, Hugging Face, or OpenAI.")
        last_error: Optional[Exception] = None
        for candidate, model in await self._attempts(order, model, pictures):
            try:
                return await self._create_limited(
                    candidate,
                    hour_left=hour_left,
                    pictures=pictures,
                    model=self._model_for_provider(candidate, model),
                    messages=messages,
                    system=system,
                    tools=tools,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    user_id=user_id,
                    use_prompt_cache=use_prompt_cache,
                    sound=sound,
                )
            except Exception as exc:
                last_error = exc
                logger.warning("%s create_message failed; trying fallback: %s", candidate, exc)
        raise last_error if last_error else Exception("No LLM provider available.")

    def _model_for_provider(self, provider: str, model: Optional[str]) -> Optional[str]:
        """Forward a caller-supplied model only when it belongs to `provider`.

        Keeps an Anthropic model name out of a DeepSeek/Hugging Face request; the
        provider resolves its own default model instead.
        """
        if model and find_model(provider, model) is not None:
            return model
        return None

    def _reply_limit(
        self, provider: str, model: Optional[str], asked: int, hour_left: Optional[int],
    ) -> Dict[str, Any]:
        """How long the reply of this model may be, and whose limit that is: the "caller", the "hour" or the "model".

        It is worked out for each try, because a switch to another provider or model happens here. What is left of
        the hour never makes it shorter than ``DEFAULT_MAX_OUTPUT``, so a call near the end of it is still useful.
        """
        tokens, by = asked, "caller"
        if hour_left is not None and max(hour_left, DEFAULT_MAX_OUTPUT) <= tokens:
            tokens, by = max(hour_left, DEFAULT_MAX_OUTPUT), "hour"
        own = max_output(provider, model or self._model_for(provider, "default"))
        if own <= tokens:
            tokens, by = own, "model"
        return {"tokens": tokens, "by": by}

    async def _create_limited(
        self, provider: str, *, model: Optional[str], max_tokens: int, hour_left: Optional[int], **request: Any,
    ) -> Dict[str, Any]:
        limit = self._reply_limit(provider, model, max_tokens, hour_left)
        reply = await self._create_showing(provider, model=model, max_tokens=limit["tokens"], **request)
        return {**reply, "reply_limit": limit}

    def _sees(self, provider: str, model: Optional[str]) -> bool:
        info = find_model(provider, model or self._model_for(provider, "default"))
        return info is not None and info.sees

    async def _attempts(self, order: List[str], model: Optional[str], pictures: Optional[Any]) -> List[Any]:
        """Who is asked, in order, and the model named to each. With pictures, one that sees goes first (#575).

        Only a provider that Auto may use anyway: an OpenAI key that is there for voice gets no chat this way.
        """
        attempts = [(candidate, model) for candidate in order]
        if pictures is None or model or self._sees(order[0], None):
            return attempts
        seeing = [(info.provider, info.model) for candidate in order for info in available_models()
                  if info.sees and info.provider == candidate]
        if not seeing or not await pictures.load():
            return attempts
        return [seeing[0], *attempts]

    async def _create_showing(
        self, provider: str, *, pictures: Optional[Any], messages: List[Dict[str, Any]], **request: Any,
    ) -> Dict[str, Any]:
        """``_create_with_provider`` with the turn's pictures in place of their marker, or a note that they are missing."""
        if pictures is None:
            return await self._create_with_provider(provider, messages=messages, **request)
        sees = self._sees(provider, request["model"])
        asked, showing = await pictures.put_in(messages, sees)
        if showing:
            try:
                with self._counted(pictures):
                    return await self._create_with_provider(provider, messages=asked, showing=True, **request)
            except Exception as exc:
                self._raise_unless_refused(provider, exc)
            asked, _ = await pictures.put_in(messages, sees, refused=True)
        reply = await self._create_with_provider(provider, messages=asked, **request)
        if showing:  # it answers without them, so they were the cause
            pictures.drop()
        return reply

    async def _stream_showing(
        self, provider: str, *, pictures: Optional[Any], messages: List[Dict[str, Any]], **request: Any,
    ):
        """``_stream_provider`` with the turn's pictures, as in ``_create_showing``."""
        asked, showing, sees = messages, False, self._sees(provider, request["model"])
        if pictures is not None:
            asked, showing = await pictures.put_in(messages, sees)
        if showing:
            passed_on = False
            try:
                with self._counted(pictures):
                    async with contextlib.aclosing(self._stream_provider(
                        provider, messages=asked, showing=True, **request,
                    )) as events:
                        async for event in events:
                            passed_on = True
                            yield event
                return
            except Exception as exc:
                if passed_on:  # a second try would show the start of the answer twice
                    raise
                self._raise_unless_refused(provider, exc)
            asked, _ = await pictures.put_in(messages, sees, refused=True)
        async with contextlib.aclosing(self._stream_provider(provider, messages=asked, **request)) as events:
            async for event in events:
                if showing:  # it answers without them, so they were the cause
                    pictures.drop()
                    showing = False
                yield event

    @staticmethod
    def _raise_unless_refused(provider: str, exc: Exception) -> None:
        """A request with pictures that the provider refuses is asked again without. Any other error stays."""
        if not _refuses_pictures(exc):
            raise exc
        logger.warning("%s refused a request with pictures (%s); asking without them", provider, exc)

    async def _create_with_provider(
        self,
        provider: str,
        *,
        model: Optional[str],
        messages: List[Dict[str, Any]],
        system: str,
        tools: Optional[List[Dict[str, Any]]],
        temperature: float,
        max_tokens: int,
        user_id: Optional[int],
        use_prompt_cache: bool,
        sound: Optional[Any] = None,
        showing: bool = False,
    ) -> Dict[str, Any]:
        """Dispatch one create_message to a named provider."""
        if provider == "anthropic":
            if not self.anthropic_key:
                raise Exception("Anthropic API key is not configured.")
            return await self._call_anthropic_create(
                messages=messages,
                system=system,
                tools=tools,
                temperature=temperature,
                max_tokens=max_tokens,
                user_id=user_id,
                model=model or self._model_for("anthropic", "default"),
                use_prompt_cache=use_prompt_cache,
            )
        if provider == "deepseek":
            return await self._create_openai_message(
                provider="deepseek",
                messages=messages,
                system=system,
                tools=tools,
                temperature=temperature,
                max_tokens=max_tokens,
                user_id=user_id,
                model=model,
            )
        if provider == "huggingface":
            return await self._create_hf_fallback_message(
                messages=messages,
                system=system,
                temperature=temperature,
                max_tokens=max_tokens,
                user_id=user_id,
                model=model,
                tools=tools,
                provider="huggingface",
            )
        if provider == "openai":
            request = {
                "messages": messages, "system": system, "tools": tools,
                "temperature": temperature, "max_tokens": max_tokens, "model": model,
            }
            heard = await self._heard_by(model, sound)
            if heard:
                try:
                    with self._counted(sound):
                        return await self._create_openai_responses(**request, sound=heard)
                except OpenAIAPIError as exc:
                    self._drop_refused(sound, exc, showing)
            return await self._create_openai_responses(**request)
        raise Exception(f"Unknown LLM provider: {provider}")

    async def _heard_by(self, model: Optional[str], sound: Optional[Any]) -> Optional[str]:
        """The recording, when there is one and this OpenAI model can hear it."""
        if sound is None:
            return None
        info = find_model("openai", model or self._model_for("openai", "default"))
        return await sound.load() if info is not None and info.hears else None

    @contextlib.contextmanager
    def _counted(self, sound: Any):
        """Add the recording to its sender's hourly limit, also when they stop the answer. A failed call adds nothing.

        The loop cannot: the first call of a turn is its baseline, and after that the recording is resent.
        """
        failed = False
        try:
            yield
        except Exception:
            failed = True
            raise
        finally:
            if not failed:
                self.record_work_tokens(sound.new_tokens(), sound.user_id)

    @staticmethod
    def _drop_refused(sound: Any, exc: OpenAIAPIError, showing: bool) -> None:
        """Go on with the words when OpenAI refuses the recording. Any other error stays what it is.

        With pictures in the request too, they are left out first, unless OpenAI names the sound.
        """
        if not refuses_input(exc):
            raise exc
        if showing and "audio" not in exc.code:
            raise exc
        logger.warning("OpenAI refused a request with a recording (%s); asking with the words only", exc.code)
        sound.drop()

    @staticmethod
    def _require_stream_terminal(provider: str, saw_done: bool, finish_reason: Any) -> None:
        if not saw_done and finish_reason is None:
            raise Exception(
                f"{provider} Stream Error 200: stream ended without [DONE] or finish_reason."
            )

    async def _stream_openai_fallback(
        self,
        *,
        messages: List[Dict[str, Any]],
        system: str,
        tools: Optional[List[Dict[str, Any]]],
        temperature: float,
        max_tokens: int,
        provider: str,
        model: Optional[str] = None,
    ):
        """Text-only stream fallback, matching _create_hf_fallback_message."""
        fallback_prompt = self._messages_to_plain_text(messages)
        _agent = getattr(self, "_agent_name", "Kazi")
        fallback_system = system or f"You are {_agent}, a helpful AI assistant."
        if tools:
            fallback_system += (
                "\n\nTool execution is currently unavailable in this mode. "
                "Answer directly, and briefly mention any missing external actions."
            )
        collected_chunks: List[str] = []
        pending_ws = ""
        started = False
        async with contextlib.aclosing(self._stream_huggingface(
            fallback_system,
            fallback_prompt,
            temperature,
            max_tokens,
            model_name=model or self._model_for(provider, "executor"),
            provider=provider,
        )) as chunks:
            async for chunk in chunks:
                if not chunk:
                    continue
                if not started:
                    chunk = chunk.lstrip()
                    if not chunk:
                        continue
                    started = True
                combined = pending_ws + chunk
                emitted = combined.rstrip()
                pending_ws = combined[len(emitted):]
                if emitted:
                    collected_chunks.append(emitted)
                    yield {"type": "text", "text": emitted}
        text = "".join(collected_chunks).strip()
        collected_chunks = [text]
        input_tokens = self._estimate_tokens(fallback_system) + self._estimate_tokens(fallback_prompt)
        output_tokens = self._estimate_tokens("".join(collected_chunks))
        yield {
            "type": "message_done",
            "id": f"{provider}-fallback-message",
            "content": [{"type": "text", "text": text}],
            "stop_reason": "end_turn",
            "usage": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
            },
        }

    async def _stream_deepseek_events(
        self,
        *,
        messages: List[Dict[str, Any]],
        system: str,
        tools: Optional[List[Dict[str, Any]]],
        temperature: float,
        max_tokens: int,
        model: Optional[str] = None,
    ):
        """Stream DeepSeek chat completions with the same request as create_message."""
        provider = "deepseek"
        _, _, model_name = self._openai_config(provider, model)
        body = self._openai_chat_body(
            model_name=model_name,
            messages=messages,
            system=system,
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        body["stream"] = True
        body["stream_options"] = {"include_usage": True}
        async with contextlib.aclosing(self._stream_huggingface(
            provider=provider,
            request_body=body,
            yield_events=True,
        )) as events:
            async for event in events:
                yield event

    async def _stream_provider(
        self,
        provider: str,
        *,
        messages: List[Dict[str, Any]],
        system: str,
        tools: Optional[List[Dict[str, Any]]],
        temperature: float,
        max_tokens: int,
        model: Optional[str],
        use_prompt_cache: bool,
        sound: Optional[Any] = None,
        showing: bool = False,
    ):
        """Stream one named provider, closing its inner stream when stopped."""
        if provider == "anthropic":
            if not self.anthropic_key:
                raise Exception("Anthropic API key is not configured.")
            async with contextlib.aclosing(self._stream_anthropic_events(
                messages=messages,
                system=system,
                tools=tools,
                temperature=temperature,
                max_tokens=max_tokens,
                model=model,
                use_prompt_cache=use_prompt_cache,
            )) as events:
                async for event in events:
                    yield event
            return
        if provider == "openai":
            if not self.openai_key:
                raise Exception("OpenAI API key is not configured.")
            request = {
                "messages": messages, "system": system, "tools": tools,
                "temperature": temperature, "max_tokens": max_tokens, "model": model,
            }
            heard = await self._heard_by(model, sound)
            if heard:
                passed_on = False
                try:
                    with self._counted(sound):
                        async with contextlib.aclosing(self._stream_openai_responses(**request, sound=heard)) as events:
                            async for event in events:
                                passed_on = True
                                yield event
                    return
                except OpenAIAPIError as exc:
                    if passed_on:  # a second try would show the start of the answer twice
                        raise
                    self._drop_refused(sound, exc, showing)
            async with contextlib.aclosing(self._stream_openai_responses(**request)) as events:
                async for event in events:
                    yield event
            return
        if provider == "deepseek":
            async with contextlib.aclosing(self._stream_deepseek_events(
                messages=messages,
                system=system,
                tools=tools,
                temperature=temperature,
                max_tokens=max_tokens,
                model=model,
            )) as events:
                async for event in events:
                    yield event
            return
        if provider == "huggingface":
            async with contextlib.aclosing(self._stream_openai_fallback(
                messages=messages,
                system=system,
                tools=tools,
                temperature=temperature,
                max_tokens=max_tokens,
                provider=provider,
                model=model,
            )) as events:
                async for event in events:
                    yield event
            return
        raise Exception(f"Unknown LLM provider: {provider}")

    async def stream_message(
        self,
        *,
        messages: List[Dict[str, Any]],
        system: str = "",
        tools: Optional[List[Dict[str, Any]]] = None,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        user_id: Optional[int] = None,
        model: Optional[str] = None,
        use_prompt_cache: bool = False,
        provider: Optional[str] = None,
        sound: Optional[Any] = None,
        pictures: Optional[Any] = None,
        unseen: bool = False,
    ):
        """
        Stream from Anthropic Messages API with tool_use support.

        ``unseen`` says that nobody is shown the pieces. A stream that breaks halfway then moves on to the next
        provider, which writes the whole reply again.

        Yields event dicts:
            {"type": "text", "text": "..."}
            {"type": "tool_use_start", "id": "...", "name": "..."}
            {"type": "tool_use_input", "id": "...", "partial_json": "..."}
            {"type": "tool_use_end", "id": "...", "name": "...", "input": {...}}
            {"type": "written", "chars": n}: thinking, or a tool call that is not passed on yet; only to count it
            {"type": "restart"}: the next provider writes the reply again; what came before counts all the same
            {"type": "message_done", "content": [...], "stop_reason": "...", "usage": {...}, "reply_limit": {...}}
        """
        if not self.anthropic_key and not self.hf_key and not self.deepseek_key and not self.openai_key:
            raise Exception("No valid API keys configured for DeepSeek, Anthropic, Hugging Face, or OpenAI.")

        system = _inject_current_datetime(system)
        hour_left = await self._check_token_quota(0, user_id)

        if provider:
            if provider == "anthropic" and not self.anthropic_key:
                raise Exception("Anthropic API key is not configured.")
            if provider == "openai" and not self.openai_key:
                raise Exception("OpenAI API key is not configured.")
            order = [provider]
        else:
            order = self._auto_provider_order()
            if not order:
                raise Exception("No valid API keys configured for DeepSeek, Anthropic, Hugging Face, or OpenAI.")

        last_error: Optional[Exception] = None
        written = False
        for candidate, model in await self._attempts(order, model, None if provider else pictures):
            if written:
                yield {"type": "restart"}
            emitted = written = False
            saw_done = False
            model = self._model_for_provider(candidate, model)
            limit = self._reply_limit(candidate, model, max_tokens, hour_left)
            try:
                async with contextlib.aclosing(self._stream_showing(
                    candidate,
                    pictures=pictures,
                    messages=messages,
                    system=system,
                    tools=tools,
                    temperature=temperature,
                    max_tokens=limit["tokens"],
                    model=model,
                    use_prompt_cache=use_prompt_cache,
                    sound=sound,
                )) as events:
                    async for event in events:
                        if event.get("type") == "message_done":
                            saw_done = True
                            event = {**event, "reply_limit": limit}
                        written = True
                        emitted = emitted or event.get("type") != "written"
                        yield event
                if candidate == "anthropic" and not saw_done:
                    raise Exception("Anthropic stream ended before message_stop.")
                return
            except Exception as exc:
                if provider or saw_done or (emitted and not unseen):
                    raise
                last_error = exc
                logger.warning(
                    "%s stream_message failed; trying fallback: %s", candidate, exc,
                )
        if last_error:
            raise last_error
        raise Exception("No LLM provider available.")

    async def _stream_anthropic_events(
        self,
        *,
        messages: List[Dict[str, Any]],
        system: str = "",
        tools: Optional[List[Dict[str, Any]]] = None,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        model: Optional[str] = None,
        use_prompt_cache: bool = False,
    ):
        """
        Stream from the Anthropic Messages API, yielding event dicts:
            {"type": "text", "text": "..."}
            {"type": "tool_use_start", "id": "...", "name": "..."}
            {"type": "tool_use_input", "id": "...", "partial_json": "..."}
            {"type": "tool_use_end", "id": "...", "name": "...", "input": {...}}
            {"type": "message_done", "content": [...], "stop_reason": "...", "usage": {...}}
        Raises on any transport/API error — fallback policy lives in stream_message.
        """
        messages = strip_provider_state_blocks(messages)
        body: Dict[str, Any] = {
            "model": model or self._model_for("anthropic", "default"),
            "max_tokens": max_tokens,
            "temperature": temperature,
            "messages": messages,
            "stream": True,
        }
        if system:
            body["system"] = _anthropic_system(system, use_prompt_cache)
        if tools:
            if use_prompt_cache and tools:
                cached_tools = [dict(t) for t in tools]
                last = cached_tools[-1]
                if "input_schema" in last:
                    last["cache_control"] = {"type": "ephemeral"}
                body["tools"] = cached_tools
            else:
                body["tools"] = tools

        client = _get_http_client()
        async with client.stream(
            "POST",
            self.anthropic_url,
            headers={
                "x-api-key": self.anthropic_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json=body,
            timeout=120.0,
        ) as response:
            if response.status_code != 200:
                try:
                    error_body = await response.aread()
                except Exception:
                    error_body = None
                raise Exception(_provider_error(
                    "Anthropic", "stream_message", response.status_code,
                    error_body,
                ))

            blocks: Dict[int, Dict[str, Any]] = {}
            accumulated_json: Dict[int, str] = {}
            usage: Dict[str, Any] = {}
            message_id = None
            stop_reason = None
            stop_sequence = None

            async for line in response.aiter_lines():
                if not line or not line.startswith("data: "):
                    continue
                payload = line[6:]
                if payload.strip() == "[DONE]":
                    break

                try:
                    event = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue

                event_type = event.get("type", "")

                if event_type == "message_start":
                    message = event.get("message") or {}
                    message_id = message.get("id", message_id)
                    if message.get("stop_reason") is not None:
                        stop_reason = message.get("stop_reason")
                    if "stop_sequence" in message:
                        stop_sequence = message.get("stop_sequence")
                    start_usage = message.get("usage")
                    if isinstance(start_usage, dict):
                        usage.update(start_usage)
                        for key, value in start_usage.items():
                            if value is None:
                                usage.pop(key, None)

                elif event_type == "content_block_start":
                    idx = event.get("index", 0)
                    raw_block = event.get("content_block", {})
                    block = copy.deepcopy(raw_block) if isinstance(raw_block, dict) else {}
                    blocks[idx] = block
                    block_type = block.get("type")
                    if block_type in ("tool_use", "server_tool_use"):
                        accumulated_json[idx] = ""
                    if block_type == "tool_use":
                        yield {
                            "type": "tool_use_start",
                            "id": block.get("id", ""),
                            "name": block.get("name", ""),
                        }

                elif event_type == "content_block_delta":
                    idx = event.get("index", 0)
                    delta = event.get("delta", {}) or {}
                    delta_type = delta.get("type", "")
                    block = blocks.get(idx)

                    if delta_type == "text_delta":
                        text = delta.get("text", "")
                        if block is not None and block.get("type") == "text":
                            block["text"] = block.get("text", "") + text
                        if text:
                            yield {"type": "text", "text": text}

                    elif delta_type == "input_json_delta":
                        partial = delta.get("partial_json", "")
                        if idx in accumulated_json:
                            accumulated_json[idx] += partial
                        yield {
                            "type": "tool_use_input",
                            "id": block.get("id", "") if block is not None else "",
                            "partial_json": partial,
                        }

                    elif delta_type == "citations_delta":
                        citation = delta.get("citation")
                        if citation is not None and block is not None:
                            if not isinstance(block.get("citations"), list):
                                block["citations"] = []
                            block["citations"].append(citation)

                    elif delta_type == "thinking_delta":
                        if block is not None:
                            block["thinking"] = block.get("thinking", "") + delta.get("thinking", "")
                        yield {"type": "written", "chars": len(delta.get("thinking") or "")}

                    elif delta_type == "signature_delta":
                        if block is not None:
                            block["signature"] = block.get("signature", "") + delta.get("signature", "")

                elif event_type == "content_block_stop":
                    idx = event.get("index", 0)
                    block = blocks.get(idx)
                    if block is not None and block.get("type") in ("tool_use", "server_tool_use"):
                        raw_json = accumulated_json.pop(idx, "")
                        parsed_input = parse_tool_arguments(raw_json)
                        if block.get("type") == "server_tool_use" and UNREADABLE_ARGUMENTS in parsed_input:
                            parsed_input = {}  # the provider ran it already, and gets this block back
                        block["input"] = parsed_input
                        if block.get("type") == "tool_use":
                            yield {
                                "type": "tool_use_end",
                                "id": block.get("id", ""),
                                "name": block.get("name", ""),
                                "input": parsed_input,
                            }

                elif event_type == "message_delta":
                    delta = event.get("delta") or {}
                    if delta.get("stop_reason") is not None:
                        stop_reason = delta.get("stop_reason")
                    if "stop_sequence" in delta:
                        stop_sequence = delta.get("stop_sequence")
                    _merge_usage(usage, event.get("usage"))

                elif event_type == "message_stop":
                    content = [blocks[i] for i in sorted(blocks)]
                    done: Dict[str, Any] = {
                        "type": "message_done",
                        "id": message_id,
                        "content": content,
                        "stop_reason": stop_reason,
                        "usage": usage,
                    }
                    if stop_sequence is not None:
                        done["stop_sequence"] = stop_sequence
                    yield self._charge_missing_counts(done, body)

                elif event_type == "error":
                    raise Exception(_provider_error(
                        "Anthropic", "stream_message",
                        response.status_code, event,
                    ))

    # ------------------------------------------------------------------ #
    #  Original methods (kept for backward compatibility)                 #
    # ------------------------------------------------------------------ #

    async def _call_claude(self, system_prompt: str, user_prompt: str, temperature: float, max_tokens: int, model_name: Optional[str] = None) -> str:
        """Call Anthropic API"""
        client = _get_http_client()
        response = await client.post(
            self.anthropic_url,
            headers={
                "x-api-key": self.anthropic_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json"
            },
            json={
                "model": model_name or self.claude_model,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "system": _static_first(system_prompt),
                "messages": [
                    {"role": "user", "content": user_prompt}
                ]
            },
            timeout=30.0,
        )

        if response.status_code != 200:
            raise Exception(_provider_error(
                "Anthropic", "create_message", response.status_code,
                response.text,
            ))

        data = response.json()
        return data["content"][0]["text"]

    async def _call_claude_stream(self, system_prompt: str, user_prompt: str, temperature: float, max_tokens: int, model_name: Optional[str] = None):
        """
        Stream from Anthropic Messages API.
        Yields small text deltas to reduce perceived latency and token waste.
        """
        client = _get_http_client()
        async with client.stream(
            "POST",
            self.anthropic_url,
            headers={
                "x-api-key": self.anthropic_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json"
            },
            json={
                "model": model_name or self.claude_model,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "system": _static_first(system_prompt),
                "messages": [
                    {"role": "user", "content": user_prompt}
                ],
                "stream": True
            },
            timeout=40.0,
        ) as response:
            if response.status_code != 200:
                try:
                    body = await response.aread()
                except Exception:
                    body = None
                raise Exception(_provider_error(
                    "Anthropic", "stream_message", response.status_code,
                    body,
                ))

            async for line in response.aiter_lines():
                if not line or not line.startswith("data: "):
                    continue
                payload = line[6:]
                if payload.strip() == "[DONE]":
                    break
                try:
                    event = json.loads(payload)
                    # content_block_delta carries the text diff
                    if event.get("type") == "content_block_delta":
                        delta = event.get("delta", {})
                        text = delta.get("text")
                        if text:
                            yield text
                except (json.JSONDecodeError, KeyError, IndexError, TypeError):
                    continue

    async def _call_huggingface(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        max_tokens: int,
        json_mode: bool,
        model_name: Optional[str] = None,
        provider: str = "huggingface",
    ) -> str:
        """Call an OpenAI-compatible /v1/chat/completions API (Hugging Face or DeepSeek)."""
        url, key, model = self._openai_config(provider, model_name)

        # Build messages array in OpenAI/ChatML style. The volatile date stamp
        # goes last so the static system prefix is stable for prompt caching.
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": _static_first(system_prompt)})

        user_content = user_prompt
        if json_mode:
            # Nudge the model to answer with pure JSON
            user_content += "\n\nRespond with valid JSON only."

        messages.append({"role": "user", "content": user_content})

        client = _get_http_client()
        response = await client.post(
            url,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
            },
            json={
                "model": model,
                "messages": messages,
                "max_tokens": max_tokens,
                "temperature": temperature,
                # A short reply has no room to think first: it came back empty.
                **({"thinking": {"type": "disabled"}} if provider == "deepseek" else {}),
            },
            timeout=60.0,
        )

        if response.status_code != 200:
            raise Exception(_provider_error(
                provider, "create_message", response.status_code,
                response.text,
            ))

        data = response.json()

        # HF's OpenAI-compatible response format:
        # {
        #   "choices": [
        #       {
        #           "message": {
        #               "role": "assistant",
        #               "content": "..."
        #           },
        #           ...
        #       }
        #   ],
        #   ...
        # }
        try:
            return (
                data["choices"][0]["message"]["content"]
                .strip()
            )
        except Exception:
            # Fallback: just return the raw data stringified
            return str(data)

    async def _stream_huggingface(
        self,
        system_prompt: Optional[str] = None,
        user_prompt: Optional[str] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        model_name: Optional[str] = None,
        provider: str = "huggingface",
        *,
        request_body: Optional[Dict[str, Any]] = None,
        yield_events: bool = False,
    ):
        """Stream from an OpenAI-compatible SSE endpoint (Hugging Face or DeepSeek)."""
        url, key, model = self._openai_config(
            provider,
            request_body["model"] if request_body is not None else model_name,
        )

        if request_body is not None:
            body = dict(request_body)
        else:
            messages = []
            if system_prompt:
                messages.append({"role": "system", "content": _static_first(system_prompt)})
            messages.append({"role": "user", "content": user_prompt})
            body = {
                "model": model,
                "messages": messages,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "stream": True,
            }

        client = _get_http_client()
        async with client.stream(
            "POST",
            url,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
            },
            json=body,
            timeout=60.0,
        ) as response:
            if response.status_code != 200:
                try:
                    body = await response.aread()
                except Exception:
                    body = None
                raise Exception(_provider_error(
                    provider, "stream_message", response.status_code, body,
                ))
            saw_done = False
            finish_reason = None
            response_id = None
            usage: Dict[str, Any] = {}
            text_parts: List[str] = []
            thought_parts: List[str] = []
            tool_states: Dict[Any, Dict[str, Any]] = {}
            started_tools = set()
            used_call_ids = self._call_ids(body)

            def _start_tool_event(idx, state):
                if state["id"]:
                    tool_id = state["id"]
                else:
                    tool_id = f"call_{sorted(tool_states).index(idx)}"
                tool_id = self._unused_call_id(tool_id, used_call_ids)
                state["started_id"] = tool_id
                state["started_name"] = state["name"]
                return {
                    "type": "tool_use_start",
                    "id": tool_id,
                    "name": state["name"],
                }

            def _drain_tool_inputs(state):
                events = []
                for partial in state["pending_inputs"]:
                    events.append({
                        "type": "tool_use_input",
                        "id": state["started_id"],
                        "partial_json": partial,
                    })
                state["pending_inputs"] = []
                return events

            try:
                async for line in response.aiter_lines():
                    if not line or not line.startswith("data: "):
                        continue
                    data_str = line[6:]
                    if data_str.strip() == "[DONE]":
                        saw_done = True
                        break
                    try:
                        data = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(data, dict):
                        continue
                    if not yield_events:
                        choices = data.get("choices")
                        if not isinstance(choices, list) or not choices:
                            continue
                        choice = choices[0] if isinstance(choices[0], dict) else {}
                        if choice.get("finish_reason") is not None:
                            finish_reason = choice.get("finish_reason")
                        delta = choice.get("delta") or {}
                        if isinstance(delta, dict) and delta.get("content") is not None:
                            yield delta["content"]
                        continue
                    choices = data.get("choices")
                    if not isinstance(choices, list):
                        continue
                    if data.get("id"):
                        response_id = data.get("id")
                    chunk_usage = data.get("usage")
                    if isinstance(chunk_usage, dict):
                        _merge_usage(usage, chunk_usage)
                    for choice in choices:
                        if not isinstance(choice, dict):
                            continue
                        if choice.get("finish_reason") is not None:
                            finish_reason = choice.get("finish_reason")
                        delta = choice.get("delta") or {}
                        if not isinstance(delta, dict):
                            continue
                        if isinstance(delta.get("reasoning_content"), str):
                            thought_parts.append(delta["reasoning_content"])
                            yield {"type": "written", "chars": len(delta["reasoning_content"])}
                        content = delta.get("content")
                        if isinstance(content, str) and content:
                            text_parts.append(content)
                            yield {"type": "text", "text": content}
                        for position, tc in enumerate(delta.get("tool_calls") or []):
                            if not isinstance(tc, dict):
                                continue
                            idx = tc.get("index", position)
                            if idx is None:
                                raise Exception(
                                    f"{provider} Stream Error {response.status_code}: "
                                    "tool call index is null."
                                )
                            state = tool_states.get(idx)
                            if state is None:
                                state = {
                                    "id": None,
                                    "name": None,
                                    "arguments": "",
                                    "pending_inputs": [],
                                    "started_id": None,
                                    "started_name": None,
                                }
                                tool_states[idx] = state
                                for old_idx in sorted(tool_states):
                                    if old_idx == idx:
                                        continue
                                    old_state = tool_states[old_idx]
                                    if (
                                        old_idx not in started_tools
                                        and old_state["id"]
                                        and old_state["name"]
                                    ):
                                        started_tools.add(old_idx)
                                        yield _start_tool_event(old_idx, old_state)
                                        for input_event in _drain_tool_inputs(old_state):
                                            yield input_event
                            if tc.get("id"):
                                state["id"] = tc.get("id")
                            fn = tc.get("function") or {}
                            if isinstance(fn, dict) and fn.get("name"):
                                state["name"] = fn.get("name")
                            if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                                arguments = fn.get("arguments")
                                state["arguments"] += arguments
                                state["pending_inputs"].append(arguments)
                            if idx not in started_tools:
                                if state["id"] and state["name"]:
                                    started_tools.add(idx)
                                    yield _start_tool_event(idx, state)
                            if idx in started_tools:
                                for input_event in _drain_tool_inputs(state):
                                    yield input_event
            except httpx.HTTPError as exc:
                message = f"{provider} Stream Error {response.status_code}: {type(exc).__name__}"
                request = None
                try:
                    request = exc.request
                except RuntimeError:
                    pass
                if request is not None:
                    raise type(exc)(message, request=request) from None
                raise type(exc)(message) from None
            self._require_stream_terminal(provider, saw_done, finish_reason)
            if not yield_events:
                return
            for idx in sorted(tool_states):
                state = tool_states[idx]
                if idx not in started_tools:
                    started_tools.add(idx)
                    yield _start_tool_event(idx, state)
                    for input_event in _drain_tool_inputs(state):
                        yield input_event
            raw_tool_calls = []
            for _, state in sorted(tool_states.items()):
                raw_tool_calls.append({
                    "id": state["started_id"],
                    "type": "function",
                    "function": {
                        "name": state["started_name"],
                        "arguments": state["arguments"],
                    },
                })
            message: Dict[str, Any] = {
                "content": "".join(text_parts) if text_parts else None,
                "reasoning_content": "".join(thought_parts),
            }
            if raw_tool_calls:
                message["tool_calls"] = raw_tool_calls
            thinking = self._thinking_count(usage)
            usage = self._real_token_counts(usage)
            prompt_tokens = usage.get("prompt_tokens")
            completion_tokens = usage.get("completion_tokens")
            if prompt_tokens is None or completion_tokens is None:
                usage = self._estimate_missing_usage(usage, body, message)
            synthetic: Dict[str, Any] = {
                "choices": [{
                    "message": message,
                    "finish_reason": finish_reason,
                }],
                "usage": usage,
            }
            if response_id is not None:
                synthetic["id"] = response_id
            result = self._openai_response_to_anthropic(synthetic)
            for block in result["content"]:
                if block.get("type") == "tool_use":
                    yield {
                        "type": "tool_use_end",
                        "id": block.get("id", ""),
                        "name": block.get("name", ""),
                        "input": block.get("input", {}),
                    }
            done_usage = {**result["usage"], **thinking}
            if usage.get("estimated"):
                done_usage = dict(done_usage)
                done_usage["estimated"] = True
            yield {
                "type": "message_done",
                "id": result.get("id"),
                "content": result["content"],
                "stop_reason": result["stop_reason"],
                "usage": done_usage,
            }

    def extract_json(self, text: str) -> Dict:
        """
        Robust JSON extraction from LLM output.
        Handles markdown blocks, trailing text, etc.
        """
        try:
            # 1. Try direct parse
            return json.loads(text)
        except json.JSONDecodeError:
            pass

        # 2. Strip markdown code blocks
        clean_text = text.strip()
        if "```json" in clean_text:
            parts = clean_text.split("```json")
            if len(parts) > 1:
                clean_text = parts[1].split("```")[0]
        elif "```" in clean_text:
            parts = clean_text.split("```")
            if len(parts) > 1:
                clean_text = parts[1]

        # 3. Try finding first { and last }
        try:
            start = clean_text.find("{")
            end = clean_text.rfind("}")
            if start != -1 and end != -1:
                json_str = clean_text[start:end + 1]
                # Primary attempt
                try:
                    return json.loads(json_str)
                except json.JSONDecodeError:
                    # Fallback: tolerate trailing commas/ellipsis using literal_eval
                    import ast
                    try:
                        py_obj = ast.literal_eval(
                            json_str.replace("null", "None")
                                    .replace("true", "True")
                                    .replace("false", "False")
                                    .replace("...", "")
                        )
                        if isinstance(py_obj, dict):
                            return py_obj
                    except Exception:
                        pass
        except Exception:
            pass

        logger.error("Failed to extract JSON from model output (%d chars)", len(text or ""))
        return {}

    def _should_cache(self, json_mode: bool, temperature: float) -> bool:
        if not getattr(settings, "LLM_CACHE_ENABLED", True):
            return False
        min_temp = float(getattr(settings, "LLM_CACHE_MIN_TEMP", 0.3))
        return json_mode or temperature <= min_temp

    def _cache_key(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        max_tokens: int,
        json_mode: bool,
        user_id: Optional[int] = None,
        room_id: Optional[int] = None,
        model_role: str = "default",
        provider_preference: Optional[str] = None,
    ) -> str:
        payload = json.dumps({
            "system": system_prompt,
            "user": user_prompt,
            "temp": temperature,
            "max_tokens": max_tokens,
            "json_mode": json_mode,
            "model": self.claude_model or self.hf_model,
            "role": model_role,
            "provider": provider_preference or "",
            "user_id": user_id,
            "room_id": room_id,
        }, sort_keys=True)
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        return f"llm_cache:{digest}"

    def _store_cache(self, cache_key: Optional[str], response: str) -> None:
        if not cache_key:
            return
        ttl = int(getattr(settings, "LLM_CACHE_TTL_SECONDS", 600))
        if ttl <= 0:
            return
        try:
            cache.set(cache_key, response, ttl)
        except Exception:
            return

    def _truncate(self, prompt: str, is_system: bool = False) -> str:
        """
        Clamp prompt length to avoid runaway token costs.
        """
        if not prompt:
            return ""
        limit = getattr(settings, 'LLM_PROMPT_CHAR_LIMIT', 4000)
        if len(prompt) <= limit:
            return prompt
        suffix = "\n\n[truncated for cost control]"
        if is_system:
            return prompt[:limit] + suffix
        # For user prompts keep the tail (often the question) intact
        head = prompt[: int(limit * 0.6)]
        tail = prompt[-int(limit * 0.3):]
        return head + "\n...\n" + tail + suffix


def extract_json(text: str) -> Dict:
    """
    Robust JSON extraction from LLM output.
    Handles markdown blocks, trailing text, etc.
    Wrapper for the class method or standalone logic.
    """
    # Simply delegate to a temporary instance or duplicate logic
    # to keep it importable as a utility function.
    return LLMClient().extract_json(text)


# Singleton (thread-safe)
_client = None
_client_lock = threading.Lock()


def get_llm_client() -> LLMClient:
    """Get or create the global LLM client instance (thread-safe)."""
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = LLMClient()
    return _client
