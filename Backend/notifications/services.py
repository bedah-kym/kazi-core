"""
Central notification dispatch — the single entry point for all notification events.

Usage:
    from notifications.services import NotificationService
    NotificationService.notify(
        user=user,
        event_type='payment.deposit',
        title='Deposit Successful',
        body='500 KES credited to your wallet',
        severity='success',
        related_journal=journal,
    )
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.db import transaction
from django.utils import timezone

from chatbot import presence
from chatbot.transcript import BOT_USERNAME
from orchestration.user_preferences import _DEFAULT_NOTIFY_MATRIX as DEFAULT_NOTIFY_MATRIX

from .models import Notification

logger = logging.getLogger(__name__)


class NotificationService:
    """Unified notification dispatch: preferences → DB → WebSocket → async email/WhatsApp."""

    # ------------------------------------------------------------------ #
    #  Public API                                                        #
    # ------------------------------------------------------------------ #

    @staticmethod
    def notify(
        user,
        event_type: str,
        title: str,
        body: str = "",
        severity: str = "info",
        *,
        related_invoice=None,
        related_journal=None,
        related_reminder=None,
        related_room=None,
        related_message=None,
        metadata: Optional[Dict[str, Any]] = None,
        channels: Optional[Dict[str, bool]] = None,
        email_body: Optional[str] = None,
    ) -> Optional[Notification]:
        """
        Central entry point.  All code paths call this instead of creating
        model instances directly.

        1. Load user's notify_matrix for *event_type*
        2. Create Notification row (if in_app enabled)
        3. Push via WebSocket
        4. Queue async email / WhatsApp delivery

        ``channels`` overrides the per-event matrix for this dispatch only
        (e.g. reminder delivery manages its own external channels and
        dispatches the notification in-app only). It cannot turn WhatsApp on:
        the worker sends only when the person's own setting says so.

        ``email_body`` replaces *body* in the email and on WhatsApp. Pass it whenever *body* holds
        text a person wrote: that text stays in the app. WhatsApp never gets *title*,
        only the name of the event type.
        """
        prefs = NotificationService._get_channel_prefs(user, event_type)
        if channels is not None:
            prefs = {**prefs, **channels}

        notification = None
        if prefs.get("in_app", True):
            notification = Notification.objects.create(
                user=user,
                event_type=event_type,
                severity=severity,
                title=title,
                body=body,
                related_invoice=related_invoice,
                related_journal=related_journal,
                related_reminder=related_reminder,
                related_room=related_room,
                related_message=related_message,
                metadata=metadata or {},
            )

        # Real-time WebSocket push
        if notification:
            NotificationService._push_ws(user, notification)

        # Queue external delivery
        if prefs.get("email", False):
            try:
                from notifications.tasks import deliver_notification_email

                args = (
                    notification.id if notification else None, user.id, event_type, title,
                    body if email_body is None else email_body,
                )
                # After the commit: a change that rolls back sends no email about itself.
                transaction.on_commit(lambda: deliver_notification_email.delay(*args), robust=True)
            except Exception as exc:
                logger.warning("Failed to queue notification email: %s", exc)

        if prefs.get("whatsapp", False):
            try:
                from notifications.tasks import deliver_notification_whatsapp

                whatsapp_args = (
                    notification.id if notification else None, user.id, event_type,
                    body if email_body is None else email_body,
                )
                transaction.on_commit(lambda: deliver_notification_whatsapp.delay(*whatsapp_args), robust=True)
            except Exception as exc:
                logger.warning("Failed to queue notification whatsapp: %s", exc)

        return notification

    @staticmethod
    def notify_room_message(sender, room, message, participants=None) -> None:
        """
        Notify offline room participants about a new message.
        Skips users who are online in the room (from the presence service) and
        applies a 5-minute debounce per user+room.
        """
        try:
            from django_redis import get_redis_connection

            redis = get_redis_connection("default")
        except Exception:
            return

        online_ids = presence.online_user_ids(room.id)

        # Get room participants
        try:
            if participants is None:
                participants = room.participants.select_related("User").all()
        except Exception:
            return

        sender_username = sender.username if hasattr(sender, "username") else str(sender)

        for member in participants:
            member_user = member.User
            if member_user.username == sender_username:
                continue
            if member_user.username == BOT_USERNAME:
                continue
            if member_user.id in online_ids:
                continue

            # 5-minute debounce
            debounce_key = f"notif_debounce:msg:{member_user.id}:{room.id}"
            if redis.get(debounce_key):
                continue
            redis.setex(debounce_key, 300, "1")

            NotificationService.notify(
                user=member_user,
                event_type="message.unread",
                title=f"New message from {sender_username}",
                body="",  # Don't leak encrypted message content
                severity="info",
                related_room=room,
                related_message=message,
            )

    # ------------------------------------------------------------------ #
    #  Async helpers for the WebSocket consumer                          #
    # ------------------------------------------------------------------ #

    @staticmethod
    async def aget_unread_count(user_id: int) -> int:
        from asgiref.sync import sync_to_async

        return await sync_to_async(
            lambda: Notification.objects.filter(
                user_id=user_id, is_read=False, is_dismissed=False
            ).count()
        )()

    @staticmethod
    async def amark_read(user_id: int, notification_id: int) -> None:
        from asgiref.sync import sync_to_async

        await sync_to_async(
            lambda: Notification.objects.filter(
                id=notification_id, user_id=user_id
            ).update(is_read=True, read_at=timezone.now())
        )()

    @staticmethod
    async def amark_all_read(user_id: int) -> None:
        from asgiref.sync import sync_to_async

        await sync_to_async(
            lambda: Notification.objects.filter(
                user_id=user_id, is_read=False
            ).update(is_read=True, read_at=timezone.now())
        )()

    @staticmethod
    async def adismiss(user_id: int, notification_id: int) -> None:
        from asgiref.sync import sync_to_async

        await sync_to_async(
            lambda: Notification.objects.filter(
                id=notification_id, user_id=user_id
            ).update(is_dismissed=True)
        )()

    # ------------------------------------------------------------------ #
    #  Internal helpers                                                  #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _get_channel_prefs(user, event_type: str) -> Dict[str, bool]:
        """Load the per-event channel matrix from the user's profile."""
        defaults = DEFAULT_NOTIFY_MATRIX.get(
            event_type, {"in_app": True, "email": False, "whatsapp": False}
        )
        try:
            profile = user.profile
            prefs = profile.notification_preferences or {}
            matrix = prefs.get("notify_matrix", {})
            event_prefs = matrix.get(event_type, {})
            chosen = {channel: event_prefs.get(channel, default_val) for channel, default_val in defaults.items()}
            # The settings page used to tick WhatsApp by itself, so an older saved tick is no consent.
            chosen["whatsapp"] = bool(chosen["whatsapp"] and prefs.get("whatsapp_opt_in"))
            return chosen
        except Exception:
            return defaults

    @staticmethod
    def _push_ws(user, notification: Notification) -> None:
        """Push notification to the user's personal WebSocket channel group."""
        try:
            channel_layer = get_channel_layer()
            group_name = f"notifications_{user.id}"
            async_to_sync(channel_layer.group_send)(
                group_name,
                {
                    "type": "notification.push",
                    "notification": {
                        "id": notification.id,
                        "event_type": notification.event_type,
                        "severity": notification.severity,
                        "title": notification.title,
                        "body": notification.body,
                        "created_at": notification.created_at.isoformat(),
                        "metadata": notification.metadata,
                    },
                },
            )
            Notification.objects.filter(id=notification.id).update(delivered_ws=True)
        except Exception as exc:
            logger.debug("WebSocket push skipped (no consumer connected?): %s", exc)
