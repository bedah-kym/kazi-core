"""Central app-shell navigation config.

Single source of truth for the navigation of the chat and of every app page. The
shell context processor resolves each entry's URL and marks the active item so no
template hard-codes nav links. A phone's tab bar holds the first section; the
second is in its More sheet.
"""
from __future__ import annotations

NAV_SECTIONS = [
    {
        "key": "main",
        "items": [
            {"key": "dashboard", "label": "Dashboard", "short": "Home", "icon": "house", "url": "users:dashboard"},
            # On a phone the hash opens the list of chats, not the last conversation.
            {"key": "chats", "label": "Chats", "icon": "message-square", "url": "chatbot:redirect_to_home", "hash": "#chats"},
            {"key": "workflows", "label": "Automations", "icon": "workflow", "url": "workflows:workflows_list"},
            {"key": "inbox", "label": "Inbox", "icon": "inbox", "url": "notifications:notification-center"},
        ],
    },
    {
        "key": "more",
        "items": [
            {"key": "wallet", "label": "Wallet", "icon": "wallet", "url": "payments:wallet_dashboard", "payments": True},
            {"key": "reminders", "label": "Reminders", "icon": "clock", "url": "users:reminders"},
            {"key": "travel", "label": "Travel", "icon": "plane", "url": "travel:plan_trip"},
            {"key": "settings", "label": "Settings", "icon": "settings", "url": "users:settings"},
        ],
    },
]

# url_name -> nav key, for the "users" namespace where several pages coexist.
_USERS_URL_KEYS = {
    "dashboard": "dashboard",
    "reminders": "reminders",
    "create_reminder": "reminders",
    "settings": "settings",
    "profile_settings": "settings",
    "goals_settings": "settings",
}

# namespace -> nav key, for single-module namespaces.
_NAMESPACE_KEYS = {
    "chatbot": "chats",
    "workflows": "workflows",
    "payments": "wallet",
    "notifications": "inbox",
    "travel": "travel",
}


def active_nav_key(request) -> str:
    """Return the nav key matching the current request, or '' when unknown."""
    match = getattr(request, "resolver_match", None)
    if match is None:
        return ""
    namespace = match.namespace or ""
    if namespace == "users":
        return _USERS_URL_KEYS.get(match.url_name or "", "")
    if namespace == "workflows" and match.url_name == "operations_inbox":
        return "inbox"
    return _NAMESPACE_KEYS.get(namespace, "")
