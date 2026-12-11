"""The cached active flag an open socket re-checks on every presence beat.

A deactivation signal writes 0; a beat that skips the signal (a queryset
``.update()``) reads the stale 1 until this TTL expires, then queries the DB.
"""
from django.core.cache import cache

USER_ACTIVE_TTL_SECONDS = 300


def active_key(user_id) -> str:
    return f"user_active:v1:{user_id}"


def remember_active(user_id) -> None:
    cache.set(active_key(user_id), 1, USER_ACTIVE_TTL_SECONDS)


def remember_active_if_absent(user_id) -> bool:
    """Store "active" only when no marker exists, so a deactivation wins."""
    return bool(cache.add(active_key(user_id), 1, USER_ACTIVE_TTL_SECONDS))


def forget_active(user_id) -> None:
    cache.delete(active_key(user_id))


def remember_inactive(user_id) -> None:
    cache.set(active_key(user_id), 0, USER_ACTIVE_TTL_SECONDS)


def read_active(user_id):
    """True/False from the cache, or None when no answer is cached."""
    value = cache.get(active_key(user_id))
    return None if value is None else bool(value)
