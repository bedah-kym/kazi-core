"""Human-armed window for the unsandboxed (`open`) shell profile.

Sandboxed profiles need no window: a command that stays inside the container
runs without asking and only an egress step prompts (see
``docs/plans/2026-10-shell-auto-mode.md``). The `open` profile has no boundary,
so its only autonomy is this explicit, time-boxed, receipted human decision.
Destructive and denied commands still gate inside the window.

Stored per ``(user, room)`` in the profile (no migration). Default OFF. Reads
are lock-free; writes lock the user row (see ``profile_store``).

A window belongs to one stay in the room: it names the person's seats, and it is
dead once they are gone, also when the person comes back.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any, Dict, Optional

from asgiref.sync import async_to_sync
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .profile_store import locked_profile, profile, read_key, room_key, write_key

logger = logging.getLogger(__name__)

AUTOPILOT_KEY = "shell_autopilot"
ARM_ACTION = "shell_autopilot_arm"
DISARM_ACTION = "shell_autopilot_disarm"


def _int_setting(name: str, default: int) -> int:
    try:
        from django.conf import settings

        return max(1, int(getattr(settings, name, default) or default))
    except (TypeError, ValueError):
        return default


def _default_minutes() -> int:
    return _int_setting("SHELL_AUTOPILOT_MINUTES", 30)


def _max_minutes() -> int:
    return _int_setting("SHELL_AUTOPILOT_MAX_MINUTES", 120)


def _read(profile_obj) -> Dict[str, Any]:
    return read_key(profile_obj, AUTOPILOT_KEY)


def can_arm(user_id: Optional[int], room_id: Any) -> bool:
    """Only a member of a room on the unsandboxed profile may arm it (fail closed)."""
    if not user_id or not room_id:
        return False
    try:
        from chatbot.models import Chatroom
        from orchestration.shell.profiles import resolve_profile
        from orchestration.user_preferences import get_user_preferences

        # Resolve exactly as the coordinator's risk gate does.
        if resolve_profile(room_id, get_user_preferences(user_id)).backend != "local":
            return False
        return Chatroom.objects.filter(id=room_id, participants__User_id=user_id).exists()
    except Exception as exc:
        logger.warning("Autopilot eligibility check failed for room %s: %s", room_id, exc)
        return False


def _receipt(user_id: int, room_id: Any, action: str, params: Dict[str, Any]) -> bool:
    from orchestration.action_receipts import record_action_receipt

    receipt = async_to_sync(record_action_receipt)(
        user_id=user_id,
        room_id=room_id,
        action=action,
        service="shell",
        params=params,
        result={},
        status="success",
    )
    return receipt is not None


_PROFILE_UNSET = object()


def status(
    user_id: Optional[int], room_id: Any, *, profile_obj=_PROFILE_UNSET,
) -> Optional[Dict[str, Any]]:
    if profile_obj is _PROFILE_UNSET:
        profile_obj = profile(user_id)
    if not profile_obj:
        return None
    return _read(profile_obj).get(room_key(room_id))


def _seats(user_id: Optional[int], room_id: Any):
    from chatbot.models import Chatroom

    return Chatroom.participants.through.objects.filter(chatroom_id=room_id, member__User_id=user_id)


def _is_from_this_stay(user_id: Optional[int], room_id: Any, entry: Dict[str, Any]) -> bool:
    return _seats(user_id, room_id).filter(pk__in=entry.get("seats") or []).exists()


def armed_here(user_id: Optional[int], room_id: Any, entry: Any) -> bool:
    """Is this window open, and from the person's present stay in the room?"""
    return entry_is_armed(entry) and _is_from_this_stay(user_id, room_id, entry)


def entry_is_armed(entry: Any) -> bool:
    """Has its time not run out? Ask ``armed_here`` before anything runs on it."""
    if not isinstance(entry, dict):
        return False
    parsed = parse_datetime(str(entry.get("expires_at") or ""))
    return bool(parsed and parsed > timezone.now())


def is_armed(
    user_id: Optional[int], room_id: Any, *, profile_obj=_PROFILE_UNSET,
) -> bool:
    return armed_here(user_id, room_id, status(user_id, room_id, profile_obj=profile_obj))


def all_for_user(user_id: Optional[int]) -> Dict[str, Dict[str, Any]]:
    """Return ``{room_key: entry}`` across every room (ops UI)."""
    profile_obj = profile(user_id)
    if not profile_obj:
        return {}
    return {str(room): dict(entry or {}) for room, entry in _read(profile_obj).items()}


def arm(
    user_id: Optional[int],
    room_id: Any,
    *,
    minutes: Optional[int] = None,
    armed_by: Optional[int] = None,
) -> bool:
    """Arm the window. Refused unless eligible and the receipt is written."""
    if not can_arm(user_id, room_id):
        return False
    try:
        mins = _default_minutes() if minutes is None else max(1, int(minutes))
    except (TypeError, ValueError):
        return False
    mins = min(mins, _max_minutes())
    now = timezone.now()
    expires_at = (now + timedelta(minutes=mins)).isoformat()
    with locked_profile(user_id) as profile_obj:
        if not profile_obj:
            return False
        seats = list(_seats(user_id, room_id).values_list("pk", flat=True))
        if not seats:
            return False
        if not _receipt(user_id, room_id, ARM_ACTION, {"minutes": mins, "expires_at": expires_at, "armed_by": armed_by}):
            return False
        store = _read(profile_obj)
        store[room_key(room_id)] = {
            "armed_at": now.isoformat(),
            "expires_at": expires_at,
            "armed_by": armed_by,
            "seats": seats,
        }
        write_key(profile_obj, AUTOPILOT_KEY, store)
    return True


def end_old_window(user_id: Optional[int], room_id: Any) -> bool:
    """Clear a window from an earlier stay. One armed since they came back stays."""
    return disarm(user_id, room_id, reason="left_room", only_old=True)


def disarm(user_id: Optional[int], room_id: Any, *, reason: str = "", only_old: bool = False) -> bool:
    if not user_id:
        return False
    with locked_profile(user_id) as profile_obj:
        if not profile_obj:
            return False
        store = _read(profile_obj)
        key = room_key(room_id)
        if key not in store or (only_old and _is_from_this_stay(user_id, room_id, store[key])):
            return False
        store.pop(key, None)
        write_key(profile_obj, AUTOPILOT_KEY, store)
    try:
        _receipt(user_id, room_id, DISARM_ACTION, {"reason": reason})
    except Exception as exc:
        logger.warning("Autopilot disarm receipt failed for room %s: %s", room_id, exc)
    return True
