"""Per-user WebSocket consumer for real-time notification delivery."""
from __future__ import annotations

import asyncio
import logging
import random

from channels.generic.websocket import AsyncJsonWebsocketConsumer

from chatbot.presence import beat_interval_seconds
from users.socket_login import LoginBoundSocket

logger = logging.getLogger(__name__)


class NotificationConsumer(LoginBoundSocket, AsyncJsonWebsocketConsumer):
    """
    URL: ws/notifications/

    Separate from ChatConsumer so the chat logic stays untouched.
    Each authenticated user joins the group ``notifications_{user.id}``.
    Multiple browser tabs → same group → all receive events.
    """

    async def connect(self):
        if not self.scope["user"].is_authenticated:
            await self.refuse_signed_out()
            return

        self.user = self.scope["user"]
        self.group_name = f"notifications_{self.user.id}"

        try:
            await self.channel_layer.group_add(self.group_name, self.channel_name)
        except Exception as exc:
            logger.warning("Channel layer unavailable on connect (%s); notifications degraded", exc)
        await self.accept()

        # Send initial unread count on connection
        from .services import NotificationService

        count = await NotificationService.aget_unread_count(self.user.id)
        await self.send_json({"type": "init", "unread_count": count})
        self._login_task = asyncio.create_task(self._login_loop())

    async def _login_loop(self):
        # A random first sleep spreads connections restored by a deploy.
        await asyncio.sleep(random.uniform(0, beat_interval_seconds()))  # nosec B311 — deploy jitter, not a security decision
        while not await self.close_if_login_ended():
            await asyncio.sleep(beat_interval_seconds())

    async def __call__(self, scope, receive, send):
        # Not in `disconnect`: that does not run in every teardown.
        try:
            await super().__call__(scope, receive, send)
        finally:
            task = getattr(self, "_login_task", None)
            if task is not None:
                task.cancel()

    async def disconnect(self, close_code):
        await self.leave_groups()

    async def leave_groups(self):
        if hasattr(self, "group_name"):
            try:
                await asyncio.wait_for(
                    self.channel_layer.group_discard(self.group_name, self.channel_name), timeout=2.0,
                )
            except Exception as exc:
                logger.debug("group_discard skipped: %s", exc)

    async def receive_json(self, content, **kwargs):
        """Handle client-side actions: mark_read, mark_all_read, dismiss."""
        from .services import NotificationService

        action = content.get("action")

        if action == "mark_read":
            nid = content.get("id")
            try:
                nid = int(nid)
            except (TypeError, ValueError):
                nid = None
            if nid:
                await NotificationService.amark_read(self.user.id, nid)
                unread_count = await NotificationService.aget_unread_count(self.user.id)
                await self.send_json(
                    {
                        "type": "ack",
                        "action": "mark_read",
                        "id": nid,
                        "unread_count": unread_count,
                    }
                )

        elif action == "mark_all_read":
            await NotificationService.amark_all_read(self.user.id)
            await self.send_json(
                {"type": "ack", "action": "mark_all_read", "unread_count": 0}
            )

        elif action == "dismiss":
            nid = content.get("id")
            try:
                nid = int(nid)
            except (TypeError, ValueError):
                nid = None
            if nid:
                await NotificationService.adismiss(self.user.id, nid)
                unread_count = await NotificationService.aget_unread_count(self.user.id)
                await self.send_json(
                    {
                        "type": "ack",
                        "action": "dismiss",
                        "id": nid,
                        "unread_count": unread_count,
                    }
                )

    # ------------------------------------------------------------------ #
    #  Group event handlers                                              #
    # ------------------------------------------------------------------ #

    async def notification_push(self, event):
        """Receives group_send from NotificationService._push_ws."""
        await self.send_json(
            {"type": "notification", **event["notification"]}
        )
