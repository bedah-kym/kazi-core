"""How long one reply may be, and what a reply that was cut off leaves behind (#491)."""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Tuple

from django.conf import settings

from orchestration.model_catalog import DEFAULT_MAX_OUTPUT
from orchestration.token_stream import token_streaming_enabled

DEFAULT_REPLY_TOKENS_MAX = 32000

CUT_REPLY_LINE = "\n\n*(My reply was cut off here.)*\n\n"
CUT_STEP_LINE = "\n\n*(I was cut off while I was writing a step. That step did not run.)*\n\n"
CUT_REPLY_NOTE = (
    "[Harness: your last reply was cut off, because this turn's budget or the hourly token limit ran out while you "
    "wrote it. The user can read the text that came before the cut. A tool call in it did not run: if it is still "
    "needed, write it again in full.]"
)


# A code block in a list stands further in, and can start on the line of its bullet.
_FENCE = re.compile(r"^([ \t]*(?:(?:[-*+]|\d{1,9}[.)])[ \t]+)*)(`{3,}|~{3,})(.*)$", re.MULTILINE)


def close_code_block(text: str) -> str:
    """What ends the code block that ``text`` was cut off in, so that a note after it is not read as code."""
    fence = before = ""
    for start, mark, rest in _FENCE.findall(text):
        if not fence:
            before, fence = start, "" if mark[0] == "`" and "`" in rest else mark
        elif mark.startswith(fence) and not rest.strip() and not start.strip():
            fence = ""
    if not fence:
        return ""
    # As far in as it was opened: further out, the mark would open a block instead.
    return ("" if text.endswith("\n") else "\n") + re.sub(r"\S", " ", before) + fence + "\n\n"


def reply_ceiling(left: int) -> Tuple[int, bool]:
    """The longest reply to ask for with ``left`` tokens of budget, and whether that budget is what limits it.

    Never under ``DEFAULT_MAX_OUTPUT``, so a run near its end can still answer. Without streaming the whole reply
    comes in one piece, and a long one would run into the provider's timeout.
    """
    if not token_streaming_enabled():
        return DEFAULT_MAX_OUTPUT, False
    try:
        most = int(getattr(settings, "AGENT_REPLY_TOKENS_MAX", DEFAULT_REPLY_TOKENS_MAX))
    except (TypeError, ValueError):
        most = DEFAULT_REPLY_TOKENS_MAX
    most = max(most, DEFAULT_MAX_OUTPUT)
    ceiling = max(DEFAULT_MAX_OUTPUT, min(most, left))
    return ceiling, left <= most


def cut_by_us(response: Dict[str, Any], budget_limits: bool) -> int:
    """The limit in tokens that cut this reply off, if it was our budget or the hour's. 0 when it was not.

    Also 0 for a reply that starts with the result of a search from the paused reply before it. That result cannot be
    left out of the next request, so such a turn ends as too long.
    """
    content = [block for block in response.get("content") or [] if isinstance(block, dict)]
    if {block["tool_use_id"] for block in content if block.get("tool_use_id")} - {block.get("id") for block in content}:
        return 0
    limit = response.get("reply_limit") or {}
    ours = limit.get("by") == "hour" or (limit.get("by") == "caller" and budget_limits)
    return int(limit["tokens"]) if ours and response.get("stop_reason") == "max_tokens" else 0


def text_only(content: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """What can be sent back of a reply that was cut off: its text. A provider refuses a call without a result."""
    text = "".join(str(block.get("text") or "") for block in content if block.get("type") == "text")
    return [{"type": "text", "text": text}] if text.strip() else []


def read_again(response: Dict[str, Any], kept: List[Dict[str, Any]]) -> int:
    """How many tokens of this reply come back as input of the next call. They were counted when they were written.

    Exact when the provider says how much was thinking, which is not sent back. Otherwise a low guess from what was
    kept, so that a mistake mostly counts too much work. It is never more than what the reply was charged.
    """
    usage = response.get("usage") or {}
    output = int(usage.get("output_tokens") or 0)
    thinking = usage.get("thinking_tokens")
    if type(thinking) is int and kept == response.get("content"):
        return max(0, output - thinking)
    parts: List[str] = []
    for block in kept:
        if block.get("type") == "text":
            parts.append(str(block.get("text") or ""))
        elif block.get("type") == "tool_use":
            parts += [str(block.get("name") or ""), json.dumps(block.get("input") or {}, default=str, ensure_ascii=False)]
    return min(output, len("".join("".join(parts).split())) // 5)
