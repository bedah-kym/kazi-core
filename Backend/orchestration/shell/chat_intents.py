"""Chat replies that approve a pending action or arm/disarm the shell autopilot window.

Matched as the *whole message*, never as a substring or a prefix: a question
about autopilot, a refusal that mentions it, "stop asking", or "ok, but ..."
must not arm anything or confirm a pending command.
"""
from __future__ import annotations

import re
from typing import Any, Optional, Tuple

_ARM = {"autopilot", "auto pilot", "auto-pilot", "autopilot on", "arm autopilot"}
_DISARM = {"autopilot off", "disarm autopilot", "stop autopilot"}
_APPROVE = {
    "y", "yes", "yeah", "yep", "yup", "ok", "okay", "sure", "approve", "approved",
    "confirm", "confirmed", "proceed", "go ahead", "do it", "run it",
    "please go ahead", "please proceed", "please do", "please do it", "please run it",
    "\U0001F44D",
}
_DECLINE = {"n", "no", "nope", "nah", "no thanks", "no thank you", "don't", "do not", "\U0001F44E"}
_MAX_REPLY_CHARS = 300
_APPROVAL_EDGE = re.compile(r"^[\s,:;]+|[\s.!,]+$")
_APPROVAL_LEAD = re.compile(r"^(?:yes|yeah|yep|yup|ok|okay|sure)[\s,.!]+")
_APPROVAL_TAIL = re.compile(r"[\s,]+(?:please|pls|thanks|thank you)$")
# #358 item 1: a whole approval/decline reply followed by the waiting pause's
# eight-hex short id. ``fullmatch`` keeps a prefix, a longer id or any other
# extra word out.
_ID_REPLY = re.compile(r"(.+?) ([0-9a-f]{8})")
_TRIM = re.compile(r"[\s.!]+$")
# Politeness around the exact phrase is still consent ("sure, autopilot",
# "autopilot please"). Anything else in the message is not.
_LEAD = re.compile(r"^(?:yes|yeah|yep|ok|okay|sure|please)[\s,.!]+")
_TAIL = re.compile(r"[\s,]+(?:please|pls|thanks)$")


def _normalized(text: Any) -> str:
    """Normalize autopilot and host-command replies for whole-message matching.

    Convert truthy input to text, lowercase and collapse whitespace, and remove
    trailing periods/exclamation marks plus one recognized polite prefix and
    suffix. Return an empty string for falsy input or text over 300 characters
    before normalization. Errors from truth testing or text conversion propagate.
    """
    raw = str(text or "")
    if len(raw) > _MAX_REPLY_CHARS:
        return ""
    value = _TRIM.sub("", " ".join(raw.lower().split()))
    return _TAIL.sub("", _LEAD.sub("", value))


_HOST_COMMAND = re.compile(r"^(allow|approve|revoke|block) host (\S+)$")


def host_grant_request(text: Any) -> Optional[Tuple[str, str]]:
    """``("allow" | "revoke", host)`` for an exact ``allow host <name>`` reply.

    Whole-message only, like the autopilot replies: a sentence that merely
    mentions a host never changes the allowlist.
    """
    match = _HOST_COMMAND.match(_normalized(text))
    if not match:
        return None
    verb = "allow" if match.group(1) in ("allow", "approve") else "revoke"
    return verb, match.group(2).strip("`'")


def _reply_core(text: Any) -> str:
    """Normalize approval/decline text, or return empty for invalid input.

    Reject non-strings and strings over 300 characters before normalization.
    Lowercase and collapse whitespace, strip leading commas/colons/semicolons
    and trailing periods/exclamation marks/commas, then remove one trailing
    politeness phrase (please, pls, thanks, or thank you).
    """
    if not isinstance(text, str) or len(text) > _MAX_REPLY_CHARS:
        return ""
    value = _APPROVAL_EDGE.sub("", " ".join(text.lower().split()))
    return _APPROVAL_TAIL.sub("", value)


def is_approval_reply(text: Any) -> bool:
    """True only when the whole reply is an approval.

    "yes", "ok.", "sure, go ahead" and "yes please go ahead" approve. A reply
    that starts with an approval word and then says something else ("ok but
    use a different folder", "ok what does that do?") is not consent.
    Matching ignores case and normalizes whitespace and selected punctuation;
    question marks are not removed. Non-strings and replies over 300 characters
    before normalization return False. At most four leading approval words
    may precede a recognized approval phrase.
    """
    value = _reply_core(text)
    for _ in range(4):
        if value in _APPROVE:
            return True
        rest = _APPROVAL_LEAD.sub("", value)
        if rest == value:
            return False
        value = rest
    return value in _APPROVE


def is_decline_reply(text: Any) -> bool:
    """True when the whole reply is a plain no, including a thumbs-down emoji.

    Matching ignores case, normalizes whitespace and selected punctuation, and
    allows a trailing politeness phrase such as "please" or "thanks". Additional
    text such as "no idea" is not a decline. Non-strings and replies over 300
    characters before normalization return False.
    """
    return _reply_core(text) in _DECLINE


def approval_reply_with_id(text: Any) -> Optional[Tuple[str, str]]:
    """``(consent_head, short_id)`` for "yes <id>" / "no <id>", else ``None``.

    The id must be the message's last word (a trailing "please"/"thanks" is
    normalized away) and exactly eight lowercase hex characters. The rest of
    the message must itself be a whole approval or decline, so a prefix, a
    longer id, a second id or any other extra word is never consent.
    """
    core = _reply_core(text)
    if not core:
        return None
    match = _ID_REPLY.fullmatch(core)
    if not match:
        return None
    head, token = match.group(1), match.group(2)
    if not (is_approval_reply(head) or is_decline_reply(head)):
        return None
    return head, token


def is_autopilot_request(text: Any) -> bool:
    return _normalized(text) in _ARM


def is_autopilot_disarm_request(text: Any) -> bool:
    return _normalized(text) in _DISARM


# Exact chat commands, matched as the whole message like the autopilot replies.
# A sentence that merely contains the word ("start over from the beginning for
# me", "show me my receipt") belongs to the model, not to a directive.
_RESET_COMMANDS = {
    "reset", "start over", "new conversation", "/reset",
    "fresh start", "clear context", "reset context", "forget context",
}
_RECEIPTS_COMMANDS = {
    "receipts", "show receipts", "/receipts",
    "audit trail", "action log", "show actions", "show activity",
}
_UNDO_COMMANDS = {"undo", "undo that", "/undo", "take that back", "undo last action"}
_DISMISS_SUGGESTIONS_COMMANDS = {
    "stop suggestions",
    "dismiss suggestions",
    "no more suggestions",
}
_CANCEL_COMMANDS = {
    "stop",
    "cancel",
    "pause",
    "nevermind",
    "never mind",
    "forget it",
    "drop it",
    "not now",
    "autopilot off",
    "disarm autopilot",
    "stop autopilot",
}
# Whole-message replies that grant a paused turn more budget (T-F3). Kept tight
# so an ordinary sentence is never read as a grant. A plain "yes"/"ok" and the
# continue phrases are added to the set below, but only whole-message.
_BUDGET_EXTEND_COMMANDS = {
    "more budget",
    "give more budget",
    "give me more budget",
    "grant more budget",
    "extend budget",
    "extend the budget",
    "more reasoning budget",
    "yes more budget",
}
_BUDGET_CONTINUE_COMMANDS = {
    "continue",
    "go on",
    "carry on",
}


def is_reset_command(text: Any) -> bool:
    """True only when the whole message asks to start a fresh conversation."""
    return _normalized(text) in _RESET_COMMANDS


def is_receipts_command(text: Any) -> bool:
    """True only when the whole message asks for the recent-action receipts."""
    return _normalized(text) in _RECEIPTS_COMMANDS


def is_undo_command(text: Any) -> bool:
    """True only when the whole message asks to undo the last action."""
    return _normalized(text) in _UNDO_COMMANDS


def is_dismiss_suggestions_command(text: Any) -> bool:
    """True only when the whole message dismisses proactive suggestions."""
    return _normalized(text) in _DISMISS_SUGGESTIONS_COMMANDS


def is_cancel_command(text: Any) -> bool:
    """True only when the whole message is a stop/cancel/pause command.

    The substring matcher stays for a pending action (it fails safe); this is
    the strict form that may disarm autopilot with nothing pending.
    """
    return _normalized(text) in _CANCEL_COMMANDS


def is_budget_extend_reply(text: Any) -> bool:
    """True only when the whole message grants a paused turn more budget.

    Whole-message only, like the approval replies: "can I have more budget?"
    and "give the model more budget if it needs it" are not grants. A plain
    whole-message "yes"/"ok" (the approval replies) or a continue phrase such
    as "continue", "go on" or "carry on" grants it too, so a natural reply does
    not throw the paused work away. An ordinary sentence is never a grant.
    """
    value = _normalized(text)
    if value in _BUDGET_EXTEND_COMMANDS or value in _BUDGET_CONTINUE_COMMANDS:
        return True
    return is_approval_reply(text)
