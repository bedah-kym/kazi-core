"""Celery tasks for external notification delivery (email / WhatsApp)."""
from __future__ import annotations

import logging
from typing import Optional

from asgiref.sync import async_to_sync
from celery import shared_task

logger = logging.getLogger(__name__)

# Kinds of notification that the model's own list of names does not have.
_MORE_HEADINGS = {
    "workflow.health": "Workflow Health",
    "workflow.routine_checkin": "Routine Check-in",
    "workflow.routine_paused": "Routine Paused",
    "initiative.digest": "Initiative Digest",
}


def _mark_delivered(notification_id: Optional[int], field: str) -> None:
    """Set a delivery flag on the Notification row."""
    if not notification_id:
        return
    try:
        from notifications.models import Notification

        Notification.objects.filter(id=notification_id).update(**{field: True})
    except Exception as exc:
        logger.warning("Could not mark notification %s delivered (%s): %s", notification_id, field, exc)


@shared_task(bind=True, max_retries=2, default_retry_delay=30, ignore_result=True)
def deliver_notification_email(self, notification_id, user_id, event_type, title, body):
    """Send notification via email through MailgunConnector."""
    try:
        from django.contrib.auth import get_user_model

        User = get_user_model()
        user = User.objects.select_related("profile").filter(id=user_id).first()
        if not user or not user.is_active or not user.email:
            logger.info("User %s is inactive or has no email address: no email notification", user_id)
            return

        from orchestration.connectors.mailgun_connector import MailgunConnector

        result = async_to_sync(MailgunConnector().execute)({
            "action": "send_email",
            "to": user.email,
            "subject": f"[Kazi] {title}",
            "text": body or title,
        }, {})
        # The demo's simulated send is not a delivery.
        if result.get("status") != "success" or result.get("mock"):
            logger.info("Email notification for user %s not sent: %s", user_id, result.get("error") or "simulated")
            return

        _mark_delivered(notification_id, "delivered_email")

    except Exception as exc:
        logger.error("deliver_notification_email failed: %s", exc, exc_info=True)
        raise self.retry(exc=exc)


@shared_task(bind=True, max_retries=2, default_retry_delay=30, ignore_result=True)
def deliver_notification_whatsapp(self, notification_id, user_id, event_type, body):
    """Send notification via WhatsApp using existing WhatsAppConnector.

    Before #607 the job also carried a title, and text that was not cleared to leave the app.
    A job like that still in the queue does not fit this signature, so it fails unsent.
    """
    try:
        from django.contrib.auth import get_user_model

        User = get_user_model()
        user = User.objects.select_related("profile").filter(id=user_id).first()
        if not user or not user.is_active:
            logger.info("User %s is inactive: no WhatsApp notification", user_id)
            return

        from notifications.models import Notification
        from notifications.services import NotificationService

        # Asked again here: the person may have turned it off while the job waited.
        if not NotificationService._get_channel_prefs(user, event_type).get("whatsapp"):
            logger.info("User %s has WhatsApp off for %s", user_id, event_type)
            return

        profile = user.profile
        prefs = getattr(profile, "notification_preferences", None) or {}
        # No dedicated phone column exists yet; the JSON preferences block is
        # the only user-editable place to record one until a field lands.
        phone = (
            getattr(profile, "phone_number", None)
            or getattr(profile, "phone", None)
            or prefs.get("phone_number")
        )
        if not phone:
            logger.info("No phone number for user %s — skipping WhatsApp notification", user_id)
            return

        heading = {**dict(Notification.EVENT_TYPES), **_MORE_HEADINGS}.get(event_type, "Kazi notification")
        message_text = f"*{heading}*\n{body}" if body else heading

        from orchestration.connectors.whatsapp_connector import WhatsAppConnector

        connector = WhatsAppConnector()
        # execute() is async; calling it bare yields a coroutine whose .get()
        # raises AttributeError, so every WhatsApp delivery used to fail.
        result = async_to_sync(connector.execute)({
            "action": "send_whatsapp",
            "phone_number": str(phone),
            "message": message_text,
        }, {})
        # The demo's simulated send is not a delivery.
        if result.get("status") not in ("success", "sent") or result.get("mock"):
            logger.info("WhatsApp notification for user %s not sent: %s", user_id, result.get("message") or "simulated")
            return
        _mark_delivered(notification_id, "delivered_whatsapp")

    except Exception as exc:
        logger.error("deliver_notification_whatsapp failed: %s", exc, exc_info=True)
        raise self.retry(exc=exc)
