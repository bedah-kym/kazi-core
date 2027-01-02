"""Read one model step as the provider writes it (#217b-2).

The agent loop consumes :meth:`ModelStep.pieces` and then reads ``response``,
the same dict ``create_message`` returns, so the rest of the loop does not know
whether the step was streamed.
"""
from __future__ import annotations

import asyncio
import contextlib
import re
import time
from typing import Any, AsyncIterator, Callable, Dict, Optional, Set

from django.conf import settings

from orchestration.security_policy import redact_sensitive_text
from orchestration.stream_redaction import StreamRedactor

# Text goes out at most once per window; the first text of a step goes at once.
STREAM_WINDOW_SECONDS = 0.08
# A stop is noticed this often even while the provider sends nothing.
LIVE_CHECK_SECONDS = 0.25
# How long closing the provider's connection may hold up the turn.
CLOSE_SECONDS = 1.0

_NO_KEY_RE = re.compile(r"No valid API keys configured|API key is not configured")
_STATUS_RE = re.compile(r"\b(?:error|http|status)\D{0,12}([45]\d{2})\b", re.IGNORECASE)


def token_streaming_enabled() -> bool:
    return bool(getattr(settings, "KAZI_TOKEN_STREAMING", True))


def model_failure_note(exc: BaseException) -> str:
    """What the user reads when a model call fails.

    Never the exception's own text: it can hold the provider's raw response.
    """
    if _NO_KEY_RE.search(str(exc)):
        return (
            "This server has no API key for the selected model provider, so I "
            "can't reply. Whoever runs the server needs to add one."
        )
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if not isinstance(status, int):
        found = _STATUS_RE.search(str(exc))
        status = int(found.group(1)) if found else None
    detail = f" (HTTP {status})" if status else ""
    return (
        f"The model provider failed{detail}, so I couldn't finish this reply. "
        "Please try again."
    )


class ModelStreamEnded(Exception):
    """The provider's stream stopped without its final result."""


def _forget(task: "asyncio.Task") -> None:
    if not task.cancelled():
        task.exception()


class ModelStep:
    """One streamed model call.

    After :meth:`pieces` ends, either ``response`` holds the full response or
    ``stopped`` is true because the turn was no longer live. A provider failure
    raises out of ``pieces``.
    """

    def __init__(
        self, stream: AsyncIterator[Dict[str, Any]], *, still_live: Callable[[], bool],
        hide: Callable[[str], str] = redact_sensitive_text,
    ) -> None:
        self._hide = hide
        self._stream = stream
        self._still_live = still_live
        self.response: Optional[Dict[str, Any]] = None
        self.stopped = False
        self.sent_text = False
        self._raw_chars = 0
        self._our_calls: Set[Any] = set()
        self._provider_calls: Set[Any] = set()
        self._dropped = (0, 0)  # tokens and provider tool calls of a reply that another provider wrote again

    @property
    def estimated_tokens(self) -> int:
        """Tokens written so far, for a step that ended early. Exact once the provider has reported them."""
        reported = ((self.response or {}).get("usage") or {}).get("output_tokens")
        return int(reported) if reported else self._raw_chars // 4

    @property
    def provider_tool_calls(self) -> int:
        """Tools the provider ran itself so far, such as its web search."""
        return len(self._provider_calls)

    def _account(self, event: Dict[str, Any]) -> None:
        # Counted on arrival, so a step that is cut still answers for all of it.
        kind = event.get("type")
        if kind == "text":
            self._raw_chars += len(event.get("text") or "")
        elif kind == "tool_use_start":
            self._our_calls.add(event.get("id"))
        elif kind == "tool_use_input":
            if not event.get("counted"):  # it came as ``written`` before
                self._raw_chars += len(event.get("partial_json") or "")
            # Only a call that Kazi runs is announced with ``tool_use_start``.
            if "id" in event and event["id"] not in self._our_calls:
                self._provider_calls.add(event.get("id"))
        elif kind == "written":
            self._raw_chars += event["chars"]
        elif kind == "restart":
            self._dropped = (self.estimated_tokens, self.provider_tool_calls)

    def _with_dropped(self, response: Dict[str, Any]) -> Dict[str, Any]:
        """The last provider reports only its own work. What the ones before it wrote and searched counts too."""
        tokens, searches = self._dropped
        if not tokens and not searches:
            return response
        usage = dict(response.get("usage") or {})
        usage["output_tokens"] = int(usage.get("output_tokens") or 0) + tokens
        if "thinking_tokens" in usage:
            usage["thinking_tokens"] += tokens  # like thinking, it is not read again by the next call
        if searches:
            ran = dict(usage.get("server_tool_use") or {})
            ran["web_search_requests"] = int(ran.get("web_search_requests") or 0) + searches
            usage["server_tool_use"] = ran
        return {**response, "usage": usage}

    async def _pump(self, queue: "asyncio.Queue") -> None:
        # One task owns the provider's stream from open to close, so a stop can
        # interrupt a read that is waiting on a silent provider.
        try:
            async with contextlib.aclosing(self._stream) as events:
                async for event in events:
                    self._account(event)
                    queue.put_nowait(event)
        finally:
            queue.put_nowait(None)

    async def pieces(self) -> AsyncIterator[str]:
        """Yield the step's redacted text as it settles."""
        queue: asyncio.Queue = asyncio.Queue()
        pump = asyncio.create_task(self._pump(queue))
        redactor = StreamRedactor(self._hide)
        unread = False
        next_release = 0.0
        try:
            while self.response is None:
                timeout = LIVE_CHECK_SECONDS
                if unread:
                    timeout = min(timeout, max(0.0, next_release - time.monotonic()))
                event: Dict[str, Any] = {}
                # Not wait_for: on Python 3.11 it can swallow a cancel that lands
                # together with an event.
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(timeout):
                        event = await queue.get()
                # First, so a stop also wins over an answer that was just finished.
                if not self._still_live():
                    self.stopped = True
                    return
                if event is None:
                    await asyncio.wait({pump})
                    if not pump.cancelled() and pump.exception() is not None:
                        raise pump.exception()
                    raise ModelStreamEnded("The model stream ended without a result.")
                kind = event.get("type")
                if kind == "message_done":
                    self.response = self._with_dropped(event)
                    break
                text = event.get("text") or "" if kind == "text" else ""
                if text:
                    redactor.feed(text)
                    unread = True
                piece = ""
                if kind == "tool_use_start":
                    # The text is usually over. Show its last word now, not after
                    # the model has written the whole tool input.
                    piece = redactor.pause()
                    unread = False
                elif unread and time.monotonic() >= next_release:
                    piece = redactor.take()
                    unread = False
                if piece:
                    self.sent_text = True
                    next_release = time.monotonic() + STREAM_WINDOW_SECONDS
                    yield piece
            piece = redactor.finish()
            if piece:
                self.sent_text = True
                yield piece
            # Let the finished stream end by itself, so its connection is kept.
            await asyncio.wait({pump}, timeout=LIVE_CHECK_SECONDS)
        finally:
            pump.add_done_callback(_forget)
            pump.cancel()
            await asyncio.wait({pump}, timeout=CLOSE_SECONDS)
