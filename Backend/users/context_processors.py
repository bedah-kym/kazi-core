"""Context processor providing workspace + resolved nav to shell templates."""
from __future__ import annotations

from django.conf import settings
from django.urls import NoReverseMatch, reverse

from .nav import NAV_SECTIONS, active_nav_key


def shell_context(request):
    """Inject `workspace`, `nav_sections` and `payments_enabled` for the app shell."""
    workspace = None
    user = getattr(request, "user", None)
    if user is not None and getattr(user, "is_authenticated", False):
        try:
            workspace = user.workspace
        except Exception:
            workspace = None

    active = active_nav_key(request)
    sections = []
    for section in NAV_SECTIONS:
        items = []
        for item in section["items"]:
            if item.get("payments") and not settings.PAYMENTS_ENABLED:
                continue
            try:
                url = reverse(item["url"])
            except NoReverseMatch:
                url = "#"
            items.append({
                "key": item["key"],
                "label": item["label"],
                "short": item.get("short", ""),
                "icon": item["icon"],
                "url": url + item.get("hash", ""),
                "active": item["key"] == active,
            })
        sections.append({
            "key": section["key"],
            "links": items,
            "active": any(item["active"] for item in items),
        })

    return {
        "workspace": workspace,
        "nav_sections": sections,
        "payments_enabled": settings.PAYMENTS_ENABLED,
    }
