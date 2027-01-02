"""An email that needs no question after untrusted text: a plain one, to somebody this person said yes to before (#636).

The loop asks this only when emails may already go out without a question in the room. Everything that is not
certain keeps the question: a link can carry a secret out, and an address in a text can be a stranger's.
"""
from __future__ import annotations

import logging
import re
import unicodedata
from datetime import timedelta
from typing import Any, Dict, FrozenSet, List

from asgiref.sync import sync_to_async
from django.utils import timezone

from orchestration.action_catalog import resolve_action_alias
from orchestration.security_policy import _PII_EMAIL_RE

logger = logging.getLogger(__name__)

# Set on a call by the loop, never by the model: a call it writes holds only an id, a name and an input.
APPROVED_BEFORE = "approved_before"
DAYS = 30
_PLAIN = frozenset({"to", "subject", "text"})
_ADDRESS = re.compile(r"[a-z0-9_%+-]+(?:\.[a-z0-9_%+-]+)*@[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}", re.ASCII)
_NO_PATH = r"(?!\S*[/#\\])(?!\S*\?\S)"
_AN_ADDRESS_IN_THE_TEXT = re.compile(rf"(?<![/:@\\]){_PII_EMAIL_RE.pattern}{_NO_PATH}")
# What a mail program can make a link of, or a picture. A full stop without a space behind it counts too.
_LINK = re.compile(
    r"://|\\\\|<[a-z!/?]|\]\(|(?<!\w)(?:www\.|(?:https?|mailto|tel|sms|data|file|javascript):)|[^\W_]\.[^\W\d_]{2,}|(?:\d{1,3}\.){3}\d",
    re.IGNORECASE,
)


def _addresses(to: Any) -> FrozenSet[str]:
    """Every address in ``to``. Empty when one of them is not plainly an address, and nothing else."""
    parts = [part.strip(" ").lower() for part in to.split(",")] if isinstance(to, str) else []
    return frozenset(parts) if parts and all(_ADDRESS.fullmatch(part) for part in parts) else frozenset()


def _holds_a_link(text: str) -> bool:
    text = unicodedata.normalize("NFKC", text).replace("\u3002", ".")
    text = "".join(letter for letter in text if unicodedata.category(letter) != "Cf")
    return bool(_LINK.search(_AN_ADDRESS_IN_THE_TEXT.sub(" ", text)))


def _plain_email_to(call: Dict[str, Any]) -> FrozenSet[str]:
    """Who a plain email goes to. Empty when the call is anything else."""
    given = call.get("input")
    if resolve_action_alias(str(call.get("name") or "")) != "send_email" or not isinstance(given, dict):
        return frozenset()
    if not set(given) <= _PLAIN or not all(isinstance(value, str) for value in given.values()):
        return frozenset()
    subject, text = given.get("subject", ""), given.get("text", "")
    if len(f"{subject}.".splitlines()) > 1 or _holds_a_link(subject) or _holds_a_link(text):
        return frozenset()
    return _addresses(given.get("to"))


def _said_yes_to(user_id: Any, room_id: Any) -> FrozenSet[str]:
    """Who got an email in this room that this person approved with a yes. One that went out by itself is not counted."""
    from orchestration.models import ActionReceipt

    sent = ActionReceipt.objects.filter(
        user_id=user_id, room_id=room_id, action="send_email", status="success", result__approval_basis="human",
        created_at__gte=timezone.now() - timedelta(days=DAYS),
    ).values_list("params", flat=True)
    return frozenset().union(*(_addresses((params or {}).get("to")) for params in sent))


async def mark_plain_emails(tool_calls: List[Dict[str, Any]], context: Dict[str, Any]) -> None:
    """Mark each plain email whose every recipient this person approved before, in this room."""
    emails = [(call, to) for call in tool_calls if (to := _plain_email_to(call))]
    user_id, room_id = context.get("user_id"), context.get("room_id")
    if not emails or not user_id or not room_id:
        return
    try:
        known = await sync_to_async(_said_yes_to)(user_id, room_id)
    except Exception as exc:
        logger.error("The earlier emails of room %s could not be read: %s", room_id, type(exc).__name__)
        return
    for call, to in emails:
        if to <= known:
            call[APPROVED_BEFORE] = True
