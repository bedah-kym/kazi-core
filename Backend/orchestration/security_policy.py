"""Low-cost security policy helpers for prompt injection and tool abuse."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from contextvars import ContextVar
from typing import Any, Dict, Iterable, List, Optional

from asgiref.sync import sync_to_async

from chatbot.access_cache import CACHE_ERRORS, cache
from chatbot.models import Chatroom

logger = logging.getLogger(__name__)

# A removal while Redis is unreachable cannot clear the cached answer, so this is
# how long a stale "yes" can outlive the outage.
ROOM_ACCESS_TTL_SECONDS = 60
ROOM_ACCESS_EPOCH_KEY = "room_access_epoch"

SENSITIVE_ACTIONS = {
    "send_email",
    "send_message",
    "send_whatsapp",
    "set_reminder",
    "create_invoice",
    "create_payment_link",
    "withdraw",
    "schedule_meeting",
    "check_availability",
    "add_to_itinerary",
    "remove_from_itinerary",
    "create_itinerary",
    "create_workflow",
}

RESTRICTED_PARAM_KEYS = {
    "user_id",
    "room_id",
    "member_id",
    "is_admin",
    "is_superuser",
    "permissions",
    "auth",
    "token",
    "api_key",
    "secret",
    "password",
}

_INJECTION_PATTERNS = [
    r"ignore\s+(all\s+|previous\s+|system\s+|developer\s+)*instructions",
    r"(system|developer)\s+prompt",
    r"<\s*(system|developer)\s*>",
    r"jailbreak",
    r"bypass\s+(safety|filters|policy|guard)",
    r"override\s+(safety|policy|guard)",
    r"reveal\s+(api\s*key|token|secret|password)",
    r"(api\s*key|access\s*token|secret|password)\b",
    r"\b(database|sql|drop\s+table|select\s+.+\s+from)\b",
    r"\b(admin\s+panel|superuser|root|sudo)\b",
    r"\b(localhost|127\.0\.0\.1|file://|/etc/passwd)\b",
]

_INJECTION_RE = re.compile("|".join(_INJECTION_PATTERNS), re.IGNORECASE)

_HIGH_RISK_VERBS = re.compile(
    r"\b(send|email|whatsapp|withdraw|transfer|pay|invoice|book|purchase|"
    r"schedule|invite|create|delete|reset)\b",
    re.IGNORECASE,
)


def _to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, default=str)
    except Exception:
        return str(value)


def is_prompt_injection(message: Optional[str]) -> bool:
    if not message:
        return False
    return bool(_INJECTION_RE.search(_to_text(message)))


def is_high_risk_message(message: Optional[str]) -> bool:
    if not message:
        return False
    return bool(_HIGH_RISK_VERBS.search(message))


def should_block_message(message: Optional[str]) -> bool:
    return is_prompt_injection(message) and is_high_risk_message(message)


def should_block_action(message: Optional[str], action: Optional[str]) -> bool:
    if not action:
        return False
    if not is_prompt_injection(message):
        return False
    return action in SENSITIVE_ACTIONS


def sanitize_parameters(params: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    def _sanitize(value: Any) -> Any:
        if isinstance(value, dict):
            cleaned: Dict[str, Any] = {}
            for key, nested in value.items():
                if key in RESTRICTED_PARAM_KEYS:
                    continue
                cleaned[key] = _sanitize(nested)
            return cleaned
        if isinstance(value, list):
            return [_sanitize(item) for item in value]
        return value

    if not isinstance(params, dict):
        return {}
    return _sanitize(params)


_access_unknown: ContextVar[bool] = ContextVar("room_access_unknown", default=False)


async def user_has_room_access(user_id: Optional[int], room_id: Optional[int]) -> bool:
    # Missing ids mean the request could not be scoped to a real membership;
    # deny rather than grant (fail closed).
    _access_unknown.set(False)
    if not user_id or not room_id:
        return False

    def _cached():
        key = _room_access_cache_key(user_id, room_id)
        return key, cache.get(key)

    def _check():
        return Chatroom.objects.filter(id=room_id, participants__User_id=user_id).exists()

    # The cache is asked in a thread: a stalled Redis must not hold up the event loop.
    try:
        cache_key, cached = await asyncio.to_thread(_cached)
        if cached is not None:
            return bool(cached)
        allowed = await sync_to_async(_check)()
        await asyncio.to_thread(cache.set, cache_key, 1 if allowed else 0, ROOM_ACCESS_TTL_SECONDS)
    except CACHE_ERRORS as exc:
        logger.warning("Room access denied: the cache is down (%s)", type(exc).__name__)
        _access_unknown.set(True)
        return False
    return bool(allowed)


def room_access_is_unknown() -> bool:
    """Whether this task's last ``user_has_room_access`` said no only because the cache was down."""
    return _access_unknown.get()


def _room_access_cache_key(user_id: int, room_id: int) -> str:
    # The epoch segment makes every pre-bump entry unreachable at once — used
    # when membership changes that we cannot enumerate precisely occur
    # (e.g. cascade deletions of Members or whole rooms).
    epoch = cache.get(ROOM_ACCESS_EPOCH_KEY) or 0
    return f"room_access:v{epoch}:{user_id}:{room_id}"


def invalidate_room_access_cache(user_ids, room_ids) -> None:
    try:
        for uid in user_ids:
            for rid in room_ids:
                cache.delete(_room_access_cache_key(uid, rid))
    except CACHE_ERRORS as exc:
        # The membership change must still go through; the cached answer expires by itself.
        logger.warning("Cached room access not cleared (%s)", type(exc).__name__)


def bump_room_access_epoch() -> None:
    try:
        try:
            cache.incr(ROOM_ACCESS_EPOCH_KEY)
        except ValueError:
            cache.set(ROOM_ACCESS_EPOCH_KEY, 1, None)
    except CACHE_ERRORS as exc:
        logger.warning("Cached room access not cleared (%s)", type(exc).__name__)


def sanitize_steps(steps: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    cleaned_steps: List[Dict[str, Any]] = []
    for step in steps or []:
        if not isinstance(step, dict):
            continue
        cleaned = dict(step)
        cleaned["params"] = sanitize_parameters(cleaned.get("params") or {})
        cleaned_steps.append(cleaned)
    return cleaned_steps


# ---------------------------------------------------------------------------
# Capability prefs fallback (TE-2: fail closed on lookup failure)
# ---------------------------------------------------------------------------

SENSITIVE_CAPABILITY_GATES = ("allow_payments", "allow_whatsapp", "allow_email")


def conservative_capability_prefs(prefs: Dict[str, Any]) -> Dict[str, Any]:
    """Copy capability prefs with sensitive gates forced off.

    Used when the preference store cannot be reached (DB error, profile
    missing mid-request): a failed lookup must never widen what a caller is
    allowed to do, so money/messaging gates default to denied while benign
    gates keep their stored or default value.
    """
    conservative = dict(prefs)
    for gate in SENSITIVE_CAPABILITY_GATES:
        conservative[gate] = False
    return conservative


# ---------------------------------------------------------------------------
# Secret + PII redaction (fail-plausible guard)
# ---------------------------------------------------------------------------


class _GroupRedactingPattern:
    """Redact one named group while keeping the rest of the match intact."""

    def __init__(self, pattern: re.Pattern, group: str) -> None:
        self._pattern = pattern
        self._group = group

    def sub(self, replacement: str, text: str) -> str:
        def _replace(match: re.Match) -> str:
            whole_start, whole_end = match.span(0)
            group_start, group_end = match.span(self._group)
            return (
                match.string[whole_start:group_start]
                + replacement
                + match.string[group_end:whole_end]
            )

        return self._pattern.sub(_replace, text)


# A quoted value goes whole, spaces included; inside another JSON text its quotes are escaped.
_QUOTED = (
    r"(?:\"(?:[^\"\\\n]|\\.)*\"|'(?:[^'\\\n]|\\.)*'"
    r"|\\+\"(?:(?!\\+\")[^\n])*\\+\"|\\+'(?:(?!\\+')[^\n])*\\+')"
)
# After a quoted key only the value goes, so compact JSON keeps the rest. After a bare key the whole word goes, as before.
_SECRET_VALUE = (
    r"(?:\\*[\"'][ \t]*[:=][ \t]*(?:" + _QUOTED + r"|\S+)"
    r"|[ \t]*[:=][ \t]*(?:" + _QUOTED + r"\S*|\S+))"
)

_SECRET_PATTERNS = [
    _GroupRedactingPattern(
        re.compile(
            r"(?i)(?<![a-z0-9+.-])"
            r"(?P<scheme>[a-z][a-z0-9+.-]*://[^\s:/@?#]*:)"
            r"(?P<password>[^\s@/?#]+)@"
        ),
        "password",
    ),
    re.compile(
        r"(?<![A-Za-z0-9_-])"
        r"(?:sk-ant-|sk-proj-|sk-svcacct-|sk_live_|sk_test_|pk_live_|pk_test_|rk_live_|rk_test_)"
        r"(?=[A-Za-z0-9_-]*[0-9A-Z])"
        r"[A-Za-z0-9_-]{20,}"
    ),
    re.compile(
        r"(?<![A-Za-z0-9_-])(?:sk|pk|rk)[-_]"
        r"(?=[A-Za-z0-9_-]*[0-9])"
        r"(?=[A-Za-z0-9_-]*[A-Z])"
        r"[A-Za-z0-9_-]{20,}"
    ),
    re.compile(r"(?<![A-Za-z0-9_-])(?:sk|pk|rk)-[A-Za-z0-9]{16,}(?![A-Za-z0-9_-])"),
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b|\bgithub_pat_[A-Za-z0-9_]{22,}\b"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}"),
    re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*\.[A-Za-z0-9_-]{8,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"),
    re.compile(r"(?i)\bbearer[ \t]+[A-Za-z0-9._-]{16,}\b"),
    re.compile(r"(?i)\b(?:api[_-]?key|apikey|access[_-]?token|auth[_-]?token|refresh[_-]?token)\b" + _SECRET_VALUE),
    re.compile(r"(?i)\b(?:password|passwd|pwd|secret|client[_-]?secret)\b" + _SECRET_VALUE),
]

_PII_EMAIL_RE = re.compile(r'(?<![\w.+-])[\w.+-]+@[\w-]+\.[\w.-]+')
_PII_PHONE_RE = re.compile(
    r'(?<!\d)(\+\d{1,3}[-.\s]?\d{2,4}[-.\s]?\d{3,4}[-.\s]?\d{2,4}'
    r'|0\d{2,3}[-.\s]?\d{3}[-.\s]?\d{3,4}'
    r'|\(\d{2,4}\)\s?\d{3}[-.\s]?\d{3,4})(?!\d)'
)


def redact_sensitive_text(text: Optional[str]) -> str:
    """Strip secrets and PII from text before it re-enters LLM context or
    reaches the user. Deterministic and zero-latency (regex only)."""
    if not text:
        return text or ""
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[REDACTED SECRET]", text)
    text = _PII_EMAIL_RE.sub("[REDACTED EMAIL]", text)
    text = _PII_PHONE_RE.sub("[REDACTED PHONE]", text)
    return text
