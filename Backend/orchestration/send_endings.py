"""What to say when a service gave no clear answer to a send (#220).

A send is "failed" only when nothing can have left. In any other case nobody knows, and Kazi says that.
"""
from __future__ import annotations

from typing import Any, Dict

import httpx

NOT_KNOWN = "No clear answer came back, so it may or may not have gone. Check before sending it again."
NOTHING_SENT = "{service} could not be reached. Nothing was sent."
_NEVER_LEFT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.UnsupportedProtocol)


class AnswerLost(Exception):
    """The request left, and what came back does not say how it ended."""


def ending(exc: Exception, service: str = "The service") -> Dict[str, Any]:
    """The result for a send that ``exc`` cut off. It never repeats the exception's own words."""
    if isinstance(exc, _NEVER_LEFT):
        return {"status": "error", "message": NOTHING_SENT.format(service=service)}
    return {"status": "error", "message": NOT_KNOWN, "outcome_unknown": True}


def answer_of(response: httpx.Response) -> Dict[str, Any]:
    """The body of a clear answer. A server error or an unreadable success is not one."""
    try:
        body = response.json()
    except ValueError:
        body = None
    if 400 <= response.status_code < 500:
        return body if isinstance(body, dict) else {}
    if response.is_success and isinstance(body, dict):
        return body
    raise AnswerLost(f"HTTP {response.status_code}")
