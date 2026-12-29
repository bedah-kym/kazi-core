"""An open socket ends with the login that opened it (#365).

The handshake checks the login once; a socket can outlive it. Each consumer asks
again on every beat. The session key is a secret: it is hashed before it is used
as a cache key, and never logged.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
from importlib import import_module

from channels.auth import get_user
from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

LOGIN_ENDED = 4001
CHECK_FAILED = 1011
CACHE_SECONDS = 60
CHECK_TIMEOUT_SECONDS = 10
SUBPROTOCOLS = ("kazi.v2", "kazi.v1")


def _cache_key(session_key: str) -> str:
    return "socket_login:v1:" + hashlib.sha256(session_key.encode()).hexdigest()


def _read(key):
    """The cached answer, or None. The database decides when the cache cannot."""
    try:
        return cache.get(key)
    except Exception as exc:
        logger.warning("Socket login cache unavailable (%s)", type(exc).__name__)
        return None


def _remember_live(key) -> bool:
    """Cache "live" unless a sign-out got there first; return whether it is live."""
    try:
        if cache.add(key, "live", CACHE_SECONDS):
            return True
    except Exception as exc:
        logger.warning("Socket login cache unavailable (%s)", type(exc).__name__)
        return True
    return _read(key) != "ended"


def mark_ended(session_key) -> None:
    """Record a sign-out. It never raises: a cache outage must not stop anyone signing out."""
    if not session_key:
        return
    try:
        cache.set(_cache_key(session_key), "ended", CACHE_SECONDS)
    except Exception as exc:
        logger.warning("Sign-out not cached (%s); sockets close when the cached login expires", type(exc).__name__)


async def login_is_live(scope) -> bool:
    """Whether the login behind this socket still holds. Raises when it cannot be checked.

    A scope with no session was not opened by a login, so there is none to end.
    Channels' AuthMiddleware refuses such a scope, so no real socket has one.
    The cache is asked in a thread: a stalled Redis must not hold up every socket
    on this event loop, nor the timeout that ends this check.
    """
    if "session" not in scope:
        return True
    session_key = scope["session"].session_key
    if not session_key:
        return False
    key = _cache_key(session_key)
    cached = await asyncio.to_thread(_read, key)
    if cached is not None:
        return cached == "live"
    store = import_module(settings.SESSION_ENGINE).SessionStore(session_key)
    user = await get_user({"session": store})
    return user.is_authenticated and await asyncio.to_thread(_remember_live, key)


def really_cancelled(exc) -> bool:
    """Whether ``exc`` is this task being cancelled, not a cancel some dependency raised by itself (#328)."""
    return isinstance(exc, asyncio.CancelledError) and asyncio.current_task().cancelling() > 0


class LoginBoundSocket:
    """Mixin for a consumer whose socket must not outlive its login.

    The consumer supplies ``leave_groups`` and calls ``close_if_login_ended`` on its beat.
    """

    _login_over = False

    async def refuse(self, code) -> None:
        """Give the browser a final answer.

        A close before accept reaches a browser as 1006, the same as a dropped
        connection, so a page that lost its login or its room while it was
        offline would reconnect for ever. Accepting first lets the code
        through; nothing else is sent or read.
        """
        self._login_over = True
        offered = self.scope.get("subprotocols") or []
        await self.accept(subprotocol=next((p for p in offered if p in SUBPROTOCOLS), None))
        await self.close(code=code)

    async def refuse_signed_out(self) -> None:
        await self.refuse(LOGIN_ENDED)

    async def close_if_login_ended(self) -> bool:
        """Close the socket when its login ended or cannot be checked; return whether it closed.

        Not checkable closes with 1011, which a client may retry: the handshake
        then decides, and a database hiccup signs nobody out.
        """
        try:
            code = None if await asyncio.wait_for(login_is_live(self.scope), CHECK_TIMEOUT_SECONDS) else LOGIN_ENDED
        except (Exception, asyncio.CancelledError) as exc:
            if really_cancelled(exc):
                raise
            logger.warning("Socket login check failed (%s); closing the socket", type(exc).__name__)
            code = CHECK_FAILED
        if code is None:
            return False
        self._login_over = True
        try:
            await self.leave_groups()
        except (Exception, asyncio.CancelledError) as exc:
            if really_cancelled(exc):
                raise
            logger.warning("Leaving the groups failed (%s); closing the socket anyway", type(exc).__name__)
        await self.close(code=code)
        return True

    async def websocket_receive(self, message):
        """Drop what a closed socket still had on the way."""
        if not self._login_over:
            await super().websocket_receive(message)
