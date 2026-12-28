"""User preference helpers for personalization and locale-aware parsing."""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

_ALLOWED_TONES = {"friendly", "formal", "direct", "warm", "casual"}
_ALLOWED_VERBOSITY = {"short", "balanced", "detailed"}
_ALLOWED_DIRECTNESS = {"direct", "neutral", "polite"}
_ALLOWED_DATE_ORDERS = {"DMY", "MDY", "YMD"}
_ALLOWED_TIME_FORMATS = {"24h", "12h"}
_ALLOWED_CAPABILITY_MODES = {"custom", "conserve", "balanced", "max"}
_ALLOWED_NUDGE_FREQUENCIES = {"off", "low", "medium", "high"}
_ALLOWED_SHELL_PROFILES = {"open", "standard", "locked"}
_TRUTHY_VALUES = {"1", "true", "yes", "on"}
_FALSY_VALUES = {"0", "false", "no", "off"}

_REGION_LOCALE_FALLBACKS = {
    "America": "en-US",
    "Europe": "en-GB",
    "Africa": "en-KE",
}

_LOCALE_CURRENCY_MAP = {
    "en-US": "USD",
    "en-GB": "GBP",
    "en-KE": "KES",
    "en-UG": "UGX",
    "en-TZ": "TZS",
}


def _coerce_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _normalize_choice(value: Any, allowed: set, default: str) -> str:
    candidate = _coerce_str(value).lower()
    if not candidate:
        return default
    for option in allowed:
        if candidate == option:
            return option
    return default


def _coerce_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    candidate = _coerce_str(value).lower()
    if candidate in _TRUTHY_VALUES:
        return True
    if candidate in _FALSY_VALUES:
        return False
    return default


def _normalize_approval_overrides(value: Any) -> Dict[str, str]:
    if not isinstance(value, dict):
        return {}
    normalized: Dict[str, str] = {}
    for action, policy in value.items():
        action_name = _coerce_str(action)
        policy_name = _coerce_str(policy).lower()
        if not action_name:
            continue
        if policy_name not in {"auto", "always"}:
            continue
        normalized[action_name] = policy_name
    return normalized


# The one list of events: what is sent by default, and what the Settings page lets a person turn off.
# WhatsApp stays off here: it goes only to people who turned it on themselves.
_DEFAULT_NOTIFY_MATRIX: Dict[str, Dict[str, bool]] = {
    "payment.deposit": {"in_app": True, "email": True, "whatsapp": False},
    "payment.withdrawal": {"in_app": True, "email": True, "whatsapp": False},
    "payment.invoice": {"in_app": True, "email": True, "whatsapp": False},
    "payment.error": {"in_app": True, "email": True, "whatsapp": False},
    "reminder.due": {"in_app": True, "email": True, "whatsapp": False},
    "message.unread": {"in_app": True, "email": False, "whatsapp": False},
    "message.mention": {"in_app": True, "email": True, "whatsapp": False},
    "system.info": {"in_app": True, "email": False, "whatsapp": False},
    "system.warning": {"in_app": True, "email": True, "whatsapp": False},
    "workflow.approval": {"in_app": True, "email": True, "whatsapp": False},
    "workflow.failed": {"in_app": True, "email": True, "whatsapp": False},
    "workflow.deferred": {"in_app": True, "email": True, "whatsapp": False},
    "workflow.routine_checkin": {"in_app": True, "email": True, "whatsapp": False},
    "workflow.routine_paused": {"in_app": True, "email": True, "whatsapp": False},
    "workflow.health": {"in_app": True, "email": True, "whatsapp": False},
    "initiative.digest": {"in_app": True, "email": False, "whatsapp": False},
}

_NOTIFY_CHANNELS = {"in_app", "email", "whatsapp"}


def _normalize_notify_matrix(value: Any) -> Dict[str, Dict[str, bool]]:
    """Normalize the per-event-type notification channel matrix.

    Fills in defaults for any missing event types or channels so
    downstream code can always do ``matrix[event_type][channel]``.
    """
    raw = value if isinstance(value, dict) else {}
    result: Dict[str, Dict[str, bool]] = {}
    for event_type, defaults in _DEFAULT_NOTIFY_MATRIX.items():
        user_prefs = raw.get(event_type) if isinstance(raw.get(event_type), dict) else {}
        result[event_type] = {
            ch: _coerce_bool(user_prefs.get(ch), defaults[ch])
            for ch in _NOTIFY_CHANNELS
        }
    return result


def _pull_pref(raw_prefs: Optional[Dict[str, Any]], key: str) -> Optional[Any]:
    if not isinstance(raw_prefs, dict):
        return None
    if key in raw_prefs:
        return raw_prefs.get(key)
    nested = raw_prefs.get("assistant_preferences")
    if isinstance(nested, dict) and key in nested:
        return nested.get(key)
    return None


def _infer_locale(language: str, timezone_name: str) -> str:
    if language and "-" in language:
        return language
    if timezone_name:
        region = timezone_name.split("/", 1)[0]
        fallback = _REGION_LOCALE_FALLBACKS.get(region)
        if fallback:
            return fallback
    return language or "en"


def _infer_date_order(locale: str, timezone_name: str) -> str:
    if locale.endswith("US") or timezone_name.startswith("America/"):
        return "MDY"
    if locale.endswith("JP") or locale.endswith("CN"):
        return "YMD"
    return "DMY"


def _infer_time_format(locale: str, timezone_name: str) -> str:
    if locale.endswith("US") or timezone_name.startswith("America/"):
        return "12h"
    return "24h"


def _infer_currency(locale: str, timezone_name: str, location: str) -> str:
    location_lower = location.lower()
    if "kenya" in location_lower or "nairobi" in location_lower:
        return "KES"
    if "uganda" in location_lower:
        return "UGX"
    if "tanzania" in location_lower:
        return "TZS"
    if locale in _LOCALE_CURRENCY_MAP:
        return _LOCALE_CURRENCY_MAP[locale]
    if timezone_name.startswith("America/"):
        return "USD"
    if timezone_name.startswith("Europe/"):
        return "EUR"
    if timezone_name.startswith("Africa/"):
        return "KES"
    return "USD"


def normalize_preferences(
    raw_prefs: Optional[Dict[str, Any]],
    *,
    language: str = "",
    timezone_name: str = "",
    location: str = "",
) -> Dict[str, Any]:
    tone = _normalize_choice(_pull_pref(raw_prefs, "assistant_tone"), _ALLOWED_TONES, "friendly")
    verbosity = _normalize_choice(_pull_pref(raw_prefs, "assistant_verbosity"), _ALLOWED_VERBOSITY, "balanced")
    directness = _normalize_choice(_pull_pref(raw_prefs, "assistant_directness"), _ALLOWED_DIRECTNESS, "neutral")

    locale = _coerce_str(_pull_pref(raw_prefs, "assistant_locale"))
    if not locale:
        locale = _infer_locale(_coerce_str(language), _coerce_str(timezone_name))

    date_order = _pull_pref(raw_prefs, "assistant_date_order")
    date_order = _normalize_choice(date_order, _ALLOWED_DATE_ORDERS, _infer_date_order(locale, timezone_name))

    time_format = _pull_pref(raw_prefs, "assistant_time_format")
    time_format = _normalize_choice(time_format, _ALLOWED_TIME_FORMATS, _infer_time_format(locale, timezone_name))

    currency = _coerce_str(_pull_pref(raw_prefs, "assistant_currency"))
    if not currency:
        currency = _infer_currency(locale, _coerce_str(timezone_name), _coerce_str(location))

    capability_mode = _normalize_choice(
        _pull_pref(raw_prefs, "capability_mode"),
        _ALLOWED_CAPABILITY_MODES,
        "custom",
    )
    nudge_frequency = _normalize_choice(
        _pull_pref(raw_prefs, "nudge_frequency"),
        _ALLOWED_NUDGE_FREQUENCIES,
        "low",
    )

    approval_overrides = _normalize_approval_overrides(
        _pull_pref(raw_prefs, "approval_overrides")
    )
    shell_profile = _normalize_choice(
        _pull_pref(raw_prefs, "shell_profile"), _ALLOWED_SHELL_PROFILES, ""
    )

    return {
        "tone": tone,
        "verbosity": verbosity,
        "directness": directness,
        "locale": locale,
        "date_order": date_order,
        "time_format": time_format,
        "currency": currency,
        "capability_mode": capability_mode,
        "language": _coerce_str(language),
        "timezone": _coerce_str(timezone_name),
        "location": _coerce_str(location),
        # Capability controls (used by agent tool filtering and executor gates)
        "proactive_assistant_enabled": _coerce_bool(
            _pull_pref(raw_prefs, "proactive_assistant_enabled"), True
        ),
        "nudge_frequency": nudge_frequency,
        "proactive_snooze_until": _coerce_str(_pull_pref(raw_prefs, "proactive_snooze_until")),
        "ai_voice_enabled": _coerce_bool(_pull_pref(raw_prefs, "ai_voice_enabled"), False),
        "manager_llm_enabled": _coerce_bool(_pull_pref(raw_prefs, "manager_llm_enabled"), True),
        "allow_web_search": _coerce_bool(_pull_pref(raw_prefs, "allow_web_search"), True),
        "allow_travel": _coerce_bool(_pull_pref(raw_prefs, "allow_travel"), True),
        "allow_payments": _coerce_bool(_pull_pref(raw_prefs, "allow_payments"), True),
        "allow_reminders": _coerce_bool(_pull_pref(raw_prefs, "allow_reminders"), True),
        "allow_whatsapp": _coerce_bool(_pull_pref(raw_prefs, "allow_whatsapp"), True),
        "allow_email": _coerce_bool(_pull_pref(raw_prefs, "allow_email"), True),
        "allow_calendar": _coerce_bool(_pull_pref(raw_prefs, "allow_calendar"), True),
        # Ungated groups now have a gate so a user can turn them off. Both
        # default ON so an install already using Telegram or voice keeps it.
        "allow_telegram": _coerce_bool(_pull_pref(raw_prefs, "allow_telegram"), True),
        "allow_voice": _coerce_bool(_pull_pref(raw_prefs, "allow_voice"), True),
        # Approval overrides for confirmation policy (e.g. {"send_email": "auto"})
        "approval_overrides": approval_overrides,
        # Per-user shell isolation profile override (open/standard/locked)
        "shell_profile": shell_profile,
        # Per-event-type notification channel matrix
        "notify_matrix": _normalize_notify_matrix(
            _pull_pref(raw_prefs, "notify_matrix")
        ),
    }


def format_date_hint(preferences: Optional[Dict[str, Any]]) -> str:
    if not preferences:
        return "YYYY-MM-DD"
    order = preferences.get("date_order") or "DMY"
    if order == "MDY":
        return "MM/DD/YYYY"
    if order == "DMY":
        return "DD/MM/YYYY"
    return "YYYY-MM-DD"


def format_time_hint(preferences: Optional[Dict[str, Any]]) -> str:
    if not preferences:
        return "HH:MM"
    time_format = preferences.get("time_format") or "24h"
    if time_format == "12h":
        return "h:mm am/pm"
    return "HH:MM"


def dayfirst_default(preferences: Optional[Dict[str, Any]]) -> bool:
    if not preferences:
        return True
    order = preferences.get("date_order") or "DMY"
    return order != "MDY"


def format_style_prompt(preferences: Optional[Dict[str, Any]]) -> str:
    if not preferences:
        return ""
    tone = preferences.get("tone") or "friendly"
    verbosity = preferences.get("verbosity") or "balanced"
    directness = preferences.get("directness") or "neutral"
    locale = preferences.get("locale") or ""
    date_hint = format_date_hint(preferences)
    time_hint = format_time_hint(preferences)
    parts = [
        f"Style: {tone}, {verbosity}, {directness}.",
    ]
    if locale:
        parts.append(f"Locale: {locale}.")
    parts.append(f"Date format: {date_hint}. Time format: {time_hint}.")
    return " ".join(parts)


_PROFILE_UNSET = object()


def get_user_preferences(user_id: Optional[int], *, profile_obj=_PROFILE_UNSET) -> Dict[str, Any]:
    if not user_id:
        return normalize_preferences({}, language="", timezone_name="", location="")
    if profile_obj is _PROFILE_UNSET:
        try:
            from django.contrib.auth import get_user_model
        except Exception:
            return normalize_preferences({}, language="", timezone_name="", location="")
        User = get_user_model()
        user = User.objects.select_related("profile").filter(id=user_id).first()
        if not user or not hasattr(user, "profile"):
            return normalize_preferences({}, language="", timezone_name="", location="")
        profile_obj = user.profile
    if profile_obj is None or not hasattr(profile_obj, "notification_preferences"):
        return normalize_preferences({}, language="", timezone_name="", location="")

    prefs = profile_obj.notification_preferences or {}
    return normalize_preferences(
        prefs,
        language=getattr(profile_obj, "language", "") or "",
        timezone_name=getattr(profile_obj, "timezone", "") or "",
        location=getattr(profile_obj, "location", "") or "",
    )


def conservative_default_preferences() -> Dict[str, Any]:
    """Default preferences with the sensitive capability gates off."""
    from orchestration.security_policy import conservative_capability_prefs

    return conservative_capability_prefs(
        normalize_preferences({}, language="", timezone_name="", location="")
    )


def load_preferences_fail_closed(user_id: Optional[int]) -> Dict[str, Any]:
    """Preferences for capability gates: a failed lookup denies the sensitive gates."""
    try:
        return get_user_preferences(user_id)
    except Exception as exc:
        logger.warning(
            "Preference lookup failed for user %s (%s); sensitive capability gates are denied.",
            user_id,
            type(exc).__name__,
        )
        return conservative_default_preferences()


ENFORCE_AGENT_CAPS_PREF_KEY = "enforce_agent_caps"


def enforce_agent_caps(user_id: Optional[int]) -> bool:
    """Install-level kill switch for agent budget caps (iterations, token
    budgets, tool-call limits, router rate limits).

    Stored under notification_preferences["enforce_agent_caps"]; defaults to
    ON. Solo/self-hosted operators may turn it off in Settings > Capabilities
    so long-running agent loops are never cut short. Any lookup failure keeps
    caps ON — the switch can only ever loosen limits deliberately.
    """
    if user_id is None:
        return True

    from django.core.cache import cache

    cache_key = f"agent_caps_enforced:{user_id}"
    cached = cache.get(cache_key)
    if cached is not None:
        return bool(cached)

    try:
        from django.contrib.auth import get_user_model

        User = get_user_model()
        user = User.objects.get(pk=user_id)
        profile = getattr(user, "profile", None)
        prefs = profile.notification_preferences if profile and profile.notification_preferences else {}
        enforced = bool(prefs.get(ENFORCE_AGENT_CAPS_PREF_KEY, True))
    except Exception:
        return True

    cache.set(cache_key, enforced, 60)
    return enforced
