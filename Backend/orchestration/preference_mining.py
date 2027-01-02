"""Preference mining (v0.6 L2, #152).

Every approve/deny is a labeled signal: N approvals with zero denials for an
action in a room earns a learned ``auto`` override; a single denial resets the
tally. Overrides only lower friction *inside* the existing approval seam — they
can never grant access a human couldn't approve once — and they are
room-scoped, reversible, and visible on the Settings page.

A learned override ends with the person's own "no" or on the Settings page, and
with nothing else: a card that ran out or was replaced only stops new learning.
Some actions always ask: they are not learned, and not read if they were (#637).
"""
from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from datetime import timedelta
from functools import partial
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from orchestration.action_catalog import get_capability_gate, resolve_action_alias
from orchestration.shell.profile_store import change_preferences, room_key

logger = logging.getLogger(__name__)

LEARNED_OVERRIDES_KEY = "learned_approval_overrides"
_CACHE_TTL_SECONDS = 60
_CHANGE_MARK_SECONDS = 24 * 60 * 60
# When the person took a rule back: what they approved before that does not teach it again.
ASK_AGAIN_KEY = "learned_ask_again"
_DENY_STATUSES = {"rejected", "cancelled", "timed_out"}


def _about_money(action: str) -> bool:
    return get_capability_gate(action) == "allow_payments"


def _card_actions(metadata: Any, action: Any) -> List[str]:
    """The actions one card asked about, each once: a batch is one yes or no for every call in it."""
    calls = (metadata or {}).get("calls") or []
    named = [call.get("tool") for call in calls if isinstance(call, dict) and call.get("tool")] or [action]
    return list(dict.fromkeys(resolve_action_alias(name) for name in named if name))


def _is_a_no(status: Any, reviewed_by_id: Any) -> bool:
    """A person answered. The harness ends a card with the same words, but names nobody."""
    return status in ("rejected", "cancelled") and reviewed_by_id is not None


def _min_approvals() -> int:
    try:
        from django.conf import settings
        return int(getattr(settings, "PREFERENCE_MINING_MIN_APPROVALS", 3) or 3)
    except Exception:
        return 3


def _window_days() -> int:
    try:
        from django.conf import settings
        return int(getattr(settings, "PREFERENCE_MINING_WINDOW_DAYS", 30) or 30)
    except Exception:
        return 30


def mining_enabled() -> bool:
    try:
        from django.conf import settings
        return bool(getattr(settings, "PREFERENCE_MINING_ENABLED", True))
    except Exception:
        return True


def mine_overrides(records: Iterable[Dict[str, Any]], min_approvals: int = 3) -> Dict[str, Dict[str, Dict[str, str]]]:
    """Pure tally: records -> ``{user_id: {room: {action: "auto"}}}``.

    Each record needs ``user_id``, ``room_id``, ``action`` and ``status``.
    A single deny for an (action, room, user) cancels any auto candidate.
    """
    tally: Dict[Any, Dict[str, int]] = defaultdict(lambda: {"approved": 0, "denied": 0})
    for record in records:
        status = str(record.get("status") or "")
        if status == "pending":
            continue
        key = (record.get("user_id"), str(record.get("room_id") if record.get("room_id") is not None else ""), str(record.get("action") or ""))
        if not key[2] or _about_money(key[2]):
            continue
        if status == "approved":
            tally[key]["approved"] += 1
        elif status in _DENY_STATUSES:
            tally[key]["denied"] += 1

    mined: Dict[str, Dict[str, Dict[str, str]]] = {}
    for (user_id, room, action), counts in tally.items():
        if counts["denied"] == 0 and counts["approved"] >= int(min_approvals):
            mined.setdefault(str(user_id), {}).setdefault(room, {})[action] = "auto"
    return mined


def _profile(user_id: Any):
    from django.contrib.auth import get_user_model

    User = get_user_model()
    user = User.objects.select_related("profile").filter(id=user_id).first()
    return getattr(user, "profile", None) if user else None


def get_learned_overrides(user_id: Optional[int]) -> Dict[str, Dict[str, str]]:
    """Return ``{room: {action: policy}}`` learned overrides for a user."""
    if not user_id:
        return {}
    from django.core.cache import cache

    cache_key, mark_key = _cache_keys(user_id)
    kept_there = cache.get_many([cache_key, mark_key])
    mark, cached = kept_there.get(mark_key), kept_there.get(cache_key) or {}
    if "rules" in cached and cached.get("mark") == mark:
        return cached["rules"]
    profile = _profile(user_id)
    stored = ((profile.notification_preferences or {}).get(LEARNED_OVERRIDES_KEY) or {}) if profile else {}
    value = {}
    for room, actions in stored.items():
        kept = {action: policy for action, policy in actions.items() if not _about_money(action)}
        if kept:
            value[room] = kept
    if value:
        value = _without_refused(value, _refused(user_id, timezone.now() - timedelta(days=_window_days())))
    # With the mark from before the read: when the rules were changed meanwhile, nobody uses this.
    cache.set(cache_key, {"mark": mark, "rules": value}, _CACHE_TTL_SECONDS)
    return value


def _cache_keys(user_id: Any) -> Tuple[str, str]:
    return f"learned_overrides:{user_id}", f"learned_overrides_changed:{user_id}"


def _without_refused(rooms: Dict[str, Dict[str, str]], refused: Set[Tuple[str, str]]) -> Dict[str, Dict[str, str]]:
    """The rules without those the person said no to: a "no" counts also when it could not be stored as the end of one."""
    left = {
        room: {action: policy for action, policy in actions.items() if (room, resolve_action_alias(action)) not in refused}
        for room, actions in rooms.items()
    }
    return {room: actions for room, actions in left.items() if actions}


def clear_learned_overrides(user_id: Optional[int]) -> bool:
    """Reversal: drop every learned override for a user. Returns whether any existed."""
    if not user_id:
        return False
    existed = bool(change_preferences(user_id, lambda prefs: prefs.pop(LEARNED_OVERRIDES_KEY, None)))
    _invalidate(user_id)
    return existed


def _invalidate(user_id: Any) -> None:
    _mark_changed(user_id)
    # Until the change is saved for good, another process still reads and keeps the old rules.
    if transaction.get_connection().in_atomic_block:
        transaction.on_commit(partial(_mark_changed, user_id))


def _mark_changed(user_id: Any) -> None:
    try:
        from django.core.cache import cache

        cache_key, mark_key = _cache_keys(user_id)
        cache.set(mark_key, uuid.uuid4().hex, _CHANGE_MARK_SECONDS)
        cache.delete(cache_key)
    except Exception:
        pass


def effective_approval_overrides(user_id: Optional[int], room_id: Any) -> Dict[str, str]:
    """Learned ``auto`` overrides for one room (only ``auto`` is ever learned)."""
    learned = get_learned_overrides(user_id).get(str(room_id if room_id is not None else ""), {})
    return {action: policy for action, policy in learned.items() if policy == "auto"}


def merge_learned_overrides(preferences: Optional[Dict[str, Any]], user_id: Optional[int], room_id: Any) -> Dict[str, Any]:
    """Merge learned room overrides under the user's explicit overrides.

    Explicit user-set policies win, so mining can only *add* friction relief.
    """
    prefs = dict(preferences or {})
    explicit = dict(prefs.get("approval_overrides") or {})
    merged = dict(effective_approval_overrides(user_id, room_id))
    merged.update(explicit)
    prefs["approval_overrides"] = merged
    return prefs


def _store(prefs: Dict[str, Any], rooms: Dict[str, Dict[str, str]]) -> None:
    if rooms:
        prefs[LEARNED_OVERRIDES_KEY] = rooms
    else:
        prefs.pop(LEARNED_OVERRIDES_KEY, None)


def _end(prefs: Dict[str, Any], room: str, actions: Iterable[str]) -> bool:
    """Drop the learned rules about ``actions`` in one room. Returns whether there were any."""
    stored = prefs.get(LEARNED_OVERRIDES_KEY) or {}
    there, ended = stored.get(room) or {}, set(actions)
    rest = {action: policy for action, policy in there.items() if resolve_action_alias(action) not in ended}
    if len(rest) == len(there):
        return False
    others = {other: rules for other, rules in stored.items() if other != room}
    _store(prefs, {**others, room: rest} if rest else others)
    return True


def end_rules_on_a_no(sender, instance, update_fields=None, **kwargs) -> None:
    """A saved approval: when it is the person's "no", what Kazi learned about those actions ends now."""
    if instance.kind != "agent_loop" or not _is_a_no(instance.status, instance.reviewed_by_id):
        return
    user_id, actions = instance.requested_by_id, _card_actions(instance.metadata, instance.action)
    try:
        change_preferences(user_id, lambda prefs: _end(prefs, room_key(instance.room_id), actions))
    except Exception:
        # The "no" itself must still go through. The rule is not used after it, and the nightly job ends it.
        logger.exception("A learned rule was not ended for user %s", user_id)
    _invalidate(user_id)


def ask_again(user_id: Optional[int], room_id: Any, action: str) -> bool:
    """The person wants to be asked again. Returns whether there was such a rule."""
    room, action = room_key(room_id), resolve_action_alias(action)

    def take_back(prefs):
        if not _end(prefs, room, [action]):
            return False
        marks = prefs.get(ASK_AGAIN_KEY) or {}
        prefs[ASK_AGAIN_KEY] = {**marks, room: {**(marks.get(room) or {}), action: timezone.now().isoformat()}}
        return True

    found = bool(change_preferences(user_id, take_back))
    _invalidate(user_id)
    return found


def _taken_back(user_ids: Iterable[Any], since) -> Dict[Tuple[Any, str, str], Any]:
    """``{(user, room, action): when}`` for the rules that people took back and that could still be learned again."""
    from users.models import UserProfile

    marks = {}
    for user_id, prefs in UserProfile.objects.filter(
        user_id__in=list(user_ids), notification_preferences__has_key=ASK_AGAIN_KEY,
    ).values_list("user_id", "notification_preferences"):
        for room, actions in prefs[ASK_AGAIN_KEY].items():
            for action, when in actions.items():
                when = parse_datetime(when)
                if when and when > since:
                    marks[(user_id, room, action)] = when
    return marks


def _refused(user_id: Any, since) -> Set[Tuple[str, str]]:
    """``(room, action)`` that the person said no to."""
    from workflows.models import WorkflowApprovalRecord

    rows = WorkflowApprovalRecord.objects.filter(
        kind="agent_loop", created_at__gte=since, requested_by_id=user_id, reviewed_by__isnull=False,
    ).values_list("room_id", "status", "reviewed_by_id", "metadata", "action")
    return {
        (room_key(room_id), name)
        for room_id, status, reviewer, metadata, action in rows if _is_a_no(status, reviewer)
        for name in _card_actions(metadata, action)
    }


def _relearn(user_id: Any, rooms: Dict[str, Dict[str, str]], since, began) -> None:
    """Add what was mined to what is there. Only a "no" takes a rule away; time does not."""
    def change(prefs):
        # Read under the lock: a "no", or a rule taken back, while the job ran is in here, or comes after this.
        refused = _refused(user_id, since) | {
            (room, action) for room, actions in (prefs.get(ASK_AGAIN_KEY) or {}).items()
            for action, when in actions.items() if (parse_datetime(when) or began) >= began
        }
        both = {room: dict(actions) for room, actions in (prefs.get(LEARNED_OVERRIDES_KEY) or {}).items()}
        for room, actions in rooms.items():
            both.setdefault(room, {}).update(actions)
        _store(prefs, {
            room: kept for room, actions in both.items()
            if (kept := {
                action: policy for action, policy in actions.items()
                if not _about_money(action) and (room, resolve_action_alias(action)) not in refused
            })
        })
        marks = {
            room: {action: when for action, when in actions.items() if (parse_datetime(when) or since) > since}
            for room, actions in (prefs.pop(ASK_AGAIN_KEY, None) or {}).items()
        }
        if any(marks.values()):
            prefs[ASK_AGAIN_KEY] = {room: actions for room, actions in marks.items() if actions}

    change_preferences(user_id, change)
    _invalidate(user_id)


def mine_approval_overrides(window_days: Optional[int] = None, min_approvals: Optional[int] = None) -> Dict[str, Any]:
    """Mine ``WorkflowApprovalRecord`` history and persist learned overrides."""
    from users.models import UserProfile
    from workflows.models import WorkflowApprovalRecord

    if not mining_enabled():
        return {"enabled": False}

    window = int(window_days or _window_days())
    threshold = int(min_approvals or _min_approvals())
    began = timezone.now()
    since = began - timedelta(days=window)

    rows = list(
        WorkflowApprovalRecord.objects
        .filter(kind="agent_loop", created_at__gte=since)
        .exclude(status="pending")
        .values("requested_by_id", "room_id", "action", "status", "metadata", "created_at")
    )
    taken_back = _taken_back({row["requested_by_id"] for row in rows}, since)
    records: List[Dict[str, Any]] = [
        {"user_id": row["requested_by_id"], "room_id": row["room_id"], "action": action, "status": row["status"]}
        for row in rows
        for action in _card_actions(row.get("metadata"), row.get("action"))
        if row["created_at"] > taken_back.get((row["requested_by_id"], room_key(row["room_id"]), action), since)
        or row["status"] != "approved"
    ]

    mined = mine_overrides(records, threshold)
    with_rules = UserProfile.objects.filter(
        notification_preferences__has_key=LEARNED_OVERRIDES_KEY).values_list("user_id", flat=True)
    for user_id in {*map(int, mined), *with_rules}:
        _relearn(user_id, mined.get(str(user_id), {}), since, began)
    return {
        "enabled": True,
        "threshold": threshold,
        "window_days": window,
        "records": len(records),
        "users": len(mined),
    }
